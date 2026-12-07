"""Utilidades para escenas y horario de la camara.

La camara guarda un juego de ajustes de imagen por escena (normal, frontlight,
custom1...) y su horario (DisplayParamSwitch) puede elegir la escena por hora.
El control continuo desactiva ese horario y elige la escena el mismo; este
modulo tiene lo comun para cambiar de escena y comparar documentos (lo usan el
motor y los respaldos). Solo escribe en rutas verificadas via el cliente ISAPI.
"""
import os
import time

from . import discovery, isapi

SETTLE_S = 5  # la camara tarda en reaplicar la escena tras escribir el horario


class SceneError(Exception):
    pass


def _leaves(raw):
    root, _ = isapi.parse_xml(raw)
    return [(el.tag, (el.text or "").strip()) for el in root.iter() if not list(el)]


def _keys(ag):
    sk = discovery.schedule_key(ag.params)
    sck = next((k for k, p in ag.params.items() if p.get("role") == "scene"), None)
    img = next((p["path"] for p in ag.params.values() if p.get("source") == "image"), None)
    if not (sk and sck and img):
        raise SceneError("faltan parámetros verificados: horario, escena o imagen")
    return sk, sck, img


def _switch(ag, sck, scene, actor):
    if ag.client.read_value(ag.params[sck]["path"], ag.params[sck]["selector"]) != scene:
        ag.apply(sck, scene, actor)
        time.sleep(1)


def _save(d, name, data):
    p = os.path.join(d, name)
    with open(p, "wb") as f:
        f.write(data)
    os.chmod(p, 0o600)
