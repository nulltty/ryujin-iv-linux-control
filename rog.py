#!/usr/bin/env python3
"""
ROG Ryujin IV - Linux Controller
Kirim stats + ganti display image
"""

import usb.core
import usb.util
import json
import time
import os
import signal
import subprocess

# Flag untuk graceful shutdown (systemd kirim SIGTERM saat stop/reboot)
_shutdown = False

def _handle_sigterm(signum, frame):
    global _shutdown
    _shutdown = True

signal.signal(signal.SIGTERM, _handle_sigterm)


# Cache path sysfs dGPU AMD supaya tidak scan ulang tiap detik
_AMD_GPU_PATH = None

def _find_amd_dgpu() -> str | None:
    """
    Cari dGPU AMD via sysfs: vendor 0x1002, pilih yang VRAM paling besar
    (membedakan RX 9070 XT dari iGPU Raphael yang share RAM).
    Return path ke .../cardN/device atau None.
    """
    global _AMD_GPU_PATH
    if _AMD_GPU_PATH and os.path.exists(_AMD_GPU_PATH):
        return _AMD_GPU_PATH

    import glob
    best, best_vram = None, -1
    for dev in glob.glob('/sys/class/drm/card[0-9]*/device'):
        try:
            with open(os.path.join(dev, 'vendor')) as f:
                if f.read().strip() != '0x1002':
                    continue
            if not os.path.exists(os.path.join(dev, 'gpu_busy_percent')):
                continue
            vram_path = os.path.join(dev, 'mem_info_vram_total')
            vram = 0
            if os.path.exists(vram_path):
                with open(vram_path) as f:
                    vram = int(f.read().strip())
            if vram > best_vram:
                best, best_vram = dev, vram
        except Exception:
            continue

    _AMD_GPU_PATH = best
    return best


def _read_sysfs_int(path: str, default: int = 0) -> int:
    try:
        with open(path) as f:
            return int(f.read().strip())
    except Exception:
        return default


# Cache backend GPU yang terdeteksi: 'nvidia', 'amd', atau None
_GPU_BACKEND = 'unset'

def _detect_gpu_backend() -> str | None:
    """
    Deteksi sekali GPU mana yang tersedia:
    - 'nvidia' jika nvidia-smi ada dan bisa jalan (driver loaded)
    - 'amd'    jika ada dGPU amdgpu di sysfs
    Jika keduanya ada, NVIDIA diprioritaskan (biasanya jadi primary
    di sistem hybrid) — ubah urutan cek jika mau sebaliknya.
    """
    global _GPU_BACKEND
    if _GPU_BACKEND != 'unset':
        return _GPU_BACKEND

    import shutil
    backend = None

    if shutil.which('nvidia-smi'):
        try:
            subprocess.check_output(
                ['nvidia-smi', '-L'], timeout=3,
                text=True, stderr=subprocess.DEVNULL
            )
            backend = 'nvidia'
        except Exception:
            pass  # binary ada tapi driver tidak jalan → coba AMD

    if backend is None and _find_amd_dgpu():
        backend = 'amd'

    _GPU_BACKEND = backend
    print(f"  [info] GPU backend: {backend or 'tidak terdeteksi'}")
    return backend


def _collect_gpu_nvidia() -> dict:
    """Baca stats GPU NVIDIA via nvidia-smi (GPU 0)."""
    out = subprocess.check_output(
        ['nvidia-smi',
         '--query-gpu=temperature.gpu,utilization.gpu,fan.speed,power.draw,memory.used,memory.total',
         '--format=csv,noheader,nounits',
         '--id=0'],
        timeout=2, text=True
    ).strip()
    parts = [p.strip() for p in out.split(',')]

    def _num(s, cast=int):
        # nvidia-smi bisa return "[N/A]" (misal fan di laptop)
        try:
            return cast(float(s))
        except ValueError:
            return 0

    return {
        "temperature": _num(parts[0]),
        "load":        _num(parts[1]),
        "fan":         _num(parts[2]),
        "power":       _num(parts[3]),
        "mem_used":    _num(parts[4]),
        "mem_total":   _num(parts[5]),
    }


