"""RDK X5 BLE 上位机纯标准库 asyncio HTTP/1.1 + RFC 6455 WebSocket 服务端（含 300ms 点动看门狗）。"""

from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import json
import logging
import struct
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .ble_link import BleStm32Link
from .config import AppConfig, DEFAULT_BLE_DEVICE_NAME, get_host_system_info
from .job_runner import (
    BUILTIN_JOB_TEMPLATES,
    MotionJobRunner,
    build_framing_job,
    parse_gcode_or_script,
    parse_waypoints,
)
from .ota_proto import (
    OTA_APP_MAX_SIZE,
    OTA_APP_MIN_SIZE,
    OtaCtrlEvent,
    SUPPORTED_OTA_UART_BAUDRATES,
    ota_crc32,
    validate_stm32_image_header,
)
from .presets import PresetStore
from .qrcode_svg import render_qr_svg
from .text_proto import (
    AckMessage,
    EventMessage,
    NakMessage,
    TelemetryMessage,
    nak_err_to_str,
)

log = logging.getLogger("mt_laser_ble.web")

WS_MAGIC_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_TEL_MIN_INTERVAL_MS = 100
STM32_OFFLINE_TIMEOUT_MS = 12000


def _now_ms() -> int:
    return int(time.monotonic() * 1000)


def _encode_ws_frame(opcode: int, payload: bytes) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    return bytes(header) + payload


def _guess_client_label(user_agent: str, remote_ip: str) -> str:
    ua = (user_agent or "").lower()
    if remote_ip in ("127.0.0.1", "::1") and not ua:
        return "RDK 本地控制台"
    if "iphone" in ua or "ipad" in ua:
        return "iOS 移动端"
    if "android" in ua:
        return "Android 移动端"
    if "windows" in ua:
        return "Windows 浏览器"
    if "mac os" in ua or "macintosh" in ua:
        return "macOS 浏览器"
    if "linux" in ua:
        return "Linux 浏览器"
    return "局域网客户端"


