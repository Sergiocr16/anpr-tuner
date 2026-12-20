# CLAUDE.md — anpr-tuner

Afinado autónomo de la imagen de cámaras **Hikvision ANPR** para maximizar la
lectura **correcta** de placas. Habla directo con la cámara por **ISAPI**. Es
un **repo independiente de aditum-gate**: no lee su base, no usa su API ni
su nginx. Solo copia el estilo visual de su panel `/admin`.

**Vínculo con aditum-gate (2026-12-07):** aditum-gate lo instala, lo actualiza
y lo mantiene corriendo, sin compartir código:

- El proceso PM2 `anpr-tuner` de aditum-gate (pm2 de root) lanza
  `deploy/anpr-supervisor.sh`. El supervisor **solo lee** `anpr.enabled` de
  `config-runtime.json` de aditum-gate: con ANPR activo mantiene corriendo el
  afinador (como usuario `pi`); con ANPR apagado lo detiene y las cámaras
  vuelven a su respaldo. Si no puede leer la config, no cambia nada.
- `scripts/self-update.sh` de aditum-gate (timer de 15 min) clona este repo
  si falta y llama a `deploy/self-update.sh`: sigue `main`, solo fast-forward,
  solo con el repo limpio y en esa rama, corre los tests y, si fallan, vuelve
  a la versión anterior. Con versión nueva reinicia el afinador.
- El repo vive **al lado** de aditum-gate (`/home/pi/anpr-tuner`), nunca
  dentro: su `git clean -fd` lo borraría.
- Panel en el puerto 8090, solo local. Desde afuera se abre en
  `http://<pi>/admin/afinador/` con la sesión del `/admin` de aditum-gate, que
  reenvía al 8090 (por eso el panel usa **rutas relativas**: nada de `/api/…`
  ni `/static/…` absolutos). Con `PANEL_USER`/`PANEL_PASS` el supervisor
  además lo abre a la red en el 8090.
- **Lo que llega a `main` se instala solo en todas las Pi con ANPR.** El
  trabajo en curso va en una rama.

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
- **Las reglas del control viven en `reglas.yaml`**, no en el código: umbrales,
  escaleras de palancas, juicio y frenos. Un ajuste de criterio es un cambio en
  ese archivo, con el dato que lo justifica en el commit.
- **Un cambio a la vez, y se juzga con lecturas reales.** La métrica es la
  tasa de vehículos leídos con formato de placa CR. La confianza que reporta
  la cámara **no** decide nada.
- **Ante una duda, revertir.** Un cambio que no quitó el problema, o que no
  se pudo juzgar, se deshace. Un error de comunicación al escribir suspende el
  servicio y devuelve la cámara a su respaldo.
- **Ni placas ni fotos en disco.** De cada vehículo se guardan solo números
  (tabla `readings`) y el tipo de vehículo que reporta la cámara (`vt`, `w2`,
  `w3`: categoría, para separar motos). En memoria viven dos cosas: el texto de la placa 24 h
  (para detectar lecturas a un carácter de otra) y las miniaturas con el texto leído de las
  últimas 8 pasadas (`Agent.recent`, tarjeta "Últimas placas" del panel; la
  nueva saca a la más vieja y se vacían al reiniciar). No agregar nada que
  escriba texto de placa, recortes, capturas ni eventos crudos. Nada sale a
  servicios externos. El agente (Claude) no abre esas miniaturas ni ese texto.
- **Credenciales solo en `.env`** (600, gitignoreado), nunca en logs, HTML,
  commits ni mensajes.
- Código y comentarios en **español**, sin tildes en los comentarios de
  Python. Los textos del panel sí llevan tildes. Sin dependencias fuera de
  los paquetes Debian `python3-requests python3-yaml python3-numpy
  python3-pil`. Corre en una Raspberry Pi: soluciones simples, sin frameworks.

## Arquitectura

Un solo proceso: `tuner.py run --serve`. Un solo modo de trabajo: el control
continuo. (El modo anterior de pruebas de un día, bloques y experimentos se
retiró el 2026-12-07.)

