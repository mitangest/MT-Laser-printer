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
from pathlib import Path
from typing import Any

from PIL import Image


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

from pc_client.slicer import (  # noqa: E402
    CONTENT_TYPES,
    CrossHatchConfig,
    HalftonePreprocessConfig,
    HybridComicConfig,
    SliceLayerSpec,
    VectorPath,
    VectorizeConfig,
    build_hybrid_comic_job,
    export_mtjob_file,
    generate_bidir_calibration_pattern,
    generate_cross_hatch_paths_with_stats,
    slice_multi_param_raster_items,
    vectorize_bitmap_with_stats,
)


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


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


# ==================== 网页排版工程完整切片为 .mtjob ====================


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
        ox = float(obj.get("x", 20.0))
        oy = float(obj.get("y", 20.0))
        ow = max(1.0, float(obj.get("w", 40.0)))
        oh = max(1.0, float(obj.get("h", 30.0)))
        rot_deg = float(obj.get("rotation", 0.0))

        # 1. 双向游标对齐校准标尺
        if kind == "preset":
            pp = obj.get("presetParams") or {}
            p_rows, p_cfg, label_paths = generate_bidir_calibration_pattern(
                origin_x_mm=ox,
                origin_y_mm=oy,
                scan_axis=str(pp.get("scanAxis", "x")),
                speed_mm_s=float(pp.get("speed", 40.0)),
                power_permille=int(pp.get("power", 300)),
                overscan_mm=float(pp.get("overscan", 6.0)),
            )
            preset_rows.extend(p_rows)
            preset_cfg = p_cfg
            if label_paths:
                key = ("vector_engrave", int(pp.get("power", 300)), float(pp.get("speed", 40.0)), 0, 1, 0.0)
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
            crop_tuple = tuple(float(v) for v in crop) if (isinstance(crop, list) and len(crop) == 4) else None

            gamma = _clamp(float(rp.get("gamma", 1.0)), 0.4, 2.5)
            dot_gain_pct = _clamp(float(rp.get("dotGain", 0.0)), 0.0, 45.0)
            sharpen = _clamp(float(rp.get("sharpen", 0.0)), 0.0, 2.0)
            pre_cfg = HalftonePreprocessConfig(
                gamma=gamma,
                dot_gain=round(dot_gain_pct / 100.0, 4),
                sharpen_amount=sharpen,
            )

            scan_axis = str(rp.get("scanAxis", "x") or "x").strip().lower()
            dither_mode = str(rp.get("mode", "grayscale_256") or "grayscale_256").strip().lower()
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
                        "line_interval_mm": _clamp(float(rp.get("lineInterval", 0.15)), 0.05, 0.5),
                        "dither_mode": dither_mode,
                        "threshold": int(_clamp(float(rp.get("threshold", 128)), 1, 254)),
                        "overscan_mm": _clamp(float(rp.get("overscan", 6.0)), 1.0, 15.0),
                        "backlash_mm": _clamp(float(rp.get("backlash", 0.0)), 0.0, 3.0),
                        "power_permille": int(_clamp(float(rp.get("power", 550)), 1, 1000)),
                        "speed_mm_s": _clamp(float(rp.get("speed", 30.0)), 5.0, 100.0),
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
        pwr = int(_clamp(float(obj.get("power", 650)), 0, 1000))
        min_pwr = int(_clamp(float(obj.get("minPower", 0)), 0, pwr))
        spd = _clamp(float(obj.get("speed", 35.0)), 0.5, 100.0)
        passes = max(1, min(50, int(obj.get("passes", 1))))
        z_step = _clamp(float(obj.get("zStep", 0.0)), 0.0, 10.0)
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
                wx = ox + float(pt[0])
                wy = oy + float(pt[1])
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
