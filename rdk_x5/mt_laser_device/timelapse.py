"""Time-lapse capture: one full-resolution frame every N seconds."""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

INTERVALS = (5, 15, 30, 60, 300)


class TimelapseController:
    """Frames are pulled from the camera's full-resolution stream."""

    def __init__(self, camera, root=None, binary=None, gallery=None, clock=time.monotonic, on_video_ready=None):
        self.camera = camera
        self.root = Path(root) if root else Path.home() / "Pictures" / "mt-laser-camera" / "timelapse"
        self.binary = binary
        self.gallery = gallery
        self.clock = clock
        self.on_video_ready = on_video_ready
        self.lock = threading.RLock()
        self.session = None
        self.thread = None
        self.quit = threading.Event()
        self._job_videos = {}
        self.state = dict(active=False, paused=False, interval=0, frames=0,
                          session="", job_id="", order_id="", message="", video="")

    def set_on_video_ready(self, callback):
        with self.lock:
            self.on_video_ready = callback

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def start(self, interval, job_id="", order_id=""):
        if interval not in INTERVALS:
            return False
        with self.lock:
            if self.session is not None:
                return False
            session = time.strftime("%Y%m%d-%H%M%S")
            if job_id:
                safe_id = "".join(c for c in str(job_id) if c.isalnum() or c in ("-", "_"))[:24]
                if safe_id:
                    session = f"{session}_{safe_id}"
            folder = self.root / session
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self.state["message"] = f"无法创建延时摄影目录：{exc}"
                return False
            self.session = {"id": session, "job_id": str(job_id or ""), "order_id": str(order_id or ""),
                            "folder": folder, "interval": interval, "frames": 0, "last": None, "paused": False}
            self.state.update(active=True, paused=False, interval=interval, frames=0,
                              session=session, job_id=str(job_id or ""), order_id=str(order_id or ""),
                              message="延时摄影进行中", video="")
        self.quit.clear()
        self.thread = threading.Thread(target=self._run, daemon=True, name="timelapse")
        self.thread.start()
        return True

    def pause(self):
        """暂停抓帧（打印暂停时调用，避免成片出现长时间静止画面）。"""
        with self.lock:
            if self.session is None or self.session["paused"]:
                return False
            self.session["paused"] = True
            self.state.update(paused=True, message="延时摄影已暂停")
            return True

    def resume(self):
        """恢复抓帧。"""
        with self.lock:
            if self.session is None or not self.session["paused"]:
                return False
            self.session["paused"] = False
            self.state.update(paused=False, message="延时摄影进行中")
            return True

    def find_video_for_job(self, job_id: str) -> Path | None:
        if not job_id:
            return None
        with self.lock:
            cached = self._job_videos.get(str(job_id))
        if cached and Path(cached).is_file():
            return Path(cached)
        if self.gallery is not None:
            for item in self.gallery.listing(limit=200):
                if item.get("kind") == "timelapse" and item.get("tag") == str(job_id):
                    p = Path(item["path"])
                    if p.is_file():
                        return p
        if self.root.is_dir():
            safe_id = "".join(c for c in str(job_id) if c.isalnum() or c in ("-", "_"))[:24]
            if safe_id:
                for folder in sorted(self.root.glob(f"*_{safe_id}"), reverse=True):
                    mp4 = folder / "timelapse.mp4"
                    if mp4.is_file():
                        return mp4
        return None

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
        with self.lock:
            if self.session is None or self.session.get("paused"):
                return
        frame = self.camera.latest_full()
        if frame is None:
            return
        jpeg, stamp = frame
        with self.lock:
            session = self.session
            if session is None or session.get("paused") or session["last"] == stamp:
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
            ff = self.binary or shutil.which("ffmpeg") or "ffmpeg"
            command = [ff,
                       "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                       "-framerate", f"{1 / session['interval']:.6f}",
                       "-start_number", "0",
                       "-i", str(folder / "frame_%05d.jpg"),
                       "-r", "15", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                       str(target)]
            if os.name == "posix" and self.binary is None and shutil.which("nice"):
                command = ["nice", "-n", "10"] + command
            try:
                subprocess.run(command, check=False, timeout=300,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                target = None
            video = str(target) if target and target.exists() else ""
        if video:
            job_id = session.get("job_id", "")
            order_id = session.get("order_id", "")
            if job_id:
                with self.lock:
                    self._job_videos[job_id] = video
            if self.gallery is not None:
                self.gallery.add(video, kind="timelapse", tag=job_id or session["id"])
            cb = self.on_video_ready
            if cb is not None and (order_id or job_id):
                try:
                    threading.Thread(
                        target=cb,
                        args=(job_id, order_id, Path(video)),
                        daemon=True,
                        name="timelapse-cloud-upload",
                    ).start()
                except Exception:
                    pass
        with self.lock:
            self.state.update(active=False, paused=False, frames=frames, video=video,
                              message="延时摄影已停止" if video else "延时摄影已停止（合成失败）")
