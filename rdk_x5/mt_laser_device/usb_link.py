"""Single-owner USB transport. UI never reads/writes a serial port directly."""
from __future__ import annotations

import struct
import sys
import time
from collections import deque
from dataclasses import dataclass
from .protocol import (
    VID, APP_PID, BOOT_PID, APP_BASE, APP_MAX, MAX_LINE, OtaDecoder,
    encode_command, decode_text, encode_ota, validate_image, binascii,
)


class LinkError(RuntimeError):
    pass


class Rejected(LinkError):
    pass


class Interrupted(LinkError):
    """Caller must send a fresh ESTOP or close the port; never replay motion."""


@dataclass(frozen=True)
class Device:
    port: str
    serial: str
    pid: int


def discover(pid=APP_PID, serial_number=None, port=None):
    from serial.tools import list_ports
    matches = [Device(p.device, p.serial_number or "", p.pid)
               for p in list_ports.comports()
               if p.vid == VID and p.pid == pid
               and (not serial_number or p.serial_number == serial_number)
               and (not port or p.device == port)]
    if len(matches) > 1:
        raise LinkError("检测到多台设备，请通过 --serial-number 指定设备")
    if not matches:
        raise FileNotFoundError("等待 STM32 USB 设备")
    return matches[0]


def open_device(device):
    import serial
    # 500 ms 写入超时：给高密度 256 级光栅分包突发留足 Linux cdc_acm 调度余量（仍远低于 STM32 1000 ms 心跳）
    options = dict(baudrate=115200, timeout=0.015, write_timeout=0.50)
    if sys.platform.startswith("linux"):
        options["exclusive"] = True
    connection = serial.Serial(device.port, **options)
    connection.dtr = True
    return connection


def fields(items):
    return dict(item.split("=", 1) for item in items if "=" in item)


class UsbLink:
    def __init__(self, port, on_frame=lambda frame: None, clock=time.monotonic):
        self.port, self.on_frame, self.clock = port, on_frame, clock
        self.seq = 0
        self.rx = bytearray()
        self.discard = False
        self.last_byte = clock()
        self.failed = False
        self.bad_frames = 0
        self.retries = 0
        self.replies = deque()

    def poll(self):
        now = self.clock()
        if self.rx and now - self.last_byte >= 0.25:
            self.rx.clear()
            self.discard = True
        data = self.port.read(max(1, min(self.port.in_waiting, 1024)))
        if data:
            self.last_byte = self.clock()
        for byte in data:
            if byte == 10:
                if self.rx and not self.discard:
                    try:
                        frame = decode_text(bytes(self.rx) + b"\n")
                    except (ValueError, UnicodeError):
                        self.bad_frames += 1
                    else:
                        if frame and frame[0] in ("ACK", "NAK"):
                            # Bound stale/unexpected replies independently of telemetry.
                            if len(self.replies) >= 16:
                                self.replies.popleft()
                            self.replies.append(frame)
                        self.on_frame(frame)
                self.rx.clear()
                self.discard = False
            elif not self.discard:
                self.rx.append(byte)
                if len(self.rx) >= MAX_LINE:
                    self.rx.clear()
                    self.discard = True

    @staticmethod
    def _is_write_timeout(exc):
        if type(exc).__name__ == "SerialTimeoutException":
            return True
        return "write timeout" in str(exc).lower()

    def _wait_reply(self, expected, cancel, deadline):
        while self.clock() < deadline:
            if cancel():
                raise Interrupted("操作已撤销")
            self.poll()
            while self.replies:
                reply = self.replies.popleft()
                if len(reply) < 3 or reply[1] != str(self.seq):
                    continue
                if reply[0] == "NAK":
                    raise Rejected(",".join(reply))
                if reply[2] == expected:
                    return reply
        return None

    def request(self, command, cancel=lambda: False, timeout=0.25, retries=3):
        emergency = command == "ESTOP"
        if self.failed and not emergency:
            raise LinkError("上一条指令结果不明，需要重新连接并查询设备")
        self.seq += 1
        wire = encode_command(self.seq, command)
        expected = {"BOOT": "OTA_ENTER", "GOTO_STOP": "STOP"}.get(
            command.split("=", 1)[0], command.split("=", 1)[0])
        self.replies.clear()
        need_line_flush = False
        try:
            for attempt in range(retries + 1):
                if cancel():
                    raise Interrupted("操作已撤销")
                self.retries += bool(attempt)
                payload = (b"\n" + wire) if need_line_flush else wire
                need_line_flush = False
                try:
                    written = self.port.write(payload)
                except Exception as exc:
                    if not self._is_write_timeout(exc):
                        raise
                    # Linux pyserial 可能在数据已入内核缓冲后因 select() 抖动抛出 Write timeout：
                    # 先短等本序号 ACK；若未收到则补换行清残帧并以同序号幂等重发，避免误发急停中断长图打印
                    reply = self._wait_reply(expected, cancel, self.clock() + min(timeout, 0.12))
                    if reply is not None:
                        return reply
                    need_line_flush = True
                    if attempt < retries:
                        continue
                    raise LinkError("USB 写入超时，执行结果未知；未重放运动") from exc
                if written != len(payload):
                    reply = self._wait_reply(expected, cancel, self.clock() + min(timeout, 0.08))
                    if reply is not None:
                        return reply
                    need_line_flush = True
                    if attempt < retries:
                        continue
                    raise LinkError("USB 发送不完整，执行结果未知")
                reply = self._wait_reply(expected, cancel, self.clock() + timeout)
                if reply is not None:
                    return reply
            raise LinkError("USB 应答超时，执行结果未知；未重放运动")
        except Rejected:
            raise
        except Exception:
            self.failed = True
            raise

    def handshake(self, cancel=lambda: False):
        hello = fields(self.request("HELLO", cancel)[3:])
        if hello.get("PROTO") != "3" or hello.get("WINDOW") != "1":
            raise LinkError("STM32 协议不兼容，需要 USB v3 固件")
        info = fields(self.request("INFO", cancel)[3:])
        if info.get("HW") != "STM32F407VE" or info.get("USB") != "1":
            raise LinkError("设备型号或 USB 能力不匹配")
        self.request("TEL=ON", cancel)
        self.request("TEL=NOW", cancel)
        return info

    def close(self):
        # 设备切入 Bootloader 或热拔插时 DTR 写回/关闭串口可能抛出 OSError(EIO)，须静默兜底
        try:
            self.port.dtr = False
        except Exception:
            pass
        try:
            self.port.close()
        except Exception:
            pass


