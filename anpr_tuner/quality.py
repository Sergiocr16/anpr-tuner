"""Metricas de imagen de la placa y la escena.

Todas son ESTIMACIONES a partir de pixeles (no mediciones de la camara):
tamano de placa, exposicion, contraste, nitidez, ruido y desenfoque direccional.
"""
import io
import re

import numpy as np
from PIL import Image

# Tamano de placa minimo razonable para OCR (ancho en px). Referencia de trabajo,
# ajustable en la config; no es un dato del fabricante.
TARGET_PLATE_WIDTH = 130

# Formatos de placa de Costa Rica (evidencia DEBIL, no validacion): particular
# ABC123 / 123456, y prefijos de placas especiales (CL, C, TA, TSJ, MOT, CD, ...).
CR_PATTERNS = [re.compile(p) for p in (
    r"^[A-Z]{3}\d{3}$", r"^\d{3,6}$",
    r"^(CL|C|TA|TSJ|MOT|M|CD|CC|PE|AB|SM|SJB|GOB|RE|VE|PH|EE|BUS)\d{2,6}$",
    r"^[A-Z]{1,3}\d{3,6}$",
)]


def plate_format_ok(text):
    return bool(text) and any(p.match(text) for p in CR_PATTERNS)


def _gray(im):
    return np.asarray(im.convert("L"), dtype=np.float32)


def _noise_sigma(g):
    """Estimador de ruido de Immerkaer (1996)."""
    if g.shape[0] < 3 or g.shape[1] < 3:
        return 0.0
    k = (g[:-2, :-2] - 2 * g[:-2, 1:-1] + g[:-2, 2:]
         - 2 * g[1:-1, :-2] + 4 * g[1:-1, 1:-1] - 2 * g[1:-1, 2:]
         + g[2:, :-2] - 2 * g[2:, 1:-1] + g[2:, 2:])
    h, w = g.shape
    return float(np.sqrt(np.pi / 2) * np.abs(k).sum() / (6 * (w - 2) * (h - 2)))


def plate_metrics(jpeg):
    im = Image.open(io.BytesIO(jpeg))
    g = _gray(im)
    h, w = g.shape
    p5, p95 = np.percentile(g, [5, 95])
    contrast = float(p95 - p5)
    lap = (-4 * g[1:-1, 1:-1] + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:])
    # nitidez relativa: energia de bordes normalizada por contraste (independiente
    # del brillo); valores bajos = desenfoque optico o por movimiento
    sharp = float(lap.var() / max(contrast, 10) ** 2 * 1000)
    gx = np.abs(np.diff(g, axis=1)).mean()
    gy = np.abs(np.diff(g, axis=0)).mean()
    aniso = float(min(gx, gy) / max(gx, gy, 1e-6))
    # letra sobre fondo: en la franja central (letras y fondo, sin marco) el
    # percentil 10 es la letra y el 90 el fondo. Placa bien expuesta de noche
    # ~0.1-0.25; con el IR quemando la placa la letra se vuelve gris (>0.4)
    band = g[int(h * 0.3):int(h * 0.75), int(w * 0.15):int(w * 0.85)]
    letra = fondo = None
    if band.size >= 100:
        b10, b90 = np.percentile(band, [10, 90])
        letra = round(float(b10 / max(b90, 1.0)), 3)
        fondo = round(float(b90), 1)  # quemada: fondo saturado; movida: fondo gris
    return {
        "plate_w": w, "plate_h": h,
        "mean": round(float(g.mean()), 1), "contrast": round(contrast, 1),
        "clip_hi": round(float((g >= 250).mean()), 4),
        "clip_lo": round(float((g <= 5).mean()), 4),
        "sharp": round(sharp, 2), "noise": round(_noise_sigma(g), 2),
        "grad_ratio": round(aniso, 3), "gx": round(float(gx), 2), "gy": round(float(gy), 2),
        "letra": letra, "fondo": fondo,
    }


