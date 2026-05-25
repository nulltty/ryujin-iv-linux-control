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

## Cek USB Bus/Device ID

```bash
lsusb | grep "0b05:1c76"
# Contoh output:
# Bus 001 Device 006: ID 0b05:1c76 ASUSTek Computer, Inc. ROG RYUO IV Standard
```

Sesuaikan konstanta di `rog.py` jika berbeda:

```python
USB_BUS = 1   # angka setelah "Bus"
USB_DEV = 6   # angka setelah "Device"
```

> **Catatan:** `USB_DEV` bisa berubah setiap reboot atau re-plug. Script tetap berjalan karena deteksi utama pakai VID:PID — nilai ini hanya untuk warning jika device ada di posisi berbeda.

---

## Penggunaan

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
python rog.py pcMediaPreset/RYUO_IV_HW_Info_01.mp4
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

Edit fungsi `_collect_stats()` di `rog.py` untuk menyesuaikan hardware:

### CPU Temperature (AMD)
Menggunakan `k10temp` — sudah otomatis untuk Ryzen.  
Untuk Intel, ganti ke:
```python
for s in psutil.sensors_temperatures().get('coretemp', []):
    if 'Package' in s.label:
        cpu_temp = int(s.current)
        break
```

### GPU Temperature (NVIDIA)
Menggunakan `nvidia-smi --id=0` (GPU pertama).  
Untuk multi-GPU, ganti `--id=0` ke index GPU yang diinginkan.

### GPU Temperature (AMD)
Ganti bagian nvidia-smi dengan:
```python
for s in psutil.sensors_temperatures().get('amdgpu', []):
    gpu_temp = int(s.current)
    break
```

### RAM Speed
Hardcode di `_collect_stats()`:
```python
"speed": 6000,  # sesuaikan dengan spec RAM kamu
```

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
HID packet (1024 bytes):
[0x5a] [type] [len%256] VERB target version\r\n
                        SeqNumber=N\r\n
                        Date=timestamp_ms\r\n
                        ContentType=json\r\n
                        ContentLength=N\r\n
                        \r\n
                        {json_body}\x00[0x5a][padding...]

type: 0x03 = STATE (stats)
      0x02 = POST waterBlockScreenId
      0x00 = POST transport/transported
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
