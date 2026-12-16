#!/usr/bin/env bash
# ==============================================================================
# Deck Controller — Standalone SteamOS Installer (ZERO Decky Loader required)
#
# Installs:
#   - Root-owned Bluetooth Xbox + Dual-Trackpad + Power-Saver daemon (/var/lib/deck-controller)
#   - Minimal least-privilege sudoers rule (/etc/sudoers.d/zz-deck-controller), listed in
#     /etc/atomic-update.conf.d/ so SteamOS atomic updates keep it
#   - Background systemd --user service (deck-controller.service) that injects native
#     SteamOS rows directly into Quick Settings (⋯ → ⚙️) and Settings → Bluetooth,
#     plus the fullscreen dimmed Always-On Display (battery ring + game hero cover)
#   - Optional standalone GTK4 Desktop Mode app (~/.local/bin/deck-controller)
#
# Survives SteamOS updates: lives in /var and /home, and the one /etc file it needs
# (the sudoers rule) is added to SteamOS's atomic-update keep list. SteamOS drops
# every other /etc change when it applies an update.
# ==============================================================================
set -euo pipefail

REPO_SLUG="${DECK_CONTROLLER_REPO:-yeguacelestial/deck-controller}"
BRANCH="${DECK_CONTROLLER_BRANCH:-main}"

DAEMON_DIR="/var/lib/deck-controller"
USER_SHARE="${HOME}/.local/share/deck-controller"
USER_BIN="${HOME}/.local/bin"
SYSTEMD_USER_DIR="${HOME}/.config/systemd/user"
SUDOERS_FILE="/etc/sudoers.d/zz-deck-controller"
# SteamOS keeps only the /etc files listed in /usr/lib/rauc/atomic-update-keep.conf
# and /etc/atomic-update.conf.d/*.conf across updates.
ATOMIC_KEEP_DIR="/etc/atomic-update.conf.d"
ATOMIC_KEEP_FILE="${ATOMIC_KEEP_DIR}/deck-controller.conf"
DESKTOP_FILE="${HOME}/.local/share/applications/deck-controller.desktop"

c_bold='\033[1m'
c_green='\033[1;32m'
c_cyan='\033[1;36m'
c_yellow='\033[1;33m'
c_red='\033[1;31m'
c_reset='\033[0m'

info()  { printf "${c_cyan}[Deck Controller]${c_reset} %s\n" "$*"; }
ok()    { printf "${c_green}[OK]${c_reset} %s\n" "$*"; }
warn()  { printf "${c_yellow}[!]${c_reset} %s\n" "$*"; }
err()   { printf "${c_red}[ERROR]${c_reset} %s\n" "$*" >&2; }

if [[ "${EUID}" -eq 0 ]]; then
    err "Do NOT run install.sh with sudo. Run it as your regular 'deck' user: ./install.sh"
    exit 1
fi

# Locate repository source directory (supports both local clone and curl | bash)
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || pwd)"
TMP_DL=""
cleanup() {
    [[ -n "${TMP_DL}" && -d "${TMP_DL}" ]] && rm -rf "${TMP_DL}"
}
trap cleanup EXIT

if [[ -d "${SCRIPT_DIR}/src/daemon" && -d "${SCRIPT_DIR}/src/ui" ]]; then
    SRC_ROOT="${SCRIPT_DIR}/src"
else
    if [[ -z "${REPO_SLUG}" ]]; then
        err "Source files not found next to install.sh. Clone the repository first or set DECK_CONTROLLER_REPO=<user>/<repo>."
        exit 1
    fi
    info "Downloading Deck Controller from github.com/${REPO_SLUG} (${BRANCH})..."
    TMP_DL="$(mktemp -d)"
    curl -fsSL "https://github.com/${REPO_SLUG}/archive/refs/heads/${BRANCH}.tar.gz" \
        | tar -xz -C "${TMP_DL}" --strip-components=1
    SRC_ROOT="${TMP_DL}/src"
fi

