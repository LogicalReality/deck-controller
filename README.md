<h1 align="center">Deck Controller</h1>

<p align="center">
  Use your Steam Deck as a native Bluetooth Xbox controller &amp; mouse for Windows. No Decky Loader.
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README.es.md">Español</a> · <a href="#features">Features</a> · <a href="#install">Install</a> · <a href="#install-with-an-llm">Install with AI</a> · <a href="#uninstall">Uninstall</a> · <a href="#contributing">Contributing</a> · <a href="docs/preview.mp4">HD Video</a>
</p>

<p align="center">
  <a href="docs/preview.mp4">
    <img src="docs/images/preview.gif" alt="Deck Controller Preview" width="100%" />
  </a>
</p>

<br />

## Features

### Quick Settings

<img align="right" src="docs/images/quick-settings.png" alt="Quick Settings integration" width="285" hspace="24" />

Lives directly inside **`⋯` → Quick Settings (⚙)** — navigates 100% with your D-pad &amp; **`A`**, with zero Decky Loader.

- **Controller mode** — Connects to Windows as an Xbox controller &amp; dual-trackpad mouse, with live host status.
- **Dimmed game cover** — Toggles live PC game artwork on the dimmed screen.
- **Dimmed battery display** — Shows a faint battery ring instead of turning the backlight off.
- **Pair new device** — Opens a native modal to pick a paired PC or start discovery as `Steam Deck Controller`.

<br clear="both" />

---

### Settings → Bluetooth

Also built into **`STEAM` → Settings → Bluetooth** alongside your regular Bluetooth devices.

- **Native SteamOS UI** — Matches Steam's switches, icons, and focus highlight with no external plugins.
- **Inline descriptions &amp; status** — Shows clear setting descriptions and your active PC connection.
- **All 31 SteamOS languages** — Automatically follows your Steam Deck's system language (including RTL).

<p align="center">
  <img src="docs/images/settings-bluetooth.png" alt="STEAM Settings Bluetooth integration" width="820" />
</p>

---

### Auto-Dimmed Screen (AOD)

Dims automatically once connected to save battery while you play on PC.

- **Reactive battery ring** — Soft neon ring tinted to your game's artwork, with automatic power saving (`4W` TDP, `200 MHz` GPU).
- **Live PC game cover** — Syncs HD artwork for your active Windows game (Steam, Game Pass, Epic, emulators).
- **Exit hint** — Hold **`⋯`** for **2 seconds** anytime to exit Controller mode and return to SteamOS.

<p align="center">
  <img src="docs/images/dimmed-aod.png" alt="Auto-dimmed screen with battery ring and live PC game cover" width="820" />
</p>

<br />

## Install

**1. Install on your Steam Deck** — switch to **Desktop Mode**, open **Konsole**, and run:

```bash
curl -fsSL https://raw.githubusercontent.com/yeguacelestial/deck-controller/main/install.sh | bash
```

<sub>Requires a SteamOS password (run <code>passwd</code> in Konsole if you haven't set one). Return to <strong>Gaming Mode</strong> when done.</sub>

<br />

**2. Pair once**

- Open **`⋯` → Quick Settings (⚙) → Pair new device**.
- On Windows, go to **Bluetooth & devices → Add device → `Steam Deck Controller`**.

<br />

**3. Play**

- Turn **`Controller mode`** on — it connects automatically and dims the screen.
- Hold **`⋯`** for **2 seconds** anytime to exit.

<br />

**Optional — Live PC game covers on the dimmed screen** (Windows PowerShell, Python 3.10+):

```powershell
git clone https://github.com/yeguacelestial/deck-controller.git
cd deck-controller\windows
powershell -ExecutionPolicy Bypass -File .\install-cover-sync.ps1
```

<sub>To remove everything, see <a href="#uninstall">Uninstall</a>.</sub>

<br />

## Install with an LLM

Paste this into Claude Code, Cursor, Antigravity, Codex, or any coding agent:

```text
Install Deck Controller from https://github.com/yeguacelestial/deck-controller on my Steam Deck (no Decky Loader).

1. Connect to my Steam Deck via SSH (ask me for its IP/password if needed) or give me the exact Desktop Mode Konsole command to run:
   curl -fsSL https://raw.githubusercontent.com/yeguacelestial/deck-controller/main/install.sh | bash
2. Verify `deck-controller.service` is active and the native Quick Settings / Bluetooth Settings integration is installed.
3. Ask if I also want live PC game covers on the dimmed screen; if yes, run `windows/install-cover-sync.ps1` on my Windows PC.
4. Walk me through pairing `Steam Deck Controller` in Windows Bluetooth settings and confirm Controller mode works.
```

<br />

## Uninstall

**Steam Deck** — switch to **Desktop Mode**, open **Konsole**, and run:

```bash
curl -fsSL https://raw.githubusercontent.com/yeguacelestial/deck-controller/main/uninstall.sh | bash
```

It turns Controller mode off, puts the Steam Deck's Bluetooth and power settings back to normal, and removes everything the installer added:

- The daemon in `/var/lib/deck-controller`
- The sudoers rule `/etc/sudoers.d/zz-deck-controller` and its SteamOS update keep-list entry `/etc/atomic-update.conf.d/deck-controller.conf`
- The `deck-controller.service` user service, the Desktop Mode app and its launcher (`~/.local/share/deck-controller`, `~/.local/bin/deck-controller`)

Return to **Gaming Mode** (or reboot) and the Deck Controller rows are gone from Quick Settings and Settings → Bluetooth.

Two things stay on purpose. Delete them yourself for a fully clean Deck:

```bash
# Paired PCs, settings and the service log
rm -rf ~/.config/deck-controller
# Steam's local CEF debugging flag: only if no other tool (such as Decky Loader) needs it
rm -f ~/.steam/steam/.cef-enable-remote-debugging ~/.local/share/Steam/.cef-enable-remote-debugging
```

If your PC still shows up in **`STEAM` → Settings → Bluetooth**, select it and choose **Forget**.

<br />

**Windows**

1. Go to **Settings → Bluetooth & devices → Devices**, open the `⋯` menu next to `Steam Deck Controller`, and choose **Remove device**.
2. If you installed live PC game covers, run this from the `deck-controller\windows` folder you cloned:

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall-cover-sync.ps1
```

<sub>It stops the background task and deletes <code>%LOCALAPPDATA%\DeckController</code> (settings and log).</sub>

<br />

## Contributing

Bug reports, ideas, and pull requests are welcome, in English or Spanish. Read [CONTRIBUTING.md](CONTRIBUTING.md) before you open an issue or a pull request.

<br />

---

<p align="center">
  <sub>MIT License · Built on <a href="https://github.com/jmedina21/deck-as-controller">deck-as-controller</a> and <a href="https://github.com/atar-axis/xpadneo">xpadneo</a></sub>
</p>
