"""Control continuo: funciones puras que deciden con las reglas de reglas.yaml.

No hablan con la camara ni con la base: reciben lecturas (dicts con numeros)
y devuelven que problema hay, que palanca mover y si un cambio se conserva.
El motor (engine.Agent) las llama y es el unico que escribe.

Lectura = {"ts", "read", "format_ok", "suspect", "m": {metricas}}.
Una lectura cuenta como buena si tiene formato de placa y no es sospechosa
(a un caracter de otra lectura mas vista).
"""
import os

import yaml

RULES_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "reglas.yaml")
CONTEXTS = ("dia", "noche")
PROBLEMS = ("quemada", "oscura", "sin_lectura")
EXPLORATION = ("sin_lectura", "manual")  # pasos sin defecto visible: exigen leer claramente mejor


class RulesError(ValueError):
    pass


def load_rules(path=None):
    with open(path or RULES_FILE) as f:
        r = yaml.safe_load(f) or {}
    for sec in ("contexto", "base", "escenas", "medicion", "juicio", "frenos", "escaleras"):
        if not isinstance(r.get(sec), dict):
            raise RulesError(f"reglas: falta la seccion {sec}")
    r.setdefault("pasos", {})
    for ctx in CONTEXTS:
        if ctx not in r["base"]:
            raise RulesError(f"reglas: falta base.{ctx}")
        for prob, ladder in (r["escaleras"].get(ctx) or {}).items():
            if prob not in PROBLEMS:
                raise RulesError(f"reglas: problema desconocido {prob}")
            for st in ladder or []:
                if not (isinstance(st, list) and len(st) == 2):
                    raise RulesError(f"reglas: peldano invalido en {ctx}.{prob}: {st}")
    return r


def fixed(rules, ctx, sec="fijos"):
    """Valores del criterio para ese contexto: {rol: valor}. La seccion de
    reglas.yaml ("fijos" o "inicio") acepta roles sueltos (todo contexto) y una
    seccion por contexto (dia/noche), que manda sobre los sueltos."""
    f = rules.get(sec) or {}
    out = {k: str(v) for k, v in f.items() if k not in CONTEXTS}
    out.update({k: str(v) for k, v in (f.get(ctx) or {}).items()})
    return out


# ------------------------------------------------------------- contexto
def context_of(sm, rules):
    """dia | noche segun la foto completa (IR = imagen sin color). None sin foto."""
    if not sm or sm.get("scene_sat") is None:
        return None
    return "noche" if sm["scene_sat"] < rules["contexto"]["saturacion_noche"] else "dia"


class ContextTracker:
    """Cambia de contexto solo tras N mediciones seguidas iguales."""

    def __init__(self, current=None):
        self.current, self.cand, self.count = current, None, 0

    def observe(self, ctx, needed):
        if ctx is None:
            return self.current
        if ctx == self.current:
            self.cand, self.count = None, 0
            return self.current
        if ctx == self.cand:
            self.count += 1
        else:
            self.cand, self.count = ctx, 1
        if self.current is None or self.count >= needed:
            self.current, self.cand, self.count = ctx, None, 0
        return self.current


# ------------------------------------------------------------ evaluacion
def good(r):
    return bool(r.get("format_ok")) and not r.get("suspect")


def classify(r, rules):
    """Problema visible en la imagen de UNA lectura: quemada | oscura | None."""
    md, m = rules["medicion"], r.get("m") or {}
    if m.get("mean") is not None:  # hay recorte de placa
        q = md["quemada"]
        if m["mean"] > q["mean"]:
            return "quemada"
        # letra gris sobre fondo saturado = quemada. El fondo blanco de la placa
        # CR satura aunque se vea bien (clip_hi no sirve) y una placa movida
        # tambien tiene la letra gris, pero con el fondo gris. Lecturas sin
        # "letra" (anteriores a la medida) no cuentan como quemadas.
        if (m.get("letra") or 0) > q["letra"] and (m.get("fondo") or 0) >= q["fondo"]:
            return "quemada"
        # oscura por el fondo de la placa: el brillo medio cuenta el borde negro
        # del recorte. Lecturas sin "fondo" (anteriores) usan el brillo medio.
        if m.get("fondo") is not None and md["oscura"].get("fondo") is not None:
            # con la letra negra la placa se lee aunque el fondo este oscuro
            if m["fondo"] < md["oscura"]["fondo"] and (m.get("letra") or 0) > md["oscura"].get("letra", 0):
                return "oscura"
        elif m["mean"] < md["oscura"]["mean"]:
            return "oscura"
        return None
    if zona_on(r, md) and m.get("zone_mean") is not None:
        if md.get("zona_quemada", True) and (m.get("zone_clip_hi") or 0) > md["zona_quemada_clip_hi"]:
            return "quemada"
        if m["zone_mean"] < md["zona_oscura_mean"]:
            return "oscura"
    return None


def measurable(r, rules):
    """True si de esta lectura se puede decir como se ve la placa: trae recorte
    (o zona del vehiculo, si usar_zona). Un vehiculo sin placa detectada no
    dice nada sobre quemada/oscura y no debe diluir la cuenta."""
    m = r.get("m") or {}
    return m.get("mean") is not None or bool(
        zona_on(r, rules["medicion"]) and m.get("zone_mean") is not None)


def zona_on(r, md):
    """usar_zona: true/false para todos los contextos, o lista de contextos."""
    v = md.get("usar_zona")
    return r.get("ctx") in v if isinstance(v, (list, tuple)) else bool(v)