| Módulo | Qué hace |
|---|---|
| `tuner.py` | CLI y servidor del panel (`PanelHandler`, `start_panel`, `connect_camera`) |
| `reglas.yaml` | Criterio del control: contexto, base, medición, juicio, frenos, pasos y escaleras |
| `anpr_tuner/control.py` | Funciones puras: `context_of`, `assess`, `decide`, `judge`, `prob_better` |
| `anpr_tuner/engine.py` | `Agent`: medir → evaluar → cambiar → juzgar → conservar/revertir; perfiles y respaldo |
| `anpr_tuner/config.py` | `cameras.yaml` (modo, parámetros permitidos, límites) y `.env` |
| `anpr_tuner/isapi.py` | Cliente digest, lista negra de escritura, candado de 401, set_credentials en caliente |
| `anpr_tuner/discovery.py` | Descubrimiento solo lectura, roles por etiqueta, `verify_writes` |
| `anpr_tuner/events.py` | `alertStream` (multipart leído con `raw.read1`, una conexión, reconexión con espera creciente) |
| `anpr_tuner/quality.py` | Métricas de placa, escena y zona del vehículo, diagnósticos, formato CR, zona del carril |
| `anpr_tuner/store.py` | SQLite: readings, steps, changes, configs, stable, state |
| `anpr_tuner/scenes.py` | Utilidades de escena (cambiar, comparar documentos) |
| `anpr_tuner/backups.py` | Respaldos (horario, 6 escenas, video): crear y restaurar |
| `anpr_tuner/report.py` | Panel HTML (estilo aditum-gate), generado en cada request |

### Ciclo del control (`Agent._tick_auto`, cada 15 s)

1. **Contexto** `dia` | `noche` según la imagen (saturación de la foto < 4 =
   infrarrojo). Lo mide cada evento y, sin tránsito, una captura cada 2 min que
   no se guarda. Cambia solo con 2 mediciones seguidas.
2. **Perfil del contexto** (`stable["ctx:<ctx>"]`): la escena y sus valores.
   La primera vez es la escena base de `reglas.yaml` (día `normal`, noche
   `frontlight`) tal como la tiene la cámara; queda también en
   `stable["base:<ctx>"]`. Cada escena guarda su propio juego de ajustes en la
   cámara, así que lo que se cambia de día no toca la noche. `inicio` en
   `reglas.yaml` (de noche el obturador 1/2000) son los valores de arranque de
   la base: el control los puede mover; `fijos` mandan siempre y no se mueven.
   Una base guardada sin esos valores se rehace.
3. **Evaluar** (`control.assess`): últimas lecturas en carril con la config
   actual. Problemas: `quemada`, `oscura` (por el recorte de la placa) y
   `sin_lectura` (tasa baja sin causa visible).
4. **Decidir** (`control.decide`): primer peldaño de la escalera
   `escaleras.<ctx>.<problema>` con un valor nuevo dentro del rango de la
   cámara y de `limits`, y sin veto.
5. **Juzgar** (`control.judge`) con las lecturas posteriores: se conserva (y
   pasa al perfil) o se revierte (y queda vetado unas horas). Todo queda en la
   tabla `steps` (bitácora) y cada escritura en `changes`.
6. **Frenos:** estabilización, espera entre pasos, máximos por hora y día,
   vaivén (congela) y freno general (si con el perfil ajustado se lee peor que
   con la base, vuelve a la base y congela).

### Encender, apagar y red de seguridad

- **Encender** (`POST /api/auto/encender`, `tuner.py auto on`): crea un
  respaldo completo (`backups.create`) y guarda su id en `state.auto`.
- **Apagar**, **detener el proceso**, **suspender** o **error de
  comunicación**: `Agent.to_original` restaura ese respaldo. La cámara queda
  como antes del servicio. Al detener el proceso el interruptor sigue
  encendido: al arrancar se reaplica el perfil.
- Solo el motor escribe. Panel y CLI dejan un pedido en `state`
  (`auto_request`, `backup_request`, `verify_request`) y `tick()` lo ejecuta.
- Riesgo conocido: si la Pi se queda sin energía, la cámara queda con el
  último perfil hasta que vuelva.

### Lecturas

- Una **pasada** = un vehículo. La cámara manda un evento por segundo mientras
  lo ve; eventos a menos de `medicion.pasada_s` cuentan una sola vez, y como
  leída si alguno salió bien (`Agent._on_event`).
