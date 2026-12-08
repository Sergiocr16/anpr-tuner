"""Motor de control continuo por camara.

Ciclo: MEDIR cada lectura -> EVALUAR las ultimas -> CAMBIAR una palanca ->
JUZGAR con las lecturas siguientes -> CONSERVAR o REVERTIR.

Reglas:
- Solo toca parametros de verified_params.json con write_verified=true y
  permitidos en cameras.yaml (allowed_parameters / limits).
- Que medir, cuando actuar y que palanca mover sale de reglas.yaml
  (control.py). Un cambio a la vez; ante la duda se revierte.
- Contexto dia/noche segun la imagen. Cada contexto tiene su perfil: la
  escena base (reglas.yaml: base) mas lo que se fue conservando.
- Al encender se respalda la camara completa (backups). Al apagar, detener el
  motor, suspender o ante un error de comunicacion se restaura ese respaldo:
  la camara queda como estaba antes del servicio.
- Nunca se guarda el texto de la placa ni fotos: de cada lectura quedan solo
  numeros (tabla readings). El texto vive en memoria unas horas para detectar
  lecturas a un caracter de otra mas vista.
- Horario de escenas de la camara (DisplayParamSwitch): mientras esta activo,
  la camara rechaza cambios de imagen. El control lo desactiva; el respaldo lo
  devuelve al apagar.
"""
import collections
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from fractions import Fraction

from . import control, discovery, isapi, quality
from .store import config_hash  # noqa: F401  (lo usan backups y tests)

DEFAULT_WINDOW = "__default__"  # config que dejo la ultima restauracion de un respaldo
WARMUP_MIN_S = 10
RECENT_MAX = 8
HOLD_MINUTES = (0, 20, 30, 60, 120, 180)  # opciones del panel para fijar un ajuste manual                  # ultimas pasadas con miniatura, solo en memoria (panel)
PLATE_MEMORY_S = 24 * 3600      # el texto de las placas solo vive en memoria este tiempo
ENUM_ORDER = {"wdr": ["close", "auto", "open"]}
MODE_ROLES = ("supplement_light_mode", "exposure_mode", "dnr_mode", "iris_mode")


def num(v):
    """'1/250' -> 0.004 ; '50' -> 50.0 ; otro -> None."""
    try:
        return float(Fraction(str(v).strip()))
    except (ValueError, ZeroDivisionError):
        return None


def overview(store, cam_id, rules, now=None):
    """Estado del control para el panel y la consola (solo numeros)."""
    now = now or time.time()
    auto = store.get_state(cam_id, "auto") or {}
    out = {"auto": auto, "ctx": store.get_state(cam_id, "ctx"), "step": store.get_state(cam_id, "step"),
           "suspended": store.get_state(cam_id, "suspended"), "contexts": {}}
    for ctx in control.CONTEXTS:
        h, prof = store.stable(cam_id, "ctx:" + ctx)
        bh, _ = store.stable(cam_id, "base:" + ctx)
        day = store.readings(cam_id, since=now - 86400, ctx=ctx)
        last = day[-20:]
        base = store.readings(cam_id, since=now - 14 * 86400, ctx=ctx, h=bh) if bh else []
        out["contexts"][ctx] = {"profile": prof, "hash": h, "base_hash": bh,
                                "day": control.summary(day, rules), "last": control.summary(last, rules),
                                "base": control.summary(base, rules)}
    r = store.one("select count(*) c, sum(status='kept') k, sum(status='reverted') r from steps"
                  " where camera=? and ts>=?", cam_id, now - 86400)
    out["steps_day"] = {"n": r["c"] or 0, "kept": r["k"] or 0, "reverted": r["r"] or 0}
    return out


