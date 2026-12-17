<h1 align="center">Deck Controller</h1>

<p align="center">
  Usa tu Steam Deck como mando Bluetooth multi-dispositivo, mouse y Wii U GamePad inalámbrico. Sin Decky Loader.
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README.es.md">Español</a> · <a href="#funciones">Funciones</a> · <a href="#modos-de-mando">Modos</a> · <a href="#wii-u-gamepad">GamePad</a> · <a href="#instalación">Instalar</a> · <a href="#desinstalación">Desinstalar</a> · <a href="docs/preview.mp4">Video HD</a>
</p>

<p align="center">
  <a href="docs/preview.mp4">
    <img src="docs/images/preview.gif" alt="Deck Controller Preview" width="100%" />
  </a>
</p>

<br />

## Funciones

### Quick Settings

<img align="right" src="docs/images/quick-settings.png" alt="Integración nativa en Quick Settings" width="285" hspace="24" />

Vive directo en **`⋯` → Quick Settings (⚙)** — navegable 100% con la cruceta y **`A`**, sin Decky Loader.

- **Modo control** — Se conecta automáticamente a tu dispositivo guardado, con estado en vivo y desplazamiento horizontal al enfocar.
- **Cambio multi-dispositivo** — Muestra tus PCs, TVs y dispositivos vinculados directo en Quick Settings cuando tienes más de uno.
- **Portada y anillo de batería** — Activa la portada del juego de PC y el anillo tenue de batería en la pantalla atenuada.
- **Dispositivos y emparejamiento** — Abre un modal nativo para cambiar de dispositivo, emparejar uno nuevo con su modo de mando o consultar la guía.

<br clear="both" />

---

### Modos de mando

Cada dispositivo emparejado recuerda automáticamente su propio modo de mando, así puedes alternar entre PC, Smart TV o teléfono sin volver a emparejar.

| Modo | Ideal para | Movimiento y extras |
|---|---|---|
| **Xbox Elite 2 + Mouse** *(Principal)* | Juegos en PC y control de escritorio | XInput nativo, mouse y scroll con ambos trackpads, 4 botones traseros y giroscopio DSU para Cemu |
| **Xbox Elite 2 (Solo mando)** *(Principal)* | Máxima compatibilidad (PC, TVs, nube, móvil) | Mando Xbox puro con 4 botones traseros — sin mouse ni servidor DSU |
| **DualSense Edge** *(Principal)* | PC, Android y Smart TVs | Giroscopio + acelerómetro (6 ejes) nativos por Bluetooth, 4 botones traseros y panel táctil |
| **DualSense** *(Opcional)* | PC, Android y Smart TVs (diseño estándar) | Giroscopio + acelerómetro (6 ejes) nativos por Bluetooth y panel táctil |
| **Steam Controller** *(Opcional)* | Steam Input y control de escritorio | Giroscopio + acelerómetro (6 ejes) nativos, ambos trackpads y 4 botones traseros |
| **Nintendo Switch Pro** *(Opcional)* | Nintendo Switch, emuladores y PC | Giroscopio + acelerómetro (6 ejes) nativos por Bluetooth (IMU a 200 Hz) |

<sub>¿Cambias de modo en la misma PC con Windows? Ejecuta <code>companion\reset-bt-profile.bat</code> una vez para limpiar la caché Bluetooth HID de Windows antes de volver a emparejar.</sub>

---

### Wii U GamePad

Convierte tu Steam Deck en un **Wii U GamePad** inalámbrico para **Cemu** en Windows — manteniendo la pantalla principal en tu PC/TV mientras la Deck maneja controles, pantalla táctil, movimiento y audio opcional. *(Usa el companion de Windows de abajo — opcional para Modo control normal, requerido para el streaming del GamePad.)*

- **Streaming H.264 de baja latencia** — Captura la ventana separada del GamePad de Cemu con H.264 por hardware (NVENC/QSV/AMF + fallback automático a `libx264` en CPU) y decodifica en la Deck con WebCodecs (y fallback fMP4/MSE).
- **Pantalla táctil y 6 ejes** — Pantalla táctil de la Deck mapeada 1:1 por UDP, más IMU nativo por Bluetooth o servidor DSU integrado (`UDP 26760`).
- **Audio del GamePad y OSD** — Audio opcional por UDP directo a PipeWire en la Deck, barras en pantalla de brillo y volumen, y toque corto en **`⋯`** para alternar **Stream → Anillo → SteamOS**.

---

### Settings → Bluetooth

También integrado en **`STEAM` → Settings → Bluetooth** junto a tus demás dispositivos Bluetooth.

- **UI nativa de SteamOS** — Mismos switches, íconos y foco de navegación que Steam, sin plugins externos.
- **Modal unificado y guía** — Administra dispositivos vinculados, elige modos de mando y compara perfiles sin salir de Gaming Mode.

<p align="center">
  <img src="docs/images/settings-bluetooth.png" alt="Integración en Settings Bluetooth" width="820" />
</p>

---

### Pantalla atenuada automática (AOD)

Se atenúa automáticamente al conectar para ahorrar batería mientras juegas en tu PC o TV.

- **Anillo reactivo de batería** — Aro neón adaptado a tu portada, con ahorro automático (`4W` TDP y GPU a `200 MHz`) y salida limpia al suspender.
- **Portada del juego en PC** — Sincroniza en vivo la portada HD de Windows (Steam, Game Pass, Epic, emuladores).
- **Hint de salida** — Mantén **`⋯`** durante **2 segundos** para salir de Modo control y volver a SteamOS.

