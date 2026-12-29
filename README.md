# rog-ryujin-linux

Linux controller untuk **ASUS ROG Ryujin IV** (dan RYUO IV) — kirim stats sistem ke LCD cooler dan ganti display video, tanpa Armoury Crate.

> Hasil reverse engineering protokol USB HID + ADB dari traffic capture Windows.

---

## Fitur

- Kirim stats realtime ke LCD: CPU/GPU temp, usage, RAM, network, fan speed
- Ganti video display (push file MP4 dari PC ke cooler)
- Auto-convert video ke format yang kompatibel (ffmpeg)
- Stats loop sebagai heartbeat agar display tidak reset ke idle

---

## Desktop App

```bash
./install.sh               # pasang, tanpa sudo
./install.sh --autostart   # pasang + jalan otomatis saat login
./install.sh --uninstall
```

Butuh `pyside6`, `python-psutil`, `android-tools`, dan `ffmpeg` (`pyusb` diambil otomatis).

- Galeri media di cooler; tambah video/gambar lewat tombol atau drag & drop
- Pilih isi 6 slot informasi, warna teks, dan brightness
- Ambil gambar layar LCD yang sebenarnya
- Pilih GPU mana yang ditampilkan jika ada lebih dari satu
- Zona waktu jam LCD otomatis mengikuti PC
- Berjalan di system tray, tersambung ulang otomatis

Jangan jalankan CLI (`rog.py`) bersamaan dengan app — hanya satu proses yang bisa memegang cooler.

---

## Hardware yang Diuji

| Komponen | Detail |
|----------|--------|
| Cooler | ASUS ROG RYUO IV Standard (`0b05:1c76`) |
| CPU | AMD Ryzen 9 9950X3D |
| GPU | NVIDIA GeForce RTX 5080 |
| OS | Linux (Arch/Manjaro) |

---

## Cara Kerja

Cooler menjalankan **Android** di dalamnya dan berkomunikasi via dua channel USB:

- **HID endpoint `0x01`/`0x81`** — stats sensor + command (custom HTTP-like protocol)
- **ADB interface** — push file video ke `/sdcard/pcMedia/`

---

## Prerequisites

### 1. Python dependencies

```bash
pip install pyusb psutil
```

### 2. ADB

```bash
# Arch/Manjaro
sudo pacman -S android-tools

# Ubuntu/Debian
sudo apt install adb

# Fedora
sudo dnf install android-tools
```

### 3. ffmpeg (opsional, untuk auto-convert video)

```bash
# Arch/Manjaro
sudo pacman -S ffmpeg

# Ubuntu/Debian
sudo apt install ffmpeg

# Fedora
sudo dnf install ffmpeg
```

---

## Setup USB Permission

Buat udev rule agar tidak perlu `sudo`:

```bash
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="0b05", ATTR{idProduct}=="1c76", MODE="0666", TAG+="uaccess"' \
  | sudo tee /etc/udev/rules.d/99-rog-ryujin4.rules

sudo udevadm control --reload-rules
sudo udevadm trigger --attr-match=idVendor=0b05 --attr-match=idProduct=1c76
```

Verifikasi permission:
```bash
ls -la /dev/bus/usb/$(lsusb | grep "0b05:1c76" | awk '{print $2}' | tr -d :)/$(lsusb | grep "0b05:1c76" | awk '{print $4}' | tr -d :)
# Harus: crw-rw-rw-
```

---

## Penggunaan CLI

### Kirim stats + jaga display tetap aktif

```bash
python rog.py
```

### Ganti video display (push dari PC)

```bash
python rog.py /path/to/video.mp4
```

Script otomatis:
1. Convert video ke format kompatibel (1920×960, H.264, 30fps, max 5Mbps, max 30 detik)
2. Push ke cooler via ADB
3. Set sebagai display aktif
4. Jalankan stats loop

### Ganti ke file yang sudah ada di cooler

```bash
# File custom yang sudah pernah di-push
python rog.py nama_file.mp4

# Built-in files bawaan cooler
python rog.py RYUO_IV_HW_Info_01.mp4
```

