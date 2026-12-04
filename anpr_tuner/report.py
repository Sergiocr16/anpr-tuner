"""Panel web: avance del afinado por bloque horario y por dia de prueba.

Estilo tomado del panel /admin de aditum-gate (tokens, appbar, tarjetas,
chips, tablas). Se genera en cada request desde la base; no usa recursos
externos (el logo se sirve desde anpr_tuner/static).
"""
import html
import json
import time
from datetime import datetime

from .engine import DEFAULT_WINDOW, low_traffic_on, session_hours
from .store import WIN_MATCH

BLOCK_NAMES = {
    "amanecer": "Amanecer", "manana_temprano": "Mañana temprano", "manana": "Mañana",
    "mediodia": "Mediodía", "tarde": "Tarde", "tarde_baja": "Tarde baja",
    "atardecer": "Atardecer", "noche": "Noche", "madrugada": "Madrugada",
}
BLOCK_LIGHT = {
    "amanecer": "cambia de infrarrojo a color", "manana_temprano": "sol bajo, sombras largas",
    "manana": "luz de día", "mediodia": "sol alto, posibles reflejos",
    "tarde": "luz de día", "tarde_baja": "sol bajo lateral, posible contraluz",
    "atardecer": "cambia de color a infrarrojo", "noche": "infrarrojo y faros",
    "madrugada": "infrarrojo, poco tránsito",
}
ROLE_LABEL = {
    "zoom": "Zoom", "focus": "Enfoque", "focus_mode": "Modo de enfoque",
    "exposure_time": "Exposición (obturador)", "exposure_mode": "Modo de exposición",
    "gain": "Ganancia", "gain_limit": "Límite de ganancia", "iris": "Iris",
    "wdr": "WDR", "wdr_level": "Nivel WDR", "hlc_level": "HLC", "blc": "BLC",
    "brightness": "Brillo", "contrast": "Contraste", "sharpness": "Nitidez",
    "space_dnr": "Reducción de ruido espacial", "time_dnr": "Reducción de ruido temporal",
    "dnr_level": "Reducción de ruido", "day_night": "Día/noche",
    "day_night_sensitivity": "Sensibilidad día/noche", "supplement_light": "Luz suplementaria",
    "ir_brightness": "Luz IR", "supplement_light_mode": "Modo de luz suplementaria",
    "resolution_width": "Resolución", "fps": "Cuadros por segundo",
    "bitrate": "Tasa de bits", "quality": "Calidad de video",
    "scene_schedule": "Horario de escenas", "scene": "Escena",
    "hlc": "HLC (luces fuertes)", "overexpose_suppress": "Supresión de sobreexposición",
    "dnr_mode": "Modo de reducción de ruido",
}
TRASH = ('<svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6M14 11v6"/></svg>')
SCHEDULE_LABEL = {"disable": "desactivado", "month": "activo (por mes)"}


def _cfg_val(v, role=None):
    # None = lo gobierna el horario de escenas de la camara
    if v is None:
        return "según escena"
    return SCHEDULE_LABEL.get(v, v) if role == "scene_schedule" else v

