"""双模料高标定与 5% 激光矩形/异形多边形围栏标定管理模块。

职责：
  1. 持久化料高参数（auto_probe / manual_direct / manual_thickness、空台面基准、焦距偏置、当前焦面）。
  2. 持久化可打印围栏（矩形 2 点 / 3..32 点异形多边形、安全内缩边距与常用治具模板）。
  3. 管理 5% 弱光瞄准采点会话（开光 → 采点/撤销/清空 → 闭合校验 → 5% 沿边巡检 → 关光）。
"""
from __future__ import annotations

import copy
import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .mt_job import (
    MtJobError,
    WORK_X_MAX_MM,
    WORK_Y_MAX_MM,
    WORK_Z_MAX_MM,
    WORK_Z_MIN_MM,
    inset_polygon,
    is_simple_polygon,
    normalize_rect,
    polygon_area,
    polygon_centroid,
    region_polygon_hash,
)

DEFAULT_CALIB_PATH = Path.home() / ".config" / "mt-laser-device" / "calibration.json"


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _clamp_z(val: float) -> float:
    return round(max(WORK_Z_MIN_MM, min(WORK_Z_MAX_MM, float(val))), 3)


def _default_data() -> dict:
    return {
        "height": {
            "mode": "manual_direct",
            "z_bed_mm": WORK_Z_MIN_MM,
            "focal_offset_mm": 0.0,
            "material_thickness_mm": 3.0,
            "last_probe_z_mm": None,
            "z_focus_mm": None,
            "calibrated_at": "",
        },
        "region": {
            "enabled": False,
            "kind": "rect",
            "raw_points": [],
            "polygon": [],
            "inset_mm": 1.0,
            "area_mm2": 0.0,
            "region_hash": "",
            "preset_name": "",
            "updated_at": "",
            "presets": {},
        },
    }


class CalibrationError(ValueError):
    """标定参数、几何或设备状态异常。"""


