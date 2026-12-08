"""Respaldos manuales de la configuracion de imagen de la camara.

Un respaldo guarda el horario de escenas, el documento de imagen completo de
cada escena y el documento del stream principal en
data/<cam>/respaldos/<fecha>/. Restaurar los devuelve, verifica la relectura y
anota el resultado como configuracion original (__default__).

Leer cada escena exige desactivar el horario y pasar por todas las escenas
(~15 s); al terminar se vuelve a la escena y al horario de antes. Lo ejecuta el
motor en su ciclo (un solo proceso escribe en la camara).
"""
import json
import os
import re
import time

from . import scenes

ID_RE = re.compile(r"^\d{8}-\d{6}$")
ACTOR = "respaldo-manual"


def list_backups(cam_dir):
    d = os.path.join(cam_dir, "respaldos")
    out = []
    if os.path.isdir(d):
        for n in sorted(os.listdir(d), reverse=True):
            m = os.path.join(d, n, "meta.json")
            if ID_RE.match(n) and os.path.exists(m):
                with open(m) as f:
                    out.append(dict(json.load(f), id=n))
    return out


def delete(cam_dir, bid):
    """Borra un respaldo (solo archivos en la Pi; no toca la camara)."""
    import shutil
    if not ID_RE.match(bid or ""):
        raise scenes.SceneError("respaldo inválido")
    d = os.path.join(cam_dir, "respaldos", bid)
    if not os.path.exists(os.path.join(d, "meta.json")):
        raise scenes.SceneError(f"no existe el respaldo {bid}")
    shutil.rmtree(d)


def _paths(ag):
    sk, sck, img = scenes._keys(ag)
    stream = next((p["path"] for p in ag.params.values() if p.get("source") == "streaming101"), None)
    return sk, sck, img, stream


def _check_idle(ag):
    """Un respaldo manual pasa la camara por todas sus escenas: no se mezcla
    con el control continuo (que crea y restaura el suyo con internal=True)."""
    if (ag.state("auto") or {}).get("on"):
        raise scenes.SceneError("el modo continuo está encendido: apagarlo antes")


def create(ag, note=""):
    _check_idle(ag)
    sk, sck, img, stream = _paths(ag)
    sw, sel = ag.params[sk]["path"], ag.params[sk]["selector"]
    bid = time.strftime("%Y%m%d-%H%M%S")
    d = os.path.join(ag.dir, "respaldos", bid)
    os.makedirs(d, mode=0o700)
    sched_raw = ag.client.get(sw).content
    scenes._save(d, "DisplayParamSwitch.xml", sched_raw)
    if stream:
        scenes._save(d, "streaming.xml", ag.client.get(stream).content)
    mode = ag.client.read_value(sw, sel)
    scene0 = ag.client.read_value(ag.params[sck]["path"], ag.params[sck]["selector"])
    files = {}
    try:
        if mode != "disable":
            ag.apply(sk, "disable", ACTOR)
        for sc in ag.params[sck]["options"]:
            scenes._switch(ag, sck, sc, ACTOR)
            files[sc] = f"image-{sc}.xml"
            scenes._save(d, files[sc], ag.client.get(img).content)
    finally:
        scenes._switch(ag, sck, scene0, ACTOR)
        if mode != "disable":
            ag.apply(sk, mode, ACTOR)
    time.sleep(scenes.SETTLE_S)
    if scenes._leaves(ag.client.get(sw).content) != scenes._leaves(sched_raw):
        raise scenes.SceneError("el horario no quedó igual después del respaldo")
    meta = {"at": time.time(), "note": note, "schedule_mode": mode, "active_scene": scene0,
            "scenes": files, "streaming": bool(stream)}
    with open(os.path.join(d, "meta.json"), "w") as f:
        json.dump(meta, f, indent=1)
    ag.read_current(force=True)
    ag.log(f"respaldo {bid} creado ({len(files)} escenas, horario {mode})")
    return bid


def restore(ag, bid, internal=False):
    if not ID_RE.match(bid or ""):
        raise scenes.SceneError("respaldo inválido")
    d = os.path.join(ag.dir, "respaldos", bid)
    if not os.path.exists(os.path.join(d, "meta.json")):
        raise scenes.SceneError(f"no existe el respaldo {bid}")
    if not internal:
        _check_idle(ag)
    with open(os.path.join(d, "meta.json")) as f:
        meta = json.load(f)
    sk, sck, img, stream = _paths(ag)
    sw, sel = ag.params[sk]["path"], ag.params[sk]["selector"]
    rd = lambda n: open(os.path.join(d, n), "rb").read()
    if ag.client.read_value(sw, sel) != "disable":
        ag.apply(sk, "disable", ACTOR)
    # enfoque fijo (reglas.yaml fijos.focus_mode = MANUAL): ninguna escena
    # restaurada queda con enfoque automatico o semiautomatico, que al pasar
    # por ella mueve el lente de donde lo dejo el operador
    focus = str((getattr(ag, "rules", None) or {}).get("fijos", {}).get("focus_mode") or "")
    for sc, fn in sorted(meta["scenes"].items()):
        raw = rd(fn)
        if focus:
            raw = re.sub(rb"<focusStyle>[A-Za-z]+</focusStyle>", b"<focusStyle>" + focus.encode() + b"</focusStyle>", raw)
        scenes._switch(ag, sck, sc, ACTOR)
        if scenes._leaves(ag.client.get(img).content) != scenes._leaves(raw):
            ag.client.put_document(img, raw)
            time.sleep(1)
            if scenes._leaves(ag.client.get(img).content) != scenes._leaves(raw):
                raise scenes.SceneError(f"la escena {sc} no quedó igual al respaldo")
    scenes._switch(ag, sck, meta["active_scene"], ACTOR)
    if stream and meta.get("streaming"):
        raw = rd("streaming.xml")
        if scenes._leaves(ag.client.get(stream).content) != scenes._leaves(raw):
            ag.client.put_document(stream, raw)
            time.sleep(2)
            if scenes._leaves(ag.client.get(stream).content) != scenes._leaves(raw):
                raise scenes.SceneError("el video no quedó igual al respaldo")
    sched_raw = rd("DisplayParamSwitch.xml")
    ag.client.put_document(sw, sched_raw)
    time.sleep(scenes.SETTLE_S)
    if scenes._leaves(ag.client.get(sw).content) != scenes._leaves(sched_raw):
        raise scenes.SceneError("el horario no quedó igual al respaldo")
    # la camara es ahora el respaldo: se descartan estados del horario afinado
    ag.set_state("scene_pin", None)
    from .engine import DEFAULT_WINDOW
    from .store import config_hash
    cur = ag.read_current(force=True)
    ag.store.set_stable(ag.cam.id, DEFAULT_WINDOW, config_hash(cur), cur)
    ag.log(f"respaldo {bid} restaurado; es la nueva configuración inicial")
    return f"Cámara restaurada al respaldo del {time.strftime('%d/%m %H:%M', time.localtime(meta['at']))}"
