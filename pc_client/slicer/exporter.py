"""切片轨迹导出器：按 40W 工艺优先级排序、展开多遍 Z 下沉、执行严格围栏校验并输出标准 `.mtjob`。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from pc_client import ensure_shared_mt_job
from .material_presets import CONTENT_TYPES, MaterialProcess, resolve_process
from .path_opt import group_vector_paths_by_depth, optimize_vector_paths
from .svg_parser import VectorPath


@dataclass
class SliceLayerSpec:
    """单个内容/图层的切片配置与矢量轨迹集合。"""

    layer_id: str
    content_type: str
    paths: list[VectorPath] = field(default_factory=list)
    power_override: int | None = None
    speed_override: float | None = None
    min_power_override: int | None = None
    passes_override: int | None = None
    z_step_override: float | None = None


def _um(mm: float) -> int:
    return int(round(float(mm) * 1000.0))


def build_segments_from_layers(
    layers: Sequence[SliceLayerSpec],
    material_name: str = "3mm 椴木板",
    z_focus_mm: float = 0.0,
) -> tuple[list, dict]:
    """将多图层轨迹切片为有序 `JobSegment` 列表及汇总工艺元数据。

    排序严格遵循：位图/浅雕 → 矢量雕刻 → 折痕半切 → 内孔切割 → 外框切断。
    多遍切割自动在遍间生成关光 Z 换层段，严格钳位 `Z >= -56.0 mm`。
    """
    mt_job = ensure_shared_mt_job()
    JobSegment = mt_job.JobSegment

    ordered_layers = sorted(
        layers,
        key=lambda lyr: (CONTENT_TYPES.get(lyr.content_type, {"priority": 20})["priority"], lyr.layer_id),
    )

    segments: list = []
    cur_x_um = 0
    cur_y_um = 0
    base_z = max(mt_job.WORK_Z_MIN_MM, min(mt_job.WORK_Z_MAX_MM, float(z_focus_mm)))
    cur_z_um = _um(base_z)
    max_cooldown = 15
    max_passes = 1
    min_powers: list[int] = []
    emitted_min_powers: list[int] = []
    thickness_mm = 3.0

    def _emit(x_um: int, y_um: int, z_um: int, feed_um_s: int, laser: int, min_p: int, pass_idx: int, flags: int):
        nonlocal cur_x_um, cur_y_um, cur_z_um
        if x_um == cur_x_um and y_um == cur_y_um and z_um == cur_z_um:
            return
        segments.append(
            JobSegment(
                x_um=x_um,
                y_um=y_um,
                z_um=z_um,
                feed_um_s=max(mt_job.FEED_MIN_UM_S, min(mt_job.FEED_MAX_UM_S, int(feed_um_s))),
                laser_permille=max(0, min(1000, int(laser))),
                min_power_permille=max(0, min(1000, int(min_p))),
                fan_flag=1,
                pass_idx=int(pass_idx),
                flags=int(flags),
            )
        )
        cur_x_um, cur_y_um, cur_z_um = x_um, y_um, z_um

    for lyr in ordered_layers:
        if not lyr.paths:
            continue
        proc: MaterialProcess = resolve_process(
            material_name=material_name,
            content_type=lyr.content_type,
            power_override=lyr.power_override,
            speed_override=lyr.speed_override,
            min_power_override=lyr.min_power_override,
            passes_override=lyr.passes_override,
            z_step_override=lyr.z_step_override,
        )
        thickness_mm = proc.thickness_mm
        max_cooldown = max(max_cooldown, proc.fan_cooldown_s)
        max_passes = max(max_passes, proc.passes)
        min_powers.append(proc.min_power_permille)

        is_cut_layer = lyr.content_type in ("through_cut", "score_halfcut")
        travel_feed = int(round(proc.travel_speed_mm_s * 1000.0))

        def _emit_path(vp: VectorPath, pass_idx: int) -> None:
            if len(vp.points) < 2:
                return
            # 路径已显式指定功率（如功率×速度测试网格或 G-code S 值）时仅受硬件 0..1000‰ 上限约束，
            # 绝不用当前图层单一工艺的 p_cap_permille 静默压扁高功率测试列
            eff_pwr = proc.power_permille if vp.power_permille is None else max(0, min(1000, int(vp.power_permille)))
            eff_min = proc.min_power_permille if vp.min_power_permille is None else max(0, min(eff_pwr, int(vp.min_power_permille)))
            eff_spd = proc.speed_mm_s if vp.speed_mm_s is None else float(vp.speed_mm_s)
            if eff_pwr > 0:
                emitted_min_powers.append(eff_min)
            cut_feed = int(round(eff_spd * 1000.0))
            flags = mt_job.SEG_FLAG_DYNAMIC_PWM | (mt_job.SEG_FLAG_RASTER_RLE if vp.is_raster else 0)

            # 位图 Overscan 行首加减速引导段（关光空移）
            over_in = vp.meta.get("overscan_in_x")
            sx, sy = vp.points[0]
            if over_in is not None:
                _emit(_um(over_in), _um(sy), cur_z_um, travel_feed, 0, 0, pass_idx, 0)
                _emit(_um(sx), _um(sy), cur_z_um, cut_feed, 0, 0, pass_idx, flags)
            else:
                _emit(_um(sx), _um(sy), cur_z_um, travel_feed, 0, 0, pass_idx, 0)

            for px, py in vp.points[1:]:
                _emit(_um(px), _um(py), cur_z_um, cut_feed, eff_pwr, eff_min, pass_idx, flags)

            # 位图 Overscan 行尾减速引导段（关光空移）
            over_out = vp.meta.get("overscan_out_x")
            if over_out is not None:
                _emit(_um(over_out), _um(vp.points[-1][1]), cur_z_um, cut_feed, 0, 0, pass_idx, flags)

        if is_cut_layer and proc.passes > 1:
            # 工业切割铁律：按“最深内孔 -> 次内孔 -> 整体外框”逐条切完全部 N 遍再切下一条，
            # 彻底杜绝外框提前切穿掉落/移位导致内孔尚未切完偏心的问题。
            depth_groups = group_vector_paths_by_depth(
                lyr.paths,
                start_xy=(cur_x_um * 0.001, cur_y_um * 0.001),
            )
            for grp in depth_groups:
                for vp in grp:
                    for pass_idx in range(proc.passes):
                        target_z_mm = max(mt_job.WORK_Z_MIN_MM, min(mt_job.WORK_Z_MAX_MM, base_z - pass_idx * proc.z_step_mm))
                        target_z_um = _um(target_z_mm)
                        if target_z_um != cur_z_um:
                            # 多遍切割换层 / 切下一轮廓前重置焦面：强制关光、独立 Z 定位段
                            _emit(cur_x_um, cur_y_um, target_z_um, 6000, 0, 0, pass_idx, mt_job.SEG_FLAG_Z_ONLY)
                        _emit_path(vp, pass_idx)
        else:
            opt_paths = optimize_vector_paths(
                lyr.paths,
                start_xy=(cur_x_um * 0.001, cur_y_um * 0.001),
                inner_holes_first=is_cut_layer,
            )
            for pass_idx in range(proc.passes):
                target_z_mm = max(mt_job.WORK_Z_MIN_MM, min(mt_job.WORK_Z_MAX_MM, base_z - pass_idx * proc.z_step_mm))
                target_z_um = _um(target_z_mm)
                if target_z_um != cur_z_um:
                    # 多遍切割换层：强制关光、独立 Z 定位段
                    _emit(cur_x_um, cur_y_um, target_z_um, 6000, 0, 0, pass_idx, mt_job.SEG_FLAG_Z_ONLY)
                for vp in opt_paths:
                    _emit_path(vp, pass_idx)

    # 若任一实际出光段配置了非零拐角底限，不因切割层的 0 底限将其抹零（新固件由 PMIN 逐层切换，旧固件沿用非零最小底限）；
    # 若全部实际出光段显式指定 0（如功率×速度测试网格），则严格保持 0。
    if emitted_min_powers:
        nonzero_emitted_mins = [m for m in emitted_min_powers if m > 0]
        summary_min_power = min(nonzero_emitted_mins) if nonzero_emitted_mins else 0
    elif min_powers:
        nonzero_layer_mins = [m for m in min_powers if m > 0]
        summary_min_power = min(nonzero_layer_mins) if nonzero_layer_mins else 0
    else:
        summary_min_power = 0
    summary = {
        "material": {"name": material_name, "thickness_mm": thickness_mm},
        "fan_cooldown_s": max_cooldown,
        "passes": max_passes,
        "min_power_permille": summary_min_power,
    }
    return segments, summary


def export_mtjob_file(
    output_path: str | Path,
    name: str,
    layers: Sequence[SliceLayerSpec] = (),
    material_name: str = "3mm 椴木板",
    region_polygon: Sequence[Sequence[float]] | None = None,
    z_policy: dict | None = None,
    timelapse_enabled: bool = False,
    timelapse_interval_s: int = 5,
    z_focus_mm: float = 0.0,
    fan_cooldown_s_override: int | None = None,
    raster_rows: Sequence | None = None,
    raster_cfg: dict | None = None,
) -> tuple[dict, object]:
    """完整切片、严格围栏越界校验（同时覆盖光栅行与矢量段，绝不静默裁剪）并打包输出 `.mtjob` 文件。"""
    mt_job = ensure_shared_mt_job()
    segments, summary = build_segments_from_layers(layers, material_name=material_name, z_focus_mm=z_focus_mm)
    r_list = list(raster_rows) if raster_rows else []
    if not segments and r_list:
        proc = resolve_process(material_name=material_name, content_type="raster_engrave")
        summary = {
            "material": {"name": material_name, "thickness_mm": proc.thickness_mm},
            "fan_cooldown_s": proc.fan_cooldown_s,
            "passes": 1,
            "min_power_permille": proc.min_power_permille,
        }

    val = mt_job.validate_job_content(
        segments,
        r_list,
        region_polygon=region_polygon,
        start_pos_mm=(0.0, 0.0, max(mt_job.WORK_Z_MIN_MM, min(0.0, float(z_focus_mm)))),
        raster_cfg=raster_cfg,
    )
    if not val.ok:
        raise mt_job.MtJobError(val.summary)

    meta = {
        "name": str(name or "untitled_job"),
        "material": summary["material"],
        "z_policy": dict(z_policy or {"mode": "manual_direct", "thickness_mm": summary["material"]["thickness_mm"]}),
        "timelapse": {"enabled": bool(timelapse_enabled), "interval_s": int(timelapse_interval_s)},
        "fan_cooldown_s": summary["fan_cooldown_s"] if fan_cooldown_s_override is None else max(0, int(fan_cooldown_s_override)),
        "min_power_permille": summary["min_power_permille"],
        "passes": summary["passes"],
    }
    full_meta = mt_job.write_mtjob(
        output_path,
        meta,
        segments,
        region_polygon=region_polygon,
        raster_rows=r_list if r_list else None,
        raster_cfg=raster_cfg,
    )
    return full_meta, val
