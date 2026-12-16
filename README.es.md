<h1 align="center">Deck Controller</h1>

<p align="center">
  Usa tu Steam Deck como control Xbox Bluetooth nativo y mouse para Windows. Sin Decky Loader.
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README.es.md">Español</a> · <a href="#funciones">Funciones</a> · <a href="#instalación">Instalar</a> · <a href="#instalar-con-un-llm">Instalar con IA</a> · <a href="#desinstalación">Desinstalar</a> · <a href="#contribuir">Contribuir</a> · <a href="docs/preview.mp4">Video HD</a>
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

- **Controller mode** — Conecta a Windows como control Xbox y mouse con ambos trackpads, con estado en vivo.
- **Dimmed game cover** — Activa la portada del juego de PC en la pantalla atenuada.
- **Dimmed battery display** — Muestra un anillo tenue de batería en lugar de apagar la pantalla.
- **Pair new device** — Abre un modal nativo para elegir una PC vinculada o emparejar como `Steam Deck Controller`.

<br clear="both" />

---

### Settings → Bluetooth

También integrado en **`STEAM` → Settings → Bluetooth** junto a tus demás dispositivos Bluetooth.

- **UI nativa de SteamOS** — Mismos switches, íconos y foco de navegación que Steam, sin plugins externos.
- **Descripciones y estado en vivo** — Explica cada opción y muestra el PC conectado actualmente.
- **Los 31 idiomas de SteamOS** — Sigue automáticamente el idioma de tu Steam Deck (incluyendo RTL).

<p align="center">
  <img src="docs/images/settings-bluetooth.png" alt="Integración en Settings Bluetooth" width="820" />
</p>

---

### Pantalla atenuada automática (AOD)

Se atenúa automáticamente al conectar para ahorrar batería mientras juegas en tu PC.

- **Anillo reactivo de batería** — Aro neon adaptado a tu portada, con ahorro automático (`4W` TDP y GPU a `200 MHz`).
- **Portada del juego en PC** — Sincroniza en vivo la portada HD de Windows (Steam, Game Pass, Epic, emuladores).
- **Hint de salida** — Mantén **`⋯`** durante **2 segundos** para salir de Modo control y volver a SteamOS.

<p align="center">
  <img src="docs/images/dimmed-aod.png" alt="Pantalla atenuada con anillo de batería y portada del juego" width="820" />
</p>

<br />

## Instalación

**1. Instala en tu Steam Deck** — entra a **Modo Escritorio**, abre **Konsole** y ejecuta:

```bash
curl -fsSL https://raw.githubusercontent.com/yeguacelestial/deck-controller/main/install.sh | bash
```

<sub>Requiere contraseña en SteamOS (ejecuta <code>passwd</code> en Konsole si nunca la configuraste). Al terminar vuelve a <strong>Gaming Mode</strong>.</sub>

<br />

**2. Empareja una sola vez**

- Abre **`⋯` → Quick Settings (⚙) → Emparejar dispositivo**.
- En Windows, ve a **Bluetooth y dispositivos → Agregar dispositivo → `Steam Deck Controller`**.

<br />

**3. Juega**

- Activa **`Modo control`** — se conecta automático y atenúa la pantalla.
- Mantén **`⋯`** durante **2 segundos** cuando quieras salir.

<br />

**Opcional — Portadas de juegos de PC en la pantalla atenuada** (PowerShell en Windows, Python 3.10+):

```powershell
git clone https://github.com/yeguacelestial/deck-controller.git
cd deck-controller\windows
powershell -ExecutionPolicy Bypass -File .\install-cover-sync.ps1
```

<sub>Para quitarlo todo, consulta <a href="#desinstalación">Desinstalación</a>.</sub>

<br />

## Instalar con un LLM

Copia y pega este prompt en Claude Code, Cursor, Antigravity, Codex o tu agente favorito:

```text
Instala Deck Controller desde https://github.com/yeguacelestial/deck-controller en mi Steam Deck (sin Decky Loader).

1. Conéctate a mi Steam Deck por SSH (pídeme la IP y contraseña si las necesitas) o guíame para ejecutar en Konsole (Modo Escritorio):
   curl -fsSL https://raw.githubusercontent.com/yeguacelestial/deck-controller/main/install.sh | bash
2. Verifica que `deck-controller.service` quede activo y que la integración nativa en Quick Settings y Settings → Bluetooth esté instalada.
3. Pregúntame si también quiero las portadas de juegos de PC en la pantalla atenuada; si digo que sí, ejecuta `windows/install-cover-sync.ps1` en mi PC con Windows.
4. Guíame para emparejar `Steam Deck Controller` en el Bluetooth de Windows y confirma que Modo control funcione.
```

<br />

## Desinstalación

**Steam Deck** — entra a **Modo Escritorio**, abre **Konsole** y ejecuta:

```bash
curl -fsSL https://raw.githubusercontent.com/yeguacelestial/deck-controller/main/uninstall.sh | bash
```

Apaga Modo control, regresa el Bluetooth y la energía del Steam Deck a la normalidad y borra todo lo que agregó el instalador:

- El daemon en `/var/lib/deck-controller`
- La regla de sudoers `/etc/sudoers.d/zz-deck-controller` y su entrada en la lista que SteamOS conserva al actualizarse (`/etc/atomic-update.conf.d/deck-controller.conf`)
- El servicio de usuario `deck-controller.service`, la app de Modo Escritorio y su acceso directo (`~/.local/share/deck-controller`, `~/.local/bin/deck-controller`)

Vuelve a **Gaming Mode** (o reinicia) y las opciones de Deck Controller desaparecen de Quick Settings y de Settings → Bluetooth.

Dos cosas se quedan a propósito. Bórralas tú si quieres dejar el Deck completamente limpio:

```bash
# PCs vinculadas, ajustes y el log del servicio
rm -rf ~/.config/deck-controller
# Marca de depuración CEF local de Steam: solo si ninguna otra herramienta (como Decky Loader) la necesita
rm -f ~/.steam/steam/.cef-enable-remote-debugging ~/.local/share/Steam/.cef-enable-remote-debugging
```

Si tu PC sigue apareciendo en **`STEAM` → Settings → Bluetooth**, selecciónala y elige **Olvidar**.

<br />

**Windows**

1. Ve a **Configuración → Bluetooth y dispositivos → Dispositivos**, abre el menú `⋯` de `Steam Deck Controller` y elige **Quitar dispositivo**.
2. Si instalaste las portadas de juegos de PC, ejecuta esto desde la carpeta `deck-controller\windows` que clonaste:

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall-cover-sync.ps1
```

<sub>Detiene la tarea en segundo plano y borra <code>%LOCALAPPDATA%\DeckController</code> (configuración y log).</sub>

<br />

## Contribuir

Los reportes de bugs, ideas y pull requests son bienvenidos, en español o en inglés. Lee [CONTRIBUTING.es.md](CONTRIBUTING.es.md) antes de abrir un issue o un pull request.

<br />

---

<p align="center">
  <sub>Licencia MIT · Basado en <a href="https://github.com/jmedina21/deck-as-controller">deck-as-controller</a> y <a href="https://github.com/atar-axis/xpadneo">xpadneo</a></sub>
</p>
