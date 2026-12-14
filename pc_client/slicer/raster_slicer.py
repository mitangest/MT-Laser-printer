"""位图灰度化、抖动（阈值 / Floyd-Steinberg / Atkinson）、双向 Zigzag RLE 与 6 mm Overscan 切片器。"""
from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image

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
