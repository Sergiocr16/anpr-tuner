# anpr-tuner

Servicio que mantiene afinada la imagen de cámaras **Hikvision ANPR** para leer
más placas. Corre siempre en una Raspberry Pi junto a la cámara: mide cada
vehículo que pasa y, cuando la placa se ve mal (quemada, oscura) o deja de
leerse, corrige exposición, luz infrarroja o escena, y comprueba con los
vehículos siguientes si el cambio sirvió.

- Habla directo con la cámara por **ISAPI** (su interfaz web local). No
  depende de ningún otro sistema.
- Reacciona a la luz real, no a la hora: clima, sol directo sobre la placa o
  reflejo del infrarrojo.
- Funciona con **reglas** escritas en [`reglas.yaml`](reglas.yaml). No usa
  inteligencia artificial para decidir.
- **No guarda placas ni fotos.** Solo configuraciones, números de calidad y la
  bitácora de cambios.

> Repositorio privado. Las credenciales nunca se versionan: ver
> [Datos y privacidad](#datos-y-privacidad).

## Cómo funciona

1. **Día o noche según la imagen.** Si la foto no tiene color, la cámara está
   en infrarrojo: es de noche.
2. **Escena base.** De día usa la escena `normal`; de noche, `frontlight`. A
   partir de ahí ajusta. Cada contexto guarda su propio perfil.
3. **Mide cada vehículo.** Del recorte de la placa saca brillo, zonas quemadas
   y contraste, y anota si la cámara leyó una placa con formato válido. La
   cámara manda un evento por segundo mientras ve el mismo carro: cuenta una
   sola vez.
4. **Actúa solo si el problema se repite.** Por ejemplo, 4 de las últimas 6
   placas quemadas. Mueve una sola palanca, un paso:

   | Problema | De noche | De día |
   |---|---|---|
   | Placa quemada | luz IR −, obturador más rápido, ganancia −, otra escena | obturador más rápido, ganancia −, otra escena |
   | Placa oscura | luz IR +, ganancia +, obturador más lento, otra escena | obturador más lento, ganancia +, otra escena |
   | Lectura baja sin causa visible | otra escena | otra escena |

5. **Juzga el cambio** con los vehículos siguientes. Lo conserva si el
   problema bajó y no se lee peor. Si no, lo deshace y no lo repite por unas
   horas. Ante la duda, revierte.
6. **Frenos.** Máximo de cambios por hora y por día, pausa si empieza a ir y
   venir, y vuelta a la escena base si con los ajustes se lee peor que con ella.

El obturador nunca pasa de 1/250 (`limits` en `cameras.yaml`): más lento, la
placa sale movida en la aguja.

## Seguridad

La cámara puede abrir la barrera por sí misma, así que el código bloquea
**siempre** cualquier escritura sobre:

- relé y salidas de alarma, linkage, eventos y barrera;
- listas de placas;
- usuarios, red, hora;
- firmware, reinicio y reset de fábrica.

Solo escribe en rutas que el descubrimiento verificó. Con dos rechazos de
contraseña seguidos se detiene para no bloquear el usuario de la cámara.

**Red de seguridad:** al encender el modo continuo se respalda la cámara
completa (horario y las 6 escenas). Al apagarlo, al detener el servicio o ante
un error de comunicación, la cámara vuelve a ese respaldo. Si la Pi se queda
sin energía de golpe, la cámara queda con el último ajuste hasta que vuelva.

## Red de cámaras con repetidores Wi‑Fi

Si las cámaras llegan por repetidores Cudy, seguir
[`docs/red-repetidores-cudy.md`](docs/red-repetidores-cudy.md): IP fijas fuera
del DHCP, cada repetidor conectado directo al router (nunca encadenado) y
contraseña de administrador cambiada.

## Instalación

Requisitos: Raspberry Pi OS / Debian con Python ≥ 3.11 y, en la misma red, la
cámara con ISAPI habilitado.

```bash
sudo apt install -y python3-requests python3-yaml python3-numpy python3-pil
git clone <url-del-repo-privado> ~/anpr-tuner && cd ~/anpr-tuner
cp .env.example .env && chmod 600 .env        # PANEL_USER / PANEL_PASS opcionales
cp cameras.example.yaml cameras.yaml          # id, nombre, límites
python3 -m unittest discover -s tests         # pruebas sin red
```

Las credenciales de la cámara se pueden dejar vacías en `.env`: se cargan
desde el panel (tarjeta "Conexión con la cámara").

## Uso

```bash
cd ~/anpr-tuner
(setsid nohup python3 -I tuner.py run --serve --bind 127.0.0.1 --port 8090 >> data/run.out 2>&1 < /dev/null &)
```

Abrir `http://127.0.0.1:8090/` en la Pi:

1. **Conexión:** IP, usuario y contraseña de la cámara. Se prueba con una sola
   consulta.
2. **Verificar parámetros:** el servicio cambia cada parámetro a un valor
   vecino, lo relee y lo devuelve (unos minutos). Solo usa los que pasan.
3. **Encender modo continuo.** Desde ahí trabaja solo. El panel muestra, por
   día y noche, cuántas placas se leen, los ajustes actuales frente a la base
   y la **bitácora de cambios**: qué cambió, por qué y si se conservó.

Para detenerlo:

```bash
kill $(pgrep -f "^python3 -I tuner.py run")
while pgrep -f "^python3 -I tuner.py run" >/dev/null; do sleep 1; done   # espera a que restaure las cámaras
```

### Comandos

| Comando | Qué hace |
|---|---|
| `tuner.py run --serve` | El servicio, con el panel |
| `tuner.py auto on` / `off` | Enciende o apaga el modo continuo (lo ejecuta el servicio) |
| `tuner.py auto estado` | Lectura por contexto, perfil actual y cambio en evaluación |
| `tuner.py auto bitacora` | Últimos cambios, con motivo y resultado |
| `tuner.py --camera <id> auto probar <rol> <valor>` | Prueba un cambio a mano con el mismo juicio que una regla |
| `tuner.py simular` | Solo lectura: cuándo habrían actuado las reglas sobre lo ya medido |
| `tuner.py check` / `discover` / `verify-writes` | Conexión, descubrimiento y verificación de parámetros |
| `tuner.py respaldo lista\|crear\|restaurar\|borrar` | Respaldos manuales de la cámara |
| `tuner.py resume` / `unlock` | Levanta una suspensión / quita el candado de contraseña |
| `tuner.py rollback` | Emergencia, con el servicio detenido: cámara al respaldo y modo apagado |

### Ajuste manual

En el panel, tarjeta "Ajuste manual": fijar a mano cualquier parámetro
verificado (escena, obturador, ganancia, luz IR…). Respeta los mismos límites
que las reglas, queda en la bitácora y en el perfil del contexto actual. Solo
con el modo continuo encendido, para que la cámara esté respaldada.

### Ajustar el criterio

Todo lo que el servicio decide sale de [`reglas.yaml`](reglas.yaml): umbrales
de placa quemada y oscura, cuántas lecturas hacen falta, el orden de las
palancas, el tamaño de cada paso y los frenos. Después de editarlo, correr
`tuner.py simular` y reiniciar el servicio.

### Varias cámaras

Cada cámara tiene su pestaña, sus perfiles y sus respaldos. Se agregan desde
la pestaña "+ Agregar cámara" (máximo 4).

### Acceso remoto

El panel escucha solo en la Pi. Para verlo desde afuera, agregá en RemoteIoT
un mapeo **TCP** hacia `127.0.0.1:8090`, aparte de cualquier otro servicio
del equipo. **Antes, definí `PANEL_USER` y `PANEL_PASS`** en `.env`: sin ellos
el panel queda abierto a cualquiera con el enlace. Va sin cifrar.

### Con aditum-gate (arranque y actualización automáticos)

aditum-gate trae un proceso PM2 `anpr-tuner` que mantiene corriendo este
servicio mientras **ANPR esté activo** en su configuración, también después
de un reinicio de la Pi. Si ANPR se apaga, lo detiene y las cámaras vuelven a
su respaldo. Su actualización automática (cada 15 min) clona este repo al
lado de aditum-gate si falta y lo mantiene al día con `main`: corre los tests
y, si fallan, se queda con la versión anterior.

- El token de GitHub del equipo debe poder leer también este repo.
- Una Pi con cambios locales o en otra rama no se actualiza sola.
- **Abrir el panel:** en el `/admin` de aditum-gate, vista de Salud, "Abrir
  panel del afinador ANPR" (o directo `http://<ip-de-la-pi>/admin/afinador/`).
  Usa el mismo login del `/admin`; no hace falta entrar a la Pi.
- En una Pi nueva el supervisor crea `cameras.yaml` desde la plantilla. La
  primera cámara se configura en el panel (IP, usuario y contraseña, que van
  a `.env`), y las demás con "+ Agregar cámara".

### Sin aditum-gate (requiere sudo)

```bash
sudo cp deploy/anpr-tuner.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now anpr-tuner
```

## Datos y privacidad

| Qué | Dónde | En git |
|---|---|---|
| Credenciales de la cámara y del panel | `.env` (permisos 600) | No |
| Configuración de la instalación | `cameras.yaml` | No (se versiona `cameras.example.yaml`) |
| Reglas del control | `reglas.yaml` | Sí |
| Base (números y bitácora), log y respaldos de la cámara | `data/` (permisos 700) | No |

**No se guardan placas ni fotos en disco.** De cada vehículo quedan solo
números (brillo, contraste, si se leyó) durante 14 días. En memoria, el panel
muestra las miniaturas y el texto leído de las últimas 8 pasadas para ver si la imagen mejora:
cada vehículo nuevo saca al más viejo y al reiniciar se vacían. El texto de la
placa se usa en memoria para detectar lecturas con un carácter equivocado y
nunca se escribe. Nada se envía a servicios externos.

El panel pide usuario y contraseña solo si se definen en `.env`. Solo publica
la página; nunca la base, los XML de la cámara, los respaldos ni el log.

## Estructura

Ver [`CLAUDE.md`](CLAUDE.md): módulos, ciclo del control, reglas del proyecto
y estado contra la cámara real.
