"""Camera capture for the device panel.

A single ffmpeg process reads the UVC camera and writes two streams: a scaled
rgb24 preview on stdout and the original-resolution mjpeg stream on a FIFO.
The camera never touches the motion link: it does not share the serial port and
its failure cannot stop the machine.
"""
from __future__ import annotations

import os
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

PREVIEW_WIDTH = 640
PREVIEW_FPS = 10
CAPTURE_FPS = 30
TIERS = {
    "T1": {"size": "640x480", "fps": CAPTURE_FPS},
    "T2": {"size": "1280x720", "fps": CAPTURE_FPS},
    "T3": {"size": "1920x1080", "fps": CAPTURE_FPS},
}
OFF = "T0"
DEFAULT_TIER = "T2"
DEFAULT_TX_FPS = 2
CAMERA_USB_ID = ("10bb", "2b08")


class CameraError(Exception):
    pass


def preview_size(size):
    """Preview geometry that keeps the source aspect ratio."""
    width, height = (int(value) for value in size.split("x"))
    height = max(2, int(round(height * PREVIEW_WIDTH / width / 2) * 2))
    return PREVIEW_WIDTH, height


def build_command(binary, device, size, fps, tx_fps, tx_path, with_tx=True,
                  preview_fps=PREVIEW_FPS):
    width, height = preview_size(size)
    command = [
        binary, "-hide_banner", "-loglevel", "warning", "-nostdin", "-y",
        "-f", "v4l2", "-input_format", "mjpeg",
        "-video_size", size, "-framerate", str(fps),
        "-i", str(device), "-an",
    ]
    if with_tx:
        # The rate limit comes before the scale: scaling and the rgb24
        # conversion are the expensive part, so only the frames the panel
        # actually shows should pay for them. The decode itself still runs at
        # the camera's frame rate.
        graph = (f"[0:v]split=2[p][c];[p]fps={preview_fps},scale={width}:{height}[prev];"
                 f"[c]fps={tx_fps}[tx]")
        command += ["-filter_complex", graph,
                    "-map", "[prev]", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
                    "-map", "[tx]", "-f", "mjpeg", str(tx_path)]
    else:
        command += ["-vf", f"fps={preview_fps},scale={width}:{height}",
                    "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]
    return command


def split_jpegs(buffer):
    """Split an mjpeg byte stream into complete JPEG frames and a remainder."""
    frames = []
    while True:
        start = buffer.find(b"\xff\xd8")
        if start < 0:
            return frames, b""
        end = buffer.find(b"\xff\xd9", start + 2)
        if end < 0:
            return frames, buffer[start:]
        frames.append(buffer[start:end + 2])
        buffer = buffer[end + 2:]


def usb_ids(node):
    """VID:PID of the USB device behind a /sys/class/video4linux node."""
    try:
        current = Path(node).resolve()
    except OSError:
        return None
    for parent in current.parents:
        vendor = parent / "idVendor"
        product = parent / "idProduct"
        if vendor.is_file() and product.is_file():
            try:
                return vendor.read_text().strip(), product.read_text().strip()
            except OSError:
                return None
    return None


def camera_devices(usb_id=CAMERA_USB_ID):
    """Video nodes of the camera, in enumeration order."""
    root = Path("/sys/class/video4linux")
    if not root.is_dir():
        return []
    nodes = []
    for node in sorted(root.glob("video*"), key=lambda item: int(re.sub(r"\D", "", item.name) or 0)):
        if usb_ids(node) == usb_id:
            nodes.append(Path("/dev") / node.name)
    return nodes


def ffmpeg_binary():
    return shutil.which("ffmpeg") or "ffmpeg"


class FrameHub:
    """Latest-frame store: frames are replaced, never queued."""

    def __init__(self):
        self.lock = threading.Lock()
        self.preview = None
        self.full = None

    def set_preview(self, data, width, height):
        with self.lock:
            self.preview = (data, width, height, time.monotonic())

    def latest_preview(self):
        with self.lock:
            return self.preview

    def set_full(self, jpeg):
        with self.lock:
            self.full = (jpeg, time.monotonic())

    def latest_full(self):
        with self.lock:
            return self.full


class FrameSource:
    """ffmpeg child process plus the readers for its two output streams."""

    def __init__(self, device, size, fps, tx_fps, hub, binary=None, with_tx=True):
        self.device = Path(device)
        self.size = size
        self.fps = fps
        self.tx_fps = tx_fps
        self.hub = hub
        self.binary = binary or ffmpeg_binary()
        self.with_tx = with_tx
        self.process = None
        self.directory = None
        self.tx_read = None
        self.threads = []
        self.errors = []

    def start(self):
        if not Path(self.binary).is_file() and shutil.which(self.binary) is None:
            raise CameraError(f"未找到 ffmpeg（{self.binary}），请安装 ffmpeg 后重试")
        if self.with_tx:
            if not hasattr(os, "mkfifo"):
                raise CameraError("当前系统不支持 FIFO，摄像头采集不可用")
            self.directory = Path(tempfile.mkdtemp(prefix="mt-camera-"))
            tx_path = self.directory / "tx.mjpeg"
            os.mkfifo(tx_path)
            # The read end is opened first and non-blocking, so ffmpeg never
            # blocks on its own open-for-write.
            self.tx_read = os.open(tx_path, os.O_RDONLY | os.O_NONBLOCK)
        else:
            tx_path = None
        command = build_command(self.binary, self.device, self.size, self.fps,
                                self.tx_fps, tx_path, self.with_tx)
        try:
            self.process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE)
        except OSError as exc:
            self.stop()
            raise CameraError(f"无法启动 ffmpeg：{exc}") from exc
        self.threads = [
            threading.Thread(target=self._read_preview, daemon=True, name="camera-preview"),
            threading.Thread(target=self._read_full, daemon=True, name="camera-full"),
            threading.Thread(target=self._read_errors, daemon=True, name="camera-log"),
        ]
        for thread in self.threads:
            thread.start()

    def _read_preview(self):
        width, height = preview_size(self.size)
        size = width * height * 3
        stream = self.process.stdout
        while True:
            chunks = []
            remaining = size
            while remaining > 0:
                chunk = stream.read(remaining)
                if not chunk:
                    return
                chunks.append(chunk)
                remaining -= len(chunk)
            self.hub.set_preview(b"".join(chunks), width, height)

    def _read_full(self):
        if self.tx_read is None:
            return
        buffer = b""
        while True:
            try:
                ready, _, _ = select.select([self.tx_read], [], [], 0.2)
            except (OSError, ValueError):
                return
            if not ready:
                if self.process.poll() is not None:
                    return
                continue
            try:
                chunk = os.read(self.tx_read, 65536)
            except OSError:
                return
            if not chunk:
                if self.process.poll() is not None:
                    return
                continue
            buffer += chunk
            frames, buffer = split_jpegs(buffer)
            for frame in frames:
                self.hub.set_full(frame)

    def _read_errors(self):
        for line in self.process.stderr:
            text = line.decode("utf-8", "replace").strip()
            if text:
                self.errors.append(text)
                del self.errors[:-5]

    def failure_reason(self):
        if self.errors:
            return self.errors[-1]
        code = self.process.poll() if self.process else None
        if code is None:
            return "摄像头没有输出画面"
        return f"ffmpeg 已退出（代码 {code}）"

    def stop(self):
        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        for thread in self.threads:
            thread.join(timeout=1)
        self.threads = []
        if self.tx_read is not None:
            try:
                os.close(self.tx_read)
            except OSError:
                pass
            self.tx_read = None
        if self.directory:
            shutil.rmtree(self.directory, ignore_errors=True)
            self.directory = None