class Agent:
    def __init__(self, settings, cam, store, client, log, rules=None):
        self.s, self.cam, self.store, self.client = settings, cam, store, client
        self.log = lambda m: log(f"[{cam.id}] {m}")
        self.dir = os.path.join(settings.data_dir, cam.id)
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        self.tz = timezone(timedelta(hours=settings.utc_offset_hours))
        self.rules = rules or control.load_rules()
        self.params = self._load_params()
        for p in self.params.values():
            client.writable_paths.add(p["path"])
        self.lane_lines = None  # lineas de carril del VCA de la camara
        self.lanes_read = 0
        self.current = {}
        self.actual = {}  # valores leidos tal cual (sin normalizar por el horario)
        self.current_hash = None
        self.last_read = 0
        self.stream = None
        self.tracker = control.ContextTracker(self.state("ctx"))
        self.ctx_obs = []           # contextos medidos por el hilo de eventos
        self.last_ctx_ts = 0
        self.applied_ctx = None     # contexto cuyo perfil ya esta en la camara
        self.settle_until = 0
        self.plates = {}            # texto -> [ts...]; solo en memoria
        self.plates_lock = threading.Lock()
        self.pass_ = None           # pasada en curso (vehiculo frente a la camara)
        self.wake = None            # evento del ciclo del motor: una pasada nueva lo despierta
        # Ultimas pasadas para el panel: miniatura y numeros. Solo en memoria:
        # la mas nueva desplaza a la mas vieja y nada de esto va a disco.
        self.recent = collections.deque(maxlen=RECENT_MAX)
        self._noted = {}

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
        return "suspended" if self.state("suspended") else self.cam.operating_mode

    def auto(self):
        return self.state("auto") or {}

    def auto_on(self):
        return bool(self.auto().get("on")) and self.cam.operating_mode == "auto"

    def _note(self, key, msg, every=3600):
        """Aviso repetitivo: al log como mucho una vez por hora."""
        if time.time() - self._noted.get(key, 0) > every:
            self._noted[key] = time.time()
            self.log(msg)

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

    # ----------------------------------------------------------------- events
    def on_event(self, ev):
        try:
            self._on_event(ev)
        except Exception as e:
            self.log(f"error procesando evento: {type(e).__name__}: {e}")

    def _suspect(self, plate, ts):
        """True si la lectura esta a un caracter de otra vista >=2 veces y al
        menos el doble (CCQ385 junto a CCO385). Solo memoria, nunca a disco."""
        with self.plates_lock:
            cut = ts - PLATE_MEMORY_S
            for k in [k for k, v in self.plates.items() if v[-1] < cut]:
                del self.plates[k]
            seen = self.plates.setdefault(plate, [])
            seen[:] = [t for t in seen if t >= cut] + [ts]
            mine = len(seen)
            return any(len(v) >= 2 and len(v) >= 2 * mine and quality._one_edit(plate, k)
                       for k, v in self.plates.items() if k != plate)

    def _on_event(self, ev):
        ts = ev["received_ts"]
        crop, scene = quality.split_images(ev["images"], ev["pictures"])
        scene_src = "evento" if scene else None
        if scene is None and ev.get("snapshot"):
            scene, scene_src = ev["snapshot"], "captura"
        vr = ev.get("vehicle_rect")
        metrics = {}
        pm = sm = None
        try:
            pm = quality.plate_metrics(crop) if crop else None
        except Exception:
            pass
        try:
            sm = quality.scene_metrics(scene) if scene else None
            if scene and vr:
                metrics.update(quality.zone_metrics(scene, vr))
        except Exception:
            pass
        metrics.update(pm or {})
        metrics.update(sm or {})
        if scene_src:
            metrics["scene_src"] = scene_src
        if ev.get("confidence") is not None:
            metrics["conf"] = ev["confidence"]
        # Tipo de vehiculo (categoria de la camara). Se registra para saber si
        # las motos, que en CR llevan placa solo atras, bajan la tasa de lectura.
        # Posicion y tamano del vehiculo (0-1000): para ver si las pasadas sin
        # placa detectada se concentran lejos, cerca o a un lado del encuadre.
        if vr:
            for key, src in (("vx", "X"), ("vy", "Y"), ("vw", "width"), ("vh", "height")):
                try:
                    metrics[key] = int(float(vr[src]))
                except (KeyError, ValueError, TypeError):
                    pass
        for key, src in (("vt", "vehicle_type"), ("w2", "two_wheel"), ("w3", "three_wheel")):
            v = "".join(ch for ch in str(ev.get(src) or "") if ch.isalnum())[:24]
            if v:
                metrics[key] = v
        ctx = control.context_of(sm, self.rules)
        if ctx:
            self.ctx_obs.append(ctx)
        ok_lane = (self.cam.in_lane(vr) if self.cam.lane_x
                   else quality.in_lane_zone(self.lane_lines, vr))
        diag = quality.diagnose(pm)
        plate = ev["plate"]
        if not plate:
            diag.append("_sin_lectura")
        fmt = quality.plate_format_ok(plate)
        self.set_state("last_event_ts", ts)
        row = dict(ctx=ctx or self.tracker.current, h=self.current_hash, read=bool(plate), fmt=fmt,
                   metrics=metrics, diag=",".join(diag))
        if not ok_lane:
            self.store.add_reading(self.cam.id, ts, suspect=False, ignored="otro carril", **row)
            return
        # motos (y otros tipos configurados): de frente no tienen placa, no cuentan
        if metrics.get("vt") and metrics["vt"] in (self.rules["medicion"].get("ignorar_vehiculos") or ()):
            self.store.add_reading(self.cam.id, ts, suspect=False, ignored="tipo " + metrics["vt"], **row)
            return
        # Una pasada = un vehiculo. La camara manda un evento por segundo
        # mientras lo ve: cuenta una sola vez, y como leida si alguna de sus
        # lecturas salio bien. A disco solo van numeros, nunca el texto.
        p = self.pass_
        gap = self.rules["medicion"].get("pasada_s", 8)
        same = bool(p) and ts - p["last"] <= gap and (
            not plate or not p["plates"]
            or any(plate == q or quality._one_edit(plate, q) for q in p["plates"]))
        if same:
            p["last"] = ts
            new_text = bool(plate) and plate not in p["plates"]
            if plate:
                p["plates"].add(plate)
            if p["good"] or not fmt:
                return  # repeticion: no agrega nada
            suspect = self._suspect(plate, ts) if new_text else False
            self.store.update_reading(p["id"], suspect=suspect, **row)
            self._wake()
            p["good"] = not suspect
            self._remember(p["id"], ts, p["good"], crop, scene, vr, row, plate)
            return
        suspect = bool(plate) and fmt and self._suspect(plate, ts)
        rid = self.store.add_reading(self.cam.id, ts, suspect=suspect, ignored=None, **row)
        self._wake()
        self._remember(rid, ts, fmt and not suspect, crop, scene, vr, row, plate)
        self.pass_ = {"id": rid, "last": ts, "plates": {plate} if plate else set(),
                      "good": fmt and not suspect}

    def _wake(self):
        if self.wake is not None:
            self.wake.set()

    def _remember(self, rid, ts, good, crop, scene, vr, row, plate=""):
        """Guarda la pasada en la lista en memoria del panel: miniatura y texto
        leido de las ultimas RECENT_MAX pasadas. Solo memoria, nunca a disco."""
        img = quality.thumb(crop) if crop else (quality.thumb(scene, vr) if scene and vr else None)
        m = row["metrics"]
        item = {"id": rid, "ts": ts, "good": bool(good), "plate_crop": bool(crop), "jpeg": img, "plate": plate or "",
                "ctx": row["ctx"], "h": row["h"], "problem": control.classify({"m": m}, self.rules),
                "mean": m.get("mean"), "contrast": m.get("contrast"), "clip_hi": m.get("clip_hi")}
        if self.recent and self.recent[-1]["id"] == rid:
            self.recent[-1] = item  # la misma pasada, ahora con una lectura mejor
        else:
            self.recent.append(item)

    def thumb(self, rid):
        return next((r["jpeg"] for r in self.recent if r["id"] == rid), None)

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

    def suspend(self, reason):
        self.log(f"SUSPENDIDO: {reason}")
        self.set_state("suspended", {"at": time.time(), "reason": reason})
        try:
            self.to_original("suspendido")
        except Exception as e:
            self.log(f"no se pudo restaurar tras la suspension: {e}")

    # ------------------------------------------------------------- helpers
    def _limits(self, key):
        p = self.params[key]
        lim = self.cam.limits.get(p.get("role") or "") or self.cam.limits.get(key)
        return p, lim

    def _stab(self, role):
        lim = self.cam.limits.get(role)
        return max(lim.stabilization_seconds if lim else WARMUP_MIN_S,
                   self.rules["frenos"]["estabilizacion_s"])

    def _allowed(self, key):
        p = self.params[key]
        if p.get("role") == "scene_schedule":
            return False  # el horario lo maneja el motor, no es una palanca
        return self.cam.may_change(key) or bool(p.get("role") and self.cam.may_change(p["role"]))

    def _order(self, p):
        """Opciones de un enum ordenadas de menor a mayor, o None si no hay orden."""
        opts = p["options"]
        nums = [num(o) for o in opts]
        if all(n is not None for n in nums):
            order = sorted(range(len(opts)), key=lambda i: nums[i])
        elif p.get("role") in ENUM_ORDER and set(opts) <= set(ENUM_ORDER[p["role"]]):
            order = sorted(range(len(opts)), key=lambda i: ENUM_ORDER[p["role"]].index(opts[i]))
        elif set(o.lower() for o in opts) <= {"true", "false", "on", "off", "open", "close"}:
            order = sorted(range(len(opts)), key=lambda i: opts[i].lower() in ("true", "on", "open"))
        else:
            return None
        return [opts[i] for i in order]

    def next_value(self, key, direction, step=None):
        """Valor siguiente en esa direccion dentro del rango de la camara y de
        los limites de cameras.yaml; None si no hay."""
        p, lim = self._limits(key)
        cur = self.actual.get(key)
        if p["type"] == "enum":
            seq = self._order(p)
            if not seq or cur not in seq:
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
        rng = (self.rules.get("rangos") or {}).get(p.get("role") or "")
        if rng:  # rango del criterio (reglas.yaml), para toda la flota
            lo, hi = max(lo, rng[0]), min(hi, rng[1])
        st = step or (hi - lo) * self.cam.default_max_step_fraction
        if lim:
            st = min(st, lim.max_step)
        st = max(1.0, round(st))
        n = min(max(c + direction * st, lo), hi)
        if n == c:
            return None
        return str(int(n)) if float(n).is_integer() else str(n)

    def valid_value(self, key, value):
        """Motivo por el que no se puede escribir ese valor, o None si se puede."""
        if key not in self.params:
            return "parámetro desconocido o sin verificar"
        if not self._allowed(key):
            return "parámetro no permitido en cameras.yaml"
        p, lim = self._limits(key)
        if self.actual.get(key) is None:
            return "la cámara no muestra ese parámetro en su estado actual"
        if p["type"] == "enum":
            if str(value) not in p["options"]:
                return f"opciones: {', '.join(p['options'])}"
            v = num(value)
            if lim and v is not None and not lim.minimum <= v <= lim.maximum:
                return "fuera del límite de cameras.yaml"
            return None
        v = num(value)
        if v is None or not p["min"] <= v <= p["max"]:
            return f"rango: {p['min']:g} a {p['max']:g}"
        if lim and not lim.minimum <= v <= lim.maximum:
            return "fuera del límite de cameras.yaml"
        return None

    def _lever(self, role, spec, vetoed=()):
        """Resuelve un peldano de la escalera -> (key, valor) o None."""
        key = next((k for k, p in self.params.items() if p.get("role") == role and self._allowed(k)), None)
        if key is None or self.actual.get(key) is None:
            return None
        p, cur = self.params[key], self.actual[key]
        if spec == "otra":
            seq = [s for s in self.rules["escenas"].get(self.tracker.current) or [] if s in p["options"]]
            return next(((key, s) for s in seq if s != cur and (key, s) not in vetoed), None)
        if str(spec).startswith("="):
            v = str(spec)[1:]
            return (key, v) if v != cur and self.valid_value(key, v) is None else None
        v = self.next_value(key, int(spec), self.rules["pasos"].get(role))
        return (key, v) if v is not None else None

    def _profile_now(self):
        """Valores de imagen tal como estan en la camara (escena incluida)."""
        return {k: v for k, v in self.actual.items()
                if v is not None and discovery.is_image(self.params[k])}

    # --------------------------------------------------------------- tick
    def tick(self):
        if self.mode() == "suspended":
            return
        if self.state("verify_request"):
            return self._verify_task()
        try:
            self.read_current()
        except isapi.AuthLockout as e:
            self.set_state("suspended", {"at": time.time(), "reason": str(e)})
            return
        except isapi.IsapiError as e:
            self._note("read", f"no se pudo leer la config: {e}", 600)
            return
        if time.time() - self.lanes_read > 1800:
            self._read_lanes()
        if time.time() - self.state("last_cleanup", 0) > 86400:
            self.cleanup()
        try:
            self._requests()
            if self.auto_on() and self.params:
                self._tick_auto()
        except isapi.AuthLockout as e:
            self.set_state("suspended", {"at": time.time(), "reason": str(e)})
        except isapi.IsapiError as e:
            self.suspend(f"error de comunicacion: {e}")

    def cleanup(self):
        """Retencion: las lecturas (numeros) viejas se borran. La bitacora no."""
        cut = time.time() - self.s.retention_days * 86400
        self.store.x("delete from readings where camera=? and ts<?", self.cam.id, cut)
        self.set_state("last_cleanup", time.time())

    # ------------------------------------------------------------ pedidos
    def _run_request(self, key_req, key_res, fn):
        """Pedido del panel/CLI: lo ejecuta este ciclo (un solo hilo escribe)."""
        from . import scenes
        req = self.state(key_req)
        if not req:
            return
        res = {"at": time.time(), "req_at": req["at"], "action": req["action"]}
        if req.get("running"):
            # el motor se reinicio a mitad del pedido: no se reintenta solo
            self.set_state(key_req, None)
            self.set_state(key_res, dict(res, ok=False, text="El pedido se interrumpió (reinicio del "
                                                               "motor). Repetirlo."))
            return
        self.set_state(key_req, dict(req, running=True))
        try:
            res.update(ok=True, text=fn(req))
        except (scenes.SceneError, isapi.IsapiError, OSError) as e:
            res.update(ok=False, text=str(e))
            self.log(f"pedido {req['action']}: {e}")
        res["at"] = time.time()
        self.set_state(key_res, res)
        self.set_state(key_req, None)

    def _requests(self):
        from . import backups
        if not self.params:
            return

        def backup(req):
            if req["action"] == "create":
                return f"Respaldo {backups.create(self, req.get('note', ''))} creado"
            return backups.restore(self, req["id"])

        def auto(req):
            if req["action"] == "on":
                return self.turn_on()
            if req["action"] == "off":
                return self.turn_off("apagado desde el panel o la consola")
            if req["action"] == "set":
                return self.set_value(req["key"], req["value"], int(req.get("hold") or 0))
            if req["action"] == "release":
                return self.release_hold()
            return self.try_value(req["key"], req["value"])
        self._run_request("backup_request", "backup_result", backup)
        self._run_request("auto_request", "auto_result", auto)

    # ------------------------------------------------- encender / apagar
    def turn_on(self):
        from . import backups, scenes
        if self.cam.operating_mode != "auto":
            raise scenes.SceneError("la cámara está en modo observación en cameras.yaml")
        if self.auto_on():
            return "El modo continuo ya estaba encendido"
        scenes._keys(self)  # exige horario, escena e imagen verificados
        bid = backups.create(self, "antes del modo continuo")
        self.set_state("auto", {"on": True, "backup": bid, "since": time.time()})
        self.applied_ctx = None
        self.log(f"modo continuo ENCENDIDO (respaldo {bid})")
        return "Modo continuo encendido. La cámara quedó respaldada: al apagarlo vuelve a como estaba."

    def to_original(self, why):
        """Devuelve la camara al respaldo tomado al encender. No cambia el
        interruptor: al volver a arrancar el motor se reaplica el perfil."""
        from . import backups
        auto = self.auto()
        if not auto.get("on") or not self.params:
            return None
        step = self.state("step")
        if step:
            self._close_step(step, "reverted", why, write=False)
        self.applied_ctx = None
        text = backups.restore(self, auto["backup"], internal=True)
        self.log(f"camara devuelta a su configuracion original ({why})")
        return text

    def turn_off(self, why):
        from . import scenes
        auto = self.auto()
        if not auto.get("on"):
            return "El modo continuo ya estaba apagado"
        try:
            text = self.to_original(why)
        except scenes.SceneError as e:
            self.set_state("auto", dict(auto, on=False, off_at=time.time()))
            raise scenes.SceneError(f"Modo continuo apagado, pero la cámara NO se pudo restaurar: {e}")
        self.set_state("auto", dict(auto, on=False, off_at=time.time()))
        self.log(f"modo continuo APAGADO ({why})")
        return f"Modo continuo apagado. {text}"

    def shutdown(self):
        """Al detener el motor: la camara no queda con ajustes sin vigilancia."""
        if self.auto_on():
            self.to_original("motor detenido")

    # ------------------------------------------------------ ciclo continuo
    def _measure_context(self, now):
        need = self.rules["contexto"]["confirmaciones"]
        obs, self.ctx_obs = self.ctx_obs, []
        for c in obs:
            self.tracker.observe(c, need)
            self.last_ctx_ts = now
        if now - self.last_ctx_ts >= self.rules["contexto"]["captura_cada_s"]:
            self.last_ctx_ts = now
            try:  # foto solo para medir la luz: no se guarda
                r = self.client.get(discovery.SNAPSHOT, timeout=(3, 8))
                if r.status_code == 200 and r.content[:3] == b"\xff\xd8\xff":
                    self.tracker.observe(control.context_of(quality.scene_metrics(r.content), self.rules), need)
            except (isapi.AuthLockout,):
                raise
            except Exception as e:
                self._note("snap", f"no se pudo medir la escena: {e}")
        ctx = self.tracker.current
        if ctx and ctx != self.state("ctx"):
            self.set_state("ctx", ctx)
            self.log(f"contexto: {ctx}")
        return ctx

    def _apply_profile(self, ctx):
        """Pone en la camara el perfil del contexto: escena y despues valores.
        La primera vez el perfil es la escena base tal como la tiene la camara."""
        actor = f"perfil:{ctx}"
        sk = self._sched_key()
        sck = next((k for k, p in self.params.items() if p.get("role") == "scene"), None)
        _, prof = self.store.stable(self.cam.id, "ctx:" + ctx)
        self.read_current(force=True)
        if sk and self.actual.get(sk) != "disable":
            self.apply(sk, "disable", actor)
        if sck:
            scene = (prof or {}).get(sck) or self.rules["base"][ctx]
            if scene not in self.params[sck]["options"]:
                self._note("base", f"la escena {scene} no existe en esta camara: se deja {self.actual.get(sck)}")
            elif self.actual.get(sck) != scene:
                self.apply(sck, scene, actor)
                time.sleep(1)
                self.read_current(force=True)
        n = 0
        if prof:
            keys = sorted((k for k in prof if k in self.params and k not in (sk, sck)),
                          key=lambda k: self.params[k].get("role") not in MODE_ROLES)
            for k in keys:
                v = prof[k]
                if v is None or self.actual.get(k) in (None, v) or not self._allowed(k):
                    continue
                self.apply(k, v, actor)
                n += 1
        # valores fijos del criterio (reglas.yaml "fijos"): en todo perfil
        for role, v in (self.rules.get("fijos") or {}).items():
            k = next((x for x, p in self.params.items() if p.get("role") == role and self._allowed(x)), None)
            if k and self.actual.get(k) not in (None, str(v)) and self.valid_value(k, str(v)) is None:
                self.apply(k, str(v), actor)
                n += 1
        prof = self._profile_now()
        self.set_state("focus_free_since", None)  # el asentamiento del enfoque cuenta desde ahora
        self.store.set_stable(self.cam.id, "ctx:" + ctx, self.current_hash, prof)
        if self.store.stable(self.cam.id, "base:" + ctx)[1] is None:
            self.store.set_stable(self.cam.id, "base:" + ctx, self.current_hash, prof)
            self.log(f"base de {ctx}: escena {prof.get(sck)} ({self.current_hash})")
        self.log(f"perfil de {ctx} aplicado: escena {prof.get(sck)}, {n} ajustes")

    def _tick_auto(self):
        now = time.time()
        fr = self.rules["frenos"]
        ctx = self._measure_context(now)
        if ctx is None:
            return
        step = self.state("step")
        if self.applied_ctx != ctx:
            if step:
                # el paso sin juzgar no pasa al otro contexto: se deshace
                self._close_step(step, "reverted", "cambio de contexto o reinicio",
                                 write=self.applied_ctx is not None)
            self._apply_profile(ctx)
            self.applied_ctx = ctx
            self.settle_until = time.time() + fr["estabilizacion_s"]
            return
        if self._focus_lock(ctx):
            return
        if step:
            return self._judge_step(step)
        auto = self.auto()
        if now < auto.get("freeze_until", 0) or now < self.settle_until:
            return
        # ajuste fijado a mano: en ese contexto el control no cambia nada (ni el freno general)
        if now < auto.get("hold_until", 0) and auto.get("hold_ctx") == ctx:
            return
        since = max(self.state("last_change_ts", 0) + fr["estabilizacion_s"],
                    now - self.rules["medicion"].get("vigencia_min", 120) * 60)
        rows = self.store.readings(self.cam.id, since=since, ctx=ctx, h=self.current_hash)
        if self._brake(ctx, rows, now):
            return
        problem, summ = control.assess(rows, self.rules)
        if not problem:
            return self._watch(ctx, rows, None, "")
        cid = self.cam.id
        last = self.store.one("select max(coalesce(ended_ts, ts)) t from steps where camera=?", cid)["t"] or 0
        if now - last < fr["espera_min"] * 60:
            return self._watch(ctx, rows, problem, f"espera de {fr['espera_min']} min entre un cambio y el siguiente")
        # el tope es para los cambios del servicio: los ajustes a mano no lo gastan
        cnt = lambda secs: self.store.one("select count(*) c from steps where camera=? and ts>=?"
                                          " and actor!='manual'", cid, now - secs)["c"]
        if cnt(3600) >= fr["max_hora"] or cnt(86400) >= fr["max_dia"]:
            self._watch(ctx, rows, problem, "tope de cambios por hora o por día alcanzado")
            return self._note("max", f"{problem}: tope de cambios por hora o por dia alcanzado; se espera")
        hist = [r["problem"] for r in self.store.q(
            "select problem from steps where camera=? and ctx=? and status='kept' and ts>=? order by ts",
            cid, ctx, now - 86400)]
        if control.oscillating(hist, problem):
            self._freeze(fr["oscilacion_min"] * 60, f"vaiven {hist[-2]} / {hist[-1]} / {problem}")
            return
        vetoed = set()
        # solo vetan los pasos que se juzgaron con lecturas (after): uno cortado por
        # un reinicio o un cambio de contexto no probo nada y se puede reintentar
        for r in self.store.q("select param, new_value, problem, ended_ts from steps where camera=?"
                              " and ctx=? and status='reverted' and after is not null and ended_ts>=?",
                              cid, ctx,
                              now - fr["veto_horas_exploracion"] * 3600):
            hours = fr["veto_horas_exploracion"] if r["problem"] in control.EXPLORATION else fr["veto_horas"]
            if r["ended_ts"] >= now - hours * 3600:
                vetoed.add((r["param"], r["new_value"]))
        choice = control.decide(ctx, problem, self.rules, self._lever, vetoed)
        if not choice:
            self._watch(ctx, rows, problem, "ya se probaron todas las palancas permitidas y no sirvieron")
            return self._note("stuck:" + problem, f"{problem} en {ctx}: no queda palanca permitida sin veto")
        role, key, val = choice
        if role in (self.rules.get("habilitadores") or ()):
            return self._enable(ctx, problem, role, key, val)
        self._start_step(ctx, problem, role, key, val, summ, "regla")

    def _focus_lock(self, ctx):
        """Enfoque (reglas.yaml "enfoque"). Pasar de fijo (MANUAL) a libre (AUTO)
        hace que la camara reenfoque bien; en libre se queda siguiendo la aguja
        que cruza frente a ella. Por eso: en libre, a los asentar_s se fija; con
        el enfoque fijo, varias placas borrosas seguidas lo liberan para que
        reenfoque (y vuelve a fijarse solo)."""
        cfg = self.rules.get("enfoque") or {}
        role = cfg.get("rol", "focus_mode")
        key = next((k for k, p in self.params.items()
                    if p.get("role") == role and self._allowed(k)), None)
        if not cfg or key is None or self.actual.get(key) is None:
            return False
        cur, now = self.actual[key], time.time()
        if cur != cfg["fijo"]:
            since = self.state("focus_free_since")
            if not since:
                self.set_state("focus_free_since", now)
                return False
            # se fija con la escena quieta: si acaba de pasar un vehiculo (y la
            # aguja), el enfoque automatico puede haber quedado en ellos
            last_ev = (self.pass_ or {}).get("last", 0)
            if now - since < cfg["asentar_s"] or now - last_ev < cfg.get("quieto_s", 0):
                return False
            val, why = cfg["fijo"], "enfoque asentado con la escena quieta: se fija"
        else:
            n = cfg["borrosas"]
            crops = [r for r in self.store.readings(self.cam.id, since=max(self.state("focus_ts", 0), now - 1800),
                                                    ctx=ctx) if r["m"].get("sharp") is not None]
            if len(crops) < n or not all(r["m"]["sharp"] < cfg["borrosa"] for r in crops[-n:]):
                return False
            val, why = cfg["libre"], f"{n} placas borrosas seguidas: se libera para que reenfoque"
        sid = self.store.x("insert into steps (camera, ts, ended_ts, ctx, problem, actor, param, role,"
                           " old_value, new_value, before, status, note) values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           self.cam.id, now, now, ctx, "enfoque", "regla", key, role, cur, val,
                           "{}", "kept", why)
        self.set_state("focus_ts", now)
        self.set_state("focus_free_since", now if val != cfg["fijo"] else None)
        try:
            self.apply(key, val, "regla:enfoque", sid)
        except isapi.IsapiError as e:
            self.store.x("update steps set status='reverted', note=? where id=?",
                         f"error al escribir: {e}"[:200], sid)
            raise
        self.read_current(force=True)
        self.store.set_stable(self.cam.id, "ctx:" + ctx, self.current_hash, self._profile_now())
        self.log(f"ENFOQUE {sid} [{ctx}] {cur} -> {val}: {why}")
        return True

    def _enable(self, ctx, problem, role, key, val):
        """Palanca que no cambia la imagen por si sola y solo habilita otras
        (ej. regulacion del IR en manual para poder fijar su brillo). No se
        juzga: juzgarla sola la revertia y vetaba la palanca que si sirve."""
        old = self.actual.get(key)
        now = time.time()
        sid = self.store.x("insert into steps (camera, ts, ended_ts, ctx, problem, actor, param, role,"
                           " old_value, new_value, before, status, note) values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           self.cam.id, now, now, ctx, problem, "regla", key, role, old, str(val),
                           "{}", "kept", "habilita otras palancas: no se juzga")
        try:
            self.apply(key, val, f"regla:{problem}", sid)
        except isapi.IsapiError as e:
            self.store.x("update steps set status='reverted', note=? where id=?",
                         f"error al escribir: {e}"[:200], sid)
            raise
        self.read_current(force=True)
        self.store.set_stable(self.cam.id, "ctx:" + ctx, self.current_hash, self._profile_now())
        self.settle_until = time.time() + self._stab(role)
        self.log(f"PASO {sid} [{ctx}/{problem}] {role}: {old} -> {val} (habilita otras palancas)")

    def _watch(self, ctx, rows, problem, note):
        """Deja a la vista del panel lo que el control esta viendo y por que no
        actua (solo numeros). Se escribe solo cuando cambia."""
        md = self.rules["medicion"]
        win = [r for r in rows if control.measurable(r, self.rules)][-md["ventana"]:]
        kinds = [control.classify(r, self.rules) for r in win]
        w = {"ctx": ctx, "seen": len(win), "oscura": kinds.count("oscura"),
             "quemada": kinds.count("quemada"), "problem": problem, "note": note}
        old = self.state("watch") or {}
        if {k: old.get(k) for k in w} != w:
            self.set_state("watch", dict(w, at=time.time()))

    def _freeze(self, secs, why):
        self.set_state("auto", dict(self.auto(), freeze_until=time.time() + secs, freeze_reason=why))
        self.log(f"control congelado {secs / 60:.0f} min: {why}")

    def _brake(self, ctx, rows, now):
        """Freno general: con el perfil ajustado se lee peor que con la base."""
        fr = self.rules["frenos"]
        bh, base = self.store.stable(self.cam.id, "base:" + ctx)
        if not base or bh == self.current_hash or len(rows) < fr["muestra_tasa"]:
            return False
        ref = self.store.readings(self.cam.id, since=now - 14 * 86400, ctx=ctx, h=bh)
        if len(ref) < fr["muestra_tasa"]:
            return False
        cur = control.summary(rows[-fr["muestra_tasa"]:], self.rules)
        b = control.summary(ref, self.rules)
        if cur["rate"] >= b["rate"] - fr["caida_tasa"]:
            return False
        why = f"lectura {cur['rate']:.0%} con el perfil ajustado contra {b['rate']:.0%} con la base"
        self.store.x("insert into steps (camera, ts, ended_ts, ctx, problem, actor, param, role, old_value,"
                     " new_value, before, after, status, note) values (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     self.cam.id, now, now, ctx, "freno", "regla", "perfil", "perfil", self.current_hash, bh,
                     json.dumps(cur), json.dumps(b), "reverted", why)
        self.store.set_stable(self.cam.id, "ctx:" + ctx, bh, base)
        self.applied_ctx = None  # el proximo ciclo aplica la base
        self._freeze(fr["congelar_horas"] * 3600, "freno general: " + why)
        return True

    def try_value(self, key, value):
        """Cambio pedido por el agente (entrenamiento): pasa por los mismos
        limites, el mismo juicio y la misma bitacora que una regla."""
        from . import scenes
        if not self.auto_on() or self.applied_ctx is None:
            raise scenes.SceneError("el modo continuo no está encendido o todavía no aplicó el perfil")
        if self.state("step"):
            raise scenes.SceneError("hay un cambio en evaluación: esperar a que se decida")
        if key not in self.params:  # se acepta el rol en lugar de la clave
            key = next((k for k, p in self.params.items() if p.get("role") == key), key)
        bad = self.valid_value(key, value)
        if bad:
            raise scenes.SceneError(f"{key}: {bad}")
        if self.actual.get(key) == str(value):
            raise scenes.SceneError(f"{key} ya vale {value}")
        ctx = self.applied_ctx
        md = self.rules["medicion"]
        rows = self.store.readings(self.cam.id, since=time.time() - md.get("vigencia_min", 120) * 60,
                                   ctx=ctx, h=self.current_hash)[-self.rules["juicio"]["exploracion_max"]:]
        if len(rows) < md["minimo"]:
            raise scenes.SceneError(f"solo hay {len(rows)} lecturas recientes con la config actual: "
                                    "no habría contra qué comparar")
        self._start_step(ctx, "manual", self.params[key].get("role") or key, key, str(value),
                         control.summary(rows, self.rules), "agente")
        return f"Cambio aplicado: {key} = {value}. Se conserva solo si se lee claramente mejor."

    def set_value(self, key, value, hold_min=0):
        """Ajuste manual desde el panel: la persona decide, asi que no se
        juzga ni se revierte solo. Mismos limites que una regla; queda en la
        bitacora y pasa al perfil del contexto actual. Con hold_min las reglas
        no tocan ese contexto durante ese tiempo (auto.hold_until); despues
        siguen activas (incluido el freno general)."""
        from . import scenes
        if not self.auto_on() or self.applied_ctx is None:
            raise scenes.SceneError("el modo continuo no está encendido o todavía no aplicó el perfil")
        if self.state("step"):
            raise scenes.SceneError("hay un cambio en evaluación: esperar a que se decida")
        if key not in self.params:
            key = next((k for k, p in self.params.items() if p.get("role") == key), key)
        bad = self.valid_value(key, value)
        if bad:
            raise scenes.SceneError(f"{key}: {bad}")
        old = self.actual.get(key)
        if old == str(value):
            raise scenes.SceneError(f"ya vale {value}")
        ctx = self.applied_ctx
        role = self.params[key].get("role") or key
        now = time.time()
        sid = self.store.x("insert into steps (camera, ts, ended_ts, ctx, problem, actor, param, role,"
                           " old_value, new_value, before, status, note) values (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           self.cam.id, now, now, ctx, "manual", "manual", key, role, old, str(value),
                           "{}", "kept", "fijado a mano desde el panel")
        try:
            self.apply(key, value, "manual", sid)
        except isapi.IsapiError as e:
            self.store.x("update steps set status='reverted', note=? where id=?",
                         f"error al escribir: {e}"[:200], sid)
            raise
        self.read_current(force=True)
        self.store.set_stable(self.cam.id, "ctx:" + ctx, self.current_hash, self._profile_now())
        self.set_state("last_change_ts", time.time())
        self.settle_until = time.time() + self._stab(role)
        self.log(f"AJUSTE MANUAL {sid} [{ctx}] {role}: {old} -> {value}")
        hold = ""
        if hold_min in HOLD_MINUTES and hold_min > 0:
            self.set_state("auto", dict(self.auto(), hold_until=time.time() + hold_min * 60, hold_ctx=ctx))
            self.log(f"ajuste manual fijado {hold_min} min: el control no cambia nada en {ctx} hasta entonces")
            hold = f" El modo continuo no lo toca durante {hold_min} min."
        return f"Listo: {role} = {value}. Queda en el perfil de este contexto.{hold}"

    def release_hold(self):
        auto = self.auto()
        if time.time() >= auto.get("hold_until", 0):
            return "No había ningún ajuste fijado."
        self.set_state("auto", {k: v for k, v in auto.items() if k not in ("hold_until", "hold_ctx")})
        self.log("ajuste manual liberado: el control vuelve a decidir")
        return "Listo: el modo continuo vuelve a decidir."

    def _start_step(self, ctx, problem, role, key, val, before, actor):
        old = self.actual.get(key)
        sid = self.store.x("insert into steps (camera, ts, ctx, problem, actor, param, role, old_value,"
                           " new_value, before, status) values (?,?,?,?,?,?,?,?,?,?,'running')",
                           self.cam.id, time.time(), ctx, problem, actor, key, role, old, str(val),
                           json.dumps(before))
        try:
            self.apply(key, val, f"{actor}:{problem}", sid)
        except isapi.IsapiError as e:
            self.store.x("update steps set status='reverted', ended_ts=?, note=? where id=?",
                         time.time(), f"error al escribir: {e}"[:200], sid)
            raise
        now = time.time()
        self.set_state("step", {"id": sid, "ctx": ctx, "problem": problem, "key": key, "role": role,
                                "old": old, "new": str(val), "at": now, "actor": actor,
                                "warm_until": now + self._stab(role), "before": before})
        self.log(f"PASO {sid} [{ctx}/{problem}] {role}: {old} -> {val} "
                 f"(antes: {before.get('ok')}/{before.get('n')} leidas)")

    def _judge_step(self, step):
        rows = self.store.readings(self.cam.id, since=step["warm_until"], ctx=step["ctx"])
        after = control.summary(rows, self.rules, step["problem"])
        verdict, why = control.judge(step["problem"], step["before"], after, self.rules,
                                     (time.time() - step["at"]) / 60)
        if verdict != "wait":
            self._close_step(step, verdict, why, after)

    def _close_step(self, step, status, why, after=None, write=True):
        if status == "reverted" and write and self.actual.get(step["key"]) not in (None, step["old"]):
            self.apply(step["key"], step["old"], "revertir", step["id"])
        if status == "kept":
            self.read_current(force=True)
            self.store.set_stable(self.cam.id, "ctx:" + step["ctx"], self.current_hash, self._profile_now())
        now = time.time()
        self.store.x("update steps set status=?, ended_ts=?, after=?, note=? where id=?",
                     status, now, json.dumps(after) if after else None, why[:300], step["id"])
        self.set_state("step", None)
        self.set_state("last_change_ts", now)
        self.settle_until = now + self.rules["frenos"]["estabilizacion_s"]
        self.log(f"PASO {step['id']} {'CONSERVADO' if status == 'kept' else 'REVERTIDO'}: {why}")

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
