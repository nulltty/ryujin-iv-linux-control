#!/usr/bin/env bash
# Installer: ROG Ryuo IV cooler controller sebagai systemd service
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Jalankan dengan sudo: sudo ./install.sh"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "[1/5] Install dependencies Python..."
# Coba via apt dulu (Debian/Ubuntu/Arch beda), fallback ke pip
if command -v apt >/dev/null; then
    apt install -y python3-usb python3-psutil 2>/dev/null || \
        pip3 install --break-system-packages pyusb psutil
elif command -v pacman >/dev/null; then
    pacman -S --needed --noconfirm python-pyusb python-psutil
else
    pip3 install --break-system-packages pyusb psutil
fi

echo "[2/5] Copy script ke /opt/rog-cooler/..."
mkdir -p /opt/rog-cooler
install -m 755 "$SCRIPT_DIR/rog.py" /opt/rog-cooler/rog.py

echo "[3/5] Install udev rule (opsional, untuk akses non-root)..."
install -m 644 "$SCRIPT_DIR/99-rog-cooler.rules" /etc/udev/rules.d/
udevadm control --reload
udevadm trigger

echo "[4/5] Install systemd service..."
install -m 644 "$SCRIPT_DIR/rog-cooler.service" /etc/systemd/system/
systemctl daemon-reload

echo "[5/5] Enable + start service..."
systemctl enable --now rog-cooler.service

echo
echo "Selesai! Cek status dengan:"
echo "  systemctl status rog-cooler"
echo "  journalctl -u rog-cooler -f"
