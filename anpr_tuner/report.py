"""Ranking de configuraciones, mejores lecturas, horario recomendado, problemas
fisicos y panel HTML (archivo estatico en data/, sin servicios externos)."""
import html
import json
import math
import os
import time
from collections import defaultdict

from .engine import DEFAULT_WINDOW

ROLE_COLS = ["zoom", "focus", "exposure_time", "gain", "iris", "wdr", "wdr_level",
             "brightness", "contrast", "sharpness", "space_dnr", "time_dnr",
             "day_night", "ir_brightness"]


def wilson_low(k, n, z=1.64):
    if not n:
        return 0.0
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (c - m) / d


def rank_configs(store, cam):
    """Por (ventana, iluminacion): configs ordenadas por cota inferior de Wilson
    de la tasa de lecturas con formato valido (o precision si hay validacion)."""
    rows = store.q(
        "select window, lighting, config_hash h, count(*) n, sum(format_ok) fmt,"
        " sum(plate<>'') reads, sum(validated=1) ok, sum(validated is not null) val,"
        " avg(quality) q, count(distinct substr(local,1,10)) days,"
        " avg(json_extract(metrics,'$.plate_w')) pw"
        " from events where camera=? and window is not null group by 1,2,3",
        cam.id)
    groups = defaultdict(list)
    for r in rows:
        d = dict(r)
        use_acc = d["val"] >= 10
        k = d["ok"] if use_acc else d["fmt"]
        n = d["val"] if use_acc else d["n"]
        d["metric"] = "precision" if use_acc else "formato_valido"
        d["rate"] = k / n if n else 0
        d["score"] = wilson_low(k, n)
        d["eligible"] = d["n"] >= cam.minimum_vehicle_samples
        groups[(d["window"], d["lighting"])].append(d)
    init_hash = store.stable(cam.id, DEFAULT_WINDOW)[0]
    out = {}
    for g, lst in groups.items():
        lst.sort(key=lambda d: (d["eligible"], d["score"], d["q"] or 0), reverse=True)
        init = next((d for d in lst if d["h"] == init_hash), None)
        for d in lst:
            d["delta_vs_initial"] = round(d["rate"] - init["rate"], 3) if init else None
            kept = store.one("select count(*) c from experiments where camera=? and new_hash=?"
                             " and status='kept'", cam.id, d["h"])["c"]
            if d["eligible"] and d["days"] >= 2 and d["n"] >= 2 * cam.minimum_vehicle_samples:
                d["confidence"] = "alta"
            elif d["eligible"] and (d["days"] >= 2 or kept):
                d["confidence"] = "media"
            else:
                d["confidence"] = "baja"
        out[g] = lst
    return out


def select_best_reads(store, cam):
    """Top-N lecturas por franja: lectura con formato valido (o validada), de
    configuraciones con muestra suficiente, priorizando calidad de placa."""
    elig = {r["config_hash"] for r in store.q(
        "select config_hash, count(*) n from events where camera=? group by 1 having n>=?",
        cam.id, cam.minimum_vehicle_samples)}
    slots = [r["slot"] for r in store.q(
        "select distinct slot from events where camera=? and slot is not null", cam.id)]
    store.x("delete from best_reads where camera=?", cam.id)
    for slot in slots:
        rows = store.q("select * from events where camera=? and slot=? and plate<>''"
                       " and (validated=1 or (validated is null and format_ok=1))",
                       cam.id, slot)
        rows = sorted(rows, key=lambda r: (r["validated"] == 1, r["config_hash"] in elig,
                                           r["quality"] or 0), reverse=True)
        seen_plates = set()
        rank = 0
        for r in rows:
            if r["plate"] in seen_plates:
                continue  # lecturas representativas: vehiculos distintos
            seen_plates.add(r["plate"])
            rank += 1
            m = json.loads(r["metrics"] or "{}")
            why = []
            why.append("validada" if r["validated"] == 1 else "formato de placa valido")
            if r["config_hash"] in elig:
                why.append("config con muestra suficiente")
            why.append(f"placa {m.get('plate_w', '?')}px, nitidez {m.get('sharp', '?')}, calidad {r['quality']:.2f}")
            store.x("insert into best_reads values (?,?,?,?,?)", cam.id, slot, rank, r["id"], "; ".join(why))
            if rank >= cam.best_results_to_keep:
                break