class CalibrationManager:
    """线程安全的料高与围栏标定管理器。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else DEFAULT_CALIB_PATH
        self.lock = threading.RLock()
        self.data = _default_data()
        self.aim_session = {
            "active": False,
            "kind": "polygon",
            "permille": 50,
            "inset_mm": 1.0,
            "draft_points": [],
            "tracing": False,
            "message": "",
        }
        self._trace_cancel = threading.Event()
        self.load()

    # ======================== 持久化 ========================

    def load(self) -> None:
        with self.lock:
            base = _default_data()
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.data = base
                return
            if not isinstance(raw, dict):
                self.data = base
                return
            if isinstance(raw.get("height"), dict):
                base["height"].update(raw["height"])
            if isinstance(raw.get("region"), dict):
                base["region"].update(raw["region"])
            # 兜底重算 region_hash 与面积
            poly = base["region"].get("polygon") or []
            if poly:
                ok, _ = is_simple_polygon(poly)
                if ok:
                    base["region"]["area_mm2"] = round(polygon_area(poly), 2)
                    base["region"]["region_hash"] = region_polygon_hash(poly)
                else:
                    base["region"]["enabled"] = False
                    base["region"]["polygon"] = []
                    base["region"]["region_hash"] = ""
                    base["region"]["area_mm2"] = 0.0
            self.data = base

    def save(self) -> bool:
        with self.lock:
            payload = copy.deepcopy(self.data)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "height": copy.deepcopy(self.data["height"]),
                "region": copy.deepcopy(self.data["region"]),
                "aim_session": copy.deepcopy(self.aim_session),
            }

    def get_active_polygon(self) -> list[list[float]] | None:
        with self.lock:
            reg = self.data["region"]
            if reg.get("enabled") and len(reg.get("polygon", [])) >= 3:
                return copy.deepcopy(reg["polygon"])
            return None

    def get_region_hash(self) -> str:
        with self.lock:
            reg = self.data["region"]
            return str(reg.get("region_hash", "")) if reg.get("enabled") else ""

    def get_height_state(self) -> dict:
        with self.lock:
            return copy.deepcopy(self.data["height"])

    def region_centroid(self) -> tuple[float, float]:
        poly = self.get_active_polygon()
        if poly:
            return polygon_centroid(poly)
        return (WORK_X_MAX_MM * 0.5, WORK_Y_MAX_MM * 0.5)

    # ======================== 料高双模设定 ========================

    def set_focal_offset(self, offset_mm: float) -> dict:
        val = float(offset_mm)
        if not math.isfinite(val) or not -30.0 <= val <= 30.0:
            raise CalibrationError("焦距抬升偏置必须在 -30.0..30.0 mm 范围内")
        with self.lock:
            h = self.data["height"]
            h["focal_offset_mm"] = round(val, 3)
            if h["mode"] == "auto_probe" and h["last_probe_z_mm"] is not None:
                h["z_focus_mm"] = _clamp_z(h["last_probe_z_mm"] + val)
            elif h["mode"] == "manual_thickness":
                h["z_focus_mm"] = _clamp_z(h["z_bed_mm"] + h["material_thickness_mm"] + val)
            h["calibrated_at"] = _iso_now()
        self.save()
        return self.get_height_state()

    def set_bed_reference(self, z_bed_mm: float) -> dict:
        val = float(z_bed_mm)
        if not math.isfinite(val) or not (WORK_Z_MIN_MM - 0.01 <= val <= WORK_Z_MAX_MM + 0.01):
            raise CalibrationError(f"空台面基准必须在 [{WORK_Z_MIN_MM:.1f}, {WORK_Z_MAX_MM:.1f}] mm 内")
        with self.lock:
            h = self.data["height"]
            h["z_bed_mm"] = _clamp_z(val)
            if h["mode"] == "manual_thickness":
                h["z_focus_mm"] = _clamp_z(h["z_bed_mm"] + h["material_thickness_mm"] + h["focal_offset_mm"])
            h["calibrated_at"] = _iso_now()
        self.save()
        return self.get_height_state()

    def set_manual_direct(self, z_focus_mm: float) -> dict:
        val = float(z_focus_mm)
        if not math.isfinite(val) or not (WORK_Z_MIN_MM - 0.01 <= val <= WORK_Z_MAX_MM + 0.01):
            raise CalibrationError(f"工作焦面 Z 必须在 [{WORK_Z_MIN_MM:.1f}, {WORK_Z_MAX_MM:.1f}] mm 内")
        with self.lock:
            h = self.data["height"]
            h["mode"] = "manual_direct"
            h["z_focus_mm"] = _clamp_z(val)
            h["calibrated_at"] = _iso_now()
        self.save()
        return self.get_height_state()

    def latch_current_z_as_focus(self, controller) -> dict:
        snap = controller.snapshot()
        tel = snap.get("telemetry") or {}
        if snap.get("connection") != "ready" or not tel:
            raise CalibrationError("设备未连接或遥测不可用")
        try:
            zm = float(tel["ZM"]) if "ZM" in tel else float(tel["ZT"]) * 12.0
        except (KeyError, ValueError) as exc:
            raise CalibrationError("无法读取当前 Z 坐标") from exc
        return self.set_manual_direct(zm)

    def set_manual_thickness(self, thickness_mm: float) -> dict:
        val = float(thickness_mm)
        if not math.isfinite(val) or not (0.0 <= val <= abs(WORK_Z_MIN_MM)):
            raise CalibrationError(f"料板厚度必须在 0.0..{abs(WORK_Z_MIN_MM):.1f} mm 范围内")
        with self.lock:
            h = self.data["height"]
            h["mode"] = "manual_thickness"
            h["material_thickness_mm"] = round(val, 3)
            h["z_focus_mm"] = _clamp_z(h["z_bed_mm"] + val + h["focal_offset_mm"])
            h["calibrated_at"] = _iso_now()
        self.save()
        return self.get_height_state()

    def record_probe_result(self, z_probe_mm: float) -> dict:
        val = float(z_probe_mm)
        if not math.isfinite(val) or not (WORK_Z_MIN_MM - 0.01 <= val <= WORK_Z_MAX_MM + 0.01):
            raise CalibrationError("探针结果 Z 超出行程范围")
        with self.lock:
            h = self.data["height"]
            h["mode"] = "auto_probe"
            h["last_probe_z_mm"] = _clamp_z(val)
            h["z_focus_mm"] = _clamp_z(val + h["focal_offset_mm"])
            h["calibrated_at"] = _iso_now()
        self.save()
        return self.get_height_state()

    def wait_motion_idle(
        self,
        controller,
        timeout: float = 20.0,
        cancel_event: threading.Event | None = None,
        after_telemetry_at: float | None = None,
    ) -> None:
        """等待 STM32 XY 与 Z 轴均回到 IDLE。

        当传入 `after_telemetry_at`（且控制器快照包含 `telemetry_at` 时间戳）时，
        强制至少等待 1 帧晚于该时刻的新遥测到达，彻底消除刚发完 GOTO / Z_GOTO 时
        读到指令前旧缓存 `IDLE` 引发的 MOTION_BUSY / INTERLOCK 竞态。
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise CalibrationError("标定运动已取消")
            snap = controller.snapshot()
            if snap.get("connection") != "ready":
                raise CalibrationError("等待运动到位期间设备断开连接")
            tel_at = snap.get("telemetry_at")
            if (
                after_telemetry_at is not None
                and isinstance(tel_at, (int, float))
                and tel_at <= after_telemetry_at
            ):
                time.sleep(0.025)
                continue
            tel = snap.get("telemetry") or {}
            if tel.get("STATE") == "IDLE" and tel.get("ZS") == "IDLE":
                return
            time.sleep(0.03)
        raise CalibrationError("等待设备运动到位超时")

    def run_auto_probe(
        self,
        controller,
        probe_x_mm: float | None = None,
        probe_y_mm: float | None = None,
        move_to_focus: bool = True,
        timeout: float = 45.0,
    ) -> dict:
        """执行自动多触测高并按焦距偏置计算工作焦面（可选自动 Z_GOTO 就位）。"""
        snap = controller.snapshot()
        tel = snap.get("telemetry") or {}
        if snap.get("connection") != "ready":
            raise CalibrationError("设备未连接")
        if tel.get("ORG") != "1" or tel.get("ZH") != "1":
            raise CalibrationError("请先执行 XYZ 一键回零校准后再自动定料高")

        cx, cy = self.region_centroid()
        tx = cx if probe_x_mm is None else float(probe_x_mm)
        ty = cy if probe_y_mm is None else float(probe_y_mm)
        if not (0.0 <= tx <= WORK_X_MAX_MM and 0.0 <= ty <= WORK_Y_MAX_MM):
            raise CalibrationError("测高坐标超出工作台范围")

        # 1. 关光并移动到测高点（强制等待 ACK 后新鲜遥测确认 XY 已停稳，防止 Z_PROBE 报 MOTION_BUSY）
        controller.aim(False, sync=True)
        controller.goto_sync(tx, ty, rpm=80)
        after_goto_ts = controller.snapshot().get("telemetry_at")
        self.wait_motion_idle(controller, timeout=20.0, after_telemetry_at=after_goto_ts)

        # 2. 订阅事件并启动 Z_PROBE
        done_evt = threading.Event()
        result_box = {"ok": False, "z": None, "reason": ""}

        def _on_evt(code, detail, kv):
            if code == "Z_PROBE_DONE":
                try:
                    result_box["z"] = float(kv["Z"])
                    result_box["ok"] = True
                except (KeyError, ValueError):
                    result_box["reason"] = "测高返回格式异常"
                done_evt.set()
            elif code in ("Z_PROBE_FAIL", "Z_PROBE_ABORT", "ESTOP"):
                result_box["reason"] = detail or code
                done_evt.set()

        controller.add_event_listener(_on_evt)
        try:
            controller.probe_z_sync()
            if not done_evt.wait(timeout=timeout):
                raise CalibrationError("Z 轴自动测高超时")
        finally:
            controller.remove_event_listener(_on_evt)

        if not result_box["ok"] or result_box["z"] is None:
            raise CalibrationError(f"Z 轴自动测高失败：{result_box['reason'] or '未知原因'}")

        state = self.record_probe_result(result_box["z"])
        if move_to_focus and state.get("z_focus_mm") is not None:
            after_probe_ts = controller.snapshot().get("telemetry_at")
            self.wait_motion_idle(controller, timeout=15.0, after_telemetry_at=after_probe_ts)
            z_cmd = round(_clamp_z(state["z_focus_mm"]), 2)
            controller.z_goto(z_cmd, rpm=45, sync=True)
            after_z_ts = controller.snapshot().get("telemetry_at")
            self.wait_motion_idle(controller, timeout=15.0, after_telemetry_at=after_z_ts)
        return state

    # ======================== 5% 弱光标点与多边形围栏 ========================

    def aim_on(self, controller, permille: int = 50, kind: str | None = None, inset_mm: float | None = None) -> dict:
        if not isinstance(permille, int) or isinstance(permille, bool) or not 5 <= permille <= 50:
            raise CalibrationError("弱光瞄准功率必须在 5..50（0.5%–5.0%）范围内")
        controller.aim(True, permille=permille, sync=True)
        with self.lock:
            self.aim_session["active"] = True
            self.aim_session["permille"] = permille
            if kind in ("rect", "polygon"):
                self.aim_session["kind"] = kind
            if inset_mm is not None:
                self.aim_session["inset_mm"] = max(0.0, min(20.0, float(inset_mm)))
            self.aim_session["message"] = f"5% 弱光瞄准已开启（{permille / 10.0:.1f}%）"
            return copy.deepcopy(self.aim_session)

    def aim_off(self, controller) -> dict:
        self._trace_cancel.set()
        try:
            controller.aim(False, sync=True)
        except Exception:
            pass
        with self.lock:
            self.aim_session["active"] = False
            self.aim_session["tracing"] = False
            self.aim_session["message"] = "弱光瞄准已关闭"
            return copy.deepcopy(self.aim_session)

    def record_point(self, controller=None, x_mm: float | None = None, y_mm: float | None = None) -> dict:
        if x_mm is None or y_mm is None:
            if controller is None:
                raise CalibrationError("未提供坐标且未连接设备")
            snap = controller.snapshot()
            tel = snap.get("telemetry") or {}
            if snap.get("connection") != "ready" or "X" not in tel or "Y" not in tel:
                raise CalibrationError("无法读取当前 XY 坐标")
            x_mm = float(tel["X"])
            y_mm = float(tel["Y"])
        x_f, y_f = round(float(x_mm), 3), round(float(y_mm), 3)
        if not (0.0 <= x_f <= WORK_X_MAX_MM and 0.0 <= y_f <= WORK_Y_MAX_MM):
            raise CalibrationError(f"采样点 ({x_f:.1f}, {y_f:.1f}) 超出工作台范围")
        with self.lock:
            kind = self.aim_session["kind"]
            pts = self.aim_session["draft_points"]
            if kind == "rect" and len(pts) >= 2:
                pts[:] = [pts[0], [x_f, y_f]]
            else:
                if len(pts) >= 32:
                    raise CalibrationError("异形围栏最多支持 32 个顶点")
                pts.append([x_f, y_f])
            self.aim_session["message"] = f"已记录第 {len(pts)} 点 ({x_f:.1f}, {y_f:.1f})"
            return copy.deepcopy(self.aim_session)

    def undo_point(self) -> dict:
        with self.lock:
            if self.aim_session["draft_points"]:
                self.aim_session["draft_points"].pop()
            self.aim_session["message"] = f"已撤销，当前剩余 {len(self.aim_session['draft_points'])} 点"
            return copy.deepcopy(self.aim_session)

    def replace_point(self, index: int, x_mm: float, y_mm: float) -> dict:
        x_f, y_f = round(float(x_mm), 3), round(float(y_mm), 3)
        if not (0.0 <= x_f <= WORK_X_MAX_MM and 0.0 <= y_f <= WORK_Y_MAX_MM):
            raise CalibrationError("坐标超出工作台范围")
        with self.lock:
            pts = self.aim_session["draft_points"]
            if not (0 <= index < len(pts)):
                raise CalibrationError("顶点索引越界")
            pts[index] = [x_f, y_f]
            return copy.deepcopy(self.aim_session)

    def clear_points(self) -> dict:
        with self.lock:
            self.aim_session["draft_points"] = []
            self.aim_session["message"] = "已清空采样点"
            return copy.deepcopy(self.aim_session)

    def commit_region(
        self,
        points: Sequence[Sequence[float]] | None = None,
        kind: str | None = None,
        inset_mm: float | None = None,
        preset_name: str = "",
    ) -> dict:
        """校验并闭合保存矩形（2点）或异形多边形（3..32点）围栏。"""
        with self.lock:
            use_kind = kind or self.aim_session["kind"]
            raw_pts = list(points) if points is not None else list(self.aim_session["draft_points"])
            use_inset = float(self.aim_session["inset_mm"] if inset_mm is None else inset_mm)

        if use_inset < 0.0 or use_inset > 20.0:
            raise CalibrationError("安全内缩边距必须在 0.0..20.0 mm 范围内")

        if use_kind == "rect":
            if len(raw_pts) == 2:
                base_poly = normalize_rect(raw_pts[0], raw_pts[1])
            elif len(raw_pts) == 4:
                base_poly = [[round(float(p[0]), 3), round(float(p[1]), 3)] for p in raw_pts]
            else:
                raise CalibrationError("矩形标定需要 2 个对角点（或 4 个顶点）")
        else:
            use_kind = "polygon"
            base_poly = [[round(float(p[0]), 3), round(float(p[1]), 3)] for p in raw_pts]

        ok, reason = is_simple_polygon(base_poly)
        if not ok:
            raise CalibrationError(reason)

        try:
            eff_poly = inset_polygon(base_poly, use_inset) if use_inset > 1e-4 else base_poly
        except MtJobError as exc:
            raise CalibrationError(str(exc)) from exc

        area = round(polygon_area(eff_poly), 2)
        rhash = region_polygon_hash(eff_poly)

        with self.lock:
            reg = self.data["region"]
            reg["enabled"] = True
            reg["kind"] = use_kind
            reg["raw_points"] = [[round(float(p[0]), 3), round(float(p[1]), 3)] for p in raw_pts]
            reg["polygon"] = eff_poly
            reg["inset_mm"] = round(use_inset, 2)
            reg["area_mm2"] = area
            reg["region_hash"] = rhash
            reg["preset_name"] = str(preset_name or "")
            reg["updated_at"] = _iso_now()
            self.aim_session["inset_mm"] = reg["inset_mm"]
            self.aim_session["draft_points"] = copy.deepcopy(reg["raw_points"])
            self.aim_session["message"] = f"围栏已保存（{len(eff_poly)} 顶点，面积 {area:.1f} mm²）"
            out = copy.deepcopy(reg)
        self.save()
        return out

    def clear_region(self) -> dict:
        with self.lock:
            reg = self.data["region"]
            reg["enabled"] = False
            reg["raw_points"] = []
            reg["polygon"] = []
            reg["area_mm2"] = 0.0
            reg["region_hash"] = ""
            reg["preset_name"] = ""
            reg["updated_at"] = _iso_now()
            out = copy.deepcopy(reg)
        self.save()
        return out

    def save_preset(self, name: str) -> dict:
        clean = str(name or "").strip()[:40]
        if not clean:
            raise CalibrationError("治具模板名称不能为空")
        with self.lock:
            reg = self.data["region"]
            if not reg.get("enabled") or len(reg.get("polygon", [])) < 3:
                raise CalibrationError("当前没有已生效的围栏可保存为模板")
            reg.setdefault("presets", {})[clean] = {
                "kind": reg["kind"],
                "raw_points": copy.deepcopy(reg["raw_points"]),
                "polygon": copy.deepcopy(reg["polygon"]),
                "inset_mm": reg["inset_mm"],
                "area_mm2": reg["area_mm2"],
                "region_hash": reg["region_hash"],
                "saved_at": _iso_now(),
            }
            reg["preset_name"] = clean
            out = copy.deepcopy(reg)
        self.save()
        return out

    def load_preset(self, name: str) -> dict:
        with self.lock:
            presets = self.data["region"].get("presets") or {}
            if name not in presets:
                raise CalibrationError(f"未找到治具模板：{name}")
            item = presets[name]
            reg = self.data["region"]
            reg["enabled"] = True
            reg["kind"] = item["kind"]
            reg["raw_points"] = copy.deepcopy(item["raw_points"])
            reg["polygon"] = copy.deepcopy(item["polygon"])
            reg["inset_mm"] = item["inset_mm"]
            reg["area_mm2"] = item["area_mm2"]
            reg["region_hash"] = item["region_hash"]
            reg["preset_name"] = name
            reg["updated_at"] = _iso_now()
            out = copy.deepcopy(reg)
        self.save()
        return out

    def delete_preset(self, name: str) -> dict:
        with self.lock:
            presets = self.data["region"].get("presets") or {}
            presets.pop(name, None)
            if self.data["region"].get("preset_name") == name:
                self.data["region"]["preset_name"] = ""
            out = copy.deepcopy(self.data["region"])
        self.save()
        return out

    def trace_boundary(self, controller, rpm: int = 45, permille: int = 50, points: Sequence[Sequence[float]] | None = None) -> dict:
        """5% 弱光沿围栏边界 P1→P2→...→Pn→P1 慢速巡检复核。"""
        poly = list(points) if points is not None else (self.get_active_polygon() or [])
        if len(poly) < 3:
            raise CalibrationError("当前没有可巡检的闭合围栏")
        ok, reason = is_simple_polygon(poly)
        if not ok:
            raise CalibrationError(reason)

        self._trace_cancel.clear()
        with self.lock:
            self.aim_session["tracing"] = True
            self.aim_session["message"] = "正在以 5% 弱光沿围栏边界巡检…"

        try:
            controller.aim(True, permille=permille, sync=True)
            loop_pts = list(poly) + [poly[0]]
            for pt in loop_pts:
                if self._trace_cancel.is_set():
                    break
                controller.goto_sync(float(pt[0]), float(pt[1]), rpm=rpm)
                after_ts = controller.snapshot().get("telemetry_at")
                self.wait_motion_idle(controller, timeout=20.0, cancel_event=self._trace_cancel, after_telemetry_at=after_ts)
        finally:
            try:
                controller.aim(False, sync=True)
            except Exception:
                pass
            with self.lock:
                self.aim_session["tracing"] = False
                self.aim_session["active"] = False
                self.aim_session["message"] = "边界巡检完成"
        return self.snapshot()
