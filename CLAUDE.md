# CLAUDE.md — anpr-tuner

Afinado autónomo de la imagen de cámaras **Hikvision ANPR** para maximizar la
lectura **correcta** de placas. Habla directo con la cámara por **ISAPI**. Es
un proyecto **independiente de aditum-gate**: no lee su base, no usa su API ni
su nginx, y no se integra con él. Solo copia el estilo visual de su panel
`/admin`.

## Regla de oro: no tocar el control de acceso

La cámara puede abrir la aguja sola (allowlist → linkage → salida de alarma).
El optimizador **solo** cambia parámetros de imagen. Prohibido en cualquier
modo, y bloqueado en el código por `isapi.FORBIDDEN_WRITE`:

- relé y salidas de alarma, triggers, linkage, eventos, barrera;
- listas de placas (`licensePlateAuditData`, allow/block list);
- usuarios, contraseñas, certificados, red, hora/NTP;
- firmware, reinicio, reset de fábrica, import/export de configuración.

Si hace falta algo de eso, es una tarea aparte con autorización explícita del
usuario, nunca un experimento. **Nunca** activar el relé para probar.

## Reglas del proyecto

- **No inventar endpoints, XML ni parámetros.** Un parámetro existe para el
  motor solo si la cámara lo devuelve en un documento de valores **y** declara
  su rango u opciones en el de capacidades (`discovery.derive_params`). Además
  necesita `write_verified` (cambiar → releer → restaurar → releer). Que un
  endpoint exista en otro modelo Hikvision no prueba nada.
- **Escritura = PUT del documento completo a una ruta registrada** en
  `verified_params.json`. El cliente ISAPI no tiene POST ni DELETE de
  escritura. Una ruta nueva se agrega por descubrimiento, no a mano en el código.
- **Bloqueo de usuario Hikvision:** dos `401` seguidos escriben
  `data/<cam>/AUTH_LOCK` y todo se detiene hasta `tuner.py unlock`. No agregar
  reintentos de autenticación. El formulario del panel hace **una sola**
  consulta de prueba por envío.
- **Un parámetro por experimento.** La línea base y la prueba se comparan en
  el mismo bloque y con la misma iluminación. La métrica es la tasa de texto
  con formato de placa CR, o la precisión si hay ≥10 validaciones por lado.
  La confianza que reporta la cámara **no** decide nada. Que haya texto no
  quiere decir que la lectura sea correcta.
- **Ante una duda, revertir.** Un resultado inconcluso vuelve a la
  configuración estable. Un error de comunicación al escribir suspende el
  afinado y restaura la configuración.
- **Credenciales solo en `.env`** (600, gitignoreado), nunca en logs, HTML,
  commits ni mensajes. **Placas e imágenes solo en `data/`** (700,
  gitignoreado): son datos personales y no salen a servicios externos.
- Código y comentarios en **español**, sin tildes en los comentarios de
  Python. Los textos del panel sí llevan tildes. Sin dependencias fuera de
  los paquetes Debian `python3-requests python3-yaml python3-numpy
  python3-pil`. Corre en una Raspberry Pi: soluciones simples, sin frameworks.

## Arquitectura

Un solo proceso: `tuner.py run --serve`.

| Módulo | Qué hace |
|---|---|
| `tuner.py` | CLI y servidor del panel (`PanelHandler`, `start_panel`, `connect_camera`) |
| `anpr_tuner/config.py` | `cameras.yaml` (bloques, modos, límites, `session_hours`) y `.env` |
| `anpr_tuner/isapi.py` | Cliente digest, lista negra de escritura, candado de 401, set_credentials en caliente |
| `anpr_tuner/discovery.py` | Descubrimiento solo lectura, respaldo `configurationData`, `verify_writes` |
| `anpr_tuner/events.py` | `alertStream` (multipart leído con `raw.read1`, una conexión, reconexión con espera creciente) |
| `anpr_tuner/quality.py` | Métricas de placa y escena (estimaciones), diagnósticos A–F, formato CR, zona del carril |
| `anpr_tuner/engine.py` | `Agent`: ciclo observar → medir → cambiar → comparar → conservar/revertir |
| `anpr_tuner/store.py` | SQLite: events, configs, experiments, changes, stable, sessions, state |
| `anpr_tuner/scenes.py` | Horario de escenas para producción: plan, aplicar, revertir |
| `anpr_tuner/backups.py` | Respaldos manuales (horario, 6 escenas, video): crear y restaurar |
| `anpr_tuner/report.py` | Panel HTML por bloque y por día (estilo aditum-gate), generado en cada request |

Flujo:

- El hilo de `AlertStream` entrega eventos a `Agent.on_event`. Al llegar el
  XML del evento llama `Agent.on_detect`, que toma una captura del video por
  si el evento no trae la foto completa.
- El hilo principal llama `Agent.tick()` cada 15 s.
- El panel corre en un hilo del mismo proceso y comparte el `Store`.

### Pruebas (sesiones)

- Una prueba se inicia desde el panel (`POST /api/prueba/iniciar`). El panel
  pide IP, usuario y contraseña, hace una consulta a `deviceInfo` y, si
  responde, guarda los datos en `.env`. Dura `session_hours` (24) y recorre
  los 9 bloques de `tuning_windows`.
- **Sin prueba activa el motor no experimenta:** restaura `__default__` (la
  configuración inicial) y solo observa.
- `stable[<bloque>]` persiste entre pruebas. El Día 2 parte de lo mejor del Día 1.
- Eventos y experimentos llevan `session_id`. El panel filtra por día o
  muestra todo.

### Panel

- `127.0.0.1:8090`. Login básico **opcional**: solo si `PANEL_USER`/`PANEL_PASS`
  están definidos en `.env` (vacíos = uso local sin login). Exponerlo por
  RemoteIoT sin definirlos lo deja abierto.
- Solo sirve `/`, `/static/aditum-logo.png` y JPG de `captures/` y `snapshots/`.
  Nunca `tuner.db`, XML, respaldos, el log ni `.env`.
- Los POST exigen la cabecera `X-Requested-With: anpr-tuner` (protección CSRF).
- Para verlo de forma remota se usa un mapeo TCP **aparte** de RemoteIoT hacia
  el 8090. No tocar el servicio HTTP de RemoteIoT ni el nginx de aditum-gate:
  el self-update de aditum-gate reescribe ese nginx.

## Operación en la Pi

```bash
cd ~/anpr-tuner
(setsid nohup python3 -I tuner.py run --serve --bind 127.0.0.1 --port 8090 >> data/run.out 2>&1 < /dev/null &)
kill $(pgrep -f "^python3 -I tuner.py run")   # detener (el ^ evita matar el propio shell)
while pgrep -f "^python3 -I tuner.py run" >/dev/null; do sleep 1; done   # esperar: al detenerse restaura la camara y libera el 8090
tail -f data/run.out
```

Sin sudo no hay arranque automático tras un reinicio. Con sudo: `deploy/anpr-tuner.service`.

## Verificación antes de dar algo por terminado

```bash
python3 -m py_compile tuner.py anpr_tuner/*.py
python3 -m unittest discover -s tests      # sin red; incluye endpoints HTTP del panel
```

Los tests sandboxean `data/` y `.env` en directorios temporales. **Nunca**
probar contra la `data/` ni el `.env` reales.

### Varias cámaras (entrada y salida)

- Cada cámara es una entrada en `cameras.yaml`. Tiene su propio prefijo en
  `.env`, su `data/<id>/`, sus pruebas, sus respaldos y su modo de tránsito. El
  panel muestra una pestaña por cámara (`?camara=<id>`) y otra para agregar
  (`?camara=__nueva`).
- **Agregar cámara** (`POST /api/camara/agregar`, solo con `run --serve`): hace
  una consulta a `deviceInfo`. Si responde, agrega al final de `cameras.yaml`
  una copia de la primera cámara (bloques, grupos, límites y modo; sin
  `lane_x` ni `known_plates`), guarda `cameras.yaml.bak` y la suma al motor en
  caliente (`srv.add_camera`). Arranca el descubrimiento automático (solo
  lectura). Máximo 4 cámaras.
- **Verificar parámetros** (`POST /api/camara/verificar`, `state.verify_request`):
  el motor corre `discovery.verify_writes` con diario en su `tick` (bloquea el
  ciclo unos minutos) y recarga `ag.params`. No corre con una prueba en curso.
- **Cambiar nombre** (`/api/camara/renombrar`): cambia solo `location` en
  `cameras.yaml` (`config.rename_camera_text`). El `id` no cambia: de él dependen
  `data/<id>/` y `.env`.
- **Eliminar** (`/api/camara/eliminar`): no se permite con una prueba en curso
  ni si es la única cámara. Lo ejecuta el ciclo del motor (`removals` en
  `cmd_run`), que deja la cámara en `__default__`, para su stream, la quita de
  `cameras.yaml` y sus credenciales de `.env`, mueve `data/<id>/` a
  `data/_eliminadas/<id>-<fecha>/` y borra sus filas (`Store.delete_camera`,
  conserva `changes`).
- La tarjeta de respaldos se ve siempre. Crear y Restaurar quedan desactivados
  (con el motivo) si hay prueba en curso o si el horario no está verificado.
