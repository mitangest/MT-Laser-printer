"""Device controller; one worker owns USB, independent of Qt and networking."""
from __future__ import annotations

import copy
import math
import threading
import time
from collections import deque
from pathlib import Path
from .protocol import (
    APP_PID, BOOT_PID, validate_image,
    format_aim_command, format_z_goto_command, format_print_seg_batch,
    format_eng_begin, format_eng_fin,
)
from .usb_link import UsbLink, BootLink, discover, open_device, fields, LinkError, Rejected, Interrupted


Z_MAX_DOWN_MM = 56.0
Z_IDLE_PARK_MM = -1.0  # Z 轴常态待机停靠位（1 mm 下离顶零，避免在 0.0 mm 处周期性电流过高）
Z_IDLE_PARK_RPM = 35

# 故障演练急停锁定期间仅放行的安全停机/警示外设/只读查询指令白名单（严禁一切电机运动与激光出光）
_FAULT_DRILL_LOCK_SAFE_CMDS = frozenset({
    "ESTOP",
    "STOP",
    "HOLD=STOP",
    "Z_HOLD=STOP",
    "LASER=0",
    "AIM=OFF",
    "FAN=0",
    "FAN=1",
    "PRINT_ABORT",
    "JOB=ABORT",
    "PRINT_STAT",
    "PING",
    "INFO",
    "Z_CFG",
    "MPID",
    "MDRV",
})
_FAULT_DRILL_LOCK_SAFE_PREFIXES = ("RGB=", "BUZZ=")


def _is_cmd_allowed_under_fault_drill_lock(command: str) -> bool:
    clean = str(command or "").strip().upper()
    if clean in _FAULT_DRILL_LOCK_SAFE_CMDS:
        return True
    return any(clean.startswith(prefix) for prefix in _FAULT_DRILL_LOCK_SAFE_PREFIXES)

DEFAULT_Z_CONFIG = {
    "HRPM": 40,
    "HMA": 300,
    "HMS": 60,
    "HSLR": 300,
    "HTMO": 20000,
    "HBACK": 2.0,
    "PRPM": 25,
    "PMA": 250,
    "PMS": 60,
    "PMAX": Z_MAX_DOWN_MM,
    "PRET": 2.0,
    "XYMA": 900,
    "XYMS": 80,
    "PITCH": 12.0,
    "NVM": 0,
    "SKEW": 0.0,
    "SHZ": 10.0,
    "RLAG": 2.0,
    "RBL": 0.0,
}

DEFAULT_MOTOR_PID = {
    "M1MS": 16,
    "M2MS": 16,
    "M1V": 0,
    "M1KP": 18000,
    "M1KI": 10,
    "M1KD": 18000,
    "M2V": 0,
    "M2KP": 18000,
    "M2KI": 10,
    "M2KD": 18000,
}

DEFAULT_MOTOR_DRV = {
    "M1CV": 0,
    "M1FW": 0,
    "M1HW": 0,
    "M1PM": 2,
    "M1MS": 16,
    "M1IP": 1,
    "M1OM": 1000,
    "M1LM": 2000,
    "M1PW": 8,
    "M2CV": 0,
    "M2FW": 0,
    "M2HW": 0,
    "M2PM": 2,
    "M2MS": 16,
    "M2IP": 1,
    "M2OM": 1000,
    "M2LM": 2000,
    "M2PW": 8,
}

Z_CFG_INT_BOUNDS = {
    "HRPM": (10, 200),
    "HMA": (50, 1000),
    "HMS": (1, 200),
    "HSLR": (10, 600),
    "HTMO": (2000, 60000),
    "PRPM": (8, 150),
    "PMA": (50, 1000),
    "PMS": (1, 200),
    "XYMA": (50, 1000),
    "XYMS": (1, 200),
}

Z_CFG_FLOAT_BOUNDS = {
    "HBACK": (0.0, 20.0),
    "PMAX": (5.0, 300.0),
    "PRET": (0.0, 50.0),
    "SKEW": (-0.1000, 0.1000),
    "SHZ": (5.0, 30.0),
    "RLAG": (0.0, 25.0),
    "RBL": (0.0, 3.0),
}

Z_CFG_FLOAT_DECIMALS = {
    "SKEW": 4,
    "RBL": 2,
}


def calc_phase_lag_two_speed(v1_mms, d1_mm, v2_mms, d2_mm, base_rlag_ms=0.0, base_rbl_mm=0.0):
    """由两组不同扫描速度下的双向标尺齐平档读数，精确分离纯时间延迟 RLAG(ms) 与机械双向回差 RBL(mm)。

    物理模型：双向总错位 D(v) = RBL + 2 * (RLAG / 1000) * v
      - ΔRLAG_ms = (d2 - d1) / (2 * (v2 - v1)) * 1000
      - ΔRBL_mm  = (v2 * d1 - v1 * d2) / (v2 - v1)
    支持传入当前设备参数 (base_rlag_ms, base_rbl_mm) 直接叠加，无需先清零。
    """
    v1, d1 = float(v1_mms), float(d1_mm)
    v2, d2 = float(v2_mms), float(d2_mm)
    b_lag, b_bl = float(base_rlag_ms), float(base_rbl_mm)
    if not all(math.isfinite(x) for x in (v1, d1, v2, d2, b_lag, b_bl)):
        raise ValueError("输入数值必须为有效数字")
    if v1 < 10.0 or v2 < 10.0 or v1 > 100.0 or v2 > 100.0:
        raise ValueError("标定速度须在 10..100 mm/s 范围内")
    if abs(v2 - v1) < 5.0:
        raise ValueError("两组标定速度差须至少 5 mm/s（推荐 30 与 60 mm/s）")

    delta_lag_ms = ((d2 - d1) / (2.0 * (v2 - v1))) * 1000.0
    delta_bl_mm = (v2 * d1 - v1 * d2) / (v2 - v1)
    new_lag = b_lag + delta_lag_ms
    new_bl = b_bl + delta_bl_mm

    # 若受微小测量误差影响算出负机械回差，则钳位 RBL=0 并按两点最小二乘重算纯时间延迟 RLAG
    if new_bl < 0.0:
        new_bl = 0.0
        # 最小化 sum((2*v_i*(new_lag/1000) - D_i)^2)，其中 D_i = d_i + b_bl + 2*v_i*(b_lag/1000)
        tot1 = d1 + b_bl + 2.0 * v1 * (b_lag * 0.001)
        tot2 = d2 + b_bl + 2.0 * v2 * (b_lag * 0.001)
        new_lag = ((v1 * tot1 + v2 * tot2) / (2.0 * (v1 * v1 + v2 * v2))) * 1000.0

    new_lag = max(0.0, min(25.0, new_lag))
    new_bl = max(0.0, min(3.0, new_bl))
    return round(new_lag, 1), round(new_bl, 2)


def calc_skew_from_diagonals(ac_mm, bd_mm, width_mm=None, height_mm=None):
    """Klipper 风格对角线正交斜切反推公式。

    参数：
      ac_mm: 左上→右下对角线实测长度 (mm)
      bd_mm: 左下→右上对角线实测长度 (mm)
      width_mm, height_mm: 可选，若测量对象为矩形则传入理论宽与高；缺省按正方形精确求解。
    返回：
      (skew_xy, angle_deg)，正值表示左下↔右上 (BD>AC) 拉长。
    """
    ac = float(ac_mm)
    bd = float(bd_mm)
    if not (math.isfinite(ac) and math.isfinite(bd) and ac > 1.0 and bd > 1.0):
        raise ValueError("对角线 AC/BD 长度必须大于 1 mm")
    if width_mm is not None and height_mm is not None:
        w = float(width_mm)
        h = float(height_mm)
        if not (math.isfinite(w) and math.isfinite(h) and w > 1.0 and h > 1.0):
            raise ValueError("矩形宽高必须大于 1 mm")
        sin_th = (bd * bd - ac * ac) / (4.0 * w * h)
        if abs(sin_th) >= 0.5:
            raise ValueError("实测对角线差值过大，请核对测量数据")
        th = math.asin(sin_th)
        skew = math.tan(th)
    else:
        # 正方形精确化简：sin(θ)=(BD²-AC²)/(BD²+AC²), tan(θ)=(BD²-AC²)/(2*AC*BD)
        skew = (bd * bd - ac * ac) / (2.0 * ac * bd)
        th = math.atan(skew)
    if not (-0.1000 <= skew <= 0.1000):
        raise ValueError(f"计算斜切量 {skew:+.4f} 超出软件安全补偿上限 (±0.1000 ≈ ±5.7°)，请先机械调正皮带")
    return round(skew, 4), round(math.degrees(th), 2)


def parse_motor_pid_fields(raw, base=None):
    """解析 STM32 ACK 中的 MPID 细分与位置环 PID 字段。"""
    result = dict(DEFAULT_MOTOR_PID if base is None else base)
    if not isinstance(raw, dict):
        return result
    for key in DEFAULT_MOTOR_PID:
        if key in raw:
            try:
                result[key] = int(round(float(raw[key])))
            except (TypeError, ValueError):
                pass
    return result