<p align="center">
  <img src="docs/images/dimmed-aod.png" alt="Pantalla atenuada con anillo de batería y portada del juego" width="820" />
</p>

<br />

## Instalación

**1. Instala en tu Steam Deck** — entra a **Modo Escritorio**, abre **Konsole** y ejecuta:

```bash
curl -fsSL https://raw.githubusercontent.com/LogicalReality/deck-controller/main/install.sh | bash
```

<sub>Requiere contraseña en SteamOS (ejecuta <code>passwd</code> en Konsole si nunca la configuraste). Sobrevive a las actualizaciones de SteamOS. Al terminar vuelve a <strong>Gaming Mode</strong>.</sub>

<br />

**2. Empareja una sola vez**

- Abre **`⋯` → Quick Settings (⚙) → Dispositivos y emparejamiento** y elige el modo de mando (por ejemplo, **Xbox Elite 2 + Mouse** o **DualSense Edge**).
- En tu PC, TV o teléfono, abre los ajustes de Bluetooth y empareja el mando **`Steam Deck (...)`**.

<br />

**3. Juega**

- Activa **`Modo control`** — se conecta automático y atenúa la pantalla.
- Mantén **`⋯`** durante **2 segundos** cuando quieras salir.

<br />

**Opcional — Companions para Windows** (PowerShell, Python 3.10+):

```powershell
git clone https://github.com/LogicalReality/deck-controller.git
cd deck-controller

# Companion de Wii U GamePad para Cemu (stream H.264, táctil, audio y diagnóstico Bluetooth)
powershell -ExecutionPolicy Bypass -File .\companion\install-windows.ps1

# Portadas de juegos de PC en la pantalla atenuada (sin paquetes externos)
powershell -ExecutionPolicy Bypass -File .\windows\install-cover-sync.ps1
```

<br />

## Instalar con un LLM

Copia y pega este prompt en Claude Code, Cursor, Antigravity, Codex o tu agente favorito:

```text
Instala Deck Controller desde https://github.com/LogicalReality/deck-controller en mi Steam Deck (sin Decky Loader).

1. Conéctate a mi Steam Deck por SSH (pídeme la IP y contraseña si las necesitas) o guíame para ejecutar en Konsole (Modo Escritorio):
   curl -fsSL https://raw.githubusercontent.com/LogicalReality/deck-controller/main/install.sh | bash
2. Verifica que `deck-controller.service` quede activo y que la integración nativa en Quick Settings y Settings → Bluetooth esté instalada.
3. Pregúntame si también quiero el companion de Wii U GamePad para Cemu (`companion/install-windows.ps1`) o las portadas de juegos de PC (`windows/install-cover-sync.ps1`) en mi PC con Windows.
4. Guíame para emparejar un modo de mando (Xbox Elite 2 + Mouse, DualSense Edge, etc.) en mi dispositivo y confirma que Modo control funcione.
```

<br />

## Desinstalación

**Steam Deck** — entra a **Modo Escritorio**, abre **Konsole** y ejecuta:

```bash
curl -fsSL https://raw.githubusercontent.com/LogicalReality/deck-controller/main/uninstall.sh | bash
```

Apaga Modo control, regresa el Bluetooth y la energía del Steam Deck a la normalidad y borra todo lo que agregó el instalador:

- El daemon en `/var/lib/deck-controller`
- La regla de sudoers `/etc/sudoers.d/zz-deck-controller` y su entrada en la lista que SteamOS conserva al actualizarse (`/etc/atomic-update.conf.d/deck-controller.conf`)
- El servicio de usuario `deck-controller.service`, la app de Modo Escritorio y su acceso directo (`~/.local/share/deck-controller`, `~/.local/bin/deck-controller`)

Vuelve a **Gaming Mode** (o reinicia) y las opciones de Deck Controller desaparecen de Quick Settings y de Settings → Bluetooth.

Dos cosas se quedan a propósito. Bórralas tú si quieres dejar el Deck completamente limpio:

```bash
# Dispositivos vinculados, ajustes y el log del servicio
rm -rf ~/.config/deck-controller
# Marca de depuración CEF local de Steam: solo si ninguna otra herramienta (como Decky Loader) la necesita
rm -f ~/.steam/steam/.cef-enable-remote-debugging ~/.local/share/Steam/.cef-enable-remote-debugging
```

Si tu PC sigue apareciendo en **`STEAM` → Settings → Bluetooth**, selecciónala y elige **Olvidar**.

<br />

**Windows**

1. Ve a **Configuración → Bluetooth y dispositivos → Dispositivos**, abre el menú `⋯` de `Steam Deck (...)` y elige **Quitar dispositivo**.
2. Si instalaste las herramientas opcionales de Windows, ejecuta sus desinstaladores desde la carpeta `deck-controller` que clonaste:

```powershell
# Quitar el companion de Wii U GamePad para Cemu (.venv, reglas de firewall, accesos directos)
powershell -ExecutionPolicy Bypass -File .\companion\uninstall-windows.ps1

# Quitar la sincronización de portadas de PC (tarea programada y %LOCALAPPDATA%\DeckController)
powershell -ExecutionPolicy Bypass -File .\windows\uninstall-cover-sync.ps1
```

<br />

---

<p align="center">
  <sub>Licencia MIT · Fork de <a href="https://github.com/yeguacelestial/deck-controller">yeguacelestial/deck-controller</a> · Basado en <a href="https://github.com/jmedina21/deck-as-controller">deck-as-controller</a> y <a href="https://github.com/atar-axis/xpadneo">xpadneo</a></sub>
</p>
