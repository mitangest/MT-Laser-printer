"""USB v3 / boot v1 codec, aligned with stm32/tools/usb_host.py.
Kept within the device package for standalone RDK installation.
Conformance tests compare this codec with the firmware-side reference tool.
"""
from __future__ import annotations
import binascii
import re
import struct

VID, APP_PID, BOOT_PID = 0x0483, 0x5740, 0x5741
APP_BASE, APP_MAX = 0x08010000, 448 * 1024
MAX_LINE, MAX_COMMAND = 319, 191


def crc16(data: bytes) -> int:
    return binascii.crc_hqx(data, 0xFFFF)


def encode_command(seq: int, command: str) -> bytes:
    if not 1 <= seq <= 0xFFFFFFFF:
        raise ValueError("sequence must be 1..4294967295")
    if not 1 <= len(command) <= MAX_COMMAND or not re.fullmatch(r"[A-Z0-9_=,.+\-]+", command):
        raise ValueError("command must be uppercase ASCII, at most 191 characters")
    body = f"3,CMD,{seq},{command}".encode("ascii")
    return b"@" + body + f"*{crc16(body):04X}\r\n".encode("ascii")


def decode_text(line: bytes) -> list[str]:
    if not line.endswith(b"\n"):
        raise ValueError("incomplete frame")
    raw = line[:-1]
    if raw.endswith(b"\r"):
        raw = raw[:-1]
    if len(raw) > MAX_LINE or not raw.startswith(b"@3,"):
        raise ValueError("invalid protocol version/length")
    body, separator, checksum = raw[1:].partition(b"*")
    if not separator or not re.fullmatch(rb"[0-9A-Fa-f]{4}", checksum):
        raise ValueError("invalid CRC field")
    if crc16(body) != int(checksum, 16):
        raise ValueError("CRC mismatch")
    if any(c < 32 or c > 126 for c in body):
        raise ValueError("non-ASCII payload")
    return body.decode("ascii").split(",")[1:]


def encode_ota(cmd: int, seq: int, payload: bytes = b"") -> bytes:
    if not 1 <= seq <= 0xFFFF or len(payload) > 516:
        raise ValueError("OTA sequence/payload out of range")
    body = struct.pack("<BBHH", 1, cmd, seq, len(payload)) + payload
    return b"\xaa\x55" + body + struct.pack("<H", crc16(body))


class OtaDecoder:
    def __init__(self):
        self.buffer = bytearray()

    def feed(self, data: bytes) -> list[tuple[int, int, bytes]]:
        self.buffer.extend(data)
        frames = []
        while True:
            pos = self.buffer.find(b"\xaa\x55")
            if pos < 0:
                self.buffer[:] = b"\xaa" if self.buffer.endswith(b"\xaa") else b""
                break
            del self.buffer[:pos]
            if len(self.buffer) < 8:
                break
            version, cmd, seq, length = struct.unpack_from("<BBHH", self.buffer, 2)
            if version != 1 or length > 516:
                del self.buffer[0]
                continue
            size = 10 + length
            if len(self.buffer) < size:
                break
            frame = bytes(self.buffer[:size])
            if crc16(frame[2:-2]) != struct.unpack_from("<H", frame, size - 2)[0]:
                del self.buffer[0]
                continue
            frames.append((cmd, seq, frame[8:-2]))
            del self.buffer[:size]
        return frames


def validate_image(image: bytes) -> None:
    if not 512 <= len(image) <= APP_MAX:
        raise ValueError("App image must be 512..458752 bytes")
    msp, reset = struct.unpack_from("<II", image)
    if not 0x20000400 <= msp <= 0x2001FFC0 or msp % 8:
        raise ValueError("invalid App stack pointer")
    if not APP_BASE <= (reset & ~1) < APP_BASE + len(image) or not reset & 1:
        raise ValueError("not an App image linked at 0x08010000; do not upload full/boot images")


def format_aim_command(enabled: bool, permille: int = 50) -> str:
    """构建 STM32 5% 弱光瞄准指令（硬限幅 5..50 千分比）。"""
    if not enabled:
        return "AIM=OFF"
    if isinstance(permille, bool) or not isinstance(permille, int) or not 5 <= permille <= 50:
        raise ValueError("AIM permille must be integer in 5..50")
    return f"AIM=ON,{permille}"


def format_z_goto_command(z_mm: float, rpm: int = 40) -> str:
    """构建 STM32 Z_GOTO 精准毫米定位指令（-56.0..0.0 mm, 8..150 rpm）。"""
    if not (-56.001 <= float(z_mm) <= 0.001):
        raise ValueError("Z_GOTO target must be within [-56.0, 0.0] mm")
    if isinstance(rpm, bool) or not isinstance(rpm, int) or not 8 <= rpm <= 150:
        raise ValueError("Z_GOTO rpm must be integer in 8..150")
    clamped = max(-56.0, min(0.0, float(z_mm)))
    return f"Z_GOTO={clamped:.2f},{rpm}"


