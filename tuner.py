#!/usr/bin/env python3
"""ANPR tuner: optimizacion de imagen de camaras Hikvision ANPR via ISAPI.

Comandos principales (ver README.md):
  check            prueba credenciales y conexion (1 GET por camara)
  discover         descubrimiento solo lectura + respaldo de configuracion
  verify-writes    prueba cambiar y restaurar cada parametro (puesta en marcha)
  run              motor continuo (eventos + experimentos en ventanas)
  report / serve   panel HTML local
  status           resumen por consola
  validate         marcar una lectura como correcta/incorrecta (validacion humana)
  approve/reject   modo supervisado
  finalize         congela las configuraciones ganadoras (aprobacion humana)
  escenas          plan | aplicar | revertir el horario de escenas de la camara
  respaldo         lista | crear | restaurar <id> | borrar <id>: respaldos manuales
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
from anpr_tuner import backups, discovery, isapi, report, scenes  # noqa: E402
from anpr_tuner.engine import DEFAULT_WINDOW, Agent, session_hours  # noqa: E402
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
        log(f"   respaldo completo: {summ.get('full_backup_status')}  snapshot: {summ.get('snapshot_status')}")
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
        if cam.operating_mode not in ("commissioning", "supervised") and not a.force:
            log(f"[{cam.id}] modo {cam.operating_mode}: verify-writes requiere commissioning/supervised")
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
            log(f"[{cam.id}] sin parametros verificados: corre solo en observacion "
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
        """Deja la camara en su configuracion inicial, la saca del motor y de
        cameras.yaml, quita sus credenciales y archiva su carpeta de datos."""
        ag = next(x for x in agents if x.cam is cam)
        if store.active_session(cam.id):
            raise ValueError("tiene una prueba en curso")
        text = C.remove_camera_text(a.config, cam.id)  # valida antes de tocar nada
        warn = ""
        try:
            ag.shutdown()
            ag._drop_paused("cámara eliminada")
            ag.set_state("experiment", None)
            _, target = store.stable(cam.id, DEFAULT_WINDOW)
            if target and ag.params and ag.mode() in ("commissioning", "supervised"):
                ag.restore(target, "camara-eliminada")
        except Exception as e:
            warn = f" No se pudo dejar la cámara en su configuración inicial ({e})."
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
        return (f"Cámara «{cam.location or cam.id}» eliminada. Sus respaldos y fotos quedaron "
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
    log("deteniendo: cerrando experimentos activos y restaurando configuracion estable")
    for ag in agents:
        try:
            ag.shutdown()
            if ag.mode() in ("commissioning", "supervised"):
                _, target = store.stable(ag.cam.id, DEFAULT_WINDOW)
                if target:
                    ag.restore(target, "fin-de-sesion")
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


def cmd_report(a):
    """Guarda el panel actual como HTML estatico (para compartir o archivar)."""
    s, env, cams, store = setup(a)
    meta = [(cam, params_meta(s, cam), {}) for cam in cams]
    p = os.path.join(s.data_dir, "panel.html")
    with open(p, "w") as f:
        f.write(report.render(store, meta, a.dia))
    os.chmod(p, 0o600)
    log(f"panel: {p} (las imagenes se ven solo con 'serve')")


STATIC = os.path.join(HERE, "anpr_tuner", "static")


class PanelHandler(http.server.SimpleHTTPRequestHandler):
    """Panel con autenticacion basica. Solo sirve: la pagina (generada en cada
    request), el logo y las imagenes de placas/escenas. Nunca tuner.db, XML de
    la camara, respaldos ni eventos crudos."""
    server_version = "anpr-tuner"
    sys_version = ""
    IMAGES = re.compile(r"^/[\w.-]+/(captures/\d{8}|snapshots)/[\w.-]+\.jpg$")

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
            view = (q.get("dia") or ["todo"])[0]
            view = view if view == "todo" or view.isdigit() else "todo"
            try:
                sel = (q.get("camara") or [None])[0]
                return self._send(200, self.server.render(view, sel), "text/html; charset=utf-8")
            except Exception as e:
                log(f"error generando panel: {type(e).__name__}: {e}")
                return self._send(500, "error generando el panel")
        if path == "/api/estado":
            cam_id = (urllib.parse.parse_qs(query).get("camara") or [""])[0]
            cam = next((c for c in self.server.cams if c.id == cam_id), None)
            if cam is None:
                return self._send(404, "camara desconocida")
            st = self.server.store
            pending = any(st.get_state(cam.id, k) for k in ("backup_request", "scene_request",
                                                            "verify_request"))
            results = [r for r in (st.get_state(cam.id, "backup_result"),
                                   st.get_state(cam.id, "scene_result"),
                                   st.get_state(cam.id, "verify_result")) if r]
            last = max(results, key=lambda r: r["at"]) if results else None
            body = {"pending": pending,
                    "last": {k: last[k] for k in ("at", "ok", "text")} if last else None}
            return self._send(200, json.dumps(body), "application/json")
        if path == "/static/aditum-logo.png":
            with open(os.path.join(STATIC, "aditum-logo.png"), "rb") as f:
                return self._send(200, f.read(), "image/png")
        if ".." in path or not self.IMAGES.match(path):
            return self._send(404, "no encontrado")
        self.path = path
        return super().do_GET()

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
            if store.active_session(cam.id):
                return self._send(409, "Tiene una prueba en curso: detenerla antes")
            with self.server.add_lock:
                ok, text = self.server.remove_camera(cam)
            return self._send(200 if ok else 409, text)
        if path == "/api/camara/verificar":
            if store.get_state(cam.id, "verify_request"):
                return self._send(409, "Ya hay una verificación en curso")
            if store.active_session(cam.id):
                return self._send(409, "Hay una prueba en curso: detenerla antes")
            if cam.operating_mode not in ("commissioning", "supervised"):
                return self._send(409, f"La cámara está en modo {cam.operating_mode}")
            if not os.path.exists(os.path.join(self.directory, cam.id, "verified_params.json")):
                return self._send(409, "Todavía no se leyó la cámara: revisar que esté en línea y "
                                       "esperar unos minutos")
            store.set_state(cam.id, "verify_request", {"at": time.time()})
            log(f"[{cam.id}] pedido de verificacion de parametros desde el panel")
            self.server.wake.set()
            return self._send(200, "Pedido enviado")
        if path == "/api/prueba/iniciar":
            if store.active_session(cam.id):
                return self._send(409, "Ya hay una prueba en curso")
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(n, 4096)) or b"{}")
            except ValueError:
                return self._send(400, "Datos invalidos")
            ok, text = self.server.connect_camera(cam, body)
            if not ok:
                return self._send(400, text)
            hours = session_hours(store, cam)
            sid = store.start_session(cam.id, hours)
            if sid is None:
                return self._send(409, "Ya hay una prueba en curso")
            log(f"[{cam.id}] prueba iniciada desde el panel ({hours:g} h)")
            return self._send(200, f"Conectado a {text}. Prueba iniciada.")
        if path == "/api/prueba/detener":
            sess = store.end_session(cam.id, "stopped")
            if not sess:
                return self._send(409, "no hay prueba en curso")
            log(f"[{cam.id}] prueba dia {sess['day']} detenida desde el panel")
            return self._send(200, "ok")
        if path == "/api/prueba/borrar":
            sid = (urllib.parse.parse_qs(query).get("id") or [""])[0]
            if not sid.isdigit():
                return self._send(404, "Día desconocido")
            try:
                sess, crops, n_ev, n_ex = store.delete_session(cam.id, int(sid))
            except KeyError:
                return self._send(404, "Día desconocido")
            except ValueError as e:
                return self._send(409, str(e))
            base = os.path.realpath(os.path.join(self.directory, cam.id))
            for rel in crops:
                p = os.path.realpath(os.path.join(base, rel))
                if p.startswith(base + os.sep) and os.path.exists(p):
                    os.remove(p)
            log(f"[{cam.id}] dia {sess['day']} borrado desde el panel ({n_ev} vehiculos, {n_ex} experimentos)")
            return self._send(200, f"Día {sess['day']} borrado: {n_ev} vehículos y {n_ex} experimentos.")
        if path == "/api/respaldo/borrar":
            bid = (urllib.parse.parse_qs(query).get("id") or [""])[0]
            pend = store.get_state(cam.id, "backup_request") or {}
            if pend.get("id") == bid:
                return self._send(409, "Ese respaldo se está restaurando")
            try:
                backups.delete(os.path.join(self.directory, cam.id), bid)
            except scenes.SceneError as e:
                return self._send(404, str(e))
            log(f"[{cam.id}] respaldo {bid} borrado desde el panel")
            return self._send(200, "Respaldo borrado")
        if path in ("/api/respaldo/crear", "/api/respaldo/restaurar"):
            if store.get_state(cam.id, "backup_request"):
                return self._send(409, "Ya hay un pedido en curso")
            if store.active_session(cam.id):
                return self._send(409, "Hay una prueba en curso")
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
        if path in ("/api/escenas/aplicar", "/api/escenas/revertir"):
            action = "apply" if path.endswith("aplicar") else "revert"
            if store.get_state(cam.id, "scene_request"):
                return self._send(409, "Ya hay un pedido en curso")
            if action == "apply" and store.active_session(cam.id):
                return self._send(409, "Hay una prueba en curso")
            store.set_state(cam.id, "scene_request", {"action": action, "at": time.time()})
            log(f"[{cam.id}] pedido de horario de escenas desde el panel: {action}")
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
        pass  # no registrar URLs (contienen placas)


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

    def render(view, sel=None):
        e = current_env()
        meta = []
        for c in cams:
            ag = next((x for x in agents or [] if x.cam is c), None)
            st = {"connected": bool(ag and ag.stream and ag.stream.connected), "n_cams": len(cams),
                  "host": e.get(f"{c.env_prefix}_HOST"), "user": e.get(f"{c.env_prefix}_USER"),
                  "has_pass": bool(e.get(f"{c.env_prefix}_PASS"))}
            meta.append((c, params_meta(s, c), st))
        return report.render(store, meta, view, sel)
    srv.render = render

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


def cmd_status(a):
    s, env, cams, store = setup(a)
    for cam in cams:
        st = lambda k: store.get_state(cam.id, k)
        n = store.one("select count(*) n, sum(plate<>'') r, sum(format_ok) f from events where camera=?", cam.id)
        print(f"== {cam.id} ({cam.operating_mode})")
        print(f"   eventos {n['n']}  con texto {n['r'] or 0}  formato valido {n['f'] or 0}")
        print(f"   suspendido: {st('suspended')}")
        print(f"   experimento: {st('experiment')}")
        print(f"   propuesta: {st('proposal')}")
        print(f"   congelado: {bool(st('frozen'))}")
        for r in store.q("select id, window, role, old_value, new_value, status from experiments"
                         " where camera=? order by id desc limit 10", cam.id):
            print(f"   exp {r['id']}: {r['window']} {r['role']} {r['old_value']}->{r['new_value']} {r['status']}")


def cmd_validate(a):
    s, env, cams, store = setup(a)
    v = 1 if a.result == "correct" else 0
    store.x("update events set validated=?, true_plate=? where id=?", v,
            (a.plate or "").upper() or None, a.event_id)
    log(f"evento {a.event_id} validado como {a.result}")


def cmd_approve(a, approve=True):
    s, env, cams, store = setup(a)
    for cam in cams:
        p = store.get_state(cam.id, "proposal")
        if not p:
            print(f"{cam.id}: sin propuesta pendiente")
            continue
        if approve:
            p["approved"] = True
            store.set_state(cam.id, "proposal", p)
        else:
            store.set_state(cam.id, "proposal", None)
            store.x("insert into experiments (camera, window, param, new_value, hypothesis, status,"
                    " started_ts, base_hash, lighting) values (?,?,?,?,?,?,?,?,?)",
                    cam.id, p["window"], p["key"], p["value"], p["hypothesis"], "rejected",
                    time.time(), None, None)
        log(f"[{cam.id}] propuesta {'aprobada' if approve else 'rechazada'}: {p['hypothesis']}")


def cmd_finalize(a):
    s, env, cams, store = setup(a)
    for cam in cams:
        frozen = {}
        for w in cam.windows + [type("W", (), {"name": DEFAULT_WINDOW})]:
            h, params = store.stable(cam.id, w.name)
            if params:
                frozen[w.name] = params
        print(f"{cam.id}: se congelaran {len(frozen)} configuraciones: {list(frozen)}")
        if input("Escribir FINALIZAR para pasar a produccion: ").strip() != "FINALIZAR":
            print("cancelado")
            continue
        store.set_state(cam.id, "frozen", frozen)
        store.set_state(cam.id, "applied_window", None)
        with open(os.path.join(s.data_dir, cam.id, "production_schedule.json"), "w") as f:
            json.dump(frozen, f, indent=1)
        log(f"[{cam.id}] puesta en marcha finalizada; horario congelado")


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
    s, env, cams, store = setup(a)
    for cam in cams:
        c = client_for(s, env, cam)
        ag = Agent(s, cam, store, c, log)
        _, target = store.stable(cam.id, DEFAULT_WINDOW)
        if not target:
            print(f"{cam.id}: no hay configuracion inicial guardada")
            continue
        if store.get_state(cam.id, "scene_backup"):
            log(f"[{cam.id}] {scenes.revert(ag)}")
        n = ag.restore(target, "rollback-manual")
        exp = store.get_state(cam.id, "experiment")
        if exp:
            ag._close_paused(exp, "rollback manual")
        ag._drop_paused("rollback manual")
        store.set_state(cam.id, "experiment", None)
        log(f"[{cam.id}] restaurada configuracion inicial ({n} cambios)")


def print_plan(plan):
    for r in plan["ranges"]:
        what = ("ajustes originales de la escena" if r["kind"] == "orig"
                else f"afinado (config {r['hash']})")
        print(f"   {scenes.hhmm(r['begin'])}-{scenes.hhmm(r['end'])}  {r['scene']:<16} "
              f"{what}; bloques: {', '.join(r['blocks'])}")
    for n in plan["notes"]:
        print(f"   nota: {n}")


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


def cmd_escenas(a):
    """El plan es solo lectura. Aplicar/revertir lo ejecuta el motor en su ciclo
    (un solo proceso escribe en la camara): aqui se deja el pedido y se espera."""
    s, env, cams, store = setup(a)
    for cam in cams:
        if a.accion == "plan":
            ag = Agent(s, cam, store, client_for(s, env, cam), log)
            if not store.get_state(cam.id, "scene_info"):
                scenes.refresh_info(ag)
            info = store.get_state(cam.id, "scene_info")
            print(f"{cam.id}: horario original ({info['mode']}), maximo {info['max_ranges']} franjas:")
            for b, e, sc in info["orig"]:
                print(f"   {scenes.hhmm(b)}-{scenes.hhmm(e)}  {sc}")
            plan = scenes.plan_for(store, cam, ag.params)
            print(f"propuesto (bloques afinados: {', '.join(plan['tuned_blocks']) or 'ninguno'}):")
            print_plan(plan)
            continue
        action = "apply" if a.accion == "aplicar" else "revert"
        if action == "apply":
            plan = scenes.plan_for(store, cam, Agent(s, cam, store, client_for(s, env, cam), log).params)
            print_plan(plan)
            if input("Escribir APLICAR para escribir este horario en la camara: ").strip() != "APLICAR":
                print("cancelado")
                continue
        req = {"action": action, "at": time.time()}
        store.set_state(cam.id, "scene_request", req)
        print("pedido enviado al motor; esperando...")
        for _ in range(120):
            res = store.get_state(cam.id, "scene_result")
            if res and res.get("req_at") == req["at"]:
                print(("OK: " if res["ok"] else "ERROR: ") + res["text"])
                break
            time.sleep(1)
        else:
            cur = store.get_state(cam.id, "scene_request")
            if cur and cur.get("at") == req["at"] and not cur.get("running"):
                store.set_state(cam.id, "scene_request", None)
                print("el motor no respondio (no esta corriendo?): pedido cancelado. "
                      "Iniciar 'tuner.py run' y repetir.")
            else:
                print("el motor sigue trabajando: revisar el log")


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
    p = sp.add_parser("report")
    p.add_argument("--dia", default="todo", help="'todo' o id de prueba")
    p.set_defaults(f=cmd_report)
    p = sp.add_parser("serve")
    p.add_argument("--bind", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8090)
    p.set_defaults(f=cmd_serve)
    sp.add_parser("status").set_defaults(f=cmd_status)
    p = sp.add_parser("validate")
    p.add_argument("event_id", type=int)
    p.add_argument("result", choices=["correct", "wrong"])
    p.add_argument("--plate", help="placa real (si la lectura fue incorrecta)")
    p.set_defaults(f=cmd_validate)
    sp.add_parser("approve").set_defaults(f=cmd_approve)
    sp.add_parser("reject").set_defaults(f=lambda a: cmd_approve(a, approve=False))
    sp.add_parser("finalize").set_defaults(f=cmd_finalize)
    sp.add_parser("resume").set_defaults(f=cmd_resume)
    sp.add_parser("unlock").set_defaults(f=cmd_unlock)
    sp.add_parser("rollback").set_defaults(f=cmd_rollback)
    p = sp.add_parser("respaldo")
    p.add_argument("accion", choices=["lista", "crear", "restaurar", "borrar"])
    p.add_argument("id", nargs="?")
    p.set_defaults(f=cmd_respaldo)
    p = sp.add_parser("escenas")
    p.add_argument("accion", choices=["plan", "aplicar", "revertir"])
    p.set_defaults(f=cmd_escenas)
    a = ap.parse_args()
    try:
        a.f(a)
    except C.ConfigError as e:
        sys.exit(f"config: {e}")


if __name__ == "__main__":
    main()