- Los vehículos sin placa detectada no traen recorte: no se sabe por la placa
  si estaba quemada. Se mide la zona central baja del vehículo
  (`quality.zone_metrics`); hoy solo se registra (`medicion.usar_zona: false`).
- Toda consulta que mida usa `Store.readings`, que ya filtra `ignored is null`
  (otro carril).

### Entrenamiento (etapa actual)

El agente (Claude) supervisa con `tuner.py auto estado|bitacora` y
`tuner.py simular` (solo números), prueba cambios con
`tuner.py --camera <id> auto probar <rol> <valor>` (mismos límites, juicio y
bitácora que una regla) y deja cada hallazgo en `reglas.yaml`. El agente **no**
ve fotos ni placas. Cuando pasen varios días sin correcciones, el servicio
queda solo.

### Panel

- `127.0.0.1:8090`. Login básico **opcional**: solo si `PANEL_USER`/`PANEL_PASS`
  están definidos en `.env` (vacíos = uso local sin login). Exponerlo por
  RemoteIoT sin definirlos lo deja abierto.
- Solo sirve `/`, `/api/estado`, `/api/placa` (miniatura en memoria de una de
  las últimas pasadas), `/api/captura` (foto del momento para el ajuste
  manual: se pide a la cámara con un cliente propio, como mucho una cada 3 s; con "Ver en vivo", hasta 4 por segundo durante 2 minutos,
  y no se guarda) y `/static/aditum-logo.png`. Nunca `tuner.db`, XML,
  respaldos, el log ni `.env`.
- **Ajuste manual** (botón dentro de la tarjeta "Últimas placas";
  `POST /api/camara/ajustar`, `Agent.set_value`): fija un
  parámetro verificado con los mismos límites que una regla. No se juzga ni se
  revierte solo; queda en el perfil del contexto y en la bitácora (actor
  `manual`). Al aplicar se puede fijar 20 min a 3 h (`auto.hold_until`,
  `hold_ctx`): en ese contexto el control no cambia nada, ni el freno general,
  hasta que venza o se libere (`POST /api/camara/liberar`). Solo con el modo continuo encendido (cámara respaldada).
- Los POST exigen la cabecera `X-Requested-With: anpr-tuner` (protección CSRF).
- Para verlo de forma remota se usa un mapeo TCP **aparte** de RemoteIoT hacia
  el 8090. No tocar el servicio HTTP de RemoteIoT ni el nginx de aditum-gate:
  el self-update de aditum-gate reescribe ese nginx.

### Varias cámaras (entrada y salida)

- Cada cámara es una entrada en `cameras.yaml`, con su prefijo en `.env`, su
  `data/<id>/`, sus perfiles y sus respaldos. El panel muestra una pestaña por
  cámara (`?camara=<id>`) y otra para agregar (`?camara=__nueva`). Máximo 4.
- **Agregar** (`POST /api/camara/agregar`, solo con `run --serve`): una
  consulta a `deviceInfo`; copia modo y límites de la primera cámara, guarda
  `cameras.yaml.bak` y la suma al motor en caliente. Arranca el descubrimiento
  automático (solo lectura).
- **Verificar parámetros** (`/api/camara/verificar`): `discovery.verify_writes`
  con diario en el `tick`. No corre con el modo continuo encendido.
- **Cambiar nombre** cambia solo `location`. El `id` no cambia.
- **Eliminar**: el motor apaga el modo continuo (cámara a su respaldo), la
  quita de `cameras.yaml` y `.env`, y mueve `data/<id>/` a `data/_eliminadas/`.
- Respaldos manuales: crear y restaurar quedan desactivados con el modo
  continuo encendido.

## Operación en la Pi

```bash
cd ~/anpr-tuner
(setsid nohup python3 -I tuner.py run --serve --bind 127.0.0.1 --port 8090 >> data/run.out 2>&1 < /dev/null &)
kill $(pgrep -f "^python3 -I tuner.py run")   # detener (el ^ evita matar el propio shell)
while pgrep -f "^python3 -I tuner.py run" >/dev/null; do sleep 1; done   # esperar: al detenerse restaura las camaras (~30 s c/u)
tail -f data/run.out
python3 -I tuner.py auto estado      # calidad por contexto y perfil
python3 -I tuner.py auto bitacora    # pasos: motivo, cambio, resultado
```

