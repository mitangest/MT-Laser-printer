"""MT-Laser 云端标准 MQTT 物联中枢（物模型属性/事件、设备影子 Shadow、LWT 离线感知、多设备 RPC 路由）。

标准 Topic 规范（统一 JSON 载荷，携带 `ts` 与 `msg_id`）：
  - `mtlaser/v1/{device_id}/thing/property/post`  (QoS 0, 上行属性上报)
  - `mtlaser/v1/{device_id}/thing/event/post`     (QoS 1, 上行告警/业务事件)
  - `mtlaser/v1/{device_id}/shadow/reported`      (QoS 1, Retain=True, 设备上报当前影子)
  - `mtlaser/v1/{device_id}/shadow/desired`       (QoS 1, Retain=True, 云端下发期望影子)
  - `mtlaser/v1/{device_id}/service/invoke`       (QoS 1, 云端调用设备服务)
  - `mtlaser/v1/{device_id}/service/reply`        (QoS 1, 设备服务应答)
  - `mtlaser/v1/{device_id}/status/lwt`           (QoS 1, Retain=True, 上线/遗嘱离线感知)
"""
from __future__ import annotations

import asyncio
import collections
import json
import secrets
import threading
import time
from typing import Any, Callable

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover - 仅在未安装 paho-mqtt 时平滑降级
    mqtt = None  # type: ignore

TOPIC_PREFIX = "mtlaser/v1"


def topic_property_post(device_id: str) -> str:
    return f"{TOPIC_PREFIX}/{device_id}/thing/property/post"


def topic_event_post(device_id: str) -> str:
    return f"{TOPIC_PREFIX}/{device_id}/thing/event/post"


def topic_shadow_reported(device_id: str) -> str:
    return f"{TOPIC_PREFIX}/{device_id}/shadow/reported"


def topic_shadow_desired(device_id: str) -> str:
    return f"{TOPIC_PREFIX}/{device_id}/shadow/desired"


def topic_service_invoke(device_id: str) -> str:
    return f"{TOPIC_PREFIX}/{device_id}/service/invoke"


def topic_service_reply(device_id: str) -> str:
    return f"{TOPIC_PREFIX}/{device_id}/service/reply"


def topic_status_lwt(device_id: str) -> str:
    return f"{TOPIC_PREFIX}/{device_id}/status/lwt"


def _extract_fw_version(status_data: dict[str, Any]) -> str:
    dev = status_data.get("device") if isinstance(status_data, dict) else None
    if not isinstance(dev, dict):
        return ""
    info = dev.get("info") if isinstance(dev.get("info"), dict) else {}
    return str(info.get("FW") or info.get("VER") or dev.get("fw_version") or "").strip()


def _summarize_payload(raw_bytes: bytes) -> str:
    try:
        txt = raw_bytes.decode("utf-8", "replace")
    except Exception:
        return f"<{len(raw_bytes)} bytes>"
    if len(txt) <= 180:
        return txt
    return txt[:177] + "..."