- Dos pestañas con IPs distintas **no** sirven: escriben la misma cámara.

### Experimentos que cruzan bloques (ambos modos)

- Un experimento nunca se cierra por cambio de bloque, fin de la prueba o
  reinicio del motor: se pausa (`Agent._park`, `state.paused_experiments` por
  bloque o grupo) y se reanuda cuando vuelve su bloque con una prueba en curso.
  Después de `experiment_max_days` se decide con lo que haya.
- No se empieza un cambio si al bloque le quedan menos de
  `start_margin_minutes` (15), salvo que el bloque siguiente sea del mismo
  grupo (`_unit_ends_soon`).

### Modo bajo tránsito (condominios pequeños)

Con 10–40 carros al día, 9 bloques × 30 de base + 30 de prueba nunca se
completan. `low_traffic: auto|on|off` (auto = menos de `low_traffic_per_day`
vehículos/día en los últimos 7 días; el motor lo guarda en `state.low_traffic`):

- **Grupos de luz** (`light_groups`: noche, transición, día): se afina el grupo
  completo. La línea base son los últimos 14 días del grupo. `experiments.windows`
  (`,v1,v2,`) guarda las ventanas, y lo conservado va a `stable` de todas ellas.
  Las consultas por bloque usan `store.WIN_MATCH`.
- **Residentes como validación** (`quality.resident_labels`): una lectura a un
  carácter de otra vista ≥2 veces y al menos el doble cuenta como mal leída
  (CCQ385 junto a CCO385). Éxito por vehículo = formato de placa y no mal leída.
- **Decisión secuencial** (`Agent._finish_lt`): desde `low_traffic_min_samples`
  (8) por lado. Se conserva si P(mejora) ≥ 0.95 y se revierte si ≤ 0.10 (Beta,
  `prob_better`). La calidad de placa decide solo si la lectura empata. Si no
  hay claridad, se sigue juntando hasta `low_traffic_max_samples` o
  `experiment_max_days`; después queda inconcluso y se revierte.
- **Comparación bloque por bloque** (`_lt_stats(like=...)`): la línea base del
  grupo se pondera con la mezcla de bloques en que cayeron los carros del
  candidato (post-estratificación). Así un cambio probado en un bloque difícil
  no se compara contra el promedio del grupo. `result.baseline.rate_pooled`
  guarda la tasa sin ponderar.
- **Pausa:** fuera de su grupo el experimento pasa a `state.paused_experiments`
  y la cámara vuelve a la estable del bloque. Al volver al grupo se reanuda. Al
  detener el motor también se pausa (`Agent.shutdown`).
- La prueba dura siempre `session_hours` (un día). Al terminar, el experimento
  sin decidir queda en pausa y se reanuda en la prueba siguiente, salvo que la
  config de partida haya cambiado (respaldo restaurado), el día se haya
  borrado o pasen `experiment_max_days`.

### Horario de escenas de la cámara

Con `DisplayParamSwitch` en `month`, la cámara elige la escena por hora
(`mountingScenario`: normal, frontlight…) y **rechaza todo cambio de imagen**
con `403 invalidDisplayParameterSwitch` (firmware V5.8.61). Cada escena guarda
su propio juego de ajustes. Reglas en `engine.py`:

- Con el horario activo, los parámetros de imagen los gobierna la cámara: se
  leen como `None`, no se comparan ni se restauran.
- Para ajustar, el motor guarda los valores de la escena activa
  (`state.scene_pin`), desactiva el horario y cambia.
- Para volver a una config con horario activo (p. ej. `__default__`), primero
  devuelve los valores del pin y después reactiva el horario. Así nunca se
  escriben valores de una escena en otra.
- `scene_schedule` y `scene` son roles de control: nunca son experimentos.
- `verify-writes` desactiva el horario para probar y lo deja como estaba.

### Producción con el horario de la cámara (`scenes.py`)

- **Plan:** franjas a partir de `stable[<bloque>]`. Un bloque con config
  propia (tomada con el horario en `disable`) va a una escena libre
  (`custom1`, `custom2`…). Un bloque sin ella conserva la escena original de
  esa hora. El máximo de franjas sale de las capacidades
  (`TimeRangeList size`, 4 en esta cámara). Si sobran franjas, se une la de
  menos tránsito a su vecina y queda en `notes`.
- **Aplicar:** respalda en `data/<cam>/respaldo_escenas/<fecha>/` el horario
  original y cada escena que lee o escribe (`state.scene_backup`). Copia
  completa la escena de origen a la escena libre, aplica encima los valores
  ganadores y escribe el horario, igual en los 12 meses. Relee y, ante un
  error, revierte.