Un cambio en el código o en `reglas.yaml` exige reiniciar el proceso. Con el
supervisor de aditum-gate activo basta detenerlo: lo relanza en 15 s. Para
detenerlo de verdad: `sudo pm2 stop anpr-tuner`. `deploy/anpr-tuner.service`
es la alternativa systemd para una Pi sin aditum-gate (no usar las dos).

## Verificación antes de dar algo por terminado

```bash
python3 -m py_compile tuner.py anpr_tuner/*.py
python3 -m unittest discover -s tests      # sin red; incluye endpoints HTTP del panel
```

Los tests sandboxean `data/` y `.env` en directorios temporales. **Nunca**
probar contra la `data/` ni el `.env` reales.

## Estado contra la cámara real (iDS-2CD7A46G0/P-IZHSY, V5.8.61)

- Dos cámaras: `entrada_principal` (Salida, .20) y `entrada` (.21). Venían con
  el horario de escenas en `disable` y la escena fija `backlight`.
- Verificados (2026-12-03/04): horario y escena, día/noche y su sensibilidad,
  modo de exposición, iris, nivel WDR, nitidez, ganancia, obturador, brillo,
  contraste, HLC y su nivel, supresión de sobreexposición, modo de reducción
  de ruido, modo de luz suplementaria y su regulación, calidad y fps.
- Verificados (2026-12-07): brillo IR haz alto y bajo
  (`highIrLightBrightness`, `lowIrLightBrightness`; solo aparecen con la
  regulación en `manual`), nivel de reducción de ruido general, antiniebla y
  su nivel, nivel de iris automático, modo de iris, saturación, escala de
  grises y demora día/noche. Los que no están en una escalera se pueden probar
  con `auto probar`.
- No verificados: resolución (`500 deviceError`), bitrate (no se aplica, VBR),
  modo WDR (`400`), BLC (se relee `false`). Zoom y enfoque: `zoomFocus`
  responde 403.
- Con el horario `month` activo la cámara rechaza todo cambio de imagen con
  `403 invalidDisplayParameterSwitch`; por eso el control lo desactiva.
- El obturador tiene tope en 1/250 (`limits.exposure_time.maximum: 0.004` en
  `cameras.yaml`) por la velocidad en la aguja. La exposición está en `auto`.
- La exportación `configurationData` responde 400: el respaldo son los XML
  de `backups.py`.
- **`alertStream`:** `EventNotificationAlert` con `eventType` ANPR y hasta 2
  fotos (recorte de placa y `detectionPicture`). Sin placa detectada no llega
  recorte. Latido `videoloss` cada ~10 s. Con `iter_content` los eventos
  llegaban ~5 min tarde; por eso se lee con `raw.read1`.
- **Hora:** la Pi corre en UTC. `tuner.py` fija la zona del proceso desde
  `utc_offset_hours` (`set_local_tz`).
- **Zona del carril:** la cámara reporta `line=1` para todo vehículo. La zona
  válida sale de las líneas de carril del VCA
  (`/ISAPI/Traffic/channels/1/vehicleDetect`, solo GET, cada 30 min) y del
  punto inferior central de `vehicelRect` (así lo escribe la cámara).
  `lane_x` en `cameras.yaml` es la alternativa manual.
- **Diagnóstico sin datos personales:** `raw_events/partes.log` (tipo y tamaño
  de partes no reconocidas) y `raw_events/estructura.log` (nombres de etiquetas
  de los primeros eventos, nunca valores).
- Datos del 4 al 7 de diciembre de 2026 (antes del modo continuo, por
  vehículo): Salida 66 % de día y 54 % de noche; Entrada 82 % y 67 %. Casi
  ninguna placa leída se ve quemada u oscura: el problema dominante es el
  vehículo sin placa detectada.

## Red de cámaras con repetidores

Si las cámaras llegan por Wi‑Fi mediante repetidores Cudy, el procedimiento
(IP fijas, cada repetidor directo al router, contraseña de admin) está en
`docs/red-repetidores-cudy.md`. Es una tarea de red: requiere autorización.

## Pendiente

- Validar `usar_zona` (¿la zona del vehículo predice la placa quemada?) con
  lecturas de noche.
- Zoom, enfoque, región de captura y tamaño de placa: no se ajustan.
