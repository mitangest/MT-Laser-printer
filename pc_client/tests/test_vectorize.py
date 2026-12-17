"""阶段 2（位图中心线单线 + 亚像素轮廓矢量化引擎 & 交互弹窗）单元测试与验收套件。"""
from __future__ import annotations

import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pc_client import ensure_shared_mt_job
from pc_client.slicer import (
    SliceLayerSpec,
    VectorizeConfig,
    export_mtjob_file,
    optimize_vector_paths,
    slice_raster_rows,
    vectorize_bitmap,
    vectorize_bitmap_with_stats,
)


def _path_len(vp) -> float:
    return sum(
        math.hypot(vp.points[i + 1][0] - vp.points[i][0], vp.points[i + 1][1] - vp.points[i][1])
        for i in range(len(vp.points) - 1)
    )


class VectorizeTests(unittest.TestCase):
    def test_1_anti_double_track_square_cross_and_ring(self):
        """验收 1：10px 宽黑框/十字/圆环经 centerline 提取仅输出单线（±10% 周长，十字合并为 2 条直通线）。"""
        # 1A. 10 px 宽黑框：200×200 px -> 40×40 mm，中心线边长 110 px = 22 mm -> 真实周长 88 mm
        im_sq = Image.new("L", (200, 200), 255)
        ImageDraw.Draw(im_sq).rectangle([40, 40, 160, 160], outline=0, width=10)
        sq_paths, sq_stats = vectorize_bitmap_with_stats(im_sq, 40.0, 40.0, VectorizeConfig(mode="centerline"))
        self.assertEqual(len(sq_paths), 1, "封闭单线框应提取为 1 条单线闭环，绝非双轨")
        self.assertTrue(sq_paths[0].closed)
        self.assertAlmostEqual(sq_stats["total_length_mm"], 88.0, delta=88.0 * 0.10)

        # 1B. 10 px 宽十字架 (+)：水平与垂直各 32 mm -> 总长 64 mm，交叉口穿通后应精确为 2 条直通线
        im_cross = Image.new("L", (200, 200), 255)
        d = ImageDraw.Draw(im_cross)
        d.line([(20, 100), (180, 100)], fill=0, width=10)
        d.line([(100, 20), (100, 180)], fill=0, width=10)
        cr_paths, cr_stats = vectorize_bitmap_with_stats(im_cross, 40.0, 40.0, VectorizeConfig(mode="centerline"))
        self.assertEqual(len(cr_paths), 2, f"十字交叉口应穿通合并为 2 条直通线，而非 {len(cr_paths)} 条断线")
        self.assertAlmostEqual(cr_stats["total_length_mm"], 64.0, delta=64.0 * 0.10)

        # 1C. 10 px 宽圆环：中心 (150, 150)，中径半径 90 px -> 在 60×60 mm (0.2 mm/px) 下半径 18 mm，周长 2π*18 ≈ 113.1 mm
        yy, xx = np.ogrid[:300, :300]
        r = np.hypot(xx - 150.0, yy - 150.0)
        ring_arr = np.where((r >= 85.0) & (r <= 95.0), 0, 255).astype(np.uint8)
        ring_paths, ring_stats = vectorize_bitmap_with_stats(
            Image.fromarray(ring_arr, mode="L"), 60.0, 60.0, VectorizeConfig(mode="centerline")
        )
        self.assertEqual(len(ring_paths), 1)
        self.assertTrue(ring_paths[0].closed)
        expected_circ = 2.0 * math.pi * 18.0
        self.assertAlmostEqual(ring_stats["total_length_mm"], expected_circ, delta=expected_circ * 0.10)

    def test_2_spur_pruning_removes_branch_keeps_trunk_and_isolated_stroke(self):
        """验收 2：主线附加 0.35 mm 短毛刺在 prune_spur_mm=0.6 时完全消除且主干不缩短，独立短笔画不被误删。"""
        # 400×200 px 映射到 20×10 mm (0.05 mm/px)
        # 主干：宽 3 px，长 300 px = 15.0 mm；毛刺：从主干中点向上伸出 7 px = 0.35 mm（宽 3 px）
        # 独立短笔画（如文字横撇点）：长 9 px = 0.45 mm（< 0.6 mm，但两端皆 deg==1，绝不能被毛刺剪枝误删！）
        arr = np.full((200, 400), 255, dtype=np.uint8)
        arr[99:102, 50:350] = 0        # 15 mm 主干
        arr[92:100, 199:202] = 0       # 0.35 mm 悬挂短毛刺
        arr[40:43, 80:92] = 0          # 0.60 mm / 12 px 独立短笔画（面积 36 px >= min_blob_px）
        img = Image.fromarray(arr, mode="L")

        cfg_no_prune = VectorizeConfig(
            mode="centerline",
            denoise_radius=0,
            min_blob_px=8,
            prune_spur_mm=0.0,
            simplify_tol_mm=0.05,
            smooth_passes=0,
        )
        cfg_prune = VectorizeConfig(
            mode="centerline",
            denoise_radius=0,
            min_blob_px=8,
            prune_spur_mm=0.6,
            simplify_tol_mm=0.05,
            smooth_passes=0,
        )

        p_raw = vectorize_bitmap(img, 20.0, 10.0, cfg_no_prune)
        p_clean = vectorize_bitmap(img, 20.0, 10.0, cfg_prune)

        # 未剪枝时包含主干+毛刺+独立短笔画 (>=3 条路径或含分叉)
        self.assertGreaterEqual(len(p_raw), 3)
        # 剪枝后毛刺消失，严格剩 2 条路径（15 mm 主干 + 独立短笔画）
        self.assertEqual(len(p_clean), 2, f"剪枝后应仅剩主干与独立短笔画 2 条路径，实际 {len(p_clean)} 条")
        lens = sorted(_path_len(p) for p in p_clean)
        self.assertGreater(lens[0], 0.35, "独立短笔画不得被毛刺剪枝误删")
        self.assertAlmostEqual(lens[1], 15.0, delta=0.5, msg="剪枝毛刺后主干长度不应缩短")

    def test_3_adaptive_threshold_handles_uneven_lighting_sketch(self):
        """验收 3：叠加线性光照渐变的拍照模拟草图，adaptive 模式同时提取暗部与亮部线条。"""
        # 背景从左 95（阴影）线性渐变到右 240（亮部）；在左侧暗区与右侧亮区各画一条深色竖线（比局部纸面暗 55）
        h, w = 200, 300
        bg = np.tile(np.linspace(95.0, 240.0, w, dtype=np.float32)[None, :], (h, 1))
        arr = bg.copy()
        arr[30:170, 48:54] = np.clip(bg[30:170, 48:54] - 60.0, 0.0, 255.0)    # 左侧暗区竖线 (x ≈ 10 mm)
        arr[30:170, 246:252] = np.clip(bg[30:170, 246:252] - 60.0, 0.0, 255.0) # 右侧亮区竖线 (x ≈ 50 mm)
        img = Image.fromarray(arr.astype(np.uint8), mode="L")

        paths = vectorize_bitmap(
            img,
            width_mm=60.0,
            height_mm=40.0,
            cfg=VectorizeConfig(
                mode="centerline",
                threshold_mode="adaptive",
                adaptive_block_px=31,
                adaptive_offset=15.0,
                denoise_radius=0,
            ),
        )
        self.assertGreaterEqual(len(paths), 2)
        xs_mid = [0.5 * (min(p[0] for p in vp.points) + max(p[0] for p in vp.points)) for vp in paths]
        has_left = any(7.0 <= xm <= 13.0 for xm in xs_mid)
        has_right = any(47.0 <= xm <= 53.0 for xm in xs_mid)
        self.assertTrue(has_left and has_right, f"自适应阈值必须同时提取左暗部与右亮部线条，实际 x={xs_mid}")

    def test_4_outline_mode_subpixel_circle_precision(self):
        """验收 4：合成直径 40 mm 实心圆，outline 模式提取单条闭环且半径最大偏差 < 0.25 mm。"""
        # 500×500 px 映射到 50×50 mm (0.10 mm/px)，圆心 (25.0, 25.0) mm，半径 20.0 mm (200 px)
        yy, xx = np.ogrid[:500, :500]
        arr = np.where((xx - 249.5) ** 2 + (yy - 249.5) ** 2 <= 200.0 ** 2, 0, 255).astype(np.uint8)
        img = Image.fromarray(arr, mode="L")

        paths = vectorize_bitmap(
            img,
            width_mm=50.0,
            height_mm=50.0,
            cfg=VectorizeConfig(mode="outline", simplify_tol_mm=0.06, smooth_passes=1),
        )
        self.assertEqual(len(paths), 1, "实心圆轮廓应输出单条闭环")
        self.assertTrue(paths[0].closed)
        radii = [math.hypot(px - 25.0, py - 25.0) for px, py in paths[0].points]
        max_err = max(abs(r - 20.0) for r in radii)
        self.assertLess(max_err, 0.25, f"40 mm 实心圆亚像素轮廓半径最大偏差 {max_err:.4f} mm >= 0.25 mm")

    def test_5_end_to_end_export_mtjob_and_efficiency_vs_raster(self):
        """验收 5：矢量化 -> optimize_vector_paths -> export_mtjob_file 合法闭环，总段数远低于同图光栅行数。"""
        mt_job = ensure_shared_mt_job()
        # 合成简笔画房子（屋顶三角形 + 矩形墙体 + 十字窗），400×400 px -> 60×60 mm
        im = Image.new("L", (400, 400), 255)
        d = ImageDraw.Draw(im)
        d.polygon([(80, 180), (200, 60), (320, 180)], outline=0, width=8)
        d.rectangle([100, 180, 300, 340], outline=0, width=8)
        d.rectangle([150, 220, 250, 300], outline=0, width=6)
        d.line([(200, 220), (200, 300)], fill=0, width=6)
        d.line([(150, 260), (250, 260)], fill=0, width=6)

        vpaths = vectorize_bitmap(im, width_mm=60.0, height_mm=60.0, cfg=VectorizeConfig(mode="centerline"))
        self.assertGreater(len(vpaths), 0)
        # 移入工作台安全区 (20, 20)
        shifted = [
            type(vp)(
                points=[(x + 20.0, y + 20.0) for x, y in vp.points],
                closed=vp.closed,
                layer_id=vp.layer_id,
                content_type=vp.content_type,
            )
            for vp in vpaths
        ]
        opt = optimize_vector_paths(shifted, start_xy=(20.0, 20.0), inner_holes_first=False)
        vec_seg_count = sum(len(p.points) - 1 for p in opt)

        # 对比同图 0.15 mm 行距光栅行数
        ras_rows, _ = slice_raster_rows(im, 20.0, 20.0, 60.0, 60.0, line_interval_mm=0.15)
        self.assertLess(vec_seg_count, len(ras_rows) // 3, "简笔画矢量化总段数应远低于光栅扫描行数")

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "vec_house.mtjob"
            meta, val = export_mtjob_file(
                out,
                name="vectorized_house",
                layers=[SliceLayerSpec(layer_id="vec", content_type="vector_engrave", paths=opt)],
                material_name="3mm 椴木板",
                region_polygon=[[10, 10], [100, 10], [100, 100], [10, 100]],
            )
            self.assertTrue(val.ok, f"导出校验失败: {val.summary}")
            self.assertEqual(meta["total_raster_rows"], 0)
            self.assertGreater(meta["total_segments"], 0)
            loaded_meta = mt_job.read_mtjob_meta(out, verify_sha256=True)
            self.assertEqual(loaded_meta["total_segments"], meta["total_segments"])

    def test_6_headless_vectorize_dialog_and_canvas_aligned_replace_overlay(self):
        """离屏 Qt GUI 验收：VectorizeDialog 实时切换模式 + 画布原位替换与原位叠加精确对齐。"""
        from PySide6.QtWidgets import QApplication
        from pc_client.ui.main_window import PcMainWindow
        from pc_client.ui.vectorize_dialog import VectorizeDialog

        app = QApplication.instance() or QApplication([])
        im = Image.new("L", (200, 200), 255)
        ImageDraw.Draw(im).rectangle([50, 50, 150, 150], outline=0, width=10)

        # 1. 验证弹窗中心线与轮廓模式切换
        dlg = VectorizeDialog(im, width_mm=40.0, height_mm=40.0)
        try:
            app.processEvents()
            st_cl = dlg.run_vectorize_now()
            self.assertEqual(st_cl["mode"], "centerline")
            self.assertEqual(st_cl["path_count"], 1)

            dlg.mode_combo.setCurrentIndex(1)  # outline
            app.processEvents()
            st_ol = dlg.run_vectorize_now()
            self.assertEqual(st_ol["mode"], "outline")
            self.assertEqual(st_ol["path_count"], 2)  # 框有外轮廓+内轮廓两条闭环
            self.assertFalse(dlg.spur_spin.isVisibleTo(dlg))
        finally:
            dlg.close()

        # 2. 验证画布原位叠加与原位替换（坐标严格与位图中心 (45, 50) 对齐，带白边也不漂移）
        win = PcMainWindow(host="127.0.0.1", port=8090)
        try:
            bmp_obj = win.canvas.add_raster_image(im, width_mm=40.0, name="box.png", x_mm=25.0, y_mm=30.0)
            app.processEvents()
            self.assertTrue(win.vectorize_btn.isEnabled())

            local_paths = vectorize_bitmap(im, 40.0, 40.0, VectorizeConfig(mode="centerline"))
            # 原位叠加：保留原图，共 2 对象
            ov_obj = win.canvas.add_aligned_vector_paths(local_paths, bmp_obj, name="box_单线", replace_ref=False)
            self.assertIsNotNone(ov_obj)
            self.assertEqual(len(win.canvas.objects), 2)
            # 框的中心线位于原图局部 [11..29, 11..29] -> 台面物理 [36..54, 41..59] -> 中心 (45, 50)
            vx0, vy0, vx1, vy1 = ov_obj.bounds_mm()
            self.assertAlmostEqual(0.5 * (vx0 + vx1), 45.0, delta=0.6)
            self.assertAlmostEqual(0.5 * (vy0 + vy1), 50.0, delta=0.6)

            # 原位替换：删原图，仅留矢量对象
            win.canvas.remove_selected_object()  # 移除叠加对象，重新测试替换
            rep_obj = win.canvas.add_aligned_vector_paths(local_paths, bmp_obj, name="box_替换", replace_ref=True)
            self.assertIsNotNone(rep_obj)
            self.assertEqual(len(win.canvas.objects), 1)
            self.assertEqual(win.canvas.objects[0].kind, "vector")
        finally:
            win.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
