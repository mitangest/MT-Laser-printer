"""绘画感与分区打印引擎（阶段 3 · 方向二，纯 NumPy + Pillow 零重依赖）。

落地经本机 CoreXY 物理特性验证的三种高价值形态（明确排除纯照片碎色块 Offset Fill 反模式）：
  - 形态 3A：孤岛式智能分区光栅（Island / Flood Raster）
    对量化后的二维非零掩膜做可分离盒膨胀聚类 + 4-连通域标号 + 极小岛并入 + 最近邻 TSP 排岛，
    每岛内部独立双向/单向扫描，彻底跳过大片空白且零拼接缝，100% 原生兼容现有 RDK & STM32；
  - 形态 3B：45° CoreXY 专属多级艺术素描排线（Multi-level Cross-Hatching）
    利用 CoreXY 沿 ±45° 移动时仅单电机运动（另一电机完全静止）的物理红利，解析生成严格 ±45° 的
    3–4 档明暗交错素描斜线，零双电机量化失配、零旋转模糊，自带断线桥接与碎段剔除；
  - 形态 3C：「先勾线，再上色」混合模式（Comic / Illustration Hybrid）
    高黑度阈值提取矢量黑线层 + 可选淡化上色层线稿区防双重过烧 + 光栅/排线上色，
    原生输出单份混合 `.mtjob`（先扫上色、再走矢量精准勾墨线）。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import numpy as np
from PIL import Image

from pc_client import ensure_shared_mt_job
from .halftone import HalftonePreprocessConfig
from .svg_parser import VectorPath
from .vectorize import VectorizeConfig, vectorize_bitmap_with_stats


# ---------------------------------------------------------------------------
# 通用纯 NumPy 快速形态学盒膨胀 & 4-连通域标号
# ---------------------------------------------------------------------------


def _box_dilate_bool(mask: np.ndarray, rx: int, ry: int) -> np.ndarray:
    """纯 NumPy O(HW) 可分离矩形盒膨胀（2 次 1D 前缀和滑窗）。"""
    out = np.asarray(mask, dtype=bool)
    if not out.any():
        return out.copy()

    if rx > 0:
        win_x = 2 * rx + 1
        pad_x = np.pad(out.astype(np.int32), ((0, 0), (rx, rx)), mode="constant", constant_values=0)
        cs_x = np.pad(pad_x, ((0, 0), (1, 0)), mode="constant", constant_values=0)
        np.cumsum(cs_x, axis=1, out=cs_x)
        out = (cs_x[:, win_x:] - cs_x[:, :-win_x]) > 0

    if ry > 0:
        win_y = 2 * ry + 1
        pad_y = np.pad(out.astype(np.int32), ((ry, ry), (0, 0)), mode="constant", constant_values=0)
        cs_y = np.pad(pad_y, ((1, 0), (0, 0)), mode="constant", constant_values=0)
        np.cumsum(cs_y, axis=0, out=cs_y)
        out = (cs_y[win_y:, :] - cs_y[:-win_y, :]) > 0

    return out


def _label_connected_components_4(mask: np.ndarray) -> tuple[np.ndarray, int]:
    """高速行游程并查集 4-连通域标号，返回 `(labels_int32, num_components)`（0 为背景）。"""
    m = np.asarray(mask, dtype=bool)
    h, w = m.shape
    labels = np.zeros((h, w), dtype=np.int32)
    if not m.any():
        return labels, 0

    pad = np.zeros((h, w + 2), dtype=np.uint8)
    pad[:, 1 : w + 1] = m
    diffs = np.diff(pad.astype(np.int8), axis=1)
    sy, sx = np.nonzero(diffs == 1)
    ey, ex = np.nonzero(diffs == -1)
    n_runs = int(sy.size)
    if n_runs == 0:
        return labels, 0

    run_y = sy.tolist()
    run_x0 = sx.tolist()
    run_x1 = ex.tolist()

    row_ranges: list[tuple[int, int]] = [(0, 0)] * h
    idx = 0
    while idx < n_runs:
        y = run_y[idx]
        start = idx
        idx += 1
        while idx < n_runs and run_y[idx] == y:
            idx += 1
        row_ranges[y] = (start, idx)

    parent = list(range(n_runs))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for y in range(1, h):
        p0, p1 = row_ranges[y - 1]
        c0, c1 = row_ranges[y]
        if p0 == p1 or c0 == c1:
            continue
        i, j = p0, c0
        while i < p1 and j < c1:
            a0, a1 = run_x0[i], run_x1[i]
            b0, b1 = run_x0[j], run_x1[j]
            # 4-连通：区间 [a0, a1) 与 [b0, b1) 严格重叠 (b0 < a1 and a0 < b1)
            if b0 < a1 and a0 < b1:
                _union(i, j)
            if a1 < b1:
                i += 1
            else:
                j += 1

    root_to_id: dict[int, int] = {}
    next_id = 1
    for k in range(n_runs):
        r = _find(k)
        cid = root_to_id.get(r)
        if cid is None:
            cid = next_id
            next_id += 1
            root_to_id[r] = cid
        labels[run_y[k], run_x0[k] : run_x1[k]] = cid

    return labels, next_id - 1


# ---------------------------------------------------------------------------
# 形态 3A：孤岛式智能分区光栅（Island / Flood Raster）
# ---------------------------------------------------------------------------


def slice_levels_into_island_rows(
    levels_2d: np.ndarray,
    origin_x_mm: float,
    origin_y_mm: float,
    dx_mm: float,
    dy_mm: float,
    pw_um: int,
    fmt: int,
    *,
    is_y_axis: bool = False,
    bidirectional: bool = True,
    island_gap_mm: float = 6.0,
    min_island_area_mm2: float = 4.0,
    start_xy_mm: tuple[float, float] = (0.0, 0.0),
) -> tuple[list, dict]:
    """将量化后的二维像素强度矩阵按空间聚类拆分为独立孤岛，逐岛 TSP 顺序生成原生 `RasterRow`。

    特性：
      - 相距 `< island_gap_mm`（默认 6.0 mm）的图文自动合并为同一岛，防止把文字拆碎导致空移增多；
      - 面积 `< min_island_area_mm2`（默认 4.0 mm²）的极小岛自动并入最近大岛；
      - 严格基于原始像素标号掩膜拆分，保证零漏点、零重叠双烧、岛内扫描方向严格交替、零拼接缝。
    """
    mt_job = ensure_shared_mt_job()
    lvl = np.asarray(levels_2d, dtype=np.uint8)
    nz_mask = lvl > 0
    if not nz_mask.any():
        return [], {"island_count": 0, "island_bboxes_mm": [], "row_count": 0}

    gap = max(0.5, float(island_gap_mm))
    rx = max(0, int(round(0.5 * gap / max(1e-4, float(dx_mm)))))
    ry = max(0, int(round(0.5 * gap / max(1e-4, float(dy_mm)))))

    dilated = _box_dilate_bool(nz_mask, rx=rx, ry=ry)
    labels, num_raw = _label_connected_components_4(dilated)

    # 仅保留真正包含非零有效像素的连通分量，并统计其真实（未膨胀）包围盒与质心
    nz_y, nz_x = np.nonzero(nz_mask)
    nz_lab = labels[nz_y, nz_x]
    uniq_ids = np.unique(nz_lab)
    uniq_ids = uniq_ids[uniq_ids > 0]

    island_info: dict[int, dict] = {}
    for cid_np in uniq_ids:
        cid = int(cid_np)
        sel = nz_lab == cid
        ys = nz_y[sel]
        xs = nz_x[sel]
        r0, r1 = int(ys.min()), int(ys.max()) + 1
        c0, c1 = int(xs.min()), int(xs.max()) + 1
        w_mm = (c1 - c0) * dx_mm
        h_mm = (r1 - r0) * dy_mm
        cx_mm = origin_x_mm + (float(xs.mean()) + 0.5) * dx_mm
        cy_mm = origin_y_mm + (float(ys.mean()) + 0.5) * dy_mm
        island_info[cid] = {
            "r0": r0,
            "r1": r1,
            "c0": c0,
            "c1": c1,
            "bbox_area_mm2": w_mm * h_mm,
            "centroid": (cx_mm, cy_mm),
        }

    # 过滤/合并极小岛（面积 < min_island_area_mm2 且存在大岛时并入质心最近大岛）
    min_area = max(0.0, float(min_island_area_mm2))
    large_ids = [cid for cid, info in island_info.items() if info["bbox_area_mm2"] >= min_area]
    small_ids = [cid for cid, info in island_info.items() if info["bbox_area_mm2"] < min_area]
    if large_ids and small_ids:
        for sid in small_ids:
            sx, sy = island_info[sid]["centroid"]
            nearest = min(
                large_ids,
                key=lambda lid: (island_info[lid]["centroid"][0] - sx) ** 2 + (island_info[lid]["centroid"][1] - sy) ** 2,
            )
            labels[labels == sid] = nearest
            # 扩充目标大岛的真实包围盒
            sinfo = island_info.pop(sid)
            linfo = island_info[nearest]
            linfo["r0"] = min(linfo["r0"], sinfo["r0"])
            linfo["r1"] = max(linfo["r1"], sinfo["r1"])
            linfo["c0"] = min(linfo["c0"], sinfo["c0"])
            linfo["c1"] = max(linfo["c1"], sinfo["c1"])

    # 最近邻 TSP 排序各岛（从 start_xy_mm 出发）
    remaining = list(island_info.keys())
    ordered_ids: list[int] = []
    cur_x, cur_y = float(start_xy_mm[0]), float(start_xy_mm[1])
    while remaining:
        best_cid = min(
            remaining,
            key=lambda cid: (island_info[cid]["centroid"][0] - cur_x) ** 2 + (island_info[cid]["centroid"][1] - cur_y) ** 2,
        )
        remaining.remove(best_cid)
        ordered_ids.append(best_cid)
        cur_x, cur_y = island_info[best_cid]["centroid"]

    out_rows = []
    island_bboxes_mm: list[tuple[float, float, float, float]] = []

    for cid in ordered_ids:
        info = island_info[cid]
        r0_b, r1_b = info["r0"], info["r1"]
        c0_b, c1_b = info["c0"], info["c1"]
        island_bboxes_mm.append(
            (
                round(origin_x_mm + c0_b * dx_mm, 2),
                round(origin_y_mm + r0_b * dy_mm, 2),
                round(origin_x_mm + c1_b * dx_mm, 2),
                round(origin_y_mm + r1_b * dy_mm, 2),
            )
        )
        sub_mask = labels[r0_b:r1_b, c0_b:c1_b] == cid
        sub_lvl = np.where(sub_mask, lvl[r0_b:r1_b, c0_b:c1_b], 0)

        scan_idx = 0
        if is_y_axis:
            for dc in range(c1_b - c0_b):
                col = sub_lvl[:, dc]
                nz = np.nonzero(col)[0]
                if nz.size == 0:
                    continue
                lr0 = int(nz[0])
                lr1 = int(nz[-1]) + 1
                c_abs = c0_b + dc
                r_abs0 = r0_b + lr0
                x0_um = int(round((origin_x_mm + (c_abs + 0.5) * dx_mm) * 1000.0))
                y_um = int(round(origin_y_mm * 1000.0)) + r_abs0 * pw_um
                out_rows.append(
                    mt_job.RasterRow.from_levels(
                        y_um=y_um,
                        x0_um=x0_um,
                        pw_um=pw_um,
                        levels=col[lr0:lr1].tolist(),
                        direction=((scan_idx & 1) if bidirectional else 0),
                        fmt=fmt,
                    )
                )
                scan_idx += 1
        else:
            for dr in range(r1_b - r0_b):
                line = sub_lvl[dr]
                nz = np.nonzero(line)[0]
                if nz.size == 0:
                    continue
                lc0 = int(nz[0])
                lc1 = int(nz[-1]) + 1
                r_abs = r0_b + dr
                c_abs0 = c0_b + lc0
                y_um = int(round((origin_y_mm + (r_abs + 0.5) * dy_mm) * 1000.0))
                x0_um = int(round(origin_x_mm * 1000.0)) + c_abs0 * pw_um
                out_rows.append(
                    mt_job.RasterRow.from_levels(
                        y_um=y_um,
                        x0_um=x0_um,
                        pw_um=pw_um,
                        levels=line[lc0:lc1].tolist(),
                        direction=((scan_idx & 1) if bidirectional else 0),
                        fmt=fmt,
                    )
                )
                scan_idx += 1

    stats = {
        "island_count": len(ordered_ids),
        "island_bboxes_mm": island_bboxes_mm,
        "row_count": len(out_rows),
        "raw_components": num_raw,
    }
    return out_rows, stats


# ---------------------------------------------------------------------------
# 形态 3B：45° CoreXY 专属多级艺术素描排线（Multi-level Cross-Hatching）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CrossHatchConfig:
    """CoreXY ±45° 单电机多级素描交叉排线参数。"""

    levels: int = 4                 # 2..4 档明暗层次
    base_spacing_mm: float = 0.30   # 最密排线间距 (mm，最低可调至 0.08 mm 贴近光斑)；浅灰档自动使用 2*base，深灰档居中加密至 base
    angles_deg: tuple[float, ...] = (45.0, 135.0, 45.0, 135.0)
    thresholds: tuple[float, ...] = (0.22, 0.45, 0.68, 0.85)  # 黑度触发阈值 [0..1]
    min_seg_mm: float = 0.35        # 剔除 < 0.35 mm 极短碎点，防止矢量空移过多
    bridge_gap_mm: float = 0.30     # 同斜线上间距 < 0.30 mm 的断裂自动桥接合并
    power_scale: float = 0.70       # 交叉点 2x 热叠加，建议按该比例降低单线功率防烧穿
    invert: bool = False
    max_sample_px: int = 1000


def _clip_line_to_rect(
    p_dist: float,
    ux: float,
    uy: float,
    nx: float,
    ny: float,
    w_mm: float,
    h_mm: float,
) -> tuple[float, float, float, float] | None:
    """解析裁剪无限直线 `x*nx + y*ny = p_dist` 至矩形 `[0, w_mm] × [0, h_mm]`，返回 `(x0, y0, x1, y1)`。"""
    # 直线参数方程：P(s) = p_dist * n + s * u，利用 Liang-Barsky 求 s ∈ [s_min, s_max]
    bx = p_dist * nx
    by = p_dist * ny
    s_min = -1e18
    s_max = 1e18

    for origin, d, lo, hi in ((bx, ux, 0.0, w_mm), (by, uy, 0.0, h_mm)):
        if abs(d) < 1e-12:
            if origin < lo - 1e-9 or origin > hi + 1e-9:
                return None
        else:
            t0 = (lo - origin) / d
            t1 = (hi - origin) / d
            if t0 > t1:
                t0, t1 = t1, t0
            if t0 > s_min:
                s_min = t0
            if t1 < s_max:
                s_max = t1
            if s_min >= s_max - 1e-6:
                return None

    return (
        bx + s_min * ux,
        by + s_min * uy,
        bx + s_max * ux,
        by + s_max * uy,
    )


def _bilinear_sample_2d(arr: np.ndarray, xs_px: np.ndarray, ys_px: np.ndarray) -> np.ndarray:
    """纯 NumPy 向量化双线性采样（零图像旋转模糊，精确沿物理斜线读取灰度）。"""
    h, w = arr.shape
    x = np.clip(xs_px, 0.0, float(w - 1))
    y = np.clip(ys_px, 0.0, float(h - 1))
    x0 = np.floor(x).astype(np.int32)
    y0 = np.floor(y).astype(np.int32)
    x1 = np.minimum(x0 + 1, w - 1)
    y1 = np.minimum(y0 + 1, h - 1)
    fx = (x - x0).astype(np.float32)
    fy = (y - y0).astype(np.float32)

    v00 = arr[y0, x0]
    v10 = arr[y0, x1]
    v01 = arr[y1, x0]
    v11 = arr[y1, x1]
    return (
        v00 * (1.0 - fx) * (1.0 - fy)
        + v10 * fx * (1.0 - fy)
        + v01 * (1.0 - fx) * fy
        + v11 * fx * fy
    )


def _tier_schedule(cfg: CrossHatchConfig) -> list[tuple[int, float, float, float, float]]:
    """生成分层排线计划：`(tier_idx, darkness_thresh, angle_deg, spacing_mm, phase_offset_mm)`。

    第 1/2 档使用 `2*base` 间距铺设 45°/135° 主网；第 3/4 档在相邻线正中偏移 `+base` 加密，
    保证同向斜线绝不重叠双烧且从浅到深逐层呈现出素描叠加层次感。
    """
    n_lvl = max(1, min(4, int(cfg.levels)))
    base = max(0.08, min(5.0, float(cfg.base_spacing_mm)))
    angles = list(cfg.angles_deg) if cfg.angles_deg else [45.0, 135.0, 45.0, 135.0]
    while len(angles) < 4:
        angles.append(45.0 if len(angles) % 2 == 0 else 135.0)

    if len(cfg.thresholds) >= n_lvl:
        ths = [max(0.05, min(0.98, float(cfg.thresholds[i]))) for i in range(n_lvl)]
    else:
        ths = np.linspace(0.22, 0.85, n_lvl).tolist()

    if n_lvl == 1:
        return [(0, ths[0], float(angles[0]), base, 0.0)]
    if n_lvl == 2:
        return [
            (0, ths[0], float(angles[0]), base * 1.5, 0.0),
            (1, ths[1], float(angles[1]), base * 1.5, 0.0),
        ]
    if n_lvl == 3:
        return [
            (0, ths[0], float(angles[0]), base * 2.0, 0.0),
            (1, ths[1], float(angles[1]), base * 2.0, 0.0),
            (2, ths[2], float(angles[2]), base * 2.0, base),
        ]
    return [
        (0, ths[0], float(angles[0]), base * 2.0, 0.0),
        (1, ths[1], float(angles[1]), base * 2.0, 0.0),
        (2, ths[2], float(angles[2]), base * 2.0, base),
        (3, ths[3], float(angles[3]), base * 2.0, base),
    ]


def generate_cross_hatch_paths_with_stats(
    image_source: str | Path | Image.Image,
    width_mm: float,
    height_mm: float | None = None,
    cfg: CrossHatchConfig | None = None,
    *,
    base_power_permille: int | None = None,
    speed_mm_s: float | None = None,
    layer_prefix: str = "hatch",
) -> tuple[list[VectorPath], dict]:
    """生成 CoreXY ±45° 多级素描排线 `list[VectorPath]`（对象局部坐标 `0..w_mm, 0..h_mm`）及统计信息。"""
    t0 = time.perf_counter()
    c = cfg if cfg is not None else CrossHatchConfig()
    img = image_source.convert("L") if isinstance(image_source, Image.Image) else Image.open(image_source).convert("L")
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return [], {"path_count": 0, "total_length_mm": 0.0, "tier_counts": [], "elapsed_ms": 0.0}

    w_mm = max(1.0, float(width_mm))
    h_mm = (w_mm * src_h / src_w) if height_mm is None else max(1.0, float(height_mm))

    max_px = max(64, int(c.max_sample_px))
    if max(src_w, src_h) > max_px:
        scale = max_px / float(max(src_w, src_h))
        img = img.resize((max(8, int(round(src_w * scale))), max(8, int(round(src_h * scale)))), Image.Resampling.LANCZOS)

    gray = np.asarray(img, dtype=np.float32)
    if c.invert:
        gray = 255.0 - gray
    dark = np.clip((255.0 - gray) * (1.0 / 255.0), 0.0, 1.0)
    # 纯白背景 (>= 247) 严格不排线
    dark[gray >= 247.0] = 0.0

    img_h, img_w = dark.shape
    px_per_mm_x = (img_w - 1) / w_mm if img_w > 1 else 0.0
    px_per_mm_y = (img_h - 1) / h_mm if img_h > 1 else 0.0

    min_seg = max(0.08, float(c.min_seg_mm))
    bridge_gap = max(0.0, float(c.bridge_gap_mm))
    eff_base_sp = max(0.08, float(c.base_spacing_mm))
    ds_mm = min(0.08, max(0.04, eff_base_sp * 0.5))  # 沿斜线 40..80 µm 自适应高精度采样（超密排线同步细化）

    eff_power: int | None = None
    if base_power_permille is not None:
        eff_power = max(1, min(1000, int(round(float(base_power_permille) * max(0.2, min(1.0, float(c.power_scale)))))))

    schedule = _tier_schedule(c)
    corners = ((0.0, 0.0), (w_mm, 0.0), (w_mm, h_mm), (0.0, h_mm))
    all_paths: list[VectorPath] = []
    tier_counts: list[int] = []
    total_len = 0.0

    for tier_idx, thresh, angle_deg, spacing, phase in schedule:
        rad = math.radians(angle_deg)
        ux, uy = math.cos(rad), math.sin(rad)
        nx, ny = -uy, ux

        projs = [cx * nx + cy * ny for cx, cy in corners]
        p_min, p_max = min(projs), max(projs)
        # 对齐到全局规则网线相位，确保第 3/4 档严格落在第 1/2 档正中
        k_start = math.floor((p_min - phase) / spacing)
        k_end = math.ceil((p_max - phase) / spacing)

        tier_n = 0
        line_ord = 0
        for k in range(k_start, k_end + 1):
            p_val = phase + k * spacing
            clipped = _clip_line_to_rect(p_val, ux, uy, nx, ny, w_mm, h_mm)
            if clipped is None:
                continue
            x0, y0, x1, y1 = clipped
            seg_len = math.hypot(x1 - x0, y1 - y0)
            if seg_len < min_seg:
                continue

            n_samples = max(2, int(math.ceil(seg_len / ds_mm)) + 1)
            ss = np.linspace(0.0, seg_len, n_samples, dtype=np.float32)
            xs_mm = x0 + ss * ux
            ys_mm = y0 + ss * uy
            vals = _bilinear_sample_2d(dark, xs_mm * px_per_mm_x, ys_mm * px_per_mm_y)
            hits = vals >= float(thresh)
            if not hits.any():
                continue

            # RLE 提取连续命中区间 [s_start, s_end]
            pad_h = np.empty(n_samples + 2, dtype=np.int8)
            pad_h[0] = 0
            pad_h[1:-1] = hits
            pad_h[-1] = 0
            d = np.diff(pad_h)
            starts = np.nonzero(d == 1)[0]
            ends = np.nonzero(d == -1)[0]

            step_s = seg_len / float(n_samples - 1)
            raw_runs: list[list[float]] = []
            for a, b in zip(starts.tolist(), ends.tolist()):
                s0 = float(a) * step_s
                s1 = min(seg_len, float(b - 1) * step_s)
                if raw_runs and (s0 - raw_runs[-1][1]) <= bridge_gap:
                    raw_runs[-1][1] = max(raw_runs[-1][1], s1)
                else:
                    raw_runs.append([s0, s1])

            kept = [(s0, s1) for s0, s1 in raw_runs if (s1 - s0) >= min_seg]
            if not kept:
                continue

            # 奇偶行 Zigzag 往返方向，减少空移
            reverse = (line_ord & 1) == 1
            if reverse:
                kept.reverse()
            line_ord += 1

            for s0, s1 in kept:
                if reverse:
                    s0, s1 = s1, s0
                p0 = (round(max(0.0, min(w_mm, x0 + s0 * ux)), 3), round(max(0.0, min(h_mm, y0 + s0 * uy)), 3))
                p1 = (round(max(0.0, min(w_mm, x0 + s1 * ux)), 3), round(max(0.0, min(h_mm, y0 + s1 * uy)), 3))
                plen = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
                if plen < min_seg * 0.9:
                    continue
                all_paths.append(
                    VectorPath(
                        points=[p0, p1],
                        closed=False,
                        layer_id=f"{layer_prefix}_L{tier_idx + 1}",
                        content_type="vector_engrave",
                        power_permille=eff_power,
                        speed_mm_s=speed_mm_s,
                        min_power_permille=0,
                        is_raster=False,
                        meta={"hatch_tier": tier_idx, "hatch_angle_deg": float(angle_deg)},
                    )
                )
                tier_n += 1
                total_len += plen
        tier_counts.append(tier_n)

    eff_spd = float(speed_mm_s) if (speed_mm_s is not None and speed_mm_s > 0) else 45.0
    est_s = total_len / max(5.0, eff_spd) + len(all_paths) * 0.08
    stats = {
        "path_count": len(all_paths),
        "tier_counts": tier_counts,
        "total_length_mm": round(total_len, 2),
        "recommended_power_permille": eff_power,
        "est_seconds": round(est_s, 1),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }
    return all_paths, stats


def generate_cross_hatch_paths(
    image_source: str | Path | Image.Image,
    width_mm: float,
    height_mm: float | None = None,
    cfg: CrossHatchConfig | None = None,
    *,
    base_power_permille: int | None = None,
    speed_mm_s: float | None = None,
    layer_prefix: str = "hatch",
) -> list[VectorPath]:
    """生成 CoreXY ±45° 多级素描交叉排线 `list[VectorPath]`。"""
    paths, _ = generate_cross_hatch_paths_with_stats(
        image_source,
        width_mm=width_mm,
        height_mm=height_mm,
        cfg=cfg,
        base_power_permille=base_power_permille,
        speed_mm_s=speed_mm_s,
        layer_prefix=layer_prefix,
    )
    return paths


# ---------------------------------------------------------------------------
# 形态 3C：「先勾线，再上色」混合模式（Comic / Illustration Hybrid）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HybridComicConfig:
    """动漫/插画「先勾线后上色」混合切片参数。"""

    outline_threshold: int = 95             # 仅提取深黑主墨线（默认 < 95），保留浅灰/中灰阴影给上色层
    outline_mode: str = "centerline"        # "centerline" | "outline"
    outline_prune_mm: float = 0.6
    outline_simplify_mm: float = 0.10
    outline_denoise_radius: int = 1
    mask_outline_from_fill: bool = True     # 对上色层被矢量覆盖的黑边做淡化掩膜，防止双重过烧焦糊
    outline_mask_dilate_px: int = 1         # 线稿淡化区膨胀半径 (px)
    outline_fade_factor: float = 0.85       # 0.0=不淡化, 1.0=完全挖白, 0.85=淡化 85% 兼顾零白缝与防焦糊
    fill_mode: str = "raster"               # "raster" (光栅/加网上色) | "cross_hatch" (45° 排线上色)
    raster_dither_mode: str = "blue_noise"  # fill_mode=="raster" 时使用的模式
    island_mode: bool = True                # 上色光栅层默认开启孤岛分区跳过空白
    island_gap_mm: float = 6.0


@dataclass
class HybridComicResult:
    """混合模式切片产出：同时包含矢量黑线层、上色光栅/排线层与淡化后的上色位图。"""

    outline_paths: list[VectorPath] = field(default_factory=list)
    fill_paths: list[VectorPath] = field(default_factory=list)
    raster_rows: list = field(default_factory=list)
    raster_cfg: dict = field(default_factory=dict)
    fill_image: Image.Image | None = None
    stats: dict = field(default_factory=dict)


def _box_erode_bool(mask: np.ndarray, rx: int, ry: int) -> np.ndarray:
    """基于反相膨胀实现 O(HW) 矩形盒腐蚀（用于分离细墨线与大面积实心黑发/暗部填充区）。"""
    arr = np.asarray(mask, dtype=bool)
    if (rx <= 0 and ry <= 0) or not arr.any():
        return arr.copy()
    return ~_box_dilate_bool(~arr, rx=rx, ry=ry)


def build_faded_fill_image(
    source_image: Image.Image,
    *,
    outline_threshold: int = 95,
    dilate_px: int = 1,
    fade_factor: float = 0.85,
    preserve_solid_fills: bool = True,
) -> Image.Image:
    """将原图中已被矢量细墨线覆盖的像素按 `fade_factor` 淡化防重烧，同时保护大面积实心黑发/阴影不被漂白。

    原理：对 `gray < outline_threshold` 执行形态学开运算，提取宽度大于细线阈值的实心暗块核心，
    仅淡化细墨线与实心暗块外缘 2 px 接缝，完整保留头发、衣物等大块暗部给光栅/45° 排线上色。
    """
    img = source_image.convert("L")
    fade = max(0.0, min(1.0, float(fade_factor)))
    if fade <= 1e-4:
        return img.copy()

    gray = np.asarray(img, dtype=np.float32)
    h, w = gray.shape
    ink_mask = gray < float(max(1, min(254, int(outline_threshold))))
    if not ink_mask.any():
        return img.copy()

    solid_interior = np.zeros_like(ink_mask, dtype=bool)
    if preserve_solid_fills and min(h, w) >= 48:
        # 细线边框通常 <= 12~16 px；仅保留宽于 2*r_solid+1 的大面积实心暗区内部给上色层
        r_solid = max(6, min(10, int(round(min(h, w) * 0.022))))
        core = _box_erode_bool(ink_mask, rx=r_solid, ry=r_solid)
        if core.any():
            r_recover = max(1, r_solid - 2)
            solid_interior = _box_dilate_bool(core, rx=r_recover, ry=r_recover) & ink_mask

    fade_mask = ink_mask & (~solid_interior)
    r = max(0, min(6, int(dilate_px)))
    if r > 0 and fade_mask.any():
        fade_mask = _box_dilate_bool(fade_mask, rx=r, ry=r) & (~solid_interior)

    faded = np.where(fade_mask, gray + fade * (255.0 - gray), gray)
    return Image.fromarray(np.clip(np.rint(faded), 0.0, 255.0).astype(np.uint8), mode="L")


def build_hybrid_comic_job(
    image_source: str | Path | Image.Image,
    origin_x_mm: float,
    origin_y_mm: float,
    width_mm: float,
    height_mm: float | None = None,
    cfg: HybridComicConfig | None = None,
    *,
    line_interval_mm: float = 0.15,
    overscan_mm: float = 6.0,
    backlash_mm: float = 0.0,
    power_permille: int = 200,
    speed_mm_s: float = 55.0,
    outline_power_permille: int | None = None,
    outline_speed_mm_s: float = 35.0,
    bidirectional: bool = False,
    scan_axis: str = "y",
    preprocess_cfg: HalftonePreprocessConfig | None = None,
    hatch_cfg: CrossHatchConfig | None = None,
) -> HybridComicResult:
    """从同一位图构建「先上色（光栅或 45° 排线）+ 后勾线（矢量主墨线）」混合加工数据。

    返回的 `outline_paths` 与 `fill_paths` 已平移至台面绝对坐标 `(origin_x_mm, origin_y_mm)`，
    可直接传入 `export_mtjob_file(layers=..., raster_rows=..., raster_cfg=...)`。
    """
    from .raster_slicer import slice_raster_rows

    t0 = time.perf_counter()
    c = cfg if cfg is not None else HybridComicConfig()
    img = image_source.convert("L") if isinstance(image_source, Image.Image) else Image.open(image_source).convert("L")
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return HybridComicResult()

    w_mm = max(1.0, float(width_mm))
    h_mm = (w_mm * src_h / src_w) if height_mm is None else max(1.0, float(height_mm))
    ox, oy = float(origin_x_mm), float(origin_y_mm)

    # 1. 提取深黑主墨线矢量层（对象局部坐标 -> 平移至台面绝对坐标）
    vec_cfg = VectorizeConfig(
        mode=c.outline_mode,
        threshold_mode="manual",
        manual_threshold=max(1, min(254, int(c.outline_threshold))),
        denoise_radius=c.outline_denoise_radius,
        prune_spur_mm=c.outline_prune_mm,
        simplify_tol_mm=c.outline_simplify_mm,
        smooth_passes=1,
    )
    local_outlines, vec_stats = vectorize_bitmap_with_stats(
        img,
        width_mm=w_mm,
        height_mm=h_mm,
        cfg=vec_cfg,
        layer_id="hybrid_outline",
        content_type="vector_engrave",
        power_permille=outline_power_permille if outline_power_permille is not None else power_permille,
        speed_mm_s=outline_speed_mm_s,
    )
    outline_paths = [
        VectorPath(
            points=[(round(px + ox, 3), round(py + oy, 3)) for px, py in vp.points],
            closed=vp.closed,
            layer_id="hybrid_outline",
            content_type="vector_engrave",
            power_permille=vp.power_permille,
            speed_mm_s=vp.speed_mm_s,
            min_power_permille=0,
            is_raster=False,
            meta=dict(vp.meta),
        )
        for vp in local_outlines
    ]

    # 2. 构造淡化后的上色层底图（防止墨线处矢量+光栅双重过烧焦糊）
    fill_img = (
        build_faded_fill_image(
            img,
            outline_threshold=c.outline_threshold,
            dilate_px=c.outline_mask_dilate_px,
            fade_factor=c.outline_fade_factor,
        )
        if c.mask_outline_from_fill
        else img.copy()
    )

    # 3. 生成上色层（光栅或 45° 艺术排线）
    fill_paths: list[VectorPath] = []
    raster_rows: list = []
    raster_cfg: dict = {}
    fill_mode = str(c.fill_mode or "raster").strip().lower()

    if fill_mode == "cross_hatch":
        local_hatch, _hstats = generate_cross_hatch_paths_with_stats(
            fill_img,
            width_mm=w_mm,
            height_mm=h_mm,
            cfg=hatch_cfg or CrossHatchConfig(),
            base_power_permille=power_permille,
            speed_mm_s=speed_mm_s,
            layer_prefix="hybrid_fill_hatch",
        )
        fill_paths = [
            VectorPath(
                points=[(round(px + ox, 3), round(py + oy, 3)) for px, py in vp.points],
                closed=vp.closed,
                layer_id=vp.layer_id,
                content_type="fill_engrave",
                power_permille=vp.power_permille,
                speed_mm_s=vp.speed_mm_s,
                min_power_permille=0,
                is_raster=False,
                meta=dict(vp.meta),
            )
            for vp in local_hatch
        ]
    else:
        raster_rows, raster_cfg = slice_raster_rows(
            fill_img,
            origin_x_mm=ox,
            origin_y_mm=oy,
            width_mm=w_mm,
            height_mm=h_mm,
            line_interval_mm=line_interval_mm,
            dither_mode=c.raster_dither_mode,
            overscan_mm=overscan_mm,
            backlash_mm=backlash_mm,
            power_permille=power_permille,
            speed_mm_s=speed_mm_s,
            bidirectional=bidirectional,
            scan_axis=scan_axis,
            preprocess_cfg=preprocess_cfg,
            island_mode=c.island_mode,
            island_gap_mm=c.island_gap_mm,
        )

    stats = {
        "outline_paths": len(outline_paths),
        "outline_segments": vec_stats.get("segment_count", 0),
        "outline_length_mm": vec_stats.get("total_length_mm", 0.0),
        "fill_mode": fill_mode,
        "fill_paths": len(fill_paths),
        "raster_rows": len(raster_rows),
        "island_count": int(raster_cfg.get("island_count", 0)) if raster_cfg else 0,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }
    return HybridComicResult(
        outline_paths=outline_paths,
        fill_paths=fill_paths,
        raster_rows=raster_rows,
        raster_cfg=raster_cfg,
        fill_image=fill_img,
        stats=stats,
    )
