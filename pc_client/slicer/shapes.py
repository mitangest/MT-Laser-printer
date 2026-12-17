"""交互式基础几何图形生成与手绘笔画平滑抽稀引擎（纯 Python，毫米坐标，零 Qt 依赖）。

核心能力：
  1. 参数化基础图形：直线、矩形、圆角矩形、圆/椭圆（自适应弦高 <= 0.05 mm）、
     正多边形（三角形/六边形等）、星形、自由折线/多边形，以及 Shift 正交/等比约束；
  2. 手绘画笔处理管线：等距弧长重采样 + 滑动窗口去抖 + 迭代 RDP 折线抽稀 +
     保锐角 Chaikin 圆滑 + 自动闭合检测，确保平板/鼠标手绘曲线既顺滑又无 STM32 微段抖动；
  3. 几何命中检测：精确计算点到折线段最小距离，支持矢量精准点选与橡皮擦擦除。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from .path_opt import filter_and_merge_points
from .svg_parser import CHORD_TOL_MM, VectorPath
from .vectorize import rdp_simplify, smooth_polyline_preserve_corners

# 基础图形默认弦高容差 (mm)，与 SVG 解析器保持一致
SHAPE_CHORD_TOL_MM = CHORD_TOL_MM


@dataclass(frozen=True)
class StrokeSmoothConfig:
    """手绘笔画平滑、抽稀与自动闭合配置。"""

    smooth_level: int = 2         # 0=原始折线, 1..5=轻度到强力平滑抽稀
    auto_close_mm: float = 3.0    # 首尾距离 <= 该值且弧长足够时自动闭合（0=禁用）
    min_length_mm: float = 0.6    # 过滤误触极短点迹的最小弧长 (mm)


# ======================== 交互绘制约束辅助 ========================


def constrain_line_endpoint(
    p0: tuple[float, float],
    p1: tuple[float, float],
    step_deg: float = 45.0,
) -> tuple[float, float]:
    """将直线终点吸附到指定角度步进（默认 45°，实现水平/垂直/45° 斜线绘制）。"""
    dx = float(p1[0]) - float(p0[0])
    dy = float(p1[1]) - float(p0[1])
    length = math.hypot(dx, dy)
    if length < 1e-6:
        return (float(p1[0]), float(p1[1]))
    step_rad = math.radians(max(1.0, float(step_deg)))
    ang = round(math.atan2(dy, dx) / step_rad) * step_rad
    return (float(p0[0]) + length * math.cos(ang), float(p0[1]) + length * math.sin(ang))


def constrain_square_box(
    p0: tuple[float, float],
    p1: tuple[float, float],
) -> tuple[tuple[float, float], tuple[float, float]]:
    """以起点 p0 为锚点，将拖拽框约束为正方形（供绘制正方形、正圆、正多边形使用）。"""
    x0, y0 = float(p0[0]), float(p0[1])
    dx = float(p1[0]) - x0
    dy = float(p1[1]) - y0
    side = max(abs(dx), abs(dy))
    sx = 1.0 if dx >= 0.0 else -1.0
    sy = 1.0 if dy >= 0.0 else -1.0
    return (x0, y0), (x0 + sx * side, y0 + sy * side)


def _arc_segments_for_radius(radius_mm: float, sweep_rad: float, chord_tol_mm: float = SHAPE_CHORD_TOL_MM) -> int:
    """按圆弧弦高误差 <= chord_tol_mm 计算自适应细分段数。"""
    r = max(0.05, float(radius_mm))
    tol = max(0.005, float(chord_tol_mm))
    if r <= tol:
        return max(4, int(math.ceil(abs(sweep_rad) / (math.pi / 4.0))))
    ratio = max(-1.0, min(1.0, 1.0 - tol / r))
    dtheta = max(1e-3, 2.0 * math.acos(ratio))
    return max(4, min(256, int(math.ceil(abs(sweep_rad) / dtheta))))


# ======================== 基础几何图形生成器 ========================


def make_line_path(
    p0: tuple[float, float],
    p1: tuple[float, float],
    *,
    content_type: str = "vector_engrave",
    layer_id: str = "draw_line",
) -> VectorPath:
    """生成两点直线段。"""
    return VectorPath(
        points=[(float(p0[0]), float(p0[1])), (float(p1[0]), float(p1[1]))],
        closed=False,
        layer_id=layer_id,
        content_type=content_type,
        meta={"shape_kind": "line"},
    )


def make_rect_path(
    p0: tuple[float, float],
    p1: tuple[float, float],
    *,
    corner_radius_mm: float = 0.0,
    chord_tol_mm: float = SHAPE_CHORD_TOL_MM,
    content_type: str = "vector_engrave",
    layer_id: str = "draw_rect",
) -> VectorPath:
    """生成闭合矩形或圆角矩形路径（按顺时针方向生成）。"""
    x0, x1 = sorted((float(p0[0]), float(p1[0])))
    y0, y1 = sorted((float(p0[1]), float(p1[1])))
    w = x1 - x0
    h = y1 - y0
    r = max(0.0, min(float(corner_radius_mm), 0.5 * min(w, h)))

    if r < 0.05:
        pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        kind = "rect"
    else:
        n_arc = max(4, _arc_segments_for_radius(r, 0.5 * math.pi, chord_tol_mm=chord_tol_mm))
        corners = [
            # (圆心 x, 圆心 y, 起始角, 结束角) — 顺时针（Y 向下坐标系）
            (x1 - r, y0 + r, -0.5 * math.pi, 0.0),          # 右上角
            (x1 - r, y1 - r, 0.0, 0.5 * math.pi),           # 右下角
            (x0 + r, y1 - r, 0.5 * math.pi, math.pi),       # 左下角
            (x0 + r, y0 + r, math.pi, 1.5 * math.pi),       # 左上角
        ]
        pts: list[tuple[float, float]] = []
        for cx, cy, a0, a1 in corners:
            for k in range(n_arc + 1):
                ang = a0 + (a1 - a0) * (k / n_arc)
                pt = (cx + r * math.cos(ang), cy + r * math.sin(ang))
                if not pts or math.hypot(pt[0] - pts[-1][0], pt[1] - pts[-1][1]) > 1e-5:
                    pts.append(pt)
        if math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) > 1e-5:
            pts.append(pts[0])
        kind = "round_rect"

    return VectorPath(
        points=pts,
        closed=True,
        layer_id=layer_id,
        content_type=content_type,
        meta={"shape_kind": kind, "corner_radius_mm": round(r, 3)},
    )


def make_ellipse_path(
    p0: tuple[float, float],
    p1: tuple[float, float],
    *,
    chord_tol_mm: float = SHAPE_CHORD_TOL_MM,
    content_type: str = "vector_engrave",
    layer_id: str = "draw_ellipse",
) -> VectorPath:
    """根据外接框生成闭合圆或椭圆（自适应弦高 <= chord_tol_mm）。"""
    x0, x1 = sorted((float(p0[0]), float(p1[0])))
    y0, y1 = sorted((float(p0[1]), float(p1[1])))
    cx = 0.5 * (x0 + x1)
    cy = 0.5 * (y0 + y1)
    rx = max(0.05, 0.5 * (x1 - x0))
    ry = max(0.05, 0.5 * (y1 - y0))
    r_max = max(rx, ry)
    n_seg = max(24, _arc_segments_for_radius(r_max, 2.0 * math.pi, chord_tol_mm=chord_tol_mm))
    pts = [
        (cx + rx * math.cos(2.0 * math.pi * i / n_seg), cy + ry * math.sin(2.0 * math.pi * i / n_seg))
        for i in range(n_seg)
    ]
    pts.append(pts[0])
    return VectorPath(
        points=pts,
        closed=True,
        layer_id=layer_id,
        content_type=content_type,
        meta={"shape_kind": "ellipse"},
    )


def make_regular_polygon_path(
    p0: tuple[float, float],
    p1: tuple[float, float],
    *,
    sides: int = 6,
    start_angle_deg: float = -90.0,
    content_type: str = "vector_engrave",
    layer_id: str = "draw_polygon",
) -> VectorPath:
    """根据外接框生成闭合正多边形（如三角形 sides=3、五边形、六边形等）。"""
    n_sides = max(3, min(32, int(sides)))
    x0, x1 = sorted((float(p0[0]), float(p1[0])))
    y0, y1 = sorted((float(p0[1]), float(p1[1])))
    cx = 0.5 * (x0 + x1)
    cy = 0.5 * (y0 + y1)
    rx = max(0.2, 0.5 * (x1 - x0))
    ry = max(0.2, 0.5 * (y1 - y0))
    a0 = math.radians(float(start_angle_deg))
    pts = [
        (
            cx + rx * math.cos(a0 + 2.0 * math.pi * i / n_sides),
            cy + ry * math.sin(a0 + 2.0 * math.pi * i / n_sides),
        )
        for i in range(n_sides)
    ]
    pts.append(pts[0])
    return VectorPath(
        points=pts,
        closed=True,
        layer_id=layer_id,
        content_type=content_type,
        meta={"shape_kind": "triangle" if n_sides == 3 else "polygon", "sides": n_sides},
    )


def make_star_path(
    p0: tuple[float, float],
    p1: tuple[float, float],
    *,
    points_count: int = 5,
    inner_ratio: float = 0.42,
    start_angle_deg: float = -90.0,
    content_type: str = "vector_engrave",
    layer_id: str = "draw_star",
) -> VectorPath:
    """根据外接框生成闭合星形（默认五角星）。"""
    n_pts = max(3, min(16, int(points_count)))
    ratio = max(0.15, min(0.85, float(inner_ratio)))
    x0, x1 = sorted((float(p0[0]), float(p1[0])))
    y0, y1 = sorted((float(p0[1]), float(p1[1])))
    cx = 0.5 * (x0 + x1)
    cy = 0.5 * (y0 + y1)
    rx = max(0.2, 0.5 * (x1 - x0))
    ry = max(0.2, 0.5 * (y1 - y0))
    a0 = math.radians(float(start_angle_deg))
    total_v = n_pts * 2
    pts: list[tuple[float, float]] = []
    for i in range(total_v):
        ang = a0 + math.pi * i / n_pts
        scale = 1.0 if (i % 2 == 0) else ratio
        pts.append((cx + rx * scale * math.cos(ang), cy + ry * scale * math.sin(ang)))
    pts.append(pts[0])
    return VectorPath(
        points=pts,
        closed=True,
        layer_id=layer_id,
        content_type=content_type,
        meta={"shape_kind": "star", "points_count": n_pts},
    )


def make_polyline_path(
    points: Sequence[tuple[float, float]],
    *,
    closed: bool = False,
    content_type: str = "vector_engrave",
    layer_id: str = "draw_polyline",
) -> VectorPath | None:
    """根据用户点击顶点列表生成折线或闭合多边形路径。"""
    clean: list[tuple[float, float]] = []
    for p in points:
        pt = (float(p[0]), float(p[1]))
        if not clean or math.hypot(pt[0] - clean[-1][0], pt[1] - clean[-1][1]) >= 0.05:
            clean.append(pt)
    if len(clean) < 2:
        return None
    is_closed = bool(closed) and len(clean) >= 3
    if is_closed and math.hypot(clean[-1][0] - clean[0][0], clean[-1][1] - clean[0][1]) > 1e-4:
        clean.append(clean[0])
    return VectorPath(
        points=clean,
        closed=is_closed,
        layer_id=layer_id,
        content_type=content_type,
        meta={"shape_kind": "polygon" if is_closed else "polyline"},
    )


# ======================== 手绘画笔平滑与抽稀管线 ========================


def polyline_length_mm(points: Sequence[tuple[float, float]]) -> float:
    """计算折线总弧长 (mm)。"""
    if len(points) < 2:
        return 0.0
    total = 0.0
    for a, b in zip(points, points[1:]):
        total += math.hypot(b[0] - a[0], b[1] - a[1])
    return total


def resample_stroke(points: Sequence[tuple[float, float]], step_mm: float = 0.35) -> list[tuple[float, float]]:
    """按固定弧长重采样手绘原始轨迹，消除平板/鼠标停顿处的密集噪点簇。"""
    if len(points) <= 2:
        return [(float(p[0]), float(p[1])) for p in points]
    step = max(0.08, float(step_mm))
    out: list[tuple[float, float]] = [(float(points[0][0]), float(points[0][1]))]
    carry = 0.0
    prev = out[0]
    for raw in points[1:]:
        cur = (float(raw[0]), float(raw[1]))
        seg_len = math.hypot(cur[0] - prev[0], cur[1] - prev[1])
        if seg_len < 1e-6:
            continue
        while carry + seg_len >= step:
            t = (step - carry) / seg_len
            nx = prev[0] + (cur[0] - prev[0]) * t
            ny = prev[1] + (cur[1] - prev[1]) * t
            out.append((nx, ny))
            prev = (nx, ny)
            seg_len = math.hypot(cur[0] - prev[0], cur[1] - prev[1])
            carry = 0.0
            if seg_len < 1e-6:
                break
        carry += seg_len
        prev = cur

    last = (float(points[-1][0]), float(points[-1][1]))
    if math.hypot(last[0] - out[-1][0], last[1] - out[-1][1]) > 0.05:
        out.append(last)
    return out


def _moving_avg_smooth(
    pts: Sequence[tuple[float, float]],
    *,
    closed: bool = False,
    iterations: int = 1,
) -> list[tuple[float, float]]:
    """轻度 [0.25, 0.5, 0.25] 邻域平滑滤波，抑制平板手指/手写笔高频手抖（锁定开曲线首尾端点）。"""
    cur = list(pts)
    n_iter = max(0, int(iterations))
    if n_iter == 0 or len(cur) < 3:
        return cur
    for _ in range(n_iter):
        if closed:
            ring = cur[:-1] if math.hypot(cur[0][0] - cur[-1][0], cur[0][1] - cur[-1][1]) < 1e-4 else cur
            m = len(ring)
            if m < 3:
                break
            nxt = [
                (
                    0.25 * ring[(i - 1) % m][0] + 0.50 * ring[i][0] + 0.25 * ring[(i + 1) % m][0],
                    0.25 * ring[(i - 1) % m][1] + 0.50 * ring[i][1] + 0.25 * ring[(i + 1) % m][1],
                )
                for i in range(m)
            ]
            cur = nxt + [nxt[0]]
        else:
            m = len(cur)
            nxt = [cur[0]]
            for i in range(1, m - 1):
                nxt.append(
                    (
                        0.25 * cur[i - 1][0] + 0.50 * cur[i][0] + 0.25 * cur[i + 1][0],
                        0.25 * cur[i - 1][1] + 0.50 * cur[i][1] + 0.25 * cur[i + 1][1],
                    )
                )
            nxt.append(cur[-1])
            cur = nxt
    return cur


def smooth_freehand_points(
    raw_points: Sequence[tuple[float, float]],
    *,
    smooth_level: int = 2,
    auto_close_mm: float = 3.0,
    min_length_mm: float = 0.6,
) -> tuple[list[tuple[float, float]], bool]:
    """将手绘原始采样点清洗、重采样、平滑并 RDP 抽稀，返回 `(points, closed)`。"""
    if len(raw_points) < 2:
        return [], False

    # 1. 基础去重
    dedup: list[tuple[float, float]] = [(float(raw_points[0][0]), float(raw_points[0][1]))]
    for p in raw_points[1:]:
        pt = (float(p[0]), float(p[1]))
        if math.hypot(pt[0] - dedup[-1][0], pt[1] - dedup[-1][1]) >= 0.08:
            dedup.append(pt)
    if len(dedup) < 2:
        return [], False

    total_len = polyline_length_mm(dedup)
    if total_len < max(0.2, float(min_length_mm)):
        return [], False

    # 2. 自动闭合判断（要求总弧长足够长，防止小钩或短撇被误判闭合）
    close_thr = max(0.0, float(auto_close_mm))
    end_gap = math.hypot(dedup[-1][0] - dedup[0][0], dedup[-1][1] - dedup[0][1])
    closed = (
        close_thr > 0.0
        and len(dedup) >= 5
        and total_len >= max(6.0, 3.2 * close_thr)
        and end_gap <= close_thr
    )
    if closed:
        # 首尾取均值作为平滑接缝点，消除闭合尖刺
        mx = 0.5 * (dedup[0][0] + dedup[-1][0])
        my = 0.5 * (dedup[0][1] + dedup[-1][1])
        dedup[0] = (mx, my)
        dedup[-1] = (mx, my)

    lvl = max(0, min(5, int(smooth_level)))
    if lvl == 0:
        pts = filter_and_merge_points(dedup, closed=closed, min_seg_mm=0.08, collinear_tol_mm=0.01)
        return (pts if len(pts) >= 2 else []), closed

    # 3. 档位映射（级别 1..5）：兼顾细节保真与 STM32 矢量高速切割流畅度
    #   (重采样步距 mm, 邻域去抖遍数, RDP 容差 mm, Chaikin 圆滑遍数)
    preset_table = {
        1: (0.28, 1, 0.12, 1),
        2: (0.45, 2, 0.22, 1),
        3: (0.60, 3, 0.30, 1),
        4: (0.80, 3, 0.42, 2),
        5: (1.00, 4, 0.55, 2),
    }
    step_mm, avg_iters, rdp_tol, chaikin_passes = preset_table[lvl]

    pts = resample_stroke(dedup, step_mm=step_mm)
    if closed and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) > 1e-4:
        pts.append(pts[0])

    pts = _moving_avg_smooth(pts, closed=closed, iterations=avg_iters)
    pts = rdp_simplify(pts, tol_mm=rdp_tol, closed=closed)
    pts = smooth_polyline_preserve_corners(pts, passes=chaikin_passes, closed=closed, sharp_angle_deg=105.0)
    # 最终再次以细容差清理 Chaikin 在平直段多插的冗余点与 <0.08 mm 碎段
    pts = rdp_simplify(pts, tol_mm=max(0.07, rdp_tol * 0.50), closed=closed)
    pts = filter_and_merge_points(pts, closed=closed, min_seg_mm=0.08, collinear_tol_mm=0.01)

    if len(pts) < (4 if closed else 2):
        # 过度抽稀保护：退回轻度清洗结果
        pts = filter_and_merge_points(dedup, closed=closed, min_seg_mm=0.08, collinear_tol_mm=0.01)
    if len(pts) < 2:
        return [], False
    return pts, closed


def build_freehand_path(
    raw_points: Sequence[tuple[float, float]],
    *,
    smooth_level: int = 2,
    auto_close_mm: float = 3.0,
    min_length_mm: float = 0.6,
    content_type: str = "vector_engrave",
    layer_id: str = "draw_freehand",
) -> VectorPath | None:
    """将手绘原始采样点直接构造成可供激光线条雕刻或切割的标准 `VectorPath`。"""
    pts, closed = smooth_freehand_points(
        raw_points,
        smooth_level=smooth_level,
        auto_close_mm=auto_close_mm,
        min_length_mm=min_length_mm,
    )
    if len(pts) < 2:
        return None
    return VectorPath(
        points=pts,
        closed=closed,
        layer_id=layer_id,
        content_type=content_type,
        meta={"shape_kind": "freehand", "smooth_level": int(smooth_level)},
    )


# ======================== 几何距离与命中检测辅助 ========================


def point_to_segment_distance_mm(
    pt: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
) -> float:
    """计算点 `pt` 到线段 `ab` 的欧氏最短距离 (mm)。"""
    px, py = float(pt[0]), float(pt[1])
    ax, ay = float(a[0]), float(a[1])
    bx, by = float(b[0]), float(b[1])
    vx, vy = bx - ax, by - ay
    seg_len2 = vx * vx + vy * vy
    if seg_len2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / seg_len2))
    proj_x = ax + t * vx
    proj_y = ay + t * vy
    return math.hypot(px - proj_x, py - proj_y)


def point_to_polyline_distance_mm(
    pt: tuple[float, float],
    points: Sequence[tuple[float, float]],
) -> float:
    """计算点 `pt` 到折线 `points` 的最短距离 (mm)。"""
    if not points:
        return math.inf
    if len(points) == 1:
        return math.hypot(float(pt[0]) - float(points[0][0]), float(pt[1]) - float(points[0][1]))
    best = math.inf
    for a, b in zip(points, points[1:]):
        d = point_to_segment_distance_mm(pt, a, b)
        if d < best:
            best = d
    return best
