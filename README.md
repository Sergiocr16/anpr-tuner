# anpr-tuner

Optimización autónoma de la imagen de cámaras **Hikvision ANPR** para
maximizar la lectura **correcta** de placas. Habla directo con la cámara por
**ISAPI** (la interfaz de su portal web local). No depende de otros sistemas.

Ciclo por cámara y por ventana horaria:

```
OBSERVAR → MEDIR → MODIFICAR (1 parámetro) → RECOPILAR MUESTRAS → COMPARAR → CONSERVAR / REVERTIR
```

## Seguridad (no negociable, en el código)

- **Escritura solo a rutas verificadas**: un parámetro existe para el motor solo
  si la cámara lo devuelve en sus documentos **y** declara su rango/opciones en
  sus capacidades, **y** pasó la prueba de cambiar→releer→restaurar→releer.
- **Lista negra fija** (`isapi.FORBIDDEN_WRITE`): relé y salidas de alarma, listas
  de placas, barrera, linkage, eventos, usuarios, red, hora/NTP, firmware,
  reinicio, reset de fábrica. Se bloquea aunque alguien la registre por error.
- **Dos `401` seguidos ⇒ candado en disco** (Hikvision bloquea el usuario tras
  intentos fallidos). Se levanta con `tuner.py unlock` tras revisar `.env`.
- Error de comunicación al escribir ⇒ **suspende** y restaura la última
  configuración estable. Se reanuda con `tuner.py resume`.
- Respaldo de cada documento antes de cada cambio (`data/<cam>/docs/`) y
  respaldo completo exportable de la cámara en el descubrimiento.
- Credenciales solo en `.env` (permisos 600, fuera de git). Placas e imágenes
  solo en `data/` (permisos 700, fuera de git). Nada sale a servicios externos.

## Instalación

```bash
git clone <repo> anpr-tuner && cd anpr-tuner
cp .env.example .env && chmod 600 .env        # credenciales por cámara
cp cameras.example.yaml cameras.yaml          # cámaras, ventanas, modo, límites
python3 -m unittest discover -s tests         # pruebas sin red
```

Dependencias (paquetes Debian): `python3-requests python3-yaml python3-numpy python3-pil`.

## Puesta en marcha

```bash
python3 -I tuner.py check            # credenciales + modelo/firmware (1 GET)
python3 -I tuner.py discover         # solo lectura: capacidades, respaldo, parámetros
python3 -I tuner.py verify-writes    # prueba escribir y restaurar cada parámetro
python3 -I tuner.py run --hours 3    # o --until 21:00, o como servicio (deploy/)
python3 -I tuner.py serve            # solo el panel: http://127.0.0.1:8090/
python3 -I tuner.py run --serve      # motor + panel en un solo proceso
```

`discover` deja en `data/<cam>/discovery/<fecha>/` cada documento XML crudo, el
`summary.json` (modelo, firmware, qué rutas responden) y el respaldo
`configurationData.bin` (importable desde la web de la cámara).
`data/<cam>/verified_params.json` lista los parámetros reales con su rol
(`exposure_time`, `gain`, `zoom`, …). Si un rol falta o es incorrecto, se puede
fijar con `"role_override"` en ese archivo.

## Pruebas desde el panel

El panel pide la **IP de la cámara, el usuario y la contraseña** y prueba la
conexión con una sola consulta antes de guardarlos en `.env`. Una consulta
fallida no consume más intentos. Después corre una **prueba de 24 h**
(`session_hours`) que recorre todos los bloques del día:

| Bloque | Horario | Luz |
|---|---|---|
| amanecer | 05:00–06:30 | infrarrojo → color |
| manana_temprano | 06:30–08:30 | sol bajo |
| manana | 08:30–10:30 | día |
| mediodia | 10:30–13:00 | sol alto, reflejos |
| tarde | 13:00–15:30 | día |
| tarde_baja | 15:30–17:00 | sol lateral, contraluz |
| atardecer | 17:00–18:30 | color → infrarrojo |
| noche | 18:30–21:00 | infrarrojo + faros |
| madrugada | 21:00–05:00 | infrarrojo, poco tránsito |

