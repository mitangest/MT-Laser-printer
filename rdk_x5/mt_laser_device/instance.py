"""Cross-process lock shared by desktop and CLI, including USB re-enumeration."""
import os
from pathlib import Path


class InstanceLock:
    def __enter__(self):
        # SSH and graphical sessions must share the lock even if SSH lacks XDG_RUNTIME_DIR.
        runtime = Path(f"/run/user/{os.getuid()}") if os.name == "posix" else None
        directory = runtime if runtime and runtime.is_dir() and runtime.stat().st_uid == os.getuid() else Path.home() / ".cache"
        directory.mkdir(parents=True, exist_ok=True)
        self.file = (directory / "mt-laser-device.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.file.seek(0)
                self.file.write(b"0")
                self.file.flush()
                self.file.seek(0)
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise RuntimeError("设备面板或 USB 命令行工具已运行，请先关闭另一个实例")
        return self

    def __exit__(self, *_):
        self.file.close()