@dataclass
class _WsClient:
    client_id: int
    writer: asyncio.StreamWriter
    remote_ip: str = ""
    label: str = "局域网客户端"
    connected_at: int = 0
    readonly: bool = False
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class MTLaserBleWebServer:
    """零第三方 Web 框架依赖的 RDK X5 BLE 控制服务端与静态 gzip 控制台。"""

    def __init__(
        self,
        config: AppConfig,
        config_path: Path,
        web_index_path: Path,
        link: BleStm32Link,
    ) -> None:
        self.config = config
        self.config_path = config_path
        self.web_index_path = web_index_path
        self.link = link

        self._start_mono = time.monotonic()
        self._html_raw = self.web_index_path.read_bytes()
        self._html_gz = gzip.compress(self._html_raw, compresslevel=6)

        self._server: Optional[asyncio.AbstractServer] = None
        self._tasks: list[asyncio.Task] = []
        self._ota_task: Optional[asyncio.Task] = None
        self.bound_port: int = config.http_port

        self._ws_clients: Dict[int, _WsClient] = {}
        self._next_client_id = 1
        self._control_lock_owner: Optional[int] = None  # None=开放共享；非 None=仅该客户端可发运动指令（ESTOP 永远放行）

        # 局域网高级功能：坐标书签、路径任务执行引擎、服务端事件日志缓冲
        self.preset_store = PresetStore(self.config_path.parent / "presets.json")
        self.job_runner = MotionJobRunner(self.link, on_update=self._on_job_update)
        self._log_ring: deque[Dict[str, Any]] = deque(maxlen=250)

        # 运动安全双保险：300 ms 续帧看门狗 + WS 断连停机
        self._xy_hold_active = False
        self._xy_hold_last_ms = 0
        self._xy_owner_id: Optional[int] = None
        self._z_hold_active = False
        self._z_hold_last_ms = 0
        self._z_owner_id: Optional[int] = None

        self._last_tel_ws_ms = 0
        self._last_tel_key: Optional[tuple] = None
        self._last_ota_ws_ms = 0
        self._ota_state: Dict[str, Any] = {
            "stage": "IDLE",
            "percent": 0,
            "sent": 0,
            "total": 0,
            "kbps": 0.0,
            "msg": "空闲，等待上传固件",
            "err_code": 0,
        }

        # 绑定 BLE 链路回调（运行在同一 asyncio 事件循环）
        self.link.on_telemetry = self._on_stm32_telemetry
        self.link.on_event = self._on_stm32_event
        self.link.on_ack = self._on_stm32_ack
        self.link.on_nak = self._on_stm32_nak
        self.link.on_bl_ready = self._on_stm32_bl_ready
        self.link.on_conn_change = self._on_ble_conn_change

    async def start(self) -> int:
        self._server = await asyncio.start_server(
            self._handle_tcp_client, self.config.http_host, self.config.http_port
        )
        sock = self._server.sockets[0]
        self.bound_port = int(sock.getsockname()[1])

        self._tasks.append(asyncio.create_task(self._jog_watchdog_loop(), name="ble_jog_wdog"))
        self._tasks.append(asyncio.create_task(self._status_probe_loop(), name="ble_status_probe"))

        host_info = get_host_system_info(self._start_mono)
        log.info(
            "RDK X5 BLE 局域网 Web 服务已启动: http://%s:%d (mDNS: http://%s:%d, gzip=%d B)",
            host_info["ip"],
            self.bound_port,
            self.config.mdns_host,
            self.bound_port,
            len(self._html_gz),
        )
        return self.bound_port

    async def stop(self) -> None:
        if self.job_runner.is_running:
            await self.job_runner.abort("服务端关闭，路径任务已停止", send_stop=False)

        if self._ota_task is not None and not self._ota_task.done():
            await self.link.abort_ota()
            self._ota_task.cancel()
            try:
                await self._ota_task
            except asyncio.CancelledError:
                pass
            self._ota_task = None

        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._tasks.clear()

        for cli in list(self._ws_clients.values()):
            try:
                cli.writer.close()
            except Exception:
                pass
        self._ws_clients.clear()

        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    # ==================== 运动安全看门狗 ====================

    async def _cancel_jog_and_stop(self, stop_xy: bool, stop_z: bool, reason: str) -> None:
        do_xy = False
        do_z = False
        if stop_xy and self._xy_hold_active:
            self._xy_hold_active = False
            self._xy_owner_id = None
            do_xy = True
        if stop_z and self._z_hold_active:
            self._z_hold_active = False
            self._z_owner_id = None
            do_z = True

        if do_xy:
            log.warning("[安全守护] %s -> 自动发送 HOLD=STOP", reason)
            try:
                await self.link.cmd_hold_stop()
            except Exception:
                pass
        if do_z:
            log.warning("[安全守护] %s -> 自动发送 Z_HOLD=STOP", reason)
            try:
                await self.link.cmd_z_hold_stop()
            except Exception:
                pass

    async def _jog_watchdog_loop(self) -> None:
        timeout_ms = self.config.jog_watchdog_ms
        while True:
            await asyncio.sleep(0.05)
            ts = _now_ms()
            if self._xy_hold_active and (ts - self._xy_hold_last_ms) > timeout_ms:
                await self._cancel_jog_and_stop(True, False, f"XY 点动超过 {timeout_ms} ms 未续帧")
            if self._z_hold_active and (ts - self._z_hold_last_ms) > timeout_ms:
                await self._cancel_jog_and_stop(False, True, f"Z 轴点动超过 {timeout_ms} ms 未续帧")

    async def _status_probe_loop(self) -> None:
        prev_status = ""
        while True:
            await asyncio.sleep(5.0)
            if self.link.is_ble_connected and not self.link.is_ota_busy() and not self.link.is_rescue_mode():
                await self.link.cmd_ping()
            cur = self.link.get_stm32_status_str(STM32_OFFLINE_TIMEOUT_MS)
            if cur != prev_status:
                prev_status = cur
                self._fire_broadcast(self._build_status_payload(as_ws=True))

    # ==================== BLE / STM32 回调与 WS 广播 ====================

    def _fire_broadcast(self, payload: dict) -> None:
        if not self._ws_clients:
            return
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        asyncio.create_task(self._broadcast_text(text))

    async def _broadcast_text(self, text: str) -> None:
        if not self._ws_clients:
            return
        frame = _encode_ws_frame(0x1, text.encode("utf-8"))
        dead_ids = []
        for cid, cli in list(self._ws_clients.items()):
            try:
                async with cli.send_lock:
                    cli.writer.write(frame)
                    await cli.writer.drain()
            except Exception:
                dead_ids.append(cid)
        for cid in dead_ids:
            cli = self._ws_clients.pop(cid, None)
            if cli:
                try:
                    cli.writer.close()
                except Exception:
                    pass
                await self._on_ws_client_disconnected(cid)

    async def _send_ws_json(self, cli: _WsClient, payload: dict) -> None:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        frame = _encode_ws_frame(0x1, text.encode("utf-8"))
        async with cli.send_lock:
            cli.writer.write(frame)
            await cli.writer.drain()

    async def _on_ws_client_disconnected(self, client_id: int) -> None:
        stop_xy = self._xy_hold_active and (self._xy_owner_id in (client_id, None))
        stop_z = self._z_hold_active and (self._z_owner_id in (client_id, None))
        if stop_xy or stop_z:
            await self._cancel_jog_and_stop(stop_xy, stop_z, f"WebSocket 客户端 #{client_id} 断开")
        if self._control_lock_owner == client_id:
            self._control_lock_owner = None
            self._append_log("SYS", f"持控终端 #{client_id} 已断开，控制锁自动释放")
        self._fire_broadcast(self._build_status_payload(as_ws=True))

    def _append_log(self, category: str, text: str) -> None:
        self._log_ring.append(
            {
                "ts": int(time.time() * 1000),
                "cat": category,
                "text": text,
            }
        )

    def _on_job_update(self, snap: Dict[str, Any]) -> None:
        self._fire_broadcast(snap)
        state = snap.get("state", "")
        if state in ("DONE", "ABORTED", "ERROR", "PAUSED"):
            self._append_log("JOB", f"[{state}] {snap.get('message', '')}")

    def _on_stm32_telemetry(self, tel: TelemetryMessage) -> None:
        ts = _now_ms()
        key = (tel.en, tel.org, tel.xh, tel.yh, tel.shape, tel.state, tel.zs)
        changed = key != self._last_tel_key
        if not changed and (ts - self._last_tel_ws_ms) < WS_TEL_MIN_INTERVAL_MS:
            return
        self._last_tel_ws_ms = ts
        self._last_tel_key = key
        self._fire_broadcast(tel.to_ws_dict())

    def _on_stm32_event(self, evt: EventMessage) -> None:
        self._append_log("EVT", f"{evt.event_code} {evt.detail}".strip())
        self._fire_broadcast(
            {"type": "evt", "code": evt.event_code, "detail": evt.detail, "ts": _now_ms()}
        )
        if evt.event_code == "BOOT":
            self._fire_broadcast(self._build_status_payload(as_ws=True))

    def _on_stm32_ack(self, ack: AckMessage) -> None:
        if ack.cmd != "PING":
            self._append_log("ACK", f"#{ack.seq} {ack.cmd} {ack.extra}".strip())
        self._fire_broadcast({"type": "ack", "seq": ack.seq, "cmd": ack.cmd, "extra": ack.extra})
        if ack.cmd in ("VER", "INFO"):
            self._fire_broadcast(self._build_status_payload(as_ws=True))

    def _on_stm32_nak(self, nak: NakMessage) -> None:
        self._append_log("NAK", f"#{nak.seq} {nak.cmd} ({nak_err_to_str(nak.err_code)}) {nak.reason}".strip())
        self._fire_broadcast(
            {
                "type": "nak",
                "seq": nak.seq,
                "cmd": nak.cmd,
                "err_code": nak.err_code,
                "err": nak_err_to_str(nak.err_code),
                "reason": nak.reason,
                "ts": _now_ms(),
            }
        )

    def _on_stm32_bl_ready(self, evt: OtaCtrlEvent) -> None:
        self._append_log("OTA", f"检测到 STM32 Bootloader 救砖态 ({evt.raw})")
        self._fire_broadcast(self._build_status_payload(as_ws=True))
        self._push_ota_event("BL_READY", 0, 0, 0, 0.0, f"检测到 STM32 Bootloader 救砖态 ({evt.raw})")

    def _on_ble_conn_change(self, connected: bool, err_msg: str) -> None:
        if not connected:
            self._xy_hold_active = False
            self._z_hold_active = False
            self._xy_owner_id = None
            self._z_owner_id = None
            self.job_runner.emergency_abort("BLE 网关断开连接，路径任务已强制中止")
            self._append_log("SYS", f"BLE 断开: {err_msg or '等待自动重连'}")
        else:
            self._append_log("SYS", f"BLE 已连接: {self.link.peer_name} ({self.link.peer_address}), MTU={self.link.ble_mtu}")
        self._fire_broadcast(self._build_status_payload(as_ws=True))

    def _push_ota_event(
        self, stage: str, percent: int, sent: int, total: int, kbps: float, msg: str, err_code: int = 0
    ) -> None:
        payload = {
            "type": "ota",
            "stage": stage,
            "percent": percent,
            "sent": sent,
            "total": total,
            "kbps": round(kbps, 1),
            "msg": msg,
            "err_code": err_code,
        }
        self._ota_state = {k: v for k, v in payload.items() if k != "type"}
        if stage not in ("BLE_UPLOAD", "DATA"):
            self._append_log("OTA", f"[{stage}] {msg}")
        self._fire_broadcast(payload)

    def _build_lan_summary(self, host_info: Dict[str, Any]) -> Dict[str, Any]:
        port = self.bound_port
        lan_ips: List[str] = list(host_info.get("lan_ips") or [host_info.get("ip", "127.0.0.1")])
        urls = [f"http://{ip}:{port}" for ip in lan_ips]
        mdns_url = f"http://{self.config.mdns_host}:{port}"
        clients = [
            {
                "id": c.client_id,
                "ip": c.remote_ip,
                "label": c.label,
                "readonly": c.readonly,
                "is_controller": (self._control_lock_owner == c.client_id),
                "connected_at": c.connected_at,
            }
            for c in self._ws_clients.values()
        ]
        return {
            "primary_url": urls[0] if urls else mdns_url,
            "urls": urls,
            "mdns_url": mdns_url,
            "port": port,
            "client_count": len(clients),
            "clients": clients,
            "control_lock_owner": self._control_lock_owner,
        }

    def _build_status_payload(self, as_ws: bool) -> dict:
        host_info = get_host_system_info(self._start_mono)
        host_info["fw"] = __version__
        host_info["mdns"] = self.config.mdns_host
        host_info["ble_connected"] = self.link.is_ble_connected
        host_info["ble_name"] = self.link.peer_name
        host_info["ble_address"] = self.link.peer_address
        host_info["ble_target_name"] = self.link.target_name
        host_info["ble_target_address"] = self.link.target_address
        host_info["ble_mtu"] = self.link.ble_mtu
        host_info["ble_error"] = self.link.ble_error
        host_info["rdk_bt_name"] = self.config.rdk_bt_name

        stm32_obj: Dict[str, Any] = {
            "status": self.link.get_stm32_status_str(STM32_OFFLINE_TIMEOUT_MS),
            "rescue": self.link.is_rescue_mode(),
            "ver": self.link.stm32_ver,
            "info": self.link.stm32_info,
            "bl_info": self.link.get_bl_info(),
        }

        ota_snap = dict(self._ota_state)
        ota_snap["busy"] = self.link.is_ota_busy()

        out: Dict[str, Any] = {
            "host": host_info,
            "stm32": stm32_obj,
            "ota": ota_snap,
            "lan": self._build_lan_summary(host_info),
            "metrics": self.link.get_link_metrics(),
            "job": self.job_runner.snapshot(),
        }
        if as_ws:
            out["type"] = "status"
        return out

    # ==================== HTTP / WebSocket 路由 ====================

    async def _handle_tcp_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_hdr = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except Exception:
            writer.close()
            return

        if len(raw_hdr) > 16384:
            await self._write_http_json(writer, 431, {"ok": False, "error": "请求头过大"})
            writer.close()
            return

        lines = raw_hdr.decode("latin-1").split("\r\n")
        if not lines or len(lines[0].split(" ")) < 3:
            writer.close()
            return

        method, target, _ = lines[0].split(" ", 2)
        headers: Dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        parsed = urlsplit(target)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/ws" and headers.get("upgrade", "").lower() == "websocket":
            await self._handle_websocket(reader, writer, headers)
            return

        try:
            await self._route_http(method.upper(), path, query, headers, reader, writer)
        except Exception as exc:
            log.exception("HTTP 请求处理异常 (%s %s)", method, path)
            try:
                await self._write_http_json(writer, 500, {"ok": False, "error": str(exc)})
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _write_http_raw(
        self,
        writer: asyncio.StreamWriter,
        status_code: int,
        content_type: str,
        body: bytes,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        reasons = {
            200: "OK",
            202: "Accepted",
            400: "Bad Request",
            403: "Forbidden",
            404: "Not Found",
            409: "Conflict",
            431: "Request Header Fields Too Large",
            500: "Internal Server Error",
        }
        hdrs = [
            f"HTTP/1.1 {status_code} {reasons.get(status_code, 'OK')}",
            f"Content-Type: {content_type}",
            f"Content-Length: {len(body)}",
            "Connection: close",
        ]
        if extra_headers:
            for k, v in extra_headers.items():
                hdrs.append(f"{k}: {v}")
        writer.write(("\r\n".join(hdrs) + "\r\n\r\n").encode("ascii") + body)
        await writer.drain()

    async def _write_http_json(self, writer: asyncio.StreamWriter, status_code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        await self._write_http_raw(
            writer,
            status_code,
            "application/json; charset=utf-8",
            body,
            {"Cache-Control": "no-store"},
        )

    async def _read_http_body(
        self, reader: asyncio.StreamReader, headers: Dict[str, str], max_bytes: int
    ) -> Optional[bytes]:
        try:
            clen = int(headers.get("content-length", "0"))
        except ValueError:
            return None
        if clen < 0 or clen > max_bytes:
            return None
        if clen == 0:
            return b""
        return await asyncio.wait_for(reader.readexactly(clen), timeout=60.0)

    async def _route_http(
        self,
        method: str,
        path: str,
        query: Dict[str, list[str]],
        headers: Dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if method == "GET" and path == "/":
            if "gzip" in headers.get("accept-encoding", ""):
                await self._write_http_raw(
                    writer,
                    200,
                    "text/html; charset=utf-8",
                    self._html_gz,
                    {"Content-Encoding": "gzip", "Cache-Control": "no-cache"},
                )
            else:
                await self._write_http_raw(
                    writer,
                    200,
                    "text/html; charset=utf-8",
                    self._html_raw,
                    {"Cache-Control": "no-cache"},
                )
            return

        if method == "GET" and path == "/api/info":
            await self._write_http_json(writer, 200, self._build_status_payload(as_ws=False))
            return

        if method == "GET" and path == "/api/ble/scan":
            try:
                timeout_s = float(query.get("timeout", ["3.5"])[0])
                timeout_s = max(1.0, min(10.0, timeout_s))
                devices = await self.link.scan_devices(timeout_s=timeout_s)
                await self._write_http_json(
                    writer,
                    200,
                    {
                        "ok": True,
                        "devices": [d.to_dict() for d in devices],
                        "target_name": self.link.target_name,
                        "target_address": self.link.target_address,
                    },
                )
            except Exception as exc:
                await self._write_http_json(writer, 500, {"ok": False, "error": str(exc)})
            return

        if method == "POST" and path == "/api/ble":
            body = await self._read_http_body(reader, headers, 2048)
            if body is None:
                await self._write_http_json(writer, 400, {"ok": False, "error": "请求体非法"})
                return
            try:
                data = json.loads(body.decode("utf-8"))
                name = str(data.get("device_name", self.config.ble_device_name)).strip() or DEFAULT_BLE_DEVICE_NAME
                addr = str(data.get("address", "")).strip()
                rdk_bt = str(data.get("rdk_bt_name", self.config.rdk_bt_name)).strip()
                self.config.ble_device_name = name
                self.config.ble_address = addr
                self.config.rdk_bt_name = rdk_bt
                self.config.save(self.config_path)
                await self.link.reconfigure(name, addr)
                self._fire_broadcast(self._build_status_payload(as_ws=True))
                await self._write_http_json(
                    writer,
                    200,
                    {
                        "ok": True,
                        "device_name": name,
                        "address": addr,
                        "rdk_bt_name": rdk_bt,
                        "msg": f"已保存并切换 BLE 目标: {name} ({addr or '自动扫描'})",
                    },
                )
            except Exception as exc:
                await self._write_http_json(writer, 400, {"ok": False, "error": str(exc)})
            return

        if method == "POST" and path == "/api/ota/stm32":
            await self._handle_post_ota_stm32(query, headers, reader, writer)
            return

        if method == "POST" and path == "/api/ota/rescue":
            await self._handle_post_ota_rescue(headers, reader, writer)
            return

        if method == "POST" and path == "/api/ota/abort":
            ok, msg = await self.link.abort_ota()
            await self._write_http_json(writer, 200, {"ok": ok, "msg": msg})
            return

        # ==================== 局域网部署信息、二维码与日志接口 ====================

        if method == "GET" and path == "/api/lan":
            status_obj = self._build_status_payload(as_ws=False)
            await self._write_http_json(
                writer,
                200,
                {
                    "ok": True,
                    "lan": status_obj["lan"],
                    "host": status_obj["host"],
                    "metrics": status_obj["metrics"],
                },
            )
            return

        if method == "GET" and path == "/api/lan/qr.svg":
            host_info = get_host_system_info(self._start_mono)
            lan = self._build_lan_summary(host_info)
            req_url = str(query.get("url", [""])[0]).strip()
            if not req_url or len(req_url) > 100 or not req_url.startswith(("http://", "https://")):
                req_url = lan["primary_url"]
            try:
                svg = render_qr_svg(req_url)
                await self._write_http_raw(
                    writer,
                    200,
                    "image/svg+xml; charset=utf-8",
                    svg.encode("utf-8"),
                    {"Cache-Control": "no-store"},
                )
            except ValueError as exc:
                await self._write_http_json(writer, 400, {"ok": False, "error": str(exc)})
            return

        if method == "GET" and path == "/api/logs":
            await self._write_http_json(writer, 200, {"ok": True, "logs": list(self._log_ring)})
            return

        # ==================== 常用坐标书签 CRUD 与导入导出 ====================

        if method == "GET" and path == "/api/presets":
            await self._write_http_json(writer, 200, {"ok": True, "presets": self.preset_store.list_all()})
            return

        if method == "POST" and path == "/api/presets":
            body = await self._read_http_body(reader, headers, 8192)
            if body is None:
                await self._write_http_json(writer, 400, {"ok": False, "error": "请求体非法"})
                return
            try:
                data = json.loads(body.decode("utf-8"))
                saved = self.preset_store.upsert(data)
                all_items = self.preset_store.list_all()
                self._fire_broadcast({"type": "presets", "presets": all_items})
                await self._write_http_json(writer, 200, {"ok": True, "preset": saved.to_dict(), "presets": all_items})
            except Exception as exc:
                await self._write_http_json(writer, 400, {"ok": False, "error": str(exc)})
            return

        if method == "DELETE" and path == "/api/presets":
            pid = str(query.get("id", [""])[0]).strip()
            if not pid:
                await self._write_http_json(writer, 400, {"ok": False, "error": "缺少书签 id 参数"})
                return
            removed = self.preset_store.delete(pid)
            if not removed:
                await self._write_http_json(writer, 404, {"ok": False, "error": f"未找到书签: {pid}"})
                return
            all_items = self.preset_store.list_all()
            self._fire_broadcast({"type": "presets", "presets": all_items})
            await self._write_http_json(writer, 200, {"ok": True, "presets": all_items})
            return

        if method == "POST" and path == "/api/presets/import":
            body = await self._read_http_body(reader, headers, 65536)
            if body is None:
                await self._write_http_json(writer, 400, {"ok": False, "error": "请求体非法"})
                return
            try:
                data = json.loads(body.decode("utf-8"))
                items = data.get("presets", data) if isinstance(data, dict) else data
                replace = bool(data.get("replace", False)) if isinstance(data, dict) else False
                all_items = self.preset_store.import_items(items, replace=replace)
                self._fire_broadcast({"type": "presets", "presets": all_items})
                await self._write_http_json(writer, 200, {"ok": True, "presets": all_items})
            except Exception as exc:
                await self._write_http_json(writer, 400, {"ok": False, "error": str(exc)})
            return

        # ==================== 路径规划 / G-Code 批处理与外框巡边接口 ====================

        if method == "GET" and path == "/api/job":
            await self._write_http_json(
                writer,
                200,
                {
                    "ok": True,
                    "job": self.job_runner.snapshot(),
                    "templates": BUILTIN_JOB_TEMPLATES,
                },
            )
            return

        if method == "POST" and path == "/api/job/preview":
            body = await self._read_http_body(reader, headers, 131072)
            if body is None:
                await self._write_http_json(writer, 400, {"ok": False, "error": "请求体过大或非法"})
                return
            try:
                data = json.loads(body.decode("utf-8"))
                parsed = self._parse_job_request(data)
                await self._write_http_json(writer, 200, parsed.to_dict())
            except Exception as exc:
                await self._write_http_json(writer, 400, {"ok": False, "error": str(exc)})
            return

        if method == "POST" and path == "/api/job/start":
            body = await self._read_http_body(reader, headers, 131072)
            if body is None:
                await self._write_http_json(writer, 400, {"ok": False, "error": "请求体过大或非法"})
                return
            try:
                data = json.loads(body.decode("utf-8"))
                if not self._check_http_control_allowed(data):
                    await self._write_http_json(
                        writer,
                        403,
                        {"ok": False, "error": f"当前控制权已被终端 #{self._control_lock_owner} 锁定"},
                    )
                    return
                parsed = self._parse_job_request(data)
                if not parsed.ok:
                    await self._write_http_json(
                        writer, 400, {"ok": False, "error": "; ".join(parsed.errors), "preview": parsed.to_dict()}
                    )
                    return
                await self._cancel_jog_and_stop(True, True, "启动路径任务")
                name = str(data.get("name", "自定义路径任务")).strip() or "自定义路径任务"
                await self.job_runner.start_job(parsed, name=name)
                self._append_log("JOB", f"启动路径任务: {name}（{len(parsed.steps)} 步，{parsed.total_distance_mm:.1f} mm）")
                await self._write_http_json(writer, 202, {"ok": True, "job": self.job_runner.snapshot()})
            except Exception as exc:
                await self._write_http_json(writer, 400, {"ok": False, "error": str(exc)})
            return

        if method == "POST" and path == "/api/job/frame":
            body = await self._read_http_body(reader, headers, 131072)
            if body is None:
                await self._write_http_json(writer, 400, {"ok": False, "error": "请求体非法"})
                return
            try:
                data = json.loads(body.decode("utf-8"))
                if not self._check_http_control_allowed(data):
                    await self._write_http_json(
                        writer,
                        403,
                        {"ok": False, "error": f"当前控制权已被终端 #{self._control_lock_owner} 锁定"},
                    )
                    return
                rpm = int(data.get("rpm", 60))
                bbox = data.get("bbox")
                if not isinstance(bbox, dict):
                    parsed = self._parse_job_request(data)
                    if not parsed.ok or not parsed.bbox:
                        raise ValueError("无法计算外框包围盒，请先输入有效路径坐标")
                    bbox = parsed.bbox
                frame_job = build_framing_job(bbox, rpm=rpm)
                await self._cancel_jog_and_stop(True, True, "启动外框巡边")
                await self.job_runner.start_job(
                    frame_job,
                    name=f"外框巡边 [{bbox['min_x']:.0f}..{bbox['max_x']:.0f}]×[{bbox['min_y']:.0f}..{bbox['max_y']:.0f}]",
                )
                self._append_log("JOB", f"启动外框巡边: {bbox}")
                await self._write_http_json(writer, 202, {"ok": True, "job": self.job_runner.snapshot()})
            except Exception as exc:
                await self._write_http_json(writer, 400, {"ok": False, "error": str(exc)})
            return

        if method == "POST" and path == "/api/job/pause":
            ok = self.job_runner.pause()
            await self._write_http_json(writer, 200, {"ok": ok, "job": self.job_runner.snapshot()})
            return

        if method == "POST" and path == "/api/job/resume":
            ok = self.job_runner.resume()
            await self._write_http_json(writer, 200, {"ok": ok, "job": self.job_runner.snapshot()})
            return

        if method == "POST" and path == "/api/job/stop":
            ok = await self.job_runner.abort("用户中止路径任务", send_stop=True)
            await self._write_http_json(writer, 200, {"ok": ok, "job": self.job_runner.snapshot()})
            return

        await self._write_http_json(writer, 404, {"ok": False, "error": f"未知路径: {path}"})

    def _parse_job_request(self, data: Dict[str, Any]):
        if not isinstance(data, dict):
            raise ValueError("请求体必须为 JSON 对象")
        default_rpm = int(data.get("default_rpm", 80))
        tel = self.link.get_telemetry()
        sx = tel.x if tel is not None else 0.0
        sy = tel.y if tel is not None else 0.0
        if "waypoints" in data and isinstance(data["waypoints"], list):
            return parse_waypoints(data["waypoints"], default_rpm=default_rpm, start_x=sx, start_y=sy)
        gcode = str(data.get("gcode", ""))
        return parse_gcode_or_script(gcode, default_rpm=default_rpm, start_x=sx, start_y=sy)

    def _check_http_control_allowed(self, data: Dict[str, Any]) -> bool:
        if self._control_lock_owner is None:
            return True
        cid = data.get("client_id")
        if cid is None:
            return False
        try:
            return int(cid) == self._control_lock_owner
        except (TypeError, ValueError):
            return False

    async def _handle_post_ota_stm32(
        self,
        query: Dict[str, list[str]],
        headers: Dict[str, str],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self.link.is_ota_busy():
            await self._write_http_json(writer, 409, {"ok": False, "error": "已有 STM32 BLE OTA 或救砖任务运行中"})
            return
        if not self.link.is_ble_connected:
            await self._write_http_json(writer, 400, {"ok": False, "error": "BLE 未连接 ESP32 网关，无法升级"})
            return

        try:
            uart_baud = int(query.get("baud", [str(self.config.ota_uart_baud)])[0])
            if uart_baud not in SUPPORTED_OTA_UART_BAUDRATES:
                raise ValueError("不支持的 STM32 UART2 OTA 波特率（支持 115200/230400/460800/921600）")
            fw_ver = int(query.get("ver", ["0x00020100"])[0], 0)
            content_len = int(headers.get("content-length", "0"))
        except ValueError as exc:
            await self._write_http_json(writer, 400, {"ok": False, "error": str(exc)})
            return

        if not (OTA_APP_MIN_SIZE <= content_len <= OTA_APP_MAX_SIZE):
            await self._write_http_json(
                writer,
                400,
                {"ok": False, "error": f"固件大小 {content_len} B 超出合法范围 [{OTA_APP_MIN_SIZE}..{OTA_APP_MAX_SIZE} B]"},
            )
            return

        await self._cancel_jog_and_stop(True, True, "启动 STM32 BLE OTA")
        self.job_runner.emergency_abort("启动 STM32 OTA，已自动中止路径任务")
        self.link.set_ota_busy(True)
        self._fire_broadcast(self._build_status_payload(as_ws=True))
        self._push_ota_event("BLE_START", 0, 0, content_len, 0.0, "正在接收并校验固件...")

        try:
            bin_data = await asyncio.wait_for(reader.readexactly(content_len), timeout=60.0)
        except Exception as exc:
            self.link.set_ota_busy(False)
            self._push_ota_event("ERROR", 0, 0, content_len, 0.0, f"HTTP 上传中断: {exc}")
            await self._write_http_json(writer, 400, {"ok": False, "error": f"上传中断: {exc}"})
            return

        valid, msp, rst, err_msg = validate_stm32_image_header(bin_data[:8], len(bin_data))
        if not valid:
            self.link.set_ota_busy(False)
            self._push_ota_event("ERROR", 0, 0, content_len, 0.0, err_msg)
            self._fire_broadcast(self._build_status_payload(as_ws=True))
            await self._write_http_json(writer, 400, {"ok": False, "error": err_msg})
            return

        crc32 = ota_crc32(bin_data)
        try:
            (Path(tempfile.gettempdir()) / "mt_laser_ble_ota.bin").write_bytes(bin_data)
        except OSError:
            pass

        async def _run_ota() -> None:
            try:
                def on_stage(stage: str, msg: str) -> None:
                    pct = 100 if stage in ("VERIFY", "REBOOT", "WAIT_BOOT", "DONE") else (
                        50 if stage in ("STAGING_VERIFY", "STAGED", "ENTER", "HANDSHAKE", "BAUD", "ERASE") else 0
                    )
                    self._push_ota_event(stage, pct, 0, len(bin_data), 0.0, msg)

                def on_progress(phase: str, sent: int, total: int, kbps: float) -> None:
                    ts = _now_ms()
                    if sent < total and (ts - self._last_ota_ws_ms) < 120:
                        return
                    self._last_ota_ws_ms = ts
                    raw_pct = int(sent * 100 / total) if total else 0
                    if phase == "BLE_UPLOAD":
                        # 进度条前半段 0..50% 显示 BLE 暂存，后半段 50..100% 显示 UART2 烧录 STM32
                        bar_pct = raw_pct // 2
                        self._push_ota_event(
                            "BLE_UPLOAD",
                            bar_pct,
                            sent,
                            total,
                            kbps,
                            f"BLE 暂存至 ESP32 {raw_pct}% ({sent}/{total} B, {kbps:.1f} KB/s)",
                        )
                    else:
                        bar_pct = 50 + (raw_pct // 2)
                        self._push_ota_event(
                            "DATA",
                            bar_pct,
                            sent,
                            total,
                            kbps,
                            f"ESP32 串口烧录 STM32 {raw_pct}% ({sent}/{total} B, {kbps:.1f} KB/s)",
                        )

                res = await self.link.ota_upgrade(
                    bin_data=bin_data,
                    fw_version=fw_ver,
                    uart_baud=uart_baud,
                    stage_cb=on_stage,
                    progress_cb=on_progress,
                )
                if not res.ok:
                    self._push_ota_event(
                        "ERROR",
                        int(self._ota_state.get("percent", 0)),
                        int(self._ota_state.get("sent", 0)),
                        len(bin_data),
                        0.0,
                        res.error or "BLE OTA 失败",
                    )
                else:
                    if self.link.is_ble_connected:
                        await self.link.cmd_ver()
                        await self.link.cmd_info()
            finally:
                self.link.set_ota_busy(False)
                self._fire_broadcast(self._build_status_payload(as_ws=True))

        self._ota_task = asyncio.create_task(_run_ota(), name="stm32_ble_ota")
        await self._write_http_json(
            writer,
            202,
            {
                "ok": True,
                "size": len(bin_data),
                "uart_baud": uart_baud,
                "crc32": f"0x{crc32:08X}",
                "msp": f"0x{msp:08X}",
                "reset_handler": f"0x{rst:08X}",
            },
        )

    async def _handle_post_ota_rescue(
        self, headers: Dict[str, str], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if self.link.is_ota_busy():
            await self._write_http_json(writer, 409, {"ok": False, "error": "已有 OTA 或救砖任务运行中"})
            return
        if not self.link.is_ble_connected:
            await self._write_http_json(writer, 400, {"ok": False, "error": "BLE 未连接"})
            return

        duration_ms = 6000
        body = await self._read_http_body(reader, headers, 512)
        if body:
            try:
                data = json.loads(body.decode("utf-8"))
                duration_ms = max(1000, min(15000, int(data.get("duration_ms", 6000))))
            except Exception:
                pass

        async def _run_rescue() -> None:
            self._push_ota_event("RESCUE", 0, 0, 0, 0.0, f"ESP32 正在 250ms 窗口截停救砖（{duration_ms}ms），请给 STM32 重新上电/复位...")
            ok, msg, _ = await self.link.rescue_sync(duration_ms=duration_ms)
            self._push_ota_event("RESCUE_OK" if ok else "RESCUE_TIMEOUT", 0, 0, 0, 0.0, msg)
            self._fire_broadcast(self._build_status_payload(as_ws=True))

        self._ota_task = asyncio.create_task(_run_rescue(), name="stm32_ble_rescue")
        await self._write_http_json(writer, 202, {"ok": True, "duration_ms": duration_ms})

    # ==================== RFC 6455 WebSocket 会话 ====================

    async def _handle_websocket(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        headers: Dict[str, str],
    ) -> None:
        ws_key = headers.get("sec-websocket-key", "")
        if not ws_key:
            writer.close()
            return
        accept = base64.b64encode(hashlib.sha1((ws_key + WS_MAGIC_GUID).encode("ascii")).digest()).decode("ascii")
        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
        ).encode("ascii")
        writer.write(resp)
        await writer.drain()

        cid = self._next_client_id
        self._next_client_id += 1
        peer = writer.get_extra_info("peername")
        remote_ip = str(peer[0]) if isinstance(peer, (tuple, list)) and peer else ""
        label = _guess_client_label(headers.get("user-agent", ""), remote_ip)
        cli = _WsClient(
            client_id=cid,
            writer=writer,
            remote_ip=remote_ip,
            label=label,
            connected_at=int(time.time()),
        )
        self._ws_clients[cid] = cli

        try:
            await self._send_ws_json(
                cli,
                {
                    "type": "hello",
                    "client_id": cid,
                    "remote_ip": remote_ip,
                    "label": label,
                },
            )
            await self._send_ws_json(cli, self._build_status_payload(as_ws=True))
            tel = self.link.get_telemetry()
            if tel is not None:
                await self._send_ws_json(cli, tel.to_ws_dict())
            await self._send_ws_json(cli, {"type": "presets", "presets": self.preset_store.list_all()})
            # 通知其他终端在线人数刷新
            if len(self._ws_clients) > 1:
                self._fire_broadcast(self._build_status_payload(as_ws=True))

            while True:
                hdr2 = await reader.readexactly(2)
                opcode = hdr2[0] & 0x0F
                masked = bool(hdr2[1] & 0x80)
                plen = hdr2[1] & 0x7F
                if plen == 126:
                    (plen,) = struct.unpack("!H", await reader.readexactly(2))
                elif plen == 127:
                    (plen,) = struct.unpack("!Q", await reader.readexactly(8))
                if plen > 4096:
                    break
                mask = await reader.readexactly(4) if masked else b""
                payload = await reader.readexactly(plen) if plen > 0 else b""
                if masked and payload:
                    payload = bytes(payload[i] ^ mask[i & 3] for i in range(len(payload)))

                if opcode == 0x8:
                    break
                if opcode == 0x9:
                    async with cli.send_lock:
                        cli.writer.write(_encode_ws_frame(0xA, payload))
                        await cli.writer.drain()
                    continue
                if opcode == 0x1:
                    await self._handle_ws_command(cli, payload.decode("utf-8", errors="ignore"))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self._ws_clients.pop(cid, None)
            await self._on_ws_client_disconnected(cid)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _handle_ws_command(self, cli: _WsClient, text: str) -> None:
        try:
            obj = json.loads(text)
            if not isinstance(obj, dict):
                return
        except json.JSONDecodeError:
            await self._send_ws_json(cli, {"type": "error", "code": "BAD_JSON", "msg": "JSON 格式错误"})
            return

        op = str(obj.get("op", "")).upper()
        if not op:
            return

        # 多端协同与控制权管理指令（不受只读/锁定拦截）
        if op == "SET_CLIENT_META":
            if "label" in obj:
                lbl = str(obj.get("label", "")).strip()[:32]
                if lbl:
                    cli.label = lbl
            if "readonly" in obj:
                cli.readonly = bool(obj.get("readonly"))
                if cli.readonly and self._control_lock_owner == cli.client_id:
                    self._control_lock_owner = None
            self._fire_broadcast(self._build_status_payload(as_ws=True))
            return

        if op == "CLAIM_CONTROL":
            force = bool(obj.get("force", False))
            if self._control_lock_owner in (None, cli.client_id) or force:
                cli.readonly = False
                self._control_lock_owner = cli.client_id
                self._append_log("SYS", f"终端 #{cli.client_id} ({cli.label} {cli.remote_ip}) 已锁定运动控制权")
                self._fire_broadcast(self._build_status_payload(as_ws=True))
            else:
                await self._send_ws_json(
                    cli,
                    {
                        "type": "error",
                        "code": "CONTROL_LOCKED",
                        "msg": f"控制权正由终端 #{self._control_lock_owner} 持有（可勾选强行接管）",
                    },
                )
            return

        if op == "RELEASE_CONTROL":
            if self._control_lock_owner is not None:
                self._append_log("SYS", f"终端 #{cli.client_id} 释放了控制锁，恢复开放共享")
                self._control_lock_owner = None
                self._fire_broadcast(self._build_status_payload(as_ws=True))
            return

        # 急停 ESTOP 永久最高优先级放行（不受控制锁、只读模式、路径任务或 OTA 状态限制）
        if op == "ESTOP":
            self._xy_hold_active = False
            self._z_hold_active = False
            self._xy_owner_id = None
            self._z_owner_id = None
            self.job_runner.emergency_abort(f"终端 #{cli.client_id} 触发 ESTOP 急停")
            rep = await self.link.cmd_estop()
            if not rep.ok:
                await self._send_ws_json(cli, {"type": "error", "code": "ESTOP_FAIL", "msg": rep.error})
            return

        if self.link.is_ota_busy():
            await self._send_ws_json(cli, {"type": "error", "code": "OTA_BUSY", "msg": "OTA 进行中，运动控制已锁定"})
            return

        # 只读查询指令不受控制锁限制
        readonly_safe_ops = {"PING", "VER", "INFO", "TEL"}
        if op not in readonly_safe_ops:
            if cli.readonly:
                await self._send_ws_json(
                    cli, {"type": "error", "code": "READONLY", "msg": "当前终端处于只读观察模式，已拦截控制指令（ESTOP 仍可用）"}
                )
                return
            if self._control_lock_owner is not None and self._control_lock_owner != cli.client_id:
                await self._send_ws_json(
                    cli,
                    {
                        "type": "error",
                        "code": "CONTROL_LOCKED",
                        "msg": f"控制权已被终端 #{self._control_lock_owner} 锁定，仅持控端可操作（ESTOP 仍全局可用）",
                    },
                )
                return

        if op == "STOP":
            self._xy_hold_active = False
            self._z_hold_active = False
            if self.job_runner.is_running:
                await self.job_runner.abort("收到 STOP 指令，路径任务已停止", send_stop=False)
            rep = await self.link.cmd_stop()
            if not rep.ok:
                await self._send_ws_json(
                    cli, {"type": "error", "code": "CMD_FAIL", "msg": rep.error or rep.reason or "执行失败"}
                )
            return

        if self.job_runner.is_running and op in (
            "HOLD", "HOLD_VEC", "Z_HOLD", "GOTO", "STEP", "GOTO_PRESET", "DEMO", "XY_ZERO", "SET_ZERO", "Z_ZERO"
        ):
            await self._send_ws_json(
                cli,
                {"type": "error", "code": "JOB_RUNNING", "msg": "路径批处理任务运行中，请先暂停/中止任务后再手动操作"},
            )
            return

        try:
            if op == "HOLD":
                d = str(obj.get("dir", "")).upper()
                if d in ("STOP", "0"):
                    self._xy_hold_active = False
                    self._xy_owner_id = None
                    await self.link.cmd_hold_stop()
                else:
                    rpm = int(obj.get("rpm", 0))
                    await self.link.cmd_hold_dir(d, rpm)
                    self._xy_hold_active = True
                    self._xy_hold_last_ms = _now_ms()
                    self._xy_owner_id = cli.client_id
                return

            if op == "HOLD_VEC":
                ux = float(obj.get("ux", 0.0))
                uy = float(obj.get("uy", 0.0))
                rpm = int(obj.get("rpm", 0))
                await self.link.cmd_hold_vec(ux, uy, rpm)
                self._xy_hold_active = True
                self._xy_hold_last_ms = _now_ms()
                self._xy_owner_id = cli.client_id
                return

            if op == "Z_HOLD":
                d = str(obj.get("dir", "")).upper()
                if d in ("STOP", "0"):
                    self._z_hold_active = False
                    self._z_owner_id = None
                    await self.link.cmd_z_hold_stop()
                else:
                    rpm = int(obj.get("rpm", 0))
                    await self.link.cmd_z_hold(d, rpm)
                    self._z_hold_active = True
                    self._z_hold_last_ms = _now_ms()
                    self._z_owner_id = cli.client_id
                return

            rep = None
            if op == "PING":
                rep = await self.link.cmd_ping()
            elif op == "VER":
                rep = await self.link.cmd_ver()
            elif op == "INFO":
                rep = await self.link.cmd_info()
            elif op == "EN":
                rep = await self.link.cmd_enable(str(obj.get("mode", "1")))
            elif op == "TEL":
                rep = await self.link.cmd_tel(str(obj.get("mode", "NOW")))
            elif op == "Z_ZERO":
                rep = await self.link.cmd_z_zero()
            elif op == "XY_ZERO":
                rep = await self.link.cmd_xy_zero()
            elif op == "SET_ZERO":
                rep = await self.link.cmd_set_zero(str(obj.get("mode", "XY")))
            elif op == "GOTO":
                rep = await self.link.cmd_goto(
                    float(obj.get("x", 0.0)), float(obj.get("y", 0.0)), int(obj.get("rpm", 0))
                )
            elif op == "STEP":
                rep = await self.link.cmd_step(
                    float(obj.get("dx", 0.0)), float(obj.get("dy", 0.0)), int(obj.get("rpm", 0))
                )
            elif op == "GOTO_PRESET":
                rep = await self.link.cmd_goto_preset(str(obj.get("preset", "CENTER")))
            elif op == "SHAPE":
                rep = await self.link.cmd_shape(int(obj.get("shape", 0)))
            elif op == "DEMO":
                action = str(obj.get("action", "STOP")).upper()
                if action == "START":
                    sh = obj.get("shape")
                    rep = await self.link.cmd_demo_start(int(sh) if sh is not None else None)
                else:
                    rep = await self.link.cmd_demo_stop()
            elif op == "RAW":
                raw_cmd = str(obj.get("cmd", "")).strip()
                if not raw_cmd:
                    return
                rep = await self.link.send_cmd_sync(raw_cmd)
            else:
                await self._send_ws_json(cli, {"type": "error", "code": "UNKNOWN_OP", "msg": f"未知指令: {op}"})
                return

            if rep is not None and not rep.ok:
                await self._send_ws_json(
                    cli, {"type": "error", "code": "CMD_FAIL", "msg": rep.error or rep.reason or "执行失败"}
                )
        except Exception as exc:
            await self._send_ws_json(cli, {"type": "error", "code": "BAD_ARG", "msg": str(exc)})
