#!/usr/bin/env bash
# Portable installer for DriveDeck (works on any Linux distro, with or without MooseFS)
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
chmod +x "${APP_DIR}/drivedeck-launch" "${APP_DIR}/drivedeck/actions/helper.py"

echo "=== Checking Python dependencies ==="
python3 -c "import aiohttp, psutil" 2>/dev/null || {
  echo "Missing Python packages: aiohttp and/or psutil."
  echo "Install them with your package manager or pip:"
  echo "  Arch/CachyOS: sudo pacman -S python-aiohttp python-psutil smartmontools parted"
  echo "  Debian/Ubuntu: sudo apt install python3-aiohttp python3-psutil smartmontools parted"
  echo "  Or via pip:    pip install --user aiohttp psutil"
  exit 1
}

echo "=== Installing Desktop Launcher & User Service ==="
mkdir -p "$HOME/.local/share/applications" "$HOME/.config/systemd/user" "$HOME/.local/bin"

cat <<EOF > "$HOME/.local/share/applications/drivedeck.desktop"
[Desktop Entry]
Type=Application
Name=DriveDeck
GenericName=Drive & MooseFS Control Center
Comment=Live Linux drive telemetry, SMART/Helium monitoring, SAS topology, and MooseFS cluster management
Exec=${APP_DIR}/drivedeck-launch
Icon=drive-harddisk
Terminal=false
Categories=System;Monitor;HardwareSettings;
Keywords=disk;smart;helium;moosefs;storage;sas;monitor;dashboard;
Actions=kiosk;

[Desktop Action kiosk]
Name=Open in Monitor Dashboard (Kiosk) Mode
Exec=${APP_DIR}/drivedeck-launch --kiosk
EOF

ln -sf "${APP_DIR}/drivedeck-launch" "$HOME/.local/bin/drivedeck"

cat <<EOF > "$HOME/.config/systemd/user/drivedeck.service"
[Unit]
Description=DriveDeck Live Drive & MooseFS Dashboard Server
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
Environment=PYTHONPATH=${APP_DIR}
ExecStart=/usr/bin/python3 -m drivedeck.server
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

echo "Installed:"
echo "  - Desktop Entry:  $HOME/.local/share/applications/drivedeck.desktop"
echo "  - CLI Launcher:   $HOME/.local/bin/drivedeck"
echo "  - User Service:   $HOME/.config/systemd/user/drivedeck.service"
echo ""
echo "Launch GUI app:          drivedeck"
echo "Launch wallboard kiosk:  drivedeck --kiosk"
echo "Enable background daemon: systemctl --user enable --now drivedeck.service"
