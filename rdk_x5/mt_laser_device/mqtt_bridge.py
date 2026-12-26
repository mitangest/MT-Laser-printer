"""RDK X5 边缘端标准 MQTT 物联客户端（MqttRelayAdapter）。

实现端-边-云标准物模型通信，与按需 WSS 视频流通道解耦：
  - `mtlaser/v1/{device_id}/thing/property/post`  (QoS 0, 2 Hz 属性上报)
  - `mtlaser/v1/{device_id}/thing/event/post`     (QoS 1, 急停/告警/业务事件即时上报)
  - `mtlaser/v1/{device_id}/shadow/reported`      (QoS 1, Retain=True, 上报当前影子)
  - `mtlaser/v1/{device_id}/shadow/desired`       (QoS 1, 订阅云端期望影子并安全落盘)
  - `mtlaser/v1/{device_id}/service/invoke`       (QoS 1, 订阅云端服务调用)
  - `mtlaser/v1/{device_id}/service/reply`        (QoS 1, 回复云端服务调用结果)
  - `mtlaser/v1/{device_id}/status/lwt`           (QoS 1, Retain=True, 遗嘱离线秒级感知)

安全红线：
  - 接收 `shadow/desired` 仅安全合并与持久化设备策略/配置，严禁自动驱动电机或点亮激光。
"""
from __future__ import annotations

from collections import deque
import concurrent.futures
import json
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    import paho.mqtt.client as mqtt
except ImportError:  # pragma: no cover - 仅在未安装 paho-mqtt 时平滑降级
    mqtt = None  # type: ignore

from .cloud_relay import execute_hub_rpc_envelope
from .lan_api import DeviceHubService, TransportAdapter, get_local_ipv4

TOPIC_PREFIX = "mtlaser/v1"
DEFAULT_SHADOW_PATH = Path.home() / ".config" / "mt-laser-device" / "shadow_desired.json"
DEFAULT_SPOOL_PATH = Path.home() / ".config" / "mt-laser-device" / "offline_spool.jsonl"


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


def parse_mqtt_url(url: str) -> dict[str, Any]:
    """解析 MQTT 连接地址（支持 wss://、ws://、mqtts://、mqtt://、tcp://）。"""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("MQTT 连接地址不能为空")
    if "://" not in raw:
        raw = "wss://" + raw
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "wss").lower()
    host = parsed.hostname or ""
    if not host:
        raise ValueError(f"无效的 MQTT 主机地址：{url}")

    if scheme in ("wss", "https"):
        return {
            "transport": "websockets",
            "use_tls": True,
            "host": host,
            "port": int(parsed.port or 443),
            "ws_path": parsed.path or "/mqtt",
        }
    if scheme in ("ws", "http"):
        return {
            "transport": "websockets",
            "use_tls": False,
            "host": host,
            "port": int(parsed.port or 80),
            "ws_path": parsed.path or "/mqtt",
        }
    if scheme in ("mqtts", "ssl", "tls"):
        return {
            "transport": "tcp",
            "use_tls": True,
            "host": host,
            "port": int(parsed.port or 8883),
            "ws_path": "",
        }
    if scheme in ("mqtt", "tcp"):
        return {
            "transport": "tcp",
            "use_tls": False,
            "host": host,
            "port": int(parsed.port or 1883),
            "ws_path": "",
        }
    raise ValueError(f"不支持的 MQTT 协议头：{scheme}")


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _extract_fw_version(status_data: dict[str, Any]) -> str:
    dev = status_data.get("device") if isinstance(status_data, dict) else None
    if not isinstance(dev, dict):
        return ""
    info = dev.get("info") if isinstance(dev.get("info"), dict) else {}
    return str(info.get("FW") or info.get("VER") or dev.get("fw_version") or "").strip()


