#!/bin/bash
# Liga anpr-tuner a aditum-gate: el afinador corre solo mientras ANPR este
# activo en aditum-gate (anpr.enabled en su config). Se registra UNA vez en el
# pm2 de root, el mismo que levanta aditum-gate al encender la Pi. Lo lanza
# aditum-gate (app "anpr-tuner" de su ecosystem.config.js, via
# scripts/anpr-tuner.sh). A mano, en una Pi sin esa version de aditum-gate:
#
#   sudo pm2 start /home/pi/anpr-tuner/deploy/anpr-supervisor.sh --name anpr-tuner \
#        --interpreter bash --kill-timeout 180000
#   sudo pm2 save
#
# - El panel escucha en el puerto 8090: solo local (127.0.0.1) mientras no
#   tenga login; con PANEL_USER y PANEL_PASS definidos en .env, en toda la red.
# - Solo LEE la config de aditum-gate (config-runtime.json es 600 de root: por
#   eso este script corre como root). No toca su codigo, su base ni su nginx.
# - El afinador corre como el usuario pi (sus datos y su .env son de pi).
# - ANPR activo y afinador caido -> lo arranca. ANPR apagado -> lo detiene
#   (al detenerse devuelve las camaras a su respaldo). Si no puede leer la
#   config, deja todo como esta.
# - Al detener este script (pm2 stop, apagado de la Pi) detiene el afinador y
#   espera a que restaure las camaras: por eso el kill-timeout largo.
DIR="$(cd "$(dirname "$0")/.." && pwd)"
GATE="${ADITUM_GATE_DIR:-/home/pi/aditum-gate}"
RUN_USER="${ANPR_TUNER_USER:-pi}"
PAT='^python3 -I tuner.py run'
PORT="${ANPR_TUNER_PORT:-8090}"
EVERY=15

say() { echo "$(date '+%Y-%m-%d %H:%M:%S') supervisor: $*"; }

# 1 = ANPR activo, 0 = apagado, ? = no se pudo leer
anpr_enabled() {
  python3 -I - "$GATE" <<'PY' 2>/dev/null || echo "?"
import json, os, sys
for name in ("config-runtime.json", "config-default.json"):
    p = os.path.join(sys.argv[1], name)
    if os.path.exists(p):
        with open(p) as f:
            v = (json.load(f).get("anpr") or {}).get("enabled")
        print(1 if v is True else 0)
        break
else:
    print("?")
PY
}

running() { pgrep -f "$PAT" >/dev/null; }

# Sin login el panel no sale de la Pi
bind_addr() {
  if grep -Eq '^PANEL_USER=.+' "$DIR/.env" 2>/dev/null && grep -Eq '^PANEL_PASS=.+' "$DIR/.env" 2>/dev/null; then
    echo 0.0.0.0
  else
    echo 127.0.0.1
  fi
}

# Pi nueva: cameras.yaml desde la plantilla, para que el panel arranque y ahi
# se carguen IP, usuario y contrasena de cada camara (el panel crea .env, 600).
ensure_config() {
  [ -f "$DIR/cameras.yaml" ] && return 0
  if ! cp "$DIR/cameras.example.yaml" "$DIR/cameras.yaml" 2>/dev/null; then
    [ -z "$warned" ] && say "falta cameras.yaml y no se pudo crear: el afinador no arranca" && warned=1
    return 1
  fi
  [ "$(id -u)" = 0 ] && chown "$RUN_USER": "$DIR/cameras.yaml"
  say "cameras.yaml creado desde la plantilla: cargar las camaras desde el panel"
}

start_tuner() {
  cd "$DIR" || return
  ensure_config || return
  mkdir -p data && [ "$(id -u)" = 0 ] && chown "$RUN_USER": data
  local bind; bind="$(bind_addr)"
  local cmd=(python3 -I tuner.py run --serve --bind "$bind" --port "$PORT")
  if [ "$(id -u)" = 0 ]; then
    runuser -u "$RUN_USER" -- "${cmd[@]}" >> data/run.out 2>&1 < /dev/null &
  else
    "${cmd[@]}" >> data/run.out 2>&1 < /dev/null &
  fi
  say "ANPR activo en aditum-gate: afinador iniciado (panel en $bind:$PORT)"
}

stop_tuner() {
  running || return
  say "deteniendo el afinador ($1); espera a que restaure las camaras"
  pkill -TERM -f "$PAT"
  for _ in $(seq 150); do running || return; sleep 1; done
  say "el afinador no termino en 150 s"
}

trap 'stop_tuner "supervisor detenido"; exit 0' TERM INT

say "vigilando anpr.enabled en $GATE"
last=""
warned=""
while true; do
  st="$(anpr_enabled)"
  [ "$st" != "$last" ] && say "anpr.enabled = $st" && last="$st"
  case "$st" in
    1) running || start_tuner ;;
    0) stop_tuner "ANPR apagado en aditum-gate" ;;
  esac
  sleep "$EVERY" &
  wait $!
done
