"""Descubrimiento (solo GET): identifica modelo/firmware, respalda la config
inicial y deriva los parametros ajustables de lo que la camara REPORTA.

Un parametro solo existe para el optimizador si:
  1. aparece en un documento de valores (p.ej. /ISAPI/Image/channels/1), y
  2. el documento de capacidades correspondiente declara sus opciones
     (atributo opt) o su rango (min/max).
Ademas, antes de usarlo, verify_writes() comprueba que se puede cambiar y
restaurar (write_verified). Nada se asume por existir en otros modelos.
"""
import hashlib
import json
import os
import time

from . import isapi

# Rutas de solo lectura a consultar. Un 404/403 solo significa "no soportado".
# (nombre, ruta de valores, ruta de capacidades o None)
PROBES = [
    ("deviceInfo", "/ISAPI/System/deviceInfo", None),
    ("systemCapabilities", "/ISAPI/System/capabilities", None),
    ("videoInputs", "/ISAPI/System/Video/inputs/channels", None),
    ("videoInput1", "/ISAPI/System/Video/inputs/channels/1", None),
    ("image", "/ISAPI/Image/channels/1", "/ISAPI/Image/channels/1/capabilities"),
    ("imageChannels", "/ISAPI/Image/channels", None),
    ("focusConfiguration", "/ISAPI/Image/channels/1/focusConfiguration",
     "/ISAPI/Image/channels/1/focusConfiguration/capabilities"),
    ("lensInitialization", "/ISAPI/Image/channels/1/lensInitialization", None),
    ("imageSwitch", "/ISAPI/Image/channels/1/ISPMode", None),
    # horario de escenas: mientras esta activo, la camara rechaza cambios de
    # imagen (403 invalidDisplayParameterSwitch, visto en firmware V5.8.61)
    ("displayParamSwitch", "/ISAPI/Image/channels/1/DisplayParamSwitch",
     "/ISAPI/Image/channels/1/DisplayParamSwitch/capabilities"),
    ("mountingScenario", "/ISAPI/Image/channels/1/mountingScenario",
     "/ISAPI/Image/channels/1/mountingScenario/capabilities"),
    ("streaming101", "/ISAPI/Streaming/channels/101",
     "/ISAPI/Streaming/channels/101/capabilities"),
    ("ptzCapabilities", "/ISAPI/PTZCtrl/channels/1/capabilities", None),
    ("ptzStatus", "/ISAPI/PTZCtrl/channels/1/status", None),
    ("ptzAbsoluteZoomFocus", "/ISAPI/PTZCtrl/channels/1/zoomFocus",
     "/ISAPI/PTZCtrl/channels/1/zoomFocus/capabilities"),
    ("trafficCapabilities", "/ISAPI/Traffic/capabilities", None),
    # VCA: lineas de carril (solo lectura; define la zona valida del carril)
    ("vehicleDetect", "/ISAPI/Traffic/channels/1/vehicleDetect", None),
    ("trafficChannelCapabilities", "/ISAPI/Traffic/channels/1/capabilities", None),
    ("eventCapabilities", "/ISAPI/Event/capabilities", None),
    ("eventChannelCapabilities", "/ISAPI/Event/channels/capabilities", None),
    ("time", "/ISAPI/System/time", None),
]
SNAPSHOT = "/ISAPI/Streaming/channels/101/picture"
FULL_BACKUP = "/ISAPI/System/configurationData"  # GET = exportar (binario cifrado)

