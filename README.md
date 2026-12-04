# anpr-tuner

Afinado autónomo de la imagen de cámaras **Hikvision ANPR** para leer más
placas, y leerlas bien. Corre en una Raspberry Pi junto a la cámara. Prueba
cambios de configuración (zoom, exposición, ganancia, luz IR, WDR…) uno a la
vez, mide el resultado con vehículos reales y conserva solo lo que mejora la
lectura.

- Habla directo con la cámara por **ISAPI** (su interfaz web local). No
  depende de ningún otro sistema.
- Afina por **bloques de luz** durante un día completo: cada bloque termina
  con su propia configuración.
- Se maneja desde un **panel web**. Ahí se inicia una prueba de 24 h y se ve,
  por bloque, cómo mejoró la placa en cada cambio.

> Repositorio privado. Las credenciales y las imágenes de placas nunca se
> versionan: ver [Datos y privacidad](#datos-y-privacidad).

## Cómo funciona

```
OBSERVAR → MEDIR → CAMBIAR 1 PARÁMETRO → RECOPILAR VEHÍCULOS → COMPARAR → CONSERVAR / REVERTIR
```

1. **Descubrimiento (solo lectura).** Identifica modelo y firmware, guarda un
   respaldo completo de la configuración y deriva los parámetros ajustables
   de lo que la cámara reporta. No se asume nada por modelo.
2. **Verificación de escritura.** Cada parámetro se cambia, se relee, se
   restaura y se relee otra vez. Solo los que pasan esa prueba pueden usarse.
3. **Prueba de 24 h.** En cada bloque mide una línea base y elige el cambio
   más prometedor según los problemas que ve en las placas: placa pequeña,
   desenfoque por movimiento, sobre o subexposición, ruido. Lo aplica,
   recopila vehículos y decide si lo conserva o lo revierte.
4. **Resultado.** La mejor configuración de cada bloque, la evolución de la
   placa en cada mejora y lo que se descartó. Al pasar a producción, ese
   horario se congela.

### Bloques del día

Costa Rica: amanecer 5:15–5:50, atardecer 17:20–18:05 durante todo el año.

| Bloque | Horario | Luz |
|---|---|---|
| Amanecer | 05:00–06:30 | infrarrojo → color |
| Mañana temprano | 06:30–08:30 | sol bajo, sombras largas |
| Mañana | 08:30–10:30 | día |
| Mediodía | 10:30–13:00 | sol alto, reflejos |
| Tarde | 13:00–15:30 | día |
| Tarde baja | 15:30–17:00 | sol lateral, contraluz |
| Atardecer | 17:00–18:30 | color → infrarrojo |
| Noche | 18:30–21:00 | infrarrojo y faros |
| Madrugada | 21:00–05:00 | infrarrojo, poco tránsito |

Se cambian en `cameras.yaml` (`tuning_windows`).

### Cómo decide

- **Métrica:** porcentaje de vehículos con texto en formato de placa de Costa
  Rica. Con validaciones suficientes (placas de prueba en `known_plates` o
  `tuner.py validate`) usa la **precisión real**. La confianza que reporta la
  cámara no se usa para decidir.
- La línea base y la prueba se comparan en el mismo bloque y con la misma
  iluminación. Si la luz cambia durante la prueba, el resultado es
  inconcluso.
- **Conserva** el cambio si la mejora es estadísticamente significativa, o si
  la tasa es igual y la placa sale más grande y nítida.
- **Revierte** el cambio si empeora, si la tasa cae fuerte en los primeros 10
  vehículos o si tras un cambio de zoom dejan de llegar eventos.
- Un cambio **no se pierde** cuando termina su bloque: queda en pausa y sigue
  al día siguiente en el mismo bloque, hasta decidirse (máximo 5 días). Tampoco
  se empieza un cambio a menos de 15 minutos del fin del bloque.
- En bajo tránsito la comparación es **bloque contra bloque**: si el cambio se
  probó sobre todo en la tarde, se compara con la línea base de la tarde y no
  con el promedio del día.

### Varias cámaras (entrada y salida)

En el panel, cada cámara es una pestaña arriba. La pestaña **+ Agregar cámara** pide nombre, IP,
usuario y contraseña. Prueba la conexión y la agrega sin reiniciar, con los
mismos bloques y límites que la primera. Después de unos minutos aparece
**Verificar parámetros**, que cambia cada parámetro, lo relee y lo deja como
estaba. Recién entonces una prueba puede ajustar la imagen. Cada cámara tiene
sus propios datos, pruebas y respaldos.

Junto al nombre de cada cámara están **Cambiar nombre** y **Eliminar cámara**.
Eliminar solo aparece si hay más de una cámara y no hay prueba en curso. Antes
de quitarla, la cámara vuelve a su configuración inicial; sus respaldos y fotos
quedan archivados en `data/_eliminadas/`.

### Condominios con poco tránsito

Con menos de 150 vehículos al día (`low_traffic: auto`) el motor pasa a
**modo bajo tránsito**, y el panel lo indica con un chip:

- Afina por **grupo de luz** (noche, transición, día) en vez de por bloque.
- Usa a los **residentes** como verificación: una lectura a un carácter de una
  placa que se repite (CCQ385 junto a CCO385) cuenta como mal leída.
- Decide con **8 carros por lado** en cuanto la diferencia es clara. Si no lo
  es, sigue juntando hasta 40 carros o 5 días.
- El experimento se **pausa** fuera de su grupo y sigue al volver.
- La prueba sigue durando **un día**. Si termina sin decidir un cambio, ese
  experimento queda en pausa y sigue en la prueba del día siguiente.

El afinado toma semanas en vez de un día, pero cada cambio conservado está
respaldado por datos.

## Seguridad

La cámara puede abrir la barrera por sí misma, así que el código bloquea
**siempre** cualquier escritura sobre:

- relé y salidas de alarma, linkage, eventos y barrera;
- listas de placas;
- usuarios, red, hora;
- firmware, reinicio y reset de fábrica.

Solo escribe en rutas que el descubrimiento verificó. Con dos rechazos de
contraseña seguidos se detiene para no bloquear el usuario de la cámara.
Antes de cada cambio guarda el documento completo, y ante cualquier error
restaura la última configuración estable.

## Instalación

Requisitos: Raspberry Pi OS / Debian con Python ≥ 3.11 y, en la misma red, la
cámara con ISAPI habilitado.

```bash
sudo apt install -y python3-requests python3-yaml python3-numpy python3-pil
git clone <url-del-repo-privado> ~/anpr-tuner && cd ~/anpr-tuner
cp .env.example .env && chmod 600 .env        # PANEL_USER / PANEL_PASS opcionales
cp cameras.example.yaml cameras.yaml          # id, ubicación, bloques, modo
python3 -m unittest discover -s tests         # pruebas sin red
```

Las credenciales de la cámara se pueden dejar vacías en `.env`: el panel las
pide al iniciar una prueba.

## Uso

```bash
# iniciar motor + panel en segundo plano
(setsid nohup python3 -I tuner.py run --serve --bind 127.0.0.1 --port 8090 >> data/run.out 2>&1 < /dev/null &)

# detener (espera a que restaure la cámara y libere el puerto)
kill $(pgrep -f "^python3 -I tuner.py run")
while pgrep -f "^python3 -I tuner.py run" >/dev/null; do sleep 1; done
```

Abrí `http://127.0.0.1:8090`. Sin `PANEL_USER`/`PANEL_PASS` en `.env` abre directo; si se definen, pide ese usuario y contraseña:

1. **Iniciar prueba de 24 h:** pide IP, usuario y contraseña de la cámara,
   prueba la conexión y, si responde, los guarda e inicia la prueba.
2. Cada prueba queda como **Día 1, Día 2…**. Una prueba nueva parte de lo
   mejor que encontró la anterior en cada bloque.
3. **Detener prueba:** la cámara vuelve a su configuración inicial.

Fuera de una prueba la cámara queda con su configuración inicial y el motor
solo observa.

### Pasar a producción: horario de la cámara

La tarjeta **Horario de la cámara** del panel propone cómo llevar lo mejor de
cada bloque al horario de escenas de la cámara, para que ella misma cambie de
ajustes por hora:

- Cada bloque afinado va a una escena libre (`custom1`, `custom2`…).
- Los bloques sin mejora conservan su escena original.
- La cámara admite 4 franjas por día. Si sobran, la de menos tránsito se une
  a su vecina y el panel lo indica.

**Aplicar horario en la cámara** respalda primero el horario y las escenas que
toca. **Volver al horario original** los deja exactamente como estaban.

La tarjeta **Respaldos de la cámara** guarda en cualquier momento (sin prueba
en curso) el horario, los ajustes de las 6 escenas y el video. **Restaurar**
vuelve la cámara a ese respaldo y lo toma como la nueva configuración inicial.

### Acceso remoto

El panel escucha solo en la Pi. Para verlo desde afuera, agregá en RemoteIoT
un mapeo **TCP** hacia `127.0.0.1:8090`, aparte de cualquier otro servicio
del equipo. **Antes, definí `PANEL_USER` y `PANEL_PASS`** en `.env`: sin ellos el panel
queda abierto a cualquiera con el enlace. Va sin cifrar: quitá el mapeo cuando
termine la puesta en marcha.

### Comandos

| Comando | Qué hace |
|---|---|
| `tuner.py check` | Prueba la conexión y muestra modelo y firmware (1 consulta) |
| `tuner.py discover` | Descubrimiento solo lectura y respaldo de la configuración |
| `tuner.py verify-writes` | Verifica que cada parámetro se puede cambiar y restaurar |
| `tuner.py run [--serve] [--hours N \| --until HH:MM]` | Motor (y panel) |
| `tuner.py serve` | Solo el panel |
| `tuner.py status` | Resumen por consola |
| `tuner.py validate <id> correct\|wrong [--plate X]` | Validación humana de una lectura |
| `tuner.py escenas plan` | Muestra el horario de escenas propuesto (solo lectura) |
| `tuner.py escenas aplicar` / `revertir` | Escribe ese horario en la cámara / vuelve al original |
| `tuner.py respaldo lista` / `crear` / `restaurar <id>` / `borrar <id>` | Respaldos manuales de la imagen (horario, escenas, video) |
| `tuner.py finalize` | Congela las configuraciones ganadoras (paso a producción) |
| `tuner.py rollback` | Restaura la configuración inicial de la cámara |
| `tuner.py resume` / `unlock` | Levanta una suspensión o el candado de contraseña |

### Modos (`operating_mode` en `cameras.yaml`)

| Modo | Qué hace |
|---|---|
| `observation` | Solo mide; nunca escribe |
| `supervised` | Propone cada cambio y espera `tuner.py approve` / `reject` |
| `commissioning` | Puesta en marcha: experimenta y revierte solo durante una prueba |
| `production` | Aplica el horario congelado por `finalize`; sin experimentos |

### Como servicio (requiere sudo)

```bash
sudo cp deploy/anpr-tuner.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now anpr-tuner
```

## Datos y privacidad

| Qué | Dónde | En git |
|---|---|---|
| Credenciales de la cámara y del panel | `.env` (permisos 600) | No |
| Configuración de la instalación | `cameras.yaml` | No (se versiona `cameras.example.yaml`) |
| Placas, imágenes, base, log, respaldos de la cámara | `data/` (permisos 700) | No |

El panel pide usuario y contraseña solo si se definen en `.env` (por defecto, uso
local sin login). Solo publica la página y las imágenes;
nunca la base, los XML de la cámara, los respaldos ni el log. Nada se envía a
servicios externos.

## Estructura

```
tuner.py                 CLI y servidor del panel
anpr_tuner/
  config.py              cameras.yaml y .env
  isapi.py               cliente ISAPI con guardas de seguridad
  discovery.py           descubrimiento, respaldo y verificación de escritura
  events.py              eventos ANPR (alertStream)
  quality.py             métricas de placa y diagnósticos
  engine.py              motor de experimentos
  store.py               SQLite
  report.py              panel web
  static/                logo
tests/                   pruebas sin red
deploy/                  servicio systemd
CLAUDE.md                reglas y arquitectura para sesiones de Claude Code
```

## Estado

Probado en Raspberry Pi 4 (Debian 13) y contra la cámara real
iDS-2CD7A46G0/P-IZHSY (firmware V5.8.61). Se verificaron 16 parámetros:
horario de escenas, escena, día/noche, exposición, iris, WDR, nitidez,
ganancia, obturador, brillo, contraste, HLC, luz suplementaria, calidad y fps.

Esta cámara cambia de escena por horario y, mientras ese horario está activo,
no acepta cambios de imagen. El motor lo desactiva para ajustar, guarda los
valores de la escena activa y, al volver a la configuración inicial, los
devuelve y lo reactiva tal como estaba.

Los eventos de la cámara se leen en tiempo real, con la placa, su confianza y
las fotos. Para la zona válida del carril se usan las líneas de carril que
tiene configuradas la propia cámara (VCA). Un vehículo de otro carril se
guarda, pero no cuenta para decidir.

Solo se guarda el recorte de la placa (unos 5 KB por vehículo). Los recortes
se borran a los 30 días (`retention_days`), salvo los ejemplos que muestra el
panel. Con menos de 1 GB libre deja de guardar fotos y sigue midiendo.

Zoom, enfoque, resolución y bitrate todavía no se ajustan.
