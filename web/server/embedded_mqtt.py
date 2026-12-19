"""MT-Laser 零依赖纯 Python asyncio MQTT v3.1.1 Broker（用于无外部 Mosquitto 时的本地应急局域网全栈）。

支持特性：
  - MQTT v3.1.1 CONNECT / CONNACK / PUBLISH(QoS 0/1) / PUBACK / SUBSCRIBE / SUBACK /
    UNSUBSCRIBE / UNSUBACK / PINGREQ / PINGRESP / DISCONNECT；
  - 可选用户名/密码认证（credentials 字典），认证失败返回 0x05 Not Authorized；
  - Will / LWT 遗嘱消息：客户端非正常断连或 Keepalive 超时（1.5x）自动发布 LWT；
  - Retain 保留消息与 `+` / `#` 通配符路由；
  - 同 client_id 重复连接自动替换旧会话，确保设备重连干净无僵尸连接。
"""
from __future__ import annotations

import asyncio
import struct
from typing import Any


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n > 0:
            b |= 0x80
        out.append(b)
        if n == 0:
            break
    return bytes(out)


async def _read_varint(reader: asyncio.StreamReader, timeout: float | None = None) -> int:
    mult = 1
    val = 0
    for _ in range(4):
        raw = await (asyncio.wait_for(reader.readexactly(1), timeout=timeout) if timeout else reader.readexactly(1))
        b = raw[0]
        val += (b & 0x7F) * mult
        if (b & 0x80) == 0:
            return val
        mult *= 128
    raise ValueError("Invalid MQTT Remaining Length")


def _read_utf8(buf: bytes, pos: int) -> tuple[str, int]:
    if pos + 2 > len(buf):
        raise ValueError("Truncated UTF-8 length")
    ln = struct.unpack_from("!H", buf, pos)[0]
    pos += 2
    if pos + ln > len(buf):
        raise ValueError("Truncated UTF-8 payload")
    return buf[pos : pos + ln].decode("utf-8", errors="replace"), pos + ln


def _read_bytes(buf: bytes, pos: int) -> tuple[bytes, int]:
    if pos + 2 > len(buf):
        raise ValueError("Truncated binary length")
    ln = struct.unpack_from("!H", buf, pos)[0]
    pos += 2
    if pos + ln > len(buf):
        raise ValueError("Truncated binary payload")
    return buf[pos : pos + ln], pos + ln


def topic_matches(sub_filter: str, topic: str) -> bool:
    """标准 MQTT 主题通配符匹配（支持单层 `+` 与多层 `#`）。"""
    f_parts = sub_filter.split("/")
    t_parts = topic.split("/")
    for i, fp in enumerate(f_parts):
        if fp == "#":
            return True
        if i >= len(t_parts):
            return False
        if fp != "+" and fp != t_parts[i]:
            return False
    return len(f_parts) == len(t_parts)


def _build_publish_packet(
    topic: str,
    payload: bytes,
    *,
    qos: int = 0,
    retain: bool = False,
    packet_id: int = 1,
) -> bytes:
    t_bytes = topic.encode("utf-8")
    var_hdr = struct.pack("!H", len(t_bytes)) + t_bytes
    if qos > 0:
        var_hdr += struct.pack("!H", packet_id & 0xFFFF)
    body = var_hdr + payload
    hdr_byte = 0x30 | ((qos & 0x03) << 1) | (0x01 if retain else 0x00)
    return bytes([hdr_byte]) + _encode_varint(len(body)) + body


