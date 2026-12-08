"""MT-Laser-printer RDK X5 BLE 上位机全链路自动化测试（含全真 ESP32 NimBLE 网关模拟器）。"""

from __future__ import annotations

import asyncio
import base64
import gzip
import io
import json
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Callable, List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from mt_laser_ble.ble_link import BleDeviceInfo, BleStm32Link
from mt_laser_ble.config import (
    AppConfig,
    BLE_UUID_NUS_RX_CHR,
    BLE_UUID_OTA_CTRL_CHR,
    BLE_UUID_OTA_DATA_CHR,
    DEFAULT_BLE_DEVICE_NAME,
)
from mt_laser_ble.ota_proto import (
    OTA_APP_MAX_SIZE,
    ota_crc32,
    parse_ota_ctrl_notify,
    validate_stm32_image_header,
)
from mt_laser_ble.text_proto import (
    AckMessage,
    EventMessage,
    NakErrCode,
    NakMessage,
    TelemetryMessage,
    build_hold_dir_op,
    build_hold_vec_op,
    build_set_zero_op,
    build_z_hold_op,
    calc_xor,
    pack_cmd_frame,
    pack_text_frame,
    parse_text_line,
)
from mt_laser_ble.web_server import MTLaserBleWebServer


def make_fake_stm32_app_bin(size: int = 9216, msp: int = 0x20020000, rst: int = 0x08010251) -> bytes:
    body = bytearray(size)
    struct.pack_into("<II", body, 0, msp, rst)
    for i in range(8, size):
        body[i] = (i * 41 + 7) & 0xFF
    return bytes(body)


