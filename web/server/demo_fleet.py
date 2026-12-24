"""MT-Laser 多机台云端演示模拟集群（4 台虚拟机台：2 正常 / 1 异常待维修 / 1 离线）。

设计原则：
1. 纯内存动态生成遥测、时序波形、告警事件与设备影子，绝不污染 SQLite 真实设备/时序表；
2. 由管理员通过 kv_config 中的 `demo_fleet_enabled` 一键开关（默认关闭以保持单测与纯净环境兼容）；
3. 严禁任何针对模拟机台的控制/派单/OTA 请求穿透到真实 RDK 硬件链路。
"""
from __future__ import annotations

import math
import time
from typing import Any

DEMO_FLEET_KV_KEY = "demo_fleet_enabled"

# 虚拟告警 ID 从 900001 起步，避免与 SQLite device_events 自增主键冲突
DEMO_EVENT_ID_BASE = 900000

DEMO_PROFILES: list[dict[str, Any]] = [
    {
        "device_id": "mt-laser-lab-01",
        "name": "A厂-02号机（一号基地）",
        "location": "A厂·一号精密制造主基地 · 02 工位",
        "tenant_id": "tenant-plant-a",
        "tenant_name": "A厂·主基地",
        "model_id": "tm-laser-microfab-v1",
        "model": "IIoT-Laser-STM32F407",
        "fw_version": "3.0.0",
        "lan_ip": "10.42.0.111",
        "fleet_status": "normal",
        "fleet_label": "正常空闲",
        "online": True,
        "protocol": "mqtt+wss",
        "orderable": True,
        "order_block_reason": "",
        "fault_summary": "",
        "base_health": 98,
        "base_temp": 24.3,
        "base_rh": 45.0,
        "base_hours": 14.62,
        "today_orders": 4,
        "week_orders": 23,
    },
    {
        "device_id": "mt-laser-lab-02",
        "name": "B厂-01号机（二号协作厂）",
        "location": "B厂·二号外协协同制造基地 · 01 工位",
        "tenant_id": "tenant-plant-b",
        "tenant_name": "B厂·协作厂",
        "model_id": "tm-laser-microfab-v1",
        "model": "IIoT-Laser-STM32F407",
        "fw_version": "3.0.0",
        "lan_ip": "10.42.0.112",
        "fleet_status": "normal",
        "fleet_label": "正常空闲",
        "online": True,
        "protocol": "mqtt+wss",
        "orderable": True,
        "order_block_reason": "",
        "fault_summary": "",
        "base_health": 99,
        "base_temp": 25.1,
        "base_rh": 47.0,
        "base_hours": 28.45,
        "today_orders": 6,
        "week_orders": 37,
    },
    {
        "device_id": "mt-laser-lab-03",
        "name": "B厂-03号机（故障锁定）",
        "location": "B厂·二号外协协同制造基地 · 03 工位",
        "tenant_id": "tenant-plant-b",
        "tenant_name": "B厂·协作厂",
        "model_id": "tm-laser-microfab-v1",
        "model": "IIoT-Laser-STM32F407",
        "fw_version": "2.9.8",
        "lan_ip": "10.42.0.113",
        "fleet_status": "maintenance",
        "fleet_label": "异常待维修",
        "online": True,
        "protocol": "mqtt",
        "orderable": False,
        "order_block_reason": "B厂-03号机 当前处于【异常待维修】状态（温湿度传感器故障 + XY 轴电机故障），暂停接单，请选择其他正常机台",
        "fault_summary": "SHT4x 温湿度传感器读数失效且 XY 轴电机故障 (M1/M2 过流)，需检修",
        "base_health": 38,
        "base_temp": None,
        "base_rh": None,
        "base_hours": 41.20,
        "today_orders": 2,
        "week_orders": 19,
    },
    {
        "device_id": "mt-laser-lab-04",
        "name": "B厂-04号机（离线工位）",
        "location": "B厂·二号外协协同制造基地 · 04 工位",
        "tenant_id": "tenant-plant-b",
        "tenant_name": "B厂·协作厂",
        "model_id": "tm-laser-microfab-v1",
        "model": "IIoT-Laser-STM32F407",
        "fw_version": "2.9.5",
        "lan_ip": "10.42.0.114",
        "fleet_status": "offline",
        "fleet_label": "离线",
        "online": False,
        "protocol": "offline",
        "orderable": False,
        "order_block_reason": "B厂-04号机 当前已【离线】（MQTT 遗嘱断连），暂无法接单，请选择其他正常在线机台",
        "fault_summary": "MQTT LWT 遗嘱离线（约 47 分钟前失联），请检查供电与网络连接",
        "base_health": 0,
        "base_temp": None,
        "base_rh": None,
        "base_hours": 9.85,
        "today_orders": 1,
        "week_orders": 11,
    },
]