class MqttRelayAdapter(TransportAdapter):
    """RDK X5 边缘端标准 MQTT 物模型与设备影子适配器。"""

    def __init__(
        self,
        hub: DeviceHubService,
        *,
        url: str,
        username: str = "",
        password: str = "",
        device_id: str | None = None,
        keepalive_s: int = 30,
        property_interval_s: float = 1.0,
        shadow_path: str | Path | None = None,
        spool_path: str | Path | None = None,
        max_spool_items: int = 240,
        offline_prop_interval_s: float = 5.0,
        tls_insecure: bool = False,
        client_id: str | None = None,
    ):
        self.hub = hub
        self.url = str(url or "").strip()
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.device_id = str(device_id or hub.pairing.device_id).strip()
        raw_ka = max(3, min(120, int(keepalive_s or 30)))
        if self.url.lower().startswith(("wss://", "ws://", "https://", "http://")):
            # 1) 经公网域名隧道（如 Cloudflare Tunnel: wss://example.com/mqtt）保底 30s 防假超时；
            # 2) 非本机环回的直连 WSS（如 wss://<server_ip>:8443/mqtt）保底 15s，抵御 Wi-Fi/5G 热点短时抖动（原 6s 极易误触发 LWT 闪断）；
            # 3) 仅本机环回（127.0.0.1 / ::1）保留低 keepalive 供本地测试。
            host_is_ip = False
            host_is_loopback = False
            try:
                import ipaddress
                parsed_host = parse_mqtt_url(self.url).get("host") or ""
                ip_obj = ipaddress.ip_address(parsed_host)
                host_is_ip = True
                host_is_loopback = bool(ip_obj.is_loopback)
            except Exception:
                host_is_ip = False
            if not host_is_ip:
                raw_ka = max(30, raw_ka)
            elif not host_is_loopback:
                raw_ka = max(15, raw_ka)
        self.keepalive_s = raw_ka
        self.property_interval_s = max(0.2, min(10.0, float(property_interval_s or 1.0)))
        self.shadow_path = Path(shadow_path) if shadow_path else DEFAULT_SHADOW_PATH
        self.spool_path = Path(spool_path) if spool_path else (
            self.shadow_path.parent / "offline_spool.jsonl" if shadow_path else DEFAULT_SPOOL_PATH
        )
        self.max_spool_items = max(16, min(2000, int(max_spool_items or 240)))
        self.offline_prop_interval_s = max(1.0, min(60.0, float(offline_prop_interval_s or 5.0)))
        self.tls_insecure = bool(tls_insecure)
        self.client_id = str(client_id or f"{self.device_id}-{secrets.token_hex(3)}")
        self._conn_session_id = secrets.token_hex(6)

        self._lock = threading.RLock()
        self._client = None
        self._connected = False
        self._stopping = False
        self._last_error = ""
        self._tx_props = 0
        self._tx_events = 0
        self._rx_rpcs = 0
        self._replayed_total = 0
        self._last_replay_at = 0.0
        self._last_offline_prop_mono = 0.0
        self._flushing_spool = False
        self._offline_spool: deque[dict[str, Any]] = deque(maxlen=self.max_spool_items)

        self._shadow_version = 0
        self._shadow_config: dict[str, Any] = {}
        self._load_shadow()
        self._load_spool()

        self._wake_event = threading.Event()
        self._prop_thread: threading.Thread | None = None
        self._executor: concurrent.futures.ThreadPoolExecutor | None = None

    def _load_shadow(self) -> None:
        try:
            raw = json.loads(self.shadow_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg = raw.get("desired") if isinstance(raw.get("desired"), dict) else raw
                if isinstance(cfg, dict):
                    self._shadow_config = dict(cfg)
                if isinstance(raw.get("version"), int):
                    self._shadow_version = int(raw["version"])
        except (OSError, ValueError, TypeError):
            pass

    def _save_shadow(self) -> None:
        with self._lock:
            payload = {
                "device_id": self.device_id,
                "version": self._shadow_version,
                "updated_at": round(time.time(), 3),
                "desired": self._shadow_config,
            }
        try:
            self.shadow_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.shadow_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.shadow_path)
            if os.name != "nt":
                os.chmod(self.shadow_path, 0o600)
        except OSError:
            pass

    def get_shadow_config(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._shadow_config))

    def _load_spool(self) -> None:
        """从本地 JSONL 环形缓存文件恢复上次断网期间未补传的遥测与事件。"""
        try:
            if not self.spool_path.is_file():
                return
            lines = self.spool_path.read_text(encoding="utf-8").splitlines()
            loaded: list[dict[str, Any]] = []
            for ln in lines[-self.max_spool_items :]:
                s = ln.strip()
                if not s:
                    continue
                try:
                    rec = json.loads(s)
                    if isinstance(rec, dict) and rec.get("topic") and isinstance(rec.get("payload"), dict):
                        loaded.append(rec)
                except ValueError:
                    continue
            with self._lock:
                self._offline_spool = deque(loaded[-self.max_spool_items :], maxlen=self.max_spool_items)
        except OSError:
            pass

    def _save_spool_unlocked(self, items: list[dict[str, Any]]) -> None:
        """将当前离线缓存原子落盘，确保断电/重启不丢失待补传记录。"""
        try:
            self.spool_path.parent.mkdir(parents=True, exist_ok=True)
            if not items:
                if self.spool_path.exists():
                    self.spool_path.unlink(missing_ok=True)
                return
            tmp = self.spool_path.with_suffix(".jsonl.tmp")
            text = "\n".join(json.dumps(it, ensure_ascii=False, separators=(",", ":")) for it in items) + "\n"
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self.spool_path)
            if os.name != "nt":
                os.chmod(self.spool_path, 0o600)
        except OSError:
            pass

    def _enqueue_offline(self, kind: str, topic: str, payload: dict[str, Any], *, qos: int = 1) -> None:
        """在断网状态下将事件或精简遥测写入本地持久化环形队列，等待联网自动补传。"""
        rec = {
            "kind": str(kind),
            "topic": str(topic),
            "qos": int(qos),
            "payload": payload,
        }
        with self._lock:
            self._offline_spool.append(rec)
            snap = list(self._offline_spool)
        self._save_spool_unlocked(snap)

    def _build_compact_offline_property(self, status_data: dict[str, Any] | None = None) -> dict[str, Any]:
        """构造紧凑的断网离线遥测快照（保留三轴相电流、SHT4x 温湿度、激光与运行态，控制单行体积 <500 B）。"""
        data = status_data if isinstance(status_data, dict) else self.hub.status_payload()
        dev = data.get("device") if isinstance(data.get("device"), dict) else {}
        tel = dev.get("telemetry") if isinstance(dev.get("telemetry"), dict) else {}
        rstate = data.get("rules_state") if isinstance(data.get("rules_state"), dict) else {}
        compact_props = {
            "device": {"telemetry": dict(tel)},
            "rules_state": {
                "rh_pct": rstate.get("rh_pct"),
                "health_score": rstate.get("health_score"),
                "sensor_fault": rstate.get("sensor_fault"),
            },
        }
        return {
            "msg_id": secrets.token_hex(6),
            "ts": round(time.time(), 3),
            "device_id": self.device_id,
            "replayed": True,
            "properties": compact_props,
        }

    def flush_offline_spool(self) -> tuple[int, int]:
        """按时间顺序将本地离线缓存补传至云端，返回 (补传遥测条数, 补传事件条数)。"""
        with self._lock:
            if self._flushing_spool or not self._connected or not self._offline_spool:
                return (0, 0)
            self._flushing_spool = True

        n_prop = 0
        n_evt = 0
        try:
            while not self._stopping:
                with self._lock:
                    if not self._connected or not self._offline_spool:
                        break
                    item = self._offline_spool[0]
                payload = dict(item.get("payload") or {})
                payload["replayed"] = True
                topic = str(item.get("topic") or "")
                qos = int(item.get("qos", 1))
                if not topic:
                    with self._lock:
                        if self._offline_spool:
                            self._offline_spool.popleft()
                    continue
                if not self._publish_json(topic, payload, qos=qos, retain=False):
                    # 若补传途中再次断网，立即停止并保留剩余条目待下次重连继续补传
                    break
                with self._lock:
                    if self._offline_spool and self._offline_spool[0] is item:
                        self._offline_spool.popleft()
                    if item.get("kind") == "property":
                        self._tx_props += 1
                        n_prop += 1
                    else:
                        self._tx_events += 1
                        n_evt += 1
            total = n_prop + n_evt
            with self._lock:
                snap = list(self._offline_spool)
                if total > 0:
                    self._replayed_total += total
                    self._last_replay_at = round(time.time(), 3)
            self._save_spool_unlocked(snap)
            if total > 0:
                summary_pkt = {
                    "msg_id": secrets.token_hex(6),
                    "ts": round(time.time(), 3),
                    "device_id": self.device_id,
                    "event_type": "edge_offline_replayed",
                    "severity": "INFO",
                    "title": f"边缘断网缓存补传完成（遥测 {n_prop} 条 / 事件 {n_evt} 条）",
                    "detail": f"网络恢复后已按原始时间戳自动补传 {total} 条离线本地缓存记录，剩余待传 {len(snap)} 条。",
                    "fields": {"replayed_properties": n_prop, "replayed_events": n_evt, "remaining": len(snap)},
                }
                if self._publish_json(topic_event_post(self.device_id), summary_pkt, qos=1, retain=False):
                    with self._lock:
                        self._tx_events += 1
            return (n_prop, n_evt)
        finally:
            with self._lock:
                self._flushing_spool = False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": bool(self.url),
                "connected": self._connected,
                "url": self.url,
                "device_id": self.device_id,
                "keepalive_s": self.keepalive_s,
                "tx_props": self._tx_props,
                "tx_events": self._tx_events,
                "rx_rpcs": self._rx_rpcs,
                "offline_buffered": len(self._offline_spool),
                "replayed_total": self._replayed_total,
                "last_replay_at": self._last_replay_at,
                "shadow_version": self._shadow_version,
                "last_error": self._last_error,
            }

    def start(self) -> None:
        if not self.url:
            return
        if mqtt is None:
            with self._lock:
                self._last_error = "未安装 paho-mqtt 依赖"
            return
        with self._lock:
            if self._client is not None:
                return
            self._stopping = False
            self._wake_event.clear()

        try:
            conn_cfg = parse_mqtt_url(self.url)
        except ValueError as exc:
            with self._lock:
                self._last_error = str(exc)
            return

        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.client_id,
            transport=conn_cfg["transport"],
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
        if conn_cfg["transport"] == "websockets":
            client.ws_set_options(path=conn_cfg["ws_path"])
        if conn_cfg["use_tls"]:
            client.tls_set()
            if self.tls_insecure:
                client.tls_insecure_set(True)
        if self.username:
            client.username_pw_set(self.username, self.password)

        # 连接前注册带 session_id 的 LWT 离线遗嘱：设备掉电/断网时 Broker 自动向云端发布离线状态，重连顶替旧连接时云端可精准忽略过期 LWT
        self._arm_lwt(client)
        # 缩短重连退避上限（1~5s），确保开机校时或双网恢复后秒级上线
        client.reconnect_delay_set(min_delay=1, max_delay=5)
        client.max_queued_messages_set(24)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="mqtt-rpc")
        with self._lock:
            self._client = client
            self._executor = executor

        if self.hub.controller is not None:
            try:
                self.hub.controller.add_event_listener(self._on_device_event)
            except Exception:
                pass

        try:
            client.connect_async(conn_cfg["host"], conn_cfg["port"], keepalive=self.keepalive_s)
            client.loop_start()
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
                self._client = None
            executor.shutdown(wait=False)
            return

        self._prop_thread = threading.Thread(target=self._property_loop, daemon=True, name=f"mqtt-prop-{self.device_id}")
        self._prop_thread.start()

    def stop(self) -> None:
        self._stopping = True
        self._wake_event.set()
        if self.hub.controller is not None:
            try:
                self.hub.controller.remove_event_listener(self._on_device_event)
            except Exception:
                pass

        if self._prop_thread is not None:
            self._prop_thread.join(timeout=2.5)
            self._prop_thread = None

        with self._lock:
            client = self._client
            self._client = None
            was_conn = self._connected
            self._connected = False
            executor = self._executor
            self._executor = None

        if client is not None:
            if was_conn:
                try:
                    info = client.publish(
                        topic_status_lwt(self.device_id),
                        json.dumps(
                            {
                                "msg_id": secrets.token_hex(6),
                                "ts": round(time.time(), 3),
                                "device_id": self.device_id,
                                "online": False,
                                "reason": "graceful_stop",
                            },
                            ensure_ascii=False,
                        ),
                        qos=1,
                        retain=True,
                    )
                    info.wait_for_publish(timeout=1.0)
                except Exception:
                    pass
            try:
                client.disconnect()
            except Exception:
                pass
            try:
                client.loop_stop()
            except Exception:
                pass

        if executor is not None:
            executor.shutdown(wait=False)

    def abort_unclean(self) -> None:
        """模拟设备突发断电/断网：不发送 DISCONNECT 直接关闭底层 socket，触发 Broker LWT 遗嘱。"""
        self._stopping = True
        self._wake_event.set()
        if self.hub.controller is not None:
            try:
                self.hub.controller.remove_event_listener(self._on_device_event)
            except Exception:
                pass
        if self._prop_thread is not None:
            self._prop_thread.join(timeout=2.0)
            self._prop_thread = None

        with self._lock:
            client = self._client
            self._client = None
            self._connected = False
            executor = self._executor
            self._executor = None

        if client is not None:
            # 标记网络线程立即退出，防止自动重连，并直接强制关闭底层 TCP 套接字
            try:
                client._thread_terminate = True  # type: ignore[attr-defined]
            except Exception:
                pass
            try:
                sock = client.socket()
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    sock.close()
            except Exception:
                pass
            try:
                client.loop_stop()
            except Exception:
                pass

        if executor is not None:
            executor.shutdown(wait=False)

    # ==================== Paho 回调 ====================

    def trigger_reconnect(self) -> None:
        """系统时钟刚跳变或网卡刚就绪时，主动触发 Paho 立即重连（不苦等退避周期）。"""
        with self._lock:
            if self._connected or self._stopping or self._client is None:
                return
            client = self._client
        try:
            client.reconnect_delay_set(min_delay=1, max_delay=5)
            # 通过轻量重建连接指令唤醒 Paho 后台循环立即尝试建连
            conn_cfg = parse_mqtt_url(self.url)
            client.connect_async(conn_cfg["host"], conn_cfg["port"], keepalive=self.keepalive_s)
        except Exception:
            pass

    def _notify_hub_link_changed(self) -> None:
        if self._stopping:
            return
        fn = getattr(self.hub, "notify_cloud_link_changed", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _arm_lwt(self, client, *, rotate: bool = False) -> None:
        """为当前连接注册携带独立 session_id 的 LWT 遗嘱，避免半开旧连接被顶替后误报离线。"""
        with self._lock:
            if rotate or not self._conn_session_id:
                self._conn_session_id = secrets.token_hex(6)
            sid = self._conn_session_id
        lwt_payload = json.dumps(
            {
                "msg_id": "lwt",
                "ts": 0,
                "device_id": self.device_id,
                "session_id": sid,
                "online": False,
                "reason": "lwt_disconnect",
            },
            ensure_ascii=False,
        )
        try:
            client.will_set(topic_status_lwt(self.device_id), lwt_payload, qos=1, retain=True)
        except Exception:
            pass

    @staticmethod
    def _tune_tcp_keepalive(raw_sock) -> None:
        """开启内核级 TCP Keepalive 与 TCP_NODELAY，加快半开连接收敛并降低小包延迟。"""
        sock = raw_sock
        for _ in range(4):
            if sock is None or hasattr(sock, "setsockopt"):
                break
            sock = getattr(sock, "_socket", None) or getattr(sock, "socket", None)
        if sock is None or not hasattr(sock, "setsockopt"):
            return
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except OSError:
            pass
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        for opt_name, val in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 4), ("TCP_KEEPCNT", 3)):
            opt = getattr(socket, opt_name, None)
            if opt is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, opt, val)
                except OSError:
                    pass

    def _on_connect(self, client, _userdata, _flags, reason_code, _properties=None) -> None:
        if getattr(reason_code, "is_failure", False):
            with self._lock:
                self._connected = False
                self._last_error = f"MQTT 连接被拒绝：{reason_code}"
            self._notify_hub_link_changed()
            return
        try:
            self._tune_tcp_keepalive(client.socket())
        except Exception:
            pass
        with self._lock:
            self._connected = True
            self._last_error = ""
            sid = self._conn_session_id
        self._notify_hub_link_changed()

        # 订阅云端期望影子与服务调用
        client.subscribe(
            [
                (topic_shadow_desired(self.device_id), 1),
                (topic_service_invoke(self.device_id), 1),
            ]
        )

        # 发布上线状态（携带本次连接 session_id，覆盖历史离线 LWT）
        status_now = self.hub.status_payload()
        fw = _extract_fw_version(status_now)
        self._publish_json(
            topic_status_lwt(self.device_id),
            {
                "msg_id": secrets.token_hex(6),
                "ts": round(time.time(), 3),
                "device_id": self.device_id,
                "session_id": sid,
                "name": self.device_id,
                "model": "MT-Laser-STM32F407",
                "fw_version": fw,
                "lan_ip": get_local_ipv4(),
                "online": True,
                "reason": "connect",
            },
            qos=1,
            retain=True,
        )
        # 立即上报当前影子与首帧物模型属性，并异步补传断网期间的本地缓存
        self._publish_shadow_reported(status_now)
        self._publish_property(status_now)
        with self._lock:
            has_spool = bool(self._offline_spool)
            executor = self._executor
        if has_spool and executor is not None:
            def _delayed_flush() -> None:
                time.sleep(0.25)
                try:
                    self.flush_offline_spool()
                except Exception:
                    pass
            executor.submit(_delayed_flush)
        self._wake_event.set()

    def _on_disconnect(self, client, _userdata, _disconnect_flags, reason_code, _properties=None) -> None:
        with self._lock:
            self._connected = False
            if getattr(reason_code, "is_failure", False):
                self._last_error = f"MQTT 连接断开：{reason_code}"
            elif not self._stopping:
                self._last_error = "MQTT 链路意外中断"
        # 下次自动重连前轮换 session_id，避免旧半开连接的滞后 LWT 误伤新连接
        if not self._stopping and client is not None:
            self._arm_lwt(client, rotate=True)
        self._notify_hub_link_changed()

    def _on_message(self, _client, _userdata, msg) -> None:
        topic = str(msg.topic or "")
        try:
            pkt = json.loads(bytes(msg.payload or b"").decode("utf-8"))
        except Exception:
            return
        if not isinstance(pkt, dict):
            return

        if topic == topic_shadow_desired(self.device_id):
            self._handle_shadow_desired(pkt)
        elif topic == topic_service_invoke(self.device_id):
            self._handle_service_invoke(pkt)

    # ==================== 物模型上报、影子同步与 RPC ====================

    def _publish_json(self, topic: str, payload: dict[str, Any], *, qos: int = 0, retain: bool = False) -> bool:
        with self._lock:
            client = self._client
            ok_conn = self._connected
        if client is None or not ok_conn:
            return False
        try:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            info = client.publish(topic, raw, qos=qos, retain=retain)
            return info.rc == mqtt.MQTT_ERR_SUCCESS
        except Exception:
            return False

    def _publish_property(self, status_data: dict[str, Any] | None = None) -> None:
        data = status_data if isinstance(status_data, dict) else self.hub.status_payload()
        pkt = {
            "msg_id": secrets.token_hex(6),
            "ts": round(time.time(), 3),
            "device_id": self.device_id,
            "lan_ip": get_local_ipv4(),
            "fw_version": _extract_fw_version(data),
            "properties": data,
        }
        if self._publish_json(topic_property_post(self.device_id), pkt, qos=0, retain=False):
            with self._lock:
                self._tx_props += 1

    def _publish_shadow_reported(self, status_data: dict[str, Any] | None = None) -> None:
        data = status_data if isinstance(status_data, dict) else self.hub.status_payload()
        cal = data.get("calibration") if isinstance(data.get("calibration"), dict) else {}
        with self._lock:
            reported = json.loads(json.dumps(self._shadow_config))
            ver = self._shadow_version
        if self.hub.edge_rules is not None:
            reported["rules"] = self.hub.edge_rules.get_config()
        if getattr(self.hub, "edge_vision", None) is not None:
            reported["vision"] = self.hub.edge_vision.get_config()
        reported["_meta"] = {
            "device_id": self.device_id,
            "fw_version": _extract_fw_version(data),
            "lan_ip": get_local_ipv4(),
            "region_enabled": bool((cal.get("region") or {}).get("enabled", False)),
            "z_focus_mm": (cal.get("height") or {}).get("z_focus_mm"),
        }
        self._publish_json(
            topic_shadow_reported(self.device_id),
            {
                "msg_id": secrets.token_hex(6),
                "ts": round(time.time(), 3),
                "device_id": self.device_id,
                "version": ver,
                "reported": reported,
            },
            qos=1,
            retain=True,
        )

    def _handle_shadow_desired(self, pkt: dict[str, Any]) -> None:
        desired = pkt.get("desired") if isinstance(pkt.get("desired"), dict) else None
        if not isinstance(desired, dict):
            return
        ver = pkt.get("version")
        with self._lock:
            self._shadow_config = _deep_merge(self._shadow_config, desired)
            if isinstance(ver, int) and ver >= self._shadow_version:
                self._shadow_version = ver
            else:
                self._shadow_version += 1
        self._save_shadow()
        # 与本地边缘自治规则引擎同步 rules 配置（仅安全更新阈值并持久化，绝不驱动硬件）
        if isinstance(desired.get("rules"), dict) and self.hub.edge_rules is not None:
            self.hub.edge_rules.update_config(desired["rules"], persist=True)
        if isinstance(desired.get("vision"), dict) and getattr(self.hub, "edge_vision", None) is not None:
            self.hub.edge_vision.update_config(desired["vision"], persist=True)
        # 安全合并持久化后立即回写 shadow/reported，使云端 delta 归零（绝不自动触发物理运动或激光）
        self._publish_shadow_reported()

    def publish_rule_event(self, event: dict[str, Any]) -> None:
        """将边缘自治规则引擎触发的告警/提醒事件经 QoS 1 立即上报云端。"""
        if not isinstance(event, dict):
            return
        pkt = {
            "msg_id": secrets.token_hex(6),
            "ts": round(time.time(), 3),
            "device_id": self.device_id,
            "event_type": str(event.get("event_type") or "rule_event"),
            "severity": str(event.get("severity") or "WARN").upper(),
            "title": str(event.get("title") or ""),
            "detail": str(event.get("detail") or ""),
            "fields": event.get("fields") if isinstance(event.get("fields"), dict) else {},
        }
        if self._publish_json(topic_event_post(self.device_id), pkt, qos=1, retain=False):
            with self._lock:
                self._tx_events += 1
        else:
            self._enqueue_offline("event", topic_event_post(self.device_id), pkt, qos=1)
        self._wake_event.set()

    def publish_ota_event(self, event: dict[str, Any]) -> None:
        """将远程 FOTA 进度与完成/失败事件经 QoS 1 实时上报云端；升级完成后立即刷新属性与影子。"""
        if not isinstance(event, dict):
            return
        self.publish_rule_event(event)
        ev_type = str(event.get("event_type") or "").lower()
        if ev_type == "ota_complete":
            try:
                status_now = self.hub.status_payload()
                self._publish_shadow_reported(status_now)
                self._publish_property(status_now)
            except Exception:
                pass

    def _handle_service_invoke(self, pkt: dict[str, Any]) -> None:
        req_id = str(pkt.get("req_id") or pkt.get("id") or "")
        method = str(pkt.get("method") or "")
        payload = pkt.get("payload") if isinstance(pkt.get("payload"), dict) else {}
        with self._lock:
            self._rx_rpcs += 1
            executor = self._executor
        if executor is None:
            return
        executor.submit(self._run_service_invoke, req_id, method, payload)

    def _run_service_invoke(self, req_id: str, method: str, payload: dict[str, Any]) -> None:
        res = execute_hub_rpc_envelope(self.hub, method, payload)
        reply = {
            "req_id": req_id,
            "msg_id": secrets.token_hex(6),
            "ts": round(time.time(), 3),
            "device_id": self.device_id,
            "method": method,
            **res,
        }
        self._publish_json(topic_service_reply(self.device_id), reply, qos=1, retain=False)
        self._wake_event.set()

    def _on_device_event(self, code: str, detail: str, kv: dict) -> None:
        upper = str(code or "EVENT").upper()
        severity = "CRITICAL" if any(k in upper for k in ("ESTOP", "FAULT", "OVERTEMP", "COLLISION")) else "INFO"
        pkt = {
            "msg_id": secrets.token_hex(6),
            "ts": round(time.time(), 3),
            "device_id": self.device_id,
            "event_type": upper,
            "severity": severity,
            "detail": str(detail or ""),
            "fields": kv if isinstance(kv, dict) else {},
        }
        if self._publish_json(topic_event_post(self.device_id), pkt, qos=1, retain=False):
            with self._lock:
                self._tx_events += 1
        else:
            self._enqueue_offline("event", topic_event_post(self.device_id), pkt, qos=1)
        self._wake_event.set()

    def _property_loop(self) -> None:
        while not self._stopping:
            self._wake_event.wait(timeout=self.property_interval_s)
            self._wake_event.clear()
            if self._stopping:
                break
            if self._connected:
                try:
                    self._publish_property()
                except Exception:
                    pass
            else:
                now_mono = time.monotonic()
                if (now_mono - self._last_offline_prop_mono) >= self.offline_prop_interval_s:
                    self._last_offline_prop_mono = now_mono
                    try:
                        compact_pkt = self._build_compact_offline_property()
                        self._enqueue_offline("property", topic_property_post(self.device_id), compact_pkt, qos=1)
                    except Exception:
                        pass
