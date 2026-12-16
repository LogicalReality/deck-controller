#!/usr/bin/env bash
# ==============================================================================
# Deck Controller — Clean Uninstaller
# ==============================================================================
set -euo pipefail

DAEMON_DIR="/var/lib/deck-controller"
USER_SHARE="${HOME}/.local/share/deck-controller"
USER_BIN="${HOME}/.local/bin/deck-controller"
SYSTEMD_UNIT="${HOME}/.config/systemd/user/deck-controller.service"
SUDOERS_FILE="/etc/sudoers.d/zz-deck-controller"
ATOMIC_KEEP_FILE="/etc/atomic-update.conf.d/deck-controller.conf"
DESKTOP_FILE="${HOME}/.local/share/applications/deck-controller.desktop"

echo "[Deck Controller] Stopping service and restoring Steam Deck hardware defaults..."
systemctl --user disable --now deck-controller.service 2>/dev/null || true

if [[ -x "${DAEMON_DIR}/run_daemon.py" ]]; then
    sudo /usr/bin/python3 -I "${DAEMON_DIR}/run_daemon.py" --restore 2>/dev/null || true
fi

rm -f "${SYSTEMD_UNIT}" "${USER_BIN}" "${DESKTOP_FILE}"
rm -rf "${USER_SHARE}"
systemctl --user daemon-reload 2>/dev/null || true

echo "[Deck Controller] Removing root-owned daemon and sudoers rule..."
sudo rm -rf "${DAEMON_DIR}" "${SUDOERS_FILE}" "${ATOMIC_KEEP_FILE}"

echo "[OK] Deck Controller has been cleanly removed."
echo "Note: Your paired hosts config (~/.config/deck-controller) was kept; delete it manually if desired."
