"""Local library of snapshots and time-lapse results."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import threading
import time
from pathlib import Path

MAX_ITEMS = 200


class Gallery:
    """Index of images kept on the device; the server pulls them by id."""

    def __init__(self, root=None, binary=None, clock=time.monotonic):
        self.root = Path(root) if root else Path.home() / "Pictures" / "mt-laser-camera"
        self.index_path = self.root / "library.json"
        self.thumbs = self.root / "thumbs"
        self.binary = binary
        self.clock = clock
        self.lock = threading.RLock()
        self.items = []
        self.load()

    def load(self):
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = []
        if not isinstance(data, list):
            data = []
        with self.lock:
            self.items = [item for item in data
                          if isinstance(item, dict) and item.get("path")]

    def save(self):
        with self.lock:
            payload = list(self.items)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self.index_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                                       encoding="utf-8")
        except OSError:
            return False
        return True

    def add(self, path, kind="snapshot", tag=""):
        path = Path(path)
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        item = {
            "id": time.strftime("%Y%m%d%H%M%S") + "-" + hashlib.sha1(str(path).encode()).hexdigest()[:6],
            "kind": kind,
            "tag": tag,
            "path": str(path),
            "name": path.name,
            "ts": time.time(),
            "size": size,
            "thumb": "",
        }
        with self.lock:
            self.items.insert(0, item)
            del self.items[MAX_ITEMS:]
        self.save()
        # Thumbnails are produced off the UI thread: ffmpeg takes long enough on
        # an ARM board to be visible in the panel.
        threading.Thread(target=self._make_thumbnail, args=(item["id"], path),
                         daemon=True, name="gallery-thumb").start()
        return item

    def _make_thumbnail(self, item_id, path):
        thumb = self._thumbnail(path)
        if not thumb:
            return
        with self.lock:
            for item in self.items:
                if item.get("id") == item_id:
                    item["thumb"] = str(thumb)
                    break
        self.save()

    def _thumbnail(self, path, width=160):
        try:
            self.thumbs.mkdir(parents=True, exist_ok=True)
            name = hashlib.sha1(str(path).encode()).hexdigest()[:12] + ".jpg"
            target = self.thumbs / name
            command = [self.binary or shutil.which("ffmpeg") or "ffmpeg",
                       "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                       "-i", str(path), "-vf", f"scale={width}:-1", "-q:v", "6", str(target)]
            subprocess.run(command, check=False, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        return target if target.exists() else None

    def listing(self, limit=100):
        with self.lock:
            return [dict(item) for item in self.items[:limit]]

    def get(self, item_id):
        with self.lock:
            for item in self.items:
                if item.get("id") == item_id:
                    return dict(item)
        return None
