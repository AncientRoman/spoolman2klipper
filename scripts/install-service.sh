#!/bin/sh

# SPDX-FileCopyrightText: 2026 BlueBell-XA
# SPDX-FileCopyrightText: 2026 AncientRoman
# SPDX-License-Identifier: GPL-3.0-or-later

# Installs spoolman2klipper as a systemd service.
# Run it as your normal user; it asks for sudo only to install the service.
# Running it again updates an existing install and keeps your config file.
# The service runs as the user who ran this script.

set -eu

SERVICE=spoolman2klipper
REPO_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
VENV="$REPO_DIR/venv"
SERVICE_FILE="/etc/systemd/system/$SERVICE.service"
SERVICE_USER=$(id -un)

fail() {
    echo "Error: $*" >&2
    exit 1
}

# Deny "sudo ./script", SUDO_USER is set after "sudo su user" so cant use just that
[ "$(id -u)" -ne 0 ] || [ -z "${SUDO_USER:-}" ] || fail "run this without sudo; you will be prompted for your password when needed."
# Use sudo for the system changes, unless you are logged in as root.
SUDO=sudo
[ "$(id -u)" -ne 0 ] || SUDO=
[ -z "$SUDO" ] || command -v sudo >/dev/null || fail "sudo is needed to install the service."
[ -f "$REPO_DIR/$SERVICE.service" ] || fail "$REPO_DIR/$SERVICE.service is missing; is this a complete clone?"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' ||
    fail "Python 3.10 or newer is needed; this is $(python3 --version 2>&1)."

echo "1/5 Asking Moonraker where its config and logs folders are..."
# This asks the Moonraker on the default port. The service is installed
# once per machine, so a second printer instance isn't supported.
FOLDERS=$(python3 - <<'EOF' 2>/dev/null || true
import json, urllib.request
url = "http://localhost:7125/server/files/roots"
roots = json.load(urllib.request.urlopen(url, timeout=5))["result"]
paths = {root["name"]: root["path"] for root in roots}
print(paths["config"])
print(paths["logs"])
EOF
)
CONFIG_DIR=$(echo "$FOLDERS" | sed -n 1p)
LOG_DIR=$(echo "$FOLDERS" | sed -n 2p)
if [ -z "$CONFIG_DIR" ] || [ -z "$LOG_DIR" ]; then
    echo "    Moonraker didn't answer; using the default folders."
    CONFIG_DIR="$HOME/printer_data/config"
    LOG_DIR="$HOME/printer_data/logs"
fi
echo "    Config: $CONFIG_DIR"
echo "    Logs:   $LOG_DIR"

echo "2/5 Installing Python packages into $VENV..."
if [ -x "$VENV/bin/python3" ] && ! "$VENV/bin/python3" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
    echo "    The existing venv uses an older Python; recreating it."
    rm -rf "$VENV"
fi
if [ ! -x "$VENV/bin/python3" ]; then
    python3 -m venv "$VENV" || fail "couldn't create the venv. Install venv support with: sudo apt install python3-venv"
fi
"$VENV/bin/pip" install --upgrade pip || fail "couldn't update pip; see the messages above."
"$VENV/bin/pip" install -r "$REPO_DIR/requirements.txt" || fail "couldn't install the Python packages; see the messages above."

echo "3/5 Creating the config file..."
mkdir -p "$CONFIG_DIR" "$LOG_DIR"
if [ -f "$CONFIG_DIR/$SERVICE.cfg" ]; then
    echo "    Keeping your existing $CONFIG_DIR/$SERVICE.cfg"
else
    cp "$REPO_DIR/$SERVICE.cfg" "$CONFIG_DIR/$SERVICE.cfg"
    echo "    Created $CONFIG_DIR/$SERVICE.cfg"
fi

echo "4/5 Installing and starting the systemd service (requires sudo)..."
echo "    Setting User to $SERVICE_USER"
# Fill in the placeholders in spoolman2klipper.service and install it,
# without the template's comments. escape() protects sed's special
# characters in the values.
escape() { printf '%s' "$1" | sed 's/[|&\\]/\\&/g'; }
sed -e '/^#/d' \
    -e "s|__USER__|$(escape "$SERVICE_USER")|g" \
    -e "s|__REPO_DIR__|$(escape "$REPO_DIR")|g" \
    -e "s|__CONFIG_DIR__|$(escape "$CONFIG_DIR")|g" \
    -e "s|__LOG_DIR__|$(escape "$LOG_DIR")|g" \
    "$REPO_DIR/$SERVICE.service" | $SUDO tee "$SERVICE_FILE" >/dev/null ||
    fail "couldn't write $SERVICE_FILE."
$SUDO chmod 644 "$SERVICE_FILE"
$SUDO systemctl daemon-reload
$SUDO systemctl enable "$SERVICE" || fail "couldn't enable the service."
$SUDO systemctl restart "$SERVICE" || fail "the service didn't start; see: journalctl -u $SERVICE"

echo "5/5 Allowing Moonraker to manage the service..."
# moonraker.asvc lives in Moonraker's data folder, which is usually just
# above the config folder. Moonraker reports the real path of a symlinked
# config folder, so also look in the standard place.
ASVC="$(dirname "$CONFIG_DIR")/moonraker.asvc"
[ -f "$ASVC" ] || ASVC="$HOME/printer_data/moonraker.asvc"
if [ ! -f "$ASVC" ]; then
    echo "    Skipped: $ASVC not found."
elif grep -qx "$SERVICE" "$ASVC"; then
    echo "    Already listed in $ASVC"
else
    # Start on a new line if the file doesn't end with one.
    [ -z "$(tail -c1 "$ASVC")" ] || echo >>"$ASVC"
    echo "$SERVICE" >>"$ASVC"
    echo "    Added to $ASVC"
    echo "    Restart Moonraker to apply: ${SUDO:+sudo }systemctl restart moonraker"
fi

echo
echo "Done: $SERVICE is running. Its log is $LOG_DIR/$SERVICE.log"
echo
echo "For updates in Mainsail or Fluidd, add this to moonraker.conf:"
echo
echo "[update_manager $SERVICE]"
echo "type: git_repo"
echo "channel: dev"
echo "origin: $(git -C "$REPO_DIR" remote get-url origin 2>/dev/null || echo "<your repository URL>")"
echo "primary_branch: $(git -C "$REPO_DIR" symbolic-ref --short HEAD 2>/dev/null || echo main)"
echo "path: $REPO_DIR"
echo "virtualenv: $VENV"
echo "requirements: requirements.txt"
echo "managed_services: $SERVICE"
