"""Panel web del control continuo: estado, calidad de lectura y bitacora.

Estilo tomado del panel /admin de aditum-gate (tokens, appbar, tarjetas,
chips, tablas). Se genera en cada request desde la base; no usa recursos
externos (el logo se sirve desde anpr_tuner/static). No muestra placas ni
fotos: el servicio no las guarda.
"""
import html
import json
import time
from datetime import datetime

from .engine import overview

CTX_LABEL = {"dia": "Día", "noche": "Noche (infrarrojo)"}
PROBLEM_LABEL = {"quemada": "Placa quemada", "oscura": "Placa oscura", "sin_lectura": "Lectura baja",
                 "manual": "Ajuste a mano", "freno": "Freno general"}
# Nombres y valores de los ajustes en ingles, como los muestra la camara
VAL_LABEL = {"true": "ON", "false": "OFF", "auto": "Auto", "manual": "Manual",
             "AUTO": "Auto", "MANUAL": "Manual", "close": "OFF", "open": "ON",
             "day": "Day", "night": "Night", "schedule": "Scheduled",
             "eventTrigger": "Event Trigger", "videoAuto": "Auto (video)", "irLight": "IR Light",
             "general": "Normal Mode", "advanced": "Expert Mode", "outdoor": "Outdoor", "indoor": "Indoor",
             "normal": "Normal", "backlight": "Back Light", "frontlight": "Front Light",
             "lowIllumination": "Low Illumination", "custom1": "Custom 1", "custom2": "Custom 2",
             "pIris-General": "P-Iris"}
