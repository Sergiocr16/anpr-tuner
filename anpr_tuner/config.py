"""Carga y valida cameras.yaml. Fail-safe: ante cualquier duda, modo observacion
y ningun parametro escribible."""
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, time

import yaml

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
# observation: solo mide. supervised: propone y espera aprobacion.
# commissioning: puesta en marcha, experimenta y revierte solo (autorizado por el
# usuario). production: horario congelado, cambios conservadores.
MODES = ("observation", "supervised", "commissioning", "production")
OPTICAL = {"zoom", "focus"}  # tras cambiar zoom hay que re-enfocar y re-medir

class ConfigError(ValueError):
    pass


def _hhmm(s):
    try:
        return datetime.strptime(str(s), "%H:%M").time()
    except ValueError:
        raise ConfigError(f"hora invalida: {s!r} (formato HH:MM)")


@dataclass
class Window:
    name: str
    days: list
    start: time
    end: time

    def contains(self, dt):
        """True si dt (hora local) cae en la ventana. Soporta ventanas que
        cruzan medianoche (end < start): el dia que cuenta es el del inicio."""
        t, wd = dt.time(), DAYS[dt.weekday()]
        if self.start <= self.end:
            return wd in self.days and self.start <= t < self.end
        prev = DAYS[(dt.weekday() - 1) % 7]
        return (wd in self.days and t >= self.start) or (prev in self.days and t < self.end)


@dataclass
class Limit:
    minimum: float
    maximum: float
    max_step: float
    stabilization_seconds: int = 20
    autonomous_allowed: bool = False  # solo zoom/focus: default exige humano


