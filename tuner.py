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
  resume / unlock / rollback
"""
import argparse
import base64
import hmac
import re
import threading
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
from anpr_tuner import discovery, isapi, report  # noqa: E402
from anpr_tuner.engine import DEFAULT_WINDOW, Agent  # noqa: E402
from anpr_tuner.events import AlertStream  # noqa: E402
from anpr_tuner.store import Store  # noqa: E402

LOG = None


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    if LOG:
        with open(LOG, "a") as f:
            f.write(line + "\n")


def setup(args):
    global LOG
    s = C.load(args.config)
    os.makedirs(s.data_dir, mode=0o700, exist_ok=True)
    LOG = os.path.join(s.data_dir, "tuner.log")
    env = C.read_env(args.env)
    cams = [c for c in s.cameras if not args.camera or c.id == args.camera]
    if not cams:
        sys.exit(f"camara no encontrada: {args.camera}")
    store = Store(os.path.join(s.data_dir, "tuner.db"))
    return s, env, cams, store


def client_for(s, env, cam):
    cr = C.camera_credentials(env, cam)
    d = os.path.join(s.data_dir, cam.id)
    os.makedirs(d, mode=0o700, exist_ok=True)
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
        log(f"[{cam.id}] verificando escritura/restauracion de {len(keys)} parametros")
        discovery.verify_writes(c, params, keys, log)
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
    for cam in cams:
        c = client_for(s, env, cam)
        ag = Agent(s, cam, store, c, log)
        if not ag.params and cam.operating_mode != "observation":
            log(f"[{cam.id}] sin parametros verificados: corre solo en observacion "
                "(ejecutar discover y verify-writes)")
        if not os.path.exists(os.path.join(s.data_dir, cam.id, "verified_params.json")):
            threading.Thread(target=_auto_discover, args=(s, env, cam), daemon=True).start()
        # el stream usa su propio cliente (conexion larga independiente)
        sc = client_for(s, env, cam)
        ag.stream = AlertStream(sc, os.path.join(s.data_dir, cam.id, "raw_events"), ag.on_event, ag.log)
        ag.stream.start()
        agents.append(ag)
    if a.serve:
        srv = start_panel(s, env, store, cams, a.bind, a.port, agents)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    stop = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    log(f"motor iniciado ({len(agents)} camaras)" + (f", hasta {datetime.fromtimestamp(end):%Y-%m-%d %H:%M}" if end else ""))
    last_report = 0
    while not stop["flag"] and (end is None or time.time() < end):
        for ag in agents:
            try:
                ag.tick()
            except Exception as e:
                log(f"[{ag.cam.id}] error en tick: {type(e).__name__}: {e}")
        if time.time() - last_report > 300:
            try:
                _report(s, store, agents)
            except Exception as e:
                log(f"error generando panel: {e}")
            last_report = time.time()
        time.sleep(15)
    log("deteniendo: cerrando experimentos activos y restaurando configuracion estable")
    for ag in agents:
        exp = ag.state("experiment")
        try:
            if exp:
                ag._finish(exp, force=True)
            if ag.mode() in ("commissioning", "supervised"):
                _, target = store.stable(ag.cam.id, DEFAULT_WINDOW)
                if target:
                    ag.restore(target, "fin-de-sesion")
        except Exception as e:
            log(f"[{ag.cam.id}] error al cerrar: {e}")
        ag.stream.stop()
    _report(s, store, agents)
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


def _report(s, store, agents):
    meta = [(ag.cam, params_meta(s, ag.cam), {"mode": ag.mode()}) for ag in agents]
    return report.build(s, store, meta)


def cmd_report(a):
    s, env, cams, store = setup(a)
    meta = [(cam, params_meta(s, cam), {"mode": cam.operating_mode}) for cam in cams]
    p = report.build(s, store, meta)
    log(f"panel: {p}")


class PanelHandler(http.server.SimpleHTTPRequestHandler):
    """Solo publica el panel y sus imagenes, con autenticacion basica.
    Nunca sirve tuner.db, XML de la camara, respaldos ni eventos crudos."""
    server_version = "anpr-tuner"
    sys_version = ""
    ALLOWED = re.compile(r"^/(index\.html)?$|^/[\w.-]+/(captures/\d{8}|snapshots)/[\w.-]+\.jpg$")

    def _authorized(self):
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            got = base64.b64decode(h[6:]).decode()
        except Exception:
            return False
        return hmac.compare_digest(got.encode(), self.server.expected.encode())

    def do_GET(self):
        if not self._authorized():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="anpr-tuner"')
            self.end_headers()
            return
        path = self.path.split("?", 1)[0]
        if not self.ALLOWED.match(path) or ".." in path:
            self.send_error(404)
            return
        if path in ("/", "/index.html"):
            self.server.refresh()
            self.path = "/index.html"
        return super().do_GET()

    do_HEAD = do_GET

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def log_message(self, fmt, *args):
        pass  # no registrar URLs (contienen placas)


def start_panel(s, env, store, cams, bind, port, agents=None):
    user, pw = env.get("PANEL_USER"), env.get("PANEL_PASS")
    if not user or not pw or len(pw) < 10:
        raise C.ConfigError("definir PANEL_USER y PANEL_PASS (>=10 caracteres) en .env")
    h = functools.partial(PanelHandler, directory=s.data_dir)
    srv = http.server.ThreadingHTTPServer((bind, port), h)
    srv.expected = f"{user}:{pw}"
    state = {"t": 0}
    lock = threading.Lock()

    def refresh():
        with lock:
            if time.time() - state["t"] < 30:
                return
            meta = [(c, params_meta(s, c), {"mode": (ag.mode() if ag else c.operating_mode)})
                    for c, ag in ((c, next((x for x in agents or [] if x.cam is c), None)) for c in cams)]
            try:
                report.build(s, store, meta)
            except Exception as e:
                log(f"error generando panel: {e}")
            state["t"] = time.time()
    srv.refresh = refresh
    refresh()
    log(f"panel en http://{bind}:{port}/ (usuario {user})")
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
        n = ag.restore(target, "rollback-manual")
        store.set_state(cam.id, "experiment", None)
        log(f"[{cam.id}] restaurada configuracion inicial ({n} cambios)")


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
    sp.add_parser("report").set_defaults(f=cmd_report)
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
    a = ap.parse_args()
    try:
        a.f(a)
    except C.ConfigError as e:
        sys.exit(f"config: {e}")


if __name__ == "__main__":
    main()
