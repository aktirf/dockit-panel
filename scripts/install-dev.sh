#!/usr/bin/env bash
# Installs DOCKIT and its background service on this computer (for testing).
# Run from the project folder:  sudo scripts/install-dev.sh
#
# What it does:
#   1. copies the program into /opt/dockit (owned by root, so nobody else can edit
#      code that runs as root);
#   2. puts the device database into /usr/share/dockit/devices;
#   3. installs the polkit rules (the password dialog) and the systemd service;
#   4. starts the service.
# Undo everything with:  sudo scripts/uninstall-dev.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo:  sudo scripts/install-dev.sh"
    exit 1
fi

REPO="$(cd "$(dirname "$0")/.." && pwd)"
PY="${PYTHON:-python3}"

echo "[1/4] Installing the program into /opt/dockit ..."
mkdir -p /opt/dockit
# Stage into a temp copy so running pip as root does not leave root-owned build/ or
# *.egg-info folders inside the user's git repository.
STAGE="$(mktemp -d /tmp/dockit-install-XXXXXX)"
trap 'rm -rf "$STAGE"' EXIT
cp -a "$REPO/pyproject.toml" "$REPO/README.md" "$REPO/LICENSE" "$REPO/src" "$STAGE/"
rm -rf "$STAGE/src"/*.egg-info
# --system-site-packages lets the window use the system PySide6 (the service itself does not need it)
"$PY" -m venv --system-site-packages /opt/dockit/venv
/opt/dockit/venv/bin/pip install --quiet --upgrade "$STAGE"
ln -sf /opt/dockit/venv/bin/dockit /usr/local/bin/dockit-root
ln -sf /opt/dockit/venv/bin/dockit /usr/local/bin/dockit
install -Dm644 "$REPO/data/applications/dockit.desktop" /usr/share/applications/dockit.desktop
install -Dm644 "$REPO/data/icons/dockit.svg" /usr/share/icons/hicolor/scalable/apps/dockit.svg

echo "[2/4] Copying the device database and peripheral HID profiles ..."
rm -rf /usr/share/dockit/devices /usr/share/dockit/peripherals
mkdir -p /usr/share/dockit
cp -r "$REPO/devices" /usr/share/dockit/devices
if [ -d "$REPO/data/peripherals" ]; then
    cp -r "$REPO/data/peripherals" /usr/share/dockit/peripherals
fi

echo "[3/4] Installing polkit rules, udev rules, and the service ..."
install -Dm644 "$REPO/data/polkit/org.dockit.policy" /usr/share/polkit-1/actions/org.dockit.policy
if [ -f "$REPO/data/udev/60-dockit-peripherals.rules" ]; then
    install -Dm644 "$REPO/data/udev/60-dockit-peripherals.rules" /usr/lib/udev/rules.d/60-dockit-peripherals.rules
    udevadm control --reload-rules 2>/dev/null || true
    udevadm trigger --subsystem-match=hidraw 2>/dev/null || true
fi
sed 's|^ExecStart=.*|ExecStart=/opt/dockit/venv/bin/dockit daemon|' \
    "$REPO/data/systemd/dockit.service" > /etc/systemd/system/dockit.service
chmod 644 /etc/systemd/system/dockit.service

echo "[4/4] Starting the service ..."
systemctl daemon-reload
systemctl enable dockit.service
systemctl restart dockit.service
sleep 1
systemctl --no-pager --lines=5 status dockit.service || true

echo
echo "Done. Try:  dockit scan    dockit gui   (or find DOCKIT in the application menu)"
