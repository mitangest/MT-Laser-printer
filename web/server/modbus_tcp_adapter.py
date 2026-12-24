"""工业标准 Modbus TCP 异构协议适配器（纯 Python 标准库实现 MBAP + FC 0x03 保持寄存器）。

用于补齐工业互联网异构设备接入能力：
  1. 厂商私有协议（STM32 确定性串口帧 + 国产 Emm42 伺服）
  2. 边缘视觉与传感（USB UVC + SHT4x I2C）
  3. 工业标准总线协议（本模块：标准 Modbus TCP 读保持寄存器 FC=0x03）

支持双模式：
  - 本地内置标准 Modbus TCP 从站（模拟/同步当前工位 24V 工业能耗电表与排烟负压 PLC，监听本机回环随机或指定端口，外部 Modbus Poll 亦可直连）；
  - 外部真实 Modbus TCP PLC/网关接入（动态指向任意 host:port 与 unit_id，零改动切换）。
"""
from __future__ import annotations

import asyncio
import struct
import time
from typing import Any, Callable


MODBUS_REGISTER_MAP: list[dict[str, Any]] = [
    {"reg": 40001, "addr": 0, "key": "bus_voltage_v", "name": "24V 工业母线电压", "scale": 0.1, "unit": "V"},
    {"reg": 40002, "addr": 1, "key": "bus_current_a", "name": "工位总输入电流", "scale": 0.01, "unit": "A"},
    {"reg": 40003, "addr": 2, "key": "active_power_w", "name": "实时有功功率", "scale": 0.1, "unit": "W"},
    {"reg": 40004, "addr": 3, "key": "energy_kwh", "name": "累计用电量", "scale": 0.01, "unit": "kWh"},
    {"reg": 40005, "addr": 4, "key": "exhaust_pressure_pa", "name": "排烟风道负压", "scale": 1.0, "unit": "Pa"},
    {"reg": 40006, "addr": 5, "key": "plc_status_word", "name": "辅助 PLC 联锁状态字", "scale": 1.0, "unit": "bitmask"},
]


def build_read_holding_registers_req(trans_id: int, unit_id: int, start_addr: int, count: int) -> bytes:
    """构造标准 Modbus TCP MBAP(7B) + PDU(5B) 读保持寄存器请求帧 (FC=0x03)。"""
    pdu = struct.pack(">BHH", 0x03, start_addr & 0xFFFF, count & 0xFFFF)
    mbap = struct.pack(">HHHB", trans_id & 0xFFFF, 0x0000, len(pdu) + 1, unit_id & 0xFF)
    return mbap + pdu


def parse_read_holding_registers_resp(raw: bytes, expected_trans_id: int, expected_count: int) -> list[int]:
    """解析标准 Modbus TCP FC=0x03 响应帧并返回无符号 16 位寄存器数组。"""
    if len(raw) < 9:
        raise ValueError(f"Modbus TCP 响应过短：{len(raw)} 字节")
    trans_id, proto_id, length, _unit_id = struct.unpack(">HHHB", raw[:7])
    if proto_id != 0:
        raise ValueError(f"非法 Modbus 协议标识：{proto_id}")
    if trans_id != (expected_trans_id & 0xFFFF):
        raise ValueError(f"Transaction ID 不匹配：期望 {expected_trans_id} 收到 {trans_id}")
    fc = raw[7]
    if fc & 0x80:
        exc = raw[8] if len(raw) > 8 else 0
        raise ValueError(f"Modbus 从站异常响应：FC=0x{fc:02X}, Code=0x{exc:02X}")
    if fc != 0x03:
        raise ValueError(f"非预期的功能码：0x{fc:02X}")
    byte_cnt = raw[8]
    if byte_cnt != expected_count * 2 or len(raw) < 9 + byte_cnt:
        raise ValueError(f"寄存器字节数异常：byte_cnt={byte_cnt}, total={len(raw)}")
    regs = list(struct.unpack(f">{expected_count}H", raw[9 : 9 + byte_cnt]))
    return regs