# Rol semantico por nombre de etiqueta Hikvision. Solo etiqueta lo que la
# camara ya devolvio; no crea parametros.
ROLE_BY_TAG = {
    "ShutterLevel": "exposure_time", "ExposureTime": "exposure_time",
    "GainLevel": "gain", "GainLimit": "gain_limit",
    "IrisLevel": "iris", "ExposureType": "exposure_mode",
    "WDRLevel": "wdr_level", "WDRMode": "wdr", "HLCLevel": "hlc_level",
    "BLCMode": "blc", "brightnessLevel": "brightness", "contrastLevel": "contrast",
    "SharpnessLevel": "sharpness", "SpectralLevel": "space_dnr",
    "TemporalLevel": "time_dnr", "GeneralLevel": "dnr_level", "generalLevel": "dnr_level",
    "DehazeMode": "dehaze", "DehazeLevel": "dehaze_level", "autoIrisLevel": "auto_iris_level",
    "pIrisType": "iris_mode", "saturationLevel": "saturation", "grayScaleMode": "gray_scale",
    "nightToDayFilterTime": "day_night_delay",
    # en este firmware el brillo IR tiene dos niveles (haz alto y bajo) y solo
    # aparece en el documento con la regulacion en manual
    "highIrLightBrightness": "ir_brightness", "lowIrLightBrightness": "ir_brightness_low",
    "IrcutFilterType": "day_night", "nightToDayFilterLevel": "day_night_sensitivity",
    "FocusStyle": "focus_mode", "focusStyle": "focus_mode",  # V5.8.61: focusStyle (AUTO|MANUAL|SEMIAUTOMATIC)
    "MinFocusDistance": "focus_min_distance",
    "SupplementLightMode": "supplement_light", "irLightBrightness": "ir_brightness",
    "mixedLightBrightnessRegulatMode": "supplement_light_mode",
    "videoResolutionWidth": "resolution_width", "maxFrameRate": "fps",
    "constantBitRate": "bitrate", "fixedQuality": "quality",
    "zoom": "zoom", "focus": "focus", "Zoom": "zoom", "Focus": "focus",
}
# Rol por clave completa cuando la etiqueta sola es ambigua ("mode").
ROLE_BY_KEY = {
    "displayParamSwitch:mode": "scene_schedule",  # disable | month
    "mountingScenario:mode": "scene",             # escena activa (normal, frontlight...)
    "image:WDR/mode": "wdr",                      # close | open | auto
    "image:HLC/enabled": "hlc",
    "image:BLC/enabled": "blc",
    "image:Exposure/OverexposeSuppress/enabled": "overexpose_suppress",
    "image:NoiseReduce/mode": "dnr_mode",
    "image:NoiseReduce/AdvancedMode/FrameNoiseReduceLevel": "space_dnr",
    "image:NoiseReduce/AdvancedMode/InterFrameNoiseReduceLevel": "time_dnr",
    "image:SupplementLight/supplementLightMode": "supplement_light",  # irLight | close
}
# Roles de control. El horario lo maneja solo el motor; la escena es ademas
# una palanca del control continuo (lista "escenas" de reglas.yaml).
CONTROL_ROLES = ("scene_schedule", "scene")

# Hojas que no son parametros de imagen (identificadores, nombres, regiones).
SKIP_TAGS = {"id", "channelName", "enabled_unused", "positionX", "positionY",
             "RegionCoordinatesList", "Region", "RegionCoordinates", "x", "y"}


def _save(dirpath, name, data, ext="xml"):
    p = os.path.join(dirpath, f"{name}.{ext}")
    with open(p, "wb") as f:
        f.write(data)
    os.chmod(p, 0o600)
    return p


def _leaves(el, prefix=()):
    kids = list(el)
    if not kids:
        yield prefix, el
        return
    seen = {}
    for k in kids:
        seen[k.tag] = seen.get(k.tag, 0) + 1
    for k in kids:
        if k.tag in SKIP_TAGS:
            continue
        if seen[k.tag] > 1 and not _same_leaf_copy(kids, k):
            continue  # listas repetidas (regiones, etc.) no son escalares
        yield from _leaves(k, prefix + (k.tag,))


def _same_leaf_copy(kids, k):
    """Firmware V5.8.x repite hojas escalares con el mismo valor (p.ej. <mode> al
    inicio y al final de DisplayParamSwitch). Se acepta la primera copia si
    todas son hojas iguales; isapi.write_value actualiza todas las copias."""
    dups = [x for x in kids if x.tag == k.tag]
    return (k is dups[0] and not any(len(x) for x in dups)
            and len({(x.text or "").strip() for x in dups}) == 1)