def _collect_gpu_amd() -> dict:
    """Baca stats dGPU AMD via sysfs amdgpu."""
    import glob
    stats = {"temperature": 0, "load": 0, "fan": 0, "power": 0,
             "mem_used": 0, "mem_total": 0}

    gpu = _find_amd_dgpu()
    if not gpu:
        return stats

    stats["load"]      = _read_sysfs_int(os.path.join(gpu, 'gpu_busy_percent'))
    stats["mem_used"]  = _read_sysfs_int(os.path.join(gpu, 'mem_info_vram_used'))  // (1024 * 1024)
    stats["mem_total"] = _read_sysfs_int(os.path.join(gpu, 'mem_info_vram_total')) // (1024 * 1024)

    hwmons = glob.glob(os.path.join(gpu, 'hwmon', 'hwmon*'))
    if hwmons:
        hw = hwmons[0]

        # Temp: prefer sensor berlabel 'edge', fallback temp1_input
        temp_path = os.path.join(hw, 'temp1_input')
        for lbl in glob.glob(os.path.join(hw, 'temp*_label')):
            try:
                with open(lbl) as f:
                    if f.read().strip() == 'edge':
                        temp_path = lbl.replace('_label', '_input')
                        break
            except Exception:
                pass
        stats["temperature"] = _read_sysfs_int(temp_path) // 1000  # milidegree → °C

        # Fan RPM (0 saat zero-RPM mode, normal)
        stats["fan"] = _read_sysfs_int(os.path.join(hw, 'fan1_input'))

        # Power (µW → W); RDNA3/4 pakai power1_input, lama pakai power1_average
        for pfile in ('power1_input', 'power1_average'):
            p = _read_sysfs_int(os.path.join(hw, pfile))
            if p > 0:
                stats["power"] = p // 1_000_000
                break

    return stats


def _collect_gpu_stats() -> dict:
    """Deteksi backend lalu ambil stats GPU. Aman: return nol jika gagal."""
    try:
        backend = _detect_gpu_backend()
        if backend == 'nvidia':
            return _collect_gpu_nvidia()
        if backend == 'amd':
            return _collect_gpu_amd()
    except Exception:
        pass
    return {"temperature": 0, "load": 0, "fan": 0, "power": 0,
            "mem_used": 0, "mem_total": 0}

VENDOR_ID  = 0x0b05   # ASUSTek Computer, Inc.
PRODUCT_ID = 0x1c76   # ROG RYUO IV Standard
# lsusb: Bus 001 Device 006 — terhubung via ASMedia ASM1074 HS Hub (174c:2074)
USB_BUS    = 1
USB_DEV    = 6

STATS_EP_OUT = 0x01   # stats + POST commands
STATS_EP_IN  = 0x81   # ACK responses
HID_IFACE    = 0      # interface untuk stats/commands
PACKET_SIZE  = 1024

# Built-in media files di cooler (ada di /sdcard/pcMediaPreset/)
BUILTIN_MEDIA = [
    "pcMediaPreset/RYUO_IV_HW_Info_01.mp4",
    "pcMediaPreset/RYUO_IV_HW_Info_02.mp4",
    "pcMediaPreset/RYUO_IV_HW_Info_03.mp4",
    "pcMediaPreset/RYUO_IV_HW_Info_04.mp4",
    "pcMediaPreset/RYUO_IV_HW_Info_05.mp4",
]

