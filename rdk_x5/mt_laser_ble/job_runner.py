"""简易 G-Code / 航点路径解析器、外框巡边生成器与非阻塞异步执行引擎。"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

if TYPE_CHECKING:
    from .ble_link import BleStm32Link

log = logging.getLogger("mt_laser_ble.job")

WORKBENCH_MAX_X = 280.0
WORKBENCH_MAX_Y = 180.0
COREXY_BELT_MM_PER_REV = 40.0  # CoreXY 同步带 1 圈对应 40.0 mm 线行程
MIN_JOB_RPM = 8
MAX_JOB_RPM = 220
MAX_JOB_STEPS = 500

_TOKEN_RE = re.compile(r"([A-Za-z])([-+]?\d+(?:\.\d+)?)")
_PAREN_COMMENT_RE = re.compile(r"\([^)]*\)")


@dataclass
class JobStep:
    """单条规范化任务步骤。"""

    index: int
    line_no: int
    kind: str  # GOTO / DWELL / PAUSE / EN / XY_ZERO / Z_ZERO / DEMO
    raw: str
    x: Optional[float] = None
    y: Optional[float] = None
    rpm: int = 80
    rapid: bool = False
    dwell_ms: int = 0
    mode: str = ""
    shape: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class ParsedJob:
    """路径解析结果与预估指标。"""

    ok: bool
    steps: List[JobStep] = field(default_factory=list)
    preview_points: List[Dict[str, Any]] = field(default_factory=list)
    bbox: Optional[Dict[str, float]] = None
    total_distance_mm: float = 0.0
    estimated_sec: float = 0.0
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "step_count": len(self.steps),
            "steps": [s.to_dict() for s in self.steps],
            "preview_points": self.preview_points,
            "bbox": self.bbox,
            "total_distance_mm": round(self.total_distance_mm, 1),
            "estimated_sec": round(self.estimated_sec, 1),
            "warnings": self.warnings,
            "errors": self.errors,
        }


BUILTIN_JOB_TEMPLATES: Dict[str, Dict[str, str]] = {
    "rect_frame": {
        "name": "中心 120×80 矩形对框",
        "desc": "绕中心区域顺时针走一个 120×80 mm 矩形，适合激光加工边界核对",
        "gcode": (
            "; 中心 120x80 mm 矩形对框测试\n"
            "G90 ; 绝对坐标\n"
            "M17 ; 锁定步进电机\n"
            "G0 X80 Y50 F3600\n"
            "G4 P300\n"
            "G1 X200 Y50 F2400\n"
            "G1 X200 Y130 F2400\n"
            "G1 X80 Y130 F2400\n"
            "G1 X80 Y50 F2400\n"
        ),
    },
    "grid_3x3": {
        "name": "九宫格定位标定",
        "desc": "依次访问工作台 3×3 九个关键坐标点，每点停顿 0.8 秒以便人工目视校准",
        "gcode": (
            "; 3x3 九宫格定位标定（每点停留 800 ms）\n"
            "G90\n"
            "M17\n"
            "G0 X40 Y30 F3600\nG4 P800\n"
            "G0 X140 Y30 F3600\nG4 P800\n"
            "G0 X240 Y30 F3600\nG4 P800\n"
            "G0 X240 Y90 F3600\nG4 P800\n"
            "G0 X140 Y90 F3600\nG4 P800\n"
            "G0 X40 Y90 F3600\nG4 P800\n"
            "G0 X40 Y150 F3600\nG4 P800\n"
            "G0 X140 Y150 F3600\nG4 P800\n"
            "G0 X240 Y150 F3600\nG4 P800\n"
            "G0 X140 Y90 F3600\n"
        ),
    },
    "crosshair": {
        "name": "工作台中心十字靶",
        "desc": "沿水平和垂直中轴线往返扫掠，验证 X/Y 正交性与反向间隙",
        "gcode": (
            "; 中心十字靶正交测试\n"
            "G90\n"
            "M17\n"
            "G0 X60 Y90 F3200\n"
            "G1 X220 Y90 F2400\n"
            "G0 X140 Y30 F3200\n"
            "G1 X140 Y150 F2400\n"
            "G0 X140 Y90 F3200\n"
        ),
    },
    "spiral_box": {
        "name": "回字形渐缩扫掠",
        "desc": "由外向内走三层嵌套回字框，适合测试连续转角加减速平顺度",
        "gcode": (
            "; 回字形三层渐缩路径\n"
            "G90\n"
            "M17\n"
            "G0 X40 Y25 F3600\n"
            "G1 X240 Y25 F2800\n"
            "G1 X240 Y155 F2800\n"
            "G1 X40 Y155 F2800\n"
            "G1 X40 Y45 F2800\n"
            "G1 X210 Y45 F2600\n"
            "G1 X210 Y135 F2600\n"
            "G1 X70 Y135 F2600\n"
            "G1 X70 Y65 F2600\n"
            "G1 X180 Y65 F2400\n"
            "G1 X180 Y115 F2400\n"
            "G1 X100 Y115 F2400\n"
            "G0 X140 Y90 F3200\n"
        ),
    },
}


def feedrate_to_rpm(feed_mm_min: float) -> int:
    """将 G-Code 进给速率 F (mm/min) 换算为 CoreXY 电机目标转速 RPM。"""
    rpm = int(round(feed_mm_min / COREXY_BELT_MM_PER_REV))
    return max(MIN_JOB_RPM, min(MAX_JOB_RPM, rpm))


def _clamp_rpm(rpm: int) -> int:
    return max(MIN_JOB_RPM, min(MAX_JOB_RPM, int(rpm)))


def _estimate_move_sec(dist_mm: float, rpm: int) -> float:
    mm_per_sec = max(1.0, (rpm * COREXY_BELT_MM_PER_REV) / 60.0)
    # 加入加减速开销余量
    return (dist_mm / mm_per_sec) + (0.25 if dist_mm > 0.1 else 0.05)


def _finalize_parsed_job(
    steps: List[JobStep],
    warnings: List[str],
    errors: List[str],
    start_x: float,
    start_y: float,
) -> ParsedJob:
    preview: List[Dict[str, Any]] = []
    cur_x = start_x
    cur_y = start_y
    min_x: Optional[float] = None
    max_x: Optional[float] = None
    min_y: Optional[float] = None
    max_y: Optional[float] = None
    total_dist = 0.0
    total_sec = 0.0

    for st in steps:
        if st.kind == "GOTO" and st.x is not None and st.y is not None:
            dist = math.hypot(st.x - cur_x, st.y - cur_y)
            total_dist += dist
            total_sec += _estimate_move_sec(dist, st.rpm)
            cur_x, cur_y = st.x, st.y
            min_x = st.x if min_x is None else min(min_x, st.x)
            max_x = st.x if max_x is None else max(max_x, st.x)
            min_y = st.y if min_y is None else min(min_y, st.y)
            max_y = st.y if max_y is None else max(max_y, st.y)
            preview.append(
                {
                    "x": round(st.x, 1),
                    "y": round(st.y, 1),
                    "rpm": st.rpm,
                    "rapid": st.rapid,
                    "step": st.index,
                }
            )
        elif st.kind == "DWELL":
            total_sec += st.dwell_ms / 1000.0
        elif st.kind == "XY_ZERO":
            cur_x, cur_y = 0.0, 0.0

    bbox = None
    if min_x is not None and max_x is not None and min_y is not None and max_y is not None:
        bbox = {
            "min_x": round(min_x, 1),
            "max_x": round(max_x, 1),
            "min_y": round(min_y, 1),
            "max_y": round(max_y, 1),
        }

    if not steps and not errors:
        errors.append("未解析到任何有效运动或控制步骤")

    return ParsedJob(
        ok=(len(errors) == 0 and len(steps) > 0),
        steps=steps,
        preview_points=preview,
        bbox=bbox,
        total_distance_mm=total_dist,
        estimated_sec=total_sec,
        warnings=warnings,
        errors=errors,
    )


def parse_gcode_or_script(
    text: str,
    default_rpm: int = 80,
    start_x: float = 0.0,
    start_y: float = 0.0,
) -> ParsedJob:
    """解析简易 G-Code / 宏脚本，严格校验软件限位 [0..280] × [0..180] mm。"""
    steps: List[JobStep] = []
    warnings: List[str] = []
    errors: List[str] = []

    abs_mode = True  # G90 绝对坐标默认开启
    cur_x = float(start_x)
    cur_y = float(start_y)
    cur_rpm = _clamp_rpm(default_rpm)
    motion_modal = 1  # 0=G0, 1=G1

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        # 去除 ; / # 行尾注释及 (...) 内联注释
        clean = _PAREN_COMMENT_RE.sub("", raw_line)
        for sep in (";", "#"):
            if sep in clean:
                clean = clean.split(sep, 1)[0]
        clean = clean.strip()
        if not clean:
            continue

        upper = clean.upper()
        # 友好扩展宏命令
        if upper == "XY_ZERO":
            steps.append(JobStep(index=len(steps), line_no=line_no, kind="XY_ZERO", raw=clean))
            cur_x, cur_y = 0.0, 0.0
            continue
        if upper == "Z_ZERO":
            steps.append(JobStep(index=len(steps), line_no=line_no, kind="Z_ZERO", raw=clean))
            continue
        if upper == "PAUSE":
            steps.append(JobStep(index=len(steps), line_no=line_no, kind="PAUSE", raw=clean))
            continue
        if upper.startswith("WAIT "):
            try:
                ms = int(float(upper.split(None, 1)[1]))
                if ms < 0 or ms > 60000:
                    raise ValueError("延时须在 0..60000 ms")
                steps.append(JobStep(index=len(steps), line_no=line_no, kind="DWELL", raw=clean, dwell_ms=ms))
            except ValueError as exc:
                errors.append(f"第 {line_no} 行 WAIT 参数错误: {exc}")
            continue
        if upper.startswith("DEMO "):
            try:
                sh = int(upper.split(None, 1)[1])
                if not (0 <= sh <= 6):
                    raise ValueError("图形编号须在 0..6")
                steps.append(JobStep(index=len(steps), line_no=line_no, kind="DEMO", raw=clean, shape=sh))
            except ValueError as exc:
                errors.append(f"第 {line_no} 行 DEMO 参数错误: {exc}")
            continue

        # 标准 G-Code 词法解析
        tokens = _TOKEN_RE.findall(upper)
        if not tokens:
            warnings.append(f"第 {line_no} 行已跳过无法识别的文本: {clean}")
            continue

        words: Dict[str, List[float]] = {}
        for letter, num_s in tokens:
            try:
                words.setdefault(letter, []).append(float(num_s))
            except ValueError:
                errors.append(f"第 {line_no} 行数字非法: {letter}{num_s}")

        # 处理模态与杂项指令
        g_codes = [int(round(v)) for v in words.get("G", [])]
        m_codes = [int(round(v)) for v in words.get("M", [])]

        if "F" in words:
            f_val = words["F"][-1]
            if f_val > 0:
                cur_rpm = feedrate_to_rpm(f_val)

        if 90 in g_codes:
            abs_mode = True
        if 91 in g_codes:
            abs_mode = False

        if 0 in g_codes:
            motion_modal = 0
        elif 1 in g_codes:
            motion_modal = 1

        if 28 in g_codes:
            steps.append(
                JobStep(
                    index=len(steps),
                    line_no=line_no,
                    kind="GOTO",
                    raw=clean,
                    x=0.0,
                    y=0.0,
                    rpm=cur_rpm,
                    rapid=True,
                )
            )
            cur_x, cur_y = 0.0, 0.0
            continue

        if 4 in g_codes:
            dwell_ms = 0
            if "P" in words:
                dwell_ms = int(round(words["P"][-1]))
            elif "S" in words:
                dwell_ms = int(round(words["S"][-1] * 1000.0))
            if dwell_ms < 0 or dwell_ms > 60000:
                errors.append(f"第 {line_no} 行 G4 延时 {dwell_ms} ms 超出 [0..60000]")
            else:
                steps.append(
                    JobStep(index=len(steps), line_no=line_no, kind="DWELL", raw=clean, dwell_ms=dwell_ms)
                )
            continue

        if 0 in m_codes:
            steps.append(JobStep(index=len(steps), line_no=line_no, kind="PAUSE", raw=clean))
            continue
        if 17 in m_codes:
            steps.append(JobStep(index=len(steps), line_no=line_no, kind="EN", raw=clean, mode="1"))
            continue
        if 18 in m_codes or 84 in m_codes:
            steps.append(JobStep(index=len(steps), line_no=line_no, kind="EN", raw=clean, mode="0"))
            continue

        has_xy = ("X" in words) or ("Y" in words)
        if has_xy:
            nx = words["X"][-1] if "X" in words else (cur_x if abs_mode else 0.0)
            ny = words["Y"][-1] if "Y" in words else (cur_y if abs_mode else 0.0)
            tx = round(nx if abs_mode else cur_x + nx, 1)
            ty = round(ny if abs_mode else cur_y + ny, 1)

            if not (0.0 <= tx <= WORKBENCH_MAX_X) or not (0.0 <= ty <= WORKBENCH_MAX_Y):
                errors.append(
                    f"第 {line_no} 行目标 ({tx:.1f}, {ty:.1f}) 超出工作台软限位 [0..{WORKBENCH_MAX_X:.0f}]×[0..{WORKBENCH_MAX_Y:.0f}] mm"
                )
                continue

            if len(steps) >= MAX_JOB_STEPS:
                errors.append(f"路径步骤数超出上限 {MAX_JOB_STEPS}，请精简脚本")
                break

            steps.append(
                JobStep(
                    index=len(steps),
                    line_no=line_no,
                    kind="GOTO",
                    raw=clean,
                    x=tx,
                    y=ty,
                    rpm=cur_rpm,
                    rapid=(motion_modal == 0),
                )
            )
            cur_x, cur_y = tx, ty
        elif not any(c in (0, 1, 21, 90, 91) for c in g_codes) and not any(
            c in (2, 3, 5, 30) for c in m_codes
        ):
            warnings.append(f"第 {line_no} 行未包含运动坐标或支持指令，已忽略: {clean}")

    return _finalize_parsed_job(steps, warnings, errors, start_x, start_y)


def parse_waypoints(
    waypoints: List[Dict[str, Any]],
    default_rpm: int = 80,
    start_x: float = 0.0,
    start_y: float = 0.0,
) -> ParsedJob:
    """将画布航点列表转换为规范化任务步骤。"""
    steps: List[JobStep] = []
    warnings: List[str] = []
    errors: List[str] = []

    if not isinstance(waypoints, list) or not waypoints:
        errors.append("航点列表为空")
        return _finalize_parsed_job(steps, warnings, errors, start_x, start_y)

    for idx, wp in enumerate(waypoints[:MAX_JOB_STEPS], start=1):
        try:
            x = round(float(wp.get("x", 0.0)), 1)
            y = round(float(wp.get("y", 0.0)), 1)
            rpm = _clamp_rpm(int(wp.get("rpm", default_rpm)))
            dwell = int(wp.get("dwell_ms", 0))
        except (TypeError, ValueError) as exc:
            errors.append(f"航点 #{idx} 参数格式错误: {exc}")
            continue

        if not (0.0 <= x <= WORKBENCH_MAX_X) or not (0.0 <= y <= WORKBENCH_MAX_Y):
            errors.append(f"航点 #{idx} ({x:.1f}, {y:.1f}) 超出工作台范围 [0..280]×[0..180]")
            continue
        if dwell < 0 or dwell > 60000:
            errors.append(f"航点 #{idx} 停留时间 {dwell} ms 非法")
            continue

        steps.append(
            JobStep(
                index=len(steps),
                line_no=idx,
                kind="GOTO",
                raw=f"WP#{idx} ({x:.1f},{y:.1f}) @{rpm}",
                x=x,
                y=y,
                rpm=rpm,
                rapid=False,
            )
        )
        if dwell > 0:
            steps.append(
                JobStep(
                    index=len(steps),
                    line_no=idx,
                    kind="DWELL",
                    raw=f"WAIT {dwell}ms",
                    dwell_ms=dwell,
                )
            )

    return _finalize_parsed_job(steps, warnings, errors, start_x, start_y)


def build_framing_job(bbox: Dict[str, float], rpm: int = 60, dwell_ms: int = 250) -> ParsedJob:
    """根据包围盒生成外框巡边（Framing）任务，顺时针绕边界一圈用于激光定位核对。"""
    min_x = round(float(bbox["min_x"]), 1)
    max_x = round(float(bbox["max_x"]), 1)
    min_y = round(float(bbox["min_y"]), 1)
    max_y = round(float(bbox["max_y"]), 1)
    rpm = _clamp_rpm(rpm)

    corners = [
        {"x": min_x, "y": min_y, "rpm": rpm, "dwell_ms": dwell_ms},
        {"x": max_x, "y": min_y, "rpm": rpm, "dwell_ms": dwell_ms},
        {"x": max_x, "y": max_y, "rpm": rpm, "dwell_ms": dwell_ms},
        {"x": min_x, "y": max_y, "rpm": rpm, "dwell_ms": dwell_ms},
        {"x": min_x, "y": min_y, "rpm": rpm, "dwell_ms": 0},
    ]
    # 去除相邻重复点（应对单点或退化直线）
    deduped = [corners[0]]
    for pt in corners[1:]:
        prev = deduped[-1]
        if pt["x"] != prev["x"] or pt["y"] != prev["y"]:
            deduped.append(pt)
    return parse_waypoints(deduped, default_rpm=rpm, start_x=min_x, start_y=min_y)


class MotionJobRunner:
    """基于 STM32 文本协议的非阻塞路径任务队列执行器（支持暂停/继续/实时进度/急停秒断）。"""

    def __init__(
        self,
        link: "BleStm32Link",
        on_update: Optional[Callable[[Dict[str, Any]], None]] = None,
        poll_interval_s: float = 0.08,
        arrive_tolerance_mm: float = 0.8,
        min_settle_s: float = 0.15,
    ) -> None:
        self.link = link
        self.on_update = on_update
        self._poll_interval_s = poll_interval_s
        self._arrive_tolerance_mm = arrive_tolerance_mm
        self._min_settle_s = min_settle_s

        self._task: Optional[asyncio.Task] = None
        self._pause_evt = asyncio.Event()
        self._pause_evt.set()  # set=未暂停
        self._abort_evt = asyncio.Event()

        self._state = "IDLE"  # IDLE / RUNNING / PAUSED / DONE / ABORTED / ERROR
        self._name = ""
        self._message = "空闲"
        self._steps: List[JobStep] = []
        self._preview_points: List[Dict[str, Any]] = []
        self._bbox: Optional[Dict[str, float]] = None
        self._current_index = -1
        self._completed_steps = 0
        self._total_distance_mm = 0.0
        self._estimated_sec = 0.0
        self._started_mono = 0.0
        self._elapsed_sec = 0.0

    @property
    def is_running(self) -> bool:
        return self._state in ("RUNNING", "PAUSED")

    def snapshot(self) -> Dict[str, Any]:
        total = len(self._steps)
        pct = int(round((self._completed_steps * 100.0) / total)) if total > 0 else 0
        if self._state == "DONE":
            pct = 100
        elapsed = (
            round(max(0.0, time.monotonic() - self._started_mono), 1)
            if self.is_running and self._started_mono > 0
            else round(self._elapsed_sec, 1)
        )
        cur_raw = ""
        if 0 <= self._current_index < total:
            cur_raw = self._steps[self._current_index].raw
        return {
            "type": "job",
            "state": self._state,
            "name": self._name,
            "message": self._message,
            "current_index": self._current_index,
            "completed": self._completed_steps,
            "total": total,
            "percent": min(100, max(0, pct)),
            "current_cmd": cur_raw,
            "total_distance_mm": round(self._total_distance_mm, 1),
            "estimated_sec": round(self._estimated_sec, 1),
            "elapsed_sec": elapsed,
            "bbox": self._bbox,
            "preview_points": self._preview_points,
        }

    def _emit(self) -> None:
        if self.on_update is not None:
            self.on_update(self.snapshot())

    async def start_job(self, parsed: ParsedJob, name: str = "自定义路径任务") -> None:
        if self.is_running:
            raise RuntimeError("当前已有路径任务在运行，请先中止或等待完成")
        if not parsed.ok or not parsed.steps:
            err = "; ".join(parsed.errors) if parsed.errors else "任务步骤为空"
            raise ValueError(err)
        if self.link.is_ota_busy():
            raise RuntimeError("OTA 进行中，禁止执行路径任务")
        if not self.link.is_ble_connected:
            raise RuntimeError("BLE 未连接 ESP32 网关，无法启动任务")

        self._steps = list(parsed.steps)
        self._preview_points = list(parsed.preview_points)
        self._bbox = dict(parsed.bbox) if parsed.bbox else None
        self._total_distance_mm = parsed.total_distance_mm
        self._estimated_sec = parsed.estimated_sec
        self._name = name.strip() or "自定义路径任务"
        self._current_index = 0
        self._completed_steps = 0
        self._started_mono = time.monotonic()
        self._elapsed_sec = 0.0
        self._abort_evt.clear()
        self._pause_evt.set()
        self._state = "RUNNING"
        self._message = f"开始执行: {self._name}（共 {len(self._steps)} 步）"
        self._emit()

        self._task = asyncio.create_task(self._run_loop(), name="mt_laser_motion_job")

    def pause(self) -> bool:
        if self._state != "RUNNING":
            return False
        self._pause_evt.clear()
        self._state = "PAUSED"
        self._message = "任务已暂停，点击继续可从当前步骤恢复"
        self._emit()
        return True

    def resume(self) -> bool:
        if self._state != "PAUSED":
            return False
        self._state = "RUNNING"
        self._message = "继续执行路径任务..."
        self._pause_evt.set()
        self._emit()
        return True

    async def abort(self, reason: str = "用户主动中止任务", send_stop: bool = True) -> bool:
        if not self.is_running and (self._task is None or self._task.done()):
            return False
        self._abort_evt.set()
        self._pause_evt.set()
        self._message = reason
        if send_stop and self.link.is_ble_connected and not self.link.is_ota_busy():
            try:
                await self.link.cmd_stop()
            except Exception:
                pass
        if self._task is not None and not self._task.done():
            try:
                await asyncio.wait_for(self._task, timeout=1.5)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
        if self._state in ("RUNNING", "PAUSED"):
            self._state = "ABORTED"
            self._elapsed_sec = max(0.0, time.monotonic() - self._started_mono)
            self._emit()
        return True

    def emergency_abort(self, reason: str = "急停或链路断开，任务已强制中止") -> None:
        """同步快速中止入口（供 ESTOP / BLE 断连 / OTA 启动回调直接调用）。"""
        if not self.is_running:
            return
        self._abort_evt.set()
        self._pause_evt.set()
        self._state = "ABORTED"
        self._message = reason
        self._elapsed_sec = max(0.0, time.monotonic() - self._started_mono)
        self._emit()

    async def _sleep_interruptible(self, seconds: float) -> bool:
        """可被中止信号立即打断的睡眠，返回 True 表示正常结束，False 表示被中止。"""
        deadline = time.monotonic() + max(0.0, seconds)
        while not self._abort_evt.is_set():
            rem = deadline - time.monotonic()
            if rem <= 0:
                return True
            try:
                await asyncio.wait_for(self._abort_evt.wait(), timeout=min(self._poll_interval_s, rem))
                return False
            except asyncio.TimeoutError:
                continue
        return False

    async def _wait_goto_complete(self, tx: float, ty: float, rpm: int) -> bool:
        """等待 STM32 GOTO 执行完成（结合 $TEL 到位判定 + 理论耗时兜底超时）。"""
        tel0 = self.link.get_telemetry()
        if tel0 is not None:
            dist = math.hypot(tx - tel0.x, ty - tel0.y)
        else:
            dist = 80.0
        est_s = _estimate_move_sec(dist, rpm)
        hard_timeout = max(2.0, est_s * 2.5 + 3.0)
        start = time.monotonic()

        # 先等待短暂起步窗口，防止在 STM32 切换到 MOVE 状态前误判为已完成
        if not await self._sleep_interruptible(min(self._min_settle_s, est_s)):
            return False

        saw_moving = False
        while not self._abort_evt.is_set():
            elapsed = time.monotonic() - start
            tel = self.link.get_telemetry()
            if tel is not None:
                if tel.state not in ("IDLE",):
                    saw_moving = True
                err_mm = math.hypot(tx - tel.x, ty - tel.y)
                if tel.state == "IDLE" and err_mm <= self._arrive_tolerance_mm:
                    return True
                # 若曾经处于运动态并回到 IDLE，且已经历最小起步时间，认为运动已结束（含软限位停下）
                if saw_moving and tel.state == "IDLE" and elapsed >= self._min_settle_s:
                    return True
            else:
                # 无遥测回包环境（如静默模式）按估算时长推进
                if elapsed >= est_s:
                    return True

            if elapsed >= hard_timeout:
                log.warning("GOTO (%.1f, %.1f) 等待到位超时 (%.1fs)，继续下一步", tx, ty, elapsed)
                return True

            try:
                await asyncio.wait_for(self._abort_evt.wait(), timeout=self._poll_interval_s)
                return False
            except asyncio.TimeoutError:
                continue
        return False

    async def _run_loop(self) -> None:
        try:
            for idx, step in enumerate(self._steps):
                if self._abort_evt.is_set():
                    break
                # 暂停等待
                while not self._pause_evt.is_set():
                    if self._abort_evt.is_set():
                        break
                    await asyncio.sleep(0.05)
                if self._abort_evt.is_set():
                    break

                self._current_index = idx
                self._message = f"[{idx + 1}/{len(self._steps)}] 执行: {step.raw}"
                self._emit()

                if not self.link.is_ble_connected:
                    raise RuntimeError("BLE 链路已断开")

                if step.kind == "PAUSE":
                    self._pause_evt.clear()
                    self._state = "PAUSED"
                    self._message = f"[{idx + 1}/{len(self._steps)}] M0 人工暂停，点击继续以执行后续步骤"
                    self._emit()
                    while not self._pause_evt.is_set():
                        if self._abort_evt.is_set():
                            break
                        await asyncio.sleep(0.05)
                    if self._abort_evt.is_set():
                        break
                    self._completed_steps = idx + 1
                    continue

                if step.kind == "DWELL":
                    ok = await self._sleep_interruptible(step.dwell_ms / 1000.0)
                    if not ok:
                        break
                    self._completed_steps = idx + 1
                    continue

                if step.kind == "EN":
                    rep = await self.link.cmd_enable(step.mode or "1")
                    if not rep.ok:
                        raise RuntimeError(f"第 {step.line_no} 行 EN 失败: {rep.error or rep.reason}")
                    self._completed_steps = idx + 1
                    continue

                if step.kind == "XY_ZERO":
                    rep = await self.link.cmd_xy_zero()
                    if not rep.ok:
                        raise RuntimeError(f"第 {step.line_no} 行 XY_ZERO 失败: {rep.error or rep.reason}")
                    self._completed_steps = idx + 1
                    continue

                if step.kind == "Z_ZERO":
                    rep = await self.link.cmd_z_zero()
                    if not rep.ok:
                        raise RuntimeError(f"第 {step.line_no} 行 Z_ZERO 失败: {rep.error or rep.reason}")
                    self._completed_steps = idx + 1
                    continue

                if step.kind == "DEMO" and step.shape is not None:
                    rep = await self.link.cmd_demo_start(step.shape)
                    if not rep.ok:
                        raise RuntimeError(f"第 {step.line_no} 行 DEMO 失败: {rep.error or rep.reason}")
                    self._completed_steps = idx + 1
                    continue

                if step.kind == "GOTO" and step.x is not None and step.y is not None:
                    rep = await self.link.cmd_goto(step.x, step.y, step.rpm)
                    if not rep.ok:
                        raise RuntimeError(
                            f"第 {step.line_no} 行 GOTO({step.x:.1f},{step.y:.1f}) 被拒绝: {rep.error or rep.reason}"
                        )
                    ok = await self._wait_goto_complete(step.x, step.y, step.rpm)
                    if not ok:
                        break
                    self._completed_steps = idx + 1

            self._elapsed_sec = max(0.0, time.monotonic() - self._started_mono)
            if self._abort_evt.is_set():
                self._state = "ABORTED"
                if not self._message or self._message.startswith("["):
                    self._message = "路径任务已中止"
            else:
                self._state = "DONE"
                self._message = f"任务完成: {self._name}（耗时 {self._elapsed_sec:.1f} s）"
            self._emit()
        except asyncio.CancelledError:
            self._elapsed_sec = max(0.0, time.monotonic() - self._started_mono)
            self._state = "ABORTED"
            self._message = "任务已取消"
            self._emit()
            raise
        except Exception as exc:
            log.warning("路径任务执行出错: %s", exc)
            self._elapsed_sec = max(0.0, time.monotonic() - self._started_mono)
            self._state = "ERROR"
            self._message = f"执行异常: {exc}"
            self._emit()
