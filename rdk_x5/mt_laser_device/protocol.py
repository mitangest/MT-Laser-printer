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