def _build_packet(type_byte: int, verb: str, body: dict) -> bytes:
    json_str  = json.dumps(body, separators=(',', ':')).encode()
    seq       = int(time.time() * 1000) % 100000
    date_ms   = int(time.time() * 1000)

    # ContentLength = len(json) tanpa +1, tapi tambah \x00 setelah json
    # supaya closing Z tidak "memakan" karakter terakhir saat cooler parse
    headers = (
        f"{verb}\r\n"
        f"SeqNumber={seq}\r\n"
        f"Date={date_ms}\r\n"
        f"ContentType=json\r\n"
        f"ContentLength={len(json_str)}\r\n"
        f"\r\n"
    ).encode()

    content  = headers + json_str + b'\x00'   # null byte sebagai separator sebelum closing Z
    len_byte = (len(content) + 1) % 256
    prefix   = bytes([0x5a, type_byte, len_byte])
    message  = prefix + content + b'\x5a'

    padded_size = ((len(message) + 1023) // 1024) * 1024
    return message.ljust(padded_size, b'\x00')


def _read_response(dev, timeout_ms: int = 3000) -> dict | None:
    """Read ACK / response dari cooler. Return None jika timeout atau error."""
    try:
        data = dev.read(STATS_EP_IN, PACKET_SIZE, timeout=timeout_ms)
        text = bytes(data).decode('utf-8', errors='replace').rstrip('\x00')
        sep = text.find('\r\n\r\n')
        if sep > 0:
            body = text[sep+4:].rstrip('Z\x00')
            if body.startswith('{'):
                return json.loads(body)
    except usb.core.USBTimeoutError:
        print("  [warn] No response from cooler (timeout) — continuing")
    except usb.core.USBError as e:
        print(f"  [warn] Read error: {e} — continuing")
    return None



def _convert_for_cooler(input_path: str) -> str:
    """
    Convert video ke format yang kompatibel dengan Rockchip player di cooler:
    - 1920x960, H.264 High L5.0, 30fps, max 5Mbps, max 30 detik, no audio
    Return path output (tmp file jika perlu convert, original jika sudah ok).
    """
    import shutil, tempfile

    # Cek apakah ffprobe tersedia
    if not shutil.which('ffprobe') or not shutil.which('ffmpeg'):
        print("  [warn] ffmpeg/ffprobe tidak ditemukan, skip convert")
        return input_path

    # Cek format existing
    try:
        out = subprocess.check_output(
            ['ffprobe', '-v', 'quiet', '-show_streams',
             '-select_streams', 'v:0', input_path],
            text=True, stderr=subprocess.STDOUT
        )
        width      = int(next((l.split('=')[1] for l in out.splitlines() if l.startswith('width=')), 0))
        height     = int(next((l.split('=')[1] for l in out.splitlines() if l.startswith('height=')), 0))
        fps_raw    = next((l.split('=')[1] for l in out.splitlines() if l.startswith('r_frame_rate=')), '0/1')
        num, den   = map(int, fps_raw.split('/'))
        fps        = num / den if den else 0
        bitrate    = int(next((l.split('=')[1] for l in out.splitlines() if l.startswith('bit_rate=')), 0))
        duration   = float(next((l.split('=')[1] for l in out.splitlines() if l.startswith('duration=')), 0))
        codec      = next((l.split('=')[1] for l in out.splitlines() if l.startswith('codec_name=')), '')
        profile    = next((l.split('=')[1] for l in out.splitlines() if l.startswith('profile=')), '')
        level      = int(next((l.split('=')[1] for l in out.splitlines() if l.startswith('level=')), 0))
        # Cek audio stream
        has_audio  = 'codec_type=audio' in subprocess.check_output(
            ['ffprobe', '-v', 'quiet', '-show_streams', input_path],
            text=True, stderr=subprocess.STDOUT
        )
    except Exception as e:
        print(f"  [warn] ffprobe error: {e}, skip convert")
        return input_path

    MAX_BITRATE  = 5_000_000
    MAX_DURATION = 30.0

    needs_convert = any([
        width != 1920 or height != 960,
        fps != 30.0,
        bitrate > MAX_BITRATE,
        duration > MAX_DURATION,
        codec != 'h264',
        profile.lower() != 'high',
        level != 50,
        has_audio,
    ])

    if not needs_convert:
        print(f"  [info] Format OK ({width}x{height} {fps:.0f}fps {bitrate//1000}kbps {duration:.1f}s), skip convert")
        return input_path

    print(f"  [info] Converting: {width}x{height} {fps:.0f}fps {bitrate//1000}kbps {duration:.1f}s")
    print(f"         → 1920x960 30fps max5Mbps max{MAX_DURATION:.0f}s H.264 High L5.0")

    tmp = tempfile.NamedTemporaryFile(suffix='.mp4', delete=False)
    tmp.close()

    cmd = [
        'ffmpeg', '-y', '-i', input_path,
        '-vf', 'scale=1920:960:force_original_aspect_ratio=decrease,'
               'pad=1920:960:(ow-iw)/2:(oh-ih)/2',
        '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '5.0',
        '-r', '30',
        '-b:v', '4M', '-maxrate', '5M', '-bufsize', '8M',
        '-t', str(min(duration, MAX_DURATION)),
        '-pix_fmt', 'yuv420p',
        '-an',
        '-movflags', '+faststart',
        tmp.name
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"  [warn] ffmpeg error: {result.stderr[-200:]}")
        return input_path

    orig_size    = os.path.getsize(input_path)
    convert_size = os.path.getsize(tmp.name)
    print(f"  [info] Convert done: {orig_size//1024}KB → {convert_size//1024}KB")
    return tmp.name


class RyujinIV:
    def __init__(self):
        self.dev = self._connect()
        self._seq = 1

    @staticmethod
    def _prepare_and_claim(dev, attempts: int = 5, delay: float = 1.0):
        """
        Detach kernel driver (usbhid) dari interface 0 lalu claim.
        Retry beberapa kali karena usbhid bisa rebind di sela detach→claim.
        EBUSY biasanya berarti proses lain memegang interface (misal
        service systemd yang masih jalan, atau instance script lain).
        """
        last_err = None
        for attempt in range(1, attempts + 1):
            # Detach usbhid dari interface 0 (jangan sentuh interface 1 / ADB)
            try:
                if dev.is_kernel_driver_active(HID_IFACE):
                    dev.detach_kernel_driver(HID_IFACE)
            except usb.core.USBError as e:
                print(f"  [warn] detach_kernel_driver gagal: {e} "
                      f"(butuh root / udev rule?)")

            # Jangan reset() — memutus ADB dan mengubah address device
            try:
                dev.set_configuration()
            except usb.core.USBError:
                pass  # sudah ter-set atau dipegang proses lain

            try:
                usb.util.claim_interface(dev, HID_IFACE)
                return
            except usb.core.USBError as e:
                last_err = e
                if e.errno == 16:  # EBUSY
                    print(f"  [warn] Interface {HID_IFACE} busy "
                          f"(attempt {attempt}/{attempts}). Kemungkinan ada "
                          f"instance lain yang jalan — cek: "
                          f"systemctl status rog-cooler")
                    time.sleep(delay)
                    continue
                raise

        raise RuntimeError(
            f"Gagal claim interface {HID_IFACE} setelah {attempts}x percobaan: "
            f"{last_err}. Hentikan proses lain dulu "
            f"(sudo systemctl stop rog-cooler) atau cek dengan: "
            f"sudo lsof /dev/bus/usb/{dev.bus:03d}/{dev.address:03d}"
        )

    def _connect(self, retry_forever: bool = True, retry_interval: float = 5.0):
        # Saat boot, cooler bisa saja belum ter-enumerate. Tunggu sampai muncul.
        dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
        while dev is None:
            if not retry_forever or _shutdown:
                raise RuntimeError("ROG Ryujin IV tidak ditemukan (0b05:1c76). Cek koneksi USB.")
            print(f"  [wait] Device 0b05:1c76 belum terdeteksi, retry {retry_interval:.0f}s...")
            time.sleep(retry_interval)
            dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)

        if dev.bus != USB_BUS or dev.address != USB_DEV:
            print(f"  [warn] Device di Bus {dev.bus:03d} Dev {dev.address:03d}, "
                  f"bukan Bus {USB_BUS:03d} Dev {USB_DEV:03d} — lanjut saja")

        self._prepare_and_claim(dev)
        print(f"Connected: {dev.manufacturer} {dev.product}")
        return dev

    def close(self):
        try:
            usb.util.release_interface(self.dev, HID_IFACE)
        except usb.core.USBError:
            pass

    def set_brightness(self, value: int = 255):
        """
        Set brightness LCD cooler via ADB (0-255).
        Path sysfs backlight ini spesifik firmware Ryuo/Ryujin IV.
        """
        value = max(0, min(255, int(value)))
        result = subprocess.run(
            ["adb", "shell",
             f"echo {value} > /sys/devices/platform/backlight/backlight/backlight/brightness"],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode != 0:
            raise RuntimeError(f"Set brightness gagal: {result.stderr.strip() or result.stdout.strip()}")
        print(f"  [info] Brightness diset ke {value}")

    def _reconnect_if_needed(self):
        """Re-find device jika handle sudah tidak valid (address berubah setelah ADB)."""
        try:
            self.dev.ctrl_transfer(0x80, 0x00, 0, 0, 18, timeout=200)
        except usb.core.USBError:
            dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
            if dev is None:
                raise RuntimeError("Device tidak ditemukan saat reconnect.")
            self._prepare_and_claim(dev)
            self.dev = dev

    def _post(self, verb_name: str, body: dict, type_byte: int = 0x00,
        read_response: bool = True) -> dict | None:
        self._reconnect_if_needed()
        packet = _build_packet(type_byte, f"POST {verb_name} 1", body)
        self.dev.write(STATS_EP_OUT, packet)
        if read_response:
            return _read_response(self.dev)
        return None

    def send_stats(self, stats: dict):
        body = dict(stats)
        body['timestamp'] = int(time.time() * 1000)
        packet = _build_packet(type_byte=0x03, verb="STATE all 1", body=body)
        try:
            self.dev.write(STATS_EP_OUT, packet)
        except usb.core.USBError:
            self._reconnect_if_needed()
            self.dev.write(STATS_EP_OUT, packet)
        self._seq += 1

    def set_display_video(self, local_mp4: str, extra_media: list[str] | None = None):
        """
        Ganti video yang ditampilkan di LCD cooler.

        Args:
            local_mp4:    Path file MP4 di PC (akan di-push ke cooler).
            extra_media:  List nama file lain yang sudah ada di cooler
                          untuk dimasukkan ke playlist setelah file baru.
                          Default: pakai builtin media files.
        """
        # Auto-convert ke format yang kompatibel dengan cooler
        converted_path = _convert_for_cooler(local_mp4)
        filename    = os.path.basename(local_mp4)   # nama asli untuk playlist
        upload_path = converted_path                  # path yang di-push (mungkin tmp)
        file_size   = os.path.getsize(upload_path)
        device_path = f"/sdcard/pcMedia/{filename}"

        # --- Step 1: POST transport ---
        # Beritahu cooler bahwa kita akan mengirim file
        print(f"[1/4] Notifying cooler: {filename} ({file_size} bytes)")
        resp = self._post("transport", {
            "type":     "media",
            "fileSize": file_size,
            "fileName": filename,
        })
        if resp and resp.get("state") != "success":
            raise RuntimeError(f"Cooler menolak transport request: {resp}")
        print(f"      Cooler ready, blockMaxSize={resp.get('blockMaxSize') if resp else 'unknown'}")

        # --- Step 2: ADB push ---
        print(f"[2/4] Pushing file via ADB...")
        result = subprocess.run(
            ["adb", "push", upload_path, device_path],
            capture_output=True, text=True
        )
        if result.returncode != 0:
            raise RuntimeError(f"ADB push gagal:\n{result.stderr}")
        print(f"      Pushed: {result.stdout.strip()}")
        # Hapus tmp file convert jika ada
        if converted_path != local_mp4:
            try:
                os.unlink(converted_path)
            except Exception:
                pass

        # --- Step 3: POST transported ---
        # Konfirmasi bahwa file sudah terkirim
        print(f"[3/4] Confirming transfer complete...")
        self._post("transported", {
            "md5":      "todo",   # Armoury Crate juga mengirim "todo" - tidak diverifikasi
            "fileName": filename,
        }, read_response=False)

        # --- Step 4: POST waterBlockScreenId ---
        # Set playlist: file baru di index 0 agar tampil pertama
        print(f"[4/4] Setting display playlist...")
        playlist = [filename] + (extra_media if extra_media is not None else BUILTIN_MEDIA)

        self._post("waterBlockScreenId", {
            "id":         "Customization",
            "screenMode": "Full Screen",
            "playMode":   "Single",
            "media":      playlist,
            "settings": {
                "titleColor":   "#E5252B",
                "contentColor": "#FFFFFF",
                "filter":       {"value": None, "opacity": 100},
                "badges":       [],
            },
            "sysinfoDisplay": [
                "CPU Temperature",
                "GPU Temperature",
                "CPU Usage",
                "Motherboard Temperature",
                "GPU Usage",
                "Date&Time",
            ],
        }, type_byte=0x02, read_response=False)

        print(f"Done! '{filename}' sekarang tampil di LCD.")

    def set_active_media(self, filename: str):
        """
        Ganti tampilan LCD ke file yang SUDAH ADA di cooler — tanpa push.

        Args:
            filename: nama file di /sdcard/pcMedia/, contoh "RYUO_IV_HW_Info_01.mp4"
        """
        playlist = [filename] + [m for m in BUILTIN_MEDIA if m != filename]

        self._post("waterBlockScreenId", {
            "id":         "Customization",
            "screenMode": "Full Screen",
            "playMode":   "Single",
            "media":      playlist,
            "settings": {
                "titleColor":   "#E5252B",
                "contentColor": "#FFFFFF",
                "filter":       {"value": None, "opacity": 100},
                "badges":       [],
            },
            "sysinfoDisplay": [
                "CPU Temperature",
                "GPU Temperature",
                "CPU Usage",
                "Motherboard Temperature",
                "GPU Usage",
                "Date&Time",
            ],
        }, type_byte=0x02, read_response=False)

        print(f"Done! '{filename}' sekarang tampil di LCD.")

    def run_stats_loop(self, interval: float = 1.0):
        """Loop utama untuk kirim stats tiap `interval` detik.
        Tahan terhadap USB error (auto-reconnect) dan berhenti rapi
        saat menerima SIGTERM (systemd stop) atau Ctrl+C.
        """
        import psutil
        print("Starting stats loop. Ctrl+C / SIGTERM to stop.")
        try:
            while not _shutdown:
                try:
                    stats = self._collect_stats()
                    self.send_stats(stats)
                except usb.core.USBError as e:
                    # Device sempat hilang (misal setelah ADB restart / suspend)
                    print(f"  [warn] USB error di loop: {e} — mencoba reconnect...")
                    try:
                        self.dev = self._connect()
                    except Exception as e2:
                        print(f"  [warn] Reconnect gagal: {e2} — retry nanti")
                        time.sleep(5)
                        continue
                time.sleep(interval)
        except KeyboardInterrupt:
            pass
        print("\nStopped.")

    @staticmethod
    def _collect_stats() -> dict:
        import psutil, subprocess, re

        cpu   = psutil.cpu_percent(interval=None)
        mem   = psutil.virtual_memory()
        net   = psutil.net_io_counters()
        freq  = psutil.cpu_freq()

        # CPU temp dari k10temp (AMD Ryzen) — pakai Tctl
        cpu_temp = 0
        try:
            temps = psutil.sensors_temperatures()
            k10 = temps.get('k10temp', [])
            for s in k10:
                if s.label == 'Tctl':
                    cpu_temp = int(s.current)
                    break
        except Exception:
            pass

        # GPU — auto-detect NVIDIA (nvidia-smi) atau AMD (sysfs amdgpu)
        g = _collect_gpu_stats()
        gpu_temp      = g["temperature"]
        gpu_load      = g["load"]
        gpu_fan       = g["fan"]
        gpu_power     = g["power"]
        gpu_mem_used  = g["mem_used"]
        gpu_mem_total = g["mem_total"]

        # RAM speed dari spd5118 (DDR5) — ambil rata-rata yang non-zero
        mem_temp = 0
        try:
            temps = psutil.sensors_temperatures()
            spd = [s.current for s in temps.get('spd5118', []) if s.current > 0]
            if spd:
                mem_temp = int(sum(spd) / len(spd))
        except Exception:
            pass

        fans = []
        try:
            for name, entries in psutil.sensors_fans().items():
                for entry in entries:
                    fans.append({
                        "onBoard": True,
                        "name":    entry.label or name,
                        "value":   int(entry.current),
                    })
        except Exception:
            pass

        return {
            "network": {
                "upload":   int(net.bytes_sent / 1024),
                "download": int(net.bytes_recv / 1024),
            },
            "memory": {
                "total":       int(mem.total   / 1024 / 1024),
                "used":        int(mem.used    / 1024 / 1024),
                "load":        int(mem.percent),
                "temperature": mem_temp,
                "speed":       3200,  # DDR5-6000 (sesuaikan jika beda)
            },
            "cpu": {
                "load":               int(cpu),
                "temperature":        cpu_temp,
                "temperaturePackage": cpu_temp,
                "speedAverage":       int(freq.current) if freq else 0,
                "power":              0,
                "voltage":            0,
                "usage":              int(cpu),
            },
            "gpu": {
                "hasDedicated": gpu_mem_total > 0 or gpu_load > 0 or gpu_temp > 0,
                "load":         gpu_load,
                "temperature":  gpu_temp,
                "fan":          gpu_fan,
                "readSpeed":    gpu_mem_used,
                "writeSpeed":   gpu_mem_total,
            },
            "fans":               fans,
            "chipsetTemperature": 0,
        }


# ── CLI / service usage ─────────────────────────────────────────────────────
if __name__ == "__main__":
    import sys

    cooler = RyujinIV()

    # Prioritas: argumen CLI > env var ROG_DEFAULT_MEDIA (dipakai oleh systemd)
    arg = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("ROG_DEFAULT_MEDIA")

    if arg:
        # Retry beberapa kali — di awal boot, perintah pertama ke cooler
        # kadang belum diterima (firmware masih init). Tanpa media aktif,
        # layar cuma hitam.
        for attempt in range(1, 4):
            try:
                if os.path.isfile(arg):
                    cooler.set_display_video(arg)
                else:
                    cooler.set_active_media(arg)
                print(f"  [info] Media aktif: {arg}")
                break
            except Exception as e:
                print(f"  [warn] Gagal set media '{arg}' "
                      f"(attempt {attempt}/3): {e}")
                time.sleep(3)
        else:
            # Gagal semua — stats loop tetap jalan supaya service tidak mati
            print(f"  [warn] Menyerah set media '{arg}', lanjut stats loop")

    # Brightness LCD via ADB (default 255 = maksimal). Set ROG_BRIGHTNESS=0
    # untuk skip. ADB butuh waktu detect device saat boot → retry.
    brightness = int(os.environ.get("ROG_BRIGHTNESS", "255"))
    if brightness > 0:
        for attempt in range(1, 4):
            try:
                cooler.set_brightness(brightness)
                break
            except Exception as e:
                print(f"  [warn] Set brightness gagal (attempt {attempt}/3): {e}")
                time.sleep(3)
        else:
            print("  [warn] Menyerah set brightness, lanjut stats loop")

    # Stats loop tetap jalan (ini yang jaga display tidak reset)
    cooler.run_stats_loop()

    cooler.close()