if [[ ! -f "${SRC_ROOT}/daemon/run_daemon.py" || ! -f "${SRC_ROOT}/ui/service.py" || ! -f "${SRC_ROOT}/ui/i18n.py" ]]; then
    err "Incomplete source directory: ${SRC_ROOT}"
    exit 1
fi

printf "\n${c_bold}=== Deck Controller Installer (No Decky Loader) ===${c_reset}\n\n"

# 1. Verify sudo password exists on SteamOS
if ! sudo -n true 2>/dev/null; then
    info "Checking sudo access (if you haven't set a SteamOS password yet, run 'passwd' first)..."
    if ! sudo -v; then
        err "sudo authentication failed. Run 'passwd' in Konsole to set a password, then re-run ./install.sh."
        exit 1
    fi
fi

# 2. Stop any running instance cleanly before upgrading
systemctl --user stop deck-controller.service 2>/dev/null || true
systemctl --user stop xbox-link.service 2>/dev/null || true

# 3. Install root-owned daemon into /var/lib/deck-controller (persists across SteamOS updates)
info "Installing Bluetooth Xbox + Dual-Trackpad + Power-Saver daemon to ${DAEMON_DIR}..."
sudo rm -rf "${DAEMON_DIR}"
sudo mkdir -p "${DAEMON_DIR}"
sudo cp -r "${SRC_ROOT}/daemon/." "${DAEMON_DIR}/"
sudo find "${DAEMON_DIR}" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
sudo chown -R root:root "${DAEMON_DIR}"
sudo chmod -R go-w "${DAEMON_DIR}"
sudo chmod 755 "${DAEMON_DIR}/run_daemon.py"
ok "Daemon installed."

# 4. Install least-privilege sudoers rule prefixed 'zz-' (overrides /etc/sudoers.d/wheel)
info "Configuring passwordless sudoers rule (${SUDOERS_FILE})..."
TMP_SUDO="$(mktemp)"
cat > "${TMP_SUDO}" <<EOF
${USER} ALL=(root) NOPASSWD: /usr/bin/python3 -I ${DAEMON_DIR}/run_daemon.py --restore
${USER} ALL=(root) NOPASSWD: /usr/bin/python3 -I ${DAEMON_DIR}/run_daemon.py --profile *
${USER} ALL=(root) NOPASSWD: /usr/bin/python3 -I ${DAEMON_DIR}/run_daemon.py --forget *
EOF
if sudo visudo -cf "${TMP_SUDO}" >/dev/null 2>&1; then
    sudo install -m 0440 -o root -g root "${TMP_SUDO}" "${SUDOERS_FILE}"
    rm -f "${TMP_SUDO}"
    ok "Sudoers rule validated and installed."
    if [[ -d "${ATOMIC_KEEP_DIR}" || -f /usr/lib/rauc/atomic-update-keep.conf ]]; then
        sudo mkdir -p "${ATOMIC_KEEP_DIR}"
        printf '%s\n' "# Deck Controller: keep the passwordless sudoers rule across SteamOS updates" \
            "${SUDOERS_FILE}" | sudo tee "${ATOMIC_KEEP_FILE}" >/dev/null
        sudo chmod 644 "${ATOMIC_KEEP_FILE}"
        ok "Sudoers rule registered to survive SteamOS updates (${ATOMIC_KEEP_FILE})."
    fi
else
    rm -f "${TMP_SUDO}"
    err "visudo validation failed; aborting."
    exit 1
fi

# Verify passwordless sudo works
sudo -k
if ! sudo -n /usr/bin/python3 -I "${DAEMON_DIR}/run_daemon.py" --restore >/dev/null 2>&1; then
    warn "sudo -n check returned non-zero; verify /etc/sudoers.d/ precedence if Controller mode fails to start."
fi

