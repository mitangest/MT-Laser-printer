"""位图灰度化、FM/AM 半色调加网（蓝噪声 / Ostromoukhov / Jarvis / Stucki / FS / Atkinson / 45° AM）、双向 Zigzag RLE 与 6 mm Overscan 切片器。"""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from PIL import Image

from pc_client import ensure_shared_mt_job
from .artistic_fill import slice_levels_into_island_rows
from .halftone import (
    HalftonePreprocessConfig,
    apply_halftone,
    dither_atkinson,
    dither_floyd_steinberg,
    is_am_mode,
    is_fm_mode,
    preprocess_grayscale,
)
from .svg_parser import VectorPath

DEFAULT_OVERSCAN_MM = 6.0
DEFAULT_LINE_INTERVAL_MM = 0.15


def _dither_floyd_steinberg(gray: np.ndarray, serpentine: bool = True) -> np.ndarray:
    return dither_floyd_steinberg(gray, serpentine=serpentine)


def _dither_atkinson(gray: np.ndarray, serpentine: bool = True) -> np.ndarray:
    return dither_atkinson(gray, serpentine=serpentine)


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

    mode = str(dither_mode or "floyd_steinberg").strip().lower()
    mask = apply_halftone(
        gray,
        mode=mode,
        width_mm=w_mm,
        height_mm=h_mm,
        preprocess_cfg=None,
        threshold=int(threshold),
    )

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


def normalize_crop_box(crop_box: tuple[float, float, float, float] | None) -> tuple[float, float, float, float]:
    """将归一化裁剪框 (left, top, right, bottom) 规范化到合法区间 [0..1]，确保宽高至少 2%。"""
    if not crop_box or len(crop_box) != 4:
        return (0.0, 0.0, 1.0, 1.0)
    l, t, r, b = (float(crop_box[0]), float(crop_box[1]), float(crop_box[2]), float(crop_box[3]))
    l = max(0.0, min(0.98, l))
    t = max(0.0, min(0.98, t))
    r = max(l + 0.02, min(1.0, r))
    b = max(t + 0.02, min(1.0, b))
    return (round(l, 5), round(t, 5), round(r, 5), round(b, 5))


def crop_pil_image(img: Image.Image, crop_box: tuple[float, float, float, float] | None) -> Image.Image:
    """按归一化裁剪框对原图执行无损像素裁剪。"""
    l, t, r, b = normalize_crop_box(crop_box)
    if l <= 1e-5 and t <= 1e-5 and r >= 1.0 - 1e-5 and b >= 1.0 - 1e-5:
        return img
    w, h = img.size
    x0 = max(0, min(w - 1, int(round(l * w))))
    y0 = max(0, min(h - 1, int(round(t * h))))
    x1 = max(x0 + 1, min(w, int(round(r * w))))
    y1 = max(y0 + 1, min(h, int(round(b * h))))
    return img.crop((x0, y0, x1, y1))


def _bilinear_sample_field(field: np.ndarray, fx: np.ndarray, fy: np.ndarray) -> np.ndarray:
    """对二维连续浮点图按向量化浮点坐标 (fx, fy) 执行精确双线性插值。"""
    h, w = field.shape
    fx_c = np.clip(fx, 0.0, float(w - 1))
    fy_c = np.clip(fy, 0.0, float(h - 1))
    x0 = np.floor(fx_c).astype(np.int32)
    y0 = np.floor(fy_c).astype(np.int32)
    x1 = np.minimum(x0 + 1, w - 1)
    y1 = np.minimum(y0 + 1, h - 1)
    tx = fx_c - x0
    ty = fy_c - y0
    v00 = field[y0, x0]
    v10 = field[y0, x1]
    v01 = field[y1, x0]
    v11 = field[y1, x1]
    return ((1.0 - tx) * (1.0 - ty) * v00) + (tx * (1.0 - ty) * v10) + ((1.0 - tx) * ty * v01) + (tx * ty * v11)


def _clip_line_to_rect_params(
    p0x: float,
    p0y: float,
    ux: float,
    uy: float,
    rx0: float,
    ry0: float,
    rx1: float,
    ry1: float,
) -> tuple[float, float] | None:
    """求参数直线 P(s) = P0 + s*u 与轴对齐矩形 [rx0, rx1] × [ry0, ry1] 的交区间 [s_lo, s_hi]。"""
    s_lo = -1e18
    s_hi = 1e18
    for p0, u, lo, hi in ((p0x, ux, rx0, rx1), (p0y, uy, ry0, ry1)):
        if abs(u) < 1e-12:
            if p0 < lo or p0 > hi:
                return None
        else:
            t1 = (lo - p0) / u
            t2 = (hi - p0) / u
            if t1 > t2:
                t1, t2 = t2, t1
            if t1 > s_lo:
                s_lo = t1
            if t2 < s_hi:
                s_hi = t2
            if s_lo > s_hi:
                return None
    return (s_lo, s_hi)