Cada prueba queda como Día 1, Día 2, …. La siguiente prueba parte de la mejor
configuración que encontró la anterior en cada bloque. Sin prueba activa la
cámara vuelve a su configuración inicial y el motor solo observa.

## Modos (`operating_mode`)

| Modo | Qué hace |
|---|---|
| `observation` | Solo mide. No escribe nada. |
| `supervised` | Propone un experimento y espera `tuner.py approve` / `reject`. |
| `commissioning` | Puesta en marcha: experimenta y revierte solo dentro de las ventanas. |
| `production` | Aplica el horario congelado por `finalize`. Sin experimentos. |

Fuera de las ventanas la cámara vuelve a la configuración inicial
(`__default__`) hasta que una persona ejecute `tuner.py finalize`.

## Cómo decide

- **Métrica principal**: tasa de lecturas con formato de placa válido de Costa
  Rica, que es evidencia débil. Con validaciones suficientes (≥10 por lado,
  mediante `known_plates` o `tuner.py validate <id> correct|wrong`) usa la
  **precisión real**. La confianza que reporta la cámara no se usa para decidir.
- Línea base y experimento se comparan en la **misma ventana e iluminación**
  (día/color, noche/IR, luz intensa, baja luz, amanecer y atardecer). Si la
  iluminación cambia durante la prueba, el resultado es **inconcluso**.
- **Se conserva** si la mejora es significativa (z ≥ 1,28), o si la tasa es
  igual y la calidad de placa (tamaño, nitidez, exposición, ruido) mejora ≥ 0,05.
- **Se revierte** si empeora de forma significativa, si la tasa cae más de
  `auto_rollback_drop` tras 10 vehículos, o si tras un cambio óptico dejan de
  llegar eventos (posible pérdida de detección).
- La elección del siguiente parámetro sale de los diagnósticos A–F de las
  capturas recientes. Ejemplos: placa pequeña → zoom; desenfoque por movimiento
  → obturación más rápida; subexposición → ganancia o brillo. Las
  combinaciones ya probadas no se repiten.
- **Ranking**: por ventana e iluminación, la cota inferior de Wilson define
  mejor, segunda y respaldo. Confianza **alta** solo con ≥2 días y ≥2× la
  muestra mínima.

## Panel (`data/index.html`)

Se publica con `serve` o `run --serve` en `127.0.0.1:8090`. Por defecto queda
solo dentro de la Pi y siempre pide `PANEL_USER`/`PANEL_PASS` de `.env`. Solo
publica el HTML y las imágenes, nunca la base, los XML, el respaldo ni el log.
Para verlo de forma remota, crear en RemoteIoT un servicio HTTP hacia el puerto
8090 de la Pi (el túnel llega como 127.0.0.1). Para verlo en la LAN, usar
`--bind 0.0.0.0`. Es HTTP sin TLS: no usar `0.0.0.0` en redes compartidas.

Muestra estado, imagen actual, horario recomendado y configuraciones mejor,
segunda y respaldo con su Δ frente a la inicial. Incluye las 3 mejores
lecturas por franja con su motivo, el rendimiento por hora, los experimentos
con fotos antes y después, la configuración vigente, las últimas capturas
con su diagnóstico, el historial de cambios y los **problemas físicos** que no
se corrigen por configuración.

## Paso a producción

`tuner.py finalize` (pide escribir `FINALIZAR`) congela la configuración
estable de cada ventana en `data/<cam>/production_schedule.json`. En modo
`production` el motor la aplica al entrar en cada ventana. Para volver a
afinar: borrar el estado `frozen` (modo `commissioning`) o cambiar el modo en
`cameras.yaml`.

## Pendiente de verificar contra la cámara real

Todavía no se ha corrido contra el equipo. Estas partes se confirman en
`discover` y con los primeros eventos guardados en `data/<cam>/raw_events/`:

- Formato de `alertStream` y de las imágenes del evento ANPR en este firmware.
- Rutas de zoom y enfoque motorizados (se sondean `PTZCtrl/.../zoomFocus` y
  `Image/.../focusConfiguration`, y solo se usan si responden con rango).
- Región de captura ANPR, dirección del carril y tamaño de placa: el motor
  actual ajusta **parámetros escalares**. Las regiones (polígonos) se agregan
  cuando se conozca el XML real de esta cámara.