class BootLink:
    def __init__(self, port, cancel=lambda: False, clock=time.monotonic):
        self.port, self.cancel, self.clock = port, cancel, clock
        self.seq = 0
        self.decoder = OtaDecoder()

    def request(self, cmd, payload=b"", timeout=0.8, retries=2):
        self.seq += 1
        wire = encode_ota(cmd, self.seq, payload)
        for _ in range(retries + 1):
            if self.cancel():
                raise Interrupted("升级已中止，设备保留在 Bootloader，可重新完整升级")
            if self.port.write(wire) != len(wire):
                raise LinkError("升级数据发送不完整")
            deadline = self.clock() + timeout
            while self.clock() < deadline:
                if self.cancel():
                    raise Interrupted("升级已中止")
                data = self.port.read(max(1, min(self.port.in_waiting, 1024)))
                for kind, seq, body in self.decoder.feed(data):
                    if seq != self.seq or len(body) < 2 or body[0] != cmd:
                        continue
                    if kind == 0x82:
                        raise Rejected(f"Bootloader 拒绝命令 {cmd}: {body.hex()}")
                    if kind == 0x81 and body[1] == 0:
                        return body[2:]
        raise LinkError(f"升级命令 {cmd} 应答超时；请重新完整升级")

    def hello(self, timeout=0.8, retries=1):
        """查询 Bootloader 能力信息并校验长度，确认 CDC 引导通道已就绪。"""
        info = self.request(1, timeout=timeout, retries=retries)
        if len(info) != 24:
            raise LinkError("Bootloader 能力应答长度异常")
        return info

    def flash(self, image, progress=lambda percent, message: None, info=None):
        validate_image(image)
        if info is None:
            info = self.hello(timeout=0.8, retries=2)
        _, base, maximum, _, chunk, _, _, _ = struct.unpack("<IIIIHBBI", info)
        if base != APP_BASE or len(image) > min(APP_MAX, maximum) or chunk < 16:
            raise LinkError("固件超出设备分区或分片能力不匹配")
        chunk = min(chunk, 512) & ~3
        checksum = binascii.crc32(image) & 0xFFFFFFFF
        progress(0, "正在擦除 App 分区")
        # Version 0 explicitly means image version unknown; never invent a version.
        ack = self.request(2, struct.pack("<IIIHH", len(image), checksum, 0, chunk, 0), timeout=15)
        if len(ack) != 8 or struct.unpack_from("<H", ack, 4)[0] != chunk:
            raise LinkError("升级分片协商失败")
        for offset in range(0, len(image), chunk):
            block = image[offset:offset + chunk]
            ack = self.request(3, struct.pack("<I", offset) + block)
            if ack != struct.pack("<I", offset + len(block)):
                raise LinkError("升级写入偏移不一致")
            progress(int(90 * (offset + len(block)) / len(image)), "正在写入固件")
        progress(92, "校验整镜像 CRC32")
        if self.request(4, timeout=3) != struct.pack("<II", checksum, len(image)):
            raise LinkError("固件 CRC32 或长度校验失败")
        progress(96, "等待设备重新启动")
        self.request(5)