CSS = """
:root{--bg:#f1f4f8;--card:#fff;--line:#e3e8f0;--line-2:#ccd5e2;--ink:#0d2440;--txt:#222e40;
--mut:#5f6e85;--mut-2:#8593a8;--pri:#0d5fae;--pri-700:#0a4c8e;--pri-50:#e9f1fb;--ring:rgba(13,95,174,.28);
--ok:#0c7a45;--ok-bg:#e4f4ea;--ok-line:#bce3cb;--err:#c22a1e;--err-bg:#fde8e6;--err-line:#f4c6c1;
--warn:#8a5d00;--warn-bg:#fbf0d2;--warn-line:#ecd596;--radius:16px;--radius-sm:10px;
--shadow-sm:0 1px 2px rgba(13,36,64,.05);
--sans:system-ui,-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace}
*{box-sizing:border-box}
body{margin:0;color:var(--txt);font:15px/1.55 var(--sans);background:radial-gradient(1100px 480px at 50% -280px,#fff 0%,rgba(255,255,255,0) 72%),var(--bg);-webkit-font-smoothing:antialiased}
.appbar{position:sticky;top:0;z-index:30;background:rgba(255,255,255,.85);backdrop-filter:saturate(1.4) blur(14px);-webkit-backdrop-filter:saturate(1.4) blur(14px);border-bottom:1px solid var(--line)}
.appbar-inner{padding:13px 24px;display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.appbar img{height:26px;width:auto;display:block}
.appbar .sep{width:1px;height:22px;background:var(--line-2)}
.appbar .tag{font-size:12.5px;font-weight:600;color:var(--mut);letter-spacing:.02em}
.appbar .spacer{flex:1}
.appbar .who{font-size:13px;font-weight:700;color:var(--ink)}
.wrap{max-width:1280px;margin:0 auto;padding:20px 24px 80px}
h1{font-size:24px;line-height:1.2;letter-spacing:-.015em;font-weight:700;color:var(--ink);margin:0 0 6px}
.sub{color:var(--mut);font-size:13.5px;margin:0;max-width:80ch}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);padding:24px;margin-bottom:14px;box-shadow:var(--shadow-sm);min-width:0}
h2{font-size:18px;font-weight:700;letter-spacing:-.01em;color:var(--ink);margin:0}
h3{font-size:12px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--mut);margin:0 0 10px}
.row{display:flex;gap:12px;flex-wrap:wrap;align-items:center}
.spacer{flex:1}
button{border:1px solid transparent;border-radius:var(--radius-sm);min-height:44px;padding:0 18px;font:600 14.5px/1 var(--sans);cursor:pointer;background:var(--pri);color:#fff;box-shadow:0 1px 2px rgba(13,36,64,.18)}
button:hover{background:var(--pri-700)}
button:focus-visible,a:focus-visible{outline:none;box-shadow:0 0 0 3px var(--ring)}
button.danger{background:#fff;color:var(--err);border-color:var(--err-line);box-shadow:var(--shadow-sm)}
button.danger:hover{background:var(--err-bg)}
button:disabled{opacity:.5;cursor:default}
.chip{display:inline-flex;align-items:center;gap:7px;font-size:12.5px;font-weight:600;padding:5px 12px 5px 11px;border-radius:999px;background:#eef2f8;color:var(--mut);border:1px solid var(--line);white-space:nowrap}
.chip::before{content:"";width:7px;height:7px;border-radius:50%;background:#9aa6b8}
.chip.ok{background:var(--ok-bg);color:var(--ok);border-color:var(--ok-line)}.chip.ok::before{background:var(--ok)}
.chip.bad{background:var(--err-bg);color:var(--err);border-color:var(--err-line)}.chip.bad::before{background:var(--err)}
.chip.warn{background:var(--warn-bg);color:var(--warn);border-color:var(--warn-line)}.chip.warn::before{background:var(--warn)}
.chip.pri{background:var(--pri-50);color:var(--pri);border-color:#c7dbf3}.chip.pri::before{background:var(--pri)}
.days{display:flex;gap:8px;flex-wrap:wrap;margin:6px 0 18px}
.days a{text-decoration:none;font-size:13.5px;font-weight:600;color:var(--mut);padding:9px 14px;border-radius:10px;background:#fff;border:1px solid var(--line)}
.days a:hover{color:var(--pri);background:#f4f9ff}
.days a.active{background:var(--pri);color:#fff;border-color:var(--pri)}
.days a small{font-weight:500;opacity:.8;margin-left:6px}
.day{display:inline-flex;align-items:stretch}
.day:has(.day-del) a{border-top-right-radius:0;border-bottom-right-radius:0}
.day-del{min-height:0;padding:0 10px;border-radius:0 10px 10px 0;background:#fff;color:var(--mut-2);border:1px solid var(--line);border-left:0;box-shadow:none;display:inline-flex;align-items:center}
.day-del:hover{color:var(--err);background:var(--err-bg)}
.day-del:focus-visible{outline:2px solid var(--ring);outline-offset:1px}
.bar{height:10px;background:var(--pri-50);border-radius:6px;overflow:hidden;margin-top:8px}
.bar>div{height:100%;background:var(--pri)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin:18px 0 22px}
.kpi{background:#f6f9fd;border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.t-label{font-size:11px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--mut-2)}
.t-big{font-size:28px;font-weight:750;color:var(--ink);line-height:1.15;margin-top:4px;font-variant-numeric:tabular-nums}
.t-big .arrow{color:var(--mut-2);font-weight:500}
.t-big .ok{color:var(--ok)}.t-big .bad{color:var(--err)}
.t-sub{font-size:12.5px;color:var(--mut);margin-top:3px}
.steps{display:flex;gap:12px;overflow-x:auto;padding-bottom:6px;margin-bottom:22px}
.step{flex:0 0 240px;border:1px solid var(--line);border-radius:12px;overflow:hidden;background:#fff}
.step.kept{border-color:var(--ok-line)}.step.run{border-color:var(--warn-line)}
.shot{height:110px;background:#1c2433;display:flex;align-items:center;justify-content:center}
.shot img{max-width:100%;max-height:110px;display:block;image-rendering:auto}
.shot span{color:#9aa6b8;font-size:12px}
.shots{background:#1c2433;padding:8px;display:flex;flex-direction:column;gap:6px;min-height:60px}
.shots>span{color:#9aa6b8;font-size:12px;margin:auto}
.shots figure{margin:0}
.shots img{max-width:100%;max-height:64px;display:block;margin:0 auto}
.shots figcaption{color:#d6dde8;font-size:11.5px;margin-top:3px;text-align:center}
.shots figcaption .ok{color:#7ddc9a}.shots figcaption .bad{color:#ff9b8f}
.step .b{padding:10px 12px 12px}
.step .k{font-size:11px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--mut-2)}
.step .c{font-size:14px;font-weight:700;color:var(--ink);margin-top:2px;min-height:21px}
.step .r{display:flex;justify-content:space-between;align-items:baseline;margin-top:6px}
.step .r b{font-size:22px;color:var(--ink);font-variant-numeric:tabular-nums}
.step .d{font-size:13px;font-weight:700}
.cols{display:flex;flex-wrap:wrap;gap:24px}
.cols>div{min-width:0}
.tbl-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:var(--radius-sm)}
.tbl{width:100%;border-collapse:separate;border-spacing:0;font-size:13.5px;background:#fff}
.tbl th{text-align:left;font-size:10.5px;font-weight:800;letter-spacing:.05em;text-transform:uppercase;color:var(--mut);background:#f3f7fc;padding:9px 13px;border-bottom:1px solid var(--line)}
.tbl td{padding:9px 13px;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
.tbl tr:last-child td{border-bottom:0}
.mono{font-family:var(--mono)}
.chg{font-weight:700;color:var(--ink)}
.same{color:var(--mut)}
.list{margin:0;padding:0;list-style:none;font-size:13.5px}
.list li{padding:9px 0;border-bottom:1px solid var(--line);display:flex;gap:12px;justify-content:space-between}
.list li:last-child{border-bottom:0}
.empty{color:var(--mut);font-size:13.5px;margin:14px 0 0}
.note{background:var(--warn-bg);border:1px solid var(--warn-line);color:#5c3d00;border-radius:12px;padding:12px 14px;font-size:13.5px;margin-top:14px}
.ok{color:var(--ok)}.bad{color:var(--err)}.warn{color:var(--warn)}
.start{margin-top:18px}
button.link{background:none;border:0;box-shadow:none;min-height:0;padding:2px 4px;margin-left:6px;color:var(--pri);font-size:13px;font-weight:600}
button.link:hover{background:none;text-decoration:underline}
button.link.del{color:var(--err)}
form.rename{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px}
form.rename input{min-width:0;flex:1 1 220px}
.camtabs{display:flex;gap:4px;overflow-x:auto;margin:0 0 14px;border-bottom:1px solid var(--line-2);scrollbar-width:thin}
.camtabs a{display:inline-flex;align-items:center;gap:8px;white-space:nowrap;text-decoration:none;font-size:14.5px;font-weight:600;color:var(--mut);padding:12px 16px;border-bottom:3px solid transparent;margin-bottom:-1px}
.camtabs a:hover{color:var(--ink);background:#e9eef5;border-radius:8px 8px 0 0}
.camtabs a[aria-current]{color:var(--pri);border-bottom-color:var(--pri)}
.camtabs a.add{color:var(--pri)}
.camtabs .dot{width:8px;height:8px;border-radius:50%;background:#9aa6b8;flex:none}
.camtabs .dot.ok{background:var(--ok)}.camtabs .dot.bad{background:var(--err)}
.fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;align-items:end}
label{display:block;font-size:12.5px;font-weight:600;color:var(--mut);margin-bottom:6px}
input{width:100%;min-height:44px;border:1px solid var(--line-2);border-radius:var(--radius-sm);padding:0 13px;color:var(--txt);background:#fff;font:15px/1.4 var(--sans)}
input:focus{outline:none;border-color:var(--pri);box-shadow:0 0 0 3px var(--ring)}
.msg{margin:10px 0 0;font-size:13.5px;font-weight:600;min-height:1em}
dialog{border:1px solid var(--line);border-radius:var(--radius);padding:22px 24px 20px;width:min(440px,calc(100vw - 32px));box-shadow:0 24px 60px rgba(13,36,64,.25);color:var(--txt);background:#fff}
dialog:focus{outline:none}
dialog::backdrop{background:rgba(13,36,64,.42);backdrop-filter:blur(2px)}
dialog[open]{animation:dlg-in .16s ease-out}
@keyframes dlg-in{from{opacity:0;transform:translateY(6px) scale(.98)}to{opacity:1;transform:none}}
[hidden]{display:none!important}
.hero{display:flex;gap:24px;align-items:flex-end;margin:14px 0 6px}
.hero-num{font-size:34px;font-weight:700;letter-spacing:-.02em;color:var(--ink);line-height:1.15}
.hero-num b{color:var(--pri)}
.db-legend{display:flex;gap:18px;font-size:12.5px;color:var(--mut);margin:14px 0 4px}
.db-legend span{display:inline-flex;align-items:center;gap:7px}
.db-legend .db-dot{position:static;transform:none}
.db-axis,.db-row{display:grid;grid-template-columns:150px minmax(0,1fr) 170px;gap:14px;align-items:center;min-width:0}
.db-axis div{display:flex;justify-content:space-between;font-size:11px;color:var(--mut-2)}
.db-row{padding:7px 0;border-top:1px solid var(--line)}
.db-row:hover{background:var(--bg)}
.db-name{font-size:13.5px;font-weight:600;color:var(--ink)}
.db-track{position:relative;height:22px;margin:0 6px;border-left:1px solid var(--line);border-right:1px solid var(--line);background:linear-gradient(var(--line),var(--line)) 50% 0/1px 100% no-repeat}
.db-axis div{margin:0 6px}
.db-line{position:absolute;top:10px;height:2px;background:var(--line-2)}
.db-dot{position:absolute;top:11px;width:12px;height:12px;border-radius:50%;transform:translate(-50%,-50%);display:inline-block}
.db-dot.ini{background:#fff;border:2px solid #5490d8}
.db-dot.best{background:#0d5fae;box-shadow:0 0 0 2px #fff}
.db-name small{display:block;font-size:11.5px;font-weight:500;color:var(--mut-2)}
.db-few .db-track,.db-few .db-val{opacity:.55}
.db-off .db-name{color:var(--mut-2);font-weight:500}
.db-wait{grid-column:2/-1;font-size:12.5px;color:var(--mut-2);padding:2px 6px}
.db-none{display:flex;flex-direction:column;gap:4px;margin-top:16px;padding:18px 20px;border:1px dashed var(--line-2);border-radius:var(--radius-sm);background:var(--bg);font-size:14px;color:var(--txt)}
.db-none span{color:var(--mut);font-size:13.5px}
.db-val{font-size:13px;color:var(--txt);font-variant-numeric:tabular-nums}
.db-val .ok{color:var(--ok);font-weight:600}.db-val .bad{color:var(--err);font-weight:600}.db-val .same{color:var(--mut)}
.t-sub .ok{color:var(--ok);font-weight:600}.t-sub .bad{color:var(--err);font-weight:600}
@media (max-width:640px){.db-axis,.db-row{grid-template-columns:92px minmax(0,1fr);gap:10px}.db-val{grid-column:2}.db-wait{grid-column:2}.db-axis>span:last-child{display:none}.hero-num{font-size:28px}}
.dlg-title{margin:0 0 8px;font-size:18px;font-weight:700;color:var(--ink);text-transform:none;letter-spacing:-.01em}
.dlg-text{margin:0;font-size:14.5px;line-height:1.5;color:var(--txt);white-space:pre-line}
dialog.dlg-ok .dlg-title{color:var(--ok)}dialog.dlg-bad .dlg-title{color:var(--err)}
.dlg-actions{display:flex;justify-content:flex-end;gap:10px;margin-top:20px;flex-wrap:wrap}
button.ghost{background:#fff;color:var(--txt);border-color:var(--line-2);box-shadow:none}
button.ghost:hover{background:var(--bg)}
button.danger-solid{background:var(--err);color:#fff}
button.danger-solid:hover{background:#a52217}
.dlg-spin{display:flex;justify-content:center;margin-top:18px}
.dlg-spin span{width:30px;height:30px;border-radius:50%;border:3px solid var(--pri-50);border-top-color:var(--pri);animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){dialog[open],.dlg-spin span{animation:none}}
"""

