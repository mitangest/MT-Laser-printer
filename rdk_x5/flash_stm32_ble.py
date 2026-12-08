#!/usr/bin/env python3
"""MT-Laser-printer RDK X5 经 ESP32 BLE 网关一键远程烧录 STM32 固件命令行工具。

流程（严格对齐 ESP32 NimBLE 网关契约）：
1. 本地防呆校验：拦截 *_boot.bin / *_full.bin / .hex / .elf，校验 STM32F407 向量表与 IEEE CRC32；
2. BLE 连接 CoreXY_ESP32_B -> OTA_CTRL 下发 START -> 4 KB 窗口流控向 OTA_DATA 暂存至 ESP32 Flash；
3. 下发 COMMIT -> ESP32 二次校验后经 UART2 (默认 460800 bps) 本地驱动 STM32 Bootloader OTA v1；
4. 实时显示双阶段进度条直至 DONE，随后自动发送 VER / INFO 复核新固件上线。

示例：
  python3 flash_stm32_ble.py MT-Laser-printer.bin
  python3 flash_stm32_ble.py MT-Laser-printer.bin --device CoreXY_ESP32_B --baud 460800
  python3 flash_stm32_ble.py MT-Laser-printer.bin --rescue
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path
from typing import List, Optional

from mt_laser_ble.ble_link import BleStm32Link, BleTransport
from mt_laser_ble.config import DEFAULT_BLE_DEVICE_NAME, DEFAULT_OTA_UART_BAUD
from mt_laser_ble.ota_proto import (
    SUPPORTED_OTA_UART_BAUDRATES,
    ota_crc32,
    validate_stm32_image_header,
)


def parse_fw_version(raw: str) -> int:
    text = raw.strip()
    if "." in text:
        parts = text.split(".")
        if len(parts) != 3:
            raise ValueError(f"非法版本号格式 '{raw}'，请使用 X.Y.Z（如 2.1.0）或 0x00020100")
        major, minor, patch = (int(x, 10) for x in parts)
        if not (0 <= major <= 255 and 0 <= minor <= 255 and 0 <= patch <= 255):
            raise ValueError(f"版本号分段越界: '{raw}'")
        return (major << 16) | (minor << 8) | patch
    return int(text, 0)


def validate_firmware_file(bin_path: Path) -> tuple[bool, bytes, int, int, int, str]:
    if not bin_path.is_file():
        return False, b"", 0, 0, 0, f"固件文件不存在: {bin_path}"
    lname = bin_path.name.lower()
    if lname.endswith(".hex"):
        return False, b"", 0, 0, 0, f"禁止烧录 Intel HEX 文件 ({bin_path.name})，请选择纯二进制 .bin"
    if lname.endswith(".elf") or lname.endswith(".axf"):
        return False, b"", 0, 0, 0, f"禁止烧录 ELF 文件 ({bin_path.name})，请选择纯二进制 .bin"
    if lname.endswith("_boot.bin") or lname.endswith("_full.bin"):
        return False, b"", 0, 0, 0, f"文件名疑似 Bootloader 或合并镜像 ({bin_path.name})，严禁 OTA 烧录"

    data = bin_path.read_bytes()
    ok, msp, rst, err_msg = validate_stm32_image_header(data[:8], len(data))
    if not ok:
        return False, b"", msp, rst, 0, err_msg
    return True, data, msp, rst, ota_crc32(data), ""


def _render_bar(label: str, sent: int, total: int, kbps: float, width: int = 24) -> str:
    ratio = max(0.0, min(1.0, (sent / total) if total > 0 else 0.0))
    filled = int(round(ratio * width))
    bar = "#" * filled + "-" * (width - filled)
    return f"\r  [{label:<10}] [{bar}] {ratio * 100:5.1f}%  {sent:7d}/{total} B  {kbps:5.1f} KB/s"


async def flash_firmware_ble_async(
    bin_path: Path,
    device_name: str = DEFAULT_BLE_DEVICE_NAME,
    address: str = "",
    fw_version: int = 0x00020100,
    uart_baud: int = DEFAULT_OTA_UART_BAUD,
    rescue_first: bool = False,
    verify_app: bool = True,
    connect_timeout_s: float = 12.0,
    transport: Optional[BleTransport] = None,
    stream=None,
) -> int:
    out = stream or sys.stdout

    ok, bin_data, msp, rst, crc32, err_msg = validate_firmware_file(bin_path)
    if not ok:
        print(f"[预检拦截] {err_msg}", file=out)
        return 2
    if uart_baud not in SUPPORTED_OTA_UART_BAUDRATES:
        print(f"[参数错误] 不支持的 UART2 波特率: {uart_baud}", file=out)
        return 2

    print("============================================================", file=out)
    print("  MT-Laser-printer RDK X5 -> ESP32 BLE 远程烧录工具", file=out)
    print("============================================================", file=out)
    print(f"  固件文件      : {bin_path}", file=out)
    print(f"  镜像大小      : {len(bin_data)} B ({len(bin_data) / 1024.0:.2f} KB)", file=out)
    print(f"  初始栈顶 MSP  : 0x{msp:08X}", file=out)
    print(f"  Reset_Handler : 0x{rst:08X} (合法 STM32F407 App 入口)", file=out)
    print(f"  IEEE CRC32    : 0x{crc32:08X}", file=out)
    print(f"  目标 BLE 网关 : {device_name} ({address or '自动扫描'})", file=out)
    print(f"  UART2 提速    : {uart_baud} bps", file=out)
    print("------------------------------------------------------------", file=out)

    link = BleStm32Link(device_name=device_name, address=address, transport=transport)
    in_bar = False
    last_bar_t = 0.0

    def end_bar() -> None:
        nonlocal in_bar
        if in_bar:
            print("", file=out, flush=True)
            in_bar = False

    def on_stage(stage: str, msg: str) -> None:
        end_bar()
        print(f"  [{stage:<14}] {msg}", file=out, flush=True)

    def on_progress(phase: str, sent: int, total: int, kbps: float) -> None:
        nonlocal in_bar, last_bar_t
        now = time.monotonic()
        if sent < total and (now - last_bar_t) < 0.08:
            return
        last_bar_t = now
        lbl = "BLE_STAGE" if phase == "BLE_UPLOAD" else "UART_FLASH"
        out.write(_render_bar(lbl, sent, total, kbps))
        out.flush()
        in_bar = True

    t0 = time.monotonic()
    await link.start()
    try:
        print(f"  [BLE_CONN      ] 正在搜索并连接 {device_name}...", file=out, flush=True)
        deadline = time.monotonic() + connect_timeout_s
        while not link.is_ble_connected and time.monotonic() < deadline:
            await asyncio.sleep(0.15)

        if not link.is_ble_connected:
            print(f"  [ERROR         ] BLE 连接失败: {link.ble_error or '超时'}", file=out, flush=True)
            print(
                "  [排查提示      ] 1) 确认 ESP32 已上电且指示灯慢闪（若已有 Web 后台占连，请先停用后台服务）；\n"
                "                   2) 检查蓝牙状态: `bluetoothctl show` / `sudo systemctl status bluetooth`。",
                file=out,
                flush=True,
            )
            return 1

        print(
            f"  [BLE_CONN      ] 已连接 {link.peer_name} ({link.peer_address}), MTU={link.ble_mtu} B",
            file=out,
            flush=True,
        )

        if rescue_first:
            print("  [RESCUE        ] 已通知 ESP32 在 6 秒内截停 STM32 250ms 启动窗口，请立即给 STM32 上电/复位...", file=out, flush=True)
            rok, rmsg, _ = await link.rescue_sync(duration_ms=6000)
            if not rok:
                print(f"  [ERROR         ] {rmsg}", file=out, flush=True)
                return 1
            print(f"  [RESCUE        ] {rmsg}", file=out, flush=True)

        res = await link.ota_upgrade(
            bin_data=bin_data,
            fw_version=fw_version,
            uart_baud=uart_baud,
            stage_cb=on_stage,
            progress_cb=on_progress,
        )
        end_bar()

        if not res.ok:
            print(f"\n[烧录失败] stage={res.stage_failed}: {res.error}", file=out, flush=True)
            return 1

        elapsed = time.monotonic() - t0
        print("------------------------------------------------------------", file=out)
        print(f"  烧录成功！总耗时 {elapsed:.2f} s，校验 CRC32=0x{res.verified_crc32:08X}", file=out, flush=True)
        if res.boot_detail:
            print(f"  新 App 启动事件 : {res.boot_detail}", file=out, flush=True)

        if verify_app and link.is_ble_connected:
            await asyncio.sleep(0.2)
            ver_rep = await link.cmd_ver()
            info_rep = await link.cmd_info()
            if ver_rep.ok:
                print(f"  新固件 VER 应答 : {ver_rep.extra}", file=out, flush=True)
            if info_rep.ok:
                print(f"  新固件 INFO 应答: {info_rep.extra}", file=out, flush=True)
        print("============================================================", file=out, flush=True)
        return 0
    finally:
        await link.stop()


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="MT-Laser-printer RDK X5 BLE 远程 STM32 固件刷写工具")
    p.add_argument("firmware", help="纯二进制 STM32 App 固件路径（MT-Laser-printer.bin）")
    p.add_argument("--device", default=DEFAULT_BLE_DEVICE_NAME, help="ESP32 BLE 广播名（默认 CoreXY_ESP32_B）")
    p.add_argument("--address", default="", help="ESP32 BLE MAC 地址（可选）")
    p.add_argument("--fw-ver", default="2.1.0", help="固件版本号（如 2.1.0 或 0x00020100，默认 2.1.0）")
    p.add_argument("--baud", type=int, default=DEFAULT_OTA_UART_BAUD, help="ESP32->STM32 UART2 提速波特率（默认 460800）")
    p.add_argument("--rescue", action="store_true", help="先进入 6 秒上电 250ms 窗口截停救砖，再自动刷写")
    p.add_argument("--no-verify-app", action="store_true", help="重启后跳过 VER/INFO 查询")
    p.add_argument("--verbose", action="store_true", help="输出调试日志")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        fw_ver = parse_fw_version(args.fw_ver)
    except ValueError as exc:
        print(f"[参数错误] {exc}", file=sys.stderr)
        return 2

    return asyncio.run(
        flash_firmware_ble_async(
            bin_path=Path(args.firmware),
            device_name=args.device,
            address=args.address,
            fw_version=fw_ver,
            uart_baud=args.baud,
            rescue_first=args.rescue,
            verify_app=not args.no_verify_app,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