class EmbeddedMqttBroker:
    """轻量级生产可用纯 Python MQTT v3.1.1 Broker，适合局域网应急集群（1–32 台设备）。"""

    def __init__(
        self,
        *,
        host: str = "0.0.0.0",
        port: int = 1883,
        credentials: dict[str, str] | None = None,
        allow_anonymous: bool = False,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.credentials = dict(credentials or {})
        self.allow_anonymous = bool(allow_anonymous or not self.credentials)
        self._server: asyncio.AbstractServer | None = None
        self._clients: dict[asyncio.StreamWriter, dict[str, Any]] = {}
        self._by_client_id: dict[str, asyncio.StreamWriter] = {}
        self._retained: dict[str, bytes] = {}
        self._next_pid = 1

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        sockets = self._server.sockets or []
        if sockets:
            self.port = int(sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        for writer in list(self._clients.keys()):
            try:
                writer.close()
            except Exception:
                pass
        self._clients.clear()
        self._by_client_id.clear()
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None

    def _alloc_pid(self) -> int:
        self._next_pid = (self._next_pid % 65000) + 1
        return self._next_pid

    async def _safe_write(self, writer: asyncio.StreamWriter, cinfo: dict[str, Any], data: bytes) -> None:
        lock: asyncio.Lock = cinfo["write_lock"]
        async with lock:
            if writer.is_closing():
                return
            writer.write(data)
            await writer.drain()

    async def _send_publish(
        self,
        writer: asyncio.StreamWriter,
        cinfo: dict[str, Any],
        topic: str,
        payload: bytes,
        qos: int,
        retain: bool,
    ) -> None:
        pkt = _build_publish_packet(topic, payload, qos=qos, retain=retain, packet_id=self._alloc_pid())
        try:
            await self._safe_write(writer, cinfo, pkt)
        except Exception:
            pass

    async def _route_publish(self, topic: str, payload: bytes, *, qos: int = 0, retain: bool = False) -> None:
        if retain:
            if payload:
                self._retained[topic] = payload
            else:
                self._retained.pop(topic, None)
        for writer, cinfo in list(self._clients.items()):
            matched_qos = None
            for filt, sub_qos in list(cinfo["subs"]):
                if topic_matches(filt, topic):
                    matched_qos = min(qos, sub_qos)
                    break
            if matched_qos is not None:
                await self._send_publish(writer, cinfo, topic, payload, matched_qos, False)

    def _check_auth(self, username: str | None, password: str | None) -> bool:
        if self.allow_anonymous:
            return True
        if not username:
            return False
        expected = self.credentials.get(username)
        return expected is not None and (password or "") == expected

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        cinfo: dict[str, Any] = {
            "client_id": "",
            "subs": [],
            "will": None,
            "clean_disconnect": False,
            "keepalive_s": 0,
            "write_lock": asyncio.Lock(),
            "connected": False,
        }
        self._clients[writer] = cinfo
        try:
            while True:
                ka = cinfo["keepalive_s"]
                read_timeout = max(15.0, ka * 1.5 + 2.0) if (cinfo["connected"] and ka > 0) else 20.0
                try:
                    hdr_raw = await asyncio.wait_for(reader.readexactly(1), timeout=read_timeout)
                except asyncio.TimeoutError:
                    break
                hdr = hdr_raw[0]
                ptype = (hdr >> 4) & 0x0F
                flags = hdr & 0x0F
                rem_len = await _read_varint(reader, timeout=10.0)
                if rem_len > 16 * 1024 * 1024:
                    break
                body = await asyncio.wait_for(reader.readexactly(rem_len), timeout=15.0) if rem_len > 0 else b""

                if ptype == 1:  # CONNECT
                    _proto, pos = _read_utf8(body, 0)
                    _level = body[pos]
                    conn_flags = body[pos + 1]
                    keepalive_s = struct.unpack_from("!H", body, pos + 2)[0]
                    pos += 4
                    client_id, pos = _read_utf8(body, pos)
                    will_tuple = None
                    if conn_flags & 0x04:  # Will Flag
                        will_topic, pos = _read_utf8(body, pos)
                        will_payload, pos = _read_bytes(body, pos)
                        will_qos = (conn_flags >> 3) & 0x03
                        will_retain = bool(conn_flags & 0x20)
                        will_tuple = (will_topic, will_payload, will_qos, will_retain)
                    username = None
                    password = None
                    if conn_flags & 0x80:
                        username, pos = _read_utf8(body, pos)
                    if conn_flags & 0x40:
                        pw_bytes, pos = _read_bytes(body, pos)
                        password = pw_bytes.decode("utf-8", errors="replace")

                    if not self._check_auth(username, password):
                        await self._safe_write(writer, cinfo, b"\x20\x02\x00\x05")
                        cinfo["clean_disconnect"] = True
                        break

                    # 同 client_id 顶号替换：先关闭旧连接避免双重会话冲突
                    if client_id:
                        old_w = self._by_client_id.get(client_id)
                        if old_w is not None and old_w is not writer:
                            old_info = self._clients.get(old_w)
                            if old_info is not None:
                                old_info["clean_disconnect"] = True
                            try:
                                old_w.close()
                            except Exception:
                                pass
                        self._by_client_id[client_id] = writer

                    cinfo["client_id"] = client_id
                    cinfo["will"] = will_tuple
                    cinfo["keepalive_s"] = int(keepalive_s)
                    cinfo["connected"] = True
                    await self._safe_write(writer, cinfo, b"\x20\x02\x00\x00")

                elif not cinfo["connected"]:
                    break

                elif ptype == 3:  # PUBLISH
                    qos = (flags >> 1) & 0x03
                    retain = bool(flags & 0x01)
                    topic, pos = _read_utf8(body, 0)
                    pid = 0
                    if qos > 0:
                        pid = struct.unpack_from("!H", body, pos)[0]
                        pos += 2
                    payload = body[pos:]
                    if qos == 1:
                        await self._safe_write(writer, cinfo, struct.pack("!BBH", 0x40, 0x02, pid))
                    await self._route_publish(topic, payload, qos=qos, retain=retain)

                elif ptype == 4:  # PUBACK
                    pass

                elif ptype == 8:  # SUBSCRIBE
                    pid = struct.unpack_from("!H", body, 0)[0]
                    pos = 2
                    granted = bytearray()
                    new_subs = []
                    while pos < len(body):
                        filt, pos = _read_utf8(body, pos)
                        req_qos = body[pos] & 0x03
                        pos += 1
                        cinfo["subs"] = [(f, q) for (f, q) in cinfo["subs"] if f != filt]
                        g_qos = min(req_qos, 1)
                        cinfo["subs"].append((filt, g_qos))
                        new_subs.append((filt, g_qos))
                        granted.append(g_qos)
                    suback_body = struct.pack("!H", pid) + bytes(granted)
                    await self._safe_write(writer, cinfo, bytes([0x90]) + _encode_varint(len(suback_body)) + suback_body)
                    for filt, sub_qos in new_subs:
                        for r_topic, r_payload in list(self._retained.items()):
                            if topic_matches(filt, r_topic):
                                await self._send_publish(writer, cinfo, r_topic, r_payload, sub_qos, True)

                elif ptype == 10:  # UNSUBSCRIBE
                    pid = struct.unpack_from("!H", body, 0)[0]
                    pos = 2
                    removed = set()
                    while pos < len(body):
                        filt, pos = _read_utf8(body, pos)
                        removed.add(filt)
                    if removed:
                        cinfo["subs"] = [(f, q) for (f, q) in cinfo["subs"] if f not in removed]
                    await self._safe_write(writer, cinfo, struct.pack("!BBH", 0xB0, 0x02, pid))

                elif ptype == 12:  # PINGREQ
                    await self._safe_write(writer, cinfo, b"\xD0\x00")

                elif ptype == 14:  # DISCONNECT
                    cinfo["clean_disconnect"] = True
                    break
        except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError):
            pass
        finally:
            self._clients.pop(writer, None)
            cid = cinfo.get("client_id")
            if cid and self._by_client_id.get(cid) is writer:
                self._by_client_id.pop(cid, None)
            try:
                writer.close()
            except Exception:
                pass
            if cinfo["connected"] and (not cinfo["clean_disconnect"]) and cinfo["will"] is not None:
                wt, wp, wq, wr = cinfo["will"]
                await self._route_publish(wt, wp, qos=wq, retain=wr)