DIALOG = ("<dialog id=dlg aria-labelledby=dlg-title><h3 class=dlg-title id=dlg-title></h3>"
          "<p class=dlg-text></p><div class=dlg-spin hidden><span></span></div>"
          "<div class=dlg-actions><button type=button class='dlg-cancel ghost'></button>"
          "<button type=button class=dlg-ok></button></div></dialog>")

JS = """
function toggleRename(cam){
  const f = document.getElementById('rn-' + cam);
  f.hidden = !f.hidden;
  if (!f.hidden) { f.elements.name.focus(); f.elements.name.select(); }
}
async function renameCamera(ev, cam){
  ev.preventDefault();
  const f = ev.target, msg = f.querySelector('.msg');
  try {
    const r = await fetch('/api/camara/renombrar?camara=' + encodeURIComponent(cam), {method:'POST',
      headers:{'X-Requested-With':'anpr-tuner','Content-Type':'application/json'},
      body: JSON.stringify({name: f.elements.name.value})});
    if (r.ok) { location.reload(); return false; }
    msg.className = 'msg bad'; msg.textContent = await r.text();
  } catch (e) { msg.className = 'msg bad'; msg.textContent = 'Sin conexión con el panel'; }
  return false;
}
async function addCamera(ev){
  ev.preventDefault();
  const f = ev.target, msg = f.querySelector('.msg'), btn = f.querySelector('button');
  const body = {name: f.elements.name.value.trim(), host: f.host.value.trim(), user: f.user.value.trim(),
                password: f.password.value};
  btn.disabled = true; msg.className = 'msg'; msg.textContent = 'Probando la conexión con la cámara...';
  try {
    const r = await fetch('/api/camara/agregar', {method:'POST',
      headers:{'X-Requested-With':'anpr-tuner','Content-Type':'application/json'}, body: JSON.stringify(body)});
    const t = await r.text();
    if (r.ok) {
      const j = JSON.parse(t);
      await modal({title: 'Cámara agregada', text: j.text, kind: 'ok'});
      location.search = '?camara=' + encodeURIComponent(j.id);
      return false;
    }
    msg.className = 'msg bad'; msg.textContent = t;
  } catch (e) { msg.className = 'msg bad'; msg.textContent = 'Sin conexión con el panel'; }
  btn.disabled = false;
  return false;
}
async function startTest(ev, cam){
  ev.preventDefault();
  const f = ev.target, msg = f.querySelector('.msg'), btn = f.querySelector('button');
  const body = {host: f.host.value.trim(), user: f.user.value.trim(), password: f.password.value};
  btn.disabled = true; msg.className = 'msg'; msg.textContent = 'Probando la conexion con la camara...';
  try {
    const r = await fetch('/api/prueba/iniciar?camara=' + encodeURIComponent(cam), {method:'POST',
      headers:{'X-Requested-With':'anpr-tuner','Content-Type':'application/json'}, body: JSON.stringify(body)});
    const t = await r.text();
    if (r.ok) { msg.className = 'msg ok'; msg.textContent = t; setTimeout(() => location.reload(), 1500); return false; }
    msg.className = 'msg bad'; msg.textContent = t;
  } catch (e) { msg.className = 'msg bad'; msg.textContent = 'Sin conexion con el panel'; }
  btn.disabled = false;
  return false;
}
// Modal propio (en lugar de alert/confirm del navegador). Devuelve una promesa
// con true (confirmar) o false (cancelar). busy=true: indicador sin botones.
function modal(o){
  return new Promise(res => {
    const d = document.getElementById('dlg');
    d.querySelector('.dlg-title').textContent = o.title || '';
    d.querySelector('.dlg-text').textContent = o.text || '';
    d.className = o.kind ? 'dlg-' + o.kind : '';
    const ok = d.querySelector('.dlg-ok'), cancel = d.querySelector('.dlg-cancel');
    d.querySelector('.dlg-spin').hidden = !o.busy;
    d.querySelector('.dlg-actions').hidden = !!o.busy;
    ok.textContent = o.ok || 'Aceptar';
    ok.classList.toggle('danger-solid', !!o.danger);
    cancel.hidden = !o.cancel;
    cancel.textContent = o.cancel || '';
    const done = v => { d.close(); res(v); };
    ok.onclick = () => done(true);
    cancel.onclick = () => done(false);
    d.oncancel = e => { e.preventDefault(); if (!o.busy) done(false); };
    if (!d.open) d.showModal();
    if (!o.busy) (o.cancel ? cancel : ok).focus();
  });
}
async function act(url, ask, okLabel){
  const cam = new URL(url, location.href).searchParams.get('camara');
  const danger = /restaur|detener|volver|borrar|eliminar/i.test(url + ' ' + (ask || ''));
  if (ask && !(await modal({title: 'Confirmar', text: ask, ok: okLabel || 'Sí, continuar',
                            cancel: 'Cancelar', danger}))) return;
  let r, t;
  try {
    r = await fetch(url, {method: 'POST', headers: {'X-Requested-With': 'anpr-tuner'}});
    t = await r.text();
  } catch (e) {
    await modal({title: 'Sin conexión', text: 'No se pudo contactar al panel.', kind: 'bad'});
    return;
  }
  if (!r.ok) { await modal({title: 'No se pudo', text: t, kind: 'bad'}); location.reload(); return; }
  if (t !== 'Pedido enviado') {
    if (t && t !== 'ok') await modal({title: 'Listo', text: t, kind: 'ok'});
    if (url.includes('/api/prueba/borrar'))  // la vista del dia borrado ya no existe
      location.search = '?camara=' + encodeURIComponent(cam) + '&dia=todo';
    else location.reload();
    return;
  }
  modal({title: 'Trabajando…', busy: true,
         text: url.includes('/verificar')
           ? 'Verificando cada parámetro en la cámara. Puede tardar varios minutos; no cierres esta página.'
           : 'El motor está ejecutando el pedido en la cámara. Puede tardar hasta un minuto; no cierres esta página.'});
  const t0 = Date.now(), limit = url.includes('/verificar') ? 1200000 : 240000;
  while (Date.now() - t0 < limit) {
    await new Promise(z => setTimeout(z, 2000));
    try {
      const st = await (await fetch('/api/estado?camara=' + encodeURIComponent(cam))).json();
      if (!st.pending) {
        const last = st.last || {ok: true, text: 'Pedido terminado.'};
        await modal({title: last.ok ? 'Listo' : 'No se pudo', text: last.text, kind: last.ok ? 'ok' : 'bad'});
        location.reload();
        return;
      }
    } catch (e) {}
  }
  await modal({title: 'Sigue en curso', text: 'El pedido tarda más de lo normal. Revisa el panel en unos minutos.'});
  location.reload();
}
// recarga periodica sin interrumpir un modal abierto ni un formulario a medio llenar
setInterval(() => {
  const a = document.activeElement;
  if (!document.getElementById('dlg').open && !(a && a.tagName === 'INPUT')) location.reload();
}, 120000);
"""


