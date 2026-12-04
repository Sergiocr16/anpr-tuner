"""Horario de escenas de la camara para produccion.

La camara guarda un juego de ajustes de imagen por escena (normal, frontlight,
custom1...) y su horario (DisplayParamSwitch) elige la escena por hora. Este
modulo lleva lo mejor de cada bloque a ese horario:

- plan: arma las franjas a partir de la config estable de cada bloque. Un
  bloque sin ajustes propios conserva la escena que el horario original usaba
  a esa hora. Si quedan mas franjas de las que admite la camara (capacidades:
  TimeRangeList size), la de menos transito se une a su vecina y queda anotado.
- aplicar: respalda el horario original y cada escena que se va a tocar,
  copia completa la escena donde se probo la config a una escena libre,
  aplica encima los valores ganadores y escribe el horario nuevo (mismo en
  los 12 meses).
- revertir: devuelve las escenas tocadas y el horario original desde el
  respaldo y verifica que se lean iguales.

Solo escribe en rutas verificadas (imagen, escena y horario) via el cliente
ISAPI. Lo ejecuta el motor en su ciclo (Agent.tick) para que un solo proceso
escriba en la camara.
"""
import os
import time

from . import discovery, isapi

# preferencia para alojar configs afinadas: primero las escenas personalizadas
FREE_ORDER = ["custom1", "custom2", "lowIllumination", "backlight", "normal", "frontlight"]
SETTLE_S = 5  # la camara tarda en reaplicar la escena tras escribir el horario
DAY = 1440


class SceneError(Exception):
    pass


# ------------------------------------------------------------- utilidades
def mins(t):
    """'06:30' / '24:00' / datetime.time -> minutos desde medianoche."""
    if hasattr(t, "hour"):
        return t.hour * 60 + t.minute
    h, m = str(t).split(":")[:2]
    return int(h) * 60 + int(m)


def hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def _local(el):
    return el.tag.split("}")[-1]


def parse_schedule(raw):
    """Documento DisplayParamSwitch -> (modo, franjas del primer periodo, iguales_en_todos)."""
    root, _ = isapi.parse_xml(raw)
    mode = (isapi.find(root, ["mode"]).text or "").strip()
    periods = []
    for per in root.iter("Period"):
        periods.append([(mins(t.find("beginTime").text), mins(t.find("endTime").text),
                         (t.find("linkScene").text or "").strip()) for t in per.iter("TimeRange")])
    if not periods:
        raise SceneError("el horario no tiene periodos")
    return mode, periods[0], all(p == periods[0] for p in periods)


def caps_limits(raw_caps):
    """Capacidades del horario -> (max franjas por periodo, escenas posibles)."""
    root, _ = isapi.parse_xml(raw_caps)
    trl = next(root.iter("TimeRangeList"), None)
    link = next(root.iter("linkScene"), None)
    if trl is None or "size" not in trl.attrib or link is None or "opt" not in link.attrib:
        raise SceneError("las capacidades del horario no declaran franjas ni escenas")
    return int(trl.attrib["size"]), [o.strip() for o in link.attrib["opt"].split(",") if o.strip()]


def build_schedule_doc(raw, ranges, mode="month"):
    """Copia el documento original y reemplaza las franjas de todos los periodos."""
    root, ns = isapi.parse_xml(raw)
    isapi.find(root, ["mode"]).text = mode
    for per in root.iter("Period"):
        trl = per.find("TimeRangeList")
        for t in list(trl):
            trl.remove(t)
        for b, e, scene in ranges:
            t = isapi.ET.SubElement(trl, "TimeRange")
            for tag, v in (("beginTime", hhmm(b)), ("endTime", hhmm(e)), ("linkScene", scene)):
                isapi.ET.SubElement(t, tag).text = v
    return isapi.to_bytes(root, ns)


def _leaves(raw):
    root, _ = isapi.parse_xml(raw)
    return [(el.tag, (el.text or "").strip()) for el in root.iter() if not list(el)]