def derive_params(name, path, doc_xml, caps_xml):
    """Cruza documento de valores con capacidades -> parametros candidatos."""
    vroot, _ = isapi.parse_xml(doc_xml)
    croot, _ = isapi.parse_xml(caps_xml)
    out = {}
    for sel, el in _leaves(vroot):
        if not sel or sel[-1] in SKIP_TAGS:
            continue
        cap = isapi.find(croot, list(sel))
        if cap is None:
            continue
        a = cap.attrib
        p = {"path": path, "selector": list(sel), "source": name,
             "current": (el.text or "").strip(), "write_verified": False}
        if "opt" in a:
            p.update(type="enum", options=[o.strip() for o in a["opt"].split(",") if o.strip()])
            if len(p["options"]) < 2:
                continue
        elif "min" in a and "max" in a:
            try:
                p.update(type="int", min=float(a["min"]), max=float(a["max"]))
            except ValueError:
                continue
            if p["max"] <= p["min"]:
                continue
        else:
            continue
        # el mismo tag puede repetirse en secciones distintas (p.ej. Day/Night)
        key = f"{name}:{'/'.join(sel)}"
        p["role"] = ROLE_BY_KEY.get(key) or ROLE_BY_TAG.get(sel[-1])
        out[key] = p
    return out


def run(client, outdir):
    """Ejecuta el descubrimiento. Devuelve dict resumen; deja todo en outdir."""
    ts = time.strftime("%Y%m%d-%H%M%S")
    d = os.path.join(outdir, "discovery", ts)
    os.makedirs(d, mode=0o700, exist_ok=True)
    summary = {"at": ts, "probes": {}, "device": {}}
    params = {}
    for name, path, caps in PROBES:
        r = client.get(path)
        entry = {"path": path, "status": r.status_code}
        if r.status_code == 200:
            entry["file"] = os.path.basename(_save(d, name, r.content))
            if caps:
                rc = client.get(caps)
                entry["caps_status"] = rc.status_code
                if rc.status_code == 200:
                    _save(d, name + ".capabilities", rc.content)
                    try:
                        params.update(derive_params(name, path, r.content, rc.content))
                    except Exception as e:
                        entry["derive_error"] = str(e)[:200]
        summary["probes"][name] = entry
        if name == "deviceInfo" and r.status_code == 200:
            root, _ = isapi.parse_xml(r.content)
            for t in ("deviceName", "model", "firmwareVersion", "firmwareReleasedDate",
                      "deviceType", "encoderVersion"):
                el = isapi.find(root, [t])
                if el is not None:
                    summary["device"][t] = (el.text or "").strip()
    # respaldo completo exportable (se puede importar desde la web de la camara)
    try:
        r = client.get(FULL_BACKUP, timeout=(5, 60))
        summary["full_backup_status"] = r.status_code
        if r.status_code == 200 and r.content:
            _save(d, "configurationData", r.content, "bin")
            summary["full_backup_sha256"] = hashlib.sha256(r.content).hexdigest()
    except isapi.IsapiError as e:
        summary["full_backup_error"] = str(e)
    # la captura solo se prueba: no se guarda (las fotos no quedan en disco)
    summary["snapshot_status"] = client.get(SNAPSHOT, timeout=(5, 20)).status_code
    summary["params_derived"] = len(params)
    with open(os.path.join(d, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, ensure_ascii=False)
    with open(os.path.join(d, "params_candidates.json"), "w") as f:
        json.dump(params, f, indent=1, ensure_ascii=False)
    return d, summary, params


def neighbor(p, current):
    """Valor valido adyacente al actual (para probar escritura+restauracion)."""
    if p["type"] == "enum":
        opts = p["options"]
        if current in opts:
            i = opts.index(current)
            return opts[i + 1] if i + 1 < len(opts) else opts[i - 1]
        return None
    try:
        v = float(current)
    except (TypeError, ValueError):
        return None
    step = max(1, round((p["max"] - p["min"]) * 0.05))
    n = v + step if v + step <= p["max"] else v - step
    return str(int(n)) if float(n).is_integer() else str(n)


def is_image(p):
    return p["path"].startswith("/ISAPI/Image/")


def schedule_key(params):
    return next((k for k, p in params.items() if p.get("role") == "scene_schedule"), None)


JOURNAL = "verify_journal.json"


def _journal(path, entry):
    """Bitacora de verificacion: valores originales antes de cambiarlos, para
    restaurarlos si el proceso muere a mitad de una prueba."""
    if path is None:
        return
    if entry is None:
        if os.path.exists(path):
            os.remove(path)
        return
    data = json.load(open(path)) if os.path.exists(path) else {}
    data.update(entry)
    with open(path, "w") as f:
        json.dump(data, f)
    os.chmod(path, 0o600)


def recover(client, params, path, log):
    """Restaura lo que una verificacion interrumpida dejo a medias. El horario
    de escenas va al final (los valores de imagen exigen tenerlo desactivado)."""
    if not path or not os.path.exists(path):
        return 0
    data = json.load(open(path))
    sk = schedule_key(params)
    sched = data.pop("__schedule__", None)
    n = 0
    if data and sk:
        sp = params[sk]
        client.writable_paths.add(sp["path"])
        if client.read_value(sp["path"], sp["selector"]) != "disable":
            client.write_value(sp["path"], sp["selector"], "disable")
            sched = sched or "month"
    for k, e in data.items():
        client.writable_paths.add(e["path"])
        if client.read_value(e["path"], e["selector"]) != e["orig"]:
            client.write_value(e["path"], e["selector"], e["orig"])
            n += 1
            log(f"recuperacion: {k} restaurado a {e['orig']}")
    if sched and sched != "disable" and sk:
        sp = params[sk]
        client.writable_paths.add(sp["path"])
        client.write_value(sp["path"], sp["selector"], sched)
        log(f"recuperacion: horario de escenas restaurado a {sched}")
        n += 1
    os.remove(path)
    return n


def verify_writes(client, params, keys, log, journal=None):
    """Para cada parametro: cambia a un valor vecino, relee, restaura, relee.
    Marca write_verified solo si ambas relecturas coinciden. Siempre intenta
    restaurar el valor original aunque falle la prueba.

    Si la camara tiene activo el horario de escenas, se verifica primero ese
    interruptor, se desactiva para probar los parametros de imagen y al final
    se deja como estaba."""
    sk = schedule_key(params)
    keys = sorted(keys, key=lambda k: k != sk)
    sched_orig = None
    try:
        for k in keys:
            if sk and k != sk and is_image(params[k]) and sched_orig is None:
                sp = params[sk]
                client.writable_paths.add(sp["path"])
                sched_orig = client.read_value(sp["path"], sp["selector"])
                _journal(journal, {"__schedule__": sched_orig})
                if sched_orig != "disable":
                    client.write_value(sp["path"], sp["selector"], "disable")
                    log(f"horario de escenas desactivado para verificar ({sched_orig} -> disable)")
            _verify_one(client, params, k, log, journal)
    finally:
        if sched_orig not in (None, "disable"):
            sp = params[sk]
            _, back = client.write_value(sp["path"], sp["selector"], sched_orig)
            log(f"horario de escenas restaurado: {back}")
            if back != sched_orig:
                raise isapi.IsapiError(f"horario de escenas quedo en {back}, se esperaba {sched_orig}")
    _journal(journal, None)
    return params


def _verify_one(client, params, k, log, journal=None):
    p = params[k]
    client.writable_paths.add(p["path"])
    try:
        orig = client.read_value(p["path"], p["selector"])
        nv = neighbor(p, orig)
        if nv is None:
            p["write_verified"] = False
            p["verify_note"] = "sin valor vecino valido"
            return
        _journal(journal, {k: {"path": p["path"], "selector": p["selector"], "orig": orig}})
        try:
            _, got = client.write_value(p["path"], p["selector"], nv)
        finally:
            _, back = client.write_value(p["path"], p["selector"], orig)
        ok = (got == nv and back == orig)
        p["write_verified"] = ok
        p["verify_note"] = f"{orig}->{nv} leyo {got}; restaurado leyo {back}"
        log(f"verificacion {k}: {'OK' if ok else 'FALLO'} ({p['verify_note']})")
    except isapi.WriteForbidden as e:
        p["write_verified"] = False
        p["verify_note"] = str(e)
    except isapi.IsapiError as e:
        p["write_verified"] = False
        p["verify_note"] = str(e)[:200]
        log(f"verificacion {k}: error {e}")
        if isinstance(e, isapi.AuthLockout):
            raise
    time.sleep(1)