---

## Format Video yang Didukung

| Parameter | Value |
|-----------|-------|
| Resolusi | 1920×960 |
| Codec | H.264 High Profile Level 5.0 |
| Frame rate | 30 fps |
| Bitrate | max 5 Mbps |
| Durasi | max 30 detik |
| Audio | tidak ada (strip otomatis) |

Convert manual jika perlu:

```bash
ffmpeg -i input.mp4 \
  -vf "scale=1920:960:force_original_aspect_ratio=decrease,pad=1920:960:(ow-iw)/2:(oh-ih)/2" \
  -c:v libx264 -profile:v high -level:v 5.0 \
  -r 30 -b:v 4M -maxrate 5M -bufsize 8M \
  -t 30 -pix_fmt yuv420p -an \
  output.mp4
```

---

## Konfigurasi Stats

Semua dibaca otomatis, tanpa root:

- **CPU**: `k10temp` (AMD) atau `coretemp` (Intel)
- **GPU**: `nvidia-smi` atau sysfs `amdgpu`. Pilih di tab Tampilan LCD, atau untuk CLI: `ROG_GPU=amd`
- **Kecepatan RAM**: kecepatan aktual dari data DMI (udev)
- **Motherboard**: sensor board jika driver Super I/O-nya aktif (`nct6775`, `nct6687`, `it87`, `asus_ec`);
  jika tidak, suhu chipset AMD (`prom21_xhci`) sebagai pengganti

---

## Troubleshooting

**`ROG Ryujin IV tidak ditemukan`**  
Cek udev rule sudah aktif dan re-plug USB cooler.

**`[Errno 19] No such device`**  
Device address berubah (normal setelah ADB push). Script auto-reconnect — jika terus terjadi, re-plug USB.

**Display blackscreen setelah ganti video**  
- Format video tidak kompatibel → biarkan auto-convert handle, atau convert manual
- Stats loop tidak jalan → jalankan `python rog.py` tanpa argumen setelah set display, atau langsung `python rog.py video.mp4` yang otomatis jalankan stats loop

**Display reset ke idle**  
Stats loop harus tetap jalan — cooler pakai `STATE` packet sebagai heartbeat. Jika Ctrl+C, display akan balik ke idle dalam beberapa detik.

**`adb devices` tidak detect cooler**  
```bash
adb kill-server
adb start-server
adb devices
```

---

## Struktur Protokol

```
HID packet (kelipatan 1024 bytes, padding \x00):
[0x5a] [panjang: 2 byte BE] VERB target version\r\n
                            SeqNumber=N\r\n
                            Date=timestamp_ms\r\n
                            ContentType=json\r\n
                            ContentLength=N\r\n
                            \r\n
                            {json_body} [checksum] [0x5a]

panjang  = seluruh frame, dari 0x5a pembuka sampai 0x5a penutup
checksum = (jumlah byte panjang + isi) mod 256
ACK      = "1 200" dengan AckNumber = SeqNumber + 1
           (POST transported tidak pernah di-ACK)

Media     : kirim nama file saja. Firmware menambahkan foldernya sendiri;
            prefix "pcMediaPreset/" membuat path dobel dan LCD hitam.
Stats     : suhu motherboard dibaca dari motherboard.temperature, clock GPU dari
            gpu.speed, clock RAM dari memory.speed.
Overlay   : sysinfoDisplay = 6 slot berurutan (kiri atas, kiri bawah, kanan atas,
            kanan tengah, kanan bawah, tengah). "" mengosongkan slot.
```

---

## Dependencies

| Package | Kegunaan |
|---------|----------|
| `pyusb` | Komunikasi USB HID langsung |
| `psutil` | CPU, RAM, sensor temp, fan |
| `adb` | Push file video ke Android di cooler |
| `ffmpeg` | Auto-convert video (opsional) |
| `nvidia-smi` | GPU stats untuk NVIDIA (opsional) |

---

## Lisensi

MIT
