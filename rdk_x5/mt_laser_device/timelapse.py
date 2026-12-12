"""Time-lapse capture: one full-resolution frame every N seconds."""
from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path

INTERVALS = (5, 15, 30, 60, 300)


class TimelapseController:
    """Frames are pulled from the camera's full-resolution stream."""

    def __init__(self, camera, root=None, binary=None, clock=time.monotonic):
        self.camera = camera
        self.root = root or Path.home() / "Pictures" / "mt-laser-camera" / "timelapse"
        self.binary = binary
        self.clock = clock
        self.lock = threading.RLock()
        self.session = None
        self.thread = None
        self.quit = threading.Event()
        self.state = dict(active=False, interval=0, frames=0, session="", message="", video="")

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def start(self, interval):
        if interval not in INTERVALS:
            return False
        with self.lock:
            if self.session is not None:
                return False
            session = time.strftime("%Y%m%d-%H%M%S")
            folder = self.root / session
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self.state["message"] = f"无法创建延时摄影目录：{exc}"
                return False
            self.session = {"id": session, "folder": folder, "interval": interval,
                            "frames": 0, "last": None}
            self.state.update(active=True, interval=interval, frames=0, session=session,
                             message="延时摄影进行中", video="")
        self.quit.clear()
        self.thread = threading.Thread(target=self._run, daemon=True, name="timelapse")
        self.thread.start()
        return True

    def stop(self):
        with self.lock:
            if self.session is None:
                return False
        self.quit.set()
        thread = self.thread
        if thread:
            thread.join(timeout=10)
        self.thread = None
        return True

    def _shoot(self):
        frame = self.camera.latest_full()
        if frame is None:
            return
        jpeg, stamp = frame
        with self.lock:
            session = self.session
            if session is None or session["last"] == stamp:
                return
            session["last"] = stamp
            index = session["frames"]
            session["frames"] = index + 1
            folder = session["folder"]
        try:
            (folder / f"frame_{index:05d}.jpg").write_bytes(jpeg)
        except OSError:
            return
        with self.lock:
            self.state["frames"] = index + 1

    def _run(self):
        self._shoot()
        while True:
            with self.lock:
                session = self.session
                interval = session["interval"] if session else 0
            if session is None:
                break
            if self.quit.wait(interval):
                break
            self._shoot()
        self._compose()

    def _compose(self):
        with self.lock:
            session = self.session
            self.session = None
        if session is None:
            return
        folder = session["folder"]
        frames = session["frames"]
        video = ""
        if frames >= 2:
            target = folder / "timelapse.mp4"
            command = [self.binary or shutil.which("ffmpeg") or "ffmpeg",
                       "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                       "-framerate", f"{1 / session['interval']:.6f}",
                       "-start_number", "0",
                       "-i", str(folder / "frame_%05d.jpg"),
                       "-r", "15", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                       str(target)]
            try:
                subprocess.run(command, check=False, timeout=300,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                target = None
            video = str(target) if target and target.exists() else ""
        with self.lock:
            self.state.update(active=False, frames=frames, video=video,
                              message="延时摄影已停止" if video else "延时摄影已停止（合成失败）")