def parse_motor_drv_fields(raw, base=None):
    """解析 STM32 ACK 中的 MDRV 驱动诊断字段（0x42 + 0x1F）。"""
    result = dict(DEFAULT_MOTOR_DRV if base is None else base)
    if not isinstance(raw, dict):
        return result
    for key in DEFAULT_MOTOR_DRV:
        if key in raw:
            try:
                result[key] = int(round(float(raw[key])))
            except (TypeError, ValueError):
                pass
    return result


def parse_z_config_fields(raw, base=None):
    """解析 STM32 ACK 中的 Z_CFG 参数字段并合并到默认值。"""
    result = dict(DEFAULT_Z_CONFIG if base is None else base)
    if not isinstance(raw, dict):
        return result
    for key in Z_CFG_INT_BOUNDS:
        if key in raw:
            try:
                result[key] = int(round(float(raw[key])))
            except (TypeError, ValueError):
                pass
    for key in ("HBACK", "PMAX", "PRET", "PITCH", "SKEW", "SHZ", "RLAG", "RBL"):
        if key in raw:
            try:
                val = float(raw[key])
                if math.isfinite(val):
                    dec = Z_CFG_FLOAT_DECIMALS.get(key, 1)
                    result[key] = round(val, dec)
            except (TypeError, ValueError):
                pass
    if "NVM" in raw:
        try:
            result["NVM"] = 1 if int(raw["NVM"]) != 0 else 0
        except (TypeError, ValueError):
            pass
    return result


def parse_rgb_telemetry(raw):
    """解析 STM32 遥测中的 RGB=<MODE>-<RRGGBB>-<BRI>-<OVR> 字段。"""
    default = {"mode": "AUTO", "hex": "1E9E6E", "r": 30, "g": 158, "b": 110, "bri": 90, "override": "NONE"}
    if not raw or not isinstance(raw, str):
        return default
    parts = raw.split("-")
    if len(parts) != 4:
        return default
    mode, hex_str, bri_str, ovr = parts
    if mode not in ("OFF", "AUTO", "SOLID", "BREATH") or len(hex_str) != 6:
        return default
    try:
        r = int(hex_str[0:2], 16)
        g = int(hex_str[2:4], 16)
        b = int(hex_str[4:6], 16)
        bri = max(0, min(255, int(bri_str)))
    except ValueError:
        return default
    if ovr not in ("NONE", "LASER", "ESTOP", "JOB"):
        ovr = "NONE"
    return {"mode": mode, "hex": hex_str.upper(), "r": r, "g": g, "b": b, "bri": bri, "override": ovr}


