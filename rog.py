#!/usr/bin/env python3
"""
ROG Ryujin IV - Linux Controller
Kirim stats + ganti display image
"""

import usb.core
import usb.util
import functools
import glob
import json
import os
import re
import time
import shlex
import shutil
import signal
import subprocess
import tempfile

# Flag untuk graceful shutdown saat SIGTERM
_shutdown = False

def _handle_sigterm(signum, frame):
    global _shutdown
    _shutdown = True


def _read_sysfs(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


def _read_sysfs_int(path: str, default: int = 0) -> int:
    try:
        return int(_read_sysfs(path))
    except ValueError:
        return default


# ── GPU ─────────────────────────────────────────────────────────────────────
# 'auto' atau id dari list_gpus(). Awalan juga cocok: 'amd' = GPU AMD pertama.
GPU_PREFERENCE = os.environ.get('ROG_GPU', 'auto')

_gpus: list[dict] = []
_gpus_scanned = float('-inf')


def _amd_gpu_name(dev: str) -> str:
    """Nama pemasaran dari database libdrm, mis. 'Radeon RX 9070 XT'."""
    device   = _read_sysfs(f'{dev}/device').removeprefix('0x').upper()
    revision = _read_sysfs(f'{dev}/revision').removeprefix('0x').upper()
    for line in _read_sysfs('/usr/share/libdrm/amdgpu.ids').splitlines():
        parts = [x.strip() for x in line.split(',', 2)]
        if len(parts) == 3 and parts[0].upper() == device and parts[1].upper() == revision:
            return parts[2].removeprefix('AMD ')
    return f'AMD GPU {device}'


def _scan_gpus() -> list[dict]:
    gpus = []
    if shutil.which('nvidia-smi'):
        try:
            out = subprocess.check_output(
                ['nvidia-smi', '--query-gpu=uuid,name', '--format=csv,noheader'],
                timeout=5, text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                uuid, _, name = line.partition(', ')
                gpus.append({'id': f'nvidia:{uuid}', 'handle': uuid,
                             'name': name.removeprefix('NVIDIA ')})
        except (OSError, subprocess.SubprocessError):
            pass  # binary ada tapi driver tidak jalan

    amd = []
    for dev in glob.glob('/sys/class/drm/card[0-9]*/device'):
        if (_read_sysfs(f'{dev}/vendor') == '0x1002'
                and os.path.exists(f'{dev}/gpu_busy_percent')):
            path = os.path.realpath(dev)   # alamat PCI stabil, nomor cardN tidak
            amd.append({'id': f'amd:{os.path.basename(path)}', 'handle': path,
                        'name': _amd_gpu_name(path)})
    # VRAM terbesar dulu, supaya dGPU menang atas iGPU
    amd.sort(key=lambda g: -_read_sysfs_int(f"{g['handle']}/mem_info_vram_total"))
    return gpus + amd


def list_gpus() -> list[dict]:
    """GPU yang bisa dibaca: [{'id', 'handle', 'name'}]; urutan = prioritas auto."""
    global _gpus, _gpus_scanned
    # Selama kosong, scan ulang berkala: driver bisa belum siap saat login
    if not _gpus and time.monotonic() - _gpus_scanned > 30:
        _gpus = _scan_gpus()
        _gpus_scanned = time.monotonic()
    return _gpus


def active_gpu() -> dict | None:
    gpus = list_gpus()
    return next((g for g in gpus if g['id'].startswith(GPU_PREFERENCE)),
                gpus[0] if gpus else None)


GPU_FIELDS = ('temperature', 'load', 'fan', 'power', 'mem_used', 'mem_total', 'clock')


def _collect_gpu_nvidia(uuid: str) -> dict:
    out = subprocess.check_output(
        ['nvidia-smi',
         '--query-gpu=temperature.gpu,utilization.gpu,fan.speed,power.draw,'
         'memory.used,memory.total,clocks.gr',
         '--format=csv,noheader,nounits', f'--id={uuid}'],
        timeout=2, text=True)

    def _num(value: str) -> int:
        try:
            return int(float(value))
        except ValueError:
            return 0   # "[N/A]", misal fan di laptop

    return dict(zip(GPU_FIELDS, map(_num, out.split(','))))


def _collect_gpu_amd(dev: str) -> dict:
    hw = next(iter(glob.glob(f'{dev}/hwmon/hwmon*')), '')
    temp = f'{hw}/temp1_input'
    for label in glob.glob(f'{hw}/temp*_label'):
        if _read_sysfs(label) == 'edge':
            temp = label.replace('_label', '_input')
    # RDNA3/4 pakai power1_input, yang lama power1_average
    power = (_read_sysfs_int(f'{hw}/power1_input')
             or _read_sysfs_int(f'{hw}/power1_average'))
    return {
        'temperature': _read_sysfs_int(temp) // 1000,
        'load':        _read_sysfs_int(f'{dev}/gpu_busy_percent'),
        'fan':         _read_sysfs_int(f'{hw}/fan1_input'),
        'power':       power // 1_000_000,
        'mem_used':    _read_sysfs_int(f'{dev}/mem_info_vram_used') >> 20,
        'mem_total':   _read_sysfs_int(f'{dev}/mem_info_vram_total') >> 20,
        'clock':       _read_sysfs_int(f'{hw}/freq1_input') // 1_000_000,
    }


def _collect_gpu_stats() -> dict:
    """Stats GPU terpilih; nol semua jika tidak ada atau gagal dibaca."""
    gpu = active_gpu()
    try:
        if gpu:
            collect = (_collect_gpu_nvidia if gpu['id'].startswith('nvidia:')
                       else _collect_gpu_amd)
            return dict.fromkeys(GPU_FIELDS, 0) | collect(gpu['handle'])
    except (OSError, subprocess.SubprocessError):
        pass
    return dict.fromkeys(GPU_FIELDS, 0)


# ── RAM, motherboard, zona waktu ────────────────────────────────────────────

@functools.cache   # hanya bisa berubah lewat BIOS, jadi cukup sekali per proses
def ram_info() -> tuple[str, int]:
    """(tipe, MT/s aktual) dari data DMI yang diekspor udev — tanpa root."""
    try:
        out = subprocess.check_output(
            ['udevadm', 'info', '-q', 'property', '-p', '/sys/class/dmi/id'],
            text=True, timeout=5, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return '', 0
    speeds = re.findall(r'^MEMORY_DEVICE_\d+_CONFIGURED_SPEED_MTS=(\d+)', out, re.M)
    kind = re.search(r'^MEMORY_DEVICE_\d+_TYPE=(DDR\w*|LPDDR\w*)', out, re.M)
    return (kind[1] if kind else ''), max(map(int, speeds), default=0)


def motherboard_temp(temps: dict) -> tuple[int, str]:
    """
    (suhu, sumber). Sensor board asli ada di chip Super I/O dan butuh driver
    kernel (nct6775, nct6687, it87, asus_ec). Tanpa itu, pakai suhu chipset
    AMD — juga ada di motherboard, tapi lebih panas dari sensor board.
    """
    for chip, sensors in temps.items():
        if chip.startswith(('nct', 'it8', 'asus')):
            for s in sensors:
                if s.label in ('System', 'SYSTIN', 'Motherboard') and 0 < s.current < 120:
                    return int(s.current), 'board'
    chipset = [s.current for s in temps.get('prom21_xhci', []) if s.current > 0]
    return (int(max(chipset)), 'chipset') if chipset else (0, '')


def host_timezone() -> str:
    """Zona waktu PC, mis. 'Asia/Makassar'; '' jika tidak diketahui."""
    _, _, name = os.path.realpath('/etc/localtime').partition('/zoneinfo/')
    return name if re.fullmatch(r'[A-Za-z0-9_+/-]+', name) else ''


VENDOR_ID  = 0x0b05   # ASUSTek Computer, Inc.
PRODUCT_ID = 0x1c76   # ROG RYUO IV Standard

STATS_EP_OUT = 0x01   # stats + POST commands
STATS_EP_IN  = 0x81   # ACK responses
HID_IFACE    = 0      # interface untuk stats/commands
PACKET_SIZE  = 1024

# Built-in media files di cooler (ada di /sdcard/pcMediaPreset/).
# Kirim nama polos: firmware sendiri yang menambahkan foldernya. Dengan prefix
# "pcMediaPreset/" path-nya jadi dobel dan LCD hitam.
BUILTIN_MEDIA = [f"RYUO_IV_HW_Info_{i:02d}.mp4" for i in range(1, 6)]


def _build_packet(verb: str, body: dict) -> tuple[bytes, int]:
    """
    Frame: 5a | panjang total (16-bit BE) | isi | checksum | 5a
    Checksum = jumlah byte panjang + isi, mod 256.
    Return (paket ter-padding, SeqNumber).
    """
    json_str = json.dumps(body, separators=(',', ':')).encode()
    now_ms   = int(time.time() * 1000)
    seq      = now_ms % 100000
    content = (
        f"{verb}\r\n"
        f"SeqNumber={seq}\r\n"
        f"Date={now_ms}\r\n"
        f"ContentType=json\r\n"
        f"ContentLength={len(json_str)}\r\n"
        f"\r\n"
    ).encode() + json_str

    checked = (len(content) + 5).to_bytes(2, 'big') + content
    message = b'\x5a' + checked + bytes([sum(checked) % 256]) + b'\x5a'
    padded_size = -(-len(message) // PACKET_SIZE) * PACKET_SIZE
    return message.ljust(padded_size, b'\x00'), seq


def _parse_response(data: bytes) -> tuple[int, int, dict]:
    """Return (status, AckNumber, body) dari frame balasan cooler."""
    length = int.from_bytes(data[1:3], 'big')
    head, _, body = data[3:length - 2].partition(b'\r\n\r\n')
    first, *lines = head.decode('utf-8', errors='replace').split('\r\n')
    fields = dict(l.split('=', 1) for l in lines if '=' in l)
    return (int(first.split()[-1]), int(fields.get('AckNumber', -1)),
            json.loads(body) if body.startswith(b'{') else {})


MAX_BITRATE  = 5_000_000
MAX_DURATION = 30.0
IMAGE_EXTS   = ('.png', '.jpg', '.jpeg', '.webp', '.bmp')
IMAGE_DURATION = 10


def _is_compatible(path: str) -> bool:
    """True jika file sudah sesuai format player cooler (tidak perlu convert)."""
    info = json.loads(subprocess.check_output(
        ['ffprobe', '-v', 'error', '-show_streams', '-show_format',
         '-of', 'json', path], text=True))
    streams = info.get('streams', [])
    video = next((s for s in streams if s.get('codec_type') == 'video'), None)
    if video is None:
        raise RuntimeError("File tidak berisi video")

    def _num(value) -> float:
        # Kosong / "N/A" (mkv, webm) → inf, supaya selalu di-convert
        try:
            return float(value)
        except (TypeError, ValueError):
            return float('inf')

    fmt = info.get('format', {})
    return all([
        path.lower().endswith('.mp4'),
        len(streams) == 1,
        video.get('width') == 1920 and video.get('height') == 960,
        video.get('codec_name') == 'h264',
        video.get('profile') == 'High',
        video.get('level') == 50,
        video.get('pix_fmt') == 'yuv420p',
        video.get('r_frame_rate') == '30/1',
        _num(video.get('bit_rate')) <= MAX_BITRATE,
        _num(video.get('duration', fmt.get('duration'))) <= MAX_DURATION,
    ])


def convert_for_cooler(input_path: str, fit: str = 'contain') -> str:
    """
    Convert video/gambar ke format player Rockchip di cooler:
    1920x960, H.264 High L5.0, 30fps, max 5Mbps, max 30 detik, no audio.

    fit: 'contain' (bar hitam) atau 'cover' (isi penuh, tepi terpotong).
    Return path tmp file, atau input_path jika sudah kompatibel.
    Raise RuntimeError jika gagal — file yang tidak kompatibel membuat LCD hitam.
    """
    if not shutil.which('ffprobe') or not shutil.which('ffmpeg'):
        raise RuntimeError("ffmpeg/ffprobe tidak ditemukan")

    is_image = input_path.lower().endswith(IMAGE_EXTS)
    try:
        if not is_image and _is_compatible(input_path):
            print("  [info] Format OK, skip convert")
            return input_path
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"File tidak bisa dibaca: {input_path}") from e

    if fit == 'cover':
        vf = ('scale=1920:960:force_original_aspect_ratio=increase,'
              'crop=1920:960,setsar=1')
    else:
        vf = ('scale=1920:960:force_original_aspect_ratio=decrease,'
              'pad=1920:960:(ow-iw)/2:(oh-ih)/2,setsar=1')

    print("  [info] Converting → 1920x960 30fps H.264 High L5.0")
    fd, tmp = tempfile.mkstemp(suffix='.mp4', prefix='rog-cooler-')
    os.close(fd)
    cmd = ['ffmpeg', '-nostdin', '-y']
    if is_image:
        cmd += ['-loop', '1', '-t', str(IMAGE_DURATION)]
    cmd += [
        '-i', input_path, '-map', '0:v:0', '-vf', vf,
        '-c:v', 'libx264', '-profile:v', 'high', '-level:v', '5.0',
        '-r', '30', '-b:v', '4M', '-maxrate', '5M', '-bufsize', '8M',
        '-t', str(MAX_DURATION), '-pix_fmt', 'yuv420p', '-an',
        '-movflags', '+faststart', tmp,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        os.unlink(tmp)
        raise RuntimeError(f"ffmpeg gagal: {result.stderr[-300:].strip()}")
    return tmp


def cooler_filename(path: str) -> str:
    """Nama file aman untuk disimpan di cooler, selalu berakhiran .mp4."""
    stem = os.path.splitext(os.path.basename(path))[0]
    safe = ''.join(c if c.isascii() and (c.isalnum() or c in '._-') else '_' for c in stem)
    name = (safe.strip('._') or 'video')[:80] + '.mp4'
    # Nama preset selalu dimenangkan file preset, jadi upload harus beda nama
    return f"custom_{name}" if name in BUILTIN_MEDIA else name


# ── ADB ─────────────────────────────────────────────────────────────────────
MEDIA_DIR  = "/sdcard/pcMedia"
PRESET_DIR = "/sdcard/pcMediaPreset"
BACKLIGHT  = "/sys/devices/platform/backlight/backlight/backlight/brightness"


def adb(serial: str, *args: str, timeout: float = 15) -> str:
    """
    Jalankan adb khusus ke cooler. Selalu pakai -s supaya HP/emulator Android
    lain yang sedang terhubung tidak ikut tersentuh.
    """
    try:
        r = subprocess.run(["adb", "-s", serial, *args],
                           capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("adb tidak ditemukan (install android-tools)") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("ADB timeout") from None
    if r.returncode != 0:
        raise RuntimeError(f"ADB gagal: {r.stderr.strip() or r.stdout.strip()}")
    return r.stdout


def list_media(serial: str) -> list[str]:
    """Daftar nama media di cooler: milik user (terbaru dulu), lalu bawaan."""
    out = adb(serial, "shell", f"ls -t {MEDIA_DIR}")
    # Nama yang sama dengan preset selalu diputar dari folder preset
    own = [n for n in out.splitlines() if n.endswith('.mp4') and n not in BUILTIN_MEDIA]
    return own + BUILTIN_MEDIA


def media_device_path(name: str) -> str:
    return f"{PRESET_DIR if name in BUILTIN_MEDIA else MEDIA_DIR}/{name}"


def delete_media(serial: str, name: str):
    if '/' in name or name in BUILTIN_MEDIA:
        raise ValueError("Media bawaan tidak boleh dihapus")
    adb(serial, "shell", f"rm -- {shlex.quote(media_device_path(name))}")


def sync_timezone(serial: str):
    """Samakan zona waktu cooler dengan PC supaya jam di LCD benar."""
    if (tz := host_timezone()) and adb(
            serial, "shell", "getprop persist.sys.timezone").strip() != tz:
        adb(serial, "shell", f"cmd alarm set-timezone {tz}")


def get_brightness(serial: str) -> int:
    return int(adb(serial, "shell", f"cat {BACKLIGHT}").strip())


# ── Tampilan LCD ────────────────────────────────────────────────────────────
SYSINFO_ITEMS = [
    "CPU Temperature",
    "GPU Temperature",
    "CPU Usage",
    "Motherboard Temperature",
    "GPU Usage",
    "Date&Time",
    "CPU Speed Average",
    "GPU Speed",
    "Memory Utilization",
    "Memory Frequency",
]
DEFAULT_DISPLAY = {
    "titleColor":   "#E5252B",
    "contentColor": "#FFFFFF",
    "sysinfo":      SYSINFO_ITEMS[:6],
}


class RyujinIV:
    def __init__(self, wait: bool = True):
        """wait=False: langsung raise jika device tidak ada (dipakai GUI)."""
        self.display = dict(DEFAULT_DISPLAY)
        self.dev = self._connect(retry_forever=wait)
        self.serial = self.dev.serial_number

    @staticmethod
    def _prepare_and_claim(dev, attempts: int = 5, delay: float = 1.0):
        """
        Detach kernel driver (usbhid) dari interface 0 lalu claim.
        Retry beberapa kali karena usbhid bisa rebind di sela detach→claim.
        EBUSY biasanya berarti proses lain memegang interface.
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
                          f"(attempt {attempt}/{attempts})")
                    time.sleep(delay)
                    continue
                raise

        raise RuntimeError(
            f"Gagal claim interface {HID_IFACE} setelah {attempts}x percobaan: "
            f"{last_err}. Tutup app/instance lain dulu, atau cek dengan: "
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

        self._prepare_and_claim(dev)
        print(f"Connected: {dev.manufacturer} {dev.product}")
        return dev

    def close(self):
        try:
            usb.util.release_interface(self.dev, HID_IFACE)
        except usb.core.USBError:
            pass
        usb.util.dispose_resources(self.dev)

    def set_brightness(self, value: int = 255):
        """
        Set brightness LCD cooler via ADB (0-255).
        Path sysfs backlight ini spesifik firmware Ryuo/Ryujin IV.
        """
        value = max(0, min(255, int(value)))
        adb(self.serial, "shell", f"echo {value} > {BACKLIGHT}")
        print(f"  [info] Brightness diset ke {value}")

    def _reconnect_if_needed(self):
        """Re-find device jika handle sudah tidak valid (address berubah setelah ADB)."""
        try:
            self.dev.ctrl_transfer(0x80, 0x00, 0, 0, 18, timeout=200)
        except usb.core.USBError:
            # Lepas handle lama dulu; kalau tidak, claim baru kena EBUSY
            # oleh handle milik kita sendiri.
            self.close()
            dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
            if dev is None:
                raise RuntimeError("Device tidak ditemukan saat reconnect.")
            self._prepare_and_claim(dev)
            self.dev = dev

    def _drain(self):
        """Buang ACK lama supaya antrean di cooler tidak menumpuk."""
        try:
            while True:
                self.dev.read(STATS_EP_IN, PACKET_SIZE, timeout=5)
        except usb.core.USBTimeoutError:
            pass

    def _wait_ack(self, seq: int, timeout: float = 2.0) -> dict | None:
        """Tunggu ACK untuk `seq`. Return body-nya, atau None jika timeout."""
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            try:
                data = bytes(self.dev.read(STATS_EP_IN, PACKET_SIZE,
                                           timeout=max(1, int(left * 1000))))
                status, ack, body = _parse_response(data)
            except usb.core.USBTimeoutError:
                break
            except (ValueError, IndexError):
                continue  # frame bukan ACK
            if ack == seq + 1:  # gaya TCP: ACK = SeqNumber + 1
                if status != 200:
                    raise RuntimeError(f"Cooler menolak perintah (status {status})")
                return body
        return None

    def _post(self, verb_name: str, body: dict, attempts: int = 3,
              ack: bool = True) -> dict:
        """Kirim POST dan pastikan di-ACK; kirim ulang jika tidak."""
        self._reconnect_if_needed()
        for _ in range(attempts):
            self._drain()
            packet, seq = _build_packet(f"POST {verb_name} 1", body)
            self.dev.write(STATS_EP_OUT, packet)
            if not ack:
                return {}
            resp = self._wait_ack(seq)
            if resp is not None:
                return resp
        raise RuntimeError(f"Cooler tidak merespons '{verb_name}'")

    def send_stats(self, stats: dict):
        body = dict(stats)
        body.pop('boardSource', None)
        body['timestamp'] = int(time.time() * 1000)
        packet, _ = _build_packet("STATE all 1", body)
        try:
            self._drain()
            self.dev.write(STATS_EP_OUT, packet)
        except usb.core.USBError:
            self._reconnect_if_needed()
            self.dev.write(STATS_EP_OUT, packet)

    def wake(self):
        """
        Bangunkan LCD dari standby sebelum mengirim media. Saat bangun, firmware
        memuat ulang config lamanya dan menimpa playlist yang datang bersamaan.
        """
        self.send_stats(self._collect_stats())
        time.sleep(1.5)

    def set_display_video(self, local_mp4: str, extra_media: list[str] | None = None):
        """
        Ganti video yang ditampilkan di LCD cooler.

        Args:
            local_mp4:    Path file MP4 di PC (akan di-push ke cooler).
            extra_media:  List nama file lain yang sudah ada di cooler
                          untuk dimasukkan ke playlist setelah file baru.
                          Default: pakai builtin media files.
        """
        upload_path = convert_for_cooler(local_mp4)
        try:
            self.upload(upload_path, cooler_filename(local_mp4), extra_media)
        finally:
            if upload_path != local_mp4:
                os.unlink(upload_path)

    def upload(self, upload_path: str, filename: str,
               extra_media: list[str] | None = None):
        """Kirim file yang SUDAH kompatibel ke cooler lalu tampilkan."""
        file_size   = os.path.getsize(upload_path)
        device_path = f"{MEDIA_DIR}/{filename}"

        # --- Step 1: POST transport ---
        # Beritahu cooler bahwa kita akan mengirim file
        print(f"[1/4] Notifying cooler: {filename} ({file_size} bytes)")
        resp = self._post("transport", {
            "type":     "media",
            "fileSize": file_size,
            "fileName": filename,
        })
        if resp.get("state", "success") != "success":
            raise RuntimeError(f"Cooler menolak transport request: {resp}")

        # --- Step 2: ADB push ---
        print(f"[2/4] Pushing file via ADB...")
        adb(self.serial, "push", upload_path, device_path, timeout=120)

        # --- Step 3: POST transported ---
        # Konfirmasi bahwa file sudah terkirim
        print(f"[3/4] Confirming transfer complete...")
        self._post("transported", {
            "md5":      "todo",   # Armoury Crate juga mengirim "todo" - tidak diverifikasi
            "fileName": filename,
        }, ack=False)   # firmware tidak pernah membalas perintah ini

        # --- Step 4: POST waterBlockScreenId ---
        # Set playlist: file baru di index 0 agar tampil pertama
        print(f"[4/4] Setting display playlist...")
        playlist = [filename] + (extra_media if extra_media is not None else BUILTIN_MEDIA)

        self._apply_playlist(playlist)

        print(f"Done! '{filename}' sekarang tampil di LCD.")

    def _apply_playlist(self, playlist: list[str]):
        self._post("waterBlockScreenId", {
            "id":         "Customization",
            "screenMode": "Full Screen",
            "playMode":   "Single",
            "media":      playlist,
            "settings": {
                "titleColor":   self.display["titleColor"],
                "contentColor": self.display["contentColor"],
                "filter":       {"value": None, "opacity": 100},
                "badges":       [],
            },
            # Selalu 6 slot: slot yang tidak dikirim tidak dibersihkan firmware
            "sysinfoDisplay": (list(self.display["sysinfo"]) + [""] * 6)[:6],
        })

    def set_active_media(self, filename: str):
        """
        Ganti tampilan LCD ke file yang SUDAH ADA di cooler — tanpa push.

        Args:
            filename: nama file di /sdcard/pcMedia/, contoh "RYUO_IV_HW_Info_01.mp4"
        """
        filename = filename.removeprefix('pcMediaPreset/')
        playlist = [filename] + [m for m in BUILTIN_MEDIA if m != filename]

        self._apply_playlist(playlist)

        print(f"Done! '{filename}' sekarang tampil di LCD.")

    def run_stats_loop(self, interval: float = 1.0):
        """Loop utama untuk kirim stats tiap `interval` detik.
        Tahan terhadap USB error (auto-reconnect) dan berhenti rapi
        saat menerima SIGTERM atau Ctrl+C.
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
                        self.close()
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
        import psutil

        cpu   = psutil.cpu_percent(interval=None)
        mem   = psutil.virtual_memory()
        net   = psutil.net_io_counters()
        freq  = psutil.cpu_freq()

        try:
            temps = psutil.sensors_temperatures()
        except Exception:
            temps = {}

        # CPU temp: k10temp/Tctl (AMD) atau coretemp/Package (Intel)
        cpu_temp = 0
        for s in temps.get('k10temp', []) + temps.get('coretemp', []):
            if s.label == 'Tctl' or s.label.startswith('Package'):
                cpu_temp = int(s.current)
                break

        g = _collect_gpu_stats()
        board_temp, board_source = motherboard_temp(temps)

        # Suhu RAM dari spd5118 (DDR5) — rata-rata semua keping
        spd = [s.current for s in temps.get('spd5118', []) if s.current > 0]
        mem_temp = int(sum(spd) / len(spd)) if spd else 0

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
                "speed":       ram_info()[1],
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
                "hasDedicated": g["mem_total"] > 0,
                "load":         g["load"],
                "temperature":  g["temperature"],
                "fan":          g["fan"],
                "speed":        g["clock"],
                "power":        g["power"],
                "readSpeed":    g["mem_used"],
                "writeSpeed":   g["mem_total"],
            },
            "motherboard":        {"temperature": board_temp},
            "boardSource":        board_source,   # hanya untuk GUI
            "fans":               fans,
        }


# ── CLI ─────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import sys

    signal.signal(signal.SIGTERM, _handle_sigterm)
    cooler = RyujinIV()
    if len(sys.argv) > 1:
        arg = sys.argv[1]
        cooler.wake()
        if arg not in BUILTIN_MEDIA and os.path.isfile(arg):
            cooler.set_display_video(arg)
        else:
            cooler.set_active_media(arg)

    # Stats loop tetap jalan (ini yang jaga display tidak reset)
    cooler.run_stats_loop()
    cooler.close()