def role_values(params_meta, cfg):
    out = {}
    for k, v in (cfg or {}).items():
        role = (params_meta.get(k) or {}).get("role")
        if role and role not in out:
            out[role] = v
    return out


def schedule(store, cam, params_meta, ranked):
    rows = []
    for w in cam.windows:
        groups = [(g, lst) for g, lst in ranked.items() if g[0] == w.name]
        for (win, light), lst in sorted(groups, key=lambda x: x[0][1] or ""):
            best = next((d for d in lst if d["eligible"]), None)
            rows.append({
                "window": w.name, "hours": f"{w.start:%H:%M}-{w.end:%H:%M}",
                "days": ",".join(d[:3] for d in w.days), "lighting": light,
                "config": best["h"] if best else None,
                "values": role_values(params_meta, store.config(best["h"])) if best else {},
                "rate": best["rate"] if best else None, "n": best["n"] if best else 0,
                "confidence": best["confidence"] if best else "sin datos",
                "alt": lst[1]["h"] if len(lst) > 1 and lst[1]["eligible"] else None,
                "backup": store.stable(cam.id, DEFAULT_WINDOW)[0],
            })
    return rows


def physical_issues(store, cam, ranked):
    out = []
    for (win, light), lst in ranked.items():
        best = next((d for d in lst if d["eligible"]), None)
        if not best:
            continue
        if best["pw"] and best["pw"] < 90:
            out.append(f"{win}/{light}: placa de {best['pw']:.0f}px de ancho con la mejor config "
                       "(referencia de trabajo >=130px). Si el zoom ya esta al limite autorizado, "
                       "hay que acercar el punto de captura o reubicar la camara.")
        if best["rate"] < 0.6:
            out.append(f"{win}/{light}: tasa {best['rate']:.0%} con la mejor config encontrada; "
                       "revisar angulo, iluminacion y punto de captura en sitio.")
    night = store.one("select count(*) n, avg(json_extract(metrics,'$.mean')) m,"
                      " avg(json_extract(metrics,'$.scene_clip_hi')) c from events"
                      " where camera=? and lighting='noche_ir'", cam.id)
    if night["n"] and night["n"] >= 10 and (night["m"] or 255) < 50:
        out.append("Noche: placas muy oscuras en modo IR. Posible IR insuficiente a esa distancia "
                   "o reflejo de un objeto cercano al lente (reja/poste); revisar en sitio.")
    no_crop = store.one("select count(*) n, sum(crop_path is null) nc from events where camera=?", cam.id)
    if no_crop["n"] and no_crop["n"] >= 20 and no_crop["nc"] / no_crop["n"] > 0.3:
        out.append(f"{no_crop['nc']} de {no_crop['n']} eventos sin recorte de placa: vehiculos sin placa "
                   "visible (p.ej. motos vistas de frente) o region de captura mal ubicada.")
    return out


# ------------------------------------------------------------------ HTML
CSS = """
body{font:14px/1.45 system-ui,sans-serif;margin:0;background:#f6f7f9;color:#1d2330}
header{background:#1d2330;color:#fff;padding:14px 24px}
h1{font-size:18px;margin:0} h2{font-size:16px;margin:28px 0 8px} h3{font-size:14px;margin:18px 0 6px}
main{padding:8px 24px 40px;max-width:1400px}
table{border-collapse:collapse;background:#fff;width:100%;margin:6px 0}
th,td{border-bottom:1px solid #e3e6eb;padding:5px 8px;text-align:left;vertical-align:top;font-variant-numeric:tabular-nums}
th{background:#eef0f4;font-weight:600}
.k{display:inline-block;background:#fff;border:1px solid #e3e6eb;border-radius:6px;padding:8px 12px;margin:4px 8px 4px 0}
.k b{display:block;font-size:20px}
.ok{color:#17803d}.bad{color:#b42318}.warn{color:#a15c07}
img.c{height:48px;border:1px solid #ccd} img.s{width:240px;border:1px solid #ccd}
.muted{color:#667085}
"""


def esc(x):
    return html.escape("" if x is None else str(x))


def signed_pct(x):
    return "-" if x is None else f"{x:+.1%}"