def _slice_diagonal_pass(
    img: Image.Image,
    *,
    origin_x_mm: float,
    origin_y_mm: float,
    w_mm: float,
    h_mm: float,
    step_mm: float,
    axis: int,
    mode: str,
    threshold: int,
    invert: bool,
    bidirectional: bool,
    preserve_native_res: bool,
    preprocess_cfg: HalftonePreprocessConfig | None,
    am_lpi: float,
    am_angle_deg: float,
    fm_isotropic: bool,
    mt_job,
) -> tuple[list, int, int]:
    """沿 45° (RASTER_AXIS_D45) 或 135° (RASTER_AXIS_D135) 物理直线直接采样生成原生光栅行。

    采用无整图旋转的双线性物理空间直接采样，支持 256 级真灰度、16 级灰度及 FM/AM/阈值加网，
    并严格内向夹紧起终点确保 100% 位于图稿物理包围盒与工作台行程内。
    """
    c = math.sqrt(0.5)
    if axis == mt_job.RASTER_AXIS_D45:
        ux, uy = c, c
        nx, ny = -c, c
    else:
        ux, uy = c, -c
        nx, ny = c, c

    src_w, src_h = img.size
    use_fm_iso = is_fm_mode(mode) and bool(fm_isotropic)
    use_am_hires = is_am_mode(mode) and bool(preserve_native_res)

    # 矩形内任意 ±45° 截线最大长度恒等于 min(w, h) * √2，据此自动保证全幅面绝不超 2240 px
    max_diag_mm = min(w_mm, h_mm) * math.sqrt(2.0)
    hw_min_pw_um = max(
        mt_job.RASTER_MIN_PW_UM,
        int(math.ceil((max_diag_mm * 1000.0) / float(mt_job.RASTER_MAX_ROW_PX))),
    )
    hw_min_pw_um = min(mt_job.RASTER_MAX_PW_UM, hw_min_pw_um)

    src_dx = w_mm / max(1, src_w)
    src_dy = h_mm / max(1, src_h)
    src_diag_mm = math.hypot(src_dx * c, src_dy * c)
    if use_fm_iso:
        pw_um = max(hw_min_pw_um, min(mt_job.RASTER_MAX_PW_UM, int(round(step_mm * 1000.0))))
    elif use_am_hires:
        pw_um = hw_min_pw_um
    elif preserve_native_res:
        pw_um = max(hw_min_pw_um, min(mt_job.RASTER_MAX_PW_UM, int(round(min(step_mm, src_diag_mm) * 1000.0))))
    else:
        pw_um = max(hw_min_pw_um, min(mt_job.RASTER_MAX_PW_UM, int(round(step_mm * 1000.0))))
    pw_mm = pw_um * 0.001

    is_cont_gray = mode in ("grayscale_256", "grayscale_16")
    if is_cont_gray:
        # 超高像素图先做一次 LANCZOS 抗锯齿降采样到 ~1.6x 采样率以消除斜向双线性摩尔纹；小图保持原分辨率
        cap_w = max(2, min(4096, int(round(w_mm / max(0.025, pw_mm * 0.6)))))
        cap_h = max(2, min(4096, int(round(h_mm / max(0.025, pw_mm * 0.6)))))
        if src_w > cap_w or src_h > cap_h:
            work_img = img.resize((min(src_w, cap_w), min(src_h, cap_h)), Image.Resampling.LANCZOS)
        else:
            work_img = img
        gray_u8 = np.asarray(work_img, dtype=np.uint8)
        if invert:
            gray_u8 = 255 - gray_u8
        if preprocess_cfg is not None:
            field_f = preprocess_grayscale(gray_u8, preprocess_cfg).astype(np.float32)
            has_pre = True
        else:
            field_f = gray_u8.astype(np.float32)
            has_pre = False
        fmt = mt_job.RASTER_FMT_GRAY8 if mode == "grayscale_256" else mt_job.RASTER_FMT_GRAY4
        mask_2d = None
        fw, fh = field_f.shape[1], field_f.shape[0]
    else:
        grid_step = max(0.05, min(step_mm, pw_mm))
        g_cols = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(w_mm / grid_step))))
        g_rows = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(h_mm / grid_step))))
        resized = img.resize((g_cols, g_rows), Image.Resampling.LANCZOS) if (g_cols, g_rows) != (src_w, src_h) else img
        gray_u8 = np.asarray(resized, dtype=np.uint8)
        if invert:
            gray_u8 = 255 - gray_u8
        eff_pre = preprocess_cfg if (preprocess_cfg is not None or mode == "threshold") else HalftonePreprocessConfig()
        mask_2d = apply_halftone(
            gray_u8,
            mode=mode,
            width_mm=w_mm,
            height_mm=h_mm,
            preprocess_cfg=eff_pre,
            threshold=int(threshold),
            am_lpi=am_lpi,
            am_angle_deg=am_angle_deg,
        ).astype(np.uint8)
        fmt = mt_job.RASTER_FMT_BINARY
        field_f = None
        has_pre = False
        fw, fh = mask_2d.shape[1], mask_2d.shape[0]

    rx0 = float(origin_x_mm)
    ry0 = float(origin_y_mm)
    rx1 = rx0 + w_mm
    ry1 = ry0 + h_mm

    d_vals = [x * nx + y * ny for x in (rx0, rx1) for y in (ry0, ry1)]
    d_min = min(d_vals)
    d_max = max(d_vals)
    n_lines = max(1, int(math.floor((d_max - d_min) / step_mm)) + 1)

    rx0_um = max(0, int(math.ceil(rx0 * 1000.0)))
    rx1_um = min(int(round(mt_job.WORK_X_MAX_MM * 1000.0)), int(math.floor(rx1 * 1000.0)))
    ry0_um = max(0, int(math.ceil(ry0 * 1000.0)))
    ry1_um = min(int(round(mt_job.WORK_Y_MAX_MM * 1000.0)), int(math.floor(ry1 * 1000.0)))

    out_rows: list = []
    scan_idx = 0
    for k in range(n_lines):
        dk = d_min + (k + 0.5) * step_mm
        if dk > d_max:
            break
        p0x = dk * nx
        p0y = dk * ny
        clipped = _clip_line_to_rect_params(p0x, p0y, ux, uy, rx0, ry0, rx1, ry1)
        if clipped is None:
            continue
        s_lo, s_hi = clipped
        seg_len = s_hi - s_lo
        if seg_len < pw_mm:
            continue
        n_px = min(mt_job.RASTER_MAX_ROW_PX, int(math.floor(seg_len / pw_mm)))
        if n_px <= 0:
            continue

        # 居中对齐截线，消除半像素系统偏置，并保证起终点严格位于 [s_lo, s_hi] 内
        s_start = s_lo + 0.5 * (seg_len - n_px * pw_mm)
        s_centers = s_start + (np.arange(n_px, dtype=np.float64) + 0.5) * pw_mm
        xs = p0x + s_centers * ux
        ys = p0y + s_centers * uy

        fx = ((xs - rx0) / w_mm) * float(max(1, fw - 1))
        fy = ((ys - ry0) / h_mm) * float(max(1, fh - 1))

        if is_cont_gray and field_f is not None:
            g_line = _bilinear_sample_field(field_f, fx, fy)
            if mode == "grayscale_256":
                lv = np.clip(np.rint(255.0 - g_line), 0.0, 255.0).astype(np.uint8)
                lv[g_line >= (254.5 if has_pre else 247.0)] = 0
            else:
                dark = np.clip(255.0 - g_line, 0.0, 255.0)
                lv = np.clip(np.rint(dark * (15.0 / 255.0)), 0.0, 15.0).astype(np.uint8)
                lv[g_line >= (254.5 if has_pre else 246.0)] = 0
        else:
            ix = np.clip(np.rint(fx).astype(np.int32), 0, fw - 1)
            iy = np.clip(np.rint(fy).astype(np.int32), 0, fh - 1)
            lv = (mask_2d[iy, ix] * 15).astype(np.uint8)

        nz = np.nonzero(lv)[0]
        if nz.size == 0:
            continue
        i0 = int(nz[0])
        i1 = int(nz[-1]) + 1
        sub_npix = i1 - i0

        x0_mm = p0x + (s_start + i0 * pw_mm) * ux
        y0_mm = p0y + (s_start + i0 * pw_mm) * uy
        x0_um = int(round(x0_mm * 1000.0))
        y_um = int(round(y0_mm * 1000.0))

        # 微米级内向夹紧：确保取整后的起终点严格落在 [rx0, rx1] × [ry0, ry1] 内，绝不因 1 µm 舍入越过围栏
        span_d_um = int(math.ceil(sub_npix * pw_um * c))
        x0_um = max(rx0_um, min(rx1_um - span_d_um, x0_um)) if (rx1_um - span_d_um >= rx0_um) else max(rx0_um, min(rx1_um, x0_um))
        if axis == mt_job.RASTER_AXIS_D45:
            y_um = max(ry0_um, min(ry1_um - span_d_um, y_um)) if (ry1_um - span_d_um >= ry0_um) else max(ry0_um, min(ry1_um, y_um))
        else:
            y_um = max(ry0_um + span_d_um, min(ry1_um, y_um)) if (ry0_um + span_d_um <= ry1_um) else max(ry0_um, min(ry1_um, y_um))

        out_rows.append(
            mt_job.RasterRow.from_levels(
                y_um=y_um,
                x0_um=x0_um,
                pw_um=pw_um,
                levels=lv[i0:i1].tolist(),
                direction=((scan_idx & 1) if bidirectional else 0),
                fmt=fmt,
            )
        )
        scan_idx += 1

    return out_rows, pw_um, fmt


