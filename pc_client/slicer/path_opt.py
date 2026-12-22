"""路径优化引擎：微段过滤（< 0.05 mm）、共线合并、内孔优先拓扑排序与最近邻 + 2-opt TSP 空移优化。"""
from __future__ import annotations

import math
from typing import Sequence

from pc_client import ensure_shared_mt_job
from .svg_parser import VectorPath

MIN_SEG_MM = 0.05


def filter_and_merge_points(
    points: Sequence[tuple[float, float]],
    closed: bool = False,
    min_seg_mm: float = MIN_SEG_MM,
    collinear_tol_mm: float = 0.005,
) -> list[tuple[float, float]]:
    """过滤 < 0.05 mm 极短微段并合并共线冗余中间点，大幅减轻 USB 流式段开销。"""
    if len(points) < 2:
        return list(points)
    dedup = [points[0]]
    for pt in points[1:]:
        if math.hypot(pt[0] - dedup[-1][0], pt[1] - dedup[-1][1]) >= min_seg_mm:
            dedup.append(pt)
    if closed and len(dedup) >= 2:
        if math.hypot(dedup[-1][0] - dedup[0][0], dedup[-1][1] - dedup[0][1]) >= 1e-4:
            dedup.append(dedup[0])
    elif len(dedup) == 1 and math.hypot(points[-1][0] - points[0][0], points[-1][1] - points[0][1]) >= min_seg_mm:
        dedup.append(points[-1])

    if len(dedup) <= 2:
        return dedup

    merged = [dedup[0]]
    for i in range(1, len(dedup) - 1):
        ax, ay = merged[-1]
        bx, by = dedup[i]
        cx, cy = dedup[i + 1]
        dx, dy = cx - ax, cy - ay
        l = math.hypot(dx, dy)
        if l < 1e-9:
            continue
        # 点 B 到线段 AC 的垂直距离及是否顺向
        dist = abs(dx * (ay - by) - (ax - bx) * dy) / l
        dot = (bx - ax) * (cx - bx) + (by - ay) * (cy - by)
        if dist <= collinear_tol_mm and dot >= 0.0:
            continue
        merged.append((bx, by))
    merged.append(dedup[-1])
    return merged


