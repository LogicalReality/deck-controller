# Contributing to Deck Controller

<sub><a href="CONTRIBUTING.md">English</a> · <a href="CONTRIBUTING.es.md">Español</a></sub>

Thanks for helping. Deck Controller is a small spare-time project, so clear reports and focused pull requests make the biggest difference. Issues and pull requests are welcome in English or Spanish.

## Before you start

- Search the [existing issues](https://github.com/yeguacelestial/deck-controller/issues) first. If yours is already there, add a 👍 reaction and any new details instead of opening a duplicate. Reactions are how requests get prioritized.
- For anything bigger than a small fix (a new controller profile, support for another host OS, a UI change), open an issue first so we can agree on the approach before you write code.
- **Security problems:** do not open a public issue. Report them privately from the repository's **Security** tab → **Report a vulnerability**. The installer adds a sudoers rule and a root daemon, so this matters.

## Reporting a bug

Include:

- Steam Deck model (LCD or OLED) and SteamOS version (**`STEAM` → Settings → System**)
- Steam client channel (Stable, Beta, or Preview)
- PC: Windows version and Bluetooth adapter (built-in or USB dongle, and the model if you know it)
- When you installed or last updated Deck Controller
- What you did, what you expected, and what happened instead
- Logs from the Steam Deck (Desktop Mode → Konsole):

```bash
systemctl --user status deck-controller.service --no-pager
journalctl --user -u deck-controller.service -b --no-pager | tail -n 200
```

The service also writes `~/.config/deck-controller/service.log`. For Bluetooth or input problems, turn on debug logging, then switch Controller mode off and on and reproduce the problem:

```bash
sudo touch /run/sdcd-debug   # cleared on reboot
```

For live game cover problems, attach `%LOCALAPPDATA%\DeckController\sync.log` from the PC.

Logs contain Bluetooth MAC addresses and device names. Replace them with `XX:XX:...` if you prefer.

## Suggesting a feature

Describe the problem it solves and how you would use it, not only the solution. One feature per issue.

## Labels

Every issue gets one **type** label and one or more **area** labels.

| Type | Meaning |
| --- | --- |
| `bug` | Something is broken |
| `enhancement` | New feature or improvement |
| `question` | Help or information needed |
| `documentation` | README or docs |

| Area | Covers |
| --- | --- |
| `area: controller` | Buttons, sticks, trackpads, gyro, rumble, controller profiles |
| `area: bluetooth` | Pairing, connection, latency, multiple PCs |
| `area: gaming-mode-ui` | Quick Settings and Settings → Bluetooth rows, translations |
| `area: dimmed-screen` | Dimmed screen, battery ring, game covers, power saving |
| `area: windows` | The Windows side and the cover sync app |
| `area: installer` | Install, uninstall, surviving SteamOS updates |
| `area: second-screen` | Using the Deck's screen and touchscreen while in Controller mode |
| `area: platform-support` | Hosts other than Windows, and Deck operating systems other than SteamOS |

`good first issue` and `help wanted` mark good places to start.

## Development setup

Everything runs on the Steam Deck. You need a SteamOS password (`passwd` in Konsole) and a PC with Bluetooth to test pairing.

```bash
git clone https://github.com/<your-user>/deck-controller.git
cd deck-controller
./install.sh
```

When you run `install.sh` from a clone, it installs the `src/` folder next to it, so run `./install.sh` again after each change. Follow the service log while you test:

```bash
journalctl --user -u deck-controller.service -f
```

To test a branch of your fork the way users install it:

```bash
curl -fsSL https://raw.githubusercontent.com/<your-user>/deck-controller/<branch>/install.sh | DECK_CONTROLLER_REPO=<your-user>/deck-controller DECK_CONTROLLER_BRANCH=<branch> bash
```

### Project layout

| Path | What it is |
| --- | --- |
| `src/daemon/` | Root daemon, installed to `/var/lib/deck-controller`. Makes the Deck a Bluetooth HID device (`sdcd/bluez.py`, `sdcd/hid.py`), reads the built-in controls (`sdcd/deck.py`), has the controller profiles (`sdcd/profiles/`), wired USB mode (`sdcd/usb.py`), and power saving (`power.py`). `run_daemon.py` is the only entry point sudo allows. |
| `src/ui/service.py` | `deck-controller.service`. Adds the rows to Gaming Mode through Steam's local CEF debugger, draws the dimmed screen, and serves the local API on port `17892`. |
| `src/ui/app.py` | Optional GTK4 app for Desktop Mode. |
| `src/ui/i18n.py` | UI text for all 31 SteamOS languages. |
| `windows/` | Optional Windows cover sync: installer, uninstaller, and `DeckControllerCoverSync.pyw`. |
| `install.sh`, `uninstall.sh` | Installer and uninstaller for the Steam Deck. |

## Rules for code changes

- **Standard library only.** Code in `src/` runs with SteamOS's `/usr/bin/python3 -I` on a read-only system, so there are no pip packages. Besides the standard library, use only what SteamOS already ships (`dbus`, `gi`, `cairo`). The Windows app uses only the standard library too.
- **No Decky Loader.** The project works without plugin loaders. Don't add a dependency on one.
- **Survive SteamOS updates.** Write only to `/var`, `/home`, and `/run`. SteamOS discards changes to `/etc` when it updates. If a file in `/etc` is truly needed, add it to `/etc/atomic-update.conf.d/deck-controller.conf`, as the installer does for the sudoers rule.
- **Keep root access small.** The sudoers rule allows only `run_daemon.py` with `--restore`, `--profile`, and `--forget`. New root actions go through `run_daemon.py` with validated arguments. Don't widen the sudoers rule or run other commands as root. Pull requests that touch the sudoers rule or root code get extra review.
- **Keep the network closed.** The service listens on port `17892`, but other machines only get answers on the routes the Windows cover sync uses (`NETWORK_ROUTES` in `src/ui/service.py`). New routes are Deck-only by default. Add a route to `NETWORK_ROUTES` only if something off the Deck needs it.
- **Install and uninstall go together.** Anything `install.sh` adds, `uninstall.sh` removes, and the Uninstall section of both READMEs lists.
- **Always give the Deck back.** Leaving Controller mode (the switch, holding `⋯` for 2 seconds, or the service stopping) must restore Bluetooth and power settings.
- **Translate UI text.** New Gaming Mode text goes into `CEF_I18N` in `src/ui/i18n.py`, and the key must exist in every language, because a missing key shows up empty. If you can't translate, copy the English text and say so in the pull request.
- **Keep line endings.** `.gitattributes` keeps `.sh`, `.py`, and `.pyw` files LF and `.ps1` files CRLF.
- **Match the code around you.** 4-space indentation, type hints where the file uses them, and comments that explain why rather than what.

## Testing your change

There is no automated test suite yet, so say in the pull request what you tested on real hardware. Before you open it, check that the Python still compiles:

```bash
python3 -m py_compile src/daemon/run_daemon.py src/daemon/power.py src/daemon/sdcd/*.py src/daemon/sdcd/profiles/*.py src/ui/*.py
```

For changes to the daemon, the service, or the installer, test at least:

- [ ] A fresh install, and an install over an existing version
- [ ] Turning Controller mode on from Quick Settings and from Settings → Bluetooth
- [ ] Pairing a new PC, and reconnecting a PC that was already paired
- [ ] Holding `⋯` for 2 seconds exits, and the Deck's normal Bluetooth works afterwards (headphones, for example)
- [ ] `uninstall.sh` leaves nothing behind
- [ ] For UI changes: a screenshot, and a check in a right-to-left language (Arabic) if the layout changed

## Pull requests

- Fork the repository, branch from `main`, and keep one topic per pull request.
- Write commit subjects in the imperative, like the existing history: `Fix Windows re-pairing after sleep`, `Add DualSense rumble`.
- In the description, say what changed, why, and how you tested it (Deck model, SteamOS version, Windows version). Add `Closes #123` if it fixes an issue.
- When something users see changes, update both `README.md` and `README.es.md`. If you can't write one of the languages, say so and the maintainer will translate.
- Keep pull requests small enough to review. Large ones without an issue agreed beforehand may be closed.

## License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