def pct(x):
    return "-" if x is None else f"{x:.0%}"


def camera_html(store, cam, agent_state, params_meta, ranked, sched, issues):
    h = []
    st = lambda k, d=None: store.get_state(cam.id, k, d)
    last = st("last_event_ts")
    susp = st("suspended")
    exp = st("experiment")
    status = ("<span class=bad>SUSPENDIDO: %s</span>" % esc(susp["reason"])) if susp else (
        "<span class=ok>activo</span>")
    since = f"hace {int((time.time() - last) / 60)} min" if last else "nunca"
    tot = store.one("select count(*) n, sum(plate<>'') r, sum(format_ok) f from events where camera=?", cam.id)
    h.append(f"<h2>{esc(cam.id)} <span class=muted>{esc(cam.location)}</span></h2>")
    h.append(f"<div><span class=k>Estado<b>{status}</b></span>"
             f"<span class=k>Modo<b>{esc(agent_state.get('mode', cam.operating_mode))}</b></span>"
             f"<span class=k>Ultimo evento<b>{since}</b></span>"
             f"<span class=k>Eventos<b>{tot['n']}</b></span>"
             f"<span class=k>Con texto<b>{pct((tot['r'] or 0) / tot['n'] if tot['n'] else None)}</b></span>"
             f"<span class=k>Formato valido<b>{pct((tot['f'] or 0) / tot['n'] if tot['n'] else None)}</b></span>"
             f"<span class=k>Experimento activo<b>{esc(exp['role'] + ': ' + str(exp['old']) + ' → ' + str(exp['new'])) if exp else 'ninguno'}</b></span></div>")
    h.append("<p class=muted>'Con texto' = la camara devolvio una placa. 'Formato valido' = el texto "
             "coincide con un formato de placa de Costa Rica (evidencia debil). Solo las validaciones "
             "(placas de prueba o revision humana) miden precision real.</p>")
    snaps = sorted(os.listdir(os.path.join(cam_dir(store, cam), "snapshots"))) if os.path.isdir(
        os.path.join(cam_dir(store, cam), "snapshots")) else []
    if snaps:
        h.append(f"<h3>Imagen actual</h3><img class=s style='width:480px' src='{esc(cam.id)}/snapshots/{esc(snaps[-1])}'>")
    if issues:
        h.append("<h3>Problemas que requieren cambio fisico</h3><ul>" +
                 "".join(f"<li class=warn>{esc(i)}</li>" for i in issues) + "</ul>")
    # horario recomendado
    h.append("<h3>Horario recomendado</h3><table><tr><th>Ventana</th><th>Dias</th><th>Horas</th>"
             "<th>Iluminacion</th><th>Config</th>" + "".join(f"<th>{c}</th>" for c in ROLE_COLS
                                                          if any(c in r['values'] for r in sched)) +
             "<th>Tasa</th><th>n</th><th>Confianza</th><th>Alternativa</th><th>Respaldo</th></tr>")
    cols = [c for c in ROLE_COLS if any(c in r["values"] for r in sched)]
    for r in sched:
        h.append(f"<tr><td>{esc(r['window'])}</td><td>{esc(r['days'])}</td><td>{esc(r['hours'])}</td>"
                 f"<td>{esc(r['lighting'])}</td><td>{esc(r['config'] or '-')}</td>" +
                 "".join(f"<td>{esc(r['values'].get(c, '-'))}</td>" for c in cols) +
                 f"<td>{pct(r['rate'])}</td><td>{r['n']}</td><td>{esc(r['confidence'])}</td>"
                 f"<td>{esc(r['alt'] or '-')}</td><td>{esc(r['backup'] or '-')}</td></tr>")
    h.append("</table>")
    # ranking
    h.append("<h3>Configuraciones por ventana e iluminacion</h3><table><tr><th>Ventana</th><th>Luz</th>"
             "<th>Puesto</th><th>Config</th><th>n</th><th>Dias</th><th>Tasa</th><th>Metrica</th>"
             "<th>Δ vs inicial</th><th>Placa px</th><th>Calidad</th><th>Confianza</th></tr>")
    for (w, l), lst in sorted(ranked.items(), key=lambda x: (x[0][0] or "", x[0][1] or "")):
        for i, d in enumerate(lst[:3]):
            label = ["mejor", "segunda", "respaldo"][i] if d["eligible"] else "muestra insuficiente"
            h.append(f"<tr><td>{esc(w)}</td><td>{esc(l)}</td><td>{label}</td><td>{esc(d['h'])}</td>"
                     f"<td>{d['n']}</td><td>{d['days']}</td><td>{pct(d['rate'])}</td><td>{d['metric']}</td>"
                     f"<td>{signed_pct(d['delta_vs_initial'])}</td>"
                     f"<td>{(d['pw'] or 0):.0f}</td><td>{(d['q'] or 0):.2f}</td><td>{d['confidence']}</td></tr>")
    h.append("</table>")
    # mejores lecturas
    h.append("<h3>Mejores lecturas por franja</h3><table><tr><th>Franja</th><th>#</th><th>Hora</th>"
             "<th>Placa</th><th>Recorte</th><th>Escena</th><th>Luz</th><th>Dir.</th><th>Config</th><th>Motivo</th></tr>")
    for r in store.q("select b.slot, b.rank, b.reason, e.* from best_reads b join events e on e.id=b.event_id"
                     " where b.camera=? order by b.slot, b.rank", cam.id):
        h.append(f"<tr><td>{esc(r['slot'])}</td><td>{r['rank']}</td><td>{esc(r['local'])}</td>"
                 f"<td><b>{esc(r['plate'])}</b></td><td>{img(cam, r['crop_path'], 'c')}</td>"
                 f"<td>{img(cam, r['scene_path'], 's')}</td><td>{esc(r['lighting'])}</td>"
                 f"<td>{esc(r['direction'])}</td><td>{esc(r['config_hash'])}</td><td>{esc(r['reason'])}</td></tr>")
    h.append("</table>")
    # por hora
    h.append("<h3>Rendimiento por hora</h3><table><tr><th>Hora</th><th>n</th><th>Con texto</th>"
             "<th>Formato valido</th><th>Placa px (med.)</th><th>Calidad</th><th>Luz dominante</th></tr>")
    for r in store.q("select substr(local,12,2) hh, count(*) n, avg(plate<>'') r, avg(format_ok) f,"
                     " avg(json_extract(metrics,'$.plate_w')) pw, avg(quality) q,"
                     " (select lighting from events e2 where e2.camera=events.camera and substr(e2.local,12,2)=substr(events.local,12,2)"
                     "  group by lighting order by count(*) desc limit 1) l"
                     " from events where camera=? group by hh order by hh", cam.id):
        h.append(f"<tr><td>{r['hh']}h</td><td>{r['n']}</td><td>{pct(r['r'])}</td><td>{pct(r['f'])}</td>"
                 f"<td>{(r['pw'] or 0):.0f}</td><td>{(r['q'] or 0):.2f}</td><td>{esc(r['l'])}</td></tr>")
    h.append("</table>")
    # experimentos
    h.append("<h3>Experimentos</h3><table><tr><th>#</th><th>Inicio</th><th>Ventana</th><th>Luz</th>"
             "<th>Parametro</th><th>Cambio</th><th>Estado</th><th>Base</th><th>Prueba</th><th>Motivo</th><th>Antes / despues</th></tr>")
    for r in store.q("select * from experiments where camera=? order by id desc limit 60", cam.id):
        res = json.loads(r["result"] or "{}")
        b, c = res.get("baseline") or {}, res.get("candidate") or {}
        cls = {"kept": "ok", "reverted": "bad"}.get(r["status"], "warn")
        snaps_html = img_abs(cam, res.get("snapshot_before")) + " " + img_abs(cam, res.get("snapshot_after"))
        h.append(f"<tr><td>{r['id']}</td><td>{time.strftime('%m-%d %H:%M', time.localtime(r['started_ts']))}</td>"
                 f"<td>{esc(r['window'])}</td><td>{esc(r['lighting'])}</td><td>{esc(r['role'])}</td>"
                 f"<td>{esc(r['old_value'])} → {esc(r['new_value'])}</td><td class={cls}>{esc(r['status'])}</td>"
                 f"<td>{pct(b.get('fmt_rate'))} (n={b.get('n', '-')})</td><td>{pct(c.get('fmt_rate'))} (n={c.get('n', '-')})</td>"
                 f"<td>{esc(res.get('reason', r['hypothesis']))}</td><td>{snaps_html}</td></tr>")
    h.append("</table>")
    # config vigente
    cur = store.one("select params from configs where camera=? order by first_seen desc limit 1", cam.id)
    if cur:
        cfg = json.loads(cur["params"])
        h.append("<h3>Configuracion vigente (ultima leida)</h3><table><tr><th>Parametro</th><th>Rol</th><th>Valor</th></tr>" +
                 "".join(f"<tr><td>{esc(k)}</td><td>{esc((params_meta.get(k) or {}).get('role'))}</td><td>{esc(v)}</td></tr>"
                         for k, v in sorted(cfg.items())) + "</table>")
    # ultimos eventos y fallidos
    h.append("<h3>Ultimas capturas</h3><table><tr><th>Hora</th><th>Placa</th><th>Conf.</th><th>Recorte</th>"
             "<th>Escena</th><th>Luz</th><th>Diagnostico</th></tr>")
    for r in store.q("select * from events where camera=? order by ts desc limit 25", cam.id):
        h.append(f"<tr><td>{esc(r['local'])}</td><td class={'ok' if r['format_ok'] else 'bad'}>{esc(r['plate'] or '(sin texto)')}</td>"
                 f"<td>{esc(r['confidence'])}</td><td>{img(cam, r['crop_path'], 'c')}</td><td>{img(cam, r['scene_path'], 's')}</td>"
                 f"<td>{esc(r['lighting'])}</td><td>{esc(r['diag'])}</td></tr>")
    h.append("</table>")
    h.append("<h3>Historial de cambios</h3><table><tr><th>Hora</th><th>Parametro</th><th>Antes</th><th>Nuevo</th>"
             "<th>Releido</th><th>Origen</th><th>OK</th><th>Nota</th></tr>")
    for r in store.q("select * from changes where camera=? order by id desc limit 80", cam.id):
        h.append(f"<tr><td>{time.strftime('%m-%d %H:%M:%S', time.localtime(r['ts']))}</td><td>{esc(r['param'])}</td>"
                 f"<td>{esc(r['old_value'])}</td><td>{esc(r['new_value'])}</td><td>{esc(r['read_back'])}</td>"
                 f"<td>{esc(r['actor'])}</td><td class={'ok' if r['ok'] else 'bad'}>{'si' if r['ok'] else 'no'}</td><td>{esc(r['note'])}</td></tr>")
    h.append("</table>")
    return "\n".join(h)


