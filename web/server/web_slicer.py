"""MT-Laser 云端完整切片与图像转换桥接模块（直接复用 pc_client/slicer/ 与共享 mt_job）。

职责：
  1. 完整支持 PC 桌面端全部光栅扫描轴向（x / y / d45 / d135 / cross45）、256 级真灰度与 FM/AM 加网、
     无损裁剪、旋转、Gamma/Dot-Gain/锐化预处理、孤岛跳白；
  2. 完整支持矢量图层（线条雕刻 / 填充深雕 / 折痕半切 / 贯穿切割）、单对象独立功率/速度/遍数/Z 下沉、
     路径优化与内孔优先切割、光栅+矢量混合打包与双向对齐校准标尺；
  3. 为网页端提供与 PC 端一致的真实图片转换能力：
     - 转线雕（中心线细化 / 亚像素轮廓追踪）
     - 45° 艺术素描排线（CoreXY ±45° 亮度驱动多级交叉排线）
     - 先勾后涂（提取深黑主墨线矢量层 + 淡化上色底图）
"""
from __future__ import annotations

import base64
import io
import math
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter


def _ensure_slicer_paths() -> None:
    """兼容本地源码仓库与云端部署目录 `/opt/mt-laser-web/` 的模块导入路径。"""
    here = Path(__file__).resolve()
    candidates = [
        here.parents[2],              # 仓库根目录（含 pc_client/ 与 rdk_x5/）
        here.parents[2] / "rdk_x5",
        here.parents[1],              # 部署根目录 /opt/mt-laser-web（含 pc_client/ 与 rdk_x5/）
        here.parents[1] / "rdk_x5",
    ]
    for p in candidates:
        if p.is_dir():
            ps = str(p)
            if ps not in sys.path:
                sys.path.insert(0, ps)


_ensure_slicer_paths()

from mt_laser_device import mt_job  # noqa: E402
from pc_client.slicer import (  # noqa: E402
    CONTENT_TYPES,
    CrossHatchConfig,
    HalftonePreprocessConfig,
    HybridComicConfig,
    SliceLayerSpec,
    VectorPath,
    VectorizeConfig,
    build_hybrid_comic_job,
    build_segments_from_layers,
    export_mtjob_file,
    generate_bidir_calibration_pattern,
    generate_cross_hatch_paths_with_stats,
    slice_multi_param_raster_items,
    vectorize_bitmap_with_stats,
)


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def _safe_float(val: Any, default: float) -> float:
    if val is None or val == "":
        return float(default)
    try:
        f = float(val)
        return float(default) if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return float(default)


def _safe_int(val: Any, default: int) -> int:
    return int(round(_safe_float(val, float(default))))


def _decode_data_url_to_l(data_url: str, crop_box: list[float] | tuple[float, ...] | None = None) -> Image.Image:
    """解码 base64 图片数据 URL 为 8-bit 灰度图（透明背景先铺纯白，支持归一化裁剪框）。"""
    s = str(data_url or "").strip()
    if "," in s and s.startswith("data:image/"):
        raw = base64.b64decode(s.split(",", 1)[1])
    else:
        raw = base64.b64decode(s)
    im = Image.open(io.BytesIO(raw))
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        im = Image.alpha_composite(bg, rgba).convert("L")
    else:
        im = im.convert("L")

    if crop_box and len(crop_box) == 4:
        cl = _clamp(float(crop_box[0]), 0.0, 0.99)
        ct = _clamp(float(crop_box[1]), 0.0, 0.99)
        cr = _clamp(float(crop_box[2]), cl + 0.01, 1.0)
        cb = _clamp(float(crop_box[3]), ct + 0.01, 1.0)
        if cl > 1e-4 or ct > 1e-4 or cr < 1.0 - 1e-4 or cb < 1.0 - 1e-4:
            w, h = im.size
            x0 = max(0, min(w - 1, int(round(cl * w))))
            y0 = max(0, min(h - 1, int(round(ct * h))))
            x1 = max(x0 + 1, min(w, int(round(cr * w))))
            y1 = max(y0 + 1, min(h, int(round(cb * h))))
            im = im.crop((x0, y0, x1, y1))
    return im


def _serialize_vector_paths(paths: list[VectorPath], offset_x: float = 0.0, offset_y: float = 0.0) -> list[dict[str, Any]]:
    """将 `VectorPath` 列表序列化为紧凑 JSON 路径（坐标精确到 0.001 mm）。"""
    out: list[dict[str, Any]] = []
    for vp in paths:
        if not vp.points or len(vp.points) < 2:
            continue
        pts = [[round(float(x) - offset_x, 3), round(float(y) - offset_y, 3)] for x, y in vp.points]
        entry: dict[str, Any] = {"closed": bool(vp.closed), "points": pts}
        if vp.power_permille is not None:
            entry["power_permille"] = int(vp.power_permille)
        if vp.speed_mm_s is not None:
            entry["speed_mm_s"] = round(float(vp.speed_mm_s), 2)
        out.append(entry)
    return out


# ==================== 网页端实时图片转换 API 实现 ====================