class DeviceController:
    UI_LEASE = 0.5          # 触屏长按点动期间严格 0.5 s 界面失活急停保护
    IDLE_UI_LEASE = 2.5     # 非长按期间放宽至 2.5 s，避免大文件切片校验/弹窗重绘误触发急停
    UPGRADE_UI_LEASE = 3.0
    HOLD_LEASE = 0.25
    REMOTE_HOLD_LEASE = 0.90     # 远程网页/局域网按住连移默认租约，兼容公网 RTT 且维持亚秒级断联自动停机
    REMOTE_HOLD_MAX_LEASE = 1.50
    TELEMETRY_LEASE = 0.8

    def __init__(self, serial_number=None, port=None, finder=discover, opener=open_device,
                 clock=time.monotonic, auto_home_on_first_connect=False,
                 boot_home_marker_path=None):
        self.serial_number, self.port_name = serial_number, port
        self.finder, self.opener, self.clock = finder, opener, clock
        self.lock = threading.RLock()
        self.quit = threading.Event()
        self.wake_evt = threading.Event()
        self.thread = None
        self.link = None
        self.ui_seen = -math.inf
        self.hold = None
        self.hold_lease = self.HOLD_LEASE
        self.hold_seen = -math.inf
        self.hold_sent = -math.inf
        self.pending = None
        self.sync_req = None
        self.urgent = None
        self.epoch = 0
        self.last_request = 0.0
        self.connected_at = -math.inf
        self.next_connect = 0.0
        self.upgrade = None
        self._event_listeners = []
        self._auto_home_on_first_connect = bool(auto_home_on_first_connect)
        self._boot_home_marker_path = Path(boot_home_marker_path) if boot_home_marker_path else None
        # 若本次系统上电周期（tmpfs XDG_RUNTIME_DIR）已完成过首连校准，仅重启 UI 服务时不再重复触发
        self._boot_auto_home_done = bool(
            self._boot_home_marker_path is not None and self._boot_home_marker_path.exists()
        )
        self._boot_auto_home_due_at = None
        self._home_all_active = False
        self._pending_z_park_at = None
        self._job_session_active = False
        self._sleep_only_inhibited = False
        self._fault_drill_prev_inhibited = None
        self.state = dict(connection="disconnected", message="等待 USB 设备", port="",
                          serial="", info={}, telemetry={}, telemetry_at=-math.inf,
                          z_config=dict(DEFAULT_Z_CONFIG), z_config_seq=0,
                          motor_pid=dict(DEFAULT_MOTOR_PID), motor_pid_seq=0,
                          motor_drv=dict(DEFAULT_MOTOR_DRV), motor_drv_seq=0,
                          inhibited=False, busy=False, progress=0, upgrade_done=False,
                          sleeping=False, local_maintenance_lock=False,
                          fault_drill_locked=False, fault_drill_lock_reason="")
        self.log = deque(maxlen=300)

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._run, name="usb-device", daemon=True)
            self.thread.start()

    def pulse(self):
        with self.lock:
            self.ui_seen = self.clock()

    def snapshot(self):
        with self.lock:
            result = copy.deepcopy(self.state)
            result["fresh"] = bool(result["telemetry"]) and self.clock() - result["telemetry_at"] < self.TELEMETRY_LEASE
            result["logs"] = list(self.log)
            return result

    def _update(self, **values):
        with self.lock:
            self.state.update(values)

    def _message(self, text):
        with self.lock:
            self.state["message"] = text
            self.log.append(time.strftime("%H:%M:%S ") + text)

    def add_event_listener(self, callback):
        with self.lock:
            if callback not in self._event_listeners:
                self._event_listeners.append(callback)

    def remove_event_listener(self, callback):
        with self.lock:
            if callback in self._event_listeners:
                self._event_listeners.remove(callback)

    def _emit_event(self, code, detail, kv):
        with self.lock:
            listeners = list(self._event_listeners)
        for cb in listeners:
            try:
                cb(code, detail, kv)
            except Exception:
                pass

    def set_local_maintenance_lock(self, locked: bool):
        with self.lock:
            self.state["local_maintenance_lock"] = bool(locked)
            self._message("本地维护锁定已开启（屏蔽远端打印与操控）" if locked else "本地维护锁定已解除")

    def is_local_maintenance_locked(self) -> bool:
        with self.lock:
            return bool(self.state.get("local_maintenance_lock", False))

    def _frame(self, frame):
        if not frame:
            return
        if frame[0] == "TEL":
            values = fields(frame[1:])
            try:
                if not all(math.isfinite(float(values[k])) for k in ("X", "Y", "ZT")):
                    return
            except (KeyError, ValueError):
                return
            self._update(telemetry=values, telemetry_at=self.clock())
        elif frame[0] == "EVT":
            code = frame[1] if len(frame) > 1 else ""
            detail = ",".join(frame[2:])
            if code == "HOME_START":
                if detail == "XYZ":
                    self._home_all_active = True
                    self._pending_z_park_at = None
                    self._message("正在执行一键回零校准（先 Z 向上回零 → 再 XY 限位回零）…")
                else:
                    self._message(f"正在执行 {detail or 'XY'} 自动回零（左上角）…")
            elif code == "HOME_DONE":
                if detail == "XYZ":
                    self._home_all_active = False
                    if not self._job_session_active:
                        self._pending_z_park_at = self.clock() + 0.15
                    self._message("一键回零校准完成，XYZ 工作原点与防越界保护已激活")
                else:
                    self._message(f"{detail or 'XY'} 自动回零完成，工作原点已校准")
            elif code == "HOME_FAIL":
                self._home_all_active = False
                self._pending_z_park_at = None
                home_fail_map = {
                    "XY_OVERCURRENT": "XY 触发过流保护（请检查 PB1/PB0 限位开关是否失效或卡阻）",
                    "M1_NO_ACK": "M1 电机未应答回零运动指令（请检查 USART6 串口接线与电机供电）",
                    "M2_NO_ACK": "M2 电机未应答回零运动指令（请检查 USART3 串口接线与电机供电）",
                    "XY_NO_ACK": "XY 电机未应答回零运动指令（请检查电机供电与串口连线）",
                    "X_NOT_FOUND": "X 轴走满行程未触发 PB1 限位开关",
                    "Y_NOT_FOUND": "Y 轴走满行程未触发 PB0 限位开关",
                    "X_TIMEOUT": "X 轴回零超时",
                    "Y_TIMEOUT": "Y 轴回零超时",
                    "X_STUCK": "X 轴限位开关粘连未释放",
                    "Y_STUCK": "Y 轴限位开关粘连未释放",
                }
                self._message(f"自动回零失败：{home_fail_map.get(detail, detail or '请检查限位开关与电机参数')}")
            elif code == "HOME_ABORT":
                self._home_all_active = False
                self._pending_z_park_at = None
                self._message(f"自动回零已中止（{detail or 'STOP'}）")
            elif code == "HARD_LIMIT":
                self._message(f"触发硬件限位保护（{detail or 'XY'}），已停机")
            elif code == "OVERCURRENT":
                kv = fields(frame[3:]) if len(frame) > 3 else fields(frame[2:])
                ma_v = kv.get("MA", "—")
                m1_v = kv.get("M1", "—")
                m2_v = kv.get("M2", "—")
                self._message(f"触发 XY 过流防撞保护（峰值 {ma_v} mA，M1={m1_v} / M2={m2_v} mA），已关激光并急停！")
            elif code == "SOFT_LIMIT":
                if detail == "Z_ORIGIN":
                    self._message("已到达 Z 轴校准原点上限（0.0 mm），禁止继续上升以保护设备")
                elif detail == "Z_MIN":
                    self._message(f"已到达 Z 轴底板下限（-{Z_MAX_DOWN_MM:.1f} mm），禁止继续下降以保护设备")
                elif detail in ("X_MIN", "Y_MIN", "XY_MIN"):
                    self._message(f"已到达已校准原点边界（{detail}），禁止越过原点以保护设备")
                else:
                    self._message(f"已到达工作台最大行程边界（{detail or 'LIMIT'}），已保护停机")
            elif code == "ORIGIN_CLEARED":
                self._message("已清除 XYZ 原点标定与防越界限位")
            elif code == "MDRV_REHOME_REQ":
                self._message("XY 驱动细分已切换，原点标定已自动清除，请重新执行一键回零校准")
            elif code == "Z_HOME_START":
                self._message(f"正在执行 Z 轴向上碰撞回零（{detail or '0x9A'}）…")
            elif code == "Z_HOME_DONE":
                kv = fields(frame[2:])
                parts = []
                if "N" in kv:
                    parts.append(f"{kv['N']} 次轻触确认")
                if "MA" in kv:
                    parts.append(f"峰值 {kv['MA']} mA")
                tag = f"（{'，'.join(parts)}）" if parts else ""
                if (not self._home_all_active) and (not self._job_session_active):
                    self._pending_z_park_at = self.clock() + 0.15
                self._message(f"Z 轴向上回零完成，已设顶部零点{tag}")
            elif code == "Z_HOME_FAIL":
                self._pending_z_park_at = None
                self._message(f"Z 轴向上回零失败：{detail or '请检查电机与碰撞阈值'}")
            elif code == "Z_HOME_ABORT":
                self._pending_z_park_at = None
                self._message(f"Z 轴向上回零已中止（{detail or 'STOP'}）")
            elif code == "Z_GOTO_FAIL":
                self._message(f"Z 轴精准定位失败：{detail or '驱动无应答，请检查电机连线与使能状态'}")
            elif code == "PRINT_PAUSED":
                self._message(f"打印已暂停（{detail or 'PAUSED'}）")
            elif code == "PRINT_DONE":
                self._message(f"打印已完成（{detail or 'DONE'}）")
            elif code == "PRINT_UNDERRUN":
                self._message(f"打印队列欠载，已立即关光并暂停（{detail or 'UNDERRUN'}）")
            elif code == "PRINT_FAULT":
                self._message(f"打印触发安全故障停机：{detail or 'FAULT'}")
            elif code == "AIM_TIMEOUT":
                self._message("5% 弱光瞄准静止超过 30 秒，已自动关光")
            elif code == "OVER_TEMP":
                self._message(f"舱内温度过高（{detail or '>55°C'}），已强制关光并全速排烟！")
            else:
                self._message("设备事件：" + ",".join(frame[1:]))
            self._emit_event(code, detail, fields(frame[2:]))
            if code in ("LINK_TIMEOUT", "RX_OVERFLOW"):
                self.stop_motion(emergency=True)

    def _can_control(self):
        return (self.state["connection"] == "ready" and not self.state["inhibited"]
                and not self.state.get("fault_drill_locked")
                and not self.state["busy"] and not self.state["sleeping"]
                and self.pending is None
                and self.clock() - self.state["telemetry_at"] < self.TELEMETRY_LEASE)

    def is_fault_drill_locked(self) -> bool:
        """返回当前是否处于故障演练急停锁定态（非失联故障触发，锁定所有电机与激光）。"""
        with self.lock:
            return bool(self.state.get("fault_drill_locked", False))

    def fault_drill_lock_reason(self) -> str:
        with self.lock:
            return str(self.state.get("fault_drill_lock_reason") or "")

    def set_fault_drill_lock(self, locked: bool, reason: str = "") -> dict:
        """进入或解除故障演练急停锁（锁定期间禁止任何电机运动、激光出光及手动解锁）。"""
        flag = bool(locked)
        clean_reason = str(reason or "").strip() or "故障演练急停锁定"
        with self.lock:
            was_locked = bool(self.state.get("fault_drill_locked", False))
            if flag:
                if not was_locked:
                    self._fault_drill_prev_inhibited = bool(self.state.get("inhibited", False))
                self.pending = None
                self.hold = None
                self._pending_z_park_at = None
                self._job_session_active = False
                self._sleep_only_inhibited = False
                self._boot_auto_home_done = True
                self.state["inhibited"] = True
                self.state["fault_drill_locked"] = True
                self.state["fault_drill_lock_reason"] = clean_reason
                self._message(f"故障演练已急停锁定电机与激光：{clean_reason}")
                return {"locked": True, "was_locked": was_locked, "reason": clean_reason}

            prev_inh = self._fault_drill_prev_inhibited
            self._fault_drill_prev_inhibited = None
            self.state["fault_drill_locked"] = False
            self.state["fault_drill_lock_reason"] = ""
            if was_locked and prev_inh is False:
                self.state["inhibited"] = False
                self._sleep_only_inhibited = False
            if was_locked:
                self._message("故障演练急停锁定已解除，设备恢复待机")
            return {"locked": False, "was_locked": was_locked, "inhibited": bool(self.state["inhibited"])}

    def is_print_or_motion_active(self) -> bool:
        """判断当前是否处于打印会话（含前置回零/调高/光栅/矢量/暂停/后置冷却）或轴运动中。"""
        with self.lock:
            if self._job_session_active:
                return True
            tel = self.state.get("telemetry") or {}
            if tel.get("PR", "IDLE") in ("BUF", "RUN", "PAUSING", "PAUSED"):
                return True
            if tel.get("STATE", "IDLE") not in ("IDLE", ""):
                return True
            if tel.get("ZS", "IDLE") not in ("IDLE", ""):
                return True
            return False

    def enter_sleep(self, rgb_off=False):
        """Idle screen: keep the heartbeat and telemetry alive, lock motion.

        The lease is still renewed by the UI timer, so the machine keeps
        running; only new manual motion is refused until someone wakes the
        panel and confirms the operation lock. Any active manual laser output
        is immediately turned off so a beam is never left unattended.
        """
        with self.lock:
            if self.state["sleeping"]:
                return False
            # 打印作业（含前置回零、暂停与冷却）或任意轴运动期间严禁进入休眠，防止置 inhibited=True/epoch+=1 导致停打
            tel = self.state.get("telemetry") or {}
            print_or_motion = (
                self._job_session_active
                or tel.get("PR", "IDLE") in ("BUF", "RUN", "PAUSING", "PAUSED")
                or tel.get("STATE", "IDLE") not in ("IDLE", "")
                or tel.get("ZS", "IDLE") not in ("IDLE", "")
            )
            if print_or_motion:
                return False
            was_inhibited = bool(self.state["inhibited"])
            self.state["sleeping"] = True
            self.state["inhibited"] = True
            # 区分「单纯屏幕休眠锁」与「急停/断连/过流硬安全锁」：仅当休眠前未锁时标记为可授权唤醒
            self._sleep_only_inhibited = not was_inhibited
            self.pending = self.hold = None
            self.epoch += 1
            laser_active = (
                self.state["connection"] == "ready"
                and self.state["info"].get("LASER") == "1"
                and tel.get("LASER", "0") != "0"
            )
            want_rgb_off = (
                bool(rgb_off)
                and self.state["connection"] == "ready"
                and self.state["info"].get("RGB") == "1"
                and parse_rgb_telemetry(tel.get("RGB", "")).get("mode") != "OFF"
            )
            if laser_active and self.urgent not in ("ESTOP", "STOP", "HOLD=STOP", "Z_HOLD=STOP"):
                self.urgent = "LASER=0"
                if want_rgb_off:
                    self.pending = ("RGB=OFF", self.clock())
            elif want_rgb_off and self.urgent not in ("ESTOP", "STOP", "HOLD=STOP", "Z_HOLD=STOP", "LASER=0"):
                self.urgent = "RGB=OFF"
            self._message("面板进入休眠，激光已关且运动操作已锁定")
            return True

    def wake(self):
        with self.lock:
            if not self.state["sleeping"]:
                return False
            self.state["sleeping"] = False
            self._message("面板已唤醒；请确认设备后解除操作锁")
            return True

    def wake_for_authorized_print(self) -> bool:
        """管理员显式批准/下发打印时，若仅因无操作自动休眠锁定（无急停/断连等硬安全锁），自动唤醒并解除休眠锁。"""
        with self.lock:
            if self.state.get("fault_drill_locked"):
                return False
            if self.state["connection"] != "ready" or self.clock() - self.state["telemetry_at"] >= self.TELEMETRY_LEASE:
                return False
            if self.state["busy"] or self.urgent or self.hold:
                return False
            if not self._sleep_only_inhibited:
                return False
            self.state["sleeping"] = False
            self.state["inhibited"] = False
            self._sleep_only_inhibited = False
            if (self.state["info"].get("RGB") == "1"
                    and self.pending is None
                    and parse_rgb_telemetry(self.state["telemetry"].get("RGB", "")).get("mode") == "OFF"):
                self.pending = ("RGB=AUTO", self.clock())
                self.wake_evt.set()
            self._message("收到已授权打印任务，已自动唤醒面板并解除休眠锁")
            return True

    def unlock_controls(self):
        with self.lock:
            if self.state.get("fault_drill_locked"):
                reason = self.state.get("fault_drill_lock_reason") or "故障演练"
                self._message(f"故障急停锁定中（{reason}），请先在管理员端排除故障后再解除锁定")
                return False
            if self.state["connection"] != "ready" or self.clock() - self.state["telemetry_at"] >= self.TELEMETRY_LEASE:
                return False
            if self.state["busy"] or self.urgent or self.hold:
                return False
            self.state["inhibited"] = False
            self._sleep_only_inhibited = False
            if (self.state["info"].get("RGB") == "1"
                    and self.pending is None
                    and parse_rgb_telemetry(self.state["telemetry"].get("RGB", "")).get("override") == "ESTOP"):
                self.pending = ("RGB=RESUME", self.clock())
            self._message("本地操作锁已解除；没有恢复旧运动")
            return True

    def _submit(self, command):
        with self.lock:
            if self.state.get("fault_drill_locked"):
                reason = self.state.get("fault_drill_lock_reason") or "故障演练"
                self._message(f"故障急停锁定中（{reason}），已禁止电机运动与出光操作")
                return False
            if not self._can_control() or self.hold or self.urgent:
                self._message("当前不可操作，或上一条指令尚未完成")
                return False
            if self.state["telemetry"].get("STATE") != "IDLE" or self.state["telemetry"].get("ZS") != "IDLE":
                self._message("请先停止当前运动")
                return False
            self.pending = (command, self.clock())
            return True

    def step(self, dx, dy, rpm):
        if not all(math.isfinite(v) for v in (dx, dy)) or not 8 <= rpm <= 220:
            return False
        with self.lock:
            tel = self.state["telemetry"]
            if tel.get("XH") == "1" and "X" in tel:
                try:
                    nx = float(tel["X"]) + dx
                except ValueError:
                    nx = None
                if nx is not None and nx < -0.005:
                    self._message("禁止越过已校准 X 原点（0.0 mm），操作已拦截")
                    return False
                if nx is not None and nx > 280.005:
                    self._message("目标超出 X 最大行程（280.0 mm），操作已拦截")
                    return False
            if tel.get("YH") == "1" and "Y" in tel:
                try:
                    ny = float(tel["Y"]) + dy
                except ValueError:
                    ny = None
                if ny is not None and ny < -0.005:
                    self._message("禁止越过已校准 Y 原点（0.0 mm），操作已拦截")
                    return False
                if ny is not None and ny > 180.005:
                    self._message("目标超出 Y 最大行程（180.0 mm），操作已拦截")
                    return False
        # No unbounded burst queue: only one command can wait/execute.
        return self._submit(f"STEP={dx:.3f},{dy:.3f},{int(rpm)}")

    def goto(self, x, y, rpm):
        with self.lock:
            if self.state["telemetry"].get("ORG") != "1":
                self._message("请先设置 XY 工作原点")
                return False
        if not all(math.isfinite(v) for v in (x, y)) or not (0 <= x <= 280 and 0 <= y <= 180 and 8 <= rpm <= 220):
            self._message("目标超出工作范围")
            return False
        return self._submit(f"GOTO={x:.3f},{y:.3f},{int(rpm)}")

    def set_origin(self, mode):
        if mode not in ("XY", "X", "Y", "Z", "CLEAR"):
            return False
        with self.lock:
            if self.state["telemetry"].get("STATE") != "IDLE" or self.state["telemetry"].get("ZS") != "IDLE":
                self._message("请先停止运动，再设置工作原点")
                return False
        return self._submit("Z_ZERO" if mode == "Z" else f"SET_ZERO={mode}")

    def home_xy(self, axes="XY"):
        axes_up = str(axes).upper()
        if axes_up not in ("XY", "X", "Y"):
            self._message("仅支持 XY / X / Y 自动回零（暂不含 Z 轴）")
            return False
        with self.lock:
            if self.state["info"].get("LIM") != "1":
                self._message("当前 STM32 固件不支持限位自动回零，请先升级固件")
                return False
        return self._submit(f"HOME={axes_up}")

    def home_all(self):
        with self.lock:
            if self.state["info"].get("LIM") != "1" or self.state["info"].get("Z_CUR") != "1":
                self._message("当前 STM32 固件不支持 XYZ 一键回零校准，请先升级固件")
                return False
            self._boot_auto_home_done = True
        return self._submit("HOME=XYZ")

    def home_all_sync(self) -> dict:
        """经唯一 USB 工作线程同步触发 XYZ 一键回零校准（供打印任务前置校准使用）。"""
        with self.lock:
            if self.state["info"].get("LIM") != "1" or self.state["info"].get("Z_CUR") != "1":
                raise Rejected("当前 STM32 固件不支持 XYZ 一键回零校准，请先升级固件")
            self._boot_auto_home_done = True
        return self.execute_sync("HOME=XYZ")

    def job_session_start(self) -> dict:
        """通知 STM32 开启整打印任务会话（响唯一 1 声开始音 + 灯光全程锁定作业态 + 禁止自动休眠）。"""
        with self.lock:
            self._job_session_active = True
            self._boot_auto_home_done = True
            has_job = self.state["info"].get("JOB") == "1"
        if not has_job:
            return {}
        return self.execute_sync("JOB=START")

    def job_session_end(self) -> dict:
        """通知 STM32 结束整打印任务会话（响唯一 1 声完成音 + 灯光退出作业态 + 恢复空闲休眠）。"""
        with self.lock:
            self._job_session_active = False
            has_job = self.state["info"].get("JOB") == "1"
        if not has_job:
            return {}
        return self.execute_sync("JOB=END", allow_inhibited=True)

    def job_session_abort(self) -> dict:
        """通知 STM32 异常中止整打印任务会话（静音并立即退出作业态灯光）。"""
        with self.lock:
            self._job_session_active = False
            has_job = self.state["info"].get("JOB") == "1"
        if not has_job:
            return {}
        return self.execute_sync("JOB=ABORT", allow_inhibited=True)

    def home_z(self):
        with self.lock:
            if self.state["info"].get("Z_CUR") != "1":
                self._message("当前 STM32 固件不支持 Z 轴电流回零，请先升级固件")
                return False
        return self._submit("Z_HOME")

    def query_z_config(self):
        with self.lock:
            if (self.state["connection"] != "ready" or self.state["busy"] or self.state["sleeping"]
                    or self.clock() - self.state["telemetry_at"] >= self.TELEMETRY_LEASE):
                self._message("当前不可读取 Z 轴参数")
                return False
            if self.state["info"].get("Z_CUR") != "1":
                self._message("当前 STM32 固件不支持 Z 轴电流参数调试，请先升级固件")
                return False
            if self.pending is not None or self.urgent is not None:
                self._message("上一条指令尚未完成")
                return False
            self.pending = ("Z_CFG", self.clock())
            return True

    def set_z_config(self, **params):
        if not params:
            return False
        tokens = []
        for raw_key, val in params.items():
            key = str(raw_key).upper()
            if key in Z_CFG_INT_BOUNDS:
                lo, hi = Z_CFG_INT_BOUNDS[key]
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                    self._message(f"Z 轴参数 {key} 数值无效")
                    return False
                iv = int(round(val))
                if not lo <= iv <= hi:
                    self._message(f"Z 轴参数 {key} 超出范围 ({lo}..{hi})")
                    return False
                tokens.append(f"{key}={iv}")
            elif key in Z_CFG_FLOAT_BOUNDS:
                lo, hi = Z_CFG_FLOAT_BOUNDS[key]
                dec = Z_CFG_FLOAT_DECIMALS.get(key, 1)
                if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                    self._message(f"Z 轴参数 {key} 数值无效")
                    return False
                fv = round(float(val), dec)
                if not lo <= fv <= hi:
                    self._message(f"Z 轴参数 {key} 超出范围 ({lo:.{dec}f}..{hi:.{dec}f})")
                    return False
                tokens.append(f"{key}={fv:.{dec}f}")
            else:
                self._message(f"未知的 Z 轴参数：{key}")
                return False
        cmd = "Z_CFG=" + ",".join(tokens)
        with self.lock:
            if not self._can_control() or self.hold or self.urgent:
                self._message("当前不可修改 Z 轴参数，或上一条指令尚未完成")
                return False
            if self.state["info"].get("Z_CUR") != "1":
                self._message("当前 STM32 固件不支持 Z 轴电流参数调试，请先升级固件")
                return False
            if self.state["telemetry"].get("STATE") != "IDLE" or self.state["telemetry"].get("ZS") != "IDLE":
                self._message("电机运动中，无法修改阈值参数")
                return False
            self.pending = (cmd, self.clock())
            return True

    def query_motor_pid(self):
        with self.lock:
            if (self.state["connection"] != "ready" or self.state["busy"] or self.state["sleeping"]
                    or self.clock() - self.state["telemetry_at"] >= self.TELEMETRY_LEASE):
                self._message("当前不可读取电机 PID")
                return False
            if self.state["info"].get("MPID") != "1":
                self._message("当前 STM32 固件不支持电机 PID 读取，请先升级固件")
                return False
            if self.state["telemetry"].get("STATE") != "IDLE":
                self._message("电机运动中，无法读取 PID")
                return False
            if self.pending is not None or self.urgent is not None:
                self._message("上一条指令尚未完成")
                return False
            self.pending = ("MPID", self.clock())
            return True

    def set_motor_pid(self, kp, ki, kd, save=False, target="XY"):
        try:
            kp_i = int(round(float(kp)))
            ki_i = int(round(float(ki)))
            kd_i = int(round(float(kd)))
        except (TypeError, ValueError):
            self._message("PID 参数数值无效")
            return False
        if not (1000 <= kp_i <= 200000 and 0 <= ki_i <= 10000 and 0 <= kd_i <= 200000):
            self._message("PID 参数超出安全范围（Kp: 1000..200000, Ki: 0..10000, Kd: 0..200000）")
            return False
        tgt = str(target or "XY").upper()
        if tgt not in ("XY", "1", "2"):
            self._message("目标电机无效，仅支持 XY / 1 / 2")
            return False
        save_i = 1 if save else 0
        cmd = f"MPID=KP={kp_i},KI={ki_i},KD={kd_i},SAVE={save_i},M={tgt}"
        with self.lock:
            if not self._can_control() or self.hold or self.urgent:
                self._message("当前不可修改电机 PID，或上一条指令尚未完成")
                return False
            if self.state["info"].get("MPID") != "1":
                self._message("当前 STM32 固件不支持电机 PID 调优，请先升级固件")
                return False
            if self.state["telemetry"].get("STATE") != "IDLE":
                self._message("电机运动中，无法修改 PID 参数")
                return False
            self.pending = (cmd, self.clock())
            self.wake_evt.set()
            return True

    def query_motor_drv(self):
        """查询 XY 双电机驱动诊断配置（0x42 + 0x1F）。"""
        with self.lock:
            if (self.state["connection"] != "ready" or self.state["busy"] or self.state["sleeping"]
                    or self.clock() - self.state["telemetry_at"] >= self.TELEMETRY_LEASE):
                self._message("当前不可读取电机驱动诊断信息")
                return False
            if self.state["info"].get("MDRV") != "1":
                self._message("当前 STM32 固件不支持 MDRV 驱动诊断，请先升级固件")
                return False
            if self.state["telemetry"].get("STATE") != "IDLE":
                self._message("电机运动中，无法读取驱动诊断信息")
                return False
            if self.pending is not None or self.urgent is not None:
                self._message("上一条指令尚未完成")
                return False
            self.pending = ("MDRV", self.clock())
            self.wake_evt.set()
            return True

    def set_motor_microstep(self, mstep, save=False):
        """同步修改 XY 双电机细分数（支持 8/16/32/64/128，固件改后自动清原点）。"""
        try:
            ms_i = int(round(float(mstep)))
        except (TypeError, ValueError):
            self._message("细分数无效")
            return False
        if ms_i not in (8, 16, 32, 64, 128):
            self._message("仅支持 8 / 16 / 32 / 64 / 128 细分")
            return False
        save_i = 1 if save else 0
        cmd = f"MDRV=MS={ms_i},SAVE={save_i}"
        with self.lock:
            if not self._can_control() or self.hold or self.urgent:
                self._message("当前不可修改电机细分，或上一条指令尚未完成")
                return False
            if self.state["info"].get("MDRV") != "1":
                self._message("当前 STM32 固件不支持 MDRV 细分切换，请先升级固件")
                return False
            if self.state["telemetry"].get("STATE") != "IDLE":
                self._message("电机运动中，无法修改细分数")
                return False
            self.pending = (cmd, self.clock())
            self.wake_evt.set()
            return True

    def set_motor_loop_mode(self, closed, open_ma=None, save=False):
        """切换 XY 双电机开环/闭环模式（默认 SAVE=0 仅 RAM，断电自动恢复闭环）。"""
        mode_str = "CLOSED" if closed else "OPEN"
        parts = [f"MODE={mode_str}"]
        if open_ma is not None:
            try:
                oma_i = int(round(float(open_ma)))
            except (TypeError, ValueError):
                self._message("开环电流数值无效")
                return False
            if not 400 <= oma_i <= 1800:
                self._message("开环电流超出安全范围（400..1800 mA）")
                return False
            parts.append(f"OMA={oma_i}")
        parts.append(f"SAVE={1 if save else 0}")
        cmd = "MDRV=" + ",".join(parts)
        with self.lock:
            if not self._can_control() or self.hold or self.urgent:
                self._message("当前不可切换电机开闭环模式，或上一条指令尚未完成")
                return False
            if self.state["info"].get("MDRV") != "1":
                self._message("当前 STM32 固件不支持 MDRV 模式切换，请先升级固件")
                return False
            if self.state["telemetry"].get("STATE") != "IDLE":
                self._message("电机运动中，无法切换开闭环模式")
                return False
            self.pending = (cmd, self.clock())
            self.wake_evt.set()
            return True

    def enable(self, value):
        return self._submit("EN=1" if value else "EN=0")

    def set_fan(self, enabled):
        flag = bool(enabled)
        with self.lock:
            if self.state["connection"] != "ready" or self.state["busy"] or self.state["sleeping"]:
                self._message("当前不可控制排烟风扇")
                return False
            if self.clock() - self.state["telemetry_at"] >= self.TELEMETRY_LEASE:
                self._message("设备遥测已失效，无法控制排烟风扇")
                return False
            if self.state["info"].get("FAN") != "1":
                self._message("当前 STM32 固件不支持排烟风扇控制，请先升级固件")
                return False
            if flag and self.state["inhibited"]:
                self._message("当前处于操作锁状态，请先解除操作锁")
                return False
            if self.pending is not None or self.urgent is not None:
                self._message("上一条指令尚未完成")
                return False
            self.pending = ("FAN=1" if flag else "FAN=0", self.clock())
            return True

    def set_laser(self, permille):
        if isinstance(permille, bool) or not isinstance(permille, int) or not 0 <= permille <= 1000:
            self._message("激光强度必须在 0..1000（0.0%–100.0%）范围内")
            return False
        with self.lock:
            if self.state["connection"] != "ready" or self.state["busy"]:
                self._message("当前不可控制激光")
                return False
            if self.state["info"].get("LASER") != "1":
                self._message("当前 STM32 固件不支持激光强度调节，请先升级固件")
                return False
            if permille == 0:
                # 关闭激光始终最高优先级，即使处于运动或操作锁状态也立即下发
                if self.pending and self.pending[0].startswith("LASER="):
                    self.pending = None
                if self.urgent not in ("ESTOP", "STOP", "HOLD=STOP", "Z_HOLD=STOP"):
                    self.epoch += 1
                    self.urgent = "LASER=0"
                return True
            if not self._can_control() or self.hold or self.urgent:
                self._message("当前不可调节激光，或上一条指令尚未完成")
                return False
            if self.state["telemetry"].get("STATE") != "IDLE" or self.state["telemetry"].get("ZS") != "IDLE":
                self._message("请先停止运动，再开启或调节激光强度")
                return False
            self.pending = (f"LASER={permille}", self.clock())
            return True

    def set_rgb(self, mode, r=0, g=0, b=0, brightness=None):
        mode_up = str(mode).upper()
        if mode_up not in ("OFF", "AUTO", "SOLID", "BREATH", "BRI", "RESUME"):
            self._message("无效的灯光模式")
            return False
        for ch in (r, g, b):
            if isinstance(ch, bool) or not isinstance(ch, int) or not 0 <= ch <= 255:
                self._message("RGB 通道值必须为 0..255 的整数")
                return False
        if brightness is not None:
            if isinstance(brightness, bool) or not isinstance(brightness, int) or not 0 <= brightness <= 255:
                self._message("灯光亮度必须为 0..255 的整数")
                return False
        if mode_up == "BRI" and brightness is None:
            self._message("缺少亮度数值")
            return False
        with self.lock:
            if self.state["connection"] != "ready" or self.state["busy"] or (self.state["sleeping"] and mode_up != "OFF"):
                self._message("当前不可控制 WS2812B 灯光")
                return False
            if self.clock() - self.state["telemetry_at"] >= self.TELEMETRY_LEASE:
                self._message("设备遥测已失效，无法控制灯光")
                return False
            if self.state["info"].get("RGB") != "1":
                self._message("当前 STM32 固件不支持 WS2812B 灯光控制，请先升级固件")
                return False
            if mode_up not in ("OFF", "RESUME") and self.state["inhibited"]:
                self._message("当前处于操作锁状态，请先解除操作锁")
                return False
            if self.pending is not None or self.urgent is not None:
                self._message("上一条指令尚未完成")
                return False
            if mode_up in ("OFF", "RESUME"):
                cmd = f"RGB={mode_up}"
            elif mode_up == "AUTO":
                cmd = "RGB=AUTO" if brightness is None else f"RGB=AUTO,{brightness}"
            elif mode_up == "BRI":
                cmd = f"RGB=BRI,{brightness}"
            else:
                cmd = f"RGB={mode_up},{r},{g},{b}" if brightness is None else f"RGB={mode_up},{r},{g},{b},{brightness}"
            self.pending = (cmd, self.clock())
            self.wake_evt.set()
            return True

    def execute_sync(self, command: str, timeout: float = 2.0, allow_inhibited: bool = False):
        """经唯一 USB 工作线程同步下发命令并返回 ACK 字段字典，失败抛 Rejected/LinkError。"""
        done = threading.Event()
        box = [None, None]
        with self.lock:
            if self.state["connection"] != "ready":
                raise LinkError("STM32 USB 未就绪")
            if self.state["busy"] and self.upgrade is not None:
                raise LinkError("设备正在升级固件")
            if self.state.get("fault_drill_locked") and not _is_cmd_allowed_under_fault_drill_lock(command):
                reason = self.state.get("fault_drill_lock_reason") or "故障演练"
                raise Rejected(f"故障急停锁定中（{reason}），已禁止执行 {command.split('=', 1)[0]}")
            if not allow_inhibited and self.state["inhibited"]:
                raise Rejected("设备处于操作锁状态")
            if self.sync_req is not None:
                raise LinkError("已有同步命令正在执行")
            self.sync_req = (command, done, box)
        self.wake_evt.set()
        if not done.wait(timeout=timeout):
            with self.lock:
                if self.sync_req is not None and self.sync_req[1] is done:
                    self.sync_req = None
            raise LinkError(f"等待命令 {command.split('=', 1)[0]} 应答超时")
        if box[1] is not None:
            raise box[1]
        reply = box[0]
        return fields(reply[3:]) if reply and len(reply) > 3 else {}

    def aim(self, enabled: bool, permille: int = 50, sync: bool = False):
        """开关 5% 激光弱光瞄准（固件硬限幅 5..50 千分比）。"""
        cmd = format_aim_command(enabled, permille)
        if sync:
            return self.execute_sync(cmd, allow_inhibited=not enabled)
        with self.lock:
            if self.state["connection"] != "ready" or self.state["busy"]:
                return False
            if self.state["info"].get("AIM") != "1":
                self._message("当前 STM32 固件不支持 5% 弱光瞄准，请先升级固件")
                return False
            if not enabled:
                if self.urgent not in ("ESTOP", "STOP"):
                    self.urgent = "AIM=OFF"
                    self.wake_evt.set()
                return True
            if not self._can_control() or self.hold or self.urgent:
                return False
            self.pending = (cmd, self.clock())
            self.wake_evt.set()
            return True

    def z_goto(self, z_mm: float, rpm: int = 40, sync: bool = False):
        """精准控制 Z 轴绝对高度（-56.0..0.0 mm，8..150 rpm）。"""
        cmd = format_z_goto_command(z_mm, rpm)
        if sync:
            return self.execute_sync(cmd)
        return self._submit(cmd)

    def print_begin(self, job_id: int, total_segments: int, min_power: int = 0) -> dict:
        cmd = f"PRINT_BEGIN={int(job_id)},{int(total_segments)},{int(min_power)}"
        return self.execute_sync(cmd)

    def print_set_min_power(self, job_id: int, min_power: int) -> dict:
        clamped = max(0, min(1000, int(min_power)))
        cmd = f"PRINT_MIN_PWR={int(job_id)},{clamped}"
        return self.execute_sync(cmd)

    def print_seg_batch(self, job_id: int, seg1_id: int, segments) -> tuple[dict, int]:
        cmd, packed = format_print_seg_batch(job_id, seg1_id, segments)
        return self.execute_sync(cmd), packed

    def print_start(self, job_id: int) -> dict:
        return self.execute_sync(f"PRINT_START={int(job_id)}")

    def print_pause(self, job_id: int) -> dict:
        return self.execute_sync(f"PRINT_PAUSE={int(job_id)}", allow_inhibited=True)

    def print_resume(self, job_id: int) -> dict:
        return self.execute_sync(f"PRINT_RESUME={int(job_id)}")

    def print_fin(self, job_id: int) -> dict:
        return self.execute_sync(f"PRINT_FIN={int(job_id)}")

    def print_abort(self) -> dict:
        return self.execute_sync("PRINT_ABORT", allow_inhibited=True)

    def print_stat(self) -> dict:
        return self.execute_sync("PRINT_STAT", allow_inhibited=True)

    def eng_begin(
        self,
        job_id: int,
        total_rows: int,
        rpm: int,
        max_permille: int,
        overscan_um: int,
        backlash_um: int = 0,
        sweep_mode: int = 0,
        scan_axis: int = 0,
    ) -> dict:
        cmd = format_eng_begin(
            job_id, total_rows, rpm, max_permille, overscan_um, backlash_um, sweep_mode, scan_axis=scan_axis
        )
        return self.execute_sync(cmd)

    def eng_row_packet(self, cmd: str) -> dict:
        return self.execute_sync(cmd)

    def eng_fin(self, job_id: int) -> dict:
        return self.execute_sync(format_eng_fin(job_id))

    def set_fan_sync(self, enabled: bool) -> dict:
        return self.execute_sync("FAN=1" if enabled else "FAN=0", allow_inhibited=not enabled)

    def goto_sync(self, x: float, y: float, rpm: int = 80) -> dict:
        if not (0.0 <= x <= 280.0 and 0.0 <= y <= 180.0 and 8 <= rpm <= 220):
            raise ValueError("GOTO coordinates out of bounds")
        return self.execute_sync(f"GOTO={x:.3f},{y:.3f},{int(rpm)}")

    def begin_hold(self, axis, direction, rpm, lease_s=None):
        xy_dirs = ("U", "D", "L", "R", "UL", "UR", "DL", "DR")
        if (axis == "XY" and direction not in xy_dirs) or (axis == "Z" and direction not in ("U", "D")):
            return False
        if axis not in ("XY", "Z") or not 8 <= rpm <= (220 if axis == "XY" else 300):
            return False
        eff_lease = self.HOLD_LEASE
        if lease_s is not None:
            try:
                eff_lease = max(self.HOLD_LEASE, min(self.REMOTE_HOLD_MAX_LEASE, float(lease_s)))
            except (TypeError, ValueError):
                eff_lease = self.HOLD_LEASE
        with self.lock:
            if self.state.get("fault_drill_locked"):
                reason = self.state.get("fault_drill_lock_reason") or "故障演练"
                self._message(f"故障急停锁定中（{reason}），已禁止点动电机")
                return False
            if not self._can_control() or self.urgent or self.hold:
                return False
            tel = self.state["telemetry"]
            if tel.get("STATE") != "IDLE" or tel.get("ZS") != "IDLE":
                return False
            # 原点与行程防越界前置保护（含斜方向 UL/UR/DL/DR，与 STM32 固件硬拦截双向兜底）
            if axis == "Z" and tel.get("ZH") == "1":
                try:
                    zm = float(tel["ZM"]) if "ZM" in tel else float(tel["ZT"]) * 12.0
                except (KeyError, ValueError):
                    zm = None
                if direction == "U" and zm is not None and zm >= -0.02:
                    self._message("已到达 Z 轴校准原点上限（0.0 mm），禁止继续上升以保护设备")
                    return False
                if direction == "D" and zm is not None and zm <= -(Z_MAX_DOWN_MM - 0.02):
                    self._message(f"已到达 Z 轴底板下限（-{Z_MAX_DOWN_MM:.1f} mm），禁止继续下降以保护设备")
                    return False
            if axis == "XY":
                if "L" in direction and tel.get("XH") == "1" and "X" in tel:
                    try:
                        if float(tel["X"]) <= 0.02:
                            self._message("已到达已校准 X 原点（0.0 mm），禁止越过原点以保护设备")
                            return False
                    except ValueError:
                        pass
                if "U" in direction and tel.get("YH") == "1" and "Y" in tel:
                    try:
                        if float(tel["Y"]) <= 0.02:
                            self._message("已到达已校准 Y 原点（0.0 mm），禁止越过原点以保护设备")
                            return False
                    except ValueError:
                        pass
            self.hold = f"{'HOLD' if axis == 'XY' else 'Z_HOLD'}={direction},{int(rpm)}"
            self.hold_lease = eff_lease
            self.hold_seen = self.clock()
            self.hold_sent = -math.inf
        self.wake_evt.set()
        return True

    def renew_hold(self, lease_s=None):
        with self.lock:
            if not self.hold:
                return False
            if lease_s is not None:
                try:
                    self.hold_lease = max(self.HOLD_LEASE, min(self.REMOTE_HOLD_MAX_LEASE, float(lease_s)))
                except (TypeError, ValueError):
                    pass
            self.hold_seen = self.clock()
            return True

    def release_hold(self):
        with self.lock:
            if not self.hold:
                return
            # 正常松手下发轴级 HOLD=STOP / Z_HOLD=STOP 以保留平滑收口；显式“停止”与超时租约仍走 STOP 硬件强停
            stop_cmd = "Z_HOLD=STOP" if self.hold.startswith("Z_HOLD=") else "HOLD=STOP"
            self.hold = None
            self.hold_lease = self.HOLD_LEASE
            self.epoch += 1
            if self.urgent not in ("ESTOP", "STOP"):
                self.urgent = stop_cmd
        self.wake_evt.set()

    def stop_motion(self, emergency=False):
        with self.lock:
            self.pending = None
            self.hold = None
            self.hold_lease = self.HOLD_LEASE
            if self.sync_req is not None:
                _, done, box = self.sync_req
                self.sync_req = None
                box[1] = Interrupted("收到停机指令，同步请求已中止")
                done.set()
            if self.upgrade is not None:
                self.upgrade = None
                self.state["busy"] = False
            self.epoch += 1
            self.urgent = "ESTOP" if emergency or self.urgent == "ESTOP" else "STOP"
            if emergency:
                self.state["inhibited"] = True
                self._boot_auto_home_done = True
                self._job_session_active = False
                self._sleep_only_inhibited = False
        self.wake_evt.set()

    def _ui_lease_limit(self):
        return self.UI_LEASE if self.hold is not None else self.IDLE_UI_LEASE

    def _cancelled(self, epoch):
        with self.lock:
            return (self.quit.is_set() or epoch != self.epoch
                    or self.urgent is not None
                    or self.clock() - self.ui_seen > self._ui_lease_limit()
                    or (self.hold is not None and self.clock() - self.hold_seen > self.hold_lease))

    def _request(self, command):
        with self.lock:
            epoch = self.epoch
        result = self.link.request(command, cancel=lambda: self._cancelled(epoch))
        self.last_request = self.clock()
        return result

    def _disconnect(self, message):
        if self.link:
            try:
                self.link.close()
            except Exception:
                pass
            self.link = None
        with self.lock:
            if self.sync_req is not None:
                _, done, box = self.sync_req
                self.sync_req = None
                box[1] = LinkError(message)
                done.set()
            self.pending = self.hold = self.urgent = None
            self.epoch += 1
            self._job_session_active = False
            self._sleep_only_inhibited = False
            self.state.update(connection="disconnected", busy=False, inhibited=True,
                              telemetry_at=-math.inf)
        self.next_connect = self.clock() + 1
        self._message(message)

    def _emergency_then_disconnect(self, message):
        if self.link:
            try:
                self.link.request("ESTOP", timeout=0.12, retries=0)
            except Exception:
                message += "；未收到停机确认，USB 已断开"
        self._disconnect(message)

    def request_upgrade(self, path):
        # Read before queueing; content cannot change between check and upload.
        image = Path(path).read_bytes()
        validate_image(image)
        with self.lock:
            if self.state["connection"] not in ("ready", "bootloader") or self.state["busy"] or self.pending or self.hold or self.urgent:
                return False
            if self.state["connection"] == "ready" and (
                self.state["telemetry"].get("STATE") != "IDLE" or self.state["telemetry"].get("ZS") != "IDLE"
                or self.clock() - self.state["telemetry_at"] >= self.TELEMETRY_LEASE):
                self._message("设备必须空闲且状态有效才能升级")
                return False
            self.pending = self.hold = None
            self.upgrade = image
            self._sleep_only_inhibited = False
            self.state.update(busy=True, inhibited=True, upgrade_done=False)
            return True

    @staticmethod
    def _safe_close_port(port):
        if port is None:
            return
        try:
            port.dtr = False
        except Exception:
            pass
        try:
            port.close()
        except Exception:
            pass

    def _upgrade_cancelled(self):
        with self.lock:
            return (self.quit.is_set()
                    or self.urgent is not None
                    or self.clock() - self.ui_seen > self.UPGRADE_UI_LEASE)

    def _wait_device(self, pid, timeout=15, deadline=None):
        if deadline is None:
            deadline = self.clock() + timeout
        while self.clock() < deadline:
            if self._upgrade_cancelled():
                raise Interrupted("界面已失活或收到停机指令，升级中止")
            try:
                return self.finder(pid=pid, serial_number=self.serial_number)
            except FileNotFoundError:
                self.quit.wait(0.1)
        if pid == BOOT_PID:
            raise LinkError("等待设备进入引导模式超时，请检查 USB 连接后重试")
        raise LinkError("USB 设备未重新枚举为运行模式，请检查连接")

    def _flash(self, image):
        if not self.serial_number:
            raise LinkError("设备没有 USB 序列号，无法安全识别升级后的同一块板")
        cancel = self._upgrade_cancelled
        self._update(connection="upgrading", telemetry_at=-math.inf, progress=0,
                     message="正在请求设备进入引导模式…")
        if self.link:
            try:
                # OTA_ENTER 会让 STM32 急停、清串口并立即软断开 USB 切入引导模式；
                # 放宽应答超时，若发送后因 USB 已断开抛出传输异常，仍继续等待引导设备枚举
                self.link.request("OTA_ENTER", cancel=cancel, timeout=0.6, retries=1)
            except (Rejected, Interrupted):
                raise
            except Exception:
                self._update(message="已发送切换引导指令，正在等待设备进入引导模式…")
            finally:
                try:
                    self.link.close()
                except Exception:
                    pass
                self.link = None

        self._update(message="正在等待设备进入引导模式…")
        boot_deadline = self.clock() + 15.0
        boot = None
        port = None
        boot_info = None
        last_boot_err = None
        while self.clock() < boot_deadline:
            if cancel():
                raise Interrupted("升级已中止，设备可能处于引导模式，可重新完整升级")
            device = self._wait_device(BOOT_PID, deadline=boot_deadline)
            port = None
            try:
                port = self.opener(device)
                try:
                    if hasattr(port, "reset_input_buffer"):
                        port.reset_input_buffer()
                except Exception:
                    pass
                boot = BootLink(port, cancel=cancel, clock=self.clock)
                boot_info = boot.hello(timeout=0.8, retries=1)
                break
            except (Rejected, Interrupted):
                self._safe_close_port(port)
                raise
            except Exception as exc:
                # 新枚举的 /dev/ttyACM* 可能尚未完成 udev 授权或 ModemManager 释放，短间隔重试
                last_boot_err = exc
                self._safe_close_port(port)
                port = None
                boot = None
                self._update(message="已检测到引导设备，正在等待串口就绪…")
                self.quit.wait(0.15)
        if boot is None or boot_info is None:
            detail = f"（{last_boot_err}）" if last_boot_err else ""
            raise LinkError(f"连接引导模式串口超时{detail}，请重试升级")

        try:
            boot.flash(image, lambda p, msg: self._update(progress=p, message=msg), info=boot_info)
        finally:
            self._safe_close_port(port)

        self._update(progress=96, message="固件已写入，正在等待设备重启并恢复连接…")
        app_deadline = self.clock() + 18.0
        reconnected_device = None
        info = None
        last_app_err = None
        while self.clock() < app_deadline:
            if cancel():
                raise Interrupted("固件已写入，但等待运行模式重连被中止")
            device = self._wait_device(APP_PID, deadline=app_deadline)
            link = None
            try:
                app_port = self.opener(device)
                try:
                    if hasattr(app_port, "reset_input_buffer"):
                        app_port.reset_input_buffer()
                except Exception:
                    pass
                link = UsbLink(app_port, self._frame, self.clock)
                info = link.handshake(cancel)
                self.link = link
                reconnected_device = device
                break
            except (Rejected, Interrupted):
                if link is not None:
                    link.close()
                raise
            except Exception as exc:
                last_app_err = exc
                if link is not None:
                    link.close()
                self._update(message="设备已重启，正在等待运行模式串口就绪…")
                self.quit.wait(0.15)
        if self.link is None or reconnected_device is None or info is None:
            detail = f"（{last_app_err}）" if last_app_err else ""
            raise LinkError(f"固件已写入，但重新连接运行模式超时{detail}")

        self._update(connection="ready", info=info, port=reconnected_device.port, busy=False,
                     progress=100, upgrade_done=True)
        self.last_request = self.clock()
        self.connected_at = self.clock()
        self._message("固件升级完成，已重新握手；请检查状态后解除操作锁")

    def _connect(self):
        try:
            device = self.finder(serial_number=self.serial_number, port=self.port_name)
        except FileNotFoundError:
            try:
                boot = self.finder(pid=BOOT_PID, serial_number=self.serial_number)
            except FileNotFoundError:
                self._update(connection="disconnected", message="等待 STM32 USB 设备")
            else:
                self.serial_number = boot.serial or self.serial_number
                self._update(connection="bootloader", serial=boot.serial, port=boot.port,
                             message="设备处于引导模式；正常启动稍后连接，或进入维护升级")
            self.next_connect = self.clock() + 1
            return
        self.serial_number = device.serial or self.serial_number
        self._update(connection="connecting", port=device.port, serial=device.serial)
        self.link = UsbLink(self.opener(device), self._frame)
        info = self.link.handshake(lambda: self.quit.is_set() or self.clock() - self.ui_seen > self.IDLE_UI_LEASE)
        self.last_request = self.clock()
        self.connected_at = self.clock()
        self._update(connection="ready", info=info)
        if self.serial_number:
            self.port_name = None  # Reconnect by identity even if ttyACM/COM changes.
        self._message("USB 已连接，基础控制就绪")

    def _mark_boot_auto_home_done(self):
        self._boot_auto_home_done = True
        if self._boot_home_marker_path is not None:
            try:
                self._boot_home_marker_path.parent.mkdir(parents=True, exist_ok=True)
                self._boot_home_marker_path.write_text(f"{time.time():.0f}\n", encoding="utf-8")
            except OSError:
                pass

    def _cycle(self):
        now = self.clock()
        ui_expired = False
        with self.lock:
            if now - self.ui_seen > self._ui_lease_limit():
                ui_expired = True
                image = None
            else:
                image = self.upgrade
                self.upgrade = None
        # Never hold the state lock across serial IO: UI refresh/stop must stay responsive.
        if ui_expired:
            if self.link:
                self._emergency_then_disconnect("界面失活，已撤销运动")
            return
        if image is not None:
            try:
                self._flash(image)
            except Exception as exc:
                self._disconnect("升级未完成：" + str(exc))
            return
        if self.link is None:
            if now >= self.next_connect:
                self._connect()
            return
        with self.lock:
            if self.hold and now - self.hold_seen > self.hold_lease:
                self.stop_motion()
            urgent = self.urgent
            self.urgent = None
        if urgent:
            # No waiting for the ordinary request queue. An interrupted request
            # uses ESTOP and reconnect to discard its unknown result/session.
            self.link.request(urgent, timeout=0.12, retries=0)
            self.last_request = self.clock()
            if urgent == "ESTOP":
                self._message("急停已应答")
            elif urgent == "LASER=0":
                self._message("激光已关闭")
            elif urgent == "AIM=OFF":
                self._message("弱光瞄准已关闭")
            elif urgent == "RGB=OFF":
                self._message("灯光已关闭")
            else:
                self._message("停止指令已应答")
            return
        if now - max(self.state["telemetry_at"], self.connected_at) >= self.TELEMETRY_LEASE:
            raise LinkError("设备遥测已失效")
        with self.lock:
            sync_req = self.sync_req
            self.sync_req = None
        if sync_req is not None:
            cmd_str, done_evt, box = sync_req
            try:
                box[0] = self._request(cmd_str)
            except Rejected as exc:
                box[1] = exc
            except Exception as exc:
                box[1] = exc
                done_evt.set()
                raise
            done_evt.set()
            return
        with self.lock:
            if (self._auto_home_on_first_connect and not self._boot_auto_home_done
                    and self.state["connection"] == "ready"
                    and self.state["telemetry"]
                    and not self.state["inhibited"] and not self.state["busy"] and not self.state["sleeping"]
                    and self.pending is None and self.hold is None and self.urgent is None and self.sync_req is None):
                info = self.state.get("info") or {}
                tel = self.state.get("telemetry") or {}
                if info.get("LIM") != "1" or info.get("Z_CUR") != "1":
                    self._mark_boot_auto_home_done()
                elif tel.get("XH") == "1" and tel.get("YH") == "1" and tel.get("ZH") == "1":
                    # 设备本轮已校准完成，无需重复自动回零
                    self._mark_boot_auto_home_done()
                elif (tel.get("STATE") == "IDLE" and tel.get("ZS") == "IDLE"
                      and tel.get("PR", "IDLE") in ("IDLE", "DONE", "ABORT", "")):
                    if self._boot_auto_home_due_at is None:
                        self._boot_auto_home_due_at = now + 0.8
                    elif now >= self._boot_auto_home_due_at:
                        self._mark_boot_auto_home_done()
                        self.pending = ("HOME=XYZ", now)
                        self._message("首次上电连接就绪，正在自动执行一键回零校准 (XYZ)…")
            # 回零完成后若 Z 轴仍停在 0.0 mm（如旧版 STM32 固件），自动下移至 -1.0 mm 待机位防止周期性过流
            if (self._pending_z_park_at is not None and now >= self._pending_z_park_at
                    and self.state["connection"] == "ready"
                    and self.state["telemetry"]
                    and not self.state.get("fault_drill_locked")
                    and not self.state["busy"] and not self.state["sleeping"]
                    and not self._job_session_active
                    and self.pending is None and self.hold is None and self.urgent is None and self.sync_req is None):
                tel = self.state.get("telemetry") or {}
                if (tel.get("STATE") == "IDLE" and tel.get("ZS") == "IDLE"
                        and tel.get("ZH") == "1"
                        and tel.get("PR", "IDLE") in ("IDLE", "DONE", "ABORT", "")):
                    self._pending_z_park_at = None
                    try:
                        cur_zm = float(tel["ZM"]) if "ZM" in tel else float(tel["ZT"]) * 12.0
                    except (KeyError, ValueError, TypeError):
                        cur_zm = None
                    if cur_zm is not None and cur_zm > (Z_IDLE_PARK_MM + 0.15):
                        self.pending = (format_z_goto_command(Z_IDLE_PARK_MM, Z_IDLE_PARK_RPM), now)
                        self._message(f"回零完成，Z 轴自动停靠至 {Z_IDLE_PARK_MM:.1f} mm 防过流待机位")
            pending = self.pending
            self.pending = None
            hold = self.hold
            if pending:
                self.state["busy"] = True
        if pending:
            try:
                if now - pending[1] > 0.5:
                    self._message("操作已过期，未发送")
                else:
                    reply = self._request(pending[0])
                    if pending[0] == "Z_CFG" or pending[0].startswith("Z_CFG="):
                        parsed = parse_z_config_fields(fields(reply[3:]) if reply and len(reply) > 3 else {},
                                                       self.state.get("z_config"))
                        with self.lock:
                            self.state["z_config"] = parsed
                            self.state["z_config_seq"] = self.state.get("z_config_seq", 0) + 1
                        if pending[0] == "Z_CFG":
                            self._message("阈值参数已从设备读取" + ("（Flash 已保存）" if parsed.get("NVM") else ""))
                        else:
                            self._message("阈值已应用并写入 Flash（掉电不丢失）" if parsed.get("NVM") else "阈值已应用")
                    elif pending[0] == "MPID" or pending[0].startswith("MPID="):
                        parsed_pid = parse_motor_pid_fields(fields(reply[3:]) if reply and len(reply) > 3 else {},
                                                            self.state.get("motor_pid"))
                        with self.lock:
                            self.state["motor_pid"] = parsed_pid
                            self.state["motor_pid_seq"] = self.state.get("motor_pid_seq", 0) + 1
                        if pending[0] == "MPID":
                            self._message(
                                f"已读取 XY 电机 PID（M1:{parsed_pid['M1KP']}/{parsed_pid['M1KI']}/{parsed_pid['M1KD']}, "
                                f"M2:{parsed_pid['M2KP']}/{parsed_pid['M2KI']}/{parsed_pid['M2KD']}）"
                            )
                        else:
                            self._message("XY 电机位置环 PID 已更新并回读确认")
                    elif pending[0] == "MDRV" or pending[0].startswith("MDRV="):
                        parsed_drv = parse_motor_drv_fields(fields(reply[3:]) if reply and len(reply) > 3 else {},
                                                            self.state.get("motor_drv"))
                        with self.lock:
                            self.state["motor_drv"] = parsed_drv
                            self.state["motor_drv_seq"] = self.state.get("motor_drv_seq", 0) + 1
                            mp_cur = dict(self.state.get("motor_pid") or DEFAULT_MOTOR_PID)
                            if parsed_drv.get("M1CV"):
                                mp_cur["M1MS"] = parsed_drv["M1MS"]
                            if parsed_drv.get("M2CV"):
                                mp_cur["M2MS"] = parsed_drv["M2MS"]
                            self.state["motor_pid"] = mp_cur
                        if pending[0] == "MDRV":
                            self._message(
                                f"已读取 XY 驱动诊断（M1:{parsed_drv['M1MS']}细分/PM={parsed_drv['M1PM']}, "
                                f"M2:{parsed_drv['M2MS']}细分/PM={parsed_drv['M2PM']}）"
                            )
                        elif "MS=" in pending[0]:
                            self._message(
                                f"XY 细分已同步为 {parsed_drv['M1MS']}/{parsed_drv['M2MS']}，原点已清除，请重新一键回零"
                            )
                        else:
                            m1_mode = "闭环FOC" if parsed_drv.get("M1PM") == 2 else ("开环" if parsed_drv.get("M1PM") == 1 else str(parsed_drv.get("M1PM")))
                            self._message(f"XY 电机环路模式已切换并回读确认（当前：{m1_mode}）")
                    else:
                        self._message("操作已应答")
            finally:
                self._update(busy=False)
        elif hold and now - self.hold_sent >= 0.13:
            self._request(hold)
            self.hold_sent = self.clock()
        elif now - self.last_request >= 0.25:
            self._request("PING")
        else:
            self.link.poll()

    def _run(self):
        try:
            while not self.quit.is_set():
                try:
                    self._cycle()
                except Rejected as exc:
                    self.release_hold()
                    self._update(busy=False)
                    self._message("设备拒绝操作：" + str(exc))
                except Exception as exc:
                    self._emergency_then_disconnect(str(exc))
                self.wake_evt.wait(0.01)
                self.wake_evt.clear()
        finally:
            self._emergency_then_disconnect("设备面板已退出")

    def close(self):
        self.quit.set()
        self.wake_evt.set()
        if self.thread:
            self.thread.join(timeout=2)
