"""STM32F407 固件前置防呆校验、IEEE CRC32 与 BLE OTA_CTRL 报文解析模块。"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Dict, Tuple

OTA_APP_BASE_ADDR = 0x08010000
OTA_APP_END_ADDR = 0x080FFFFF
OTA_BL_BASE_ADDR = 0x08000000
OTA_SRAM_MIN_ADDR = 0x20000000
OTA_SRAM_MAX_ADDR = 0x20020000
OTA_APP_MIN_SIZE = 512
OTA_APP_MAX_SIZE = 983040  # 960 KB

SUPPORTED_OTA_UART_BAUDRATES = (115200, 230400, 460800, 921600)


def ota_crc32(data: bytes) -> int:
    """IEEE 802.3 CRC32（测试向量 b'123456789' -> 0xCBF43926）。"""
    return zlib.crc32(data) & 0xFFFFFFFF


def validate_stm32_image_header(hdr: bytes, total_size: int) -> Tuple[bool, int, int, str]:
    """
    STM32F407 纯二进制 App 镜像本地前置防呆校验。
    拦截 *_boot.bin / *_full.bin / .hex / .elf 及非法向量表或尺寸。
    """
    if total_size < OTA_APP_MIN_SIZE or total_size > OTA_APP_MAX_SIZE:
        return (
            False,
            0,
            0,
            f"固件大小 {total_size} B 超出合法范围 [{OTA_APP_MIN_SIZE} .. {OTA_APP_MAX_SIZE} B]",
        )
    if len(hdr) < 8:
        return False, 0, 0, "固件头部不足 8 字节"
    if hdr[0] == 0x3A:
        return False, 0, 0, "检测到 Intel HEX 文本文件，禁止烧录！请上传纯二进制 MT-Laser-printer.bin"
    if hdr[:4] == b"\x7fELF":
        return False, 0, 0, "检测到 ELF 可执行文件，禁止烧录！请上传纯二进制 MT-Laser-printer.bin"

    msp, rst = struct.unpack_from("<II", hdr, 0)
    if not (OTA_SRAM_MIN_ADDR <= msp <= OTA_SRAM_MAX_ADDR):
        return (
            False,
            msp,
            rst,
            f"MSP=0x{msp:08X} 不在 STM32F407 SRAM 范围 (0x20000000..0x20020000)",
        )
    if OTA_BL_BASE_ADDR <= rst < OTA_APP_BASE_ADDR:
        return (
            False,
            msp,
            rst,
            f"Reset_Handler=0x{rst:08X} 位于 Bootloader 区（疑似 *_boot.bin 或 *_full.bin），严禁烧录！",
        )
    if not (OTA_APP_BASE_ADDR <= rst <= OTA_APP_END_ADDR) or (rst & 1) == 0:
        return (
            False,
            msp,
            rst,
            f"Reset_Handler=0x{rst:08X} 非合法 App Thumb 入口 (0x08010000..0x080FFFFF 奇数)",
        )
    return True, msp, rst, ""


def pack_ble_ota_data_chunk(offset: int, chunk: bytes) -> bytes:
    """打包 BLE OTA_DATA 特征写入包：[offset(u32 LE)][chunk_bytes]。"""
    return struct.pack("<I", offset) + chunk


def format_ble_ota_start_cmd(
    total_size: int, crc32: int, fw_version: int = 0x00020100, uart_baud: int = 460800
) -> str:
    """构造写往 ESP32 OTA_CTRL 特征的 START 控制命令。"""
    if uart_baud not in SUPPORTED_OTA_UART_BAUDRATES:
        raise ValueError(f"不支持的 STM32 UART OTA 波特率: {uart_baud}")
    return f"START,{total_size},{crc32:08X},{fw_version:08X},{uart_baud}"


@dataclass(frozen=True)
class OtaCtrlEvent:
    """解析自 ESP32 OTA_CTRL Notify 的结构化事件。"""

    kind: str  # OK | ERR | RX_ACK | RX_NACK | PROG | DONE | EVT | STATUS | RAW
    raw: str
    fields: Tuple[str, ...]
    kv: Dict[str, str]


def parse_ota_ctrl_notify(text: str) -> OtaCtrlEvent:
    """解析 ESP32 通过 OTA_CTRL Notify 上报的 ASCII 控制事件。"""
    raw = text.strip()
    parts = tuple(raw.split(",")) if raw else ()
    kind = parts[0] if parts else "RAW"
    kv: Dict[str, str] = {}
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            kv[k.strip()] = v.strip()
    return OtaCtrlEvent(kind=kind, raw=raw, fields=parts, kv=kv)
