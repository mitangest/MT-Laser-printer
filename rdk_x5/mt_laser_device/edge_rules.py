"""RDK X5 边缘自治安全规则引擎（EdgeRulesEngine，本地断网有效）。

核心自治闭环：
  1. 温度两级联动（带迟滞防抖动）：
     - 一级预警（默认 42.0°C）：自动开启排烟风扇 + 上报 `over_temp_warn` 预警事件；
     - 二级过温（默认 55.0°C）：自动中止打印任务 + 急停激光运动 + 开排烟散热 + 上报 `over_temp` 严重告警；
  2. 环境湿度受潮提醒（默认 70.0%RH，带迟滞）：标记 `humidity_warn` 并上报提醒，供下单界面提示调参；
  3. 电机相电流健康监测：计算 M1/M2/Z 滑动均值与峰值，在非回零/非急停态下持续超限（默认 650 mA 持续 5 秒）
     上报 `motor_load_warn` 预测性维护预警；
  4. 激光管寿命与功耗积分：按 `LASER‰ × dt` 累计有效出光小时数与估算耗电（Wh），定期落盘；
  5. 设备健康度评分（0–100）及与云端 MQTT Shadow `desired.rules` 的安全双向同步。
"""
from __future__ import annotations

import collections
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

DEFAULT_EDGE_RULES_PATH = Path.home() / ".config" / "mt-laser-device" / "edge_rules.json"
DEFAULT_ENERGY_PATH = Path.home() / ".config" / "mt-laser-device" / "laser_energy.json"

DEFAULT_EDGE_RULES_CONFIG: dict[str, Any] = {
    "enabled": True,
    "temp_fan_on_c": 42.0,
    "temp_estop_c": 55.0,
    "temp_hysteresis_c": 3.0,
    "rh_warn_pct": 70.0,
    "rh_hysteresis_pct": 3.0,
    "motor_warn_ma": 650,
    "motor_warn_sec": 5.0,
    "rated_laser_w": 40.0,
}

# 处于这些保护/回零状态时屏蔽常规高负载预警，防止堵转回零与急停误报
_MOTOR_EXEMPT_STATES = {"HOMING", "Z_HOME", "HOME", "ESTOP", "FAULT"}


def _parse_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().upper()
    if not s or s in ("NA", "NAN", "NONE", "--"):
        return None
    try:
        v = float(s)
        if v != v:  # NaN
            return None
        return v
    except (TypeError, ValueError):
        return None


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def sanitize_rules_config(raw: dict[str, Any] | None, base: dict[str, Any] | None = None) -> dict[str, Any]:
    """校验并钳位边缘规则配置，确保二级急停温度严格高于一级联动温度。"""
    cfg = dict(DEFAULT_EDGE_RULES_CONFIG if base is None else base)
    if isinstance(raw, dict):
        if "enabled" in raw:
            cfg["enabled"] = bool(raw["enabled"])
        if "temp_fan_on_c" in raw and _parse_float(raw["temp_fan_on_c"]) is not None:
            cfg["temp_fan_on_c"] = round(_clamp(float(raw["temp_fan_on_c"]), 25.0, 80.0), 1)
        if "temp_estop_c" in raw and _parse_float(raw["temp_estop_c"]) is not None:
            cfg["temp_estop_c"] = round(_clamp(float(raw["temp_estop_c"]), 35.0, 95.0), 1)
        if "temp_hysteresis_c" in raw and _parse_float(raw["temp_hysteresis_c"]) is not None:
            cfg["temp_hysteresis_c"] = round(_clamp(float(raw["temp_hysteresis_c"]), 1.0, 15.0), 1)
        if "rh_warn_pct" in raw and _parse_float(raw["rh_warn_pct"]) is not None:
            cfg["rh_warn_pct"] = round(_clamp(float(raw["rh_warn_pct"]), 30.0, 98.0), 1)
        if "rh_hysteresis_pct" in raw and _parse_float(raw["rh_hysteresis_pct"]) is not None:
            cfg["rh_hysteresis_pct"] = round(_clamp(float(raw["rh_hysteresis_pct"]), 1.0, 15.0), 1)
        if "motor_warn_ma" in raw and _parse_float(raw["motor_warn_ma"]) is not None:
            cfg["motor_warn_ma"] = int(round(_clamp(float(raw["motor_warn_ma"]), 200.0, 1800.0)))
        if "motor_warn_sec" in raw and _parse_float(raw["motor_warn_sec"]) is not None:
            cfg["motor_warn_sec"] = round(_clamp(float(raw["motor_warn_sec"]), 1.0, 60.0), 1)
        if "rated_laser_w" in raw and _parse_float(raw["rated_laser_w"]) is not None:
            cfg["rated_laser_w"] = round(_clamp(float(raw["rated_laser_w"]), 1.0, 200.0), 1)
    # 强制二级过温急停阈值至少高于一级排烟风扇阈值 3°C
    if cfg["temp_estop_c"] < cfg["temp_fan_on_c"] + 3.0:
        cfg["temp_estop_c"] = round(min(95.0, cfg["temp_fan_on_c"] + 3.0), 1)
    return cfg