def convert_image_vectorize(
    *,
    image_data_url: str,
    width_mm: float,
    height_mm: float,
    crop_box: list[float] | None = None,
    mode: str = "centerline",
    threshold_mode: str = "otsu",
    manual_threshold: int = 160,
    denoise_radius: int = 1,
    simplify_tol_mm: float = 0.10,
    prune_spur_mm: float = 0.6,
    invert: bool = False,
) -> dict[str, Any]:
    """位图转真实矢量雕刻路径（中心线细化 / 亚像素轮廓追踪）。"""
    img = _decode_data_url_to_l(image_data_url, crop_box=crop_box)
    w_mm = max(2.0, min(280.0, float(width_mm)))
    h_mm = max(2.0, min(180.0, float(height_mm)))
    v_mode = "outline" if str(mode).strip().lower() == "outline" else "centerline"
    t_mode = str(threshold_mode or "otsu").strip().lower()
    if t_mode not in ("otsu", "adaptive", "manual"):
        t_mode = "otsu"

    cfg = VectorizeConfig(
        mode=v_mode,
        threshold_mode=t_mode,
        manual_threshold=max(1, min(254, int(manual_threshold))),
        denoise_radius=max(0, min(3, int(denoise_radius))),
        prune_spur_mm=max(0.0, min(5.0, float(prune_spur_mm))),
        simplify_tol_mm=max(0.03, min(1.0, float(simplify_tol_mm))),
        smooth_passes=1,
        invert=bool(invert),
    )
    vpaths, stats = vectorize_bitmap_with_stats(img, width_mm=w_mm, height_mm=h_mm, cfg=cfg)
    # 若默认 Otsu 中心线因整块灰底实体填满导致骨架退化为空，自动回退局部自适应阈值提取主线条
    if not vpaths and v_mode == "centerline" and t_mode == "otsu":
        fallback_cfg = VectorizeConfig(
            mode="centerline",
            threshold_mode="adaptive",
            denoise_radius=cfg.denoise_radius,
            prune_spur_mm=cfg.prune_spur_mm,
            simplify_tol_mm=cfg.simplify_tol_mm,
            smooth_passes=1,
            invert=bool(invert),
        )
        vpaths, stats = vectorize_bitmap_with_stats(img, width_mm=w_mm, height_mm=h_mm, cfg=fallback_cfg)
        stats["fallback_used"] = "adaptive"
    return {
        "ok": True,
        "paths": _serialize_vector_paths(vpaths),
        "stats": stats,
    }


def convert_image_cross_hatch(
    *,
    image_data_url: str,
    width_mm: float,
    height_mm: float,
    crop_box: list[float] | None = None,
    base_spacing_mm: float = 0.30,
    levels: int = 4,
    invert: bool = False,
    angles_mode: str = "cross45",
) -> dict[str, Any]:
    """位图转真实 CoreXY ±45° 亮度驱动素描交叉排线矢量。"""
    img = _decode_data_url_to_l(image_data_url, crop_box=crop_box)
    w_mm = max(2.0, min(280.0, float(width_mm)))
    h_mm = max(2.0, min(180.0, float(height_mm)))
    am = str(angles_mode or "cross45").strip().lower()
    if am == "d45":
        angles = (45.0, 45.0, 45.0, 45.0)
    elif am == "d135":
        angles = (135.0, 135.0, 135.0, 135.0)
    else:
        angles = (45.0, 135.0, 45.0, 135.0)

    cfg = CrossHatchConfig(
        levels=max(1, min(4, int(levels))),
        base_spacing_mm=max(0.08, min(3.0, float(base_spacing_mm))),
        angles_deg=angles,
        invert=bool(invert),
    )
    vpaths, stats = generate_cross_hatch_paths_with_stats(img, width_mm=w_mm, height_mm=h_mm, cfg=cfg)
    return {
        "ok": True,
        "paths": _serialize_vector_paths(vpaths),
        "stats": stats,
    }


def convert_image_hybrid_comic(
    *,
    image_data_url: str,
    width_mm: float,
    height_mm: float,
    crop_box: list[float] | None = None,
    outline_threshold: int = 95,
    outline_mode: str = "centerline",
    fill_mode: str = "raster",
    outline_fade_factor: float = 0.85,
    hatch_spacing_mm: float = 0.30,
    hatch_levels: int = 4,
) -> dict[str, Any]:
    """位图转「先勾后涂」组合（提取深黑主墨线矢量 + 淡化黑边的上色底图或 45° 排线）。"""
    img = _decode_data_url_to_l(image_data_url, crop_box=crop_box)
    w_mm = max(2.0, min(280.0, float(width_mm)))
    h_mm = max(2.0, min(180.0, float(height_mm)))
    fm = "cross_hatch" if str(fill_mode or "raster").strip().lower() == "cross_hatch" else "raster"
    om = "outline" if str(outline_mode or "centerline").strip().lower() == "outline" else "centerline"

    hcfg = HybridComicConfig(
        outline_threshold=max(20, min(220, int(outline_threshold))),
        outline_mode=om,
        mask_outline_from_fill=True,
        outline_fade_factor=max(0.0, min(1.0, float(outline_fade_factor))),
        fill_mode=fm,
        raster_dither_mode="grayscale_256",
        island_mode=False,
    )
    hatch_cfg = CrossHatchConfig(
        levels=max(1, min(4, int(hatch_levels))),
        base_spacing_mm=max(0.08, min(3.0, float(hatch_spacing_mm))),
    )
    res = build_hybrid_comic_job(
        img,
        origin_x_mm=0.0,
        origin_y_mm=0.0,
        width_mm=w_mm,
        height_mm=h_mm,
        cfg=hcfg,
        hatch_cfg=hatch_cfg,
    )
    fill_data_url = ""
    if res.fill_image is not None:
        buf = io.BytesIO()
        res.fill_image.save(buf, format="PNG", optimize=True)
        fill_data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    return {
        "ok": True,
        "fill_mode": fm,
        "outline_paths": _serialize_vector_paths(res.outline_paths),
        "fill_paths": _serialize_vector_paths(res.fill_paths),
        "fill_image_data_url": fill_data_url,
        "stats": res.stats,
    }


# ==================== 网页排版工程完整切片与切片预览 ====================


