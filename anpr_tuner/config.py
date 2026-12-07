"""Carga y valida cameras.yaml. Fail-safe: ante cualquier duda, modo observacion
y ningun parametro escribible."""
import os
import re
from dataclasses import dataclass, field

import yaml

# observation: solo mide. auto: control continuo (el panel lo enciende y apaga).
MODES = ("observation", "auto")
LEGACY_MODES = {"supervised": "auto", "commissioning": "auto", "production": "auto"}


class ConfigError(ValueError):
    pass


@dataclass
class Limit:
    minimum: float
    maximum: float
    max_step: float
    stabilization_seconds: int = 20


@dataclass
class Camera:
    id: str
    location: str
    env_prefix: str
    allowed_parameters: list = field(default_factory=list)
    limits: dict = field(default_factory=dict)
    operating_mode: str = "observation"
    default_max_step_fraction: float = 0.05  # paso = 5% del rango real si reglas.yaml no fija otro
    # zona del carril manual: rango del centro horizontal del vehiculo
    # (coordenadas 0-1000). Sin lane_x se usan las lineas de carril del VCA de
    # la camara. Fuera = otro carril: se registra pero no cuenta.
    lane_x: tuple = None

    def in_lane(self, vrect):
        if not self.lane_x or not vrect:
            return True
        try:
            cx = float(vrect["X"]) + float(vrect["width"]) / 2
        except (KeyError, ValueError, TypeError):
            return True
        if float(vrect.get("width") or 0) <= 0:
            return True
        return self.lane_x[0] <= cx <= self.lane_x[1]

    def may_change(self, param):
        return self.operating_mode == "auto" and (
            "*" in self.allowed_parameters or param in self.allowed_parameters)


@dataclass
class Settings:
    data_dir: str
    utc_offset_hours: float
    cameras: list
    retention_days: int = 14  # lecturas (solo numeros); la bitacora no se borra


def load(path):
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    base = os.path.dirname(os.path.abspath(path))
    g = raw.get("global", {})
    cams, ids = [], set()
    for c in raw.get("cameras", []):
        cid = c.get("id")
        if not cid or cid in ids:
            raise ConfigError(f"id de camara faltante o repetido: {cid!r}")
        ids.add(cid)
        # nombres de parametro = claves o roles de verified_params.json (salen
        # del descubrimiento contra la camara real). "all_verified" = todos.
        allowed = c.get("allowed_parameters", [])
        allowed = ["*"] if allowed == "all_verified" else list(allowed)
        limits = {}
        for p, lim in (c.get("limits") or {}).items():
            if not lim.get("enabled", True):
                continue
            L = Limit(float(lim["minimum"]), float(lim["maximum"]),
                      float(lim.get("maximum_step", lim.get("maximum_step_per_experiment", 1))),
                      int(lim.get("stabilization_seconds", 20)))
            if not (L.minimum <= L.maximum and L.max_step > 0):
                raise ConfigError(f"{cid}: limite incoherente para {p}")
            limits[p] = L
        # Sin "limits" un parametro usa el rango que reporta la propia camara;
        # los limites de la config solo lo acotan.
        mode = c.get("operating_mode", "observation")
        mode = LEGACY_MODES.get(mode, mode)
        if mode not in MODES:
            raise ConfigError(f"{cid}: operating_mode debe ser uno de {MODES}")
        lane_x = c.get("lane_x")
        if lane_x is not None:
            if not (isinstance(lane_x, list) and len(lane_x) == 2 and 0 <= lane_x[0] < lane_x[1] <= 1000):
                raise ConfigError(f"{cid}: lane_x debe ser [min, max] dentro de 0-1000")
            lane_x = (float(lane_x[0]), float(lane_x[1]))
        prefix = c.get("env_prefix") or ("CAM_" + re.sub(r"\W", "_", cid).upper())
        cams.append(Camera(
            id=cid, location=c.get("location", ""), env_prefix=prefix,
            allowed_parameters=allowed, limits=limits, operating_mode=mode,
            default_max_step_fraction=float(c.get("default_max_step_fraction", 0.05)),
            lane_x=lane_x))
    dd = g.get("data_dir", "data")
    return Settings(data_dir=dd if os.path.isabs(dd) else os.path.join(base, dd),
                    utc_offset_hours=float(g.get("utc_offset_hours", -6)),
                    cameras=cams, retention_days=int(g.get("retention_days", 14)))


def read_env(path):
    """Lee .env (KEY=VALUE). Exige permisos 600: las credenciales no pueden ser
    legibles por otros usuarios del equipo."""
    if not os.path.exists(path):
        raise ConfigError(f"no existe {path} (copiar .env.example y completar)")
    if os.stat(path).st_mode & 0o077:
        raise ConfigError(f"{path} debe tener permisos 600 (chmod 600 {path})")
    env = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def write_env(path, updates):
    """Actualiza/agrega claves en .env preservando el resto (valor None = quitar).
    Escritura atomica, permisos 600."""
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    seen = set()
    out = []
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if k in updates:
            if updates[k] is not None:  # None = quitar la clave
                out.append(f"{k}={updates[k]}")
            seen.add(k)
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in updates.items() if k not in seen and v is not None]
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)


HOST_RE = re.compile(r"^(\d{1,3}(\.\d{1,3}){3}|[A-Za-z0-9.-]{1,253})(:\d{1,5})?$")


