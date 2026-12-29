#!/usr/bin/env python3
"""
Ryujin Control — desktop app untuk ASUS ROG Ryujin IV / RYUO IV.

Tiga thread: UI, DeviceWorker (satu-satunya yang memegang USB HID, juga
mengirim heartbeat stats), dan MediaWorker (ADB + ffmpeg, yang bisa lama).
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import usb.core
from PySide6.QtCore import (QMetaObject, QObject, QSize, QStandardPaths, Qt,
                            QThread, QTimer, Signal, Slot)
from PySide6.QtGui import QAction, QColor, QIcon, QPixmap
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (QApplication, QCheckBox, QColorDialog, QComboBox,
                               QFileDialog, QFormLayout, QGridLayout, QGroupBox,
                               QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QMainWindow, QMenu, QMessageBox, QProgressBar,
                               QPushButton, QSlider, QSystemTrayIcon,
                               QTabWidget, QVBoxLayout, QWidget)

import rog

APP_ID   = "ryujin-control"
APP_NAME = "Ryujin Control"
HERE     = Path(__file__).resolve().parent

CONFIG_FILE = Path(QStandardPaths.writableLocation(
    QStandardPaths.StandardLocation.GenericConfigLocation)) / APP_ID / "config.json"
THUMB_DIR = Path(QStandardPaths.writableLocation(
    QStandardPaths.StandardLocation.GenericCacheLocation)) / APP_ID / "thumbs"
AUTOSTART_FILE = CONFIG_FILE.parent.parent / "autostart" / f"{APP_ID}.desktop"

MEDIA_FILTER = ("Video & gambar (*.mp4 *.mkv *.webm *.mov *.avi *.gif "
                "*.png *.jpg *.jpeg *.webp *.bmp);;Semua file (*)")

SLOT_NAMES = ["Kiri atas", "Kiri bawah", "Kanan atas",
              "Kanan tengah", "Kanan bawah", "Tengah (kecil)"]
ITEM_LABELS = {
    "":                        "Kosong",
    "CPU Temperature":         "Suhu CPU",
    "GPU Temperature":         "Suhu GPU",
    "CPU Usage":               "Beban CPU",
    "GPU Usage":               "Beban GPU",
    "Motherboard Temperature": "Suhu motherboard",
    "CPU Speed Average":       "Clock CPU",
    "GPU Speed":               "Clock GPU",
    "Memory Utilization":      "Pemakaian RAM",
    "Memory Frequency":        "Kecepatan RAM",
    "Date&Time":               "Tanggal & jam",
}

DEFAULTS = {
    "media":        rog.BUILTIN_MEDIA[0],
    "brightness":   None,   # None = biarkan sesuai kondisi cooler
    "titleColor":   rog.DEFAULT_DISPLAY["titleColor"],
    "contentColor": rog.DEFAULT_DISPLAY["contentColor"],
    "sysinfo": ["CPU Temperature", "GPU Temperature", "CPU Usage",
                "Motherboard Temperature", "GPU Usage", "Date&Time"],
    "gpu":          "auto",
    "fit":          "cover",
}


def load_config() -> dict:
    try:
        saved = json.loads(CONFIG_FILE.read_text())
        return DEFAULTS | {k: v for k, v in saved.items() if k in DEFAULTS}
    except (OSError, ValueError, AttributeError):
        return dict(DEFAULTS)


def save_config(cfg: dict):
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    tmp.replace(CONFIG_FILE)


# ── Workers ─────────────────────────────────────────────────────────────────

class DeviceWorker(QObject):
    connected    = Signal(str, str)      # serial, nama produk
    disconnected = Signal(str)           # alasan
    stats        = Signal(dict)
    mediaApplied = Signal(str)
    uploaded     = Signal(str)
    failed       = Signal(str)

    RETRY_SECONDS = 3
    GAP_SECONDS   = 10   # jeda heartbeat (mis. suspend) → LCD kembali ke idle

    def __init__(self, media: str, display: dict):
        super().__init__()
        self.cooler = None
        self.media, self.display = media, display
        self.last_ok = self.next_try = 0.0

    @Slot()
    def start(self):
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()
        self.tick()

    @Slot()
    def stop(self):
        self.timer.stop()
        if self.cooler:
            self.cooler.close()
            self.cooler = None

    @Slot()
    def tick(self):
        stats = rog.RyujinIV._collect_stats()
        self.stats.emit(stats)
        if self.cooler is None and not self._connect():
            return
        try:
            # time.time(), bukan monotonic: monotonic berhenti saat suspend
            if time.time() - self.last_ok > self.GAP_SECONDS:
                self.cooler.wake()
                self._apply()
            self.cooler.send_stats(stats)
            self.last_ok = time.time()
        except (usb.core.USBError, RuntimeError) as e:
            self._lost(e)

    def _connect(self) -> bool:
        if time.monotonic() < self.next_try:
            return False
        try:
            self.cooler = rog.RyujinIV(wait=False)
        except (usb.core.USBError, RuntimeError, ValueError) as e:
            # ValueError: pyusb tidak bisa membaca serial karena izin USB
            self._lost(e)
            return False
        self.last_ok = 0.0   # paksa kirim ulang media
        self.connected.emit(self.cooler.serial, self.cooler.dev.product)
        return True

    def _lost(self, error: Exception):
        if self.cooler:
            self.cooler.close()
            self.cooler = None
        self.next_try = time.monotonic() + self.RETRY_SECONDS
        self.disconnected.emit(str(error))

    def _apply(self):
        self.cooler.display = self.display
        self.cooler.set_active_media(self.media)
        self.mediaApplied.emit(self.media)

    @Slot(str, dict)
    def show_media(self, media: str, display: dict):
        self.media, self.display = media, display
        if self.cooler is None:
            return   # diterapkan saat tersambung
        try:
            self._apply()
        except (usb.core.USBError, RuntimeError) as e:
            self._lost(e)

    @Slot(str, str, bool)
    def upload(self, path: str, name: str, is_temp: bool):
        try:
            if self.cooler is None:
                raise RuntimeError("Cooler tidak tersambung")
            self.cooler.display = self.display
            self.cooler.upload(path, name)
            self.media = name
            self.last_ok = time.time()
            self.uploaded.emit(name)
        except (usb.core.USBError, RuntimeError, OSError) as e:
            self.failed.emit(f"Upload gagal: {e}")
        finally:
            if is_temp:
                Path(path).unlink(missing_ok=True)


class MediaWorker(QObject):
    listed     = Signal(list)
    thumb      = Signal(str, str)        # nama, path
    converted  = Signal(str, str, bool)  # path, nama di cooler, file sementara?
    brightness = Signal(int)
    snapshot   = Signal(bytes)
    failed     = Signal(str)

    def _guard(self, what: str, fn):
        try:
            return fn()
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as e:
            self.failed.emit(f"{what}: {e}")

    @Slot(str)
    def wait_ready(self, serial: str):
        """ADB muncul beberapa detik setelah HID saat boot / re-plug."""
        self._guard("ADB belum siap", lambda: rog.adb(
            serial, "wait-for-device", timeout=30))

    @Slot(str)
    def sync_timezone(self, serial: str):
        self._guard("Gagal menyamakan zona waktu", lambda: rog.sync_timezone(serial))

    @Slot(str)
    def refresh(self, serial: str):
        names = self._guard("Gagal membaca media", lambda: rog.list_media(serial))
        if names is None:
            return
        self.listed.emit(names)
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        for name in names:
            if QThread.currentThread().isInterruptionRequested():
                return
            out = THUMB_DIR / f"{name}.jpg"
            if out.exists() or self._make_thumb(serial, name, out):
                self.thumb.emit(name, str(out))

    @staticmethod
    def _make_thumb(serial: str, name: str, out: Path) -> bool:
        video = out.with_suffix(".tmp.mp4")
        try:
            rog.adb(serial, "pull", rog.media_device_path(name), str(video), timeout=60)
            # Detik ke-2 menghindari fade-in hitam; video pendek pakai frame awal
            for seek in ("2", "0"):
                subprocess.run(
                    ["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", seek,
                     "-i", str(video), "-frames:v", "1", "-vf",
                     "scale=480:240:force_original_aspect_ratio=decrease,"
                     "pad=480:240:(ow-iw)/2:(oh-ih)/2", str(out)],
                    capture_output=True, timeout=30)
                if out.exists():
                    return True
        except (RuntimeError, OSError, subprocess.SubprocessError):
            pass   # thumbnail hanya pemanis; daftar tetap bisa dipakai
        finally:
            video.unlink(missing_ok=True)
        return False

    @Slot(str, str, str)
    def convert(self, path: str, name: str, fit: str):
        out = self._guard("Konversi gagal", lambda: rog.convert_for_cooler(path, fit))
        if out:
            (THUMB_DIR / f"{name}.jpg").unlink(missing_ok=True)
            self.converted.emit(out, name, out != path)

    @Slot(str, str)
    def delete(self, serial: str, name: str):
        self._guard("Gagal menghapus", lambda: rog.delete_media(serial, name))
        (THUMB_DIR / f"{name}.jpg").unlink(missing_ok=True)
        self.refresh(serial)

    @Slot(str)
    def read_brightness(self, serial: str):
        value = self._guard("Gagal membaca brightness", lambda: rog.get_brightness(serial))
        if value is not None:
            self.brightness.emit(value)

    @Slot(str, int)
    def write_brightness(self, serial: str, value: int):
        self._guard("Gagal mengatur brightness", lambda: rog.adb(
            serial, "shell", f"echo {value} > {rog.BACKLIGHT}"))

    @Slot(str)
    def take_snapshot(self, serial: str):
        def grab():
            r = subprocess.run(["adb", "-s", serial, "exec-out", "screencap", "-p"],
                               capture_output=True, timeout=15)
            if r.returncode or not r.stdout:
                raise RuntimeError(r.stderr.decode(errors="replace").strip() or "kosong")
            return r.stdout
        png = self._guard("Gagal mengambil layar", grab)
        if png:
            self.snapshot.emit(png)


# ── UI ──────────────────────────────────────────────────────────────────────

class ColorButton(QPushButton):
    changed = Signal(str)

    def __init__(self, color: str):
        super().__init__()
        self.set_color(color)
        self.clicked.connect(self._pick)

    def set_color(self, color: str):
        self.color = color
        pix = QPixmap(32, 16)
        pix.fill(QColor(color))
        self.setIcon(QIcon(pix))
        self.setIconSize(pix.size())
        self.setText(color)

    def _pick(self):
        c = QColorDialog.getColor(QColor(self.color), self, "Pilih warna")
        if c.isValid():
            self.set_color(c.name().upper())
            self.changed.emit(self.color)


class StatTile(QGroupBox):
    def __init__(self, title: str):
        super().__init__(title)
        self.value = QLabel("–")
        font = self.value.font()
        font.setPointSizeF(font.pointSizeF() * 1.8)
        font.setBold(True)
        self.value.setFont(font)
        self.bar = QProgressBar(maximum=100, textVisible=False)
        self.bar.setFixedHeight(6)
        self.detail = QLabel()
        box = QVBoxLayout(self)
        for w in (self.value, self.bar, self.detail):
            box.addWidget(w)

    def update_values(self, value: str, load: int | None, detail: str):
        self.value.setText(value)
        self.bar.setVisible(load is not None)
        self.bar.setValue(load or 0)
        self.detail.setText(detail)


class MainWindow(QMainWindow):
    reqShow       = Signal(str, dict)
    reqUpload     = Signal(str, str, bool)
    reqWaitReady  = Signal(str)
    reqTimezone   = Signal(str)
    reqRefresh    = Signal(str)
    reqConvert    = Signal(str, str, str)
    reqDelete     = Signal(str, str)
    reqReadLight  = Signal(str)
    reqWriteLight = Signal(str, int)
    reqSnapshot   = Signal(str)

    def __init__(self, cfg: dict):
        super().__init__()
        self.cfg = cfg
        self.serial = ""
        self.names: list[str] = []
        self.timezone = rog.host_timezone()
        self.busy = False
        self.setWindowTitle(APP_NAME)
        self.resize(980, 680)
        self.setAcceptDrops(True)

        self.status = QLabel("Mencari cooler…")
        self.tiles = {k: StatTile(k) for k in ("CPU", "GPU", "RAM", "Motherboard")}
        tiles = QHBoxLayout()
        for t in self.tiles.values():
            tiles.addWidget(t, 1)

        tabs = QTabWidget()
        tabs.addTab(self._media_tab(), "Media")
        tabs.addTab(self._overlay_tab(), "Tampilan LCD")
        tabs.addTab(self._settings_tab(), "Pengaturan")

        root = QWidget()
        box = QVBoxLayout(root)
        box.addWidget(self.status)
        box.addLayout(tiles)
        box.addWidget(tabs, 1)
        self.setCentralWidget(root)
        self._start_workers()
        self._update_enabled()

    # -- tabs --
    def _media_tab(self) -> QWidget:
        self.gallery = QListWidget(
            viewMode=QListWidget.ViewMode.IconMode,
            resizeMode=QListWidget.ResizeMode.Adjust,
            movement=QListWidget.Movement.Static,
            iconSize=QSize(208, 104), spacing=6)
        self.gallery.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.gallery.itemActivated.connect(lambda _: self._show_selected())
        self.gallery.currentItemChanged.connect(lambda *_: self._update_enabled())

        self.btn_add = QPushButton(QIcon.fromTheme("list-add"), "Tambah video/gambar…")
        self.btn_show = QPushButton(QIcon.fromTheme("media-playback-start"), "Tampilkan di LCD")
        self.btn_delete = QPushButton(QIcon.fromTheme("edit-delete"), "Hapus dari cooler")
        self.btn_add.clicked.connect(self._pick_file)
        self.btn_show.clicked.connect(self._show_selected)
        self.btn_delete.clicked.connect(self._delete_selected)
        self.fit = QComboBox()
        self.fit.addItem("Penuhi layar (potong tepi)", "cover")
        self.fit.addItem("Utuh (bar hitam)", "contain")
        self.fit.setCurrentIndex(self.fit.findData(self.cfg["fit"]))
        self.fit.currentIndexChanged.connect(
            lambda: self._set("fit", self.fit.currentData()))
        self.progress = QProgressBar(maximum=0, visible=False)
        self.progress.setMaximumWidth(120)

        row = QHBoxLayout()
        for w in (self.btn_add, self.fit, self.progress):
            row.addWidget(w)
        row.addStretch()
        row.addWidget(self.btn_delete)
        row.addWidget(self.btn_show)
        page = QWidget()
        box = QVBoxLayout(page)
        box.addWidget(self.gallery, 1)
        box.addLayout(row)
        return page

    def _overlay_tab(self) -> QWidget:
        self.slots_ = []
        info = QGroupBox("Informasi di layar")
        info_box = QVBoxLayout(info)
        grid = QGridLayout()
        self.gpu = QComboBox()
        self.gpu.addItem("Otomatis", "auto")
        for g in rog.list_gpus():
            self.gpu.addItem(g["name"], g["id"])
        if self.gpu.findData(self.cfg["gpu"]) < 0:
            self.gpu.addItem("GPU tersimpan (tidak terdeteksi)", self.cfg["gpu"])
        self.gpu.setCurrentIndex(self.gpu.findData(self.cfg["gpu"]))
        self.gpu.currentIndexChanged.connect(
            lambda: self._set("gpu", self.gpu.currentData()))
        gpu_row = QHBoxLayout()
        gpu_row.addWidget(QLabel("GPU yang ditampilkan"))
        gpu_row.addWidget(self.gpu, 1)
        info_box.addLayout(gpu_row)
        info_box.addLayout(grid)
        # posisi grid meniru posisi di LCD
        places = [(0, 0), (4, 0), (0, 2), (2, 2), (4, 2), (2, 1)]
        for i, (name, (r, c)) in enumerate(zip(SLOT_NAMES, places)):
            combo = QComboBox()
            for key, label in ITEM_LABELS.items():
                combo.addItem(label, key)
            combo.setCurrentIndex(max(0, combo.findData(self.cfg["sysinfo"][i])))
            combo.currentIndexChanged.connect(self._overlay_changed)
            self.slots_.append(combo)
            grid.addWidget(QLabel(name), r, c)
            grid.addWidget(combo, r + 1, c)

        look = QGroupBox("Warna dan brightness")
        form = QFormLayout(look)
        for key, label in (("titleColor", "Warna judul"), ("contentColor", "Warna nilai")):
            btn = ColorButton(self.cfg[key])
            btn.changed.connect(lambda color, k=key: self._overlay_changed(**{k: color}))
            form.addRow(label, btn)
        self.light = QSlider(Qt.Orientation.Horizontal, minimum=5, maximum=255)
        self.light_label = QLabel("–")
        self.light_timer = QTimer(self, singleShot=True, interval=150)
        self.light_timer.timeout.connect(self._write_light)
        self.light.valueChanged.connect(self._light_moved)
        row = QHBoxLayout()
        row.addWidget(self.light, 1)
        row.addWidget(self.light_label)
        form.addRow("Brightness", row)

        self.preview = QLabel("Belum ada gambar", alignment=Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(400, 193)
        self.btn_snap = QPushButton(QIcon.fromTheme("camera-photo"), "Ambil gambar layar LCD")
        self.btn_snap.clicked.connect(lambda: self.reqSnapshot.emit(self.serial))
        shot = QGroupBox("Isi layar sebenarnya")
        sbox = QVBoxLayout(shot)
        sbox.addWidget(self.preview, 1)
        sbox.addWidget(self.btn_snap)

        page = QWidget()
        box = QVBoxLayout(page)
        box.addWidget(info)
        lower = QHBoxLayout()
        lower.addWidget(look, 1)
        lower.addWidget(shot, 1)
        box.addLayout(lower, 1)
        return page

    def _settings_tab(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        auto = QCheckBox("Jalankan otomatis saat login (langsung ke tray)")
        auto.setChecked(AUTOSTART_FILE.exists())
        auto.toggled.connect(self._toggle_autostart)
        form.addRow("Startup", auto)

        note = QLabel("LCD kembali ke tampilan idle bila aplikasi ini berhenti. "
                      "Menutup jendela hanya menyembunyikannya ke tray.")
        note.setWordWrap(True)
        form.addRow(note)
        return page

    # -- workers --
    def _start_workers(self):
        self._apply_stat_options()
        self.dev = DeviceWorker(self.cfg["media"], self._display())
        self.med = MediaWorker()
        self.dev_thread, self.med_thread = QThread(self), QThread(self)
        self.dev.moveToThread(self.dev_thread)
        self.med.moveToThread(self.med_thread)

        self.dev_thread.started.connect(self.dev.start)
        self.dev.connected.connect(self._on_connected)
        self.dev.disconnected.connect(self._on_disconnected)
        self.dev.stats.connect(self._on_stats)
        self.dev.mediaApplied.connect(self._on_applied)
        self.dev.uploaded.connect(self._on_uploaded)
        self.dev.failed.connect(self._on_failed)
        self.reqShow.connect(self.dev.show_media)
        self.reqUpload.connect(self.dev.upload)

        self.med.listed.connect(self._on_listed)
        self.med.thumb.connect(self._on_thumb)
        self.med.converted.connect(self._on_converted)
        self.med.brightness.connect(self._on_brightness)
        self.med.snapshot.connect(self._on_snapshot)
        self.med.failed.connect(self._on_failed)
        self.reqWaitReady.connect(self.med.wait_ready)
        self.reqTimezone.connect(self.med.sync_timezone)
        self.reqRefresh.connect(self.med.refresh)
        self.reqConvert.connect(self.med.convert)
        self.reqDelete.connect(self.med.delete)
        self.reqReadLight.connect(self.med.read_brightness)
        self.reqWriteLight.connect(self.med.write_brightness)
        self.reqSnapshot.connect(self.med.take_snapshot)

        self.dev_thread.start()
        self.med_thread.start()

    def shutdown(self):
        QMetaObject.invokeMethod(self.dev, "stop", Qt.ConnectionType.BlockingQueuedConnection)
        self.med_thread.requestInterruption()
        for t in (self.dev_thread, self.med_thread):
            t.quit()
        for t in (self.dev_thread, self.med_thread):
            t.wait()

    # -- state --
    def _set(self, key: str, value):
        self.cfg[key] = value
        save_config(self.cfg)
        self._apply_stat_options()

    def _apply_stat_options(self):
        rog.GPU_PREFERENCE = self.cfg["gpu"]

    def _display(self) -> dict:
        return {k: self.cfg[k] for k in ("titleColor", "contentColor", "sysinfo")}

    def _selected(self) -> str | None:
        item = self.gallery.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _update_enabled(self):
        online, name = bool(self.serial), self._selected()
        self.btn_add.setEnabled(online and not self.busy)
        self.btn_show.setEnabled(online and name is not None and not self.busy)
        self.btn_delete.setEnabled(online and name is not None and not self.busy
                                   and name not in rog.BUILTIN_MEDIA
                                   and name != self.cfg["media"])
        self.btn_snap.setEnabled(online)
        self.light.setEnabled(online)
        self.progress.setVisible(self.busy)

    def _set_busy(self, busy: bool):
        self.busy = busy
        self._update_enabled()

    # -- device events --
    def _on_connected(self, serial: str, product: str):
        self.serial = serial
        self.product = product
        self.status.setText(f"● Tersambung: {product}")
        self.reqWaitReady.emit(serial)   # antre di depan semua perintah ADB
        self.reqTimezone.emit(serial)
        if self.cfg["brightness"] is not None:
            self.reqWriteLight.emit(serial, self.cfg["brightness"])
        self.reqReadLight.emit(serial)
        self.reqRefresh.emit(serial)
        self._update_enabled()

    def _on_disconnected(self, reason: str):
        self.serial = ""
        self.status.setText(f"○ Tidak tersambung: {reason}")
        self._update_enabled()

    def _on_stats(self, s: dict):
        cpu, gpu, mem = s["cpu"], s["gpu"], s["memory"]
        self.tiles["CPU"].update_values(
            f"{cpu['temperature']} °C", cpu["load"],
            f"Beban {cpu['load']}%  ·  {cpu['speedAverage'] / 1000:.1f} GHz")
        self.tiles["GPU"].update_values(
            f"{gpu['temperature']} °C", gpu["load"],
            f"Beban {gpu['load']}%  ·  VRAM {gpu['readSpeed'] / 1024:.1f}"
            f"/{gpu['writeSpeed'] / 1024:.0f} GB")
        if active := rog.active_gpu():
            self.tiles["GPU"].setTitle(active["name"])
        kind, speed = rog.ram_info()
        self.tiles["RAM"].update_values(
            f"{mem['load']}%", mem["load"],
            f"{mem['used'] / 1024:.1f}/{mem['total'] / 1024:.0f} GB"
            + (f"  ·  {kind} {speed} MT/s" if speed else ""))
        board = s["motherboard"]["temperature"]
        self.tiles["Motherboard"].update_values(
            f"{board} °C" if board else "–", None,
            {"board": "Sensor board", "chipset": "Sensor chipset"}.get(
                s["boardSource"], "Sensor tidak tersedia"))
        # Ikuti perubahan zona waktu PC selama app berjalan
        if (tz := rog.host_timezone()) != self.timezone and self.serial:
            self.timezone = tz
            self.reqTimezone.emit(self.serial)

    def _on_applied(self, name: str):
        self._mark_active()

    def _on_failed(self, message: str):
        self._set_busy(False)
        self.statusBar().showMessage(message, 15000)

    # -- media --
    def _on_listed(self, names: list):
        selected = self._selected() or self.cfg["media"]
        self.names = names
        self.gallery.clear()
        for name in names:
            item = QListWidgetItem(QIcon.fromTheme("video-x-generic"), name)
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setToolTip(name)
            item.setSizeHint(QSize(216, 136))
            self.gallery.addItem(item)
            if name == selected:
                self.gallery.setCurrentItem(item)
        self._mark_active()
        if self.cfg["media"] not in names:
            # Media aktif sudah tidak ada di cooler → LCD hitam. Kirim dua kali:
            # firmware yang sedang retry file hilang bisa mengabaikan yang pertama.
            self._set("media", rog.BUILTIN_MEDIA[0])
            for delay in (0, 4000):
                QTimer.singleShot(delay, lambda: self.reqShow.emit(
                    self.cfg["media"], self._display()))

    def _items(self):
        return (self.gallery.item(i) for i in range(self.gallery.count()))

    def _on_thumb(self, name: str, path: str):
        for item in self._items():
            if item.data(Qt.ItemDataRole.UserRole) == name:
                item.setIcon(QIcon(path))

    def _mark_active(self):
        for item in self._items():
            name = item.data(Qt.ItemDataRole.UserRole)
            active = name == self.cfg["media"]
            item.setText(f"▶ {name}" if active else name)
            font = item.font()
            font.setBold(active)
            item.setFont(font)
        self._update_enabled()

    def _show_selected(self):
        if (name := self._selected()) and self.serial and not self.busy:
            self._set("media", name)
            self.reqShow.emit(name, self._display())

    def _pick_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Pilih video atau gambar",
            QStandardPaths.writableLocation(QStandardPaths.StandardLocation.MoviesLocation),
            MEDIA_FILTER)
        if path:
            self.add_file(path)

    def add_file(self, path: str):
        if self.busy or not self.serial:
            return
        # Jangan menimpa media lain di cooler yang kebetulan bernama sama
        name = base = rog.cooler_filename(path)
        n = 2
        while name in self.names:
            name = f"{base.removesuffix('.mp4')}_{n}.mp4"
            n += 1
        self._set_busy(True)
        self.statusBar().showMessage(f"Mengonversi dan mengirim {name}…")
        self.reqConvert.emit(path, name, self.cfg["fit"])

    def _on_converted(self, path: str, name: str, is_temp: bool):
        self.reqUpload.emit(path, name, is_temp)

    def _on_uploaded(self, name: str):
        self._set("media", name)
        self._set_busy(False)
        self.statusBar().showMessage(f"{name} tampil di LCD", 8000)
        self.gallery.setCurrentItem(None)
        self.reqRefresh.emit(self.serial)

    def _delete_selected(self):
        name = self._selected()
        if name and QMessageBox.question(
                self, "Hapus media", f"Hapus “{name}” dari penyimpanan cooler?\n"
                "File ini tidak bisa dikembalikan.") == QMessageBox.StandardButton.Yes:
            self.gallery.setCurrentItem(None)
            self.reqDelete.emit(self.serial, name)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and self.serial and not self.busy:
            event.acceptProposedAction()

    def dropEvent(self, event):
        if path := event.mimeData().urls()[0].toLocalFile():
            self.add_file(path)

    # -- overlay --
    def _overlay_changed(self, *_, **colors):
        self.cfg.update(colors)
        self._set("sysinfo", [c.currentData() for c in self.slots_])
        self.reqShow.emit(self.cfg["media"], self._display())

    def _on_brightness(self, value: int):
        self.light.blockSignals(True)
        self.light.setValue(value)
        self.light.blockSignals(False)
        self.light_label.setText(f"{round(value / 2.55)}%")

    def _light_moved(self, value: int):
        self.light_label.setText(f"{round(value / 2.55)}%")
        self.light_timer.start()

    def _write_light(self):
        self._set("brightness", self.light.value())
        if self.serial:
            self.reqWriteLight.emit(self.serial, self.light.value())

    def _on_snapshot(self, png: bytes):
        pix = QPixmap()
        if pix.loadFromData(png):
            self.preview.setPixmap(pix.scaled(
                self.preview.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation))

    # -- app --
    def _toggle_autostart(self, on: bool):
        set_autostart(on)

    def closeEvent(self, event):
        if QSystemTrayIcon.isSystemTrayAvailable():
            event.ignore()
            self.hide()
        else:
            QApplication.quit()

    def bring_up(self):
        self.show()
        self.raise_()
        self.activateWindow()


def set_autostart(on: bool):
    if not on:
        AUTOSTART_FILE.unlink(missing_ok=True)
        return
    launcher = Path.home() / ".local/bin" / APP_ID
    command = str(launcher) if launcher.exists() else f'"{sys.executable}" "{Path(__file__).resolve()}"'
    AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
    AUTOSTART_FILE.write_text(
        "[Desktop Entry]\nType=Application\n"
        f"Name={APP_NAME}\nExec={command} --hidden\nIcon={APP_ID}\n"
        "X-GNOME-Autostart-enabled=true\n")


def main() -> int:
    if "--enable-autostart" in sys.argv:
        set_autostart(True)
        return 0

    app = QApplication(sys.argv)
    app.setApplicationName(APP_ID)
    app.setApplicationDisplayName(APP_NAME)
    app.setDesktopFileName(APP_ID)
    icon = QIcon(str(HERE / f"{APP_ID}.svg"))
    app.setWindowIcon(icon)
    app.setQuitOnLastWindowClosed(False)

    # Satu instance saja: USB interface hanya bisa dipegang satu proses
    hidden = "--hidden" in sys.argv
    sock = QLocalSocket()
    sock.connectToServer(APP_ID)
    if sock.waitForConnected(500):
        if not hidden:
            sock.write(b"show")
            sock.waitForBytesWritten(500)
        return 0
    QLocalServer.removeServer(APP_ID)
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    server.listen(APP_ID)

    window = MainWindow(load_config())

    def on_peer():
        peer = server.nextPendingConnection()
        peer.readyRead.connect(window.bring_up)
        peer.disconnected.connect(peer.deleteLater)
    server.newConnection.connect(on_peer)

    menu = QMenu()
    open_action, quit_action = QAction("Buka", menu), QAction("Keluar", menu)
    open_action.triggered.connect(window.bring_up)
    quit_action.triggered.connect(app.quit)
    menu.addActions([open_action, quit_action])
    tray = QSystemTrayIcon(icon)
    tray.setToolTip(APP_NAME)
    tray.setContextMenu(menu)
    tray.activated.connect(lambda reason: window.bring_up()
                           if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
    tray.show()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: app.quit())
    # Beri interpreter kesempatan memproses sinyal selama event loop Qt
    wake = QTimer(interval=500)
    wake.timeout.connect(lambda: None)
    wake.start()

    if not hidden:
        window.show()
    code = app.exec()
    window.shutdown()
    return code


if __name__ == "__main__":
    sys.exit(main())
