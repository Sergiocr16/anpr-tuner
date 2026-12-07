#!/bin/bash
# Actualizacion automatica de anpr-tuner, al estilo de aditum-gate: la Pi se
# actualiza sola. Lo llama scripts/self-update.sh de aditum-gate (timer de 15
# min, como root). Tambien se puede correr a mano.
#
# - Sigue la rama main (ANPR_TUNER_BRANCH para fijar otra en una Pi).
# - Solo avanza (fast-forward) y solo con el repo limpio y en esa rama: una Pi
#   con cambios locales o en otra rama no se toca (se avisa en el log).
# - Nunca usa git clean: cameras.yaml, .env y data/ son de la instalacion.
# - Antes de dar por buena la version corre los tests (sin red). Si fallan,
#   vuelve a la version anterior y el afinador sigue con ella.
# - Con version nueva reinicia el afinador (al detenerse devuelve las camaras
#   a su respaldo y al arrancar reaplica el perfil): lo relanza el supervisor.
set -u
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export GIT_TERMINAL_PROMPT=0
DIR="$(cd "$(dirname "$0")/.." && pwd)"
BRANCH="${ANPR_TUNER_BRANCH:-main}"
RUN_USER="${ANPR_TUNER_USER:-$(stat -c %U "$DIR")}"
PAT='^python3 -I tuner.py run'

log() { echo "$(date '+%F %T') anpr-tuner: $*"; }
# git como root sobre un repo de otro usuario exige safe.directory
g() { git -c safe.directory="$DIR" -C "$DIR" "$@"; }
as_user() { if [ "$(id -u)" = 0 ]; then runuser -u "$RUN_USER" -- "$@"; else "$@"; fi; }
# lo que git escribe como root vuelve a ser del usuario del afinador
own() { [ "$(id -u)" != 0 ] || chown -R "$RUN_USER": "$DIR/.git" "$@"; }

# Paquetes Debian que usa el afinador (auto-reparacion)
if ! python3 -I -c 'import requests, yaml, numpy, PIL' >/dev/null 2>&1; then
  if [ "$(id -u)" = 0 ]; then
    log "faltan paquetes de Python: instalando"
    apt-get install -y -qq python3-requests python3-yaml python3-numpy python3-pil || log "AVISO: no se pudieron instalar"
  else
    log "AVISO: faltan paquetes (sudo apt install python3-requests python3-yaml python3-numpy python3-pil)"
  fi
fi

if ! g fetch origin "$BRANCH" --quiet; then
  own
  log "ERROR: fetch fallido (sin internet, o el token de GitHub de este equipo no tiene acceso a anpr-tuner)"
  exit 1
fi
own
OLD="$(g rev-parse HEAD)"
NEW="$(g rev-parse "origin/$BRANCH")"
[ "$OLD" = "$NEW" ] && exit 0
# La copia local ya contiene esa version (p. ej. una rama de trabajo adelantada)
g merge-base --is-ancestor "$NEW" "$OLD" && exit 0

if [ "$(g rev-parse --abbrev-ref HEAD)" != "$BRANCH" ]; then
  log "hay version nueva en $BRANCH pero este equipo esta en otra rama: no se actualiza"
  exit 0
fi
if [ -n "$(g status --porcelain --untracked-files=no)" ]; then
  log "hay version nueva pero este equipo tiene cambios locales sin commit: no se actualiza"
  exit 0
fi
if ! g merge-base --is-ancestor "$OLD" "$NEW"; then
  log "la copia local tiene commits que no estan en origin/$BRANCH: no se actualiza"
  exit 0
fi

log "actualizando ${OLD:0:7} -> ${NEW:0:7}"
if ! g merge --ff-only --quiet "origin/$BRANCH"; then
  own
  log "ERROR: no se pudo avanzar a la version nueva"
  exit 1
fi
CHANGED="$(g diff --name-only "$OLD" "$NEW")"
own $(echo "$CHANGED" | sed -n 's#^\([^/]*\).*#\1#p' | sort -u | grep -v -x -e data -e .env -e cameras.yaml | sed "s#^#$DIR/#" | while read -r f; do [ -e "$f" ] && echo "$f"; done)

if ! (cd "$DIR" && as_user python3 -m py_compile tuner.py anpr_tuner/*.py \
      && as_user python3 -m unittest discover -s tests >/dev/null 2>&1); then
  log "ERROR: la version ${NEW:0:7} no pasa sus tests: se vuelve a ${OLD:0:7}"
  g reset --hard --quiet "$OLD"
  own "$DIR/tuner.py" "$DIR/anpr_tuner" "$DIR/deploy" "$DIR/tests"
  exit 1
fi

if [ -n "${ANPR_TUNER_NO_RESTART:-}" ]; then
  :  # pruebas: no tocar el proceso
elif echo "$CHANGED" | grep -qx 'deploy/anpr-supervisor.sh' && command -v pm2 >/dev/null \
   && [ "$(id -u)" = 0 ] && pm2 describe anpr-tuner >/dev/null 2>&1; then
  log "supervisor nuevo: reiniciando el proceso anpr-tuner de pm2"
  pm2 restart anpr-tuner >/dev/null
elif pgrep -f "$PAT" >/dev/null; then
  log "reiniciando el afinador con la version nueva (lo relanza el supervisor)"
  pkill -TERM -f "$PAT"
fi
log "version ${NEW:0:7} aplicada"