class MockEsp32BleGateway:
    """精确复现 ESP32 NimBLE 网关（ble_bridge.c + stm32_ota.c + STM32 v2.1.0）的异步内存模拟器。"""

    def __init__(
        self,
        mtu_size: int = 512,
        drop_ota_offset_once: Optional[int] = None,
        corrupt_staged_byte: bool = False,
        start_in_rescue: bool = False,
    ) -> None:
        self._mtu = mtu_size
        self._connected = False
        self._peer_name = DEFAULT_BLE_DEVICE_NAME
        self._peer_addr = "AA:BB:CC:DD:EE:01"

        self._on_nus_tx: Optional[Callable[[bytes], None]] = None
        self._on_ota_ctrl: Optional[Callable[[bytes], None]] = None
        self._on_disconnected: Optional[Callable[[], None]] = None

        self.drop_ota_offset_once = drop_ota_offset_once
        self._dropped_once = False
        self.corrupt_staged_byte = corrupt_staged_byte
        self.rescue_mode = start_in_rescue

        self.received_text_cmds: List[str] = []
        self.rx_response_flags: List[bool] = []
        self.staged_firmware = b""
        self.flashed_firmware = b""
        self.uart_baud_requested = 0

        self._rx_line_buf = bytearray()
        self._ota_total = 0
        self._ota_exp_crc = 0
        self._ota_buf = bytearray()
        self._ota_rx_off = 0
        self._ota_window_base = 0
        self._ota_window_size = 4096

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def mtu_size(self) -> int:
        return self._mtu

    @property
    def peer_name(self) -> str:
        return self._peer_name

    @property
    def peer_address(self) -> str:
        return self._peer_addr

    async def scan(self, timeout_s: float = 4.0) -> List[BleDeviceInfo]:
        await asyncio.sleep(0.01)
        return [
            BleDeviceInfo(name=DEFAULT_BLE_DEVICE_NAME, address=self._peer_addr, rssi=-48, has_nus=True),
            BleDeviceInfo(name="Other-BLE", address="11:22:33:44:55:66", rssi=-82, has_nus=False),
        ]

    async def connect(
        self,
        target_name: str,
        target_address: str,
        on_nus_tx: Callable[[bytes], None],
        on_ota_ctrl: Callable[[bytes], None],
        on_disconnected: Callable[[], None],
    ) -> None:
        self._peer_name = target_name or DEFAULT_BLE_DEVICE_NAME
        if target_address:
            self._peer_addr = target_address
        self._on_nus_tx = on_nus_tx
        self._on_ota_ctrl = on_ota_ctrl
        self._on_disconnected = on_disconnected
        self._rx_line_buf.clear()
        self._connected = True

        # 模拟订阅 OTA_CTRL 后若 STM32 在救砖态立即推送 EVT,BL_READY
        if self.rescue_mode:
            self._emit_ota_ctrl("EVT,BL_READY,RESCUE=1,BL_VER=0x00010000,REASON=APP_INVALID,APP_VALID=0,BAUD=115200")

    async def disconnect(self) -> None:
        self._connected = False

    def simulate_radio_drop(self) -> None:
        if self._connected:
            self._connected = False
            if self._on_disconnected:
                self._on_disconnected()

    def _emit_nus_tx(self, frame: bytes) -> None:
        if not self._connected or not self._on_nus_tx:
            return
        # 严格按照当前协商 MTU 进行分包，验证 MTU=23 退化时的跨包重组能力
        step = max(20, self._mtu - 3)
        for i in range(0, len(frame), step):
            self._on_nus_tx(frame[i : i + step])

    def _emit_ota_ctrl(self, text: str) -> None:
        if self._connected and self._on_ota_ctrl:
            self._on_ota_ctrl(text.encode("utf-8"))

    async def write_gatt(self, char_uuid: str, data: bytes, response: bool) -> None:
        if not self._connected:
            raise ConnectionError("BLE 未连接")
        u = char_uuid.lower()
        if u == BLE_UUID_NUS_RX_CHR:
            self.rx_response_flags.append(response)
            self._handle_nus_rx(data)
        elif u == BLE_UUID_OTA_CTRL_CHR:
            self._handle_ota_ctrl(data.decode("utf-8", errors="ignore").strip())
        elif u == BLE_UUID_OTA_DATA_CHR:
            self._handle_ota_data(data)

    def _handle_nus_rx(self, data: bytes) -> None:
        for b in data:
            if b in (ord("\r"), ord("\n")):
                if self._rx_line_buf:
                    line = self._rx_line_buf.decode("ascii", errors="ignore")
                    self._rx_line_buf.clear()
                    self._process_stm32_line(line)
            else:
                self._rx_line_buf.append(b)

    def _process_stm32_line(self, line: str) -> None:
        s = line.strip()
        if not s.startswith("$") or "*" not in s:
            self._emit_nus_tx(pack_text_frame("NAK,0,FRAME,1,BAD_CS"))
            return
        body, cs_hex = s[1:].rsplit("*", 1)
        if calc_xor(body) != int(cs_hex, 16):
            self._emit_nus_tx(pack_text_frame("NAK,0,FRAME,1,BAD_CS"))
            return
        parts = body.split(",", 2)
        seq = int(parts[1]) if len(parts) >= 3 and parts[0] == "CMD" else 0
        op = parts[2] if len(parts) >= 3 and parts[0] == "CMD" else body
        self.received_text_cmds.append(op)

        if op == "PING":
            self._emit_nus_tx(pack_text_frame(f"ACK,{seq},PING,UPTIME=12345"))
        elif op == "VER":
            self._emit_nus_tx(pack_text_frame(f"ACK,{seq},VER,FW=2.1.0,PROTO=2"))
        elif op == "INFO":
            self._emit_nus_tx(
                pack_text_frame(
                    f"ACK,{seq},INFO,HW=STM32F407VG,FW=2.1.0,PROTO=2,BL=1,LIM=0,MAX_X=280.0,MAX_Y=180.0,APP_ADDR=0x08010000"
                )
            )
        elif op == "TEL=NOW":
            self._emit_nus_tx(pack_text_frame(f"ACK,{seq},TEL"))
            self._emit_nus_tx(
                pack_text_frame(
                    "TEL,X=140.0,Y=90.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=1,YH=1,STATE=IDLE,SHAPE=0,ZT=0.0,ZS=IDLE"
                )
            )
        elif op == "XY_ZERO":
            self._emit_nus_tx(pack_text_frame(f"ACK,{seq},XY_ZERO"))
            self._emit_nus_tx(pack_text_frame("EVT,ORIGIN_SET,XY"))
        elif op.startswith("SET_ZERO="):
            mode = op.split("=", 1)[1]
            self._emit_nus_tx(pack_text_frame(f"ACK,{seq},SET_ZERO,MODE={mode}"))
            if mode == "CLEAR":
                self._emit_nus_tx(pack_text_frame("EVT,ORIGIN_CLEARED,XY"))
            else:
                self._emit_nus_tx(pack_text_frame(f"EVT,ORIGIN_SET,{mode}"))
        elif op == "ESTOP":
            self._emit_nus_tx(pack_text_frame(f"ACK,{seq},ESTOP"))
            self._emit_nus_tx(pack_text_frame("EVT,ESTOP,REMOTE"))
        elif op.startswith("HOLD=") or op.startswith("Z_HOLD="):
            if seq != 0:
                self._emit_nus_tx(pack_text_frame(f"ACK,{seq},{op.split('=')[0]}"))
        else:
            self._emit_nus_tx(pack_text_frame(f"ACK,{seq},{op.split('=', 1)[0]}"))

    def _handle_ota_ctrl(self, cmd: str) -> None:
        if cmd == "QUERY":
            st = "BOOTLOADER" if self.rescue_mode else "APP"
            self._emit_ota_ctrl(f"STATUS,IDLE,RX=0/0,STM32={st},RESCUE={1 if self.rescue_mode else 0},MTU={self._mtu}")
            return
        if cmd == "ABORT":
            self._ota_rx_off = 0
            self._emit_ota_ctrl("OK,ABORT")
            return
        if cmd.startswith("RESCUE"):
            self.rescue_mode = True
            self._emit_ota_ctrl("PROG,RESCUE,0,0/0,Sending HELLO every 30ms")
            self._emit_ota_ctrl("EVT,RESCUE_OK,BL_VER=0x00010000,APP_VALID=0,MAX_CHUNK=512")
            return
        if cmd.startswith("START,"):
            parts = cmd.split(",")
            self._ota_total = int(parts[1], 10)
            self._ota_exp_crc = int(parts[2], 16)
            self.uart_baud_requested = int(parts[4], 10) if len(parts) >= 5 else 460800
            self._ota_buf = bytearray(self._ota_total)
            self._ota_rx_off = 0
            self._ota_window_base = 0
            max_chunk = min(480, max(16, (self._mtu - 7) & ~3))
            self._emit_ota_ctrl(f"OK,START,MAX_CHUNK={max_chunk},WINDOW={self._ota_window_size}")
            return
        if cmd == "COMMIT":
            if self._ota_rx_off != self._ota_total:
                self._emit_ota_ctrl(f"ERR,COMMIT,INCOMPLETE,RX={self._ota_rx_off}/{self._ota_total}")
                return
            if self.corrupt_staged_byte and len(self._ota_buf) > 16:
                self._ota_buf[16] ^= 0xFF
            ok, msp, rst, err = validate_stm32_image_header(bytes(self._ota_buf[:8]), self._ota_total)
            if not ok:
                self._emit_ota_ctrl(f"ERR,VERIFY,BAD_VECTOR,{err}")
                return
            calc = ota_crc32(bytes(self._ota_buf))
            if calc != self._ota_exp_crc:
                self._emit_ota_ctrl(f"ERR,VERIFY,CRC_MISMATCH,CALC=0x{calc:08X} EXP=0x{self._ota_exp_crc:08X}")
                return
            self.staged_firmware = bytes(self._ota_buf)
            self._emit_ota_ctrl(f"OK,STAGED,CRC=0x{calc:08X},MSP=0x{msp:08X},RST=0x{rst:08X}")
            self._emit_ota_ctrl(f"PROG,ENTER,0,0/{self._ota_total},Entering Bootloader")
            self._emit_ota_ctrl(f"PROG,HANDSHAKE,0,0/{self._ota_total},HELLO OK")
            self._emit_ota_ctrl(f"PROG,BAUD,0,0/{self._ota_total},Switched to {self.uart_baud_requested}")
            self._emit_ota_ctrl(f"PROG,ERASE,0,0/{self._ota_total},Flash erased")
            half = self._ota_total // 2
            self._emit_ota_ctrl(f"PROG,DATA,50,{half}/{self._ota_total},Flashing")
            self._emit_ota_ctrl(f"PROG,DATA,100,{self._ota_total}/{self._ota_total},Flashing")
            self._emit_ota_ctrl(f"PROG,VERIFY,100,{self._ota_total}/{self._ota_total},Verified")
            self._emit_ota_ctrl(f"PROG,REBOOT,100,{self._ota_total}/{self._ota_total},Rebooting")
            self.flashed_firmware = self.staged_firmware
            self.rescue_mode = False
            self._emit_ota_ctrl(f"DONE,CRC=0x{calc:08X},BOOT=APP_READY,VER=2.1.0")
            self._emit_nus_tx(pack_text_frame("EVT,BOOT,APP_READY,VER=2.1.0"))

    def _handle_ota_data(self, data: bytes) -> None:
        if len(data) <= 4:
            return
        (off,) = struct.unpack_from("<I", data, 0)
        chunk = data[4:]
        # 模拟一次无线 BLE WRITE_NO_RSP 丢包
        if (
            self.drop_ota_offset_once is not None
            and not self._dropped_once
            and off <= self.drop_ota_offset_once < off + len(chunk)
        ):
            self._dropped_once = True
            return

        if off < self._ota_rx_off:
            return
        if off > self._ota_rx_off:
            self._emit_ota_ctrl(f"RX_NACK,{self._ota_rx_off}")
            return
        self._ota_buf[off : off + len(chunk)] = chunk
        self._ota_rx_off += len(chunk)
        if (self._ota_rx_off - self._ota_window_base) >= self._ota_window_size or self._ota_rx_off == self._ota_total:
            self._ota_window_base = self._ota_rx_off
            self._emit_ota_ctrl(f"RX_ACK,{self._ota_rx_off},{self._ota_total}")