def _median(v):
    v = sorted(x for x in v if x is not None)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def summary(rows, rules, problem=None):
    """Numeros de un grupo de lecturas: los que se comparan antes/despues."""
    n = len(rows)
    ok = sum(1 for r in rows if good(r))
    kinds = [classify(r, rules) for r in rows]
    seen = sum(1 for r in rows if measurable(r, rules))  # lecturas donde se ve la placa
    out = {"n": n, "ok": ok, "rate": round(ok / n, 3) if n else None, "seen": seen,
           "quemada": round(kinds.count("quemada") / seen, 3) if seen else 0.0,
           "oscura": round(kinds.count("oscura") / seen, 3) if seen else 0.0}
    for k in ("mean", "clip_hi", "contrast", "sharp"):
        med = _median([(r.get("m") or {}).get(k) for r in rows])
        if med is not None:
            out[k] = round(med, 3)
    if problem in ("quemada", "oscura"):
        out["defect"] = out[problem]
    return out


def assess(rows, rules):
    """rows: lecturas en carril desde el ultimo cambio, la mas nueva al final.
    Devuelve (problema o None, resumen de la ventana que lo justifica)."""
    md = rules["medicion"]
    # ultimas `ventana` lecturas en las que se ve la placa (las sin recorte no cuentan)
    win = [r for r in rows if measurable(r, rules)][-md["ventana"]:]
    if len(win) >= md["minimo"]:
        s = summary(win, rules)
        for prob in ("quemada", "oscura"):
            if s[prob] >= md["fraccion"]:
                out = summary(win, rules, prob)
                # La tasa "antes" sale de TODAS las pasadas recientes con este
                # ajuste, no solo de las que traen placa visible (esas se leen
                # casi siempre): el "despues" tambien cuenta todas.
                ref = summary(rows[-md.get("referencia_tasa", 20):], rules)
                out.update(n=ref["n"], ok=ref["ok"], rate=ref["rate"])
                return prob, out
    sl = md.get("sin_lectura") or {}
    win = rows[-sl.get("ventana", 0):] if sl.get("ventana") else []
    if sl and len(win) >= sl["ventana"]:
        s = summary(win, rules, "sin_lectura")
        if s["rate"] <= sl["tasa_maxima"]:
            return "sin_lectura", s
    return None, summary(rows[-md["ventana"]:], rules)


# -------------------------------------------------------------- decision
def decide(ctx, problem, rules, next_value, vetoed=()):
    """Primer peldano de la escalera con un valor nuevo posible y sin veto.
    next_value(role, spec, vetoed) -> (key, valor) o None (lo resuelve el motor con los
    parametros verificados y los limites). Devuelve (role, key, valor) o None."""
    for role, spec in (rules["escaleras"].get(ctx) or {}).get(problem) or []:
        nv = next_value(role, spec, vetoed)
        if nv is None:
            continue
        key, val = nv
        if (key, str(val)) in vetoed:
            continue
        return role, key, val
    return None


def prob_better(k1, n1, k2, n2, draws=20000):
    """P(tasa 2 > tasa 1) con priors Beta(1,1). Semilla fija: misma entrada,
    misma decision."""
    import numpy as np
    rng = np.random.default_rng(12345)
    a = rng.beta(k1 + 1, n1 - k1 + 1, draws)
    b = rng.beta(k2 + 1, n2 - k2 + 1, draws)
    return float((b > a).mean() + 0.5 * (b == a).mean())


def judge(problem, before, after, rules, waited_min=0):
    """kept | reverted | wait, con el motivo. before/after = summary()."""
    j = rules["juicio"]
    n = after["n"]
    if n == 0:
        if waited_min >= j["espera_max_min"]:
            return "reverted", "sin lecturas para juzgarlo"
        return "wait", ""
    p = prob_better(before["ok"], before["n"], after["ok"], n)
    txt = f"lectura {before['ok']}/{before['n']} -> {after['ok']}/{n} (P mejor {p:.2f})"
    if n >= 4 and p <= j["corte_p"]:
        return "reverted", "lee claramente peor: " + txt
    if problem in EXPLORATION:
        if n >= j["lecturas"] and p >= j["exploracion_conservar_p"]:
            return "kept", "lee mejor: " + txt
        if n >= j["lecturas"] and p <= j["exploracion_revertir_p"]:
            return "reverted", "lee peor: " + txt
        if n >= j["exploracion_max"] or waited_min >= j["espera_max_min"]:
            return "reverted", "inconcluso: " + txt
        return "wait", ""
    if n < j["lecturas"]:
        if waited_min >= j["espera_max_min"]:
            return "reverted", "pocas lecturas para juzgarlo: " + txt
        return "wait", ""
    d0, d1 = before.get("defect", 0), after.get("defect", 0)
    txt = f"{problem} {d0:.0%} -> {d1:.0%}; " + txt
    if d1 <= d0 - j["mejora_defecto"] and p >= j["conservar_p"]:
        return "kept", txt
    return "reverted", ("no quito el problema: " if d1 > d0 - j["mejora_defecto"] else "quito el problema pero lee peor: ") + txt


def oscillating(history, problem):
    """history: problemas de los ultimos pasos conservados (viejo -> nuevo).
    True si este paso seria el tercero de un vaiven (quemada, oscura, quemada)."""
    opp = {"quemada": "oscura", "oscura": "quemada"}.get(problem)
    return bool(opp) and len(history) >= 2 and history[-1] == opp and history[-2] == problem