# Ajuste manual: grupos en el orden en que se suelen tocar; (titulo, roles, abierto)
MANUAL_GROUPS = [
    ("Scene & Exposure", ["scene", "exposure_mode", "exposure_time", "gain", "iris_mode", "iris",
                          "auto_iris_level"], True),
    ("Supplement Light", ["supplement_light", "supplement_light_mode", "ir_brightness", "ir_brightness_low"], True),
    ("Image & Backlight", ["brightness", "contrast", "wdr_level", "hlc", "hlc_level", "overexpose_suppress"], False),
    ("Focus, Sharpness, Noise & Color", ["focus_mode", "sharpness", "dnr_mode", "dnr_level", "dehaze", "dehaze_level", "saturation",
                                  "gray_scale"], False),
    ("Day/Night Switch", ["day_night", "day_night_sensitivity", "day_night_delay"], False),
]
ROLE_HELP = {
    "scene": "Juego completo de ajustes de la cámara. Cada escena guarda los suyos.",
    "exposure_time": "Más rápido: menos luz y placa menos movida. Tope 1/250 por la velocidad en la aguja.",
    "gain": "Amplifica la señal: aclara la imagen pero agrega ruido.",
    "exposure_mode": "En automático la cámara decide obturador y ganancia dentro de sus límites.",
    "supplement_light_mode": "En manual se puede fijar el brillo del infrarrojo.",
    "focus_mode": "Para enfocar: poner Auto, esperar a que se vea nítido y pasar a Manual. El servicio lo mantiene siempre en Manual, donde lo dejaste.",
    "ir_brightness": "Haz alto (lejos). Bajarlo si la placa sale quemada de noche.",
    "ir_brightness_low": "Haz bajo (cerca).",
    "brightness": "Brillo general de la imagen.",
    "wdr_level": "Compensa zonas muy claras y muy oscuras en la misma imagen.",
    "hlc": "Atenúa luces fuertes, como los faros.",
    "overexpose_suppress": "Evita que el infrarrojo queme lo que está cerca.",
    "dnr_level": "Más alto: menos ruido, pero bordes menos nítidos.",
    "day_night": "Cuándo pasa la cámara de color a infrarrojo.",
}
ROLE_LABEL = {
    "zoom": "Zoom", "focus": "Focus", "focus_mode": "Focus Mode",
    "exposure_time": "Exposure Time", "exposure_mode": "Exposure Mode",
    "gain": "Gain", "gain_limit": "Gain Limit", "iris": "Iris",
    "wdr": "WDR", "wdr_level": "WDR Level", "hlc_level": "HLC Level", "blc": "BLC",
    "brightness": "Brightness", "contrast": "Contrast", "sharpness": "Sharpness",
    "space_dnr": "Space DNR Level", "time_dnr": "Time DNR Level",
    "dnr_level": "Noise Reduction Level", "day_night": "Day/Night Switch",
    "day_night_sensitivity": "Day/Night Sensitivity", "supplement_light": "Supplement Light",
    "ir_brightness": "IR Light Brightness (High Beam)", "supplement_light_mode": "Light Brightness Control",
    "resolution_width": "Resolution", "fps": "Frame Rate",
    "bitrate": "Bitrate", "quality": "Video Quality",
    "scene_schedule": "Scene Schedule", "scene": "Scene",
    "hlc": "HLC", "overexpose_suppress": "Overexposure Suppression",
    "dnr_mode": "Digital Noise Reduction", "ir_brightness_low": "IR Light Brightness (Low Beam)",
    "dehaze": "Defog", "dehaze_level": "Defog Level", "auto_iris_level": "Auto Iris Level",
    "iris_mode": "Iris Mode", "saturation": "Saturation", "gray_scale": "Gray Scale",
    "day_night_delay": "Day/Night Filtering Time", "perfil": "Perfil completo",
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
.appbar .back{font-size:13.5px;font-weight:700;color:var(--pri);text-decoration:none;padding:8px 12px;border-radius:10px;border:1px solid var(--line-2);background:#fff}
.appbar .back:hover{background:var(--pri-50)}
.appbar .back[hidden]{display:none}
.appbar .who{font-size:13px;font-weight:700;color:var(--ink)}
.wrap{max-width:none;margin:0 auto;padding:20px 24px 80px}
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
.plates{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin-top:14px}
.watch{margin-top:12px;padding:10px 14px;border-radius:12px;background:#f3f7fc;border:1px solid var(--line);font-size:13.5px;color:var(--txt)}
.watch.warn{background:var(--warn-bg);border-color:var(--warn-line);color:#5c3d00}
.plates.line{display:flex;overflow-x:auto;margin-top:8px;padding-bottom:6px;scroll-snap-type:x proximity}
.plates.line .plate{flex:0 0 150px;scroll-snap-align:start}
section:has(>details.tool[open])>.plates,section:has(>details.tool[open])>.sub,section:has(>details.tool[open])>.empty{display:none}
.plate{border:1px solid var(--line);border-radius:12px;padding:8px;background:#fff;min-width:0}
.plate.first{border-color:var(--pri);box-shadow:0 0 0 2px var(--pri-50)}
.plate img,.plate .noimg{display:block;width:100%;height:70px;object-fit:contain;background:#0d1b2a;border-radius:8px}
.plate .noimg{display:flex;align-items:center;justify-content:center;color:#9aa6b8;font-size:12px}
.plate .p-top{display:flex;justify-content:space-between;align-items:center;gap:6px;margin-top:7px;font-size:12.5px;font-weight:700}
.plate .p-ok{color:var(--ok)}.plate .p-bad{color:var(--err)}
.plate .p-text{margin-top:7px;font:700 16px/1.2 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;letter-spacing:.06em;color:var(--ink);text-align:center;background:#f3f6fa;border:1px solid var(--line);border-radius:6px;padding:4px 6px}
.plate .p-text.bad{color:var(--err)}
.plate .p-num{font-size:12px;color:var(--mut);margin-top:3px;font-variant-numeric:tabular-nums}
.plate .up{color:var(--ok)}.plate .down{color:var(--err)}
.plate .p-chg{font-size:11.5px;font-weight:600;color:var(--pri);margin-top:3px}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px;margin-bottom:14px;align-items:start}
.grid2>.card{margin:0}
.card.now{border-color:#c7dbf3;box-shadow:0 0 0 3px var(--pri-50)}
.head{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.head h2{line-height:1.3}
.stat{display:flex;justify-content:space-between;gap:12px;padding:9px 0;border-bottom:1px solid var(--line);font-size:13.5px}
.stat:last-of-type{border-bottom:0}
.stat b{font-size:15px;color:var(--ink)}
details.fold>summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:10px;user-select:none}
details.fold>summary::-webkit-details-marker{display:none}
details.fold>summary::after{content:"";margin-left:auto;width:9px;height:9px;border-right:2px solid var(--mut);border-bottom:2px solid var(--mut);transform:rotate(45deg);transition:transform .15s;flex:none}
details.fold[open]>summary::after{transform:rotate(-135deg)}
details.fold>summary:focus-visible{outline:none;box-shadow:0 0 0 3px var(--ring);border-radius:8px}
details.fold>summary .s-sub{font-size:12.5px;color:var(--mut);font-weight:500}
details.sub{border-top:1px solid var(--line);margin-top:14px;padding-top:12px}
details.sub>summary{font-size:13.5px;font-weight:700;color:var(--ink)}
details.sub>.inner{margin-top:12px}
details.grp{border:1px solid var(--line);border-radius:12px;margin-top:12px;background:#fbfcfe}
details.grp>summary{padding:13px 16px;font-size:14.5px;font-weight:700;color:var(--ink)}
details.grp>.inner{padding:0 16px 6px;background:#fff;border-top:1px solid var(--line);border-radius:0 0 12px 12px}
.ctl{display:grid;grid-template-columns:minmax(170px,1fr) minmax(220px,1.6fr) auto;gap:8px 18px;align-items:center;padding:13px 0;border-bottom:1px solid var(--line)}
.ctl:last-child{border-bottom:0}
.ctl .c-name{font-size:14px;font-weight:650;color:var(--ink)}
.ctl .c-name small{display:block;font-size:12.5px;font-weight:400;color:var(--mut);margin-top:2px;line-height:1.4}
.ctl .c-in{display:flex;align-items:center;gap:10px;min-width:0}
.ctl input[type=range]{flex:1;min-width:90px;accent-color:var(--pri);height:28px}
.ctl input[type=number]{width:78px;min-height:38px;padding:0 8px;border:1px solid var(--line-2);border-radius:10px;font:600 14px var(--mono);text-align:center;background:#fff}
.ctl select{min-height:38px;padding:0 10px;border:1px solid var(--line-2);border-radius:10px;font:500 14px var(--sans);background:#fff;max-width:100%}
.seg{display:inline-flex;flex-wrap:wrap;border:1px solid var(--line-2);border-radius:10px;overflow:hidden;background:#fff}
.seg button{min-height:38px;padding:0 13px;border:0;border-right:1px solid var(--line-2);border-radius:0;background:#fff;color:var(--txt);font:500 13.5px var(--sans);box-shadow:none}
.seg button:last-child{border-right:0}
.seg button:hover{background:#f3f7fc}
.seg button[aria-pressed=true]{background:var(--pri);color:#fff;font-weight:700}
.ctl .c-act{display:flex;align-items:center;gap:8px;justify-content:flex-end;min-width:150px;visibility:hidden}
.ctl.dirty .c-act{visibility:visible}
.ctl.dirty{background:linear-gradient(90deg,var(--pri-50),transparent 60%);margin:0 -16px;padding-left:16px;padding-right:16px}
.ctl .c-act button{min-height:38px;padding:0 14px;font-size:13.5px}
.ctl .c-act .undo{background:#fff;color:var(--mut);border:1px solid var(--line-2);box-shadow:none}
.ctl .c-diff{font:600 12.5px var(--mono);color:var(--pri);white-space:nowrap}
details.tool{margin-top:18px;padding-top:16px;border-top:1px solid var(--line)}
details.tool>summary .btnlike{display:inline-flex;align-items:center;min-height:42px;padding:0 18px;border:1px solid var(--pri);border-radius:var(--radius-sm);color:var(--pri);font-weight:700;font-size:14.5px;background:#fff}
details.tool>summary:hover .btnlike{background:var(--pri-50)}
details.tool[open]>summary .btnlike{background:var(--pri);color:#fff}
details.tool>.inner{margin-top:16px}
.livegrid{display:grid;grid-template-columns:minmax(0,1fr);gap:18px}
.live-main{min-width:0}
.live-side{min-width:0}
.live-side h3{margin:0 0 4px;font-size:16px;color:var(--ink)}
.live-side .ctl{grid-template-columns:1fr;gap:8px}
.live-side .ctl .c-act{justify-content:flex-start;display:none}
.live-side .ctl.dirty .c-act{display:flex}
.hold-pick{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-top:12px;font-size:13.5px;font-weight:700;color:var(--ink)}
.hold-pick select{min-height:40px;flex:1 1 140px;max-width:220px;padding:0 10px;border:1px solid var(--line-2);border-radius:10px;background:#fff;font:inherit;font-weight:600;color:var(--ink)}
.watch.hold{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
.live-plates{min-width:0}
@media(min-width:1000px){
.livegrid{grid-template-columns:minmax(0,1fr) 400px;align-items:start}
.live-main,.live-plates{grid-column:1}
.live-side{grid-column:2;grid-row:1 / span 2}
.live-side{position:sticky;top:12px;max-height:calc(100vh - 24px);overflow-y:auto;padding:14px 16px;border:1px solid var(--line);border-radius:12px;background:#fbfcfe}
}
@media(min-width:1400px){
.livegrid:has(.live-plates){grid-template-columns:190px minmax(0,1fr) 400px}
.live-plates{grid-column:1;grid-row:1;position:sticky;top:12px}
.live-main{grid-column:2;grid-row:1}
.live-side{grid-column:3;grid-row:1}
.plates-empty{border:1px dashed var(--line-2);border-radius:12px;padding:18px 12px;margin:8px 0 0;font-size:13px;text-align:center}
.live-plates .plates.line{flex-direction:column;overflow-x:hidden;overflow-y:auto;max-height:calc(100vh - 60px);padding:0 4px 0 0}
.live-plates .plates.line .plate{flex:none}
}
.snap{background:#0d1b2a;border-radius:12px;overflow:hidden}
.snap-view{position:relative;aspect-ratio:16/9;max-height:70vh;margin:0 auto}
.snap img{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}
.snap img[hidden]{display:none}
.snap-msg{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#9aa6b8;font-size:13.5px;padding:16px;text-align:center}
.snap-msg[hidden]{display:none}
.snap-bar{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:8px 12px;background:#132337}
.snap-bar .t-sub{color:#c3cede;margin:0;font-variant-numeric:tabular-nums}
.snap-bar [data-snap-live]{min-width:132px;font-variant-numeric:tabular-nums;flex:none}
.snap-bar button{min-height:36px;padding:0 14px;font-size:13.5px;background:#fff;color:var(--ink);border:0;box-shadow:none}
.snap-bar button.on{background:var(--err);color:#fff}
.snap.live{box-shadow:0 0 0 3px var(--err)}
.tbl-wrap.scroll{max-height:330px;overflow:auto}
.tbl-wrap.scroll th{position:sticky;top:0;z-index:1}
.grid2{grid-template-columns:repeat(auto-fit,minmax(min(340px,100%),1fr))}
details.sub>summary{min-height:44px}
details.tool details.sub>summary{font-size:15px}
@media(max-width:760px){.ctl{grid-template-columns:1fr}.ctl .c-act{justify-content:flex-start;display:none}.ctl.dirty .c-act{display:flex}}
@media(max-width:640px){
body{font-size:15px}
.appbar-inner{padding:10px 14px}
.wrap{padding:12px 10px 60px}
.card{padding:16px 14px;border-radius:14px;margin-bottom:10px}
h1{font-size:20px}h2{font-size:16.5px}
.row{gap:10px}.row>.spacer{display:none}
.row>button,.row>.chip{flex:1 1 auto;justify-content:center}
.kpis{grid-template-columns:1fr 1fr;gap:8px;margin:14px 0 0}
.kpi{padding:10px 12px}.t-big{font-size:22px}.t-label{font-size:10px}
.grid2{gap:10px;margin-bottom:10px}
.stat{flex-direction:column;gap:2px}
details.fold>summary{min-height:44px;flex-wrap:wrap;row-gap:2px}
details.fold>summary .s-sub{flex:1 1 100%;order:3}
details.fold>summary::after{order:2}
details.tool>summary .btnlike{min-height:46px}
details.grp>summary{padding:12px}
details.grp>.inner{padding:0 12px 4px}
.ctl{padding:14px 0;gap:10px}
.ctl.dirty{margin:0 -12px;padding-left:12px;padding-right:12px}
.ctl .c-in{flex-wrap:wrap}
.ctl input[type=range]{min-width:0;flex:1 1 150px;height:36px}
.ctl input[type=number],.ctl select{min-height:44px;font-size:16px}
.ctl select{width:100%}
.seg{display:flex;width:100%}.seg button{flex:1 1 0;min-height:44px;padding:0 8px}
.ctl .c-act{flex-wrap:wrap}.ctl .c-act button{flex:1 1 0;min-height:44px}
.ctl .c-diff{flex:1 1 100%}
.snap{border-radius:10px;margin:0 -4px}
.snap-bar [data-snap-live]{min-height:44px}
.plates{grid-template-columns:1fr 1fr;gap:8px}
.plates.line .plate{flex:0 0 136px}
.tbl{font-size:13px}.tbl th,.tbl td{padding:8px 9px}
.fields{grid-template-columns:1fr}
.fields input{font-size:16px}
dialog{max-width:calc(100vw - 24px)}
}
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
    const r = await fetch('api/camara/renombrar?camara=' + encodeURIComponent(cam), {method:'POST',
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
    const r = await fetch('api/camara/agregar', {method:'POST',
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
async function connectCamera(ev, cam){
  ev.preventDefault();
  const f = ev.target, msg = f.querySelector('.msg'), btn = f.querySelector('button');
  const body = {host: f.host.value.trim(), user: f.user.value.trim(), password: f.password.value};
  btn.disabled = true; msg.className = 'msg'; msg.textContent = 'Probando la conexión con la cámara...';
  try {
    const r = await fetch('api/camara/conectar?camara=' + encodeURIComponent(cam), {method:'POST',
      headers:{'X-Requested-With':'anpr-tuner','Content-Type':'application/json'}, body: JSON.stringify(body)});
    const t = await r.text();
    if (r.ok) { msg.className = 'msg ok'; msg.textContent = t; setTimeout(() => location.reload(), 1500); return false; }
    msg.className = 'msg bad'; msg.textContent = t;
  } catch (e) { msg.className = 'msg bad'; msg.textContent = 'Sin conexión con el panel'; }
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
  const danger = /restaur|apagar|volver|borrar|eliminar/i.test(url + ' ' + (ask || ''));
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
    location.reload();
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
      const st = await (await fetch('api/estado?camara=' + encodeURIComponent(cam))).json();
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
function holdSel(){ return document.querySelector('[data-hold]'); }
function setParam(cam, key, label, shown, v){
  const hs = holdSel(), hold = hs ? hs.value : '0', holdTxt = hs ? hs.options[hs.selectedIndex].text : '';
  act('api/camara/ajustar?camara=' + encodeURIComponent(cam) + '&key=' + encodeURIComponent(key) +
      '&value=' + encodeURIComponent(v) + '&mantener=' + hold,
      '¿Cambiar ' + label + ' a ' + shown + '? Se aplica ahora en la cámara y queda en la bitácora. ' +
      (hold === '0' ? 'El modo continuo puede volver a moverlo.' : 'El modo continuo no lo toca durante ' + holdTxt + '.'),
      'Aplicar');
}
// ----- ajuste manual: cada control marca su fila como "con cambios" y muestra antes -> despues
function ctlShown(c, v){
  const o = c.querySelector('[data-v="' + CSS.escape(v) + '"],option[value="' + CSS.escape(v) + '"]');
  return o ? o.textContent.trim() : v;
}
function ctlSync(c, v){
  const val = c.querySelector('[data-val]');
  val.value = v;
  c.querySelectorAll('input[type=range]').forEach(r => { r.value = v; });
  c.querySelectorAll('.seg button').forEach(b => b.setAttribute('aria-pressed', b.dataset.v === v));
  const dirty = String(v) !== c.dataset.cur && String(v) !== '';
  c.classList.toggle('dirty', dirty);
  c.querySelector('.c-diff').textContent = dirty ? ctlShown(c, c.dataset.cur) + ' → ' + ctlShown(c, String(v)) : '';
}
document.addEventListener('change', e => {  // el tiempo elegido se recuerda entre refrescos
  if (e.target.matches('[data-hold]')) sessionStorage.setItem('hold', e.target.value);
});
function holdApply(){
  const v = sessionStorage.getItem('hold');
  if (v !== null) document.querySelectorAll('[data-hold]').forEach(x => { x.value = v; });
}
document.addEventListener('input', e => {
  const c = e.target.closest('.ctl');
  if (c && e.target.matches('input[type=range],input[type=number],select')) ctlSync(c, e.target.value);
});
document.addEventListener('click', e => {
  const c = e.target.closest('.ctl');
  if (!c) return;
  const b = e.target.closest('button');
  if (!b) return;
  if (b.dataset.v !== undefined) return ctlSync(c, b.dataset.v);
  if (b.classList.contains('undo')) return ctlSync(c, c.dataset.cur);
  if (b.classList.contains('apply')) {
    const v = c.querySelector('[data-val]').value;
    setParam(c.dataset.cam, c.dataset.key, c.dataset.label, ctlShown(c, v), v);
  }
});
// ----- imagen actual de la camara: solo se pide con el ajuste manual abierto
const snapLast = {}, snapLive = {};
const LIVE_MS = 250, LIVE_MAX = 120000;  // hasta 4 cuadros por segundo, se apaga solo a los 2 minutos
function snapPaint(url){
  const last = snapLast[url], until = snapLive[url] || 0, left = Math.max(0, until - Date.now());
  document.querySelectorAll('.snap[data-snap="' + url + '"]').forEach(b => {
    if (last) {
      const i = b.querySelector('img');
      if (i.src !== last.src) i.src = last.src;
      i.hidden = false; b.querySelector('.snap-msg').hidden = true;
      b.querySelector('[data-snap-at]').textContent = last.at;
    }
    const lv = b.querySelector('[data-snap-live]');
    lv.textContent = left ? 'Pausar (' + Math.floor(left / 60000) + ':' +
      String(Math.floor(left % 60000 / 1000)).padStart(2, '0') + ')' : 'Ver en vivo';
    lv.classList.toggle('on', !!left);
    b.classList.toggle('live', !!left);
  });
}
async function snapFetch(url, live){
  try {
    const r = await fetch(url + (live ? '&vivo=1' : '') + '&t=' + Date.now());
    if (!r.ok) throw 0;
    const src = URL.createObjectURL(await r.blob()), old = snapLast[url];
    snapLast[url] = {src, at: (live ? 'En vivo · ' : 'Imagen de las ') + new Date().toLocaleTimeString()};
    snapPaint(url);
    if (old) setTimeout(() => URL.revokeObjectURL(old.src), 1000);
    return true;
  } catch (e) {
    document.querySelectorAll('.snap[data-snap="' + url + '"]').forEach(b => {
      if (!snapLast[url]) b.querySelector('.snap-msg').textContent = 'No se pudo obtener la imagen de la cámara.';
      else b.querySelector('[data-snap-at]').textContent = snapLast[url].at + ' (sin respuesta de la cámara)';
    });
    return false;
  }
}
function snapOpen(url){
  return !!document.querySelector('details[open] .snap[data-snap="' + url + '"]');
}
async function snapLoad(){
  const urls = new Set([...document.querySelectorAll('details[open] .snap')].map(b => b.dataset.snap));
  for (const url of urls) { snapPaint(url); if (!snapLive[url]) await snapFetch(url, false); }
}
async function snapLiveRun(url){
  if (snapLive[url]) { snapLive[url] = 0; snapPaint(url); return; }  // segundo clic: detener
  snapLive[url] = Date.now() + LIVE_MAX;
  let fails = 0, n = 0;
  while (snapLive[url] > Date.now() && snapOpen(url) && !document.hidden && fails < 5) {
    const t0 = Date.now();
    fails = (await snapFetch(url, true)) ? 0 : fails + 1;
    if (++n % 10 === 0) refresh();  // las ultimas placas tambien se renuevan (cada ~5 s)
    await new Promise(z => setTimeout(z, Math.max(0, LIVE_MS - (Date.now() - t0))));
  }
  snapLive[url] = 0;
  snapPaint(url);
}
document.addEventListener('click', e => {
  const box = e.target.closest('.snap');
  if (!box) return;
  if (e.target.closest('[data-snap-live]')) snapLiveRun(box.dataset.snap);
});
document.addEventListener('toggle', e => { if (e.target.open && e.target.querySelector('.snap')) snapLoad(); }, true);
// abrir "Ver en vivo" a mano arranca el vivo (no al recargar la pagina con la ventana ya abierta)
document.addEventListener('click', e => {
  const sm = e.target.closest('details.tool > summary');
  if (!sm || sm.parentElement.open) return;
  const box = sm.parentElement.querySelector('.snap');
  if (box) setTimeout(() => { if (!snapLive[box.dataset.snap]) snapLiveRun(box.dataset.snap); }, 50);
});
// ----- secciones plegables: recuerdan si estaban abiertas
function foldsApply(){
  document.querySelectorAll('details[id]').forEach(d => {
    const v = sessionStorage.getItem('fold:' + d.id);
    if (v !== null) d.open = v === '1';
  });
}
document.addEventListener('toggle', e => {
  if (e.target.id) sessionStorage.setItem('fold:' + e.target.id, e.target.open ? '1' : '0');
}, true);
// servido bajo /admin/afinador/ de aditum-gate: enlace para volver a su admin
if (location.pathname.startsWith('/admin/afinador')) document.getElementById('back').hidden = false;
foldsApply();
holdApply();
snapLoad();
// ----- refresco sin recargar: no interrumpe un modal, un formulario ni un ajuste a medio hacer
async function refresh(){
  const a = document.activeElement;
  if (document.getElementById('dlg').open || (a && /INPUT|SELECT/.test(a.tagName)) ||
      document.querySelector('.ctl.dirty,form.rename:not([hidden])')) return;
  try {
    const r = await fetch(location.href, {headers: {'X-Refresh': '1'}});
    if (!r.ok) return;
    const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
    const neu = doc.querySelector('main.wrap');
    if (!neu) return;
    const y = scrollY, side = document.querySelector('.live-side'), sy = side ? side.scrollTop : 0;
    document.querySelector('main.wrap').innerHTML = neu.innerHTML;
    foldsApply();
    holdApply();
    // la imagen que ya estaba vuelve al instante: sin saltos al refrescar
    document.querySelectorAll('.snap').forEach(b => snapPaint(b.dataset.snap));
    const side2 = document.querySelector('.live-side');
    if (side2) side2.scrollTop = sy;
    scrollTo(0, y);
  } catch (e) {}
}
// con un ajuste a medio hacer la pagina no se refresca, pero la imagen si
setInterval(snapLoad, 15000);
setInterval(refresh, 15000);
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


def jsq(v):
    """Texto dentro de una cadena JS entre comillas simples en un atributo HTML."""
    return esc(str(v).replace("\\", "\\\\").replace("'", "\\'"))


def _quality(x):
    if not x or not x["n"]:
        return "<span class=t-sub>sin lecturas</span>"
    return (f"<b>{pct(x['rate'])}</b> <span class=t-sub>({x['ok']} de {x['n']})"
            f" · quemadas {pct(x['quemada'])} · oscuras {pct(x['oscura'])}</span>")


def _profile_rows(prof, base, params_meta):
    rows = []
    for k in sorted(prof or {}, key=lambda k: ROLE_LABEL.get(params_meta.get(k, {}).get("role"), "~" + k)):
        role = params_meta.get(k, {}).get("role")
        if not role or role == "scene_schedule":
            continue
        v, b = prof[k], (base or {}).get(k)
        cls = "chg" if base is not None and v != b else "same"
        was = f" <span class=t-sub>(base: {esc(b)})</span>" if cls == "chg" else ""
        rows.append(f"<tr><td>{esc(ROLE_LABEL.get(role, role))}</td>"
                    f"<td class='mono {cls}'>{esc(v)}{was}</td></tr>")
    return "".join(rows)


def steps_html(store, cam, params_meta, limit=40):
    """Bitacora plegable: abierta muestra los ultimos pasos; el titulo resume
    el mas reciente para no tener que abrirla."""
    rows = store.q("select * from steps where camera=? order by id desc limit ?", cam.id, limit)
    total = store.one("select count(*) c from steps where camera=?", cam.id)["c"]
    res_chip = {"kept": "<span class='chip ok'>Conservado</span>", "reverted": "<span class=chip>Revertido</span>",
                "running": "<span class='chip warn'>En evaluación</span>"}
    if rows:
        r = rows[0]
        last = (f"{total} en total · último {fmt_ts(r['ts'])}: {esc(ROLE_LABEL.get(r['role'], r['role']))} "
                f"{esc(r['old_value'])} → {esc(r['new_value'])}")
    else:
        last = "todavía no hubo cambios"
    h = [f"<details class='card fold' id='bt-{esc(cam.id)}'{' open' if rows else ''}><summary>"
         f"<h2>Bitácora de cambios</h2><span class=s-sub>{last}</span></summary>"
         "<p class=sub style='margin-top:12px'>Cada cambio que hizo el servicio o que se hizo a mano, por qué "
         "y si se conservó o se deshizo.</p>"]
    if not rows:
        h.append("<p class=empty>Todavía no hubo cambios.</p></details>")
        return "".join(h)
    h.append("<div class='tbl-wrap scroll' style='margin-top:12px'><table class=tbl><tr><th>Cuándo</th>"
             "<th>Contexto</th><th>Motivo</th><th>Cambio</th><th>Lectura antes → después</th>"
             "<th>Resultado</th></tr>")
    for r in rows:
        b = json.loads(r["before"] or "{}")
        a = json.loads(r["after"] or "{}")
        res = res_chip.get(r["status"], esc(r["status"]))
        who = " <span class=t-sub>(prueba del agente)</span>" if r["actor"] == "agente" else ""
        rate = lambda x: f"{x.get('ok')}/{x.get('n')}" if x.get("n") else "—"
        h.append(f"<tr><td class=mono>{fmt_ts(r['ts'])}</td><td>{esc(CTX_LABEL.get(r['ctx'], r['ctx']))}</td>"
                 f"<td>{esc(PROBLEM_LABEL.get(r['problem'], r['problem']))}{who}</td>"
                 f"<td>{esc(ROLE_LABEL.get(r['role'], r['role']))}: <span class=mono>{esc(r['old_value'])} → "
                 f"{esc(r['new_value'])}</span></td><td class=mono>{rate(b)} → {rate(a)}</td>"
                 f"<td>{res}<br><small class=t-sub>{esc(r['note'] or '')}</small></td></tr>")
    h.append("</table></div>")
    if total > len(rows):
        h.append(f"<p class=t-sub style='margin-top:8px'>Se muestran los últimos {len(rows)} de {total}.</p>")
    h.append("</details>")
    return "".join(h)


def watch_html(store, cam, rules, on, step, auto=None, ctx=None):
    """Una linea: que esta viendo el control en las ultimas placas y que hara."""
    if not on:
        return ""
    if auto and auto.get("hold_until", 0) > time.time() and auto.get("hold_ctx") == ctx and not step:
        return (f"<div class='watch warn'><b>Ajuste manual fijado</b> hasta las "
                f"{time.strftime('%H:%M', time.localtime(auto['hold_until']))}: el modo continuo no cambia "
                f"nada hasta entonces y después sigue corrigiendo solo.</div>")
    md = rules["medicion"]
    need = -(-md["fraccion"] * md["ventana"] // 1)  # techo
    rule = f"Actúa cuando {need:.0f} de las últimas {md['ventana']} placas visibles tienen el mismo problema."
    if step:
        return (f"<div class='watch warn'><b>Probando un cambio:</b> {esc(ROLE_LABEL.get(step['role'], step['role']))} "
                f"{esc(step['old'])} → {esc(step['new'])}. Lo juzga con los próximos "
                f"{rules['juicio']['lecturas']} vehículos y lo conserva o lo deshace.</div>")
    w = store.get_state(cam.id, "watch")
    if not w:
        return f"<div class=watch><b>Control:</b> esperando lecturas con el ajuste actual. {rule}</div>"
    seen = (f"De las últimas {w['seen']} placas visibles con el ajuste actual: {w['oscura']} oscuras, "
            f"{w['quemada']} quemadas.")
    if w.get("problem"):
        return (f"<div class='watch warn'><b>Control:</b> {seen} Detectó "
                f"<b>{esc(PROBLEM_LABEL.get(w['problem'], w['problem']).lower())}</b>, pero todavía no "
                f"cambia nada: {esc(w.get('note'))}.</div>")
    if w["seen"] < md["minimo"]:
        return (f"<div class=watch><b>Control:</b> {seen} Necesita al menos {md['minimo']} para decidir. "
                f"{rule}</div>")
    return f"<div class=watch><b>Control:</b> {seen} No alcanza para cambiar nada. {rule}</div>"


def config_change(store, params_meta, h0, h1):
    """Texto corto con lo que cambio entre dos configuraciones (por rol)."""
    a, b = store.config(h0) or {}, store.config(h1) or {}
    out = []
    for k in sorted(set(a) | set(b)):
        role = (params_meta.get(k) or {}).get("role")
        if not role or a.get(k) == b.get(k):
            continue
        va, vb = (_val_label(v, role) if v is not None else "—" for v in (a.get(k), b.get(k)))
        out.append(f"{ROLE_LABEL.get(role, role)} {va} → {vb}")
    return ", ".join(out[:3]) + (f" y {len(out) - 3} más" if len(out) > 3 else "")


def recent_html(cam, status, tool="", watch="", changes=None):
    """Ultimas pasadas (miniatura en memoria + numeros), la mas nueva primero.
    Cada una se compara con la anterior para ver si la imagen mejora."""
    rec = status.get("recent") or []
    h = ["<section class=card><h2>Últimas placas</h2><p class=sub>Las últimas pasadas, la más nueva primero. "
         "Solo se guardan estas, en memoria: cada vehículo nuevo saca al más viejo y al reiniciar se "
         "vacía. Las flechas comparan con la pasada anterior.</p>", watch]
    if not rec:
        empty = ("<div class=live-plates><div class=t-label>Últimas placas</div>"
                 "<p class='empty plates-empty'>Vacío por ahora: aparecen aquí cuando pase el próximo vehículo.</p></div>")
        h.append("<p class=empty>Todavía no pasó ningún vehículo desde que arrancó el servicio.</p>"
                 + tool.replace("<!--placas-->", empty) + "</section>")
        return "".join(h)
    items = []
    for i, r in enumerate(rec):
        prev = rec[i + 1] if i + 1 < len(rec) else None
        if r.get("img"):
            alt = "Recorte de la placa" if r.get("plate_crop") else "Zona del vehículo (sin placa detectada)"
            img = f"<img loading=lazy alt='{alt}' src='api/placa?camara={esc(cam.id)}&n={int(r['id'])}'>"
        else:
            img = "<div class=noimg>sin imagen</div>"
        state = ("<span class=p-ok>Leída</span>" if r.get("good")
                 else "<span class=p-bad>No leída</span>")
        nums = []
        for k, label in (("mean", "brillo"), ("contrast", "contraste")):
            v = r.get(k)
            if v is None:
                continue
            arrow = ""
            if prev and prev.get(k) is not None and abs(v - prev[k]) >= 3:
                # mas contraste es mejor; el brillo solo se indica (sube o baja)
                cls = ("up" if v > prev[k] else "down") if k == "contrast" else ""
                arrow = f" <span class='{cls}'>{'▲' if v > prev[k] else '▼'}</span>"
            nums.append(f"{label} {v:.0f}{arrow}")
        prob = PROBLEM_LABEL.get(r.get("problem"))
        if prob:
            nums.append(f"<span class=p-bad>{esc(prob.lower())}</span>")
        if not r.get("plate_crop"):
            nums.append("sin placa detectada")
        chg = ""
        if prev and prev.get("h") != r.get("h"):
            what = changes(prev.get("h"), r.get("h")) if changes else ""
            chg = f"<div class=p-chg>Primera con un ajuste nuevo{': ' + esc(what) if what else ''}</div>"
        text = (f"<div class='p-text{'' if r.get('good') else ' bad'}'>{esc(r['plate'])}</div>"
                if r.get("plate") else "")
        items.append(f"<div class='plate{' first' if i == 0 else ''}'>{img}{text}<div class=p-top>{state}"
                 f"<span class=t-sub style='margin:0'>{fmt_ts(r['ts'], False)}</span></div>"
                 f"<div class=p-num>{' · '.join(nums) or '—'}</div>{chg}</div>")
    # Con el ajuste manual abierto la tira va en una sola linea debajo de la
    # imagen de la camara (y la grilla de arriba se oculta por CSS).
    strip = ("<div class=live-plates><div class=t-label>Últimas placas</div>"
             "<div class='plates line'>" + "".join(items) + "</div></div>")
    h.append("<div class=plates>" + "".join(items) + "</div>"
             + tool.replace("<!--placas-->", strip) + "</section>")
    return "".join(h)


def _val_label(v, role=None):
    v = str(v)
    if role == "exposure_time" and "/" in v:
        return v + " s"
    return VAL_LABEL.get(v, v)


def _fnum(v):
    """Numero de la camara sin decimales sobrantes: 50.0 -> 50."""
    try:
        f = float(v)
        return str(int(f)) if f == int(f) else str(f)
    except (TypeError, ValueError):
        return str(v)


def _control(cam, k, p, cur):
    """Fila de ajuste manual: nombre + ayuda, control segun el tipo, y Aplicar
    (solo visible cuando el valor difiere del actual)."""
    from fractions import Fraction
    role = p["role"]
    label = ROLE_LABEL.get(role, role)
    lim = cam.limits.get(role)

    def within(o):
        if not lim:
            return True
        try:
            return lim.minimum <= float(Fraction(str(o))) <= lim.maximum
        except (ValueError, ZeroDivisionError):
            return True
    if p.get("type") == "enum":
        opts = [str(o) for o in p.get("options") or [] if within(o) or str(o) == str(cur)]
        if len(opts) <= 4:
            ctl = ("<div class=seg role=group>" + "".join(
                f"<button type=button data-v='{esc(o)}' aria-pressed={'true' if o == str(cur) else 'false'}>"
                f"{esc(_val_label(o, role))}</button>" for o in opts)
                + f"</div><input type=hidden data-val value='{esc(cur)}'>")
        else:
            ctl = (f"<select data-val aria-label='{esc(label)}'>" + "".join(
                f"<option value='{esc(o)}'{' selected' if o == str(cur) else ''}>{esc(_val_label(o, role))}</option>"
                for o in opts) + "</select>")
    else:
        lo, hi = p.get("min"), p.get("max")
        if lim:
            lo, hi = max(lo, lim.minimum), min(hi, lim.maximum)
        lo, hi, c = _fnum(lo), _fnum(hi), _fnum(cur)
        ctl = (f"<input type=range min='{lo}' max='{hi}' step=1 value='{c}' aria-label='{esc(label)}'>"
               f"<input type=number data-val min='{lo}' max='{hi}' step=1 value='{c}' "
               f"aria-label='{esc(label)} (valor)'>")
        cur = c
    hlp = f"<small>{esc(ROLE_HELP[role])}</small>" if role in ROLE_HELP else ""
    return (f"<div class=ctl data-cam='{esc(cam.id)}' data-key='{esc(k)}' data-cur='{esc(cur)}' "
            f"data-label='{esc(label)}'><div class=c-name>{esc(label)}{hlp}</div><div class=c-in>{ctl}</div>"
            f"<div class=c-act><span class=c-diff></span><button type=button class=undo>Deshacer</button>"
            f"<button type=button class=apply data-act>Aplicar</button></div></div>")


HOLD_OPTIONS = ((0, "sin fijarlo"), (20, "20 minutos"), (30, "30 minutos"), (60, "1 hora"),
                (120, "2 horas"), (180, "3 horas"))


def manual_html(cam, params_meta, profile, on, ctx=None, hold=None):
    """Ajuste manual: controles agrupados para fijar un parametro verificado."""
    cid = esc(cam.id)
    where = f" Estás ajustando el perfil de <b>{esc(CTX_LABEL.get(ctx, ctx)).lower()}</b>." if ctx else ""
    now = time.time()
    held = hold and hold.get("hold_until", 0) > now and hold.get("hold_ctx") == ctx
    opts = "".join(f"<option value={m}{' selected' if m == 30 else ''}>{t}</option>" for m, t in HOLD_OPTIONS)
    h = [f"<details class='fold tool' id='vv-{cid}'><summary><span class=btnlike>Ver en vivo y ajustar</span>"
         f"<span class=s-sub>imagen de la cámara, ajuste manual y últimas placas</span></summary>"
         f"<div class='inner livegrid'><div class=live-main><div class=snap data-snap='api/captura?camara={cid}'>"
         f"<div class=snap-view><img alt='Imagen actual de la cámara' hidden>"
         f"<div class=snap-msg>Cargando la imagen de la cámara…</div></div>"
         f"<div class=snap-bar><span class=t-sub data-snap-at></span>"
         f"<button type=button data-snap-live>Ver en vivo</button></div></div>"
         f"<p class=t-sub style='margin:8px 0 0'>Tres o cuatro imágenes por segundo durante 2 minutos; después queda "
         f"en pausa hasta tocar <b>Ver en vivo</b> otra vez; en pausa se renueva cada 15 segundos. No se guarda nada.</p>"
         f"</div><!--placas-->"
         f"<div class=live-side id='mn-{cid}'><h3>Ajuste manual</h3>"
         f"<p class=t-sub>Mueve un control y toca <b>Aplicar</b>: va a la cámara y queda en la bitácora.{where}</p>"]
    if not on or not profile:
        h.append("<p class=empty>Los controles se habilitan con el modo continuo encendido: así la cámara "
                 "queda respaldada antes de tocarla.</p></div></div></details>")
        return "".join(h)
    if held:
        h.append(f"<div class='watch warn hold'><span><b>Ajuste fijado hasta las "
                 f"{time.strftime('%H:%M', time.localtime(hold['hold_until']))}.</b> El modo continuo no cambia "
                 f"nada hasta entonces.</span><button type=button class=ghost data-act onclick=\"act('api/camara/"
                 f"liberar?camara={cid}','¿Liberar el ajuste? El modo continuo vuelve a decidir desde ahora.',"
                 f"'Liberar')\">Liberar ahora</button></div>")
    h.append(f"<label class=hold-pick>Al aplicar, mantener mi ajuste"
             f"<select data-hold aria-label='Tiempo que el modo continuo no toca el ajuste'>{opts}</select></label>"
             f"<p class=t-sub style='margin:4px 0 0'>Durante ese tiempo el modo continuo no cambia nada; después "
             f"sigue corrigiendo solo.</p>")
    by_role = {}
    for k in profile:
        p = params_meta.get(k) or {}
        if p.get("role") and p["role"] != "scene_schedule" and p.get("write_verified"):
            by_role[p["role"]] = (k, p)
    groups = [(t, [r for r in roles if r in by_role], op) for t, roles, op in MANUAL_GROUPS]
    used = {r for _, roles, _ in groups for r in roles}
    rest = sorted((r for r in by_role if r not in used), key=lambda r: ROLE_LABEL.get(r, r))
    groups.append(("Otros", rest, False))
    for n, (title, roles, is_open) in enumerate(groups):
        if not roles:
            continue
        rows = "".join(_control(cam, by_role[r][0], by_role[r][1], profile[by_role[r][0]]) for r in roles)
        h.append(f"<details class='fold grp' id='g-{esc(cam.id)}-{n}'{' open' if is_open else ''}>"
                 f"<summary>{esc(title)} <span class=s-sub>{len(roles)} "
                 f"{'ajuste' if len(roles) == 1 else 'ajustes'}</span></summary>"
                 f"<div class=inner>{rows}</div></details>")
    h.append("</div></div></details>")
    return "".join(h)


def camera_html(store, cam, params_meta, status, rules):
    ov = overview(store, cam.id, rules)
    auto, on = ov["auto"], bool(ov["auto"].get("on"))
    pending = store.get_state(cam.id, "auto_request")
    res = store.get_state(cam.id, "auto_result")
    verified = sum(1 for p in params_meta.values() if p.get("write_verified"))
    cid = esc(cam.id)
    name = esc(cam.location or cam.id)
    h = []
    chips = [("<span class='chip ok'>Cámara en línea</span>" if status.get("connected")
              else "<span class='chip bad'>Cámara sin conexión</span>"),
             f"<span class=chip>Último vehículo: {fmt_ts(store.get_state(cam.id, 'last_event_ts'))}</span>"]
    if ov["suspended"]:
        chips.append(f"<span class='chip bad' title='{esc(ov['suspended'].get('reason'))}'>Servicio suspendido</span>")
    tools = f"<button type=button class=link onclick=\"toggleRename('{cid}')\">Cambiar nombre</button>"
    if status.get("n_cams", 1) > 1:
        tools += (f" <button type=button class='link del' data-act onclick=\"act('api/camara/eliminar?"
                  f"camara={cid}','¿Eliminar la cámara «{jsq(cam.location or cam.id)}»? Antes se deja como estaba "
                  f"al encender el modo continuo. Sus respaldos quedan archivados en la Pi.',"
                  f"'Sí, eliminar')\">Eliminar cámara</button>")
    h.append(f"<div class=card><div class=row><div><h1>Afinado de imagen ANPR</h1>"
             f"<p class=sub><span id='nm-{cid}'>{name}</span> <span class=tools>{tools}</span></p>"
             f"<form class=rename id='rn-{cid}' hidden onsubmit=\"return renameCamera(event,'{cid}')\">"
             f"<input name=name maxlength=80 required value='{name}' aria-label='Nombre de la cámara'>"
             f"<button type=submit>Guardar</button><button type=button class=ghost "
             f"onclick=\"toggleRename('{cid}')\">Cancelar</button><span class=msg role=status></span></form>"
             f"</div><span class=spacer></span>{''.join(chips)}</div>")
    # interruptor
    if pending:
        btn = "<span class='chip warn'>Pedido en curso…</span>"
    elif on:
        btn = (f"<button class=danger data-act onclick=\"act('api/auto/apagar?camara={cid}',"
               f"'¿Apagar el modo continuo? La cámara vuelve a como estaba antes de encenderlo.',"
               f"'Sí, apagar')\">Apagar modo continuo</button>")
    elif cam.operating_mode != "auto":
        btn = "<button disabled title='La cámara está en modo observación en cameras.yaml'>Encender modo continuo</button>"
    elif verified == 0:
        btn = "<button disabled title='Primero hay que verificar los parámetros'>Encender modo continuo</button>"
    else:
        btn = (f"<button data-act onclick=\"act('api/auto/encender?camara={cid}',"
               f"'¿Encender el modo continuo? Primero se respalda la cámara completa (pasa unos segundos por "
               f"cada escena). Después el servicio pone la escena base y corrige la imagen solo.',"
               f"'Encender')\">Encender modo continuo</button>")
    ctx = ov["ctx"]
    if on:
        state = f"Encendido desde {fmt_ts(auto.get('since'))} · contexto actual: {esc(CTX_LABEL.get(ctx, ctx or 'midiendo…'))}"
        if auto.get("freeze_until", 0) > time.time():
            state += (f"<br><span class='chip warn'>Congelado hasta {fmt_ts(auto['freeze_until'], False)}: "
                      f"{esc(auto.get('freeze_reason'))}</span>")
        st = ov["step"]
        if st:
            state += (f"<br><span class='chip warn'>Evaluando un cambio: {esc(ROLE_LABEL.get(st['role'], st['role']))} "
                      f"{esc(st['old'])} → {esc(st['new'])}</span>")
    else:
        state = ("Apagado: el servicio solo mide. Al encenderlo, de día usa la escena "
                 f"<b>{esc(rules['base']['dia'])}</b> y de noche <b>{esc(rules['base']['noche'])}</b>, y desde ahí "
                 "corrige exposición, luz IR y escena según cómo se ve cada placa.")
    d = ov["steps_day"]
    h.append(f"<div style='margin-top:18px' class=row><div style='flex:1 1 360px'>"
             f"<div class=t-label>Modo continuo</div><div class=t-sub style='font-size:13.5px'>{state}</div>"
             f"</div>{btn}</div>")
    kc = ov["contexts"].get(ctx if ctx in ov["contexts"] else "dia")
    kname = CTX_LABEL.get(ctx if ctx in ov["contexts"] else "dia", "").lower()

    def kpi(label, x, extra=""):
        if x and x["n"]:
            big, sub = pct(x["rate"]), f"{x['ok']} de {x['n']} vehículos"
        else:
            big, sub = "—", "sin lecturas todavía"
        return (f"<div class=kpi><div class=t-label>{label}</div><div class=t-big>{big}</div>"
                f"<div class=t-sub>{sub}{extra}</div></div>")
    h.append("<div class=kpis style='margin-bottom:0'>"
             + kpi(f"Leídas ahora ({kname}, últimas 20)", kc["last"])
             + kpi("Leídas en 24 h", kc["day"])
             + kpi("Con la escena base", kc["base"])
             + f"<div class=kpi><div class=t-label>Cambios en 24 h</div><div class=t-big>{d['n']}</div>"
               f"<div class=t-sub>{d['kept']} conservados · {d['reverted']} revertidos</div></div></div>")
    if res and time.time() - res["at"] < 86400:
        h.append(f"<p class='msg {'ok' if res['ok'] else 'bad'}'>{fmt_ts(res['at'])}: {esc(res['text'])}</p>")
    if verified == 0:
        vres = store.get_state(cam.id, "verify_result")
        if store.get_state(cam.id, "verify_request"):
            h.append("<div class=note>Verificando parámetros en la cámara…</div>")
        elif params_meta:
            fail = (f"<br><b>Último intento:</b> {esc(vres['text'])}" if vres and not vres.get("ok") else "")
            h.append(f"<div class=note>La cámara todavía no tiene parámetros verificados: el servicio solo "
                     f"mide. La verificación cambia cada parámetro a un valor vecino, lo relee y lo devuelve "
                     f"a como estaba (unos minutos).{fail}"
                     f"<div style='margin-top:10px'><button type=button data-act onclick=\"act("
                     f"'api/camara/verificar?camara={cid}','¿Verificar los parámetros de "
                     f"{jsq(cam.location or cam.id)}? La imagen cambia unos segundos por parámetro y queda "
                     f"como estaba.','Verificar')\">Verificar parámetros</button></div></div>")
        else:
            h.append("<div class=note>Leyendo la configuración de la cámara (solo lectura). Si no avanza, "
                     "revisar que esté en línea con la IP y los datos de acceso de abajo.</div>")
    h.append("</div>")
    h.append(recent_html(cam, status, manual_html(
        cam, params_meta, (ov["contexts"].get(ctx) or {}).get("profile") if ctx else None, on, ctx, auto),
        watch_html(store, cam, rules, on, ov["step"], auto, ctx),
        lambda h0, h1: config_change(store, params_meta, h0, h1)))
    h.append(steps_html(store, cam, params_meta))
    # calidad y perfil por contexto, lado a lado
    h.append("<div class=grid2>")
    for c in ("dia", "noche"):
        x = ov["contexts"][c]
        _, base = store.stable(cam.id, "base:" + c)
        now = on and ctx == c
        cur = "<span class='chip ok'>Ahora</span>" if now else ""
        h.append(f"<section class='card{' now' if now else ''}'><div class=head><h2>{esc(CTX_LABEL[c])}</h2>{cur}</div>"
                 f"<div style='margin-top:12px'>"
                 f"<div class=stat><span>Últimas 20 placas</span><span>{_quality(x['last'])}</span></div>"
                 f"<div class=stat><span>Últimas 24 h</span><span>{_quality(x['day'])}</span></div>"
                 f"<div class=stat><span>Con la escena base (14 días)</span><span>{_quality(x['base'])}</span></div>"
                 f"</div>")
        if x["profile"]:
            rows = _profile_rows(x["profile"], base, params_meta)
            changed = rows.count("class='mono chg'")
            note = (f"{changed} distinto{'s' if changed != 1 else ''} de la base" if changed
                    else "igual que la base")
            h.append(f"<details class='fold sub' id='p-{cid}-{c}'><summary>Ajustes de este contexto "
                     f"<span class=s-sub>{note}</span></summary><div class=inner><div class=tbl-wrap>"
                     f"<table class=tbl><tr><th>Parámetro</th><th>Valor</th></tr>{rows}</table></div></div></details>")
        else:
            h.append("<p class=empty>Todavía no se usó este contexto con el modo continuo.</p>")
        h.append("</section>")
    h.append("</div>")
    # conexion
    pw_hint = "dejar vacío para usar la guardada" if status.get("has_pass") else ""
    conn_open = " open" if not (status.get("connected") and status.get("has_pass")) else ""
    h.append(f"<details class='card fold' id='cx-{cid}'{conn_open}><summary><h2>Conexión con la cámara</h2>"
             f"<span class=s-sub>{esc(status.get('host') or 'sin configurar')}</span></summary>"
             f"<form class=start onsubmit=\"return connectCamera(event,'{cid}')\" autocomplete=off>"
             f"<p class=t-sub style='font-size:13.5px;margin:2px 0 14px'>Se prueba con una sola consulta antes "
             f"de guardar. Ojo: la cámara bloquea el usuario tras varios intentos fallidos.</p><div class=fields>"
             f"<div><label for='ip-{cid}'>IP de la cámara</label><input id='ip-{cid}' name=host required "
             f"value='{esc(status.get('host') or '')}' placeholder='192.168.1.64' inputmode=decimal></div>"
             f"<div><label for='us-{cid}'>Usuario</label><input id='us-{cid}' name=user required "
             f"value='{esc(status.get('user') or '')}'></div>"
             f"<div><label for='pw-{cid}'>Contraseña</label><input id='pw-{cid}' name=password type=password "
             f"placeholder='{pw_hint}' {'' if status.get('has_pass') else 'required'}></div>"
             f"<button type=submit data-act>Guardar y probar</button></div>"
             f"<p class=msg role=status></p></form></details>")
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
    sess = bool((store.get_state(cam.id, "auto") or {}).get("on"))
    pending = store.get_state(cam.id, "backup_request")
    res = store.get_state(cam.id, "backup_result")
    items = backups.list_backups(os.path.join(store.data_dir, cam.id))
    h = [f"<details class='card fold' id='bk-{cid}'><summary><h2>Respaldos de la cámara</h2>"
         f"<span class=s-sub>{len(items)} guardado{'s' if len(items) != 1 else ''}</span></summary>"
         "<div class=row style='margin-top:14px'><p class=sub>Guarda el horario de escenas, los ajustes de "
         "las 6 escenas y el video. El modo continuo crea uno al encenderse y vuelve a él al apagarse. Al "
         "crear uno, la cámara pasa unos segundos por cada escena y vuelve a la suya.</p>"
         "<span class=spacer></span>"]
    why = ("Primero hay que verificar los parámetros de la cámara." if not ready
           else "Apaga el modo continuo para crear o restaurar un respaldo: la cámara pasa por "
                "todas sus escenas." if sess else "")
    if pending:
        h.append("<span class='chip warn'>Pedido en curso: el motor lo ejecuta en su próximo ciclo</span>")
    elif why:
        h.append(f"<button disabled title='{esc(why)}'>Crear respaldo ahora</button>")
    else:
        h.append(f"<button data-act onclick=\"act('api/respaldo/crear?camara={cid}',"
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
                btn = (f"<button class=danger data-act onclick=\"act('api/respaldo/restaurar?camara={cid}"
                       f"&id={esc(b['id'])}','¿Volver la cámara a este respaldo? Pasa a ser la "
                       f"configuración inicial.')\">Restaurar</button>")
            if not pending:
                warn = ("Es el respaldo ORIGINAL de la instalación: si lo borras no se puede recuperar. "
                        if "ORIGINAL" in (b.get("note") or "") else "")
                btn += (f" <button class=ghost data-act onclick=\"act('api/respaldo/borrar?camara={cid}"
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
    h.append("</details>")
    return "".join(h)


NEW_TAB = "__nueva"
ADD_CAMERA = (
    "<section class='card addcam'><h1>Agregar cámara</h1>"
    "<form onsubmit=\"return addCamera(event)\" autocomplete=off>"
    "<p class=t-sub style='font-size:13.5px;margin:8px 0 14px'>Por ejemplo la cámara de salida. Usa los mismos "
    "límites que la primera cámara, con sus propios datos, perfiles y respaldos. Se prueba la "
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


def render(store, cams_meta, sel=None, rules=None):
    """cams_meta: lista de (cam, params_meta, status_dict). sel: camara a
    mostrar (pestana); por defecto la primera."""
    ids = [c.id for c, _, _ in cams_meta]
    if sel != NEW_TAB and sel not in ids:
        sel = ids[0] if ids else NEW_TAB
    body = tabs_html(cams_meta, sel) + ("".join(
        camera_html(store, c, pm, st, rules) for c, pm, st in cams_meta if c.id == sel)
        if sel != NEW_TAB else ADD_CAMERA)
    return (f"<!DOCTYPE html><html lang=es><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Afinado ANPR · Aditum</title>"
            f"<style>{CSS}</style></head><body>"
            f"<header class=appbar><div class=appbar-inner><img src='static/aditum-logo.png' alt='Aditum'>"
            f"<span class=sep></span><span class=tag>ANPR · Afinado de imagen</span><span class=spacer></span>"
            f"<a class=back id=back href='/admin' hidden>← Volver a Aditum Gate</a></div></header>"
            f"<main class=wrap>{body}</main>{DIALOG}<script>{JS}</script></body></html>")