def esc(x):
    return html.escape("" if x is None else str(x))


def pct(x):
    return "—" if x is None else f"{x * 100:.0f}%"


def fmt_ts(ts, with_date=True):
    if not ts:
        return "—"
    d = datetime.fromtimestamp(ts)
    return d.strftime("%d/%m %H:%M") if with_date else d.strftime("%H:%M")


# ------------------------------------------------------------------ datos
def _scope(view):
    """Filtro SQL de sesion: 'todo' = todas las pruebas."""
    if view == "todo":
        return " and session_id is not null", []
    return " and session_id=?", [view]


def _stats(store, cam, h, block, view):
    sq, sa = _scope(view)
    r = store.one("select count(*) n, sum(format_ok) f, avg(json_extract(metrics,'$.plate_w')) pw"
                  " from events where camera=? and config_hash=? and window=? and ignored is null" + sq,
                  cam.id, h, block, *sa)
    n = r["n"] or 0
    return {"n": n, "rate": (r["f"] or 0) / n if n else None, "pw": r["pw"]}


def _examples(store, cam, h, block, view, exp_id=None):
    """Mejor, tipica y peor placa de una configuracion en un bloque."""
    from . import quality
    sq, sa = _scope(view)
    extra, ea = ("", []) if exp_id is None else (" and experiment_id=?", [exp_id])
    rows = store.q("select crop_path, plate, confidence, format_ok, quality from events"
                   " where camera=? and config_hash=? and window=? and crop_path is not null"
                   " and ignored is null" + sq + extra, cam.id, h, block, *sa, *ea)
    return [{"label": lab, "crop": r["crop_path"], "plate": r["plate"],
             "conf": r["confidence"], "ok": r["format_ok"]}
            for lab, r in quality.pick_examples([dict(r) for r in rows])]


def block_data(store, cam, block, view, params_meta):
    sq, sa = _scope(view)
    exps = [dict(r) for r in store.q(
        "select * from experiments where camera=? and " + WIN_MATCH + " and status<>'rejected'" + sq +
        " order by id", cam.id, block, block, *sa)]
    n_events = store.one("select count(*) c from events where camera=? and window=?"
                         " and ignored is null" + sq, cam.id, block, *sa)["c"]
    n_ignored = store.one("select count(*) c from events where camera=? and window=?"
                          " and ignored is not null" + sq, cam.id, block, *sa)["c"]
    if view == "todo":
        init_hash = store.stable(cam.id, DEFAULT_WINDOW)[0]
    elif exps:
        init_hash = exps[0]["base_hash"]
    else:
        r = store.one("select config_hash from events where camera=? and window=?" + sq +
                      " order by ts limit 1", cam.id, block, *sa)
        init_hash = r["config_hash"] if r else None
    init = _stats(store, cam, init_hash, block, view) if init_hash else {"n": 0, "rate": None, "pw": None}
    ex = _examples(store, cam, init_hash, block, view) if init_hash else []
    steps = [{"kind": "init", "label": "Inicial", "change": "Configuración de partida",
              "rate": init["rate"], "delta": None, "pw": init["pw"], "n": init["n"],
              "examples": ex}]
    prev_rate = init["rate"]
    best_hash, best = init_hash, init
    dropped = []
    for e in exps:
        res = json.loads(e["result"] or "{}")
        label = ROLE_LABEL.get(e["role"], e["role"] or e["param"])
        change = f"{label} {e['old_value']} → {e['new_value']}"
        if e["status"] in ("kept", "running"):
            st = _stats(store, cam, e["new_hash"], block, view)
            ex = _examples(store, cam, e["new_hash"], block, view, e["id"])
            rate = st["rate"]
            steps.append({"kind": "kept" if e["status"] == "kept" else "run",
                          "label": ("Mejora " + str(sum(1 for s in steps if s["kind"] == "kept") + 1))
                          if e["status"] == "kept" else "En prueba",
                          "change": change, "rate": rate,
                          "delta": None if rate is None or prev_rate is None else rate - prev_rate,
                          "pw": st["pw"], "n": st["n"], "examples": ex,
                          "target": min_samples(store, cam)})
            if e["status"] == "kept":
                prev_rate, best_hash, best = rate, e["new_hash"], st
        else:
            dropped.append({"change": change, "status": e["status"],
                            "reason": res.get("reason") or "", "delta": res.get("delta")})
    init_cfg = store.config(init_hash) or {} if init_hash else {}
    best_cfg = store.config(best_hash) or {} if best_hash else {}
    rows = []
    for k in sorted(set(init_cfg) | set(best_cfg)):
        role = (params_meta.get(k) or {}).get("role")
        if not role:
            continue
        rows.append({"label": ROLE_LABEL.get(role, role), "a": _cfg_val(init_cfg.get(k), role),
                     "b": _cfg_val(best_cfg.get(k), role)})
    rows.sort(key=lambda r: (r["a"] == r["b"], r["label"]))
    return {"n_events": n_events, "n_ignored": n_ignored, "init": init, "best": best, "steps": steps,
            "dropped": dropped, "cfg": rows, "changed": sum(r["a"] != r["b"] for r in rows)}


# ------------------------------------------------------------------ HTML
def _img(cam, rel, plate):
    if not rel:
        return "<span>sin imagen</span>"
    return f"<img src='/{esc(cam.id)}/{esc(rel)}' alt='Placa {esc(plate)}' loading=lazy>"


