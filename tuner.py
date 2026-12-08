#!/usr/bin/env python3
"""ANPR tuner: control continuo de la imagen de camaras Hikvision ANPR via ISAPI.

Comandos principales (ver README.md):
  check            prueba credenciales y conexion (1 GET por camara)
  discover         descubrimiento solo lectura (no guarda fotos)
  verify-writes    prueba cambiar y restaurar cada parametro
  run              servicio: lee cada placa, mide y corrige (con --serve, el panel)
  auto             on | off | estado | bitacora | probar <param> <valor>
  simular          pasa las reglas sobre las lecturas guardadas (solo lectura)
  respaldo         lista | crear | restaurar <id> | borrar <id>
  purgar           borra placas y fotos del modo de pruebas anterior (una vez)
  resume / unlock / rollback
"""
import argparse
import base64
import hmac
import queue
import re
import threading
import urllib.parse
import functools
import http.server
import json
import os
import signal
import sys
import time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from anpr_tuner import config as C  # noqa: E402
from anpr_tuner import backups, control, discovery, isapi, report, scenes  # noqa: E402
from anpr_tuner.engine import Agent, overview  # noqa: E402
from anpr_tuner.events import AlertStream  # noqa: E402
from anpr_tuner.store import Store  # noqa: E402

LOG = None


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    if LOG:
        with open(LOG, "a") as f:
            f.write(line + "\n")


def set_local_tz(offset_hours):
    """Hora local del proceso = la de cameras.yaml (la Pi puede estar en UTC).
    Afecta logs, panel y nombres de archivo; el motor ya usa su propia zona."""
    m = int(round(-offset_hours * 60))  # POSIX: positivo al oeste de Greenwich
    os.environ["TZ"] = f"LOC{'-' if m < 0 else ''}{abs(m) // 60}:{abs(m) % 60:02d}"
    time.tzset()


def setup(args):
    global LOG
    s = C.load(args.config)
    set_local_tz(s.utc_offset_hours)
    os.makedirs(s.data_dir, mode=0o700, exist_ok=True)
    LOG = os.path.join(s.data_dir, "tuner.log")
    env = C.read_env(args.env) if os.path.exists(args.env) else {}
    env["__path__"] = args.env
    cams = [c for c in s.cameras if not args.camera or c.id == args.camera]
    if not cams:
        sys.exit(f"camara no encontrada: {args.camera}")
    store = Store(os.path.join(s.data_dir, "tuner.db"))
    return s, env, cams, store


def client_for(s, env, cam):
    d = os.path.join(s.data_dir, cam.id)
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        cr = C.camera_credentials(env, cam)
    except C.ConfigError:
        # sin datos de camara todavia: se cargan desde el panel al iniciar una
        # prueba. Puerto 9 (discard) en loopback: falla rapido y sin efectos.
        cr = {"host": "127.0.0.1:9", "user": "-", "pass": "-", "scheme": "http"}
    return isapi.Client(cr["host"], cr["user"], cr["pass"], cr["scheme"],
                        lock_file=os.path.join(d, "AUTH_LOCK"))


def params_meta(s, cam):
    p = os.path.join(s.data_dir, cam.id, "verified_params.json")
    return json.load(open(p)) if os.path.exists(p) else {}


# ------------------------------------------------------------------ comandos
def cmd_check(a):
    s, env, cams, store = setup(a)
    for cam in cams:
        c = client_for(s, env, cam)
        try:
            r = c.get("/ISAPI/System/deviceInfo")
            if r.status_code == 200:
                root, _ = isapi.parse_xml(r.content)
                info = {t: (isapi.find(root, [t]).text if isapi.find(root, [t]) is not None else None)
                        for t in ("model", "firmwareVersion", "firmwareReleasedDate", "deviceName")}
                log(f"[{cam.id}] OK {info}")
            else:
                log(f"[{cam.id}] deviceInfo -> HTTP {r.status_code}")
        except isapi.IsapiError as e:
            log(f"[{cam.id}] ERROR {e}")


def cmd_discover(a):
    s, env, cams, store = setup(a)
    for cam in cams:
        c = client_for(s, env, cam)
        d, summ, params = discovery.run(c, os.path.join(s.data_dir, cam.id))
        log(f"[{cam.id}] descubrimiento en {d}")
        log(f"[{cam.id}] equipo: {summ['device']}")
        for name, e in summ["probes"].items():
            log(f"   {name:<28} {e['path']:<55} {e['status']}"
                + (f" caps={e.get('caps_status')}" if "caps_status" in e else ""))
        log(f"   respaldo completo: {summ.get('full_backup_status')}  captura: {summ.get('snapshot_status')}")
        # fusiona candidatos con verified_params preservando verificaciones previas
        vp = os.path.join(s.data_dir, cam.id, "verified_params.json")
        old = json.load(open(vp)) if os.path.exists(vp) else {}
        for k, p in params.items():
            if k in old and old[k].get("write_verified") and old[k]["path"] == p["path"]:
                p["write_verified"] = True
                p["verify_note"] = old[k].get("verify_note")
            if k in old and old[k].get("role_override"):
                p["role"] = old[k]["role_override"]
                p["role_override"] = old[k]["role_override"]
        with open(vp, "w") as f:
            json.dump(params, f, indent=1, ensure_ascii=False)
        os.chmod(vp, 0o600)
        roles = sorted({p["role"] for p in params.values() if p.get("role")})
        log(f"[{cam.id}] {len(params)} parametros ajustables reportados por la camara; con rol: {roles}")