def _bbox(pts: Sequence[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _compute_containment_depths(paths: list[VectorPath]) -> list[int]:
    """计算闭合轮廓嵌套深度（深度越深 = 越内层的内孔，切割时优先加工）。"""
    mt_job = ensure_shared_mt_job()
    n = len(paths)
    depths = [0] * n
    closed_indices = []
    bboxes = {}
    areas = {}
    for i, vp in enumerate(paths):
        if vp.closed and len(vp.points) >= 4:
            poly = vp.points[:-1] if math.hypot(vp.points[-1][0] - vp.points[0][0], vp.points[-1][1] - vp.points[0][1]) < 1e-3 else vp.points
            if len(poly) >= 3:
                closed_indices.append(i)
                bboxes[i] = _bbox(poly)
                areas[i] = mt_job.polygon_area(poly)

    for i in closed_indices:
        pt = paths[i].points[0]
        bi = bboxes[i]
        ai = areas[i]
        depth = 0
        for j in closed_indices:
            if i == j or areas[j] <= ai + 1e-3:
                continue
            bj = bboxes[j]
            if bi[0] < bj[0] - 1e-3 or bi[2] > bj[2] + 1e-3 or bi[1] < bj[1] - 1e-3 or bi[3] > bj[3] + 1e-3:
                continue
            outer_poly = paths[j].points[:-1] if math.hypot(
                paths[j].points[-1][0] - paths[j].points[0][0],
                paths[j].points[-1][1] - paths[j].points[0][1],
            ) < 1e-3 else paths[j].points
            if mt_job.point_in_polygon(pt[0], pt[1], outer_poly, eps=1e-4):
                depth += 1
        depths[i] = depth
    return depths


def _tsp_order_group(paths: list[VectorPath], start_xy: tuple[float, float]) -> tuple[list[VectorPath], tuple[float, float]]:
    """最近邻贪心 + 2-opt 局部交换优化空移距离（非闭合路径自动翻转取更近端点）。"""
    if len(paths) <= 1:
        if not paths:
            return [], start_xy
        p = paths[0]
        if not p.closed:
            d0 = math.hypot(p.points[0][0] - start_xy[0], p.points[0][1] - start_xy[1])
            d1 = math.hypot(p.points[-1][0] - start_xy[0], p.points[-1][1] - start_xy[1])
            if d1 < d0:
                p = VectorPath(
                    points=list(reversed(p.points)),
                    closed=p.closed,
                    layer_id=p.layer_id,
                    content_type=p.content_type,
                    power_permille=p.power_permille,
                    speed_mm_s=p.speed_mm_s,
                    min_power_permille=p.min_power_permille,
                    is_raster=p.is_raster,
                    meta=dict(p.meta),
                )
        return [p], p.points[-1]

    # 1. 最近邻构造初始序
    remaining = list(paths)
    ordered: list[VectorPath] = []
    cx, cy = start_xy
    while remaining:
        best_idx = 0
        best_dist = math.inf
        best_rev = False
        for idx, vp in enumerate(remaining):
            d_start = math.hypot(vp.points[0][0] - cx, vp.points[0][1] - cy)
            if d_start < best_dist:
                best_dist = d_start
                best_idx = idx
                best_rev = False
            if not vp.closed:
                d_end = math.hypot(vp.points[-1][0] - cx, vp.points[-1][1] - cy)
                if d_end < best_dist:
                    best_dist = d_end
                    best_idx = idx
                    best_rev = True
        chosen = remaining.pop(best_idx)
        if best_rev:
            chosen = VectorPath(
                points=list(reversed(chosen.points)),
                closed=chosen.closed,
                layer_id=chosen.layer_id,
                content_type=chosen.content_type,
                power_permille=chosen.power_permille,
                speed_mm_s=chosen.speed_mm_s,
                min_power_permille=chosen.min_power_permille,
                is_raster=chosen.is_raster,
                meta=dict(chosen.meta),
            )
        ordered.append(chosen)
        cx, cy = chosen.points[-1]

    # 2. 2-opt 局部改进（仅针对中等数量矢量路径，避免超大图耗时）
    m = len(ordered)
    if 4 <= m <= 250:
        def _travel_cost(seq: list[VectorPath]) -> float:
            cost = math.hypot(seq[0].points[0][0] - start_xy[0], seq[0].points[0][1] - start_xy[1])
            for k in range(len(seq) - 1):
                a = seq[k].points[-1]
                b = seq[k + 1].points[0]
                cost += math.hypot(b[0] - a[0], b[1] - a[1])
            return cost

        best_cost = _travel_cost(ordered)
        improved = True
        iters = 0
        while improved and iters < 20:
            improved = False
            iters += 1
            for i in range(m - 2):
                for j in range(i + 2, m):
                    cand = ordered[:i] + list(reversed(ordered[i:j])) + ordered[j:]
                    c = _travel_cost(cand)
                    if c + 1e-4 < best_cost:
                        ordered = cand
                        best_cost = c
                        improved = True
                        break
                if improved:
                    break

    return ordered, ordered[-1].points[-1]


def group_vector_paths_by_depth(
    paths: Sequence[VectorPath],
    start_xy: tuple[float, float] = (0.0, 0.0),
) -> list[list[VectorPath]]:
    """清洗轨迹并按闭合轮廓嵌套深度从深到浅分桶（最深内孔组在前，最外框组在后），每桶内执行 TSP 优化。"""
    cleaned: list[VectorPath] = []
    for vp in paths:
        if vp.is_raster:
            continue
        pts = filter_and_merge_points(vp.points, closed=vp.closed)
        if len(pts) >= 2:
            cleaned.append(
                VectorPath(
                    points=pts,
                    closed=vp.closed,
                    layer_id=vp.layer_id,
                    content_type=vp.content_type,
                    power_permille=vp.power_permille,
                    speed_mm_s=vp.speed_mm_s,
                    min_power_permille=vp.min_power_permille,
                    is_raster=False,
                    meta=dict(vp.meta),
                )
            )
    if not cleaned:
        return []

    depths = _compute_containment_depths(cleaned)
    by_depth: dict[int, list[VectorPath]] = {}
    for vp, d in zip(cleaned, depths):
        by_depth.setdefault(d, []).append(vp)

    groups: list[list[VectorPath]] = []
    cur_xy = start_xy
    for d in sorted(by_depth.keys(), reverse=True):
        grp, cur_xy = _tsp_order_group(by_depth[d], cur_xy)
        if grp:
            groups.append(grp)
    return groups


def optimize_vector_paths(
    paths: Sequence[VectorPath],
    start_xy: tuple[float, float] = (0.0, 0.0),
    inner_holes_first: bool = True,
) -> list[VectorPath]:
    """对同组矢量路径执行微段过滤、共线合并、内孔优先分层与 TSP 空移优化。"""
    cleaned: list[VectorPath] = []
    for vp in paths:
        if vp.is_raster:
            cleaned.append(vp)
            continue
        pts = filter_and_merge_points(vp.points, closed=vp.closed)
        if len(pts) >= 2:
            cleaned.append(
                VectorPath(
                    points=pts,
                    closed=vp.closed,
                    layer_id=vp.layer_id,
                    content_type=vp.content_type,
                    power_permille=vp.power_permille,
                    speed_mm_s=vp.speed_mm_s,
                    min_power_permille=vp.min_power_permille,
                    is_raster=False,
                    meta=dict(vp.meta),
                )
            )
    if not cleaned:
        return []

    # 光栅扫描行保持逐行 Zigzag 顺序，不打乱
    raster_paths = [p for p in cleaned if p.is_raster]
    vec_paths = [p for p in cleaned if not p.is_raster]
    if not vec_paths:
        return raster_paths

    if inner_holes_first:
        out_vec: list[VectorPath] = []
        for grp in group_vector_paths_by_depth(vec_paths, start_xy=start_xy):
            out_vec.extend(grp)
        return raster_paths + out_vec

    ordered, _ = _tsp_order_group(vec_paths, start_xy)
    return raster_paths + ordered