def scene_metrics(jpeg):
    im = Image.open(io.BytesIO(jpeg))
    rgb = np.asarray(im.convert("RGB"), dtype=np.float32)
    h = rgb.shape[0]
    rgb = rgb[: int(h * 0.85)]  # excluir franja OSD inferior
    g = rgb.mean(axis=2)
    sat = float((rgb.max(axis=2) - rgb.min(axis=2)).mean())
    return {"scene_w": im.size[0], "scene_h": im.size[1],
            "scene_mean": round(float(g.mean()), 1), "scene_sat": round(sat, 2),
            "scene_clip_hi": round(float((g >= 250).mean()), 4)}


def lighting(sm, hour):
    """Condicion de iluminacion estimada por la imagen y la hora local."""
    if sm is None:
        return "desconocida"
    if sm["scene_sat"] < 4:
        return "noche_ir"
    m = sm["scene_mean"]
    if m < 60:
        return "baja_luz"
    if m > 170 or sm["scene_clip_hi"] > 0.08:
        return "luz_intensa"
    if hour < 8:
        return "amanecer"
    if hour >= 16:
        return "atardecer"
    return "dia"


def diagnose(pm, target_w=TARGET_PLATE_WIDTH):
    """Problemas probables (A-F del documento) de UNA captura de placa."""
    if pm is None:
        return []
    out = []
    if pm["plate_w"] < target_w:
        out.append("F_placa_pequena")
    if pm["clip_hi"] > 0.08 or pm["mean"] > 200:
        out.append("A_sobreexposicion")
    if pm["mean"] < 55 or (pm["contrast"] < 40 and pm["mean"] < 90):
        out.append("B_subexposicion")
    if pm["grad_ratio"] < 0.45 and pm["sharp"] < 40:
        out.append("C_motion_blur")
    elif pm["sharp"] < 25:
        out.append("D_desenfoque")
    if pm["noise"] > 6:
        out.append("E_ruido")
    return out


def quality_score(pm, target_w=TARGET_PLATE_WIDTH):
    """0..1, solo para desempatar entre configuraciones con tasa de lectura
    equivalente. Nunca reemplaza la tasa de lectura."""
    if pm is None:
        return 0.0
    size = min(pm["plate_w"] / target_w, 1.0)
    sharp = min(pm["sharp"] / 80.0, 1.0)
    expo = max(0.0, 1 - abs(pm["mean"] - 128) / 128) * (1 - min(pm["clip_hi"] * 5, 1))
    contrast = min(pm["contrast"] / 120.0, 1.0)
    noise = max(0.0, 1 - pm["noise"] / 12.0)
    return round(0.35 * size + 0.25 * sharp + 0.15 * expo + 0.15 * contrast + 0.10 * noise, 4)


def lane_lines(raw):
    """Documento vehicleDetect -> lineas de carril [((x1,y1),(x2,y2)), ...] en
    coordenadas 0-1000. None si no hay al menos 2 lineas de 2 puntos."""
    from . import isapi
    root, _ = isapi.parse_xml(raw)
    lines = []
    for lane in root.iter("Lane"):
        pts = [(float(c.find("positionX").text), float(c.find("positionY").text))
               for c in lane.iter("RegionCoordinates")]
        if len(pts) != 2 or pts[0][1] == pts[1][1]:
            return None
        lines.append(tuple(pts))
    return lines if len(lines) >= 2 else None


def _x_at(line, y):
    (x1, y1), (x2, y2) = line
    return x1 + (x2 - x1) * (y - y1) / (y2 - y1)


def in_lane_zone(lines, vrect):
    """Punto inferior central del vehiculo (donde toca el piso) entre la primera
    y la ultima linea de carril de la camara. Sin datos: cuenta."""
    if not lines or not vrect:
        return True
    try:
        x, y, w, h = (float(vrect[k]) for k in ("X", "Y", "width", "height"))
    except (KeyError, ValueError, TypeError):
        return True
    if w <= 0 or h <= 0:
        return True
    bx, by = x + w / 2, y + h
    xs = sorted(_x_at(l, by) for l in lines)
    return xs[0] <= bx <= xs[-1]