def cmd_verify_writes(a):
    s, env, cams, store = setup(a)
    for cam in cams:
        if cam.operating_mode != "auto" and not a.force:
            log(f"[{cam.id}] modo {cam.operating_mode}: verify-writes requiere operating_mode auto")
            continue
        if (store.get_state(cam.id, "auto") or {}).get("on") and not a.force:
            log(f"[{cam.id}] el modo continuo esta encendido: apagarlo antes de verificar")
            continue
        c = client_for(s, env, cam)
        vp = os.path.join(s.data_dir, cam.id, "verified_params.json")
        params = json.load(open(vp))
        keys = a.keys or [k for k, p in params.items() if p.get("role")
                          and (cam.may_change(k) or cam.may_change(p["role"]))]
        journal = os.path.join(s.data_dir, cam.id, discovery.JOURNAL)
        n = discovery.recover(c, params, journal, log)
        if n:
            log(f"[{cam.id}] verificacion anterior interrumpida: {n} valores restaurados")
        log(f"[{cam.id}] verificando escritura/restauracion de {len(keys)} parametros")
        # SIGTERM -> KeyboardInterrupt: los finally restauran antes de salir
        signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
        discovery.verify_writes(c, params, keys, log, journal)
        with open(vp, "w") as f:
            json.dump(params, f, indent=1, ensure_ascii=False)
        ok = [k for k in keys if params[k].get("write_verified")]
        log(f"[{cam.id}] verificados {len(ok)}/{len(keys)}")


def cmd_run(a):
    s, env, cams, store = setup(a)
    end = None
    if a.hours:
        end = time.time() + a.hours * 3600
    if a.until:
        t = datetime.strptime(a.until, "%H:%M")
        now = datetime.now()
        e = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if e <= now:
            e += timedelta(days=1)
        end = e.timestamp()
    agents = []

    def make_agent(cam):
        c = client_for(s, env, cam)
        journal = os.path.join(s.data_dir, cam.id, discovery.JOURNAL)
        if os.path.exists(journal):
            try:
                n = discovery.recover(c, json.load(open(os.path.join(s.data_dir, cam.id, "verified_params.json"))),
                                      journal, log)
                log(f"[{cam.id}] verificacion interrumpida recuperada ({n} valores)")
            except (isapi.IsapiError, OSError, ValueError) as e:
                log(f"[{cam.id}] no se pudo recuperar la verificacion interrumpida: {e}")
        ag = Agent(s, cam, store, c, log)
        if not ag.params and cam.operating_mode != "observation":
            log(f"[{cam.id}] sin parametros verificados: solo mide "
                "(ejecutar discover y verify-writes)")
        if not os.path.exists(os.path.join(s.data_dir, cam.id, "verified_params.json")):
            threading.Thread(target=_auto_discover, args=(s, env, cam), daemon=True).start()
        # el stream usa su propio cliente (conexion larga independiente)
        sc = client_for(s, env, cam)
        ag.stream = AlertStream(sc, os.path.join(s.data_dir, cam.id, "raw_events"), ag.on_event,
                                ag.log, on_detect=ag.on_detect)
        ag.stream.start()
        agents.append(ag)
        return ag

    for cam in cams:
        make_agent(cam)
    removals = queue.Queue()

    def remove_camera(cam):
        """Deja la camara como estaba antes del servicio, la saca del motor y de
        cameras.yaml, quita sus credenciales y archiva su carpeta de datos."""
        ag = next(x for x in agents if x.cam is cam)
        text = C.remove_camera_text(a.config, cam.id)  # valida antes de tocar nada
        warn = ""
        try:
            if ag.auto_on():
                ag.turn_off("camara eliminada")
        except Exception as e:
            warn = f" No se pudo dejar la cámara en su configuración original ({e})."
            log(f"[{cam.id}] al eliminar: {e}")
        ag.stream.stop()
        agents.remove(ag)
        cams.remove(cam)
        C.write_camera_text(a.config, text)
        C.write_env(a.env, {f"{cam.env_prefix}_{k}": None for k in ("HOST", "USER", "PASS", "SCHEME")})
        src = os.path.join(s.data_dir, cam.id)
        arch = ""
        if os.path.isdir(src):
            dst_dir = os.path.join(s.data_dir, "_eliminadas")
            os.makedirs(dst_dir, mode=0o700, exist_ok=True)
            arch = os.path.join(dst_dir, f"{cam.id}-{time.strftime('%Y%m%d-%H%M%S')}")
            os.rename(src, arch)
        store.delete_camera(cam.id)
        log(f"[{cam.id}] camara eliminada desde el panel; datos archivados en {arch or '-'}")
        return (f"Cámara «{cam.location or cam.id}» eliminada. Sus respaldos quedaron "
                f"archivados en la Pi ({os.path.relpath(arch, s.data_dir) if arch else 'sin datos'})." + warn)
    wake = threading.Event()
    if a.serve:
        srv = start_panel(s, env, store, cams, a.bind, a.port, agents)
        wake = srv.wake

        def add_camera(cam):
            """Camara agregada desde el panel: entra al motor sin reiniciar."""
            nonlocal env
            env = C.read_env(a.env)
            env["__path__"] = a.env
            cams.append(cam)
            make_agent(cam)
            log(f"[{cam.id}] camara agregada desde el panel")
        srv.add_camera, srv.config_path = add_camera, a.config

        def request_removal(cam):
            """Desde el hilo del panel: lo ejecuta el ciclo del motor (un solo
            hilo escribe en la camara). Espera el resultado."""
            done, box = threading.Event(), {}
            removals.put((cam, done, box))
            wake.set()
            if not done.wait(180):
                return False, "El motor no respondió; revisar el log"
            return box["ok"], box["text"]
        srv.remove_camera = request_removal
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    log(f"motor iniciado ({len(agents)} camaras)" + (f", hasta {datetime.fromtimestamp(end):%Y-%m-%d %H:%M}" if end else ""))
    while not stop["flag"] and (end is None or time.time() < end):
        for ag in list(agents):
            ag.wake = wake  # cada pasada nueva despierta el ciclo: se decide en el acto
            try:
                ag.tick()
            except Exception as e:
                log(f"[{ag.cam.id}] error en tick: {type(e).__name__}: {e}")
        while not removals.empty():  # camaras eliminadas desde el panel
            cam, done, box = removals.get()
            try:
                box["text"] = remove_camera(cam)
                box["ok"] = True
            except Exception as e:
                box["ok"], box["text"] = False, f"No se pudo eliminar: {e}"
                log(f"[{cam.id}] error al eliminar: {type(e).__name__}: {e}")
            done.set()
        wake.wait(15)  # un pedido del panel lo despierta antes
        wake.clear()
    log("deteniendo: las camaras con modo continuo vuelven a su configuracion original")
    for ag in agents:
        try:
            ag.shutdown()
        except Exception as e:
            log(f"[{ag.cam.id}] error al cerrar: {e}")
        ag.stream.stop()
    log("motor detenido")


