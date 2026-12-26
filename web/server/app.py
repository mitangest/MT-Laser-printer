"""MT-Laser 云端远程控制与订单审核服务端（aiohttp + SQLite + 严格 RBAC）。

职责：
  1. 统一登录认证（PBKDF2-SHA256 口令哈希 + HttpOnly 会话 Cookie + Bearer Token）。
  2. 严格权限隔离：
     - 普通用户 (role='user')：仅可查看设备状态与实时摄像头、在 2D 画布排版并提交打印订单、查看/撤回本人订单；
       调用任意硬件操控、围栏修改、指令下发或订单审核接口一律后端拦截返回 HTTP 403。
     - 管理员 (role='admin')：拥有设备全部控制权、上游 RDK 桥接配置与用户订单审核（批准打印/入队/驳回）。
  3. 实时设备桥接与内置高保真状态机：
     - 管理员可在后台配置上游 RDK X5 端点（URL + Token），启用后自动转发实机状态、控制指令与 MJPEG 摄像头流；
     - 未连接实机时由云端仿真状态机驱动，保障公网演示、订单审核入队与打印进度追踪闭环稳定运行。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import ipaddress
import json
import math
import os
import re
import secrets
import struct
import sys
import time
import traceback
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import WebDatabase
from demo_fleet import DemoFleetManager
import iiot_analytics
import iiot_platform_hub
from modbus_tcp_adapter import ModbusTcpGatewayAdapter
from mqtt_hub import MqttIoTHub
from notifier import AlertNotifier
from security_defense import SecurityDefenseManager
from server_monitor import ServerMonitorService
import web_slicer

SESSION_COOKIE_NAME = "mt_laser_session"
CLIENT_ID_COOKIE_NAME = "mt_client_id"
CLIENT_ID_REQ_KEY = "_mt_client_id"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
STM32_APP_BASE = 0x08010000
STM32_APP_MIN_BYTES = 512
STM32_APP_MAX_BYTES = 448 * 1024  # 458752 B，与 STM32 双区 Bootloader 分区及 protocol.py 对齐

# 同账号设备与 IP 双校验守卫参数（单账号单设备互斥，同设备允许切网/5G 漂移/双栈；冲突时全端踢下线并提示联系管理员）
CONCURRENT_ONLINE_WINDOW_S = float(os.environ.get("MT_CONCURRENT_ONLINE_WINDOW_S") or 180.0)
KICKED_TOKEN_TTL_S = 600.0
CONCURRENT_IP_KICK_CODE = "CONCURRENT_IP_KICK"
CONCURRENT_IP_KICK_MSG = "检测到您的账号存在不同设备或异常 IP 同时在线风险，系统已强制将该账号踢下线，请联系管理员！"
# 边缘网关 WSS / MQTT 心跳超时阈值（兼顾无线/5G 抖动容错与真实断网秒级感知）
WSS_BRIDGE_STALE_S = 20.0
MQTT_STALE_TIMEOUT_S = 24.0
MQTT_LWT_GRACE_S = 0.9

# 工业故障一键演练台预设（仅管理员端 /admin.html 可见；除网关失联外均触发硬件急停锁定电机与激光，并联动灯环/风扇/触屏表现）
FAULT_DRILL_DEFAULT_TTL_S = 600.0
FAULT_DRILL_PRESETS: dict[str, dict[str, Any]] = {
    "xy_motor_mismatch": {
        "fault_type": "xy_motor_mismatch",
        "title": "CoreXY 双轴相电流失配（M1 过载抖动 · 急停锁机）",
        "short_label": "XY 电流失配",
        "badge": "机电 / 闭环",
        "severity": "critical",
        "event_type": "motor_overload",
        "pdm_code": "WO-PDM-XY",
        "health_score": 38,
        "lock_motors": True,
        "fault_summary": "CoreXY M1 相电流过载/双轴失配（754 vs 192 mA），已急停锁定电机",
        "device_effect": "实机表现：硬件急停锁定电机与激光 + 蜂鸣器急促警报 + 64珠顶灯环红橙闪烁 + RDK屏红底告警条",
        "detail": (
            "检测到 M1 相电流突升至 ~754 mA，与 M2 (~192 mA) 差值超 550 mA，"
            "系统已立即执行硬件急停（ESTOP）锁定三轴电机与激光、签发 WO-PDM-XY 维保工单并触发 APS 避障。"
        ),
        "playbook_hint": "现象：设备急停锁机且 M1 飙红破 650 mA → 排查：核对 M1/M2 PID（18000/10/18000）与同步带张力 → 恢复：排障解锁归绿。",
    },
    "sht4x_disconnect": {
        "fault_type": "sht4x_disconnect",
        "title": "SHT4x 温湿度传感断线（I2C 无应答 · 急停锁机）",
        "short_label": "SHT4x 断线",
        "badge": "感知 / 总线",
        "severity": "critical",
        "event_type": "sensor_fault",
        "pdm_code": "WO-PDM-ENV",
        "health_score": 46,
        "lock_motors": True,
        "fault_summary": "SHT4x 温湿度传感断线（I2C 读数 NA），已急停锁定电机",
        "device_effect": "实机表现：硬件急停锁定电机与激光 + 蜂鸣器急促警报 + 64珠顶灯环琥珀橙闪烁 + RDK屏温湿度翻红",
        "detail": (
            "PB8/PB9 I2C 总线 SHT4x 探头通信超时（TEMP/RH=NA），安全联锁立即执行硬件急停（ESTOP）锁定电机与激光、"
            "锁止派单并自动签发 WO-PDM-ENV 传感排查工单。"
        ),
        "playbook_hint": "现象：设备急停锁机且温湿度变为 NA → 排查：检查 PB8/PB9 I2C 上拉与探头接插件 → 恢复：排障解锁回归。",
    },
    "cavity_overtemp": {
        "fault_type": "cavity_overtemp",
        "title": "腔体严重过温 58.6°C（排烟 + 急停锁机）",
        "short_label": "腔体过温急停",
        "badge": "热安全 / 联锁",
        "severity": "critical",
        "event_type": "over_temp_estop",
        "pdm_code": "WO-PDM-ENV",
        "health_score": 28,
        "lock_motors": True,
        "fault_summary": "腔体严重过温 58.6°C，已联动排烟并急停锁定电机",
        "device_effect": "实机表现：硬件急停锁定电机与激光 + 蜂鸣器急促警报 + 64珠灯环高亮全红 + 物理排烟风扇自动启动 + RDK屏红警横幅",
        "detail": (
            "光学腔体温度突破 55°C 急停红线达 58.6°C，安全联锁自动执行硬件急停（ESTOP）锁定三轴电机、"
            "开启排烟风扇（FAN=1）并签发 WO-PDM-ENV 排烟风道维保工单。"
        ),
        "playbook_hint": "现象：温度冲破 55°C 红线、设备急停锁机且排烟自动开启 → 排查：核查排烟风道与激光散热 → 恢复：降温解锁停风。",
    },
    "edge_link_drop": {
        "fault_type": "edge_link_drop",
        "title": "边缘网关失联隔离（MQTT LWT 离线）",
        "short_label": "网关失联 LWT",
        "badge": "工业网络 / 高可用",
        "severity": "critical",
        "event_type": "device_offline",
        "pdm_code": "WO-NET-OFFLINE",
        "health_score": 0,
        "lock_motors": False,
        "fault_summary": "边缘网关上行链路失联（MQTT LWT 离线隔离）",
        "device_effect": "实机表现：64珠顶灯环紫红呼吸 + RDK屏“云端离线/边缘自治”横幅（仅隔离云端，不锁本地电机、不响蜂鸣器）",
        "detail": (
            "RDK X5 上行链路中断并触发 MQTT LWT 离线遗嘱，"
            "平台立刻将工位标灰离线、隔离远控通道、签发 WO-NET-OFFLINE 并由 APS 自动改派健康工位（本地边缘自治不锁电机）。"
        ),
        "playbook_hint": "现象：工位标灰离线且云端远控隔离（本地仍自治）→ 排查：核查有线/无线双网链路与 :8443 通道 → 恢复：重连上线。",
    },
}


def validate_stm32_app_image(image: bytes) -> None:
    """严格校验 STM32F407 App 固件镜像大小与向量表（拒绝超大文件、Bootloader 或全量镜像）。"""
    if not isinstance(image, (bytes, bytearray)):
        raise ValueError("固件内容必须是二进制字节流")
    size = len(image)
    if not (STM32_APP_MIN_BYTES <= size <= STM32_APP_MAX_BYTES):
        raise ValueError(f"STM32 App 固件大小必须在 {STM32_APP_MIN_BYTES}..{STM32_APP_MAX_BYTES} 字节之间（当前 {size} B）")
    msp, reset = struct.unpack_from("<II", image)
    if not (0x20000400 <= msp <= 0x2001FFC0) or (msp % 8 != 0):
        raise ValueError(f"无效的 STM32 初始栈指针 MSP (0x{msp:08X})，请确认上传的是 App .bin 固件")
    if not (STM32_APP_BASE <= (reset & ~1) < STM32_APP_BASE + size) or not (reset & 1):
        raise ValueError("复位向量未链接在 0x08010000（请上传 stm32.bin，切勿上传 Bootloader 或 stm32_full.bin）")


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


class CloudVirtualDevice:
    """云端内置设备状态机（未配置实机 RDK 上游时提供与 RDK 完全一致的数据结构与任务仿真）。"""

    def __init__(self, db: WebDatabase):
        self.db = db
        self.device_id = "MT_LP_F407VG_01"
        self.x = 140.0
        self.y = 90.0
        self.z_mm = -53.0
        self.speed = 0.0
        self.state = "IDLE"
        self.xh = True
        self.yh = True
        self.zh = True
        self.fan_on = False
        self.aim_on = False
        self.laser_pm = 0
        self.temp_c = 23.4

        saved_reg = db.get_kv("region_polygon")
        if saved_reg is None:
            self.region_polygon: list[list[float]] | None = [[15.0, 15.0], [245.0, 15.0], [245.0, 165.0], [15.0, 165.0]]
        else:
            self.region_polygon = saved_reg or None

        self.height_state: dict[str, Any] = {
            "mode": "manual_thickness",
            "z_bed_mm": -56.0,
            "focal_offset_mm": 0.0,
            "z_focus_mm": -53.0,
        }

        self.queued: list[dict[str, Any]] = []
        self.history: list[dict[str, Any]] = [
            {
                "job_id": "hist_init_grid",
                "name": "40W测试网格.mtjob",
                "status": "completed",
                "total_raster_rows": 210,
                "total_segments": 96,
            }
        ]
        self.active_job: dict[str, Any] | None = None
        self._active_order_id: str = ""
        self._job_started_at: float = 0.0
        self._job_duration_s: float = 30.0
        self._job_elapsed_s: float = 0.0
        self._job_paused: bool = False
        self._last_tick: float = time.monotonic()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = _clamp(now - self._last_tick, 0.0, 1.0)
        self._last_tick = now

        if self.active_job and not self._job_paused and self.state != "ESTOP":
            self._job_elapsed_s += dt
            ratio = _clamp(self._job_elapsed_s / max(1.0, self._job_duration_s), 0.0, 1.0)
            self.x = round(_clamp(140.0 + 52.0 * math.cos(self._job_elapsed_s * 1.4), 18.0, 240.0), 1)
            self.y = round(_clamp(90.0 + 36.0 * math.sin(self._job_elapsed_s * 1.1), 18.0, 160.0), 1)
            self.speed = 40.0
            self.state = "RUN"
            self.laser_pm = 420
            self.temp_c = round(_clamp(self.temp_c + (28.5 - self.temp_c) * dt * 0.25, 22.0, 42.0), 1)
            self.active_job["progress_pct"] = round(ratio * 100.0, 1)
            self.active_job["elapsed_s"] = int(self._job_elapsed_s)
            self.active_job["remaining_s"] = max(0, int(self._job_duration_s - self._job_elapsed_s))
            self.active_job["message"] = f"正在激光雕刻 ({int(round(ratio * 100))}%)"

            if ratio >= 1.0:
                finished = {
                    "job_id": self.active_job["job_id"],
                    "name": self.active_job["job_name"],
                    "status": "completed",
                    "total_raster_rows": self.active_job.get("total_raster_rows", 0),
                    "total_segments": self.active_job.get("total_segments", 0),
                }
                self.history.insert(0, finished)
                self.history = self.history[:40]
                if self._active_order_id:
                    self.db.update_order_status(self._active_order_id, status="completed")
                self.db.append_log("INFO", "device", f"打印任务完成：{finished['name']}")
                self.active_job = None
                self._active_order_id = ""
                self.state = "IDLE"
                self.speed = 0.0
                self.laser_pm = 50 if self.aim_on else 0
        else:
            self.temp_c = round(_clamp(self.temp_c + (23.4 - self.temp_c) * dt * 0.2, 20.0, 45.0), 1)
            if not self.active_job and self.state not in ("ESTOP",):
                self.speed = 0.0
                self.laser_pm = 50 if self.aim_on else 0

    def snapshot(self) -> dict[str, Any]:
        self._tick()
        if self.active_job:
            streamer = {
                "status": "paused" if self._job_paused else "running",
                "job_id": self.active_job["job_id"],
                "job_name": self.active_job["job_name"],
                "message": "已暂停" if self._job_paused else self.active_job.get("message", "加工中"),
                "progress_pct": self.active_job.get("progress_pct", 0.0),
                "elapsed_s": self.active_job.get("elapsed_s", 0),
                "remaining_s": self.active_job.get("remaining_s", 0),
            }
        else:
            streamer = {"status": "idle", "job_id": "", "job_name": "", "message": "等待队列任务", "progress_pct": 0.0}

        return {
            "device_id": self.device_id,
            "source": "cloud_sim",
            "device": {
                "connection": "ready",
                "device_id": self.device_id,
                "telemetry": {
                    "X": f"{self.x:.1f}",
                    "Y": f"{self.y:.1f}",
                    "ZM": f"{self.z_mm:.2f}",
                    "SPD": f"{self.speed:.1f}",
                    "TEMP": f"{self.temp_c:.1f}",
                    "RH": "48.5",
                    "M1C": "118",
                    "M2C": "114",
                    "ZC": "42",
                    "LASER": str(self.laser_pm),
                    "FAN": "1" if self.fan_on else "0",
                    "AIM": "1" if self.aim_on else "0",
                    "XH": "1" if self.xh else "0",
                    "YH": "1" if self.yh else "0",
                    "ZH": "1" if self.zh else "0",
                    "LX": "1" if self.x <= 0.05 else "0",
                    "LY": "1" if self.y <= 0.05 else "0",
                    "XL": "1" if self.x <= 0.05 else "0",
                    "YL": "1" if self.y <= 0.05 else "0",
                    "ST": self.state,
                },
            },
            "rules_state": {
                "enabled": True,
                "temp_c": self.temp_c,
                "rh_pct": 48.5,
                "temp_warn_active": False,
                "temp_estop_active": False,
                "humidity_warn": False,
                "motor_warn_axes": [],
                "energy": {"total_laser_sec": 0.0, "total_laser_hours": 0.0, "active_emission_sec": 0.0, "total_energy_wh": 0.0},
                "health_score": 65 if self.state == "ESTOP" else 100,
            },
            "vision_state": {
                "enabled": False,
                "drill_only_mode": True,
                "ai_backend": "multi_feature_cv",
                "bpu_runtime_available": False,
                "frames_processed": 0,
                "infer_ms": 0.0,
                "fire_score": 0.0,
                "smoke_score": 0.0,
                "fire_alert_active": False,
                "smoke_alert_active": False,
                "auto_estop_count": 0,
            },
            "health_score": 65 if self.state == "ESTOP" else 100,
            "calibration": {
                "height": dict(self.height_state),
                "region": {
                    "enabled": bool(self.region_polygon and len(self.region_polygon) >= 3),
                    "polygon": self.region_polygon,
                },
            },
            "queue": {
                "active": {"job_id": self.active_job["job_id"]} if self.active_job else None,
                "streamer": streamer,
                "queued": list(self.queued),
                "history": list(self.history),
            },
        }

    def enqueue_job(
        self,
        *,
        name: str,
        raster_rows: int = 0,
        vector_segs: int = 0,
        auto_start: bool = False,
        order_id: str = "",
    ) -> dict[str, Any]:
        jid = f"job_{secrets.token_hex(4)}"
        item = {
            "job_id": jid,
            "name": name,
            "status": "queued",
            "total_raster_rows": int(raster_rows),
            "total_segments": int(vector_segs),
            "order_id": order_id,
        }
        self.queued.insert(0, item)
        started = False
        if auto_start and self.active_job is None and self.state != "ESTOP":
            started = self.start_job(jid)
        return {"ok": True, "job_id": jid, "name": name, "auto_started": started}

    def start_job(self, job_id: str) -> bool:
        if self.state == "ESTOP":
            return False
        idx = next((i for i, j in enumerate(self.queued) if j["job_id"] == job_id), -1)
        if idx >= 0:
            item = self.queued.pop(idx)
        else:
            item = next((j for j in self.history if j["job_id"] == job_id), None)
            if not item:
                return False
        self.active_job = {
            "job_id": item["job_id"],
            "job_name": item["name"],
            "progress_pct": 1.0,
            "elapsed_s": 0,
            "remaining_s": 28,
            "message": "正在激光雕刻 (1%)",
            "total_raster_rows": item.get("total_raster_rows", 0),
            "total_segments": item.get("total_segments", 0),
        }
        self._active_order_id = str(item.get("order_id") or "")
        if self._active_order_id:
            self.db.update_order_status(self._active_order_id, status="printing", job_id=item["job_id"])
        self._job_elapsed_s = 0.0
        self._job_duration_s = 28.0
        self._job_paused = False
        self.state = "RUN"
        return True

    def job_action(self, job_id: str, action: str) -> dict[str, Any]:
        if action == "start":
            ok = self.start_job(job_id)
            return {"ok": ok}
        if action == "requeue":
            item = next((j for j in self.history if j["job_id"] == job_id), None)
            if not item:
                return {"ok": False, "error": "任务不存在"}
            new_j = dict(item)
            new_j["job_id"] = f"job_{secrets.token_hex(4)}"
            new_j["status"] = "queued"
            self.queued.insert(0, new_j)
            return {"ok": True, "job_id": new_j["job_id"]}
        if action == "pause" and self.active_job:
            self._job_paused = True
            self.state = "PAUSED"
            self.laser_pm = 0
            return {"ok": True}
        if action == "resume" and self.active_job:
            self._job_paused = False
            self.state = "RUN"
            return {"ok": True}
        if action in ("abort", "stop") and self.active_job:
            aborted = {
                "job_id": self.active_job["job_id"],
                "name": self.active_job["job_name"],
                "status": "aborted",
                "total_raster_rows": self.active_job.get("total_raster_rows", 0),
                "total_segments": self.active_job.get("total_segments", 0),
            }
            self.history.insert(0, aborted)
            if self._active_order_id:
                self.db.update_order_status(self._active_order_id, status="aborted")
            self.active_job = None
            self._active_order_id = ""
            self._job_paused = False
            self.laser_pm = 0
            if self.state != "ESTOP":
                self.state = "IDLE"
            return {"ok": True}
        return {"ok": True}

    def jog(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "estop":
            self.state = "ESTOP"
            self.laser_pm = 0
            self.aim_on = False
            self.speed = 0.0
            if self.active_job:
                self.job_action(self.active_job["job_id"], "abort")
            return {"ok": True}
        if action == "unlock":
            if self.state == "ESTOP":
                self.state = "IDLE"
            return {"ok": True}
        if action in ("stop", "release"):
            self.speed = 0.0
            if self.state != "ESTOP":
                self.state = "IDLE"
            self._hold_cfg = None
            return {"ok": True}
        if self.state == "ESTOP":
            return {"ok": False, "error": "设备处于急停锁存状态，请先解锁"}
        if action == "hold":
            axis = str(payload.get("axis") or "XY").upper()
            direction = str(payload.get("direction") or "").upper()
            rpm = int(_clamp(float(payload.get("rpm", 45)), 8, 220))
            if (axis == "XY" and direction not in ("U", "D", "L", "R", "UL", "UR", "DL", "DR")) or (
                axis == "Z" and direction not in ("U", "D")
            ):
                return {"ok": False, "error": f"不支持的连移方向：{axis}/{direction}"}
            self._hold_cfg = {"axis": axis, "direction": direction, "rpm": rpm}
            self.state = "HOLD"
            self._apply_hold_tick(step_scale=0.6)
            return {"ok": True}
        if action == "renew":
            cfg = getattr(self, "_hold_cfg", None)
            if not cfg:
                return {"ok": True, "active": False}
            self._apply_hold_tick(step_scale=1.0)
            return {"ok": True, "active": True}
        if action == "step":
            self.x = round(_clamp(self.x + float(payload.get("dx", 0.0)), 0.0, 280.0), 1)
            self.y = round(_clamp(self.y + float(payload.get("dy", 0.0)), 0.0, 180.0), 1)
            return {"ok": True}
        if action == "goto":
            self.x = round(_clamp(float(payload.get("x", self.x)), 0.0, 280.0), 1)
            self.y = round(_clamp(float(payload.get("y", self.y)), 0.0, 180.0), 1)
            return {"ok": True}
        if action == "z_step":
            self.z_mm = round(_clamp(self.z_mm + float(payload.get("dz_mm", 0.0)), -56.0, 0.0), 2)
            return {"ok": True}
        if action == "z_goto":
            self.z_mm = round(_clamp(float(payload.get("z_mm", self.z_mm)), -56.0, 0.0), 2)
            return {"ok": True}
        if action in ("home_all", "home_xy", "home_z"):
            if action in ("home_all", "home_xy"):
                self.x = 0.0
                self.y = 0.0
                self.xh = True
                self.yh = True
            if action in ("home_all", "home_z"):
                self.z_mm = -1.0
                self.zh = True
            return {"ok": True}
        if action == "fan":
            self.fan_on = bool(payload.get("enabled", False))
            return {"ok": True}
        if action == "laser":
            pm = int(_clamp(float(payload.get("permille", 0)), 0, 100))
            self.aim_on = pm > 0
            self.laser_pm = pm
            return {"ok": True}
        return {"ok": True}

    def _apply_hold_tick(self, *, step_scale: float = 1.0) -> None:
        cfg = getattr(self, "_hold_cfg", None)
        if not cfg:
            return
        axis = cfg["axis"]
        d = cfg["direction"]
        rpm = float(cfg["rpm"])
        if axis == "Z":
            dz = (rpm / 60.0) * 12.0 * 0.22 * step_scale
            if d == "D":
                dz = -dz
            self.z_mm = round(_clamp(self.z_mm + dz, -56.0, 0.0), 2)
            return
        dx = (-1.0 if "L" in d else (1.0 if "R" in d else 0.0))
        dy = (-1.0 if "U" in d else (1.0 if "D" in d else 0.0))
        if dx != 0.0 and dy != 0.0:
            dx *= 0.7071
            dy *= 0.7071
        dist = (rpm / 60.0) * 40.0 * 0.22 * step_scale
        self.x = round(_clamp(self.x + dx * dist, 0.0, 280.0), 1)
        self.y = round(_clamp(self.y + dy * dist, 0.0, 180.0), 1)

    def cal_height(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "set_bed":
            self.height_state["z_bed_mm"] = -56.0
            self.height_state["focal_offset_mm"] = 0.0
        elif action == "latch_current":
            self.height_state["z_focus_mm"] = self.z_mm
        elif action == "set_thickness":
            th = _clamp(float(payload.get("thickness_mm", 3.0)), 0.0, 56.0)
            self.height_state["z_focus_mm"] = round(_clamp(-56.0 + th, -56.0, 0.0), 2)
        return {"ok": True, "height": dict(self.height_state)}

    def set_region(self, points: list[list[float]] | None) -> dict[str, Any]:
        if not points or len(points) < 3:
            self.region_polygon = None
        else:
            self.region_polygon = [[round(_clamp(p[0], 0.0, 280.0), 1), round(_clamp(p[1], 0.0, 180.0), 1)] for p in points]
        self.db.set_kv("region_polygon", self.region_polygon or [])
        return {"ok": True, "enabled": bool(self.region_polygon), "polygon": self.region_polygon}


class CloudWebServer:
    """MT-Laser 云端 Web 应用：RBAC 认证、用户下单、管理员审核与设备全权管控。"""

    def __init__(
        self,
        *,
        web_root: Path,
        db_path: Path,
        uploads_dir: Path,
        firmware_dir: Path | None = None,
        mqtt_host: str | None = None,
        mqtt_port: int | None = None,
        mqtt_username: str | None = None,
        mqtt_password: str | None = None,
        mqtt_enabled: bool | None = None,
        concurrent_online_window_s: float | None = None,
    ):
        self.web_root = Path(web_root)
        self.uploads_dir = Path(uploads_dir)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.firmware_dir = Path(firmware_dir) if firmware_dir is not None else (self.uploads_dir.parent / "firmware")
        self.firmware_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir = self.uploads_dir / "event_snapshots"
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self.timelapse_dir = self.uploads_dir / "timelapse"
        self.timelapse_dir.mkdir(parents=True, exist_ok=True)
        self.db = WebDatabase(db_path)
        self.notifier = AlertNotifier(self.db)
        self.demo_fleet = DemoFleetManager(self.db)
        self.vdev = CloudVirtualDevice(self.db)
        self._login_attempts: dict[str, list[float]] = {}
        # 工业互联网主动安全防线（防弱口令爆破 429 / 异常高频限流 429 / 越权 403 / 非法接入 401 / 急停锁 423 实时态势）
        self.security_defense = SecurityDefenseManager()
        self.security_defense.set_listener(self._on_security_defense_update)
        # 工业互联网低代码规则编排器 & 异构标准 Modbus TCP 适配器（纯标准库实现 FC=0x03）
        self.rule_orchestrator = iiot_platform_hub.RuleOrchestrator(self.db)
        self.modbus_adapter = ModbusTcpGatewayAdapter(
            port=int(os.environ.get("MT_MODBUS_PORT") or 0),
            telemetry_provider=self._modbus_telemetry_provider,
        )
        # 工业云平台服务器实时监控与运维服务（CPU/内存/磁盘/网络/进程/SQLite/一键安全运维）
        self.server_monitor = ServerMonitorService(
            db=self.db,
            uploads_dir=self.uploads_dir,
            firmware_dir=self.firmware_dir,
            runtime_provider=self._collect_server_runtime_stats,
        )
        # ws -> (user_dict, device_id)（使用 dict 避免 user dict 无法哈希进入 set 触发 TypeError）
        self._ws_clients: dict[web.WebSocketResponse, tuple[dict[str, Any], str]] = {}
        # 摄像头 H.264 WS 观众索引：ws -> {"username": str, "token": str, "ip": str}
        self._camera_ws_clients: dict[web.WebSocketResponse, dict[str, Any]] = {}
        # 同账号跨 IP 并发在线踢下线守卫：活跃判定窗口与已吊销令牌短期提示缓存
        self.concurrent_online_window_s: float = max(
            1.0,
            float(concurrent_online_window_s if concurrent_online_window_s is not None else CONCURRENT_ONLINE_WINDOW_S),
        )
        self._kicked_tokens: dict[str, dict[str, Any]] = {}
        self._http_client: ClientSession | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bg_tasks: set[asyncio.Task] = set()
        self._series_last_write_mono: dict[str, float] = {}
        self._series_last_prune_mono: float = 0.0
        self.series_sample_interval_s: float = 5.0
        # 工业故障一键演练台运行时状态（纯内存非持久化，带自动超时恢复兜底，绝不损伤物理硬件）
        self._fault_drills: dict[str, dict[str, Any]] = {}
        self._fault_drill_cleared_at: dict[str, float] = {}
        self._fault_drill_event_ids: dict[str, list[int]] = {}
        # 云服务器宕机演练运行时状态（纯内存非持久化，带自动超时兜底；/ops/outage 永不被拦截）
        self._cloud_outage: dict[str, Any] | None = None
        self._cloud_outage_rdk_devices: list[str] = []

        # 多设备 WSS 视频/兼容桥接注册表（device_id -> session dict）
        self._bridge_sessions: dict[str, dict[str, Any]] = {}
        # 单机向后兼容别名（指向最近活跃会话）
        self._bridge_ws: web.WebSocketResponse | None = None
        self._bridge_meta: dict[str, Any] = {}
        self._bridge_status: dict[str, Any] | None = None
        self._bridge_last_seen: float = 0.0
        self._bridge_rpcs: dict[str, asyncio.Future] = {}
        self._ensure_bridge_token()

        # 标准 MQTT 物联中枢（由参数或环境变量 MT_MQTT_* 启用）
        env_en = os.environ.get("MT_MQTT_ENABLED", "").strip().lower()
        m_host = mqtt_host if mqtt_host is not None else os.environ.get("MT_MQTT_HOST", "").strip()
        m_port = int(mqtt_port if mqtt_port is not None else (os.environ.get("MT_MQTT_PORT") or 1883))
        m_user = mqtt_username if mqtt_username is not None else os.environ.get("MT_MQTT_USERNAME", "").strip()
        m_pass = mqtt_password if mqtt_password is not None else os.environ.get("MT_MQTT_PASSWORD", "")
        use_mqtt = mqtt_enabled if mqtt_enabled is not None else (env_en in ("1", "true", "yes") or bool(m_host))
        self.mqtt_hub: MqttIoTHub | None = (
            MqttIoTHub(
                self.db,
                host=m_host or "127.0.0.1",
                port=m_port,
                username=m_user,
                password=m_pass,
                on_event=self._on_mqtt_event_threadsafe,
                on_property=self._on_mqtt_property_threadsafe,
                on_offline=self._on_mqtt_offline_threadsafe,
                stale_timeout_s=MQTT_STALE_TIMEOUT_S,
                lwt_grace_s=MQTT_LWT_GRACE_S,
            )
            if use_mqtt
            else None
        )

    def _ensure_bridge_token(self) -> str:
        tok = self.db.get_kv("bridge_token")
        if not isinstance(tok, str) or len(tok) < 16:
            tok = secrets.token_urlsafe(32)
            self.db.set_kv("bridge_token", tok)
        return tok

    def _get_bridge_token(self) -> str:
        return self._ensure_bridge_token()

    def _get_wss_session(self, device_id: str | None = None) -> dict[str, Any] | None:
        now = time.monotonic()
        # RDK 每 3s 发送保活帧，20s 无任何上下行即判为离线（吸收 Wi-Fi/5G 短时抖动同时保持真断网快速感知）
        wss_stale_s = WSS_BRIDGE_STALE_S
        if device_id:
            sess = self._bridge_sessions.get(device_id)
            if sess and sess.get("ws") is not None and not sess["ws"].closed and (now - sess.get("last_seen", 0.0)) < wss_stale_s:
                return sess
            return None
        for sess in self._bridge_sessions.values():
            if sess.get("ws") is not None and not sess["ws"].closed and (now - sess.get("last_seen", 0.0)) < wss_stale_s:
                return sess
        return None

    def _wss_is_online(self, device_id: str | None = None) -> bool:
        return self._get_wss_session(device_id) is not None

    def _mqtt_is_online(self, device_id: str | None = None) -> bool:
        if self.mqtt_hub is None:
            return False
        if device_id:
            return self.mqtt_hub.is_device_online(device_id)
        return bool(self.mqtt_hub.list_online_device_ids())

    def _bridge_is_online(self, device_id: str | None = None) -> bool:
        return self._mqtt_is_online(device_id) or self._wss_is_online(device_id)

    def _resolve_device_id(self, request: web.Request | None = None, explicit: str | None = None) -> str:
        did = str(explicit or "").strip()
        if not did and request is not None:
            did = str(request.query.get("device_id") or "").strip()
        if did:
            return did
        if self.mqtt_hub is not None:
            m_ids = self.mqtt_hub.list_online_device_ids()
            if m_ids:
                return m_ids[0]
        sess = self._get_wss_session(None)
        if sess is not None:
            return str(sess.get("device_id") or "")
        # 若所有真机当前离线，仍返回最近活跃的已注册真机 ID，绝不隐式滑落到云端仿真
        for row in self.db.list_devices():
            r_did = str(row.get("device_id") or "").strip()
            if r_did and not self.demo_fleet.is_demo_device(r_did):
                return r_did
        return ""

    def _is_known_real_device(self, device_id: str | None) -> bool:
        did = str(device_id or "").strip()
        if not did or self.demo_fleet.is_demo_device(did):
            return False
        if did in self._bridge_sessions:
            return True
        if self.mqtt_hub is not None and did in self.mqtt_hub.devices:
            return True
        return self.db.get_device(did) is not None

    def _build_offline_real_status(self, device_id: str) -> dict[str, Any]:
        """构建真实机台离线时的标准状态快照（明确展示离线态，绝不回退云端仿真）。"""
        did = str(device_id or "mt-laser-device").strip()
        row = self.db.get_device(did) or {}
        fw = str(row.get("fw_version") or "")
        lan_ip = str(row.get("lan_ip") or "")
        if self.mqtt_hub is not None and did in self.mqtt_hub.devices:
            meta = self.mqtt_hub.devices[did].get("meta") or {}
            fw = fw or str(meta.get("fw_version") or "")
            lan_ip = lan_ip or str(meta.get("lan_ip") or "")
        return {
            "ok": True,
            "source": "rdk_offline",
            "simulated": False,
            "protocol": "offline",
            "device_id": did,
            "device_name": str(row.get("name") or did),
            "location": str(row.get("location") or "主实机工位（RDK X5 + STM32）"),
            "fleet_status": "offline",
            "fleet_label": "离线",
            "orderable": False,
            "order_block_reason": f"机台 {did} 当前已【离线】，暂无法接单或控制",
            "fault_summary": "真实设备已断开连接，请检查 RDK 电源或网络",
            "health_score": 0,
            "device": {
                "connection": "offline",
                "device_id": did,
                "inhibited": True,
                "info": {
                    "VER": fw,
                    "DEV": did,
                },
                "telemetry": {
                    "X": "0.00",
                    "Y": "0.00",
                    "ZM": "0.00",
                    "SPD": "0.0",
                    "TEMP": "NA",
                    "RH": "NA",
                    "M1C": "NA",
                    "M2C": "NA",
                    "ZC": "NA",
                    "LASER": "0",
                    "FAN": "0",
                    "AIM": "0",
                    "STATE": "OFFLINE",
                    "ST": "OFFLINE",
                    "ORG": "0",
                    "XH": "0",
                    "YH": "0",
                    "ZH": "0",
                },
            },
            "rules_state": {
                "enabled": False,
                "temp_c": None,
                "rh_pct": None,
                "temp_warn_active": False,
                "temp_estop_active": False,
                "humidity_warn": False,
                "motor_warn_axes": [],
                "health_score": 0,
            },
            "vision_state": {
                "enabled": False,
                "drill_only_mode": True,
                "fire_alert_active": False,
                "smoke_alert_active": False,
            },
            "calibration": {
                "height": {"mode": "manual_thickness", "z_bed_mm": -56.0, "focal_offset_mm": 0.0, "z_focus_mm": None},
                "region": {"enabled": False, "polygon": None},
            },
            "camera": {"status": "offline", "message": "设备已离线"},
            "lan": {"ip": lan_ip},
            "queue": {
                "active": None,
                "streamer": {
                    "status": "idle",
                    "job_name": "",
                    "progress_pct": 0.0,
                    "completed_segments": 0,
                    "total_segments": 0,
                    "elapsed_s": 0.0,
                    "eta_s": 0.0,
                },
                "queued": [],
                "history": [],
            },
        }

    def _get_live_region_polygon(self, device_id: str | None = None) -> list[list[float]] | None:
        did = self._resolve_device_id(explicit=device_id)
        status = None
        if did and self.mqtt_hub is not None and self.mqtt_hub.is_device_online(did):
            status = self.mqtt_hub.get_device_status(did)
        if status is None:
            sess = self._get_wss_session(did or None)
            if sess and isinstance(sess.get("status"), dict):
                status = sess["status"]
        if isinstance(status, dict):
            reg = (status.get("calibration") or {}).get("region") or {}
            if reg.get("enabled") and isinstance(reg.get("polygon"), list) and len(reg["polygon"]) >= 3:
                return reg["polygon"]
        # 仿真机台模式同步沿用 vdev 当前安全围栏，确保预览与上传校验口径 100% 一致
        if (not did or not self._is_known_real_device(did)) and self.demo_fleet.get_profile(did) is None:
            vpoly = getattr(self.vdev, "region_polygon", None)
            if isinstance(vpoly, list) and len(vpoly) >= 3:
                return vpoly
        return None

    def _device_protocol(self, device_id: str) -> str:
        m_on = self._mqtt_is_online(device_id)
        w_on = self._wss_is_online(device_id)
        if m_on and w_on:
            return "mqtt+wss"
        if m_on:
            return "mqtt"
        if w_on:
            return "wss"
        return "offline"

    def _bridge_summary(self) -> dict[str, Any]:
        did = self._resolve_device_id()
        sess = self._get_wss_session(did or None)
        online = self._bridge_is_online(did or None)
        meta = (sess or {}).get("meta") or self._bridge_meta
        last_seen = (sess or {}).get("last_seen") or self._bridge_last_seen
        ago = round(max(0.0, time.monotonic() - last_seen), 1) if last_seen else None
        viewers = sum(len(s.get("camera_viewers") or {}) for s in self._bridge_sessions.values())
        mqtt_sum = self.mqtt_hub.summary() if self.mqtt_hub is not None else {"enabled": False, "connected": False, "online_count": 0}
        return {
            "online": online,
            "device_id": did or meta.get("device_id", ""),
            "lan_ip": meta.get("lan_ip", ""),
            "lan_port": meta.get("lan_port", 8090),
            "connected_at": meta.get("connected_at"),
            "last_seen_ago_s": ago,
            "camera_viewers": viewers,
            "protocol": self._device_protocol(did) if did else "offline",
            "mqtt": mqtt_sum,
            "wss_devices": [k for k in self._bridge_sessions if self._wss_is_online(k)],
        }

    async def _bridge_ws_send_json(self, sess: dict[str, Any], obj: dict[str, Any]) -> None:
        ws = sess.get("ws")
        if ws is None or ws.closed:
            return
        lock = sess.get("send_lock")
        if lock is not None:
            async with lock:
                if not ws.closed:
                    await ws.send_json(obj)
        else:
            await ws.send_json(obj)

    async def _send_camera_demand(self, sess: dict[str, Any]) -> None:
        ws = sess.get("ws")
        if ws is None or ws.closed:
            return
        mjpeg_viewers = sess.get("camera_viewers") or {}
        h264_viewers = sess.get("h264_viewers") or {}
        want_mjpeg = len(mjpeg_viewers) > 0
        want_h264 = len(h264_viewers) > 0
        active = want_mjpeg or want_h264
        modes = list(mjpeg_viewers.values()) + [str(v.get("mode") or "live") for v in h264_viewers.values()]
        mode = "hd" if any(m == "hd" for m in modes) else "live"
        prev_demand_mode = sess.get("h264_demand_mode")
        sess["h264_demand_mode"] = mode if want_h264 else None
        if not want_h264:
            sess.get("h264_init", {}).clear()
            sess.get("h264_gop", {}).clear()
            sess["h264_active_mode"] = None
        elif prev_demand_mode and prev_demand_mode != mode:
            # 模式切换时清空非目标模式缓存，防止切流瞬间给新观众喂旧模式缓存 init
            for k in list((sess.get("h264_init") or {}).keys()):
                if k != mode:
                    sess["h264_init"].pop(k, None)
            for k in list((sess.get("h264_gop") or {}).keys()):
                if k != mode:
                    sess["h264_gop"].pop(k, None)
            if sess.get("h264_active_mode") != mode:
                sess.get("h264_init", {}).pop(mode, None)
                sess.get("h264_gop", {}).pop(mode, None)
        try:
            await self._bridge_ws_send_json(
                sess,
                {
                    "type": "camera_demand",
                    "active": active,
                    "mode": mode,
                    "want_h264": want_h264,
                    "want_mjpeg": want_mjpeg,
                },
            )
        except Exception:
            pass

    async def _schedule_camera_demand_update(self, sess: dict[str, Any]) -> None:
        idle_task = sess.get("camera_idle_task")
        if idle_task is not None and not idle_task.done():
            idle_task.cancel()
            sess["camera_idle_task"] = None
        total = len(sess.get("camera_viewers") or {}) + len(sess.get("h264_viewers") or {})
        if total > 0:
            await self._send_camera_demand(sess)
        else:
            async def _delayed_off():
                await asyncio.sleep(2.0)
                rem = len(sess.get("camera_viewers") or {}) + len(sess.get("h264_viewers") or {})
                if rem == 0:
                    await self._send_camera_demand(sess)
            sess["camera_idle_task"] = asyncio.create_task(_delayed_off())

    async def _bridge_rpc(
        self,
        method: str,
        payload: dict[str, Any],
        timeout_s: float = 15.0,
        *,
        device_id: str | None = None,
    ) -> dict[str, Any] | None:
        did = self._resolve_device_id(explicit=device_id)
        mqtt_err: dict[str, Any] | None = None
        # 优先走标准 MQTT Service RPC（控制面与视频面解耦）；若遇到瞬断/超时且 WSS 在线则自动无缝回退 WSS 重试
        if did and self.mqtt_hub is not None and self.mqtt_hub.is_device_online(did):
            m_res = await self.mqtt_hub.invoke_service(did, method, payload, timeout_s=timeout_s)
            if isinstance(m_res, dict) and (m_res.get("ok") or int(m_res.get("_status", 0)) not in (0, 502, 503, 504)):
                return m_res
            mqtt_err = m_res

        # 回退至 WSS 桥接通道 RPC
        sess = self._get_wss_session(did or None)
        ws = sess.get("ws") if sess else None
        if ws is None or ws.closed:
            return mqtt_err
        req_id = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._bridge_rpcs[req_id] = fut
        try:
            await self._bridge_ws_send_json(sess, {"type": "rpc", "id": req_id, "method": method, "payload": payload})
            res = await asyncio.wait_for(fut, timeout=timeout_s)
            return res if isinstance(res, dict) else {"ok": True, "data": res}
        except asyncio.TimeoutError:
            return {"ok": False, "error": f"RDK 桥接指令超时 ({method})", "_status": 504}
        except Exception as exc:
            return {"ok": False, "error": f"RDK 桥接通信异常：{exc}", "_status": 502}
        finally:
            self._bridge_rpcs.pop(req_id, None)

    def _get_upstream_cfg(self) -> dict[str, str]:
        saved = self.db.get_kv("upstream_rdk") or {}
        return {
            "base_url": str(saved.get("base_url") or "").strip().rstrip("/"),
            "token": str(saved.get("token") or "").strip(),
            "camera_url": str(saved.get("camera_url") or "").strip(),
        }

    async def _upstream_json(self, method: str, path: str, payload: dict | None = None, timeout_s: float = 4.0) -> dict | None:
        up = self._get_upstream_cfg()
        if not up["base_url"] or self._http_client is None:
            return None
        headers = {}
        if up["token"]:
            headers["Authorization"] = f"Bearer {up['token']}"
        try:
            async with self._http_client.request(
                method,
                up["base_url"] + path,
                json=payload,
                headers=headers,
                timeout=ClientTimeout(total=timeout_s),
            ) as resp:
                if resp.status >= 400:
                    return None
                return await resp.json()
        except Exception:
            return None

    def _extract_token(self, request: web.Request) -> str | None:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        tok = request.cookies.get(SESSION_COOKIE_NAME)
        if tok:
            return tok.strip()
        qtok = request.query.get("token")
        return qtok.strip() if qtok else None

    @staticmethod
    def _parse_ip_info(raw: str | None) -> tuple[str, str, str]:
        """解析并归一化客户端 IP，返回 (规范展示 IP, 协议族 ipv4/ipv6/unknown, 冲突比对键)。

        说明：
          - IPv4 映射 IPv6（::ffff:a.b.c.d）归并至标准 IPv4；
          - IPv6 环回 ::1 与 IPv4 环回 127.0.0.1 统一归并，避免本机双栈冲突；
          - IPv6 按 /64 子网前缀归一，兼容 RFC 4941 隐私临时地址后 64 位轮换，同时严格区分不同网络。
        """
        s = str(raw or "").strip()
        if not s:
            return ("", "unknown", "")
        if s.startswith("[") and s.endswith("]"):
            s = s[1:-1].strip()
        if "%" in s:
            s = s.split("%", 1)[0].strip()
        s = s.lower()
        if not s or s == "unknown":
            return ("unknown", "unknown", "")
        try:
            addr = ipaddress.ip_address(s)
        except ValueError:
            if s.startswith("::ffff:") and "." in s:
                return CloudWebServer._parse_ip_info(s[7:])
            return (s, "unknown", s)
        if isinstance(addr, ipaddress.IPv6Address):
            if addr.ipv4_mapped is not None:
                v4 = str(addr.ipv4_mapped)
                return (v4, "ipv4", v4)
            if addr.is_loopback:
                return ("127.0.0.1", "ipv4", "127.0.0.1")
            net = ipaddress.IPv6Network(f"{addr.compressed}/64", strict=False)
            return (addr.compressed, "ipv6", str(net))
        v4 = str(addr)
        return (v4, "ipv4", v4)

    @classmethod
    def _normalize_ip(cls, raw: str | None) -> str:
        disp, _fam, _key = cls._parse_ip_info(raw)
        return disp

    @classmethod
    def _extract_bound_ips(cls, rec: dict[str, Any]) -> tuple[str, str, str, str]:
        """提取会话/WS 记录绑定的双栈 IP 信息：(v4_disp, v4_key, v6_disp, v6_key)。"""
        v4_disp = v4_key = v6_disp = v6_key = ""
        for field in ("login_ipv4", "login_ipv6", "ws_ip", "ip", "login_ip"):
            raw = str(rec.get(field) or "").strip()
            if not raw:
                continue
            disp, fam, key = cls._parse_ip_info(raw)
            if fam == "ipv4" and key and not v4_key:
                v4_disp, v4_key = disp, key
            elif fam == "ipv6" and key and not v6_key:
                v6_disp, v6_key = disp, key
        return v4_disp, v4_key, v6_disp, v6_key

    @classmethod
    def _client_ip(cls, request: web.Request) -> str:
        cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
        xff = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return cls._normalize_ip(cf_ip or xff or request.remote) or "unknown"

    @staticmethod
    def _parse_device_signature(request: web.Request) -> tuple[str, str]:
        """提取粗粒度设备特征签名与可读标签（兼容同设备浏览器小版本升级，区分跨 OS/浏览器/脚本）。"""
        ua = str(request.headers.get("User-Agent") or "").strip()
        ua_l = ua.lower()
        ch_plat = str(request.headers.get("Sec-CH-UA-Platform") or "").strip().strip('"').lower()
        ch_mob = str(request.headers.get("Sec-CH-UA-Mobile") or "").strip()

        if "iphone" in ua_l or "ipad" in ua_l or "ios" in ch_plat:
            os_fam = "iOS"
        elif "android" in ua_l or "android" in ch_plat:
            os_fam = "Android"
        elif "harmonyos" in ua_l or "openharmony" in ua_l:
            os_fam = "HarmonyOS"
        elif "windows" in ua_l or "windows" in ch_plat:
            os_fam = "Windows"
        elif "mac os" in ua_l or "macintosh" in ua_l or "macos" in ch_plat:
            os_fam = "macOS"
        elif "linux" in ua_l or "linux" in ch_plat:
            os_fam = "Linux"
        else:
            os_fam = "OtherOS"

        if "edg/" in ua_l or "edga/" in ua_l or "edgios/" in ua_l:
            br_fam = "Edge"
        elif "micromessenger" in ua_l:
            br_fam = "WeChat"
        elif "firefox/" in ua_l or "fxios/" in ua_l:
            br_fam = "Firefox"
        elif "opr/" in ua_l or "opera" in ua_l:
            br_fam = "Opera"
        elif "chrome/" in ua_l or "crios/" in ua_l:
            br_fam = "Chrome"
        elif "safari/" in ua_l:
            br_fam = "Safari"
        elif "python" in ua_l or "aiohttp" in ua_l or "httpx" in ua_l or "requests" in ua_l:
            br_fam = "PythonClient"
        elif "curl/" in ua_l:
            br_fam = "curl"
        else:
            br_fam = "Client"

        is_mob = "1" if (ch_mob == "?1" or os_fam in ("iOS", "Android", "HarmonyOS") or "mobile" in ua_l) else "0"
        raw_sig = f"{os_fam}|{br_fam}|{is_mob}"
        ua_sig = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:16]
        label = f"{os_fam} · {br_fam}" if os_fam != "OtherOS" else br_fam
        return ua_sig, label

    @staticmethod
    def _cookie_client_id(request: web.Request) -> str:
        return str(request.cookies.get(CLIENT_ID_COOKIE_NAME) or "").strip()

    @staticmethod
    def _request_client_id(request: web.Request) -> str:
        cid = str(request.get(CLIENT_ID_REQ_KEY) or request.cookies.get(CLIENT_ID_COOKIE_NAME) or "").strip()
        if not cid:
            cid = secrets.token_urlsafe(18)
            request[CLIENT_ID_REQ_KEY] = cid
        return cid

    def _sync_ws_dual_stack_ip(
        self,
        username: str,
        *,
        token: str = "",
        client_id: str = "",
        ipv4: str = "",
        ipv6: str = "",
        ua_sig: str = "",
        device_label: str = "",
        replace_ip: bool = False,
    ) -> None:
        """同步将同设备的最新双栈/切网 IP 与设备特征写入内存中的活跃 WS 记录。"""
        for ws, (usr, _did) in list(self._ws_clients.items()):
            if ws.closed or usr.get("username") != username:
                continue
            same_tok = bool(token and usr.get("token") == token)
            same_cid = bool(client_id and usr.get("client_id") == client_id)
            if not (same_tok or same_cid):
                continue
            if ipv4 and (replace_ip or not usr.get("login_ipv4")):
                usr["login_ipv4"] = ipv4
            if ipv6 and (replace_ip or not usr.get("login_ipv6")):
                usr["login_ipv6"] = ipv6
            if replace_ip and (ipv4 or ipv6):
                usr["login_ip"] = ipv4 or ipv6
                usr["ws_ip"] = ipv4 or ipv6
            if client_id and not usr.get("client_id"):
                usr["client_id"] = client_id
            if ua_sig and not usr.get("ua_sig"):
                usr["ua_sig"] = ua_sig
            if device_label and not usr.get("device_label"):
                usr["device_label"] = device_label
        for ws, meta in list(self._camera_ws_clients.items()):
            if ws.closed or meta.get("username") != username:
                continue
            same_tok = bool(token and meta.get("token") == token)
            same_cid = bool(client_id and meta.get("client_id") == client_id)
            if not (same_tok or same_cid):
                continue
            if ipv4 and (replace_ip or not meta.get("login_ipv4")):
                meta["login_ipv4"] = ipv4
            if ipv6 and (replace_ip or not meta.get("login_ipv6")):
                meta["login_ipv6"] = ipv6
            if replace_ip and (ipv4 or ipv6):
                meta["ip"] = ipv4 or ipv6
            if client_id and not meta.get("client_id"):
                meta["client_id"] = client_id
            if ua_sig and not meta.get("ua_sig"):
                meta["ua_sig"] = ua_sig
            if device_label and not meta.get("device_label"):
                meta["device_label"] = device_label

    def _prune_kicked_tokens(self, now: float | None = None) -> None:
        t = time.time() if now is None else float(now)
        expired = [k for k, v in self._kicked_tokens.items() if (t - float(v.get("ts") or 0.0)) > KICKED_TOKEN_TTL_S]
        for k in expired:
            self._kicked_tokens.pop(k, None)

    def _record_kicked_tokens(self, tokens: list[str], username: str, message: str = CONCURRENT_IP_KICK_MSG) -> None:
        now = time.time()
        self._prune_kicked_tokens(now)
        for tok in tokens:
            t = str(tok or "").strip()
            if not t:
                continue
            self._kicked_tokens[t] = {
                "code": CONCURRENT_IP_KICK_CODE,
                "message": message,
                "username": username,
                "ts": now,
            }

    def _get_kicked_notice(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        self._prune_kicked_tokens()
        return self._kicked_tokens.get(str(token).strip())

    def _find_concurrent_device_ip_conflicts(
        self,
        username: str,
        current_ip: str,
        *,
        cookie_client_id: str = "",
        ua_sig: str = "",
    ) -> tuple[list[str], dict[str, str], list[str]]:
        """设备与 IP 双校验（单账号单设备互斥）：
          - 同一设备（mt_client_id 与设备特征均匹配）：允许同设备多标签页重登、5G CGNAT IP 漂移、切网及 IPv4/IPv6 双栈切换；
          - 不同设备（即使连同一 Wi-Fi/热点、公网 IP 相同）：一律判定冲突并强制全端踢下线。

        返回:
          (conflict_descriptors, inherited_dual_ips{"ipv4":..., "ipv6":...}, same_device_tokens)
        """
        uname = str(username or "").strip()
        cur_disp, cur_fam, cur_key = self._parse_ip_info(current_ip)
        cid = str(cookie_client_id or "").strip()
        usig = str(ua_sig or "").strip()
        if not uname:
            return [], {}, []

        records: list[dict[str, Any]] = []
        for ws, (usr, _did) in list(self._ws_clients.items()):
            if ws.closed:
                self._ws_clients.pop(ws, None)
                continue
            if usr.get("username") == uname:
                records.append(usr)
        for ws, meta in list(self._camera_ws_clients.items()):
            if ws.closed:
                self._camera_ws_clients.pop(ws, None)
                continue
            if meta.get("username") == uname:
                records.append(meta)
        records.extend(self.db.list_active_sessions(uname, active_within_s=self.concurrent_online_window_s))

        conflicts: list[str] = []
        seen_conflicts: set[str] = set()
        inherited: dict[str, str] = {}
        same_device_tokens: list[str] = []

        for rec in records:
            v4_disp, v4_key, v6_disp, v6_key = self._extract_bound_ips(rec)
            rec_cid = str(rec.get("client_id") or "").strip()
            rec_ua = str(rec.get("ua_sig") or "").strip()
            rec_dev = str(rec.get("device_label") or "").strip() or "已在线设备"
            rec_ip_disp = v4_disp or v6_disp or str(rec.get("login_ip") or rec.get("ws_ip") or rec.get("ip") or "unknown")
            ua_ok = (not rec_ua) or (not usig) or (rec_ua == usig)

            same_device = bool(cid and rec_cid and cid == rec_cid and ua_ok)
            if not rec_cid:
                # 兼容升级前尚未写入 client_id 的老会话：仅当同族 IP 且设备特征一致时视作同设备
                ip_matched = bool(
                    (cur_fam == "ipv4" and cur_key and v4_key == cur_key)
                    or (cur_fam == "ipv6" and cur_key and v6_key == cur_key)
                )
                same_device = ip_matched and ua_ok

            if same_device:
                if v4_disp and "ipv4" not in inherited:
                    inherited["ipv4"] = v4_disp
                if v6_disp and "ipv6" not in inherited:
                    inherited["ipv6"] = v6_disp
                tok = str(rec.get("token") or "").strip()
                if tok and tok not in same_device_tokens:
                    same_device_tokens.append(tok)
                continue

            desc = f"{rec_dev} @ {rec_ip_disp}"
            if desc not in seen_conflicts:
                seen_conflicts.add(desc)
                conflicts.append(desc)

        return conflicts, inherited, same_device_tokens

    def _has_active_ws_for_user(self, username: str) -> bool:
        uname = str(username or "").strip()
        if not uname:
            return False
        for ws, (usr, _did) in list(self._ws_clients.items()):
            if ws.closed:
                self._ws_clients.pop(ws, None)
                continue
            if usr.get("username") == uname:
                return True
        for ws, meta in list(self._camera_ws_clients.items()):
            if ws.closed:
                self._camera_ws_clients.pop(ws, None)
                continue
            if meta.get("username") == uname:
                return True
        return False

    async def _close_user_websockets(
        self,
        username: str,
        *,
        payload: dict[str, Any] | None = None,
        token_only: str | None = None,
    ) -> int:
        """向指定账号的在线 WebSocket 推送下线通知并断开连接。"""
        uname = str(username or "").strip()
        closed_cnt = 0
        for ws, (usr, _did) in list(self._ws_clients.items()):
            if usr.get("username") != uname:
                continue
            if token_only and usr.get("token") != token_only:
                continue
            self._ws_clients.pop(ws, None)
            if not ws.closed:
                if payload is not None:
                    try:
                        await ws.send_json(payload)
                    except Exception:
                        pass
                try:
                    await ws.close(code=4001 if payload else 1000, message=b"CONCURRENT_IP_KICK" if payload else b"LOGOUT")
                except Exception:
                    pass
                closed_cnt += 1
        for ws, meta in list(self._camera_ws_clients.items()):
            if meta.get("username") != uname:
                continue
            if token_only and meta.get("token") != token_only:
                continue
            self._camera_ws_clients.pop(ws, None)
            if not ws.closed:
                try:
                    await ws.close(code=4001 if payload else 1000, message=b"CONCURRENT_IP_KICK" if payload else b"LOGOUT")
                except Exception:
                    pass
                closed_cnt += 1
        return closed_cnt

    def _prepare_concurrent_ip_kick(
        self,
        *,
        username: str,
        existing_ips: list[str],
        trigger_ip: str,
        path: str,
        method: str,
        http_status: int = 403,
        extra_tokens: list[str] | None = None,
        trigger_device: str = "",
        reason_label: str = "不同设备同时在线冲突",
    ) -> tuple[list[str], dict[str, Any]]:
        """同步执行设备与 IP 双校验冲突处置：吊销全端会话、缓存被踢提示、写入审计日志与安全态势。"""
        revoked = self.db.delete_user_sessions(username)
        all_tokens = list(dict.fromkeys([t for t in (revoked + list(extra_tokens or [])) if t]))
        self._record_kicked_tokens(all_tokens, username, CONCURRENT_IP_KICK_MSG)
        existing_str = ", ".join(existing_ips) if existing_ips else "unknown"
        cur_desc = f"{trigger_device} @ {trigger_ip}" if trigger_device else trigger_ip
        self.db.append_log(
            "WARN",
            username,
            f"设备与 IP 双校验强制踢下线（{reason_label}）：已在线 [{existing_str}] 与当前 [{cur_desc}] 冲突，"
            f"已吊销 {len(all_tokens)} 条会话并向用户发出“请联系管理员”告警",
        )
        self.security_defense.record_event(
            category="illegal_access_401",
            http_status=http_status,
            source_ip=trigger_ip,
            actor=username,
            method=method,
            path=path,
            attack_label=f"设备与 IP 双校验拦截：{reason_label}（{existing_str} vs {cur_desc}）",
            defense_action="单账号单设备双校验守卫强制吊销该账号全部在线会话、断开 WebSocket 并提示联系管理员",
            engine="会话安全守卫 · 设备 + IP 双校验",
            zone="身份会话与账号安全边界",
            rule_expr=f"device_id('{username}')/ua_sig/ip 双校验不匹配 ⇒ KICK_ALL_SESSIONS",
            isolation_scope="立即吊销该账号全部令牌并断开在线终端，提示用户联系管理员核查",
        )
        ws_payload = {
            "type": "session_kicked",
            "code": CONCURRENT_IP_KICK_CODE,
            "reason": "device_ip_dual_check",
            "username": username,
            "message": CONCURRENT_IP_KICK_MSG,
            "ts": int(time.time()),
        }
        return all_tokens, ws_payload

    async def _kick_user_for_concurrent_ip(
        self,
        *,
        username: str,
        existing_ips: list[str],
        trigger_ip: str,
        path: str,
        method: str,
        http_status: int = 403,
        extra_tokens: list[str] | None = None,
        trigger_device: str = "",
        reason_label: str = "不同设备同时在线冲突",
    ) -> dict[str, Any]:
        all_tokens, ws_payload = self._prepare_concurrent_ip_kick(
            username=username,
            existing_ips=existing_ips,
            trigger_ip=trigger_ip,
            path=path,
            method=method,
            http_status=http_status,
            extra_tokens=extra_tokens,
            trigger_device=trigger_device,
            reason_label=reason_label,
        )
        ws_closed = await self._close_user_websockets(username, payload=ws_payload)
        return {"revoked_sessions": len(all_tokens), "ws_closed": ws_closed}

    def _current_user(self, request: web.Request) -> dict[str, Any] | None:
        return self.db.get_session_user(self._extract_token(request))

    @staticmethod
    def _raise_kicked_401(message: str = CONCURRENT_IP_KICK_MSG) -> None:
        exc = web.HTTPUnauthorized(
            text=json.dumps(
                {"ok": False, "code": CONCURRENT_IP_KICK_CODE, "kicked": True, "error": message},
                ensure_ascii=False,
            ),
            content_type="application/json",
        )
        exc.del_cookie(SESSION_COOKIE_NAME, path="/")
        raise exc

    def _require_user(self, request: web.Request) -> dict[str, Any]:
        tok = self._extract_token(request)
        kicked = self._get_kicked_notice(tok)
        if kicked is not None:
            self._raise_kicked_401(str(kicked.get("message") or CONCURRENT_IP_KICK_MSG))

        user = self.db.get_session_user(tok, touch=False)
        if not user:
            raise web.HTTPUnauthorized(
                text=json.dumps({"ok": False, "error": "请先登录账号"}, ensure_ascii=False),
                content_type="application/json",
            )

        ip = self._client_ip(request)
        cur_disp, cur_fam, cur_key = self._parse_ip_info(ip)
        v4_disp, v4_key, v6_disp, v6_key = self._extract_bound_ips(user)
        sess_cid = str(user.get("client_id") or "").strip()
        sess_ua = str(user.get("ua_sig") or "").strip()
        sess_dev = str(user.get("device_label") or "").strip() or "原设备"
        cookie_cid = self._cookie_client_id(request)
        cur_ua, cur_dev = self._parse_device_signature(request)

        cid_exact = bool(sess_cid and cookie_cid and cookie_cid == sess_cid)
        cid_conflict = bool(sess_cid and cookie_cid and cookie_cid != sess_cid)
        ua_conflict = bool(sess_ua and cur_ua and sess_ua != cur_ua)
        same_fam_key = v4_key if cur_fam == "ipv4" else (v6_key if cur_fam == "ipv6" else "")
        same_fam_disp = v4_disp if cur_fam == "ipv4" else (v6_disp if cur_fam == "ipv6" else "")
        other_fam_key = v6_key if cur_fam == "ipv4" else (v4_key if cur_fam == "ipv6" else "")
        other_fam_disp = v6_disp if cur_fam == "ipv4" else (v4_disp if cur_fam == "ipv6" else "")
        orig_ip_disp = same_fam_disp or other_fam_disp or str(user.get("login_ip") or "unknown")

        def _reject_or_kick(reason_label: str) -> None:
            now = time.time()
            last_seen = float(user.get("last_seen") or 0.0)
            is_concurrent = (now - last_seen) <= self.concurrent_online_window_s or self._has_active_ws_for_user(
                user["username"]
            )
            if is_concurrent:
                _tokens, ws_payload = self._prepare_concurrent_ip_kick(
                    username=user["username"],
                    existing_ips=[f"{sess_dev} @ {orig_ip_disp}"],
                    trigger_ip=cur_disp or ip,
                    path=request.path,
                    method=request.method,
                    http_status=401,
                    extra_tokens=[tok] if tok else [],
                    trigger_device=cur_dev,
                    reason_label=reason_label,
                )
                self._spawn_bg(self._close_user_websockets(user["username"], payload=ws_payload))
                self._raise_kicked_401(CONCURRENT_IP_KICK_MSG)
            self.db.delete_session(tok)
            exc = web.HTTPUnauthorized(
                text=json.dumps({"ok": False, "error": "登录会话已失效，请重新登录"}, ensure_ascii=False),
                content_type="application/json",
            )
            exc.del_cookie(SESSION_COOKIE_NAME, path="/")
            raise exc

        # 1. 明确的设备身份冲突（不同设备 Cookie 或不同设备指纹盗用会话，即便同 Wi-Fi/同 IP 也拦截）
        if cid_conflict or ua_conflict:
            _reject_or_kick("不同设备复用会话令牌")

        # 2. 已确认是同一设备（mt_client_id + 设备特征均匹配）：允许双栈切换、5G CGNAT 漂移与 Wi-Fi/5G 切网并自动续绑最新 IP
        if cid_exact and not ua_conflict:
            if cur_fam in ("ipv4", "ipv6") and cur_key:
                if same_fam_key and same_fam_key != cur_key:
                    new_v4 = cur_disp if cur_fam == "ipv4" else ""
                    new_v6 = cur_disp if cur_fam == "ipv6" else ""
                    self.db.bind_session_ip(
                        tok,
                        ipv4=new_v4,
                        ipv6=new_v6,
                        client_id=sess_cid,
                        ua_sig=cur_ua,
                        device_label=cur_dev,
                        replace_ip=True,
                    )
                    if cur_fam == "ipv4":
                        user["login_ipv4"] = cur_disp
                    else:
                        user["login_ipv6"] = cur_disp
                    user["login_ip"] = cur_disp
                    self._sync_ws_dual_stack_ip(
                        user["username"],
                        token=str(tok or ""),
                        client_id=sess_cid,
                        ipv4=new_v4,
                        ipv6=new_v6,
                        ua_sig=cur_ua,
                        device_label=cur_dev,
                        replace_ip=True,
                    )
                    self.db.append_log(
                        "INFO",
                        user["username"],
                        f"同设备网络续绑：设备 [{cur_dev}] 的 {cur_fam.upper()} 由 [{same_fam_disp}] 变更为 [{cur_disp}]，设备校验通过免误踢",
                    )
                    return user
                if (not same_fam_key) and other_fam_key:
                    new_v4 = cur_disp if cur_fam == "ipv4" else v4_disp
                    new_v6 = cur_disp if cur_fam == "ipv6" else v6_disp
                    self.db.bind_session_ip(
                        tok,
                        ipv4=new_v4,
                        ipv6=new_v6,
                        client_id=sess_cid,
                        ua_sig=cur_ua,
                        device_label=cur_dev,
                        replace_ip=False,
                    )
                    user["login_ipv4"] = new_v4
                    user["login_ipv6"] = new_v6
                    self._sync_ws_dual_stack_ip(
                        user["username"],
                        token=str(tok or ""),
                        client_id=sess_cid,
                        ipv4=new_v4,
                        ipv6=new_v6,
                        ua_sig=cur_ua,
                        device_label=cur_dev,
                    )
                    self.db.append_log(
                        "INFO",
                        user["username"],
                        f"双栈伴生绑定：同设备 [{cur_dev}] 自动关联 {cur_fam.upper()} [{cur_disp}] 与原 [{other_fam_disp}]，免跨栈误踢",
                    )
                    return user

        # 3. 无 mt_client_id Cookie（如外部脚本盗用 Bearer 令牌）或升级前无 client_id 老会话：结合 IP 严格校验防跨端盗用
        elif cur_fam in ("ipv4", "ipv6") and cur_key:
            if same_fam_key and same_fam_key != cur_key:
                _reject_or_kick("无设备凭证跨 IP 复用令牌")
            if (not same_fam_key) and other_fam_key:
                if not sess_cid:
                    # 升级前老会话首次双栈请求：平滑回填伴生 IP 与设备凭证
                    new_v4 = cur_disp if cur_fam == "ipv4" else v4_disp
                    new_v6 = cur_disp if cur_fam == "ipv6" else v6_disp
                    self.db.bind_session_ip(
                        tok,
                        ipv4=new_v4,
                        ipv6=new_v6,
                        client_id=cookie_cid,
                        ua_sig=cur_ua,
                        device_label=cur_dev,
                    )
                    user["login_ipv4"] = new_v4
                    user["login_ipv6"] = new_v6
                    if cookie_cid:
                        user["client_id"] = cookie_cid
                    user["ua_sig"] = cur_ua
                    user["device_label"] = cur_dev
                    return user
                _reject_or_kick("无设备凭证跨协议族复用令牌")

        backfill_v4 = cur_disp if (cur_fam == "ipv4" and not user.get("login_ipv4")) else ""
        backfill_v6 = cur_disp if (cur_fam == "ipv6" and not user.get("login_ipv6")) else ""
        backfill_cid = cookie_cid if (not sess_cid and cookie_cid) else ""
        backfill_ua = cur_ua if (not sess_ua and cur_ua) else ""
        backfill_dev = cur_dev if (not user.get("device_label") and cur_dev) else ""
        self.db.touch_session(
            tok,
            login_ip=(cur_disp if (not user.get("login_ip") and cur_fam in ("ipv4", "ipv6")) else ""),
            login_ipv4=backfill_v4,
            login_ipv6=backfill_v6,
            client_id=backfill_cid,
            ua_sig=backfill_ua,
            device_label=backfill_dev,
        )
        if backfill_v4:
            user["login_ipv4"] = backfill_v4
        if backfill_v6:
            user["login_ipv6"] = backfill_v6
        if backfill_cid:
            user["client_id"] = backfill_cid
        if backfill_ua:
            user["ua_sig"] = backfill_ua
        if backfill_dev:
            user["device_label"] = backfill_dev
        return user

    def _require_admin(self, request: web.Request) -> dict[str, Any]:
        user = self._require_user(request)
        if user["role"] != "admin":
            ip = self._client_ip(request)
            self.db.append_log("WARN", user["username"], f"越权拦截：{request.method} {request.path}（来自 {ip}）")
            self.security_defense.record_event(
                category="rbac_403",
                http_status=403,
                source_ip=ip,
                actor=user["username"],
                method=request.method,
                path=request.path,
                attack_label="内网普通账号垂直越权调用管理/控机接口",
                defense_action="RBAC 权限守卫强制拦截返回 HTTP 403 并写入审计日志",
            )
            raise web.HTTPForbidden(
                text=json.dumps({"ok": False, "error": "权限不足：普通用户无权执行设备控制或审核操作"}, ensure_ascii=False),
                content_type="application/json",
            )
        return user

    def _sanitize_status_for_user(self, st: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
        out = json.loads(json.dumps(st))
        up = self._get_upstream_cfg()
        st_did = str(out.get("device_id") or "").strip()
        if out.get("source") == "rdk_offline":
            bridge_on = False
        elif out.get("source") == "demo_fleet":
            bridge_on = False
        else:
            bridge_on = self._bridge_is_online(st_did or None)
        out["pending_orders"] = self.db.count_pending_orders() if user["role"] == "admin" else 0
        out["unacked_events"] = self.db.count_unacked_events()
        out["role"] = user["role"]
        out["bridge_online"] = bridge_on
        out["camera_configured"] = bridge_on or bool(up["camera_url"] or up["base_url"])
        return out

    # ==================== 告警事件入库、自动现场抓拍与 Webhook 通知 (M2) ====================

    def _spawn_bg(self, coro) -> asyncio.Task | None:
        try:
            task = asyncio.create_task(coro)
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            return task
        except RuntimeError:
            return None

    def _on_mqtt_event_threadsafe(self, device_id: str, pkt: dict[str, Any]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(lambda: self._spawn_bg(self._ingest_device_event(device_id, pkt)))
        except RuntimeError:
            pass

    @staticmethod
    def _parse_opt_float(val: Any) -> float | None:
        if val is None:
            return None
        s = str(val).strip().upper()
        if not s or s in ("NA", "NAN", "NONE", "--"):
            return None
        try:
            v = float(s)
            return None if v != v else v
        except (TypeError, ValueError):
            return None

    def record_telemetry_sample(
        self,
        device_id: str,
        status_data: dict[str, Any],
        *,
        now_mono: float | None = None,
        now_wall: float | None = None,
        force: bool = False,
    ) -> bool:
        """按 5 秒节流将设备遥测属性写入时序库，并按小时滚动清理 7 天前历史。"""
        did = str(device_id or "").strip()
        if not did or not isinstance(status_data, dict):
            return False
        m_now = float(time.monotonic() if now_mono is None else now_mono)
        is_replayed = bool(status_data.get("_replayed", False))
        prev = self._series_last_write_mono.get(did)
        if (not force) and (prev is not None) and ((m_now - prev) < self.series_sample_interval_s):
            return False
        if not is_replayed:
            self._series_last_write_mono[did] = m_now

        if not is_replayed:
            drill = self._get_active_fault_drill(did)
            if drill is not None:
                if drill["fault_type"] == "edge_link_drop":
                    return False
                status_data = self._apply_fault_drill_to_status(did, status_data)

        dev = status_data.get("device") if isinstance(status_data.get("device"), dict) else {}
        tel = dev.get("telemetry") if isinstance(dev.get("telemetry"), dict) else {}
        rstate = status_data.get("rules_state") if isinstance(status_data.get("rules_state"), dict) else {}

        temp_c = self._parse_opt_float(tel.get("TEMP"))
        rh_pct = self._parse_opt_float(tel.get("RH"))
        if rh_pct is None and rstate.get("rh_pct") is not None:
            rh_pct = self._parse_opt_float(rstate.get("rh_pct"))
        m1_ma = self._parse_opt_float(tel.get("M1C"))
        m2_ma = self._parse_opt_float(tel.get("M2C"))
        z_ma = self._parse_opt_float(tel.get("ZC"))
        laser_raw = self._parse_opt_float(tel.get("LASER")) or 0.0
        # STM32 遥测 LASER 始终为千分比 0..1000，统一除以 10 换算为 0.0..100.0%，避免 <=100‰ 误放大 10 倍
        laser_pct = round(max(0.0, min(100.0, laser_raw / 10.0)), 1)
        fan_on = str(tel.get("FAN") or "0") == "1"
        state = str(tel.get("STATE") or tel.get("ST") or "IDLE").upper()

        self.db.insert_telemetry_point(
            device_id=did,
            temp_c=temp_c,
            rh_pct=rh_pct,
            m1_ma=m1_ma,
            m2_ma=m2_ma,
            z_ma=z_ma,
            laser_pct=laser_pct,
            fan_on=fan_on,
            state=state,
            ts=now_wall,
        )
        eng = rstate.get("energy") if isinstance(rstate.get("energy"), dict) else {}
        if eng.get("total_laser_sec") is not None:
            try:
                self.db.update_device_energy(did, float(eng["total_laser_sec"]))
            except (TypeError, ValueError):
                pass
        if (m_now - self._series_last_prune_mono) >= 3600.0:
            self._series_last_prune_mono = m_now
            self.db.prune_telemetry_series(retention_days=7.0, now_ts=now_wall)
        if is_replayed:
            return True
        # 同步实机活动与已完成作业到关联用户订单，确保顺延启动进入 printing、完成进入 completed
        q_obj = status_data.get("queue") if isinstance(status_data.get("queue"), dict) else {}
        act_obj = q_obj.get("active") if isinstance(q_obj.get("active"), dict) else None
        if act_obj and act_obj.get("status") == "running":
            try:
                self.db.sync_running_job_order(str(act_obj.get("job_id") or ""), str(act_obj.get("order_id") or ""))
            except Exception:
                pass
        hist = q_obj.get("history") if isinstance(q_obj.get("history"), list) else []
        done_ids = [str(j.get("job_id") or "") for j in hist[:12] if isinstance(j, dict) and j.get("status") == "completed" and j.get("job_id")]
        if done_ids:
            try:
                self.db.sync_completed_job_orders(done_ids)
            except Exception:
                pass
        return True

    def _on_mqtt_property_threadsafe(self, device_id: str, data: dict[str, Any]) -> None:
        try:
            if isinstance(data, dict) and data.get("_replayed"):
                self.record_telemetry_sample(
                    device_id,
                    data,
                    now_wall=data.get("_ts"),
                    force=True,
                )
            else:
                self.record_telemetry_sample(device_id, data)
        except Exception:
            pass

    def _on_mqtt_offline_threadsafe(self, _device_id: str, _reason: str) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(lambda: self._spawn_bg(self._broadcast_status_once()))
            except RuntimeError:
                pass

    async def _capture_snapshot_bytes(self, device_id: str | None) -> bytes | None:
        did = self._resolve_device_id(explicit=device_id)
        sess = self._get_wss_session(did or None)
        if sess is not None:
            now = time.monotonic()
            for key in ("hd", "live"):
                fi = sess["camera_frames"].get(key)
                if fi is not None and (now - fi[2]) < 5.0 and fi[0]:
                    return bytes(fi[0])
        if self._bridge_is_online(did or None):
            res = await self._bridge_rpc("camera_snapshot", {}, timeout_s=4.0, device_id=did or None)
            payload = (res.get("data") if isinstance(res, dict) and isinstance(res.get("data"), dict) else res) or {}
            if isinstance(res, dict) and res.get("ok") and payload.get("jpeg_b64"):
                try:
                    return base64.b64decode(payload["jpeg_b64"])
                except Exception:
                    return None
        return None

    async def _record_and_notify_event(
        self,
        *,
        device_id: str,
        severity: str,
        event_type: str,
        title: str,
        detail: str = "",
        capture_snapshot: bool = False,
        snapshot_bytes: bytes | None = None,
        category: str = "alarm",
        cooldown_key: str | None = None,
        ts: float | None = None,
    ) -> dict[str, Any]:
        ev = self.db.create_device_event(
            device_id=device_id,
            severity=severity,
            event_type=event_type,
            title=title,
            detail=detail,
            ts=ts,
        )
        if (snapshot_bytes or capture_snapshot) and ev.get("id"):
            try:
                jpeg = snapshot_bytes if snapshot_bytes else await self._capture_snapshot_bytes(device_id)
                if jpeg:
                    fname = f"evt_{ev['id']}_{int(time.time())}.jpg"
                    (self.snapshots_dir / fname).write_bytes(jpeg)
                    self.db.update_device_event_snapshot(ev["id"], fname)
                    ev = self.db.get_device_event(ev["id"]) or ev
            except Exception:
                pass
        await self.notifier.notify(
            ev,
            category=category,
            cooldown_key=cooldown_key,
            http_client=self._http_client,
        )
        return ev

    async def _ingest_device_event(self, device_id: str, pkt: dict[str, Any]) -> dict[str, Any]:
        ev_type = str(pkt.get("event_type") or pkt.get("code") or "event").strip().lower()
        raw_sev = str(pkt.get("severity") or "info").strip().lower()
        sev = "critical" if raw_sev in ("critical", "error", "fatal") else ("warn" if raw_sev in ("warn", "warning") else "info")
        title = str(pkt.get("title") or f"设备事件：{ev_type}").strip()
        detail = str(pkt.get("detail") or pkt.get("message") or "").strip()
        fields = pkt.get("fields") if isinstance(pkt.get("fields"), dict) else {}

        # 处理远程 FOTA 进度与完成/失败事件（M4）：高频进度仅更新任务表，终态记录事件并刷新固件版本
        if ev_type in ("ota_progress", "ota_complete", "ota_failed"):
            task_id = str(fields.get("task_id") or pkt.get("task_id") or "").strip()
            ota_status = str(fields.get("status") or ("success" if ev_type == "ota_complete" else ("failed" if ev_type == "ota_failed" else "flashing"))).strip().lower()
            raw_prog = fields.get("progress") if "progress" in fields else pkt.get("progress")
            prog_val: int | None = None
            if raw_prog is not None:
                try:
                    prog_val = max(0, min(100, int(round(float(raw_prog)))))
                except (TypeError, ValueError):
                    prog_val = None
            new_fw = str(fields.get("fw_version") or fields.get("version") or "").strip()
            msg_txt = detail or str(fields.get("message") or "")
            is_done = ota_status in ("success", "failed", "rejected") or ev_type in ("ota_complete", "ota_failed")
            if ev_type == "ota_complete":
                ota_status = "success"
                prog_val = 100
            elif ev_type == "ota_failed":
                ota_status = "failed"
            if task_id:
                self.db.update_ota_task(
                    task_id,
                    status=ota_status,
                    progress=prog_val,
                    message=msg_txt or None,
                    new_fw_version=new_fw or None,
                    finished=is_done,
                )
            if ota_status == "success" and new_fw:
                self.db.update_device_fw_version(device_id, new_fw)
                if self.mqtt_hub is not None and device_id in self.mqtt_hub.devices:
                    self.mqtt_hub.devices[device_id].setdefault("meta", {})["fw_version"] = new_fw
            if not is_done:
                return {"ok": True, "task_id": task_id, "status": ota_status, "progress": prog_val}
            # 终态记录一条里程碑事件
            final_sev = "info" if ota_status == "success" else "warn"
            final_title = title if title and title != f"设备事件：{ev_type}" else (
                f"远程 FOTA 升级成功：{new_fw or task_id}" if ota_status == "success" else f"远程 FOTA 升级失败：{task_id}"
            )
            return await self._record_and_notify_event(
                device_id=device_id,
                severity=final_sev,
                event_type="ota_complete" if ota_status == "success" else "ota_failed",
                title=final_title,
                detail=msg_txt or f"任务 {task_id} 状态：{ota_status}",
                capture_snapshot=False,
                category="alarm" if ota_status != "success" else "order",
                cooldown_key=f"ota:{task_id}:{ota_status}",
            )

        inline_snap: bytes | None = None
        snap_b64 = fields.get("snapshot_b64")
        if isinstance(snap_b64, str) and snap_b64 and len(snap_b64) <= 700_000:
            try:
                decoded = base64.b64decode(snap_b64)
                if decoded[:2] == b"\xff\xd8" and len(decoded) <= 512_000:
                    inline_snap = decoded
            except Exception:
                inline_snap = None

        is_replayed = bool(pkt.get("replayed", False))
        orig_ts: float | None = None
        if is_replayed and pkt.get("ts") is not None:
            try:
                v = float(pkt["ts"])
                if v > 1_600_000_000.0:
                    orig_ts = v
            except (TypeError, ValueError):
                orig_ts = None
        if is_replayed and not title.startswith("[补传]"):
            title = f"[补传] {title}"
        need_snap = (not is_replayed) and (sev == "critical" or ev_type in ("estop", "over_temp", "fire_smoke", "smoke_warn", "motor_load_warn"))
        category = "order" if ev_type in ("job_done", "print_done", "edge_offline_replayed") else "alarm"
        return await self._record_and_notify_event(
            device_id=device_id,
            severity=sev,
            event_type=ev_type,
            title=title,
            detail=detail,
            capture_snapshot=need_snap,
            snapshot_bytes=inline_snap,
            category=category,
            ts=orig_ts,
        )

    # ==================== 页面路由（带服务端角色门禁） ====================

    async def handle_root(self, request: web.Request) -> web.StreamResponse:
        user = self._current_user(request)
        if user:
            raise web.HTTPFound("/admin.html" if user["role"] == "admin" else "/user.html")
        return web.FileResponse(self.web_root / "index.html")

    async def handle_admin_page(self, request: web.Request) -> web.StreamResponse:
        user = self._current_user(request)
        if not user:
            raise web.HTTPFound("/")
        if user["role"] != "admin":
            raise web.HTTPFound("/user.html")
        return web.FileResponse(self.web_root / "admin.html")

    async def handle_user_page(self, request: web.Request) -> web.StreamResponse:
        user = self._current_user(request)
        if not user:
            qs = request.query_string
            if qs:
                nxt = quote(f"/user.html?{qs}", safe="")
                raise web.HTTPFound(f"/?next={nxt}")
            raise web.HTTPFound("/")
        return web.FileResponse(self.web_root / "user.html")

    async def handle_dashboard_page(self, request: web.Request) -> web.StreamResponse:
        user = self._current_user(request)
        if not user:
            raise web.HTTPFound("/")
        if user["role"] != "admin":
            raise web.HTTPFound("/user.html")
        return web.FileResponse(self.web_root / "dashboard.html")

    async def handle_passport_page(self, _request: web.Request) -> web.StreamResponse:
        """免登录公开的工业互联网产品数字质量护照页（严格脱敏只读）。"""
        return web.FileResponse(self.web_root / "passport.html")

    async def handle_scan_page(self, _request: web.Request) -> web.StreamResponse:
        """免登录公开的工业条形码 / 二维码扫码溯源页（零外部依赖，兼容极速条码与高清二维码）。"""
        return web.FileResponse(self.web_root / "scan.html")

    async def handle_outage_page(self, _request: web.Request) -> web.StreamResponse:
        """云服务器 503 宕机诊断页。"""
        return web.FileResponse(self.web_root / "outage.html", headers={"Cache-Control": "no-store"})

    async def handle_ops_outage_page(self, _request: web.Request) -> web.StreamResponse:
        """管理员专用云端容灾故障注入与恢复控制台（永不被宕机态拦截，内置登录防锁死）。"""
        return web.FileResponse(self.web_root / "ops_outage.html", headers={"Cache-Control": "no-store"})

    async def handle_ops_monitor_page(self, _request: web.Request) -> web.StreamResponse:
        """管理员专用云端服务器实时监控与运维台（支持表演空窗期巡检维护，永不被宕机态拦截）。"""
        return web.FileResponse(self.web_root / "ops_monitor.html", headers={"Cache-Control": "no-store"})

    def _collect_server_runtime_stats(self) -> dict[str, Any]:
        """汇总工业平台运行时关键连接与中间件状态（供服务器运维监控台实时消费）。"""
        admin_ws = 0
        user_ws = 0
        for ws, (usr, _did) in list(self._ws_clients.items()):
            if ws.closed:
                continue
            if str((usr or {}).get("role") or "") == "admin":
                admin_ws += 1
            else:
                user_ws += 1
        online_bridge_ids = [k for k in list(self._bridge_sessions.keys()) if self._wss_is_online(k)]
        cam_viewers = sum(len(s.get("camera_viewers") or {}) + len(s.get("h264_viewers") or {}) for s in self._bridge_sessions.values())
        mqtt_sum = self.mqtt_hub.summary() if self.mqtt_hub is not None else {"enabled": False, "connected": False, "online_count": 0}
        mb_snap = self.modbus_adapter.last_snapshot() if hasattr(self, "modbus_adapter") else {}
        sec_snap = self.security_defense.snapshot(limit=1)
        outage = self._get_active_cloud_outage()
        return {
            "ws_admin": admin_ws,
            "ws_user": user_ws,
            "ws_total": admin_ws + user_ws,
            "bridge_online_count": len(online_bridge_ids),
            "bridge_device_ids": online_bridge_ids,
            "camera_viewers": cam_viewers,
            "mqtt_enabled": bool(mqtt_sum.get("enabled")),
            "mqtt_connected": bool(mqtt_sum.get("connected")),
            "mqtt_online_count": int(mqtt_sum.get("online_count") or 0),
            "modbus_online": bool(mb_snap.get("online")),
            "modbus_rtt_ms": float(mb_snap.get("rtt_ms") or 0.0),
            "modbus_poll_count": int(mb_snap.get("poll_count") or 0),
            "fault_drills_active": len(self._fault_drills),
            "demo_fleet_enabled": bool(self.demo_fleet.is_enabled()),
            "outage_active": outage is not None,
            "security_total_blocked": int(sec_snap.get("total_blocked") or 0),
            "security_active_blocks": len(sec_snap.get("active_blocks") or []),
            "security_counters": dict(sec_snap.get("counters") or {}),
        }

    def _reap_stale_ws_count(self) -> int:
        before = len(self._ws_clients) + len(self._bridge_sessions)
        self._reap_stale_connections()
        for ws in list(self._ws_clients.keys()):
            if ws.closed:
                self._ws_clients.pop(ws, None)
        after = len(self._ws_clients) + len(self._bridge_sessions)
        return max(0, before - after)

    async def handle_ops_server_metrics_get(self, request: web.Request) -> web.Response:
        """管理员专用：获取云端服务器真实硬件资源、进程状态、中间件指标与审计日志流。"""
        self._require_admin(request)
        try:
            log_limit = max(10, min(120, int(request.query.get("logs", "50"))))
        except (TypeError, ValueError):
            log_limit = 50
        snap = self.server_monitor.snapshot(include_logs=log_limit)
        return web.json_response({"ok": True, "monitor": snap}, headers={"Cache-Control": "no-store"})

    async def handle_ops_maintenance_post(self, request: web.Request) -> web.Response:
        """管理员专用：执行零停机、零硬件风险的安全服务器运维动作（全面体检 / WAL整理 / 清缓存 / GC / 清僵尸连接）。"""
        admin = self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = str((body or {}).get("action") or "").strip()
        try:
            result = self.server_monitor.run_maintenance(
                action,
                actor=admin["username"],
                reap_ws_fn=self._reap_stale_ws_count,
            )
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        snap = self.server_monitor.snapshot(include_logs=50)
        return web.json_response({"ok": True, "result": result, "monitor": snap}, headers={"Cache-Control": "no-store"})

    # ==================== 云服务器宕机一键演练与恢复（仅管理员 RBAC） ====================

    _CLOUD_OUTAGE_PRESETS: dict[str, dict[str, Any]] = {
        "cloud_node_down": {
            "preset_id": "cloud_node_down",
            "http_code": 503,
            "http_phrase": "Service Unavailable",
            "title": "工业云核心节点连接超时 · 服务暂不可用",
            "reason": "上游工业云计算节点心跳丢失，API 网关与时序数据库无响应。产线边缘节点（RDK X5）已自动转入本地离线自治模式并暂存加工遥测数据，请排查公网链路或切换至本地局域网应急服务器继续生产。",
            "node": "cloud-iiot-node-01 (Edge Gateway)",
        },
        "wan_fiber_cut": {
            "preset_id": "wan_fiber_cut",
            "http_code": 504,
            "http_phrase": "Gateway Timeout",
            "title": "工厂公网骨干链路中断 · 上游云网关响应超时",
            "reason": "工业云广域网出口链路握手超时（ERR_TIMED_OUT），云端集中调度暂不可用。现场边缘计算节点已启动断网续传缓存，请立即切换至本地局域网应急服务器接管生产。",
            "node": "wan-edge-proxy-02 (TLS :443/:8443)",
        },
        "db_circuit_open": {
            "preset_id": "db_circuit_open",
            "http_code": 503,
            "http_phrase": "Service Unavailable",
            "title": "云端时序数据库集群过载熔断 · 服务保护降级",
            "reason": "云端主存储集群触发高可用熔断保护（Circuit Breaker Open），暂拒外部读写请求。请等待云端故障切换完成，或启用本地离线应急服务器继续加工。",
            "node": "iiot-tsdb-primary-01 (Cluster)",
        },
    }

    def _get_active_cloud_outage(self) -> dict[str, Any] | None:
        rec = self._cloud_outage
        if rec is None:
            return None
        rem = float(rec.get("expires_mono", 0.0)) - time.monotonic()
        if rem <= 0.0:
            self._cloud_outage = None
            return None
        out = {k: v for k, v in rec.items() if k != "expires_mono"}
        out["remaining_s"] = max(0, int(round(rem)))
        return out

    def _public_cloud_outage_payload(self) -> dict[str, Any]:
        rec = self._get_active_cloud_outage()
        if rec is None:
            return {"active": False}
        return {
            "active": True,
            "preset_id": rec.get("preset_id", "cloud_node_down"),
            "http_code": int(rec.get("http_code") or 503),
            "http_phrase": str(rec.get("http_phrase") or "Service Unavailable"),
            "incident_id": str(rec.get("incident_id") or ""),
            "title": str(rec.get("title") or ""),
            "reason": str(rec.get("reason") or ""),
            "node": str(rec.get("node") or ""),
            "local_fallback_url": str(rec.get("local_fallback_url") or ""),
            "started_at": float(rec.get("started_at") or time.time()),
        }

    def _is_outage_exempt_path(self, path: str) -> bool:
        p = str(path or "/")
        if p in (
            "/ops/outage",
            "/ops/outage.html",
            "/ops/monitor",
            "/ops/monitor.html",
            "/outage.html",
            "/api/v1/ops/outage",
            "/api/v1/ops/server_metrics",
            "/api/v1/ops/maintenance",
            "/api/v1/public/outage_status",
            "/api/v1/health",
            "/api/v1/auth/login",
            "/api/v1/auth/me",
            "/api/v1/auth/logout",
            "/api/v1/bridge/ws",
        ):
            return True
        if p.startswith(("/css/", "/js/", "/favicon")):
            return True
        return False

    async def _broadcast_cloud_outage(self, active: bool, info: dict[str, Any]) -> None:
        if not self._ws_clients:
            return
        pkt = {"type": "cloud_outage", "active": bool(active), "outage": info}
        for ws in list(self._ws_clients.keys()):
            if ws.closed:
                self._ws_clients.pop(ws, None)
                continue
            try:
                await ws.send_json(pkt)
            except Exception:
                self._ws_clients.pop(ws, None)

    def _on_security_defense_update(self, payload: dict[str, Any]) -> None:
        """收到攻击探测、滑动窗口爬升或成功拦截时，实时异步推送给所有已登录管理员 WebSocket。"""
        if not self._ws_clients:
            return
        pkt = {
            "type": "security_alert",
            **payload,
            "security": self.security_defense.snapshot(limit=30),
        }
        self._spawn_bg(self._broadcast_admin_security(pkt))

    async def _broadcast_admin_security(self, pkt: dict[str, Any]) -> None:
        if not self._ws_clients:
            return
        for ws, (user, _req_did) in list(self._ws_clients.items()):
            if ws.closed:
                self._ws_clients.pop(ws, None)
                continue
            if str((user or {}).get("role") or "") != "admin":
                continue
            try:
                await ws.send_json(pkt)
            except Exception:
                self._ws_clients.pop(ws, None)

    async def handle_public_outage_status(self, _request: web.Request) -> web.Response:
        """供 503 宕机页轮询探活的免登录公开状态接口（严格脱敏）。"""
        return web.json_response(
            {"ok": True, "outage": self._public_cloud_outage_payload()},
            headers={"Cache-Control": "no-store"},
        )

    async def handle_ops_outage_get(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        active = self._get_active_cloud_outage()
        return web.json_response(
            {
                "ok": True,
                "admin": admin["username"],
                "outage": active if active is not None else {"active": False},
                "presets": list(self._CLOUD_OUTAGE_PRESETS.values()),
            },
            headers={"Cache-Control": "no-store"},
        )

    async def handle_ops_outage_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是合法 JSON 对象"}, status=400)

        action = str(body.get("action") or "").strip().lower()
        want_active = bool(body.get("active", action in ("start", "activate", "on", "down")))
        if action in ("stop", "recover", "clear", "off", "up"):
            want_active = False

        if not want_active:
            self._cloud_outage = None
            recovered_rdk = 0
            rdk_targets = list(self._cloud_outage_rdk_devices)
            self._cloud_outage_rdk_devices = []
            for did in rdk_targets:
                res = await self._push_fault_drill_to_device(did, {"fault_type": "clear"})
                if res.get("synced"):
                    recovered_rdk += 1
            self.db.append_log("INFO", admin["username"], f"一键恢复云服务器正常服务（同步复原 RDK={recovered_rdk} 台）")
            await self._broadcast_cloud_outage(False, {"active": False})
            return web.json_response(
                {
                    "ok": True,
                    "action": "recovered",
                    "admin": admin["username"],
                    "outage": {"active": False},
                    "rdk_recovered_count": recovered_rdk,
                }
            )

        preset_key = str(body.get("preset") or "cloud_node_down").strip()
        preset = self._CLOUD_OUTAGE_PRESETS.get(preset_key) or self._CLOUD_OUTAGE_PRESETS["cloud_node_down"]
        raw_fb = str(body.get("local_fallback_url") or "").strip()
        if raw_fb and not (raw_fb.startswith("http://") or raw_fb.startswith("https://")):
            raw_fb = f"http://{raw_fb}"
        try:
            ttl_s = max(60.0, min(7200.0, float(body.get("ttl_s", 1800.0))))
        except (TypeError, ValueError):
            ttl_s = 1800.0
        disconnect_rdk = bool(body.get("disconnect_rdk", True))

        inc_id = f"INC-{time.strftime('%Y%m%d')}-{secrets.token_hex(2).upper()}"
        rec = {
            "active": True,
            "preset_id": preset["preset_id"],
            "http_code": int(preset["http_code"]),
            "http_phrase": preset["http_phrase"],
            "incident_id": inc_id,
            "title": str(body.get("title") or preset["title"]).strip()[:120],
            "reason": str(body.get("reason") or preset["reason"]).strip()[:360],
            "node": str(body.get("node") or preset["node"]).strip()[:96],
            "local_fallback_url": raw_fb[:200],
            "disconnect_rdk": disconnect_rdk,
            "triggered_by": admin["username"],
            "started_at": time.time(),
            "ttl_s": int(ttl_s),
            "expires_mono": time.monotonic() + ttl_s,
        }
        self._cloud_outage = rec
        pub_info = self._public_cloud_outage_payload()
        await self._broadcast_cloud_outage(True, pub_info)

        synced_rdk: list[str] = []
        if disconnect_rdk:
            for did in list(self._bridge_sessions.keys()):
                if self._bridge_is_online(did):
                    r = await self._push_fault_drill_to_device(
                        did,
                        {
                            "fault_type": "edge_link_drop",
                            "ttl_s": min(ttl_s, 1800.0),
                            "pdm_code": "WO-CLOUD-503",
                            "fault_summary": f"工业云服务器宕机（{inc_id}）· 本地边缘自治运行中",
                        },
                    )
                    if r.get("synced"):
                        synced_rdk.append(did)
        self._cloud_outage_rdk_devices = synced_rdk
        self.db.append_log(
            "WARN",
            admin["username"],
            f"一键启动云服务器宕机演练（{inc_id} · HTTP {rec['http_code']} · 联动 RDK={len(synced_rdk)} 台）",
        )
        return web.json_response(
            {
                "ok": True,
                "action": "activated",
                "admin": admin["username"],
                "outage": self._get_active_cloud_outage(),
                "rdk_synced_count": len(synced_rdk),
                "rdk_synced_devices": synced_rdk,
            }
        )

    # ==================== 认证接口 ====================

    async def handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "service": "mt-laser-web",
                "outage_active": self._get_active_cloud_outage() is not None,
                "ts": int(time.time()),
            }
        )

    async def handle_login(self, request: web.Request) -> web.Response:
        ip = self._client_ip(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求格式错误"}, status=400)

        username = str(data.get("username") or "").strip()
        password = str(data.get("password") or "")

        allowed, rem_s, lock_msg = self.security_defense.check_login_allowed(ip, username)
        if not allowed:
            self.db.append_log("WARN", username or "anonymous", f"防爆破拦截 429：{lock_msg}（来自 {ip}）")
            self.security_defense.record_event(
                category="bruteforce_429",
                http_status=429,
                source_ip=ip,
                actor=username or "anonymous",
                method="POST",
                path=request.path,
                attack_label=f"弱口令字典连续暴力破解（目标账号 {username or 'anonymous'}）",
                defense_action=f"滑动窗口命中防爆破封禁，返回 HTTP 429（剩余 {rem_s}s）",
            )
            return web.json_response(
                {"ok": False, "code": "LOGIN_RATE_LIMITED", "error": lock_msg, "retry_after_s": rem_s},
                status=429,
                headers={"Retry-After": str(rem_s)},
            )

        user = self.db.authenticate(username, password)
        if not user:
            triggered, fail_cnt, lock_s = self.security_defense.record_login_failure(ip, username)
            if triggered:
                msg = f"账号 {username or 'anonymous'} 连续输错口令 {fail_cnt} 次，已自动临时封禁 {lock_s} 秒"
                self.db.append_log("WARN", username or "anonymous", f"触发防爆破封禁：{msg}（来自 {ip}）")
                self.security_defense.record_event(
                    category="bruteforce_429",
                    http_status=429,
                    source_ip=ip,
                    actor=username or "anonymous",
                    method="POST",
                    path=request.path,
                    attack_label=f"弱口令连续撞库达阈值（{fail_cnt} 次失败）",
                    defense_action=f"自动拉黑 ({ip}, {username or 'anonymous'}) {lock_s}s 并返回 HTTP 429",
                )
                return web.json_response(
                    {"ok": False, "code": "LOGIN_RATE_LIMITED", "error": msg, "retry_after_s": lock_s},
                    status=429,
                    headers={"Retry-After": str(lock_s)},
                )
            self.db.append_log("WARN", username or "anonymous", f"登录失败（第 {fail_cnt} 次，来自 {ip}）")
            return web.json_response({"ok": False, "error": "账号或密码错误"}, status=401)

        self.security_defense.record_login_success(ip, username)
        cookie_cid = self._cookie_client_id(request)
        eff_cid = self._request_client_id(request)
        cur_ua, cur_dev = self._parse_device_signature(request)
        conflicts, inherited_ips, same_device_tokens = self._find_concurrent_device_ip_conflicts(
            user["username"], ip, cookie_client_id=cookie_cid, ua_sig=cur_ua
        )
        if conflicts:
            await self._kick_user_for_concurrent_ip(
                username=user["username"],
                existing_ips=conflicts,
                trigger_ip=ip,
                path=request.path,
                method="POST",
                http_status=403,
                trigger_device=cur_dev,
                reason_label="不同设备同时在线冲突",
            )
            resp = web.json_response(
                {
                    "ok": False,
                    "code": CONCURRENT_IP_KICK_CODE,
                    "kicked": True,
                    "error": CONCURRENT_IP_KICK_MSG,
                },
                status=403,
            )
            resp.del_cookie(SESSION_COOKIE_NAME, path="/")
            return resp

        self.db.prune_stale_user_sessions(user["username"], active_within_s=self.concurrent_online_window_s)
        cur_disp, cur_fam, _cur_key = self._parse_ip_info(ip)
        sess_v4 = cur_disp if cur_fam == "ipv4" else inherited_ips.get("ipv4", "")
        sess_v6 = cur_disp if cur_fam == "ipv6" else inherited_ips.get("ipv6", "")
        if same_device_tokens:
            for old_tok in same_device_tokens:
                self.db.bind_session_ip(
                    old_tok,
                    ipv4=(cur_disp if cur_fam == "ipv4" else ""),
                    ipv6=(cur_disp if cur_fam == "ipv6" else ""),
                    client_id=eff_cid,
                    ua_sig=cur_ua,
                    device_label=cur_dev,
                    replace_ip=True,
                )
            self._sync_ws_dual_stack_ip(
                user["username"],
                client_id=eff_cid,
                ipv4=(cur_disp if cur_fam == "ipv4" else ""),
                ipv6=(cur_disp if cur_fam == "ipv6" else ""),
                ua_sig=cur_ua,
                device_label=cur_dev,
                replace_ip=True,
            )
        token = self.db.create_session(
            user,
            login_ip=cur_disp or ip,
            login_ipv4=sess_v4,
            login_ipv6=sess_v6,
            client_id=eff_cid,
            ua_sig=cur_ua,
            device_label=cur_dev,
        )
        self.db.append_log("INFO", user["username"], f"登录成功（角色：{user['role']}，设备：{cur_dev}，IP：{cur_disp or ip}）")
        resp = web.json_response(
            {
                "ok": True,
                "token": token,
                "user": user,
                "redirect": "/admin.html" if user["role"] == "admin" else "/user.html",
            }
        )
        is_https = (request.headers.get("X-Forwarded-Proto", "").lower() == "https") or request.secure
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=7 * 24 * 3600,
            httponly=True,
            samesite="Lax",
            secure=is_https,
            path="/",
        )
        if not cookie_cid:
            resp.set_cookie(
                CLIENT_ID_COOKIE_NAME,
                eff_cid,
                max_age=365 * 24 * 3600,
                httponly=True,
                samesite="Lax",
                secure=is_https,
                path="/",
            )
        return resp

    # ==================== 工业网络安全主动防御与红蓝攻防演练 API ====================

    async def handle_security_status_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        try:
            limit = int(request.query.get("limit", "25"))
        except ValueError:
            limit = 25
        return web.json_response({"ok": True, "security": self.security_defense.snapshot(limit=limit)})

    async def handle_security_unblock_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            data = {}
        key = str(data.get("key") or "").strip() or None
        reset_stats = bool(data.get("reset_stats", False))
        if reset_stats:
            self.security_defense.reset_drill_stats()
            self.db.append_log("INFO", admin["username"], "安全防线演练：一键解封并重置态势计数")
            return web.json_response(
                {"ok": True, "unblocked": -1, "reset_stats": True, "security": self.security_defense.snapshot()}
            )
        removed = self.security_defense.unblock(key)
        self.db.append_log(
            "INFO",
            admin["username"],
            f"安全防线应急解封：{key or '全部临时封禁'}（解除 {removed} 条）",
        )
        return web.json_response({"ok": True, "unblocked": removed, "security": self.security_defense.snapshot()})

    async def handle_security_probe(self, request: web.Request) -> web.Response:
        """无鉴权异常探测靶点（供红队脚本安全演示高频扫描触发 429 限流，不触碰真实生产接口）。"""
        ip = self._client_ip(request)
        allowed, hits, rem_s = self.security_defense.check_probe_rate(ip, request.path)
        if not allowed:
            self.db.append_log("WARN", "scanner", f"高频异常扫描限流 429：{request.path}（窗口 {hits} 次，来自 {ip}）")
            self.security_defense.record_event(
                category="rate_limit_429",
                http_status=429,
                source_ip=ip,
                actor="scanner",
                method=request.method,
                path=request.path,
                attack_label=f"异常高频路径探测 / CC 流量（{hits} 次/{int(self.security_defense.probe_window_s)}s）",
                defense_action=f"令牌滑动窗口触发高频限流，返回 HTTP 429 并临时封禁 {rem_s}s",
            )
            return web.json_response(
                {
                    "ok": False,
                    "code": "PROBE_RATE_LIMITED",
                    "error": f"检测到异常高频探测流量，已触发限流封禁（剩余 {rem_s} 秒）",
                    "retry_after_s": rem_s,
                },
                status=429,
                headers={"Retry-After": str(rem_s)},
            )
        return web.json_response(
            {
                "ok": False,
                "code": "UNAUTHORIZED_ENDPOINT",
                "error": "敏感边界接口拒绝匿名访问",
                "probe_hits": hits,
                "limit": self.security_defense.probe_max_requests,
            },
            status=401,
        )

    async def handle_security_drill_post(self, request: web.Request) -> web.Response:
        """管理员一键红蓝安全攻防自检（真实走鉴权/防爆破/高频限流引擎并写审计日志，零硬件风险）。"""
        admin = self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            data = {}
        scenario = str(data.get("scenario") or "all").strip().lower()
        sim_ip = "10.42.0.250"
        results: list[dict[str, Any]] = []

        def _run_rbac_403() -> dict[str, Any]:
            self.db.append_log("WARN", "operator_probe", "越权拦截：POST /api/v1/control/jog [安全验收·普通工艺员账号越权请求激光控制]")
            ev = self.security_defense.record_event(
                category="rbac_403",
                http_status=403,
                source_ip=sim_ip,
                actor="operator_probe(user)",
                method="POST",
                path="/api/v1/control/jog",
                attack_label="普通工艺员账号越权操控 40W 激光器与审批工单",
                defense_action="RBAC 守卫强制拒绝并返回 HTTP 403 + 写入审计日志",
                simulated_drill=True,
            )
            return {
                "scenario": "rbac_403",
                "title": "普通用户垂直越权控机拦截验证",
                "attack": "使用普通工艺员测试账号 operator_probe 发起 POST /api/v1/control/jog (action=laser)",
                "http_status": 403,
                "blocked": True,
                "defense": "服务端 _require_admin() 强制拦截返回 403 Forbidden，并写入 audit_logs",
                "event_id": ev["id"],
            }

        def _run_illegal_device_401() -> dict[str, Any]:
            self.db.append_log("WARN", "rogue-gateway", "非法接入拦截 401：GET /api/v1/bridge/ws 伪造设备桥接令牌")
            ev = self.security_defense.record_event(
                category="illegal_access_401",
                http_status=401,
                source_ip=sim_ip,
                actor="rogue-gateway",
                method="GET",
                path="/api/v1/bridge/ws?token=FAKE_***",
                attack_label="伪造边缘网关 Token 非法接入工控云通道",
                defense_action="secrets.compare_digest 恒定时间校验失败，返回 HTTP 401 并切断连接（OT :8443 非法路径 444 静默）",
                simulated_drill=True,
            )
            return {
                "scenario": "illegal_device_401",
                "title": "伪造工业网关非法接入攻击",
                "attack": "未知节点携伪造令牌 token=FAKE_*** 试图连接 /api/v1/bridge/ws 与 :8443 边界",
                "http_status": 401,
                "blocked": True,
                "defense": "桥接鉴权当场拒接返回 401，OT :8443 白名单外扫描直接 444 静默丢弃",
                "event_id": ev["id"],
            }

        def _run_bruteforce_429() -> dict[str, Any]:
            probe_acct = "attacker_probe"
            # 先清旧态，再真实执行 6 次连续口令失败直到第 5/6 次触发真实 429 封禁
            self.security_defense.unblock(f"login:{sim_ip}:{probe_acct}", emit=False)
            lock_s = int(self.security_defense.login_lock_s)
            attempts = self.security_defense.login_max_failures + 1
            hit_429 = False
            for idx in range(1, attempts + 1):
                ok_allow, rem, _ = self.security_defense.check_login_allowed(sim_ip, probe_acct)
                if not ok_allow:
                    hit_429 = True
                    lock_s = rem
                    break
                trig, _cnt, ls = self.security_defense.record_login_failure(
                    sim_ip, probe_acct, simulated_drill=True, emit_progress=False
                )
                if trig:
                    hit_429 = True
                    lock_s = ls
                    break
            self.db.append_log(
                "WARN",
                probe_acct,
                f"防爆破封禁 429：红蓝演练连续输错弱口令触发临时封禁 {lock_s}s（源 {sim_ip}）",
            )
            ev = self.security_defense.record_event(
                category="bruteforce_429",
                http_status=429,
                source_ip=sim_ip,
                actor=probe_acct,
                method="POST",
                path="/api/v1/auth/login",
                attack_label=f"弱口令字典连续撞库攻击（{self.security_defense.login_max_failures} 次失败触发封禁）",
                defense_action=f"滑动窗口防爆破引擎锁定 ({sim_ip}, {probe_acct}) {lock_s}s，返回 HTTP 429（不影响管理员主会话）",
                simulated_drill=True,
            )
            return {
                "scenario": "bruteforce_429",
                "title": "弱口令字典连续暴力破解攻击",
                "attack": f"对测试账号 {probe_acct} 连续发送常见弱口令 POST /api/v1/auth/login",
                "http_status": 429 if hit_429 else 401,
                "blocked": hit_429,
                "defense": f"第 {self.security_defense.login_max_failures} 次失败即自动封禁 {lock_s}s 并返回 429 Too Many Requests",
                "event_id": ev["id"],
            }

        def _run_flood_scan_429() -> dict[str, Any]:
            self.security_defense.unblock(f"probe:{sim_ip}", emit=False)
            hit_429 = False
            rem_s = int(self.security_defense.probe_lock_s)
            win_s = int(self.security_defense.probe_window_s)
            total_sent = self.security_defense.probe_max_requests + 2
            for _ in range(total_sent):
                ok_p, _hits, r_s = self.security_defense.check_probe_rate(
                    sim_ip, "/api/v1/security/probe", simulated_drill=True, emit_progress=False
                )
                if not ok_p:
                    hit_429 = True
                    rem_s = r_s
                    break
            self.db.append_log(
                "WARN",
                "scanner",
                f"高频扫描限流 429：红蓝演练 {win_s}s 内突发 {total_sent} 次扫描探测触发封禁 {rem_s}s（源 {sim_ip}）",
            )
            ev = self.security_defense.record_event(
                category="rate_limit_429",
                http_status=429,
                source_ip=sim_ip,
                actor="scanner",
                method="GET",
                path="/api/v1/security/probe",
                attack_label=f"异常高频路径扫描 / CC 突发流量（{total_sent} 次/{win_s}s）",
                defense_action=f"触发异常流量滑动窗口限流返回 HTTP 429，封禁异常源 {rem_s}s",
                simulated_drill=True,
            )
            return {
                "scenario": "flood_scan_429",
                "title": "异常高频扫描 / CC 流量攻击",
                "attack": f"模拟黑客 {win_s} 秒内连续发送 {total_sent} 次敏感路径扫描请求",
                "http_status": 429 if hit_429 else 401,
                "blocked": hit_429,
                "defense": f"超阈值 ({self.security_defense.probe_max_requests}次/{win_s}s) 立即返回 429 限流封禁 {rem_s}s 并留痕",
                "event_id": ev["id"],
            }

        runners = {
            "rbac_403": _run_rbac_403,
            "illegal_device_401": _run_illegal_device_401,
            "bruteforce_429": _run_bruteforce_429,
            "flood_scan_429": _run_flood_scan_429,
        }
        if scenario == "all":
            order = ["rbac_403", "illegal_device_401", "bruteforce_429", "flood_scan_429"]
        elif scenario in runners:
            order = [scenario]
        else:
            return web.json_response({"ok": False, "error": f"不支持的安全演练场景：{scenario}"}, status=400)

        for key in order:
            results.append(runners[key]())

        self.db.append_log(
            "INFO",
            admin["username"],
            f"管理员执行安全攻防自检（场景：{scenario}，拦截 {len(results)}/{len(results)} 项）",
        )
        return web.json_response(
            {
                "ok": True,
                "scenario": scenario,
                "results": results,
                "security": self.security_defense.snapshot(),
            }
        )

    async def handle_logout(self, request: web.Request) -> web.Response:
        tok = self._extract_token(request)
        user = self.db.get_session_user(tok, touch=False)
        if user:
            self.db.append_log("INFO", user["username"], "主动退出登录")
            await self._close_user_websockets(user["username"], token_only=tok)
        self.db.delete_session(tok)
        resp = web.json_response({"ok": True})
        resp.del_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    async def handle_me(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        return web.json_response(
            {
                "ok": True,
                "user": {
                    "username": user["username"],
                    "role": user["role"],
                    "display_name": user["display_name"],
                },
                "pending_orders": self.db.count_pending_orders() if user["role"] == "admin" else 0,
            }
        )

    def _modbus_telemetry_provider(self) -> dict[str, Any]:
        """为内置标准 Modbus TCP 工业能耗 PLC 提供当前实机功耗与联锁参考状态。"""
        did = self._pick_default_device_id() or ""
        snap = None
        if did and self.mqtt_hub is not None and self._mqtt_is_online(did):
            snap = self.mqtt_hub.get_device_status(did)
        if not isinstance(snap, dict) and did:
            sess = self._get_wss_session(did)
            if sess and isinstance(sess.get("status"), dict):
                snap = sess["status"]
        tel = ((snap or {}).get("device") or {}).get("telemetry") or {}
        laser_raw = self._parse_opt_float(tel.get("LASER")) or 0.0
        laser_pct = laser_raw / 10.0 if laser_raw > 100.0 else (laser_raw / 10.0 if laser_raw >= 1.0 else 0.0)
        m1 = self._parse_opt_float(tel.get("M1C")) or 65.0
        m2 = self._parse_opt_float(tel.get("M2C")) or 65.0
        zc = self._parse_opt_float(tel.get("ZC")) or 55.0
        st_code = str(tel.get("STATE") or tel.get("ST") or "IDLE").upper()
        fan_on = str(tel.get("FAN") or "0") in ("1", "ON", "TRUE", "True") or (st_code in ("PRINT", "RUN"))
        drill = self._get_active_fault_drill(did) if did else None
        estop = (st_code == "ESTOP") or (drill is not None and drill.get("fault_type") != "edge_link_drop")
        if drill is not None and drill.get("fault_type") == "cavity_overtemp":
            fan_on = True
        return {
            "laser_pct": max(0.0, min(100.0, laser_pct)),
            "motor_sum_ma": m1 + m2 + zc,
            "fan_on": fan_on,
            "estop": estop,
        }

    # ==================== 工业互联网物模型 TSL / Modbus TCP 异构接入 / 低代码规则编排 API ====================

    async def handle_iiot_thing_models_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        mb = self.modbus_adapter.last_snapshot()
        if not mb.get("online") or (time.time() - float(mb.get("ts") or 0.0) > 8.0):
            try:
                mb = await self.modbus_adapter.poll_once()
            except Exception as exc:
                mb["error"] = str(exc)
        return web.json_response(
            {
                "ok": True,
                "thing_models": iiot_platform_hub.THING_MODELS,
                "tenants": iiot_platform_hub.TENANT_CATALOG,
                "modbus_node": mb,
                "heterogeneous_sources": [
                    {
                        "source_type": "厂商私有硬实时协议",
                        "device": "STM32F407 + 国产 Emm42 伺服",
                        "protocol": "USB CDC 确定性帧 (CRC-16+防重放) → MQTT v3.1.1",
                        "model_id": "tm-laser-microfab-v1",
                    },
                    {
                        "source_type": "标准工业总线协议",
                        "device": "A厂工业能耗与辅助 PLC 适配节点 (modbus-plc-a01 · 支持外接真实 PLC)",
                        "protocol": f"Modbus TCP FC=0x03 ({mb.get('endpoint', '')})",
                        "model_id": "tm-modbus-meter-plc-v1",
                    },
                    {
                        "source_type": "边缘视觉与环境传感",
                        "device": "UVC 摄像头 + SHT4x I2C 0x44",
                        "protocol": "按需 H.264 fMP4 (0观众0%CPU) + 1Hz I2C",
                        "model_id": "tm-edge-vision-v1",
                    },
                ],
            }
        )

    async def handle_iiot_modbus_poll_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            data = {}
        host = str(data.get("host") or "").strip() or None
        port_raw = data.get("port")
        port = int(port_raw) if port_raw not in (None, "") else None
        uid_raw = data.get("unit_id")
        unit_id = int(uid_raw) if uid_raw not in (None, "") else None
        try:
            snap = await self.modbus_adapter.poll_once(host=host, port=port, unit_id=unit_id)
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"Modbus TCP 轮询失败：{exc}"}, status=502)
        self.db.append_log(
            "INFO",
            admin["username"],
            f"Modbus TCP FC=0x03 采集成功：{snap['endpoint']} · 功率 {snap['normalized_properties'].get('active_power_w')} W ({snap['rtt_ms']} ms)",
        )
        return web.json_response({"ok": True, "modbus_node": snap})

    async def handle_iiot_rules_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        return web.json_response(
            {
                "ok": True,
                "rules": self.rule_orchestrator.list_rules(),
                "metrics": iiot_platform_hub.ORCHESTRATOR_METRICS,
                "actions": iiot_platform_hub.ORCHESTRATOR_ACTIONS,
                "tenants": iiot_platform_hub.TENANT_CATALOG,
            }
        )

    async def handle_iiot_rules_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求格式错误"}, status=400)
        try:
            rule, shadow_patch = self.rule_orchestrator.create_or_update_rule(data, actor=admin["username"])
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

        # 若编排规则包含边缘可执行的阈值且范围涵盖 A 厂/全平台，自动同步编译下发至实机 Device Shadow
        synced_devices: list[str] = []
        if shadow_patch:
            scope = rule["scope_tenant"]
            did = self._pick_default_device_id() or ""
            if did and scope in ("all_tenants", iiot_platform_hub.resolve_device_tenant(did)["tenant_id"]):
                sh = self.db.update_device_shadow_desired(did, {"rules": shadow_patch})
                if self.mqtt_hub is not None and self._mqtt_is_online(did):
                    self.mqtt_hub.publish_shadow_desired(did, sh["desired"], int(sh["desired_version"]))
                synced_devices.append(did)
        self.db.append_log(
            "INFO",
            admin["username"],
            f"低代码编排发布规则 [{rule['name']}]（范围：{rule['scope_label']} · {rule['metric']} {rule['operator']} {rule['threshold']}）",
        )
        return web.json_response(
            {
                "ok": True,
                "rule": rule,
                "shadow_synced_devices": synced_devices,
                "rules": self.rule_orchestrator.list_rules(),
            }
        )

    async def handle_iiot_rule_toggle_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        rid = str(request.match_info.get("rule_id") or "").strip()
        try:
            data = await request.json()
        except Exception:
            data = {}
        updated = self.rule_orchestrator.toggle_rule(rid, bool(data.get("enabled", True)))
        if not updated:
            return web.json_response({"ok": False, "error": f"未找到编排规则：{rid}"}, status=404)
        self.db.append_log("INFO", admin["username"], f"低代码编排规则切换状态：{updated['name']} -> {'启用' if updated['enabled'] else '停用'}")
        return web.json_response({"ok": True, "rule": updated, "rules": self.rule_orchestrator.list_rules()})

    async def handle_iiot_rule_delete(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        rid = str(request.match_info.get("rule_id") or "").strip()
        if not self.rule_orchestrator.delete_rule(rid):
            return web.json_response({"ok": False, "error": f"未找到编排规则：{rid}"}, status=404)
        self.db.append_log("INFO", admin["username"], f"删除低代码编排规则：{rid}")
        return web.json_response({"ok": True, "rules": self.rule_orchestrator.list_rules()})

    async def handle_iiot_rules_evaluate_post(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        devs_resp = await self.handle_devices_list(request)
        devs = (json.loads(devs_resp.text or "{}")).get("devices") or []
        dev_metrics: list[dict[str, Any]] = []
        for d in devs:
            did = str(d.get("device_id") or "")
            if not did or not d.get("online"):
                continue
            tid = str(d.get("tenant_id") or iiot_platform_hub.resolve_device_tenant(did)["tenant_id"])
            # 提取或推算该工位实时特征
            if self.demo_fleet.is_demo_device(did):
                st = self.demo_fleet.build_live_status(did)
            else:
                st = await self._fetch_live_status(did)
            tel = ((st.get("device") or {}).get("telemetry")) or {}
            m1 = self._parse_opt_float(tel.get("M1C"))
            m2 = self._parse_opt_float(tel.get("M2C"))
            zc = self._parse_opt_float(tel.get("ZC"))
            vals_cur = [x for x in (m1, m2, zc) if x is not None]
            dev_metrics.append(
                {
                    "device_id": did,
                    "tenant_id": tid,
                    "temp_c": self._parse_opt_float(tel.get("TEMP")),
                    "rh_pct": self._parse_opt_float(tel.get("RH")),
                    "xy_diff_ma": abs(m1 - m2) if (m1 is not None and m2 is not None) else 0.0,
                    "motor_peak_ma": max(vals_cur) if vals_cur else 0.0,
                }
            )
        mb = self.modbus_adapter.last_snapshot()
        if not mb.get("online"):
            try:
                mb = await self.modbus_adapter.poll_once()
            except Exception:
                pass
        res = self.rule_orchestrator.evaluate_rules(device_metrics=dev_metrics, modbus_snapshot=mb)
        return web.json_response({"ok": True, "evaluation": res, "modbus_node": mb})

    # ==================== 工业故障一键演练引擎（硬件零损伤·全链路联动） ====================

    def _get_active_fault_drill(self, device_id: str | None) -> dict[str, Any] | None:
        did = str(device_id or "").strip()
        if not did:
            return None
        rec = self._fault_drills.get(did)
        if not rec:
            return None
        now = time.time()
        if now >= float(rec.get("expires_at") or 0.0):
            self._fault_drills.pop(did, None)
            self._fault_drill_cleared_at[did] = now
            for eid in self._fault_drill_event_ids.pop(did, []):
                try:
                    self.db.ack_device_event(eid)
                except Exception:
                    pass
            self.db.append_log("INFO", "fault-drill", f"故障演练超时自动恢复正常：{did} ({rec.get('short_label', '')})")
            if not self.demo_fleet.is_demo_device(did) and self._bridge_is_online(did):
                self._spawn_bg(self._push_fault_drill_to_device(did, {"fault_type": "clear"}))
            return None
        out = dict(rec)
        out["remaining_s"] = max(0, int(round(float(rec["expires_at"]) - now)))
        return out

    def _list_active_fault_drills(self) -> dict[str, dict[str, Any]]:
        active: dict[str, dict[str, Any]] = {}
        for did in list(self._fault_drills.keys()):
            d = self._get_active_fault_drill(did)
            if d is not None:
                active[did] = d
        return active

    def _apply_fault_drill_to_status(self, device_id: str | None, snap: dict[str, Any]) -> dict[str, Any]:
        did = str(device_id or snap.get("device_id") or "").strip()
        drill = self._get_active_fault_drill(did)
        if not drill or not isinstance(snap, dict):
            return snap
        out = json.loads(json.dumps(snap))
        ftype = drill["fault_type"]
        preset = FAULT_DRILL_PRESETS[ftype]
        out["fault_drill"] = drill
        dev = out.setdefault("device", {})
        tel = dev.setdefault("telemetry", {})
        rstate = out.setdefault("rules_state", {})

        if ftype == "edge_link_drop":
            if not out.get("simulated"):
                out["source"] = "rdk_offline"
            out["protocol"] = "offline"
            out["fleet_status"] = "offline"
            out["fleet_label"] = "离线"
            out["orderable"] = False
            out["order_block_reason"] = f"机台 {did} 当前已【离线】，暂无法接单，请选择其他健康工位"
            out["fault_summary"] = preset["fault_summary"]
            out["health_score"] = 0
            dev["connection"] = "offline"
            tel["TEMP"] = "NA"
            tel["RH"] = "NA"
            tel["M1C"] = "NA"
            tel["M2C"] = "NA"
            tel["ZC"] = "NA"
            tel["LASER"] = "0"
            tel["STATE"] = "OFFLINE"
            tel["ST"] = "OFFLINE"
            rstate["health_score"] = 0
            return out

        now = time.time()
        wave = math.sin(now * 1.7)
        if ftype == "xy_motor_mismatch":
            m1_val = round(754.0 + 18.0 * wave, 1)
            m2_val = round(192.0 + 6.0 * math.cos(now * 1.3), 1)
            tel["M1C"] = f"{m1_val:.0f}"
            tel["M2C"] = f"{m2_val:.0f}"
            if self._parse_opt_float(tel.get("ZC")) is None:
                tel["ZC"] = "84"
            axes = list(rstate.get("motor_warn_axes") or [])
            if "M1" not in axes:
                axes.append("M1")
            rstate["motor_warn_axes"] = axes
            rstate["health_score"] = int(preset["health_score"])
            out["health_score"] = int(preset["health_score"])
        elif ftype == "sht4x_disconnect":
            tel["TEMP"] = "NA"
            tel["RH"] = "NA"
            rstate["sensor_fault"] = True
            rstate["temp_c"] = None
            rstate["rh_pct"] = None
            rstate["health_score"] = int(preset["health_score"])
            out["health_score"] = int(preset["health_score"])
        elif ftype == "cavity_overtemp":
            t_val = round(58.6 + 0.3 * wave, 1)
            tel["TEMP"] = f"{t_val:.1f}"
            tel["RH"] = "36.2"
            tel["FAN"] = "1"
            rstate["temp_c"] = t_val
            rstate["rh_pct"] = 36.2
            rstate["temp_warn_active"] = True
            rstate["temp_estop_active"] = True
            rstate["health_score"] = int(preset["health_score"])
            out["health_score"] = int(preset["health_score"])

        # 除网关失联外，全部设备本体/传感/热安全故障均强制急停锁定电机与激光
        tel["LASER"] = "0"
        tel["STATE"] = "ESTOP"
        tel["ST"] = "ESTOP"
        dev["inhibited"] = True
        dev["fault_drill_locked"] = True
        dev["fault_drill_lock_reason"] = preset["short_label"]
        out["fleet_status"] = "maintenance"
        out["fleet_label"] = "异常待维修"
        out["orderable"] = False
        out["order_block_reason"] = f"机台 {did} 当前处于【急停锁定·{preset['short_label']}】异常隔离状态，暂停接单"
        out["fault_summary"] = preset["fault_summary"]
        return out

    def _apply_fault_drill_to_device_entry(self, device_id: str, entry: dict[str, Any]) -> dict[str, Any]:
        drill = self._get_active_fault_drill(device_id)
        if not drill:
            return entry
        ftype = drill["fault_type"]
        preset = FAULT_DRILL_PRESETS[ftype]
        entry["fault_drill"] = drill
        if ftype == "edge_link_drop":
            entry.update(
                {
                    "online": False,
                    "mqtt_online": False,
                    "wss_online": False,
                    "protocol": "offline",
                    "camera_ready": False,
                    "fleet_status": "offline",
                    "fleet_label": "离线",
                    "orderable": False,
                    "order_block_reason": f"机台 {device_id} 当前已【离线】，暂无法接单",
                    "fault_summary": preset["fault_summary"],
                    "health_score": 0,
                    "state": "OFFLINE",
                    "motor_locked": False,
                    "temp_c": None,
                    "rh_pct": None,
                }
            )
            return entry

        entry["fleet_status"] = "maintenance"
        entry["fleet_label"] = "异常待维修"
        entry["orderable"] = False
        entry["order_block_reason"] = f"机台 {device_id} 当前处于【急停锁定·{preset['short_label']}】异常隔离状态，暂停接单"
        entry["fault_summary"] = preset["fault_summary"]
        entry["health_score"] = int(preset["health_score"])
        entry["state"] = "ESTOP"
        entry["motor_locked"] = True
        if ftype == "sht4x_disconnect":
            entry["temp_c"] = None
            entry["rh_pct"] = None
        elif ftype == "cavity_overtemp":
            entry["temp_c"] = 58.6
            entry["rh_pct"] = 36.2
        return entry

    def _build_drill_synthetic_points(self, live_status: dict[str, Any], now_ts: float) -> list[dict[str, Any]]:
        tel = ((live_status.get("device") or {}).get("telemetry")) or {}
        rstate = live_status.get("rules_state") or {}
        t_c = self._parse_opt_float(tel.get("TEMP"))
        rh = self._parse_opt_float(tel.get("RH"))
        if rh is None and rstate.get("rh_pct") is not None:
            rh = self._parse_opt_float(rstate.get("rh_pct"))
        m1 = self._parse_opt_float(tel.get("M1C"))
        m2 = self._parse_opt_float(tel.get("M2C"))
        zc = self._parse_opt_float(tel.get("ZC"))
        laser_raw = self._parse_opt_float(tel.get("LASER")) or 0.0
        # STM32 遥测 LASER 始终为千分比 0..1000，统一除以 10 换算为 0.0..100.0%，避免 <=100‰ 误放大 10 倍
        laser_pct = round(max(0.0, min(100.0, laser_raw / 10.0)), 1)
        fan_on = str(tel.get("FAN") or "0") == "1"
        state = str(tel.get("STATE") or tel.get("ST") or "IDLE").upper()
        pts: list[dict[str, Any]] = []
        for idx, delta in enumerate((-4.0, -2.0, 0.0)):
            pts.append(
                {
                    "ts": round(now_ts + delta, 2),
                    "temp_c": round(t_c + (idx - 1) * 0.15, 1) if t_c is not None else None,
                    "rh_pct": rh,
                    "m1_ma": round(m1 + (idx - 1) * 8.0, 1) if m1 is not None else None,
                    "m2_ma": round(m2 + (1 - idx) * 3.0, 1) if m2 is not None else None,
                    "z_ma": zc,
                    "laser_pct": laser_pct,
                    "fan_on": fan_on,
                    "state": state,
                }
            )
        return pts

    async def _push_fault_drill_to_device(self, did: str, payload: dict[str, Any]) -> dict[str, Any]:
        """向真实在线 RDK X5 下发无损故障表现联动（64珠灯环警示 + 过温排烟风扇 + RDK 触屏红警横幅）。"""
        if not did or self.demo_fleet.is_demo_device(did) or not self._bridge_is_online(did):
            return {"synced": False, "effects": []}
        try:
            rpc_res = await self._bridge_rpc("fault_drill", payload, timeout_s=3.5, device_id=did)
        except Exception as exc:
            return {"synced": False, "effects": [], "error": str(exc)}
        if not isinstance(rpc_res, dict):
            return {"synced": False, "effects": []}
        if not rpc_res.get("ok"):
            return {
                "synced": False,
                "effects": [],
                "rejected": True,
                "status": int(rpc_res.get("_status", 409)),
                "error": str(rpc_res.get("error") or "设备端拒绝故障表现下发"),
            }
        data = rpc_res.get("data") if isinstance(rpc_res.get("data"), dict) else rpc_res
        return {
            "synced": True,
            "effects": list(data.get("effects") or []),
        }

    async def _clear_single_fault_drill(self, did: str, actor: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        prev = self._fault_drills.pop(did, None)
        dev_sync = await self._push_fault_drill_to_device(did, {"fault_type": "clear"})
        if prev is not None and prev.get("motor_locked") and did == self.vdev.device_id and not self._bridge_is_online(did):
            if self.vdev.state == "ESTOP":
                self.vdev.jog("unlock", {})
        now = time.time()
        self._fault_drill_cleared_at[did] = now
        acked_ids: list[int] = []
        for eid in self._fault_drill_event_ids.pop(did, []):
            try:
                if self.db.ack_device_event(eid) is not None:
                    acked_ids.append(eid)
            except Exception:
                pass
        # 写入 1 条恢复后的健康基线采样点，使 SCADA 实时曲线直观呈现“飙升告警 → 排障归绿”
        raw = await self._fetch_raw_live_status(did)
        tel = ((raw.get("device") or {}).get("telemetry")) or {}
        t_c = self._parse_opt_float(tel.get("TEMP"))
        rh = self._parse_opt_float(tel.get("RH"))
        m1 = self._parse_opt_float(tel.get("M1C"))
        m2 = self._parse_opt_float(tel.get("M2C"))
        zc = self._parse_opt_float(tel.get("ZC"))
        if t_c is None and raw.get("source") != "rdk_offline":
            t_c = 24.6
        if rh is None and raw.get("source") != "rdk_offline":
            rh = 48.2
        if m1 is None and raw.get("source") != "rdk_offline":
            m1 = 148.0
        if m2 is None and raw.get("source") != "rdk_offline":
            m2 = 146.0
        if zc is None and raw.get("source") != "rdk_offline":
            zc = 68.0
        if not self.demo_fleet.is_demo_device(did):
            self.db.insert_telemetry_point(
                device_id=did,
                temp_c=t_c,
                rh_pct=rh,
                m1_ma=m1,
                m2_ma=m2,
                z_ma=zc,
                laser_pct=0.0,
                fan_on=False,
                state="IDLE",
                ts=now + 0.05,
            )
        if prev is not None:
            await self._record_and_notify_event(
                device_id=did,
                severity="info",
                event_type="fault_drill_cleared",
                title=f"故障已排除：{did} 恢复健康运行（{prev.get('short_label', '')}）",
                detail=f"管理员 {actor} 完成排障复原，已归档 {len(acked_ids)} 条历史告警，工位重新进入 APS 可调度健康态。",
                category="alarm",
                cooldown_key=f"drill_clear:{did}:{int(now)}",
                ts=now + 0.05,
            )
            self.db.append_log("INFO", actor, f"一键恢复故障演练：{did}（解除 {prev.get('short_label', '')}，实机同步={dev_sync.get('synced', False)}）")
        return prev, dev_sync

    async def handle_iot_fault_drill_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        return web.json_response(
            {
                "ok": True,
                "presets": list(FAULT_DRILL_PRESETS.values()),
                "active_drills": self._list_active_fault_drills(),
                "default_device_id": self._resolve_device_id(request),
            }
        )

    async def handle_iot_fault_drill_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须是合法 JSON 对象"}, status=400)

        ftype = str(body.get("fault_type") or body.get("action") or "").strip().lower()
        req_did = str(body.get("device_id") or request.query.get("device_id") or "").strip()
        did = self._resolve_device_id(request, explicit=req_did) or req_did or self.vdev.device_id

        if ftype in ("clear_all", "reset_all"):
            targets = list(self._fault_drills.keys())
            any_synced = False
            for td in targets:
                _, ds = await self._clear_single_fault_drill(td, admin["username"])
                any_synced = any_synced or bool(ds.get("synced"))
            await self._broadcast_status_once()
            return web.json_response(
                {
                    "ok": True,
                    "action": "cleared_all",
                    "cleared_devices": targets,
                    "device_synced": any_synced,
                    "active_drills": self._list_active_fault_drills(),
                }
            )

        if ftype in ("clear", "reset", "recover", "none", ""):
            prev, ds = await self._clear_single_fault_drill(did, admin["username"])
            await self._broadcast_status_once()
            return web.json_response(
                {
                    "ok": True,
                    "action": "cleared",
                    "device_id": did,
                    "had_active": prev is not None,
                    "device_synced": bool(ds.get("synced")),
                    "device_effects": ds.get("effects") or [],
                    "active_drills": self._list_active_fault_drills(),
                }
            )

        preset = FAULT_DRILL_PRESETS.get(ftype)
        if preset is None:
            return web.json_response(
                {"ok": False, "error": f"不支持的演练故障类型：{ftype}（可选：{', '.join(FAULT_DRILL_PRESETS.keys())} 或 clear）"},
                status=400,
            )

        try:
            ttl_s = _clamp(float(body.get("ttl_s", FAULT_DRILL_DEFAULT_TTL_S)), 60.0, 1800.0)
        except (TypeError, ValueError):
            ttl_s = FAULT_DRILL_DEFAULT_TTL_S

        # 若目标为真实在线工位，先联动设备端声光屏表现（加工中时实机端主动拒绝对硬件造成干扰）
        dev_sync = await self._push_fault_drill_to_device(
            did,
            {
                "fault_type": ftype,
                "ttl_s": int(ttl_s),
                "title": preset["title"],
                "short_label": preset["short_label"],
                "pdm_code": preset["pdm_code"],
                "fault_summary": preset["fault_summary"],
                "playbook_hint": preset["playbook_hint"],
            },
        )
        if dev_sync.get("rejected") and dev_sync.get("status") in (400, 409, 423):
            return web.json_response({"ok": False, "error": dev_sync.get("error") or "实机正在作业中，暂不可触发故障表现"}, status=409)

        now = time.time()
        lock_motors = bool(preset.get("lock_motors", ftype != "edge_link_drop"))
        if did == self.vdev.device_id and not self._bridge_is_online(did):
            if lock_motors:
                self.vdev.jog("estop", {})
            elif self.vdev.state == "ESTOP":
                self.vdev.jog("unlock", {})
        drill_rec = {
            "device_id": did,
            "fault_type": ftype,
            "motor_locked": lock_motors,
            "title": preset["title"],
            "short_label": preset["short_label"],
            "badge": preset["badge"],
            "pdm_code": preset["pdm_code"],
            "fault_summary": preset["fault_summary"],
            "playbook_hint": preset["playbook_hint"],
            "triggered_by": admin["username"],
            "triggered_at": now,
            "expires_at": now + ttl_s,
            "ttl_s": int(ttl_s),
            "device_synced": bool(dev_sync.get("synced")),
            "device_effects": list(dev_sync.get("effects") or []),
        }
        self._fault_drills[did] = drill_rec
        self._fault_drill_cleared_at.pop(did, None)

        # 立即注入 2 个实时异常采样点，确保 SCADA 波形图 1 秒内直观跃变
        if ftype != "edge_link_drop" and not self.demo_fleet.is_demo_device(did):
            raw = await self._fetch_raw_live_status(did)
            drilled = self._apply_fault_drill_to_status(did, raw)
            for pt in self._build_drill_synthetic_points(drilled, now)[-2:]:
                self.db.insert_telemetry_point(
                    device_id=did,
                    temp_c=pt["temp_c"],
                    rh_pct=pt["rh_pct"],
                    m1_ma=pt["m1_ma"],
                    m2_ma=pt["m2_ma"],
                    z_ma=pt["z_ma"],
                    laser_pct=pt["laser_pct"],
                    fan_on=pt["fan_on"],
                    state=pt["state"],
                    ts=pt["ts"],
                )

        ev = await self._record_and_notify_event(
            device_id=did,
            severity=preset["severity"],
            event_type=preset["event_type"],
            title=preset["title"],
            detail=preset["detail"],
            category="alarm",
            cooldown_key=f"drill:{did}:{ftype}:{int(now)}",
            ts=now,
        )
        if ev.get("id"):
            self._fault_drill_event_ids.setdefault(did, []).append(int(ev["id"]))
        self.db.append_log(
            "WARN",
            admin["username"],
            f"一键触发工业故障演练 [{preset['short_label']}] -> {did}（{preset['pdm_code']}，实机联动={dev_sync.get('synced', False)}，{int(ttl_s)}s 自动兜底）",
        )
        await self._broadcast_status_once()
        return web.json_response(
            {
                "ok": True,
                "action": "injected",
                "device_id": did,
                "drill": self._get_active_fault_drill(did),
                "device_synced": bool(dev_sync.get("synced")),
                "device_effects": list(dev_sync.get("effects") or []),
                "event": ev,
                "active_drills": self._list_active_fault_drills(),
            }
        )

    async def handle_iot_fault_drill_delete(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        req_did = request.query.get("device_id", "").strip()
        if not req_did or req_did.lower() == "all":
            targets = list(self._fault_drills.keys())
            for td in targets:
                await self._clear_single_fault_drill(td, admin["username"])
            await self._broadcast_status_once()
            return web.json_response({"ok": True, "action": "cleared_all", "cleared_devices": targets, "active_drills": {}})
        await self._clear_single_fault_drill(req_did, admin["username"])
        await self._broadcast_status_once()
        return web.json_response(
            {"ok": True, "action": "cleared", "device_id": req_did, "active_drills": self._list_active_fault_drills()}
        )

    # ==================== 设备状态与摄像头（所有登录用户只读可见） ====================

    async def _fetch_raw_live_status(self, device_id: str | None = None) -> dict[str, Any]:
        did = self._resolve_device_id(explicit=device_id)
        if did and self.demo_fleet.is_demo_device(did):
            return self.demo_fleet.build_live_status(did)
        if did and self.mqtt_hub is not None and self.mqtt_hub.is_device_online(did):
            m_snap = self.mqtt_hub.get_device_status(did)
            if isinstance(m_snap, dict):
                m_snap["source"] = "rdk_bridge"
                m_snap["protocol"] = self._device_protocol(did)
                m_snap["device_id"] = did
                return m_snap
        sess = self._get_wss_session(did or None)
        if sess is not None and isinstance(sess.get("status"), dict):
            snap = json.loads(json.dumps(sess["status"]))
            snap["source"] = "rdk_bridge"
            s_did = str(sess.get("device_id") or did or "rdk-x5")
            snap["protocol"] = self._device_protocol(s_did)
            snap["device_id"] = s_did
            return snap
        if not device_id:
            up = await self._upstream_json("GET", "/api/v1/device/status", timeout_s=2.5)
            if isinstance(up, dict) and "device" in up:
                up["source"] = "rdk_upstream"
                up["protocol"] = "http"
                return up
        # 真机（已注册或显式请求的非演示机台）离线时直接返回离线态，绝不切换为云端仿真
        if did and not self.demo_fleet.is_demo_device(did) and (self._is_known_real_device(did) or bool(device_id)):
            return self._build_offline_real_status(did)
        sim = self.vdev.snapshot()
        sim["protocol"] = "sim"
        if device_id:
            sim["device_id"] = device_id
        return sim

    def _evaluate_fota_safety(self, live_status: dict[str, Any], *, device_id: str = "") -> dict[str, Any]:
        """基于设备最新实时快照评估远程 FOTA 安全前置态（与 RDK FotaManager 保持一致）。"""
        st = live_status if isinstance(live_status, dict) else {}
        did = str(device_id or st.get("device_id") or "").strip()
        src = str(st.get("source") or "").lower()
        if (did and self.demo_fleet.is_demo_device(did)) or bool(st.get("simulated")) or src == "cloud_sim":
            return {"can_upgrade": False, "code": "demo_device", "status": 409, "reason": "演示模拟机台不支持真实 FOTA 刷写"}

        dev = st.get("device") if isinstance(st.get("device"), dict) else {}
        conn = str(dev.get("connection") or "").lower()
        online = src in ("rdk_bridge", "rdk_upstream") and conn != "offline"
        if not online:
            return {"can_upgrade": False, "code": "offline", "status": 503, "reason": "目标设备未在线，无法下发远程 FOTA"}

        lan = st.get("lan") if isinstance(st.get("lan"), dict) else {}
        if bool(lan.get("local_maintenance_lock")) or bool(dev.get("local_maintenance_lock")):
            return {"can_upgrade": False, "code": "maintenance_lock", "status": 423, "reason": "本地维护锁已开启，拒绝远程 FOTA 升级"}

        drill = st.get("fault_drill") if isinstance(st.get("fault_drill"), dict) else {}
        if bool(drill.get("active")) and str(drill.get("preset") or "") != "link_drop":
            lbl = str(drill.get("label") or drill.get("preset") or "故障锁机")
            return {"can_upgrade": False, "code": "fault_lock", "status": 423, "reason": f"设备处于安全告警锁机态（{lbl}），禁止远程 FOTA"}

        fota = st.get("fota") if isinstance(st.get("fota"), dict) else {}
        if bool(fota.get("active")) or (did and self.db.has_active_ota_task(did)):
            return {"can_upgrade": False, "code": "fota_active", "status": 409, "reason": "已有正在执行的远程 FOTA 任务，请等待完成"}

        jq = st.get("queue") if isinstance(st.get("queue"), dict) else {}
        strm = jq.get("streamer") if isinstance(jq.get("streamer"), dict) else {}
        strm_st = str(strm.get("status") or "idle").lower()
        active_strm = ("preparing", "prefilling", "running", "pausing", "paused", "cooldown")
        if jq.get("active") is not None or strm_st in active_strm:
            phase = "已暂停" if strm_st in ("paused", "pausing") else ("冷却收尾中" if strm_st == "cooldown" else "打印加工中")
            return {"can_upgrade": False, "code": "printing", "status": 409, "reason": f"设备当前{phase}（{strm_st or 'active'}），禁止远程 FOTA"}

        tel = dev.get("telemetry") if isinstance(dev.get("telemetry"), dict) else {}
        pr = str(tel.get("PR") or "IDLE").upper()
        if pr not in ("IDLE", "DONE", "ABORT", ""):
            return {"can_upgrade": False, "code": "printing", "status": 409, "reason": f"STM32 固件打印引擎非空闲（PR={pr}），禁止远程 FOTA"}

        try:
            laser_pm = float(tel.get("LASER") or 0)
        except (TypeError, ValueError):
            laser_pm = 0.0
        if laser_pm > 0:
            return {"can_upgrade": False, "code": "laser_on", "status": 409, "reason": f"激光当前处于开启状态（{int(round(laser_pm))}‰），禁止远程 FOTA"}

        zs = str(tel.get("ZS") or "IDLE").upper()
        if zs not in ("IDLE", ""):
            return {"can_upgrade": False, "code": "busy", "status": 409, "reason": f"Z 轴当前正在动作（ZS={zs}），禁止远程 FOTA"}

        if bool(dev.get("busy")):
            return {"can_upgrade": False, "code": "busy", "status": 409, "reason": "STM32 控制器正忙，禁止远程 FOTA"}

        if conn not in ("ready", "bootloader", ""):
            return {"can_upgrade": False, "code": "offline", "status": 409, "reason": f"STM32 未就绪（{conn}），无法执行远程 FOTA"}

        cur_state = str(tel.get("STATE") or tel.get("ST") or "IDLE").upper()
        if conn != "bootloader" and cur_state != "IDLE":
            return {"can_upgrade": False, "code": "not_idle", "status": 409, "reason": f"设备当前处于 {cur_state} 非空闲态，禁止远程 FOTA"}

        if fota.get("can_upgrade") is False:
            r_code = str(fota.get("block_code") or "blocked")
            r_msg = str(fota.get("block_reason") or "边缘安全前置校验未通过，禁止远程 FOTA")
            return {"can_upgrade": False, "code": r_code, "status": 423 if r_code in ("maintenance_lock", "fault_lock") else 409, "reason": r_msg}

        return {"can_upgrade": True, "code": "ready", "status": 200, "reason": "IDLE 空闲可升级"}

    async def _fetch_live_status(self, device_id: str | None = None) -> dict[str, Any]:
        raw = await self._fetch_raw_live_status(device_id)
        eff_did = str(device_id or raw.get("device_id") or "").strip()
        out = self._apply_fault_drill_to_status(eff_did, raw)
        out["fota_safety"] = self._evaluate_fota_safety(out, device_id=eff_did)
        return out

    async def handle_device_status(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        req_did = request.query.get("device_id", "").strip() or None
        st = await self._fetch_live_status(req_did)
        return web.json_response(self._sanitize_status_for_user(st, user))

    async def handle_ws(self, request: web.Request) -> web.StreamResponse:
        user = self._require_user(request)
        user = dict(user)
        user["ws_ip"] = self._client_ip(request)
        req_did = request.query.get("device_id", "").strip()
        ws = web.WebSocketResponse(heartbeat=None)
        await ws.prepare(request)
        self._ws_clients[ws] = (user, req_did)
        try:
            st = await self._fetch_live_status(req_did or None)
            await ws.send_json({"type": "status", "data": self._sanitize_status_for_user(st, user)})
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.data == "ping":
                    await ws.send_str("pong")
        finally:
            self._ws_clients.pop(ws, None)
        return ws

    async def handle_camera_stream(self, request: web.Request) -> web.StreamResponse:
        self._require_user(request)
        mode = request.query.get("mode", "live").lower()
        if mode not in ("live", "hd"):
            mode = "live"
        req_did = self._resolve_device_id(request)
        if req_did and self.demo_fleet.is_demo_device(req_did):
            return web.json_response({"ok": False, "error": "演示模拟机台无实机摄像头，切回真实机台可观看实时画面"}, status=503)
        sess = self._get_wss_session(req_did or None)

        # 优先使用目标机台的专属 WSS 按需视频流通道（控制面 MQTT 与视频面 WSS 解耦）
        if sess is not None:
            viewer_id = secrets.token_hex(6)
            my_ev = asyncio.Event()
            sess["camera_viewers"][viewer_id] = mode
            sess.setdefault("mjpeg_waiters", set()).add(my_ev)
            await self._schedule_camera_demand_update(sess)
            resp = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "X-Accel-Buffering": "no",
                },
            )
            await resp.prepare(request)
            last_seq = -1
            try:
                while not sess["ws"].closed and self._wss_is_online(sess["device_id"]):
                    if request.transport is None or request.transport.is_closing():
                        break
                    frames = sess["camera_frames"]
                    frame_info = frames.get(mode) or frames.get("live")
                    if frame_info is not None:
                        jpeg, seq, _ts = frame_info
                        if seq != last_seq and jpeg:
                            last_seq = seq
                            chunk = (
                                b"--frame\r\n"
                                b"Content-Type: image/jpeg\r\n"
                                + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                                + jpeg
                                + b"\r\n"
                            )
                            await resp.write(chunk)
                    my_ev.clear()
                    try:
                        await asyncio.wait_for(my_ev.wait(), timeout=0.5)
                    except asyncio.TimeoutError:
                        pass
            except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
                pass
            finally:
                sess.get("mjpeg_waiters", set()).discard(my_ev)
                sess["camera_viewers"].pop(viewer_id, None)
                await self._schedule_camera_demand_update(sess)
            return resp

        up = self._get_upstream_cfg()
        target = up["camera_url"] or (f"{up['base_url']}/api/v1/camera/stream" if up["base_url"] else "")
        if not target or self._http_client is None:
            return web.json_response({"ok": False, "error": "上游实机摄像头未接入"}, status=503)

        sep = "&" if "?" in target else "?"
        url = f"{target}{sep}mode={mode}"
        headers = {"Authorization": f"Bearer {up['token']}"} if up["token"] else {}
        try:
            async with self._http_client.get(url, headers=headers, timeout=ClientTimeout(total=None, sock_connect=4.0)) as upstream:
                if upstream.status != 200:
                    return web.json_response({"ok": False, "error": f"摄像头流不可用 ({upstream.status})"}, status=503)
                resp = web.StreamResponse(
                    status=200,
                    headers={
                        "Content-Type": upstream.headers.get("Content-Type", "multipart/x-mixed-replace; boundary=frame"),
                        "Cache-Control": "no-cache, no-store",
                        "X-Accel-Buffering": "no",
                    },
                )
                await resp.prepare(request)
                async for chunk in upstream.content.iter_chunked(8192):
                    await resp.write(chunk)
                return resp
        except Exception:
            return web.json_response({"ok": False, "error": "摄像头视频流连接中断"}, status=503)

    async def handle_ws_camera(self, request: web.Request) -> web.StreamResponse:
        """面向浏览器的超低延迟 H.264 fMP4 WebSocket 直播端点（配合 MSE 秒开、GOP 续播与桥接瞬断自愈）。"""
        user = self._require_user(request)
        cam_ip = self._client_ip(request)
        mode = request.query.get("mode", "live").lower()
        if mode not in ("live", "hd"):
            mode = "live"
        req_did = self._resolve_device_id(request)

        ws = web.WebSocketResponse(heartbeat=None)
        await ws.prepare(request)
        self._camera_ws_clients[ws] = {
            "username": user["username"],
            "token": user.get("token", ""),
            "ip": cam_ip,
            "login_ipv4": user.get("login_ipv4", ""),
            "login_ipv6": user.get("login_ipv6", ""),
            "client_id": user.get("client_id", ""),
            "ua_sig": user.get("ua_sig", ""),
            "device_label": user.get("device_label", ""),
        }

        if req_did and self.demo_fleet.is_demo_device(req_did):
            self._camera_ws_clients.pop(ws, None)
            await ws.send_json({"type": "error", "error": "演示机台无实机摄像头，切回真实机台可观看实时画面"})
            await ws.close()
            return ws

        sess = self._get_wss_session(req_did or None)
        if sess is None:
            self._camera_ws_clients.pop(ws, None)
            await ws.send_json({"type": "fallback", "reason": "offline", "error": "实机视频桥接未在线"})
            await ws.close()
            return ws

        viewer_id = secrets.token_hex(6)
        q: asyncio.Queue[tuple[str, Any, bytes]] = asyncio.Queue(maxsize=48)
        ws_lock = asyncio.Lock()

        async def _ws_send_json(obj: dict[str, Any]) -> None:
            async with ws_lock:
                if not ws.closed:
                    await ws.send_json(obj)

        async def _ws_send_bytes(raw: bytes) -> None:
            async with ws_lock:
                if not ws.closed:
                    await ws.send_bytes(raw)

        async def _ws_send_str(txt: str) -> None:
            async with ws_lock:
                if not ws.closed:
                    await ws.send_str(txt)

        vinfo: dict[str, Any] = {"mode": mode, "queue": q, "active_mode": None}
        sess.setdefault("h264_viewers", {})[viewer_id] = vinfo
        await self._schedule_camera_demand_update(sess)

        # 独立接收任务：处理客户端保活 ping 并第一时间通过队列哨兵唤醒主循环退出（0ms 释放观众）
        async def _rx_drain() -> None:
            try:
                async for m in ws:
                    if m.type == WSMsgType.TEXT and m.data == "ping":
                        await _ws_send_str("pong")
                    elif m.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                        break
            except Exception:
                pass
            finally:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(("close", None, b""))
                except asyncio.QueueFull:
                    pass

        rx_task = asyncio.create_task(_rx_drain())
        sent_init = False
        try:
            # 仅在活跃编码模式与请求兼容（精确匹配，或 live 观众复用当前活跃 hd 流）时秒推缓存 init + GOP
            active_stream_mode = sess.get("h264_active_mode")
            h_inits = sess.get("h264_init") or {}
            cache_mode = None
            if active_stream_mode == mode and mode in h_inits:
                cache_mode = mode
            elif mode == "live" and active_stream_mode == "hd" and "hd" in h_inits:
                cache_mode = "hd"
            if cache_mode is not None:
                codec_str, init_bytes, init_ts = h_inits[cache_mode]
                if init_bytes and (time.monotonic() - init_ts) < 30.0:
                    vinfo["active_mode"] = cache_mode
                    await _ws_send_json({"type": "init", "codec": codec_str, "mode": cache_mode})
                    await _ws_send_bytes(init_bytes)
                    sent_init = True
                    for frag_bytes, _kf in list((sess.get("h264_gop") or {}).get(cache_mode) or []):
                        await _ws_send_bytes(frag_bytes)

            init_deadline = time.monotonic() + 10.0
            while not ws.closed and not rx_task.done():
                if sess["ws"].closed:
                    # 桥接瞬断时宽容等待 6 秒自动续接新会话，避免前端视频跟着断掉
                    rebound = None
                    rebind_end = time.monotonic() + 6.0
                    while not ws.closed and not rx_task.done() and time.monotonic() < rebind_end:
                        cand = self._get_wss_session(req_did or None)
                        if cand is not None and not cand["ws"].closed:
                            rebound = cand
                            break
                        await asyncio.sleep(0.25)
                    if rebound is None:
                        break
                    sess.get("h264_viewers", {}).pop(viewer_id, None)
                    sess = rebound
                    vinfo["active_mode"] = None
                    sess.setdefault("h264_viewers", {})[viewer_id] = vinfo
                    await self._schedule_camera_demand_update(sess)

                timeout = 0.4 if sent_init else min(0.4, max(0.1, init_deadline - time.monotonic()))
                try:
                    kind, meta, payload = await asyncio.wait_for(q.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    if not sent_init and time.monotonic() >= init_deadline:
                        await _ws_send_json({"type": "fallback", "reason": "mjpeg"})
                        break
                    continue
                if kind == "close":
                    break
                if kind == "init":
                    await _ws_send_json({"type": "init", "codec": str(meta), "mode": mode})
                    await _ws_send_bytes(payload)
                    sent_init = True
                elif kind == "frag" and sent_init:
                    await _ws_send_bytes(payload)
        except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
            pass
        finally:
            self._camera_ws_clients.pop(ws, None)
            rx_task.cancel()
            sess.get("h264_viewers", {}).pop(viewer_id, None)
            await self._schedule_camera_demand_update(sess)
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        return ws

    async def handle_camera_snapshot(self, request: web.Request) -> web.StreamResponse:
        self._require_user(request)
        req_did = self._resolve_device_id(request)
        if req_did and self.demo_fleet.is_demo_device(req_did):
            return web.json_response({"ok": False, "error": "演示模拟机台无实机抓拍画面，切回真实机台可抓拍"}, status=503)
        sess = self._get_wss_session(req_did or None)
        if sess is not None:
            now = time.monotonic()
            for key in ("hd", "live"):
                fi = sess["camera_frames"].get(key)
                if fi is not None and (now - fi[2]) < 2.0 and fi[0]:
                    return web.Response(body=fi[0], content_type="image/jpeg")
        if self._bridge_is_online(req_did or None):
            res = await self._bridge_rpc("camera_snapshot", {}, timeout_s=6.0, device_id=req_did or None)
            payload = (res.get("data") if isinstance(res, dict) and isinstance(res.get("data"), dict) else res) or {}
            if isinstance(res, dict) and res.get("ok") and payload.get("jpeg_b64"):
                try:
                    raw = base64.b64decode(payload["jpeg_b64"])
                    return web.Response(body=raw, content_type="image/jpeg")
                except Exception:
                    pass
            return web.json_response({"ok": False, "error": (res or {}).get("error") or "实机摄像头画面未就绪"}, status=503)

        up = self._get_upstream_cfg()
        if not up["base_url"] or self._http_client is None:
            return web.json_response({"ok": False, "error": "上游实机摄像头未接入"}, status=503)
        headers = {"Authorization": f"Bearer {up['token']}"} if up["token"] else {}
        try:
            async with self._http_client.get(
                up["base_url"] + "/api/v1/camera/snapshot",
                headers=headers,
                timeout=ClientTimeout(total=5.0),
            ) as upstream:
                if upstream.status != 200:
                    return web.json_response({"ok": False, "error": "抓拍失败"}, status=503)
                raw = await upstream.read()
                return web.Response(body=raw, content_type="image/jpeg")
        except Exception:
            return web.json_response({"ok": False, "error": "抓拍超时"}, status=503)

    # ==================== 多设备集群与设备影子 API (M1) ====================

    async def handle_devices_list(self, request: web.Request) -> web.Response:
        self._require_user(request)
        db_rows = {d["device_id"]: d for d in self.db.list_devices()}
        # 合并当前在线的 MQTT 与 WSS 设备
        live_ids = set(db_rows.keys()) | set(self._bridge_sessions.keys())
        if self.mqtt_hub is not None:
            live_ids |= set(self.mqtt_hub.devices.keys())

        devices: list[dict[str, Any]] = []
        for did in sorted(live_ids):
            base = dict(db_rows.get(did) or {"device_id": did, "name": did, "model": "MT-Laser-STM32F407", "fw_version": "", "lan_ip": "", "last_seen": 0.0})
            m_on = self._mqtt_is_online(did)
            w_on = self._wss_is_online(did)
            online = m_on or w_on
            proto = self._device_protocol(did)
            sess = self._get_wss_session(did)
            live_snap = None
            if sess:
                if sess.get("meta", {}).get("lan_ip"):
                    base["lan_ip"] = sess["meta"]["lan_ip"]
                if isinstance(sess.get("status"), dict):
                    live_snap = sess["status"]
            if self.mqtt_hub is not None and did in self.mqtt_hub.devices:
                m_meta = self.mqtt_hub.devices[did].get("meta") or {}
                if m_meta.get("lan_ip"):
                    base["lan_ip"] = m_meta["lan_ip"]
                if m_meta.get("fw_version"):
                    base["fw_version"] = m_meta["fw_version"]
                if self.mqtt_hub.devices[did].get("last_seen_wall"):
                    base["last_seen"] = self.mqtt_hub.devices[did]["last_seen_wall"]
                if m_on:
                    live_snap = self.mqtt_hub.get_device_status(did) or live_snap

            tel = ((live_snap or {}).get("device") or {}).get("telemetry") or {}
            rstate = (live_snap or {}).get("rules_state") or {}
            st_code = str(tel.get("STATE") or tel.get("ST") or ("IDLE" if online else "OFFLINE")).upper()
            h_score = int((live_snap or {}).get("health_score") or rstate.get("health_score") or (100 if online else 0))
            temp_c = self._parse_opt_float(tel.get("TEMP")) if online else None
            rh_pct = self._parse_opt_float(tel.get("RH") if tel.get("RH") is not None else rstate.get("rh_pct")) if online else None

            if not online:
                f_status, f_label, orderable = "offline", "离线", False
                block_reason = f"机台 {did} 当前已【离线】，暂无法接单，请选择其他正常在线机台"
                fault_summary = "设备当前处于离线状态"
            elif st_code == "ESTOP" or h_score < 60 or rstate.get("temp_estop_active"):
                f_status, f_label, orderable = "maintenance", "异常待维修", False
                block_reason = f"机台 {did} 当前处于【异常待维修/急停】状态，暂停接单"
                fault_summary = "触发急停或严重保护告警，请先排查复位"
            else:
                f_status = "normal"
                f_label = "加工中" if st_code in ("PRINT", "RUN") else "正常"
                orderable = True
                block_reason = ""
                fault_summary = ""

            q_jobs = ((live_snap or {}).get("queue") or {}).get("jobs") or []
            q_depth = sum(1 for j in q_jobs if str((j or {}).get("status") or "") in ("running", "queued", "paused"))
            t_meta = iiot_platform_hub.resolve_device_tenant(did)
            base.update(
                {
                    "device_handle": iiot_analytics.format_device_handle(did),
                    "tenant_id": t_meta["tenant_id"],
                    "tenant_name": t_meta["short_name"],
                    "model_id": "tm-laser-microfab-v1",
                    "queue_depth": q_depth,
                    "online": online,
                    "mqtt_online": m_on,
                    "wss_online": w_on,
                    "protocol": proto,
                    "camera_ready": w_on or m_on,
                    "simulated": False,
                    "location": base.get("location") or "A厂·一号精密制造主基地 · 01 主实机工位",
                    "fleet_status": f_status,
                    "fleet_label": f_label,
                    "orderable": orderable,
                    "order_block_reason": block_reason,
                    "fault_summary": fault_summary,
                    "health_score": h_score,
                    "state": st_code,
                    "temp_c": temp_c,
                    "rh_pct": rh_pct,
                }
            )
            self._apply_fault_drill_to_device_entry(did, base)
            devices.append(base)

        existing_ids = {d["device_id"] for d in devices}
        for sim_dev in self.demo_fleet.list_device_entries():
            if sim_dev["device_id"] not in existing_ids:
                sim_copy = dict(sim_dev)
                sim_copy.setdefault("device_handle", iiot_analytics.format_device_handle(sim_copy["device_id"]))
                sim_copy.setdefault("queue_depth", 0)
                self._apply_fault_drill_to_device_entry(sim_copy["device_id"], sim_copy)
                devices.append(sim_copy)

        status_rank = {"normal": 0, "maintenance": 1, "offline": 2}
        devices.sort(
            key=lambda d: (
                bool(d.get("simulated", False)),
                status_rank.get(str(d.get("fleet_status") or "offline"), 2),
                not bool(d.get("online")),
                -float(d.get("last_seen") or 0.0),
                d["device_id"],
            )
        )
        fleet_counts = {
            "total": len(devices),
            "online": sum(1 for d in devices if d.get("online")),
            "normal": sum(1 for d in devices if d.get("fleet_status") == "normal"),
            "maintenance": sum(1 for d in devices if d.get("fleet_status") == "maintenance"),
            "offline": sum(1 for d in devices if d.get("fleet_status") == "offline"),
        }
        default_id = self._resolve_device_id() or (devices[0]["device_id"] if devices else "")
        return web.json_response(
            {
                "ok": True,
                "devices": devices,
                "default_device_id": default_id,
                "demo_fleet_enabled": self.demo_fleet.is_enabled(),
                "fleet_counts": fleet_counts,
                "active_fault_drills": self._list_active_fault_drills(),
                "mqtt": self.mqtt_hub.summary() if self.mqtt_hub is not None else {"enabled": False, "connected": False},
            }
        )

    async def handle_admin_demo_fleet_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        return web.json_response(
            {
                "ok": True,
                "enabled": self.demo_fleet.is_enabled(),
                "simulated_count": 4,
                "summary": "2 台正常 / 1 台异常待维修 / 1 台离线",
            }
        )

    async def handle_admin_demo_fleet_put(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求必须是合法 JSON"}, status=400)
        enabled = bool((body or {}).get("enabled", False))
        self.demo_fleet.set_enabled(enabled)
        self.db.append_log("INFO", admin["username"], f"{'开启' if enabled else '关闭'}多机台演示模拟集群（4 台虚拟机台）")
        return web.json_response(
            {
                "ok": True,
                "enabled": enabled,
                "simulated_count": 4 if enabled else 0,
            }
        )

    async def handle_device_shadow_get(self, request: web.Request) -> web.Response:
        self._require_user(request)
        did = request.match_info["device_id"].strip()
        if self.demo_fleet.is_demo_device(did):
            return web.json_response({"ok": True, "shadow": self.demo_fleet.get_shadow(did)})
        shadow = self.db.get_device_shadow(did)
        shadow["online"] = self._bridge_is_online(did)
        shadow["protocol"] = self._device_protocol(did)
        return web.json_response({"ok": True, "shadow": shadow})

    async def handle_device_shadow_desired_put(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        did = request.match_info["device_id"].strip()
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "期望影子必须是合法 JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "期望影子必须是对象"}, status=400)
        patch = body.get("desired") if isinstance(body.get("desired"), dict) else body
        merge = bool(body.get("merge", True))
        if self.demo_fleet.is_demo_device(did):
            shadow = self.demo_fleet.update_shadow_desired(did, patch, merge=merge)
            return web.json_response({"ok": True, "shadow": shadow})
        if self.mqtt_hub is not None:
            shadow = self.mqtt_hub.publish_shadow_desired(did, patch, merge=merge)
        else:
            shadow = self.db.set_device_shadow_desired(did, patch, merge=merge)
            shadow["mqtt_published"] = False
        self.db.append_log("INFO", admin["username"], f"更新设备影子 desired ({did}, v{shadow['desired_version']})")
        return web.json_response({"ok": True, "shadow": shadow})

    async def handle_admin_mqtt_trace(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        try:
            limit = int(request.query.get("limit", "60") or 60)
        except ValueError:
            limit = 60
        trace = self.mqtt_hub.get_trace(limit=limit) if self.mqtt_hub is not None else []
        return web.json_response(
            {
                "ok": True,
                "mqtt": self.mqtt_hub.summary() if self.mqtt_hub is not None else {"enabled": False, "connected": False},
                "trace": trace,
            }
        )

    # ==================== 告警事件中心与 Webhook 管理 API (M2) ====================

    async def handle_iot_events_list(self, request: web.Request) -> web.Response:
        self._require_user(request)
        did = request.query.get("device_id", "").strip() or None
        sev = request.query.get("severity", "all").strip().lower()
        unacked_only = request.query.get("unacked_only", "false").lower() in ("1", "true", "yes")
        try:
            limit = int(request.query.get("limit", "60") or 60)
        except ValueError:
            limit = 60
        if did and self.demo_fleet.is_demo_device(did):
            demo_evs = self.demo_fleet.build_events(device_id=did, severity=sev, unacked_only=unacked_only)
            db_evs = self.db.list_device_events(device_id=did, severity=sev, unacked_only=unacked_only, limit=limit)
            events = sorted(demo_evs + db_evs, key=lambda e: float(e.get("ts") or 0.0), reverse=True)[:limit]
            unacked = len(self.demo_fleet.build_events(device_id=did, unacked_only=True)) + self.db.count_unacked_events(device_id=did)
            return web.json_response({"ok": True, "events": events, "unacked_count": unacked})
        events = self.db.list_device_events(device_id=did, severity=sev, unacked_only=unacked_only, limit=limit)
        unacked = self.db.count_unacked_events(device_id=did)
        if not did and self.demo_fleet.is_enabled():
            demo_evs = self.demo_fleet.build_events(severity=sev, unacked_only=unacked_only)
            events = sorted(events + demo_evs, key=lambda e: float(e.get("ts") or 0.0), reverse=True)[:limit]
            unacked += len(self.demo_fleet.build_events(unacked_only=True))
        return web.json_response(
            {
                "ok": True,
                "events": events,
                "unacked_count": unacked,
            }
        )

    async def handle_iot_event_ack(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            ev_id = int(request.match_info["event_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的事件 ID"}, status=400)
        demo_ev = self.demo_fleet.ack_event(ev_id)
        if demo_ev is not None:
            unacked = self.db.count_unacked_events() + len(self.demo_fleet.build_events(unacked_only=True))
            return web.json_response({"ok": True, "event": demo_ev, "unacked_count": unacked})
        ev = self.db.ack_device_event(ev_id)
        if not ev:
            return web.json_response({"ok": False, "error": "告警事件不存在"}, status=404)
        self.db.append_log("INFO", admin["username"], f"已确认告警事件 #{ev_id} ({ev['event_type']})")
        return web.json_response({"ok": True, "event": ev, "unacked_count": self.db.count_unacked_events()})

    async def handle_iot_event_snapshot(self, request: web.Request) -> web.StreamResponse:
        self._require_user(request)
        try:
            ev_id = int(request.match_info["event_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的事件 ID"}, status=400)
        ev = self.db.get_device_event(ev_id)
        if not ev or not ev.get("snapshot_path"):
            return web.json_response({"ok": False, "error": "该事件无现场抓拍图"}, status=404)
        fname = Path(ev["snapshot_path"]).name
        fpath = self.snapshots_dir / fname
        if not fpath.is_file():
            return web.json_response({"ok": False, "error": "现场抓拍文件已不存在"}, status=404)
        return web.Response(body=fpath.read_bytes(), content_type="image/jpeg")

    async def handle_admin_webhook_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        return web.json_response({"ok": True, "webhook": self.notifier.get_public_config()})

    async def handle_admin_webhook_put(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Webhook 配置必须是合法 JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "Webhook 配置必须是对象"}, status=400)
        try:
            pub = self.notifier.save_config(body)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        self.db.append_log("INFO", admin["username"], f"更新 Webhook 告警通知配置（渠道：{pub['provider']}，启用：{pub['enabled']}）")
        return web.json_response({"ok": True, "webhook": pub})

    async def handle_admin_webhook_test(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        test_ev = {
            "id": 0,
            "device_id": self._resolve_device_id() or "mt-laser-cloud",
            "severity": "info",
            "event_type": "webhook_test",
            "title": "工业互联网平台 Webhook 连通性测试",
            "detail": f"由管理员 {admin['username']} 发起的测试通知，收到本消息表示告警推送通道已打通。",
            "time_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "ts": time.time(),
            "has_snapshot": False,
        }
        res = await self.notifier.notify(test_ev, category="alarm", force=True, http_client=self._http_client)
        return web.json_response({"ok": bool(res.get("sent")), "result": res})

    # ==================== 数字孪生运维大屏时序与统计 API (M3) ====================

    async def handle_iot_overview(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        req_did = request.query.get("device_id", "").strip()
        did = self._resolve_device_id(request, explicit=req_did)
        live_status = await self._fetch_live_status(did or None)
        eff_did = str(did or live_status.get("device_id") or "")

        # 汇总集群在线数与设备列表
        devs_resp = await self.handle_devices_list(request)
        devs_payload = json.loads(devs_resp.text or "{}")
        devices = devs_payload.get("devices") or []
        online_count = sum(1 for d in devices if d.get("online"))
        fleet_counts = devs_payload.get("fleet_counts") or {
            "total": len(devices),
            "online": online_count,
            "normal": online_count,
            "maintenance": 0,
            "offline": max(0, len(devices) - online_count),
        }

        if eff_did and self.demo_fleet.is_demo_device(eff_did):
            summary = self.demo_fleet.build_summary(eff_did)
            shadow = self.demo_fleet.get_shadow(eff_did)
        else:
            summary = self.db.query_iot_summary(device_id=eff_did or None)
            # 若 RDK 实时上报了更高的激光工时/能耗则与数据库取最大值
            eng_live = (live_status.get("rules_state") or {}).get("energy") or {}
            if float(eng_live.get("total_laser_sec") or 0.0) > float(summary.get("total_laser_sec") or 0.0):
                summary["total_laser_sec"] = round(float(eng_live["total_laser_sec"]), 1)
                summary["total_laser_hours"] = round(float(eng_live["total_laser_sec"]) / 3600.0, 3)
                summary["total_energy_wh"] = round(float(eng_live.get("total_energy_wh") or 0.0), 2)

            shadow = self.db.get_device_shadow(eff_did) if eff_did else {"desired": {}, "reported": {}, "delta": {}}
            shadow["online"] = self._bridge_is_online(eff_did) if eff_did else False
            shadow["protocol"] = self._device_protocol(eff_did) if eff_did else "offline"

        h_raw = live_status.get("health_score")
        if h_raw is None:
            h_raw = (live_status.get("rules_state") or {}).get("health_score")
        h_score = 100 if h_raw is None else int(h_raw)

        # 计算工业互联网真实 OEE（可用率×性能率×合格率）与预测性维护（PdM）健康诊断
        is_demo_cur = bool(eff_did and self.demo_fleet.is_demo_device(eff_did))
        cur_dev_entry = next((d for d in devices if d.get("device_id") == eff_did), {})
        cur_online = bool(cur_dev_entry.get("online")) if cur_dev_entry else bool(eff_did and self._bridge_is_online(eff_did))
        is_maint_cur = str(cur_dev_entry.get("fleet_status") or "") == "maintenance"
        rcfg = live_status.get("rules_config") if isinstance(live_status.get("rules_config"), dict) else {}
        thr_map = {
            "temp_fan_on_c": float(rcfg.get("temp_fan_on_c", 42.0)),
            "temp_estop_c": float(rcfg.get("temp_estop_c", 55.0)),
            "rh_warn_pct": float(rcfg.get("rh_warn_pct", 70.0)),
            "motor_warn_ma": float(rcfg.get("motor_warn_ma", 650.0)),
        }
        active_drill_cur = self._get_active_fault_drill(eff_did)
        if is_demo_cur:
            pdm_pts = self.demo_fleet.build_timeseries(eff_did, window="15m", max_points=60)
            ord_counts = {"completed": int(summary.get("week_completed", 0)), "total": int(summary.get("week_orders", 0))}
        else:
            pdm_pts = self.db.query_timeseries(eff_did, time.time() - 900.0, max_points=90) if eff_did else []
            ord_counts = self.db.query_order_status_counts(device_id=eff_did or None)
        # 演练活跃时用实时演练窗口驱动 PdM，确保 0 秒延迟签发对应维保工单；演练恢复后按清除时刻截断旧污染点，确保 1 秒归绿
        if active_drill_cur is not None and active_drill_cur.get("fault_type") != "edge_link_drop":
            pdm_pts = self._build_drill_synthetic_points(live_status, time.time())
        else:
            cleared_at = float(self._fault_drill_cleared_at.get(eff_did, 0.0) or 0.0)
            if cleared_at > 0.0:
                pdm_pts = [p for p in pdm_pts if float(p.get("ts") or 0.0) >= cleared_at]
        dev_state = str(((live_status.get("device") or {}).get("telemetry") or {}).get("STATE") or cur_dev_entry.get("state") or "IDLE")
        oee = iiot_analytics.compute_oee_metrics(
            online=cur_online,
            summary=summary,
            order_stats=ord_counts,
            telemetry_points=pdm_pts,
            device_state=dev_state,
            is_maintenance=is_maint_cur,
        )
        pdm = iiot_analytics.compute_pdm_diagnosis(
            device_id=eff_did or "unknown",
            online=cur_online,
            telemetry_points=pdm_pts,
            live_status=live_status,
            unacked_events=int(summary.get("unacked_events", 0) or 0),
            thresholds=thr_map,
        )
        mb_snap = self.modbus_adapter.last_snapshot()
        if not mb_snap.get("online") or (time.time() - float(mb_snap.get("ts") or 0.0) > 6.0):
            try:
                mb_snap = await self.modbus_adapter.poll_once()
            except Exception:
                pass
        recent_orders = self.db.list_orders(limit=50)
        sec_snap = self.security_defense.snapshot(limit=5)
        value_metrics = iiot_analytics.compute_value_metrics(
            orders=recent_orders,
            oee=oee,
            modbus_snapshot=mb_snap,
            blocked_attacks=int(sec_snap.get("total_blocked") or 0),
        )

        return web.json_response(
            {
                "ok": True,
                "device_id": eff_did,
                "device_handle": iiot_analytics.format_device_handle(eff_did) if eff_did else "",
                "online_devices": online_count,
                "total_devices": len(devices),
                "demo_fleet_enabled": self.demo_fleet.is_enabled(),
                "fleet_counts": fleet_counts,
                "devices": devices,
                "status": live_status,
                "health_score": h_score,
                "summary": summary,
                "oee": oee,
                "pdm": pdm,
                "value_metrics": value_metrics,
                "modbus_node": mb_snap,
                "tenants": iiot_platform_hub.TENANT_CATALOG,
                "orchestrated_rules_count": len(self.rule_orchestrator.list_rules()),
                "shadow": shadow,
                "active_fault_drills": self._list_active_fault_drills(),
                "mqtt": self.mqtt_hub.summary() if self.mqtt_hub is not None else {"enabled": False, "connected": False},
            }
        )

    async def handle_iot_export_report(self, request: web.Request) -> web.Response:
        """导出带 UTF-8 BOM 的标准工业台账 CSV（工单质量台账 / 告警台账 / 时序采样）。"""
        self._require_admin(request)
        rtype = str(request.query.get("type") or "orders").strip().lower()
        did = str(request.query.get("device_id") or "").strip()
        ts_tag = time.strftime("%Y%m%d_%H%M%S")

        if rtype == "events":
            evs = self.db.list_device_events(device_id=did or None, limit=500)
            headers = ["事件ID", "发生时间", "设备ID", "设备工业标识", "级别", "事件类型", "标题", "详情", "是否已确认"]
            rows = [
                [
                    e["id"],
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(e["ts"]))),
                    e["device_id"],
                    iiot_analytics.format_device_handle(e["device_id"]),
                    e["severity"],
                    e["event_type"],
                    e["title"],
                    e["detail"],
                    "已确认" if e["acked"] else "未确认",
                ]
                for e in evs
            ]
            fname = f"mt_laser_events_{ts_tag}.csv"
        elif rtype == "telemetry":
            target_did = did or self._resolve_device_id(request)
            pts = (
                self.demo_fleet.build_timeseries(target_did, window="24h", max_points=300)
                if (target_did and self.demo_fleet.is_demo_device(target_did))
                else self.db.query_timeseries(target_did, time.time() - 86400.0, max_points=600)
            )
            headers = ["时间", "设备ID", "温度(°C)", "湿度(%RH)", "M1相电流(mA)", "M2相电流(mA)", "Z轴相电流(mA)", "激光功率(%)", "排烟风扇", "运行态"]
            rows = [
                [
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(p["ts"]))),
                    target_did,
                    p.get("temp_c"),
                    p.get("rh_pct"),
                    p.get("m1_ma"),
                    p.get("m2_ma"),
                    p.get("z_ma"),
                    p.get("laser_pct"),
                    "开" if p.get("fan_on") else "关",
                    p.get("state"),
                ]
                for p in pts
            ]
            fname = f"mt_laser_telemetry_{target_did or 'all'}_{ts_tag}.csv"
        else:
            ords = self.db.list_orders(limit=500)
            if did:
                ords = [o for o in ords if o.get("device_id") == did]
            headers = [
                "工单编号", "工业产品标识", "生产批次", "产品名称", "目标工位", "工位标识",
                "物料", "板厚(mm)", "状态", "排产方式", "质检结论", "峰值温度(°C)",
                "M1峰值(mA)", "M2峰值(mA)", "Z峰值(mA)", "加工时长(s)", "估算能耗(Wh)", "创建时间",
            ]
            rows = []
            for o in ords:
                qc = o.get("qc_snapshot") or {}
                rows.append(
                    [
                        o["order_id"],
                        o.get("product_handle", ""),
                        o.get("batch_no", ""),
                        o["title"],
                        o.get("device_id", ""),
                        o.get("device_handle", ""),
                        o["material"],
                        o["thickness_mm"],
                        o["status"],
                        o.get("dispatch_mode", "manual"),
                        qc.get("verdict_label", ""),
                        qc.get("temp_max_c", ""),
                        qc.get("m1_peak_ma", ""),
                        qc.get("m2_peak_ma", ""),
                        qc.get("z_peak_ma", ""),
                        qc.get("duration_s", ""),
                        qc.get("est_energy_wh", ""),
                        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(o["created_at"]))),
                    ]
                )
            fname = f"mt_laser_orders_{ts_tag}.csv"

        csv_bytes = iiot_analytics.export_rows_to_bom_csv(headers, rows)
        return web.Response(
            body=csv_bytes,
            content_type="text/csv",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    async def handle_iiot_reserve_sn(self, request: web.Request) -> web.Response:
        """为即将生成的工业追溯铭牌预签发唯一短序列号与工业互联网标识。"""
        self._require_user(request)
        sn = iiot_analytics.generate_product_sn()
        for _ in range(5):
            if self.db.get_order_by_sn(sn) is None:
                break
            sn = iiot_analytics.generate_product_sn()
        batch_no = iiot_analytics.generate_batch_no()
        return web.json_response(
            {
                "ok": True,
                "product_sn": sn,
                "product_handle": iiot_analytics.format_product_handle(sn),
                "passport_path": f"/p/{sn}",
                "batch_no": batch_no,
            }
        )

    async def handle_iiot_dispatch_recommend(self, request: web.Request) -> web.Response:
        """多工位云制造资源池智能排产寻优接口（APS-Lite）。"""
        self._require_user(request)
        devs_resp = await self.handle_devices_list(request)
        devs_payload = json.loads(devs_resp.text or "{}")
        devices = devs_payload.get("devices") or []
        prefer_real = request.query.get("prefer_real", "1").lower() not in ("0", "false", "no")
        rec = iiot_analytics.recommend_dispatch_device(devices, prefer_real=prefer_real)
        return web.json_response(rec)

    def _resolve_public_passport_order(self, sn: str) -> dict[str, Any] | None:
        """解析产品数字护照订单：支持精确短码/工单号/IIoT Handle，并兼容极速演示短码（1 / LATEST / 2601 / MT2601）指向最新真实工单（严禁造假）。"""
        key = str(sn or "").strip()
        if not key:
            return None
        # 兼容扫入完整工业标识前缀 88.100.MT/PROD-xxxx
        if key.upper().startswith("88.100.MT/PROD-"):
            key = key[len("88.100.MT/PROD-") :].strip()
        if not key:
            return None
        order = self.db.get_order_by_sn(key, include_project=False)
        if order:
            return order
        if key.upper() in ("1", "LATEST", "2601", "MT2601"):
            for st in ("completed", "printing", "approved", None):
                rows = self.db.list_orders(status=st, limit=1)
                if rows:
                    return rows[0]
        return None

    async def handle_public_passport_get(self, request: web.Request) -> web.Response:
        """免登录只读脱敏产品数字质量护照 API（绝不返回操作员账号、IP、Token 或控制接口）。"""
        sn = str(request.match_info.get("sn") or "").strip()
        order = self._resolve_public_passport_order(sn)
        if not order:
            return web.json_response({"ok": False, "error": f"未找到工业标识 {sn} 对应的产品数字质量护照"}, status=404)

        qc = order.get("qc_snapshot") or {}
        if not qc or order["status"] in ("printing", "approved"):
            did = str(order.get("device_id") or "").strip()
            end_ts = float(order.get("finished_at") or time.time())
            start_ts = float(order.get("started_at") or order.get("reviewed_at") or (end_ts - 120.0))
            pts = self.db.query_telemetry_window(did, start_ts - 5.0, end_ts + 5.0) if did else []
            if not pts and did and self.demo_fleet.is_demo_device(did):
                pts = self.demo_fleet.build_timeseries(did, window="15m", max_points=24)
            evs = self.db.query_events_window(did, start_ts - 5.0, end_ts + 5.0) if did else []
            qc = iiot_analytics.build_qc_snapshot(order, pts, events_in_window=evs)

        pass_key = order.get("product_sn") or order["order_id"]
        has_tl = bool(order.get("has_timelapse")) and order["status"] == "completed"
        sanitized = {
            "order_id": order["order_id"],
            "product_sn": order.get("product_sn") or order["order_id"],
            "product_handle": order.get("product_handle") or iiot_analytics.format_product_handle(pass_key),
            "batch_no": order.get("batch_no") or "",
            "title": order["title"],
            "material": order["material"],
            "thickness_mm": order["thickness_mm"],
            "z_mode": order["z_mode"],
            "summary_text": order["summary_text"],
            "status": order["status"],
            "device_id": order.get("device_id") or "",
            "device_handle": order.get("device_handle") or iiot_analytics.format_device_handle(order.get("device_id") or ""),
            "dispatch_mode": order.get("dispatch_mode") or "manual",
            "dispatch_note": order.get("dispatch_note") or "",
            "preview_data_url": order.get("preview_data_url") or "",
            "has_timelapse": has_tl,
            "timelapse_url": f"/api/v1/public/passport/{quote(pass_key, safe='')}/timelapse" if has_tl else "",
            "created_at": order["created_at"],
            "started_at": order.get("started_at"),
            "finished_at": order.get("finished_at"),
            "updated_at": order["updated_at"],
            "qc_snapshot": qc,
            "supply_chain_trace": iiot_analytics.build_supply_chain_trace(order, qc),
        }
        return web.json_response({"ok": True, "passport": sanitized})

    async def handle_public_passport_timelapse(self, request: web.Request) -> web.StreamResponse:
        """免登录只读单件工艺追溯延时视频流（仅放行已完成且绑定合法 sn 的 MP4）。"""
        sn = str(request.match_info.get("sn") or "").strip()
        order = self._resolve_public_passport_order(sn)
        if not order or order["status"] != "completed":
            return web.json_response({"ok": False, "error": "该产品追溯视频尚未归档或不存在"}, status=404)
        tl_name = str(order.get("timelapse_path") or "").strip()
        if not tl_name:
            return web.json_response({"ok": False, "error": "本单件未附带延时追溯视频"}, status=404)
        fpath = self.timelapse_dir / Path(tl_name).name
        if not fpath.is_file():
            return web.json_response({"ok": False, "error": "延时视频文件不存在"}, status=404)
        return web.FileResponse(fpath, headers={"Content-Type": "video/mp4"})

    async def handle_iot_timeseries(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        req_did = request.query.get("device_id", "").strip()
        did = self._resolve_device_id(request, explicit=req_did)
        window = request.query.get("window", "15m").strip().lower()
        win_map = {"15m": 900.0, "1h": 3600.0, "6h": 21600.0, "24h": 86400.0, "7d": 7 * 86400.0}
        now = time.time()
        if request.query.get("since_ts"):
            try:
                since_ts = float(request.query["since_ts"])
            except ValueError:
                since_ts = now - 900.0
        else:
            since_ts = now - win_map.get(window, 900.0)
        try:
            max_pts = int(request.query.get("max_points", "180") or 180)
        except ValueError:
            max_pts = 180
        if did and self.demo_fleet.is_demo_device(did):
            points = self.demo_fleet.build_timeseries(did, window=window, max_points=max_pts)
        else:
            points = self.db.query_timeseries(did, since_ts, max_points=max_pts)

        # 提取当前生效阈值线供前端图表叠加虚线参考
        live_status = await self._fetch_live_status(did or None)
        active_drill_ts = self._get_active_fault_drill(did)
        if active_drill_ts is not None and active_drill_ts.get("fault_type") != "edge_link_drop" and did and self.demo_fleet.is_demo_device(did):
            points = list(points) + self._build_drill_synthetic_points(live_status, now)
            if len(points) > max_pts:
                points = points[-max_pts:]
        rcfg = live_status.get("rules_config") if isinstance(live_status.get("rules_config"), dict) else {}
        thresholds = {
            "temp_fan_on_c": float(rcfg.get("temp_fan_on_c", 42.0)),
            "temp_estop_c": float(rcfg.get("temp_estop_c", 55.0)),
            "rh_warn_pct": float(rcfg.get("rh_warn_pct", 70.0)),
            "motor_warn_ma": float(rcfg.get("motor_warn_ma", 650.0)),
        }
        return web.json_response(
            {
                "ok": True,
                "device_id": did,
                "window": window,
                "since_ts": since_ts,
                "count": len(points),
                "points": points,
                "thresholds": thresholds,
            }
        )

    async def handle_iot_mqtt_trace(self, request: web.Request) -> web.Response:
        return await self.handle_admin_mqtt_trace(request)

    # ==================== 云端固件仓库与远程 FOTA 接口 (M4) ====================

    def _public_origin_from_request(self, request: web.Request) -> str:
        proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "http").split(",")[0].strip()
        host = (request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or request.host or "").split(",")[0].strip()
        if not host:
            return ""
        return f"{proto}://{host}".rstrip("/")

    async def handle_admin_firmware_list(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        return web.json_response({"ok": True, "releases": self.db.list_firmware_releases(), "max_bytes": STM32_APP_MAX_BYTES})

    async def handle_admin_firmware_upload(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        ctype = (request.content_type or "").lower()
        version = ""
        notes = ""
        filename = "stm32.bin"
        raw: bytes = b""

        if "multipart" in ctype:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                pname = part.name or ""
                if pname == "file":
                    filename = Path(part.filename or "stm32.bin").name
                    buf = bytearray()
                    while True:
                        chunk = await part.read_chunk(65536)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if len(buf) > STM32_APP_MAX_BYTES + 1:
                            return web.json_response(
                                {"ok": False, "error": f"固件大小超过上限 {STM32_APP_MAX_BYTES} 字节（448 KB）"},
                                status=400,
                            )
                    raw = bytes(buf)
                elif pname == "version":
                    version = (await part.text()).strip()
                elif pname == "notes":
                    notes = (await part.text()).strip()
        elif "json" in ctype:
            try:
                body = await request.json()
            except Exception:
                return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
            version = str(body.get("version") or "").strip()
            notes = str(body.get("notes") or "").strip()
            filename = Path(str(body.get("filename") or "stm32.bin")).name
            b64 = str(body.get("data_b64") or "").strip()
            if not b64:
                return web.json_response({"ok": False, "error": "缺少固件二进制数据 (data_b64)"}, status=400)
            try:
                raw = base64.b64decode(b64, validate=True)
            except Exception:
                return web.json_response({"ok": False, "error": "data_b64 不是合法的 Base64 编码"}, status=400)
        else:
            return web.json_response({"ok": False, "error": "请使用 multipart/form-data 或 JSON 上传固件"}, status=400)

        if not version:
            return web.json_response({"ok": False, "error": "请填写固件版本号（例如 v3.0.1）"}, status=400)
        if len(version) > 48:
            return web.json_response({"ok": False, "error": "固件版本号不能超过 48 个字符"}, status=400)
        if self.db.get_firmware_release_by_version(version) is not None:
            return web.json_response({"ok": False, "error": f"固件版本 {version} 已存在，请使用新的版本号"}, status=409)

        try:
            validate_stm32_app_image(raw)
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)

        digest = hashlib.sha256(raw).hexdigest()
        safe_ver = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in version)[:32]
        stored_name = f"fw_{safe_ver}_{digest[:10]}_{secrets.token_hex(3)}.bin"
        target_path = self.firmware_dir / stored_name
        target_path.write_bytes(raw)
        try:
            rel = self.db.create_firmware_release(
                version=version,
                filename=filename,
                stored_name=stored_name,
                size_bytes=len(raw),
                sha256=digest,
                notes=notes,
                uploaded_by=admin["username"],
            )
        except Exception as exc:
            try:
                target_path.unlink(missing_ok=True)
            except OSError:
                pass
            return web.json_response({"ok": False, "error": f"固件入库失败：{exc}"}, status=409)

        self.db.append_log("INFO", admin["username"], f"上传 STM32 固件版本 {version} ({len(raw)} B, sha256={digest[:12]})")
        return web.json_response({"ok": True, "release": rel}, status=201)

    async def handle_admin_firmware_delete(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            fw_id = int(request.match_info["fw_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的固件 ID"}, status=400)
        if self.db.has_active_ota_for_firmware(fw_id):
            return web.json_response({"ok": False, "error": "该固件存在进行中的远程 FOTA 任务，暂不可删除"}, status=409)
        removed = self.db.delete_firmware_release(fw_id)
        if not removed:
            return web.json_response({"ok": False, "error": "固件版本不存在"}, status=404)
        try:
            (self.firmware_dir / Path(removed["stored_name"]).name).unlink(missing_ok=True)
        except OSError:
            pass
        self.db.append_log("WARN", admin["username"], f"删除固件版本 {removed['version']} (#{fw_id})")
        return web.json_response({"ok": True, "deleted": removed})

    async def handle_bridge_firmware_download(self, request: web.Request) -> web.StreamResponse:
        """仅持合法设备桥接令牌的 RDK 设备可下载固件，响应附带 SHA256 校验头。"""
        tok = None
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
        if not tok:
            tok = request.query.get("token", "").strip()
        expected = self._get_bridge_token()
        if not tok or not secrets.compare_digest(tok, expected):
            ip = self._client_ip(request)
            self.db.append_log("WARN", "rogue-device", f"非法设备下载固件被拒 401：{request.path}（来自 {ip}）")
            self.security_defense.record_event(
                category="illegal_access_401",
                http_status=401,
                source_ip=ip,
                actor="rogue-device",
                method="GET",
                path=request.path,
                attack_label="伪造令牌非法拉取 FOTA 固件包",
                defense_action="桥接令牌校验失败，返回 HTTP 401 拒绝下载",
            )
            return web.json_response({"ok": False, "error": "设备桥接令牌无效"}, status=401)
        try:
            fw_id = int(request.match_info["fw_id"])
        except ValueError:
            return web.json_response({"ok": False, "error": "无效的固件 ID"}, status=400)
        rel = self.db.get_firmware_release(fw_id)
        if not rel:
            return web.json_response({"ok": False, "error": "固件不存在"}, status=404)
        fpath = self.firmware_dir / Path(rel["stored_name"]).name
        if not fpath.is_file():
            return web.json_response({"ok": False, "error": "固件磁盘文件缺失"}, status=404)
        raw = fpath.read_bytes()
        return web.Response(
            body=raw,
            content_type="application/octet-stream",
            headers={
                "X-Firmware-SHA256": rel["sha256"],
                "X-Firmware-Version": rel["version"],
                "Content-Disposition": f'attachment; filename="{Path(rel["filename"]).name}"',
            },
        )

    async def handle_admin_ota_start(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        try:
            fw_id = int(body.get("firmware_id"))
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "error": "请选择要升级的固件版本"}, status=400)

        rel = self.db.get_firmware_release(fw_id)
        if not rel:
            return web.json_response({"ok": False, "error": "目标固件版本不存在"}, status=404)
        fpath = self.firmware_dir / Path(rel["stored_name"]).name
        if not fpath.is_file():
            return web.json_response({"ok": False, "error": "云端固件文件已丢失，请重新上传"}, status=500)
        disk_raw = fpath.read_bytes()
        if hashlib.sha256(disk_raw).hexdigest() != rel["sha256"] or len(disk_raw) != rel["size_bytes"]:
            return web.json_response({"ok": False, "error": "云端固件完整性校验失败，已中止升级"}, status=500)

        did = self._resolve_device_id(request, explicit=str(body.get("device_id") or ""))
        if did and self.demo_fleet.is_demo_device(did):
            return web.json_response({"ok": False, "error": "演示模拟机台不支持真实 FOTA 刷写，请切换至真实机台"}, status=409)
        if not did or not self._bridge_is_online(did):
            return web.json_response({"ok": False, "error": "目标设备未在线，无法下发远程 FOTA"}, status=503)
        if self.db.has_active_ota_task(did):
            return web.json_response({"ok": False, "error": f"设备 {did} 已有正在进行的 FOTA 任务，请等待完成后再试"}, status=409)

        live_status = await self._fetch_live_status(did)
        dev_obj = live_status.get("device") if isinstance(live_status.get("device"), dict) else {}
        prev_fw = str((dev_obj.get("info") or {}).get("FW") or "").strip()
        if not prev_fw:
            db_dev = self.db.get_device(did)
            prev_fw = (db_dev or {}).get("fw_version", "")

        fota_safety = self._evaluate_fota_safety(live_status, device_id=did)
        # 仅在云端权威态阻断（演示机台/离线/云端故障演练锁机/进行中 FOTA）时由云端直接短路拒绝；
        # 实时打印/激光/维护锁/运动态统一交由 RDK 边缘端 `ota_upgrade` RPC 同步做零延迟实时前置校验，
        # 避免刚打印结束或刚解除维护锁时因 MQTT 周期上报缓存存在 0.4~1s 延迟而误拦截。
        if not fota_safety["can_upgrade"] and fota_safety.get("code") in ("demo_device", "offline", "fault_lock", "fota_active"):
            err_msg = str(fota_safety["reason"] or "设备当前非空闲安全态，禁止远程 FOTA")
            rej_code = int(fota_safety.get("status") or 409)
            task = self.db.create_ota_task(
                device_id=did,
                firmware_id=rel["id"],
                version=rel["version"],
                sha256=rel["sha256"],
                size_bytes=rel["size_bytes"],
                prev_fw_version=prev_fw,
                initiated_by=admin["username"],
                message=err_msg,
            )
            task = self.db.update_ota_task(task["task_id"], status="rejected", message=err_msg, finished=True) or task
            self.db.append_log("WARN", admin["username"], f"远程 FOTA 被云端前置拦截 ({did}, {rel['version']})：{err_msg}")
            return web.json_response({"ok": False, "error": err_msg, "task": task}, status=rej_code)

        task = self.db.create_ota_task(
            device_id=did,
            firmware_id=rel["id"],
            version=rel["version"],
            sha256=rel["sha256"],
            size_bytes=rel["size_bytes"],
            prev_fw_version=prev_fw,
            initiated_by=admin["username"],
            message="正在通过 MQTT 下发远程 FOTA 指令并执行边缘安全检查…",
        )

        # 严禁在 MQTT 报文中携带 bridge_token！RDK 下载时将用本地持久化的 bridge_token 附加 Bearer 认证头
        url_path = f"/api/v1/bridge/firmware/{rel['id']}"
        origin = str(body.get("download_base_url") or "").strip().rstrip("/") or self._public_origin_from_request(request)
        download_url = f"{origin}{url_path}" if origin else url_path
        rpc_payload = {
            "task_id": task["task_id"],
            "firmware_id": rel["id"],
            "version": rel["version"],
            "url": download_url,
            "url_path": url_path,
            "sha256": rel["sha256"],
            "size": rel["size_bytes"],
        }

        rpc_res = await self._bridge_rpc("ota_upgrade", rpc_payload, timeout_s=20.0, device_id=did)
        if not rpc_res or not rpc_res.get("ok"):
            err_msg = (rpc_res or {}).get("error") or "设备拒绝远程 FOTA 请求"
            status_code = int((rpc_res or {}).get("_status", 409))
            task = self.db.update_ota_task(task["task_id"], status="rejected", message=err_msg, finished=True) or task
            self.db.append_log("WARN", admin["username"], f"远程 FOTA 被设备拦截 ({did}, {rel['version']})：{err_msg}")
            return web.json_response({"ok": False, "error": err_msg, "task": task}, status=status_code)

        rdata = rpc_res.get("data") if isinstance(rpc_res.get("data"), dict) else {}
        init_status = str(rdata.get("status") or "downloading").lower()
        init_msg = str(rdata.get("message") or "设备已通过安全检查，正在下载并校验固件…")
        task = self.db.update_ota_task(task["task_id"], status=init_status, progress=5, message=init_msg) or task
        self.db.append_log("INFO", admin["username"], f"发起远程 FOTA：{did} -> {rel['version']} ({task['task_id']})")
        return web.json_response({"ok": True, "task": task})

    async def handle_admin_ota_tasks(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        did = request.query.get("device_id", "").strip() or None
        try:
            limit = int(request.query.get("limit", "40") or 40)
        except ValueError:
            limit = 40
        return web.json_response({"ok": True, "tasks": self.db.list_ota_tasks(device_id=did, limit=limit)})

    # ==================== 端侧视觉 AI 安全哨兵与安全演练接口 (M5) ====================

    async def handle_admin_vision_status(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        did = self._resolve_device_id(request)
        st = await self._fetch_live_status(did or None)
        return web.json_response(
            {
                "ok": True,
                "device_id": did or st.get("device_id", ""),
                "online": self._bridge_is_online(did or None),
                "vision_state": st.get("vision_state") or {"enabled": False},
                "vision_config": st.get("vision_config") or {},
            }
        )

    async def handle_admin_vision_config(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "配置必须是 JSON 对象"}, status=400)
        did = self._resolve_device_id(request, explicit=str(body.get("device_id") or ""))
        patch = {k: v for k, v in body.items() if k != "device_id"}
        if did and self.mqtt_hub is not None:
            shadow = self.mqtt_hub.publish_shadow_desired(did, {"vision": patch}, merge=True)
            self.db.append_log("INFO", admin["username"], f"更新端侧 AI 视觉哨兵配置 ({did})")
            return web.json_response({"ok": True, "device_id": did, "shadow": shadow})
        if did and self._bridge_is_online(did):
            res = await self._bridge_rpc("vision_config", patch, timeout_s=10.0, device_id=did)
            if not res or not res.get("ok"):
                return web.json_response({"ok": False, "error": (res or {}).get("error") or "更新视觉配置失败"}, status=400)
            return web.json_response(res.get("data") or {"ok": True})
        return web.json_response({"ok": False, "error": "目标设备未在线，无法更新端侧视觉配置"}, status=503)

    async def handle_admin_vision_test_frame(self, request: web.Request) -> web.Response:
        """竞赛现场零风险安全演示接口：将预置或自定义测试帧注入 RDK 真实视觉安全流水线。"""
        admin = self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        did = self._resolve_device_id(request, explicit=str(body.get("device_id") or ""))
        scenario = str(body.get("scenario") or "flame_drill").strip().lower()
        # 实时火灾检测已停用，仅保留零风险演练模式（强制 drill_only=True，绝不触发真机物理急停）
        drill_only = True
        image_b64 = body.get("image_b64")
        if not did or not self._bridge_is_online(did):
            return web.json_response({"ok": False, "error": "目标 RDK 设备未在线，无法执行端侧视觉演练"}, status=503)

        rpc_payload = {"scenario": scenario, "drill_only": drill_only}
        if isinstance(image_b64, str) and image_b64:
            rpc_payload["image_b64"] = image_b64
        rpc_res = await self._bridge_rpc("vision_test_frame", rpc_payload, timeout_s=15.0, device_id=did)
        if not rpc_res or not rpc_res.get("ok"):
            return web.json_response(
                {"ok": False, "error": (rpc_res or {}).get("error") or "端侧视觉演练执行失败"},
                status=int((rpc_res or {}).get("_status", 400)),
            )
        result = rpc_res.get("data") or {}
        self.db.append_log(
            "INFO",
            admin["username"],
            f"触发端侧 AI 视觉安全演练 ({did}, {scenario}, drill_only={drill_only}) -> {result.get('summary', '完成')}",
        )
        return web.json_response({"ok": True, "device_id": did, "result": result})

    # ==================== RDK X5 主动反向桥接 WSS 通道（按需视频流 + 兼容控制） ====================

    async def handle_bridge_ws(self, request: web.Request) -> web.StreamResponse:
        tok = None
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
        if not tok:
            tok = request.query.get("token", "").strip()
        expected = self._get_bridge_token()
        if not tok or not secrets.compare_digest(tok, expected):
            ip = self._client_ip(request)
            self.db.append_log("WARN", "rogue-gateway", f"非法设备接入桥接被拒 401：{request.path}（来自 {ip}）")
            self.security_defense.record_event(
                category="illegal_access_401",
                http_status=401,
                source_ip=ip,
                actor="rogue-gateway",
                method="GET",
                path=request.path,
                attack_label="伪造边缘网关令牌非法接入工控桥接通道",
                defense_action="桥接恒定时间鉴权拒绝，返回 HTTP 401 切断连接",
            )
            return web.json_response({"ok": False, "error": "设备桥接令牌无效"}, status=401)

        # 经 Cloudflare Tunnel 代理时关闭 RFC6455 heartbeat，改用应用层 ping/pong + send_lock 保活
        ws = web.WebSocketResponse(heartbeat=None, max_msg_size=MAX_UPLOAD_BYTES)
        await ws.prepare(request)

        explicit_did = request.query.get("device_id", "").strip()
        did = explicit_did or "rdk-x5"
        sess: dict[str, Any] = {
            "device_id": did,
            "ws": ws,
            "send_lock": asyncio.Lock(),
            "last_seen": time.monotonic(),
            "meta": {
                "device_id": did,
                "lan_ip": request.headers.get("CF-Connecting-IP") or request.remote or "",
                "lan_port": 8090,
                "connected_at": time.time(),
            },
            "status": None,
            "camera_viewers": {},
            "mjpeg_waiters": set(),
            "camera_frames": {},
            "camera_seq": 0,
            "camera_event": asyncio.Event(),
            "h264_viewers": {},
            "h264_init": {},
            "h264_gop": {},
            "h264_active_mode": None,
            "h264_demand_mode": None,
            "capabilities": {},
            "camera_idle_task": None,
        }

        old_sess = self._bridge_sessions.get(did)
        if old_sess is not None:
            sess["camera_viewers"] = dict(old_sess.get("camera_viewers") or {})
            sess["mjpeg_waiters"] = set(old_sess.get("mjpeg_waiters") or ())
            sess["h264_viewers"] = dict(old_sess.get("h264_viewers") or {})
            if old_sess.get("ws") is not None and not old_sess["ws"].closed and old_sess["ws"] is not ws:
                try:
                    await old_sess["ws"].close()
                except Exception:
                    pass
        self._bridge_sessions[did] = sess
        self._bridge_ws = ws
        self._bridge_meta = sess["meta"]
        self._bridge_last_seen = sess["last_seen"]
        if explicit_did:
            self.db.upsert_device(did, name=did, lan_ip=sess["meta"]["lan_ip"], protocol=self._device_protocol(did), online=True)
            self.db.append_log("INFO", "rdk-bridge", f"RDK 实机已主动接入云端 ({did})")
        await self._send_camera_demand(sess)

        try:
            async for msg in ws:
                now_m = time.monotonic()
                sess["last_seen"] = now_m
                self._bridge_last_seen = now_m
                if msg.type == WSMsgType.TEXT:
                    try:
                        pkt = json.loads(msg.data)
                    except ValueError:
                        continue
                    ptype = pkt.get("type")
                    if ptype == "hello":
                        new_did = str(pkt.get("device_id") or did).strip() or did
                        if new_did != did:
                            self._bridge_sessions.pop(did, None)
                            did = new_did
                            sess["device_id"] = did
                            self._bridge_sessions[did] = sess
                        sess["meta"].update(
                            {
                                "device_id": did,
                                "lan_ip": str(pkt.get("lan_ip") or sess["meta"].get("lan_ip") or ""),
                                "lan_port": int(pkt.get("lan_port") or 8090),
                            }
                        )
                        self._bridge_meta = sess["meta"]
                        self.db.upsert_device(did, name=did, lan_ip=sess["meta"]["lan_ip"], protocol=self._device_protocol(did), online=True)
                        if isinstance(pkt.get("capabilities"), dict):
                            sess["capabilities"] = dict(pkt["capabilities"])
                        viewers = sess["camera_viewers"]
                        h264_v = sess["h264_viewers"]
                        all_modes = list(viewers.values()) + [str(v.get("mode") or "live") for v in h264_v.values()]
                        await self._bridge_ws_send_json(
                            sess,
                            {
                                "type": "welcome",
                                "ok": True,
                                "camera_demand": (len(viewers) + len(h264_v)) > 0,
                                "camera_mode": "hd" if any(m == "hd" for m in all_modes) else "live",
                                "want_h264": len(h264_v) > 0,
                                "want_mjpeg": len(viewers) > 0,
                            },
                        )
                    elif ptype == "status" and isinstance(pkt.get("data"), dict):
                        sess["status"] = pkt["data"]
                        self._bridge_status = pkt["data"]
                        self.record_telemetry_sample(did, pkt["data"])
                    elif ptype == "event" and isinstance(pkt.get("data"), dict):
                        self._spawn_bg(self._ingest_device_event(did, pkt["data"]))
                    elif ptype == "rpc_resp":
                        rid = str(pkt.get("id") or "")
                        fut = self._bridge_rpcs.get(rid)
                        if fut is not None and not fut.done():
                            fut.set_result(pkt)
                    elif ptype == "ping":
                        await self._bridge_ws_send_json(sess, {"type": "pong", "ts": time.time()})
                elif msg.type == WSMsgType.BINARY and len(msg.data) > 1:
                    frame_type = msg.data[0]
                    if frame_type in (0, 1):
                        mode = "hd" if frame_type == 1 else "live"
                        jpeg = bytes(msg.data[1:])
                        sess["camera_seq"] += 1
                        sess["camera_frames"][mode] = (jpeg, sess["camera_seq"], time.monotonic())
                        sess["camera_event"].set()
                        for w_ev in list(sess.get("mjpeg_waiters") or ()):
                            w_ev.set()
                    elif frame_type == 2 and len(msg.data) > 4:
                        # 0x02: H.264 fMP4 Init Segment [0x02][mode][codec_len][codec_ascii][ftyp+moov]
                        mode = "hd" if msg.data[1] == 1 else "live"
                        clen = msg.data[2]
                        if 3 + clen < len(msg.data):
                            codec_str = bytes(msg.data[3:3 + clen]).decode("ascii", errors="ignore") or "avc1.42C01F"
                            init_bytes = bytes(msg.data[3 + clen:])
                            sess["h264_active_mode"] = mode
                            sess["h264_init"] = {mode: (codec_str, init_bytes, time.monotonic())}
                            sess["h264_gop"] = {mode: []}
                            for vinfo in list((sess.get("h264_viewers") or {}).values()):
                                # RDK 发 hd 时全员兼容接收；发 live 时仅给 live 观众（避免干扰正在等 hd 的观众）
                                if mode != "hd" and vinfo.get("mode") == "hd":
                                    continue
                                # 若需求已切为 live 而途中飘来旧 hd init，跳过只等 live 的新观众
                                if mode == "hd" and sess.get("h264_demand_mode") == "live" and vinfo.get("mode") == "live":
                                    continue
                                vinfo["active_mode"] = mode
                                vq = vinfo["queue"]
                                while vq.full():
                                    try:
                                        vq.get_nowait()
                                    except asyncio.QueueEmpty:
                                        break
                                try:
                                    vq.put_nowait(("init", codec_str, init_bytes))
                                except asyncio.QueueFull:
                                    pass
                    elif frame_type == 3 and len(msg.data) > 3:
                        # 0x03: H.264 fMP4 Media Fragment [0x03][mode][flags(bit0=keyframe)][moof+mdat]
                        mode = "hd" if msg.data[1] == 1 else "live"
                        is_kf = bool(msg.data[2] & 1)
                        frag_bytes = bytes(msg.data[3:])
                        if sess.get("h264_active_mode") == mode:
                            gop = sess["h264_gop"].setdefault(mode, [])
                            if is_kf:
                                gop.clear()
                                gop.append((frag_bytes, True))
                            elif len(gop) < 45:
                                gop.append((frag_bytes, False))
                        for vinfo in list((sess.get("h264_viewers") or {}).values()):
                            # 严格保证仅向已接收同一模式 init 的观众下发分片，绝不跨分辨率污染 MSE
                            if vinfo.get("active_mode") != mode:
                                continue
                            vq = vinfo["queue"]
                            if vq.full():
                                if not is_kf:
                                    continue
                                try:
                                    vq.get_nowait()
                                except asyncio.QueueEmpty:
                                    pass
                            try:
                                vq.put_nowait(("frag", is_kf, frag_bytes))
                            except asyncio.QueueFull:
                                pass
        finally:
            if sess.get("camera_idle_task") is not None:
                sess["camera_idle_task"].cancel()
            if self._bridge_sessions.get(did) is sess:
                self._bridge_sessions.pop(did, None)
                if not self._mqtt_is_online(did):
                    self.db.mark_device_offline(did)
            if self._bridge_ws is ws:
                self._bridge_ws = None
                self._bridge_status = None
                for rid, fut in list(self._bridge_rpcs.items()):
                    if not fut.done():
                        fut.set_result({"ok": False, "error": "RDK 桥接连接已断开", "_status": 503})
            self.db.append_log("WARN", "rdk-bridge", f"RDK 实机 WSS 视频桥接已断开 ({did})")
            self._spawn_bg(self._broadcast_status_once())
        return ws

    # ==================== 打印订单与管理员审核 ====================

    async def handle_orders_list(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        status_filter = request.query.get("status", "all")
        if user["role"] == "admin":
            orders = self.db.list_orders(status=status_filter)
            pending_cnt = self.db.count_pending_orders()
        else:
            orders = self.db.list_orders(username=user["username"], status=status_filter)
            pending_cnt = sum(1 for o in orders if o.get("status") == "pending")
        return web.json_response({"ok": True, "orders": orders, "pending_count": pending_cnt})

    async def handle_order_detail(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        oid = request.match_info["order_id"]
        order = self.db.get_order(oid, include_project=True)
        if not order:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        if user["role"] != "admin" and order["username"] != user["username"]:
            return web.json_response({"ok": False, "error": "无权查看他人订单"}, status=403)
        return web.json_response({"ok": True, "order": order})

    async def handle_order_create(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "订单数据必须是合法 JSON"}, status=400)

        title = str(body.get("title") or body.get("name") or "未命名打印订单").strip()
        material = str(body.get("material") or "3mm 椴木板").strip()
        thickness = _clamp(float(body.get("thickness_mm", 3.0)), 0.0, 56.0)
        z_mode = str(body.get("z_mode") or "manual_thickness")
        notes = str(body.get("notes") or "")
        preview_url = str(body.get("preview_data_url") or "")
        if preview_url and not preview_url.startswith("data:image/"):
            preview_url = ""
        project = body.get("project") if isinstance(body.get("project"), dict) else {}
        objects = project.get("objects") if isinstance(project.get("objects"), list) else []
        obj_cnt = int(body.get("object_count") or len(objects))
        summary = str(body.get("summary_text") or f"{obj_cnt} 个对象 · {material} ({thickness:.1f}mm)")

        mtjob_b64 = str(body.get("mtjob_b64") or "").strip()
        mtjob_raw: bytes | None = None
        mtjob_filename = Path(str(body.get("mtjob_filename") or body.get("attachment_name") or f"{title}.mtjob")).name
        if not mtjob_filename.lower().endswith(".mtjob"):
            mtjob_filename = f"{mtjob_filename}.mtjob"
        if mtjob_b64:
            try:
                mtjob_raw = base64.b64decode(mtjob_b64, validate=True)
            except Exception:
                return web.json_response({"ok": False, "error": "导入的 .mtjob 数据编码无效"}, status=400)
            if not mtjob_raw or len(mtjob_raw) > MAX_UPLOAD_BYTES:
                return web.json_response({"ok": False, "error": ".mtjob 文件为空或超过 25 MB 限制"}, status=400)

        if mtjob_raw is None and obj_cnt <= 0 and not body.get("attachment_name"):
            return web.json_response({"ok": False, "error": "请先在画布排版、添加对象或导入 .mtjob 切片文件再下单"}, status=400)

        dispatch_mode = str(body.get("dispatch_mode") or "manual").strip().lower()
        dispatch_note = ""
        explicit_did = str(body.get("device_id") or request.query.get("device_id") or "").strip()
        if dispatch_mode == "auto":
            devs_resp = await self.handle_devices_list(request)
            devs_payload = json.loads(devs_resp.text or "{}")
            rec = iiot_analytics.recommend_dispatch_device(devs_payload.get("devices") or [])
            if not rec.get("ok"):
                return web.json_response({"ok": False, "error": rec.get("reason") or "当前无可用健康工位"}, status=409)
            target_did = str(rec["recommended_device_id"])
            dispatch_note = str(rec.get("reason") or "APS-Lite 自动寻优派单")
        else:
            target_did = explicit_did or self._resolve_device_id()

        demo_prof = self.demo_fleet.get_profile(target_did)
        active_drill = self._get_active_fault_drill(target_did)
        if active_drill is not None and dispatch_mode != "auto":
            return web.json_response(
                {"ok": False, "error": f"机台 {target_did} 当前处于【故障演练·{active_drill['short_label']}】隔离状态，暂无法接单，请改用 APS 自动排产或选择其他健康工位"},
                status=409,
            )
        if demo_prof is not None and not demo_prof.get("orderable", True):
            return web.json_response(
                {"ok": False, "error": demo_prof.get("order_block_reason") or "所选机台当前不可下单"},
                status=409,
            )
        if explicit_did and dispatch_mode != "auto" and demo_prof is None and self.db.get_device(explicit_did) is not None and not self._bridge_is_online(explicit_did):
            return web.json_response(
                {"ok": False, "error": f"机台 {explicit_did} 当前已【离线】，暂无法接单，请选择其他正常在线机台"},
                status=409,
            )

        attachment_name = str(body.get("attachment_name") or "")
        if mtjob_raw is not None:
            loop = asyncio.get_running_loop()
            reg_poly = self._get_live_region_polygon(target_did or None) if demo_prof is None else None
            mtjob_ov = body.get("mtjob_overrides") if isinstance(body.get("mtjob_overrides"), dict) else None
            try:
                if mtjob_ov:
                    mtjob_raw, ins = await loop.run_in_executor(
                        None,
                        lambda: web_slicer.repack_mtjob_bytes(
                            mtjob_raw,
                            mtjob_ov,
                            filename=mtjob_filename,
                            region_polygon=reg_poly,
                            render_previews=True,
                        ),
                    )
                    if ins.get("burn_preview_data_url"):
                        preview_url = str(ins["burn_preview_data_url"])
                else:
                    ins = await loop.run_in_executor(
                        None,
                        lambda: web_slicer.inspect_mtjob_bytes(
                            mtjob_raw,
                            filename=mtjob_filename,
                            region_polygon=reg_poly,
                            render_previews=not bool(preview_url),
                        ),
                    )
            except Exception as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=422)
            ins_meta = ins["meta"]
            if not ins_meta.get("validation_ok"):
                return web.json_response(
                    {"ok": False, "error": f"切片文件未通过安全围栏校验：{ins_meta.get('validation_summary') or '存在越界轨迹'}"},
                    status=422,
                )
            orders_dir = self.uploads_dir / "orders"
            orders_dir.mkdir(parents=True, exist_ok=True)
            stored_file = f"order_{int(time.time())}_{secrets.token_hex(6)}.mtjob"
            (orders_dir / stored_file).write_bytes(mtjob_raw)
            if not preview_url and ins.get("burn_preview_data_url"):
                preview_url = str(ins["burn_preview_data_url"])
            if not body.get("material"):
                material = str(ins_meta.get("material") or material)
            if "thickness_mm" not in body:
                thickness = _clamp(float(ins_meta.get("thickness_mm", thickness)), 0.0, 56.0)
            if not body.get("z_mode"):
                z_mode = str(ins_meta.get("z_mode") or z_mode)
            obj_cnt = max(1, obj_cnt)
            attachment_name = mtjob_filename
            b = ins_meta.get("bounds") or {}
            dim_part = f"{b.get('width_mm', 0):.1f}×{b.get('height_mm', 0):.1f}mm" if b.get("width_mm") else ""
            if not body.get("summary_text"):
                summary = (
                    f"[导入切片] {mtjob_filename} · 光栅 {ins_meta.get('total_raster_rows', 0)} 行 / "
                    f"矢量 {ins_meta.get('total_segments', 0)} 段"
                    + (f" · {dim_part}" if dim_part else "")
                    + f" · 约 {ins_meta.get('est_seconds', 0):.0f}s"
                )
            project = {
                "kind": "mtjob_package",
                "mtjob_stored_file": stored_file,
                "mtjob_filename": mtjob_filename,
                "timelapse_enabled": bool(project.get("timelapse_enabled", body.get("timelapse_enabled", False))),
                "timelapse_interval_s": int(project.get("timelapse_interval_s", body.get("timelapse_interval_s", 5)) or 5),
                "slice_meta": ins_meta,
                "summary": {
                    "rasterCount": int(ins_meta.get("total_raster_rows", 0)),
                    "vectorCount": int(ins_meta.get("total_segments", 0)),
                },
            }

        order = self.db.create_order(
            username=user["username"],
            title=title,
            material=material,
            thickness_mm=thickness,
            z_mode=z_mode,
            notes=notes,
            object_count=obj_cnt,
            summary_text=summary,
            preview_data_url=preview_url,
            project_json=json.dumps(project, ensure_ascii=False),
            attachment_name=attachment_name,
            device_id=target_did,
            product_sn=str(body.get("product_sn") or project.get("product_sn") or ""),
            batch_no=str(body.get("batch_no") or project.get("batch_no") or ""),
            dispatch_mode=dispatch_mode,
            dispatch_note=dispatch_note,
        )
        self.db.append_log("INFO", user["username"], f"提交打印订单 {order['order_id']}：{order['title']}（待管理员审核）")
        self._spawn_bg(
            self._record_and_notify_event(
                device_id=target_did,
                severity="info",
                event_type="order_created",
                title=f"新打印订单待审核：{order['title']}",
                detail=f"提交人：{user['username']} · {order['summary_text']}",
                category="order",
                cooldown_key=f"order:{order['order_id']}",
            )
        )
        return web.json_response({"ok": True, "order": order}, status=201)

    async def handle_order_cancel(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        oid = request.match_info["order_id"]
        order = self.db.get_order(oid, include_project=False)
        if not order:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        if user["role"] != "admin" and order["username"] != user["username"]:
            return web.json_response({"ok": False, "error": "无权撤回他人订单"}, status=403)
        if order["status"] != "pending":
            return web.json_response({"ok": False, "error": "仅待审核状态的订单允许撤回"}, status=409)
        updated = self.db.update_order_status(oid, status="cancelled", review_note="用户已撤回")
        self.db.append_log("INFO", user["username"], f"撤回订单 {oid}")
        return web.json_response({"ok": True, "order": updated})

    async def handle_order_approve(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        oid = request.match_info["order_id"]
        order = self.db.get_order(oid, include_project=True)
        if not order:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        if order["status"] not in ("pending", "rejected"):
            return web.json_response({"ok": False, "error": f"当前状态 ({order['status']}) 不可重复批准"}, status=409)
        try:
            body = await request.json()
        except Exception:
            body = {}
        auto_start = bool(body.get("auto_start", True))
        review_note = str(body.get("review_note") or "审核通过").strip()

        proj = order.get("project") or {}
        summary = proj.get("summary") or {}
        job_name = f"[{order['username']}] {order['title']}"
        target_did = self._resolve_device_id(request, explicit=str(body.get("device_id") or order.get("device_id") or ""))
        reassigned = bool(body.get("device_id") and str(body.get("device_id")).strip() != str(order.get("device_id") or "").strip())
        active_drill_app = self._get_active_fault_drill(target_did)
        if active_drill_app is not None:
            return web.json_response(
                {"ok": False, "error": f"目标机台 {target_did} 处于【故障演练·{active_drill_app['short_label']}】异常隔离状态，系统已安全锁止派单，请先排障恢复或改派健康工位"},
                status=409,
            )
        demo_prof = self.demo_fleet.get_profile(target_did)
        if demo_prof is not None:
            if not demo_prof.get("orderable", True):
                return web.json_response(
                    {"ok": False, "error": demo_prof.get("order_block_reason") or "目标机台异常待维修或已离线，无法派单"},
                    status=409,
                )
            job_res = self.demo_fleet.enqueue_simulated_job(
                target_did,
                name=job_name,
                order_id=oid,
                auto_start=auto_start,
            )
        elif self._bridge_is_online(target_did or None):
            loop = asyncio.get_running_loop()
            reg_poly = self._get_live_region_polygon(target_did or None)
            if proj.get("kind") == "mtjob_package" and proj.get("mtjob_stored_file"):
                stored_name = Path(str(proj["mtjob_stored_file"])).name
                stored_path = self.uploads_dir / "orders" / stored_name
                if not stored_path.is_file():
                    return web.json_response({"ok": False, "error": "该订单关联的 .mtjob 切片文件已丢失，无法派发"}, status=404)
                mtjob_bytes = stored_path.read_bytes()
                try:
                    ins_res = await loop.run_in_executor(
                        None,
                        lambda: web_slicer.inspect_mtjob_bytes(
                            mtjob_bytes,
                            filename=str(proj.get("mtjob_filename") or stored_name),
                            region_polygon=reg_poly,
                            render_previews=False,
                        ),
                    )
                except Exception as exc:
                    return web.json_response({"ok": False, "error": f".mtjob 切片校验失败：{exc}"}, status=422)
                full_meta = ins_res["meta"]
                if not full_meta.get("validation_ok"):
                    return web.json_response(
                        {"ok": False, "error": f"目标机台安全围栏拦截：{full_meta.get('validation_summary') or '存在越界轨迹'}"},
                        status=422,
                    )
            else:
                try:
                    mtjob_bytes, full_meta = await loop.run_in_executor(
                        None,
                        lambda: web_slicer.slice_web_project_to_mtjob(
                            proj,
                            name=job_name,
                            material=order["material"],
                            thickness_mm=float(order["thickness_mm"]),
                            z_mode=str(order["z_mode"]),
                            region_polygon=reg_poly,
                            timelapse_enabled=bool(proj.get("timelapse_enabled", False)),
                            timelapse_interval_s=int(proj.get("timelapse_interval_s", 5)),
                        ),
                    )
                except Exception as exc:
                    return web.json_response({"ok": False, "error": f"云端切片校验失败：{exc}"}, status=422)

            rpc_res = await self._bridge_rpc(
                "job_upload_b64",
                {
                    "data_b64": base64.b64encode(mtjob_bytes).decode("ascii"),
                    "auto_start": auto_start,
                    "order_id": oid,
                    "timelapse_enabled": bool(proj.get("timelapse_enabled", False)),
                    "timelapse_interval_s": int(proj.get("timelapse_interval_s", 5)),
                },
                timeout_s=30.0,
                device_id=target_did or None,
            )
            if not rpc_res or not rpc_res.get("ok"):
                return web.json_response(
                    {"ok": False, "error": (rpc_res or {}).get("error") or "RDK 实机入队失败"},
                    status=int((rpc_res or {}).get("_status", 422)),
                )
            job_res = rpc_res.get("data") or {"ok": True, "job_id": "", "auto_started": False, "auto_reason": "未返回启动状态"}
            job_res.setdefault("auto_started", False)
            job_res.setdefault("auto_reason", "")
            job_res["slice_meta"] = {
                "total_raster_rows": full_meta.get("total_raster_rows", 0),
                "total_segments": full_meta.get("total_segments", 0),
                "scan_axis": full_meta.get("scan_axis") or (full_meta.get("raster_cfg") or {}).get("scan_axis", ""),
            }
        else:
            if target_did and self._is_known_real_device(target_did):
                return web.json_response(
                    {"ok": False, "error": f"真实机台 {target_did} 当前已离线，无法派发打印任务"},
                    status=503,
                )
            up_res = await self._upstream_json(
                "POST",
                "/api/v1/jobs",
                {**proj, "name": job_name, "auto_start": auto_start},
                timeout_s=5.0,
            )
            if up_res is not None and up_res.get("ok"):
                job_res = up_res
            else:
                job_res = self.vdev.enqueue_job(
                    name=job_name,
                    raster_rows=int(summary.get("rasterCount", 0) or 0),
                    vector_segs=int(summary.get("vectorCount", 0) or 0),
                    auto_start=auto_start,
                    order_id=oid,
                )
        if reassigned:
            self.db.update_order_device(oid, target_did, dispatch_note=f"管理员改派至工位 {target_did}")
        new_status = "printing" if job_res.get("auto_started") else "approved"
        updated = self.db.update_order_status(
            oid,
            status=new_status,
            reviewed_by=admin["username"],
            review_note=review_note,
            job_id=job_res.get("job_id", ""),
        )
        auto_reason = str(job_res.get("auto_reason") or "").strip()
        reason_suffix = f"（未立即启动原因：{auto_reason}）" if (auto_start and not job_res.get("auto_started") and auto_reason) else ""
        self.db.append_log(
            "WARN" if reason_suffix else "INFO",
            admin["username"],
            f"审核通过订单 {oid}（用户 {order['username']}）-> {'已开始打印' if job_res.get('auto_started') else '已入队'}{reason_suffix}",
        )
        self._spawn_bg(
            self._record_and_notify_event(
                device_id=target_did,
                severity="info",
                event_type="order_approved",
                title=f"订单审核通过：{order['title']}",
                detail=f"审核人：{admin['username']} · 用户：{order['username']} · {'已自动开始打印' if job_res.get('auto_started') else '已进入打印队列'}",
                category="order",
                cooldown_key=f"order_ok:{oid}",
            )
        )
        return web.json_response({"ok": True, "order": updated, "job": job_res})

    async def handle_order_reject(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        oid = request.match_info["order_id"]
        order = self.db.get_order(oid, include_project=False)
        if not order:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        if order["status"] != "pending":
            return web.json_response({"ok": False, "error": "仅待审核订单可驳回"}, status=409)
        try:
            body = await request.json()
        except Exception:
            body = {}
        reason = str(body.get("review_note") or "参数或排版不符合安全要求，请调整后重新提交").strip()
        updated = self.db.update_order_status(
            oid,
            status="rejected",
            reviewed_by=admin["username"],
            review_note=reason,
        )
        self.db.append_log("WARN", admin["username"], f"驳回订单 {oid}（用户 {order['username']}）：{reason}")
        self._spawn_bg(
            self._record_and_notify_event(
                device_id=str(order.get("device_id") or ""),
                severity="warn",
                event_type="order_rejected",
                title=f"订单已驳回：{order['title']}",
                detail=f"审核人：{admin['username']} · 原因：{reason}",
                category="order",
                cooldown_key=f"order_rej:{oid}",
            )
        )
        return web.json_response({"ok": True, "order": updated})

    async def handle_order_delete(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        oid = request.match_info["order_id"]
        ok = self.db.delete_order(oid)
        if not ok:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        self.db.append_log("INFO", admin["username"], f"删除订单记录 {oid}")
        return web.json_response({"ok": True, "order_id": oid})

    # ==================== 加工延时摄影 MP4 自动回传与云画廊 (M6) ====================

    async def handle_bridge_timelapse_upload(self, request: web.Request) -> web.Response:
        """供 RDK X5 在合成延时摄影 MP4 后主动上传至云端画廊（严格校验桥接令牌、25MB 上限与 MP4 魔数）。"""
        tok = None
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
        if not tok:
            tok = request.query.get("token", "").strip()
        expected = self._get_bridge_token()
        if not tok or not secrets.compare_digest(tok, expected):
            ip = self._client_ip(request)
            self.db.append_log("WARN", "rogue-device", f"非法设备上传媒体被拒 401：{request.path}（来自 {ip}）")
            self.security_defense.record_event(
                category="illegal_access_401",
                http_status=401,
                source_ip=ip,
                actor="rogue-device",
                method="POST",
                path=request.path,
                attack_label="伪造设备令牌非法上传延时视频接口",
                defense_action="桥接令牌校验失败，返回 HTTP 401 拒收",
            )
            return web.json_response({"ok": False, "error": "设备桥接令牌无效"}, status=401)

        target_key = request.match_info["order_id"].strip()
        order = self.db.get_order(target_key, include_project=False)
        if order is None:
            order = self.db.get_order_by_job_id(target_key, include_project=False)
        if order is None:
            return web.json_response({"ok": False, "error": f"未找到匹配的订单或作业：{target_key}"}, status=404)

        buf = bytearray()
        async for chunk in request.content.iter_chunked(65536):
            buf.extend(chunk)
            if len(buf) > MAX_UPLOAD_BYTES:
                return web.json_response({"ok": False, "error": "延时摄影文件超过 25 MB 限制"}, status=413)
        raw = bytes(buf)
        if len(raw) < 16 or raw[4:8] != b"ftyp":
            return web.json_response({"ok": False, "error": "无效的 MP4 视频文件（缺少 ISO BMFF ftyp 头）"}, status=400)

        oid = order["order_id"]
        safe_oid = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in oid)[:48]
        fname = f"tl_{safe_oid}_{int(time.time())}.mp4"
        out_path = self.timelapse_dir / fname
        out_path.write_bytes(raw)

        # 清理该订单旧延时文件（如有）
        old_name = str(order.get("timelapse_path") or "").strip()
        if old_name and old_name != fname:
            try:
                (self.timelapse_dir / Path(old_name).name).unlink(missing_ok=True)
            except OSError:
                pass

        updated = self.db.update_order_timelapse(oid, fname, mark_completed_if_printing=True)
        self.db.append_log("INFO", "rdk-media", f"已接收订单 {oid} 延时摄影 MP4 ({len(raw) / 1024:.1f} KB)")
        return web.json_response(
            {
                "ok": True,
                "order_id": oid,
                "size_bytes": len(raw),
                "timelapse_url": f"/api/v1/orders/{oid}/timelapse",
                "order": updated,
            },
            status=201,
        )

    async def handle_order_timelapse_get(self, request: web.Request) -> web.StreamResponse:
        """订单延时摄影在线播放与下载（支持 Range 拖拽播放，严格校验订单归属防越权）。"""
        user = self._require_user(request)
        oid = request.match_info["order_id"].strip()
        order = self.db.get_order(oid, include_project=False)
        if not order:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        if user["role"] != "admin" and order["username"] != user["username"]:
            return web.json_response({"ok": False, "error": "无权观看他人订单的延时摄影视频"}, status=403)
        tl_name = str(order.get("timelapse_path") or "").strip()
        if not tl_name:
            return web.json_response({"ok": False, "error": "该订单尚未生成延时摄影视频"}, status=404)
        fpath = self.timelapse_dir / Path(tl_name).name
        if not fpath.is_file():
            return web.json_response({"ok": False, "error": "延时摄影视频文件不存在"}, status=404)
        headers = {"Content-Type": "video/mp4"}
        if request.query.get("download", "").lower() in ("1", "true", "yes"):
            headers["Content-Disposition"] = f'attachment; filename="{oid}_timelapse.mp4"'
        return web.FileResponse(fpath, headers=headers)

    # ==================== 管理员专属设备控制与配置接口（普通用户一律 403） ====================

    def _check_fault_drill_control_block(
        self,
        did: str | None,
        *,
        method: str,
        payload: dict[str, Any] | None = None,
    ) -> web.Response | None:
        """故障演练激活期间拦截远控：失联故障 503 隔离远控；其余 3 类故障 423 急停锁定电机与激光。"""
        drill = self._get_active_fault_drill(did)
        if drill is None:
            return None
        ftype = str(drill.get("fault_type") or "")
        if ftype == "edge_link_drop":
            return web.json_response(
                {"ok": False, "error": f"机台 {did} 当前处于【故障演练·网关失联】状态，远控通道已安全隔离，请先恢复链路"},
                status=503,
            )
        body = payload if isinstance(payload, dict) else {}
        if method == "jog":
            act = str(body.get("action") or "").lower()
            if act in ("estop", "stop", "release", "fan"):
                return None
            if act == "laser":
                try:
                    if int(body.get("permille", 0)) == 0:
                        return None
                except (TypeError, ValueError):
                    pass
        elif method == "cal_region_post":
            if str(body.get("action") or "").lower() == "aim_off":
                return None
        elif method == "job_action":
            if str(body.get("action") or "").lower() in ("abort", "cancel", "pause"):
                return None
        elif method == "raw_cmd":
            cmd = str(body.get("command") or "").strip().upper()
            if cmd in ("ESTOP", "STOP", "LASER=0", "AIM=OFF", "FAN=0", "FAN=1") or cmd.startswith("RGB="):
                return None
        self.security_defense.record_event(
            category="estop_lock_423",
            http_status=423,
            source_ip="internal-rpc",
            actor=str(did or "device"),
            method="POST",
            path=f"/api/v1/{method}",
            attack_label=f"故障急停锁定期间强行远程操控（{drill.get('short_label', ftype)}）",
            defense_action="急停安全硬联锁强制拦截，返回 HTTP 423 Locked 保护物理设备",
        )
        return web.json_response(
            {
                "ok": False,
                "error": f"机台 {did} 当前处于【故障演练急停锁定·{drill.get('short_label', ftype)}】状态，已锁定电机与激光，请先在管理员端故障演练台排除故障",
            },
            status=423,
        )

    async def _dispatch_admin_rpc(
        self,
        method: str,
        payload: dict[str, Any],
        up_method: str,
        up_path: str,
        fallback_fn,
        *,
        device_id: str | None = None,
    ):
        did = self._resolve_device_id(explicit=device_id)
        blocked_resp = self._check_fault_drill_control_block(did, method=method, payload=payload)
        if blocked_resp is not None:
            return blocked_resp
        if did and self.demo_fleet.is_demo_device(did):
            return web.json_response(
                {"ok": False, "error": f"机台 {did} 为演示模拟节点，远程硬件控制仅对真实机台开放"},
                status=409,
            )
        if self._bridge_is_online(did or None):
            rpc_res = await self._bridge_rpc(method, payload, device_id=did or None)
            if rpc_res is None:
                return web.json_response({"ok": False, "error": "RDK 设备已离线"}, status=503)
            if not rpc_res.get("ok"):
                return web.json_response({"ok": False, "error": rpc_res.get("error", "RDK 执行失败")}, status=int(rpc_res.get("_status", 400)))
            return web.json_response(rpc_res.get("data") or {"ok": True})
        if did and self._is_known_real_device(did):
            return web.json_response({"ok": False, "error": f"真实机台 {did} 当前已离线，无法执行远程控制"}, status=503)
        up = await self._upstream_json(up_method, up_path, payload)
        res = up if up is not None else fallback_fn()
        return web.json_response(res)

    async def handle_jog(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        action = str(body.get("action") or "")
        did = str(body.get("device_id") or request.query.get("device_id") or "").strip() or None
        lv = "ERROR" if action == "estop" else "INFO"
        # 连移高频续约 renew 不刷屏审计日志，同时省去 SQLite 写锁以降低续约 RTT
        if action.lower() != "renew":
            self.db.append_log(lv, admin["username"], f"设备控制：{action}")
        if action == "estop":
            self._spawn_bg(
                self._record_and_notify_event(
                    device_id=did or self._resolve_device_id(),
                    severity="critical",
                    event_type="estop",
                    title="远程急停 (ESTOP) 已触发",
                    detail=f"管理员 {admin['username']} 触发急停，已切断激光并中止运动",
                    capture_snapshot=True,
                    category="alarm",
                )
            )
        return await self._dispatch_admin_rpc("jog", body, "POST", "/api/v1/control/jog", lambda: self.vdev.jog(action, body), device_id=did)

    async def handle_cal_height(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        action = str(body.get("action") or "")
        did = str(body.get("device_id") or request.query.get("device_id") or "").strip() or None
        self.db.append_log("INFO", admin["username"], f"定料高标定：{action}")
        return await self._dispatch_admin_rpc("cal_height", body, "POST", "/api/v1/calibration/height", lambda: self.vdev.cal_height(action, body), device_id=did)

    async def handle_cal_region_get(self, request: web.Request) -> web.Response:
        self._require_user(request)
        did = self._resolve_device_id(request)
        poly = self._get_live_region_polygon(did or None)
        if self._bridge_is_online(did or None):
            return web.json_response({"ok": True, "region": {"enabled": bool(poly), "polygon": poly}})
        up = await self._upstream_json("GET", "/api/v1/calibration/region")
        if up is not None:
            return web.json_response(up)
        if did and self._is_known_real_device(did):
            return web.json_response({"ok": True, "region": {"enabled": False, "polygon": None}, "offline": True})
        return web.json_response(
            {"ok": True, "region": {"enabled": bool(self.vdev.region_polygon), "polygon": self.vdev.region_polygon}}
        )

    async def handle_cal_region_put(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        did = str(body.get("device_id") or request.query.get("device_id") or "").strip() or None
        self.db.append_log("INFO", admin["username"], "更新打印板安全围栏范围")
        return await self._dispatch_admin_rpc(
            "cal_region_put", body, "PUT", "/api/v1/calibration/region", lambda: self.vdev.set_region(body.get("points")), device_id=did
        )

    async def handle_cal_region_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        action = str(body.get("action") or "")
        did = str(body.get("device_id") or request.query.get("device_id") or "").strip() or None
        self.db.append_log("INFO", admin["username"], f"围栏操作：{action}")
        return await self._dispatch_admin_rpc(
            "cal_region_post",
            body,
            "POST",
            "/api/v1/calibration/region",
            lambda: self.vdev.set_region(None) if action == "clear_region" else {"ok": True},
            device_id=did,
        )

    async def handle_jobs_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        auto_start = request.query.get("auto_start", "false").lower() == "true"
        tl_en = request.query.get("timelapse_enabled", "false").lower() == "true"
        tl_iv = int(request.query.get("timelapse_interval_s", "5") or 5)
        req_did = request.query.get("device_id", "").strip()
        ctype = request.content_type or ""
        if "json" in ctype:
            body = await request.json()
            auto_start = bool(body.get("auto_start", auto_start))
            did = self._resolve_device_id(request, explicit=str(body.get("device_id") or req_did))
            blocked_resp = self._check_fault_drill_control_block(did, method="job_upload_b64", payload=body)
            if blocked_resp is not None:
                return blocked_resp
            if self._bridge_is_online(did or None):
                loop = asyncio.get_running_loop()
                reg_poly = self._get_live_region_polygon(did or None)
                z_pol = body.get("z_policy") or {}
                try:
                    mtjob_bytes, full_meta = await loop.run_in_executor(
                        None,
                        lambda: web_slicer.slice_web_project_to_mtjob(
                            body,
                            name=str(body.get("name") or "admin_job"),
                            material=str(body.get("material") or "3mm 椴木板"),
                            thickness_mm=float(z_pol.get("thickness_mm", 3.0)),
                            z_mode=str(z_pol.get("mode", "manual_thickness")),
                            region_polygon=reg_poly,
                            timelapse_enabled=bool(body.get("timelapse_enabled", tl_en)),
                            timelapse_interval_s=int(body.get("timelapse_interval_s", tl_iv)),
                        ),
                    )
                except Exception as exc:
                    return web.json_response({"ok": False, "error": f"云端切片校验失败：{exc}"}, status=422)

                rpc_res = await self._bridge_rpc(
                    "job_upload_b64",
                    {
                        "data_b64": base64.b64encode(mtjob_bytes).decode("ascii"),
                        "auto_start": auto_start,
                        "timelapse_enabled": bool(body.get("timelapse_enabled", tl_en)),
                        "timelapse_interval_s": int(body.get("timelapse_interval_s", tl_iv)),
                    },
                    timeout_s=30.0,
                    device_id=did or None,
                )
                if not rpc_res or not rpc_res.get("ok"):
                    return web.json_response({"ok": False, "error": (rpc_res or {}).get("error") or "RDK 提交任务失败"}, status=int((rpc_res or {}).get("_status", 422)))
                res = rpc_res.get("data") or {"ok": True}
                res["slice_meta"] = {
                    "total_raster_rows": full_meta.get("total_raster_rows", 0),
                    "total_segments": full_meta.get("total_segments", 0),
                    "scan_axis": (full_meta.get("raster_cfg") or {}).get("scan_axis", ""),
                }
            else:
                if did and self._is_known_real_device(did):
                    return web.json_response({"ok": False, "error": f"真实机台 {did} 当前已离线，无法提交打印任务"}, status=503)
                summary = body.get("summary") or {}
                res = self.vdev.enqueue_job(
                    name=str(body.get("name") or "admin_job.mtjob"),
                    raster_rows=int(summary.get("rasterCount", 0) or 0),
                    vector_segs=int(summary.get("vectorCount", 0) or 0),
                    auto_start=auto_start,
                )
        else:
            raw = await request.read()
            req_fname = Path(str(request.query.get("filename") or f"upload_{int(time.time())}.mtjob")).name
            if not req_fname.lower().endswith(".mtjob"):
                req_fname = f"{req_fname}.mtjob"
            did = self._resolve_device_id(request, explicit=req_did)
            blocked_resp = self._check_fault_drill_control_block(did, method="job_upload_b64", payload={})
            if blocked_resp is not None:
                return blocked_resp

            demo_prof = self.demo_fleet.get_profile(did)
            if demo_prof is not None and not demo_prof.get("orderable", True):
                return web.json_response(
                    {"ok": False, "error": demo_prof.get("order_block_reason") or "所选机台当前异常待维修或已离线，无法上传切片任务"},
                    status=409,
                )

            loop = asyncio.get_running_loop()
            reg_poly = self._get_live_region_polygon(did or None) if demo_prof is None else None
            overrides_obj = self._parse_overrides_query(request.query.get("overrides"))
            try:
                if overrides_obj:
                    raw, ins = await loop.run_in_executor(
                        None,
                        lambda: web_slicer.repack_mtjob_bytes(
                            raw,
                            overrides_obj,
                            filename=req_fname,
                            region_polygon=reg_poly,
                            render_previews=False,
                        ),
                    )
                else:
                    ins = await loop.run_in_executor(
                        None,
                        lambda: web_slicer.inspect_mtjob_bytes(
                            raw,
                            filename=req_fname,
                            region_polygon=reg_poly,
                            render_previews=False,
                        ),
                    )
            except Exception as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=422)
            ins_meta = ins["meta"]
            if not ins_meta.get("validation_ok"):
                return web.json_response(
                    {"ok": False, "error": f"切片安全围栏校验未通过：{ins_meta.get('validation_summary') or '存在越界轨迹'}"},
                    status=422,
                )

            if demo_prof is not None:
                res = self.demo_fleet.enqueue_simulated_job(
                    did,
                    name=str(ins_meta.get("name") or req_fname),
                    auto_start=auto_start,
                )
                res["slice_meta"] = {
                    "total_raster_rows": ins_meta.get("total_raster_rows", 0),
                    "total_segments": ins_meta.get("total_segments", 0),
                    "scan_axis": ins_meta.get("scan_axis", ""),
                }
            elif self._bridge_is_online(did or None):
                rpc_res = await self._bridge_rpc(
                    "job_upload_b64",
                    {
                        "data_b64": base64.b64encode(raw).decode("ascii"),
                        "auto_start": auto_start,
                        "timelapse_enabled": tl_en,
                        "timelapse_interval_s": tl_iv,
                    },
                    timeout_s=25.0,
                    device_id=did or None,
                )
                if not rpc_res or not rpc_res.get("ok"):
                    return web.json_response({"ok": False, "error": (rpc_res or {}).get("error") or "RDK 接收 .mtjob 失败"}, status=int((rpc_res or {}).get("_status", 422)))
                res = rpc_res.get("data") or {"ok": True}
                res["slice_meta"] = {
                    "total_raster_rows": ins_meta.get("total_raster_rows", 0),
                    "total_segments": ins_meta.get("total_segments", 0),
                    "scan_axis": ins_meta.get("scan_axis", ""),
                }
            else:
                if did and self._is_known_real_device(did):
                    return web.json_response({"ok": False, "error": f"真实机台 {did} 当前已离线，无法上传 .mtjob 任务"}, status=503)
                stored_fname = f"upload_{int(time.time())}_{secrets.token_hex(4)}.mtjob"
                (self.uploads_dir / stored_fname).write_bytes(raw)
                res = self.vdev.enqueue_job(
                    name=str(ins_meta.get("name") or req_fname),
                    raster_rows=int(ins_meta.get("total_raster_rows", 0)),
                    vector_segs=int(ins_meta.get("total_segments", 0)),
                    auto_start=auto_start,
                )
                res["slice_meta"] = {
                    "total_raster_rows": ins_meta.get("total_raster_rows", 0),
                    "total_segments": ins_meta.get("total_segments", 0),
                    "scan_axis": ins_meta.get("scan_axis", ""),
                }
        self.db.append_log("INFO", admin["username"], f"管理员直接提交任务：{res.get('name', 'job')} (auto_start={auto_start})")
        return web.json_response(res)

    async def handle_job_action(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        jid = request.match_info["job_id"]
        body = await request.json()
        action = str(body.get("action") or "")
        did = str(body.get("device_id") or request.query.get("device_id") or "").strip() or None
        self.db.append_log("INFO", admin["username"], f"任务控制 {jid}：{action}")
        return await self._dispatch_admin_rpc(
            "job_action",
            {"job_id": jid, **body},
            "POST",
            f"/api/v1/jobs/{jid}/action",
            lambda: self.vdev.job_action(jid, action),
            device_id=did,
        )

    async def handle_raw_command(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        cmd = str(body.get("command") or "").strip().upper()
        did = str(body.get("device_id") or request.query.get("device_id") or "").strip() or None
        resolved_did = self._resolve_device_id(request, explicit=did)
        blocked_resp = self._check_fault_drill_control_block(resolved_did, method="raw_cmd", payload={"command": cmd})
        if blocked_resp is not None:
            return blocked_resp
        self.db.append_log("INFO", admin["username"], f"透传指令：{cmd}")
        if self._bridge_is_online(did or None):
            rpc_res = await self._bridge_rpc("raw_cmd", {"command": cmd}, device_id=did or None)
            if not rpc_res or not rpc_res.get("ok"):
                return web.json_response({"ok": False, "error": (rpc_res or {}).get("error") or "指令发送失败"}, status=int((rpc_res or {}).get("_status", 400)))
            return web.json_response(rpc_res.get("data") or {"ok": True, "command": cmd})
        if did and self._is_known_real_device(did):
            return web.json_response({"ok": False, "error": f"真实机台 {did} 当前已离线，无法透传指令"}, status=503)
        if cmd == "ESTOP":
            res = self.vdev.jog("estop", {})
        elif cmd == "STOP":
            res = self.vdev.jog("stop", {})
        elif cmd.startswith("HOME="):
            res = self.vdev.jog("home_xy", {})
        elif cmd.startswith("GOTO="):
            parts = cmd[5:].split(",")
            res = self.vdev.jog("goto", {"x": float(parts[0]), "y": float(parts[1])}) if len(parts) >= 2 else {"ok": False}
        else:
            res = {"ok": True, "command": cmd}
        return web.json_response(res)

    async def handle_logs_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        return web.json_response({"ok": True, "logs": self.db.list_logs(80)})

    async def handle_admin_users(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        return web.json_response({"ok": True, "users": self.db.list_users()})

    async def handle_admin_upstream_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        up = self._get_upstream_cfg()
        return web.json_response(
            {
                "ok": True,
                "upstream": {
                    "base_url": up["base_url"],
                    "camera_url": up["camera_url"],
                    "has_token": bool(up["token"]),
                },
            }
        )

    async def handle_admin_upstream_put(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        cur = self._get_upstream_cfg()
        next_cfg = {
            "base_url": str(body.get("base_url", cur["base_url"]) or "").strip().rstrip("/"),
            "camera_url": str(body.get("camera_url", cur["camera_url"]) or "").strip(),
            "token": str(body["token"]).strip() if "token" in body and body["token"] is not None else cur["token"],
        }
        self.db.set_kv("upstream_rdk", next_cfg)
        self.db.append_log("INFO", admin["username"], f"更新上游 RDK 桥接地址：{next_cfg['base_url'] or '本地云端仿真'}")
        return web.json_response({"ok": True})

    # ==================== 网页端图像转换 API（登录用户与管理员共用，零硬件控制） ====================

    async def handle_image_vectorize(self, request: web.Request) -> web.Response:
        self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        img_url = str(body.get("image_data_url") or "")
        if not img_url:
            return web.json_response({"ok": False, "error": "缺少待转换图片数据"}, status=400)
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                None,
                lambda: web_slicer.convert_image_vectorize(
                    image_data_url=img_url,
                    width_mm=float(body.get("width_mm", 60.0)),
                    height_mm=float(body.get("height_mm", 60.0)),
                    crop_box=body.get("crop_box"),
                    mode=str(body.get("mode", "centerline")),
                    threshold_mode=str(body.get("threshold_mode", "otsu")),
                    manual_threshold=int(body.get("manual_threshold", 160)),
                    denoise_radius=int(body.get("denoise_radius", 1)),
                    simplify_tol_mm=float(body.get("simplify_tol_mm", 0.10)),
                    prune_spur_mm=float(body.get("prune_spur_mm", 0.6)),
                    invert=bool(body.get("invert", False)),
                ),
            )
            return web.json_response(res)
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"位图转线雕失败：{exc}"}, status=400)

    async def handle_image_cross_hatch(self, request: web.Request) -> web.Response:
        self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        img_url = str(body.get("image_data_url") or "")
        if not img_url:
            return web.json_response({"ok": False, "error": "缺少待转换图片数据"}, status=400)
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                None,
                lambda: web_slicer.convert_image_cross_hatch(
                    image_data_url=img_url,
                    width_mm=float(body.get("width_mm", 60.0)),
                    height_mm=float(body.get("height_mm", 60.0)),
                    crop_box=body.get("crop_box"),
                    base_spacing_mm=float(body.get("base_spacing_mm", 0.30)),
                    levels=int(body.get("levels", 4)),
                    invert=bool(body.get("invert", False)),
                    angles_mode=str(body.get("angles_mode", "cross45")),
                ),
            )
            return web.json_response(res)
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"45°排线转换失败：{exc}"}, status=400)

    async def handle_image_hybrid_comic(self, request: web.Request) -> web.Response:
        self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        img_url = str(body.get("image_data_url") or "")
        if not img_url:
            return web.json_response({"ok": False, "error": "缺少待转换图片数据"}, status=400)
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                None,
                lambda: web_slicer.convert_image_hybrid_comic(
                    image_data_url=img_url,
                    width_mm=float(body.get("width_mm", 60.0)),
                    height_mm=float(body.get("height_mm", 60.0)),
                    crop_box=body.get("crop_box"),
                    outline_threshold=int(body.get("outline_threshold", 95)),
                    outline_mode=str(body.get("outline_mode", "centerline")),
                    fill_mode=str(body.get("fill_mode", "raster")),
                    outline_fade_factor=float(body.get("outline_fade_factor", 0.85)),
                    hatch_spacing_mm=float(body.get("hatch_spacing_mm", 0.30)),
                    hatch_levels=int(body.get("hatch_levels", 4)),
                ),
            )
            return web.json_response(res)
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"先勾后涂转换失败：{exc}"}, status=400)

    async def handle_slice_preview(self, request: web.Request) -> web.Response:
        """网页端实时切片预览接口（管理员与普通用户共用，纯计算零硬件控制）。"""
        self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须为 JSON 对象"}, status=400)

        project = body.get("project") if isinstance(body.get("project"), dict) else body
        is_mtjob_pkg = isinstance(project, dict) and project.get("kind") == "mtjob_package" and bool(project.get("mtjob_stored_file"))
        if not isinstance(project, dict) or (not project.get("objects") and not is_mtjob_pkg):
            return web.json_response({"ok": False, "error": "当前画布为空，无可切片预览对象"}, status=400)

        region_poly = body.get("region_polygon") or project.get("region_polygon")
        if not region_poly:
            try:
                did = self._resolve_device_id(request, explicit=str(body.get("device_id") or ""))
                st = await self._fetch_live_status(did or None)
                reg = (st.get("calibration") or {}).get("region") or {}
                if reg.get("enabled") and isinstance(reg.get("polygon"), list) and len(reg["polygon"]) >= 3:
                    region_poly = reg["polygon"]
            except Exception:
                region_poly = None

        if is_mtjob_pkg:
            stored_name = Path(str(project["mtjob_stored_file"])).name
            stored_path = self.uploads_dir / "orders" / stored_name
            if not stored_path.is_file():
                return web.json_response({"ok": False, "error": "该订单关联的 .mtjob 切片文件已不存在"}, status=404)
            raw_bytes = stored_path.read_bytes()
            loop = asyncio.get_running_loop()
            try:
                res = await loop.run_in_executor(
                    None,
                    lambda: web_slicer.inspect_mtjob_bytes(
                        raw_bytes,
                        filename=str(project.get("mtjob_filename") or stored_name),
                        region_polygon=region_poly,
                        render_previews=True,
                    ),
                )
                return web.json_response(res)
            except Exception as exc:
                return web.json_response({"ok": False, "error": f"切片包预览失败：{exc}"}, status=422)

        z_pol = project.get("z_policy") if isinstance(project.get("z_policy"), dict) else {}
        material = str(body.get("material") or project.get("material") or "3mm 椴木板")
        raw_thick = body.get("thickness_mm", z_pol.get("thickness_mm", 3.0))
        try:
            thickness_mm = float(raw_thick) if raw_thick not in (None, "") else 3.0
            if not math.isfinite(thickness_mm):
                thickness_mm = 3.0
        except (TypeError, ValueError):
            thickness_mm = 3.0
        z_mode = str(body.get("z_mode") or z_pol.get("mode") or "manual_thickness")
        name = str(body.get("name") or project.get("name") or "slice_preview")

        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                None,
                lambda: web_slicer.render_web_project_slice_preview(
                    project,
                    name=name,
                    material=material,
                    thickness_mm=thickness_mm,
                    z_mode=z_mode,
                    region_polygon=region_poly,
                ),
            )
            return web.json_response(res)
        except Exception as exc:
            traceback.print_exc()
            return web.json_response({"ok": False, "error": f"切片预览生成失败：{exc}"}, status=400)

    @staticmethod
    def _parse_overrides_query(raw_val: str | None) -> dict[str, Any] | None:
        if not raw_val or not str(raw_val).strip():
            return None
        try:
            obj = json.loads(str(raw_val))
            return obj if isinstance(obj, dict) and obj else None
        except Exception:
            return None

    async def handle_slice_inspect_mtjob(self, request: web.Request) -> web.Response:
        """导入并强校验本地 `.mtjob` 切片文件（支持附带 overrides 参数实时调参重打包并预览）。"""
        self._require_user(request)
        raw = await request.read()
        if not raw:
            return web.json_response({"ok": False, "error": "请先选择需要导入的 .mtjob 切片文件"}, status=400)
        if len(raw) > MAX_UPLOAD_BYTES:
            return web.json_response({"ok": False, "error": "切片文件体积超过 25 MB 限制"}, status=413)

        filename = Path(str(request.query.get("filename") or "imported.mtjob")).name or "imported.mtjob"
        overrides_obj = self._parse_overrides_query(request.query.get("overrides"))
        region_poly = None
        try:
            did = self._resolve_device_id(request, explicit=str(request.query.get("device_id") or ""))
            st = await self._fetch_live_status(did or None)
            reg = (st.get("calibration") or {}).get("region") or {}
            if reg.get("enabled") and isinstance(reg.get("polygon"), list) and len(reg["polygon"]) >= 3:
                region_poly = reg["polygon"]
        except Exception:
            region_poly = None

        loop = asyncio.get_running_loop()
        try:
            if overrides_obj:
                _repacked, res = await loop.run_in_executor(
                    None,
                    lambda: web_slicer.repack_mtjob_bytes(
                        raw,
                        overrides_obj,
                        filename=filename,
                        region_polygon=region_poly,
                        render_previews=True,
                    ),
                )
            else:
                res = await loop.run_in_executor(
                    None,
                    lambda: web_slicer.inspect_mtjob_bytes(
                        raw,
                        filename=filename,
                        region_polygon=region_poly,
                        render_previews=True,
                    ),
                )
            return web.json_response(res)
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=422)

    async def handle_slice_repack_mtjob(self, request: web.Request) -> web.Response:
        """按用户调节参数重打包 `.mtjob` 并直接作为二进制切片包下载。"""
        self._require_user(request)
        raw = await request.read()
        if not raw:
            return web.json_response({"ok": False, "error": "缺少 .mtjob 原始数据"}, status=400)
        filename = Path(str(request.query.get("filename") or "tuned.mtjob")).name or "tuned.mtjob"
        if not filename.lower().endswith(".mtjob"):
            filename = f"{filename}.mtjob"
        overrides_obj = self._parse_overrides_query(request.query.get("overrides")) or {}
        loop = asyncio.get_running_loop()
        try:
            new_bytes, _ins = await loop.run_in_executor(
                None,
                lambda: web_slicer.repack_mtjob_bytes(
                    raw,
                    overrides_obj,
                    filename=filename,
                    region_polygon=None,
                    render_previews=False,
                ),
            )
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=422)
        dl_name = f"{Path(filename).stem}_tuned.mtjob"
        return web.Response(
            body=new_bytes,
            content_type="application/octet-stream",
            headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(dl_name)}"},
        )

    async def handle_slice_export_mtjob(self, request: web.Request) -> web.Response:
        """将网页画布排版工程（或订单关联的切片包）直接编译导出为标准 `.mtjob` 二进制切片文件。"""
        self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"ok": False, "error": "请求体必须为 JSON 对象"}, status=400)

        project = body.get("project") if isinstance(body.get("project"), dict) else body
        is_mtjob_pkg = isinstance(project, dict) and project.get("kind") == "mtjob_package" and bool(project.get("mtjob_stored_file"))
        if not isinstance(project, dict) or (not project.get("objects") and not is_mtjob_pkg):
            return web.json_response({"ok": False, "error": "当前画布为空，无可导出切片对象"}, status=400)

        if is_mtjob_pkg:
            stored_name = Path(str(project["mtjob_stored_file"])).name
            stored_path = self.uploads_dir / "orders" / stored_name
            if not stored_path.is_file():
                return web.json_response({"ok": False, "error": "该订单关联的 .mtjob 切片文件已不存在"}, status=404)
            dl_name = Path(str(project.get("mtjob_filename") or stored_name)).name
            if not dl_name.lower().endswith(".mtjob"):
                dl_name = f"{dl_name}.mtjob"
            return web.Response(
                body=stored_path.read_bytes(),
                content_type="application/octet-stream",
                headers={
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(dl_name)}",
                    "Cache-Control": "no-store",
                },
            )

        region_poly = body.get("region_polygon") or project.get("region_polygon")
        if not region_poly:
            try:
                did = self._resolve_device_id(request, explicit=str(body.get("device_id") or ""))
                st = await self._fetch_live_status(did or None)
                reg = (st.get("calibration") or {}).get("region") or {}
                if reg.get("enabled") and isinstance(reg.get("polygon"), list) and len(reg["polygon"]) >= 3:
                    region_poly = reg["polygon"]
            except Exception:
                region_poly = None

        z_pol = project.get("z_policy") if isinstance(project.get("z_policy"), dict) else {}
        material = str(body.get("material") or project.get("material") or "3mm 椴木板")
        raw_thick = body.get("thickness_mm", z_pol.get("thickness_mm", 3.0))
        try:
            thickness_mm = float(raw_thick) if raw_thick not in (None, "") else 3.0
            if not math.isfinite(thickness_mm):
                thickness_mm = 3.0
        except (TypeError, ValueError):
            thickness_mm = 3.0
        z_mode = str(body.get("z_mode") or z_pol.get("mode") or "manual_thickness")
        raw_name = str(body.get("name") or project.get("name") or "web_job").strip()
        stem = re.sub(r'[\\/:*?"<>|]+', "_", re.sub(r"\.mtjob$", "", raw_name, flags=re.IGNORECASE)).strip() or "web_job"
        dl_name = f"{stem}.mtjob"

        loop = asyncio.get_running_loop()
        try:
            mtjob_bytes, meta = await loop.run_in_executor(
                None,
                lambda: web_slicer.slice_web_project_to_mtjob(
                    project,
                    name=dl_name,
                    material=material,
                    thickness_mm=thickness_mm,
                    z_mode=z_mode,
                    region_polygon=region_poly,
                    timelapse_enabled=bool(body.get("timelapse_enabled", project.get("timelapse_enabled", False))),
                    timelapse_interval_s=int(body.get("timelapse_interval_s", project.get("timelapse_interval_s", 5)) or 5),
                ),
            )
        except Exception as exc:
            traceback.print_exc()
            return web.json_response({"ok": False, "error": f"导出切片文件失败：{exc}"}, status=400)

        return web.Response(
            body=mtjob_bytes,
            content_type="application/octet-stream",
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(dl_name)}",
                "Cache-Control": "no-store",
                "X-Mtjob-Segments": str(int(meta.get("total_segments") or 0)),
                "X-Mtjob-Raster-Rows": str(int(meta.get("total_raster_rows") or 0)),
            },
        )

    async def handle_admin_bridge_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        info = self._bridge_summary()
        info["bridge_token"] = self._get_bridge_token()
        return web.json_response({"ok": True, "bridge": info})

    async def handle_admin_bridge_rotate(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        new_tok = secrets.token_urlsafe(32)
        self.db.set_kv("bridge_token", new_tok)
        for sess in list(self._bridge_sessions.values()):
            ws = sess.get("ws")
            if ws is not None and not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        self.db.append_log("WARN", admin["username"], "已重置 RDK 主动桥接令牌")
        info = self._bridge_summary()
        info["bridge_token"] = new_tok
        return web.json_response({"ok": True, "bridge": info})

    # ==================== 应用生命周期与路由装配 ====================

    async def _on_startup(self, _app: web.Application) -> None:
        self._loop = asyncio.get_running_loop()
        self._http_client = ClientSession()
        if self.mqtt_hub is not None:
            self.mqtt_hub.start(self._loop)
        await self.modbus_adapter.start()
        self._broadcast_task = asyncio.create_task(self._ws_broadcast_loop())
        self._monitor_task = asyncio.create_task(self.server_monitor.run_sampler_loop())

    async def _on_shutdown(self, _app: web.Application) -> None:
        """优雅关停钩子：在 aiohttp 等待连接结束前主动关闭全部长连接 WS 与 MQTT，防止 systemd 重启 SIGTERM 超时强杀。"""
        if hasattr(self, "_broadcast_task"):
            self._broadcast_task.cancel()
        if hasattr(self, "_monitor_task"):
            self._monitor_task.cancel()
        for t in list(self._bg_tasks):
            t.cancel()
        if self.mqtt_hub is not None and hasattr(self.mqtt_hub, "stop"):
            self.mqtt_hub.stop()
        await self.modbus_adapter.stop()
        for sess in list(self._bridge_sessions.values()):
            if sess.get("camera_idle_task") is not None:
                sess["camera_idle_task"].cancel()
            for vinfo in list((sess.get("h264_viewers") or {}).values()):
                vws = vinfo.get("ws") if isinstance(vinfo, dict) else None
                if vws is not None and not vws.closed:
                    try:
                        await vws.close()
                    except Exception:
                        pass
            ws = sess.get("ws")
            if ws is not None and not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
            for ev in list(sess.get("mjpeg_waiters") or ()):
                try:
                    ev.set()
                except Exception:
                    pass
        for ws in list(self._ws_clients.keys()):
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        self._ws_clients.clear()
        for ws in list(self._camera_ws_clients.keys()):
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        self._camera_ws_clients.clear()

    async def _on_cleanup(self, _app: web.Application) -> None:
        if hasattr(self, "_broadcast_task"):
            self._broadcast_task.cancel()
        if hasattr(self, "_monitor_task"):
            self._monitor_task.cancel()
        for t in list(self._bg_tasks):
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        if self.mqtt_hub is not None and hasattr(self.mqtt_hub, "stop"):
            self.mqtt_hub.stop()
        await self.modbus_adapter.stop()
        if self._http_client is not None:
            await self._http_client.close()

    def _reap_stale_connections(self) -> bool:
        """定期巡检并标记超时失联的 MQTT 与 WSS 设备离线，避免长时间虚假显示在线。"""
        changed = False
        if self.mqtt_hub is not None:
            if self.mqtt_hub.reap_stale_devices():
                changed = True
        now = time.monotonic()
        for did, sess in list(self._bridge_sessions.items()):
            ws = sess.get("ws")
            if ws is None or ws.closed or (now - float(sess.get("last_seen", 0.0))) >= WSS_BRIDGE_STALE_S:
                if not sess.get("_stale_marked"):
                    sess["_stale_marked"] = True
                    changed = True
                    if not self._mqtt_is_online(did):
                        self.db.mark_device_offline(did)
                        self.db.append_log(
                            "WARN",
                            "rdk-bridge",
                            f"RDK 实机 WSS 心跳超时（{WSS_BRIDGE_STALE_S:.0f}s 无响应），已判定离线 ({did})",
                        )
            else:
                sess["_stale_marked"] = False
        return changed

    async def _broadcast_status_once(self) -> None:
        if not self._ws_clients:
            return
        try:
            cache: dict[str, dict[str, Any]] = {}
            for ws, (user, req_did) in list(self._ws_clients.items()):
                if ws.closed:
                    self._ws_clients.pop(ws, None)
                    continue
                if req_did not in cache:
                    cache[req_did] = await self._fetch_live_status(req_did or None)
                try:
                    await ws.send_json({"type": "status", "data": self._sanitize_status_for_user(cache[req_did], user)})
                except Exception:
                    self._ws_clients.pop(ws, None)
        except Exception:
            pass

    async def _ws_broadcast_loop(self) -> None:
        while True:
            await asyncio.sleep(0.5 if self._bridge_is_online() else 1.0)
            self._reap_stale_connections()
            await self._broadcast_status_once()

    def build_app(self) -> web.Application:
        @web.middleware
        async def cloud_outage_middleware(request: web.Request, handler):
            outage = self._get_active_cloud_outage()
            if outage is not None and not self._is_outage_exempt_path(request.path):
                pub = self._public_cloud_outage_payload()
                code = int(outage.get("http_code") or 503)
                if request.path.startswith("/api/"):
                    return web.json_response(
                        {
                            "ok": False,
                            "outage": True,
                            "code": f"CLOUD_OUTAGE_{code}",
                            "error": f"{code} {outage.get('http_phrase', 'Service Unavailable')}：{outage.get('title', '云端服务不可用')}",
                            "outage_info": pub,
                        },
                        status=code,
                        headers={"Cache-Control": "no-store"},
                    )
                html_txt = (self.web_root / "outage.html").read_text(encoding="utf-8")
                return web.Response(
                    text=html_txt,
                    status=code,
                    content_type="text/html",
                    charset="utf-8",
                    headers={"Cache-Control": "no-store"},
                )
            return await handler(request)

        @web.middleware
        async def security_probe_middleware(request: web.Request, handler):
            # 拦截典型敏感路径盲扫（/.env、/wp-admin、/phpmyadmin、/actuator 等）并纳入异常高频 429 频控
            p_low = request.path.lower()
            suspicious_prefixes = ("/.env", "/.git", "/wp-admin", "/wp-login", "/phpmyadmin", "/actuator", "/etc/passwd")
            if any(p_low.startswith(pref) for pref in suspicious_prefixes):
                ip = self._client_ip(request)
                allowed, hits, rem_s = self.security_defense.check_probe_rate(ip, request.path)
                if not allowed:
                    self.db.append_log("WARN", "scanner", f"敏感路径高频扫描封禁 429：{request.path}（来自 {ip}）")
                    self.security_defense.record_event(
                        category="rate_limit_429",
                        http_status=429,
                        source_ip=ip,
                        actor="scanner",
                        method=request.method,
                        path=request.path,
                        attack_label=f"敏感路径盲扫高频攻击（{hits} 次）",
                        defense_action=f"边界频控触发封禁 {rem_s}s 并返回 HTTP 429",
                    )
                    return web.json_response(
                        {"ok": False, "code": "SCAN_RATE_LIMITED", "error": f"检测到敏感路径高频扫描，已封禁 {rem_s} 秒"},
                        status=429,
                        headers={"Retry-After": str(rem_s)},
                    )
                self.db.append_log("WARN", "scanner", f"敏感路径非法探测拦截 403：{request.path}（来自 {ip}）")
                self.security_defense.record_event(
                    category="illegal_access_401",
                    http_status=401,
                    source_ip=ip,
                    actor="scanner",
                    method=request.method,
                    path=request.path,
                    attack_label="外部敏感配置/后台路径盲扫探测",
                    defense_action="边界策略直接拦截拒绝访问并记入审计日志",
                )
                return web.json_response({"ok": False, "error": "拒绝非法路径探测"}, status=403)
            return await handler(request)

        @web.middleware
        async def client_id_middleware(request: web.Request, handler):
            raw_cid = str(request.cookies.get(CLIENT_ID_COOKIE_NAME) or "").strip()
            has_cookie = bool(raw_cid)
            eff_cid = raw_cid if has_cookie else secrets.token_urlsafe(18)
            request[CLIENT_ID_REQ_KEY] = eff_cid
            resp = await handler(request)
            if (
                not has_cookie
                and isinstance(resp, web.StreamResponse)
                and not isinstance(resp, web.WebSocketResponse)
                and not resp.prepared
                and CLIENT_ID_COOKIE_NAME not in resp.cookies
            ):
                is_https = (request.headers.get("X-Forwarded-Proto", "").lower() == "https") or request.secure
                resp.set_cookie(
                    CLIENT_ID_COOKIE_NAME,
                    eff_cid,
                    max_age=365 * 24 * 3600,
                    httponly=True,
                    samesite="Lax",
                    secure=is_https,
                    path="/",
                )
            return resp

        app = web.Application(
            client_max_size=MAX_UPLOAD_BYTES,
            middlewares=[cloud_outage_middleware, security_probe_middleware, client_id_middleware],
        )
        app.on_startup.append(self._on_startup)
        app.on_shutdown.append(self._on_shutdown)
        app.on_cleanup.append(self._on_cleanup)

        # 页面入口与服务端角色守卫
        app.router.add_get("/", self.handle_root)
        app.router.add_get("/index.html", self.handle_root)
        app.router.add_get("/admin.html", self.handle_admin_page)
        app.router.add_get("/user.html", self.handle_user_page)
        app.router.add_get("/dashboard.html", self.handle_dashboard_page)
        app.router.add_get("/p/{sn}", self.handle_passport_page)
        app.router.add_get("/passport.html", self.handle_passport_page)
        app.router.add_get("/scan", self.handle_scan_page)
        app.router.add_get("/scan.html", self.handle_scan_page)
        app.router.add_get("/outage.html", self.handle_outage_page)
        app.router.add_get("/ops/outage", self.handle_ops_outage_page)
        app.router.add_get("/ops/outage.html", self.handle_ops_outage_page)
        app.router.add_get("/ops/monitor", self.handle_ops_monitor_page)
        app.router.add_get("/ops/monitor.html", self.handle_ops_monitor_page)

        # 云服务器宕机演练控制（管理员 RBAC）、免登录探活与云端服务器实时监控运维接口
        app.router.add_get("/api/v1/public/outage_status", self.handle_public_outage_status)
        app.router.add_get("/api/v1/ops/outage", self.handle_ops_outage_get)
        app.router.add_post("/api/v1/ops/outage", self.handle_ops_outage_post)
        app.router.add_get("/api/v1/ops/server_metrics", self.handle_ops_server_metrics_get)
        app.router.add_post("/api/v1/ops/maintenance", self.handle_ops_maintenance_post)

        # 工业网络安全主动防御、红蓝攻防演练与高频扫描靶点
        app.router.add_get("/api/v1/security/status", self.handle_security_status_get)
        app.router.add_post("/api/v1/security/unblock", self.handle_security_unblock_post)
        app.router.add_post("/api/v1/security/drill", self.handle_security_drill_post)
        app.router.add_get("/api/v1/security/probe", self.handle_security_probe)
        app.router.add_post("/api/v1/security/probe", self.handle_security_probe)

        # 工业互联网标识解析、免登录产品数字质量护照与 APS-Lite 智能排产
        app.router.add_post("/api/v1/iiot/reserve_sn", self.handle_iiot_reserve_sn)
        app.router.add_get("/api/v1/iiot/dispatch/recommend", self.handle_iiot_dispatch_recommend)
        app.router.add_get("/api/v1/iiot/thing_models", self.handle_iiot_thing_models_get)
        app.router.add_post("/api/v1/iiot/modbus/poll", self.handle_iiot_modbus_poll_post)
        app.router.add_get("/api/v1/iiot/rules", self.handle_iiot_rules_get)
        app.router.add_post("/api/v1/iiot/rules", self.handle_iiot_rules_post)
        app.router.add_post("/api/v1/iiot/rules/evaluate", self.handle_iiot_rules_evaluate_post)
        app.router.add_post("/api/v1/iiot/rules/{rule_id}/toggle", self.handle_iiot_rule_toggle_post)
        app.router.add_delete("/api/v1/iiot/rules/{rule_id}", self.handle_iiot_rule_delete)
        app.router.add_get("/api/v1/public/passport/{sn}", self.handle_public_passport_get)
        app.router.add_get("/api/v1/public/passport/{sn}/timelapse", self.handle_public_passport_timelapse)
        app.router.add_get("/api/v1/iot/export/report", self.handle_iot_export_report)

        # 认证与健康检查
        app.router.add_get("/api/v1/health", self.handle_health)
        app.router.add_post("/api/v1/auth/login", self.handle_login)
        app.router.add_post("/api/v1/auth/logout", self.handle_logout)
        app.router.add_get("/api/v1/auth/me", self.handle_me)

        # 只读遥测与摄像头（已登录用户共用）
        app.router.add_get("/api/v1/device/status", self.handle_device_status)
        app.router.add_get("/api/v1/ws", self.handle_ws)
        app.router.add_get("/api/v1/ws/camera", self.handle_ws_camera)
        app.router.add_get("/api/v1/camera/stream", self.handle_camera_stream)
        app.router.add_get("/api/v1/camera/snapshot", self.handle_camera_snapshot)
        app.router.add_get("/api/v1/calibration/region", self.handle_cal_region_get)

        # 订单下单与管理员审核
        app.router.add_get("/api/v1/orders", self.handle_orders_list)
        app.router.add_post("/api/v1/orders", self.handle_order_create)
        app.router.add_get("/api/v1/orders/{order_id}", self.handle_order_detail)
        app.router.add_get("/api/v1/orders/{order_id}/timelapse", self.handle_order_timelapse_get)
        app.router.add_post("/api/v1/orders/{order_id}/cancel", self.handle_order_cancel)
        app.router.add_post("/api/v1/orders/{order_id}/approve", self.handle_order_approve)
        app.router.add_post("/api/v1/orders/{order_id}/reject", self.handle_order_reject)
        app.router.add_delete("/api/v1/orders/{order_id}", self.handle_order_delete)

        # 网页端实时图片转换（转线雕 / 45°排线 / 先勾后涂）
        app.router.add_post("/api/v1/image/vectorize", self.handle_image_vectorize)
        app.router.add_post("/api/v1/image/cross_hatch", self.handle_image_cross_hatch)
        app.router.add_post("/api/v1/image/hybrid_comic", self.handle_image_hybrid_comic)
        app.router.add_post("/api/v1/slice/preview", self.handle_slice_preview)
        app.router.add_post("/api/v1/slice/export_mtjob", self.handle_slice_export_mtjob)
        app.router.add_post("/api/v1/slice/inspect_mtjob", self.handle_slice_inspect_mtjob)
        app.router.add_post("/api/v1/slice/repack_mtjob", self.handle_slice_repack_mtjob)

        # 多设备集群与设备影子（M1）
        app.router.add_get("/api/v1/devices", self.handle_devices_list)
        app.router.add_get("/api/v1/devices/{device_id}/shadow", self.handle_device_shadow_get)
        app.router.add_put("/api/v1/devices/{device_id}/shadow/desired", self.handle_device_shadow_desired_put)
        app.router.add_get("/api/v1/admin/mqtt/trace", self.handle_admin_mqtt_trace)

        # 告警中心与外部 Webhook 通知（M2）
        app.router.add_get("/api/v1/iot/events", self.handle_iot_events_list)
        app.router.add_post("/api/v1/iot/events/{event_id}/ack", self.handle_iot_event_ack)
        app.router.add_get("/api/v1/iot/events/{event_id}/snapshot", self.handle_iot_event_snapshot)
        app.router.add_get("/api/v1/admin/webhook", self.handle_admin_webhook_get)
        app.router.add_put("/api/v1/admin/webhook", self.handle_admin_webhook_put)
        app.router.add_post("/api/v1/admin/webhook/test", self.handle_admin_webhook_test)

        # 时序遥测与数字孪生运维大屏（M3）
        app.router.add_get("/api/v1/iot/overview", self.handle_iot_overview)
        app.router.add_get("/api/v1/iot/timeseries", self.handle_iot_timeseries)
        app.router.add_get("/api/v1/iot/mqtt_trace", self.handle_iot_mqtt_trace)
        app.router.add_get("/api/v1/iot/fault_drill", self.handle_iot_fault_drill_get)
        app.router.add_post("/api/v1/iot/fault_drill", self.handle_iot_fault_drill_post)
        app.router.add_delete("/api/v1/iot/fault_drill", self.handle_iot_fault_drill_delete)

        # 云端固件仓库与远程 FOTA（M4）
        app.router.add_get("/api/v1/admin/firmware", self.handle_admin_firmware_list)
        app.router.add_post("/api/v1/admin/firmware", self.handle_admin_firmware_upload)
        app.router.add_delete("/api/v1/admin/firmware/{fw_id}", self.handle_admin_firmware_delete)
        app.router.add_get("/api/v1/bridge/firmware/{fw_id}", self.handle_bridge_firmware_download)
        app.router.add_post("/api/v1/admin/ota/start", self.handle_admin_ota_start)
        app.router.add_get("/api/v1/admin/ota/tasks", self.handle_admin_ota_tasks)

        # 端侧视觉 AI 安全哨兵与安全演练（M5）
        app.router.add_get("/api/v1/admin/vision/status", self.handle_admin_vision_status)
        app.router.add_put("/api/v1/admin/vision/config", self.handle_admin_vision_config)
        app.router.add_post("/api/v1/admin/vision/test_frame", self.handle_admin_vision_test_frame)

        # RDK X5 主动反向接入桥接 WSS 与媒体回传
        app.router.add_get("/api/v1/bridge/ws", self.handle_bridge_ws)
        app.router.add_post("/api/v1/bridge/media/timelapse/{order_id}", self.handle_bridge_timelapse_upload)

        # 管理员专属设备控制与后台管理接口
        app.router.add_post("/api/v1/control/jog", self.handle_jog)
        app.router.add_post("/api/v1/calibration/height", self.handle_cal_height)
        app.router.add_put("/api/v1/calibration/region", self.handle_cal_region_put)
        app.router.add_post("/api/v1/calibration/region", self.handle_cal_region_post)
        app.router.add_post("/api/v1/jobs", self.handle_jobs_post)
        app.router.add_post("/api/v1/jobs/{job_id}/action", self.handle_job_action)
        app.router.add_post("/api/v1/command", self.handle_raw_command)
        app.router.add_get("/api/v1/logs", self.handle_logs_get)
        app.router.add_get("/api/v1/admin/users", self.handle_admin_users)
        app.router.add_get("/api/v1/admin/upstream", self.handle_admin_upstream_get)
        app.router.add_put("/api/v1/admin/upstream", self.handle_admin_upstream_put)
        app.router.add_get("/api/v1/admin/bridge", self.handle_admin_bridge_get)
        app.router.add_post("/api/v1/admin/bridge/rotate", self.handle_admin_bridge_rotate)
        app.router.add_get("/api/v1/admin/demo_fleet", self.handle_admin_demo_fleet_get)
        app.router.add_put("/api/v1/admin/demo_fleet", self.handle_admin_demo_fleet_put)

        # 静态资源（仅放行 css 与 js，绝不暴露 server/ 或 tests/）
        app.router.add_static("/css", self.web_root / "css", show_index=False)
        app.router.add_static("/js", self.web_root / "js", show_index=False)
        return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MT-Laser 云端远程控制与订单审核服务端")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8085)
    parser.add_argument("--web-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--db", default="/var/lib/mt-laser-web/mt_laser.db")
    parser.add_argument("--uploads", default="/var/lib/mt-laser-web/uploads")
    args = parser.parse_args(argv)

    srv = CloudWebServer(
        web_root=Path(args.web_root),
        db_path=Path(args.db),
        uploads_dir=Path(args.uploads),
    )
    web.run_app(srv.build_app(), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
