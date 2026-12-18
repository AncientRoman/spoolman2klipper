#!/bin/sh

# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

# Removes everything install-service.sh set up: the systemd service, its
# entry in moonraker.asvc, the venv, the config file and the log files.
# Run it as your normal user; it asks for sudo only to remove the service.

set -eu

SERVICE=spoolman2klipper
REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
VENV="$REPO_DIR/venv"
SERVICE_FILE="/etc/systemd/system/$SERVICE.service"

fail() {
    echo "Error: $*" >&2
    exit 1
}

# Deny "sudo ./script", SUDO_USER is set after "sudo su user" so cant use just that
[ "$(id -u)" -ne 0 ] || [ -z "${SUDO_USER:-}" ] || fail "run this without sudo; you will be prompted for your password when needed."
# Use sudo for the system changes, unless you are logged in as root.
SUDO=sudo
[ "$(id -u)" -ne 0 ] || SUDO=
[ -z "$SUDO" ] || command -v sudo >/dev/null || fail "sudo is needed to remove the service."

echo "1/5 Reading the config and logs folders from $SERVICE_FILE..."
# The installer wrote them into the service's ExecStart line.
CONFIG_DIR=$(sed -n 's/.*--config-dir "\([^"]*\)".*/\1/p' "$SERVICE_FILE" 2>/dev/null || true)
LOG_DIR=$(sed -n 's/.*--log-dir "\([^"]*\)".*/\1/p' "$SERVICE_FILE" 2>/dev/null || true)
if [ -z "$CONFIG_DIR" ] || [ -z "$LOG_DIR" ]; then
    echo "    Not found there; using the default folders."
    CONFIG_DIR="$HOME/printer_data/config"
    LOG_DIR="$HOME/printer_data/logs"
fi
echo "    Config: $CONFIG_DIR"
echo "    Logs:   $LOG_DIR"

echo "2/5 Stopping and removing the systemd service (requires sudo)..."
if [ -f "$SERVICE_FILE" ]; then
    $SUDO systemctl disable --now "$SERVICE" || true
    $SUDO rm -f "$SERVICE_FILE"
    $SUDO systemctl daemon-reload
    echo "    Removed $SERVICE_FILE"
else
    echo "    Not installed."
fi

echo "3/5 Removing from Moonraker's managed services..."
# moonraker.asvc lives in Moonraker's data folder, which is usually just
# above the config folder. Moonraker reports the real path of a symlinked
# config folder, so also look in the standard place.
ASVC="$(dirname "$CONFIG_DIR")/moonraker.asvc"
[ -f "$ASVC" ] || ASVC="$HOME/printer_data/moonraker.asvc"
if [ -f "$ASVC" ] && grep -qx "$SERVICE" "$ASVC"; then
    sed -i "/^$SERVICE\$/d" "$ASVC"
    echo "    Removed from $ASVC"
else
    echo "    Not listed."
fi

echo "4/5 Removing venv..."
rm -rf "$VENV"
echo "    Removed $VENV"

echo "5/5 Removing config file and logs..."
rm -f "$CONFIG_DIR/$SERVICE.cfg" "$LOG_DIR/$SERVICE.log" "$LOG_DIR/$SERVICE.log."*
echo "    Removed $CONFIG_DIR/$SERVICE.cfg and $LOG_DIR/$SERVICE.log*"

echo
echo "Done"
echo "    If you added an [update_manager $SERVICE] section to moonraker.conf, remove it too."
echo "    This folder ($REPO_DIR) and your SPOOLMAN macro are left in place."
