"""Motor de optimizacion por camara.

Ciclo: OBSERVAR -> MEDIR -> MODIFICAR -> RECOPILAR -> COMPARAR -> CONSERVAR/REVERTIR

Reglas:
- Solo toca parametros de verified_params.json con write_verified=true y
  autorizados en la config (allowed_parameters / limits).
- Un parametro por experimento. Linea base y experimento se comparan en la
  misma ventana y con la misma condicion de iluminacion.
- La metrica principal es la tasa de lecturas con formato de placa valido (o la
  precision real si hay validaciones suficientes); la calidad de imagen solo
  desempata.
- Fuera de las ventanas se vuelve a la configuracion estable "__default__"
  (la inicial, hasta que una persona finalice la puesta en marcha).
- Errores de comunicacion al escribir => suspender y restaurar.
- Horario de escenas de la camara (DisplayParamSwitch): mientras esta activo,
  la camara elige la escena por hora y rechaza cambios de imagen. En ese
  estado los parametros de imagen los gobierna la camara: se leen como None y
  no se comparan ni restauran. Para ajustar, el motor guarda los valores de la
  escena activa ("scene_pin"), desactiva el horario y cambia. Al volver a una
  config con horario activo devuelve esos valores y lo reactiva, asi nunca
  escribe valores de una escena en otra.
"""
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from fractions import Fraction

from . import discovery, isapi, quality
from .store import config_hash

DEFAULT_WINDOW = "__default__"
MIN_FREE_BYTES = 1 << 30  # con menos de 1 GB libre no se guardan fotos
WARMUP_MIN_S = 20


def low_traffic_on(store, cam):
    """Modo bajo transito segun la config o lo ultimo que midio el motor."""
    if cam.low_traffic != "auto":
        return cam.low_traffic == "on"
    st = store.get_state(cam.id, "low_traffic")
    return True if st is None else bool(st.get("on"))


def session_hours(store, cam):
    """Duracion de una prueba: siempre session_hours (un dia). En bajo transito
    un experimento sin decidir pasa a la prueba siguiente (pausado)."""
    return cam.session_hours


def num(v):
    """'1/250' -> 0.004 ; '50' -> 50.0 ; otro -> None."""
    try:
        return float(Fraction(str(v).strip()))
    except (ValueError, ZeroDivisionError):
        return None


# Movimientos sugeridos por diagnostico: (rol, direccion), en orden de
# prioridad. Direccion +1 = subir el valor numerico (exposure_time: tiempo mas
# largo; booleanos: activar; wdr: close -> auto -> open). Fuentes: FAQ ANPR de
# Hikvision UD36170B V2.1 (2024) secs. 2.1/3.1/3.2, boletin ANPR Hikvision
# Oceania, white paper LPC de Axis sec. 8:
# - placa quemada (IR de noche): ganancia abajo (20-50), shutter mas rapido,
#   supresion de sobreexposicion; HLC solo al final (puede dejar fantasmas).
# - placa oscura: shutter mas lento (con tope por velocidad en limits), luego
#   ganancia y brillo; BLC/WDR como ultimo recurso (contraluz de dia).
# - movimiento/fantasma: shutter mas rapido, menos DNR temporal, WDR y HLC
#   apagados ("might lead to ghostly effect").
# - sin lectura: contraste y nitidez (Axis: contraste ~60%). Ya no se sube WDR.
# La metrica (tasa de lectura) decide; esto solo ordena que se prueba primero.
MOVES = {
    "F_placa_pequena": [("zoom", +1)],
    "C_motion_blur": [("exposure_time", -1), ("time_dnr", -1), ("wdr", -1), ("hlc", -1)],
    "B_subexposicion": [("exposure_time", +1), ("gain", +1), ("brightness", +1), ("iris", +1),
                        ("ir_brightness", +1), ("blc", +1), ("wdr", +1)],
    "A_sobreexposicion": [("gain", -1), ("exposure_time", -1), ("overexpose_suppress", +1),
                          ("brightness", -1), ("iris", -1), ("ir_brightness", -1),
                          ("hlc", +1), ("hlc_level", +1)],
    "D_desenfoque": [("focus", +1), ("focus", -1)],
    "E_ruido": [("gain", -1), ("space_dnr", +1)],
    "_sin_lectura": [("contrast", +1), ("sharpness", +1), ("wdr", -1), ("hlc", -1)],
}
# Orden de enums que no son numericos ni booleanos.
ENUM_ORDER = {"wdr": ["close", "auto", "open"]}