def min_samples(store, cam):
    return cam.low_traffic_min_samples if low_traffic_on(store, cam) else cam.minimum_vehicle_samples


def jsq(v):
    """Texto para una cadena JS '...' dentro de un atributo HTML."""
    return esc(str(v).replace("\\", "\\\\").replace("'", "\\'"))


def _dur(hours):
    return f"{hours / 24:g} días" if hours >= 48 else f"{hours:g} h"


def _delta(d):
    if d is None:
        return ""
    cls = "ok" if d > 0 else ("bad" if d < 0 else "")
    return f"<span class='d {cls}'>{d * 100:+.0f} pts</span>"


def block_html(cam, w, data):
    name = BLOCK_NAMES.get(w.name, w.name.replace("_", " ").capitalize())
    light = BLOCK_LIGHT.get(w.name, "")
    h = [f"<section class=card id='b-{esc(w.name)}'>"]
    ini, best = data["init"], data["best"]
    if data["n_events"] == 0:
        badge = "<span class=chip>Sin vehículos todavía</span>"
    elif any(s["kind"] == "run" for s in data["steps"]):
        badge = "<span class='chip warn'>Probando un cambio</span>"
    elif ini["rate"] is not None and best["rate"] is not None and best["rate"] > ini["rate"]:
        badge = f"<span class='chip ok'>Mejoró {(best['rate'] - ini['rate']) * 100:+.0f} pts</span>"
    else:
        badge = "<span class='chip pri'>Midiendo</span>"
    h.append(f"<div class=row><div><h2>{esc(name)}</h2><p class=sub>{w.start:%H:%M}–{w.end:%H:%M} · {esc(light)}</p></div>"
             f"<span class=spacer></span>{badge}</div>")
    if data["n_events"] == 0:
        h.append("<p class=empty>Todavía no pasó ningún vehículo en este bloque durante la prueba seleccionada.</p></section>")
        return "".join(h)
    rate_cls = "ok" if (best["rate"] or 0) > (ini["rate"] or 0) else ""
    px_cls = "ok" if (best["pw"] or 0) > (ini["pw"] or 0) + 5 else ""
    h.append("<div class=kpis>")
    h.append(f"<div class=kpi><div class=t-label>Placas leídas</div><div class=t-big>{pct(ini['rate'])} <span class=arrow>→</span> "
             f"<span class={rate_cls}>{pct(best['rate'])}</span></div><div class=t-sub>Con texto de placa válido · inicial vs mejor</div></div>")
    pw = lambda v: "—" if not v else f"{v:.0f} px"
    h.append(f"<div class=kpi><div class=t-label>Tamaño de la placa</div><div class=t-big>{pw(ini['pw'])} <span class=arrow>→</span> "
             f"<span class={px_cls}>{pw(best['pw'])}</span></div><div class=t-sub>Ancho del recorte · referencia ≥ 130 px</div></div>")
    h.append(f"<div class=kpi><div class=t-label>Evidencia</div><div class=t-big>{data['n_events']}</div>"
             f"<div class=t-sub>vehículos en este bloque · {data['changed']} parámetros cambiados"
             + (f" · {data['n_ignored']} de otro carril no cuentan" if data.get("n_ignored") else "")
             + "</div></div></div>")
    h.append("<h3>Cómo se ve la placa en cada mejora</h3><div class=steps>")
    for s in data["steps"]:
        cls = {"kept": "step kept", "run": "step run"}.get(s["kind"], "step")
        sub = (f"{s['n']} de {s['target']} vehículos" if s["kind"] == "run"
               else f"Placa {pw(s['pw'])} · {s['n']} veh.")
        shots = []
        for x in s.get("examples") or []:
            conf = "" if x["conf"] is None else f" · {x['conf']}%"
            cls_ok = "ok" if x["ok"] else "bad"
            shots.append(f"<figure>{_img(cam, x['crop'], x['plate'])}<figcaption><b>{esc(x['label'])}</b>"
                         f" · <span class={cls_ok}>{esc(x['plate'] or 'sin texto')}</span>{conf}"
                         f"</figcaption></figure>")
        shots = "".join(shots)
        h.append(f"<div class='{cls}'><div class=shots>{shots or '<span>sin imagen</span>'}</div><div class=b>"
                 f"<div class=k>{esc(s['label'])}</div><div class=c>{esc(s['change'])}</div>"
                 f"<div class=r><b>{pct(s['rate'])}</b>{_delta(s['delta'])}</div>"
                 f"<div class=t-sub>{esc(sub)}</div></div></div>")
    h.append("</div><div class=cols>")
    h.append("<div style='flex:3 1 440px'><h3>Inicial vs. mejor encontrada</h3>")
    changed = [r for r in data["cfg"] if r["a"] != r["b"]]
    if changed:
        h.append("<div class=tbl-wrap><table class=tbl><tr><th>Parámetro</th><th>Inicial</th><th>Mejor</th></tr>")
        for r in changed:
            h.append(f"<tr><td>{esc(r['label'])}</td><td class='mono same'>{esc(r['a'])}</td>"
                     f"<td class='mono chg'>{esc(r['b'])}</td></tr>")
        h.append("</table></div>")
        rest = len(data["cfg"]) - len(changed)
        if rest:
            h.append(f"<p class=t-sub>Los otros {rest} parámetros siguen igual que al inicio.</p>")
    elif data["cfg"]:
        h.append("<p class=empty>Todavía igual que al inicio: ningún cambio mejoró la lectura.</p>")
    else:
        h.append("<p class=empty>Sin parámetros verificados todavía.</p>")
    h.append("</div><div style='flex:2 1 300px'><h3>Probado y descartado</h3>")
    if data["dropped"]:
        h.append("<ul class=list>")
        for d in data["dropped"]:
            what = {"reverted": "revertido", "inconclusive": "inconcluso", "error": "error"}.get(d["status"], d["status"])
            dl = "" if d["delta"] is None else f"{d['delta'] * 100:+.0f} pts · "
            cls = "bad" if d["status"] == "reverted" else "warn"
            h.append(f"<li><span>{esc(d['change'])}</span><span class={cls} title='{esc(d['reason'])}'>{dl}{what}</span></li>")
        h.append("</ul>")
    else:
        h.append("<p class=empty>Nada descartado.</p>")
    h.append("</div></div></section>")
    return "".join(h)