def format_print_seg_batch(job_id: int, seg1_id: int, segments) -> tuple[str, int]:
    """将 1..3 段打包为不超过 191 字节的 PRINT_SEG 命令，返回 (命令字符串, 实际打包段数)。"""
    if job_id <= 0 or seg1_id <= 0:
        raise ValueError("job_id and seg1_id must be positive integers")
    if not segments:
        raise ValueError("segments batch must not be empty")
    prefix = f"PRINT_SEG={int(job_id)},{int(seg1_id)}"
    cmd = prefix
    packed = 0
    for seg in segments[:3]:
        if isinstance(seg, dict):
            x_um = int(seg["x_um"])
            y_um = int(seg["y_um"])
            z_um = int(seg["z_um"])
            feed = int(seg["feed_um_s"])
            laser = int(seg["laser_permille"])
            fan = int(seg.get("fan_permille", seg.get("fan_flag", 1)))
        else:
            x_um = int(seg.x_um)
            y_um = int(seg.y_um)
            z_um = int(seg.z_um)
            feed = int(seg.feed_um_s)
            laser = int(seg.laser_permille)
            fan = int(getattr(seg, "fan_permille", getattr(seg, "fan_flag", 1)))
        part = f",{x_um},{y_um},{z_um},{feed},{laser},{fan}"
        if len(cmd) + len(part) > MAX_COMMAND:
            if packed == 0:
                raise ValueError("single PRINT_SEG exceeds MAX_COMMAND=191")
            break
        cmd += part
        packed += 1
    return cmd, packed


def format_eng_begin(
    job_id: int,
    total_rows: int,
    rpm: int,
    max_permille: int,
    overscan_um: int,
    backlash_um: int = 0,
    sweep_mode: int = 0,
    scan_axis: int = 0,
) -> str:
    """构建 STM32 硬件光栅引擎 ENG_BEGIN 会话启动命令（scan_axis: 0=X横向, 1=Y纵向, 2=45°斜扫, 3=135°斜扫）。"""
    if job_id <= 0 or total_rows <= 0:
        raise ValueError("job_id and total_rows must be positive")
    if not 15 <= int(rpm) <= 220:
        raise ValueError("raster rpm must be in 15..220")
    if not 1 <= int(max_permille) <= 1000:
        raise ValueError("raster max_permille must be in 1..1000")
    if not 1000 <= int(overscan_um) <= 15000:
        raise ValueError("overscan_um must be in 1000..15000")
    if not 0 <= int(backlash_um) <= 3000:
        raise ValueError("backlash_um must be in 0..3000")
    if int(sweep_mode) not in (0, 1):
        raise ValueError("sweep_mode must be 0 or 1")
    if int(scan_axis) not in (0, 1, 2, 3):
        raise ValueError("scan_axis must be 0 (X), 1 (Y), 2 (D45) or 3 (D135)")
    cmd = (
        f"ENG_BEGIN={int(job_id)},{int(total_rows)},{int(rpm)},{int(max_permille)},"
        f"{int(overscan_um)},{int(backlash_um)},{int(sweep_mode)}"
    )
    if int(scan_axis) != 0:
        cmd += f",{int(scan_axis)}"
    if len(cmd) > MAX_COMMAND:
        raise ValueError("ENG_BEGIN exceeds MAX_COMMAND=191")
    return cmd


def format_eng_row_packets(job_id: int, row_id: int, row) -> list[str]:
    """将单行 RasterRow 自动拆包为 1 条 ENG_ROW + 0..N 条 ENG_CONT（每帧严格 <= 191 字节，支持 B/G/8）。"""
    if job_id <= 0 or row_id <= 0:
        raise ValueError("job_id and row_id must be positive")
    fmt_int = int(row.fmt)
    fmt_char = "B" if fmt_int == 0 else ("8" if fmt_int == 2 else "G")
    hex_str = row.to_hex_string()
    if not hex_str:
        raise ValueError("raster row hex payload must not be empty")

    hdr = (
        f"ENG_ROW={int(job_id)},{int(row_id)},{int(row.y_um)},{int(row.x0_um)},"
        f"{int(row.pw_um)},{int(row.npix)},{int(row.direction)},{fmt_char},"
    )
    avail = MAX_COMMAND - len(hdr)
    if fmt_char == "8":
        avail &= ~1  # 8-bit 灰度每像素 2 hex 字符，强制偶数对齐绝不截断半字节
    if avail < 4:
        raise ValueError("ENG_ROW header exceeds MAX_COMMAND")

    first_hex = hex_str[:avail]
    packets = [hdr + first_hex]
    pos_hex = len(first_hex)
    pos_px = min(int(row.npix), (pos_hex * 4) if fmt_char == "B" else ((pos_hex // 2) if fmt_char == "8" else pos_hex))

    while pos_hex < len(hex_str):
        cont_hdr = f"ENG_CONT={int(job_id)},{int(row_id)},{int(pos_px)},"
        c_avail = MAX_COMMAND - len(cont_hdr)
        if fmt_char == "8":
            c_avail &= ~1
        if c_avail < 4:
            raise ValueError("ENG_CONT header exceeds MAX_COMMAND")
        chunk = hex_str[pos_hex : pos_hex + c_avail]
        packets.append(cont_hdr + chunk)
        pos_hex += len(chunk)
        pos_px = min(int(row.npix), (pos_hex * 4) if fmt_char == "B" else ((pos_hex // 2) if fmt_char == "8" else pos_hex))
    return packets


def format_eng_fin(job_id: int) -> str:
    """构建 STM32 硬件光栅引擎 ENG_FIN 输入结束命令。"""
    if job_id <= 0:
        raise ValueError("job_id must be positive")
    return f"ENG_FIN={int(job_id)}"

