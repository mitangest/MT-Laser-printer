"""位图灰度化、抖动（阈值 / Floyd-Steinberg / Atkinson）、双向 Zigzag RLE 与 6 mm Overscan 切片器。"""
from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image

from pc_client import ensure_shared_mt_job
from .svg_parser import VectorPath

DEFAULT_OVERSCAN_MM = 6.0
DEFAULT_LINE_INTERVAL_MM = 0.15


def _dither_floyd_steinberg(gray: np.ndarray) -> np.ndarray:
    arr = gray.astype(np.float32).copy()
    h, w = arr.shape
    out = np.zeros((h, w), dtype=np.uint8)
    for y in range(h):
        for x in range(w):
            old = arr[y, x]
            new = 255.0 if old >= 128.0 else 0.0
            out[y, x] = 1 if new == 0.0 else 0  # 深色像素 = 1（出光烧灼）
            err = old - new
            if x + 1 < w:
                arr[y, x + 1] += err * (7.0 / 16.0)
            if y + 1 < h:
                if x > 0:
                    arr[y + 1, x - 1] += err * (3.0 / 16.0)
                arr[y + 1, x] += err * (5.0 / 16.0)
                if x + 1 < w:
                    arr[y + 1, x + 1] += err * (1.0 / 16.0)
    return out