def summary_html(blocks, min_n=30):
    """Resumen de mejora: tasa de placas leidas inicial vs mejor por bloque
    (dumbbell: aro = inicial, punto = mejor) y total ponderado por vehiculos.
    Con menos de min_n vehiculos el dato se marca como "pocos datos"."""
    head = ("<section class=card><h2>Resumen de mejora</h2>"
            "<p class=sub>Placas leídas con formato válido: configuración inicial contra la mejor "
            "encontrada en cada bloque.</p>")
    if not any(d["n_events"] and d["init"]["rate"] is not None for _, d in blocks):
        return (head + "<div class=db-none><b>Todavía no hay vehículos medidos.</b>"
                "<span>El resumen se llena a medida que avanza la prueba: cada bloque necesita "
                f"al menos {min_n} vehículos para un resultado confiable.</span></div></section>")
    rows, ti, tb, ni, nb, total = [], 0.0, 0.0, 0, 0, 0
    for w, d in blocks:
        ini, best = d["init"], d["best"]
        name = BLOCK_NAMES.get(w.name, w.name.replace("_", " ").capitalize())
        if not d["n_events"] or ini["rate"] is None:
            rows.append(f"<div class='db-row db-off'><div class=db-name>{esc(name)}</div>"
                        f"<div class=db-wait>Sin vehículos todavía</div></div>")
            continue
        a, b = ini["rate"], best["rate"] if best["rate"] is not None else ini["rate"]
        n = d["n_events"]
        total += n
        ti += a * ini["n"]; ni += ini["n"]
        tb += b * (best["n"] or ini["n"]); nb += best["n"] or ini["n"]
        lo, hi = min(a, b) * 100, max(a, b) * 100
        delta = (b - a) * 100
        dcls = "ok" if delta > 0.5 else ("bad" if delta < -0.5 else "same")
        few = n < min_n
        tip = (f"{name}: inicial {a * 100:.0f}% ({ini['n']} veh.) → mejor {b * 100:.0f}% "
               f"({best['n']} veh.)" + (" · pocos datos" if few else ""))
        rows.append(
            f"<div class='db-row{' db-few' if few else ''}' title='{esc(tip)}'><div class=db-name>{esc(name)}"
            f"<small>{n} veh.{' · pocos datos' if few else ''}</small></div>"
            f"<div class=db-track><span class=db-line style='left:{lo:.1f}%;width:{hi - lo:.1f}%'></span>"
            f"<span class='db-dot ini' style='left:{a * 100:.1f}%'></span>"
            f"<span class='db-dot best' style='left:{b * 100:.1f}%'></span></div>"
            f"<div class=db-val>{a * 100:.0f}% → <b>{b * 100:.0f}%</b> "
            f"<span class={dcls}>{delta:+.0f} pts</span></div></div>")
    ta, tbb = ti / ni * 100, tb / nb * 100
    dd = tbb - ta
    few_total = total < min_n
    hero = (f"<div class=hero><div><div class=t-label>Placas leídas, todo el día</div>"
            f"<div class=hero-num>{ta:.0f}% <span class=arrow>→</span> <b>{tbb:.0f}%</b>"
            + (" <span class='chip warn'>Pocos datos</span>" if few_total else "") + "</div>"
            f"<div class=t-sub>{total} vehículos, ponderado por bloque · "
            f"<span class={'ok' if dd > 0.5 else ('bad' if dd < -0.5 else 'same')}>{dd:+.0f} puntos</span>"
            + (f" · se vuelve confiable con {min_n} o más por bloque" if few_total else "")
            + "</div></div></div>")
    return (head + hero +
            "<div class=db-legend><span><i class='db-dot ini'></i>Inicial</span>"
            "<span><i class='db-dot best'></i>Mejor encontrada</span></div>"
            "<div class=db-axis><span></span><div><span>0%</span><span>50%</span><span>100%</span></div><span></span></div>"
            "<div class=db>" + "".join(rows) + "</div></section>")


def camera_html(store, cam, params_meta, status, view):
    sess = store.active_session(cam.id)
    sessions = store.sessions(cam.id)
    if view != "todo" and not any(str(x["id"]) == str(view) for x in sessions):
        view = "todo"  # el dia elegido es de otra camara
    h = []
    # estado
    chips = []
    if status.get("connected"):
        chips.append("<span class='chip ok'>Cámara en línea</span>")
    else:
        chips.append("<span class='chip bad'>Cámara sin conexión</span>")
    last = store.get_state(cam.id, "last_event_ts")
    chips.append(f"<span class=chip>Último vehículo: {fmt_ts(last)}</span>")
    if store.get_state(cam.id, "suspended"):
        chips.append("<span class='chip bad'>Afinado suspendido</span>")
    lt = low_traffic_on(store, cam)
    if lt:
        pd = (store.get_state(cam.id, "low_traffic") or {}).get("per_day")
        chips.append("<span class=chip title='Afina por grupo de luz y confirma lecturas con las placas "
                     "que se repiten'>Bajo tránsito" + (f" · ~{pd:.0f} carros/día" if pd is not None else "")
                     + "</span>")
    verified = sum(1 for p in params_meta.values() if p.get("write_verified"))
    cid = esc(cam.id)
    name = esc(cam.location or cam.id)
    tools = (f"<button type=button class=link onclick=\"toggleRename('{cid}')\">Cambiar nombre</button>")
    if status.get("n_cams", 1) > 1:
        if sess:
            tools += (" <button type=button class='link del' disabled title='Detén la prueba para "
                      "eliminarla'>Eliminar cámara</button>")
        else:
            tools += (f" <button type=button class='link del' data-act onclick=\"act('/api/camara/eliminar?"
                      f"camara={cid}','¿Eliminar la cámara «{jsq(cam.location or cam.id)}» del afinado? Antes se deja en su "
                      f"configuración inicial. Se borran sus pruebas del panel; sus respaldos y fotos quedan "
                      f"archivados en la Pi.','Sí, eliminar')\">Eliminar cámara</button>")
    h.append(f"<div class=card><div class=row><div><h1>Afinado de imagen ANPR</h1>"
             f"<p class=sub><span id='nm-{cid}'>{name}</span> <span class=tools>{tools}</span></p>"
             f"<form class=rename id='rn-{cid}' hidden onsubmit=\"return renameCamera(event,'{cid}')\">"
             f"<input name=name maxlength=80 required value='{name}' aria-label='Nombre de la cámara'>"
             f"<button type=submit>Guardar</button><button type=button class=ghost "
             f"onclick=\"toggleRename('{cid}')\">Cancelar</button><span class=msg role=status></span></form>"
             f"</div><span class=spacer></span>{''.join(chips)}</div>")
    # prueba
    if sess:
        el = time.time() - sess["started_ts"]
        tot = sess["ends_ts"] - sess["started_ts"]
        prog = max(0, min(100, el / tot * 100))
        win = cam.window_at(datetime.now())
        bname = BLOCK_NAMES.get(win.name, win.name) if win else "—"
        h.append(f"<div style='margin-top:18px' class=row><div style='flex:1 1 360px'>"
                 f"<div class=t-label>Prueba en curso</div><div style='font-size:18px;font-weight:700;color:var(--ink)'>"
                 f"Día {sess['day']} · bloque actual: {esc(bname)}</div>"
                 f"<div class=bar><div style='width:{prog:.1f}%'></div></div>"
                 f"<div class=t-sub>Inició {fmt_ts(sess['started_ts'])} · termina {fmt_ts(sess['ends_ts'])}</div>"
                 + (f"<div class=t-sub>Bajo tránsito: los bloques se afinan juntos por luz "
                    f"({esc(', '.join(cam.light_groups) or 'sin grupos')}). Cada cambio se decide con al menos "
                    f"{cam.low_traffic_min_samples} carros por lado: se pausa fuera de su grupo y sigue al volver. "
                    f"Si el día termina sin decidirlo, sigue en la prueba del día siguiente.</div>" if lt else "") + "</div>"
                 f"<button class=danger data-act onclick=\"act('/api/prueba/detener?camara={esc(cam.id)}',"
                 f"'¿Detener la prueba? La cámara vuelve a su configuración inicial.')\">Detener prueba</button></div>")
    else:
        cid = esc(cam.id)
        hours = session_hours(store, cam)
        pw_hint = "dejar vacío para usar la guardada" if status.get("has_pass") else ""
        h.append(f"<form class=start onsubmit=\"return startTest(event,'{cid}')\" autocomplete=off>"
                 f"<div class=t-label>Sin prueba en curso</div>"
                 f"<p class=t-sub style='font-size:13.5px;margin:2px 0 14px'>Una prueba dura {_dur(hours)} y pasa "
                 f"por todos los bloques del día; " + ("los bloques con la misma luz buscan juntos su mejor "
                 "configuración (bajo tránsito)" if lt else "cada bloque busca su mejor configuración") +
                 f". Al terminar, la cámara "
                 f"vuelve a su configuración inicial. Antes de empezar se prueba la conexión con estos datos.</p>"
                 f"<div class=fields>"
                 f"<div><label for='ip-{cid}'>IP de la cámara</label><input id='ip-{cid}' name=host required "
                 f"value='{esc(status.get('host') or '')}' placeholder='192.168.1.64' inputmode=decimal></div>"
                 f"<div><label for='us-{cid}'>Usuario</label><input id='us-{cid}' name=user required "
                 f"value='{esc(status.get('user') or '')}'></div>"
                 f"<div><label for='pw-{cid}'>Contraseña</label><input id='pw-{cid}' name=password type=password "
                 f"placeholder='{pw_hint}' {'' if status.get('has_pass') else 'required'}></div>"
                 f"<button type=submit data-act>Iniciar prueba de {_dur(hours)}</button></div>"
                 f"<p class=msg role=status></p></form>")
    if verified == 0:
        vres = store.get_state(cam.id, "verify_result")
        if store.get_state(cam.id, "verify_request"):
            h.append("<div class=note>Verificando parámetros en la cámara…</div>")
        elif params_meta:
            fail = (f"<br><b>Último intento:</b> {esc(vres['text'])}" if vres and not vres.get("ok") else "")
            h.append(f"<div class=note>La cámara todavía no tiene parámetros verificados: una prueba solo "
                     f"medirá, sin cambiar la configuración. La verificación cambia cada parámetro a un valor "
                     f"vecino, lo relee y lo devuelve a como estaba (unos minutos).{fail}"
                     f"<div style='margin-top:10px'><button type=button data-act onclick=\"act("
                     f"'/api/camara/verificar?camara={esc(cam.id)}','¿Verificar los parámetros de "
                     f"{jsq(cam.location or cam.id)}? La imagen cambia unos segundos por parámetro y queda "
                     f"como estaba.','Verificar')\">Verificar parámetros</button></div></div>")
        else:
            h.append("<div class=note>Leyendo la configuración de la cámara (solo lectura). Si no avanza, "
                     "revisar que esté en línea con la IP y los datos de acceso de abajo.</div>")
    h.append("</div>")
    # selector de dia
    h.append("<div class=days>")
    qc = f"?camara={esc(cam.id)}&"
    h.append(f"<a href='{qc}dia=todo' class='{'active' if view == 'todo' else ''}'>Todas las pruebas</a>")
    for s in sessions:
        st = {"running": "en curso", "finished": "completa", "stopped": "detenida"}.get(s["status"], s["status"])
        act = "active" if str(view) == str(s["id"]) else ""
        link = f"<a href='{qc}dia={s['id']}' class='{act}'>Día {s['day']}<small>{fmt_ts(s['started_ts'])} · {st}</small></a>"
        if s["status"] == "running":
            h.append(f"<span class=day>{link}</span>")
            continue
        n_ev = store.one("select count(*) c from events where camera=? and session_id=?", cam.id, s["id"])["c"]
        n_ex = store.one("select count(*) c from experiments where camera=? and session_id=?", cam.id, s["id"])["c"]
        ask = (f"¿Borrar los datos del Día {s['day']}? Se borran {n_ev} vehículos, {n_ex} experimentos y sus fotos. "
               f"Lo que aprendió ese día deja de usarse. No cambia nada en la cámara.")
        h.append(f"<span class=day>{link}<button class=day-del type=button title='Borrar Día {s['day']}' "
                 f"aria-label='Borrar Día {s['day']}' data-act onclick=\"act('/api/prueba/borrar?camara={esc(cam.id)}"
                 f"&id={s['id']}','{esc(ask)}','Sí, borrar')\">{TRASH}</button></span>")
    h.append("</div>")
    blocks = [(w, block_data(store, cam, w.name, view, params_meta)) for w in cam.windows]
    h.append(summary_html(blocks, min_samples(store, cam)))
    for w, data in blocks:
        h.append(block_html(cam, w, data))
    h.append(scenes_html(store, cam, params_meta))
    h.append(backups_html(store, cam, params_meta))
    return "".join(h)


