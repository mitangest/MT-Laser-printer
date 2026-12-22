"""LightBurn / LaserGRBL 标准 GRBL 激光 G-code 子集解析器。

支持 G0/G1、G90/G91、G20/G21、M3/M4/M5、S<0..1000>、F<mm/min>、X/Y/Z 模态坐标及 `;` / `(...)` 注释。
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from .svg_parser import VectorPath

_WORD_RE = re.compile(r"([A-Za-z])\s*([-+]?(?:\d+\.?\d*|\.\d+))")


def parse_gcode_string(text: str, s_max: float = 1000.0) -> list[VectorPath]:
    """解析 GRBL G-code 文本，输出带功率与速度属性的 VectorPath 列表。"""
    absolute = True
    unit_scale = 1.0  # G21 mm = 1.0; G20 inch = 25.4
    laser_mode = 0    # 0=M5关, 3=M3定功率, 4=M4动态功率
    s_val = 0.0
    feed_mm_s = 30.0
    cur_x = 0.0
    cur_y = 0.0
    motion_g = 0

    paths: list[VectorPath] = []
    cur_pts: list[tuple[float, float]] = []
    cur_pwr = 0
    cur_spd = feed_mm_s

    def _flush():
        nonlocal cur_pts
        if len(cur_pts) >= 2 and cur_pwr > 0:
            closed = math.hypot(cur_pts[-1][0] - cur_pts[0][0], cur_pts[-1][1] - cur_pts[0][1]) < 0.05
            paths.append(
                VectorPath(
                    points=list(cur_pts),
                    closed=closed,
                    layer_id="gcode_layer",
                    content_type="through_cut" if cur_pwr >= 500 else "vector_engrave",
                    power_permille=cur_pwr,
                    speed_mm_s=cur_spd,
                    min_power_permille=max(10, cur_pwr // 4) if laser_mode == 4 else cur_pwr,
                )
            )
        cur_pts = []

    for raw_line in text.splitlines():
        line = re.sub(r"\([^)]*\)", "", raw_line)
        line = line.split(";", 1)[0].strip()
        if not line:
            continue
        words = [(k.upper(), float(v)) for k, v in _WORD_RE.findall(line)]
        if not words:
            continue

        has_xy = False
        nx, ny = cur_x, cur_y
        for code, val in words:
            if code == "G":
                gi = int(round(val))
                if gi in (0, 1):
                    motion_g = gi
                elif gi == 90:
                    absolute = True
                elif gi == 91:
                    absolute = False
                elif gi == 20:
                    unit_scale = 25.4
                elif gi == 21:
                    unit_scale = 1.0
            elif code == "M":
                mi = int(round(val))
                if mi in (3, 4):
                    laser_mode = mi
                elif mi == 5:
                    laser_mode = 0
                    _flush()
            elif code == "S":
                s_val = max(0.0, val)
            elif code == "F":
                if val > 0:
                    feed_mm_s = max(0.5, min(140.0, (val * unit_scale) / 60.0))
            elif code == "X":
                nx = (val * unit_scale) if absolute else (cur_x + val * unit_scale)
                has_xy = True
            elif code == "Y":
                ny = (val * unit_scale) if absolute else (cur_y + val * unit_scale)
                has_xy = True

        if has_xy:
            if motion_g == 0 or laser_mode == 0 or s_val <= 0.0:
                _flush()
            else:
                pwr = int(round(max(0.0, min(1000.0, (s_val / max(1.0, s_max)) * 1000.0))))
                if cur_pts and (pwr != cur_pwr or abs(feed_mm_s - cur_spd) > 0.5):
                    _flush()
                if not cur_pts:
                    cur_pts = [(cur_x, cur_y)]
                    cur_pwr = pwr
                    cur_spd = feed_mm_s
                cur_pts.append((nx, ny))
            cur_x, cur_y = nx, ny

    _flush()
    return paths


def parse_gcode_file(path: str | Path, s_max: float = 1000.0) -> list[VectorPath]:
    return parse_gcode_string(Path(path).read_text(encoding="utf-8", errors="ignore"), s_max=s_max)
