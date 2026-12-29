#!/usr/bin/env bash
# Installer desktop app (per user, TANPA sudo).
#   ./install.sh               pasang / perbarui
#   ./install.sh --autostart   pasang + jalan otomatis saat login
#   ./install.sh --uninstall   hapus (pengaturan tetap disimpan)
set -euo pipefail

ID=ryujin-control
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APP="$DATA/$ID"
BIN="$HOME/.local/bin/$ID"
DESKTOP="$DATA/applications/$ID.desktop"
ICON="$DATA/icons/hicolor/scalable/apps/$ID.svg"
AUTOSTART="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/$ID.desktop"
PY=/usr/bin/python3

if [[ $EUID -eq 0 ]]; then
    echo "Jalankan tanpa sudo." >&2; exit 1
fi

if [[ "${1:-}" == --uninstall ]]; then
    rm -rf "$APP"
    rm -f "$BIN" "$DESKTOP" "$ICON" "$AUTOSTART"
    echo "Terhapus."; exit 0
fi

missing=()
"$PY" -c 'import PySide6.QtWidgets, PySide6.QtNetwork' 2>/dev/null || missing+=("PySide6 (Arch: pyside6)")
"$PY" -c 'import psutil' 2>/dev/null || missing+=("psutil (Arch: python-psutil)")
command -v adb    >/dev/null || missing+=("adb (Arch: android-tools)")
command -v ffmpeg >/dev/null || missing+=("ffmpeg")
if (( ${#missing[@]} )); then
    echo "Dependency belum ada:" >&2
    printf '  - %s\n' "${missing[@]}" >&2
    exit 1
fi

mkdir -p "$APP" "$(dirname "$BIN")" "$(dirname "$DESKTOP")" "$(dirname "$ICON")"
install -m 644 "$SRC/rog.py" "$SRC/ryujin_gui.py" "$SRC/$ID.svg" "$APP/"
install -m 644 "$SRC/$ID.svg" "$ICON"

# pyusb murni Python: taruh di folder app supaya tahan upgrade Python sistem
if ! "$PY" -c 'import usb.core' 2>/dev/null; then
    # venv sementara, karena python sistem belum tentu punya pip
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    "$PY" -m venv "$tmp/venv"
    "$tmp/venv/bin/pip" install --quiet --disable-pip-version-check --upgrade --target "$APP/lib" pyusb
fi

cat > "$BIN" <<LAUNCH
#!/bin/sh
PYTHONPATH="$APP/lib\${PYTHONPATH:+:\$PYTHONPATH}" exec $PY "$APP/ryujin_gui.py" "\$@"
LAUNCH
chmod 755 "$BIN"

cat > "$DESKTOP" <<ENTRY
[Desktop Entry]
Type=Application
Name=Ryujin Control
Comment=Atur LCD cooler ASUS ROG Ryujin IV / RYUO IV
Exec="$BIN"
Icon=$ID
Categories=Settings;HardwareSettings;
Keywords=ROG;ASUS;cooler;AIO;LCD;
ENTRY
update-desktop-database "$DATA/applications" 2>/dev/null || true

[[ "${1:-}" == --autostart ]] && "$BIN" --enable-autostart

echo "Terpasang. Buka 'Ryujin Control' dari menu aplikasi, atau jalankan: $BIN"

node=$(lsusb -d 0b05:1c76 2>/dev/null | sed -nE 's|^Bus ([0-9]+) Device ([0-9]+).*|/dev/bus/usb/\1/\2|p' | head -1 || true)
if [[ -n "$node" && ! -w "$node" ]]; then
    echo "PERINGATAN: belum ada izin USB. Pasang udev rule:"
    echo "  sudo cp '$SRC/99-rog-cooler.rules' /etc/udev/rules.d/ && sudo udevadm control --reload && sudo udevadm trigger"
fi