def backups_html(store, cam, params_meta):
    """Tarjeta de respaldos manuales: crear y restaurar. Siempre visible; los
    botones se desactivan cuando no se pueden usar (con el motivo)."""
    import os
    from . import backups
    ready = any(p.get("role") == "scene_schedule" and p.get("write_verified")
                for p in params_meta.values())
    cid = esc(cam.id)
    sess = store.active_session(cam.id)
    pending = store.get_state(cam.id, "backup_request")
    res = store.get_state(cam.id, "backup_result")
    items = backups.list_backups(os.path.join(store.data_dir, cam.id))
    h = ["<section class=card><div class=row><div><h2>Respaldos de la cámara</h2>"
         "<p class=sub>Guarda el horario de escenas, los ajustes de las 6 escenas y el video. "
         "Si aplicas mejoras y no te convencen, vuelve a un respaldo. Al crear uno, la cámara "
         "pasa unos segundos por cada escena y vuelve a la suya.</p></div><span class=spacer></span>"]
    why = ("Primero hay que verificar los parámetros de la cámara." if not ready
           else "Detén la prueba para crear o restaurar un respaldo: la cámara pasa por todas sus "
                "escenas y alteraría el experimento." if sess else "")
    if pending:
        h.append("<span class='chip warn'>Pedido en curso: el motor lo ejecuta en su próximo ciclo</span>")
    elif why:
        h.append(f"<button disabled title='{esc(why)}'>Crear respaldo ahora</button>")
    else:
        h.append(f"<button data-act onclick=\"act('/api/respaldo/crear?camara={cid}',"
                 f"'¿Crear un respaldo ahora? La cámara pasa unos segundos por cada escena.')\">"
                 f"Crear respaldo ahora</button>")
    h.append("</div>")
    if why and not pending:
        h.append(f"<p class=t-sub style='margin:10px 0 0'>{esc(why)}</p>")
    if items:
        h.append("<div class=tbl-wrap><table class=tbl><tr><th>Fecha</th><th>Escena activa</th>"
                 "<th>Horario</th><th></th></tr>")
        for b in items:
            btn = ""
            if not pending and why:
                btn = f"<button class=danger disabled title='{esc(why)}'>Restaurar</button>"
            elif not pending:
                btn = (f"<button class=danger data-act onclick=\"act('/api/respaldo/restaurar?camara={cid}"
                       f"&id={esc(b['id'])}','¿Volver la cámara a este respaldo? Pasa a ser la "
                       f"configuración inicial.')\">Restaurar</button>")
            if not pending:
                warn = ("Es el respaldo ORIGINAL de la instalación: si lo borras no se puede recuperar. "
                        if "ORIGINAL" in (b.get("note") or "") else "")
                btn += (f" <button class=ghost data-act onclick=\"act('/api/respaldo/borrar?camara={cid}"
                        f"&id={esc(b['id'])}','{warn}¿Borrar el respaldo del {fmt_ts(b['at'])}? "
                        f"No cambia nada en la cámara.','Sí, borrar')\">Borrar</button>")
            note = f"<br><small class=t-sub>{esc(b['note'])}</small>" if b.get("note") else ""
            h.append(f"<tr><td class=mono>{fmt_ts(b['at'])}{note}</td><td class=mono>{esc(b['active_scene'])}</td>"
                     f"<td>{esc(SCHEDULE_LABEL.get(b['schedule_mode'], b['schedule_mode']))}</td>"
                     f"<td>{btn}</td></tr>")
        h.append("</table></div>")
    else:
        h.append("<p class=empty>Todavía no hay respaldos.</p>")
    if res:
        cls = "ok" if res["ok"] else "bad"
        h.append(f"<p class='msg {cls}'>{fmt_ts(res['at'])}: {esc(res['text'])}</p>")
    h.append("</section>")
    return "".join(h)


