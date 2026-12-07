# Red de cámaras con repetidores Cudy

Procedimiento para dejar estable la red cuando las cámaras ANPR llegan por Wi‑Fi
mediante repetidores **Cudy RE3600** (firmware 2.3.x, LuCI de Cudy).
Se aplicó en FlexiPark el 2026‑12‑07. Hay que repetirlo en cualquier condominio
con el mismo montaje.

> Este procedimiento cambia la **red**, no el afinador. Según CLAUDE.md, los
> cambios de red y los reinicios se hacen solo como tarea aparte y **con
> autorización explícita** del responsable del sitio. No toques credenciales,
> red ni firmware de las cámaras sin esa autorización.

## Síntomas que lo motivaron

- Las dos cámaras se caían juntas más o menos **cada 2 horas** y volvían al
  reconectar o reiniciar el Cudy. El router principal seguía arriba.
- Una cámara tenía la **misma IP que un Cudy**, que se la había dado el DHCP.
  El afinador terminó hablando con el panel del Cudy como si fuera la cámara.
- Las dos cámaras respondían con la **misma MAC**, la del Cudy. Los repetidores
  hacen MAC‑NAT, así que todo lo que está detrás de un Cudy aparece con la MAC
  del Cudy.

Causas:
1. Los Cudy y las cámaras tomaban IP por **DHCP**. El Deco presta la IP por 120
   min, y cuando falla la renovación se cae el repetidor junto con las cámaras
   que tiene detrás.
2. Los Cudy estaban **encadenados**: Deco → Cudy 1 → Cudy 2. Si se caía el
   primero, se caían los dos.

## Diseño final

```
Deco "FlexiPark Caseta" (192.168.68.1, /22, DHCP desde .100)
 ├─ Wi‑Fi 2.4 GHz ─ Cudy 1  192.168.68.10 fija ─ cable ─ cámara Entrada 192.168.68.21 fija
 └─ Wi‑Fi 2.4 GHz ─ Cudy 2  192.168.68.11 fija ─ cable ─ cámara Salida  192.168.68.20 fija
```

Reglas:
- **Todo con IP fija y fuera del rango DHCP** del router. En el Deco el rango
  empieza en .100, así que se usan .10/.11 para los Cudy y .20/.21 para las
  cámaras.
- **Cada Cudy se conecta directo al router**, nunca a otro Cudy.
- Banda de enlace: **2.4 GHz**, por decisión del sitio. Antes de elegir, revisa
  la señal desde el propio Cudy: lo que funcionó fue mejor que −60 dBm.
- **Cambia la contraseña de administrador** de cada Cudy (de fábrica es
  `12345678`) y guárdala solo en `.env` como `CUDY_ADMIN_PASS`.

## Procedimiento

### 0. Antes de empezar
- Pide permiso para cada reinicio: cada uno corta 1–2 min la cámara que está
  detrás de ese Cudy.
- Si cambias la red a la que se conecta un Cudy, ten a alguien **cerca de la
  caseta**. Con una clave mala el Cudy queda inaccesible por la red. Para
  recuperarlo hay que conectarse a su Wi‑Fi propio o, como último recurso,
  resetearlo.
- Para ver cada caída y recuperación deja corriendo el vigilante
  `data/red/vigilar.sh`, que escribe en `data/red/enlace.log`. Primero ajusta en
  el script la lista `nombre=IP`.

### 1. Encontrar los Cudy
- `ping` **no basta**. El Cudy que está detrás de otro no responde ping, pero sí
  HTTP. Barre el /22 buscando el panel:
  ```bash
  for n in 68 69 70 71; do for h in $(seq 1 254); do
    ( t=$(curl -s -m2 http://192.168.$n.$h/cgi-bin/luci | grep -oE '<title>[^<]*');
      [ -n "$t" ] && echo "192.168.$n.$h $t" ) & done; wait; done
  ```
  Los Cudy aparecen con `<title>RE3600`.
- Con `ip neigh` ves las MAC. Las de Cudy empiezan por `d4:0d:ab`. Las IP que
  comparten la MAC de un Cudy están detrás de ese Cudy.
- Para saber qué red Wi‑Fi emite cada Cudy, mira las redes que ve la Pi con
  `nmcli dev wifi list`. Los Cudy le agregan `-EXT2G`/`-EXT5G` al nombre de la
  red que repiten. Si ves un nombre con `-EXT2G-EXT2G`, ese Cudy está encadenado.

### 2. Entrar al panel (LuCI de Cudy)
- Usuario `admin`. Prueba la contraseña **una sola vez** y no adivines.
- El login no manda la clave en texto plano:
  1. Haz `GET /cgi-bin/luci`. Responde 403 con el formulario, que trae los
     campos ocultos `_csrf`, `token` y `salt`.
  2. Calcula `luci_password = sha256( sha256(clave + salt) + token )` en hex.
  3. Haz `POST /cgi-bin/luci/` con `_csrf, token, salt, zonename, timeclock,
     luci_username=admin, luci_password`. Si la clave es buena, responde 302 con
     la cookie `sysauth`.
- Usa la misma sesión (cookie jar) para todas las peticiones siguientes.
  curl con un cookie file no reutilizó la sesión; en Python con `urllib` y
  `CookieJar` sí funcionó.