def slice_raster_rows(
    image_source: str | Path | Image.Image,
    origin_x_mm: float,
    origin_y_mm: float,
    width_mm: float,
    height_mm: float | None = None,
    line_interval_mm: float = DEFAULT_LINE_INTERVAL_MM,
    dither_mode: str = "grayscale_256",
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
    crop_box: tuple[float, float, float, float] | None = None,
    preserve_native_res: bool = True,
    preprocess_cfg: HalftonePreprocessConfig | None = None,
    am_lpi: float = 45.0,
    am_angle_deg: float = 45.0,
    fm_isotropic: bool = True,
    island_mode: bool = False,
    island_gap_mm: float = 6.0,
) -> tuple[list, dict]:
    """将位图切片为 STM32 硬件光栅引擎原生 `RasterRow` 列表与 `raster_cfg` 参数。

    支持：
      - `grayscale_256`（默认）：8-bit 256 级真灰度（0=不烧，1..255 满分辨率线性调光，配合 1 kHz 亚像素 PWM）
      - `grayscale_16`：4-bit 16 级灰度（兼容模式）
      - FM 调频加网（`blue_noise` / `ostromoukhov` / `jarvis` / `stucki` / `floyd_steinberg` / `atkinson`）：1-bit 紧凑二值，默认按光斑等方网格
      - AM 调幅加网（`am_euclidean` / `am_ellipse` / `am_diamond` / `am_line`）：1-bit 物理毫米坐标旋转网屏，默认沿扫描轴提升至 50 µm
      - `threshold`：1-bit 固定二值阈值
      - `preprocess_cfg`：Gamma / Dot-Gain 网点扩大补偿 / USM 锐化 / 亮度对比度 / 纯白锁定
      - `preserve_native_res=True`：沿扫描轴尽可能保持原图固有分辨率（最高 50 µm/px = 508 DPI，单行 <= 2240 px）
      - `crop_box`：归一化无损裁剪框 `(left, top, right, bottom)`
      - `scan_axis`：`"x"`（横扫）、`"y"`（纵扫）、`"d45"`（45° 单电机斜扫）、`"d135"`（135° 单电机斜扫）、`"cross45"`（45°+135° 双遍半功率交叉）
    """
    mt_job = ensure_shared_mt_job()
    axis = mt_job.normalize_raster_scan_axis(scan_axis)
    is_y_axis = axis == mt_job.RASTER_AXIS_Y
    is_diag_axis = axis in (mt_job.RASTER_AXIS_D45, mt_job.RASTER_AXIS_D135, mt_job.RASTER_AXIS_CROSS45)
    img = image_source.convert("L") if isinstance(image_source, Image.Image) else Image.open(image_source).convert("L")
    img = crop_pil_image(img, crop_box)
    if abs(float(rotation_deg)) > 1e-3:
        # 围绕中心旋转（白底填充，与 Qt 顺时针正角约定一致 -> PIL rotate 取负角）
        img = img.rotate(-float(rotation_deg), resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return [], {}

    w_mm = max(1.0, float(width_mm))
    h_mm = (w_mm * src_h / src_w) if height_mm is None else max(1.0, float(height_mm))
    step_mm = max(0.05, min(1.0, float(line_interval_mm)))

    mode = str(dither_mode or "grayscale_256").strip().lower()

    if is_diag_axis:
        full_pwr = max(1, min(1000, int(power_permille)))
        if axis == mt_job.RASTER_AXIS_CROSS45:
            rows_p1, pw1, fmt = _slice_diagonal_pass(
                img,
                origin_x_mm=origin_x_mm,
                origin_y_mm=origin_y_mm,
                w_mm=w_mm,
                h_mm=h_mm,
                step_mm=step_mm,
                axis=mt_job.RASTER_AXIS_D45,
                mode=mode,
                threshold=threshold,
                invert=invert,
                bidirectional=bidirectional,
                preserve_native_res=preserve_native_res,
                preprocess_cfg=preprocess_cfg,
                am_lpi=am_lpi,
                am_angle_deg=am_angle_deg,
                fm_isotropic=fm_isotropic,
                mt_job=mt_job,
            )
            rows_p2, pw2, fmt = _slice_diagonal_pass(
                img,
                origin_x_mm=origin_x_mm,
                origin_y_mm=origin_y_mm,
                w_mm=w_mm,
                h_mm=h_mm,
                step_mm=step_mm,
                axis=mt_job.RASTER_AXIS_D135,
                mode=mode,
                threshold=threshold,
                invert=invert,
                bidirectional=bidirectional,
                preserve_native_res=preserve_native_res,
                preprocess_cfg=preprocess_cfg,
                am_lpi=am_lpi,
                am_angle_deg=am_angle_deg,
                fm_isotropic=fm_isotropic,
                mt_job=mt_job,
            )
            out_rows = rows_p1 + rows_p2
            pw_um = min(pw1, pw2)
            pass1_rows = len(rows_p1)
            eff_max_pm = max(1, min(1000, int(round(full_pwr * 0.5))))
        else:
            out_rows, pw_um, fmt = _slice_diagonal_pass(
                img,
                origin_x_mm=origin_x_mm,
                origin_y_mm=origin_y_mm,
                w_mm=w_mm,
                h_mm=h_mm,
                step_mm=step_mm,
                axis=axis,
                mode=mode,
                threshold=threshold,
                invert=invert,
                bidirectional=bidirectional,
                preserve_native_res=preserve_native_res,
                preprocess_cfg=preprocess_cfg,
                am_lpi=am_lpi,
                am_angle_deg=am_angle_deg,
                fm_isotropic=fm_isotropic,
                mt_job=mt_job,
            )
            pass1_rows = 0
            eff_max_pm = full_pwr

        rpm = max(15, min(220, int(round(float(speed_mm_s) * 60.0 / 40.0))))
        raster_cfg = {
            "rpm": rpm,
            "max_permille": eff_max_pm,
            "overscan_mm": round(max(1.0, min(15.0, float(overscan_mm))), 2),
            "backlash_mm": round(max(0.0, min(3.0, float(backlash_mm))), 3),
            "sweep_mode": 1 if int(sweep_mode) == 1 else 0,
            "scan_axis": mt_job.raster_scan_axis_name(axis),
            "pw_um": int(pw_um),
            "gray_bits": 8 if fmt == mt_job.RASTER_FMT_GRAY8 else (4 if fmt == mt_job.RASTER_FMT_GRAY4 else 1),
            "dither_mode": mode,
            "island_mode": False,
            "island_count": 0,
        }
        if axis == mt_job.RASTER_AXIS_CROSS45:
            raster_cfg["pass1_rows"] = pass1_rows
            raster_cfg["full_power_permille"] = full_pwr
        return out_rows, raster_cfg
    use_fm_iso = is_fm_mode(mode) and bool(fm_isotropic)
    use_am_hires = is_am_mode(mode) and bool(preserve_native_res)

    if is_y_axis:
        cols = max(2, int(round(w_mm / step_mm)))
        base_rows_n = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(h_mm / step_mm))))
        hw_max_rows = max(2, min(mt_job.RASTER_MAX_ROW_PX, int((h_mm * 1000.0) // mt_job.RASTER_MIN_PW_UM)))
        if use_fm_iso:
            rows_n = base_rows_n
        elif use_am_hires:
            rows_n = max(base_rows_n, hw_max_rows)
        elif preserve_native_res:
            rows_n = max(2, min(hw_max_rows, max(base_rows_n, src_h)))
        else:
            rows_n = base_rows_n
        pw_um = max(mt_job.RASTER_MIN_PW_UM, min(mt_job.RASTER_MAX_PW_UM, int(round((h_mm / rows_n) * 1000.0))))
        dx_mm = w_mm / cols
        dy_mm = h_mm / rows_n
    else:
        rows_n = max(2, int(round(h_mm / step_mm)))
        base_cols = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(w_mm / step_mm))))
        hw_max_cols = max(2, min(mt_job.RASTER_MAX_ROW_PX, int((w_mm * 1000.0) // mt_job.RASTER_MIN_PW_UM)))
        if use_fm_iso:
            cols = base_cols
        elif use_am_hires:
            cols = max(base_cols, hw_max_cols)
        elif preserve_native_res:
            cols = max(2, min(hw_max_cols, max(base_cols, src_w)))
        else:
            cols = base_cols
        pw_um = max(mt_job.RASTER_MIN_PW_UM, min(mt_job.RASTER_MAX_PW_UM, int(round((w_mm / cols) * 1000.0))))
        dx_mm = w_mm / cols
        dy_mm = h_mm / rows_n

    resized = img.resize((cols, rows_n), Image.Resampling.LANCZOS) if (cols, rows_n) != (src_w, src_h) else img
    gray = np.asarray(resized, dtype=np.uint8)
    if invert:
        gray = 255 - gray

    if mode == "grayscale_256":
        if preprocess_cfg is not None:
            work_g = preprocess_grayscale(gray, preprocess_cfg)
            levels_2d = np.clip(np.rint(255.0 - work_g), 0.0, 255.0).astype(np.uint8)
            levels_2d[work_g >= 254.5] = 0
        else:
            # 255(纯白)->0, 0(纯黑)->255；高光背景 (>=247) 严格灭光防止背景发黄
            levels_2d = (255 - gray).astype(np.uint8)
            levels_2d[gray >= 247] = 0
        fmt = mt_job.RASTER_FMT_GRAY8
    elif mode == "grayscale_16":
        if preprocess_cfg is not None:
            work_g = preprocess_grayscale(gray, preprocess_cfg)
            darkness = np.clip(255.0 - work_g, 0.0, 255.0)
            levels_2d = np.clip(np.rint(darkness * (15.0 / 255.0)), 0.0, 15.0).astype(np.uint8)
            levels_2d[work_g >= 254.5] = 0
        else:
            # 255(纯白)->0, 0(纯黑)->15；浅灰高光(>246)截断为 0 避免背景发黄
            darkness = (255 - gray).astype(np.int32)
            levels_2d = ((darkness * 15 + 127) // 255).astype(np.uint8)
            levels_2d[gray >= 246] = 0
        fmt = mt_job.RASTER_FMT_GRAY4
    else:
        eff_pre = preprocess_cfg if (preprocess_cfg is not None or mode == "threshold") else HalftonePreprocessConfig()
        mask = apply_halftone(
            gray,
            mode=mode,
            width_mm=w_mm,
            height_mm=h_mm,
            preprocess_cfg=eff_pre,
            threshold=int(threshold),
            am_lpi=am_lpi,
            am_angle_deg=am_angle_deg,
        )
        levels_2d = (mask * 15).astype(np.uint8)
        fmt = mt_job.RASTER_FMT_BINARY

    island_count = 0
    if island_mode:
        out_rows, isl_stats = slice_levels_into_island_rows(
            levels_2d,
            origin_x_mm=origin_x_mm,
            origin_y_mm=origin_y_mm,
            dx_mm=dx_mm,
            dy_mm=dy_mm,
            pw_um=pw_um,
            fmt=fmt,
            is_y_axis=is_y_axis,
            bidirectional=bidirectional,
            island_gap_mm=island_gap_mm,
            start_xy_mm=(origin_x_mm, origin_y_mm),
        )
        island_count = int(isl_stats.get("island_count", 0))
    else:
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
        "pw_um": int(pw_um),
        "gray_bits": 8 if fmt == mt_job.RASTER_FMT_GRAY8 else (4 if fmt == mt_job.RASTER_FMT_GRAY4 else 1),
        "dither_mode": mode,
        "island_mode": bool(island_mode),
        "island_count": island_count,
    }
    return out_rows, raster_cfg


def slice_composite_raster_items(
    items: list[dict],
    line_interval_mm: float = DEFAULT_LINE_INTERVAL_MM,
    dither_mode: str = "grayscale_256",
    threshold: int = 128,
    invert: bool = False,
    overscan_mm: float = DEFAULT_OVERSCAN_MM,
    backlash_mm: float = 0.0,
    power_permille: int = 140,
    speed_mm_s: float = 70.0,
    sweep_mode: int = 0,
    bidirectional: bool = True,
    scan_axis: str | int = "x",
    preserve_native_res: bool = True,
    preprocess_cfg: HalftonePreprocessConfig | None = None,
    am_lpi: float = 45.0,
    am_angle_deg: float = 45.0,
    fm_isotropic: bool = True,
    island_mode: bool = False,
    island_gap_mm: float = 6.0,
) -> tuple[list, dict]:
    """将多张独立排版的位图按 Z-order 合成到统一高精度画布后切片（避免重叠区重复烧灼，保持原图细节）。

    每项 `item` 字段：
      - `image`: PIL.Image
      - `x_mm`, `y_mm`, `width_mm`, `height_mm`: 物理位置与尺寸（旋转前的贴图包围盒或有效尺寸）
      - `rotation_deg`: 顺时针旋转角度（可选，默认 0.0）
      - `crop_box`: 归一化裁剪框 `(l, t, r, b)`（可选）
      - `invert`: 单图反色（可选，默认 False）
    """
    valid = [it for it in (items or []) if it.get("image") is not None and it.get("visible", True)]
    if not valid:
        return [], {}
    if len(valid) == 1:
        it = valid[0]
        return slice_raster_rows(
            it["image"],
            origin_x_mm=float(it["x_mm"]),
            origin_y_mm=float(it["y_mm"]),
            width_mm=float(it["width_mm"]),
            height_mm=float(it["height_mm"]),
            line_interval_mm=line_interval_mm,
            dither_mode=dither_mode,
            threshold=threshold,
            invert=bool(invert) ^ bool(it.get("invert", False)),
            overscan_mm=overscan_mm,
            backlash_mm=backlash_mm,
            power_permille=power_permille,
            speed_mm_s=speed_mm_s,
            sweep_mode=sweep_mode,
            rotation_deg=float(it.get("rotation_deg", 0.0)),
            bidirectional=bidirectional,
            scan_axis=scan_axis,
            crop_box=it.get("crop_box"),
            preserve_native_res=preserve_native_res,
            preprocess_cfg=preprocess_cfg,
            am_lpi=am_lpi,
            am_angle_deg=am_angle_deg,
            fm_isotropic=fm_isotropic,
            island_mode=island_mode,
            island_gap_mm=island_gap_mm,
        )

    mt_job = ensure_shared_mt_job()
    axis = mt_job.normalize_raster_scan_axis(scan_axis)
    is_y_axis = axis == mt_job.RASTER_AXIS_Y
    is_diag_axis = axis in (mt_job.RASTER_AXIS_D45, mt_job.RASTER_AXIS_D135, mt_job.RASTER_AXIS_CROSS45)
    step_mm = max(0.05, min(1.0, float(line_interval_mm)))

    # 1. 计算各图有效外接盒与联合包围盒
    prepared = []
    ux0 = min(float(it["x_mm"]) for it in valid)
    uy0 = min(float(it["y_mm"]) for it in valid)
    ux1 = max(float(it["x_mm"]) + max(1.0, float(it["width_mm"])) for it in valid)
    uy1 = max(float(it["y_mm"]) + max(1.0, float(it["height_mm"])) for it in valid)
    comp_w = max(1.0, ux1 - ux0)
    comp_h = max(1.0, uy1 - uy0)

    # 2. 确定合成画布物理分辨率（沿扫描轴尽量保持所有图中最高原生密度，受限于 50 µm 与 2240 px）
    max_scan_dpmm = 1.0 / step_mm
    for it in valid:
        src_img = crop_pil_image(it["image"].convert("L"), it.get("crop_box"))
        rot = float(it.get("rotation_deg", 0.0))
        eff_w = max(1.0, float(it["width_mm"]))
        eff_h = max(1.0, float(it["height_mm"]))
        if preserve_native_res:
            if is_diag_axis:
                max_scan_dpmm = max(max_scan_dpmm, src_img.width / eff_w, src_img.height / eff_h)
            elif is_y_axis:
                max_scan_dpmm = max(max_scan_dpmm, src_img.height / eff_h)
            else:
                max_scan_dpmm = max(max_scan_dpmm, src_img.width / eff_w)
        prepared.append((src_img, float(it["x_mm"]), float(it["y_mm"]), eff_w, eff_h, rot, bool(it.get("invert", False))))

    mode = str(dither_mode or "grayscale_256").strip().lower()
    use_fm_iso = is_fm_mode(mode) and bool(fm_isotropic)
    use_am_hires = is_am_mode(mode) and bool(preserve_native_res)

    if is_diag_axis:
        target_dpmm = min(20.0, max_scan_dpmm if preserve_native_res else (1.0 / step_mm))
        comp_cols = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(comp_w * target_dpmm))))
        comp_rows = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(comp_h * target_dpmm))))
    elif is_y_axis:
        comp_cols = max(2, int(round(comp_w / step_mm)))
        hw_max = max(2, min(mt_job.RASTER_MAX_ROW_PX, int((comp_h * 1000.0) // mt_job.RASTER_MIN_PW_UM)))
        base_n = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(comp_h / step_mm))))
        if use_fm_iso:
            comp_rows = base_n
        elif use_am_hires:
            comp_rows = max(base_n, hw_max)
        elif preserve_native_res:
            comp_rows = max(base_n, min(hw_max, int(round(comp_h * max_scan_dpmm))))
        else:
            comp_rows = base_n
    else:
        comp_rows = max(2, int(round(comp_h / step_mm)))
        hw_max = max(2, min(mt_job.RASTER_MAX_ROW_PX, int((comp_w * 1000.0) // mt_job.RASTER_MIN_PW_UM)))
        base_n = max(2, min(mt_job.RASTER_MAX_ROW_PX, int(round(comp_w / step_mm))))
        if use_fm_iso:
            comp_cols = base_n
        elif use_am_hires:
            comp_cols = max(base_n, hw_max)
        elif preserve_native_res:
            comp_cols = max(base_n, min(hw_max, int(round(comp_w * max_scan_dpmm))))
        else:
            comp_cols = base_n

    px_per_mm_x = comp_cols / comp_w
    px_per_mm_y = comp_rows / comp_h
    canvas_img = Image.new("L", (comp_cols, comp_rows), color=255)

    for src_img, ix, iy, eff_w, eff_h, rot, item_inv in prepared:
        work = Image.fromarray(255 - np.asarray(src_img, dtype=np.uint8), mode="L") if item_inv else src_img
        if abs(rot) > 1e-3:
            # 使用 RGBA 透明角旋转贴图，避免白角遮挡下层其他图片
            rgba = work.convert("RGBA")
            rot_rgba = rgba.rotate(-rot, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=(255, 255, 255, 0))
            tw = max(1, int(round(eff_w * px_per_mm_x)))
            th = max(1, int(round(eff_h * px_per_mm_y)))
            scaled = rot_rgba.resize((tw, th), Image.Resampling.LANCZOS)
            px0 = int(round((ix - ux0) * px_per_mm_x))
            py0 = int(round((iy - uy0) * px_per_mm_y))
            canvas_img.paste(scaled.convert("L"), (px0, py0), scaled.getchannel("A"))
        else:
            tw = max(1, int(round(eff_w * px_per_mm_x)))
            th = max(1, int(round(eff_h * px_per_mm_y)))
            scaled = work.resize((tw, th), Image.Resampling.LANCZOS)
            px0 = int(round((ix - ux0) * px_per_mm_x))
            py0 = int(round((iy - uy0) * px_per_mm_y))
            canvas_img.paste(scaled, (px0, py0))

    return slice_raster_rows(
        canvas_img,
        origin_x_mm=ux0,
        origin_y_mm=uy0,
        width_mm=comp_w,
        height_mm=comp_h,
        line_interval_mm=line_interval_mm,
        dither_mode=dither_mode,
        threshold=threshold,
        invert=invert,
        overscan_mm=overscan_mm,
        backlash_mm=backlash_mm,
        power_permille=power_permille,
        speed_mm_s=speed_mm_s,
        sweep_mode=sweep_mode,
        rotation_deg=0.0,
        bidirectional=bidirectional,
        scan_axis=scan_axis,
        preserve_native_res=preserve_native_res,
        preprocess_cfg=preprocess_cfg,
        am_lpi=am_lpi,
        am_angle_deg=am_angle_deg,
        fm_isotropic=fm_isotropic,
        island_mode=island_mode,
        island_gap_mm=island_gap_mm,
    )


def _scale_raster_row_to_gray8(mt_job, row, scale: float):
    """按比例缩放光栅行像素强度并升格为 8-bit 灰度行（实现单作业多图独立激光功率）。"""
    if scale >= 0.999:
        return row
    clamped = max(0.01, min(1.0, float(scale)))
    levels = []
    for i in range(row.npix):
        lv255 = row.pixel_level_255(i)
        if lv255 <= 0:
            levels.append(0)
        else:
            levels.append(max(1, min(255, int(round(lv255 * clamped)))))
    return mt_job.RasterRow.from_levels(
        y_um=row.y_um,
        x0_um=row.x0_um,
        pw_um=row.pw_um,
        levels=levels,
        direction=row.direction,
        fmt=mt_job.RASTER_FMT_GRAY8,
    )


def _preprocess_sig(cfg: HalftonePreprocessConfig | None) -> tuple:
    if cfg is None:
        return (None,)
    return (
        round(float(cfg.gamma), 4),
        round(float(cfg.dot_gain), 4),
        round(float(cfg.sharpen_amount), 4),
        int(cfg.brightness),
        round(float(cfg.contrast), 4),
        int(cfg.white_clip),
    )


def _extract_item_raster_params(item: dict, defaults: dict) -> dict:
    """从位图条目提取对象级光栅参数（支持 dict 或带属性的 dataclass），缺省项回退 defaults。"""
    raw = item.get("params")
    if raw is None:
        return dict(defaults)

    def _get(key: str, default_val):
        if isinstance(raw, dict):
            val = raw.get(key, default_val)
        else:
            val = getattr(raw, key, default_val)
        return default_val if val is None else val

    dither_mode = str(_get("dither_mode", defaults["dither_mode"]) or "grayscale_256").strip().lower()
    if hasattr(raw, "to_preprocess_cfg") and callable(raw.to_preprocess_cfg):
        pre_cfg = raw.to_preprocess_cfg(dither_mode)
    else:
        pre_cfg = _get("preprocess_cfg", defaults["preprocess_cfg"])

    return {
        "line_interval_mm": max(0.05, min(1.0, float(_get("line_interval_mm", defaults["line_interval_mm"])))),
        "dither_mode": dither_mode,
        "threshold": max(1, min(254, int(_get("threshold", defaults["threshold"])))),
        "overscan_mm": max(1.0, min(15.0, float(_get("overscan_mm", defaults["overscan_mm"])))),
        "backlash_mm": max(0.0, min(3.0, float(_get("backlash_mm", defaults["backlash_mm"])))),
        "power_permille": max(1, min(1000, int(_get("power_permille", defaults["power_permille"])))),
        "speed_mm_s": max(5.0, min(100.0, float(_get("speed_mm_s", defaults["speed_mm_s"])))),
        "sweep_mode": 1 if int(_get("sweep_mode", defaults["sweep_mode"])) == 1 else 0,
        "bidirectional": bool(_get("bidirectional", defaults["bidirectional"])),
        "scan_axis": str(_get("scan_axis", defaults["scan_axis"]) or "x").strip().lower(),
        "preserve_native_res": bool(_get("preserve_native_res", defaults["preserve_native_res"])),
        "preprocess_cfg": pre_cfg,
        "am_lpi": max(20.0, min(90.0, float(_get("am_lpi", defaults["am_lpi"])))),
        "am_angle_deg": max(0.0, min(90.0, float(_get("am_angle_deg", defaults["am_angle_deg"])))),
        "fm_isotropic": bool(_get("fm_isotropic", defaults["fm_isotropic"])),
        "island_mode": bool(_get("island_mode", defaults["island_mode"])),
        "island_gap_mm": max(2.0, min(20.0, float(_get("island_gap_mm", defaults["island_gap_mm"])))),
    }


def slice_multi_param_raster_items(
    items: list[dict],
    line_interval_mm: float = DEFAULT_LINE_INTERVAL_MM,
    dither_mode: str = "grayscale_256",
    threshold: int = 128,
    invert: bool = False,
    overscan_mm: float = DEFAULT_OVERSCAN_MM,
    backlash_mm: float = 0.0,
    power_permille: int = 140,
    speed_mm_s: float = 70.0,
    sweep_mode: int = 0,
    bidirectional: bool = True,
    scan_axis: str | int = "x",
    preserve_native_res: bool = True,
    preprocess_cfg: HalftonePreprocessConfig | None = None,
    am_lpi: float = 45.0,
    am_angle_deg: float = 45.0,
    fm_isotropic: bool = True,
    island_mode: bool = False,
    island_gap_mm: float = 6.0,
) -> tuple[list, dict]:
    """支持每张位图携带独立光栅/加网/功率参数的多图切片器。

    - 若仅 1 张位图：直接使用该图自身独立参数切片；
    - 若多张位图参数完全一致：走 `slice_composite_raster_items` 高精度合成画布（避免重叠区重复烧灼）；
    - 若多张位图参数存在差异（不同功率/加网模式/预处理/行距/孤岛）：
      逐图按各自参数切片，统一采用最高基准功率与共享扫描轴，并把较低功率或高速图按等能量密度
      精确缩放映射到 8-bit 灰度行，确保单份 `.mtjob` 完整表达每张图的差异化效果。
    """
    valid = [it for it in (items or []) if it.get("image") is not None and it.get("visible", True)]
    if not valid:
        return [], {}

    defaults = {
        "line_interval_mm": line_interval_mm,
        "dither_mode": dither_mode,
        "threshold": threshold,
        "overscan_mm": overscan_mm,
        "backlash_mm": backlash_mm,
        "power_permille": power_permille,
        "speed_mm_s": speed_mm_s,
        "sweep_mode": sweep_mode,
        "bidirectional": bidirectional,
        "scan_axis": scan_axis,
        "preserve_native_res": preserve_native_res,
        "preprocess_cfg": preprocess_cfg,
        "am_lpi": am_lpi,
        "am_angle_deg": am_angle_deg,
        "fm_isotropic": fm_isotropic,
        "island_mode": island_mode,
        "island_gap_mm": island_gap_mm,
    }
    p_list = [_extract_item_raster_params(it, defaults) for it in valid]

    if len(valid) == 1:
        it = valid[0]
        p = p_list[0]
        return slice_raster_rows(
            it["image"],
            origin_x_mm=float(it["x_mm"]),
            origin_y_mm=float(it["y_mm"]),
            width_mm=float(it["width_mm"]),
            height_mm=float(it["height_mm"]),
            line_interval_mm=p["line_interval_mm"],
            dither_mode=p["dither_mode"],
            threshold=p["threshold"],
            invert=bool(invert) ^ bool(it.get("invert", False)),
            overscan_mm=p["overscan_mm"],
            backlash_mm=p["backlash_mm"],
            power_permille=p["power_permille"],
            speed_mm_s=p["speed_mm_s"],
            sweep_mode=p["sweep_mode"],
            rotation_deg=float(it.get("rotation_deg", 0.0)),
            bidirectional=p["bidirectional"],
            scan_axis=p["scan_axis"],
            crop_box=it.get("crop_box"),
            preserve_native_res=p["preserve_native_res"],
            preprocess_cfg=p["preprocess_cfg"],
            am_lpi=p["am_lpi"],
            am_angle_deg=p["am_angle_deg"],
            fm_isotropic=p["fm_isotropic"],
            island_mode=p["island_mode"],
            island_gap_mm=p["island_gap_mm"],
        )

    def _param_sig(p: dict) -> tuple:
        return (
            round(p["line_interval_mm"], 4),
            p["dither_mode"],
            p["threshold"],
            round(p["overscan_mm"], 3),
            round(p["backlash_mm"], 3),
            p["power_permille"],
            round(p["speed_mm_s"], 2),
            p["sweep_mode"],
            p["bidirectional"],
            p["scan_axis"],
            p["preserve_native_res"],
            _preprocess_sig(p["preprocess_cfg"]),
            round(p["am_lpi"], 2),
            round(p["am_angle_deg"], 2),
            p["fm_isotropic"],
            p["island_mode"],
            round(p["island_gap_mm"], 2),
        )

    if len({_param_sig(p) for p in p_list}) == 1:
        p0 = p_list[0]
        return slice_composite_raster_items(
            valid,
            line_interval_mm=p0["line_interval_mm"],
            dither_mode=p0["dither_mode"],
            threshold=p0["threshold"],
            invert=invert,
            overscan_mm=p0["overscan_mm"],
            backlash_mm=p0["backlash_mm"],
            power_permille=p0["power_permille"],
            speed_mm_s=p0["speed_mm_s"],
            sweep_mode=p0["sweep_mode"],
            bidirectional=p0["bidirectional"],
            scan_axis=p0["scan_axis"],
            preserve_native_res=p0["preserve_native_res"],
            preprocess_cfg=p0["preprocess_cfg"],
            am_lpi=p0["am_lpi"],
            am_angle_deg=p0["am_angle_deg"],
            fm_isotropic=p0["fm_isotropic"],
            island_mode=p0["island_mode"],
            island_gap_mm=p0["island_gap_mm"],
        )

    # 多图差异化参数：逐图独立切片并按等能量密度统一映射到共享最大功率与扫描轴
    mt_job = ensure_shared_mt_job()
    eff_axis = mt_job.normalize_raster_scan_axis(p_list[0]["scan_axis"])
    eff_overscan = max(p["overscan_mm"] for p in p_list)
    eff_backlash = p_list[0]["backlash_mm"]
    eff_speed = min(p["speed_mm_s"] for p in p_list)
    eff_max_pwr = max(p["power_permille"] for p in p_list)
    eff_sweep = p_list[0]["sweep_mode"]

    merged_rows: list = []
    merged_p1: list = []
    merged_p2: list = []
    is_cross45 = eff_axis == mt_job.RASTER_AXIS_CROSS45
    min_pw_um = mt_job.RASTER_MAX_PW_UM
    total_islands = 0
    any_island = False
    modes_used: list[str] = []

    for it, p in zip(valid, p_list):
        sub_rows, sub_cfg = slice_raster_rows(
            it["image"],
            origin_x_mm=float(it["x_mm"]),
            origin_y_mm=float(it["y_mm"]),
            width_mm=float(it["width_mm"]),
            height_mm=float(it["height_mm"]),
            line_interval_mm=p["line_interval_mm"],
            dither_mode=p["dither_mode"],
            threshold=p["threshold"],
            invert=bool(invert) ^ bool(it.get("invert", False)),
            overscan_mm=eff_overscan,
            backlash_mm=eff_backlash,
            power_permille=p["power_permille"],
            speed_mm_s=p["speed_mm_s"],
            sweep_mode=eff_sweep,
            rotation_deg=float(it.get("rotation_deg", 0.0)),
            bidirectional=p["bidirectional"],
            scan_axis=eff_axis,
            crop_box=it.get("crop_box"),
            preserve_native_res=p["preserve_native_res"],
            preprocess_cfg=p["preprocess_cfg"],
            am_lpi=p["am_lpi"],
            am_angle_deg=p["am_angle_deg"],
            fm_isotropic=p["fm_isotropic"],
            island_mode=p["island_mode"],
            island_gap_mm=p["island_gap_mm"],
        )
        if not sub_rows:
            continue
        ratio = (p["power_permille"] / max(1.0, float(eff_max_pwr))) * (eff_speed / max(1.0, p["speed_mm_s"]))
        ratio = max(0.01, min(1.0, ratio))
        if ratio < 0.999:
            sub_rows = [_scale_raster_row_to_gray8(mt_job, r, ratio) for r in sub_rows]
        if is_cross45:
            sp1 = int(sub_cfg.get("pass1_rows", 0) or 0)
            merged_p1.extend(sub_rows[:sp1])
            merged_p2.extend(sub_rows[sp1:])
        else:
            merged_rows.extend(sub_rows)
        min_pw_um = min(min_pw_um, int(sub_cfg.get("pw_um", min_pw_um)))
        if sub_cfg.get("island_mode"):
            any_island = True
            total_islands += int(sub_cfg.get("island_count", 0))
        if p["dither_mode"] not in modes_used:
            modes_used.append(p["dither_mode"])

    if is_cross45:
        merged_rows = merged_p1 + merged_p2

    if not merged_rows:
        return [], {}

    max_bits = 1
    for r in merged_rows:
        if r.fmt == mt_job.RASTER_FMT_GRAY8:
            max_bits = 8
            break
        if r.fmt == mt_job.RASTER_FMT_GRAY4:
            max_bits = max(max_bits, 4)

    rpm = max(15, min(220, int(round(float(eff_speed) * 60.0 / 40.0))))
    full_max_pm = max(1, min(1000, int(eff_max_pwr)))
    merged_cfg = {
        "rpm": rpm,
        "max_permille": max(1, min(1000, int(round(full_max_pm * 0.5)))) if is_cross45 else full_max_pm,
        "overscan_mm": round(max(1.0, min(15.0, float(eff_overscan))), 2),
        "backlash_mm": round(max(0.0, min(3.0, float(eff_backlash))), 3),
        "sweep_mode": eff_sweep,
        "scan_axis": mt_job.raster_scan_axis_name(eff_axis),
        "pw_um": int(min_pw_um),
        "gray_bits": max_bits,
        "dither_mode": modes_used[0] if len(modes_used) == 1 else "multi",
        "island_mode": any_island,
        "island_count": total_islands,
        "multi_param": True,
    }
    if is_cross45:
        merged_cfg["pass1_rows"] = len(merged_p1)
        merged_cfg["full_power_permille"] = full_max_pm
    return merged_rows, merged_cfg


# 简洁等宽折线矢量数字字模（单位坐标 [0..1] × [0..1]，用于校准标尺直接烧录毫米读数）
_VECTOR_GLYPHS: dict[str, tuple[tuple[tuple[float, float], ...], ...]] = {
    "0": (((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0)),),
    "1": (((0.5, 0.0), (0.5, 1.0)),),
    "2": (((0.0, 0.0), (1.0, 0.0), (1.0, 0.5), (0.0, 0.5), (0.0, 1.0), (1.0, 1.0)),),
    "3": (((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)), ((0.1, 0.5), (1.0, 0.5))),
    "4": (((0.0, 0.0), (0.0, 0.5), (1.0, 0.5)), ((1.0, 0.0), (1.0, 1.0))),
    "5": (((1.0, 0.0), (0.0, 0.0), (0.0, 0.5), (1.0, 0.5), (1.0, 1.0), (0.0, 1.0)),),
    "6": (((1.0, 0.0), (0.0, 0.0), (0.0, 1.0), (1.0, 1.0), (1.0, 0.5), (0.0, 0.5)),),
    "7": (((0.0, 0.0), (1.0, 0.0), (1.0, 1.0)),),
    "8": (
        ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (0.0, 0.0)),
        ((0.0, 0.5), (1.0, 0.5)),
    ),
    "9": (((1.0, 1.0), (1.0, 0.0), (0.0, 0.0), (0.0, 0.5), (1.0, 0.5)),),
    ".": (((0.20, 0.72), (0.80, 0.72), (0.80, 1.0), (0.20, 1.0), (0.20, 0.72)),),
}


def _build_vector_text_paths(
    text: str,
    x_mm: float,
    y_mm: float,
    char_w_mm: float = 1.1,
    char_h_mm: float = 2.0,
    gap_mm: float = 0.45,
    power_permille: int = 200,
    speed_mm_s: float = 35.0,
    layer_id: str = "bidir_calib_labels",
) -> list[VectorPath]:
    """将短数字串转为清晰的单笔画折线 VectorPath，便于激光直接雕刻可读刻度。"""
    paths: list[VectorPath] = []
    cursor_x = float(x_mm)
    for ch in str(text):
        w = (char_w_mm * 0.35) if ch == "." else char_w_mm
        strokes = _VECTOR_GLYPHS.get(ch, ())
        for stroke in strokes:
            pts = [(round(cursor_x + u * w, 3), round(y_mm + v * char_h_mm, 3)) for u, v in stroke]
            if len(pts) >= 2:
                paths.append(
                    VectorPath(
                        points=pts,
                        closed=False,
                        layer_id=layer_id,
                        content_type="vector_engrave",
                        power_permille=power_permille,
                        speed_mm_s=speed_mm_s,
                        min_power_permille=0,
                        is_raster=False,
                    )
                )
        cursor_x += w + gap_mm
    return paths


def generate_bidir_calibration_pattern(
    origin_x_mm: float = 25.0,
    origin_y_mm: float = 25.0,
    scan_axis: str | int = "y",
    speed_mm_s: float = 40.0,
    power_permille: int = 200,
    overscan_mm: float = DEFAULT_OVERSCAN_MM,
    offsets_mm: tuple[float, ...] = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0, 1.2, 1.4, 1.6),
) -> tuple[list, dict, list[VectorPath]]:
    """生成 9 档双向游标对齐校准标尺（约 15 秒实测双向相位滞后 RLAG / 回差）。

    每个档位由 16 条交替正向(dir=0)/反向(dir=1)的 10 mm 光栅扫描线组成（间距 0.25 mm）：
      - 正向扫描线固定在基准坐标；
      - 反向扫描线沿扫描轴负方向预偏移 `off`（等价于 STM32 中 `backlash_mm = off` 或相位延迟增加 `off / (2*v)`）；
      - 实机雕刻后，寻找边缘完全齐平无锯齿的一档读数 `d`（mm）：
        * 若优先跨速度全局对齐：在 RDK「回零与阈值」中把相位延迟 `RLAG` 增加 `d / (2 * speed_mm_s) * 1000` ms；
        * 若按单次切片补偿：在 PC 客户端将「回差」设为 `d` mm。
    """
    mt_job = ensure_shared_mt_job()
    axis = mt_job.normalize_raster_scan_axis(scan_axis)
    if axis == mt_job.RASTER_AXIS_CROSS45:
        axis = mt_job.RASTER_AXIS_D45
    is_y_axis = axis == mt_job.RASTER_AXIS_Y
    is_diag_axis = axis in (mt_job.RASTER_AXIS_D45, mt_job.RASTER_AXIS_D135)

    offs = tuple(round(max(0.0, float(v)), 3) for v in offsets_mm) or (0.0,)
    max_off = max(offs)
    ox = max(2.0, float(origin_x_mm))
    oy = max(2.0, float(origin_y_mm))

    lines_per_block = 16
    line_pitch_mm = 0.25
    block_step_mm = 6.0
    block_width_mm = (lines_per_block - 1) * line_pitch_mm  # 3.75 mm
    line_len_mm = 10.0
    pw_um = 100
    npix = int(round(line_len_mm * 1000.0 / pw_um))  # 100 px
    solid_levels = [15] * npix

    eff_pwr = max(60, min(1000, int(power_permille)))
    eff_spd = max(10.0, min(100.0, float(speed_mm_s)))
    label_spd = min(35.0, eff_spd)

    rows: list = []
    label_paths: list[VectorPath] = []

    if is_diag_axis:
        # 45° / 135° 斜向游标校准标尺：9 档沿 X 排开，每档 12 条 10 mm 斜线（法向间距 0.28 mm）
        c = math.sqrt(0.5)
        diag_lines = 12
        diag_pitch = 0.28
        diag_step_x = 12.5
        ux, uy = (c, c) if axis == mt_job.RASTER_AXIS_D45 else (c, -c)
        nx, ny = (-c, c) if axis == mt_job.RASTER_AXIS_D45 else (c, c)
        block_x_span = (line_len_mm + (diag_lines - 1) * diag_pitch) * c
        base_y = oy + 4.5 + (max_off * c) + ((line_len_mm * c) if axis == mt_job.RASTER_AXIS_D135 else 0.0)
        for idx, off in enumerate(offs):
            bx = ox + idx * diag_step_x + (max_off * c) + ((diag_lines - 1) * diag_pitch * c if axis == mt_job.RASTER_AXIS_D45 else 0.0)
            label = f"{off:.1f}"
            label_x = ox + idx * diag_step_x + max(0.0, (block_x_span - 3.485) * 0.5)
            label_paths.extend(
                _build_vector_text_paths(
                    label,
                    x_mm=label_x,
                    y_mm=oy,
                    char_w_mm=1.1,
                    char_h_mm=2.0,
                    gap_mm=0.45,
                    power_permille=eff_pwr,
                    speed_mm_s=label_spd,
                )
            )
            for j in range(diag_lines):
                direction = j & 1
                shift_s = -off if direction != 0 else 0.0
                sx = bx + j * diag_pitch * nx + shift_s * ux
                sy = base_y + j * diag_pitch * ny + shift_s * uy
                rows.append(
                    mt_job.RasterRow.from_levels(
                        y_um=int(round(sy * 1000.0)),
                        x0_um=int(round(sx * 1000.0)),
                        pw_um=pw_um,
                        levels=solid_levels,
                        direction=direction,
                        fmt=mt_job.RASTER_FMT_GRAY4,
                    )
                )
    elif is_y_axis:
        # Y 轴纵向扫描：9 档沿 X 从左向右排列，数字标签位于每块上方
        base_y = oy + 4.0 + max_off
        for idx, off in enumerate(offs):
            bx = ox + idx * block_step_mm
            label = f"{off:.1f}"
            # 3 字符宽度 ≈ 1.1 + 0.45 + 0.385 + 0.45 + 1.1 = 3.485 mm，居中对齐 3.75 mm 色块
            label_x = bx + max(0.0, (block_width_mm - 3.485) * 0.5)
            label_paths.extend(
                _build_vector_text_paths(
                    label,
                    x_mm=label_x,
                    y_mm=oy,
                    char_w_mm=1.1,
                    char_h_mm=2.0,
                    gap_mm=0.45,
                    power_permille=eff_pwr,
                    speed_mm_s=label_spd,
                )
            )
            for j in range(lines_per_block):
                direction = j & 1
                col_x = bx + j * line_pitch_mm
                col_y = base_y if direction == 0 else (base_y - off)
                rows.append(
                    mt_job.RasterRow.from_levels(
                        y_um=int(round(col_y * 1000.0)),
                        x0_um=int(round(col_x * 1000.0)),
                        pw_um=pw_um,
                        levels=solid_levels,
                        direction=direction,
                        fmt=mt_job.RASTER_FMT_GRAY4,
                    )
                )
    else:
        # X 轴横向扫描：9 档沿 Y 从上向下排列，数字标签位于每块左侧
        base_x = ox + 5.0 + max_off
        for idx, off in enumerate(offs):
            by = oy + idx * block_step_mm
            label = f"{off:.1f}"
            label_y = by + max(0.0, (block_width_mm - 2.0) * 0.5)
            label_paths.extend(
                _build_vector_text_paths(
                    label,
                    x_mm=ox,
                    y_mm=label_y,
                    char_w_mm=1.1,
                    char_h_mm=2.0,
                    gap_mm=0.45,
                    power_permille=eff_pwr,
                    speed_mm_s=label_spd,
                )
            )
            for j in range(lines_per_block):
                direction = j & 1
                row_y = by + j * line_pitch_mm
                row_x = base_x if direction == 0 else (base_x - off)
                rows.append(
                    mt_job.RasterRow.from_levels(
                        y_um=int(round(row_y * 1000.0)),
                        x0_um=int(round(row_x * 1000.0)),
                        pw_um=pw_um,
                        levels=solid_levels,
                        direction=direction,
                        fmt=mt_job.RASTER_FMT_GRAY4,
                    )
                )

    rpm = max(15, min(220, int(round(eff_spd * 60.0 / 40.0))))
    raster_cfg = {
        "rpm": rpm,
        "max_permille": eff_pwr,
        "overscan_mm": round(max(1.0, min(15.0, float(overscan_mm))), 2),
        "backlash_mm": 0.0,
        "sweep_mode": 0,
        "scan_axis": mt_job.raster_scan_axis_name(axis),
    }
    return rows, raster_cfg, label_paths