class CameraController:
    """Camera state for the panel; independent of the motion controller."""

    def __init__(self, device=None, tier=DEFAULT_TIER, binary=None, gallery=None,
                 clock=time.monotonic):
        self.lock = threading.RLock()
        self.hub = FrameHub()
        self.device = Path(device) if device else None
        self.tier = tier if tier in TIERS else DEFAULT_TIER
        self.binary = binary
        self.gallery = gallery
        self.clock = clock
        self.source = None
        self.state = dict(status="off", tier=self.tier, device="", width=0, height=0,
                          fps=0, preview_fps=PREVIEW_FPS, message="摄像头未启动", shots=0)

    def _update(self, **values):
        with self.lock:
            self.state.update(values)

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def start(self):
        """Spawn the capture process without blocking the caller."""
        with self.lock:
            if self.source is not None:
                return
            device = self.device
        candidates = [device] if device else camera_devices()
        if not candidates:
            self._update(status="error", message="未找到摄像头设备（检查 USB 连接）")
            return
        self._launch(candidates[0], True)

    def _launch(self, device, with_tx):
        try:
            source = FrameSource(device, TIERS[self.tier]["size"],
                                 TIERS[self.tier]["fps"], DEFAULT_TX_FPS,
                                 self.hub, self.binary, with_tx=with_tx)
            source.start()
        except CameraError as exc:
            self._update(status="error", message=str(exc))
            return
        with self.lock:
            self.source = source
            self.device = Path(device)
        self._update(status="starting", device=str(device), tier=self.tier,
                     message="正在启动摄像头…")
        threading.Thread(target=self._await_frame, args=(source, with_tx),
                         daemon=True, name="camera-start").start()

    def _await_frame(self, source, with_tx):
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self.hub.latest_preview() is not None:
                with self.lock:
                    if self.source is not source:
                        return
                capture_width, capture_height = (int(value) for value in source.size.split("x"))
                message = "摄像头就绪" if with_tx else "摄像头就绪（仅预览，抓拍与延时摄影不可用）"
                self._update(status="running", width=capture_width,
                             height=capture_height, fps=source.fps,
                             preview_fps=PREVIEW_FPS, tier=self.tier, message=message)
                return
            if source.process.poll() is not None:
                break
            time.sleep(0.05)
        with self.lock:
            if self.source is not source:
                return
            self.source = None
        reason = source.failure_reason()
        source.stop()
        if with_tx:
            # The live preview matters more than full-resolution snapshots:
            # retry without the second stream before giving up.
            self._launch(source.device, False)
            return
        self._update(status="error", message=reason)

    def set_tier(self, tier):
        if tier != OFF and tier not in TIERS:
            return False
        with self.lock:
            if tier == self.tier and self.source is not None:
                return True
            previous = self.source
            self.source = None
            self.tier = tier
        if previous:
            previous.stop()
        if tier == OFF:
            self._update(status="off", width=0, height=0, fps=0, tier=tier,
                         message="摄像头已关闭")
            return True
        self._update(status="starting", tier=tier, message="正在切换摄像头档位…")
        self.start()
        return True

    def latest_preview(self):
        return self.hub.latest_preview()

    def latest_full(self):
        return self.hub.latest_full()

    def capture(self, tag="manual", directory=None):
        frame = self.hub.latest_full()
        if frame is None:
            self._update(message="画面尚未就绪，稍后再试")
            return None
        jpeg = frame[0]
        folder = Path(directory) if directory else Path.home() / "Pictures" / "mt-laser-camera"
        folder.mkdir(parents=True, exist_ok=True)
        name = time.strftime("%Y%m%d-%H%M%S") + f"_{tag}.jpg"
        path = folder / name
        try:
            path.write_bytes(jpeg)
        except OSError as exc:
            self._update(message=f"抓拍保存失败：{exc}")
            return None
        if self.gallery:
            self.gallery.add(path, kind="snapshot", tag=tag)
        with self.lock:
            self.state["shots"] = self.state.get("shots", 0) + 1
        self._update(message=f"已保存抓拍 {name}")
        return path

    def close(self):
        with self.lock:
            source = self.source
            self.source = None
        if source:
            source.stop()
