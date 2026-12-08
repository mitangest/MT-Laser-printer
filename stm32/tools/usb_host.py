#!/usr/bin/env python3
"""MT Laser USB CDC protocol v3 client and Bootloader uploader.

Install pyserial, then run this file with --help. No hardware action on import.
"""
from __future__ import annotations

import argparse
import binascii
import re
import struct
import sys
import time
from pathlib import Path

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


def ports():
    from serial.tools import list_ports
    return list(list_ports.comports())


def select_port(pid: int, explicit: str | None = None, serial_number: str | None = None):
    available = ports()
    if explicit:
        match = next((p for p in available if p.device.lower() == explicit.lower()), None)
        if match is None:
            raise FileNotFoundError(explicit)
        return match
    matches = [p for p in available if p.vid == VID and p.pid == pid
               and (serial_number is None or p.serial_number == serial_number)]
    if len(matches) > 1:
        raise RuntimeError("multiple devices; specify --port / --serial-number")
    if not matches:
        raise FileNotFoundError(f"USB {VID:04X}:{pid:04X}")
    return matches[0]


def wait_port(pid, explicit=None, serial_number=None, timeout=15.0):
    deadline = time.monotonic() + timeout
    while True:
        try:
            return select_port(pid, explicit, serial_number)
        except FileNotFoundError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"device {VID:04X}:{pid:04X} did not enumerate")
            time.sleep(0.1)


def open_port(device):
    import serial
    # The baud value is a CDC line-coding hint only. DTR identifies an open session.
    return serial.Serial(device, baudrate=115200, timeout=0.03, write_timeout=0.5)


class HostClient:
    def __init__(self, port, on_event=print):
        self.port, self.on_event = port, on_event
        self.seq = 0
        self.rx = bytearray()
        self.discard = False
        self.failed = False

    def receive(self):
        frames = []
        for byte in self.port.read(max(1, min(self.port.in_waiting, 1024))):
            if byte == 10:
                if not self.discard and self.rx:
                    try:
                        frames.append(decode_text(bytes(self.rx) + b"\n"))
                    except ValueError:
                        pass
                self.rx.clear()
                self.discard = False
            elif not self.discard:
                self.rx.append(byte)
                if len(self.rx) > MAX_LINE:
                    self.rx.clear()
                    self.discard = True
        return frames

    def request(self, command: str, timeout=0.25, retries=2):
        if self.failed:
            raise RuntimeError("previous outcome unknown; reconnect and inspect state before sending commands")
        self.seq += 1
        wire = encode_command(self.seq, command)
        expected_op = command.split("=", 1)[0]
        expected_op = {"BOOT": "OTA_ENTER", "GOTO_STOP": "STOP"}.get(expected_op, expected_op)
        for _ in range(retries + 1):
            self.port.write(wire)  # Retry the exact same bytes and sequence.
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                for frame in self.receive():
                    if len(frame) >= 3 and frame[0] in ("ACK", "NAK") and frame[1] == str(self.seq):
                        if frame[0] == "NAK":
                            raise RuntimeError(",".join(frame))
                        if frame[2] != expected_op:
                            self.on_event("Ignored mismatched response: " + ",".join(frame))
                            continue
                        return frame
                    self.on_event(",".join(frame))
        self.failed = True
        raise TimeoutError(f"{command}: response missing; execution outcome unknown")

    def watch(self, seconds: float):
        deadline = time.monotonic() + seconds
        next_ping = time.monotonic()
        while time.monotonic() < deadline:
            if time.monotonic() >= next_ping:
                self.request("PING")
                next_ping = time.monotonic() + 0.25
            for frame in self.receive():
                self.on_event(",".join(frame))