def zone_metrics(jpeg, vrect):
    """Brillo de la zona donde suele ir la placa (franja central baja del
    vehiculo) en la foto completa. Sirve cuando la camara no detecto placa y
    no hay recorte. vrect: rectangulo del vehiculo en coordenadas 0-1000."""
    try:
        x, y, w, h = (float(vrect[k]) for k in ("X", "Y", "width", "height"))
    except (KeyError, ValueError, TypeError):
        return {}
    if w <= 0 or h <= 0:
        return {}
    g = _gray(Image.open(io.BytesIO(jpeg)))
    H, W = g.shape
    x0, x1 = int((x + w * 0.3) / 1000 * W), int((x + w * 0.7) / 1000 * W)
    y0, y1 = int((y + h * 0.5) / 1000 * H), int((y + h) / 1000 * H)
    z = g[max(0, y0):min(H, y1), max(0, x0):min(W, x1)]
    if z.size < 100:
        return {}
    return {"zone_mean": round(float(z.mean()), 1),
            "zone_clip_hi": round(float((z >= 250).mean()), 4),
            "zone_p95": round(float(np.percentile(z, 95)), 1)}


def thumb(jpeg, vrect=None, width=360):
    """Miniatura JPEG en memoria para el panel (nunca va a disco). Con vrect
    recorta la mitad baja del vehiculo en la foto completa: es lo que se
    muestra cuando la camara no detecto placa y no mando recorte."""
    try:
        im = Image.open(io.BytesIO(jpeg))
        if vrect is None:
            im.draft("RGB", (width, width))  # decodifica ya reducida: mucho mas rapido en la Pi
        im = im.convert("RGB")
        if vrect is not None:
            x, y, w, h = (float(vrect[k]) for k in ("X", "Y", "width", "height"))
            W, H = im.size
            box = (int(x / 1000 * W), int((y + h * 0.4) / 1000 * H),
                   int((x + w) / 1000 * W), int((y + h) / 1000 * H))
            if box[2] - box[0] < 20 or box[3] - box[1] < 20:
                return None
            im = im.crop(box)
        if im.width > width:
            im = im.resize((width, max(1, round(im.height * width / im.width))))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=80)
        return out.getvalue()
    except Exception:
        return None


def split_images(images, pictures):
    """Identifica recorte de placa y escena entre las imagenes del evento."""
    if not images:
        return None, None
    crop = scene = None
    for name, data in images.items():
        n = name.lower()
        if "plate" in n or "licenseplate" in n:
            crop = data
        elif "vehicle" in n or "detection" in n or "scene" in n:
            scene = data
    if crop is None or scene is None:
        rest = sorted((d for d in images.values() if d is not crop and d is not scene), key=len)
        if crop is None and scene is None:
            crop = rest.pop(0) if len(rest) > 1 else None
        if scene is None and rest:
            scene = rest[-1]
    # sin foto completa la escena queda vacia: medir la luz sobre el recorte
    # de la placa (que con IR siempre brilla) clasificaria mal la iluminacion
    return crop, scene


def _one_edit(a, b):
    """True si a y b difieren en exactamente un caracter (cambio, falta o sobra)."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    if len(a) > len(b):
        a, b = b, a
    for i in range(len(b)):
        if b[:i] + b[i + 1:] == a:
            return True
    return False


def resident_labels(counts):
    """Validacion por repeticion (residentes de un condominio pasan seguido).
    counts: {texto leido: veces}. Devuelve {texto: 1 correcta | 0 mal leida}.
    - mal leida: a un caracter de otra lectura vista >=2 veces y al menos el
      doble de veces (CCQ385 x1 junto a CCO385 x3);
    - correcta: vista >=2 veces y sin una vecina que la domine;
    - una lectura unica sin vecinas (visita) queda sin etiqueta."""
    out = {}
    for r, n in counts.items():
        if not r:
            continue
        if any(m >= 2 and m >= 2 * n and _one_edit(r, c) for c, m in counts.items()):
            out[r] = 0
        elif n >= 2:
            out[r] = 1
    return out