def _compile_web_project(project: dict[str, Any]) -> tuple[list, dict[str, Any], list[SliceLayerSpec], float]:
    """将网页端 2D 排版工程编译为真实光栅行列表与矢量图层列表（供 .mtjob 导出与切片预览共用）。"""
    objects = project.get("objects") if isinstance(project, dict) else None
    if not isinstance(objects, list) or not objects:
        raise ValueError("网页工程不包含任何画布对象")

    raster_items: list[dict[str, Any]] = []
    preset_rows: list = []
    preset_cfg: dict[str, Any] = {}
    typed_groups: dict[tuple, list[VectorPath]] = {}
    max_z_step = 0.0

    for obj in objects:
        if not isinstance(obj, dict):
            continue
        kind = str(obj.get("kind") or "vector").strip().lower()
        ox = _safe_float(obj.get("x"), 20.0)
        oy = _safe_float(obj.get("y"), 20.0)
        ow = max(1.0, _safe_float(obj.get("w"), 40.0))
        oh = max(1.0, _safe_float(obj.get("h"), 30.0))
        rot_deg = _safe_float(obj.get("rotation"), 0.0)

        # 1. 双向游标对齐校准标尺
        if kind == "preset":
            pp = obj.get("presetParams") or {}
            p_rows, p_cfg, label_paths = generate_bidir_calibration_pattern(
                origin_x_mm=ox,
                origin_y_mm=oy,
                scan_axis=str(pp.get("scanAxis") or "x"),
                speed_mm_s=_clamp(_safe_float(pp.get("speed"), 40.0), 5.0, 100.0),
                power_permille=int(_clamp(_safe_int(pp.get("power"), 300), 1, 1000)),
                overscan_mm=_clamp(_safe_float(pp.get("overscan"), 6.0), 1.0, 15.0),
            )
            preset_rows.extend(p_rows)
            preset_cfg = p_cfg
            if label_paths:
                key = ("vector_engrave", int(_clamp(_safe_int(pp.get("power"), 300), 1, 1000)), _clamp(_safe_float(pp.get("speed"), 40.0), 5.0, 100.0), 0, 1, 0.0)
                typed_groups.setdefault(key, []).extend(label_paths)
            continue

        # 2. 位图光栅对象（完整保留每图独立扫描轴向、256 级/加网模式、预处理、裁剪与旋转）
        if kind == "raster":
            img_url = str(obj.get("rasterDataUrl") or obj.get("rasterThumbUrl") or "").strip()
            if not img_url:
                continue
            img = _decode_data_url_to_l(img_url, crop_box=None)
            rp = obj.get("rasterParams") or {}
            crop = obj.get("cropBox")
            crop_tuple = tuple(_safe_float(v, 0.0) for v in crop) if (isinstance(crop, list) and len(crop) == 4) else None

            gamma = _clamp(_safe_float(rp.get("gamma"), 1.0), 0.4, 2.5)
            dot_gain_pct = _clamp(_safe_float(rp.get("dotGain"), 0.0), 0.0, 45.0)
            sharpen = _clamp(_safe_float(rp.get("sharpen"), 0.0), 0.0, 2.0)
            pre_cfg = HalftonePreprocessConfig(
                gamma=gamma,
                dot_gain=round(dot_gain_pct / 100.0, 4),
                sharpen_amount=sharpen,
            )

            scan_axis = str(rp.get("scanAxis") or "x").strip().lower()
            dither_mode = str(rp.get("mode") or "grayscale_256").strip().lower()
            raster_items.append(
                {
                    "image": img,
                    "x_mm": ox,
                    "y_mm": oy,
                    "width_mm": ow,
                    "height_mm": oh,
                    "rotation_deg": rot_deg,
                    "crop_box": crop_tuple,
                    "visible": True,
                    "params": {
                        "line_interval_mm": _clamp(_safe_float(rp.get("lineInterval"), 0.15), 0.05, 0.5),
                        "dither_mode": dither_mode,
                        "threshold": int(_clamp(_safe_int(rp.get("threshold"), 128), 1, 254)),
                        "overscan_mm": _clamp(_safe_float(rp.get("overscan"), 6.0), 1.0, 15.0),
                        "backlash_mm": _clamp(_safe_float(rp.get("backlash"), 0.0), 0.0, 3.0),
                        "power_permille": int(_clamp(_safe_int(rp.get("power"), 550), 1, 1000)),
                        "speed_mm_s": _clamp(_safe_float(rp.get("speed"), 30.0), 5.0, 100.0),
                        "sweep_mode": 0,
                        "bidirectional": bool(rp.get("bidirectional", False)),
                        "scan_axis": scan_axis,
                        "preserve_native_res": bool(rp.get("preserveNativeRes", True)),
                        "preprocess_cfg": pre_cfg,
                        "island_mode": bool(rp.get("islandMode", False)),
                    },
                }
            )
            continue

        # 3. 矢量 / 手绘 / 转换线雕 / 45°排线对象
        raw_paths = obj.get("paths") or []
        if not raw_paths:
            raw_paths = [{"closed": True, "points": [[0.0, 0.0], [ow, 0.0], [ow, oh], [0.0, oh], [0.0, 0.0]]}]

        ctype = str(obj.get("processType") or "vector_engrave").strip().lower()
        if ctype not in CONTENT_TYPES or ctype == "raster_engrave":
            ctype = "vector_engrave"
        pwr = int(_clamp(_safe_int(obj.get("power"), 650), 0, 1000))
        min_pwr = int(_clamp(_safe_int(obj.get("minPower"), 0), 0, pwr))
        spd = _clamp(_safe_float(obj.get("speed"), 35.0), 0.5, 100.0)
        passes = max(1, min(50, _safe_int(obj.get("passes"), 1)))
        z_step = _clamp(_safe_float(obj.get("zStep"), 0.0), 0.0, 10.0)
        if passes > 1:
            max_z_step = max(max_z_step, z_step)

        rad = math.radians(rot_deg)
        cos_r, sin_r = math.cos(rad), math.sin(rad)
        cx, cy = ox + ow * 0.5, oy + oh * 0.5

        vpaths: list[VectorPath] = []
        for p in raw_paths:
            pts_raw = p.get("points") if isinstance(p, dict) else p
            if not isinstance(pts_raw, list) or len(pts_raw) < 2:
                continue
            world_pts: list[tuple[float, float]] = []
            for pt in pts_raw:
                if not isinstance(pt, (list, tuple)) or len(pt) < 2:
                    continue
                wx = ox + _safe_float(pt[0], 0.0)
                wy = oy + _safe_float(pt[1], 0.0)
                if abs(rot_deg) > 1e-4:
                    dx, dy = wx - cx, wy - cy
                    wx = cx + dx * cos_r - dy * sin_r
                    wy = cy + dx * sin_r + dy * cos_r
                world_pts.append((wx, wy))
            closed = bool(p.get("closed", False)) if isinstance(p, dict) else False
            p_pwr = p.get("power_permille") if isinstance(p, dict) else None
            p_spd = p.get("speed_mm_s") if isinstance(p, dict) else None
            vpaths.append(
                VectorPath(
                    points=world_pts,
                    closed=closed,
                    layer_id=str(obj.get("id") or "vec"),
                    content_type=ctype,
                    power_permille=int(p_pwr) if p_pwr is not None else None,
                    speed_mm_s=float(p_spd) if p_spd is not None else None,
                    min_power_permille=min_pwr,
                    is_raster=False,
                )
            )
        if vpaths:
            key = (ctype, pwr, round(spd, 2), min_pwr, passes, round(z_step, 2))
            typed_groups.setdefault(key, []).extend(vpaths)

    # 切片光栅图层
    raster_rows: list = list(preset_rows)
    raster_cfg: dict[str, Any] = dict(preset_cfg)
    if raster_items:
        p0 = raster_items[0]["params"]
        r_rows, r_cfg = slice_multi_param_raster_items(
            raster_items,
            line_interval_mm=p0["line_interval_mm"],
            dither_mode=p0["dither_mode"],
            threshold=p0["threshold"],
            overscan_mm=p0["overscan_mm"],
            backlash_mm=p0["backlash_mm"],
            power_permille=p0["power_permille"],
            speed_mm_s=p0["speed_mm_s"],
            sweep_mode=p0["sweep_mode"],
            bidirectional=p0["bidirectional"],
            scan_axis=p0["scan_axis"],
            preserve_native_res=p0["preserve_native_res"],
            preprocess_cfg=p0["preprocess_cfg"],
            island_mode=p0["island_mode"],
        )
        raster_rows.extend(r_rows)
        if r_cfg:
            raster_cfg = r_cfg

    # 组装矢量图层
    layers: list[SliceLayerSpec] = []
    for idx, (key, plist) in enumerate(typed_groups.items()):
        ctype, pwr, spd, min_pwr, passes, z_step = key
        layers.append(
            SliceLayerSpec(
                layer_id=f"web_{ctype}_{idx}",
                content_type=ctype,
                paths=plist,
                power_override=pwr,
                speed_override=spd,
                min_power_override=min_pwr,
                passes_override=passes,
                z_step_override=z_step,
            )
        )

    if not raster_rows and not layers:
        raise ValueError("当前工程未生成任何有效光栅行或矢量轨迹")
    return raster_rows, raster_cfg, layers, max_z_step