def camera_credentials(env, cam):
    """Variables <PREFIJO>_HOST/_USER/_PASS (opcional _SCHEME), p.ej.
    CAM_ENTRADA_PRINCIPAL_HOST. Las variables de entorno del proceso tienen
    prioridad sobre el archivo .env."""
    out = {}
    for k in ("HOST", "USER", "PASS", "SCHEME"):
        key = f"{cam.env_prefix}_{k}"
        out[k.lower()] = os.environ.get(key) or env.get(key)
    missing = [f"{cam.env_prefix}_{k}" for k in ("HOST", "USER", "PASS") if not out[k.lower()]]
    if missing:
        raise ConfigError(f"faltan en .env: {missing}")
    out["scheme"] = out["scheme"] or "http"
    return out


SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")


def slug(name):
    """'Salida principal' -> 'salida_principal' (id de camara)."""
    import unicodedata
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9]+", "_", s)).strip("_")[:40]


def add_camera_text(path, cid, location):
    """Texto de cameras.yaml con una camara nueva al final, copiando modo,
    parametros permitidos y limites de la primera camara (sin zona de carril:
    es de cada camara). Valida el resultado; no escribe."""
    with open(path) as f:
        text = f.read()
    raw = yaml.safe_load(text) or {}
    cams = raw.get("cameras") or []
    if not cams:
        raise ConfigError("cameras.yaml no tiene una camara de referencia")
    if not SLUG_RE.match(cid or ""):
        raise ConfigError("Nombre inválido: usar letras y números")
    if any(c.get("id") == cid for c in cams):
        raise ConfigError(f"Ya existe una cámara llamada {cid}")
    if list(raw)[-1] != "cameras":
        raise ConfigError("cameras.yaml: 'cameras' debe ser la ultima seccion")
    block = {k: v for k, v in cams[0].items()
             if k not in ("id", "location", "env_prefix", "lane_x", "known_plates")}
    block = dict({"id": cid, "location": str(location)[:80]}, **block)
    dumped = yaml.safe_dump([block], sort_keys=False, allow_unicode=True, default_flow_style=None)
    new = text.rstrip("\n") + "\n\n  # agregada desde el panel\n" + "".join(
        "  " + ln + "\n" for ln in dumped.splitlines())
    return new


def write_camera_text(path, text):
    """Escribe cameras.yaml de forma atomica guardando la version anterior."""
    import shutil
    shutil.copy2(path, path + ".bak")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def load_text(text, path):
    """Carga una config desde texto (para validar antes de escribir)."""
    import tempfile
    d = os.path.dirname(os.path.abspath(path))
    with tempfile.NamedTemporaryFile("w", dir=d, suffix=".yaml", delete=False) as f:
        f.write(text)
    try:
        return load(f.name)
    finally:
        os.remove(f.name)


def _camera_span(lines, cid):
    """(inicio, fin) de las lineas del bloque de una camara en cameras.yaml,
    con el comentario '# agregada desde el panel' que la precede."""
    pat = re.compile(r"^(\s*)-\s+id:\s*['\"]?" + re.escape(cid) + r"['\"]?\s*(#.*)?$")
    for i, ln in enumerate(lines):
        m = pat.match(ln)
        if not m:
            continue
        ind = len(m.group(1))
        end = len(lines)
        for j in range(i + 1, len(lines)):
            t = lines[j]
            if t.strip() and len(t) - len(t.lstrip()) <= ind:
                end = j
                break
        while end > i + 1 and not lines[end - 1].strip():
            end -= 1
        start = i
        if i > 0 and lines[i - 1].strip() == "# agregada desde el panel":
            start = i - 1
        return start, end, ind
    raise ConfigError(f"no se encontró la cámara {cid} en cameras.yaml")


def rename_camera_text(path, cid, name):
    """cameras.yaml con otro nombre visible (location) para una camara. El id
    no cambia: de el dependen sus datos y credenciales."""
    import json
    name = " ".join(str(name).split())[:80]
    if not name:
        raise ConfigError("El nombre no puede quedar vacío")
    with open(path) as f:
        lines = f.read().splitlines()
    start, end, ind = _camera_span(lines, cid)
    val = json.dumps(name, ensure_ascii=False)  # cadena YAML entre comillas dobles
    loc = re.compile(r"^\s{%d}location:" % (ind + 2))
    for j in range(start, end):
        if loc.match(lines[j]):
            lines[j] = " " * (ind + 2) + "location: " + val
            break
    else:
        idl = next(j for j in range(start, end) if re.match(r"^\s*-\s+id:", lines[j]))
        lines.insert(idl + 1, " " * (ind + 2) + "location: " + val)
    text = "\n".join(lines) + "\n"
    cam = next(c for c in load_text(text, path).cameras if c.id == cid)
    if cam.location != name:
        raise ConfigError("no se pudo cambiar el nombre")
    return text


def remove_camera_text(path, cid):
    """cameras.yaml sin una camara (debe quedar al menos una)."""
    if len(load(path).cameras) < 2:
        raise ConfigError("Debe quedar al menos una cámara")
    with open(path) as f:
        lines = f.read().splitlines()
    start, end, _ = _camera_span(lines, cid)
    del lines[start:end]
    while start < len(lines) and start > 0 and not lines[start].strip() and not lines[start - 1].strip():
        del lines[start]
    text = "\n".join(lines).rstrip("\n") + "\n"
    ids = [c.id for c in load_text(text, path).cameras]
    if cid in ids or not ids:
        raise ConfigError("Debe quedar al menos una cámara")
    return text