class Agent:
    def __init__(self, settings, cam, store, client, log):
        self.s, self.cam, self.store, self.client = settings, cam, store, client
        self.log = lambda m: log(f"[{cam.id}] {m}")
        self.dir = os.path.join(settings.data_dir, cam.id)
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.tz = timezone(timedelta(hours=settings.utc_offset_hours))
        self.params = self._load_params()
        for p in self.params.values():
            client.writable_paths.add(p["path"])
        self.lane_lines = None  # lineas de carril del VCA de la camara
        self.lanes_read = 0
        self.current = {}
        self.actual = {}  # valores leidos tal cual (sin normalizar por el horario)
        self.current_hash = None
        self.last_read = 0
        self.last_snapshot = 0
        self.stream = None
        self._lt = None  # (ts, activo) cache del modo bajo transito

    # ------------------------------------------------------------------ util
    def _load_params(self):
        p = os.path.join(self.dir, "verified_params.json")
        if not os.path.exists(p):
            return {}
        with open(p) as f:
            allp = json.load(f)
        return {k: v for k, v in allp.items() if v.get("write_verified")}

    def now(self):
        return datetime.now(self.tz)

    def state(self, key, default=None):
        return self.store.get_state(self.cam.id, key, default)

    def set_state(self, key, value):
        self.store.set_state(self.cam.id, key, value)

    def mode(self):
        # finalize/suspension se guardan en estado; la config define el modo base
        if self.state("suspended"):
            return "suspended"
        if self.state("frozen") and self.cam.operating_mode == "commissioning":
            return "production"
        return self.cam.operating_mode

    # -------------------------------------------------------- config vigente
    def read_current(self, force=False):
        if not force and time.time() - self.last_read < 300 and self.current:
            return self.current
        cache = {}
        cur = {}
        for k, p in self.params.items():
            if p["path"] not in cache:
                cache[p["path"]] = self.client.get_doc(p["path"])[0]
            el = isapi.find(cache[p["path"]], p["selector"])
            cur[k] = None if el is None else (el.text or "").strip()
        self.actual = dict(cur)
        if self._schedule_on(cur):
            for k in cur:
                if self._camera_managed(k):
                    cur[k] = None
        self.current = cur
        self.current_hash = self.store.save_config(self.cam.id, cur)
        self.last_read = time.time()
        return cur

    # ------------------------------------------------- horario de escenas
    def _sched_key(self):
        return discovery.schedule_key(self.params)

    def _schedule_on(self, cfg):
        sk = self._sched_key()
        return bool(sk) and cfg.get(sk) not in (None, "disable")

    def _camera_managed(self, key):
        """Parametro que la camara cambia sola mientras su horario esta activo."""
        sk = self._sched_key()
        return bool(sk) and key != sk and discovery.is_image(self.params[key])

    def _disable_schedule(self, actor, exp_id=None):
        """Guarda los valores de la escena activa y desactiva el horario."""
        sk = self._sched_key()
        self.read_current(force=True)
        pin = {k: v for k, v in self.actual.items() if self._camera_managed(k)}
        self.set_state("scene_pin", {"at": time.time(), "schedule": self.actual.get(sk),
                                     "values": pin})
        scene = next((v for k, v in pin.items() if self.params[k].get("role") == "scene"), "?")
        self.log(f"horario de escenas desactivado para ajustar (escena {scene}, "
                 f"{len(pin)} valores guardados)")
        self.apply(sk, "disable", actor, exp_id)

    def _restore_pin(self, actor):
        """Devuelve la escena guardada a sus valores antes de reactivar el horario."""
        pin = self.state("scene_pin")
        if not pin:
            self.log("aviso: se reactiva el horario de escenas sin valores guardados")
            return 0
        self.read_current(force=True)
        vals = sorted(pin["values"].items(),
                      key=lambda kv: self.params.get(kv[0], {}).get("role") != "scene")
        n = 0
        for k, v in vals:
            if k in self.params and v is not None and self.actual.get(k) != v:
                self.apply(k, v, actor)
                n += 1
        return n

    def _read_lanes(self):
        """Solo lectura: lineas de carril del VCA (zona valida del carril)."""
        self.lanes_read = time.time()
        if self.cam.lane_x:
            return
        try:
            r = self.client.get("/ISAPI/Traffic/channels/1/vehicleDetect")
            lines = quality.lane_lines(r.content) if r.status_code == 200 else None
        except (isapi.IsapiError, AttributeError, ValueError) as e:
            self.log(f"no se pudieron leer las lineas de carril: {e}")
            return
        if lines != self.lane_lines:
            self.log(f"zona del carril (VCA de la camara): {len(lines)} lineas" if lines
                     else "la camara no define lineas de carril: todos los vehiculos cuentan")
        self.lane_lines = lines

    def _disk_ok(self):
        try:
            st = os.statvfs(self.dir)
        except OSError:
            return False
        ok = st.f_bavail * st.f_frsize >= MIN_FREE_BYTES
        if not ok and time.time() - getattr(self, "_disk_warned", 0) > 3600:
            self._disk_warned = time.time()
            self.log("poco espacio en disco: no se guardan fotos (se sigue midiendo)")
        return ok

    def cleanup(self, days=None):
        """Retencion: borra recortes y capturas periodicas de mas de N dias.
        Conserva los recortes de eventos medidos en un experimento y los
        ejemplos del panel (mejor, tipica y peor de cada config por bloque)."""
        days = self.s.retention_days if days is None else days
        cutoff = time.time() - days * 86400
        keep = {r["crop_path"] for r in self.store.q(
            "select crop_path from events where camera=? and crop_path is not null"
            " and experiment_id is not null", self.cam.id)}
        groups = {}
        for r in self.store.q(
                "select config_hash, window, session_id, crop_path, format_ok, quality from events"
                " where camera=? and crop_path is not null", self.cam.id):
            groups.setdefault((r["config_hash"], r["window"], r["session_id"]), []).append(dict(r))
        for rows in groups.values():  # ejemplos del panel: mejor, tipica y peor
            keep |= {r["crop_path"] for _, r in quality.pick_examples(rows)}
        removed = 0
        for r in self.store.q("select id, crop_path from events where camera=? and ts<?"
                              " and crop_path is not null", self.cam.id, cutoff):
            if r["crop_path"] in keep:
                continue
            try:
                os.remove(os.path.join(self.dir, r["crop_path"]))
            except FileNotFoundError:
                pass
            self.store.x("update events set crop_path=null, scene_path=null where id=?", r["id"])
            removed += 1
        for sub in ("snapshots", "captures"):
            d = os.path.join(self.dir, sub)
            for root, dirs, files in os.walk(d, topdown=False):
                for fn in files:
                    p = os.path.join(root, fn)
                    rel = os.path.relpath(p, self.dir)
                    if sub == "snapshots" and os.path.getmtime(p) < cutoff:
                        os.remove(p)
                        removed += 1
                    elif sub == "captures" and fn.endswith("-scene.jpg"):
                        os.remove(p)  # escenas de versiones anteriores
                        removed += 1
                if root != d and not os.listdir(root):
                    os.rmdir(root)
        self.store.x("update events set scene_path=null where camera=? and scene_path is not null",
                     self.cam.id)
        self.set_state("last_cleanup", time.time())
        if removed:
            self.log(f"retencion ({days} dias): {removed} fotos borradas")
        return removed

    def on_detect(self, ev):
        """Captura del video en el momento de la deteccion (el vehiculo sigue
        frente a la camara); se usa solo si el evento no trae la foto completa."""
        ev["snapshot"] = self._event_snapshot()

    def _event_snapshot(self):
        """Foto completa cuando el evento solo trae el recorte de la placa (este
        firmware anuncia 2 fotos y envia 1). Solo lectura; se usa el cliente del
        hilo de eventos (este metodo corre en ese hilo) para no compartir la
        sesion HTTP con el ciclo principal."""
        cl = self.stream.client if self.stream else None
        if cl is None:
            return None
        try:
            r = cl.get("/ISAPI/Streaming/channels/101/picture", timeout=(3, 6))
        except isapi.IsapiError:
            return None
        return r.content if r.status_code == 200 and r.content[:3] == b"\xff\xd8\xff" else None

    def save_snapshot(self, tag):
        try:
            r = self.client.get("/ISAPI/Streaming/channels/101/picture", timeout=(5, 20))
        except isapi.IsapiError:
            return None
        if r.status_code != 200:
            return None
        d = os.path.join(self.dir, "snapshots")
        os.makedirs(d, mode=0o700, exist_ok=True)
        p = os.path.join(d, f"{self.now():%Y%m%d-%H%M%S}-{tag}.jpg")
        with open(p, "wb") as f:
            f.write(r.content)
        os.chmod(p, 0o600)
        return p

    # ----------------------------------------------------------------- events
    def on_event(self, ev):
        try:
            self._on_event(ev)
        except Exception as e:
            self.log(f"error procesando evento: {type(e).__name__}: {e}")

    def _on_event(self, ev):
        dt = datetime.fromtimestamp(ev["received_ts"], self.tz)
        win = self.cam.window_at(dt)
        crop, scene = quality.split_images(ev["images"], ev["pictures"])
        scene_src = "evento" if scene else None
        if scene is None and crop is not None:
            scene = ev.get("snapshot")
            scene_src = "captura" if scene else None
        pm = sm = None
        try:
            pm = quality.plate_metrics(crop) if crop else None
        except Exception:
            pass
        try:
            sm = quality.scene_metrics(scene) if scene else None
        except Exception:
            pass
        light = quality.lighting(sm, dt.hour)
        vr = ev.get("vehicle_rect")
        ok_lane = (self.cam.in_lane(vr) if self.cam.lane_x
                   else quality.in_lane_zone(self.lane_lines, vr))
        ignored = None if ok_lane else "otro carril"
        diag = quality.diagnose(pm)
        if not ev["plate"]:
            diag.append("_sin_lectura")
        validated = None
        if ev["plate"] and ev["plate"] in self.cam.known_plates:
            validated = 1
        # solo se guarda el recorte de la placa (lo que muestra el panel); la
        # escena se mide y se descarta. Sin espacio no se guarda nada.
        paths = {}
        if crop and self._disk_ok():
            day = os.path.join(self.dir, "captures", f"{dt:%Y%m%d}")
            os.makedirs(day, mode=0o700, exist_ok=True)
            base = f"{dt:%H%M%S}-{ev['plate'] or 'SINTEXTO'}-{int(ev['received_ts'] * 1000) % 100000}"
            p = os.path.join(day, f"{base}-crop.jpg")
            with open(p, "wb") as f:
                f.write(crop)
            os.chmod(p, 0o600)
            paths["crop"] = os.path.relpath(p, self.dir)
        exp = self.state("experiment")
        exp_id = None
        if (exp and ev["received_ts"] >= exp["warm_until"]
                and (win.name if win else None) in exp.get("windows", [exp["window"]])):
            exp_id = exp["id"]
        metrics = dict(pm or {})
        metrics.update(sm or {})
        if scene_src:
            metrics["scene_src"] = scene_src
        self.store.x(
            "insert into events (camera, ts, local, weekday, window, slot, lighting,"
            " direction, lane, plate, confidence, format_ok, validated, config_hash,"
            " experiment_id, metrics, diag, quality, crop_path, scene_path, event_type,"
            " plate_type, session_id, ignored) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            self.cam.id, ev["received_ts"], f"{dt:%Y-%m-%d %H:%M:%S}",
            dt.strftime("%A").lower(), win.name if win else None, self.cam.slot_at(dt),
            light, ev["direction"], ev["lane"], ev["plate"], ev["confidence"],
            int(quality.plate_format_ok(ev["plate"])), validated, self.current_hash,
            exp_id, json.dumps(metrics), ",".join(diag), quality.quality_score(pm),
            paths.get("crop"), paths.get("scene"), ev["event_type"], ev["plate_type"],
            (self.store.active_session(self.cam.id) or {}).get("id"), ignored)
        self.set_state("last_event_ts", ev["received_ts"])

    # ---------------------------------------------------------- escritura
    def apply(self, key, value, actor, exp_id=None):
        p = self.params[key]
        sk = self._sched_key()
        if self._camera_managed(key):
            sp = self.params[sk]
            if self.client.read_value(sp["path"], sp["selector"]) != "disable":
                self._disable_schedule(actor, exp_id)
        # respaldo del documento completo antes de cada cambio
        try:
            r = self.client.get(p["path"])
            if r.status_code == 200:
                d = os.path.join(self.dir, "docs")
                os.makedirs(d, mode=0o700, exist_ok=True)
                fn = os.path.join(d, f"{time.strftime('%Y%m%d-%H%M%S')}-{key.replace('/', '_').replace(':', '_')}.xml")
                with open(fn, "wb") as f:
                    f.write(r.content)
        except isapi.IsapiError:
            pass
        try:
            before, after = self.client.write_value(p["path"], p["selector"], value)
        except isapi.IsapiError as e:
            self.store.audit(self.cam.id, key, "?", value, None, actor, exp_id, False, str(e)[:200])
            raise
        ok = after == str(value)
        self.store.audit(self.cam.id, key, before, value, after, actor, exp_id, ok,
                         "" if ok else "la relectura no coincide")
        self.read_current(force=True)
        if not ok:
            raise isapi.IsapiError(f"{key}: escrito {value} pero se lee {after}")
        return before

    def restore(self, target, actor):
        """Lleva la camara a la configuracion target (dict key->valor).
        Orden: escena, resto de parametros y al final el horario de escenas."""
        cur = self.read_current(force=True)
        sk = self._sched_key()
        want_on = self._schedule_on(target)
        diffs = [(k, v) for k, v in target.items()
                 if k in self.params and k != sk and v is not None and cur.get(k) != v
                 and not (want_on and self._camera_managed(k))]
        diffs.sort(key=lambda kv: self.params[kv[0]].get("role") != "scene")
        for k, v in diffs:
            self.apply(k, v, actor)
        n = len(diffs)
        if sk and target.get(sk) is not None and self.actual.get(sk) != target[sk]:
            if want_on:
                n += self._restore_pin(actor)
                self.apply(sk, target[sk], actor)
                self.set_state("scene_pin", None)
                self.log(f"horario de escenas reactivado ({target[sk]})")
            else:
                self._disable_schedule(actor)
            n += 1
        if any(self.params[k].get("role") == "zoom" for k, _ in diffs):
            time.sleep(self._stab("zoom"))
        return n

    def suspend(self, reason):
        self.log(f"SUSPENDIDO: {reason}")
        self.set_state("suspended", {"at": time.time(), "reason": reason})
        exp = self.state("experiment")
        if exp:
            self._close_experiment(exp, "error", {"reason": reason})
        try:
            win = self.cam.window_at(self.now())
            _, target = self.store.stable(self.cam.id, win.name if win else DEFAULT_WINDOW)
            if target is None:
                _, target = self.store.stable(self.cam.id, DEFAULT_WINDOW)
            if target:
                n = self.restore(target, "restauracion-suspension")
                self.log(f"restaurada config estable ({n} parametros)")
        except Exception as e:
            self.log(f"no se pudo restaurar tras suspension: {e}")

    # ------------------------------------------------------------- helpers
    def _limits(self, key):
        p = self.params[key]
        lim = self.cam.limits.get(p.get("role") or "") or self.cam.limits.get(key)
        return p, lim

    def _stab(self, role):
        lim = self.cam.limits.get(role)
        if lim:
            return lim.stabilization_seconds
        return 20 if role in ("zoom", "focus") else WARMUP_MIN_S

    def _allowed(self, key):
        p = self.params[key]
        if p.get("role") in discovery.CONTROL_ROLES:
            return False  # el horario y la escena los maneja el motor, no se experimenta
        return self.cam.may_change(key) or (p.get("role") and self.cam.may_change(p["role"]))

    def next_value(self, key, direction):
        p, lim = self._limits(key)
        cur = self.actual.get(key)
        if p["type"] == "enum":
            opts = p["options"]
            nums = [num(o) for o in opts]
            if all(n is not None for n in nums):
                order = sorted(range(len(opts)), key=lambda i: nums[i])
            elif p.get("role") in ENUM_ORDER and set(opts) <= set(ENUM_ORDER[p["role"]]):
                order = sorted(range(len(opts)), key=lambda i: ENUM_ORDER[p["role"]].index(opts[i]))
            elif set(o.lower() for o in opts) <= {"true", "false", "on", "off", "open", "close"}:
                order = sorted(range(len(opts)), key=lambda i: opts[i].lower() in ("true", "on", "open"))
            else:
                return None  # enum no ordenable: lo maneja el plan exploratorio
            seq = [opts[i] for i in order]
            if cur not in seq:
                return None
            i = seq.index(cur) + direction
            if not 0 <= i < len(seq):
                return None
            cand = seq[i]
            if lim and not (lim.minimum <= (num(cand) or 0) <= lim.maximum):
                return None
            return cand
        c = num(cur)
        if c is None:
            return None
        lo, hi = p["min"], p["max"]
        if lim:
            lo, hi = max(lo, lim.minimum), min(hi, lim.maximum)
        step = (hi - lo) * self.cam.default_max_step_fraction
        if lim:
            step = min(step, lim.max_step)
        step = max(1.0, round(step))
        n = min(max(c + direction * step, lo), hi)
        if n == c:
            return None
        return str(int(n)) if float(n).is_integer() else str(n)

    # --------------------------------------------------------- planificacion
    def plan(self, win, light, windows=None):
        """Elige (key, valor, hipotesis) segun diagnosticos recientes e historial.
        Con windows (modo bajo transito) mira todo el grupo y no filtra por luz."""
        wins = windows or [win.name]
        marks = ",".join("?" * len(wins))
        lsql, la = ("", []) if windows else (" and lighting=?", [light])
        nmax = self.cam.low_traffic_max_samples if windows else self.cam.baseline_samples
        rows = self.store.q(
            f"select diag from events where camera=? and config_hash=? and window in ({marks})"
            f" and ignored is null{lsql} order by ts desc limit ?", self.cam.id, self.current_hash,
            *wins, *la, nmax)
        counts = {}
        for r in rows:
            for d in filter(None, (r["diag"] or "").split(",")):
                counts[d] = counts.get(d, 0) + 1
        n = max(len(rows), 1)
        problems = sorted(((c / n, d) for d, c in counts.items() if c / n >= 0.2), reverse=True)
        tried = {}
        for r in self.store.q(
                f"select param, new_value, status from experiments where camera=? and window in ({marks})"
                f"{lsql} and base_hash=?", self.cam.id, *wins, *la, self.current_hash):
            tried[(r["param"], r["new_value"])] = r["status"]
        by_role = {}
        for k, p in self.params.items():
            if p.get("role") and self._allowed(k):
                by_role.setdefault(p["role"], []).append(k)
        for share, prob in problems + [(0, "_sin_lectura")]:
            for role, direction in MOVES.get(prob, []):
                for key in by_role.get(role, []):
                    val = self.next_value(key, direction)
                    if val is None or (key, val) in tried:
                        continue
                    where = f"grupo {windows and self.cam.group_of(win.name)[0]}" if windows else light
                    seen = (f"{prob} en {share:.0%} de las ultimas {len(rows)} capturas" if share
                            else f"sin problema dominante en las ultimas {len(rows)} capturas")
                    hyp = (f"{seen} "
                           f"({where}); probar {role} {self.actual.get(key)} -> {val}")
                    return key, val, hyp
        return None

    # --------------------------------------------------------------- tick
    def tick(self):
        mode = self.mode()
        if mode == "suspended":
            return
        if self.state("verify_request"):
            return self._verify_task()
        dt = self.now()
        win = self.cam.window_at(dt)
        try:
            self.read_current()
        except isapi.AuthLockout as e:
            self.set_state("suspended", {"at": time.time(), "reason": str(e)})
            return
        except isapi.IsapiError as e:
            self.log(f"no se pudo leer la config: {e}")
            return
        # config inicial = primera lectura de cada parametro verificado. Si se
        # verifican parametros nuevos despues, se agregan con su valor actual
        # (nunca se pisa un valor inicial ya guardado). Sin parametros no hay nada.
        if self.current:
            _, init = self.store.stable(self.cam.id, DEFAULT_WINDOW)
            missing = {k: v for k, v in self.current.items() if k not in (init or {})}
            if missing:
                init = dict(init or {}, **missing)
                self.store.set_stable(self.cam.id, DEFAULT_WINDOW, config_hash(init), init)
                self.log(f"config inicial: guardados {len(missing)} parametros ({config_hash(init)})")
        if win and time.time() - self.last_snapshot > 600:
            self.save_snapshot("periodica")
            self.last_snapshot = time.time()
        if time.time() - self.lanes_read > 1800:
            self._read_lanes()
        if time.time() - self.state("last_cleanup", 0) > 86400:
            try:
                self.cleanup()
            except Exception as e:
                self.log(f"error en retencion: {type(e).__name__}: {e}")
        if mode == "observation":
            return
        self._scene_tasks()
        try:
            if mode == "production":
                self._tick_production(win)
                return
            sess = self.store.active_session(self.cam.id)
            if sess and time.time() >= sess["ends_ts"]:
                self.store.end_session(self.cam.id, "finished")
                self.log(f"prueba dia {sess['day']} terminada")
                sess = None
            # sin prueba activa no se experimenta: misma logica que fuera de ventana
            self._tick_tuning(win, dt, supervised=(mode == "supervised"), active=bool(sess))
        except isapi.AuthLockout as e:
            self.set_state("suspended", {"at": time.time(), "reason": str(e)})
        except isapi.IsapiError as e:
            self.suspend(f"error de comunicacion: {e}")

    def _scene_tasks(self):
        """Pedidos del panel/CLI sobre el horario de escenas y lectura periodica."""
        from . import backups, scenes
        if not self._sched_key():
            return
        breq = self.state("backup_request")
        if breq and breq.get("running"):
            # el motor se reinicio a mitad del pedido: no se reintenta solo
            self.set_state("backup_request", None)
            self.set_state("backup_result", {"at": time.time(), "req_at": breq["at"],
                                             "action": breq["action"], "ok": False,
                                             "text": "El pedido se interrumpió (reinicio del motor). Repetirlo."})
            breq = None
        if breq:
            self.set_state("backup_request", dict(breq, running=True))
            try:
                if breq["action"] == "create":
                    text = f"Respaldo {backups.create(self, breq.get('note', ''))} creado"
                else:
                    text = backups.restore(self, breq["id"])
                ok = True
            except (scenes.SceneError, isapi.IsapiError, OSError) as e:
                ok, text = False, str(e)
                self.log(f"respaldo ({breq['action']}): {e}")
            self.set_state("backup_result", {"at": time.time(), "req_at": breq["at"],
                                             "action": breq["action"], "ok": ok, "text": text})
            self.set_state("backup_request", None)
        req = self.state("scene_request")
        if req and req.get("running"):
            self.set_state("scene_request", None)
            self.set_state("scene_result", {"at": time.time(), "req_at": req["at"],
                                            "action": req["action"], "ok": False,
                                            "text": "El pedido se interrumpió (reinicio del motor). Repetirlo."})
            req = None
        if req:
            self.set_state("scene_request", dict(req, running=True))
            try:
                if req["action"] == "apply":
                    plan = scenes.plan_for(self.store, self.cam, self.params)
                    text = "Horario aplicado: " + scenes.apply_plan(self, plan)
                else:
                    text = "Horario original restaurado: " + scenes.revert(self)
                ok = True
            except (scenes.SceneError, isapi.IsapiError) as e:
                ok, text = False, str(e)
                self.log(f"horario de escenas ({req['action']}): {e}")
            self.set_state("scene_result", {"at": time.time(), "req_at": req["at"],
                                            "action": req["action"], "ok": ok, "text": text})
            self.set_state("scene_request", None)
        info = self.state("scene_info")
        if not info or time.time() - info["at"] > 1800:
            try:
                scenes.refresh_info(self)
            except (scenes.SceneError, isapi.IsapiError) as e:
                self.log(f"no se pudo leer el horario de escenas: {e}")

    def _verify_task(self):
        """Pedido del panel: verificar escritura de los parametros descubiertos
        (cambiar -> releer -> restaurar -> releer, con diario por si se corta)."""
        req = self.state("verify_request")
        res = {"at": time.time(), "req_at": req["at"], "action": "verify"}
        if req.get("running"):
            self.set_state("verify_request", None)
            self.set_state("verify_result", dict(res, ok=False, text=(
                "La verificación se interrumpió (reinicio del motor); los valores se restauraron "
                "al arrancar. Repetirla.")))
            return
        self.set_state("verify_request", dict(req, running=True))
        vp = os.path.join(self.dir, "verified_params.json")
        try:
            with open(vp) as f:
                params = json.load(f)
            keys = [k for k, p in params.items() if p.get("role")
                    and (self.cam.may_change(k) or self.cam.may_change(p["role"]))]
            journal = os.path.join(self.dir, discovery.JOURNAL)
            discovery.recover(self.client, params, journal, self.log)
            self.log(f"verificando escritura/restauracion de {len(keys)} parametros")
            discovery.verify_writes(self.client, params, keys, self.log, journal)
            with open(vp, "w") as f:
                json.dump(params, f, indent=1, ensure_ascii=False)
            os.chmod(vp, 0o600)
            self.params = self._load_params()
            for p in self.params.values():
                self.client.writable_paths.add(p["path"])
            self.read_current(force=True)
            n = sum(1 for k in keys if params[k].get("write_verified"))
            self.log(f"verificados {n}/{len(keys)}")
            res.update(ok=n > 0, text=(f"Verificados {n} de {len(keys)} parámetros; la cámara quedó como "
                                       f"estaba." + ("" if n else " Ninguno se pudo cambiar: revisar permisos "
                                                     "del usuario en la cámara.")))
        except (isapi.IsapiError, OSError, ValueError) as e:
            self.log(f"verificacion de parametros: {e}")
            res.update(ok=False, text=f"No se pudo verificar: {e}")
        self.set_state("verify_result", res)
        self.set_state("verify_request", None)

    def _tick_production(self, win):
        frozen = self.state("frozen") or {}
        key = win.name if win and win.name in frozen else DEFAULT_WINDOW
        target = frozen.get(key) or self.store.stable(self.cam.id, DEFAULT_WINDOW)[1]
        if target and self.state("applied_window") != key:
            n = self.restore(target, f"horario:{key}")
            self.set_state("applied_window", key)
            self.log(f"horario: aplicada config de {key} ({n} cambios)")

    def _tick_tuning(self, win, dt, supervised, active=True):
        exp = self.state("experiment")
        if not active:
            # sin prueba no se experimenta: el experimento sin decidir queda en
            # pausa y sigue en la prueba del dia siguiente
            win = None
        if not win:
            if exp:
                self._park(exp)  # sigue en la proxima prueba, en su bloque
            _, target = self.store.stable(self.cam.id, DEFAULT_WINDOW)
            if target and self.current_hash != config_hash(target):
                n = self.restore(target, "fuera-de-ventana")
                self.log(f"fuera de ventana: restaurada config estable ({n} cambios)")
            return
        if exp and win.name not in exp.get("windows", [exp["window"]]):
            # cambio de bloque: se pausa (no se cierra) y sigue cuando vuelva su
            # bloque o grupo, asi una mejora no se pierde por falta de tiempo
            self._park(exp)
            exp = None
        st_hash, st_params = self.store.stable(self.cam.id, win.name)
        if st_hash is None or not st_params:
            # el bloque parte de la config inicial; si aun no esta guardada (prueba
            # iniciada justo al conectar la camara) se espera al proximo ciclo en
            # vez de guardar una estable vacia
            _, st_params = self.store.stable(self.cam.id, DEFAULT_WINDOW)
            if not st_params:
                return
            self.store.set_stable(self.cam.id, win.name, config_hash(st_params), st_params)
            st_hash = config_hash(st_params)
        if exp:
            self._check(exp)
            return
        paused = next((p for p in (self.state("paused_experiments") or {}).values()
                       if win.name in p["windows"]), None)
        if paused:
            return self._resume(paused)
        if self.current_hash != st_hash:
            n = self.restore(st_params, "volver-a-estable")
            self.log(f"restaurada estable de {win.name} ({n} cambios)")
            return
        lt = self.low_traffic()
        unit, uwins = self.cam.group_of(win.name) if lt else (win.name, [win.name])
        light = self._dominant_lighting(win)
        if lt:
            base = self._lt_stats(self._lt_rows(st_hash, uwins))
            if base["n"] < self.cam.low_traffic_min_samples:
                return  # recopilando linea base del grupo
        else:
            base = self.store.stats(self.cam.id, st_hash, window=win.name, lighting=light,
                                    since=time.time() - 7 * 86400)
            if base["n"] < self.cam.baseline_samples:
                return  # recopilando linea base
        last = self.state("last_change_ts", 0)
        if time.time() - last < self.cam.change_cooldown_minutes * 60:
            return
        if self._unit_ends_soon(win, dt, uwins):
            return  # no se empieza un cambio que se cortaria enseguida
        today = f"{dt:%Y-%m-%d}"
        n_today = self.store.one("select count(*) c from experiments where camera=? and day=?",
                                 self.cam.id, today)["c"]
        if n_today >= self.cam.max_changes_per_day:
            return
        choice = self.plan(win, light, uwins if lt else None)
        if not choice:
            return
        key, val, hyp = choice
        if supervised:
            prop = self.state("proposal")
            if not prop or prop.get("key") != key or prop.get("value") != val:
                self.set_state("proposal", {"key": key, "value": val, "hypothesis": hyp,
                                            "window": win.name, "at": time.time()})
                self.log(f"PROPUESTA (requiere 'tuner.py approve'): {hyp}")
            if not (self.state("proposal") or {}).get("approved"):
                return
            self.set_state("proposal", None)
        self._start(win, light, key, val, hyp, base, today, uwins if lt else None)

    def _unit_ends_soon(self, win, dt, uwins):
        """True si el bloque termina en menos de start_margin_minutes y el
        siguiente no es del mismo grupo."""
        m = self.cam.start_margin_minutes
        if m <= 0:
            return False
        now_m = dt.hour * 60 + dt.minute
        end_m = win.end.hour * 60 + win.end.minute
        left = (end_m - now_m) % 1440
        if left >= m:
            return False
        nxt = self.cam.window_at(dt + timedelta(minutes=left + 1))
        return not (nxt and nxt.name in uwins)

    def _dominant_lighting(self, win):
        r = self.store.one(
            "select lighting, count(*) c from (select lighting from events where camera=?"
            " and window=? and ignored is null order by ts desc limit 15) group by lighting order by c desc limit 1",
            self.cam.id, win.name)
        return r["lighting"] if r else "desconocida"

    def _start(self, win, light, key, val, hyp, base, today, group_windows=None):
        role = self.params[key].get("role") or key
        snap = self.save_snapshot(f"antes-{role}")
        old = self.actual.get(key)
        exp_id = self.store.x(
            "insert into experiments (camera, window, slot, lighting, param, role, old_value,"
            " new_value, hypothesis, base_hash, started_ts, status, day, result, session_id, windows)"
            " values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", self.cam.id, win.name,
            self.cam.slot_at(self.now()), light, key, role, old, val, hyp,
            self.current_hash, time.time(), "running", today,
            json.dumps({"baseline": base, "snapshot_before": snap}),
            (self.store.active_session(self.cam.id) or {}).get("id"),
            "," + ",".join(group_windows or [win.name]) + ",")
        self.apply(key, val, "experimento", exp_id)
        self.store.x("update experiments set new_hash=? where id=?", self.current_hash, exp_id)
        self.set_state("experiment", {
            "id": exp_id, "window": win.name, "lighting": light, "key": key, "role": role,
            "old": old, "new": val, "base_hash": self.store.one(
                "select base_hash from experiments where id=?", exp_id)["base_hash"],
            "new_hash": self.current_hash, "started": time.time(),
            "warm_until": time.time() + self._stab(role),
            "windows": group_windows or [win.name], "lt": bool(group_windows),
            "unit": self.cam.group_of(win.name)[0] if group_windows else win.name})
        self.set_state("last_change_ts", time.time())
        self.log(f"EXPERIMENTO {exp_id}: {hyp}")

    def _check(self, exp):
        if self.current_hash != exp["new_hash"]:
            # alguien cambio la camara a mano o el valor no se mantuvo
            self._close_experiment(exp, "inconclusive", {"reason": "config modificada externamente"})
            return
        if not exp.get("snap_after") and time.time() > exp["warm_until"]:
            exp["snap_after"] = self.save_snapshot(f"despues-{exp['role']}") or "-"
            self.set_state("experiment", exp)
        self._finish(exp)

    def _finish(self, exp, force=False):
        if exp.get("lt"):
            return self._finish_lt(exp, force)
        cam = self.cam
        if time.time() - exp["started"] > cam.experiment_max_days * 86400:
            force = True  # demasiado viejo: se decide con lo que haya
        new = self.store.stats(cam.id, exp["new_hash"], experiment_id=exp["id"])
        base = self.store.stats(cam.id, exp["base_hash"], window=exp["window"],
                                lighting=exp["lighting"], since=time.time() - 7 * 86400)
        same_light = self.store.one(
            "select count(*) c from events where experiment_id=? and lighting=? and ignored is null",
            exp["id"], exp["lighting"])["c"]
        metric = "fmt_rate"
        if base["val"] >= 10 and new["val"] >= 10:
            metric = "accuracy"
        b, n_ = base[metric] or 0.0, new[metric] or 0.0
        result = {"metric": metric, "baseline": base, "candidate": new,
                  "delta": round(n_ - b, 4), "same_lighting_samples": same_light,
                  "snapshot_after": exp.get("snap_after")}
        # aborto temprano: caida fuerte
        if new["n"] >= 10 and n_ < b - cam.auto_rollback_drop:
            return self._close_experiment(exp, "reverted", dict(result, reason="caida fuerte temprana"))
        # deteccion perdida tras cambio optico: no llegan eventos
        if exp["role"] in ("zoom", "focus") and new["n"] == 0:
            gap = self._expected_gap(exp["window"])
            if time.time() - exp["warm_until"] > max(600, 4 * gap):
                return self._close_experiment(exp, "reverted", dict(result, reason="sin eventos tras cambio optico (posible perdida de deteccion)"))
        if new["n"] < cam.minimum_vehicle_samples and not force:
            return
        if new["n"] < cam.minimum_vehicle_samples:
            return self._close_experiment(exp, "inconclusive", dict(result, reason="muestras insuficientes al cerrar la ventana"))
        if same_light < 0.7 * new["n"]:
            return self._close_experiment(exp, "inconclusive", dict(result, reason="cambio la iluminacion durante la prueba"))
        z = two_prop_z(b, base["n"], n_, new["n"])
        result["z"] = round(z, 2)
        dq = (new["q"] or 0) - (base["q"] or 0)
        result["quality_delta"] = round(dq, 4)
        if z >= 1.28:
            return self._close_experiment(exp, "kept", dict(result, reason="mejora significativa de lectura"))
        if z <= -1.28:
            return self._close_experiment(exp, "reverted", dict(result, reason="empeora la lectura"))
        if dq >= 0.05 and n_ - b >= -0.02:
            return self._close_experiment(exp, "kept", dict(result, reason="misma tasa, mejor calidad de placa"))
        return self._close_experiment(exp, "inconclusive", dict(result, reason="sin diferencia significativa"))

    # -------------------------------------------------- modo bajo transito
    def low_traffic(self):
        """True si se afina en modo bajo transito (config o auto por volumen)."""
        m = self.cam.low_traffic
        if m != "auto":
            return m == "on"
        now = time.time()
        if self._lt and now - self._lt[0] < 3600:
            return self._lt[1]
        r = self.store.one("select count(*) n, min(ts) t0 from events where camera=?"
                           " and ignored is null and ts>?", self.cam.id, now - 7 * 86400)
        span = max(now - (r["t0"] or now), 6 * 3600)  # minimo 6 h para extrapolar
        per_day = (r["n"] or 0) * 86400 / span
        on = per_day < self.cam.low_traffic_per_day
        if not self._lt or self._lt[1] != on:
            self.log(f"transito ~{per_day:.0f} vehiculos/dia: modo {'bajo transito' if on else 'normal'}")
        self._lt = (now, on)
        self.set_state("low_traffic", {"on": on, "per_day": round(per_day, 1), "at": now})
        return on

    def _lt_rows(self, h, windows, exp_id=None):
        """Eventos que cuentan de una config: del experimento, o (linea base)
        de las ventanas del grupo en los ultimos 14 dias."""
        if exp_id is not None:
            return self.store.q("select plate, format_ok, quality, window from events where camera=?"
                                " and experiment_id=? and ignored is null", self.cam.id, exp_id)
        marks = ",".join("?" * len(windows))
        return self.store.q(
            f"select plate, format_ok, quality, window from events where camera=? and config_hash=?"
            f" and window in ({marks}) and ignored is null and experiment_id is null and ts>?",
            self.cam.id, h, *windows, time.time() - 14 * 86400)

    def _resident_labels(self):
        counts = {}
        for r in self.store.q("select plate, count(*) c from events where camera=? and ignored is null"
                              " and plate<>'' and ts>? group by plate", self.cam.id,
                              time.time() - 30 * 86400):
            counts[r["plate"]] = r["c"]
        return quality.resident_labels(counts)

    def _lt_stats(self, rows, labels=None, like=None):
        """Exito por vehiculo = texto con formato de placa que no es una mala
        lectura de un residente. Ademas: confirmadas/mal leidas y calidad.

        like (filas del candidato): la linea base se pondera bloque por bloque
        con la mezcla de bloques del candidato (post-estratificacion). Asi un
        cambio probado sobre todo en un bloque dificil (sol bajo) se compara
        con la base de ese mismo bloque y no con la del grupo entero."""
        labels = self._resident_labels() if labels is None else labels
        n = len(rows)
        lab = [labels.get(r["plate"]) for r in rows]
        succ = [1 if r["format_ok"] and l != 0 else 0 for r, l in zip(rows, lab)]
        qs = [r["quality"] or 0.0 for r in rows]
        rate = sum(succ) / n if n else 0.0
        mq = sum(qs) / n if n else 0.0
        var = sum((q - mq) ** 2 for q in qs) / (n - 1) if n > 1 else 0.0
        out = {"n": n, "ok": sum(succ), "rate": rate,
               "confirmed": sum(1 for l in lab if l == 1), "misread": sum(1 for l in lab if l == 0),
               "q": round(mq, 4), "q_var": var}
        if like and n:
            by = {}
            for r, sc, q in zip(rows, succ, qs):
                by.setdefault(r["window"], []).append((sc, q))
            mix = {}
            for r in like:
                mix[r["window"]] = mix.get(r["window"], 0) + 1
            srate = sq = 0.0
            for w, c in mix.items():
                g = by.get(w)  # sin base en ese bloque: la del grupo
                wr = sum(x for x, _ in g) / len(g) if g else rate
                wq = sum(y for _, y in g) / len(g) if g else mq
                srate += c / len(like) * wr
                sq += c / len(like) * wq
            out.update(rate_pooled=round(rate, 4), rate=srate, ok=srate * n, q=round(sq, 4),
                       by_window={w: {"n": len(g), "rate": round(sum(x for x, _ in g) / len(g), 4)}
                                  for w, g in by.items()})
        return out

    def _finish_lt(self, exp, force=False):
        """Decision secuencial: se evalua en cada tick y se cierra en cuanto la
        diferencia es clara. Revertir exige menos evidencia que conservar."""
        cam = self.cam
        labels = self._resident_labels()
        new_rows = self._lt_rows(exp["new_hash"], None, exp["id"])
        new = self._lt_stats(new_rows, labels)
        base = self._lt_stats(self._lt_rows(exp["base_hash"], exp["windows"]), labels, like=new_rows)
        p_up = prob_better(base["ok"], base["n"], new["ok"], new["n"])
        se = math.sqrt(base["q_var"] / max(base["n"], 1) + new["q_var"] / max(new["n"], 1))
        dq = new["q"] - base["q"]
        pq = 0.5 * (1 + math.erf(dq / se / math.sqrt(2))) if se > 0 else 0.5
        result = {"metric": "lectura_confirmada", "baseline": base, "candidate": new,
                  "delta": round(new["rate"] - base["rate"], 4), "p_mejor": round(p_up, 3),
                  "quality_delta": round(dq, 4), "p_calidad": round(pq, 3),
                  "snapshot_after": exp.get("snap_after")}
        mn = cam.low_traffic_min_samples
        old = time.time() - exp["started"] > cam.experiment_max_days * 86400
        if new["n"] >= 4 and p_up <= 0.05 and new["rate"] < base["rate"] - cam.auto_rollback_drop:
            return self._close_experiment(exp, "reverted", dict(result, reason="caida fuerte temprana"))
        if new["n"] < mn or base["n"] < mn:
            if force or old:
                return self._close_experiment(exp, "inconclusive", dict(
                    result, reason=f"muestras insuficientes ({new['n']} de {mn})"))
            return None
        if p_up >= 0.95:
            return self._close_experiment(exp, "kept", dict(
                result, reason=f"mejora la lectura (probabilidad {p_up:.0%})"))
        if p_up <= 0.10:
            return self._close_experiment(exp, "reverted", dict(
                result, reason=f"empeora la lectura (probabilidad de mejora {p_up:.0%})"))
        if pq >= 0.95 and dq >= 0.03 and p_up >= 0.4:
            return self._close_experiment(exp, "kept", dict(result, reason="misma lectura, mejor calidad de placa"))
        if pq <= 0.05 and p_up <= 0.6:
            return self._close_experiment(exp, "reverted", dict(result, reason="peor calidad de placa"))
        if force or old or new["n"] >= cam.low_traffic_max_samples:
            return self._close_experiment(exp, "inconclusive", dict(result, reason="sin diferencia clara"))
        return None

    def _park(self, exp):
        """Pausa un experimento de bajo transito: queda guardado por grupo y la
        camara vuelve a la config estable del bloque actual (lo hace el tick)."""
        paused = self.state("paused_experiments") or {}
        exp = dict(exp, unit=exp.get("unit") or exp["window"],
                   windows=exp.get("windows") or [exp["window"]])
        paused[exp["unit"]] = dict(exp, paused_at=time.time())
        self.set_state("paused_experiments", paused)
        self.set_state("experiment", None)
        self.log(f"EXPERIMENTO {exp['id']} en pausa hasta volver al grupo {exp['unit']} con prueba en curso")

    def _resume(self, exp):
        paused = self.state("paused_experiments") or {}
        paused.pop(exp["unit"], None)
        target = self.store.config(exp["new_hash"])
        row = self.store.one("select status from experiments where id=?", exp["id"])
        if not row or row["status"] != "running":  # dia borrado o cerrado a mano
            self.set_state("paused_experiments", paused)
            return None
        if not target or exp["base_hash"] != self.store.stable(self.cam.id, exp["windows"][0])[0]:
            # la base cambio (p.ej. se restauro un respaldo): ya no es comparable
            self.set_state("paused_experiments", paused)
            return self._close_paused(exp, "la configuración de partida cambió")
        exp = dict(exp, warm_until=time.time() + self._stab(exp["role"]))
        exp.pop("paused_at", None)
        self.set_state("experiment", exp)  # antes de escribir: un error lo cierra y revierte
        self.set_state("paused_experiments", paused)
        n = self.restore(target, f"reanudar-exp-{exp['id']}")
        self.log(f"EXPERIMENTO {exp['id']} reanudado en el grupo {exp['unit']} ({n} cambios)")

    def _close_paused(self, exp, reason):
        """Cierra un experimento pausado sin tocar la camara (no esta aplicado)."""
        self.store.x("update experiments set status='inconclusive', ended_ts=?,"
                     " result=json_patch(coalesce(result,'{}'),?) where id=? and status='running'",
                     time.time(), json.dumps({"reason": reason}), exp["id"])
        self.log(f"EXPERIMENTO {exp['id']} (en pausa) -> inconclusive: {reason}")

    def _drop_paused(self, reason):
        paused = self.state("paused_experiments") or {}
        for exp in paused.values():
            self._close_paused(exp, reason)
        if paused:
            self.set_state("paused_experiments", None)

    def shutdown(self):
        """Al detener el motor el experimento se pausa: sigue cuando haya
        prueba en curso y vuelva su bloque."""
        exp = self.state("experiment")
        if exp:
            self._park(exp)

    def _expected_gap(self, window):
        r = self.store.one("select count(*) c, max(ts)-min(ts) span from events where camera=?"
                           " and window=? and ts>?", self.cam.id, window, time.time() - 7 * 86400)
        if not r or not r["c"] or r["c"] < 2:
            return 600
        return r["span"] / (r["c"] - 1)

    def _close_experiment(self, exp, status, result):
        self.set_state("experiment", None)
        self.store.x("update experiments set status=?, ended_ts=?, result=json_patch(coalesce(result,'{}'),?)"
                     " where id=?", status, time.time(), json.dumps(result), exp["id"])
        self.log(f"EXPERIMENTO {exp['id']} -> {status}: {result.get('reason')}"
                 f" (delta {result.get('delta')}, n={result.get('candidate', {}).get('n')})")
        if status == "kept":
            for w in exp.get("windows", [exp["window"]]):
                self.store.set_stable(self.cam.id, w, exp["new_hash"],
                                      self.store.config(exp["new_hash"]))
        else:
            target = self.store.config(exp["base_hash"])
            try:
                if target:
                    self.restore(target, f"revertir-exp-{exp['id']}")
            except isapi.IsapiError as e:
                self.suspend(f"no se pudo revertir experimento {exp['id']}: {e}")
        self.set_state("last_change_ts", time.time())


def two_prop_z(p1, n1, p2, n2):
    if not n1 or not n2:
        return 0.0
    p = (p1 * n1 + p2 * n2) / (n1 + n2)
    se = math.sqrt(max(p * (1 - p), 1e-9) * (1 / n1 + 1 / n2))
    return (p2 - p1) / se


def prob_better(k1, n1, k2, n2, draws=20000):
    """P(tasa 2 > tasa 1) con priors Beta(1,1). Semilla fija: misma entrada,
    misma decision."""
    import numpy as np
    rng = np.random.default_rng(12345)
    a = rng.beta(k1 + 1, n1 - k1 + 1, draws)
    b = rng.beta(k2 + 1, n2 - k2 + 1, draws)
    return float((b > a).mean() + 0.5 * (b == a).mean())
