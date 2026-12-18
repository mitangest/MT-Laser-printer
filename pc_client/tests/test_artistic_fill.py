"""阶段 3（3A 孤岛分区光栅 + 3B 45° CoreXY 艺术排线 + 3C 先勾线后上色混合模式）单元测试与验收套件。"""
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
    CrossHatchConfig,
    HybridComicConfig,
    SliceLayerSpec,
    build_hybrid_comic_job,
    export_mtjob_file,
    generate_cross_hatch_paths_with_stats,
    slice_raster_rows,
)


class ArtisticFillTests(unittest.TestCase):
    def test_1_island_raster_skips_whitespace_alternates_and_validates_mtjob(self):
        """验收 1（3A）：左右相距 30 mm 的两个 20×20 mm 色块，孤岛分区零空扫像素、岛内方向交替且 .mtjob 合法。"""
        mt_job = ensure_shared_mt_job()
        # 70×20 mm 画布，分辨率 0.5 mm/px -> 140×40 px：
        # 左色块 x=[0..20 mm] (col 0..40)，中间 30 mm 纯白 (col 40..100)，右色块 x=[50..70 mm] (col 100..140)
        arr = np.full((40, 140), 255, dtype=np.uint8)
        arr[:, 0:40] = 40
        arr[:, 100:140] = 80
        img = Image.fromarray(arr, mode="L")

        # 对照：关闭孤岛时每行横跨全部 70 mm（含中间 60 个零像素空扫）
        rows_plain, cfg_plain = slice_raster_rows(
            img,
            origin_x_mm=15.0,
            origin_y_mm=15.0,
            width_mm=70.0,
            height_mm=20.0,
            line_interval_mm=0.5,
            dither_mode="grayscale_256",
            preserve_native_res=False,
            bidirectional=True,
            scan_axis="x",
            island_mode=False,
        )
        plain_zero_px = sum(
            1 for r in rows_plain for i in range(r.npix) if r.pixel_level(i) == 0
        )
        self.assertGreater(plain_zero_px, 2000, "非孤岛模式下两色块间应存在大量空扫零像素")
        self.assertFalse(cfg_plain["island_mode"])

        # 开启孤岛分区（island_gap_mm=6.0 mm）
        rows_isl, cfg_isl = slice_raster_rows(
            img,
            origin_x_mm=15.0,
            origin_y_mm=15.0,
            width_mm=70.0,
            height_mm=20.0,
            line_interval_mm=0.5,
            dither_mode="grayscale_256",
            preserve_native_res=False,
            bidirectional=True,
            scan_axis="x",
            island_mode=True,
            island_gap_mm=6.0,
        )
        self.assertTrue(cfg_isl["island_mode"])
        self.assertEqual(cfg_isl["island_count"], 2)
        self.assertEqual(len(rows_isl), 80, "左右各 40 行 -> 总计 80 行独立孤岛扫描")

        # 空扫零像素数严格降至 0！
        isl_zero_px = sum(1 for r in rows_isl for i in range(r.npix) if r.pixel_level(i) == 0)
        self.assertEqual(isl_zero_px, 0, "开启孤岛分区后两岛间空扫像素数应严格为 0")

        # 先完整扫完左岛（x0 ≈ 15 mm），再完整扫完右岛（x0 ≈ 65 mm），且每岛内方向严格交替 [0,1,0,1...]
        first_island = rows_isl[:40]
        second_island = rows_isl[40:]
        self.assertTrue(all(14.5 <= r.x0_mm <= 15.5 and r.x1_mm <= 35.5 for r in first_island))
        self.assertTrue(all(64.5 <= r.x0_mm <= 65.5 and r.x1_mm <= 85.5 for r in second_island))
        self.assertEqual([r.direction for r in first_island], [i & 1 for i in range(40)])
        self.assertEqual([r.direction for r in second_island], [i & 1 for i in range(40)])

        # 相距 3 mm (< island_gap_mm=6 mm) 的两个色块应自动合并为 1 个岛（防把文字拆碎）
        arr_close = np.full((40, 100), 255, dtype=np.uint8)
        arr_close[:, 0:40] = 40
        arr_close[:, 46:86] = 40  # 间距 6 px * 0.5 mm = 3.0 mm < 6.0 mm
        _rc, cfg_close = slice_raster_rows(
            Image.fromarray(arr_close, mode="L"),
            origin_x_mm=15.0,
            origin_y_mm=15.0,
            width_mm=50.0,
            height_mm=20.0,
            line_interval_mm=0.5,
            preserve_native_res=False,
            island_mode=True,
            island_gap_mm=6.0,
        )
        self.assertEqual(cfg_close["island_count"], 1)

        # Y 轴孤岛扫描 + 导出 .mtjob + RDK 预览渲染闭环校验
        rows_y, cfg_y = slice_raster_rows(
            img,
            origin_x_mm=15.0,
            origin_y_mm=15.0,
            width_mm=70.0,
            height_mm=20.0,
            line_interval_mm=0.5,
            preserve_native_res=False,
            scan_axis="y",
            island_mode=True,
            island_gap_mm=6.0,
        )
        self.assertEqual(cfg_y["island_count"], 2)
        self.assertEqual(cfg_y["scan_axis"], "y")

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "island_demo.mtjob"
            meta, val = export_mtjob_file(
                out,
                name="island_two_blocks",
                layers=[],
                material_name="3mm 椴木板",
                region_polygon=[[10, 10], [100, 10], [100, 50], [10, 50]],
                raster_rows=rows_isl,
                raster_cfg=cfg_isl,
            )
            self.assertTrue(val.ok, f"孤岛光栅 .mtjob 校验失败: {val.summary}")
            self.assertEqual(meta["total_raster_rows"], 80)
            png_bytes = mt_job.read_mtjob_preview(out)
            self.assertTrue(png_bytes.startswith(b"\x89PNG"), "RDK .mtjob 预览图必须成功渲染")

    def test_2_cross_hatch_exact_45_deg_tiers_and_min_seg(self):
        """验收 2（3B）：45° 艺术排线所有段严格 ±45°（误差 < 1°），浅灰单向稀疏、纯黑四级交叉、无碎段。"""
        # 40×20 mm 图：左半 [0..20 mm] 浅灰（darkness ≈ 0.30 -> gray=178），右半 [20..40 mm] 纯黑（gray=0）
        arr = np.full((200, 400), 178, dtype=np.uint8)
        arr[:, 200:] = 0
        img = Image.fromarray(arr, mode="L")

        cfg = CrossHatchConfig(
            levels=4,
            base_spacing_mm=0.50,
            min_seg_mm=0.40,
            bridge_gap_mm=0.30,
            power_scale=0.70,
        )
        paths, stats = generate_cross_hatch_paths_with_stats(
            img,
            width_mm=40.0,
            height_mm=20.0,
            cfg=cfg,
            base_power_permille=400,
            speed_mm_s=50.0,
        )
        self.assertGreater(len(paths), 40)
        self.assertEqual(stats["recommended_power_permille"], 280)  # 400 * 0.70
        self.assertEqual(len(stats["tier_counts"]), 4)
        self.assertTrue(all(cnt > 0 for cnt in stats["tier_counts"]), f"纯黑区应触发全部 4 档排线: {stats['tier_counts']}")

        left_angles: set[int] = set()
        right_tiers: set[int] = set()
        for vp in paths:
            self.assertEqual(len(vp.points), 2)
            (x0, y0), (x1, y1) = vp.points
            dx, dy = x1 - x0, y1 - y0
            seg_len = math.hypot(dx, dy)
            # 剔除 < min_seg_mm 碎段
            self.assertGreaterEqual(seg_len, cfg.min_seg_mm * 0.90)
            # 斜率严格满足 |dx| == |dy|（±45°，角度偏差 < 1°）
            ang_deg = abs(math.degrees(math.atan2(abs(dy), abs(dx))))
            self.assertLess(abs(ang_deg - 45.0), 1.0, f"排线段角度 {ang_deg:.2f}° 偏离 45° 超过 1°")

            mx = 0.5 * (x0 + x1)
            tier = int(vp.meta["hatch_tier"])
            if mx < 18.0:
                # 严格位于左半浅灰区的段只应为第 1 档 45° 稀疏线
                left_angles.add(int(round(vp.meta["hatch_angle_deg"])))
                self.assertEqual(tier, 0, f"浅灰区不应出现深档排线 tier={tier}")
            elif mx > 22.0:
                right_tiers.add(tier)

        self.assertEqual(left_angles, {45}, "浅灰区应仅有单向 45° 稀疏线")
        self.assertEqual(right_tiers, {0, 1, 2, 3}, "纯黑区应同时包含 45°+135° 四级交叉排线")

    def test_3_hybrid_comic_mtjob_contains_both_raster_and_vector_and_validates(self):
        """验收 3（3C）：带黑框与灰影的合成插画生成混合 .mtjob，同时包含非空光栅与矢量且校验通过。"""
        mt_job = ensure_shared_mt_job()
        # 构造插画：白底 + 中灰渐变内部阴影 + 深黑粗外框与内部线条
        im = Image.new("L", (300, 300), 255)
        d = ImageDraw.Draw(im)
        d.rectangle([40, 40, 260, 260], fill=165, outline=10, width=10)
        d.ellipse([90, 90, 210, 210], fill=125, outline=5, width=8)

        # 3C-1: 光栅上色 + 矢量主墨线混合
        res = build_hybrid_comic_job(
            im,
            origin_x_mm=20.0,
            origin_y_mm=20.0,
            width_mm=50.0,
            height_mm=50.0,
            cfg=HybridComicConfig(
                outline_threshold=80,
                mask_outline_from_fill=True,
                outline_fade_factor=0.85,
                fill_mode="raster",
                raster_dither_mode="blue_noise",
                island_mode=True,
            ),
            line_interval_mm=0.25,
            power_permille=220,
            speed_mm_s=50.0,
            scan_axis="y",
        )
        self.assertGreater(len(res.outline_paths), 0, "应提取出非空矢量主墨线")
        self.assertGreater(len(res.raster_rows), 20, "应生成非空阴影上色光栅行")
        self.assertIsNotNone(res.fill_image)
        # 验证黑边区域在淡化底图中显著变浅（防双重过烧）
        orig_arr = np.asarray(im, dtype=np.float32)
        fill_arr = np.asarray(res.fill_image, dtype=np.float32)
        ink_pixels = orig_arr < 30
        self.assertGreater(float(fill_arr[ink_pixels].mean()), float(orig_arr[ink_pixels].mean()) + 150.0)

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "hybrid_comic.mtjob"
            outline_layer = SliceLayerSpec(
                layer_id="hybrid_outline",
                content_type="vector_engrave",
                paths=res.outline_paths,
                passes_override=1,
                z_step_override=0.0,
            )
            meta, val = export_mtjob_file(
                out,
                name="hybrid_comic_demo",
                layers=[outline_layer],
                material_name="3mm 椴木板",
                region_polygon=[[10, 10], [100, 10], [100, 100], [10, 100]],
                raster_rows=res.raster_rows,
                raster_cfg=res.raster_cfg,
            )
            self.assertTrue(val.ok, f"混合模式 .mtjob 校验失败: {val.summary}")
            self.assertGreater(meta["total_raster_rows"], 0)
            self.assertGreater(meta["total_segments"], 0)
            loaded_meta = mt_job.read_mtjob_meta(out, verify_sha256=True)
            self.assertEqual(loaded_meta["total_raster_rows"], meta["total_raster_rows"])
            self.assertEqual(loaded_meta["total_segments"], meta["total_segments"])
            png_bytes = mt_job.read_mtjob_preview(out)
            self.assertTrue(png_bytes.startswith(b"\x89PNG"))

        # 3C-2: 纯矢量分支（矢量主墨线 + 45° 艺术排线上色）
        res_v = build_hybrid_comic_job(
            im,
            origin_x_mm=20.0,
            origin_y_mm=20.0,
            width_mm=50.0,
            height_mm=50.0,
            cfg=HybridComicConfig(outline_threshold=80, fill_mode="cross_hatch"),
            power_permille=250,
            speed_mm_s=50.0,
        )
        self.assertGreater(len(res_v.outline_paths), 0)
        self.assertGreater(len(res_v.fill_paths), 10)
        self.assertEqual(len(res_v.raster_rows), 0)

    def test_4_headless_ui_island_toggle_and_artistic_dialogs(self):
        """离屏 Qt GUI 验收：主界面孤岛勾选联动、45° 排线弹窗与先勾线后上色弹窗。"""
        from PySide6.QtWidgets import QApplication
        from pc_client.ui.artistic_fill_dialog import CrossHatchDialog, HybridComicDialog
        from pc_client.ui.main_window import PcMainWindow

        app = QApplication.instance() or QApplication([])

        # 构造带左右分离色块的位图
        arr = np.full((60, 180), 255, dtype=np.uint8)
        arr[10:50, 10:50] = 30
        arr[10:50, 130:170] = 100
        img = Image.fromarray(arr, mode="L")

        # 1. 验证 CrossHatchDialog
        hdlg = CrossHatchDialog(img, width_mm=60.0, height_mm=20.0, base_power_permille=300)
        try:
            app.processEvents()
            st = hdlg.run_hatch_now()
            self.assertGreater(st["path_count"], 10)
            self.assertEqual(st["recommended_power_permille"], 210)
        finally:
            hdlg.close()

        # 2. 验证 HybridComicDialog（光栅上色 + 45° 排线切换）
        im_comic = Image.new("L", (160, 160), 255)
        d = ImageDraw.Draw(im_comic)
        d.rectangle([25, 25, 135, 135], fill=150, outline=15, width=8)
        cdlg = HybridComicDialog(im_comic, width_mm=40.0, height_mm=40.0)
        try:
            app.processEvents()
            st_r = cdlg.run_preview_now()
            self.assertEqual(st_r["fill_mode"], "raster")
            self.assertGreater(st_r["outline_paths"], 0)
            self.assertIsNotNone(cdlg.result_fill_image)

            cdlg.fill_mode_combo.setCurrentIndex(1)  # cross_hatch
            st_h = cdlg.run_preview_now()
            self.assertEqual(st_h["fill_mode"], "cross_hatch")
            self.assertGreater(st_h["fill_paths"], 5)
        finally:
            cdlg.close()

        # 3. 验证主窗口孤岛扫描勾选框与工具栏新按钮启用状态
        win = PcMainWindow(host="127.0.0.1", port=8090)
        try:
            win.canvas.add_raster_image(img, width_mm=90.0, name="two_islands.png", x_mm=20.0, y_mm=20.0)
            app.processEvents()
            self.assertTrue(win.cross_hatch_btn.isEnabled())
            self.assertTrue(win.hybrid_comic_btn.isEnabled())
            self.assertFalse(win.island_mode_chk.isChecked())
            self.assertFalse(win.island_gap_spin.isEnabled())

            win.island_mode_chk.setChecked(True)
            win.line_interval_spin.setValue(0.50)
            win.preserve_native_res_chk.setChecked(False)
            app.processEvents()
            self.assertTrue(win.island_gap_spin.isEnabled())
            rows, rcfg = win._build_current_raster()
            self.assertTrue(rcfg["island_mode"])
            self.assertEqual(rcfg["island_count"], 2)
            self.assertGreater(len(rows), 20)

            # 4. 验证主窗口混合排版（阴影底图 + hybrid_outline 矢量层自动组合）端到端导出合法 .mtjob
            win.canvas.clear_all_objects()
            comic_obj = win.canvas.add_raster_image(im_comic, width_mm=40.0, name="comic.png", x_mm=20.0, y_mm=20.0)
            cdlg2 = HybridComicDialog(im_comic, width_mm=40.0, height_mm=40.0)
            try:
                cdlg2.run_preview_now()
                win.canvas.update_raster_object_image(comic_obj, cdlg2.result_fill_image, 40.0, 40.0)
                comic_obj.raster_params.island_mode = True
                win.canvas.add_aligned_vector_paths(
                    cdlg2.result_outline_paths,
                    comic_obj,
                    name="comic_主墨线",
                    replace_ref=False,
                    process_type="vector_engrave",
                    auto_group=True,
                )
                app.processEvents()
                h_rows, h_cfg = win._build_current_raster()
                h_layers = win._build_current_layers()
                self.assertEqual(len(h_layers), 1)
                self.assertEqual(h_layers[0].content_type, "vector_engrave")
                with tempfile.TemporaryDirectory() as tmp:
                    out = Path(tmp) / "ui_hybrid.mtjob"
                    meta, val = export_mtjob_file(
                        out,
                        name="ui_hybrid",
                        layers=h_layers,
                        material_name=win.mat_combo.currentText(),
                        region_polygon=[[10, 10], [100, 10], [100, 100], [10, 100]],
                        raster_rows=h_rows,
                        raster_cfg=h_cfg,
                    )
                    self.assertTrue(val.ok, f"UI 混合导出校验失败: {val.summary}")
                    self.assertGreater(meta["total_raster_rows"], 0)
                    self.assertGreater(meta["total_segments"], 0)
            finally:
                cdlg2.close()
        finally:
            win.close()
            app.processEvents()

    def test_5_hybrid_preserves_solid_dark_hair_and_tracks_main_window_power(self):
        """验收 5：大面积实心黑发/暗部不被淡化漂白，且 45° 排线上色层不再焊死旧功率、实时跟随主界面调参。"""
        from PySide6.QtWidgets import QApplication
        from pc_client.slicer import build_faded_fill_image
        from pc_client.ui.artistic_fill_dialog import HybridComicDialog
        from pc_client.ui.main_window import PcMainWindow

        app = QApplication.instance() or QApplication([])
        mt_job = ensure_shared_mt_job()

        # 构造模拟动漫黑发人物图（300×300）：细黑框 (6 px) + 大面积实心黑发块 (90×90 px, gray=20)
        im = Image.new("L", (300, 300), 255)
        d = ImageDraw.Draw(im)
        d.rectangle([20, 20, 280, 280], outline=15, width=6)
        d.rectangle([90, 80, 210, 200], fill=20)

        faded = build_faded_fill_image(im, outline_threshold=95, dilate_px=1, fade_factor=0.85)
        f_arr = np.asarray(faded, dtype=np.float32)
        # 细黑边框（上边 y=22, x=50..250）应被显著淡化（>180）防重烧
        self.assertGreater(float(f_arr[22, 50:250].mean()), 180.0, "细黑墨线必须被淡化防双烧")
        # 实心黑发中心（y=110..170, x=120..180）必须完整保留深黑（<40）给上色层
        self.assertLess(float(f_arr[110:170, 120:180].mean()), 40.0, "大面积实心黑发/阴影绝不可被漂白")

        # 模拟实机复现流程：弹窗打开时给较低参考功率 200‰ -> 生成自动组合的 45° 排线 + 主墨线层 ->
        # 分对象在右侧各自独立设定功率与速度（排线 640‰ / 30 mm/s，主墨线 800‰ / 30 mm/s），绝不能焊死在 140‰!
        win = PcMainWindow(host="127.0.0.1", port=8090)
        try:
            ref = win.canvas.add_raster_image(im, width_mm=50.0, name="anime_hair", x_mm=20.0, y_mm=20.0)
            dlg = HybridComicDialog(im, 50.0, 50.0, base_power_permille=200, speed_mm_s=40.0)
            try:
                dlg.fill_mode_combo.setCurrentIndex(1)  # cross_hatch
                dlg.hatch_pwr_spin.setValue(80)
                dlg.run_preview_now()
                self.assertGreater(len(dlg.result_fill_paths), 40, "保留实心黑发后 45° 排线应生成充沛上色段")
                # 按主窗口确认逻辑添加到画布（双层独立 + 清除写死功率 + 自动组合）
                fill_obj = win.canvas.add_aligned_vector_paths(
                    dlg.result_fill_paths,
                    ref,
                    name="anime_45°上色排线",
                    replace_ref=True,
                    process_type="vector_engrave",
                    power_scale=dlg.hatch_power_scale(),
                    clear_per_path_overrides=True,
                    group_id="grp_anime",
                    group_name="anime_hair",
                )
                outline_obj = win.canvas.add_aligned_vector_paths(
                    dlg.result_outline_paths,
                    ref,
                    name="anime_主墨线层",
                    replace_ref=False,
                    process_type="vector_engrave",
                    power_scale=1.0,
                    clear_per_path_overrides=True,
                    group_id="grp_anime",
                    group_name="anime_hair",
                )
            finally:
                dlg.close()

            # 用户展开组合分别选中主墨线与 45° 排线独立调参（主墨线 800‰ / 30 mm/s，排线 640‰ / 30 mm/s）
            win.canvas.select_object(outline_obj.obj_id)
            app.processEvents()
            win.obj_pwr_spin.setValue(800)
            win.obj_spd_spin.setValue(30.0)
            win.canvas.select_object(fill_obj.obj_id)
            app.processEvents()
            win.obj_pwr_spin.setValue(640)
            win.obj_spd_spin.setValue(30.0)
            app.processEvents()
            with tempfile.TemporaryDirectory() as tmp:
                pkg = Path(tmp) / "hybrid_repower.mtjob"
                meta, val = export_mtjob_file(
                    pkg,
                    name="hybrid_repower",
                    layers=win._build_current_layers(),
                    material_name="3mm 椴木板",
                    region_polygon=[[10, 10], [100, 10], [100, 100], [10, 100]],
                )
                self.assertTrue(val.ok, val.summary)
                segs = [s for _, s in mt_job.iter_mtjob_segments(pkg) if s.laser_permille > 0]
                pwrs = {s.laser_permille for s in segs}
                feeds = {s.feed_um_s for s in segs}
                self.assertIn(800, pwrs, f"主墨线功率应独立设为 800‰，实际 {pwrs}")
                self.assertIn(640, pwrs, f"45° 上色排线功率应独立设为 640‰（不再死锁 140‰），实际 {pwrs}")
                self.assertNotIn(140, pwrs)
                self.assertEqual(feeds, {30000}, f"两层速度应同步响应为 30 mm/s，实际 {feeds}")
        finally:
            win.close()
            app.processEvents()

    def test_6_ultra_dense_45_deg_cross_hatch_spacing_and_dialog_ranges(self):
        """验收 6：45° 排线支持下探至 0.08 mm 极细线距，默认 0.30 mm / 混合 0.35 mm，弹窗范围同步放宽。"""
        from PySide6.QtWidgets import QApplication
        from pc_client.ui.artistic_fill_dialog import CrossHatchDialog, HybridComicDialog

        app = QApplication.instance() or QApplication([])

        # 1. 默认配置与 0.08..0.10 mm 超密排线生效校验
        self.assertAlmostEqual(CrossHatchConfig().base_spacing_mm, 0.30, places=3)
        arr = np.full((120, 120), 40, dtype=np.uint8)
        img = Image.fromarray(arr, mode="L")
        paths_default, _ = generate_cross_hatch_paths_with_stats(
            img, width_mm=20.0, height_mm=20.0, cfg=CrossHatchConfig(base_spacing_mm=0.30)
        )
        paths_dense, _ = generate_cross_hatch_paths_with_stats(
            img, width_mm=20.0, height_mm=20.0, cfg=CrossHatchConfig(base_spacing_mm=0.10)
        )
        paths_min, _ = generate_cross_hatch_paths_with_stats(
            img, width_mm=20.0, height_mm=20.0, cfg=CrossHatchConfig(base_spacing_mm=0.08)
        )
        self.assertGreater(len(paths_dense), int(len(paths_default) * 2.5), "0.10 mm 线距应显著密于 0.30 mm")
        self.assertGreater(len(paths_min), len(paths_dense), "0.08 mm 线距应密于 0.10 mm（不再被 0.15 mm 截断）")

        # 2. 对话框下限、步进与默认值校验
        hdlg = CrossHatchDialog(img, width_mm=20.0, height_mm=20.0)
        try:
            self.assertAlmostEqual(hdlg.spacing_spin.minimum(), 0.08, places=3)
            self.assertAlmostEqual(hdlg.spacing_spin.singleStep(), 0.02, places=3)
            self.assertAlmostEqual(hdlg.spacing_spin.value(), 0.30, places=3)
        finally:
            hdlg.close()

        cdlg = HybridComicDialog(img, width_mm=20.0, height_mm=20.0)
        try:
            self.assertAlmostEqual(cdlg.hatch_sp_spin.minimum(), 0.08, places=3)
            self.assertAlmostEqual(cdlg.hatch_sp_spin.singleStep(), 0.02, places=3)
            self.assertAlmostEqual(cdlg.hatch_sp_spin.value(), 0.35, places=3)
        finally:
            cdlg.close()


if __name__ == "__main__":
    unittest.main()