def _fmt_hex(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


class ModbusTcpLocalPlcServer:
    """内置轻量标准 Modbus TCP 从站（实现 FC=0x03，动态反映当前工位真实功耗与排烟联锁状态）。"""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        unit_id: int = 1,
        telemetry_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.host = host
        self.requested_port = int(port)
        self.port: int = int(port)
        self.unit_id = int(unit_id)
        self._telemetry_provider = telemetry_provider
        self._server: asyncio.AbstractServer | None = None
        self._started_at: float = time.monotonic()
        self._accum_kwh: float = 0.42  # 本班次初始累计示数 (kWh)
        self._last_integ_mono: float = time.monotonic()

    def _compute_registers(self) -> list[int]:
        now_m = time.monotonic()
        dt_h = max(0.0, (now_m - self._last_integ_mono) / 3600.0)
        self._last_integ_mono = now_m

        snap = {}
        if callable(self._telemetry_provider):
            try:
                snap = self._telemetry_provider() or {}
            except Exception:
                snap = {}

        laser_pct = float(snap.get("laser_pct") or 0.0)
        fan_on = bool(snap.get("fan_on") or False)
        estop = bool(snap.get("estop") or False)
        m_sum_ma = float(snap.get("motor_sum_ma") or 240.0)

        # 依据实机实时激光功率与三轴相电流换算物理一致的 24V 母线功耗与风道负压
        bus_v = 24.0 if not estop else 24.1
        # 24V 电源侧静态控制 ~12W + 40W 激光电光效率折算 + 伺服驱动 + 排烟风机 ~6W
        active_w = 12.4 + (laser_pct / 100.0) * 86.0 + (m_sum_ma / 1000.0) * 14.0 + (6.2 if fan_on else 0.0)
        if estop:
            active_w = 8.2
        bus_a = active_w / max(1.0, bus_v)
        self._accum_kwh += (active_w / 1000.0) * dt_h
        pressure_pa = 148 if fan_on else 12
        status_word = (0x0001) | (0x0002 if fan_on else 0) | (0x0004 if estop else 0) | (0x0008 if laser_pct > 0.5 else 0)

        return [
            max(0, min(65535, int(round(bus_v * 10.0)))),
            max(0, min(65535, int(round(bus_a * 100.0)))),
            max(0, min(65535, int(round(active_w * 10.0)))),
            max(0, min(65535, int(round(self._accum_kwh * 100.0)))),
            max(0, min(65535, int(round(pressure_pa)))),
            status_word & 0xFFFF,
        ]

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                mbap = await asyncio.wait_for(reader.readexactly(7), timeout=15.0)
                trans_id, proto_id, length, unit_id = struct.unpack(">HHHB", mbap)
                pdu_len = max(0, length - 1)
                if pdu_len == 0 or pdu_len > 256:
                    break
                pdu = await asyncio.wait_for(reader.readexactly(pdu_len), timeout=5.0)
                if proto_id != 0:
                    break
                fc = pdu[0]
                if fc == 0x03 and len(pdu) >= 5:
                    start_addr, count = struct.unpack(">HH", pdu[1:5])
                    regs = self._compute_registers()
                    if start_addr + count <= len(regs) and count > 0:
                        slice_regs = regs[start_addr : start_addr + count]
                        payload = struct.pack(f">BB{count}H", 0x03, count * 2, *slice_regs)
                    else:
                        # 0x02 Illegal Data Address
                        payload = struct.pack(">BB", 0x83, 0x02)
                else:
                    # 0x01 Illegal Function
                    payload = struct.pack(">BB", fc | 0x80, 0x01)
                resp_mbap = struct.pack(">HHHB", trans_id, 0x0000, len(payload) + 1, unit_id)
                writer.write(resp_mbap + payload)
                await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def start(self) -> int:
        if self._server is not None:
            return self.port
        try:
            self._server = await asyncio.start_server(self._handle_client, self.host, self.requested_port)
        except OSError:
            # 指定端口冲突时自动回退系统分配临时端口，确保服务绝不因端口占用启动失败
            self._server = await asyncio.start_server(self._handle_client, self.host, 0)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None


class ModbusTcpGatewayAdapter:
    """标准 Modbus TCP 异构设备采集适配器：真实 TCP 收发 FC=0x03 并归一化为统一物模型。"""

    def __init__(
        self,
        *,
        device_id: str = "modbus-plc-a01",
        tenant_id: str = "tenant-plant-a",
        host: str = "127.0.0.1",
        port: int = 0,
        unit_id: int = 1,
        telemetry_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.device_id = device_id
        self.tenant_id = tenant_id
        self.host = host
        self.port = int(port)
        self.unit_id = int(unit_id)
        self._trans_seq = 0
        self._local_plc = ModbusTcpLocalPlcServer(
            host="127.0.0.1",
            port=self.port,
            unit_id=self.unit_id,
            telemetry_provider=telemetry_provider,
        )
        self._using_local_plc = True
        self._last_snapshot: dict[str, Any] | None = None
        self._poll_count: int = 0

    async def start(self) -> None:
        if self._using_local_plc:
            actual_port = await self._local_plc.start()
            self.host = "127.0.0.1"
            self.port = actual_port
        # 启动即完成一次真实 Modbus TCP 握手轮询，确保首屏有真实数据与原始帧
        try:
            await self.poll_once()
        except Exception:
            pass

    async def stop(self) -> None:
        await self._local_plc.stop()

    async def poll_once(self, *, host: str | None = None, port: int | None = None, unit_id: int | None = None) -> dict[str, Any]:
        """执行一次真实 Modbus TCP 握手与 FC=0x03 保持寄存器采集，并归一化到物模型语义。"""
        tgt_host = (host or self.host or "127.0.0.1").strip()
        tgt_port = int(port if port is not None else self.port)
        tgt_uid = int(unit_id if unit_id is not None else self.unit_id)
        if tgt_port <= 0 and self._using_local_plc:
            tgt_port = await self._local_plc.start()
            self.port = tgt_port

        self._trans_seq = (self._trans_seq + 1) & 0xFFFF or 1
        req_bytes = build_read_holding_registers_req(self._trans_seq, tgt_uid, 0, len(MODBUS_REGISTER_MAP))

        t0 = time.monotonic()
        reader, writer = await asyncio.wait_for(asyncio.open_connection(tgt_host, tgt_port), timeout=2.5)
        try:
            writer.write(req_bytes)
            await writer.drain()
            hdr = await asyncio.wait_for(reader.readexactly(7), timeout=2.5)
            _, _, length, _ = struct.unpack(">HHHB", hdr)
            body = await asyncio.wait_for(reader.readexactly(max(1, length - 1)), timeout=2.5)
            resp_bytes = hdr + body
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
        rtt_ms = round((time.monotonic() - t0) * 1000.0, 2)
        regs = parse_read_holding_registers_resp(resp_bytes, self._trans_seq, len(MODBUS_REGISTER_MAP))

        properties: dict[str, Any] = {}
        reg_rows: list[dict[str, Any]] = []
        for idx, meta in enumerate(MODBUS_REGISTER_MAP):
            raw_val = regs[idx]
            scaled = round(raw_val * float(meta["scale"]), 2) if meta["scale"] != 1.0 else int(raw_val)
            properties[meta["key"]] = scaled
            reg_rows.append(
                {
                    "register": meta["reg"],
                    "address": meta["addr"],
                    "key": meta["key"],
                    "name": meta["name"],
                    "raw_u16": raw_val,
                    "value": scaled,
                    "unit": meta["unit"],
                }
            )

        self._poll_count += 1
        snap = {
            "ok": True,
            "device_id": self.device_id,
            "device_handle": f"88.100.MT/DEV-{self.device_id}",
            "model_id": "tm-modbus-meter-plc-v1",
            "tenant_id": self.tenant_id,
            "endpoint": f"modbus-tcp://{tgt_host}:{tgt_port} (Unit {tgt_uid})",
            "source_mode": "local_modbus_plc_slave" if self._using_local_plc and tgt_host == "127.0.0.1" else "external_modbus_tcp",
            "protocol": "Modbus TCP (FC 0x03)",
            "online": True,
            "rtt_ms": rtt_ms,
            "poll_count": self._poll_count,
            "tx_hex": _fmt_hex(req_bytes),
            "rx_hex": _fmt_hex(resp_bytes),
            "registers": reg_rows,
            "normalized_properties": properties,
            "ts": round(time.time(), 3),
        }
        self._last_snapshot = snap
        return snap

    def last_snapshot(self) -> dict[str, Any]:
        if self._last_snapshot is not None:
            return dict(self._last_snapshot)
        return {
            "ok": False,
            "device_id": self.device_id,
            "device_handle": f"88.100.MT/DEV-{self.device_id}",
            "model_id": "tm-modbus-meter-plc-v1",
            "tenant_id": self.tenant_id,
            "endpoint": f"modbus-tcp://{self.host}:{self.port} (Unit {self.unit_id})",
            "protocol": "Modbus TCP (FC 0x03)",
            "online": False,
            "registers": [],
            "normalized_properties": {},
            "ts": round(time.time(), 3),
        }