def _auto_discover(s, env, cam):
    """Descubrimiento (solo lectura) en cuanto la camara responda, para guardar
    el respaldo inicial cuanto antes. No verifica escrituras: eso es manual."""
    c = client_for(s, env, cam)
    while True:
        try:
            r = c.get("/ISAPI/System/deviceInfo", timeout=(3, 5))
            if r.status_code == 200:
                d, summ, params = discovery.run(c, os.path.join(s.data_dir, cam.id))
                vp = os.path.join(s.data_dir, cam.id, "verified_params.json")
                with open(vp, "w") as f:
                    json.dump(params, f, indent=1, ensure_ascii=False)
                os.chmod(vp, 0o600)
                log(f"[{cam.id}] camara en linea; descubrimiento automatico en {d}: "
                    f"{summ['device']} ({len(params)} parametros candidatos, sin verificar)")
                return
            log(f"[{cam.id}] deviceInfo -> HTTP {r.status_code}; descubrimiento automatico detenido")
            return
        except isapi.AuthLockout as e:
            log(f"[{cam.id}] {e}")
            return
        except isapi.IsapiError:
            time.sleep(120)


STATIC = os.path.join(HERE, "anpr_tuner", "static")


class PanelHandler(http.server.BaseHTTPRequestHandler):
    """Panel con autenticacion basica opcional. Solo sirve la pagina (generada
    en cada request), el estado de los pedidos y el logo. Nunca tuner.db, XML
    de la camara, respaldos ni el log."""
    server_version = "anpr-tuner"
    sys_version = ""

    def __init__(self, *a, directory=None, **kw):
        self.directory = directory
        super().__init__(*a, **kw)

    def _authorized(self):
        if not self.server.expected:
            return True  # panel sin login (PANEL_USER/PANEL_PASS vacios en .env)
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            got = base64.b64decode(h[6:]).decode()
        except Exception:
            return False
        return hmac.compare_digest(got.encode(), self.server.expected.encode())

    def _deny(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="anpr-tuner"')
        self.end_headers()

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._authorized():
            return self._deny()
        path, _, query = self.path.partition("?")
        if path == "/":
            q = urllib.parse.parse_qs(query)
            try:
                sel = (q.get("camara") or [None])[0]
                return self._send(200, self.server.render(sel), "text/html; charset=utf-8")
            except Exception as e:
                log(f"error generando panel: {type(e).__name__}: {e}")
                return self._send(500, "error generando el panel")
        if path == "/api/estado":
            cam_id = (urllib.parse.parse_qs(query).get("camara") or [""])[0]
            cam = next((c for c in self.server.cams if c.id == cam_id), None)
            if cam is None:
                return self._send(404, "camara desconocida")
            st = self.server.store
            pending = any(st.get_state(cam.id, k) for k in ("backup_request", "auto_request",
                                                            "verify_request"))
            results = [r for r in (st.get_state(cam.id, "backup_result"),
                                   st.get_state(cam.id, "auto_result"),
                                   st.get_state(cam.id, "verify_result")) if r]
            last = max(results, key=lambda r: r["at"]) if results else None
            body = {"pending": pending,
                    "last": {k: last[k] for k in ("at", "ok", "text")} if last else None}
            return self._send(200, json.dumps(body), "application/json")
        if path == "/api/captura":
            # foto del momento para el ajuste manual: se pide a la camara y no se guarda
            q = urllib.parse.parse_qs(query)
            data = self.server.snapshot((q.get("camara") or [""])[0], live=bool(q.get("vivo")))
            if not data:
                return self._send(502, "sin imagen")
            return self._send(200, data, "image/jpeg")
        if path == "/api/placa":
            # miniatura de una de las ultimas pasadas: vive solo en memoria
            q = urllib.parse.parse_qs(query)
            try:
                data = self.server.thumb((q.get("camara") or [""])[0], int((q.get("n") or ["0"])[0]))
            except ValueError:
                data = None
            if not data:
                return self._send(404, "no encontrado")
            return self._send(200, data, "image/jpeg")
        if path == "/static/aditum-logo.png":
            with open(os.path.join(STATIC, "aditum-logo.png"), "rb") as f:
                return self._send(200, f.read(), "image/png")
        return self._send(404, "no encontrado")

    def do_POST(self):
        if not self._authorized():
            return self._deny()
        # cabecera propia: un formulario de otro sitio no puede enviarla (CSRF)
        if self.headers.get("X-Requested-With") != "anpr-tuner":
            return self._send(403, "falta cabecera")
        path, _, query = self.path.partition("?")
        if path == "/api/camara/agregar":
            return self._add_camera()
        cam_id = (urllib.parse.parse_qs(query).get("camara") or [""])[0]
        cam = next((c for c in self.server.cams if c.id == cam_id), None)
        if cam is None:
            return self._send(404, "camara desconocida")
        store = self.server.store
        auto_on = bool((store.get_state(cam.id, "auto") or {}).get("on"))
        if path == "/api/camara/renombrar":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                name = str(json.loads(self.rfile.read(min(n, 4096)) or b"{}").get("name") or "")
            except ValueError:
                return self._send(400, "Datos invalidos")
            if not getattr(self.server, "config_path", None):
                return self._send(409, "Solo disponible con el motor corriendo")
            with self.server.add_lock:
                try:
                    text = C.rename_camera_text(self.server.config_path, cam.id, name)
                except (C.ConfigError, OSError) as e:
                    return self._send(400, str(e))
                C.write_camera_text(self.server.config_path, text)
                cam.location = " ".join(name.split())[:80]
            log(f"[{cam.id}] nombre cambiado desde el panel")
            return self._send(200, "ok")
        if path == "/api/camara/eliminar":
            if not getattr(self.server, "remove_camera", None):
                return self._send(409, "Solo disponible con el motor corriendo")
            if len(self.server.cams) < 2:
                return self._send(409, "Debe quedar al menos una cámara")
            with self.server.add_lock:
                ok, text = self.server.remove_camera(cam)
            return self._send(200 if ok else 409, text)
        if path == "/api/camara/verificar":
            if store.get_state(cam.id, "verify_request"):
                return self._send(409, "Ya hay una verificación en curso")
            if auto_on:
                return self._send(409, "El modo continuo está encendido: apagarlo antes")
            if cam.operating_mode != "auto":
                return self._send(409, "La cámara está en modo observación (cameras.yaml)")
            if not os.path.exists(os.path.join(self.directory, cam.id, "verified_params.json")):
                return self._send(409, "Todavía no se leyó la cámara: revisar que esté en línea y "
                                       "esperar unos minutos")
            store.set_state(cam.id, "verify_request", {"at": time.time()})
            log(f"[{cam.id}] pedido de verificacion de parametros desde el panel")
            self.server.wake.set()
            return self._send(200, "Pedido enviado")
        if path == "/api/camara/conectar":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
            except ValueError:
                return self._send(400, "Datos invalidos")
            ok, text = self.server.connect_camera(cam, body)  # una sola consulta
            return self._send(200 if ok else 400, f"Conectado a {text}." if ok else text)
        if path == "/api/camara/ajustar":
            q = urllib.parse.parse_qs(query)
            key, value = (q.get("key") or [""])[0], (q.get("value") or [""])[0].strip()
            if not auto_on:
                return self._send(409, "Encender primero el modo continuo: así la cámara queda respaldada")
            if store.get_state(cam.id, "auto_request"):
                return self._send(409, "Ya hay un pedido en curso")
            if not key or not value or len(key) > 200 or len(value) > 40:
                return self._send(400, "Falta el parámetro o el valor")
            from anpr_tuner.engine import HOLD_MINUTES
            hold = (q.get("mantener") or ["0"])[0]
            if not hold.isdigit() or int(hold) not in HOLD_MINUTES:
                return self._send(400, "Tiempo para mantener el ajuste no válido")
            store.set_state(cam.id, "auto_request", {"action": "set", "key": key, "value": value,
                                                     "hold": int(hold), "at": time.time()})
            log(f"[{cam.id}] pedido desde el panel: ajuste manual {key} = {value} (mantener {hold} min)")
            self.server.wake.set()
            return self._send(200, "Pedido enviado")
        if path == "/api/camara/liberar":
            if not auto_on:
                return self._send(409, "El modo continuo no está encendido")
            if store.get_state(cam.id, "auto_request"):
                return self._send(409, "Ya hay un pedido en curso")
            store.set_state(cam.id, "auto_request", {"action": "release", "at": time.time()})
            log(f"[{cam.id}] pedido desde el panel: liberar el ajuste manual")
            self.server.wake.set()
            return self._send(200, "Pedido enviado")
        if path in ("/api/auto/encender", "/api/auto/apagar"):
            on = path.endswith("encender")
            if store.get_state(cam.id, "auto_request"):
                return self._send(409, "Ya hay un pedido en curso")
            if on == auto_on:
                return self._send(409, "El modo continuo ya está " + ("encendido" if on else "apagado"))
            if on and cam.operating_mode != "auto":
                return self._send(409, "La cámara está en modo observación (cameras.yaml)")
            if on and store.get_state(cam.id, "backup_request"):
                return self._send(409, "Hay un respaldo en curso")
            store.set_state(cam.id, "auto_request", {"action": "on" if on else "off", "at": time.time()})
            log(f"[{cam.id}] pedido desde el panel: modo continuo {'encender' if on else 'apagar'}")
            self.server.wake.set()
            return self._send(200, "Pedido enviado")
        if path == "/api/respaldo/borrar":
            bid = (urllib.parse.parse_qs(query).get("id") or [""])[0]
            pend = store.get_state(cam.id, "backup_request") or {}
            if pend.get("id") == bid:
                return self._send(409, "Ese respaldo se está restaurando")
            if auto_on and (store.get_state(cam.id, "auto") or {}).get("backup") == bid:
                return self._send(409, "Es el respaldo del modo continuo: apagarlo antes")
            try:
                backups.delete(os.path.join(self.directory, cam.id), bid)
            except scenes.SceneError as e:
                return self._send(404, str(e))
            log(f"[{cam.id}] respaldo {bid} borrado desde el panel")
            return self._send(200, "Respaldo borrado")
        if path in ("/api/respaldo/crear", "/api/respaldo/restaurar"):
            if store.get_state(cam.id, "backup_request"):
                return self._send(409, "Ya hay un pedido en curso")
            if auto_on or store.get_state(cam.id, "auto_request"):
                return self._send(409, "El modo continuo está encendido: apagarlo antes")
            req = {"action": "create" if path.endswith("crear") else "restore", "at": time.time()}
            if req["action"] == "restore":
                bid = (urllib.parse.parse_qs(query).get("id") or [""])[0]
                if not backups.ID_RE.match(bid) or not any(
                        b["id"] == bid for b in backups.list_backups(os.path.join(self.directory, cam.id))):
                    return self._send(404, "Respaldo desconocido")
                req["id"] = bid
            store.set_state(cam.id, "backup_request", req)
            log(f"[{cam.id}] pedido de respaldo desde el panel: {req['action']} {req.get('id', '')}")
            self.server.wake.set()
            return self._send(200, "Pedido enviado")
        return self._send(404, "no encontrado")

    def _add_camera(self):
        srv = self.server
        if not getattr(srv, "add_camera", None):
            return self._send(409, "Solo disponible con el motor corriendo (tuner.py run --serve)")
        if len(srv.cams) >= 4:
            return self._send(409, "Máximo 4 cámaras por equipo")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
        except ValueError:
            return self._send(400, "Datos invalidos")
        name = str(body.get("name") or "").strip()
        cid = C.slug(name)
        with srv.add_lock:
            try:
                text = C.add_camera_text(srv.config_path, cid, name)
                cam = next(c for c in C.load_text(text, srv.config_path).cameras if c.id == cid)
            except (C.ConfigError, OSError, KeyError, ValueError) as e:
                return self._send(400, str(e))
            ok, info = srv.connect_camera(cam, body)  # una sola consulta; guarda en .env
            if not ok:
                return self._send(400, info)
            C.write_camera_text(srv.config_path, text)
            srv.add_camera(cam)
        srv.wake.set()
        return self._send(200, json.dumps({"id": cid, "text": (
            f"Cámara «{name}» agregada ({info}). Se está leyendo su configuración; "
            f"después hay que verificar sus parámetros.")}), "application/json")

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def log_message(self, fmt, *args):
        pass  # sin registro de accesos


def start_panel(s, env, store, cams, bind, port, agents=None):
    user, pw = env.get("PANEL_USER"), env.get("PANEL_PASS")
    if (user or pw) and (not user or not pw or len(pw) < 8):
        raise C.ConfigError("PANEL_USER y PANEL_PASS: ambos vacios (sin login) o ambos definidos (>=8 caracteres)")
    h = functools.partial(PanelHandler, directory=s.data_dir)
    srv = http.server.ThreadingHTTPServer((bind, port), h)
    srv.expected = f"{user}:{pw}" if user else None
    srv.store, srv.cams = store, cams
    srv.wake = threading.Event()  # despierta el ciclo del motor ante un pedido
    srv.add_lock = threading.Lock()

    env_path = env.get("__path__")

    def current_env():
        try:
            return C.read_env(env_path) if env_path else env
        except C.ConfigError:
            return {}

    rules = control.load_rules()

    def render(sel=None):
        e = current_env()
        meta = []
        for c in cams:
            ag = next((x for x in agents or [] if x.cam is c), None)
            st = {"connected": bool(ag and ag.stream and ag.stream.connected), "n_cams": len(cams),
                  "host": e.get(f"{c.env_prefix}_HOST"), "user": e.get(f"{c.env_prefix}_USER"),
                  "has_pass": bool(e.get(f"{c.env_prefix}_PASS")),
                  "recent": [{k: v for k, v in r.items() if k != "jpeg"} | {"img": bool(r["jpeg"])}
                             for r in reversed(list(ag.recent))] if ag else []}
            meta.append((c, params_meta(s, c), st))
        return report.render(store, meta, sel, rules)
    srv.render = render

    def thumb(cam_id, rid):
        ag = next((x for x in agents or [] if x.cam.id == cam_id), None)
        return ag.thumb(rid) if ag else None
    srv.thumb = thumb

    snaps, snap_clients, snap_lock = {}, {}, threading.Lock()

    def snapshot(cam_id, live=False):
        """Foto actual de la camara, reducida, solo en memoria. Cliente propio
        (no comparte sesion con el motor), reutilizado mientras no cambien las
        credenciales. Normal: una consulta cada 3 s como mucho; "en vivo" (hasta
        4 cuadros por segundo desde el panel): una cada 0.2 s y mas chica (672 px:
        el JPEG se decodifica ya reducido a 1/4, ~80 ms en la Pi)."""
        from anpr_tuner import quality
        cam = next((c for c in cams if c.id == cam_id), None)
        if cam is None:
            return None
        with snap_lock:
            at, data, was_live = snaps.get(cam_id, (0, None, False))
            if time.time() - at < (0.2 if live else 3) and (was_live == live or live):
                return data
            data = None
            try:
                e = current_env()
                sig = tuple(e.get(f"{cam.env_prefix}_{k}") for k in ("HOST", "USER", "PASS", "SCHEME"))
                if snap_clients.get(cam_id, (None,))[0] != sig:
                    snap_clients[cam_id] = (sig, client_for(s, e, cam))
                r = snap_clients[cam_id][1].get(discovery.SNAPSHOT, timeout=(3, 8))
                if r.status_code == 200 and r.content[:3] == b"\xff\xd8\xff":
                    data = quality.thumb(r.content, width=672 if live else 1280)
            except Exception:
                snap_clients.pop(cam_id, None)
            snaps[cam_id] = (time.time(), data, live)
            return data
    srv.snapshot = snapshot

    def connect_camera(cam, body):
        """Prueba IP/credenciales con UNA consulta y, si responden, las guarda y
        las aplica al motor. Devuelve (ok, texto)."""
        e = current_env()
        host = str(body.get("host") or "").strip()
        user = str(body.get("user") or "").strip()
        pw = str(body.get("password") or "") or e.get(f"{cam.env_prefix}_PASS") or ""
        if not C.HOST_RE.match(host) or not user or not pw or len(user) > 64 or len(pw) > 128:
            return False, "Completar IP, usuario y contrasena validos"
        scheme = e.get(f"{cam.env_prefix}_SCHEME") or "http"
        test = isapi.Client(host, user, pw, scheme, timeout=(4, 8))
        try:
            r = test.get("/ISAPI/System/deviceInfo")
        except isapi.IsapiError:
            return False, f"La camara no responde en {host}. Revisar IP, cable o que este encendida."
        if r.status_code == 401:
            return False, ("Usuario o contrasena incorrectos. Ojo: la camara bloquea el usuario "
                           "despues de varios intentos fallidos.")
        if r.status_code != 200:
            return False, f"La camara respondio HTTP {r.status_code}"
        try:
            root, _ = isapi.parse_xml(r.content)
            model = (isapi.find(root, ["model"]).text or "").strip()
            fw = (isapi.find(root, ["firmwareVersion"]).text or "").strip()
        except Exception:
            model, fw = "camara Hikvision", ""
        if env_path:
            C.write_env(env_path, {f"{cam.env_prefix}_HOST": host, f"{cam.env_prefix}_USER": user,
                                   f"{cam.env_prefix}_PASS": pw, f"{cam.env_prefix}_SCHEME": scheme})
        lock = os.path.join(s.data_dir, cam.id, "AUTH_LOCK")
        if os.path.exists(lock):
            os.remove(lock)
        for ag in agents or []:
            if ag.cam is cam:
                ag.client.set_credentials(host, user, pw, scheme)
                if ag.stream:
                    ag.stream.client.set_credentials(host, user, pw, scheme)
                store.set_state(cam.id, "suspended", None)
                if not os.path.exists(os.path.join(s.data_dir, cam.id, "verified_params.json")):
                    threading.Thread(target=_auto_discover, args=(s, current_env(), cam),
                                     daemon=True).start()
        log(f"[{cam.id}] camara configurada desde el panel: {host} ({model} {fw})")
        return True, f"{model} {fw}".strip()
    srv.connect_camera = connect_camera
    if user:
        log(f"panel en http://{bind}:{port}/ (usuario {user})")
    else:
        log(f"panel en http://{bind}:{port}/ SIN login: no exponerlo fuera de esta red")
    return srv


def cmd_serve(a):
    s, env, cams, store = setup(a)
    start_panel(s, env, store, cams, a.bind, a.port).serve_forever()


def print_overview(store, cam, rules):
    ov = overview(store, cam.id, rules)
    auto = ov["auto"]
    print(f"== {cam.id} ({cam.location}) modo {cam.operating_mode}; continuo "
          f"{'ENCENDIDO' if auto.get('on') else 'apagado'}; contexto {ov['ctx']}")
    if ov["suspended"]:
        print(f"   SUSPENDIDO: {ov['suspended'].get('reason')}")
    if auto.get("freeze_until", 0) > time.time():
        print(f"   congelado hasta {datetime.fromtimestamp(auto['freeze_until']):%H:%M}: {auto.get('freeze_reason')}")
    st = ov["step"]
    if st:
        print(f"   paso {st['id']} en evaluacion [{st['ctx']}/{st['problem']}] {st['role']}: {st['old']} -> {st['new']}")
    d = ov["steps_day"]
    print(f"   pasos en 24 h: {d['n']} (conservados {d['kept']}, revertidos {d['reverted']})")
    tipos = store.q("select json_extract(metrics, '$.vt') vt, count(*) n, sum(format_ok and not suspect) ok,"
                    " max(ignored is not null and ignored like 'tipo %') ign from readings where camera=?"
                    " and ts>=? and (ignored is null or ignored like 'tipo %') group by vt order by n desc",
                    cam.id, time.time() - 86400)
    if any(t["vt"] for t in tipos):
        print("   tipos 24 h: " + ", ".join(f"{t['vt'] or 'sin tipo'} {t['ok']}/{t['n']}"
                                          f"{' (no cuenta)' if t['ign'] else ''}" for t in tipos))
    fmt = lambda x: "sin datos" if not x["n"] else (
        f"{x['ok']}/{x['n']} = {x['rate']:.0%}, quemada {x['quemada']:.0%}, oscura {x['oscura']:.0%}, "
        f"brillo {x.get('mean', '-')}, contraste {x.get('contrast', '-')}")
    for ctx, c in ov["contexts"].items():
        print(f"   {ctx}: ultimas 20: {fmt(c['last'])}")
        print(f"   {' ' * len(ctx)}  24 h: {fmt(c['day'])}")
        print(f"   {' ' * len(ctx)}  con la base (14 d): {fmt(c['base'])}")
        if c["profile"]:
            meta = params_meta_cache.get(cam.id, {})
            vals = ", ".join(f"{meta.get(k, {}).get('role') or k.split(':')[-1]}={v}"
                             for k, v in sorted(c["profile"].items()) if meta.get(k, {}).get("role"))
            print(f"   {' ' * len(ctx)}  perfil {c['hash']}{' (= base)' if c['hash'] == c['base_hash'] else ''}: {vals}")


params_meta_cache = {}


def cmd_status(a):
    s, env, cams, store = setup(a)
    rules = control.load_rules()
    for cam in cams:
        params_meta_cache[cam.id] = params_meta(s, cam)
        print_overview(store, cam, rules)


def print_steps(store, cam, limit):
    for r in reversed(store.q("select * from steps where camera=? order by id desc limit ?", cam.id, limit)):
        b = json.loads(r["before"] or "{}")
        af = json.loads(r["after"] or "{}")
        res = {"kept": "CONSERVADO", "reverted": "revertido", "running": "en evaluacion"}.get(r["status"], r["status"])
        print(f"   {datetime.fromtimestamp(r['ts']):%d/%m %H:%M} #{r['id']} [{r['ctx']}/{r['problem']}/{r['actor']}] "
              f"{r['role']}: {r['old_value']} -> {r['new_value']}  {res}"
              f"  antes {b.get('ok')}/{b.get('n')} despues {af.get('ok', '-')}/{af.get('n', '-')}"
              f"  {r['note'] or ''}")


def cmd_auto(a):
    """on/off/probar los ejecuta el motor en su ciclo (un solo proceso escribe
    en la camara): aqui se deja el pedido y se espera. estado y bitacora leen."""
    s, env, cams, store = setup(a)
    rules = control.load_rules()
    for cam in cams:
        params_meta_cache[cam.id] = params_meta(s, cam)
        if a.accion == "estado":
            print_overview(store, cam, rules)
            continue
        if a.accion == "bitacora":
            print(f"== {cam.id}")
            print_steps(store, cam, a.n)
            continue
        if a.accion == "probar":
            if len(a.args) != 2 or not a.camera:
                sys.exit("uso: tuner.py --camera <id> auto probar <param o rol> <valor>")
            req = {"action": "try", "key": a.args[0], "value": a.args[1], "at": time.time()}
        else:
            req = {"action": a.accion, "at": time.time()}
        print(f"{cam.id}: ", end="")
        wait_request(store, cam, "auto_request", "auto_result", req)


def cmd_simular(a):
    """Solo lectura: que problemas habrian detectado las reglas actuales en las
    lecturas guardadas. Sirve para calibrar umbrales antes de dejarlas actuar."""
    s, env, cams, store = setup(a)
    rules = control.load_rules()
    since = time.time() - a.dias * 86400
    for cam in cams:
        print(f"== {cam.id}")
        for ctx in control.CONTEXTS:
            rows = store.readings(cam.id, since=since, ctx=ctx)
            if not rows:
                print(f"   {ctx}: sin lecturas")
                continue
            sm = control.summary(rows, rules)
            print(f"   {ctx}: {sm['n']} lecturas, leidas {sm['rate']:.0%}, quemada {sm['quemada']:.0%}, "
                  f"oscura {sm['oscura']:.0%}, brillo {sm.get('mean')}, contraste {sm.get('contrast')}")
            hits, start, cfg = {}, 0, None
            for i, r in enumerate(rows):
                if r["config_hash"] != cfg or (i and r["ts"] - rows[i - 1]["ts"] > 7200):
                    cfg, start = r["config_hash"], i  # otra config o un hueco: ventana nueva
                prob, _ = control.assess(rows[start:i + 1], rules)
                if prob:
                    hits[prob] = hits.get(prob, 0) + 1
                    start = i + 1  # como si se hubiera actuado: la ventana empieza de nuevo
            print(f"      las reglas habrian actuado: {hits or 'nunca'}")


def cmd_purgar(a):
    """Una sola vez: pasa los numeros de la tabla events (modo de pruebas) a
    readings y borra todo lo que tenia texto de placa o fotos."""
    import shutil
    import sqlite3
    s, env, cams, store = setup(a)
    rules = control.load_rules()
    if not a.si and input("Se borran las placas y fotos guardadas (no se puede deshacer). "
                          "Escribir PURGAR: ").strip() != "PURGAR":
        print("cancelado")
        return
    n = 0
    if store.has_table("events"):
        for r in store.q("select camera, ts, config_hash, plate<>'' rd, format_ok, metrics, diag, ignored"
                         " from events order by ts"):
            m = json.loads(r["metrics"] or "{}")
            store.add_reading(r["camera"], r["ts"], control.context_of(m, rules), r["config_hash"],
                              r["rd"], r["format_ok"], 0, m, r["diag"], r["ignored"])
            n += 1
    for t in ("events", "experiments", "sessions", "best_reads"):
        store.x(f"drop table if exists {t}")
    for key in ("experiment", "paused_experiments", "proposal", "frozen", "applied_window", "scene_plan",
                "scene_backup", "scene_request", "scene_result", "scene_info", "low_traffic"):
        store.x("delete from state where key=?", key)
    store.x("delete from stable where window not like 'ctx:%' and window not like 'base:%'"
            " and window<>'__default__'")
    try:
        store.db.execute("pragma wal_checkpoint(truncate)")
        store.db.execute("vacuum")
    except sqlite3.Error as e:
        log(f"vacuum: {e}")
    files = 0
    for root in [os.path.join(s.data_dir, c.id) for c in s.cameras] + [
            os.path.join(s.data_dir, "_eliminadas", d) for d in (
                os.listdir(os.path.join(s.data_dir, "_eliminadas"))
                if os.path.isdir(os.path.join(s.data_dir, "_eliminadas")) else [])]:
        for sub in ("captures", "snapshots", "respaldo_escenas"):
            d = os.path.join(root, sub)
            if os.path.isdir(d):
                files += sum(len(f) for _, _, f in os.walk(d))
                shutil.rmtree(d)
        raw = os.path.join(root, "raw_events")
        if os.path.isdir(raw):
            for fn in os.listdir(raw):
                if fn != "partes.log":
                    os.remove(os.path.join(raw, fn))
                    files += 1
        disc = os.path.join(root, "discovery")
        if os.path.isdir(disc):
            for dp, _, fns in os.walk(disc):
                for fn in fns:
                    if fn.endswith(".jpg"):
                        os.remove(os.path.join(dp, fn))
                        files += 1
    panel = os.path.join(s.data_dir, "panel.html")
    if os.path.exists(panel):
        os.remove(panel)
    log(f"purga: {n} lecturas pasadas a numeros; {files} archivos con placas o fotos borrados")


def cmd_resume(a):
    s, env, cams, store = setup(a)
    for cam in cams:
        store.set_state(cam.id, "suspended", None)
        log(f"[{cam.id}] suspension levantada")


def cmd_unlock(a):
    s, env, cams, store = setup(a)
    for cam in cams:
        p = os.path.join(s.data_dir, cam.id, "AUTH_LOCK")
        if os.path.exists(p):
            os.remove(p)
            log(f"[{cam.id}] candado de autenticacion eliminado")


def cmd_rollback(a):
    """Emergencia con el motor DETENIDO: devuelve la camara al respaldo tomado
    al encender el modo continuo y lo deja apagado."""
    s, env, cams, store = setup(a)
    for cam in cams:
        ag = Agent(s, cam, store, client_for(s, env, cam), log)
        try:
            ag.read_current()
            print(f"{cam.id}: {ag.turn_off('rollback manual')}")
        except (isapi.IsapiError, scenes.SceneError) as e:
            print(f"{cam.id}: ERROR {e}")


def wait_request(store, cam, key_req, key_res, req):
    store.set_state(cam.id, key_req, req)
    print("pedido enviado al motor; esperando...")
    for _ in range(180):
        res = store.get_state(cam.id, key_res)
        if res and res.get("req_at") == req["at"]:
            print(("OK: " if res["ok"] else "ERROR: ") + res["text"])
            return
        time.sleep(1)
    cur = store.get_state(cam.id, key_req)
    if cur and cur.get("at") == req["at"] and not cur.get("running"):
        store.set_state(cam.id, key_req, None)
        print("el motor no respondio (no esta corriendo?): pedido cancelado. "
              "Iniciar 'tuner.py run' y repetir.")
    else:
        print("el motor sigue trabajando: revisar el log")


def cmd_respaldo(a):
    """Respaldos manuales: lista (solo lectura), crear y restaurar (los ejecuta el motor)."""
    s, env, cams, store = setup(a)
    for cam in cams:
        if a.accion == "lista":
            for b in backups.list_backups(os.path.join(s.data_dir, cam.id)):
                print(f"   {b['id']}  escena activa {b['active_scene']}, horario {b['schedule_mode']}, "
                      f"{len(b['scenes'])} escenas {b.get('note') or ''}")
            continue
        if a.accion == "borrar":
            if not a.id:
                sys.exit("falta el id del respaldo (ver 'tuner.py respaldo lista')")
            if input(f"Escribir BORRAR para eliminar el respaldo {a.id}: ").strip() != "BORRAR":
                print("cancelado")
                continue
            backups.delete(os.path.join(s.data_dir, cam.id), a.id)
            log(f"[{cam.id}] respaldo {a.id} borrado")
            continue
        req = {"action": "create" if a.accion == "crear" else "restore", "at": time.time()}
        if req["action"] == "restore":
            if not a.id:
                sys.exit("falta el id del respaldo (ver 'tuner.py respaldo lista')")
            if input(f"Escribir RESTAURAR para volver la camara al respaldo {a.id}: ").strip() != "RESTAURAR":
                print("cancelado")
                continue
            req["id"] = a.id
        wait_request(store, cam, "backup_request", "backup_result", req)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(HERE, "cameras.yaml"))
    ap.add_argument("--env", default=os.path.join(HERE, ".env"))
    ap.add_argument("--camera")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("check").set_defaults(f=cmd_check)
    sp.add_parser("discover").set_defaults(f=cmd_discover)
    p = sp.add_parser("verify-writes")
    p.add_argument("keys", nargs="*")
    p.add_argument("--force", action="store_true")
    p.set_defaults(f=cmd_verify_writes)
    p = sp.add_parser("run")
    p.add_argument("--hours", type=float)
    p.add_argument("--until", help="HH:MM hora local de fin")
    p.add_argument("--serve", action="store_true", help="publicar tambien el panel")
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8090)
    p.set_defaults(f=cmd_run)
    p = sp.add_parser("serve")
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8090)
    p.set_defaults(f=cmd_serve)
    sp.add_parser("status").set_defaults(f=cmd_status)
    p = sp.add_parser("auto")
    p.add_argument("accion", choices=["on", "off", "estado", "bitacora", "probar"])
    p.add_argument("args", nargs="*", help="probar: <param o rol> <valor>")
    p.add_argument("-n", type=int, default=30, help="bitacora: cuantos pasos")
    p.set_defaults(f=cmd_auto)
    p = sp.add_parser("simular")
    p.add_argument("--dias", type=float, default=14)
    p.set_defaults(f=cmd_simular)
    p = sp.add_parser("purgar")
    p.add_argument("--si", action="store_true", help="no pedir confirmacion")
    p.set_defaults(f=cmd_purgar)
    sp.add_parser("resume").set_defaults(f=cmd_resume)
    sp.add_parser("unlock").set_defaults(f=cmd_unlock)
    sp.add_parser("rollback").set_defaults(f=cmd_rollback)
    p = sp.add_parser("respaldo")
    p.add_argument("accion", choices=["lista", "crear", "restaurar", "borrar"])
    p.add_argument("id", nargs="?")
    p.set_defaults(f=cmd_respaldo)
    a = ap.parse_args()
    try:
        a.f(a)
    except (C.ConfigError, control.RulesError) as e:
        sys.exit(f"config: {e}")


if __name__ == "__main__":
    main()
