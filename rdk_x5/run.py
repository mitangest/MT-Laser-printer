#!/usr/bin/env python3
"""MT-Laser-printer 亚博 RDK X5 BLE 蓝牙上位机服务启动入口（对接 ESP32 NimBLE 网关）。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from mt_laser_ble import __version__
from mt_laser_ble.ble_link import BleStm32Link
from mt_laser_ble.config import AppConfig
from mt_laser_ble.web_server import MTLaserBleWebServer

BASE_DIR = Path(__file__).resolve().parent


def apply_rdk_bt_alias_if_configured(rdk_bt_name: str, log: logging.Logger) -> None:
    """若用户配置了 RDK 本机蓝牙名称且在 Linux BlueZ 下，尝试同步设置适配器别名。"""
    alias = (rdk_bt_name or "").strip()
    if not alias or not sys.platform.startswith("linux"):
        return
    btctl = shutil.which("bluetoothctl")
    if not btctl:
        return
    try:
        res = subprocess.run(
            [btctl, "system-alias", alias],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if res.returncode == 0:
            log.info("已设置 RDK X5 本机蓝牙别名: %s", alias)
        else:
            log.warning("设置蓝牙别名失败（可手动运行 bluetoothctl system-alias %s）: %s", alias, res.stderr.strip())
    except Exception as exc:
        log.warning("尝试设置蓝牙别名异常: %s", exc)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="MT-Laser-printer RDK X5 BLE 蓝牙中继上位机服务")
    p.add_argument("--device", default=None, help="目标 ESP32 BLE 广播名（默认 CoreXY_ESP32_B）")
    p.add_argument("--address", default=None, help="目标 ESP32 BLE MAC 地址（可选，留空自动扫描）")
    p.add_argument("--rdk-bt-name", default=None, help="RDK X5 本机蓝牙名称（留空不改；如 ESP32 启用了主机名校验请保持一致）")
    p.add_argument("--host", default=None, help="HTTP 监听地址（默认 0.0.0.0）")
    p.add_argument("--http-port", type=int, default=None, help="HTTP/WebSocket 监听端口（默认 8080）")
    p.add_argument("--config", default=str(BASE_DIR / "config.json"), help="配置文件路径")
    p.add_argument("--ui", action="store_true", help="启动服务后同时在 RDK X5 桌面拉起控制窗口")
    p.add_argument("--kiosk", action="store_true", help="配合 --ui 以全屏 Kiosk 模式拉起窗口")
    p.add_argument(
        "--ui-engine",
        choices=("auto", "chromium", "webview", "tk", "browser"),
        default="auto",
        help="桌面窗口引擎（默认 auto）",
    )
    p.add_argument("--debug", action="store_true", help="输出调试日志")
    return p.parse_args()


async def main_async(args: argparse.Namespace) -> int:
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

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    log = logging.getLogger("mt_laser_ble.main")
    log.info("=== MT-Laser-printer RDK X5 BLE 控制台 v%s 启动 ===", __version__)
    log.info(
        "目标 ESP32 BLE 网关: name=%s, addr=%s, rdk_bt_name=%s",
        cfg.ble_device_name,
        cfg.ble_address or "<自动扫描>",
        cfg.rdk_bt_name or "<留空不限>",
    )

    apply_rdk_bt_alias_if_configured(cfg.rdk_bt_name, log)

    link = BleStm32Link(device_name=cfg.ble_device_name, address=cfg.ble_address)
    server = MTLaserBleWebServer(
        config=cfg,
        config_path=config_path,
        web_index_path=BASE_DIR / "web" / "index.html",
        link=link,
    )

    await server.start()
    await link.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        log.info("正在安全关闭 Web 服务与 BLE 链路...")
        await server.stop()
        await link.stop()
    return 0


def main() -> int:
    args = parse_args()
    if args.ui or args.kiosk:
        from launch_desktop import main as desktop_main

        fwd = ["--config", args.config, "--engine", args.ui_engine]
        if args.device:
            fwd += ["--device", args.device]
        if args.address is not None:
            fwd += ["--address", args.address]
        if args.rdk_bt_name is not None:
            fwd += ["--rdk-bt-name", args.rdk_bt_name]
        if args.host:
            fwd += ["--host", args.host]
        if args.http_port:
            fwd += ["--http-port", str(args.http_port)]
        if args.kiosk:
            fwd.append("--kiosk")
        if args.debug:
            fwd.append("--debug")
        return desktop_main(fwd)

    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