# ------------------------------------------------------------------- plan
def _window_at(windows, m):
    for name, s, e in windows:
        if (s <= m < e) if s <= e else (m >= s or m < e):
            return name
    return None


def _scene_at(ranges, m):
    return next((sc for b, e, sc in ranges if b <= m < e), None)


def build_plan(windows, tuned, orig_ranges, max_ranges, scenes, traffic=None):
    """windows: [(nombre, inicio_min, fin_min)]. tuned: {bloque: hash} solo de los
    bloques con config propia. orig_ranges: [(ini, fin, escena)] del horario
    original. traffic: vehiculos por minuto del dia (lista de 1440) o None.
    Devuelve {"ranges": [...], "tuned_hashes": [...], "notes": [...]}."""
    cuts = {0, DAY}
    for _, s, e in windows:
        cuts.update((s, e))
    for b, e, _ in orig_ranges:
        cuts.update((b, e))
    cuts = sorted(c for c in cuts if 0 <= c <= DAY)
    segs = []
    for a, b in zip(cuts, cuts[1:]):
        w = _window_at(windows, a)
        if w in tuned:
            label = ("tuned", tuned[w])
        else:
            sc = _scene_at(orig_ranges, a)
            if sc is None:
                raise SceneError(f"el horario original no cubre las {hhmm(a)}")
            label = ("orig", sc)
        segs.append([a, b, label])

    def merge_equal(ss):
        out = []
        for s in ss:
            if out and out[-1][2] == s[2] and out[-1][1] == s[0]:
                out[-1][1] = s[1]
            else:
                out.append(s)
        return out

    def weight(s):
        if traffic and sum(traffic):
            return sum(traffic[s[0]:s[1]])
        return s[1] - s[0]

    segs = merge_equal(segs)
    notes = []
    while len(segs) > max_ranges:
        i = min(range(len(segs)), key=lambda j: (weight(segs[j]), segs[j][1] - segs[j][0]))
        nbrs = [j for j in (i - 1, i + 1) if 0 <= j < len(segs)]
        j = max(nbrs, key=lambda k: weight(segs[k]))
        s, n = segs[i], segs[j]
        notes.append(f"{hhmm(s[0])}–{hhmm(s[1])}: la cámara admite {max_ranges} franjas; "
                     f"usa {_desc(n[2], windows, tuned)} en lugar de {_desc(s[2], windows, tuned)}")
        s[2] = n[2]
        segs = merge_equal(segs)
    used = {lab[1] for _, _, lab in segs if lab[0] == "orig"}
    hashes = []
    for _, _, lab in segs:
        if lab[0] == "tuned" and lab[1] not in hashes:
            hashes.append(lab[1])
    free = [sc for sc in FREE_ORDER if sc in scenes and sc not in used]
    if len(free) < len(hashes):
        raise SceneError(f"faltan escenas libres: {len(hashes)} configs afinadas y {len(free)} escenas")
    scene_of = dict(zip(hashes, free))
    ranges = []
    for b, e, lab in segs:
        blocks = sorted({w for w in (_window_at(windows, m) for m in range(b, e)) if w},
                        key=lambda w: next(i for i, x in enumerate(windows) if x[0] == w))
        ranges.append({"begin": b, "end": e, "kind": lab[0],
                       "scene": scene_of[lab[1]] if lab[0] == "tuned" else lab[1],
                       "hash": lab[1] if lab[0] == "tuned" else None, "blocks": blocks})
    return {"ranges": ranges, "scene_of": scene_of, "notes": notes}


def _desc(label, windows, tuned):
    if label[0] == "orig":
        return f"la escena original {label[1]}"
    names = [w for w, h in tuned.items() if h == label[1]]
    return "lo afinado en " + ", ".join(names)


def traffic_by_minute(store, cam_id, days=14):
    t = [0] * DAY
    for r in store.q("select substr(local, 12, 5) hm, count(*) c from events where camera=?"
                     " and ts>? group by hm", cam_id, time.time() - days * 86400):
        try:
            t[mins(r["hm"])] += r["c"]
        except (ValueError, IndexError, TypeError):
            pass
    return t