class TestBleProtocolVectors(unittest.TestCase):
    """验证全部第 6 节标准测试向量、v2.1.0 遥测/事件解析与镜像头防呆。"""

    def test_text_vectors_and_axis_mapping(self) -> None:
        self.assertEqual(pack_cmd_frame(1, "PING"), b"$CMD,1,PING*6B\r\n")
        self.assertEqual(pack_cmd_frame(2, "VER"), b"$CMD,2,VER*39\r\n")
        self.assertEqual(pack_cmd_frame(3, "INFO"), b"$CMD,3,INFO*77\r\n")
        self.assertEqual(pack_cmd_frame(4, "XY_ZERO"), b"$CMD,4,XY_ZERO*22\r\n")
        self.assertEqual(pack_cmd_frame(0, "HOLD=R,80"), b"$CMD,0,HOLD=R,80*3E\r\n")
        self.assertEqual(pack_cmd_frame(0, "HOLD=STOP"), b"$CMD,0,HOLD=STOP*50\r\n")
        self.assertEqual(pack_cmd_frame(0, "Z_HOLD=STOP"), b"$CMD,0,Z_HOLD=STOP*55\r\n")
        self.assertEqual(pack_cmd_frame(7, "ESTOP"), b"$CMD,7,ESTOP*20\r\n")
        self.assertEqual(pack_cmd_frame(9, "OTA_ENTER"), b"$CMD,9,OTA_ENTER*3E\r\n")

        self.assertEqual(build_hold_dir_op("L", 80), "HOLD=L,80")
        self.assertEqual(build_hold_dir_op("R", 80), "HOLD=R,80")
        self.assertEqual(build_hold_vec_op(-0.5, 0.5, 100), "HOLD=V,-0.500,0.500,100")
        self.assertEqual(build_z_hold_op("U", 120), "Z_HOLD=U,120")
        self.assertEqual(build_z_hold_op("D", 120), "Z_HOLD=D,120")
        self.assertEqual(build_set_zero_op("CLEAR"), "SET_ZERO=CLEAR")

        tel = parse_text_line(
            "$TEL,X=140.0,Y=90.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=1,YH=1,STATE=IDLE,SHAPE=0,ZT=0.0,ZS=IDLE*26\r\n"
        )
        self.assertIsInstance(tel, TelemetryMessage)
        assert isinstance(tel, TelemetryMessage)
        self.assertAlmostEqual(tel.x, 140.0)
        self.assertNotIn("lx", tel.to_ws_dict())

        info = parse_text_line(
            "$ACK,3,INFO,HW=STM32F407VG,FW=2.1.0,PROTO=2,BL=1,LIM=0,MAX_X=280.0,MAX_Y=180.0,APP_ADDR=0x08010000*0B\r\n"
        )
        self.assertIsInstance(info, AckMessage)
        assert isinstance(info, AckMessage)
        self.assertIn("LIM=0", info.extra)

        self.assertEqual(parse_text_line("$EVT,ORIGIN_SET,XY*4F\r\n"), EventMessage("ORIGIN_SET", "XY"))
        self.assertEqual(parse_text_line("$EVT,ORIGIN_CLEARED,XY*55\r\n"), EventMessage("ORIGIN_CLEARED", "XY"))
        self.assertIsNone(parse_text_line("$ACK,4,XY_ZERO*20\r\n"))

    def test_ota_crc32_and_validation(self) -> None:
        self.assertEqual(ota_crc32(b"123456789"), 0xCBF43926)
        ev = parse_ota_ctrl_notify("OK,START,MAX_CHUNK=480,WINDOW=4096")
        self.assertEqual(ev.kind, "OK")
        self.assertEqual(ev.kv["MAX_CHUNK"], "480")
        self.assertEqual(ev.kv["WINDOW"], "4096")

        valid_bin = make_fake_stm32_app_bin(4096)
        self.assertTrue(validate_stm32_image_header(valid_bin[:8], len(valid_bin))[0])
        self.assertFalse(validate_stm32_image_header(struct.pack("<II", 0x20020000, 0x08000189), 4096)[0])
        self.assertFalse(validate_stm32_image_header(b":020000040801F1", 4096)[0])
        self.assertFalse(validate_stm32_image_header(b"\x7fELF\x01\x01\x01\x00", 4096)[0])
        self.assertFalse(validate_stm32_image_header(struct.pack("<II", 0x20020000, 0x08010250), 4096)[0])
        self.assertFalse(validate_stm32_image_header(valid_bin[:8], OTA_APP_MAX_SIZE + 1)[0])


