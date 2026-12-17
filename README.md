<h1 align="center">Deck Controller</h1>

<p align="center">
  Use your Steam Deck as a native multi-device Bluetooth controller, mouse, and wireless Wii U GamePad. No Decky Loader.
</p>

<p align="center">
  <a href="README.md">English</a> · <a href="README.es.md">Español</a> · <a href="#features">Features</a> · <a href="#controller-modes">Modes</a> · <a href="#wii-u-gamepad">GamePad</a> · <a href="#install">Install</a> · <a href="#uninstall">Uninstall</a> · <a href="docs/preview.mp4">HD Video</a>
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

- **Controller mode** — Connects automatically to your saved device, with live scrolling status right below the toggle.
- **Multi-device switching** — Lists your paired PCs, TVs, and devices in Quick Settings when more than one is paired.
- **Dimmed game cover &amp; battery ring** — Toggles live PC game artwork and the faint battery ring on the dimmed screen.
- **Devices &amp; pairing** — Opens a native modal to switch devices, pair a new one with its own controller mode, or read the mode guide.

<br clear="both" />

---

### Controller Modes

Each paired device remembers its own controller preset automatically, so you can switch between a PC, Smart TV, or phone without re-pairing.

| Mode | Best for | Motion &amp; Extras |
|---|---|---|
| **Xbox Elite 2 + Mouse** *(Primary)* | PC gaming &amp; desktop control | Native XInput, dual-trackpad mouse &amp; scroll, 4 back paddles, built-in Cemu DSU gyro |
| **Xbox Elite 2 (Gamepad only)** *(Primary)* | Maximum compatibility (PC, TVs, cloud, mobile) | Pure Xbox controller with 4 back paddles — no mouse or DSU server |
| **DualSense Edge** *(Primary)* | PC, Android &amp; Smart TVs | Native 6-axis gyro + accelerometer over Bluetooth, 4 back paddles, touchpad |
| **DualSense** *(Optional)* | PC, Android &amp; Smart TVs (standard layout) | Native 6-axis gyro + accelerometer over Bluetooth, touchpad |
| **Steam Controller** *(Optional)* | Steam Input &amp; desktop control | Native 6-axis gyro + accelerometer, dual trackpads, 4 back paddles |
| **Nintendo Switch Pro** *(Optional)* | Nintendo Switch, Switch emulators &amp; PC | Native 6-axis gyro + accelerometer over Bluetooth (200 Hz IMU) |

<sub>Switching controller modes on the same Windows PC? Run <code>companion\reset-bt-profile.bat</code> once to clear Windows' cached Bluetooth HID entry before re-pairing.</sub>

---

### Wii U GamePad

Turn your Steam Deck into a wireless **Wii U GamePad** for **Cemu** on Windows — keeping your main display on the PC/TV while the Deck handles controls, touch, motion, and optional audio. *(Uses the Windows companion script below — optional for regular Controller mode, required for GamePad streaming.)*

- **Low-latency H.264 streaming** — Captures Cemu's separate GamePad window with hardware H.264 (NVENC/QSV/AMF + automatic `libx264` CPU fallback) and decodes on the Deck via WebCodecs (with fMP4/MSE fallback).
- **Touchscreen &amp; 6-axis motion** — 1:1 Deck touchscreen over UDP, plus native Bluetooth IMU or the built-in DSU motion server (`UDP 26760`).
- **Live GamePad audio &amp; OSD** — Optional UDP audio straight to PipeWire on the Deck, on-screen brightness and volume bars, and short-tap **`⋯`** to cycle **Stream → Battery Ring → SteamOS**.

---

### Settings → Bluetooth

Also built into **`STEAM` → Settings → Bluetooth** alongside your regular Bluetooth devices.

- **Native SteamOS UI** — Matches Steam's switches, icons, and focus highlight with no external plugins.
- **Unified device &amp; guide modal** — Manage paired hosts, pick controller modes, and compare presets without leaving Gaming Mode.

<p align="center">
  <img src="docs/images/settings-bluetooth.png" alt="STEAM Settings Bluetooth integration" width="820" />
</p>

---

### Auto-Dimmed Screen (AOD)

Dims automatically once connected to save battery while you play on PC or TV.

- **Reactive battery ring** — Soft neon ring tinted to your game's artwork, with automatic power saving (`4W` TDP, `200 MHz` GPU) and clean exit on system sleep.
- **Live PC game cover** — Syncs HD artwork for your active Windows game (Steam, Game Pass, Epic, emulators).
- **Exit hint** — Hold **`⋯`** for **2 seconds** anytime to exit Controller mode and return to SteamOS.

<p align="center">
  <img src="docs/images/dimmed-aod.png" alt="Auto-dimmed screen with battery ring and live PC game cover" width="820" />
