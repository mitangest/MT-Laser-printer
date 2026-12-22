"""40W 450 nm 蓝光激光头材料档案 × 内容类型两级动态调光预设库与功率×速度测试网格生成器。"""
from __future__ import annotations

from dataclasses import dataclass

# 执行优先级：位图/浅雕 -> 矢量雕刻 -> 折痕半切 -> 贯穿切割（内孔优先由 path_opt 自动排序）
CONTENT_TYPES: dict[str, dict] = {
    "raster_engrave": {"label": "位图浅雕 (RLE)", "priority": 10},
    "vector_engrave": {"label": "线条雕刻", "priority": 20},
    "fill_engrave": {"label": "填充深雕", "priority": 25},
    "score_halfcut": {"label": "折痕半切", "priority": 30},
    "through_cut": {"label": "贯穿切割", "priority": 40},
}


@dataclass(frozen=True)
class MaterialProcess:
    """单种材料 × 内容类型的 40W 工艺推荐参数。"""

    material_name: str
    thickness_mm: float
    content_type: str
    speed_mm_s: float
    power_permille: int       # 0..1000（40W -> 0.04 W/档），材料建议功率
    min_power_permille: int   # 拐角动态功率底限（给 STM32 第二级速度联动 PWM）
    p_cap_permille: int       # 材料建议功率上限参考（仅用于测试网格默认刻度参考，不强行限制对象功率）
    passes: int = 1
    z_step_mm: float = 0.0    # 多遍切割逐遍下沉量 (mm)
    fan_cooldown_s: int = 25  # 打印结束后排烟延时 (s)
    travel_speed_mm_s: float = 55.0  # 柔和空移速度，降低 Y 向龙门急停悬臂冲击