class TestBleLinkAndDualPhaseOta(unittest.IsolatedAsyncioTestCase):
    """验证 MTU=23 拆包重组、无线丢包 RX_NACK 重传双阶段 OTA、救砖与断连重连。"""

    async def test_mtu23_fragmented_commands_and_telemetry(self) -> None:
        gw = MockEsp32BleGateway(mtu_size=23)  # 强制退化到 20 B 载荷拆包
        got_tel: List[TelemetryMessage] = []
        link = BleStm32Link(transport=gw, on_telemetry=lambda t: got_tel.append(t))
        await link.start()
        try:
            for _ in range(30):
                if link.is_ble_connected:
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(link.is_ble_connected)
            self.assertEqual(link.ble_mtu, 23)

            rep = await link.cmd_info()
            self.assertTrue(rep.ok)
            self.assertIn("FW=2.1.0", rep.extra)

            rep_tel = await link.cmd_tel("NOW")
            self.assertTrue(rep_tel.ok)
            await asyncio.sleep(0.05)
            self.assertTrue(len(got_tel) >= 1)
            self.assertAlmostEqual(got_tel[-1].x, 140.0)

            # 验证 HOLD 使用 WRITE_NO_RSP (response=False)
            gw.rx_response_flags.clear()
            await link.cmd_hold_dir("R", 80)
            self.assertIn(False, gw.rx_response_flags)
            self.assertIn("HOLD=R,80", gw.received_text_cmds)
        finally:
            await link.stop()

    async def test_ble_ota_with_wireless_packet_drop_recovery(self) -> None:
        # 在第 2 个 4 KB 窗口内部注入一次无线丢包，验证 RX_NACK 回退重传并 100% 完整烧录
        gw = MockEsp32BleGateway(mtu_size=247, drop_ota_offset_once=4320)
        link = BleStm32Link(transport=gw)
        await link.start()
        try:
            for _ in range(30):
                if link.is_ble_connected:
                    break
                await asyncio.sleep(0.02)

            fw = make_fake_stm32_app_bin(9500)
            stages: List[str] = []
            res = await link.ota_upgrade(
                bin_data=fw,
                fw_version=0x00020100,
                uart_baud=460800,
                stage_cb=lambda st, _: stages.append(st),
            )
            self.assertTrue(res.ok, res.error)
            self.assertEqual(gw.staged_firmware, fw)
            self.assertEqual(gw.flashed_firmware, fw)
            self.assertEqual(gw.uart_baud_requested, 460800)
            self.assertEqual(res.verified_crc32, ota_crc32(fw))
            self.assertIn("STAGED", stages)
            self.assertIn("DONE", stages)
        finally:
            await link.stop()

    async def test_esp32_local_crc_mismatch_protects_stm32(self) -> None:
        gw = MockEsp32BleGateway(mtu_size=512, corrupt_staged_byte=True)
        link = BleStm32Link(transport=gw)
        await link.start()
        try:
            for _ in range(30):
                if link.is_ble_connected:
                    break
                await asyncio.sleep(0.02)

            fw = make_fake_stm32_app_bin(4096)
            res = await link.ota_upgrade(bin_data=fw)
            self.assertFalse(res.ok)
            self.assertIn("CRC_MISMATCH", res.error)
            self.assertEqual(gw.flashed_firmware, b"", "本地校验失败绝不可刷写 STM32!")
        finally:
            await link.stop()

    async def test_passive_bl_ready_active_rescue_and_reconnect(self) -> None:
        gw = MockEsp32BleGateway(mtu_size=512, start_in_rescue=True)
        bl_seen = asyncio.Event()
        disc_seen = asyncio.Event()
        link = BleStm32Link(
            transport=gw,
            on_bl_ready=lambda ev: bl_seen.set(),
            on_conn_change=lambda c, _: disc_seen.set() if not c else None,
        )
        await link.start()
        try:
            await asyncio.wait_for(bl_seen.wait(), timeout=2.0)
            self.assertTrue(link.is_rescue_mode())
            self.assertEqual(link.get_stm32_status_str(), "BOOTLOADER")

            rok, rmsg, info = await link.rescue_sync(duration_ms=2000)
            self.assertTrue(rok, rmsg)
            self.assertEqual(info.get("MAX_CHUNK"), "512")

            # 模拟无线断连并自动重连
            gw.simulate_radio_drop()
            await asyncio.wait_for(disc_seen.wait(), timeout=1.0)
            self.assertFalse(link.is_ble_connected)
            for _ in range(30):
                if link.is_ble_connected:
                    break
                await asyncio.sleep(0.1)
            self.assertTrue(link.is_ble_connected, "BLE 断开后应自动重连")
        finally:
            await link.stop()