@dataclass
class Camera:
    id: str
    location: str
    env_prefix: str
    windows: list
    interval_minutes: int = 30
    minimum_vehicle_samples: int = 30
    best_results_to_keep: int = 3
    allowed_parameters: list = field(default_factory=list)
    limits: dict = field(default_factory=dict)
    change_cooldown_minutes: int = 15
    max_changes_per_day: int = 8
    operating_mode: str = "observation"
    known_plates: list = field(default_factory=list)  # placas de prueba validadas
    auto_rollback_drop: float = 0.20  # caida absoluta de tasa que fuerza revertir
    default_max_step_fraction: float = 0.10  # paso max = 10% del rango real
    baseline_samples: int = 30  # vehiculos de linea base por franja
    session_hours: float = 24  # duracion de una prueba iniciada desde el panel
    # zona del carril manual: rango del centro horizontal del vehiculo
    # (coordenadas 0-1000). Sin lane_x se usan las lineas de carril del VCA de
    # la camara. Fuera = otro carril: se guarda pero no cuenta.
    lane_x: tuple = None
    # Modo bajo transito (condominios pequenos): se afina por grupo de luz
    # (light_groups: grupo -> ventanas) en vez de por ventana, se mide con
    # lecturas confirmadas por repeticion (residentes) y se decide en cuanto la
    # diferencia es clara. Un experimento puede durar varios dias: se pausa al
    # salir de su grupo y se reanuda al volver. "auto" = activo si pasan menos
    # de low_traffic_per_day vehiculos por dia (ultimos 7 dias).
    low_traffic: str = "auto"
    low_traffic_per_day: int = 150
    low_traffic_min_samples: int = 8
    low_traffic_max_samples: int = 40
    low_traffic_max_days: float = 5
    low_traffic_session_hours: float = 168
    light_groups: dict = field(default_factory=dict)

    def group_of(self, wname):
        """(grupo, ventanas) al que pertenece una ventana; sin grupo, ella sola."""
        for g, ws in self.light_groups.items():
            if wname in ws:
                return g, list(ws)
        return wname, [wname]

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
        return self.operating_mode in ("commissioning", "production", "supervised") and (
            "*" in self.allowed_parameters or param in self.allowed_parameters)

    def autonomous(self):
        return self.operating_mode in ("commissioning", "production")

    def window_at(self, dt):
        return next((w for w in self.windows if w.contains(dt)), None)

    def slot_at(self, dt):
        """Franja de analisis: ventana + bloque de interval_minutes."""
        w = self.window_at(dt)
        if not w:
            return None
        m = dt.hour * 60 + dt.minute
        s = (m // self.interval_minutes) * self.interval_minutes
        e = s + self.interval_minutes
        return f"{w.name} {s // 60:02d}:{s % 60:02d}-{(e // 60) % 24:02d}:{e % 60:02d}"


@dataclass
class Settings:
    data_dir: str
    utc_offset_hours: float
    cameras: list
    retention_days: int = 30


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
        wins = []
        for w in c.get("tuning_windows", []):
            days = [d.lower() for d in w.get("days", DAYS)]
            bad = [d for d in days if d not in DAYS]
            if bad:
                raise ConfigError(f"{cid}: dias invalidos {bad}")
            wins.append(Window(w["name"], days, _hhmm(w["start"]), _hhmm(w["end"])))
        # nombres de parametro = claves de verified_params.json (salen del
        # descubrimiento contra la camara real). "all_verified" = todos.
        allowed = c.get("allowed_parameters", [])
        allowed = ["*"] if allowed == "all_verified" else list(allowed)
        limits = {}
        for p, lim in (c.get("limits") or {}).items():
            if not lim.get("enabled", True):
                continue
            L = Limit(float(lim["minimum"]), float(lim["maximum"]),
                      float(lim["maximum_step_per_experiment"]),
                      int(lim.get("stabilization_seconds", 20)),
                      bool(lim.get("autonomous_allowed", False)))
            if not (L.minimum <= L.maximum and L.max_step > 0):
                raise ConfigError(f"{cid}: limite incoherente para {p}")
            limits[p] = L
        # Sin "limits" un parametro numerico usa el rango que reporta la propia
        # camara y default_max_step; los limites de la config solo lo acotan.
        mode = c.get("operating_mode", "observation")
        if mode not in MODES:
            raise ConfigError(f"{cid}: operating_mode debe ser uno de {MODES}")
        lane_x = c.get("lane_x")
        if lane_x is not None:
            if not (isinstance(lane_x, list) and len(lane_x) == 2 and 0 <= lane_x[0] < lane_x[1] <= 1000):
                raise ConfigError(f"{cid}: lane_x debe ser [min, max] dentro de 0-1000")
            lane_x = (float(lane_x[0]), float(lane_x[1]))
        lt = str(c.get("low_traffic", "auto")).lower()
        lt = {"true": "on", "false": "off"}.get(lt, lt)
        if lt not in ("auto", "on", "off"):
            raise ConfigError(f"{cid}: low_traffic debe ser auto, on u off")
        groups, seen = {}, set()
        names = {w.name for w in wins}
        for gname, ws in (c.get("light_groups") or {}).items():
            ws = list(ws or [])
            bad = [w for w in ws if w not in names or w in seen]
            if bad or not ws:
                raise ConfigError(f"{cid}: light_groups.{gname}: ventanas desconocidas o repetidas {bad}")
            seen.update(ws)
            groups[str(gname)] = ws
        prefix = c.get("env_prefix") or ("CAM_" + re.sub(r"\W", "_", cid).upper())
        cams.append(Camera(
            id=cid, location=c.get("location", ""),
            env_prefix=prefix,
            windows=wins,
            interval_minutes=int(c.get("interval_minutes", 30)),
            minimum_vehicle_samples=int(c.get("minimum_vehicle_samples", 30)),
            best_results_to_keep=int(c.get("best_results_to_keep", 3)),
            allowed_parameters=allowed, limits=limits,
            change_cooldown_minutes=int(c.get("change_cooldown_minutes", 15)),
            max_changes_per_day=int(c.get("max_changes_per_day", 8)),
            operating_mode=mode,
            known_plates=[p.upper().replace("-", "").replace(" ", "")
                          for p in c.get("known_plates", [])],
            auto_rollback_drop=float(c.get("auto_rollback_drop", 0.20)),
            default_max_step_fraction=float(c.get("default_max_step_fraction", 0.10)),
            session_hours=float(c.get("session_hours", 24)),
            lane_x=lane_x,
            low_traffic=lt,
            low_traffic_per_day=int(c.get("low_traffic_per_day", 150)),
            low_traffic_min_samples=int(c.get("low_traffic_min_samples", 8)),
            low_traffic_max_samples=int(c.get("low_traffic_max_samples", 40)),
            low_traffic_max_days=float(c.get("low_traffic_max_days", 5)),
            low_traffic_session_hours=float(c.get("low_traffic_session_hours", 168)),
            light_groups=groups,
            baseline_samples=int(c.get("baseline_samples",
                                       c.get("minimum_vehicle_samples", 30))),
        ))
    dd = g.get("data_dir", "data")
    return Settings(data_dir=dd if os.path.isabs(dd) else os.path.join(base, dd),
                    utc_offset_hours=float(g.get("utc_offset_hours", -6)),
                    cameras=cams, retention_days=int(g.get("retention_days", 30)))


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
    """Actualiza/agrega claves en .env preservando el resto. Escritura atomica,
    permisos 600."""
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    seen = set()
    out = []
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if k in updates:
            out.append(f"{k}={updates[k]}")
            seen.add(k)
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in updates.items() if k not in seen]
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
    """Texto de cameras.yaml con una camara nueva al final, copiando bloques,
    grupos de luz, modo y limites de la primera camara (sin zona de carril ni
    placas conocidas: son de cada camara). Valida el resultado; no escribe."""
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