def cam_dir(store, cam):
    return os.path.join(store.data_dir, cam.id)


def img(cam, rel, cls):
    if not rel:
        return "-"
    return f"<a href='{esc(cam.id)}/{esc(rel)}'><img class={cls} loading=lazy src='{esc(cam.id)}/{esc(rel)}'></a>"


def img_abs(cam, path):
    if not path or path == "-":
        return ""
    rel = path.split(f"/{cam.id}/", 1)[-1]
    return img(cam, rel, "c")


def build(settings, store, cams_meta):
    """cams_meta: lista de (cam, params_meta, agent_state)."""
    parts = []
    summary = {}
    for cam, params_meta, agent_state in cams_meta:
        select_best_reads(store, cam)
        ranked = rank_configs(store, cam)
        sched = schedule(store, cam, params_meta, ranked)
        issues = physical_issues(store, cam, ranked)
        parts.append(camera_html(store, cam, agent_state, params_meta, ranked, sched, issues))
        summary[cam.id] = {"schedule": sched, "issues": issues}
    doc = (f"<!DOCTYPE html><html lang=es><meta charset=utf-8><meta http-equiv=refresh content=120>"
           f"<title>ANPR tuner</title><style>{CSS}</style><header><h1>Optimizacion ANPR</h1>"
           f"<div class=muted>Generado {time.strftime('%Y-%m-%d %H:%M:%S')}</div></header><main>"
           + "\n".join(parts) + "</main></html>")
    p = os.path.join(settings.data_dir, "index.html")
    with open(p, "w") as f:
        f.write(doc)
    os.chmod(p, 0o600)
    with open(os.path.join(settings.data_dir, "recommendation.json"), "w") as f:
        json.dump(summary, f, indent=1, ensure_ascii=False, default=str)
    return p
