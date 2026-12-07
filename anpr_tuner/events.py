"""Eventos ANPR directo de la camara via alertStream (GET de larga duracion,
multipart). Solo lectura; una conexion a la vez.

El formato exacto varia por firmware: el parser busca por nombre local en todo
el documento (XML o JSON) y guarda los primeros eventos crudos en disco para
verificarlo contra la camara real (data/<cam>/raw_events/).
"""
import json
import os
import re
import threading
import time
import xml.etree.ElementTree as ET

from . import isapi

ALERT_STREAM = "/ISAPI/Event/notification/alertStream"


def _headers(block):
    h = {}
    for line in block.decode("latin-1").split("\r\n"):
        if ":" in line:
            k, v = line.split(":", 1)
            h[k.strip().lower()] = v.strip()
    return h


def _chunks(resp, n):
    """Lo que haya llegado, sin esperar a juntar n bytes. iter_content(n)
    bloquea hasta n bytes: con latidos de ~560 bytes retrasaba los eventos
    varios minutos (visto en firmware V5.8.61)."""
    raw = getattr(resp, "raw", None)
    if raw is not None and hasattr(raw, "read1"):
        while True:
            b = raw.read1(n)
            if not b:
                return
            yield b
    else:
        yield from resp.iter_content(n)


def iter_parts(resp, chunk=16384):
    """Divide un multipart continuo en (headers, body)."""
    ct = resp.headers.get("Content-Type", "")
    m = re.search(r'boundary="?([^";]+)"?', ct)
    if not m:
        raise isapi.IsapiError(f"alertStream sin boundary (Content-Type={ct!r})")
    delim = b"--" + m.group(1).encode()
    buf = b""
    for data in _chunks(resp, chunk):
        buf += data
        while True:
            start = buf.find(delim)
            if start < 0:
                buf = buf[-len(delim):]
                break
            hdr_end = buf.find(b"\r\n\r\n", start)
            if hdr_end < 0:
                break
            h = _headers(buf[start + len(delim):hdr_end])
            body_start = hdr_end + 4
            n = h.get("content-length")
            if n and n.isdigit():
                end = body_start + int(n)
                if len(buf) < end:
                    break
                body = buf[body_start:end]
                buf = buf[end:]
            else:
                nxt = buf.find(delim, body_start)
                if nxt < 0:
                    break
                body = buf[body_start:nxt].rstrip(b"\r\n")
                buf = buf[nxt:]
            yield h, body


def _xml_fields(body):
    root, _ = isapi.parse_xml(body)
    flat = {}
    for el in root.iter():
        if len(el) == 0 and el.text and el.text.strip():
            flat.setdefault(el.tag, el.text.strip())
    pics = []
    for pi in root.iter("pictureInfo"):
        d = {c.tag: (c.text or "").strip() for c in pi if len(c) == 0}
        for key, tags in (("rect", ("AbsoluteHigh", "plateRect", "Rect")),
                          ("vehicle_rect", ("vehicelRect", "vehicleRect"))):  # vehicel: asi lo escribe la camara
            rect = next((pi.find(t) for t in tags if pi.find(t) is not None), None)
            if rect is not None:
                d[key] = {c.tag: (c.text or "").strip() for c in rect}
        pics.append(d)
    return flat, pics


