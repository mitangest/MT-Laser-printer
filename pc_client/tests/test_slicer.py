"""PC 切片引擎单元测试：SVG 弦高、位图抖动/RLE/Overscan、G-code、40W 预设、内孔优先/TSP 与围栏校验。"""
from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pc_client import ensure_shared_mt_job
from pc_client.slicer import (
    SliceLayerSpec,
    VectorPath,
    build_segments_from_layers,
    export_mtjob_file,
    filter_and_merge_points,
    generate_bidir_calibration_pattern,
    generate_power_speed_test_grid,
    get_material_names,
    optimize_vector_paths,
    parse_gcode_string,
    parse_svg_string,
    resolve_process,
    slice_composite_raster_items,
    slice_raster_image,
    slice_raster_rows,
)


def _cubic_pt(p0, p1, p2, p3, t: float) -> tuple[float, float]:
    u = 1.0 - t
    return (
        u**3 * p0[0] + 3 * u**2 * t * p1[0] + 3 * u * t**2 * p2[0] + t**3 * p3[0],
        u**3 * p0[1] + 3 * u**2 * t * p1[1] + 3 * u * t**2 * p2[1] + t**3 * p3[1],
    )


def _total_travel(paths: list[VectorPath], start_xy=(0.0, 0.0)) -> float:
    if not paths:
        return 0.0
    dist = math.hypot(paths[0].points[0][0] - start_xy[0], paths[0].points[0][1] - start_xy[1])
    for i in range(len(paths) - 1):
        a = paths[i].points[-1]
        b = paths[i + 1].points[0]
        dist += math.hypot(b[0] - a[0], b[1] - a[1])
    return dist