# 结合实测 3mm 椴木板加工曲线调优的 40W 工艺参数表：
#   - min_power_permille 默认 0（启用 STM32 恒定线能量密度 M4 动态调光，彻底消除两头黑/中段淡）
#   - 木材/亚克力/铝开放 1000‰ 满功率上限；易燃牛皮纸/卡纸保留 500~600‰ 防火护栏
MATERIAL_PRESETS: dict[str, dict[str, MaterialProcess]] = {
    "3mm 椴木板": {
        "through_cut": MaterialProcess("3mm 椴木板", 3.0, "through_cut", 5.0, 1000, 0, 1000, 2, 0.0, 25),
        "score_halfcut": MaterialProcess("3mm 椴木板", 3.0, "score_halfcut", 18.0, 850, 0, 1000, 1, 0.0, 20),
        "vector_engrave": MaterialProcess("3mm 椴木板", 3.0, "vector_engrave", 35.0, 650, 0, 1000, 1, 0.0, 20),
        "fill_engrave": MaterialProcess("3mm 椴木板", 3.0, "fill_engrave", 40.0, 700, 0, 1000, 1, 0.0, 20),
        "raster_engrave": MaterialProcess("3mm 椴木板", 3.0, "raster_engrave", 30.0, 550, 0, 1000, 1, 0.0, 20),
    },
    "5mm 椴木/胶合板": {
        "through_cut": MaterialProcess("5mm 椴木/胶合板", 5.0, "through_cut", 4.0, 1000, 0, 1000, 3, 1.5, 30),
        "score_halfcut": MaterialProcess("5mm 椴木/胶合板", 5.0, "score_halfcut", 18.0, 800, 0, 1000, 1, 0.0, 25),
        "vector_engrave": MaterialProcess("5mm 椴木/胶合板", 5.0, "vector_engrave", 45.0, 580, 0, 1000, 1, 0.0, 20),
        "fill_engrave": MaterialProcess("5mm 椴木/胶合板", 5.0, "fill_engrave", 50.0, 580, 0, 1000, 1, 0.0, 20),
        "raster_engrave": MaterialProcess("5mm 椴木/胶合板", 5.0, "raster_engrave", 55.0, 520, 0, 1000, 1, 0.0, 20),
    },
    "瓦楞纸板 (3mm)": {
        "through_cut": MaterialProcess("瓦楞纸板 (3mm)", 3.0, "through_cut", 3.0, 900, 0, 1000, 2, 0.0, 25),
        "score_halfcut": MaterialProcess("瓦楞纸板 (3mm)", 3.0, "score_halfcut", 15.0, 600, 0, 1000, 1, 0.0, 20),
        "vector_engrave": MaterialProcess("瓦楞纸板 (3mm)", 3.0, "vector_engrave", 40.0, 320, 0, 1000, 1, 0.0, 15),
        "fill_engrave": MaterialProcess("瓦楞纸板 (3mm)", 3.0, "fill_engrave", 45.0, 320, 0, 1000, 1, 0.0, 15),
        "raster_engrave": MaterialProcess("瓦楞纸板 (3mm)", 3.0, "raster_engrave", 45.0, 260, 0, 1000, 1, 0.0, 15),
    },
    "牛皮纸 / 卡纸": {
        "through_cut": MaterialProcess("牛皮纸 / 卡纸", 0.4, "through_cut", 12.0, 520, 0, 600, 2, 0.0, 15),
        "score_halfcut": MaterialProcess("牛皮纸 / 卡纸", 0.4, "score_halfcut", 35.0, 320, 0, 550, 1, 0.0, 15),
        "vector_engrave": MaterialProcess("牛皮纸 / 卡纸", 0.4, "vector_engrave", 60.0, 250, 0, 500, 1, 0.0, 15),
        "fill_engrave": MaterialProcess("牛皮纸 / 卡纸", 0.4, "fill_engrave", 60.0, 250, 0, 500, 1, 0.0, 15),
        "raster_engrave": MaterialProcess("牛皮纸 / 卡纸", 0.4, "raster_engrave", 60.0, 220, 0, 500, 1, 0.0, 15),
    },
    "3mm 黑色亚克力": {
        "through_cut": MaterialProcess("3mm 黑色亚克力", 3.0, "through_cut", 10.0, 950, 0, 1000, 1, 0.0, 30),
        "score_halfcut": MaterialProcess("3mm 黑色亚克力", 3.0, "score_halfcut", 25.0, 750, 0, 1000, 1, 0.0, 25),
        "vector_engrave": MaterialProcess("3mm 黑色亚克力", 3.0, "vector_engrave", 45.0, 550, 0, 1000, 1, 0.0, 25),
        "fill_engrave": MaterialProcess("3mm 黑色亚克力", 3.0, "fill_engrave", 50.0, 520, 0, 1000, 1, 0.0, 25),
        "raster_engrave": MaterialProcess("3mm 黑色亚克力", 3.0, "raster_engrave", 55.0, 450, 0, 1000, 1, 0.0, 25),
    },
    "皮革 (2mm)": {
        "through_cut": MaterialProcess("皮革 (2mm)", 2.0, "through_cut", 20.0, 750, 0, 1000, 1, 0.0, 30),
        "score_halfcut": MaterialProcess("皮革 (2mm)", 2.0, "score_halfcut", 35.0, 550, 0, 950, 1, 0.0, 25),
        "vector_engrave": MaterialProcess("皮革 (2mm)", 2.0, "vector_engrave", 55.0, 380, 0, 900, 1, 0.0, 30),
        "fill_engrave": MaterialProcess("皮革 (2mm)", 2.0, "fill_engrave", 55.0, 380, 0, 900, 1, 0.0, 30),
        "raster_engrave": MaterialProcess("皮革 (2mm)", 2.0, "raster_engrave", 60.0, 320, 0, 900, 1, 0.0, 30),
    },
    "阳极氧化铝": {
        "through_cut": MaterialProcess("阳极氧化铝", 1.0, "through_cut", 25.0, 950, 0, 1000, 1, 0.0, 20),
        "score_halfcut": MaterialProcess("阳极氧化铝", 1.0, "score_halfcut", 30.0, 850, 0, 1000, 1, 0.0, 20),
        "vector_engrave": MaterialProcess("阳极氧化铝", 1.0, "vector_engrave", 40.0, 750, 0, 1000, 1, 0.0, 20),
        "fill_engrave": MaterialProcess("阳极氧化铝", 1.0, "fill_engrave", 45.0, 720, 0, 1000, 1, 0.0, 20),
        "raster_engrave": MaterialProcess("阳极氧化铝", 1.0, "raster_engrave", 50.0, 650, 0, 1000, 1, 0.0, 20),
    },
}


def get_material_names() -> list[str]:
    return list(MATERIAL_PRESETS.keys())