def _dither_atkinson(gray: np.ndarray) -> np.ndarray:
    arr = gray.astype(np.float32).copy()
    h, w = arr.shape
    out = np.zeros((h, w), dtype=np.uint8)
    for y in range(h):
        for x in range(w):
            old = arr[y, x]
            new = 255.0 if old >= 128.0 else 0.0
            out[y, x] = 1 if new == 0.0 else 0
            err = (old - new) / 8.0
            for dx, dy in ((1, 0), (2, 0), (-1, 1), (0, 1), (1, 1), (0, 2)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and 0 <= ny < h:
                    arr[ny, nx] += err
    return out


def slice_raster_image(
    image_source: str | Path | Image.Image,
    origin_x_mm: float,
    origin_y_mm: float,
    width_mm: float,
    height_mm: float | None = None,
    line_interval_mm: float = DEFAULT_LINE_INTERVAL_MM,
    dither_mode: str = "floyd_steinberg",
    threshold: int = 128,
    invert: bool = False,
    overscan_mm: float = DEFAULT_OVERSCAN_MM,
    power_permille: int = 140,
    speed_mm_s: float = 70.0,
    min_power_permille: int = 30,
    layer_id: str = "raster_image",
) -> list[VectorPath]:
    """将位图切片为双向 Zigzag RLE 扫描线（含 6 mm 加减速 Overscan，严禁越过工作台 X∈[0,280]）。"""
    img = image_source.convert("L") if isinstance(image_source, Image.Image) else Image.open(image_source).convert("L")
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return []

    w_mm = max(1.0, float(width_mm))
    h_mm = (w_mm * src_h / src_w) if height_mm is None else max(1.0, float(height_mm))
    step_mm = max(0.05, min(1.0, float(line_interval_mm)))

    cols = max(2, int(round(w_mm / step_mm)))
    rows = max(2, int(round(h_mm / step_mm)))
    resized = img.resize((cols, rows), Image.Resampling.BILINEAR)
    gray = np.asarray(resized, dtype=np.uint8)
    if invert:
        gray = 255 - gray

    mode = str(dither_mode or "floyd_steinberg").lower()
    if mode == "threshold":
        mask = (gray < int(threshold)).astype(np.uint8)
    elif mode == "atkinson":
        mask = _dither_atkinson(gray)
    else:
        mask = _dither_floyd_steinberg(gray)

    dx = w_mm / cols
    dy = h_mm / rows
    over = max(0.0, float(overscan_mm))
    paths: list[VectorPath] = []

    for row in range(rows):
        line = mask[row]
        if not np.any(line):
            continue
        y_mm = origin_y_mm + (row + 0.5) * dy
        # RLE 提取本行所有连续出光区间 [c0, c1)
        runs: list[tuple[int, int]] = []
        in_run = False
        c0 = 0
        for c in range(cols):
            if line[c] and not in_run:
                in_run = True
                c0 = c
            elif not line[c] and in_run:
                in_run = False
                runs.append((c0, c))
        if in_run:
            runs.append((c0, cols))
        if not runs:
            continue

        reverse = (row % 2 == 1)
        if reverse:
            runs.reverse()

        # 行首与行尾 6 mm Overscan 空移，确保 40W 激光头在图像边界外完成加减速
        first_x = origin_x_mm + (runs[0][1] * dx if reverse else runs[0][0] * dx)
        last_x = origin_x_mm + (runs[-1][0] * dx if reverse else runs[-1][1] * dx)
        lead_in_x = max(0.0, min(280.0, first_x + over if reverse else first_x - over))
        lead_out_x = max(0.0, min(280.0, last_x - over if reverse else last_x + over))

        # 存入 meta 供 exporter 生成行首空移 Overscan 与本行全部 RLE 烧灼段
        run_coords = []
        for a, b in runs:
            xa = origin_x_mm + a * dx
            xb = origin_x_mm + b * dx
            run_coords.append((xb, xa) if reverse else (xa, xb))

        for idx_r, (xs, xe) in enumerate(run_coords):
            meta = {"raster_row": row, "reverse": reverse}
            if idx_r == 0 and abs(lead_in_x - xs) > 0.05:
                meta["overscan_in_x"] = lead_in_x
            if idx_r == len(run_coords) - 1 and abs(lead_out_x - xe) > 0.05:
                meta["overscan_out_x"] = lead_out_x
            paths.append(
                VectorPath(
                    points=[(xs, y_mm), (xe, y_mm)],
                    closed=False,
                    layer_id=layer_id,
                    content_type="raster_engrave",
                    power_permille=power_permille,
                    speed_mm_s=speed_mm_s,
                    min_power_permille=min_power_permille,
                    is_raster=True,
                    meta=meta,
                )
            )
    return paths


def slice_raster_rows(
    image_source: str | Path | Image.Image,
    origin_x_mm: float,
    origin_y_mm: float,
    width_mm: float,
    height_mm: float | None = None,
    line_interval_mm: float = DEFAULT_LINE_INTERVAL_MM,
    dither_mode: str = "grayscale_16",
    threshold: int = 128,
    invert: bool = False,
    overscan_mm: float = DEFAULT_OVERSCAN_MM,
    backlash_mm: float = 0.0,
    power_permille: int = 140,
    speed_mm_s: float = 70.0,
    sweep_mode: int = 0,
    rotation_deg: float = 0.0,
    bidirectional: bool = True,
    scan_axis: str | int = "x",
) -> tuple[list, dict]:
    """将位图切片为 STM32 硬件光栅引擎原生 `RasterRow` 列表与 `raster_cfg` 参数。

    支持：
      - `grayscale_16`：4-bit 16级真灰度（0=不烧，15=满功率，配合 TIM6 1 kHz 亚像素实时 PWM）
      - `floyd_steinberg` / `atkinson` / `threshold`：1-bit 紧凑二值抖动
      - `scan_axis="x"`（默认横向逐行扫描）与 `scan_axis="y"`（纵向逐列扫描，抑制 X 轴微振）
      - 自动裁除每行/每列首尾全白空区，生成单向或双向扫描轨迹，严格受限于工作台尺寸与单行/列 2240 像素上限
    """
    mt_job = ensure_shared_mt_job()
    axis = mt_job.normalize_raster_scan_axis(scan_axis)
    is_y_axis = axis == mt_job.RASTER_AXIS_Y
    img = image_source.convert("L") if isinstance(image_source, Image.Image) else Image.open(image_source).convert("L")
    if abs(float(rotation_deg)) > 1e-3:
        # 围绕中心旋转（白底填充，与 Qt 顺时针正角约定一致 -> PIL rotate 取负角）
        img = img.rotate(-float(rotation_deg), resample=Image.Resampling.BILINEAR, expand=True, fillcolor=255)
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return [], {}

    w_mm = max(1.0, float(width_mm))
    h_mm = (w_mm * src_h / src_w) if height_mm is None else max(1.0, float(height_mm))
    step_mm = max(0.05, min(1.0, float(line_interval_mm)))

    if is_y_axis:
        cols = max(2, int(round(w_mm / step_mm)))
        rows_n = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(h_mm / step_mm))))
        pw_um = max(mt_job.RASTER_MIN_PW_UM, min(mt_job.RASTER_MAX_PW_UM, int(round((h_mm / rows_n) * 1000.0))))
        dx_mm = w_mm / cols
        dy_mm = h_mm / rows_n
    else:
        cols = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(w_mm / step_mm))))
        rows_n = max(2, int(round(h_mm / step_mm)))
        pw_um = max(mt_job.RASTER_MIN_PW_UM, min(mt_job.RASTER_MAX_PW_UM, int(round((w_mm / cols) * 1000.0))))
        dx_mm = w_mm / cols
        dy_mm = h_mm / rows_n

    resized = img.resize((cols, rows_n), Image.Resampling.BILINEAR)
    gray = np.asarray(resized, dtype=np.uint8)
    if invert:
        gray = 255 - gray

    mode = str(dither_mode or "grayscale_16").lower()
    if mode == "grayscale_16":
        # 255(纯白)->0, 0(纯黑)->15；浅灰高光(>246)截断为 0 避免背景发黄
        darkness = (255 - gray).astype(np.int32)
        levels_2d = ((darkness * 15 + 127) // 255).astype(np.uint8)
        levels_2d[gray >= 246] = 0
        fmt = mt_job.RASTER_FMT_GRAY4
    elif mode == "threshold":
        levels_2d = np.where(gray < int(threshold), 15, 0).astype(np.uint8)
        fmt = mt_job.RASTER_FMT_BINARY
    elif mode == "atkinson":
        levels_2d = (_dither_atkinson(gray) * 15).astype(np.uint8)
        fmt = mt_job.RASTER_FMT_BINARY
    else:
        levels_2d = (_dither_floyd_steinberg(gray) * 15).astype(np.uint8)
        fmt = mt_job.RASTER_FMT_BINARY

    out_rows = []
    scan_idx = 0
    if is_y_axis:
        for c in range(cols):
            col = levels_2d[:, c]
            nz = np.nonzero(col)[0]
            if nz.size == 0:
                continue
            r0 = int(nz[0])
            r1 = int(nz[-1]) + 1
            x0_um = int(round((origin_x_mm + (c + 0.5) * dx_mm) * 1000.0))
            y_um = int(round(origin_y_mm * 1000.0)) + r0 * pw_um
            col_levels = col[r0:r1].tolist()
            out_rows.append(
                mt_job.RasterRow.from_levels(
                    y_um=y_um,
                    x0_um=x0_um,
                    pw_um=pw_um,
                    levels=col_levels,
                    direction=((scan_idx & 1) if bidirectional else 0),
                    fmt=fmt,
                )
            )
            scan_idx += 1
    else:
        for r in range(rows_n):
            line = levels_2d[r]
            nz = np.nonzero(line)[0]
            if nz.size == 0:
                continue
            c0 = int(nz[0])
            c1 = int(nz[-1]) + 1
            y_um = int(round((origin_y_mm + (r + 0.5) * dy_mm) * 1000.0))
            x0_um = int(round(origin_x_mm * 1000.0)) + c0 * pw_um
            row_levels = line[c0:c1].tolist()
            out_rows.append(
                mt_job.RasterRow.from_levels(
                    y_um=y_um,
                    x0_um=x0_um,
                    pw_um=pw_um,
                    levels=row_levels,
                    direction=((scan_idx & 1) if bidirectional else 0),
                    fmt=fmt,
                )
            )
            scan_idx += 1

    rpm = max(15, min(220, int(round(float(speed_mm_s) * 60.0 / 40.0))))
    raster_cfg = {
        "rpm": rpm,
        "max_permille": max(1, min(1000, int(power_permille))),
        "overscan_mm": round(max(1.0, min(15.0, float(overscan_mm))), 2),
        "backlash_mm": round(max(0.0, min(3.0, float(backlash_mm))), 3),
        "sweep_mode": 1 if int(sweep_mode) == 1 else 0,
        "scan_axis": mt_job.raster_scan_axis_name(axis),
    }
    return out_rows, raster_cfg