class BootClient:
    def __init__(self, port):
        self.port = port
        self.seq = 0
        self.decoder = OtaDecoder()
        self.failed = False

    def request(self, cmd, payload=b"", timeout=0.8, retries=2):
        if self.failed:
            raise RuntimeError("previous OTA outcome unknown; reconnect and restart the upload")
        self.seq += 1
        wire = encode_ota(cmd, self.seq, payload)
        for _ in range(retries + 1):
            self.port.write(wire)
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                data = self.port.read(max(1, min(self.port.in_waiting, 1024)))
                for kind, seq, body in self.decoder.feed(data):
                    if seq != self.seq or len(body) < 2 or body[0] != cmd:
                        continue
                    if kind == 0x82:
                        raise RuntimeError(f"OTA command {cmd}: NACK {body.hex()}")
                    if kind == 0x81 and body[1] == 0:
                        return body[2:]
        self.failed = True
        raise TimeoutError(f"OTA command {cmd}: response missing")

    def flash(self, image: bytes, version: int, progress=print):
        validate_image(image)
        info = self.request(1)
        if len(info) != 24:
            raise ValueError("unexpected Bootloader HELLO length")
        _, base, maximum, _, chunk, _, _, _ = struct.unpack("<IIIIHBBI", info)
        if base != APP_BASE or len(image) > min(maximum, APP_MAX) or chunk < 16:
            raise ValueError("Bootloader partition/chunk capability mismatch")
        chunk = min(chunk, 512) & ~3
        checksum = binascii.crc32(image) & 0xFFFFFFFF
        ack = self.request(2, struct.pack("<IIIHH", len(image), checksum, version, chunk, 0), timeout=15.0)
        if len(ack) != 8 or struct.unpack_from("<H", ack, 4)[0] != chunk:
            raise ValueError("BEGIN chunk negotiation failed")
        for offset in range(0, len(image), chunk):
            block = image[offset:offset + chunk]
            ack = self.request(3, struct.pack("<I", offset) + block)
            if ack != struct.pack("<I", offset + len(block)):
                raise ValueError("DATA next_offset mismatch")
            if offset % (chunk * 32) == 0:
                progress(f"{offset + len(block)}/{len(image)} bytes")
        ack = self.request(4, timeout=3.0)
        if ack != struct.pack("<II", checksum, len(image)):
            raise ValueError("VERIFY CRC32/size mismatch")
        progress(f"Verified {len(image)} bytes, CRC32={checksum:08X}")
        self.request(5)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="App COM port or /dev/ttyACM*; auto-detect by default")
    parser.add_argument("--serial-number", help="USB device serial number for multi-board setups")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list", help="list serial devices")
    cmd = sub.add_parser("command", help="send a command; port close stops motion")
    cmd.add_argument("command")
    cmd.add_argument("--watch", type=float, default=0, help="keep port open with heartbeat for this many seconds")
    monitor = sub.add_parser("monitor", help="enable telemetry and heartbeat")
    monitor.add_argument("--seconds", type=float, default=60)
    flash = sub.add_parser("flash", help="upload App .bin via USB, then verify App re-enumeration")
    flash.add_argument("image", type=Path)
    flash.add_argument("--version", type=lambda s: int(s, 0), default=0x00030000)
    flash.add_argument("--boot", action="store_true", help="device is already in Bootloader; skip OTA_ENTER")
    flash.add_argument("--boot-port", help="explicit Bootloader COM port (may differ from App)")
    args = parser.parse_args(argv)
    if args.action == "list":
        for p in ports():
            print(f"{p.device}: {p.description}; VID={p.vid} PID={p.pid} SN={p.serial_number}")
        return 0
    if args.action == "flash":
        image = args.image.read_bytes()
        validate_image(image)  # Validate before telling the machine to enter Bootloader.
        if not 0 <= args.version <= 0xFFFFFFFF:
            raise ValueError("firmware version must fit uint32")
        serial_number = args.serial_number
        if not args.boot:
            app = select_port(APP_PID, args.port, serial_number)
            serial_number = app.serial_number
            with open_port(app.device) as port:
                client = HostClient(port)
                client.request("HELLO")
                client.request("OTA_ENTER")
        boot = wait_port(BOOT_PID, args.boot_port, serial_number)
        serial_number = boot.serial_number
        with open_port(boot.device) as port:
            BootClient(port).flash(image, args.version)
        app = wait_port(APP_PID, serial_number=serial_number)
        with open_port(app.device) as port:
            client = HostClient(port)
            print(",".join(client.request("HELLO")))
            print(",".join(client.request("INFO")))
        print(f"USB upgrade complete: {app.device}")
        return 0
    app = select_port(APP_PID, args.port, args.serial_number)
    with open_port(app.device) as port:
        client = HostClient(port)
        print(",".join(client.request("HELLO")))
        if args.action == "command":
            print(",".join(client.request(args.command)))
            client.watch(max(0, args.watch))
        else:
            client.request("TEL=ON")
            client.watch(max(0, args.seconds))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Stopped; closing USB triggers motion stop.", file=sys.stderr)
        raise SystemExit(130)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