def plan_for(store, cam, params):
    """Plan con lo que hay en la base. params = parametros verificados."""
    info = store.get_state(cam.id, "scene_info")
    if not info:
        raise SceneError("todavía no se leyó el horario de la cámara")
    sk = discovery.schedule_key(params)
    windows = [(w.name, mins(w.start), mins(w.end)) for w in cam.windows]
    tuned, cfgs = {}, {}
    for name, _, _ in windows:
        h, cfg = store.stable(cam.id, name)
        # config propia = tomada con el horario desactivado (valores explicitos)
        if cfg and sk and cfg.get(sk) == "disable":
            tuned[name], cfgs[h] = h, cfg
    plan = build_plan(windows, tuned, [tuple(r) for r in info["orig"]], info["max_ranges"],
                      info["scenes"], traffic_by_minute(store, cam.id))
    plan["configs"] = cfgs
    plan["tuned_blocks"] = sorted(tuned)
    return plan


# ------------------------------------------------------- camara (escritura)
def _keys(ag):
    sk = discovery.schedule_key(ag.params)
    sck = next((k for k, p in ag.params.items() if p.get("role") == "scene"), None)
    img = next((p["path"] for p in ag.params.values() if p.get("source") == "image"), None)
    if not (sk and sck and img):
        raise SceneError("faltan parámetros verificados: horario, escena o imagen")
    return sk, sck, img


def refresh_info(ag):
    """Solo lectura: horario y capacidades -> estado scene_info."""
    sk, _, _ = _keys(ag)
    path = ag.params[sk]["path"]
    backup = ag.state("scene_backup")
    if backup:
        raw = open(os.path.join(backup["dir"], backup["schedule"]), "rb").read()
    else:
        r = ag.client.get(path)
        if r.status_code != 200:
            raise SceneError(f"GET horario -> {r.status_code}")
        raw = r.content
    rc = ag.client.get(path + "/capabilities")
    if rc.status_code != 200:
        raise SceneError(f"GET capacidades del horario -> {rc.status_code}")
    mode, ranges, same = parse_schedule(raw)
    max_r, scenes = caps_limits(rc.content)
    info = {"at": time.time(), "mode": mode, "orig": ranges, "same_all_periods": same,
            "max_ranges": max_r, "scenes": scenes}
    ag.set_state("scene_info", info)
    return info


def _switch(ag, sck, scene, actor):
    if ag.client.read_value(ag.params[sck]["path"], ag.params[sck]["selector"]) != scene:
        ag.apply(sck, scene, actor)
        time.sleep(1)


def _save(d, name, data):
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(data)
    os.chmod(p, 0o600)