# 5. Install Gaming Mode service + standalone GTK4 app
info "Installing native Gaming Mode UI service & standalone app to ${USER_SHARE}..."
mkdir -p "${USER_SHARE}" "${USER_BIN}" "${SYSTEMD_USER_DIR}" "${HOME}/.local/share/applications"
install -m 644 "${SRC_ROOT}/ui/i18n.py" "${USER_SHARE}/i18n.py"
install -m 755 "${SRC_ROOT}/ui/service.py" "${USER_SHARE}/service.py"
install -m 755 "${SRC_ROOT}/ui/app.py" "${USER_SHARE}/app.py"
[[ -f "${SRC_ROOT}/ui/icon.svg" ]] && install -m 644 "${SRC_ROOT}/ui/icon.svg" "${USER_SHARE}/icon.svg"
[[ -f "${SRC_ROOT}/ui/icon.png" ]] && install -m 644 "${SRC_ROOT}/ui/icon.png" "${USER_SHARE}/icon.png"

# Smart launcher wrapper (toggles service if active, otherwise launches standalone GTK4 UI)
cat > "${USER_BIN}/deck-controller" <<'EOF'
#!/usr/bin/env bash
if curl -sf --max-time 1 http://127.0.0.1:17892/ping >/dev/null 2>&1; then
    curl -sf --max-time 2 -X POST http://127.0.0.1:17892/toggle >/dev/null 2>&1 || true
    exit 0
fi
unset LD_LIBRARY_PATH LD_PRELOAD PYTHONHOME PYTHONPATH PYTHONNOUSERSITE GTK_PATH GIO_EXTRA_MODULES QT_PLUGIN_PATH
export GDK_BACKEND="x11,wayland"
exec /usr/bin/python3 "${HOME}/.local/share/deck-controller/app.py" "$@"
EOF
chmod +x "${USER_BIN}/deck-controller"

cat > "${DESKTOP_FILE}" <<EOF
[Desktop Entry]
Name=Deck Controller
Comment=Use Steam Deck as a native Bluetooth Xbox controller for PC
Exec=${USER_BIN}/deck-controller
Icon=${USER_SHARE}/icon.png
Terminal=false
Type=Application
Categories=Game;Utility;
EOF
ok "UI service and Desktop launcher installed."

# 6. Enable Steam's built-in local CEF debugging (zero Decky Loader required)
CEF_CREATED=0
STEAM_ROOTS=("${HOME}/.steam/steam" "${HOME}/.local/share/Steam")
for sr in "${STEAM_ROOTS[@]}"; do
    if [[ -d "${sr}" && ! -f "${sr}/.cef-enable-remote-debugging" ]]; then
        touch "${sr}/.cef-enable-remote-debugging"
        CEF_CREATED=1
    fi
done
if [[ "${CEF_CREATED}" -eq 1 ]]; then
    ok "Enabled Steam local CEF bridge (.cef-enable-remote-debugging)."
else
    ok "Steam local CEF bridge already enabled."
fi

# 7. Install and start persistent systemd --user service
info "Enabling systemd --user service (deck-controller.service)..."
cat > "${SYSTEMD_USER_DIR}/deck-controller.service" <<EOF
[Unit]
Description=Deck Controller Native Gaming Mode Switch & AOD Service (No Decky)
After=default.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 ${USER_SHARE}/service.py
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now deck-controller.service
sleep 1
if systemctl --user is-active --quiet deck-controller.service; then
    ok "deck-controller.service is active and running!"
else
    warn "Service enabled; check 'systemctl --user status deck-controller.service' for details."
fi

printf "\n${c_green}${c_bold}Installation complete!${c_reset}\n"
if [[ "${CEF_CREATED}" -eq 1 ]]; then
    printf "\n${c_yellow}Next step:${c_reset} Return to Gaming Mode (or reboot once) so Steam picks up the local CEF bridge.\n"
fi
printf "\nWhere to find it in Gaming Mode:\n"
printf "  1. Press ${c_bold}⋯${c_reset} (Quick Access) → ${c_bold}Quick Settings (⚙)${c_reset} → ${c_bold}DECK CONTROLLER${c_reset}\n"
printf "  2. Press ${c_bold}STEAM${c_reset} → ${c_bold}Settings${c_reset} → ${c_bold}Bluetooth${c_reset} → ${c_bold}DECK CONTROLLER${c_reset}\n"
printf "\nTip: Hold ${c_bold}⋯${c_reset} for 2 seconds at any time to exit Controller mode and return to your Steam Deck.\n\n"