def resolve_process(
    material_name: str,
    content_type: str,
    power_override: int | None = None,
    speed_override: float | None = None,
    min_power_override: int | None = None,
    passes_override: int | None = None,
    z_step_override: float | None = None,
) -> MaterialProcess:
    """按材料档案与内容类型解析 40W 工艺建议参数；用户手动指定的对象功率仅受硬件 0..1000‰ 约束，不再被材料上限截断。"""
    mat_map = MATERIAL_PRESETS.get(material_name) or MATERIAL_PRESETS["3mm 椴木板"]
    base = mat_map.get(content_type) or mat_map["vector_engrave"]

    pwr = base.power_permille if power_override is None else int(power_override)
    pwr = max(0, min(1000, pwr))
    min_pwr = base.min_power_permille if min_power_override is None else int(min_power_override)
    min_pwr = max(0, min(pwr, min_pwr))
    spd = base.speed_mm_s if speed_override is None else float(speed_override)
    spd = max(0.5, min(140.0, spd))
    passes = base.passes if passes_override is None else max(1, min(50, int(passes_override)))
    z_step = base.z_step_mm if z_step_override is None else max(0.0, min(10.0, float(z_step_override)))

    return MaterialProcess(
        material_name=base.material_name,
        thickness_mm=base.thickness_mm,
        content_type=base.content_type,
        speed_mm_s=spd,
        power_permille=pwr,
        min_power_permille=min_pwr,
        p_cap_permille=base.p_cap_permille,
        passes=passes,
        z_step_mm=z_step,
        fan_cooldown_s=base.fan_cooldown_s,
        travel_speed_mm_s=base.travel_speed_mm_s,
    )


def generate_power_speed_test_grid(
    origin_x: float = 20.0,
    origin_y: float = 20.0,
    cell_mm: float = 10.0,
    gap_mm: float = 3.0,
    powers_permille: list[int] | None = None,
    speeds_mm_s: list[float] | None = None,
    material_name: str = "3mm 椴木板",
):
    """生成 40W 功率 × 速度实测网格（按材料安全上限 P_cap 自动等分 5 档有效功率，防高档坍缩同值）。"""
    from .svg_parser import VectorPath

    mat_map = MATERIAL_PRESETS.get(material_name) or MATERIAL_PRESETS["3mm 椴木板"]
    p_cap = max(p.p_cap_permille for p in mat_map.values())

    if powers_permille is not None:
        powers = [max(10, min(p_cap, int(p))) for p in powers_permille]
    else:
        # 在 [max(20, 20% * P_cap), P_cap] 区间内等分 5 个互异档位（如椴木板 1000‰ -> 200/400/600/800/1000，牛皮纸 600‰ -> 120/240/360/480/600）
        p_lo = max(20, int(round((p_cap * 0.20) / 5.0) * 5))
        if p_lo >= p_cap:
            p_lo = max(10, p_cap // 5)
        powers = [
            max(10, min(p_cap, int(round((p_lo + (p_cap - p_lo) * (i / 4.0)) / 5.0) * 5)))
            for i in range(5)
        ]
        powers[-1] = p_cap

    if speeds_mm_s is not None:
        speeds = [float(s) for s in speeds_mm_s]
    else:
        cut_v = mat_map["through_cut"].speed_mm_s
        eng_v = mat_map["vector_engrave"].speed_mm_s
        s_lo = max(10.0, round(min(cut_v, eng_v) / 5.0) * 5.0)
        s_hi = min(50.0, max(s_lo + 30.0, round(max(cut_v, eng_v) * 1.15 / 5.0) * 5.0))
        speeds = [round((s_lo + (s_hi - s_lo) * (i / 3.0)) / 5.0) * 5.0 for i in range(4)]
        # 保证 4 档速度严格递增且末档对齐 s_hi（如 3mm 椴木板 -> 10/20/30/40 mm/s，全部落入清晰可见实用区）
        speeds[-1] = s_hi

    paths: list[VectorPath] = []
    for row, spd in enumerate(speeds):
        for col, pwr in enumerate(powers):
            eff_pwr = max(10, min(p_cap, int(pwr)))
            x0 = origin_x + col * (cell_mm + gap_mm)
            y0 = origin_y + row * (cell_mm + gap_mm)
            x1 = x0 + cell_mm
            y1 = y0 + cell_mm
            # 格内 3 条横线测试填充 + 外方框测试切/雕边
            for k in (0.25, 0.5, 0.75):
                yy = y0 + cell_mm * k
                paths.append(
                    VectorPath(
                        points=[(x0 + 1.0, yy), (x1 - 1.0, yy)],
                        closed=False,
                        layer_id=f"grid_P{eff_pwr}_S{int(spd)}",
                        content_type="vector_engrave",
                        power_permille=eff_pwr,
                        speed_mm_s=float(spd),
                        min_power_permille=0,
                    )
                )
            paths.append(
                VectorPath(
                    points=[(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)],
                    closed=True,
                    layer_id=f"grid_P{eff_pwr}_S{int(spd)}",
                    content_type="vector_engrave",
                    power_permille=eff_pwr,
                    speed_mm_s=float(spd),
                    min_power_permille=0,
                )
            )
    return paths