- **Revertir** (también `tuner.py rollback`): devuelve las escenas y el
  horario desde el respaldo y verifica la relectura.
- Solo el motor escribe: el panel (`/api/escenas/aplicar|revertir`) y
  `tuner.py escenas aplicar|revertir` dejan `state.scene_request` y `tick()`
  lo ejecuta. `tuner.py escenas plan` es solo lectura.
- Respaldos manuales (`backups.py`, tarjeta "Respaldos de la cámara",
  `tuner.py respaldo lista|crear|restaurar|borrar <id>`): guardan el horario, el
  documento de imagen de cada escena y el del video en `data/<cam>/respaldos/`.
  Restaurar verifica la relectura y redefine `__default__`. Siguen el mismo
  patrón de pedido (`state.backup_request`) y no corren durante una prueba.
- No se aplica con una prueba en curso ni junto con `finalize`. Los parámetros
  de video (fps, calidad) no van por escena.

## Estado contra la cámara real (iDS-2CD7A46G0/P-IZHSY, V5.8.61)

- Verificados (2026-12-04): horario y escena, día/noche y su sensibilidad,
  modo de exposición, iris, WDR, nitidez, ganancia, obturador, brillo,
  contraste, HLC, modo de luz suplementaria, calidad y fps.
- Verificados además (2026-12-03): supresión de sobreexposición, HLC
  encendido/apagado, modo y niveles de reducción de ruido (espacial y
  temporal) y luz IR. La luz IR y el modo de ruido se verifican, pero no son
  experimentos: no están en `MOVES`.
- No verificados:
  - resolución (`500 deviceError`: el PUT cambia solo el ancho);
  - bitrate (no se aplica; probablemente el stream está en VBR);
  - modo WDR (`400 HLCNotDisable`);
  - BLC (se acepta, pero se relee `false`).

  WDR, HLC y BLC se excluyen entre sí, y para ANPR Hikvision recomienda WDR y
  BLC apagados.
- Dirección de cada ajuste (`engine.MOVES`): sale del FAQ ANPR de Hikvision
  UD36170B V2.1, del boletín ANPR de Hikvision Oceania y del white paper LPC de
  Axis (fuentes en el comentario del código).
- El shutter tiene tope en 1/250 (`limits.exposure_time.maximum: 0.004` en
  `cameras.yaml`) por la velocidad en la aguja.
- La exportación `configurationData` responde 400: el respaldo son los XML
  del descubrimiento.

### Eventos y fotos

- **`alertStream`:** este firmware manda `EventNotificationAlert` con
  `eventType` ANPR (`licensePlate`, `confidenceLevel`, `direction`, `line`) y
  hasta 2 fotos: el recorte de la placa y `detectionPicture`, o
  `vehiclePicture` si no hay placa. Además envía un latido `videoloss` cada
  ~10 s.
- **Lectura del stream:** con `iter_content(16384)` los eventos llegaban ~5 min
  tarde, porque esperaba a juntar 16 KB. Por eso se lee con `raw.read1`.
- **Hora:** la Pi corre en UTC. `tuner.py` fija la zona del proceso desde
  `utc_offset_hours` (`set_local_tz`), y logs, panel y archivos van en hora
  local.
- **Zona del carril:** la cámara reporta `line=1` para todo vehículo, incluso
  en otro carril. La zona válida sale de las líneas de carril del VCA
  (`/ISAPI/Traffic/channels/1/vehicleDetect`, solo GET, cada 30 min). Un
  vehículo cuenta si el punto inferior central de su `vehicelRect` (así lo
  escribe la cámara) queda entre la primera y la última línea. Si no, se
  guarda con `events.ignored = "otro carril"` y queda fuera de métricas,
  diagnósticos y panel. `lane_x` en `cameras.yaml` es la alternativa manual.
  Toda consulta que mida debe filtrar `ignored is null`.
- **Fotos:** solo se guarda el recorte de la placa. La foto completa se mide y
  se descarta. `retention_days` se aplica una vez al día y conserva los
  recortes de experimentos y el mejor por config y bloque. Con menos de 1 GB
  libre no se guardan fotos.
- **Diagnóstico:** `raw_events/` guarda los primeros eventos crudos y
  `raw_events/partes.log` las partes que el parser no reconoce (sin datos
  personales).

## Pendiente

- Zoom y enfoque: `PTZCtrl/.../zoomFocus` responde 403 y
  `focusConfiguration` no tiene capacidades. Hoy no se ajustan.
- `finalize` (horario aplicado desde el motor) y el horario de escenas son
  dos caminos de producción. El de escenas es el recomendado para esta cámara.
- Región de captura, dirección del carril y tamaño de placa (polígonos): no
  implementado. El motor solo ajusta parámetros escalares.
