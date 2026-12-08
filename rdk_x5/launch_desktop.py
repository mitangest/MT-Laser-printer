#!/usr/bin/env python3
"""RDK X5 BLE 桌面控制窗口启动器（自动探测 X11 DISPLAY 与本地后端，不抢占 BLE 单连接）。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import List, Optional, Tuple

from mt_laser_ble.ble_link import BleStm32Link
from mt_laser_ble.config import AppConfig
from mt_laser_ble.web_server import MTLaserBleWebServer

BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("mt_laser_ble.desktop")

CHROMIUM_CANDIDATES = (
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "microsoft-edge",
    "msedge",
)
CHROMIUM_EXTRA_PATHS = (
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
)
DESKTOP_SESSION_PROCS = frozenset({
    "xfce4-session",
    "xfwm4",
    "gnome-shell",
    "gnome-session-binary",
    "lxsession",
    "lxqt-session",
    "mate-session",
    "openbox",
    "plasmashell",
    "Xorg",
})


def is_server_ready(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/api/info", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def wait_server_ready(host: str, port: int, timeout_s: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if is_server_ready(host, port, timeout=0.4):
            return True
        time.sleep(0.15)
    return False


def find_chromium_binary() -> Optional[str]:
    for name in CHROMIUM_CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    for path in CHROMIUM_EXTRA_PATHS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def build_chromium_cmd(
    binary: str,
    url: str,
    width: int = 1280,
    height: int = 800,
    kiosk: bool = False,
    profile_dir: Optional[Path] = None,
) -> List[str]:
    prof = profile_dir or (Path.home() / ".cache" / "mt-laser-ble-chromium")
    cmd = [
        binary,
        f"--app={url}",
        f"--user-data-dir={prof}",
        "--class=MTLaserBleControl",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-infobars",
        "--disable-session-crashed-bubble",
        "--disable-features=TranslateUI",
    ]
    if kiosk:
        cmd.append("--kiosk")
    else:
        cmd.append(f"--window-size={width},{height}")
    return cmd


class EmbeddedBleBackend:
    """本地未运行 systemd 服务时，在后台线程内嵌运行 BLE + HTTP/WS 后端。"""

    def __init__(self, cfg: AppConfig, config_path: Path) -> None:
        self.cfg = cfg
        self.config_path = config_path
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_evt: Optional[asyncio.Event] = None
        self._ready_evt = threading.Event()
        self.bound_port: int = cfg.http_port
        self.error: Optional[Exception] = None

    def start(self) -> int:
        self._thread = threading.Thread(target=self._run, name="mt_ble_backend", daemon=True)
        self._thread.start()
        self._ready_evt.wait(timeout=8.0)
        if self.error is not None:
            raise self.error
        return self.bound_port

    def _run(self) -> None:
        async def runner() -> None:
            self._loop = asyncio.get_running_loop()
            self._stop_evt = asyncio.Event()
            link = BleStm32Link(device_name=self.cfg.ble_device_name, address=self.cfg.ble_address)
            srv = MTLaserBleWebServer(
                config=self.cfg,
                config_path=self.config_path,
                web_index_path=BASE_DIR / "web" / "index.html",
                link=link,
            )
            try:
                self.bound_port = await srv.start()
                await link.start()
            except Exception as exc:
                self.error = exc
                self._ready_evt.set()
                await link.stop()
                return

            self._ready_evt.set()
            await self._stop_evt.wait()
            await srv.stop()
            await link.stop()

        asyncio.run(runner())

    def stop(self) -> None:
        if self._loop and self._stop_evt and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._stop_evt.set)
        if self._thread is not None:
            self._thread.join(timeout=4.0)
            self._thread = None


def _discover_linux_desktop_env() -> dict:
    found: dict = {}
    proc_root = Path("/proc")
    if proc_root.is_dir():
        preferred: dict = {}
        fallback: dict = {}
        for entry in proc_root.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw_env = (entry / "environ").read_bytes()
                if b"DISPLAY=" not in raw_env:
                    continue
                comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                continue
            parsed: dict = {}
            for item in raw_env.split(b"\x00"):
                if b"=" not in item:
                    continue
                k_b, v_b = item.split(b"=", 1)
                k = k_b.decode("utf-8", errors="ignore")
                if k in ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"):
                    v = v_b.decode("utf-8", errors="ignore")
                    if v:
                        parsed[k] = v
            if "DISPLAY" not in parsed:
                continue
            if comm in DESKTOP_SESSION_PROCS:
                preferred = parsed
                if "XAUTHORITY" in parsed:
                    break
            elif not fallback or ("XAUTHORITY" in parsed and "XAUTHORITY" not in fallback):
                fallback = parsed
        found = preferred or fallback

    if "DISPLAY" not in found:
        x11_dir = Path("/tmp/.X11-unix")
        if x11_dir.is_dir():
            nums = [int(s.name[1:]) for s in x11_dir.iterdir() if s.name.startswith("X") and s.name[1:].isdigit()]
            if nums:
                nums.sort()
                found["DISPLAY"] = f":{nums[0]}"
        if "DISPLAY" not in found:
            found["DISPLAY"] = ":0"

    if "XAUTHORITY" not in found:
        uid = os.getuid() if hasattr(os, "getuid") else 1000
        candidates = [Path.home() / ".Xauthority", Path(f"/run/user/{uid}/gdm/Xauthority")]
        run_user = Path(f"/run/user/{uid}")
        if run_user.is_dir():
            candidates.extend(sorted(run_user.glob(".mutter-Xwaylandauth.*")))
            candidates.extend(sorted(run_user.glob("xauth_*")))
        for c in candidates:
            if c.is_file():
                found["XAUTHORITY"] = str(c)
                break
    return found


def ensure_linux_display_env(display_override: Optional[str] = None) -> dict:
    if display_override:
        os.environ["DISPLAY"] = display_override
    if sys.platform.startswith("linux"):
        if not os.environ.get("DISPLAY") or not os.environ.get("XAUTHORITY"):
            discovered = _discover_linux_desktop_env()
            for key in ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"):
                if not os.environ.get(key) and discovered.get(key):
                    os.environ[key] = discovered[key]
    return os.environ.copy()


def launch_window(
    url: str,
    engine: str = "auto",
    width: int = 1280,
    height: int = 800,
    kiosk: bool = False,
    display_override: Optional[str] = None,
) -> Tuple[str, int]:
    env = ensure_linux_display_env(display_override=display_override)

    if engine in ("auto", "chromium"):
        chrome = find_chromium_binary()
        if chrome:
            cmd = build_chromium_cmd(chrome, url, width=width, height=height, kiosk=kiosk)
            log.info("拉起 Chromium 独立应用窗口: %s", " ".join(cmd))
            proc = subprocess.Popen(cmd, env=env)
            return "chromium", int(proc.wait())
        if engine == "chromium":
            raise RuntimeError("未找到 Chromium/Chrome，请安装 chromium 或改用 --engine tk")

    if engine in ("auto", "webview"):
        try:
            import webview  # type: ignore

            webview.create_window("MT-Laser-printer RDK X5 BLE 控制台", url=url, width=width, height=height, fullscreen=kiosk)
            webview.start()
            return "webview", 0
        except ImportError:
            if engine == "webview":
                raise RuntimeError("未安装 pywebview，请改用 --engine auto/tk")

    if engine in ("auto", "tk"):
        from mt_laser_ble.tk_console import run_tk_console

        log.info("拉起原生 Tkinter BLE 桌面控制终端: %s", url)
        return "tk", run_tk_console(url, width=width, height=height, fullscreen=kiosk)

    if engine == "browser":
        opener = shutil.which("xdg-open") or shutil.which("firefox")
        if opener:
            proc = subprocess.Popen([opener, url], env=env)
            return "browser", int(proc.wait())
        raise RuntimeError("未找到系统浏览器")

    raise ValueError(f"不支持的窗口引擎: {engine}")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="MT-Laser-printer RDK X5 BLE 桌面窗口启动器")
    p.add_argument("--device", default=None, help="目标 ESP32 BLE 广播名（默认 CoreXY_ESP32_B）")
    p.add_argument("--address", default=None, help="目标 ESP32 BLE MAC 地址（可选）")
    p.add_argument("--rdk-bt-name", default=None, help="RDK X5 本机蓝牙名称（留空不改）")
    p.add_argument("--host", default=None, help="后端监听地址（默认 0.0.0.0）")
    p.add_argument("--http-port", type=int, default=None, help="后端端口（默认 8080）")
    p.add_argument("--config", default=str(BASE_DIR / "config.json"), help="配置文件路径")
    p.add_argument("--engine", choices=("auto", "chromium", "webview", "tk", "browser"), default="auto")
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=800)
    p.add_argument("--kiosk", action="store_true")
    p.add_argument("--display", default=None)
    p.add_argument("--debug", action="store_true")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config_path = Path(args.config)
    cfg = AppConfig.load(config_path)
    if args.device:
        cfg.ble_device_name = args.device
    if args.address is not None:
        cfg.ble_address = args.address
    if args.rdk_bt_name is not None:
        cfg.rdk_bt_name = args.rdk_bt_name
    if args.host:
        cfg.http_host = args.host
    if args.http_port:
        cfg.http_port = args.http_port

    backend: Optional[EmbeddedBleBackend] = None
    http_port = cfg.http_port

    if is_server_ready("127.0.0.1", http_port):
        log.info("检测到本地 BLE 后端已在端口 %d 运行，桌面窗口直接复用连接", http_port)
    else:
        log.info("本地后端未运行，正在内嵌启动 ESP32 BLE 链路与 HTTP/WS 服务...")
        backend = EmbeddedBleBackend(cfg, config_path)
        http_port = backend.start()
        if not wait_server_ready("127.0.0.1", http_port, timeout_s=8.0):
            log.error("本地后端启动超时")
            backend.stop()
            return 1

    url = f"http://127.0.0.1:{http_port}"
    try:
        used_engine, rc = launch_window(
            url=url,
            engine=args.engine,
            width=args.width,
            height=args.height,
            kiosk=args.kiosk,
            display_override=args.display,
        )
        log.info("桌面窗口已关闭 (engine=%s, rc=%d)", used_engine, rc)
        return rc
    except KeyboardInterrupt:
        return 0
    except RuntimeError as exc:
        log.error("拉起桌面窗口失败: %s", exc)
        return 1
    finally:
        if backend is not None:
            log.info("正在安全关闭内嵌 BLE 后端...")
            backend.stop()


if __name__ == "__main__":
    sys.exit(main())