DEMO_PROFILE_MAP: dict[str, dict[str, Any]] = {p["device_id"]: p for p in DEMO_PROFILES}

_DEFAULT_RULES: dict[str, Any] = {
    "temp_fan_on_c": 42.0,
    "temp_estop_c": 55.0,
    "rh_warn_pct": 70.0,
    "motor_warn_ma": 650,
    "offline_autonomy": True,
}


class DemoFleetManager:
    """管理 4 台云端演示模拟机台（状态读取、时序波形、虚拟告警、内存影子与安全隔离）。"""

    def __init__(self, db: Any):
        self.db = db
        self._acked_event_ids: set[int] = set()
        self._shadows: dict[str, dict[str, Any]] = {}
        self._queued_jobs: dict[str, list[dict[str, Any]]] = {}

    def is_enabled(self) -> bool:
        val = self.db.get_kv(DEMO_FLEET_KV_KEY, False)
        if isinstance(val, dict):
            return bool(val.get("enabled", False))
        return bool(val)

    def set_enabled(self, enabled: bool) -> bool:
        flag = bool(enabled)
        self.db.set_kv(DEMO_FLEET_KV_KEY, flag)
        if not flag:
            # 关闭演示集群时同步复位内存临时确认态，确保下次开启演示状态如新
            self._acked_event_ids.clear()
        return flag

    def is_demo_device(self, device_id: str | None) -> bool:
        did = str(device_id or "").strip()
        return self.is_enabled() and did in DEMO_PROFILE_MAP

    def get_profile(self, device_id: str | None) -> dict[str, Any] | None:
        did = str(device_id or "").strip()
        if not self.is_enabled():
            return None
        return DEMO_PROFILE_MAP.get(did)

    def list_device_entries(self, *, now_ts: float | None = None) -> list[dict[str, Any]]:
        if not self.is_enabled():
            return []
        now = float(time.time() if now_ts is None else now_ts)
        entries: list[dict[str, Any]] = []
        for p in DEMO_PROFILES:
            did = p["device_id"]
            st = self.build_live_status(did, now_ts=now)
            tel = st["device"]["telemetry"]
            temp_val = None if tel.get("TEMP") in (None, "NA") else float(tel["TEMP"])
            rh_val = None if tel.get("RH") in (None, "NA") else float(tel["RH"])
            last_seen = now if p["online"] else (now - 2820.0)
            entries.append(
                {
                    "device_id": did,
                    "name": p["name"],
                    "location": p["location"],
                    "tenant_id": p["tenant_id"],
                    "tenant_name": p["tenant_name"],
                    "model_id": p["model_id"],
                    "model": p["model"],
                    "fw_version": p["fw_version"],
                    "lan_ip": p["lan_ip"],
                    "last_seen": round(last_seen, 1),
                    "online": bool(p["online"]),
                    "mqtt_online": bool(p["online"]),
                    "wss_online": p["protocol"] == "mqtt+wss",
                    "protocol": p["protocol"],
                    "camera_ready": False,
                    "simulated": True,
                    "fleet_status": p["fleet_status"],
                    "fleet_label": p["fleet_label"],
                    "orderable": bool(p["orderable"]),
                    "order_block_reason": p["order_block_reason"],
                    "fault_summary": p["fault_summary"],
                    "health_score": int(st["health_score"]),
                    "state": str(tel.get("STATE") or "OFFLINE"),
                    "temp_c": temp_val,
                    "rh_pct": rh_val,
                }
            )
        return entries

    def _get_rules(self, device_id: str) -> dict[str, Any]:
        sh = self._shadows.get(device_id)
        if sh and isinstance(sh.get("reported", {}).get("rules"), dict):
            return dict(sh["reported"]["rules"])
        return dict(_DEFAULT_RULES)

    def build_live_status(self, device_id: str, *, now_ts: float | None = None) -> dict[str, Any]:
        p = DEMO_PROFILE_MAP[device_id]
        now = float(time.time() if now_ts is None else now_ts)
        rules = self._get_rules(device_id)
        t_phase = now / 9.0

        if device_id == "mt-laser-lab-01":
            temp = round(p["base_temp"] + 0.4 * math.sin(t_phase), 1)
            rh = round(p["base_rh"] + 1.5 * math.cos(t_phase * 0.7), 1)
            m1, m2, zc = 18 + int(4 * abs(math.sin(t_phase))), 20 + int(3 * abs(math.cos(t_phase))), 12
            state = "IDLE"
            laser_pm = 0
            fan = "0"
            inhibited = False
            x_mm, y_mm, z_mm = 0.0, 0.0, -1.0
            streamer = {
                "status": "idle",
                "job_name": "",
                "progress_pct": 0.0,
                "completed_segments": 0,
                "total_segments": 0,
                "elapsed_s": 0.0,
                "eta_s": 0.0,
            }
            rules_state = {
                "health_score": 98,
                "temp_warn_active": False,
                "temp_estop_active": False,
                "humidity_warn": False,
                "rh_pct": rh,
                "motor_warn_axes": [],
                "energy": {"total_laser_sec": p["base_hours"] * 3600.0, "total_energy_wh": round(p["base_hours"] * 40.0, 1)},
            }
        elif device_id == "mt-laser-lab-02":
            temp = round(p["base_temp"] + 0.35 * math.cos(t_phase * 0.9), 1)
            rh = round(p["base_rh"] + 1.2 * math.sin(t_phase * 0.6), 1)
            m1 = 16 + int(4 * abs(math.cos(t_phase)))
            m2 = 19 + int(4 * abs(math.sin(t_phase)))
            zc = 11
            state = "IDLE"
            laser_pm = 0
            fan = "0"
            inhibited = False
            x_mm, y_mm, z_mm = 0.0, 0.0, -1.0
            streamer = {
                "status": "idle",
                "job_name": "",
                "progress_pct": 0.0,
                "completed_segments": 0,
                "total_segments": 0,
                "elapsed_s": 0.0,
                "eta_s": 0.0,
            }
            rules_state = {
                "health_score": 99,
                "sensor_fault": False,
                "temp_warn_active": False,
                "temp_estop_active": False,
                "humidity_warn": False,
                "rh_pct": rh,
                "motor_warn_axes": [],
                "energy": {"total_laser_sec": p["base_hours"] * 3600.0, "total_energy_wh": round(p["base_hours"] * 40.0, 1)},
            }
        elif device_id == "mt-laser-lab-03":
            # 温湿度传感器故障（读数失效 NA）+ XY 轴闭环电机故障（M1/M2 双轴过流堵转）
            temp = None
            rh = None
            m1 = 838 + int(18 * abs(math.sin(now * 1.1)))
            m2 = 812 + int(16 * abs(math.cos(now * 0.9)))
            zc = 14
            state = "ESTOP"
            laser_pm = 0
            fan = "0"
            inhibited = True
            x_mm, y_mm, z_mm = 128.4, 86.2, -52.5
            streamer = {
                "status": "aborted",
                "job_name": "[故障中止] 精密亚克力资产铭牌切割.mtjob",
                "progress_pct": 63.0,
                "completed_segments": 504,
                "total_segments": 800,
                "elapsed_s": 142.0,
                "eta_s": 0.0,
            }
            rules_state = {
                "health_score": 38,
                "sensor_fault": True,
                "temp_warn_active": False,
                "temp_estop_active": False,
                "humidity_warn": False,
                "rh_pct": None,
                "motor_warn_axes": ["M1", "M2"],
                "energy": {"total_laser_sec": p["base_hours"] * 3600.0, "total_energy_wh": round(p["base_hours"] * 40.0, 1)},
            }
        else:
            # mt-laser-lab-04 离线机台
            temp = None
            rh = None
            m1, m2, zc = None, None, None
            state = "OFFLINE"
            laser_pm = 0
            fan = "0"
            inhibited = True
            x_mm, y_mm, z_mm = 0.0, 0.0, -1.0
            streamer = {
                "status": "idle",
                "job_name": "",
                "progress_pct": 0.0,
                "completed_segments": 0,
                "total_segments": 0,
                "elapsed_s": 0.0,
                "eta_s": 0.0,
            }
            rules_state = {
                "health_score": 0,
                "temp_warn_active": False,
                "temp_estop_active": False,
                "humidity_warn": False,
                "rh_pct": None,
                "motor_warn_axes": [],
                "energy": {"total_laser_sec": p["base_hours"] * 3600.0, "total_energy_wh": round(p["base_hours"] * 40.0, 1)},
            }

        tel = {
            "X": f"{x_mm:.2f}",
            "Y": f"{y_mm:.2f}",
            "ZM": f"{z_mm:.2f}",
            "ZT": f"{z_mm / 12.0:.3f}",
            "TEMP": "NA" if temp is None else f"{temp:.1f}",
            "RH": "NA" if rh is None else f"{rh:.1f}",
            "M1C": "NA" if m1 is None else str(m1),
            "M2C": "NA" if m2 is None else str(m2),
            "ZC": "NA" if zc is None else str(zc),
            "LASER": str(laser_pm),
            "FAN": fan,
            "AIM": "0",
            "STATE": state,
            "ST": state,
            "ORG": "1" if p["online"] else "0",
            "XH": "1" if p["online"] else "0",
            "YH": "1" if p["online"] else "0",
            "ZH": "1" if p["online"] else "0",
        }
        return {
            "ok": True,
            "source": "demo_fleet",
            "simulated": True,
            "protocol": p["protocol"],
            "device_id": device_id,
            "device_name": p["name"],
            "location": p["location"],
            "fleet_status": p["fleet_status"],
            "fleet_label": p["fleet_label"],
            "orderable": bool(p["orderable"]),
            "order_block_reason": p["order_block_reason"],
            "fault_summary": p["fault_summary"],
            "health_score": int(rules_state["health_score"]),
            "device": {
                "connection": "ready" if p["online"] else "offline",
                "inhibited": inhibited,
                "info": {
                    "VER": p["fw_version"],
                    "DEV": device_id,
                    "PRINT": "1",
                    "RASTER": "1",
                    "RY": "1",
                    "G8": "1",
                    "R45": "1",
                    "FAN": "1",
                    "TEMP": "1",
                    "RH": "1",
                },
                "telemetry": tel,
            },
            "calibration": {
                "bed_z_mm": -56.0,
                "focus_z_mm": -53.0,
                "region": {
                    "enabled": True,
                    "polygon": [[10.0, 10.0], [290.0, 10.0], [290.0, 190.0], [10.0, 190.0]],
                },
            },
            "queue": {
                "streamer": streamer,
                "pending": list(self._queued_jobs.get(device_id, [])),
                "history": [],
            },
            "rules_state": rules_state,
            "rules_config": rules,
            "vision_state": {
                "enabled": bool(p["online"]),
                "running": bool(p["online"]),
                "infer_ms": 22.4 if p["online"] else 0.0,
                "fire_alert_active": False,
                "smoke_alert_active": False,
                "total_frames": 1840 if p["online"] else 0,
            },
        }

    def build_timeseries(
        self,
        device_id: str,
        window: str = "15m",
        *,
        max_points: int = 120,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        """生成符合各模拟机台真实物理特征的平滑时序曲线数据。"""
        win_sec = {"15m": 900.0, "1h": 3600.0, "6h": 21600.0, "24h": 86400.0, "7d": 7 * 86400.0}.get(window, 900.0)
        now = float(time.time() if now_ts is None else now_ts)
        n = max(24, min(90, int(max_points or 90)))
        start = now - win_sec
        step = win_sec / max(1, n - 1)
        pts: list[dict[str, Any]] = []

        for i in range(n):
            ts = start + i * step
            frac = i / max(1, n - 1)
            t_str = time.strftime("%H:%M:%S", time.localtime(ts))

            if device_id == "mt-laser-lab-01":
                temp = round(24.0 + 0.6 * math.sin(frac * 6.0) + 0.2 * math.cos(frac * 13.0), 1)
                rh = round(45.0 + 2.2 * math.cos(frac * 5.0), 1)
                m1 = round(18 + 6 * abs(math.sin(frac * 9.0)), 1)
                m2 = round(20 + 5 * abs(math.cos(frac * 8.0)), 1)
                zc = 12.0
                laser = 0.0
                fan_on = False
                state = "IDLE"
            elif device_id == "mt-laser-lab-02":
                temp = round(25.0 + 0.5 * math.cos(frac * 5.0) + 0.2 * math.sin(frac * 11.0), 1)
                rh = round(47.0 + 1.8 * math.sin(frac * 4.5), 1)
                m1 = round(16 + 5 * abs(math.cos(frac * 8.0)), 1)
                m2 = round(19 + 5 * abs(math.sin(frac * 7.5)), 1)
                zc = 11.0
                laser = 0.0
                fan_on = False
                state = "IDLE"
            elif device_id == "mt-laser-lab-03":
                # 前半段正常运转，后半段 SHT4x 温湿度传感器断流失效且 XY 双轴电机同时过流堵转急停
                if frac < 0.55:
                    temp = round(26.2 + (frac / 0.55) * 3.1 + 0.4 * math.sin(frac * 10.0), 1)
                    rh = round(46.0 - 1.5 * frac + 0.8 * math.cos(frac * 8.0), 1)
                    m1 = round(280 + 55 * abs(math.sin(frac * 16.0)), 1)
                    m2 = round(270 + 50 * abs(math.cos(frac * 14.0)), 1)
                    laser = round(38.0 + 12.0 * abs(math.sin(frac * 12.0)), 1)
                    fan_on = True
                    state = "PRINT"
                elif frac < 0.78:
                    u = (frac - 0.55) / 0.23
                    temp = None
                    rh = None
                    m1 = round(340 + u * 515, 1)
                    m2 = round(325 + u * 495, 1)
                    laser = round(30.0 * (1.0 - u), 1)
                    fan_on = True
                    state = "PRINT"
                else:
                    u = (frac - 0.78) / 0.22
                    temp = None
                    rh = None
                    m1 = round(852 - u * 14, 1)
                    m2 = round(824 - u * 12, 1)
                    laser = 0.0
                    fan_on = False
                    state = "ESTOP"
                zc = 14.0
            else:
                # mt-laser-lab-04 47 分钟前掉线：仅保留断连前的历史点，之后留空体现断流
                if ts > (now - 2820.0):
                    continue
                temp = round(23.5 + 0.5 * math.sin(frac * 6.0), 1)
                rh = round(47.0 + 1.0 * math.cos(frac * 5.0), 1)
                m1, m2, zc = 15.0, 16.0, 11.0
                laser = 0.0
                fan_on = False
                state = "IDLE"

            pts.append(
                {
                    "ts": round(ts, 1),
                    "time_str": t_str,
                    "temp_c": temp,
                    "rh_pct": rh,
                    "m1_ma": m1,
                    "m2_ma": m2,
                    "z_ma": zc,
                    "laser_pct": laser,
                    "fan_on": fan_on,
                    "state": state,
                }
            )
        return pts

    def build_events(
        self,
        *,
        device_id: str | None = None,
        severity: str = "all",
        unacked_only: bool = False,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        if not self.is_enabled():
            return []
        now = float(time.time() if now_ts is None else now_ts)
        raw_events = [
            {
                "id": DEMO_EVENT_ID_BASE + 1,
                "device_id": "mt-laser-lab-03",
                "ts": now - 420.0,
                "severity": "critical",
                "event_type": "sensor_fault",
                "title": "[待维修] B厂-03号机 SHT4x 温湿度传感器故障",
                "detail": "I2C 温湿度传感器连续读数超时（返回 NA），舱内环境安全监测失效，已联锁停机并暂停接单，请检修 I2C 总线或更换 SHT4x 模块。",
                "has_snapshot": False,
                "simulated": True,
            },
            {
                "id": DEMO_EVENT_ID_BASE + 2,
                "device_id": "mt-laser-lab-03",
                "ts": now - 435.0,
                "severity": "critical",
                "event_type": "motor_fault",
                "title": "[待维修] B厂-03号机 XY 轴闭环电机故障 (M1 842mA / M2 815mA)",
                "detail": "CoreXY M1/M2 双轴闭环电机同时触发过流堵转与定位失步保护，已急停锁定，请检修 XY 同步带、导轨滑块与 Emm42 驱动。",
                "has_snapshot": False,
                "simulated": True,
            },
            {
                "id": DEMO_EVENT_ID_BASE + 3,
                "device_id": "mt-laser-lab-04",
                "ts": now - 2820.0,
                "severity": "warn",
                "event_type": "device_offline",
                "title": "B厂-04号机 MQTT 遗嘱离线",
                "detail": "Broker 收到 LWT 遗嘱消息，机台已失联约 47 分钟，已自动暂停该工位接单。",
                "has_snapshot": False,
                "simulated": True,
            },
        ]
        out: list[dict[str, Any]] = []
        for ev in raw_events:
            if device_id and ev["device_id"] != device_id:
                continue
            if severity and severity != "all" and ev["severity"] != severity:
                continue
            acked = ev["id"] in self._acked_event_ids
            if unacked_only and acked:
                continue
            item = dict(ev)
            item["acked"] = acked
            item["time_str"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ev["ts"]))
            out.append(item)
        return out

    def ack_event(self, event_id: int) -> dict[str, Any] | None:
        if not self.is_enabled():
            return None
        evs = self.build_events()
        for ev in evs:
            if ev["id"] == event_id:
                self._acked_event_ids.add(event_id)
                ev["acked"] = True
                return ev
        return None

    def get_shadow(self, device_id: str) -> dict[str, Any]:
        p = DEMO_PROFILE_MAP[device_id]
        sh = self._shadows.get(device_id)
        if sh is None:
            rules = dict(_DEFAULT_RULES)
            sh = {
                "device_id": device_id,
                "desired": {"rules": dict(rules)},
                "reported": {"rules": dict(rules)},
                "delta": {},
                "desired_version": 1,
                "reported_version": 1,
                "online": bool(p["online"]),
                "protocol": p["protocol"],
                "simulated": True,
            }
            self._shadows[device_id] = sh
        return dict(sh)

    def update_shadow_desired(self, device_id: str, patch: dict[str, Any], *, merge: bool = True) -> dict[str, Any]:
        p = DEMO_PROFILE_MAP[device_id]
        sh = self.get_shadow(device_id)
        desired = dict(sh["desired"]) if merge else {}
        for k, v in patch.items():
            if isinstance(v, dict) and isinstance(desired.get(k), dict):
                merged = dict(desired[k])
                merged.update(v)
                desired[k] = merged
            else:
                desired[k] = v
        d_ver = int(sh["desired_version"]) + 1
        # 在线模拟机台立即同步 reported，离线机台保留 delta 等待重连同步（完美还原真实影子语义）
        if p["online"]:
            reported = json_clone(desired)
            r_ver = d_ver
            delta: dict[str, Any] = {}
        else:
            reported = json_clone(sh["reported"])
            r_ver = int(sh["reported_version"])
            delta = {"rules": desired.get("rules", {})} if desired != reported else {}
        updated = {
            "device_id": device_id,
            "desired": desired,
            "reported": reported,
            "delta": delta,
            "desired_version": d_ver,
            "reported_version": r_ver,
            "online": bool(p["online"]),
            "protocol": p["protocol"],
            "mqtt_published": bool(p["online"]),
            "simulated": True,
        }
        self._shadows[device_id] = updated
        return dict(updated)

    def build_summary(self, device_id: str) -> dict[str, Any]:
        p = DEMO_PROFILE_MAP[device_id]
        unacked = len(self.build_events(device_id=device_id, unacked_only=True))
        alarm_24h = len(self.build_events(device_id=device_id))
        online_rate = 99.6 if p["fleet_status"] == "normal" else (94.2 if p["fleet_status"] == "maintenance" else 61.5)
        today_ord = int(p["today_orders"])
        week_ord = int(p["week_orders"])
        return {
            "online_rate_24h_pct": online_rate,
            "series_points_24h": 17280 if p["online"] else 10620,
            "total_laser_sec": round(p["base_hours"] * 3600.0, 1),
            "total_laser_hours": round(p["base_hours"], 2),
            "total_energy_wh": round(p["base_hours"] * 40.0, 1),
            "today_orders": today_ord,
            "today_completed": today_ord,
            "week_orders": week_ord,
            "week_completed": max(0, week_ord - (1 if device_id == "mt-laser-lab-03" else 0)),
            "completion_rate_pct": 92.0 if device_id == "mt-laser-lab-03" else 97.5,
            "unacked_events": unacked,
            "alarm_24h": alarm_24h,
            "orders_daily": [
                {"day": f"D-{6-i}", "total": max(1, (week_ord // 7) + (i % 3)), "completed": max(1, (week_ord // 7) + (i % 2))}
                for i in range(7)
            ],
        }

    def enqueue_simulated_job(self, device_id: str, *, name: str, order_id: str = "", auto_start: bool = True) -> dict[str, Any]:
        jid = f"sim_{device_id}_{int(time.time())}"
        entry = {"job_id": jid, "name": name, "order_id": order_id, "status": "queued", "simulated": True}
        self._queued_jobs.setdefault(device_id, []).append(entry)
        self._queued_jobs[device_id] = self._queued_jobs[device_id][-10:]
        return {"ok": True, "job_id": jid, "auto_started": bool(auto_start), "simulated": True}


def json_clone(obj: Any) -> Any:
    import json
    return json.loads(json.dumps(obj))