def _unpack_raster_row_levels(row: mt_job.RasterRow) -> np.ndarray:
    """将单行 RasterRow 像素载荷高速解包为 0..255 的 uint8 一维数组。"""
    n = int(row.npix)
    if n <= 0:
        return np.empty(0, dtype=np.uint8)
    raw = np.frombuffer(row.pixels, dtype=np.uint8)
    if row.fmt == mt_job.RASTER_FMT_GRAY8:
        return raw[:n]
    if row.fmt == mt_job.RASTER_FMT_BINARY:
        return (np.unpackbits(raw)[:n] * 255).astype(np.uint8)
    # RASTER_FMT_GRAY4：高 4 位=偶像素，低 4 位=奇像素
    hi = ((raw >> 4) & 0x0F).astype(np.uint8) * 17
    lo = (raw & 0x0F).astype(np.uint8) * 17
    out = np.empty(raw.size * 2, dtype=np.uint8)
    out[0::2] = hi
    out[1::2] = lo
    return out[:n]


def _render_burn_effect_png(
    segments: list,
    raster_rows: list,
    raster_cfg: dict[str, Any] | None,
    bounds: dict[str, float],
    region_polygon: list[list[float]] | None = None,
    max_side_px: int = 920,
) -> bytes:
    """根据真实切片输出（raster_rows + segments）渲染高精度浅木板仿真烧灼预览图（自动聚焦作品区域）。"""
    min_x = float(bounds.get("min_x", 0.0))
    max_x = float(bounds.get("max_x", 60.0))
    min_y = float(bounds.get("min_y", 0.0))
    max_y = float(bounds.get("max_y", 60.0))
    bw = max(6.0, max_x - min_x)
    bh = max(6.0, max_y - min_y)
    pad_mm = max(2.5, min(10.0, 0.06 * max(bw, bh)))
    vx0 = max(0.0, min_x - pad_mm)
    vy0 = max(0.0, min_y - pad_mm)
    vx1 = min(mt_job.WORK_X_MAX_MM, max_x + pad_mm)
    vy1 = min(mt_job.WORK_Y_MAX_MM, max_y + pad_mm)
    vw = max(8.0, vx1 - vx0)
    vh = max(8.0, vy1 - vy0)

    # 等比例分配输出画布分辨率（长边最高 max_side_px，避免过扁或过大）
    if vw >= vh:
        w_px = int(max_side_px)
        h_px = max(260, min(max_side_px, int(round(max_side_px * (vh / vw)))))
    else:
        h_px = int(max_side_px)
        w_px = max(260, min(max_side_px, int(round(max_side_px * (vw / vh)))))
    scale = min((w_px - 16) / vw, (h_px - 28) / vh)
    ox = (w_px - vw * scale) * 0.5
    oy = (h_px - 16 - vh * scale) * 0.5 + 14.0

    # 1. 累积碳化深度阵（0..255），向量化单点写入 + C 加速 MaxFilter 补足光斑宽度，高画质且速度提升 3 倍
    burn_p1 = np.zeros((h_px, w_px), dtype=np.uint8)
    burn_p2 = np.zeros((h_px, w_px), dtype=np.uint8) if (raster_rows and mt_job.normalize_raster_scan_axis((raster_cfg or {}).get("scan_axis", 0)) == mt_job.RASTER_AXIS_CROSS45) else None
    need_dilate = False
    if raster_rows:
        rcfg = raster_cfg or {}
        scan_axis = mt_job.normalize_raster_scan_axis(rcfg.get("scan_axis", mt_job.RASTER_AXIS_X))
        pass1_rows = int(rcfg.get("pass1_rows", 0) or 0)
        line_iv = max(0.05, _safe_float(rcfg.get("line_interval_mm"), 0.15))
        is_cross = scan_axis == mt_job.RASTER_AXIS_CROSS45
        need_dilate = (line_iv * scale) >= 1.55

        for r_idx, row in enumerate(raster_rows):
            levels = _unpack_raster_row_levels(row)
            nz = np.flatnonzero(levels)
            if nz.size == 0:
                continue
            row_axis = mt_job.raster_row_axis_for_index(r_idx, scan_axis, pass1_rows)
            ux, uy = mt_job.raster_axis_unit_vec(row_axis)
            dist = (nz.astype(np.float32) + 0.5) * float(row.pw_mm)
            xs = ox + (float(row.x0_mm) + dist * ux - vx0) * scale
            ys = oy + (float(row.y_mm) + dist * uy - vy0) * scale
            px = np.rint(xs).astype(np.int32)
            py = np.rint(ys).astype(np.int32)
            valid = (px >= 0) & (px < w_px) & (py >= 0) & (py < h_px)
            if not np.any(valid):
                continue
            px = px[valid]
            py = py[valid]
            lv = levels[nz[valid]]
            target = burn_p2 if (is_cross and burn_p2 is not None and r_idx >= pass1_rows) else burn_p1
            np.maximum.at(target, (py, px), lv)

    if need_dilate:
        # 使用 Pillow C 级 3x3 膨胀补足放大后的物理光斑连续性，耗时 < 2ms
        d1 = np.asarray(Image.fromarray(burn_p1, mode="L").filter(ImageFilter.MaxFilter(3)), dtype=np.uint16)
        burn_p1 = np.maximum(burn_p1.astype(np.uint16), (d1 * 72) // 100).astype(np.uint8)
        if burn_p2 is not None:
            d2 = np.asarray(Image.fromarray(burn_p2, mode="L").filter(ImageFilter.MaxFilter(3)), dtype=np.uint16)
            burn_p2 = np.maximum(burn_p2.astype(np.uint16), (d2 * 72) // 100).astype(np.uint8)

    if burn_p2 is not None:
        burn_u8 = np.clip(burn_p1.astype(np.uint16) + (burn_p2.astype(np.uint16) * 75) // 100, 0, 255).astype(np.uint8)
    else:
        burn_u8 = burn_p1

    # 2. 映射到浅暖椴木板碳化色调（带极柔和横向木纹，视觉直观分辨烧灼深浅）
    y_idx = np.arange(h_px, dtype=np.float32)[:, None]
    grain = (np.sin(y_idx * 0.27) * 2.2 + np.sin(y_idx * 0.83) * 1.2).astype(np.float32)
    t = np.power(burn_u8.astype(np.float32) / 255.0, 0.86)
    r_ch = np.clip(239.0 + grain - 213.0 * t, 14, 252).astype(np.uint8)
    g_ch = np.clip(224.0 + grain * 0.85 - 205.0 * t, 12, 245).astype(np.uint8)
    b_ch = np.clip(198.0 + grain * 0.7 - 183.0 * t, 10, 232).astype(np.uint8)
    rgb = np.stack([r_ch, g_ch, b_ch], axis=2)

    img = Image.fromarray(rgb, mode="RGB")
    draw = ImageDraw.Draw(img)

    def to_px(x_mm: float, y_mm: float) -> tuple[float, float]:
        return (ox + (x_mm - vx0) * scale, oy + (y_mm - vy0) * scale)

    # 3. 若绿色安全围栏穿过可视区域，叠加淡绿色参考边界线
    if region_polygon and len(region_polygon) >= 3:
        poly_px = [to_px(_safe_float(p[0], 0.0), _safe_float(p[1], 0.0)) for p in region_polygon]
        for i in range(len(poly_px)):
            draw.line([poly_px[i], poly_px[(i + 1) % len(poly_px)]], fill=(34, 168, 96), width=2)

    # 4. 叠加真实矢量出光轨迹（线雕焦棕 / 切割炭黑深槽）
    px_prev, py_prev = 0.0, 0.0
    for seg in segments:
        x_cur, y_cur = seg.x_mm, seg.y_mm
        if seg.laser_permille > 0 and (abs(x_cur - px_prev) > 1e-4 or abs(y_cur - py_prev) > 1e-4):
            p0 = to_px(px_prev, py_prev)
            p1 = to_px(x_cur, y_cur)
            pwr_ratio = _clamp(seg.laser_permille / 1000.0, 0.15, 1.0)
            col = (
                int(95 - 75 * pwr_ratio),
                int(58 - 44 * pwr_ratio),
                int(32 - 22 * pwr_ratio),
            )
            lw = 2 if (seg.laser_permille >= 750 or scale >= 6.0) else 1
            draw.line([p0, p1], fill=col, width=lw)
        px_prev, py_prev = x_cur, y_cur

    # 5. 顶部紧凑物理尺寸标尺条（纯 ASCII 避免缺少中文字体导致乱码）
    _axis_codes = {
        mt_job.RASTER_AXIS_X: "x",
        mt_job.RASTER_AXIS_Y: "y",
        mt_job.RASTER_AXIS_D45: "d45",
        mt_job.RASTER_AXIS_D135: "d135",
        mt_job.RASTER_AXIS_CROSS45: "cross45",
    }
    axis_id = mt_job.normalize_raster_scan_axis((raster_cfg or {}).get("scan_axis", mt_job.RASTER_AXIS_X))
    axis_code = _axis_codes.get(axis_id, "x")
    tag = f"SLICE BURN PREVIEW | {bw:.1f}x{bh:.1f}mm | RASTER:{len(raster_rows)} ({axis_code}) | VEC:{len(segments)}"
    draw.rectangle([0, 0, w_px, 20], fill=(24, 28, 34))
    draw.text((8, 5), tag[:96], fill=(240, 224, 190))

    # 使用高性价比 4:2:0 JPEG 输出（体积较原 PNG 缩小 15-20 倍，大幅降低公网隧道延迟）
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=78, subsampling=2, optimize=True)
    return buf.getvalue()


def render_web_project_slice_preview(
    project: dict[str, Any],
    *,
    name: str = "web_preview",
    material: str = "3mm 椴木板",
    thickness_mm: float = 3.0,
    z_mode: str = "manual_thickness",
    region_polygon: list[list[float]] | None = None,
) -> dict[str, Any]:
    """实时运行真实切片引擎并生成双视图切片预览图（雕刻烧灼放大图 + 全幅 280x180mm 刀路图）。"""
    t0 = time.perf_counter()
    raster_rows, raster_cfg, layers, max_z_step = _compile_web_project(project)
    segments = build_segments_from_layers(layers)[0] if layers else []

    val = mt_job.validate_job_content(
        segments,
        raster_rows=raster_rows,
        region_polygon=region_polygon,
        raster_cfg=raster_cfg if raster_rows else None,
    )

    seg_bounds, seg_est = mt_job.compute_segments_stats(segments) if segments else (None, 0.0)
    ras_bounds, ras_est = (
        mt_job.compute_raster_stats(raster_rows, raster_cfg) if raster_rows else (None, 0.0)
    )

    if seg_bounds and ras_bounds:
        bounds = {
            "min_x": round(min(seg_bounds["min_x"], ras_bounds["min_x"]), 2),
            "max_x": round(max(seg_bounds["max_x"], ras_bounds["max_x"]), 2),
            "min_y": round(min(seg_bounds["min_y"], ras_bounds["min_y"]), 2),
            "max_y": round(max(seg_bounds["max_y"], ras_bounds["max_y"]), 2),
        }
    elif ras_bounds:
        bounds = {k: round(float(v), 2) for k, v in ras_bounds.items()}
    elif seg_bounds:
        bounds = {k: round(float(v), 2) for k, v in seg_bounds.items()}
    else:
        bounds = {"min_x": 0.0, "max_x": 0.0, "min_y": 0.0, "max_y": 0.0}

    bounds["width_mm"] = round(max(0.0, bounds["max_x"] - bounds["min_x"]), 2)
    bounds["height_mm"] = round(max(0.0, bounds["max_y"] - bounds["min_y"]), 2)
    est_seconds = round(max(1.0, float(seg_est) + float(ras_est)), 1)

    burn_jpg = _render_burn_effect_png(
        segments,
        raster_rows,
        raster_cfg if raster_rows else None,
        bounds,
        region_polygon=region_polygon,
        max_side_px=720,
    )
    toolpath_raw = mt_job.render_preview_png(
        segments,
        region_polygon=region_polygon,
        width=640,
        height=412,
        raster_rows=raster_rows if raster_rows else None,
        raster_cfg=raster_cfg if raster_rows else None,
    )
    # 刀路图以纯色线条为主，转为 64 色自适应索引 PNG 可在不损清晰度下再压缩 3-4 倍
    try:
        tp_im = Image.open(io.BytesIO(toolpath_raw)).convert("RGB").quantize(colors=64, method=Image.Quantize.FASTOCTREE)
        tp_buf = io.BytesIO()
        tp_im.save(tp_buf, format="PNG", optimize=True)
        toolpath_png = tp_buf.getvalue()
    except Exception:
        toolpath_png = toolpath_raw

    scan_axis_id = mt_job.normalize_raster_scan_axis((raster_cfg or {}).get("scan_axis", mt_job.RASTER_AXIS_X))
    _axis_code_map = {
        mt_job.RASTER_AXIS_X: "x",
        mt_job.RASTER_AXIS_Y: "y",
        mt_job.RASTER_AXIS_D45: "d45",
        mt_job.RASTER_AXIS_D135: "d135",
        mt_job.RASTER_AXIS_CROSS45: "cross45",
    }
    scan_axis_code = _axis_code_map.get(scan_axis_id, "x")
    scan_axis_label = mt_job.raster_axis_label(scan_axis_id)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    return {
        "ok": True,
        "burn_preview_data_url": "data:image/jpeg;base64," + base64.b64encode(burn_jpg).decode("ascii"),
        "toolpath_preview_data_url": "data:image/png;base64," + base64.b64encode(toolpath_png).decode("ascii"),
        "meta": {
            "name": str(name or "web_preview"),
            "material": str(material or "3mm 椴木板"),
            "thickness_mm": round(float(thickness_mm), 2),
            "z_mode": str(z_mode or "manual_thickness"),
            "max_z_step_mm": round(float(max_z_step), 2),
            "total_raster_rows": len(raster_rows),
            "total_segments": len(segments),
            "scan_axis": scan_axis_code if raster_rows else "",
            "scan_axis_label": scan_axis_label if raster_rows else "纯矢量路径",
            "dither_mode": str((raster_cfg or {}).get("dither_mode", "")) if raster_rows else "",
            "line_interval_mm": round(float((raster_cfg or {}).get("line_interval_mm", 0.0) or 0.0), 3) if raster_rows else 0.0,
            "est_seconds": est_seconds,
            "bounds": bounds,
            "validation_ok": bool(val.ok),
            "validation_summary": str(val.summary or ("安全围栏与物理行程校验通过" if val.ok else "存在越界轨迹")),
            "elapsed_ms": elapsed_ms,
        },
    }


def slice_web_project_to_mtjob(
    project: dict[str, Any],
    *,
    name: str = "web_order",
    material: str = "3mm 椴木板",
    thickness_mm: float = 3.0,
    z_mode: str = "manual_thickness",
    region_polygon: list[list[float]] | None = None,
    timelapse_enabled: bool = False,
    timelapse_interval_s: int = 5,
) -> tuple[bytes, dict[str, Any]]:
    """使用 PC 同源切片引擎将网页端 2D 工程编译为完整 `.mtjob` 二进制与元数据。"""
    raster_rows, raster_cfg, layers, max_z_step = _compile_web_project(project)

    clean_name = str(name or "web_order").strip()
    if clean_name.lower().endswith(".mtjob"):
        clean_name = clean_name[:-6]

    z_policy = {
        "mode": str(z_mode or "manual_thickness"),
        "thickness_mm": round(float(thickness_mm), 2),
        "z_step_mm": round(max_z_step, 2),
    }

    with tempfile.TemporaryDirectory() as td:
        out_path = Path(td) / "web_sliced.mtjob"
        full_meta, _val = export_mtjob_file(
            out_path,
            name=clean_name,
            layers=layers,
            material_name=str(material or "3mm 椴木板"),
            region_polygon=region_polygon,
            z_policy=z_policy,
            timelapse_enabled=bool(timelapse_enabled),
            timelapse_interval_s=int(timelapse_interval_s),
            raster_rows=raster_rows if raster_rows else None,
            raster_cfg=raster_cfg if raster_rows else None,
        )
        return out_path.read_bytes(), full_meta


def _summarize_segment_processes(segments: list) -> str:
    """从矢量段列表中归纳主要出光功率与速度工艺组合（例如 `700‰@80mm/s → 850‰@10mm/s`）。"""
    seen: list[str] = []
    for seg in segments:
        pwr = int(getattr(seg, "laser_permille", 0) or 0)
        if pwr <= 0:
            continue
        spd = round(float(getattr(seg, "feed_um_s", 0) or 0) / 1000.0, 1)
        spd_txt = f"{int(spd)}" if abs(spd - round(spd)) < 0.05 else f"{spd:.1f}"
        tag = f"{pwr}‰ @ {spd_txt}mm/s"
        if not seen or seen[-1] != tag:
            if tag not in seen:
                seen.append(tag)
        if len(seen) >= 4:
            break
    return " → ".join(seen)


def inspect_mtjob_bytes(
    raw_bytes: bytes,
    *,
    filename: str = "imported.mtjob",
    region_polygon: list[list[float]] | None = None,
    render_previews: bool = True,
) -> dict[str, Any]:
    """解析并强校验已切片的 `.mtjob` 二进制文件，按当前机台安全围栏实时生成双视图高清预览与完整元数据。"""
    t0 = time.perf_counter()
    if not raw_bytes or len(raw_bytes) < 64:
        raise ValueError("上传的切片文件为空或体积过小，不是有效的 .mtjob 包")

    clean_fname = Path(str(filename or "imported.mtjob")).name or "imported.mtjob"
    with tempfile.TemporaryDirectory() as td:
        pkg_path = Path(td) / "imported.mtjob"
        pkg_path.write_bytes(raw_bytes)
        try:
            raw_meta = mt_job.read_mtjob_meta(pkg_path, verify_sha256=True)
            segments = [seg for _sid, seg in mt_job.iter_mtjob_segments(pkg_path)]
            raster_rows = [row for _rid, row in mt_job.iter_mtjob_raster_rows(pkg_path)]
        except Exception as exc:
            raise ValueError(f".mtjob 切片包解析或 SHA-256 校验失败：{exc}") from exc

    raster_cfg = dict(raw_meta.get("raster_cfg") or {}) if raster_rows else None
    val = mt_job.validate_job_content(
        segments,
        raster_rows=raster_rows if raster_rows else None,
        region_polygon=region_polygon,
        raster_cfg=raster_cfg,
    )

    seg_bounds, seg_est = mt_job.compute_segments_stats(segments) if segments else (None, 0.0)
    ras_bounds, ras_est = (
        mt_job.compute_raster_stats(raster_rows, raster_cfg) if raster_rows else (None, 0.0)
    )
    if seg_bounds and ras_bounds:
        bounds = {
            "min_x": round(min(seg_bounds["min_x"], ras_bounds["min_x"]), 2),
            "max_x": round(max(seg_bounds["max_x"], ras_bounds["max_x"]), 2),
            "min_y": round(min(seg_bounds["min_y"], ras_bounds["min_y"]), 2),
            "max_y": round(max(seg_bounds["max_y"], ras_bounds["max_y"]), 2),
        }
    elif ras_bounds:
        bounds = {k: round(float(v), 2) for k, v in ras_bounds.items()}
    elif seg_bounds:
        bounds = {k: round(float(v), 2) for k, v in seg_bounds.items()}
    else:
        raw_b = raw_meta.get("bounds") or {}
        bounds = {
            "min_x": round(_safe_float(raw_b.get("min_x"), 0.0), 2),
            "max_x": round(_safe_float(raw_b.get("max_x"), 0.0), 2),
            "min_y": round(_safe_float(raw_b.get("min_y"), 0.0), 2),
            "max_y": round(_safe_float(raw_b.get("max_y"), 0.0), 2),
        }
    bounds["width_mm"] = round(max(0.0, bounds["max_x"] - bounds["min_x"]), 2)
    bounds["height_mm"] = round(max(0.0, bounds["max_y"] - bounds["min_y"]), 2)

    est_seconds = round(
        max(1.0, float(raw_meta.get("est_seconds") or 0.0) or (float(seg_est) + float(ras_est))),
        1,
    )

    mat_info = raw_meta.get("material")
    if isinstance(mat_info, dict):
        mat_name = str(mat_info.get("name") or "自定义切片材料")
        mat_thick = _safe_float(mat_info.get("thickness_mm"), 3.0)
    else:
        mat_name = str(mat_info or "自定义切片材料")
        mat_thick = 3.0
    z_pol = raw_meta.get("z_policy") if isinstance(raw_meta.get("z_policy"), dict) else {}
    thickness_mm = round(_safe_float(z_pol.get("thickness_mm"), mat_thick), 2)
    z_mode = str(z_pol.get("mode") or "manual_thickness")
    z_step_mm = round(_safe_float(z_pol.get("z_step_mm"), 0.0), 2)
    passes = max(1, _safe_int(raw_meta.get("passes"), 1))

    scan_axis_code = ""
    scan_axis_label = "纯矢量路径"
    dither_mode = ""
    line_interval_mm = 0.0
    if raster_rows:
        scan_axis_id = mt_job.normalize_raster_scan_axis((raster_cfg or {}).get("scan_axis", mt_job.RASTER_AXIS_X))
        _axis_code_map = {
            mt_job.RASTER_AXIS_X: "x",
            mt_job.RASTER_AXIS_Y: "y",
            mt_job.RASTER_AXIS_D45: "d45",
            mt_job.RASTER_AXIS_D135: "d135",
            mt_job.RASTER_AXIS_CROSS45: "cross45",
        }
        scan_axis_code = _axis_code_map.get(scan_axis_id, "x")
        scan_axis_label = mt_job.raster_axis_label(scan_axis_id)
        dither_mode = str((raster_cfg or {}).get("dither_mode") or "")
        line_interval_mm = round(_safe_float((raster_cfg or {}).get("line_interval_mm"), 0.0), 3)

    burn_preview_data_url = ""
    toolpath_preview_data_url = ""
    if render_previews:
        burn_jpg = _render_burn_effect_png(
            segments,
            raster_rows,
            raster_cfg,
            bounds,
            region_polygon=region_polygon,
            max_side_px=720,
        )
        toolpath_raw = mt_job.render_preview_png(
            segments,
            region_polygon=region_polygon,
            width=640,
            height=412,
            raster_rows=raster_rows if raster_rows else None,
            raster_cfg=raster_cfg,
        )
        try:
            tp_im = Image.open(io.BytesIO(toolpath_raw)).convert("RGB").quantize(
                colors=64, method=Image.Quantize.FASTOCTREE
            )
            tp_buf = io.BytesIO()
            tp_im.save(tp_buf, format="PNG", optimize=True)
            toolpath_png = tp_buf.getvalue()
        except Exception:
            toolpath_png = toolpath_raw
        burn_preview_data_url = "data:image/jpeg;base64," + base64.b64encode(burn_jpg).decode("ascii")
        toolpath_preview_data_url = "data:image/png;base64," + base64.b64encode(toolpath_png).decode("ascii")

    job_title = str(raw_meta.get("name") or Path(clean_fname).stem).strip() or Path(clean_fname).stem
    proc_summary = _summarize_segment_processes(segments)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    return {
        "ok": True,
        "burn_preview_data_url": burn_preview_data_url,
        "toolpath_preview_data_url": toolpath_preview_data_url,
        "meta": {
            "source": "imported_mtjob",
            "name": job_title,
            "filename": clean_fname,
            "file_size_bytes": len(raw_bytes),
            "sha256_verified": True,
            "material": mat_name,
            "thickness_mm": thickness_mm,
            "z_mode": z_mode,
            "max_z_step_mm": z_step_mm,
            "passes": passes,
            "total_raster_rows": len(raster_rows),
            "total_segments": len(segments),
            "scan_axis": scan_axis_code,
            "scan_axis_label": scan_axis_label,
            "dither_mode": dither_mode,
            "line_interval_mm": line_interval_mm,
            "process_summary": proc_summary,
            "est_seconds": est_seconds,
            "bounds": bounds,
            "validation_ok": bool(val.ok),
            "validation_summary": str(
                val.summary or ("SHA-256 完整，安全围栏与物理行程校验通过" if val.ok else "存在越界轨迹")
            ),
            "elapsed_ms": elapsed_ms,
        },
    }