class MqttIoTHub:
    """云端异步 MQTT 物联中枢，与 SQLite 设备注册表及 aiohttp 事件循环安全协同。"""

    def __init__(
        self,
        db,
        *,
        host: str = "127.0.0.1",
        port: int = 1883,
        username: str = "",
        password: str = "",
        client_id: str | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_property: Callable[[str, dict[str, Any]], None] | None = None,
        on_offline: Callable[[str, str], None] | None = None,
        stale_timeout_s: float = 8.0,
        lwt_grace_s: float = 0.0,
    ):
        self.db = db
        self.host = str(host or "127.0.0.1").strip()
        self.port = int(port or 1883)
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.client_id = client_id or f"mt-cloud-{secrets.token_hex(4)}"
        self.on_event = on_event
        self.on_property = on_property
        self.on_offline = on_offline
        self.stale_timeout_s = max(3.0, float(stale_timeout_s))
        self.lwt_grace_s = max(0.0, min(5.0, float(lwt_grace_s)))

        self._lock = threading.RLock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client = None
        self._connected = False
        self._last_error = ""
        self._started = False
        self._stopping = False

        # 多设备实时状态缓存：device_id -> {online, last_seen_mono, last_seen_wall, status, meta}
        self.devices: dict[str, dict[str, Any]] = {}
        # 挂起 RPC Future：req_id -> (device_id, Future)
        self._pending_rpcs: dict[str, tuple[str, asyncio.Future]] = {}
        # 断线重连瞬时防抖定时器：避免 Mosquitto 顶替旧半开连接触发的 LWT 引起“同秒离线又上线”假告警
        self._pending_lwt_timers: dict[str, threading.Timer] = {}
        # 最近 100 条 MQTT 报文环形缓冲（供监控与 M3 大屏展示）
        self._trace: collections.deque[dict[str, Any]] = collections.deque(maxlen=100)

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._connected

    def start(self, loop: asyncio.AbstractEventLoop) -> bool:
        """在 aiohttp 事件循环就绪后启动 MQTT 客户端后台网络线程。"""
        if mqtt is None:
            with self._lock:
                self._last_error = "未安装 paho-mqtt 依赖"
            return False
        with self._lock:
            if self._started:
                return True
            self._loop = loop
            client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=self.client_id,
                protocol=mqtt.MQTTv311,
                clean_session=True,
            )
            if self.username:
                client.username_pw_set(self.username, self.password)
            client.reconnect_delay_set(min_delay=1, max_delay=15)
            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_message = self._on_message
            self._client = client
            self._started = True
            self._stopping = False

        try:
            client.connect_async(self.host, self.port, keepalive=20)
            client.loop_start()
            return True
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
                self._started = False
            return False

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            timers = list(self._pending_lwt_timers.values())
            self._pending_lwt_timers.clear()
            client = self._client
            self._client = None
            self._started = False
            self._connected = False
            pending = list(self._pending_rpcs.values())
            self._pending_rpcs.clear()
        for tm in timers:
            try:
                tm.cancel()
            except Exception:
                pass
        for tm in timers:
            try:
                if tm.is_alive():
                    tm.join(timeout=1.0)
            except Exception:
                pass
        for _dev, fut in pending:
            self._resolve_future_threadsafe(fut, {"ok": False, "error": "云端 MQTT 服务已停止", "_status": 503})
        if client is not None:
            try:
                client.disconnect()
            except Exception:
                pass
            try:
                client.loop_stop()
            except Exception:
                pass

    def summary(self) -> dict[str, Any]:
        with self._lock:
            online_ids = [did for did in list(self.devices.keys()) if self.is_device_online(did)]
            return {
                "enabled": self._started,
                "connected": self._connected,
                "broker": f"{self.host}:{self.port}",
                "online_devices": online_ids,
                "online_count": len(online_ids),
                "last_error": self._last_error,
            }

    def get_trace(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._trace)
        return items[-max(1, min(100, int(limit))):]

    def _record_trace(self, direction: str, topic: str, qos: int, retain: bool, device_id: str, payload_bytes: bytes) -> None:
        entry = {
            "ts": round(time.time(), 3),
            "time_str": time.strftime("%H:%M:%S", time.localtime()),
            "dir": direction,
            "topic": topic,
            "qos": int(qos),
            "retain": bool(retain),
            "device_id": device_id,
            "bytes": len(payload_bytes),
            "summary": _summarize_payload(payload_bytes),
        }
        with self._lock:
            self._trace.append(entry)

    def _resolve_future_threadsafe(self, fut: asyncio.Future, result: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return

        def _set():
            if not fut.done():
                fut.set_result(result)

        try:
            loop.call_soon_threadsafe(_set)
        except RuntimeError:
            pass

    # ==================== Paho 回调（后台网络线程） ====================

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties=None) -> None:
        if getattr(reason_code, "is_failure", False):
            with self._lock:
                self._connected = False
                self._last_error = f"MQTT 连接被拒绝：{reason_code}"
            return
        with self._lock:
            self._connected = True
            self._last_error = ""
        subs = [
            (f"{TOPIC_PREFIX}/+/thing/property/post", 0),
            (f"{TOPIC_PREFIX}/+/thing/event/post", 1),
            (f"{TOPIC_PREFIX}/+/shadow/reported", 1),
            (f"{TOPIC_PREFIX}/+/service/reply", 1),
            (f"{TOPIC_PREFIX}/+/status/lwt", 1),
        ]
        client.subscribe(subs)
        self.db.append_log("INFO", "mqtt-hub", f"云端已连接 MQTT Broker ({self.host}:{self.port})")

    def _on_disconnect(self, _client, _userdata, _disconnect_flags, reason_code, _properties=None) -> None:
        with self._lock:
            self._connected = False
            if getattr(reason_code, "is_failure", False):
                self._last_error = f"MQTT 连接断开：{reason_code}"

    def _on_message(self, _client, _userdata, msg) -> None:
        topic = str(msg.topic or "")
        parts = topic.split("/")
        # 期望格式：mtlaser / v1 / {device_id} / <cat> / <act>
        if len(parts) < 5 or parts[0] != "mtlaser" or parts[1] != "v1":
            return
        device_id = parts[2].strip()
        if not device_id:
            return
        subtopic = "/".join(parts[3:])
        raw = bytes(msg.payload or b"")
        self._record_trace("rx", topic, msg.qos, msg.retain, device_id, raw)

        try:
            pkt = json.loads(raw.decode("utf-8"))
        except Exception:
            return
        if not isinstance(pkt, dict):
            return

        if subtopic == "status/lwt":
            self._handle_lwt(device_id, pkt)
        elif subtopic == "thing/property/post":
            self._handle_property_post(device_id, pkt)
        elif subtopic == "thing/event/post":
            self._handle_event_post(device_id, pkt)
        elif subtopic == "shadow/reported":
            self._handle_shadow_reported(device_id, pkt)
        elif subtopic == "service/reply":
            self._handle_service_reply(device_id, pkt)

    def _cancel_lwt_timer_locked(self, device_id: str) -> None:
        tm = self._pending_lwt_timers.pop(device_id, None)
        if tm is not None:
            try:
                tm.cancel()
            except Exception:
                pass

    def _commit_lwt_offline(self, device_id: str, expected_sid: str, lwt_mono: float, now_wall: float, reason: str) -> None:
        """在确认未发生瞬时重连后真正落地 LWT 离线状态。"""
        with self._lock:
            self._pending_lwt_timers.pop(device_id, None)
            if self._stopping:
                return
            entry = self.devices.get(device_id)
            if not entry:
                return
            cur_sid = str(entry.get("meta", {}).get("session_id") or "").strip()
            # 若在宽限期内新会话已连入（session_id 改变或 last_seen_mono 已更新），丢弃这条过期的旧连接 LWT
            if expected_sid and cur_sid and expected_sid != cur_sid:
                return
            if float(entry.get("last_seen_mono") or 0.0) > lwt_mono:
                return
            prev_online = bool(entry.get("online"))
            entry["online"] = False
            entry["last_seen_wall"] = now_wall
            to_cancel = []
            for rid, (did, fut) in list(self._pending_rpcs.items()):
                if did == device_id:
                    self._pending_rpcs.pop(rid, None)
                    to_cancel.append(fut)

        for fut in to_cancel:
            self._resolve_future_threadsafe(fut, {"ok": False, "error": f"设备 {device_id} 已离线 ({reason or 'lwt'})", "_status": 503})

        self.db.mark_device_offline(device_id, last_seen=now_wall)
        if prev_online or reason:
            self.db.append_log("WARN", f"mqtt:{device_id}", f"设备已离线（LWT：{reason or 'disconnect'}）")
        if self.on_offline is not None:
            try:
                self.on_offline(device_id, reason or "lwt")
            except Exception:
                pass

    def _handle_lwt(self, device_id: str, pkt: dict[str, Any]) -> None:
        is_online = bool(pkt.get("online", False))
        now_mono = time.monotonic()
        now_wall = time.time()
        reason = str(pkt.get("reason") or "")
        lan_ip = str(pkt.get("lan_ip") or "")
        fw = str(pkt.get("fw_version") or "")
        model = str(pkt.get("model") or "")
        pkt_sid = str(pkt.get("session_id") or "").strip()

        if is_online:
            with self._lock:
                self._cancel_lwt_timer_locked(device_id)
                entry = self.devices.setdefault(
                    device_id,
                    {"online": False, "last_seen_mono": 0.0, "last_seen_wall": 0.0, "status": None, "meta": {}},
                )
                prev_online = bool(entry.get("online"))
                entry["online"] = True
                entry["last_seen_mono"] = now_mono
                entry["last_seen_wall"] = now_wall
                if pkt_sid:
                    entry["meta"]["session_id"] = pkt_sid
                if lan_ip:
                    entry["meta"]["lan_ip"] = lan_ip
                if fw:
                    entry["meta"]["fw_version"] = fw
                if model:
                    entry["meta"]["model"] = model

            self.db.upsert_device(
                device_id,
                name=str(pkt.get("name") or device_id),
                model=model or None,
                fw_version=fw or None,
                lan_ip=lan_ip or None,
                protocol="mqtt",
                online=True,
                last_seen=now_wall,
            )
            if not prev_online:
                self.db.append_log("INFO", f"mqtt:{device_id}", f"设备经 MQTT 上线 ({lan_ip or 'remote'})")
                # 上线时同步一次已持久化的期望影子，确保离线期间下发的配置不丢失
                shadow = self.db.get_device_shadow(device_id)
                if shadow.get("desired"):
                    self._publish_json(
                        topic_shadow_desired(device_id),
                        {
                            "msg_id": secrets.token_hex(6),
                            "ts": round(time.time(), 3),
                            "version": shadow.get("desired_version", 1),
                            "desired": shadow["desired"],
                        },
                        qos=1,
                        retain=True,
                        device_id=device_id,
                    )
            return

        # 收到离线 LWT：先过滤明显过期旧会话的滞后 LWT，再对非优雅断开的 lwt_disconnect 应用短宽限期防闪断
        with self._lock:
            entry = self.devices.setdefault(
                device_id,
                {"online": False, "last_seen_mono": 0.0, "last_seen_wall": 0.0, "status": None, "meta": {}},
            )
            cur_sid = str(entry.get("meta", {}).get("session_id") or "").strip()
            if pkt_sid and cur_sid and pkt_sid != cur_sid and entry.get("online"):
                # 新会话已顶替旧半开连接上线，直接忽略旧连接的迟到 LWT
                return
            use_grace = (
                self.lwt_grace_s > 0.0
                and bool(entry.get("online"))
                and reason != "graceful_stop"
            )
            if use_grace:
                self._cancel_lwt_timer_locked(device_id)
                lwt_mark_mono = max(now_mono, float(entry.get("last_seen_mono") or 0.0))
                tm = threading.Timer(
                    self.lwt_grace_s,
                    self._commit_lwt_offline,
                    args=(device_id, pkt_sid, lwt_mark_mono, now_wall, reason),
                )
                tm.daemon = True
                self._pending_lwt_timers[device_id] = tm
                tm.start()
                return

        self._commit_lwt_offline(device_id, pkt_sid, now_mono + 1.0, now_wall, reason)

    def _handle_property_post(self, device_id: str, pkt: dict[str, Any]) -> None:
        data = pkt.get("properties") if isinstance(pkt.get("properties"), dict) else pkt.get("data")
        if not isinstance(data, dict):
            return
        is_replayed = bool(pkt.get("replayed", False))
        raw_ts = pkt.get("ts")
        replay_ts: float | None = None
        if is_replayed and raw_ts is not None:
            try:
                v = float(raw_ts)
                if v > 1_600_000_000.0:
                    replay_ts = v
            except (TypeError, ValueError):
                replay_ts = None
        if is_replayed:
            # 历史离线补传遥测不覆盖内存实时状态，仅透传原始时间戳补填云端时序库曲线
            if self.on_property is not None:
                try:
                    self.on_property(device_id, {**data, "_replayed": True, "_ts": replay_ts})
                except Exception:
                    pass
            return

        now_mono = time.monotonic()
        now_wall = time.time()
        lan_info = data.get("lan") if isinstance(data.get("lan"), dict) else {}
        lan_ip = str(lan_info.get("ip") or pkt.get("lan_ip") or "")
        fw = str(pkt.get("fw_version") or _extract_fw_version(data) or "")

        with self._lock:
            self._cancel_lwt_timer_locked(device_id)
            entry = self.devices.setdefault(
                device_id,
                {"online": True, "last_seen_mono": now_mono, "last_seen_wall": now_wall, "status": None, "meta": {}},
            )
            was_online = bool(entry.get("online"))
            entry["online"] = True
            entry["last_seen_mono"] = now_mono
            entry["last_seen_wall"] = now_wall
            entry["status"] = data
            if lan_ip:
                entry["meta"]["lan_ip"] = lan_ip
            if fw:
                entry["meta"]["fw_version"] = fw

        # 低频写库刷新 last_seen（避免每次属性上报频繁写 SQLite，首次上线或每 10 秒写一次）
        last_db_sync = entry["meta"].get("_db_sync_mono", 0.0)
        if (not was_online) or (now_mono - last_db_sync >= 10.0):
            entry["meta"]["_db_sync_mono"] = now_mono
            self.db.upsert_device(
                device_id,
                name=str(pkt.get("name") or device_id),
                fw_version=fw or None,
                lan_ip=lan_ip or None,
                protocol="mqtt",
                online=True,
                last_seen=now_wall,
            )
        if self.on_property is not None:
            try:
                self.on_property(device_id, data)
            except Exception:
                pass

    def _handle_event_post(self, device_id: str, pkt: dict[str, Any]) -> None:
        ev_type = str(pkt.get("event_type") or pkt.get("code") or "event")
        detail = str(pkt.get("detail") or pkt.get("message") or "")
        severity = str(pkt.get("severity") or "info").upper()
        lv = "ERROR" if severity == "CRITICAL" else ("WARN" if severity == "WARN" else "INFO")
        self.db.append_log(lv, f"mqtt:{device_id}", f"物模型事件 [{ev_type}] {detail}".strip())
        if self.on_event is not None:
            try:
                self.on_event(device_id, pkt)
            except Exception:
                pass

    def _handle_shadow_reported(self, device_id: str, pkt: dict[str, Any]) -> None:
        reported = pkt.get("reported") if isinstance(pkt.get("reported"), dict) else pkt
        if not isinstance(reported, dict):
            return
        version = pkt.get("version")
        self.db.set_device_shadow_reported(device_id, reported, reported_version=int(version) if isinstance(version, int) else None)

    def _handle_service_reply(self, _device_id: str, pkt: dict[str, Any]) -> None:
        req_id = str(pkt.get("req_id") or pkt.get("id") or "")
        if not req_id:
            return
        with self._lock:
            item = self._pending_rpcs.pop(req_id, None)
        if item is not None:
            _did, fut = item
            self._resolve_future_threadsafe(fut, pkt)

    # ==================== 对外查询与下发接口 ====================

    def is_device_online(self, device_id: str) -> bool:
        if not device_id:
            return False
        with self._lock:
            entry = self.devices.get(device_id)
            if not entry or not entry.get("online"):
                return False
            # 严格以遥测/LWT 活跃时间戳判定在线，绝不以 Broker 自身连接状态掩盖设备失联
            return (time.monotonic() - float(entry.get("last_seen_mono", 0.0))) < self.stale_timeout_s

    def reap_stale_devices(self) -> list[str]:
        """巡检并标记遥测心跳超时的设备离线（无需干等 45s Broker LWT）。"""
        now_mono = time.monotonic()
        expired: list[tuple[str, float]] = []
        to_cancel: list[tuple[str, asyncio.Future]] = []
        with self._lock:
            for did, entry in list(self.devices.items()):
                if entry.get("online") and (now_mono - float(entry.get("last_seen_mono", 0.0))) >= self.stale_timeout_s:
                    entry["online"] = False
                    expired.append((did, float(entry.get("last_seen_wall") or time.time())))
                    for rid, (r_did, fut) in list(self._pending_rpcs.items()):
                        if r_did == did:
                            self._pending_rpcs.pop(rid, None)
                            to_cancel.append((did, fut))
        for did, fut in to_cancel:
            self._resolve_future_threadsafe(fut, {"ok": False, "error": f"设备 {did} 心跳超时已离线", "_status": 503})
        out_ids: list[str] = []
        for did, last_wall in expired:
            out_ids.append(did)
            self.db.mark_device_offline(did, last_seen=last_wall)
            self.db.append_log("WARN", f"mqtt:{did}", f"设备遥测心跳超时（{self.stale_timeout_s:.0f}s 未收到上报），已判定离线")
            if self.on_offline is not None:
                try:
                    self.on_offline(did, "heartbeat_timeout")
                except Exception:
                    pass
        return out_ids

    def list_online_device_ids(self) -> list[str]:
        with self._lock:
            return [did for did in list(self.devices.keys()) if self.is_device_online(did)]

    def get_device_status(self, device_id: str) -> dict[str, Any] | None:
        if not self.is_device_online(device_id):
            return None
        with self._lock:
            entry = self.devices.get(device_id)
            if not entry or not isinstance(entry.get("status"), dict):
                return None
            return json.loads(json.dumps(entry["status"]))

    def _publish_json(self, topic: str, payload: dict[str, Any], *, qos: int = 1, retain: bool = False, device_id: str = "") -> bool:
        with self._lock:
            client = self._client
            ok_conn = self._connected
        if client is None or not ok_conn:
            return False
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            info = client.publish(topic, raw, qos=qos, retain=retain)
            self._record_trace("tx", topic, qos, retain, device_id, raw)
            return info.rc == mqtt.MQTT_ERR_SUCCESS
        except Exception:
            return False

    def publish_shadow_desired(self, device_id: str, patch: dict[str, Any], *, merge: bool = True) -> dict[str, Any]:
        """更新数据库期望影子，并以 QoS 1 + Retain=True 发布到 Broker（离线设备上线后自动同步）。"""
        shadow = self.db.set_device_shadow_desired(device_id, patch, merge=merge)
        payload = {
            "msg_id": secrets.token_hex(6),
            "ts": round(time.time(), 3),
            "version": shadow["desired_version"],
            "desired": shadow["desired"],
        }
        published = self._publish_json(
            topic_shadow_desired(device_id),
            payload,
            qos=1,
            retain=True,
            device_id=device_id,
        )
        shadow["mqtt_published"] = published
        return shadow

    async def invoke_service(
        self,
        device_id: str,
        method: str,
        payload: dict[str, Any],
        *,
        timeout_s: float = 20.0,
    ) -> dict[str, Any] | None:
        """经 MQTT `service/invoke` 下发标准服务调用，异步等待 `service/reply`。"""
        if not self.is_device_online(device_id):
            return None
        req_id = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        with self._lock:
            self._pending_rpcs[req_id] = (device_id, fut)
        msg = {
            "req_id": req_id,
            "msg_id": req_id,
            "ts": round(time.time(), 3),
            "method": method,
            "payload": payload,
        }
        if not self._publish_json(topic_service_invoke(device_id), msg, qos=1, retain=False, device_id=device_id):
            with self._lock:
                self._pending_rpcs.pop(req_id, None)
            return {"ok": False, "error": f"向设备 {device_id} 发布 MQTT 服务调用失败", "_status": 503}

        try:
            res = await asyncio.wait_for(fut, timeout=timeout_s)
            return res if isinstance(res, dict) else {"ok": True, "data": res}
        except asyncio.TimeoutError:
            return {"ok": False, "error": f"MQTT 服务调用超时 ({device_id}:{method})", "_status": 504}
        finally:
            with self._lock:
                self._pending_rpcs.pop(req_id, None)
