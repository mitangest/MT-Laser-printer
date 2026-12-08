"""RDK X5 异步 BLE Central 通信链路驱动（基于 bleak，严格对齐 ESP32 NimBLE 网关契约）。"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Protocol

from .config import (
    BLE_UUID_NUS_RX_CHR,
    BLE_UUID_NUS_SERVICE,
    BLE_UUID_NUS_TX_CHR,
    BLE_UUID_OTA_CTRL_CHR,
    BLE_UUID_OTA_DATA_CHR,
    DEFAULT_BLE_DEVICE_NAME,
    DEFAULT_OTA_UART_BAUD,
)
from .ota_proto import (
    OtaCtrlEvent,
    SUPPORTED_OTA_UART_BAUDRATES,
    format_ble_ota_start_cmd,
    ota_crc32,
    pack_ble_ota_data_chunk,
    parse_ota_ctrl_notify,
    validate_stm32_image_header,
)
from .text_proto import (
    AckMessage,
    EN_MODES,
    EventMessage,
    GOTO_PRESETS,
    NakMessage,
    STM32_FRAME_HOLD_STOP,
    STM32_FRAME_Z_HOLD_STOP,
    TEL_MODES,
    TelemetryMessage,
    build_goto_op,
    build_hold_dir_op,
    build_hold_vec_op,
    build_set_zero_op,
    build_step_op,
    build_z_hold_op,
    pack_cmd_frame,
    parse_text_line,
)

log = logging.getLogger("mt_laser_ble.link")

CMD_DEFAULT_TIMEOUT_S = 1.5
BLE_RECONNECT_INTERVAL_S = 2.0
OTA_START_TIMEOUT_S = 12.0
OTA_WINDOW_ACK_TIMEOUT_S = 5.0
OTA_WINDOW_MAX_RETRIES = 8
OTA_FLASH_EVENT_TIMEOUT_S = 25.0  # 覆盖 STM32F4 15 秒扇区擦除上限


def _now_ms() -> int:
    return int(time.monotonic() * 1000)


@dataclass(frozen=True)
class BleDeviceInfo:
    name: str
    address: str
    rssi: int = 0
    has_nus: bool = False

    def to_dict(self) -> dict:
        return {
            "name": self.name or "<未命名 BLE 设备>",
            "address": self.address,
            "rssi": self.rssi,
            "has_nus": self.has_nus,
        }


@dataclass
class CmdReply:
    ok: bool
    is_ack: bool
    seq: int = 0
    cmd: str = ""
    extra: str = ""
    err_code: int = 0
    reason: str = ""
    error: str = ""


@dataclass
class OtaResult:
    ok: bool
    error: str = ""
    verified_crc32: int = 0
    boot_detail: str = ""
    stage_failed: str = ""


class BleTransport(Protocol):
    """可替换 BLE Central 传输抽象（生产环境为 BleakTransport，单测可注入模拟网关）。"""

    @property
    def is_connected(self) -> bool: ...

    @property
    def mtu_size(self) -> int: ...

    @property
    def peer_name(self) -> str: ...

    @property
    def peer_address(self) -> str: ...

    async def scan(self, timeout_s: float = 4.0) -> List[BleDeviceInfo]: ...

    async def connect(
        self,
        target_name: str,
        target_address: str,
        on_nus_tx: Callable[[bytes], None],
        on_ota_ctrl: Callable[[bytes], None],
        on_disconnected: Callable[[], None],
    ) -> None: ...

    async def disconnect(self) -> None: ...

    async def write_gatt(self, char_uuid: str, data: bytes, response: bool) -> None: ...


class BleakTransport:
    """基于 bleak（Linux BlueZ D-Bus / Windows WinRT）的生产级 BLE Central 实现。"""

    def __init__(self) -> None:
        self._client = None
        self._peer_name = ""
        self._peer_address = ""
        self._mtu = 23

    @property
    def is_connected(self) -> bool:
        return self._client is not None and bool(self._client.is_connected)

    @property
    def mtu_size(self) -> int:
        if self._client is not None and self._client.is_connected:
            try:
                m = int(self._client.mtu_size)
                if m >= 23:
                    return m
            except Exception:
                pass
        return self._mtu

    @property
    def peer_name(self) -> str:
        return self._peer_name

    @property
    def peer_address(self) -> str:
        return self._peer_address

    async def scan(self, timeout_s: float = 4.0) -> List[BleDeviceInfo]:
        try:
            from bleak import BleakScanner
        except ImportError as exc:
            raise RuntimeError("未安装 bleak，请运行: pip install bleak") from exc

        found = await BleakScanner.discover(timeout=timeout_s, return_adv=True)
        items: List[BleDeviceInfo] = []
        nus_lower = BLE_UUID_NUS_SERVICE.lower()

        for dev, adv in found.values():
            uuids = [u.lower() for u in (adv.service_uuids or [])]
            has_nus = nus_lower in uuids
            name = (dev.name or adv.local_name or "").strip()
            rssi = int(adv.rssi) if adv.rssi is not None else -100
            items.append(BleDeviceInfo(name=name, address=dev.address, rssi=rssi, has_nus=has_nus))

        items.sort(
            key=lambda d: (
                0 if d.name == DEFAULT_BLE_DEVICE_NAME else (1 if d.has_nus else 2),
                -d.rssi,
            )
        )
        return items

    async def connect(
        self,
        target_name: str,
        target_address: str,
        on_nus_tx: Callable[[bytes], None],
        on_ota_ctrl: Callable[[bytes], None],
        on_disconnected: Callable[[], None],
    ) -> None:
        try:
            from bleak import BleakClient, BleakScanner
        except ImportError as exc:
            raise RuntimeError("未安装 bleak，请运行: pip install bleak") from exc

        await self.disconnect()

        target_obj = None
        chosen_name = target_name
        chosen_addr = target_address.strip()

        if chosen_addr:
            target_obj = await BleakScanner.find_device_by_address(chosen_addr, timeout=5.0)
            if target_obj is None:
                target_obj = chosen_addr
        else:
            want = (target_name or DEFAULT_BLE_DEVICE_NAME).strip()
            nus_lower = BLE_UUID_NUS_SERVICE.lower()
            found = await BleakScanner.discover(timeout=4.5, return_adv=True)
            candidates = []
            for dev, adv in found.values():
                name = (dev.name or adv.local_name or "").strip()
                uuids = [u.lower() for u in (adv.service_uuids or [])]
                if want and name == want:
                    target_obj = dev
                    chosen_name = name
                    chosen_addr = dev.address
                    break
                if nus_lower in uuids:
                    candidates.append((adv.rssi or -100, dev, name))
            if target_obj is None and candidates:
                candidates.sort(key=lambda x: -x[0])
                _, target_obj, chosen_name = candidates[0]
                chosen_addr = target_obj.address
            if target_obj is None:
                raise ConnectionError(f"未扫描到 BLE 设备 '{want}'（请确认 ESP32 已上电并在广播）")

        def _disc_cb(_cli) -> None:
            on_disconnected()

        client = BleakClient(target_obj, disconnected_callback=_disc_cb, timeout=10.0)
        await client.connect()

        # Linux BlueZ 下确保主动触发 MTU 协商（新版本 bleak 已自动协商）
        try:
            if hasattr(client, "_backend") and hasattr(client._backend, "_acquire_mtu"):
                await client._backend._acquire_mtu()
        except Exception:
            pass

        await client.start_notify(BLE_UUID_NUS_TX_CHR, lambda _h, data: on_nus_tx(bytes(data)))
        await client.start_notify(BLE_UUID_OTA_CTRL_CHR, lambda _h, data: on_ota_ctrl(bytes(data)))

        self._client = client
        self._peer_name = chosen_name or getattr(target_obj, "name", "") or target_name
        self._peer_address = chosen_addr or getattr(target_obj, "address", "") or str(target_obj)
        try:
            self._mtu = max(23, int(client.mtu_size))
        except Exception:
            self._mtu = 23

    async def disconnect(self) -> None:
        if self._client is not None:
            cli = self._client
            self._client = None
            try:
                if cli.is_connected:
                    await cli.disconnect()
            except Exception:
                pass

    async def write_gatt(self, char_uuid: str, data: bytes, response: bool) -> None:
        if self._client is None or not self._client.is_connected:
            raise ConnectionError("BLE 未连接")
        await self._client.write_gatt_char(char_uuid, data, response=response)


class BleStm32Link:
    """RDK X5 通过 ESP32 BLE 网关与 STM32F407VGT6 通信的高层异步链路客户端。"""

    def __init__(
        self,
        device_name: str = DEFAULT_BLE_DEVICE_NAME,
        address: str = "",
        transport: Optional[BleTransport] = None,
        on_telemetry: Optional[Callable[[TelemetryMessage], None]] = None,
        on_event: Optional[Callable[[EventMessage], None]] = None,
        on_ack: Optional[Callable[[AckMessage], None]] = None,
        on_nak: Optional[Callable[[NakMessage], None]] = None,
        on_bl_ready: Optional[Callable[[OtaCtrlEvent], None]] = None,
        on_conn_change: Optional[Callable[[bool, str], None]] = None,
    ) -> None:
        self.target_name = (device_name or DEFAULT_BLE_DEVICE_NAME).strip()
        self.target_address = (address or "").strip()
        self._transport: BleTransport = transport or BleakTransport()

        self.on_telemetry = on_telemetry
        self.on_event = on_event
        self.on_ack = on_ack
        self.on_nak = on_nak
        self.on_bl_ready = on_bl_ready
        self.on_conn_change = on_conn_change

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_evt = asyncio.Event()
        self._reconnect_evt = asyncio.Event()
        self._conn_task: Optional[asyncio.Task] = None

        self._tx_lock = asyncio.Lock()
        self._cmd_lock = asyncio.Lock()

        self._rx_buf = bytearray()
        self._next_seq = 0
        self._pending_seq: Optional[int] = None
        self._pending_fut: Optional[asyncio.Future[CmdReply]] = None

        self._ble_error = ""
        self._last_rx_ms = 0
        self._last_tel: Optional[TelemetryMessage] = None
        self._stm32_ver = ""
        self._stm32_info = ""
        self._rescue_mode = False
        self._bl_ready_info: dict = {}

        # 链路诊断统计指标（RTT 往返时延与收发帧计数）
        self._tx_frames = 0
        self._rx_frames = 0
        self._ack_count = 0
        self._nak_count = 0
        self._tel_count = 0
        self._evt_count = 0
        self._last_rtt_ms: Optional[float] = None
        self._pending_sent_mono: float = 0.0

        # OTA 状态与 OTA_CTRL 事件队列
        self._ota_busy = False
        self._ota_cancel_evt = asyncio.Event()
        self._ota_ctrl_q: asyncio.Queue[OtaCtrlEvent] = asyncio.Queue(maxsize=64)

    # ==================== 状态查询 ====================

    @property
    def is_ble_connected(self) -> bool:
        return self._transport.is_connected

    @property
    def ble_mtu(self) -> int:
        return self._transport.mtu_size if self.is_ble_connected else 23

    @property
    def peer_name(self) -> str:
        return self._transport.peer_name or self.target_name

    @property
    def peer_address(self) -> str:
        return self._transport.peer_address or self.target_address

    @property
    def ble_error(self) -> str:
        return self._ble_error

    @property
    def stm32_ver(self) -> str:
        return self._stm32_ver

    @property
    def stm32_info(self) -> str:
        return self._stm32_info

    def is_rescue_mode(self) -> bool:
        return self._rescue_mode

    def is_ota_busy(self) -> bool:
        return self._ota_busy

    def set_ota_busy(self, busy: bool) -> None:
        self._ota_busy = busy

    def get_telemetry(self) -> Optional[TelemetryMessage]:
        return self._last_tel

    def get_bl_info(self) -> dict:
        return dict(self._bl_ready_info)

    def get_link_metrics(self) -> dict:
        return {
            "last_rtt_ms": self._last_rtt_ms,
            "tx_frames": self._tx_frames,
            "rx_frames": self._rx_frames,
            "ack_count": self._ack_count,
            "nak_count": self._nak_count,
            "tel_count": self._tel_count,
            "evt_count": self._evt_count,
            "last_rx_age_ms": (_now_ms() - self._last_rx_ms) if self._last_rx_ms > 0 else None,
        }

    def get_stm32_status_str(self, offline_timeout_ms: int = 12000) -> str:
        if self._ota_busy:
            return "OTA"
        if not self.is_ble_connected:
            return "OFFLINE"
        if self._rescue_mode:
            return "BOOTLOADER"
        if self._last_rx_ms == 0 or (_now_ms() - self._last_rx_ms) > offline_timeout_ms:
            return "OFFLINE"
        return "APP"

    # ==================== 生命周期与自动扫描重连 ====================

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_evt.clear()
        self._reconnect_evt.set()
        if self._conn_task is None or self._conn_task.done():
            self._conn_task = asyncio.create_task(self._connection_loop(), name="ble_conn_loop")

    async def stop(self) -> None:
        self._stop_evt.set()
        self._ota_cancel_evt.set()
        self._reconnect_evt.set()

        # 退出前若仍连接且未在烧录 STM32，主动补发双停止帧
        if self.is_ble_connected and not self._ota_busy:
            try:
                await self._write_nus_rx(STM32_FRAME_HOLD_STOP, response=False)
                await self._write_nus_rx(STM32_FRAME_Z_HOLD_STOP, response=False)
            except Exception:
                pass

        if self._conn_task is not None:
            self._conn_task.cancel()
            try:
                await self._conn_task
            except asyncio.CancelledError:
                pass
            self._conn_task = None

        await self._transport.disconnect()

    async def reconfigure(self, device_name: str, address: str = "") -> None:
        if self._ota_busy:
            raise RuntimeError("OTA 正在运行，禁止切换 BLE 目标设备")
        self.target_name = (device_name or DEFAULT_BLE_DEVICE_NAME).strip()
        self.target_address = (address or "").strip()
        self._ble_error = ""
        await self._transport.disconnect()
        self._reconnect_evt.set()

    async def scan_devices(self, timeout_s: float = 4.0) -> List[BleDeviceInfo]:
        return await self._transport.scan(timeout_s=timeout_s)

    def _on_transport_disconnected(self) -> None:
        self._rx_buf.clear()
        self._last_rx_ms = 0
        if self._pending_fut is not None and not self._pending_fut.done():
            self._pending_fut.set_result(CmdReply(ok=False, is_ack=False, error="BLE 连接已断开"))
        self._pending_seq = None
        self._ble_error = "BLE 连接已断开，等待自动重连"
        log.warning("BLE 与 ESP32 网关断开连接，启动后台自动重连...")
        if self.on_conn_change is not None:
            self.on_conn_change(False, self._ble_error)
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._reconnect_evt.set)

    async def _connection_loop(self) -> None:
        while not self._stop_evt.is_set():
            if self.is_ble_connected:
                self._reconnect_evt.clear()
                try:
                    await asyncio.wait_for(self._reconnect_evt.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    continue
                continue

            try:
                log.info(
                    "正在搜索并连接 ESP32 BLE 网关 (name=%s, addr=%s)...",
                    self.target_name,
                    self.target_address or "<自动>",
                )
                await self._transport.connect(
                    target_name=self.target_name,
                    target_address=self.target_address,
                    on_nus_tx=self._schedule_nus_tx_bytes,
                    on_ota_ctrl=self._schedule_ota_ctrl_bytes,
                    on_disconnected=self._on_transport_disconnected,
                )
                self._ble_error = ""
                self._rx_buf.clear()
                self._flush_ota_ctrl_q()
                log.info(
                    "已连接 ESP32 BLE 网关: %s (%s), 协商 MTU=%d B",
                    self.peer_name,
                    self.peer_address,
                    self.ble_mtu,
                )
                if self.on_conn_change is not None:
                    self.on_conn_change(True, "")

                # 连接成功后自动探测网关与 STM32 状态（QUERY + PING/VER/INFO）
                await self._post_connect_probe()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._ble_error = str(exc)
                log.warning("BLE 连接尝试失败: %s（%.1f 秒后重试）", exc, BLE_RECONNECT_INTERVAL_S)
                try:
                    await asyncio.wait_for(self._stop_evt.wait(), timeout=BLE_RECONNECT_INTERVAL_S)
                except asyncio.TimeoutError:
                    pass

    async def _post_connect_probe(self) -> None:
        try:
            await self._transport.write_gatt(BLE_UUID_OTA_CTRL_CHR, b"QUERY", response=True)
        except Exception:
            pass
        await asyncio.sleep(0.1)
        if not self.is_ble_connected or self._ota_busy:
            return
        rep = await self.cmd_ping()
        if rep.ok:
            ver_rep = await self.cmd_ver()
            info_rep = await self.cmd_info()
            if ver_rep.ok and ver_rep.extra:
                self._stm32_ver = ver_rep.extra
            if info_rep.ok and info_rep.extra:
                self._stm32_info = info_rep.extra

    # ==================== BLE Notify 回调处理（线程安全切回事件循环） ====================

    def _schedule_nus_tx_bytes(self, data: bytes) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._on_nus_tx_bytes, data)
        else:
            self._on_nus_tx_bytes(data)

    def _schedule_ota_ctrl_bytes(self, data: bytes) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._on_ota_ctrl_bytes, data)
        else:
            self._on_ota_ctrl_bytes(data)

    def _on_nus_tx_bytes(self, data: bytes) -> None:
        """按换行符重组 STM32 上行文本帧（兼容 MTU=23 拆包与单包多帧）。"""
        if not data:
            return
        self._rx_buf.extend(data)
        if len(self._rx_buf) > 4096:
            del self._rx_buf[:-512]

        ts_ms = _now_ms()
        while True:
            nl_idx = self._rx_buf.find(b"\n")
            if nl_idx < 0:
                break
            raw_line = bytes(self._rx_buf[:nl_idx])
            del self._rx_buf[: nl_idx + 1]
            line = raw_line.decode("ascii", errors="ignore").strip("\r\n ")
            if not line:
                continue
            msg = parse_text_line(line, ts_ms)
            if msg is not None:
                self._handle_text_message(msg, ts_ms)

    def _handle_text_message(self, msg, ts_ms: int) -> None:
        self._last_rx_ms = ts_ms
        self._rx_frames += 1

        if isinstance(msg, AckMessage):
            self._ack_count += 1
            if msg.cmd == "VER" and msg.extra:
                self._stm32_ver = msg.extra
            elif msg.cmd == "INFO" and msg.extra:
                self._stm32_info = msg.extra
            if self._pending_seq is not None and msg.seq == self._pending_seq:
                if self._pending_sent_mono > 0:
                    self._last_rtt_ms = round((time.monotonic() - self._pending_sent_mono) * 1000.0, 1)
                if self._pending_fut is not None and not self._pending_fut.done():
                    self._pending_fut.set_result(
                        CmdReply(ok=True, is_ack=True, seq=msg.seq, cmd=msg.cmd, extra=msg.extra)
                    )
                self._pending_seq = None
            if self.on_ack:
                self.on_ack(msg)

        elif isinstance(msg, NakMessage):
            self._nak_count += 1
            log.warning("收到 $NAK: seq=%d cmd=%s err=%d reason=%s", msg.seq, msg.cmd, msg.err_code, msg.reason)
            # 兼容 ESP32 / STM32 发出的 seq=0 系统级错误回执（如 BAD_CS / OTA_BUSY），避免空等超时
            if self._pending_seq is not None and msg.seq in (self._pending_seq, 0):
                if self._pending_sent_mono > 0:
                    self._last_rtt_ms = round((time.monotonic() - self._pending_sent_mono) * 1000.0, 1)
                if self._pending_fut is not None and not self._pending_fut.done():
                    self._pending_fut.set_result(
                        CmdReply(
                            ok=False,
                            is_ack=False,
                            seq=msg.seq,
                            cmd=msg.cmd,
                            err_code=msg.err_code,
                            reason=msg.reason,
                            error=f"NAK({msg.err_code}): {msg.reason}",
                        )
                    )
                self._pending_seq = None
            if self.on_nak:
                self.on_nak(msg)

        elif isinstance(msg, TelemetryMessage):
            self._tel_count += 1
            self._last_tel = msg
            self._rescue_mode = False
            if self.on_telemetry:
                self.on_telemetry(msg)

        elif isinstance(msg, EventMessage):
            self._evt_count += 1
            log.info("收到 $EVT: %s -> %s", msg.event_code, msg.detail)
            if msg.event_code == "BOOT":
                self._rescue_mode = False
            if self.on_event:
                self.on_event(msg)

    def _on_ota_ctrl_bytes(self, data: bytes) -> None:
        text = data.decode("utf-8", errors="ignore").strip()
        if not text:
            return
        evt = parse_ota_ctrl_notify(text)
        log.debug("[BLE OTA_CTRL] %s", evt.raw)

        # 处理状态同步与被动救砖告警
        if evt.kind == "STATUS":
            if evt.kv.get("RESCUE") == "1" or evt.kv.get("STM32") == "BOOTLOADER":
                self._rescue_mode = True
                if self.on_bl_ready:
                    self.on_bl_ready(evt)
        elif evt.kind == "EVT" and len(evt.fields) >= 2 and evt.fields[1] in ("BL_READY", "RESCUE_OK"):
            self._rescue_mode = True
            self._bl_ready_info = dict(evt.kv)
            self._last_rx_ms = _now_ms()
            if self.on_bl_ready:
                self.on_bl_ready(evt)

        try:
            self._ota_ctrl_q.put_nowait(evt)
        except asyncio.QueueFull:
            try:
                self._ota_ctrl_q.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._ota_ctrl_q.put_nowait(evt)

    def _flush_ota_ctrl_q(self) -> None:
        while True:
            try:
                self._ota_ctrl_q.get_nowait()
            except asyncio.QueueEmpty:
                break

    # ==================== 底层 BLE 写与 v2.1.0 命令封装 ====================

    def _alloc_seq(self) -> int:
        self._next_seq = (self._next_seq % 65535) + 1
        return self._next_seq

    async def _write_nus_rx(self, frame: bytes, response: bool) -> None:
        if not self.is_ble_connected:
            raise ConnectionError("BLE 未连接")
        chunk_max = max(20, self.ble_mtu - 3)
        async with self._tx_lock:
            for i in range(0, len(frame), chunk_max):
                await self._transport.write_gatt(
                    BLE_UUID_NUS_RX_CHR, frame[i : i + chunk_max], response=response
                )
            self._tx_frames += 1

    async def send_cmd_sync(
        self,
        op_and_args: str,
        timeout_s: float = CMD_DEFAULT_TIMEOUT_S,
        allow_ota_busy: bool = False,
    ) -> CmdReply:
        if not allow_ota_busy and self._ota_busy:
            return CmdReply(ok=False, is_ack=False, error="OTA 进行中，运动控制已锁定")
        if not self.is_ble_connected:
            return CmdReply(ok=False, is_ack=False, error="BLE 未连接")

        async with self._cmd_lock:
            seq = self._alloc_seq()
            frame = pack_cmd_frame(seq, op_and_args)
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[CmdReply] = loop.create_future()
            self._pending_seq = seq
            self._pending_fut = fut
            self._pending_sent_mono = time.monotonic()

            try:
                await self._write_nus_rx(frame, response=True)
            except Exception as exc:
                self._pending_seq = None
                self._pending_fut = None
                return CmdReply(ok=False, is_ack=False, error=f"BLE 发送失败: {exc}")

            try:
                return await asyncio.wait_for(fut, timeout=timeout_s)
            except asyncio.TimeoutError:
                self._pending_seq = None
                self._pending_fut = None
                return CmdReply(ok=False, is_ack=False, error="等待 STM32 应答超时")

    async def send_cmd_silent(self, op_and_args: str) -> None:
        """高频点动（seq=0）走 WRITE_NO_RSP，极低延迟且 STM32 成功静默不刷屏。"""
        if self._ota_busy:
            raise RuntimeError("OTA 进行中，已锁定运动控制")
        await self._write_nus_rx(pack_cmd_frame(0, op_and_args), response=False)

    async def cmd_ping(self) -> CmdReply:
        return await self.send_cmd_sync("PING")

    async def cmd_ver(self) -> CmdReply:
        return await self.send_cmd_sync("VER")

    async def cmd_info(self) -> CmdReply:
        return await self.send_cmd_sync("INFO")

    async def cmd_tel(self, mode: str) -> CmdReply:
        m = mode.upper()
        if m not in TEL_MODES:
            raise ValueError(f"非法 TEL 模式: {mode}")
        return await self.send_cmd_sync(f"TEL={m}")

    async def cmd_estop(self) -> CmdReply:
        """最高优先级急停：绕过普通命令锁直接下发 ESTOP（触发 ESP32 直写 UART2）。"""
        if not self.is_ble_connected:
            return CmdReply(ok=False, is_ack=False, error="BLE 未连接")
        seq = self._alloc_seq()
        frame = pack_cmd_frame(seq, "ESTOP")
        try:
            await self._write_nus_rx(frame, response=False)
            return CmdReply(ok=True, is_ack=True, seq=seq, cmd="ESTOP")
        except Exception as exc:
            return CmdReply(ok=False, is_ack=False, error=f"ESTOP 发送失败: {exc}")

    async def cmd_stop(self) -> CmdReply:
        return await self.send_cmd_sync("STOP")

    async def cmd_enable(self, mode: str) -> CmdReply:
        m = mode.upper()
        if m not in EN_MODES:
            raise ValueError(f"非法 EN 模式: {mode}")
        return await self.send_cmd_sync(f"EN={m}")

    async def cmd_hold_dir(self, direction: str, rpm: int = 0) -> None:
        await self.send_cmd_silent(build_hold_dir_op(direction, rpm))

    async def cmd_hold_vec(self, ux: float, uy: float, rpm: int = 0) -> None:
        await self.send_cmd_silent(build_hold_vec_op(ux, uy, rpm))

    async def cmd_hold_stop(self) -> None:
        if self.is_ble_connected and not self._ota_busy:
            await self._write_nus_rx(STM32_FRAME_HOLD_STOP, response=False)

    async def cmd_z_hold(self, direction: str, rpm: int = 0) -> None:
        await self.send_cmd_silent(build_z_hold_op(direction, rpm))

    async def cmd_z_hold_stop(self) -> None:
        if self.is_ble_connected and not self._ota_busy:
            await self._write_nus_rx(STM32_FRAME_Z_HOLD_STOP, response=False)

    async def cmd_z_zero(self) -> CmdReply:
        return await self.send_cmd_sync("Z_ZERO")

    async def cmd_xy_zero(self) -> CmdReply:
        return await self.send_cmd_sync("XY_ZERO")

    async def cmd_set_zero(self, mode: str) -> CmdReply:
        return await self.send_cmd_sync(build_set_zero_op(mode))

    async def cmd_goto(self, x_mm: float, y_mm: float, rpm: int = 0) -> CmdReply:
        return await self.send_cmd_sync(build_goto_op(x_mm, y_mm, rpm))

    async def cmd_step(self, dx_mm: float, dy_mm: float, rpm: int = 0) -> CmdReply:
        return await self.send_cmd_sync(build_step_op(dx_mm, dy_mm, rpm))

    async def cmd_goto_preset(self, preset: str) -> CmdReply:
        p = preset.upper()
        if p not in GOTO_PRESETS:
            raise ValueError(f"非法快捷定位目标: {preset}")
        return await self.send_cmd_sync(GOTO_PRESETS[p])

    async def cmd_demo_start(self, shape: Optional[int] = None) -> CmdReply:
        if shape is not None:
            if not (0 <= shape <= 6):
                raise ValueError("图形编号须在 0..6")
            return await self.send_cmd_sync(f"DEMO=START,{shape}")
        return await self.send_cmd_sync("DEMO=START")

    async def cmd_demo_stop(self) -> CmdReply:
        return await self.send_cmd_sync("DEMO=STOP")

    async def cmd_shape(self, shape: int) -> CmdReply:
        if not (0 <= shape <= 6):
            raise ValueError("图形编号须在 0..6")
        return await self.send_cmd_sync(f"SHAPE={shape}")

    # ==================== BLE → ESP32 暂存 → UART2 STM32 双阶段远程 OTA ====================

    async def ota_upgrade(
        self,
        bin_data: bytes,
        fw_version: int = 0x00020100,
        uart_baud: int = DEFAULT_OTA_UART_BAUD,
        stage_cb: Optional[Callable[[str, str], None]] = None,
        progress_cb: Optional[Callable[[str, int, int, float], None]] = None,
    ) -> OtaResult:
        """
        执行完整的 BLE 远程升级 STM32 闭环：
        1. 本地向量表 + IEEE CRC32 防呆校验；
        2. 写 OTA_CTRL START -> 等待 ESP32 擦除 stm32_ota 暂存分区并返回 OK,START；
        3. 4 KB 窗口流控向 OTA_DATA 写入固件分片（遇 RX_NACK 自动回退重传，每窗口等 RX_ACK）；
        4. 写 OTA_CTRL COMMIT -> ESP32 本地二次核验向量表与 CRC32 -> UART2 驱动 STM32 OTA v1；
        5. 跟踪 PROG 进度直至收到 DONE，返回并允许回查新固件 VER / INFO。
        """

        def emit_stage(stage: str, msg: str) -> None:
            if stage_cb:
                stage_cb(stage, msg)

        total_size = len(bin_data)
        valid, msp, rst, err_msg = validate_stm32_image_header(bin_data[:8], total_size)
        if not valid:
            return OtaResult(ok=False, error=err_msg, stage_failed="PRECHECK")
        if uart_baud not in SUPPORTED_OTA_UART_BAUDRATES:
            return OtaResult(ok=False, error=f"不支持的 UART2 OTA 波特率: {uart_baud}", stage_failed="PRECHECK")
        if not self.is_ble_connected:
            return OtaResult(ok=False, error="BLE 未连接，无法启动 OTA", stage_failed="BLE")

        image_crc32 = ota_crc32(bin_data)

        self._ota_busy = True
        self._ota_cancel_evt.clear()
        self._flush_ota_ctrl_q()

        try:
            # 阶段 1：START（让 ESP32 擦除 stm32_ota 暂存分区）
            start_cmd = format_ble_ota_start_cmd(total_size, image_crc32, fw_version, uart_baud)
            emit_stage(
                "BLE_START",
                f"正在请求 ESP32 擦除暂存区 ({total_size} B, CRC32=0x{image_crc32:08X}, UART={uart_baud})...",
            )
            await self._transport.write_gatt(BLE_UUID_OTA_CTRL_CHR, start_cmd.encode("ascii"), response=True)

            max_chunk = min(480, max(16, (self.ble_mtu - 7) & ~3))
            window_size = 4096
            start_deadline = time.monotonic() + OTA_START_TIMEOUT_S

            while True:
                if self._ota_cancel_evt.is_set():
                    await self._send_ota_abort_quiet()
                    return OtaResult(ok=False, error="OTA 已由用户中止", stage_failed="BLE_START")
                rem = start_deadline - time.monotonic()
                if rem <= 0:
                    return OtaResult(ok=False, error="等待 ESP32 擦除暂存区响应 (OK,START) 超时", stage_failed="BLE_START")
                try:
                    evt = await asyncio.wait_for(self._ota_ctrl_q.get(), timeout=min(rem, 0.25))
                except asyncio.TimeoutError:
                    continue

                if evt.kind == "OK" and len(evt.fields) >= 2 and evt.fields[1] == "START":
                    if "MAX_CHUNK" in evt.kv:
                        try:
                            max_chunk = max(16, min(max_chunk, int(evt.kv["MAX_CHUNK"])))
                        except ValueError:
                            pass
                    if "WINDOW" in evt.kv:
                        try:
                            window_size = max(512, int(evt.kv["WINDOW"]))
                        except ValueError:
                            pass
                    break
                if evt.kind == "ERR":
                    return OtaResult(ok=False, error=f"ESP32 拒绝 START: {evt.raw}", stage_failed="BLE_START")

            # 阶段 2：BLE 4 KB 窗口流控传输至 ESP32 Flash 暂存区
            emit_stage(
                "BLE_UPLOAD",
                f"正在经 BLE 传输固件至 ESP32 暂存区（chunk={max_chunk} B, window={window_size} B）...",
            )
            offset = 0
            t0 = time.monotonic()
            retries = 0

            while offset < total_size:
                if self._ota_cancel_evt.is_set():
                    await self._send_ota_abort_quiet()
                    return OtaResult(ok=False, error="OTA 已由用户中止", stage_failed="BLE_UPLOAD")
                if not self.is_ble_connected:
                    return OtaResult(ok=False, error="BLE 暂存传输中断连（STM32 未受影响，重连后可重传）", stage_failed="BLE_UPLOAD")

                window_start = offset
                window_end = min(total_size, window_start + window_size)
                cur = window_start
                early_nack_off: Optional[int] = None

                while cur < window_end:
                    if self._ota_cancel_evt.is_set():
                        await self._send_ota_abort_quiet()
                        return OtaResult(ok=False, error="OTA 已由用户中止", stage_failed="BLE_UPLOAD")

                    piece_len = min(max_chunk, window_end - cur)
                    pkt = pack_ble_ota_data_chunk(cur, bin_data[cur : cur + piece_len])
                    await self._transport.write_gatt(BLE_UUID_OTA_DATA_CHR, pkt, response=False)
                    cur += piece_len

                    # 检查是否已提前收到 RX_NACK 或 ERR
                    while not self._ota_ctrl_q.empty():
                        ev = self._ota_ctrl_q.get_nowait()
                        if ev.kind == "RX_NACK" and len(ev.fields) >= 2:
                            try:
                                early_nack_off = int(ev.fields[1])
                            except ValueError:
                                pass
                            break
                        if ev.kind == "ERR":
                            return OtaResult(ok=False, error=f"BLE 暂存出错: {ev.raw}", stage_failed="BLE_UPLOAD")
                    if early_nack_off is not None:
                        break
                    await asyncio.sleep(0)

                if early_nack_off is not None:
                    retries += 1
                    if retries > OTA_WINDOW_MAX_RETRIES:
                        return OtaResult(
                            ok=False,
                            error=f"BLE 传输丢包过多（offset={early_nack_off} 重试超限）",
                            stage_failed="BLE_UPLOAD",
                        )
                    log.warning("收到 BLE RX_NACK，回退偏移 %d -> %d（第 %d 次重试）", cur, early_nack_off, retries)
                    offset = min(early_nack_off, total_size)
                    await asyncio.sleep(0)
                    self._flush_ota_ctrl_q()
                    continue

                # 等待本 4 KB 窗口落盘确认 RX_ACK
                ack_deadline = time.monotonic() + OTA_WINDOW_ACK_TIMEOUT_S
                window_acked = False
                rewind_to: Optional[int] = None

                while time.monotonic() < ack_deadline:
                    if self._ota_cancel_evt.is_set():
                        await self._send_ota_abort_quiet()
                        return OtaResult(ok=False, error="OTA 已由用户中止", stage_failed="BLE_UPLOAD")
                    try:
                        ev = await asyncio.wait_for(self._ota_ctrl_q.get(), timeout=0.2)
                    except asyncio.TimeoutError:
                        continue

                    if ev.kind == "RX_ACK" and len(ev.fields) >= 2:
                        try:
                            ack_off = int(ev.fields[1])
                        except ValueError:
                            continue
                        if ack_off >= window_end:
                            offset = ack_off
                            window_acked = True
                            retries = 0
                            break
                    elif ev.kind == "RX_NACK" and len(ev.fields) >= 2:
                        try:
                            rewind_to = int(ev.fields[1])
                        except ValueError:
                            rewind_to = window_start
                        break
                    elif ev.kind == "ERR":
                        return OtaResult(ok=False, error=f"BLE 暂存失败: {ev.raw}", stage_failed="BLE_UPLOAD")

                if window_acked:
                    if progress_cb:
                        elapsed = max(0.001, time.monotonic() - t0)
                        progress_cb("BLE_UPLOAD", offset, total_size, (offset / 1024.0) / elapsed)
                else:
                    retries += 1
                    if retries > OTA_WINDOW_MAX_RETRIES:
                        return OtaResult(
                            ok=False,
                            error=f"等待窗口 RX_ACK 超时（offset={window_start}），升级中止",
                            stage_failed="BLE_UPLOAD",
                        )
                    offset = window_start if rewind_to is None else min(rewind_to, total_size)
                    log.warning("窗口确认超时/NACK，回退至 offset=%d 重发（第 %d 次）", offset, retries)
                    self._flush_ota_ctrl_q()

            # 阶段 3：COMMIT（触发 ESP32 本地向量表+CRC32 二次核验，并经 UART2 烧录 STM32）
            emit_stage(
                "STAGING_VERIFY",
                f"BLE 传输完成 ({total_size} B, MSP=0x{msp:08X}, RST=0x{rst:08X})，等待 ESP32 校验并烧录 STM32...",
            )
            await self._transport.write_gatt(BLE_UUID_OTA_CTRL_CHR, b"COMMIT", response=True)

            flash_t0 = time.monotonic()
            last_evt_t = time.monotonic()

            while True:
                if self._ota_cancel_evt.is_set():
                    await self._send_ota_abort_quiet()
                    return OtaResult(ok=False, error="已请求中止 STM32 串口 OTA", stage_failed="FLASH")
                if not self.is_ble_connected:
                    return OtaResult(
                        ok=False,
                        error="BLE 在本地串口烧录期间断开（ESP32 已持完整校验镜像将继续烧完，重连后点 QUERY 确认）",
                        stage_failed="BLE_LOST_DURING_FLASH",
                    )
                if (time.monotonic() - last_evt_t) > OTA_FLASH_EVENT_TIMEOUT_S:
                    return OtaResult(ok=False, error="等待 ESP32 串口烧录进度超时", stage_failed="FLASH")

                try:
                    ev = await asyncio.wait_for(self._ota_ctrl_q.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue

                last_evt_t = time.monotonic()

                if ev.kind == "OK" and len(ev.fields) >= 2 and ev.fields[1] == "STAGED":
                    emit_stage("STAGED", f"ESP32 本地校验通过 ({ev.raw})，开始 UART2 烧录 STM32...")
                elif ev.kind == "PROG" and len(ev.fields) >= 5:
                    st_name = ev.fields[1]
                    pct_s = ev.fields[2]
                    ratio_s = ev.fields[3]
                    msg = ",".join(ev.fields[4:])
                    if st_name == "DATA" and "/" in ratio_s:
                        try:
                            sent_b, tot_b = (int(x) for x in ratio_s.split("/", 1))
                            elapsed = max(0.001, time.monotonic() - flash_t0)
                            if progress_cb:
                                progress_cb("FLASH", sent_b, tot_b, (sent_b / 1024.0) / elapsed)
                        except ValueError:
                            pass
                    else:
                        if st_name == "ERASE":
                            flash_t0 = time.monotonic()
                        emit_stage(st_name, f"[{st_name}] {msg} ({pct_s}%)")
                elif ev.kind == "DONE":
                    crc_s = ev.kv.get("CRC", f"0x{image_crc32:08X}")
                    boot_d = ev.kv.get("BOOT", "")
                    try:
                        vcrc = int(crc_s, 16)
                    except ValueError:
                        vcrc = image_crc32
                    self._rescue_mode = False
                    emit_stage("DONE", f"升级闭环完成！CRC32=0x{vcrc:08X}, BOOT={boot_d}")
                    return OtaResult(ok=True, verified_crc32=vcrc, boot_detail=boot_d)
                elif ev.kind == "ERR":
                    st_fail = ev.fields[1] if len(ev.fields) >= 2 else "OTA"
                    emit_stage("ERROR", f"ESP32 报告错误: {ev.raw}")
                    return OtaResult(ok=False, error=ev.raw, stage_failed=st_fail)
        finally:
            self._ota_busy = False
            self._ota_cancel_evt.clear()

    async def rescue_sync(self, duration_ms: int = 6000) -> tuple[bool, str, dict]:
        """触发 ESP32 在 STM32 上电 250 ms 窗口内以 115200 每 30 ms 连续发 HELLO 截停 Bootloader。"""
        if self._ota_busy:
            return False, "已有 OTA 或救砖任务在运行", {}
        if not self.is_ble_connected:
            return False, "BLE 未连接", {}

        self._ota_busy = True
        self._ota_cancel_evt.clear()
        self._flush_ota_ctrl_q()
        try:
            cmd = f"RESCUE,{int(duration_ms)}".encode("ascii")
            await self._transport.write_gatt(BLE_UUID_OTA_CTRL_CHR, cmd, response=True)
            deadline = time.monotonic() + max(1.0, duration_ms / 1000.0) + 3.0
            while time.monotonic() < deadline and not self._ota_cancel_evt.is_set():
                if not self.is_ble_connected:
                    return False, "BLE 已断开", {}
                try:
                    ev = await asyncio.wait_for(self._ota_ctrl_q.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
                if ev.kind == "EVT" and len(ev.fields) >= 2 and ev.fields[1] == "RESCUE_OK":
                    self._rescue_mode = True
                    self._bl_ready_info = dict(ev.kv)
                    return True, f"已截停 STM32 Bootloader ({ev.raw})", dict(ev.kv)
                if ev.kind == "ERR" and len(ev.fields) >= 2 and ev.fields[1] == "RESCUE":
                    return False, f"救砖未捕获到 Bootloader: {ev.raw}", {}
            return False, "等待救砖结果超时", {}
        finally:
            self._ota_busy = False
            self._ota_cancel_evt.clear()

    async def abort_ota(self) -> tuple[bool, str]:
        self._ota_cancel_evt.set()
        if not self.is_ble_connected:
            return True, "已设置本地中止标志（当前 BLE 未连接）"
        await self._send_ota_abort_quiet()
        return True, "已向 ESP32 发送 OTA_CTRL ABORT 指令"

    async def _send_ota_abort_quiet(self) -> None:
        try:
            await self._transport.write_gatt(BLE_UUID_OTA_CTRL_CHR, b"ABORT", response=True)
        except Exception:
            pass