</p>

<br />

## Install

**1. Install on your Steam Deck** — switch to **Desktop Mode**, open **Konsole**, and run:

```bash
curl -fsSL https://raw.githubusercontent.com/LogicalReality/deck-controller/main/install.sh | bash
```

<sub>Requires a SteamOS password (run <code>passwd</code> in Konsole if you haven't set one). Survives SteamOS updates. Return to <strong>Gaming Mode</strong> when done.</sub>

<br />

**2. Pair once**

- Open **`⋯` → Quick Settings (⚙) → Devices &amp; pairing** and pick a controller mode (e.g., **Xbox Elite 2 + Mouse** or **DualSense Edge**).
- On your PC, TV, or phone, open Bluetooth settings and pair the advertised **`Steam Deck (...)`** controller.

<br />

**3. Play**

- Turn **`Controller mode`** on — it connects automatically and dims the screen.
- Hold **`⋯`** for **2 seconds** anytime to exit.

<br />

**Optional — Windows companions** (PowerShell, Python 3.10+):

```powershell
git clone https://github.com/LogicalReality/deck-controller.git
cd deck-controller

# Wii U GamePad companion for Cemu (H.264 stream, touch, audio & Bluetooth check)
powershell -ExecutionPolicy Bypass -File .\companion\install-windows.ps1

# Live PC game covers on the dimmed screen (zero external packages)
powershell -ExecutionPolicy Bypass -File .\windows\install-cover-sync.ps1
```

<br />

## Install with an LLM

Paste this into Claude Code, Cursor, Antigravity, Codex, or any coding agent:

```text
Install Deck Controller from https://github.com/LogicalReality/deck-controller on my Steam Deck (no Decky Loader).

1. Connect to my Steam Deck via SSH (ask me for its IP/password if needed) or give me the exact Desktop Mode Konsole command to run:
   curl -fsSL https://raw.githubusercontent.com/LogicalReality/deck-controller/main/install.sh | bash
2. Verify `deck-controller.service` is active and the native Quick Settings / Bluetooth Settings integration is installed.
3. Ask if I also want the Cemu Wii U GamePad companion (`companion/install-windows.ps1`) or live PC game covers (`windows/install-cover-sync.ps1`) on my Windows PC.
4. Walk me through pairing a controller mode (Xbox Elite 2 + Mouse, DualSense Edge, etc.) on my device and confirm Controller mode works.
```

<br />

## Uninstall

**Steam Deck** — switch to **Desktop Mode**, open **Konsole**, and run:

```bash
curl -fsSL https://raw.githubusercontent.com/LogicalReality/deck-controller/main/uninstall.sh | bash
```

It turns Controller mode off, restores Bluetooth and power settings, and removes everything the installer added:

- The daemon in `/var/lib/deck-controller`
- The sudoers rule `/etc/sudoers.d/zz-deck-controller` and its SteamOS update keep-list entry `/etc/atomic-update.conf.d/deck-controller.conf`
- The `deck-controller.service` user service, the Desktop Mode app, and its launcher (`~/.local/share/deck-controller`, `~/.local/bin/deck-controller`)

Return to **Gaming Mode** (or reboot) and the Deck Controller rows are gone from Quick Settings and Settings → Bluetooth.

Two things stay on purpose. Delete them yourself for a fully clean Deck:

```bash
# Paired devices, settings, and the service log
rm -rf ~/.config/deck-controller
# Steam's local CEF debugging flag: only if no other tool (such as Decky Loader) needs it
rm -f ~/.steam/steam/.cef-enable-remote-debugging ~/.local/share/Steam/.cef-enable-remote-debugging
```

If your PC still shows up in **`STEAM` → Settings → Bluetooth**, select it and choose **Forget**.

<br />

**Windows**

1. Go to **Settings → Bluetooth &amp; devices → Devices**, open the `⋯` menu next to `Steam Deck (...)`, and choose **Remove device**.
2. If you installed the optional Windows tools, run their uninstallers from the `deck-controller` folder you cloned:

```powershell
# Remove the Cemu Wii U GamePad companion (.venv, firewall rules, shortcuts)
powershell -ExecutionPolicy Bypass -File .\companion\uninstall-windows.ps1

# Remove live PC game cover sync (scheduled task and %LOCALAPPDATA%\DeckController)
powershell -ExecutionPolicy Bypass -File .\windows\uninstall-cover-sync.ps1
```

<br />

---

<p align="center">
  <sub>MIT License · Fork of <a href="https://github.com/yeguacelestial/deck-controller">yeguacelestial/deck-controller</a> · Built on <a href="https://github.com/jmedina21/deck-as-controller">deck-as-controller</a> and <a href="https://github.com/atar-axis/xpadneo">xpadneo</a></sub>
</p>