def apply_plan(ag, plan):
    """Escribe escenas y horario. Ante cualquier error intenta revertir."""
    sk, sck, img = _keys(ag)
    actor = "horario-escenas"
    if ag.state("frozen"):
        raise SceneError("hay un horario congelado con finalize: no se mezclan los dos")
    if ag.store.active_session(ag.cam.id) or ag.state("experiment"):
        raise SceneError("hay una prueba en curso: detenerla antes de aplicar el horario")
    if not plan["scene_of"]:
        raise SceneError("ningún bloque tiene ajustes propios todavía: no hay nada que aplicar")
    sw = ag.params[sk]["path"]
    backup = ag.state("scene_backup")
    if not backup:
        d = os.path.join(ag.dir, "respaldo_escenas", time.strftime("%Y%m%d-%H%M%S"))
        os.makedirs(d, mode=0o700, exist_ok=True)
        _save(d, "DisplayParamSwitch.xml", ag.client.get(sw).content)
        backup = {"dir": d, "schedule": "DisplayParamSwitch.xml", "scenes": {}, "at": time.time()}
    orig_sched = open(os.path.join(backup["dir"], backup["schedule"]), "rb").read()
    try:
        if ag.client.read_value(sw, ag.params[sk]["selector"]) != "disable":
            ag.apply(sk, "disable", actor)
        # respaldo de cada escena que se lee o se escribe
        needed = set(plan["scene_of"].values())
        needed |= {plan["configs"][h].get(sck) for h in plan["scene_of"]} - {None}
        for scene in sorted(needed):
            if scene not in backup["scenes"]:
                _switch(ag, sck, scene, actor)
                _save(backup["dir"], f"image-{scene}.xml", ag.client.get(img).content)
                backup["scenes"][scene] = f"image-{scene}.xml"
        ag.set_state("scene_backup", backup)
        for h, target in plan["scene_of"].items():
            cfg = plan["configs"][h]
            source = cfg.get(sck)
            if source not in backup["scenes"]:
                raise SceneError(f"config {h} sin escena de origen")
            src_doc = open(os.path.join(backup["dir"], backup["scenes"][source]), "rb").read()
            _switch(ag, sck, target, actor)
            ag.client.put_document(img, src_doc)
            time.sleep(1)
            for k, v in cfg.items():
                if k in ag.params and v is not None and ag._camera_managed(k) and k != sck \
                        and ag.client.read_value(ag.params[k]["path"], ag.params[k]["selector"]) != v:
                    ag.apply(k, v, actor)
            ag.log(f"escena {target}: copia de {source} con la config {h}")
        ranges = [(r["begin"], r["end"], r["scene"]) for r in plan["ranges"]]
        ag.client.put_document(sw, build_schedule_doc(orig_sched, ranges, "month"))
        time.sleep(SETTLE_S)
        mode, got, same = parse_schedule(ag.client.get(sw).content)
        if mode != "month" or got != ranges or not same:
            raise SceneError(f"el horario leído no coincide ({mode}, {got})")
    except Exception as e:
        ag.log(f"error al aplicar el horario de escenas: {e}; se revierte")
        try:
            revert(ag)
        except Exception as e2:
            ag.suspend(f"no se pudo revertir el horario de escenas: {e2}")
        raise
    ag.set_state("scene_pin", None)
    ag.set_state("scene_plan", {"at": time.time(), "ranges": plan["ranges"],
                                "notes": plan["notes"], "scene_of": plan["scene_of"]})
    ag.read_current(force=True)
    desc = ", ".join(f"{hhmm(b)}-{hhmm(e)} {sc}" for b, e, sc in ranges)
    ag.log(f"horario de escenas aplicado: {desc}")
    return desc


def revert(ag):
    """Devuelve escenas y horario al respaldo y verifica la relectura."""
    sk, sck, img = _keys(ag)
    actor = "horario-original"
    backup = ag.state("scene_backup")
    if not backup:
        raise SceneError("no hay respaldo del horario: la cámara ya tiene el horario original")
    sw = ag.params[sk]["path"]
    if ag.client.read_value(sw, ag.params[sk]["selector"]) != "disable":
        ag.apply(sk, "disable", actor)
    for scene, fn in sorted(backup["scenes"].items()):
        raw = open(os.path.join(backup["dir"], fn), "rb").read()
        _switch(ag, sck, scene, actor)
        ag.client.put_document(img, raw)
        time.sleep(1)
        if _leaves(ag.client.get(img).content) != _leaves(raw):
            raise SceneError(f"la escena {scene} no quedó igual al respaldo")
    orig = open(os.path.join(backup["dir"], backup["schedule"]), "rb").read()
    ag.client.put_document(sw, orig)
    time.sleep(SETTLE_S)
    if _leaves(ag.client.get(sw).content) != _leaves(orig):
        raise SceneError("el horario no quedó igual al respaldo")
    ag.set_state("scene_pin", None)
    ag.set_state("scene_plan", None)
    ag.set_state("scene_backup", None)
    ag.read_current(force=True)
    ag.log(f"horario de escenas original restaurado ({len(backup['scenes'])} escenas)")
    return f"{len(backup['scenes'])} escenas y el horario restaurados"