def scenes_html(store, cam, params_meta):
    """Tarjeta del horario de escenas: lo aplicado, lo propuesto y las acciones."""
    from . import scenes
    verified = {k: p for k, p in params_meta.items() if p.get("write_verified")}
    if not any(p.get("role") == "scene_schedule" for p in verified.values()):
        return ""
    cid = esc(cam.id)
    applied = store.get_state(cam.id, "scene_plan")
    pending = store.get_state(cam.id, "scene_request")
    res = store.get_state(cam.id, "scene_result")
    sess = store.active_session(cam.id)
    h = ["<section class=card><div class=row><div><h2>Horario de la cámara</h2>"
         "<p class=sub>La cámara cambia de escena por hora; cada escena guarda sus propios ajustes. "
         "Aquí se lleva lo mejor de cada bloque a ese horario, para que la cámara lo aplique sola.</p></div>"
         "<span class=spacer></span>"]
    h.append("<span class='chip ok'>Horario afinado aplicado</span>" if applied
             else "<span class=chip>Horario original de la cámara</span>")
    h.append("</div>")

    def table(ranges):
        t = ["<div class=tbl-wrap><table class=tbl><tr><th>Horario</th><th>Escena</th>"
             "<th>Ajustes</th><th>Bloques</th></tr>"]
        for r in ranges:
            what = ("Originales de la cámara" if r["kind"] == "orig" else "Afinados en la prueba")
            names = ", ".join(BLOCK_NAMES.get(b, b) for b in r["blocks"])
            t.append(f"<tr><td class=mono>{scenes.hhmm(r['begin'])}–{scenes.hhmm(r['end'])}</td>"
                     f"<td class=mono>{esc(r['scene'])}</td><td class='{'chg' if r['kind'] == 'tuned' else 'same'}'>"
                     f"{what}</td><td>{esc(names)}</td></tr>")
        t.append("</table></div>")
        return "".join(t)

    if applied:
        h.append(f"<h3>Aplicado el {fmt_ts(applied['at'])}</h3>{table(applied['ranges'])}")
    try:
        plan = scenes.plan_for(store, cam, verified)
    except scenes.SceneError as e:
        plan = None
        h.append(f"<p class=empty>{esc(e)}</p>")
    if plan:
        h.append(f"<h3>{'Propuesta con los resultados actuales' if applied else 'Propuesta'}</h3>")
        if not plan["scene_of"]:
            h.append("<p class=empty>Ningún bloque tiene todavía ajustes propios: el horario "
                     "quedaría igual al original.</p>")
        else:
            h.append(table(plan["ranges"]))
            for n in plan["notes"]:
                h.append(f"<div class=note>{esc(n)}</div>")
    btns = []
    if pending:
        btns.append("<span class='chip warn'>Pedido en curso: el motor lo ejecuta en su próximo ciclo</span>")
    else:
        if plan and plan["scene_of"] and not sess:
            btns.append(f"<button data-act onclick=\"act('/api/escenas/aplicar?camara={cid}',"
                        f"'¿Escribir este horario en la cámara? Se respaldan el horario y las escenas "
                        f"que se modifican.')\">Aplicar horario en la cámara</button>")
        elif sess:
            btns.append("<span class=t-sub>Para aplicar el horario, primero termina o detén la prueba.</span>")
        if applied:
            btns.append(f"<button class=danger data-act onclick=\"act('/api/escenas/revertir?camara={cid}',"
                        f"'¿Volver al horario y las escenas originales de la cámara?')\">"
                        f"Volver al horario original</button>")
    if btns:
        h.append(f"<div class=row style='margin-top:14px'>{''.join(btns)}</div>")
    if res:
        cls = "ok" if res["ok"] else "bad"
        h.append(f"<p class='msg {cls}'>{fmt_ts(res['at'])}: {esc(res['text'])}</p>")
    h.append("</section>")
    return "".join(h)


NEW_TAB = "__nueva"
ADD_CAMERA = (
    "<section class='card addcam'><h1>Agregar cámara</h1>"
    "<form onsubmit=\"return addCamera(event)\" autocomplete=off>"
    "<p class=t-sub style='font-size:13.5px;margin:8px 0 14px'>Por ejemplo la cámara de salida. Usa los mismos "
    "bloques y límites que la primera cámara, con sus propios datos, pruebas y respaldos. Se prueba la "
    "conexión con una sola consulta antes de guardarla.</p><div class=fields>"
    "<div><label for=ac-name>Nombre</label><input id=ac-name name=name required maxlength=40 "
    "placeholder='Salida principal'></div>"
    "<div><label for=ac-ip>IP de la cámara</label><input id=ac-ip name=host required "
    "placeholder='192.168.1.65' inputmode=decimal></div>"
    "<div><label for=ac-us>Usuario</label><input id=ac-us name=user required></div>"
    "<div><label for=ac-pw>Contraseña</label><input id=ac-pw name=password type=password required></div>"
    "<button type=submit data-act>Agregar</button></div><p class=msg role=status></p></form></section>")


def tabs_html(cams_meta, sel):
    """Una pestana por camara (con su estado) y una para agregar otra."""
    h = ["<nav class=camtabs aria-label='Cámaras'>"]
    for c, _, st in cams_meta:
        cur = " aria-current=page" if c.id == sel else ""
        dot = "ok" if st.get("connected") else "bad"
        h.append(f"<a href='?camara={esc(c.id)}'{cur}><span class='dot {dot}' title='"
                 f"{'En línea' if dot == 'ok' else 'Sin conexión'}'></span>{esc(c.location or c.id)}</a>")
    cur = " aria-current=page" if sel == NEW_TAB else ""
    h.append(f"<a class=add href='?camara={NEW_TAB}'{cur}>+ Agregar cámara</a></nav>")
    return "".join(h)


def render(store, cams_meta, view="todo", sel=None):
    """cams_meta: lista de (cam, params_meta, status_dict). sel: camara a
    mostrar (pestana); por defecto la primera."""
    ids = [c.id for c, _, _ in cams_meta]
    if sel != NEW_TAB and sel not in ids:
        sel = ids[0] if ids else NEW_TAB
    body = tabs_html(cams_meta, sel) + ("".join(
        camera_html(store, c, pm, st, view) for c, pm, st in cams_meta if c.id == sel)
        if sel != NEW_TAB else ADD_CAMERA)
    return (f"<!DOCTYPE html><html lang=es><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Afinado ANPR · Aditum</title>"
            f"<style>{CSS}</style></head><body>"
            f"<header class=appbar><div class=appbar-inner><img src='/static/aditum-logo.png' alt='Aditum'>"
            f"<span class=sep></span><span class=tag>ANPR · Afinado de imagen</span></div></header>"
            f"<main class=wrap>{body}</main>{DIALOG}<script>{JS}</script></body></html>")