- Páginas útiles **solo de lectura**:
  - `admin/network/lan/status`: IP actual.
  - `admin/network/lan/config`: modo DHCP o estático.
  - `admin/network/wireless/wds/data`: JSON con la red a la que está conectado
    (`ssid`, `bssid`, `wds:"success"`).
  - `admin/system/autoreboot`: reinicio programado.
  - `admin/network/wifi_schedule`: horario del Wi‑Fi.
- **No abras con GET** `admin/system/reboot/apply` (reinicia) ni
  `admin/system/reset` (restablece de fábrica).

### 3. IP fija en el Cudy
- Guarda primero la página `lan/config` actual como respaldo en
  `data/red/cudyN-lan-antes.html`.
- Haz `POST admin/network/lan/config` en multipart con estos campos:
  ```
  token=<del formulario>  timeclock=<epoch>  cbi.submit=1
  cbi.cbe.network.wan.static=1  cbid.network.wan.static=1
  cbid.network.wan.ipaddr=192.168.68.10
  cbid.network.wan.netmask=255.255.252.0     (un solo valor; el select queda en "custom")
  cbid.network.wan.gateway=192.168.68.1
  cbid.network.wan.dns1=192.168.68.1  cbid.network.wan.dns2=
  cbid.network.wan.mtu=1500  cbi.apply=
  ```
- La respuesta es **302 a `admin/system/reboot`**: el cambio queda guardado, pero
  **solo entra en efecto al reiniciar**. Verifica que `admin/changes` devuelva `[]`.
- Con autorización, haz `GET admin/system/reboot/apply`. El Cudy vuelve en unos
  90 s ya con la IP nueva.

### 4. Conectar cada Cudy directo al router
1. Lanza el escaneo con `POST admin/network/wireless/wds/doscan` (`token`).
   Espera unos 25 s y lee `GET admin/network/wireless/wds/scan?embedded=&nomodal=&mode=re`.
   Busca la red del router y anota su BSSID, canal y señal.
2. El botón *Connect* de esa red apunta a
   `admin/network/wireless/wds/join?ssid=<ssid>&bssid=<bssid>&encryption=psk2%2baes&iface=wlan00&mode=re`.
   Abre esa URL con GET para sacar el `token` y el SSID **exacto**. En FlexiPark
   el SSID del Deco termina en un espacio: `"FlexiPark Caseta "`.
3. Haz `POST` a esa misma URL en multipart con:
   ```
   token  timeclock  cbi.submit=1
   cbid.wireless.wds01.device=radio0      (radio0 = 2.4 GHz)
   cbid.wireless.wds01.ssid=<ssid exacto>
   cbid.wireless.wds01.key=<clave Wi‑Fi del router>
   cbid.wireless.wds01.encryption=psk2+aes
   cbi.apply=
   ```
   Pasa la clave por una variable de entorno y no la escribas en archivos ni en
   logs. La respuesta muestra "Waiting for changes to be applied..." y la
   página **incluye en claro la clave del Wi‑Fi propio del Cudy**: no la
   guardes.
4. El Cudy se va unos 40 s. Al volver, `wds/data` debe mostrar el `bssid` del
   router. `ip neigh` debe mostrar que la cámara de ese Cudy ahora tiene la MAC
   **de su propio Cudy**.

### 5. Cambiar la contraseña de administrador
- `GET admin/system/password` trae `cbid.luci._pass.user` y un `salt` para cada
  campo `pw1` (actual), `pw2` (nueva) y `pw3` (confirmación).
- Haz `POST` con `token, timeclock, cbi.submit=1, cbid.luci._pass.user` y, para
  cada `pwN`, tres campos: `cbid.luci._pass.pwN=<clave>`,
  `cbid.luci._pass.pwN.salt=<salt>` y `cbid.luci._pass.pwN.sha=sha256(clave+salt)`.
  Termina con `cbi.apply=`. La clave nueva debe tener 8–64 caracteres.
- Para verificar, entra con la clave nueva en una sesión limpia.
- Guárdala en `.env`, que tiene permisos 600 y está en `.gitignore`.

### 6. IP fija en las cámaras
- Se hace por ISAPI, con `PUT /ISAPI/System/Network/interfaces/1/ipAddress`.
  Antes de cambiar nada guarda el XML original en `data/red/`.
- La cámara responde "Reboot Required". Con autorización, reiníciala.
- Si una cámara está tapada por un conflicto de IPv4, todavía se puede llegar a
  ella por IPv6 link‑local EUI‑64: `curl --digest -g "http://[fe80::…%25eth0]/ISAPI/…"`.
- Después actualiza la IP en el panel del afinador o en `.env`
  (`CAM_<ID>_HOST`).

### 7. Verificación final
- Las 4 IP responden y `enlace.log` registra la recuperación.
- `wds/data` de cada Cudy muestra el BSSID del router, no el de otro Cudy.
- Cada cámara aparece con la MAC de su propio Cudy.
- El afinador reconecta solo. En `data/run.out` debe aparecer
  `alertStream conectado` para cada cámara.
- Durante las siguientes horas revisa `enlace.log`: no debería haber caídas
  cada ~2 h.

## Pendiente de confirmar en FlexiPark
- Que las caídas cada ~2 h se acabaron con este cambio. Para eso se deja el
  vigilante corriendo.
- Opcional: cambiar la clave del Wi‑Fi propio de cada Cudy. Hoy es la misma que
  la del Deco.
