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
import subprocess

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

    def _connect(self):
        dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
        if dev is None:
            raise RuntimeError("ROG Ryujin IV tidak ditemukan (0b05:1c76). Cek koneksi USB.")

        if dev.bus != USB_BUS or dev.address != USB_DEV:
            print(f"  [warn] Device di Bus {dev.bus:03d} Dev {dev.address:03d}, "
                  f"bukan Bus {USB_BUS:03d} Dev {USB_DEV:03d} — lanjut saja")

        # Hanya detach interface 0 (HID stats) — jangan sentuh interface 1 (ADB)
        # agar ADB daemon tidak putus
        try:
            if dev.is_kernel_driver_active(HID_IFACE):
                dev.detach_kernel_driver(HID_IFACE)
        except usb.core.USBError:
            pass

        # Jangan reset() — reset memutus ADB dan membuat device address berubah
        # set_configuration tanpa reset sudah cukup
        try:
            dev.set_configuration()
        except usb.core.USBError:
            pass  # sudah ter-set, abaikan

        usb.util.claim_interface(dev, HID_IFACE)
        print(f"Connected: {dev.manufacturer} {dev.product}")
        return dev

    def close(self):
        try:
            usb.util.release_interface(self.dev, HID_IFACE)
        except usb.core.USBError:
            pass

    def _reconnect_if_needed(self):
        """Re-find device jika handle sudah tidak valid (address berubah setelah ADB)."""
        try:
            self.dev.ctrl_transfer(0x80, 0x00, 0, 0, 18, timeout=200)
        except usb.core.USBError:
            dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
            if dev is None:
                raise RuntimeError("Device tidak ditemukan saat reconnect.")
            try:
                if dev.is_kernel_driver_active(HID_IFACE):
                    dev.detach_kernel_driver(HID_IFACE)
            except usb.core.USBError:
                pass
            try:
                dev.set_configuration()
            except usb.core.USBError:
                pass
            usb.util.claim_interface(dev, HID_IFACE)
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
        """Loop utama untuk kirim stats tiap `interval` detik."""
        import psutil
        print("Starting stats loop. Ctrl+C to stop.")
        try:
            while True:
                stats = self._collect_stats()
                self.send_stats(stats)
                time.sleep(interval)
        except KeyboardInterrupt:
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

        # GPU — nvidia-smi, ambil GPU 0 (RTX 5080, primary display)
        gpu_temp = gpu_load = gpu_fan = gpu_power = 0
        gpu_mem_used = gpu_mem_total = 0
        try:
            out = subprocess.check_output(
                ['nvidia-smi',
                '--query-gpu=temperature.gpu,utilization.gpu,fan.speed,power.draw,memory.used,memory.total',
                '--format=csv,noheader,nounits',
                '--id=0'],
                timeout=2, text=True
            ).strip()
            parts = [p.strip() for p in out.split(',')]
            gpu_temp      = int(parts[0])
            gpu_load      = int(parts[1])
            gpu_fan       = int(parts[2])
            gpu_power     = int(float(parts[3]))
            gpu_mem_used  = int(parts[4])
            gpu_mem_total = int(parts[5])
        except Exception:
            pass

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
                "hasDedicated": True,
                "load":         gpu_load,
                "temperature":  gpu_temp,
                "fan":          gpu_fan,
                "readSpeed":    gpu_mem_used,
                "writeSpeed":   gpu_mem_total,
            },
            "fans":               fans,
            "chipsetTemperature": 0,
        }


# ── CLI usage ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import sys, threading

    cooler = RyujinIV()

    if len(sys.argv) > 1:
        arg = sys.argv[1]
        # Set display dulu
        if os.path.isfile(arg):
            cooler.set_display_video(arg)
        else:
            cooler.set_active_media(arg)

    # Stats loop tetap jalan (ini yang jaga display tidak reset)
    cooler.run_stats_loop()

    cooler.close()
