"""对象组合（Group）、同图自动组合整体联动与「排版与工艺」分对象独立打印参数单元测试。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PIL import Image, ImageDraw
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path(__file__).resolve().parents[2]
RDK_DIR = REPO_ROOT / "rdk_x5"
for p in (str(REPO_ROOT), str(RDK_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mt_laser_device import mt_job
from pc_client.net import LanClient
from pc_client.slicer import export_mtjob_file
from pc_client.ui.artistic_fill_dialog import HybridComicDialog
from pc_client.ui.canvas import SCENE_SCALE
from pc_client.ui.main_window import PcMainWindow


def _mm_to_view_pt(canvas, x_mm: float, y_mm: float) -> QPointF:
    vp = canvas.mapFromScene(QPointF(x_mm * SCENE_SCALE, y_mm * SCENE_SCALE))
    return QPointF(float(vp.x()), float(vp.y()))


def _mouse_drag(canvas, p0_mm: tuple[float, float], p1_mm: tuple[float, float]) -> None:
    v0 = _mm_to_view_pt(canvas, p0_mm[0], p0_mm[1])
    vm = _mm_to_view_pt(canvas, 0.5 * (p0_mm[0] + p1_mm[0]), 0.5 * (p0_mm[1] + p1_mm[1]))
    v1 = _mm_to_view_pt(canvas, p1_mm[0], p1_mm[1])
    canvas.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, v0, v0, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
    canvas.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, vm, vm, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
    canvas.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, v1, v1, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
    canvas.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, v1, v1, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))


class GroupingAndPerObjectParamsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def _make_window(self, root: Path) -> PcMainWindow:
        client = LanClient(host="127.0.0.1", port=8090, config_path=root / "cfg.json")
        win = PcMainWindow(host="127.0.0.1", port=8090, client=client)
        win.resize(1380, 840)
        win.show()
        self._app.processEvents()
        return win

    def test_1_manual_group_sync_drag_scale_rotate_duplicate_ungroup_and_undo(self):
        """验收 1：不同打印方式对象手动组合、整体拖动/缩放/旋转像素级同步、复制、解散与 Undo/Redo。"""
        with tempfile.TemporaryDirectory() as tmp:
            win = self._make_window(Path(tmp))
            try:
                # 1. 创建 3 个不同打印方式的对象：位图 + 线条雕刻圆 + 贯穿切割外框
                bmp = Image.fromarray(np.full((40, 40), 70, dtype=np.uint8), mode="L")
                o_ras = win.canvas.add_raster_image(bmp, width_mm=30.0, name="底图", x_mm=30.0, y_mm=30.0)
                o_vec = win.canvas.add_basic_shape(
                    "ellipse", width_mm=16.0, height_mm=16.0, center_mm=(45.0, 45.0), content_type="vector_engrave"
                )
                o_cut = win.canvas.add_basic_shape(
                    "round_rect", width_mm=40.0, height_mm=40.0, center_mm=(45.0, 45.0), content_type="through_cut"
                )
                self._app.processEvents()

                # 组合三者为一个整体
                gid = win.canvas.group_objects([o_ras.obj_id, o_vec.obj_id, o_cut.obj_id], name="徽章组合")
                self.assertIsNotNone(gid)
                self._app.processEvents()

                # 树中顶层应只有一个组合父节点，展开含 3 个子层，右侧自动切到「组合整体」页 (index=1)
                self.assertEqual(win.object_tree.topLevelItemCount(), 1)
                self.assertEqual(win.object_tree.topLevelItem(0).childCount(), 3)
                self.assertEqual(win.obj_param_stack.currentIndex(), 1)

                # 记录初始相对偏移，在画布左键拖拽移动 (+25, +15) mm -> 3 个对象严格同步平移
                init_pos = {o.obj_id: (o.x_mm, o.y_mm) for o in (o_ras, o_vec, o_cut)}
                _mouse_drag(win.canvas, (45.0, 45.0), (70.0, 60.0))
                self._app.processEvents()
                dx_ras = o_ras.x_mm - init_pos[o_ras.obj_id][0]
                dy_ras = o_ras.y_mm - init_pos[o_ras.obj_id][1]
                self.assertGreater(dx_ras, 15.0, "画布拖动应使组合整体移动")
                for o in (o_vec, o_cut):
                    self.assertAlmostEqual(o.x_mm - init_pos[o.obj_id][0], dx_ras, delta=0.08)
                    self.assertAlmostEqual(o.y_mm - init_pos[o.obj_id][1], dy_ras, delta=0.08)

                # 整体缩放宽度 1.5 倍（40 -> 60 mm）-> 3 个对象尺寸同步放大 1.5 倍且中心仍完全重合
                win.canvas.set_selected_geometry(width_mm=60.0)
                self._app.processEvents()
                w_cut, h_cut = o_cut.effective_size_mm()
                w_ras, _ = o_ras.effective_size_mm()
                w_vec, _ = o_vec.effective_size_mm()
                self.assertAlmostEqual(w_cut, 60.0, delta=0.3)
                self.assertAlmostEqual(h_cut, 60.0, delta=0.3)
                self.assertAlmostEqual(w_ras, 45.0, delta=0.3)
                self.assertAlmostEqual(w_vec, 24.0, delta=0.3)
                # 中心完全重合
                b_cut, b_ras, b_vec = o_cut.bounds_mm(), o_ras.bounds_mm(), o_vec.bounds_mm()
                self.assertAlmostEqual(0.5 * (b_cut[0] + b_cut[2]), 0.5 * (b_ras[0] + b_ras[2]), delta=0.2)
                self.assertAlmostEqual(0.5 * (b_cut[0] + b_cut[2]), 0.5 * (b_vec[0] + b_vec[2]), delta=0.2)

                # 整体旋转 30° -> 所有成员同步旋转 30° 且中心保持重合
                win.canvas.set_selected_geometry(rotation_deg=30.0)
                self._app.processEvents()
                for o in (o_ras, o_vec, o_cut):
                    self.assertAlmostEqual(o.rotation_deg, 30.0, delta=0.2)
                b_cut2, b_ras2 = o_cut.bounds_mm(), o_ras.bounds_mm()
                self.assertAlmostEqual(0.5 * (b_cut2[0] + b_cut2[2]), 0.5 * (b_ras2[0] + b_ras2[2]), delta=0.3)

                # 复制整组 -> 应产生新 group_id 且对象总数翻倍为 6（2 组）
                dup_first = win.canvas.duplicate_selected_object()
                self.assertIsNotNone(dup_first)
                self.assertEqual(len(win.canvas.objects), 6)
                self.assertIsNotNone(dup_first.group_id)
                self.assertNotEqual(dup_first.group_id, gid)
                self.assertEqual(len(win.canvas.get_group_members(dup_first.group_id)), 3)

                # 撤销复制 -> 回到 3 个对象；解散组合 -> 恢复 3 个独立顶层对象
                self.assertTrue(win.canvas.undo())
                self.assertEqual(len(win.canvas.objects), 3)
                self.assertTrue(win.canvas.ungroup_objects(gid))
                self._app.processEvents()
                self.assertEqual(win.object_tree.topLevelItemCount(), 3)
                self.assertTrue(all(o.group_id is None for o in win.canvas.objects))
                # 撤销解散 -> 自动恢复组合
                self.assertTrue(win.canvas.undo())
                self._app.processEvents()
                self.assertEqual(win.object_tree.topLevelItemCount(), 1)
            finally:
                win.close()
                self._app.processEvents()

    def test_2_same_image_hybrid_auto_group_and_per_sublayer_independent_params(self):
        """验收 2：同一张图「先勾线后上色」自动组合为单一整体，整体拖动对齐，组内底图与主墨线独立调参导出 .mtjob。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win = self._make_window(root)
            try:
                win.canvas.set_region_polygon([[10, 10], [220, 10], [220, 160], [10, 160]])
                im = Image.new("L", (200, 200), 255)
                d = ImageDraw.Draw(im)
                d.rectangle([25, 25, 175, 175], fill=140, outline=15, width=8)
                d.rectangle([70, 70, 130, 130], fill=20)

                ref = win.canvas.add_raster_image(im, width_mm=44.0, name="小鱼娘", x_mm=20.0, y_mm=20.0)
                dlg = HybridComicDialog(im, 44.0, 44.0)
                try:
                    dlg.run_preview_now()
                    win.canvas.update_raster_object_image(ref, dlg.result_fill_image, 44.0, 44.0, new_name="小鱼娘_阴影底图")
                    ref.raster_params.island_mode = True
                    outline_obj = win.canvas.add_aligned_vector_paths(
                        dlg.result_outline_paths,
                        ref,
                        name="小鱼娘_主墨线层",
                        replace_ref=False,
                        process_type="vector_engrave",
                        clear_per_path_overrides=True,
                        auto_group=True,
                        group_name="小鱼娘",
                        select_group=True,
                    )
                finally:
                    dlg.close()
                self._app.processEvents()

                self.assertIsNotNone(outline_obj)
                self.assertIsNotNone(ref.group_id)
                self.assertEqual(ref.group_id, outline_obj.group_id, "同图阴影底图与主墨线层必须自动归为同一组合")
                self.assertEqual(win.obj_param_stack.currentIndex(), 1, "组合生成后默认展示组合整体概览页")

                # 整体移动整个组合到 (80, 50)，验证底图与主墨线始终严丝合缝
                dx_before = outline_obj.x_mm - ref.x_mm
                dy_before = outline_obj.y_mm - ref.y_mm
                win.canvas.set_selected_geometry(x_mm=80.0, y_mm=50.0)
                self._app.processEvents()
                self.assertAlmostEqual(outline_obj.x_mm - ref.x_mm, dx_before, delta=0.05)
                self.assertAlmostEqual(outline_obj.y_mm - ref.y_mm, dy_before, delta=0.05)

                # 点击底图子层 -> 切至位图参数页 (index=2)，独立设置蓝噪声 + 420‰ + 45 mm/s + 孤岛开启
                win.canvas.select_object(ref.obj_id)
                self._app.processEvents()
                self.assertEqual(win.obj_param_stack.currentIndex(), 2)
                self.assertTrue(win.ras_group_bar.isVisibleTo(win))
                win.raster_pwr_spin.setValue(420)
                win.raster_spd_spin.setValue(45.0)
                win.raster_mode_combo.setCurrentIndex(win.raster_mode_combo.findData("blue_noise"))
                self._app.processEvents()

                # 点击主墨线子层 -> 切至矢量参数页 (index=3)，独立设置 720‰ + 28 mm/s + 2 遍
                win.canvas.select_object(outline_obj.obj_id)
                self._app.processEvents()
                self.assertEqual(win.obj_param_stack.currentIndex(), 3)
                self.assertTrue(win.vec_group_bar.isVisibleTo(win))
                win.obj_pwr_spin.setValue(720)
                win.obj_spd_spin.setValue(28.0)
                win.obj_passes_spin.setValue(2)
                self._app.processEvents()

                # 导出混合 .mtjob，验证两层各自独立参数全部精确落盘
                pkg = root / "grouped_hybrid.mtjob"
                r_rows, r_cfg = win._build_current_raster()
                v_layers = win._build_current_layers()
                meta, val = export_mtjob_file(
                    pkg,
                    name="grouped_hybrid",
                    layers=v_layers,
                    material_name=win.mat_combo.currentText(),
                    region_polygon=win.canvas.region_polygon,
                    raster_rows=r_rows,
                    raster_cfg=r_cfg,
                )
                self.assertTrue(val.ok, val.summary)
                self.assertEqual(r_cfg["max_permille"], 420)
                self.assertEqual(r_cfg["dither_mode"], "blue_noise")
                self.assertTrue(r_cfg["island_mode"])
                segs = [s for _, s in mt_job.iter_mtjob_segments(pkg) if s.laser_permille > 0]
                self.assertTrue(segs)
                self.assertEqual({s.laser_permille for s in segs}, {720})
                self.assertEqual({s.feed_um_s for s in segs}, {28000})
                self.assertEqual(meta["passes"], 2)
            finally:
                win.close()
                self._app.processEvents()

    def test_3_multi_raster_objects_independent_params_and_ui_isolation(self):
        """验收 3：两张位图分别设置独立光栅功率与加网模式，切选回显互不串扰，单份 .mtjob 精确差异化输出。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win = self._make_window(root)
            try:
                win.canvas.set_region_polygon([[10, 10], [220, 10], [220, 160], [10, 160]])
                img_a = Image.fromarray(np.full((40, 40), 20, dtype=np.uint8), mode="L")
                img_b = Image.fromarray(np.full((40, 40), 20, dtype=np.uint8), mode="L")
                oa = win.canvas.add_raster_image(img_a, width_mm=24.0, name="浅雕图A", x_mm=20.0, y_mm=25.0)
                ob = win.canvas.add_raster_image(img_b, width_mm=24.0, name="深雕图B", x_mm=65.0, y_mm=25.0)
                self._app.processEvents()

                # 图 A：256 级灰度 · 300‰ · 40 mm/s · 行距 0.25 mm
                win.canvas.select_object(oa.obj_id)
                self._app.processEvents()
                win.raster_pwr_spin.setValue(300)
                win.raster_spd_spin.setValue(40.0)
                win.line_interval_spin.setValue(0.25)
                win.raster_mode_combo.setCurrentIndex(win.raster_mode_combo.findData("grayscale_256"))

                # 图 B：蓝噪声 FM · 600‰ · 40 mm/s · 行距 0.20 mm
                win.canvas.select_object(ob.obj_id)
                self._app.processEvents()
                win.raster_pwr_spin.setValue(600)
                win.raster_spd_spin.setValue(40.0)
                win.line_interval_spin.setValue(0.20)
                win.raster_mode_combo.setCurrentIndex(win.raster_mode_combo.findData("blue_noise"))
                self._app.processEvents()

                # 切回图 A，验证 UI 精准回显图 A 参数而未被图 B 污染
                win.canvas.select_object(oa.obj_id)
                self._app.processEvents()
                self.assertEqual(win.raster_pwr_spin.value(), 300)
                self.assertAlmostEqual(win.line_interval_spin.value(), 0.25, places=2)
                self.assertEqual(win.raster_mode_combo.currentData(), "grayscale_256")

                # 导出单份 .mtjob：基准上限 600‰，图 A 行按 300/600=50% 缩放，图 B 保持满强
                rows, cfg = win._build_current_raster()
                self.assertTrue(cfg.get("multi_param"))
                self.assertEqual(cfg["max_permille"], 600)
                rows_a = [r for r in rows if r.x0_mm < 50.0]
                rows_b = [r for r in rows if r.x0_mm >= 60.0]
                self.assertTrue(rows_a and rows_b)
                mean_a = sum(r.pixel_level_255(r.npix // 2) for r in rows_a) / len(rows_a)
                mean_b = sum(r.pixel_level_255(r.npix // 2) for r in rows_b) / len(rows_b)
                self.assertLess(mean_a, 145.0, f"300‰ 图 A 映射灰度应约为 50% (<145)，实际 {mean_a:.1f}")
                self.assertGreater(mean_b, 200.0, f"600‰ 图 B 应保持高强度 (>200)，实际 {mean_b:.1f}")

                pkg = root / "multi_raster.mtjob"
                meta, val = export_mtjob_file(
                    pkg,
                    name="multi_raster",
                    layers=[],
                    material_name=win.mat_combo.currentText(),
                    region_polygon=win.canvas.region_polygon,
                    raster_rows=rows,
                    raster_cfg=cfg,
                )
                self.assertTrue(val.ok, val.summary)
                self.assertGreater(meta["total_raster_rows"], 100)
            finally:
                win.close()
                self._app.processEvents()

    def test_4_no_unified_params_no_power_multiplier_and_no_material_power_cap(self):
        """验收 4：全局区仅保留材料建议与定料高，已删功率倍率且取消材料功率上限限制，对象独立功率原样生效。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win = self._make_window(root)
            try:
                # 1. 确认旧统一全局参数控件、全局功率倍率与材料上限徽标均已彻底移除
                for removed in (
                    "content_combo",
                    "pwr_spin",
                    "spd_spin",
                    "passes_spin",
                    "z_step_spin",
                    "global_power_scale_spin",
                    "mat_pcap_badge",
                ):
                    self.assertFalse(hasattr(win, removed), f"旧控件 {removed} 应已移除")
                self.assertTrue(hasattr(win, "mat_combo"))
                self.assertIs(win.z_mode_combo.parentWidget(), win.global_box)
                self.assertIs(win.thick_spin.parentWidget(), win.global_box)
                # 自动接触测高已取消，默认按板厚推算且支持 0..56.0 mm 实时推算焦面
                z_modes = [win.z_mode_combo.itemData(i) for i in range(win.z_mode_combo.count())]
                self.assertEqual(z_modes, ["manual_thickness", "manual_direct"])
                self.assertEqual(win.z_mode_combo.currentData(), "manual_thickness")
                self.assertAlmostEqual(win.thick_spin.maximum(), 56.0, places=1)
                self.assertAlmostEqual(win.device_panel.goto_z_spin.minimum(), -56.0, places=1)
                self.assertFalse(hasattr(win.device_panel, "auto_probe_btn"))
                self.assertTrue(hasattr(win.device_panel, "set_bed_btn"))
                self.assertFalse(hasattr(win.camera_panel, "auto_probe_btn"))
                self.assertTrue(hasattr(win.camera_panel, "set_bed_btn"))
                # 物理空台板固定为 -56.0 mm，即使远端带有历史旧 z_bed_mm=-51.6 也必须从 -56.0 起算
                win._on_ws_status({"calibration": {"height": {"mode": "manual_thickness", "z_bed_mm": -51.6, "focal_offset_mm": 0.0, "z_focus_mm": -48.6}}})
                win.thick_spin.setValue(4.0)
                self._app.processEvents()
                self.assertIn("-52.00 mm", win.z_focus_preview_lbl.text())
                win.thick_spin.setValue(0.5)
                self._app.processEvents()
                self.assertIn("-55.50 mm", win.z_focus_preview_lbl.text())

                win.canvas.set_region_polygon([[10, 10], [220, 10], [220, 160], [10, 160]])
                v1 = win.canvas.add_basic_shape("rect", width_mm=20.0, height_mm=20.0, center_mm=(40.0, 40.0), content_type="vector_engrave")
                v2 = win.canvas.add_basic_shape("rect", width_mm=20.0, height_mm=20.0, center_mm=(90.0, 40.0), content_type="through_cut")
                bmp = Image.fromarray(np.full((32, 32), 40, dtype=np.uint8), mode="L")
                r1 = win.canvas.add_raster_image(bmp, width_mm=24.0, name="测试位图", x_mm=130.0, y_mm=30.0)
                self._app.processEvents()

                # 切到「牛皮纸 / 卡纸」：材料仅提供建议功率，绝不截断用户独立设定的高功率 (0..1000‰)
                idx_kraft = win.mat_combo.findText("牛皮纸 / 卡纸")
                self.assertGreaterEqual(idx_kraft, 0)
                win.mat_combo.setCurrentIndex(idx_kraft)
                self._app.processEvents()

                win.canvas.select_object(v1.obj_id)
                self._app.processEvents()
                self.assertEqual(win.obj_pwr_spin.maximum(), 1000)
                win.obj_pwr_spin.setValue(780)
                win.obj_spd_spin.setValue(40.0)

                win.canvas.select_object(v2.obj_id)
                self._app.processEvents()
                self.assertEqual(win.obj_pwr_spin.maximum(), 1000)
                win.obj_pwr_spin.setValue(1000)
                win.obj_spd_spin.setValue(4.0)
                win.obj_passes_spin.setValue(3)

                win.canvas.select_object(r1.obj_id)
                self._app.processEvents()
                self.assertEqual(win.raster_pwr_spin.maximum(), 1000)
                win.raster_pwr_spin.setValue(860)
                self._app.processEvents()

                # 再次切换材料不会截断已自定义对象的功率
                win.mat_combo.setCurrentIndex(0)
                win.mat_combo.setCurrentIndex(idx_kraft)
                self._app.processEvents()
                self.assertEqual(v1.power_permille, 780)
                self.assertEqual(v2.power_permille, 1000)
                self.assertEqual(r1.raster_params.power_permille, 860)

                # 导出 .mtjob 校验：牛皮纸材料下实际激光功率严格等于各对象独立设定值
                pkg = root / "no_cap_per_obj.mtjob"
                r_rows, r_cfg = win._build_current_raster()
                meta, val = export_mtjob_file(
                    pkg,
                    name="no_cap_per_obj",
                    layers=win._build_current_layers(),
                    material_name=win.mat_combo.currentText(),
                    region_polygon=win.canvas.region_polygon,
                    raster_rows=r_rows,
                    raster_cfg=r_cfg,
                )
                self.assertTrue(val.ok, val.summary)
                self.assertEqual(r_cfg["max_permille"], 860)
                segs = [s for _, s in mt_job.iter_mtjob_segments(pkg) if s.laser_permille > 0]
                self.assertEqual({s.laser_permille for s in segs}, {780, 1000})
                self.assertEqual(meta["passes"], 3)
            finally:
                win.close()
                self._app.processEvents()


if __name__ == "__main__":
    unittest.main()
