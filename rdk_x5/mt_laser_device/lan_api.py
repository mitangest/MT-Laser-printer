"""RDK X5 局域网指挥服务（aiohttp :8090 HTTP + WS 10 Hz + 6 位 PIN 配对 + mDNS + MJPEG 实时流）。

架构分层：
  - `DeviceHubService`：与传输层完全解耦的设备聚合业务门面（控制器/标定/队列/摄像头/延时摄影）。
  - `TransportAdapter`：传输层抽象接口；当前由 `LanApiServer` 实现局域网服务，
    未来 M5 公网中继仅需实现 `CloudRelayAdapter(TransportAdapter)` 即可零重构接入。
"""
from __future__ import annotations

import abc
import asyncio
import io
import json
import os
import secrets
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from .calibration import CalibrationError
from .job_queue import JobValidationError
from .mt_job import MtJobError, WORK_Z_MIN_MM
from .usb_link import LinkError, Rejected

DEFAULT_AUTH_PATH = Path.home() / ".config" / "mt-laser-device" / "lan_auth.json"
DEFAULT_LAN_PORT = 8090
MAX_MJPEG_CLIENTS = 2
MDNS_SERVICE_TYPE = "_mtlaser._tcp.local."


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def get_local_ipv4() -> str:
    """探测本机局域网出口 IPv4 地址（不发送真实数据包）。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


class PairingStore:
    """6 位配对码与持久化 Bearer Token 认证库。"""

    def __init__(self, path: str | Path | None = None, device_id: str | None = None):
        self.path = Path(path) if path else DEFAULT_AUTH_PATH
        self.lock = threading.RLock()
        self.device_id = device_id or f"mt-laser-{socket.gethostname()}"
        self.pin = self._gen_pin()
        self.pin_updated_at = _iso_now()
        self.tokens: dict[str, dict] = {}
        self.load()

    @staticmethod
    def _gen_pin() -> str:
        return f"{secrets.randbelow(1000000):06d}"

    def load(self) -> None:
        with self.lock:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return
            if not isinstance(raw, dict):
                return
            if isinstance(raw.get("device_id"), str) and raw["device_id"]:
                self.device_id = raw["device_id"]
            if isinstance(raw.get("tokens"), dict):
                self.tokens = {
                    str(k): dict(v)
                    for k, v in raw["tokens"].items()
                    if isinstance(k, str) and isinstance(v, dict)
                }

    def save(self) -> bool:
        with self.lock:
            payload = {"device_id": self.device_id, "tokens": self.tokens}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def refresh_pin(self) -> str:
        with self.lock:
            self.pin = self._gen_pin()
            self.pin_updated_at = _iso_now()
            return self.pin

    def get_pin(self) -> str:
        with self.lock:
            return self.pin

    def pair(self, pin: str, client_name: str = "PC Client") -> dict:
        clean_pin = str(pin or "").strip()
        with self.lock:
            if not secrets.compare_digest(clean_pin, self.pin):
                raise PermissionError("配对码错误，请核对 RDK 屏幕上的 6 位配对码")
            token = secrets.token_hex(24)
            self.tokens[token] = {
                "client_name": str(client_name or "PC Client")[:48],
                "created_at": _iso_now(),
                "last_seen": _iso_now(),
            }
            # 配对成功后自动轮换新 PIN 防止旧码复用
            self.pin = self._gen_pin()
            self.pin_updated_at = _iso_now()
            dev_id = self.device_id
        self.save()
        return {"token": token, "device_id": dev_id, "client_name": str(client_name or "PC Client")[:48]}

    def verify(self, token: str | None) -> bool:
        if not token:
            return False
        with self.lock:
            entry = self.tokens.get(str(token))
            if entry is None:
                return False
            entry["last_seen"] = _iso_now()
            return True

    def revoke_all(self) -> None:
        with self.lock:
            self.tokens.clear()
        self.save()

    def summary(self) -> dict:
        with self.lock:
            return {
                "device_id": self.device_id,
                "pin": self.pin,
                "pin_updated_at": self.pin_updated_at,
                "paired_clients": len(self.tokens),
            }


class DeviceHubService:
    """传输无关的 RDK X5 设备聚合服务门面（局域网 LAN 与未来公网中继共享）。"""

    def __init__(
        self,
        controller,
        calibration,
        job_queue,
        camera=None,
        timelapse=None,
        gallery=None,
        pairing: PairingStore | None = None,
    ):
        self.controller = controller
        self.calibration = calibration
        self.job_queue = job_queue
        self.camera = camera
        self.timelapse = timelapse
        self.gallery = gallery
        self.pairing = pairing or PairingStore()
        self._lan_port = DEFAULT_LAN_PORT
        self.cloud_relay = None
        self.mqtt_relay = None
        self.edge_rules = None
        self.edge_vision = None
        self.fota_manager = None
        self._jpeg_cache_lock = threading.Lock()
        self._jpeg_cache_key: tuple[float, int] | None = None
        self._jpeg_cache_bytes: bytes = b""
        # 设备端故障声光屏与急停互锁联动状态（非失联故障触发硬件急停并锁定电机与激光；失联故障仅云端离线隔离，边缘自治不锁本地电机）
        self._fault_drill_lock = threading.RLock()
        self._fault_drill: dict | None = None
        self._fault_drill_rgb_changed: bool = False
        self._fault_drill_fan_opened: bool = False
        self._fault_drill_buzzer_on: bool = False
        self._fault_drill_locked_motors: bool = False
        # 真实云端链路离线监测与声光屏边缘自治联动状态（绝不锁电机、绝不拉响蜂鸣器警报、绝不中断本地打印）
        self._cloud_link_lock = threading.RLock()
        self._cloud_link_init_mono: float | None = None
        self._cloud_ever_connected: bool = False
        self._cloud_down_since_mono: float | None = None
        self._cloud_offline_active: bool = False
        self._cloud_offline_started_at: float = 0.0
        self._cloud_offline_rgb_changed: bool = False
        self._cloud_offline_rgb_pending: bool = False
        self._cloud_offline_reason: str = ""
        self._cloud_recovered_until_mono: float = 0.0
        self._cloud_offline_boot_grace_s: float = 10.0
        self._cloud_offline_debounce_s: float = 2.0
        self._cloud_last_wall_ts: float = time.time()
        self._cloud_last_mono_ts: float = time.monotonic()
        self._cloud_last_ipv4: str = ""
        self._cloud_link_stop_ev = threading.Event()
        self._cloud_link_thread: threading.Thread | None = None

    def set_lan_port(self, port: int) -> None:
        self._lan_port = int(port)

    def set_cloud_relay(self, relay) -> None:
        self.cloud_relay = relay
        if relay is not None:
            with self._cloud_link_lock:
                if self._cloud_link_init_mono is None:
                    self._cloud_link_init_mono = time.monotonic()

    def set_mqtt_relay(self, relay) -> None:
        self.mqtt_relay = relay
        if relay is not None:
            with self._cloud_link_lock:
                if self._cloud_link_init_mono is None:
                    self._cloud_link_init_mono = time.monotonic()

    def set_edge_rules(self, engine) -> None:
        self.edge_rules = engine

    def set_edge_vision(self, sentinel) -> None:
        self.edge_vision = sentinel

    def set_fota_manager(self, manager) -> None:
        self.fota_manager = manager

    def status_payload(self) -> dict:
        dev = self.controller.snapshot() if self.controller is not None else {}
        # 日志仅保留最近 40 条以控制 WS 10 Hz 负载
        if "logs" in dev and isinstance(dev["logs"], list):
            dev["logs"] = dev["logs"][-40:]
        cam = self.camera.snapshot() if self.camera is not None else {"status": "off", "tier": "T0"}
        tl = self.timelapse.snapshot() if self.timelapse is not None else {"active": False, "paused": False}
        cal = self.calibration.snapshot() if self.calibration is not None else {}
        jq = self.job_queue.snapshot() if self.job_queue is not None else {}
        rules_state = self.edge_rules.snapshot() if self.edge_rules is not None else {}
        rules_cfg = self.edge_rules.get_config() if self.edge_rules is not None else {}
        vision_state = self.edge_vision.snapshot() if self.edge_vision is not None else {"enabled": False}
        vision_cfg = self.edge_vision.get_config() if self.edge_vision is not None else {}
        health_score = int(rules_state.get("health_score", 100)) if rules_state else (100 if dev.get("connection") == "ready" else 60)
        if vision_state.get("fire_alert_active"):
            health_score = min(health_score, 25)
        elif vision_state.get("smoke_alert_active"):
            health_score = min(health_score, 65)
        return {
            "device": dev,
            "calibration": cal,
            "queue": jq,
            "camera": cam,
            "timelapse": tl,
            "lan": {
                "ip": get_local_ipv4(),
                "port": self._lan_port,
                "device_id": self.pairing.device_id,
                "paired_clients": self.pairing.summary()["paired_clients"],
                "local_maintenance_lock": bool(dev.get("local_maintenance_lock", False)),
            },
            "cloud": self.cloud_relay.snapshot() if self.cloud_relay is not None else {"enabled": False, "connected": False},
            "mqtt": self.mqtt_relay.snapshot() if self.mqtt_relay is not None else {"enabled": False, "connected": False},
            "rules_state": rules_state,
            "rules_config": rules_cfg,
            "vision_state": vision_state,
            "vision_config": vision_cfg,
            "health_score": health_score,
            "fota": self.fota_manager.snapshot() if self.fota_manager is not None else {"active": False, "task": None},
            "fault_drill": self.get_active_fault_drill(),
            "cloud_alert": self.get_cloud_link_alert(),
        }

    # ==================== 真实云端离线监测与 RDK 本地声光屏边缘自治联动 ====================

    def _is_active_motion(self, dev_snap: dict | None = None) -> bool:
        snap = dev_snap if isinstance(dev_snap, dict) else (self.controller.snapshot() if self.controller is not None else {})
        tel = snap.get("telemetry") if isinstance(snap.get("telemetry"), dict) else {}
        st_code = str(tel.get("STATE") or "IDLE").upper()
        zs_code = str(tel.get("ZS") or "IDLE").upper()
        try:
            laser_pm = float(tel.get("LASER") or 0)
        except (TypeError, ValueError):
            laser_pm = 0.0
        jq_snap = self.job_queue.snapshot() if self.job_queue is not None else {}
        strm_st = str(((jq_snap.get("streamer") or {}).get("status")) or "idle").lower()
        return bool(
            laser_pm > 0.0
            or st_code in ("PRINT", "RUN", "HOMING", "DEMO")
            or zs_code == "HOME"
            or strm_st in ("preparing", "prefilling", "running", "pausing", "paused")
        )

    def _record_controller_notice(self, text: str) -> None:
        ctrl = self.controller
        if ctrl is None:
            return
        msg_fn = getattr(ctrl, "_message", None)
        if callable(msg_fn):
            try:
                msg_fn(str(text))
            except Exception:
                pass

    def start_cloud_link_monitor(self, interval_s: float = 1.0) -> None:
        """启动 1 Hz 轻量后台线程，实时监测云端真实断网并联动 RDK 灯环、触屏横幅与离线恢复。"""
        with self._cloud_link_lock:
            if self._cloud_link_thread is not None and self._cloud_link_thread.is_alive():
                return
            self._cloud_link_stop_ev.clear()
            if self._cloud_link_init_mono is None:
                self._cloud_link_init_mono = time.monotonic()
            iv = max(0.25, min(5.0, float(interval_s)))

            def _worker() -> None:
                while not self._cloud_link_stop_ev.wait(timeout=iv):
                    try:
                        self.sync_cloud_link_state()
                    except Exception:
                        pass

            self._cloud_link_thread = threading.Thread(
                target=_worker, daemon=True, name="cloud-link-monitor"
            )
            self._cloud_link_thread.start()

    def stop_cloud_link_monitor(self) -> None:
        """优雅停止云端真离线监测线程（应在关闭 MQTT/WSS 之前调用，避免退出时误触发离线灯效）。"""
        self._cloud_link_stop_ev.set()
        with self._cloud_link_lock:
            th = self._cloud_link_thread
            self._cloud_link_thread = None
        if th is not None:
            th.join(timeout=2.0)

    def notify_cloud_link_changed(self) -> None:
        """由 CloudRelayAdapter / MqttRelayAdapter 在连接状态翻转瞬间即时回调。"""
        if self._cloud_link_stop_ev.is_set():
            return
        try:
            self.sync_cloud_link_state()
        except Exception:
            pass

    def trigger_fast_cloud_reconnect(self) -> None:
        """唤醒尚未连上的 MQTT 与 WSS 中继跳过退避立即重连（适配开机校时跳变与网卡热插拔）。"""
        for relay in (self.mqtt_relay, self.cloud_relay):
            if relay is None:
                continue
            fn = getattr(relay, "trigger_reconnect", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def sync_cloud_link_state(self, now_mono: float | None = None) -> dict:
        """评估 RDK 真实云端连接状态并安全执行灯环切换、屏幕唤醒及断网恢复归绿。"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        mqtt_snap = self.mqtt_relay.snapshot() if self.mqtt_relay is not None else {"enabled": False, "connected": False}
        wss_snap = self.cloud_relay.snapshot() if self.cloud_relay is not None else {"enabled": False, "connected": False}
        has_mqtt = bool(mqtt_snap.get("enabled"))
        has_wss = bool(wss_snap.get("enabled"))
        if not has_mqtt and not has_wss:
            return {"enabled": False, "offline": False}

        mqtt_ok = has_mqtt and bool(mqtt_snap.get("connected"))
        wss_ok = has_wss and bool(wss_snap.get("connected"))
        any_connected = mqtt_ok or wss_ok

        # 感知系统时钟大幅跳变（如开机 NTP 刚把 2000-01-01 校回当前年份）或本机新拿到真实局域网 IP：
        # 立即唤醒断连通道跳过退避重连，避免开机白等十余秒
        need_fast_reconnect = False
        now_wall = time.time()
        cur_ip = get_local_ipv4() if not any_connected else ""
        with self._cloud_link_lock:
            wall_dt = now_wall - self._cloud_last_wall_ts
            mono_dt = now - self._cloud_last_mono_ts
            self._cloud_last_wall_ts = now_wall
            self._cloud_last_mono_ts = now
            if not any_connected:
                if abs(wall_dt - mono_dt) > 5.0:
                    need_fast_reconnect = True
                if cur_ip and cur_ip != "127.0.0.1" and cur_ip != self._cloud_last_ipv4:
                    need_fast_reconnect = True
                if cur_ip:
                    self._cloud_last_ipv4 = cur_ip
        if need_fast_reconnect:
            self.trigger_fast_cloud_reconnect()

        need_send_rgb_offline = False
        need_send_rgb_auto = False
        need_wake = False
        log_msg: str | None = None

        with self._cloud_link_lock:
            if any_connected:
                self._cloud_ever_connected = True
                self._cloud_down_since_mono = None
                if self._cloud_offline_active:
                    self._cloud_offline_active = False
                    self._cloud_offline_rgb_pending = False
                    self._cloud_recovered_until_mono = now + 4.5
                    if self._cloud_offline_rgb_changed:
                        need_send_rgb_auto = True
                        self._cloud_offline_rgb_changed = False
                    buffered = int(mqtt_snap.get("offline_buffered") or 0)
                    log_msg = (
                        f"[边缘自治] 云端链路已恢复在线，灯环已恢复状态联动"
                        f"{f'，正在自动补传 {buffered} 条离线缓存' if buffered > 0 else ''}"
                    )
            else:
                if self._cloud_down_since_mono is None:
                    self._cloud_down_since_mono = now
                wait_s = self._cloud_offline_debounce_s if self._cloud_ever_connected else self._cloud_offline_boot_grace_s
                if (now - self._cloud_down_since_mono) >= wait_s:
                    reason = (
                        str(mqtt_snap.get("last_error") or "").strip()
                        or str(wss_snap.get("last_error") or "").strip()
                        or "云端 MQTT / WSS 上行链路均已中断"
                    )
                    self._cloud_offline_reason = reason[:120]
                    if not self._cloud_offline_active:
                        self._cloud_offline_active = True
                        self._cloud_offline_started_at = time.time()
                        self._cloud_offline_rgb_pending = True
                        self._cloud_recovered_until_mono = 0.0
                        need_wake = True
                        log_msg = f"[边缘自治] 检测到云端真离线（{self._cloud_offline_reason}），已启用紫红呼吸警示灯环与本地离线缓存（不锁电机）"
                    if self._cloud_offline_rgb_pending:
                        need_send_rgb_offline = True

        # 避免与高优先级故障演练抢占灯环；仅在无激活演练时操作灯环
        has_drill = self.get_active_fault_drill() is not None
        if need_wake and self.controller is not None and hasattr(self.controller, "wake"):
            try:
                self.controller.wake()
            except Exception:
                pass

        if need_send_rgb_auto and not has_drill:
            self._send_safe_fault_indicator_cmd("RGB=AUTO")

        if need_send_rgb_offline and not has_drill:
            dev_snap = self.controller.snapshot() if self.controller is not None else {}
            is_ready = str(dev_snap.get("connection") or "").lower() == "ready"
            if is_ready and not self._is_active_motion(dev_snap):
                if self._send_safe_fault_indicator_cmd("RGB=BREATH,168,40,255,210"):
                    with self._cloud_link_lock:
                        if self._cloud_offline_active:
                            self._cloud_offline_rgb_changed = True
                            self._cloud_offline_rgb_pending = False

        if log_msg:
            self._record_controller_notice(log_msg)

        with self._cloud_link_lock:
            return {
                "enabled": True,
                "offline": self._cloud_offline_active,
                "rgb_changed": self._cloud_offline_rgb_changed,
                "reason": self._cloud_offline_reason,
            }

    def get_cloud_link_alert(self, now_mono: float | None = None) -> dict | None:
        """返回面向 RDK 触屏与状态接口的真实云端离线 / 刚恢复横幅元数据。"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        mqtt_snap = self.mqtt_relay.snapshot() if self.mqtt_relay is not None else {}
        buffered = int(mqtt_snap.get("offline_buffered") or 0)
        replayed = int(mqtt_snap.get("replayed_total") or 0)

        with self._cloud_link_lock:
            if self._cloud_offline_active:
                started = float(self._cloud_offline_started_at or time.time())
                elapsed_s = max(0, int(round(time.time() - started)))
                reason = self._cloud_offline_reason or "双网/云端上行通道中断"
                return {
                    "state": "offline",
                    "pdm_code": "离线自治",
                    "badge_text": "云端离线",
                    "banner_bg": "#6b21a8",
                    "banner_border": "#d8b4fe",
                    "banner_title": f"云端链路已离线 · 边缘自治运行中（已断联 {elapsed_s}s）",
                    "banner_sub": f"本地操控与安全保护正常（不锁电机） · 离线缓存 {buffered} 条待补传 · 原因：{reason}",
                    "offline_s": elapsed_s,
                    "offline_buffered": buffered,
                    "reason": reason,
                    "started_at": started,
                }
            if now < self._cloud_recovered_until_mono:
                return {
                    "state": "recovered",
                    "pdm_code": "已重连",
                    "badge_text": None,
                    "banner_bg": "#15803d",
                    "banner_border": "#86efac",
                    "banner_title": "云端链路已恢复在线 · 64珠灯环已归绿",
                    "banner_sub": f"边缘断网续传已触发（累计补传 {replayed} 条，剩余待补传 {buffered} 条）",
                    "offline_buffered": buffered,
                    "replayed_total": replayed,
                }
        return None

    # ==================== 设备端无损故障声光屏表现（绝不驱动电机或点亮激光） ====================

    def _send_safe_fault_indicator_cmd(self, cmd: str) -> bool:
        """仅放行安全警示外设指令（RGB 灯环、排烟风扇与蜂鸣器警报），严格禁止任何运动或激光命令。"""
        clean = str(cmd or "").strip().upper()
        if not (clean.startswith("RGB=") or clean in ("FAN=0", "FAN=1", "BUZZ=ALARM", "BUZZ=OFF", "BUZZ=BEEP")):
            return False
        ctrl = self.controller
        if ctrl is None:
            return False
        if hasattr(ctrl, "execute_sync"):
            for attempt in range(2):
                try:
                    ctrl.execute_sync(clean, timeout=1.5, allow_inhibited=True)
                    return True
                except Exception as exc:
                    if attempt == 0 and "正在执行" in str(exc):
                        time.sleep(0.15)
                        continue
                    break
        # 兼容未实现 execute_sync 的预览/单测桩控制器
        try:
            if clean in ("FAN=0", "FAN=1") and hasattr(ctrl, "set_fan"):
                return bool(ctrl.set_fan(clean == "FAN=1"))
            if clean.startswith("RGB=") and hasattr(ctrl, "set_rgb"):
                parts = clean[4:].split(",")
                mode = parts[0]
                if mode in ("AUTO", "OFF", "RESUME"):
                    return bool(ctrl.set_rgb(mode))
                if len(parts) >= 4:
                    bri = int(parts[4]) if len(parts) >= 5 else None
                    return bool(ctrl.set_rgb(mode, int(parts[1]), int(parts[2]), int(parts[3]), brightness=bri))
        except Exception:
            return False
        return False

    def _send_fault_estop_cmd(self, was_active: bool = False) -> bool:
        """向控制器与 STM32 下发安全急停（仅停机关光抱闸，绝不驱动电机移动或点亮激光）。"""
        ctrl = self.controller
        if ctrl is None:
            return False
        if was_active and hasattr(ctrl, "stop_motion"):
            try:
                ctrl.stop_motion(emergency=True)
                time.sleep(0.12)
                return True
            except Exception:
                pass
        if hasattr(ctrl, "execute_sync"):
            for attempt in range(2):
                try:
                    ctrl.execute_sync("ESTOP", timeout=1.5, allow_inhibited=True)
                    return True
                except Exception as exc:
                    if attempt == 0 and "正在执行" in str(exc):
                        time.sleep(0.15)
                        continue
                    break
        if hasattr(ctrl, "stop_motion"):
            try:
                ctrl.stop_motion(emergency=True)
                return True
            except Exception:
                return False
        return False

    def _require_fault_drill_unlocked(self, action_label: str = "电机与激光控制") -> None:
        """非失联故障演练激活期间严格阻断一切电机运动、出光与手动解锁操作。"""
        drill = self.get_active_fault_drill()
        if drill is not None and bool(drill.get("motor_locked", drill.get("fault_type") != "edge_link_drop")):
            label = str(drill.get("badge_text") or drill.get("fault_type") or "故障急停")
            raise PermissionError(f"故障演练急停锁定中（{label}），已禁止{action_label}，请先在管理员端排除故障")
        if self.controller is not None and getattr(self.controller, "is_fault_drill_locked", lambda: False)():
            reason = getattr(self.controller, "fault_drill_lock_reason", lambda: "")() or "故障急停"
            raise PermissionError(f"故障演练急停锁定中（{reason}），已禁止{action_label}，请先在管理员端排除故障")

    def get_active_fault_drill(self) -> dict | None:
        expired = False
        with self._fault_drill_lock:
            rec = self._fault_drill
            if rec is None:
                return None
            rem = float(rec.get("expires_mono", 0.0)) - time.monotonic()
            if rem <= 0.0:
                expired = True
            else:
                out = {k: v for k, v in rec.items() if k != "expires_mono"}
                out["remaining_s"] = max(0, int(round(rem)))
                return out
        if expired:
            self.clear_fault_drill(reason="ttl_expired")
        return None

    def clear_fault_drill(self, reason: str = "manual") -> dict:
        with self._fault_drill_lock:
            had_drill = self._fault_drill is not None
            need_rgb = self._fault_drill_rgb_changed
            need_fan = self._fault_drill_fan_opened
            need_buzzer = self._fault_drill_buzzer_on
            was_locked = self._fault_drill_locked_motors
            self._fault_drill = None
            self._fault_drill_rgb_changed = False
            self._fault_drill_fan_opened = False
            self._fault_drill_buzzer_on = False
            self._fault_drill_locked_motors = False
        effects: list[str] = []
        ctrl = self.controller
        if ctrl is not None and hasattr(ctrl, "set_fault_drill_lock"):
            lock_res = ctrl.set_fault_drill_lock(False)
            if was_locked or lock_res.get("was_locked"):
                effects.append("电机急停锁定已解除")
        elif was_locked:
            effects.append("电机急停锁定已解除")
        if need_buzzer and self._send_safe_fault_indicator_cmd("BUZZ=OFF"):
            effects.append("蜂鸣器警报已静音")
        with self._cloud_link_lock:
            still_real_offline = self._cloud_offline_active
            if still_real_offline:
                self._cloud_offline_rgb_pending = True
        if need_rgb and not still_real_offline and self._send_safe_fault_indicator_cmd("RGB=AUTO"):
            effects.append("64珠灯环恢复绿光")
        if need_fan and self._send_safe_fault_indicator_cmd("FAN=0"):
            effects.append("排烟风扇已停转")
        if had_drill:
            effects.append("RDK 触屏告警横幅已清除")
        if still_real_offline:
            try:
                self.sync_cloud_link_state()
            except Exception:
                pass
        return {
            "ok": True,
            "action": "cleared",
            "reason": reason,
            "had_active": had_drill,
            "motor_unlocked": bool(was_locked),
            "effects": effects,
        }

    def apply_fault_drill(self, payload: dict | None) -> dict:
        body = payload if isinstance(payload, dict) else {}
        ftype = str(body.get("fault_type") or body.get("action") or "").strip().lower()
        if ftype in ("clear", "clear_all", "reset", "recover", "none", ""):
            return self.clear_fault_drill(reason="remote_clear")

        profiles = {
            "xy_motor_mismatch": {
                "rgb_cmd": "RGB=BREATH,255,35,0,235",
                "rgb_label": "64珠灯环红橙警示闪烁",
                "need_fan": False,
                "need_buzzer": True,
                "lock_motors": True,
                "pdm_code": "WO-PDM-XY",
                "badge_text": "XY 电流失配·急停锁",
                "banner_bg": "#b91c1c",
                "banner_title": "CoreXY M1 相电流过载/双轴失配（754 vs 192 mA）",
                "banner_sub": "【电机已急停锁定】工单 WO-PDM-XY · 请核查同步带张力与 Emm42 位置环 PID (18000/10/18000)",
            },
            "sht4x_disconnect": {
                "rgb_cmd": "RGB=BREATH,255,140,0,220",
                "rgb_label": "64珠灯环琥珀橙警示闪烁",
                "need_fan": False,
                "need_buzzer": True,
                "lock_motors": True,
                "pdm_code": "WO-PDM-ENV",
                "badge_text": "传感断线·急停锁",
                "banner_bg": "#c2410c",
                "banner_title": "SHT4x 温湿度传感断线（I2C 无应答 · TEMP/RH=NA）",
                "banner_sub": "【电机已急停锁定】工单 WO-PDM-ENV · 请核查 PB8/PB9 I2C 上拉与腔体探头接插件",
            },
            "cavity_overtemp": {
                "rgb_cmd": "RGB=SOLID,255,10,10,250",
                "rgb_label": "64珠灯环高亮全红警示",
                "need_fan": True,
                "need_buzzer": True,
                "lock_motors": True,
                "pdm_code": "WO-PDM-ENV",
                "badge_text": "过温急停·已锁机",
                "banner_bg": "#991b1b",
                "banner_title": "腔体严重过温 58.6°C（突破 55°C 急停红线）",
                "banner_sub": "【电机已急停锁定】工单 WO-PDM-ENV · 已联动开启物理排烟风扇并锁止出光，请核查散热风道",
            },
            "edge_link_drop": {
                "rgb_cmd": "RGB=BREATH,168,40,255,210",
                "rgb_label": "64珠灯环紫红呼吸警示",
                "need_fan": False,
                "need_buzzer": False,
                "lock_motors": False,
                "pdm_code": "WO-NET-OFFLINE",
                "badge_text": "云端离线",
                "banner_bg": "#6b21a8",
                "banner_title": "工业云上行链路中断（MQTT LWT 离线隔离）",
                "banner_sub": "工单 WO-NET-OFFLINE · 本地边缘自治不锁电机，云端远控已安全隔离，请核查双网链路",
            },
        }
        prof = profiles.get(ftype)
        if prof is None:
            raise ValueError(f"不支持的设备端故障表现类型：{ftype}")

        lock_motors = bool(prof["lock_motors"])
        dev_snap = self.controller.snapshot() if self.controller is not None else {}
        tel = dev_snap.get("telemetry") if isinstance(dev_snap.get("telemetry"), dict) else {}
        st_code = str(tel.get("STATE") or "IDLE").upper()
        zs_code = str(tel.get("ZS") or "IDLE").upper()
        try:
            laser_pm = float(tel.get("LASER") or 0)
        except (TypeError, ValueError):
            laser_pm = 0.0
        jq_snap = self.job_queue.snapshot() if self.job_queue is not None else {}
        strm_st = str(((jq_snap.get("streamer") or {}).get("status")) or "idle").lower()
        is_active_motion = bool(
            laser_pm > 0.0
            or st_code in ("PRINT", "RUN", "HOMING", "DEMO")
            or zs_code == "HOME"
            or strm_st in ("preparing", "prefilling", "running", "pausing", "paused")
        )

        if self.controller is not None and hasattr(self.controller, "wake"):
            try:
                self.controller.wake()
            except Exception:
                pass

        try:
            ttl_s = max(60.0, min(1800.0, float(body.get("ttl_s", 600.0))))
        except (TypeError, ValueError):
            ttl_s = 600.0

        with self._fault_drill_lock:
            prev_fan_opened = self._fault_drill_fan_opened
            prev_buzzer_on = self._fault_drill_buzzer_on
            prev_locked_motors = self._fault_drill_locked_motors

        effects: list[str] = []
        # 非失联故障：先中止活动打印并下发硬件急停 ESTOP，再锁死本地与远端全部电机/出光入口
        if lock_motors:
            if is_active_motion and self.job_queue is not None and hasattr(self.job_queue, "abort_active"):
                try:
                    self.job_queue.abort_active(emergency=True)
                except Exception:
                    pass
            if self.controller is not None and hasattr(self.controller, "set_fault_drill_lock"):
                self.controller.set_fault_drill_lock(True, reason=prof["badge_text"])
            estop_ok = self._send_fault_estop_cmd(was_active=is_active_motion)
            effects.append("硬件急停已触发，电机与激光已锁定" if estop_ok else "电机与激光已急停锁定")
        elif prev_locked_motors or (
            self.controller is not None and getattr(self.controller, "is_fault_drill_locked", lambda: False)()
        ):
            # 切换为“网关失联 LWT”时，不锁本地电机（边缘自治）
            if self.controller is not None and hasattr(self.controller, "set_fault_drill_lock"):
                self.controller.set_fault_drill_lock(False)
            effects.append("本地电机急停锁已解除（边缘自治运行）")

        # 仅在空闲态或已急停锁定时切换灯环，避免失联演练干扰正在运行的作业灯光
        rgb_ok = False
        if lock_motors or (not is_active_motion):
            rgb_ok = self._send_safe_fault_indicator_cmd(prof["rgb_cmd"])
            if rgb_ok:
                effects.append(prof["rgb_label"])

        # 非失联故障：必须在 ESTOP 之后下发 BUZZ=ALARM（防止被 ESTOP 内部的 AppBuzzer_NotifyStop 覆盖）；失联故障不响并关闭旧警报
        buzzer_on_now = prev_buzzer_on
        if prof["need_buzzer"]:
            if self._send_safe_fault_indicator_cmd("BUZZ=ALARM"):
                buzzer_on_now = True
                effects.append("蜂鸣器急促警报已拉响")
        elif prev_buzzer_on:
            if self._send_safe_fault_indicator_cmd("BUZZ=OFF"):
                buzzer_on_now = False
                effects.append("蜂鸣器警报已静音")

        fan_opened_now = prev_fan_opened
        if prof["need_fan"]:
            already_on = str(tel.get("FAN") or "0") == "1"
            if already_on:
                effects.append("物理排烟风扇运行中")
            elif self._send_safe_fault_indicator_cmd("FAN=1"):
                fan_opened_now = True
                effects.append("物理排烟风扇已自动启动")
        elif prev_fan_opened:
            if self._send_safe_fault_indicator_cmd("FAN=0"):
                fan_opened_now = False

        effects.append("RDK 触屏红警横幅已点亮")

        rec = {
            "fault_type": ftype,
            "motor_locked": lock_motors,
            "pdm_code": str(body.get("pdm_code") or prof["pdm_code"]),
            "badge_text": prof["badge_text"],
            "banner_bg": prof["banner_bg"],
            "banner_title": str(body.get("fault_summary") or prof["banner_title"]),
            "banner_sub": prof["banner_sub"],
            "effects": list(effects),
            "triggered_at": time.time(),
            "ttl_s": int(ttl_s),
            "expires_mono": time.monotonic() + ttl_s,
        }
        with self._fault_drill_lock:
            self._fault_drill = rec
            if rgb_ok or lock_motors:
                self._fault_drill_rgb_changed = True
            self._fault_drill_fan_opened = fan_opened_now
            self._fault_drill_buzzer_on = buzzer_on_now
            self._fault_drill_locked_motors = lock_motors
        # 故障演练接管灯环后，释放真实离线对灯环的占用标记，演练清除时再按需恢复
        if rgb_ok:
            with self._cloud_link_lock:
                self._cloud_offline_rgb_changed = False
                if self._cloud_offline_active:
                    self._cloud_offline_rgb_pending = True

        return {
            "ok": True,
            "action": "injected",
            "fault_type": ftype,
            "motor_locked": lock_motors,
            "effects": effects,
            "drill": self.get_active_fault_drill(),
        }

    def _require_remote_allowed(self, allow_when_locked: bool = False) -> None:
        if allow_when_locked:
            return
        if self.controller is not None and self.controller.is_local_maintenance_locked():
            raise PermissionError("设备已开启本地维护锁定，暂屏蔽远端操控")

    def handle_jog(self, body: dict) -> dict:
        action = str(body.get("action", "")).lower()
        if action == "estop":
            self.controller.stop_motion(emergency=True)
            if self.job_queue is not None:
                self.job_queue.abort_active(emergency=True)
            return {"ok": True, "action": "estop"}

        self._require_remote_allowed()
        if action == "stop":
            self.controller.stop_motion(emergency=False)
            return {"ok": True, "action": "stop"}
        if action == "release":
            self.controller.release_hold()
            return {"ok": True}
        if action == "fan":
            en = bool(body.get("enabled", False))
            self.controller.set_fan_sync(en)
            return {"ok": True, "enabled": en}
        if action == "laser" and int(body.get("permille", 0)) == 0:
            self.controller.aim(False, 0, sync=True)
            return {"ok": True, "permille": 0}
        # 其余全部运动、回零、点动、开弱光及解锁动作在故障演练急停锁定期间严格拦截
        self._require_fault_drill_unlocked("电机与激光操控")
        if action == "unlock":
            return {"ok": bool(self.controller.unlock_controls()), "action": "unlock"}
        if action == "home_all":
            return {"ok": bool(self.controller.home_all()), "action": "home_all"}
        if action == "home_xy":
            axes = str(body.get("axes", "XY")).upper()
            if axes not in ("XY", "X", "Y"):
                raise ValueError(f"不支持的回零轴向：{axes}")
            return {"ok": bool(self.controller.home_xy(axes)), "action": "home_xy", "axes": axes}
        if action == "home_z":
            return {"ok": bool(self.controller.home_z()), "action": "home_z"}
        if action == "probe_z":
            raise ValueError("自动接触测高功能已取消，请使用手动调焦或按板厚推算")
        if action == "laser":
            pm = int(body.get("permille", 0))
            if 5 <= pm <= 50:
                self.controller.aim(True, pm, sync=True)
                return {"ok": True, "permille": pm}
            raise ValueError("远程手动点亮仅允许 0（关光）或 5..50‰ 安全弱光定位")
        if action == "step":
            dx = float(body.get("dx", 0.0))
            dy = float(body.get("dy", 0.0))
            rpm = int(body.get("rpm", 45))
            ok = self.controller.step(dx, dy, rpm)
            return {"ok": bool(ok)}
        if action == "z_step":
            dz = float(body.get("dz_mm", 0.0))
            rpm = int(body.get("rpm", 35))
            tel = self.controller.snapshot().get("telemetry") or {}
            try:
                cur_z = float(tel["ZM"]) if "ZM" in tel else float(tel.get("ZT", 0.0)) * 12.0
            except (TypeError, ValueError):
                cur_z = 0.0
            target_z = round(max(WORK_Z_MIN_MM, min(0.0, cur_z + dz)), 2)
            self.controller.z_goto(target_z, rpm=rpm, sync=True)
            return {"ok": True, "z_mm": target_z}
        if action == "goto":
            x = float(body["x"])
            y = float(body["y"])
            rpm = int(body.get("rpm", 60))
            self.controller.goto_sync(x, y, rpm=rpm)
            return {"ok": True}
        if action == "z_goto":
            z_mm = float(body["z_mm"])
            rpm = int(body.get("rpm", 40))
            self.controller.z_goto(z_mm, rpm=rpm, sync=True)
            return {"ok": True}
        if action == "hold":
            axis = str(body.get("axis", "XY")).upper()
            direction = str(body.get("direction", "")).upper()
            rpm = int(body.get("rpm", 35))
            default_lease = getattr(self.controller, "REMOTE_HOLD_LEASE", 0.90)
            lease_s = body.get("lease_s", default_lease)
            try:
                ok = self.controller.begin_hold(axis, direction, rpm, lease_s=lease_s)
            except TypeError:
                ok = self.controller.begin_hold(axis, direction, rpm)
            return {"ok": bool(ok)}
        if action == "renew":
            default_lease = getattr(self.controller, "REMOTE_HOLD_LEASE", 0.90)
            lease_s = body.get("lease_s", default_lease)
            try:
                active = self.controller.renew_hold(lease_s=lease_s)
            except TypeError:
                self.controller.renew_hold()
                active = True
            return {"ok": True, "active": bool(active)}
        raise ValueError(f"不支持的操控动作：{action}")

    def handle_calibration_height(self, body: dict) -> dict:
        action = str(body.get("action", "")).lower()
        if action == "auto_probe":
            raise ValueError("自动接触测高功能已取消，请使用手动调焦直锁或按板厚推算")
        if action in ("set_manual", "latch_current", "set_bed", "set_thickness", "set_focal_offset"):
            self._require_remote_allowed()
        if action == "set_manual":
            if "z_focus_mm" in body and body["z_focus_mm"] is not None:
                return self.calibration.set_manual_direct(float(body["z_focus_mm"]))
            return self.calibration.latch_current_z_as_focus(self.controller)
        if action == "latch_current":
            return self.calibration.latch_current_z_as_focus(self.controller)
        if action == "set_bed":
            return self.calibration.set_bed_reference()
        if action == "set_thickness":
            return self.calibration.set_manual_thickness(float(body["thickness_mm"]))
        if action == "set_focal_offset":
            return self.calibration.set_focal_offset(float(body["focal_offset_mm"]))
        raise ValueError(f"不支持的料高标定动作：{action}")

    def handle_calibration_region(self, body: dict) -> dict:
        action = str(body.get("action", "")).lower()
        if action != "aim_off":
            self._require_remote_allowed()
            if action in ("aim_on", "trace_boundary"):
                self._require_fault_drill_unlocked("弱光瞄准与边界巡检")
        if action == "aim_on":
            return self.calibration.aim_on(
                self.controller,
                permille=int(body.get("permille", 50)),
                kind=body.get("kind"),
                inset_mm=body.get("inset_mm"),
            )
        if action == "aim_off":
            return self.calibration.aim_off(self.controller)
        if action == "record_point":
            return self.calibration.record_point(
                self.controller,
                x_mm=body.get("x_mm"),
                y_mm=body.get("y_mm"),
            )
        if action == "undo_point":
            return self.calibration.undo_point()
        if action == "clear_points":
            return self.calibration.clear_points()
        if action == "commit":
            return self.calibration.commit_region(
                points=body.get("points"),
                kind=body.get("kind"),
                inset_mm=body.get("inset_mm"),
                preset_name=str(body.get("preset_name", "")),
            )
        if action == "trace_boundary":
            return self.calibration.trace_boundary(
                self.controller,
                rpm=int(body.get("rpm", 45)),
                permille=int(body.get("permille", 50)),
                points=body.get("points"),
            )
        if action == "save_preset":
            return self.calibration.save_preset(str(body.get("name", "")))
        if action == "load_preset":
            return self.calibration.load_preset(str(body.get("name", "")))
        if action == "delete_preset":
            return self.calibration.delete_preset(str(body.get("name", "")))
        if action == "clear_region":
            return self.calibration.clear_region()
        raise ValueError(f"不支持的围栏标定动作：{action}")

    def encode_live_jpeg(self, quality: int = 72) -> tuple[bytes, float] | None:
        if self.camera is None:
            return None
        frame = self.camera.latest_preview()
        if frame is None:
            return None
        rgb_bytes, width, height, stamp = frame
        q = int(quality)
        key = (float(stamp), q)
        with self._jpeg_cache_lock:
            if self._jpeg_cache_key == key and self._jpeg_cache_bytes:
                return self._jpeg_cache_bytes, float(stamp)
        from PIL import Image

        img = Image.frombytes("RGB", (int(width), int(height)), rgb_bytes)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q, subsampling="4:2:0", optimize=False)
        data = buf.getvalue()
        with self._jpeg_cache_lock:
            self._jpeg_cache_key = key
            self._jpeg_cache_bytes = data
        return data, float(stamp)

    def get_hd_jpeg(self) -> tuple[bytes, float] | None:
        if self.camera is None:
            return None
        frame = self.camera.latest_full()
        if frame is None:
            return None
        jpeg, stamp = frame
        return bytes(jpeg), float(stamp)


class TransportAdapter(abc.ABC):
    """传输层抽象基类（LAN HTTP+WS 与未来公网 CloudRelay 共享契约）。"""

    @abc.abstractmethod
    def start(self) -> None:
        raise NotImplementedError

    @abc.abstractmethod
    def stop(self) -> None:
        raise NotImplementedError


class LanApiServer(TransportAdapter):
    """在独立后台 asyncio 线程中运行的局域网 HTTP + WebSocket + MJPEG + mDNS 服务。"""

    def __init__(
        self,
        hub: DeviceHubService,
        host: str = "0.0.0.0",
        port: int = DEFAULT_LAN_PORT,
        enable_mdns: bool = True,
    ):
        self.hub = hub
        self.host = host
        self.port = int(port)
        self.enable_mdns = bool(enable_mdns)

        self.bound_port: int = self.port
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._started = threading.Event()
        self._start_err: Exception | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._ws_clients: set[web.WebSocketResponse] = set()
        self._mjpeg_lock = threading.Lock()
        self._mjpeg_clients = 0
        self._stopping = False
        self._zeroconf = None
        self._mdns_info = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping = False
        self._started.clear()
        self._start_err = None
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="lan-api")
        self._thread.start()
        if not self._started.wait(timeout=5.0):
            raise RuntimeError("启动局域网 API 服务超时")
        if self._start_err is not None:
            raise self._start_err
        if self.hub.controller is not None:
            self.hub.controller.add_event_listener(self._on_device_event)

    def stop(self) -> None:
        self._stopping = True
        if self.hub.controller is not None:
            self.hub.controller.remove_event_listener(self._on_device_event)
        loop = self._loop
        if loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._shutdown_async(), loop)
            try:
                fut.result(timeout=4.0)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=4.0)
            self._thread = None

    def _on_device_event(self, code: str, detail: str, kv: dict) -> None:
        loop = self._loop
        if loop is None or not loop.is_running():
            return
        msg = json.dumps({"type": "event", "code": code, "detail": detail, "fields": kv}, ensure_ascii=False)
        asyncio.run_coroutine_threadsafe(self._broadcast_ws_text(msg), loop)

    async def _broadcast_ws_text(self, text: str) -> None:
        dead = []
        for ws in list(self._ws_clients):
            try:
                await ws.send_str(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._ws_clients.discard(ws)

    def _register_mdns(self) -> None:
        if not self.enable_mdns or self._stopping:
            return
        try:
            from zeroconf import ServiceInfo, Zeroconf

            ip = get_local_ipv4()
            info = ServiceInfo(
                MDNS_SERVICE_TYPE,
                f"{self.hub.pairing.device_id}.{MDNS_SERVICE_TYPE}",
                addresses=[socket.inet_aton(ip)],
                port=self.bound_port,
                properties={
                    b"device_id": self.hub.pairing.device_id.encode("utf-8"),
                    b"api_ver": b"1",
                    b"hw": b"RDK-X5",
                },
                server=f"{self.hub.pairing.device_id}.local.",
            )
            zc = Zeroconf()
            zc.register_service(info, allow_name_change=True)
            if self._stopping:
                zc.unregister_service(info)
                zc.close()
                return
            self._zeroconf = zc
            self._mdns_info = info
        except Exception:
            self._zeroconf = None
            self._mdns_info = None

    def _unregister_mdns(self) -> None:
        if self._zeroconf is not None and self._mdns_info is not None:
            try:
                self._zeroconf.unregister_service(self._mdns_info)
                self._zeroconf.close()
            except Exception:
                pass
        self._zeroconf = None
        self._mdns_info = None

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._start_async())
        except Exception as exc:
            self._start_err = exc
            self._started.set()
            return
        self._started.set()
        try:
            loop.run_forever()
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _start_async(self) -> None:
        app = web.Application(client_max_size=64 * 1024 * 1024, middlewares=[self._auth_middleware])
        app.router.add_get("/api/v1/health", self._handle_health)
        app.router.add_post("/api/v1/pair", self._handle_pair)
        app.router.add_get("/api/v1/device/status", self._handle_status)
        app.router.add_get("/api/v1/ws", self._handle_ws)

        app.router.add_get("/api/v1/jobs", self._handle_jobs_list)
        app.router.add_post("/api/v1/jobs", self._handle_jobs_upload)
        app.router.add_get("/api/v1/jobs/{job_id}", self._handle_job_detail)
        app.router.add_delete("/api/v1/jobs/{job_id}", self._handle_job_delete)
        app.router.add_get("/api/v1/jobs/{job_id}/preview.png", self._handle_job_preview)
        app.router.add_patch("/api/v1/jobs/{job_id}/order", self._handle_job_order)
        app.router.add_post("/api/v1/jobs/{job_id}/action", self._handle_job_action)

        app.router.add_get("/api/v1/calibration/height", self._handle_cal_height_get)
        app.router.add_post("/api/v1/calibration/height", self._handle_cal_height_post)
        app.router.add_get("/api/v1/calibration/region", self._handle_cal_region_get)
        app.router.add_put("/api/v1/calibration/region", self._handle_cal_region_put)
        app.router.add_post("/api/v1/calibration/region", self._handle_cal_region_post)

        app.router.add_post("/api/v1/control/jog", self._handle_jog)

        app.router.add_get("/api/v1/camera/stream", self._handle_camera_stream)
        app.router.add_get("/api/v1/camera/snapshot", self._handle_camera_snapshot)
        app.router.add_post("/api/v1/camera/tier", self._handle_camera_tier)
        app.router.add_get("/api/v1/media/timelapse/{job_id}", self._handle_timelapse_media)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        sockets = self._site._server.sockets if self._site._server else []
        if sockets:
            self.bound_port = int(sockets[0].getsockname()[1])
        self.hub.set_lan_port(self.bound_port)
        if self.enable_mdns:
            threading.Thread(target=self._register_mdns, daemon=True, name="lan-mdns").start()

    async def _shutdown_async(self) -> None:
        self._unregister_mdns()
        for ws in list(self._ws_clients):
            try:
                await ws.close()
            except Exception:
                pass
        self._ws_clients.clear()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        if request.path in ("/api/v1/health", "/api/v1/pair"):
            return await handler(request)
        token = None
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        if not token:
            token = request.query.get("token", "").strip()
        if not self.hub.pairing.verify(token):
            return web.json_response({"error": "未认证或配对令牌无效"}, status=401)
        return await handler(request)

    # ======================== 路由处理函数 ========================

    async def _handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "service": "mt-laser-device",
            "api_version": 1,
            "device_id": self.hub.pairing.device_id,
            "port": self.bound_port,
        })

    async def _handle_pair(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "请求 JSON 格式无效"}, status=400)
        try:
            res = self.hub.pairing.pair(body.get("pin", ""), body.get("client_name", "PC Client"))
            return web.json_response(res)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=401)

    async def _handle_status(self, request: web.Request) -> web.Response:
        return web.json_response(self.hub.status_payload())

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20.0)
        await ws.prepare(request)
        self._ws_clients.add(ws)

        async def _pusher():
            while not self._stopping and not ws.closed:
                payload = json.dumps({"type": "status", "data": self.hub.status_payload()}, ensure_ascii=False)
                await ws.send_str(payload)
                await asyncio.sleep(0.1)

        push_task = asyncio.create_task(_pusher())
        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT and msg.data == "ping":
                    await ws.send_str("pong")
        except Exception:
            pass
        finally:
            push_task.cancel()
            try:
                await push_task
            except BaseException:
                pass
            self._ws_clients.discard(ws)
        return ws

    async def _handle_jobs_list(self, request: web.Request) -> web.Response:
        return web.json_response(self.hub.job_queue.snapshot())

    async def _handle_jobs_upload(self, request: web.Request) -> web.Response:
        auto_start = request.query.get("auto_start", "false").lower() in ("1", "true", "yes")
        tl_en_param = request.query.get("timelapse_enabled")
        tl_en = None if tl_en_param is None else (tl_en_param.lower() in ("1", "true", "yes"))
        tl_iv_param = request.query.get("timelapse_interval_s")
        tl_iv = int(tl_iv_param) if tl_iv_param and tl_iv_param.isdigit() else None

        raw_bytes = b""
        if request.content_type.startswith("multipart/"):
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "file":
                    chunks = []
                    while True:
                        chunk = await part.read_chunk(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    raw_bytes = b"".join(chunks)
                elif part.name == "auto_start":
                    txt = (await part.text()).strip().lower()
                    auto_start = txt in ("1", "true", "yes")
                elif part.name == "timelapse_enabled":
                    txt = (await part.text()).strip().lower()
                    tl_en = txt in ("1", "true", "yes")
                elif part.name == "timelapse_interval_s":
                    txt = (await part.text()).strip()
                    if txt.isdigit():
                        tl_iv = int(txt)
        else:
            raw_bytes = await request.read()

        if not raw_bytes:
            return web.json_response({"error": "未收到 .mtjob 文件内容"}, status=400)

        loop = asyncio.get_running_loop()
        try:
            entry = await loop.run_in_executor(
                None,
                lambda: self.hub.job_queue.enqueue(
                    raw_bytes,
                    auto_start=auto_start,
                    source="lan",
                    validate_region=True,
                    timelapse_enabled=tl_en,
                    timelapse_interval_s=tl_iv,
                ),
            )
            return web.json_response(entry, status=201)
        except JobValidationError as exc:
            return web.json_response({"error": str(exc), "details": exc.details}, status=422)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=423)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_job_detail(self, request: web.Request) -> web.Response:
        job = self.hub.job_queue.get_job(request.match_info["job_id"])
        if job is None:
            return web.json_response({"error": "未找到作业"}, status=404)
        return web.json_response(job)

    async def _handle_job_delete(self, request: web.Request) -> web.Response:
        try:
            ok = self.hub.job_queue.delete(request.match_info["job_id"])
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        if not ok:
            return web.json_response({"error": "未找到作业"}, status=404)
        return web.json_response({"ok": True})

    async def _handle_job_preview(self, request: web.Request) -> web.Response:
        png = self.hub.job_queue.get_preview_bytes(request.match_info["job_id"])
        if not png:
            return web.json_response({"error": "无预览图"}, status=404)
        return web.Response(body=png, content_type="image/png")

    async def _handle_job_order(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            jobs = self.hub.job_queue.reorder(request.match_info["job_id"], int(body["index"]))
            return web.json_response({"ok": True, "jobs": jobs})
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def _handle_job_action(self, request: web.Request) -> web.Response:
        job_id = request.match_info["job_id"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = str(body.get("action", "")).lower()
        loop = asyncio.get_running_loop()
        try:
            if action == "start":
                res = await loop.run_in_executor(
                    None,
                    lambda: self.hub.job_queue.start_job(
                        job_id,
                        z_policy_override=body.get("z_policy"),
                        timelapse_enabled=body.get("timelapse_enabled"),
                        timelapse_interval_s=body.get("timelapse_interval_s"),
                        remote=True,
                    ),
                )
                return web.json_response(res)
            if action == "pause":
                return web.json_response({"ok": self.hub.job_queue.pause_active()})
            if action == "resume":
                return web.json_response({"ok": self.hub.job_queue.resume_active()})
            if action == "abort":
                return web.json_response({"ok": self.hub.job_queue.abort_active(emergency=bool(body.get("emergency", False)))})
            if action == "requeue":
                res = await loop.run_in_executor(None, lambda: self.hub.job_queue.requeue(job_id))
                return web.json_response(res)
            return web.json_response({"error": f"不支持的操作：{action}"}, status=400)
        except JobValidationError as exc:
            return web.json_response({"error": str(exc), "details": exc.details}, status=422)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=423)
        except KeyError as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except Exception as exc:
            return web.json_response({"error": str(exc)}, status=409)

    async def _handle_cal_height_get(self, request: web.Request) -> web.Response:
        return web.json_response(self.hub.calibration.get_height_state())

    async def _handle_cal_height_post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, lambda: self.hub.handle_calibration_height(body))
            return web.json_response(res)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=423)
        except (CalibrationError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except (Rejected, LinkError) as exc:
            return web.json_response({"error": str(exc)}, status=409)

    async def _handle_cal_region_get(self, request: web.Request) -> web.Response:
        snap = self.hub.calibration.snapshot()
        return web.json_response({"region": snap["region"], "aim_session": snap["aim_session"]})

    async def _handle_cal_region_put(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            self.hub._require_remote_allowed()
            res = self.hub.calibration.commit_region(
                points=body.get("points"),
                kind=body.get("kind", "polygon"),
                inset_mm=body.get("inset_mm", 0.0),
                preset_name=str(body.get("preset_name", "")),
            )
            return web.json_response(res)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=423)
        except (CalibrationError, MtJobError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=422)

    async def _handle_cal_region_post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, lambda: self.hub.handle_calibration_region(body))
            return web.json_response(res)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=423)
        except (CalibrationError, MtJobError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except (Rejected, LinkError) as exc:
            return web.json_response({"error": str(exc)}, status=409)

    async def _handle_jog(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, lambda: self.hub.handle_jog(body))
            return web.json_response(res)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=423)
        except (ValueError, KeyError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except (Rejected, LinkError) as exc:
            return web.json_response({"error": str(exc)}, status=409)

    async def _handle_camera_stream(self, request: web.Request) -> web.StreamResponse:
        mode = request.query.get("mode", "live").lower()
        if mode not in ("live", "hd"):
            return web.json_response({"error": "mode 仅支持 live 或 hd"}, status=400)

        if self.hub.camera is None:
            return web.json_response({"error": "摄像头未挂载"}, status=503)
        cam_snap = self.hub.camera.snapshot()
        has_frame = (
            self.hub.camera.latest_preview() is not None
            if mode == "live"
            else self.hub.camera.latest_full() is not None
        )
        if cam_snap.get("status") != "running" and not has_frame:
            return web.json_response({"error": "摄像头未开启或画面尚未就绪"}, status=503)

        with self._mjpeg_lock:
            if self._mjpeg_clients >= MAX_MJPEG_CLIENTS:
                return web.json_response({"error": f"摄像头并发连接已达上限（最多 {MAX_MJPEG_CLIENTS} 路）"}, status=429)
            self._mjpeg_clients += 1

        resp = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
            },
        )
        await resp.prepare(request)
        loop = asyncio.get_running_loop()
        interval = 0.1 if mode == "live" else 0.5
        last_stamp = -1.0
        try:
            while not self._stopping:
                if mode == "live":
                    result = await loop.run_in_executor(None, self.hub.encode_live_jpeg)
                else:
                    result = self.hub.get_hd_jpeg()
                if result is not None:
                    jpeg, stamp = result
                    if stamp != last_stamp:
                        last_stamp = stamp
                        chunk = (
                            b"--frame\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                            + jpeg
                            + b"\r\n"
                        )
                        await resp.write(chunk)
                await asyncio.sleep(interval)
        except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
            pass
        finally:
            with self._mjpeg_lock:
                self._mjpeg_clients = max(0, self._mjpeg_clients - 1)
        return resp

    async def _handle_camera_snapshot(self, request: web.Request) -> web.Response:
        if self.hub.camera is None:
            return web.json_response({"error": "摄像头未挂载"}, status=503)
        res = self.hub.get_hd_jpeg()
        if res is None:
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, lambda: self.hub.encode_live_jpeg(quality=85))
        if res is None:
            return web.json_response({"error": "摄像头画面未就绪"}, status=503)
        return web.Response(body=res[0], content_type="image/jpeg")

    async def _handle_camera_tier(self, request: web.Request) -> web.Response:
        if self.hub.camera is None:
            return web.json_response({"error": "摄像头未挂载"}, status=503)
        try:
            body = await request.json()
            tier = str(body.get("tier", "T2")).upper()
        except Exception:
            return web.json_response({"error": "请求格式无效"}, status=400)
        ok = self.hub.camera.set_tier(tier)
        if not ok:
            return web.json_response({"error": f"无效的摄像头档位：{tier}"}, status=400)
        return web.json_response({"ok": True, "camera": self.hub.camera.snapshot()})

    async def _handle_timelapse_media(self, request: web.Request) -> web.StreamResponse:
        job_id = request.match_info["job_id"]
        if self.hub.timelapse is None:
            return web.json_response({"error": "延时摄影模块未启用"}, status=404)
        video = self.hub.timelapse.find_video_for_job(job_id)
        if video is None or not video.is_file():
            return web.json_response({"error": "未找到该作业对应的延时摄影视频"}, status=404)
        return web.FileResponse(path=video)