class TestBleWebServerWatchdogAndCli(unittest.IsolatedAsyncioTestCase):
    """验证 HTTP/gzip/BLE 扫描、WebSocket 300ms 看门狗与断连停机、Tkinter 与 flash_stm32_ble.py。"""

    async def asyncSetUp(self) -> None:
        self.gw = MockEsp32BleGateway(mtu_size=512)
        self.link = BleStm32Link(transport=self.gw)
        self.tmp_cfg = Path(tempfile.gettempdir()) / "test_rdkx5_ble_cfg.json"
        cfg = AppConfig(http_host="127.0.0.1", http_port=0, jog_watchdog_ms=200)
        self.srv = MTLaserBleWebServer(cfg, self.tmp_cfg, ROOT_DIR / "web" / "index.html", self.link)
        self.port = await self.srv.start()
        await self.link.start()
        for _ in range(30):
            if self.link.is_ble_connected:
                break
            await asyncio.sleep(0.02)

    async def asyncTearDown(self) -> None:
        await self.srv.stop()
        await self.link.stop()
        if self.tmp_cfg.exists():
            self.tmp_cfg.unlink()
        presets_file = self.tmp_cfg.parent / "presets.json"
        if presets_file.exists():
            presets_file.unlink()

    async def _http_req(self, method: str, path: str, body: bytes = b"", headers: Optional[dict] = None):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        hdrs = {"Host": "127.0.0.1", "Content-Length": str(len(body))}
        if headers:
            hdrs.update(headers)
        req = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
        writer.write(req.encode("ascii") + body)
        await writer.drain()
        raw = await reader.read()
        writer.close()
        await writer.wait_closed()
        head, resp_body = raw.split(b"\r\n\r\n", 1)
        return int(head.split(b" ", 2)[1]), head.decode("latin-1"), resp_body

    async def _ws_connect(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            "GET /ws HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        writer.write(req)
        await writer.drain()
        hdr = await reader.readuntil(b"\r\n\r\n")
        self.assertIn(b"101 Switching Protocols", hdr)
        return reader, writer

    async def _ws_send(self, writer: asyncio.StreamWriter, obj: dict) -> None:
        payload = json.dumps(obj).encode("utf-8")
        mask = b"\x11\x22\x33\x44"
        masked = bytes(payload[i] ^ mask[i & 3] for i in range(len(payload)))
        hdr = bytearray([0x81])
        n = len(payload)
        if n < 126:
            hdr.append(0x80 | n)
        else:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        writer.write(bytes(hdr) + mask + masked)
        await writer.drain()

    async def test_http_ble_scan_config_and_ota(self) -> None:
        st, hdr, body = await self._http_req("GET", "/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(st, 200)
        self.assertIn("Content-Encoding: gzip", hdr)
        html = gzip.decompress(body).decode("utf-8")
        self.assertIn("RDK X5 · BLE", html)
        self.assertIn("CoreXY_ESP32_B", html)

        st, _, body = await self._http_req("GET", "/api/ble/scan?timeout=1.0")
        self.assertEqual(st, 200)
        scan = json.loads(body)
        self.assertTrue(scan["ok"])
        self.assertEqual(scan["devices"][0]["name"], DEFAULT_BLE_DEVICE_NAME)

        # 保存 RDK 蓝牙名称与目标设备
        st, _, body = await self._http_req(
            "POST",
            "/api/ble",
            body=json.dumps({"device_name": "CoreXY_ESP32_B", "address": "", "rdk_bt_name": "RDK-X5-Host"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertEqual(self.srv.config.rdk_bt_name, "RDK-X5-Host")
        for _ in range(30):
            if self.link.is_ble_connected:
                break
            await asyncio.sleep(0.05)

        # HTTP OTA 拦截 *_boot.bin，接收合法镜像异步烧录
        st, _, _ = await self._http_req("POST", "/api/ota/stm32", body=make_fake_stm32_app_bin(1024, rst=0x08000189))
        self.assertEqual(st, 400)

        fw = make_fake_stm32_app_bin(5120)
        st, _, body = await self._http_req("POST", "/api/ota/stm32?baud=460800", body=fw)
        self.assertEqual(st, 202)
        self.assertTrue(json.loads(body)["ok"])
        for _ in range(60):
            if not self.link.is_ota_busy():
                break
            await asyncio.sleep(0.05)
        self.assertEqual(self.gw.flashed_firmware, fw)

    async def test_ws_watchdog_disconnect_stop_and_tk_client(self) -> None:
        from mt_laser_ble.tk_console import LocalWsClient

        _, writer = await self._ws_connect()
        self.gw.received_text_cmds.clear()

        # 1. 200ms 看门狗自动停 XY
        await self._ws_send(writer, {"op": "HOLD", "dir": "R", "rpm": 100})
        await asyncio.sleep(0.32)
        self.assertIn("HOLD=R,100", self.gw.received_text_cmds)
        self.assertIn("HOLD=STOP", self.gw.received_text_cmds)

        # 2. WS 断连自动停 Z
        self.gw.received_text_cmds.clear()
        await self._ws_send(writer, {"op": "Z_HOLD", "dir": "U", "rpm": 120})
        await asyncio.sleep(0.05)
        writer.close()
        await writer.wait_closed()
        await asyncio.sleep(0.08)
        self.assertIn("Z_HOLD=U,120", self.gw.received_text_cmds)
        self.assertIn("Z_HOLD=STOP", self.gw.received_text_cmds)

        # 3. Tkinter LocalWsClient 端到端收发
        got_msgs: List[dict] = []
        connected_evt = threading.Event()
        cli = LocalWsClient(
            f"http://127.0.0.1:{self.port}",
            on_message=lambda m: got_msgs.append(m),
            on_conn_change=lambda c: connected_evt.set() if c else None,
        )
        cli.start()
        try:
            self.assertTrue(await asyncio.to_thread(connected_evt.wait, 2.0))
            self.assertTrue(cli.send_op({"op": "XY_ZERO"}))
            await asyncio.sleep(0.15)
            self.assertIn("XY_ZERO", self.gw.received_text_cmds)
            self.assertIn("ack", {m.get("type") for m in got_msgs})
        finally:
            cli.stop()

    async def test_cli_flash_stm32_ble(self) -> None:
        from flash_stm32_ble import flash_firmware_ble_async, parse_fw_version

        self.assertEqual(parse_fw_version("2.1.0"), 0x00020100)
        self.assertEqual(parse_fw_version("0x00020100"), 0x00020100)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bad_boot = tmp / "MT-Laser-printer_boot.bin"
            bad_boot.write_bytes(make_fake_stm32_app_bin(1024, rst=0x08000189))
            rc_bad = await flash_firmware_ble_async(bad_boot, stream=io.StringIO())
            self.assertEqual(rc_bad, 2)

            fw = make_fake_stm32_app_bin(8704)
            app_bin = tmp / "MT-Laser-printer.bin"
            app_bin.write_bytes(fw)

            gw_cli = MockEsp32BleGateway(mtu_size=247, drop_ota_offset_once=4200)
            out_buf = io.StringIO()
            rc_ok = await flash_firmware_ble_async(
                app_bin,
                device_name="CoreXY_ESP32_B",
                uart_baud=460800,
                transport=gw_cli,
                stream=out_buf,
            )
            self.assertEqual(rc_ok, 0, out_buf.getvalue())
            self.assertEqual(gw_cli.flashed_firmware, fw)
            self.assertIn("烧录成功", out_buf.getvalue())
            self.assertIn("FW=2.1.0", out_buf.getvalue())


class TestPresetsQrAndJobParser(unittest.TestCase):
    def test_preset_store_crud_and_bounds(self) -> None:
        from mt_laser_ble.presets import PresetStore

        with tempfile.TemporaryDirectory() as td:
            store = PresetStore(Path(td) / "presets.json")
            self.assertGreaterEqual(len(store.list_all()), 3)

            saved = store.upsert({"name": "夹具A", "x": 45.5, "y": 60.0, "rpm": 95, "note": "首件测试"})
            self.assertEqual(saved.name, "夹具A")
            self.assertTrue((Path(td) / "presets.json").is_file())

            # 重新加载应保持持久化数据
            reloaded = PresetStore(Path(td) / "presets.json")
            self.assertIsNotNone(reloaded.get(saved.id))

            # 越界坐标必须被拒绝
            with self.assertRaises(ValueError):
                store.upsert({"name": "超限X", "x": 281.0, "y": 50.0, "rpm": 80})
            with self.assertRaises(ValueError):
                store.upsert({"name": "超限Y", "x": 50.0, "y": -1.0, "rpm": 80})
            with self.assertRaises(ValueError):
                store.upsert({"name": "超限RPM", "x": 50.0, "y": 50.0, "rpm": 250})

            self.assertTrue(store.delete(saved.id))
            self.assertFalse(store.delete("not-exists"))

            imported = store.import_items([{"id": "p1", "name": "导入点1", "x": 10, "y": 20, "rpm": 60}], replace=True)
            self.assertEqual(len(imported), 1)
            self.assertEqual(imported[0]["name"], "导入点1")

    def test_qrcode_svg_matrix_and_render(self) -> None:
        from mt_laser_ble.qrcode_svg import encode_qr_matrix, render_qr_svg

        # 短文本 -> V1 (21x21)
        m1 = encode_qr_matrix("http://1.2.3.4")
        self.assertEqual(len(m1), 21)
        # 检查左上 7x7 Finder 外框与中心 3x3
        self.assertEqual(m1[0][:7], [1, 1, 1, 1, 1, 1, 1])
        self.assertEqual(m1[3][2:5], [1, 1, 1])

        # 局域网典型 URL -> V2 (25x25) 并正常输出 SVG
        url = "http://192.168.10.123:8080"
        m2 = encode_qr_matrix(url)
        self.assertEqual(len(m2), 25)
        svg = render_qr_svg(url)
        self.assertIn("<svg", svg)
        self.assertIn('viewBox="0 0 33 33"', svg)
        self.assertIn("<path d=", svg)

        with self.assertRaises(ValueError):
            encode_qr_matrix("http://" + "a" * 120)

    def test_gcode_waypoints_and_framing_parser(self) -> None:
        from mt_laser_ble.job_runner import build_framing_job, parse_gcode_or_script, parse_waypoints

        script = (
            "; 绝对与相对混合测试\n"
            "G90\n"
            "M17\n"
            "G0 X20 Y10 F3200\n"
            "G91\n"
            "G1 X30 Y40 F2000\n"
            "G4 P500\n"
            "G90\n"
            "G28\n"
            "M0\n"
        )
        parsed = parse_gcode_or_script(script, default_rpm=80)
        self.assertTrue(parsed.ok, parsed.errors)
        gotos = [s for s in parsed.steps if s.kind == "GOTO"]
        self.assertEqual(len(gotos), 3)
        self.assertEqual((gotos[0].x, gotos[0].y, gotos[0].rpm), (20.0, 10.0, 80))
        self.assertEqual((gotos[1].x, gotos[1].y, gotos[1].rpm), (50.0, 50.0, 50))
        self.assertEqual((gotos[2].x, gotos[2].y), (0.0, 0.0))
        self.assertEqual(parsed.bbox, {"min_x": 0.0, "max_x": 50.0, "min_y": 0.0, "max_y": 50.0})

        # 软限位越界拦截
        bad = parse_gcode_or_script("G0 X290 Y10")
        self.assertFalse(bad.ok)
        self.assertTrue(any("超出工作台软限位" in e for e in bad.errors))

        # 外框巡边生成 5 点闭合矩形
        frame_job = build_framing_job({"min_x": 40, "max_x": 120, "min_y": 30, "max_y": 90}, rpm=60)
        self.assertTrue(frame_job.ok)
        f_gotos = [s for s in frame_job.steps if s.kind == "GOTO"]
        self.assertEqual(len(f_gotos), 5)
        self.assertEqual((f_gotos[0].x, f_gotos[0].y), (40.0, 30.0))
        self.assertEqual((f_gotos[-1].x, f_gotos[-1].y), (40.0, 30.0))

        # 航点解析
        wp_job = parse_waypoints([{"x": 10, "y": 20, "rpm": 70, "dwell_ms": 100}])
        self.assertTrue(wp_job.ok)
        self.assertEqual(len(wp_job.steps), 2)


class TestLanWebEnhancedFeatures(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from mt_laser_ble.ble_link import BleStm32Link
        from mt_laser_ble.config import AppConfig
        from mt_laser_ble.web_server import MTLaserBleWebServer

        self._td = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._td.name)
        self.gw = MockEsp32BleGateway(mtu_size=247)
        self.link = BleStm32Link(device_name=DEFAULT_BLE_DEVICE_NAME, transport=self.gw)
        await self.link.start()
        self.cfg = AppConfig(http_host="127.0.0.1", http_port=0, jog_watchdog_ms=200)
        self.srv = MTLaserBleWebServer(
            config=self.cfg,
            config_path=self.tmp_dir / "config.json",
            web_index_path=ROOT_DIR / "web" / "index.html",
            link=self.link,
        )
        # 加速单测轮询节奏
        self.srv.job_runner._poll_interval_s = 0.01
        self.srv.job_runner._min_settle_s = 0.02
        self.port = await self.srv.start()
        for _ in range(50):
            if self.link.is_ble_connected:
                break
            await asyncio.sleep(0.02)

    async def asyncTearDown(self) -> None:
        await self.srv.stop()
        await self.link.stop()
        self._td.cleanup()

    async def _http_req(self, method: str, path: str, body: bytes = b"", headers: Optional[dict] = None):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        hdrs = {"Host": "127.0.0.1", "Content-Length": str(len(body))}
        if headers:
            hdrs.update(headers)
        req = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
        writer.write(req.encode("ascii") + body)
        await writer.drain()
        raw = await reader.read()
        writer.close()
        await writer.wait_closed()
        head, resp_body = raw.split(b"\r\n\r\n", 1)
        return int(head.split(b" ", 2)[1]), head.decode("latin-1"), resp_body

    async def _ws_connect(self):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            "GET /ws HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        writer.write(req)
        await writer.drain()
        await reader.readuntil(b"\r\n\r\n")
        return reader, writer

    async def _ws_read_json(self, reader: asyncio.StreamReader, timeout: float = 1.5) -> dict:
        hdr2 = await asyncio.wait_for(reader.readexactly(2), timeout=timeout)
        plen = hdr2[1] & 0x7F
        if plen == 126:
            (plen,) = struct.unpack("!H", await reader.readexactly(2))
        elif plen == 127:
            (plen,) = struct.unpack("!Q", await reader.readexactly(8))
        payload = await reader.readexactly(plen)
        return json.loads(payload.decode("utf-8"))

    async def _ws_send(self, writer: asyncio.StreamWriter, obj: dict) -> None:
        payload = json.dumps(obj).encode("utf-8")
        mask = b"\x21\x32\x43\x54"
        masked = bytes(payload[i] ^ mask[i & 3] for i in range(len(payload)))
        hdr = bytearray([0x81])
        n = len(payload)
        if n < 126:
            hdr.append(0x80 | n)
        else:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        writer.write(bytes(hdr) + mask + masked)
        await writer.drain()

    async def test_lan_qr_presets_and_metrics_api(self) -> None:
        st, _, body = await self._http_req("GET", "/api/lan")
        self.assertEqual(st, 200)
        lan_res = json.loads(body)
        self.assertTrue(lan_res["ok"])
        self.assertTrue(lan_res["lan"]["urls"])
        self.assertIn("tx_frames", lan_res["metrics"])

        st, hdr, body = await self._http_req("GET", "/api/lan/qr.svg?url=http://192.168.1.50:8080")
        self.assertEqual(st, 200)
        self.assertIn("image/svg+xml", hdr)
        self.assertIn(b"<svg", body)

        # 书签增删查
        st, _, body = await self._http_req(
            "POST", "/api/presets", body=json.dumps({"name": "测试位", "x": 120, "y": 60, "rpm": 90}).encode("utf-8")
        )
        self.assertEqual(st, 200)
        saved_id = json.loads(body)["preset"]["id"]
        st, _, body = await self._http_req("DELETE", f"/api/presets?id={saved_id}")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(body)["ok"])

        # 验证 RTT 统计与 seq=0 系统级 NAK 立即终止等待（不空等 1.5s 超时）
        rep = await self.link.cmd_ping()
        self.assertTrue(rep.ok)
        self.assertIsNotNone(self.link.get_link_metrics()["last_rtt_ms"])

        # 通过覆盖 write_gatt 临时抑制自动 ACK，仅由模拟网关下发 seq=0 系统级 $NAK
        orig_write = self.gw.write_gatt

        async def write_return_seq0_nak(char_uuid: str, data: bytes, response: bool) -> None:
            if char_uuid == BLE_UUID_NUS_RX_CHR:
                self.gw._emit_nus_tx(pack_text_frame("NAK,0,OTA_BUSY,4,FLASHING"))
                return
            await orig_write(char_uuid, data, response)

        self.gw.write_gatt = write_return_seq0_nak  # type: ignore[assignment]
        try:
            t0 = time.monotonic()
            nak_rep = await self.link.send_cmd_sync("PING", timeout_s=1.5)
            elapsed = time.monotonic() - t0
            self.assertFalse(nak_rep.ok)
            self.assertEqual(nak_rep.err_code, 4)
            self.assertLess(elapsed, 0.5)
        finally:
            self.gw.write_gatt = orig_write  # type: ignore[assignment]

    async def test_job_runner_execution_and_control_lock_estop(self) -> None:
        # 1. 预览与执行简易 G-Code（模拟无遥测快速推进 / 有遥测到位）
        st, _, body = await self._http_req(
            "POST",
            "/api/job/preview",
            body=json.dumps({"gcode": "G90\nG0 X20 Y20 F4000\nG1 X40 Y20 F4000"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        pv = json.loads(body)
        self.assertTrue(pv["ok"])
        self.assertEqual(pv["step_count"], 2)

        # 启动前推送静态到达遥测，让执行器快速完成
        self.gw.received_text_cmds.clear()
        self.gw._emit_nus_tx(
            pack_text_frame(
                "TEL,X=20.0,Y=20.0,VX=0.0,VY=0.0,SPD=0.0,RPM=0,EN=1,ORG=1,XH=0,YH=0,STATE=IDLE,SHAPE=0,ZT=0.0,ZS=IDLE"
            )
        )
        st, _, body = await self._http_req(
            "POST",
            "/api/job/start",
            body=json.dumps({"name": "单测路径", "gcode": "G90\nG0 X20 Y20 F4000\nG4 P30"}).encode("utf-8"),
        )
        self.assertEqual(st, 202)
        for _ in range(80):
            if not self.srv.job_runner.is_running:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(self.srv.job_runner.snapshot()["state"], "DONE")
        self.assertIn("GOTO=20.0,20.0,100", self.gw.received_text_cmds)

        # 2. 多端控制锁：终端1锁控后，终端2普通指令被拒，但 ESTOP 永远放行且秒停任务
        r1, w1 = await self._ws_connect()
        r2, w2 = await self._ws_connect()
        try:
            # 读掉初始推送直到拿到各自 hello
            h1 = await self._ws_read_json(r1)
            h2 = await self._ws_read_json(r2)
            self.assertEqual(h1["type"], "hello")
            self.assertEqual(h2["type"], "hello")

            await self._ws_send(w1, {"op": "CLAIM_CONTROL"})
            await asyncio.sleep(0.05)

            # 终端2尝试 GOTO 应被拒绝并返回 CONTROL_LOCKED
            self.gw.received_text_cmds.clear()
            await self._ws_send(w2, {"op": "GOTO", "x": 100, "y": 50, "rpm": 80})
            got_locked = False
            for _ in range(15):
                try:
                    msg = await self._ws_read_json(r2, timeout=0.2)
                    if msg.get("type") == "error" and msg.get("code") == "CONTROL_LOCKED":
                        got_locked = True
                        break
                except asyncio.TimeoutError:
                    break
            self.assertTrue(got_locked)
            self.assertNotIn("GOTO=100.0,50.0,80", self.gw.received_text_cmds)

            # 启动一个长延时任务，终端2（非持控端）发 ESTOP 必须无条件放行并中止任务
            st, _, _ = await self._http_req(
                "POST",
                "/api/job/start",
                body=json.dumps({"name": "延时任务", "gcode": "G4 P5000", "client_id": h1["client_id"]}).encode("utf-8"),
            )
            self.assertEqual(st, 202)
            await asyncio.sleep(0.05)
            self.assertTrue(self.srv.job_runner.is_running)

            await self._ws_send(w2, {"op": "ESTOP"})
            await asyncio.sleep(0.1)
            self.assertIn("ESTOP", self.gw.received_text_cmds)
            self.assertEqual(self.srv.job_runner.snapshot()["state"], "ABORTED")
        finally:
            w1.close()
            w2.close()
            await w1.wait_closed()
            await w2.wait_closed()


if __name__ == "__main__":
    unittest.main()