class SlicerTests(unittest.TestCase):
    def test_svg_circle_bezier_arc_and_nested_transforms_precision(self):
        svg = """<?xml version="1.0" encoding="UTF-8"?>
        <svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">
          <g id="cut_layer">
            <circle cx="30" cy="30" r="20" stroke="#ff0000" fill="none"/>
          </g>
          <path id="curve1" d="M 10 80 C 20 50 50 50 60 80" stroke="#000000" fill="none"/>
          <path id="arc1" d="M 70 20 A 10 10 0 0 1 90 20" stroke="#000000" fill="none"/>
          <g transform="translate(10, 5) scale(2)">
            <rect id="box1" x="5" y="5" width="10" height="5" stroke="#ff0000"/>
          </g>
        </svg>
        """
        paths = parse_svg_string(svg, chord_tol_mm=0.05)
        self.assertEqual(len(paths), 4)

        # 1. 圆：每段弦中点到真实圆周距离必须 <= 0.05 mm，且正确识别为 through_cut
        circle = paths[0]
        self.assertTrue(circle.closed)
        self.assertEqual(circle.content_type, "through_cut")
        self.assertGreaterEqual(len(circle.points), 24)
        max_chord_err = 0.0
        for p0, p1 in zip(circle.points, circle.points[1:]):
            mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
            err = abs(math.hypot(mx - 30.0, my - 30.0) - 20.0)
            max_chord_err = max(max_chord_err, err)
        self.assertLessEqual(max_chord_err, 0.05)

        # 2. 三次贝塞尔曲线：自适应细分，所有弦中点到真实连续曲线的垂直距离必须 <= 0.05 mm
        curve = paths[1]
        self.assertFalse(curve.closed)
        self.assertEqual(curve.content_type, "vector_engrave")
        self.assertGreaterEqual(len(curve.points), 8)
        self.assertAlmostEqual(curve.points[0][0], 10.0, places=3)
        self.assertAlmostEqual(curve.points[-1][0], 60.0, places=3)
        dense = [_cubic_pt((10.0, 80.0), (20.0, 50.0), (50.0, 50.0), (60.0, 80.0), i / 2000.0) for i in range(2001)]
        for p0, p1 in zip(curve.points, curve.points[1:]):
            mx, my = 0.5 * (p0[0] + p1[0]), 0.5 * (p0[1] + p1[1])
            min_d = min(math.hypot(mx - q[0], my - q[1]) for q in dense)
            self.assertLessEqual(min_d, 0.05)

        # 3. 圆弧端点与半径精确性
        arc = paths[2]
        self.assertGreaterEqual(len(arc.points), 5)
        self.assertAlmostEqual(arc.points[0][0], 70.0, places=3)
        self.assertAlmostEqual(arc.points[-1][0], 90.0, places=3)

        # 4. 嵌套 translate(10,5) + scale(2) 对 rect(5,5,10,5) 变换为 x∈[20,40], y∈[15,25]
        box = paths[3]
        self.assertTrue(box.closed)
        self.assertEqual(box.content_type, "through_cut")
        xs = [p[0] for p in box.points]
        ys = [p[1] for p in box.points]
        self.assertAlmostEqual(min(xs), 20.0, places=3)
        self.assertAlmostEqual(max(xs), 40.0, places=3)
        self.assertAlmostEqual(min(ys), 15.0, places=3)
        self.assertAlmostEqual(max(ys), 25.0, places=3)

    def test_raster_dithering_zigzag_rle_and_overscan_clamp(self):
        # 构造带灰度渐变与深色块的 24x12 测试图
        arr = np.full((12, 24), 255, dtype=np.uint8)
        arr[1:11, 2:10] = 20     # 左侧纯黑块
        arr[1:11, 14:22] = 110   # 右侧中灰块
        img = Image.fromarray(arr, mode="L")

        for mode in ("threshold", "floyd_steinberg", "atkinson"):
            paths = slice_raster_image(
                img,
                origin_x_mm=20.0,
                origin_y_mm=20.0,
                width_mm=24.0,
                height_mm=12.0,
                line_interval_mm=1.0,
                dither_mode=mode,
                overscan_mm=6.0,
            )
            self.assertGreater(len(paths), 4, f"mode={mode} 应生成有效 RLE 路径")
            self.assertTrue(all(p.is_raster for p in paths))

            # 验证偶数行向右扫描、奇数行向左扫描（双向 Zigzag）
            even_dirs = [p.points[1][0] - p.points[0][0] for p in paths if not p.meta["reverse"]]
            odd_dirs = [p.points[1][0] - p.points[0][0] for p in paths if p.meta["reverse"]]
            self.assertTrue(even_dirs and all(d > 0 for d in even_dirs))
            self.assertTrue(odd_dirs and all(d < 0 for d in odd_dirs))

            # 验证存在 6 mm Overscan 引导段
            has_in = any("overscan_in_x" in p.meta for p in paths)
            has_out = any("overscan_out_x" in p.meta for p in paths)
            self.assertTrue(has_in and has_out)

        # 靠近左边界 X=1 mm 时，Overscan 必须严格钳位在 [0.0, 280.0] 内
        edge_paths = slice_raster_image(
            img,
            origin_x_mm=1.0,
            origin_y_mm=10.0,
            width_mm=20.0,
            height_mm=10.0,
            line_interval_mm=1.0,
            dither_mode="threshold",
            overscan_mm=6.0,
        )
        for p in edge_paths:
            if "overscan_in_x" in p.meta:
                self.assertGreaterEqual(p.meta["overscan_in_x"], 0.0)
                self.assertLessEqual(p.meta["overscan_in_x"], 280.0)
            if "overscan_out_x" in p.meta:
                self.assertGreaterEqual(p.meta["overscan_out_x"], 0.0)
                self.assertLessEqual(p.meta["overscan_out_x"], 280.0)

    def test_gcode_parser_subset(self):
        gcode = """
        ; LightBurn / GRBL test
        G21 (mm mode)
        G90
        G0 X10 Y10
        M4 S500
        G1 X30 Y10 F1800
        G1 X30 Y25
        M5
        G91
        G0 X5 Y0
        M3 S800
        G1 X10 Y0 F1200
        M5
        G20
        G90
        G0 X1 Y1
        M3 S400
        G1 X2 Y1 F60
        M5
        """
        paths = parse_gcode_string(gcode, s_max=1000.0)
        self.assertEqual(len(paths), 3)
        # 第一段：(10,10)->(30,10)->(30,25), S=500 -> 500‰, F=1800 mm/min -> 30 mm/s
        self.assertEqual(paths[0].power_permille, 500)
        self.assertAlmostEqual(paths[0].speed_mm_s, 30.0, places=2)
        self.assertEqual(len(paths[0].points), 3)
        # 第二段相对坐标：(35,25)->(45,25)
        self.assertAlmostEqual(paths[1].points[0][0], 35.0, places=3)
        self.assertAlmostEqual(paths[1].points[-1][0], 45.0, places=3)
        self.assertEqual(paths[1].power_permille, 800)
        # 第三段英寸模式：(1in,1in)->(2in,1in) = (25.4, 25.4)->(50.8, 25.4)
        self.assertAlmostEqual(paths[2].points[0][0], 25.4, places=2)
        self.assertAlmostEqual(paths[2].points[-1][0], 50.8, places=2)

    def test_material_presets_pcap_and_test_grid(self):
        names = get_material_names()
        self.assertGreaterEqual(len(names), 6)
        self.assertIn("3mm 椴木板", names)
        self.assertIn("牛皮纸 / 卡纸", names)

        # 验证材料仅提供建议功率（不再截断用户对象手调的 0..1000‰ 实际功率，且默认 M4 min_power=0）
        paper_def = resolve_process("牛皮纸 / 卡纸", "through_cut")
        self.assertEqual(paper_def.power_permille, 520)
        paper_ov = resolve_process("牛皮纸 / 卡纸", "through_cut", power_override=1000, min_power_override=500)
        self.assertEqual(paper_ov.power_permille, 1000)
        self.assertLessEqual(paper_ov.min_power_permille, paper_ov.power_permille)

        wood = resolve_process("3mm 椴木板", "vector_engrave", power_override=999)
        self.assertEqual(wood.power_permille, 999)
        wood_def = resolve_process("3mm 椴木板", "vector_engrave")
        self.assertEqual(wood_def.power_permille, 650)
        self.assertEqual(wood_def.speed_mm_s, 35.0)
        self.assertEqual(wood_def.min_power_permille, 0)

        # 验证 40W 测试网格：5 功率 × 4 速度 = 20 格，每格 3 横线 + 1 外框 = 80 条路径
        grid = generate_power_speed_test_grid(
            origin_x=15.0,
            origin_y=15.0,
            powers_permille=[100, 200, 400],
            speeds_mm_s=[20.0, 50.0],
            material_name="3mm 椴木板",
        )
        self.assertEqual(len(grid), 3 * 2 * 4)
        self.assertEqual({p.power_permille for p in grid}, {100, 200, 400})
        self.assertEqual({p.speed_mm_s for p in grid}, {20.0, 50.0})
        self.assertTrue(all(p.min_power_permille == 0 for p in grid))

        # 验证 3mm 椴木板默认测试网格覆盖 200..1000‰ 满量程 × 10..40 mm/s 有效区且导出不被截断或混入非零 min_power
        wood_grid = generate_power_speed_test_grid(material_name="3mm 椴木板")
        wood_pwrs = sorted({p.power_permille for p in wood_grid})
        wood_spds = sorted({p.speed_mm_s for p in wood_grid})
        self.assertEqual(wood_pwrs, [200, 400, 600, 800, 1000])
        self.assertEqual(wood_spds, [10.0, 20.0, 30.0, 40.0])
        g_segs, g_sum = build_segments_from_layers(
            [SliceLayerSpec(layer_id="g", content_type="raster_engrave", paths=wood_grid, min_power_override=120)],
            material_name="牛皮纸 / 卡纸",
        )
        self.assertEqual(sorted({s.laser_permille for s in g_segs if s.laser_permille > 0}), [200, 400, 600, 800, 1000])
        self.assertEqual(g_sum["min_power_permille"], 0)

        # 验证牛皮纸/卡纸（P_cap=600‰）默认测试网格：5 列功率互不相同且严格 <= 600‰，绝不坍缩同值
        paper_grid = generate_power_speed_test_grid(material_name="牛皮纸 / 卡纸")
        paper_pwrs = sorted({p.power_permille for p in paper_grid})
        self.assertEqual(len(paper_pwrs), 5)
        self.assertEqual(paper_pwrs[-1], 600)
        self.assertLessEqual(paper_pwrs[0], 150)

    def test_native_16_level_grayscale_raster_rows_and_mtjob_export(self):
        mt_job = ensure_shared_mt_job()
        # 构造从黑到白横向渐变 + 四周白边的 40x20 灰度图
        arr = np.full((20, 40), 255, dtype=np.uint8)
        grad = np.linspace(0, 220, 28, dtype=np.uint8)
        arr[4:16, 6:34] = grad[None, :]
        img = Image.fromarray(arr, mode="L")

        rows, rcfg = slice_raster_rows(
            img,
            origin_x_mm=20.0,
            origin_y_mm=20.0,
            width_mm=40.0,
            height_mm=20.0,
            line_interval_mm=0.5,
            dither_mode="grayscale_16",
            overscan_mm=4.0,
            backlash_mm=0.25,
            power_permille=200,
            speed_mm_s=60.0,
        )
        self.assertGreater(len(rows), 10)
        self.assertEqual(rcfg["rpm"], 90)
        self.assertEqual(rcfg["max_permille"], 200)
        self.assertAlmostEqual(rcfg["backlash_mm"], 0.25, places=3)
        # 验证图像中部行包含中间灰度级 (1..14) 与满功率 (15)，且首尾白边被裁除、奇偶行双向扫描
        mid_row = rows[len(rows) // 2]
        levels_seen = {mid_row.pixel_level(i) for i in range(mid_row.npix)}
        self.assertTrue(any(1 <= lv <= 14 for lv in levels_seen))
        self.assertIn(15, levels_seen)
        self.assertEqual([r.direction for r in rows[:4]], [0, 1, 0, 1])
        self.assertGreater(mid_row.x0_mm, 24.0)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "gray_hybrid.mtjob"
            cut = SliceLayerSpec(
                layer_id="frame",
                content_type="through_cut",
                paths=[VectorPath(points=[(18, 18), (62, 18), (62, 42), (18, 42), (18, 18)], closed=True)],
            )
            meta, val = export_mtjob_file(
                out,
                name="gray_with_frame",
                layers=[cut],
                material_name="牛皮纸 / 卡纸",
                region_polygon=[[10, 10], [100, 10], [100, 80], [10, 80]],
                raster_rows=rows,
                raster_cfg=rcfg,
            )
            self.assertTrue(val.ok)
            self.assertEqual(meta["total_raster_rows"], len(rows))
            self.assertGreater(meta["total_segments"], 0)
            loaded_rows = list(mt_job.iter_mtjob_raster_rows(out))
            self.assertEqual(len(loaded_rows), len(rows))

    def test_path_opt_filter_merge_inner_holes_and_tsp(self):
        # 1. 微段过滤 (<0.05mm) + 共线合并
        pts = [(0.0, 0.0), (0.01, 0.0), (5.0, 0.0), (10.0, 0.0), (10.0, 10.0)]
        merged = filter_and_merge_points(pts, closed=False)
        self.assertEqual(merged, [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0)])

        # 2. 内孔优先拓扑排序：三层同心方框，故意把最外框放在最前面输入
        def _sq(x0, y0, size, lid):
            return VectorPath(
                points=[(x0, y0), (x0 + size, y0), (x0 + size, y0 + size), (x0, y0 + size), (x0, y0)],
                closed=True,
                layer_id=lid,
                content_type="through_cut",
            )

        outer = _sq(10.0, 10.0, 100.0, "outer")
        mid = _sq(30.0, 30.0, 60.0, "mid")
        inner = _sq(50.0, 50.0, 20.0, "inner")
        ordered = optimize_vector_paths([outer, mid, inner], start_xy=(0.0, 0.0), inner_holes_first=True)
        self.assertEqual([p.layer_id for p in ordered], ["inner", "mid", "outer"])

        # 3. TSP 空移优化：交错远距离短线段经优化后空移显著下降
        coords = [(10, 10), (180, 140), (15, 12), (175, 138), (20, 15), (170, 135), (25, 18), (165, 130)]
        scrambled = [
            VectorPath(points=[(x, y), (x + 3.0, y)], closed=False, layer_id=f"s{i}")
            for i, (x, y) in enumerate(coords)
        ]
        naive_travel = _total_travel(scrambled, start_xy=(0.0, 0.0))
        opt = optimize_vector_paths(scrambled, start_xy=(0.0, 0.0), inner_holes_first=False)
        opt_travel = _total_travel(opt, start_xy=(0.0, 0.0))
        self.assertLess(opt_travel, naive_travel * 0.55)

    def test_exporter_priority_multipass_z_clamp_oob_and_mtjob_roundtrip(self):
        mt_job = ensure_shared_mt_job()

        # 1. 多图层优先级：输入顺序故意为 切断 -> 雕刻 -> 位图，输出必须先位图、再雕刻、最后切断
        cut_layer = SliceLayerSpec(
            layer_id="cut",
            content_type="through_cut",
            paths=[VectorPath(points=[(20, 20), (40, 20), (40, 40), (20, 40), (20, 20)], closed=True)],
        )
        vec_layer = SliceLayerSpec(
            layer_id="vec",
            content_type="vector_engrave",
            paths=[VectorPath(points=[(25, 25), (35, 25)], closed=False)],
        )
        ras_layer = SliceLayerSpec(
            layer_id="ras",
            content_type="raster_engrave",
            paths=[VectorPath(points=[(22, 22), (32, 22)], closed=False, is_raster=True, meta={"raster_row": 0, "reverse": False})],
        )
        segs, _ = build_segments_from_layers([cut_layer, vec_layer, ras_layer], material_name="3mm 椴木板")
        # 找到各类激光开启段的首个索引
        first_ras = next(i for i, s in enumerate(segs) if s.laser_permille > 0 and (s.flags & mt_job.SEG_FLAG_RASTER_RLE))
        first_vec = next(i for i, s in enumerate(segs) if s.laser_permille == 650)
        first_cut = next(i for i, s in enumerate(segs) if s.laser_permille == 1000)
        self.assertLess(first_ras, first_vec)
        self.assertLess(first_vec, first_cut)

        # 2. 多遍切割 Z 下沉：在 z_focus=-55.0 下沉 2.0 mm，必须生成关光 SEG_FLAG_Z_ONLY 段且严格钳位 >= -56.0 mm
        mp_layer = SliceLayerSpec(
            layer_id="cut_mp",
            content_type="through_cut",
            paths=[VectorPath(points=[(20, 20), (40, 20)], closed=False)],
            passes_override=2,
            z_step_override=2.0,
        )
        mp_segs, _ = build_segments_from_layers([mp_layer], material_name="5mm 椴木/胶合板", z_focus_mm=-55.0)
        z_only = [s for s in mp_segs if s.flags & mt_job.SEG_FLAG_Z_ONLY]
        self.assertEqual(len(z_only), 1)
        self.assertEqual(z_only[0].laser_permille, 0)
        self.assertEqual(z_only[0].z_um, -56000)
        self.assertTrue(all(s.z_um >= -56000 for s in mp_segs))

        # 2B. 多遍切割先内孔全遍再外框全遍（绝不交替切割导致外框提前掉落偏心）
        outer_box = VectorPath(points=[(40, 40), (120, 40), (120, 84), (40, 84), (40, 40)], closed=True)
        inner_hole = VectorPath(points=[(45, 58), (50, 58), (50, 63), (45, 63), (45, 58)], closed=True)
        hf_layer = SliceLayerSpec(
            layer_id="cut_hole_first",
            content_type="through_cut",
            paths=[outer_box, inner_hole],  # 故意外框排前，验证自动先切内孔全3遍再切外框全3遍
            power_override=850,
            speed_override=10.0,
            passes_override=3,
            z_step_override=0.4,
        )
        hf_segs, _ = build_segments_from_layers([hf_layer], material_name="3mm 椴木板", z_focus_mm=0.0)
        firing = [s for s in hf_segs if s.laser_permille == 850]
        self.assertEqual(len(firing), 4 * 3 + 4 * 3)
        # 前 12 段必须全部在内孔范围内 (x <= 50.1)，后 12 段必须为外框（含 x=120）
        self.assertTrue(all(s.x_mm <= 50.1 for s in firing[:12]), "内孔全部 3 遍必须在外框第 1 遍之前切完")
        self.assertTrue(any(s.x_mm >= 119.9 for s in firing[12:]), "外框应在所有内孔切完后再切")
        # 切完内孔后、切外框第 1 遍前 Z 必须关光复位回 0.0 mm
        self.assertEqual(firing[0].z_um, 0)
        self.assertEqual(firing[11].z_um, -800)
        self.assertEqual(firing[12].z_um, 0)
        self.assertEqual(firing[23].z_um, -800)

        # 3. 凹 L 型围栏越界严格拒绝导出 + 合法图稿完整往返且默认延时摄影关闭
        l_poly = [[10, 10], [110, 10], [110, 50], [50, 50], [50, 110], [10, 110]]
        with tempfile.TemporaryDirectory() as tmp:
            bad_out = Path(tmp) / "bad.mtjob"
            bad_layer = SliceLayerSpec(
                layer_id="bad",
                content_type="vector_engrave",
                paths=[VectorPath(points=[(30, 70), (90, 70)], closed=False)],  # 穿越 L 型凹口
            )
            with self.assertRaises(mt_job.MtJobError):
                export_mtjob_file(bad_out, name="oob_test", layers=[bad_layer], region_polygon=l_poly)
            self.assertFalse(bad_out.exists())

            ok_out = Path(tmp) / "ok.mtjob"
            ok_layer = SliceLayerSpec(
                layer_id="ok",
                content_type="vector_engrave",
                paths=[VectorPath(points=[(20, 20), (45, 20), (45, 45), (20, 45), (20, 20)], closed=True)],
            )
            meta, val = export_mtjob_file(ok_out, name="ok_test", layers=[ok_layer], region_polygon=l_poly)
            self.assertTrue(val.ok)
            self.assertTrue(ok_out.exists())
            loaded_meta = mt_job.read_mtjob_meta(ok_out, verify_sha256=True)
            loaded_segs = list(mt_job.iter_mtjob_segments(ok_out))
            self.assertEqual(loaded_meta["name"], "ok_test")
            self.assertFalse(loaded_meta["timelapse"]["enabled"])
            self.assertEqual(len(loaded_segs), meta["total_segments"])

    def test_raster_rows_unidirectional_and_6mm_default_overscan(self):
        from PIL import Image
        from pc_client.slicer.raster_slicer import slice_raster_rows, DEFAULT_OVERSCAN_MM

        self.assertAlmostEqual(DEFAULT_OVERSCAN_MM, 6.0, places=2)
        img = Image.new("L", (40, 20), color=60)
        bi_rows, bi_cfg = slice_raster_rows(img, 10.0, 10.0, 20.0, 10.0, line_interval_mm=0.5, bidirectional=True)
        uni_rows, uni_cfg = slice_raster_rows(img, 10.0, 10.0, 20.0, 10.0, line_interval_mm=0.5, bidirectional=False)
        self.assertGreater(len(bi_rows), 4)
        self.assertEqual(len(bi_rows), len(uni_rows))
        self.assertEqual({r.direction for r in bi_rows}, {0, 1})
        self.assertEqual({r.direction for r in uni_rows}, {0})
        self.assertAlmostEqual(uni_cfg["overscan_mm"], 6.0, places=2)
        self.assertEqual(uni_cfg["scan_axis"], "x")

    def test_y_axis_raster_slicing_orientation_and_mtjob_export(self):
        mt_job = ensure_shared_mt_job()
        # 构造非对称测试图 (30×20)：左上纯黑块 (y=2..8, x=4..12)，右下中灰块 (y=12..18, x=18..26)，其余全白
        arr = np.full((20, 30), 255, dtype=np.uint8)
        arr[2:8, 4:12] = 0
        arr[12:18, 18:26] = 120
        img = Image.fromarray(arr, mode="L")

        cols, rcfg = slice_raster_rows(
            img,
            origin_x_mm=20.0,
            origin_y_mm=10.0,
            width_mm=30.0,
            height_mm=20.0,
            line_interval_mm=1.0,
            dither_mode="grayscale_16",
            overscan_mm=6.0,
            power_permille=350,
            speed_mm_s=45.0,
            bidirectional=False,
            scan_axis="y",
        )
        self.assertEqual(rcfg["scan_axis"], "y")
        self.assertEqual({c.direction for c in cols}, {0})
        # 中间空白列 x=12..18 被完全跳过，共 8 + 8 = 16 列
        self.assertEqual(len(cols), 16)
        # 左侧 8 列位于 x∈[24,32], y∈[12,18] 且全满功率 15；右侧 8 列位于 x∈[38,46], y∈[22,28] 且为中灰 (6..10)
        left_cols = [c for c in cols if c.x0_mm < 35.0]
        right_cols = [c for c in cols if c.x0_mm >= 35.0]
        self.assertEqual(len(left_cols), 8)
        self.assertEqual(len(right_cols), 8)
        self.assertTrue(all(11.5 <= c.y_mm <= 12.5 and 17.5 <= c.y1_mm <= 18.5 for c in left_cols))
        self.assertTrue(all(c.pixel_level(0) == 15 for c in left_cols))
        self.assertTrue(all(21.5 <= c.y_mm <= 22.5 and 27.5 <= c.y1_mm <= 28.5 for c in right_cols))
        self.assertTrue(all(6 <= c.pixel_level(0) <= 10 for c in right_cols))

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "y_scan_export.mtjob"
            meta, val = export_mtjob_file(
                out,
                name="y_scan_demo",
                layers=[],
                material_name="3mm 椴木板",
                region_polygon=[[10, 5], [80, 5], [80, 50], [10, 50]],
                raster_rows=cols,
                raster_cfg=rcfg,
            )
            self.assertTrue(val.ok)
            self.assertEqual(meta["raster_cfg"]["scan_axis"], "y")
            self.assertEqual(meta["total_raster_rows"], 16)
            loaded = mt_job.read_mtjob_meta(out, verify_sha256=True)
            self.assertEqual(loaded["raster_cfg"]["scan_axis"], "y")

    def test_bidir_calibration_pattern_x_and_y_axes_and_mtjob_export(self):
        mt_job = ensure_shared_mt_job()
        offsets = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0, 1.2, 1.4, 1.6)
        for axis in ("y", "x"):
            rows, rcfg, labels = generate_bidir_calibration_pattern(
                origin_x_mm=20.0,
                origin_y_mm=20.0,
                scan_axis=axis,
                speed_mm_s=40.0,
                power_permille=200,
                overscan_mm=6.0,
                offsets_mm=offsets,
            )
            self.assertEqual(len(rows), len(offsets) * 16)
            self.assertEqual(rcfg["scan_axis"], axis)
            self.assertEqual(rcfg["rpm"], 60)
            self.assertEqual(rcfg["backlash_mm"], 0.0)
            self.assertEqual(rcfg["max_permille"], 200)
            self.assertGreater(len(labels), len(offsets) * 2)

            # 逐档核对：dir=0 与 dir=1 严格交替，且 dir=1 精确负偏移 -off
            for idx, off in enumerate(offsets):
                blk = rows[idx * 16 : (idx + 1) * 16]
                self.assertEqual([r.direction for r in blk], [j & 1 for j in range(16)])
                if axis == "y":
                    self.assertAlmostEqual(blk[0].y_mm - blk[1].y_mm, off, places=3)
                else:
                    self.assertAlmostEqual(blk[0].x0_mm - blk[1].x0_mm, off, places=3)

            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / f"bidir_calib_{axis}.mtjob"
                lbl_layer = SliceLayerSpec(
                    layer_id="bidir_calib_labels",
                    content_type="vector_engrave",
                    paths=labels,
                    passes_override=1,
                    z_step_override=0.0,
                )
                meta, val = export_mtjob_file(
                    out,
                    name=f"bidir_calib_{axis}",
                    layers=[lbl_layer],
                    material_name="3mm 椴木板",
                    region_polygon=[[10, 10], [120, 10], [120, 120], [10, 120]],
                    raster_rows=rows,
                    raster_cfg=rcfg,
                )
                self.assertTrue(val.ok)
                self.assertEqual(meta["total_raster_rows"], len(rows))
                self.assertGreater(meta["total_segments"], 0)
                self.assertEqual(meta["raster_cfg"]["scan_axis"], axis)

    def test_256_level_grayscale_native_resolution_crop_and_multi_image_composite(self):
        mt_job = ensure_shared_mt_job()
        # 1. 高分辨率 400×100 平滑 0..255 渐变图打印到 20×10 mm（原图沿 X 达 50 µm/px）：
        #    开启 preserve_native_res 应保留 50 µm/px（约 400 px），关闭则回退到行距 200 µm/px（约 100 px）
        grad_x = np.linspace(0, 255, 400, dtype=np.uint8)
        hi_arr = np.tile(grad_x[None, :], (100, 1))
        hi_img = Image.fromarray(hi_arr, mode="L")

        rows_nat, cfg_nat = slice_raster_rows(
            hi_img,
            origin_x_mm=15.0,
            origin_y_mm=15.0,
            width_mm=20.0,
            height_mm=10.0,
            line_interval_mm=0.20,
            dither_mode="grayscale_256",
            preserve_native_res=True,
        )
        rows_base, cfg_base = slice_raster_rows(
            hi_img,
            origin_x_mm=15.0,
            origin_y_mm=15.0,
            width_mm=20.0,
            height_mm=10.0,
            line_interval_mm=0.20,
            dither_mode="grayscale_256",
            preserve_native_res=False,
        )
        self.assertEqual(cfg_nat["gray_bits"], 8)
        self.assertEqual(cfg_nat["pw_um"], 50)
        self.assertEqual(cfg_base["pw_um"], 200)
        mid = rows_nat[len(rows_nat) // 2]
        self.assertEqual(mid.fmt, mt_job.RASTER_FMT_GRAY8)
        self.assertGreater(mid.npix, 350)
        uniq_levels = {mid.pixel_level(i) for i in range(mid.npix)}
        self.assertGreater(len(uniq_levels), 120, "256 级灰度切片应保留远超 16 级的细腻灰阶层次")

        # 2. 无损裁剪验证：仅裁取右半偏浅灰区 (crop_box=(0.5, 0.0, 1.0, 1.0))，像素最大灰度应显著低于全黑 255
        rows_crop, _ = slice_raster_rows(
            hi_img,
            origin_x_mm=15.0,
            origin_y_mm=15.0,
            width_mm=10.0,
            height_mm=10.0,
            line_interval_mm=0.5,
            dither_mode="grayscale_256",
            crop_box=(0.5, 0.0, 1.0, 1.0),
        )
        self.assertGreater(len(rows_crop), 5)
        max_crop_lv = max(r.pixel_level(i) for r in rows_crop for i in range(r.npix))
        self.assertLess(max_crop_lv, 150)

        # 3. 多图合成排版：两张图分别位于 (15,15) 与 (55,20)，后者带 15° 旋转和裁剪，合成后生成单一 256 级光栅并导出 .mtjob
        img_a = Image.new("L", (80, 60), color=30)
        img_b = Image.new("L", (120, 80), color=140)
        comp_rows, comp_cfg = slice_composite_raster_items(
            [
                {"image": img_a, "x_mm": 15.0, "y_mm": 15.0, "width_mm": 20.0, "height_mm": 15.0, "rotation_deg": 0.0, "crop_box": (0.0, 0.0, 1.0, 1.0)},
                {"image": img_b, "x_mm": 55.0, "y_mm": 20.0, "width_mm": 22.0, "height_mm": 14.0, "rotation_deg": 15.0, "crop_box": (0.1, 0.1, 0.9, 0.9)},
            ],
            line_interval_mm=0.5,
            dither_mode="grayscale_256",
            preserve_native_res=True,
        )
        self.assertEqual(comp_cfg["gray_bits"], 8)
        self.assertGreater(len(comp_rows), 20)
        self.assertTrue(all(r.fmt == mt_job.RASTER_FMT_GRAY8 for r in comp_rows))
        # 验证合成行跨度覆盖两张图（最左接近 15 mm，最右超过 70 mm）
        self.assertLess(min(r.x0_mm for r in comp_rows), 18.0)
        self.assertGreater(max(r.x1_mm for r in comp_rows), 72.0)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "multi_gray8.mtjob"
            meta, val = export_mtjob_file(
                out,
                name="multi_gray8_layout",
                layers=[],
                material_name="3mm 椴木板",
                region_polygon=[[10, 10], [120, 10], [120, 80], [10, 80]],
                raster_rows=comp_rows,
                raster_cfg=comp_cfg,
            )
            self.assertTrue(val.ok)
            self.assertEqual(meta["total_raster_rows"], len(comp_rows))

    def test_mixed_engrave_min_power_not_zeroed_by_cut_layer(self):
        """验证雕刻层设置非零 min_power 时，不会被同任务切割层 min_power=0 在摘要中抹零。"""
        eng = SliceLayerSpec(
            layer_id="engrave_layer",
            content_type="vector_engrave",
            paths=[VectorPath(points=[(20.0, 20.0), (50.0, 20.0)], closed=False)],
            power_override=750,
            speed_override=80.0,
            min_power_override=260,
        )
        cut = SliceLayerSpec(
            layer_id="cut_layer",
            content_type="through_cut",
            paths=[VectorPath(points=[(15.0, 15.0), (55.0, 15.0), (55.0, 35.0), (15.0, 35.0), (15.0, 15.0)], closed=True)],
            power_override=850,
            speed_override=10.0,
            min_power_override=0,
        )
        segs, summary = build_segments_from_layers([eng, cut], material_name="3mm 椴木板")
        self.assertEqual(summary["min_power_permille"], 260)
        eng_segs = [s for s in segs if s.laser_permille == 750]
        cut_segs = [s for s in segs if s.laser_permille == 850]
        self.assertTrue(eng_segs and all(s.min_power_permille == 260 for s in eng_segs))
        self.assertTrue(cut_segs and all(s.min_power_permille == 0 for s in cut_segs))


if __name__ == "__main__":
    unittest.main()