class EdgeRulesEngine:
    """RDK X5 本地 1 Hz 边缘规则自治引擎。"""

    def __init__(
        self,
        controller,
        job_queue=None,
        *,
        config_path: str | Path | None = None,
        energy_path: str | Path | None = None,
        interval_s: float = 1.0,
        clock: Callable[[], float] | None = None,
    ):
        self.controller = controller
        self.job_queue = job_queue
        self.config_path = Path(config_path) if config_path else DEFAULT_EDGE_RULES_PATH
        self.energy_path = Path(energy_path) if energy_path else DEFAULT_ENERGY_PATH
        self.interval_s = max(0.2, min(5.0, float(interval_s)))
        self._clock = clock or time.monotonic

        self._lock = threading.RLock()
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._config: dict[str, Any] = dict(DEFAULT_EDGE_RULES_CONFIG)
        self._load_config()

        # 激光管寿命与功耗积分状态
        self._total_laser_sec: float = 0.0
        self._active_emission_sec: float = 0.0
        self._total_energy_wh: float = 0.0
        self._last_energy_save_mono: float = self._clock()
        self._energy_dirty: bool = False
        self._load_energy()

        # 实时评估状态机
        self._last_eval_mono: float | None = None
        self._temp_warn_active: bool = False
        self._temp_estop_active: bool = False
        self._humidity_warn: bool = False
        self._auto_fan_count: int = 0
        self._auto_estop_count: int = 0

        # 三轴电流滑动窗口与连续超限状态（3 秒短窗滤波去毛刺 + 连续超限 motor_warn_sec 计时）
        self._motor_win: dict[str, collections.deque[float]] = {
            "M1": collections.deque(maxlen=3),
            "M2": collections.deque(maxlen=3),
            "Z": collections.deque(maxlen=3),
        }
        self._motor_peak: dict[str, float] = {"M1": 0.0, "M2": 0.0, "Z": 0.0}
        self._motor_over_sec: dict[str, float] = {"M1": 0.0, "M2": 0.0, "Z": 0.0}
        self._motor_warn_active: dict[str, bool] = {"M1": False, "M2": False, "Z": False}

        self._last_temp_c: float | None = None
        self._last_rh_pct: float | None = None
        self._health_score: int = 100

        self._stopping = False
        self._stop_ev = threading.Event()
        self._thread: threading.Thread | None = None

    # ==================== 配置与持久化 ====================

    def _load_config(self) -> None:
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._config = sanitize_rules_config(raw)
        except (OSError, ValueError, TypeError):
            self._config = dict(DEFAULT_EDGE_RULES_CONFIG)

    def _save_config(self) -> bool:
        with self._lock:
            payload = dict(self._config)
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.config_path)
            if os.name != "nt":
                os.chmod(self.config_path, 0o600)
            return True
        except OSError:
            return False

    def _load_energy(self) -> None:
        try:
            raw = json.loads(self.energy_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._total_laser_sec = max(0.0, float(raw.get("total_laser_sec", 0.0)))
                self._active_emission_sec = max(0.0, float(raw.get("active_emission_sec", 0.0)))
                self._total_energy_wh = max(0.0, float(raw.get("total_energy_wh", 0.0)))
        except (OSError, ValueError, TypeError):
            pass

    def save_energy(self) -> bool:
        with self._lock:
            payload = {
                "total_laser_sec": round(self._total_laser_sec, 3),
                "active_emission_sec": round(self._active_emission_sec, 3),
                "total_energy_wh": round(self._total_energy_wh, 4),
                "updated_at": round(time.time(), 3),
            }
            self._energy_dirty = False
            self._last_energy_save_mono = self._clock()
        try:
            self.energy_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.energy_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.energy_path)
            return True
        except OSError:
            return False

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._config)

    def update_config(self, patch: dict[str, Any], *, persist: bool = True) -> dict[str, Any]:
        """安全更新并持久化规则配置（仅修改阈值，绝不主动驱动电机或激光）。"""
        with self._lock:
            self._config = sanitize_rules_config(patch, base=self._config)
            out = dict(self._config)
        if persist:
            self._save_config()
        return out

    def add_event_listener(self, cb: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def remove_event_listener(self, cb: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if cb in self._listeners:
                self._listeners.remove(cb)

    # ==================== 后台运行生命周期 ====================

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping = False
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="edge-rules")
        self._thread.start()

    def stop(self) -> None:
        self._stopping = True
        self._stop_ev.set()
        if self._thread is not None:
            self._thread.join(timeout=2.5)
            self._thread = None
        if self._energy_dirty:
            self.save_energy()

    def _loop(self) -> None:
        while not self._stopping:
            try:
                self.tick()
            except Exception:
                pass
            self._stop_ev.wait(timeout=self.interval_s)

    def tick(self) -> list[dict[str, Any]]:
        if self.controller is None:
            return []
        snap = self.controller.snapshot()
        return self.evaluate(snap)

    # ==================== 核心安全执行与规则评估 ====================

    def _trigger_auto_fan(self) -> None:
        if self.controller is None:
            return
        try:
            if hasattr(self.controller, "set_fan"):
                self.controller.set_fan(True)
            elif hasattr(self.controller, "set_fan_sync"):
                self.controller.set_fan_sync(True)
        except Exception:
            pass

    def _trigger_overtemp_estop(self) -> None:
        if self.job_queue is not None:
            try:
                self.job_queue.abort_active(emergency=True)
            except Exception:
                pass
        if self.controller is not None:
            try:
                self.controller.stop_motion(emergency=True)
            except Exception:
                pass
        self._trigger_auto_fan()

    def _emit_events(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        with self._lock:
            listeners = list(self._listeners)
        for ev in events:
            for cb in listeners:
                try:
                    cb(ev)
                except Exception:
                    pass

    def evaluate(self, snapshot: dict[str, Any], *, now_mono: float | None = None) -> list[dict[str, Any]]:
        """对单次控制器快照执行全量规则评估，返回本周期新产生的事件列表。"""
        now = float(self._clock() if now_mono is None else now_mono)
        tel = snapshot.get("telemetry") if isinstance(snapshot.get("telemetry"), dict) else {}
        conn = str(snapshot.get("connection") or "").lower()
        is_ready = conn == "ready"
        state = str(tel.get("STATE") or tel.get("ST") or "IDLE").upper()
        temp_c = _parse_float(tel.get("TEMP"))
        rh_pct = _parse_float(tel.get("RH"))
        laser_pm = _parse_float(tel.get("LASER")) or 0.0
        fan_on = str(tel.get("FAN") or "0") == "1"
        org_valid = str(tel.get("ORG") or "0") == "1" or (
            str(tel.get("XH") or "0") == "1"
            and str(tel.get("YH") or "0") == "1"
            and str(tel.get("ZH") or "0") == "1"
        )
        currents = {
            "M1": _parse_float(tel.get("M1C")),
            "M2": _parse_float(tel.get("M2C")),
            "Z": _parse_float(tel.get("ZC")),
        }

        events: list[dict[str, Any]] = []
        need_fan = False
        need_estop = False
        should_save_energy = False

        with self._lock:
            cfg = dict(self._config)
            dt = 0.0 if self._last_eval_mono is None else max(0.0, now - self._last_eval_mono)
            self._last_eval_mono = now
            # 防止系统休眠或时钟跳变产生异常 dt
            eff_dt = min(dt, 5.0)

            self._last_temp_c = temp_c
            self._last_rh_pct = rh_pct

            # 1. 激光管寿命与功耗积分（即使规则关闭也持续累计）
            if is_ready and eff_dt > 0.0 and laser_pm > 0.0:
                ratio = _clamp(laser_pm / 1000.0, 0.0, 1.0)
                self._total_laser_sec += ratio * eff_dt
                self._active_emission_sec += eff_dt
                self._total_energy_wh += (ratio * float(cfg["rated_laser_w"]) * eff_dt) / 3600.0
                self._energy_dirty = True
                if now - self._last_energy_save_mono >= 30.0:
                    should_save_energy = True

            if cfg.get("enabled", True) and is_ready:
                # 2. 温度两级联动（带迟滞防抖）
                if temp_c is not None:
                    t_fan = float(cfg["temp_fan_on_c"])
                    t_estop = float(cfg["temp_estop_c"])
                    t_hyst = float(cfg["temp_hysteresis_c"])

                    # 一级：自动开排烟风扇
                    if (not self._temp_warn_active) and temp_c >= t_fan:
                        self._temp_warn_active = True
                        if not fan_on:
                            need_fan = True
                            self._auto_fan_count += 1
                        events.append(
                            {
                                "event_type": "over_temp_warn",
                                "severity": "WARN",
                                "title": "舱内温度偏高，已联动排烟散热",
                                "detail": f"当前舱温 {temp_c:.1f}°C ≥ 预警阈值 {t_fan:.1f}°C，已确保排烟风扇开启",
                                "fields": {"temp_c": round(temp_c, 1), "threshold_c": t_fan, "fan_triggered": not fan_on},
                            }
                        )
                    elif self._temp_warn_active and temp_c <= (t_fan - t_hyst):
                        self._temp_warn_active = False

                    # 二级：严重过温急停保护
                    if (not self._temp_estop_active) and temp_c >= t_estop:
                        self._temp_estop_active = True
                        need_estop = True
                        self._auto_estop_count += 1
                        events.append(
                            {
                                "event_type": "over_temp",
                                "severity": "CRITICAL",
                                "title": "严重过温保护触发，已边缘自治急停",
                                "detail": f"当前舱温 {temp_c:.1f}°C ≥ 急停阈值 {t_estop:.1f}°C，已切断激光并中止活动打印任务",
                                "fields": {"temp_c": round(temp_c, 1), "threshold_c": t_estop},
                            }
                        )
                    elif self._temp_estop_active and temp_c <= (t_estop - t_hyst):
                        self._temp_estop_active = False

                # 3. 环境湿度受潮提醒（带迟滞）
                if rh_pct is not None:
                    rh_lim = float(cfg["rh_warn_pct"])
                    rh_hyst = float(cfg["rh_hysteresis_pct"])
                    if (not self._humidity_warn) and rh_pct >= rh_lim:
                        self._humidity_warn = True
                        events.append(
                            {
                                "event_type": "humidity_warn",
                                "severity": "WARN",
                                "title": "环境湿度偏高，注意材料受潮",
                                "detail": f"当前湿度 {rh_pct:.1f}%RH ≥ {rh_lim:.1f}%RH，建议适当微调雕刻功率/速度",
                                "fields": {"rh_pct": round(rh_pct, 1), "threshold_pct": rh_lim},
                            }
                        )
                    elif self._humidity_warn and rh_pct <= (rh_lim - rh_hyst):
                        self._humidity_warn = False

                # 4. 三轴闭环电机相电流健康监测
                m_lim = float(cfg["motor_warn_ma"])
                m_sec = float(cfg["motor_warn_sec"])
                in_exempt = state in _MOTOR_EXEMPT_STATES
                for axis, cur_ma in currents.items():
                    if cur_ma is None or cur_ma < 0.0:
                        continue
                    win = self._motor_win[axis]
                    if in_exempt:
                        # 回零/急停/故障保护态下不将堵转电流混入常规运行滑动窗口，杜绝退出回零后误报
                        win.clear()
                        self._motor_over_sec[axis] = 0.0
                        continue
                    win.append(cur_ma)
                    if cur_ma > self._motor_peak[axis]:
                        self._motor_peak[axis] = cur_ma
                    avg_ma = sum(win) / len(win)

                    if avg_ma >= m_lim:
                        # 首次超过阈值按单次周期增量，避免跳变
                        inc = eff_dt if eff_dt > 0.0 else self.interval_s
                        self._motor_over_sec[axis] += inc
                        if (not self._motor_warn_active[axis]) and self._motor_over_sec[axis] >= m_sec:
                            self._motor_warn_active[axis] = True
                            events.append(
                                {
                                    "event_type": "motor_load_warn",
                                    "severity": "WARN",
                                    "title": f"电机 {axis} 相电流持续偏高预警",
                                    "detail": (
                                        f"{axis} 相电流滑动均值 {avg_ma:.0f} mA 持续超限({m_lim:.0f} mA) "
                                        f"达 {self._motor_over_sec[axis]:.1f}s（峰值 {self._motor_peak[axis]:.0f} mA），建议检查传动阻力"
                                    ),
                                    "fields": {
                                        "axis": axis,
                                        "avg_ma": round(avg_ma, 1),
                                        "peak_ma": round(self._motor_peak[axis], 1),
                                        "threshold_ma": int(m_lim),
                                        "duration_s": round(self._motor_over_sec[axis], 1),
                                    },
                                }
                            )
                    else:
                        self._motor_over_sec[axis] = 0.0
                        if self._motor_warn_active[axis] and avg_ma <= m_lim * 0.85:
                            self._motor_warn_active[axis] = False

            # 5. 综合设备健康度评分（0–100）
            score = 100
            if not is_ready:
                score -= 40
            if state in ("ESTOP", "FAULT"):
                score -= 35
            if self._temp_estop_active:
                score -= 30
            elif self._temp_warn_active:
                score -= 12
            if self._humidity_warn:
                score -= 8
            warn_axes = sum(1 for v in self._motor_warn_active.values() if v)
            score -= min(24, warn_axes * 12)
            if is_ready and not org_valid:
                score -= 5
            self._health_score = int(_clamp(score, 0, 100))

        # 在锁外执行物理保护动作与事件分发，避免潜在死锁
        if need_estop:
            self._trigger_overtemp_estop()
        elif need_fan:
            self._trigger_auto_fan()

        if should_save_energy:
            self.save_energy()

        if events:
            self._emit_events(events)
        return events

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            motors = {}
            for ax in ("M1", "M2", "Z"):
                win = self._motor_win[ax]
                avg_ma = round(sum(win) / len(win), 1) if win else 0.0
                motors[ax] = {
                    "avg_ma": avg_ma,
                    "peak_ma": round(self._motor_peak[ax], 1),
                    "over_sec": round(self._motor_over_sec[ax], 1),
                    "warn": bool(self._motor_warn_active[ax]),
                }
            return {
                "enabled": bool(self._config.get("enabled", True)),
                "temp_c": round(self._last_temp_c, 1) if self._last_temp_c is not None else None,
                "rh_pct": round(self._last_rh_pct, 1) if self._last_rh_pct is not None else None,
                "temp_warn_active": self._temp_warn_active,
                "temp_estop_active": self._temp_estop_active,
                "humidity_warn": self._humidity_warn,
                "motor_warn_axes": [ax for ax, active in self._motor_warn_active.items() if active],
                "motors": motors,
                "auto_fan_count": self._auto_fan_count,
                "auto_estop_count": self._auto_estop_count,
                "energy": {
                    "total_laser_sec": round(self._total_laser_sec, 1),
                    "total_laser_hours": round(self._total_laser_sec / 3600.0, 4),
                    "active_emission_sec": round(self._active_emission_sec, 1),
                    "total_energy_wh": round(self._total_energy_wh, 3),
                },
                "health_score": self._health_score,
            }