def _json_fields(body):
    obj = json.loads(body)
    flat = {}

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if isinstance(v, (dict, list)):
                    walk(v)
                else:
                    flat.setdefault(k, v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(obj)
    return flat, []


def parse_event(body, ctype):
    """Devuelve dict normalizado o None si no es un evento ANPR/vehiculo."""
    try:
        flat, pics = (_json_fields(body) if "json" in ctype else _xml_fields(body))
    except (ET.ParseError, ValueError):
        return None
    et = str(flat.get("eventType", "")).lower()
    if et not in ("anpr", "vehicledetection", "vehicledetect", "trafficevent"):
        return None
    plate = str(flat.get("licensePlate", "") or "").strip()
    if plate.lower() in ("unknown", "none", "", "noplate"):
        plate = ""
    conf = flat.get("confidenceLevel")
    return {
        "event_type": et,
        "camera_time": str(flat.get("dateTime", "")),
        "plate": plate.upper().replace(" ", "").replace("-", ""),
        "confidence": int(float(conf)) if conf not in (None, "") else None,
        "direction": str(flat.get("direction", "") or ""),
        "plate_type": str(flat.get("plateType", "") or ""),
        "plate_color": str(flat.get("plateColor", "") or ""),
        "vehicle_type": str(flat.get("vehicleType", "") or ""),
        # tipo de vehiculo y marcas de dos/tres ruedas: categorias, no datos personales
        "two_wheel": str(flat.get("twoWheelVehicle", "") or ""),
        "three_wheel": str(flat.get("threeWheelVehicle", "") or ""),
        "lane": str(flat.get("laneNo", flat.get("driveChan", flat.get("line", ""))) or ""),
        "vehicle_rect": next((p["vehicle_rect"] for p in pics if p.get("vehicle_rect")), None),
        "pictures": pics,
        "images": {},  # nombre -> bytes, se completa con las partes jpeg
    }


class AlertStream(threading.Thread):
    """Hilo que mantiene UNA conexion alertStream y entrega eventos completos
    (con sus imagenes) a on_event. Reconecta con espera creciente."""

    def __init__(self, client, raw_dir, on_event, log, attach_window=4.0, on_detect=None):
        super().__init__(daemon=True)
        self.client, self.raw_dir, self.on_event, self.log = client, raw_dir, on_event, log
        self.on_detect = on_detect  # al llegar el XML del evento (antes de sus fotos)
        self.attach_window = attach_window
        self.stop_flag = threading.Event()
        self.last_seen = 0.0  # ultimo dato recibido (latido)
        self.connected = False
        self.error = None
        self._parts_noted = 0
        self._struct_noted = 0

    def _note_structure(self, body):
        """Diagnostico sin datos personales: nombres de las etiquetas de los
        primeros eventos (nunca sus valores), para saber que manda el firmware."""
        if self._struct_noted >= 3:
            return
        self._struct_noted += 1
        try:
            root, _ = isapi.parse_xml(body)
            tags = sorted({el.tag for el in root.iter()})
        except Exception:
            return
        os.makedirs(self.raw_dir, mode=0o700, exist_ok=True)
        with open(os.path.join(self.raw_dir, "estructura.log"), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(tags)}\n")

    def _note_part(self, h, body):
        """Diagnostico sin datos personales: tipo y tamano de las partes que no
        son eventos ANPR (primeras 200), para entender el formato del firmware."""
        if self._parts_noted >= 200 or b"<eventType>videoloss<" in body:
            return  # videoloss = latido periodico de la camara
        self._parts_noted += 1
        os.makedirs(self.raw_dir, mode=0o700, exist_ok=True)
        root = ""
        if body[:1] == b"<":
            m = re.search(rb"<eventType>([^<]{0,40})<", body)
            root = m.group(1).decode("latin-1") if m else "xml"
        with open(os.path.join(self.raw_dir, "partes.log"), "a") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {h.get('content-type', '-')!r} "
                    f"{len(body)} bytes {root}\n")

    def run(self):
        backoff = 5
        while not self.stop_flag.is_set():
            pending, pending_at = None, 0.0
            try:
                resp = self.client.stream(ALERT_STREAM)
                if resp.status_code != 200:
                    raise isapi.IsapiError(f"alertStream -> {resp.status_code}")
                self.connected, self.error, backoff = True, None, 5
                self.log("alertStream conectado")
                for h, body in iter_parts(resp):
                    self.last_seen = time.time()
                    if self.stop_flag.is_set():
                        break
                    ct = h.get("content-type", "")
                    if "image" not in ct and body[:3] == b"\xff\xd8\xff":
                        ct = "image/jpeg"  # JPG con otro Content-Type
                    # los latidos periodicos de la camara sirven para cerrar
                    # el evento pendiente aunque no llegue otro vehiculo
                    if (pending is not None and "image" not in ct
                            and time.time() - pending_at >= self.attach_window):
                        self.on_event(pending)
                        pending = None
                    if "image" in ct:
                        if pending is not None and time.time() - pending_at < self.attach_window:
                            name = (h.get("content-id") or h.get("content-disposition", "")
                                    or f"img{len(pending['images'])}")
                            pending["images"][name] = body
                        continue
                    ev = parse_event(body, ct)
                    if ev is None:
                        self._note_part(h, body)
                        continue  # latidos (videoloss), otros eventos
                    if pending is not None:
                        self.on_event(pending)
                    self._note_structure(body)
                    ev["received_ts"] = time.time()
                    if self.on_detect:
                        try:
                            self.on_detect(ev)
                        except Exception as e:
                            self.log(f"error en on_detect: {type(e).__name__}: {e}")
                    pending, pending_at = ev, time.time()
                if pending is not None:
                    self.on_event(pending)
                resp.close()
            except isapi.AuthLockout as e:
                self.error = str(e)
                self.connected = False
                self.log(f"alertStream detenido: {e}")
                return
            except Exception as e:  # red, timeout de lectura, parseo
                self.error = f"{type(e).__name__}: {str(e)[:150]}"
                if pending is not None:
                    self.on_event(pending)
            self.connected = False
            self.log(f"alertStream desconectado ({self.error}); reintento en {backoff}s")
            self.stop_flag.wait(backoff)
            backoff = min(backoff * 2, 120)

    def stop(self):
        self.stop_flag.set()
