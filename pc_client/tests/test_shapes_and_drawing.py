"""PC 端基础图形绘制、手绘平滑抽稀、平板触控手势与混合线雕/切割切片单元测试。"""
from __future__ import annotations

import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PIL import Image
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QEventPoint, QMouseEvent, QPointingDevice, QTouchEvent
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path(__file__).resolve().parents[2]
RDK_DIR = REPO_ROOT / "rdk_x5"
for p in (str(REPO_ROOT), str(RDK_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mt_laser_device import mt_job
from pc_client.net import LanClient
from pc_client.slicer import (
    build_freehand_path,
    constrain_line_endpoint,
    constrain_square_box,
    export_mtjob_file,
    make_ellipse_path,
    make_line_path,
    make_polyline_path,
    make_rect_path,
    make_regular_polygon_path,
    make_star_path,
    point_to_polyline_distance_mm,
)
from pc_client.ui.canvas import SCENE_SCALE
from pc_client.ui.main_window import PcMainWindow


def _mm_to_view_pt(canvas, x_mm: float, y_mm: float) -> QPointF:
    vp = canvas.mapFromScene(QPointF(x_mm * SCENE_SCALE, y_mm * SCENE_SCALE))
    return QPointF(float(vp.x()), float(vp.y()))


def _mouse_drag(canvas, p0_mm: tuple[float, float], p1_mm: tuple[float, float], *, modifiers=Qt.NoModifier) -> None:
    v0 = _mm_to_view_pt(canvas, p0_mm[0], p0_mm[1])
    vm = _mm_to_view_pt(canvas, 0.5 * (p0_mm[0] + p1_mm[0]), 0.5 * (p0_mm[1] + p1_mm[1]))
    v1 = _mm_to_view_pt(canvas, p1_mm[0], p1_mm[1])
    canvas.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, v0, v0, Qt.LeftButton, Qt.LeftButton, modifiers))
    canvas.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, vm, vm, Qt.NoButton, Qt.LeftButton, modifiers))
    canvas.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, v1, v1, Qt.NoButton, Qt.LeftButton, modifiers))
    canvas.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, v1, v1, Qt.LeftButton, Qt.NoButton, modifiers))


def _mouse_stroke(canvas, pts_mm: list[tuple[float, float]]) -> None:
    v0 = _mm_to_view_pt(canvas, pts_mm[0][0], pts_mm[0][1])
    canvas.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, v0, v0, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
    for px, py in pts_mm[1:]:
        vp = _mm_to_view_pt(canvas, px, py)
        canvas.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, vp, vp, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
    v_last = _mm_to_view_pt(canvas, pts_mm[-1][0], pts_mm[-1][1])
    canvas.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, v_last, v_last, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))


def _mouse_click(canvas, pt_mm: tuple[float, float]) -> None:
    vp = _mm_to_view_pt(canvas, pt_mm[0], pt_mm[1])
    canvas.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, vp, vp, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
    canvas.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, vp, vp, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))


class ShapesAndDrawingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def test_1_basic_shape_generators_precision_and_constraints(self):
        """验收 1：基础图形几何精度（圆/圆角弦高 <= 0.05 mm）、闭合性与 Shift 约束。"""
        # 1. 直线 + 45° 吸附
        snapped = constrain_line_endpoint((10.0, 20.0), (50.0, 24.0))
        self.assertAlmostEqual(snapped[1], 20.0, places=3)
        line = make_line_path((10.0, 20.0), snapped, content_type="vector_engrave")
        self.assertFalse(line.closed)
        self.assertEqual(len(line.points), 2)

        # 2. 正方形约束 + 圆角矩形（圆角过大自动钳位，弦高 <= 0.05 mm）
        sq0, sq1 = constrain_square_box((10.0, 10.0), (50.0, 32.0))
        self.assertAlmostEqual(abs(sq1[0] - sq0[0]), abs(sq1[1] - sq0[1]), places=3)

        rect = make_rect_path((10.0, 10.0), (50.0, 40.0), corner_radius_mm=0.0, content_type="through_cut")
        self.assertTrue(rect.closed)
        self.assertEqual(len(rect.points), 5)
        self.assertEqual(rect.points[0], rect.points[-1])

        rrect = make_rect_path((10.0, 10.0), (50.0, 40.0), corner_radius_mm=6.0, content_type="through_cut")
        self.assertTrue(rrect.closed)
        self.assertGreater(len(rrect.points), 16)
        self.assertAlmostEqual(rrect.points[0][0], rrect.points[-1][0], places=4)
        self.assertAlmostEqual(rrect.points[0][1], rrect.points[-1][1], places=4)

        # 3. 圆形：任意弦中点到真实圆周距离必须 <= 0.05 mm
        circle = make_ellipse_path((20.0, 20.0), (60.0, 60.0), content_type="through_cut")
        self.assertTrue(circle.closed)
        self.assertGreaterEqual(len(circle.points), 24)
        max_err = 0.0
        for a, b in zip(circle.points, circle.points[1:]):
            mx, my = 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
            max_err = max(max_err, abs(math.hypot(mx - 40.0, my - 40.0) - 20.0))
        self.assertLessEqual(max_err, 0.05)

        # 4. 正多边形（三角形/六边形）、星形、折线
        tri = make_regular_polygon_path((0.0, 0.0), (30.0, 30.0), sides=3)
        self.assertTrue(tri.closed)
        self.assertEqual(len(tri.points), 4)
        hex_p = make_regular_polygon_path((0.0, 0.0), (30.0, 30.0), sides=6)
        self.assertEqual(len(hex_p.points), 7)
        star = make_star_path((0.0, 0.0), (40.0, 40.0), points_count=5)
        self.assertTrue(star.closed)
        self.assertEqual(len(star.points), 11)

        poly = make_polyline_path([(0, 0), (10, 0), (10, 10)], closed=True)
        self.assertIsNotNone(poly)
        self.assertTrue(poly.closed)
        self.assertEqual(poly.points[0], poly.points[-1])

        # 点到折线段距离验证
        self.assertAlmostEqual(point_to_polyline_distance_mm((5.0, 3.0), [(0.0, 0.0), (10.0, 0.0)]), 3.0, places=4)

    def test_2_freehand_smoothing_rdp_simplification_and_auto_close(self):
        """验收 2：手绘高频抖动采样点经重采样+平滑+RDP 抽稀后显著精简、无微段且支持自动闭合。"""
        # 1. 构造 160 点带高频手抖的 S 形手绘笔画
        raw_wave = [
            (
                10.0 + i * 0.4,
                40.0 + 10.0 * math.sin(i * 0.06) + 0.35 * math.sin(i * 1.9),
            )
            for i in range(160)
        ]
        vp = build_freehand_path(raw_wave, smooth_level=2, auto_close_mm=3.0)
        self.assertIsNotNone(vp)
        self.assertFalse(vp.closed)
        self.assertLess(len(vp.points), len(raw_wave) * 0.45, "RDP 抽稀后点数应显著减少以防止 STM32 微段颤抖")
        self.assertAlmostEqual(vp.points[0][0], raw_wave[0][0], delta=0.5)
        self.assertAlmostEqual(vp.points[-1][0], raw_wave[-1][0], delta=0.5)
        # 所有相邻段 >= 0.05 mm
        for a, b in zip(vp.points, vp.points[1:]):
            self.assertGreaterEqual(math.hypot(b[0] - a[0], b[1] - a[1]), 0.05)

        # 2. 近似闭合圆环手绘（首尾相距 ~1.8 mm）
        raw_loop = [
            (50.0 + 15.0 * math.cos(2.0 * math.pi * i / 70.0), 50.0 + 15.0 * math.sin(2.0 * math.pi * i / 70.0))
            for i in range(69)
        ]
        vp_closed = build_freehand_path(raw_loop, smooth_level=2, auto_close_mm=3.0)
        self.assertIsNotNone(vp_closed)
        self.assertTrue(vp_closed.closed)
        self.assertAlmostEqual(vp_closed.points[0][0], vp_closed.points[-1][0], places=4)
        self.assertAlmostEqual(vp_closed.points[0][1], vp_closed.points[-1][1], places=4)

        vp_open = build_freehand_path(raw_loop, smooth_level=2, auto_close_mm=0.0)
        self.assertIsNotNone(vp_open)
        self.assertFalse(vp_open.closed)

        # 3. 误触极短点迹过滤
        self.assertIsNone(build_freehand_path([(20.0, 20.0), (20.2, 20.1)], smooth_level=2))

    def test_3_canvas_interactive_drawing_freehand_eraser_undo_redo_and_nested_hit(self):
        """验收 3：画布交互式绘制基础图形、折线、连笔手绘、橡皮擦、撤销/重做与嵌套图形精准点选。"""
        with tempfile.TemporaryDirectory() as tmp:
            client = LanClient(host="127.0.0.1", port=8090, config_path=Path(tmp) / "cfg.json")
            win = PcMainWindow(host="127.0.0.1", port=8090, client=client)
            try:
                win.resize(1380, 840)
                win.show()
                self._app.processEvents()

                # 1. 画一个大外框圆角矩形（默认设为贯穿切割）
                cut_idx = win.draw_proc_combo.findData("through_cut")
                win.draw_proc_combo.setCurrentIndex(cut_idx)
                win.draw_radius_spin.setValue(5.0)
                win._select_draw_tool("round_rect")
                _mouse_drag(win.canvas, (20.0, 20.0), (100.0, 80.0))
                self._app.processEvents()
                self.assertEqual(len(win.canvas.objects), 1)
                frame_obj = win.canvas.objects[0]
                self.assertEqual(frame_obj.shape_kind, "round_rect")
                self.assertEqual(frame_obj.process_type, "through_cut")
                self.assertAlmostEqual(frame_obj.corner_radius_mm, 5.0, places=1)
                # 实时调整圆角半径
                win.obj_radius_spin.setValue(8.0)
                self._app.processEvents()
                self.assertAlmostEqual(frame_obj.corner_radius_mm, 8.0, places=1)

                # 2. 在大外框内部画一个小正圆（Shift 约束）
                win._select_draw_tool("ellipse")
                _mouse_drag(win.canvas, (30.0, 30.0), (42.0, 38.0), modifiers=Qt.ShiftModifier)
                self._app.processEvents()
                self.assertEqual(len(win.canvas.objects), 2)
                hole_obj = win.canvas.objects[1]
                hw, hh = hole_obj.effective_size_mm()
                self.assertAlmostEqual(hw, hh, delta=0.5, msg="按住 Shift 绘制椭圆应约束为正圆")

                # 3. 切到选择工具，点击大矩形内部的小圆 -> 必须精准选中小圆而不是外框大矩形
                win._select_draw_tool("select")
                hit = win.canvas._hit_test_object((36.0, 36.0))
                self.assertIsNotNone(hit)
                self.assertEqual(hit.obj_id, hole_obj.obj_id)

                # 4. 折线/多边形工具逐点点击 + 平板「闭合完成」按钮
                eng_idx = win.draw_proc_combo.findData("vector_engrave")
                win.draw_proc_combo.setCurrentIndex(eng_idx)
                win._select_draw_tool("polyline")
                _mouse_click(win.canvas, (120.0, 20.0))
                _mouse_click(win.canvas, (150.0, 20.0))
                _mouse_click(win.canvas, (135.0, 45.0))
                win.pl_finish_close_btn.click()
                self._app.processEvents()
                self.assertEqual(len(win.canvas.objects), 3)
                self.assertTrue(win.canvas.objects[-1].raw_paths[0].closed)

                # 5. 手绘笔连笔合图：连续画 2 笔归并入同一手绘草图，再用橡皮擦精确擦除第 1 笔
                win._select_draw_tool("freehand")
                win.fh_merge_chk.setChecked(True)
                stroke1 = [(50.0 + i * 1.5, 45.0 + 3.0 * math.sin(i * 0.35)) for i in range(20)]
                stroke2 = [(50.0 + i * 1.5, 62.0 + 2.5 * math.cos(i * 0.35)) for i in range(20)]
                _mouse_stroke(win.canvas, stroke1)
                _mouse_stroke(win.canvas, stroke2)
                self._app.processEvents()
                self.assertEqual(len(win.canvas.objects), 4)
                sketch = win.canvas.objects[-1]
                self.assertEqual(sketch.shape_kind, "sketch")
                self.assertEqual(len(sketch.raw_paths), 2, "连笔合图模式应将 2 笔合并为同一手绘草图")

                # 橡皮擦仅划过第 1 笔，应只擦除第 1 笔并保留第 2 笔
                win._select_draw_tool("eraser")
                _mouse_stroke(win.canvas, [(55.0, 44.0), (65.0, 46.0)])
                self._app.processEvents()
                self.assertEqual(len(sketch.raw_paths), 1)

                # 撤销应恢复被擦除的第 1 笔，重做应再次擦除
                self.assertTrue(win.undo_btn.isEnabled())
                win.undo_btn.click()
                self._app.processEvents()
                self.assertEqual(len(win.canvas.objects[-1].raw_paths), 2)
                self.assertTrue(win.redo_btn.isEnabled())
                win.redo_btn.click()
                self._app.processEvents()
                self.assertEqual(len(win.canvas.objects[-1].raw_paths), 1)

                # 撤销回 2 笔后测试「拆散笔画」
                win.undo_btn.click()
                self._app.processEvents()
                win.canvas.select_object(win.canvas.objects[-1].obj_id)
                win.obj_split_strokes_btn.click()
                self._app.processEvents()
                self.assertEqual(len(win.canvas.objects), 5)
            finally:
                win.close()
                self._app.processEvents()

    def test_4_tablet_touch_two_finger_pinch_pan_and_hand_pan_tool(self):
        """验收 4：平板抓手平移工具与双指触控捏合缩放/平移（绝不产生手绘误触笔画）。"""
        with tempfile.TemporaryDirectory() as tmp:
            client = LanClient(host="127.0.0.1", port=8090, config_path=Path(tmp) / "cfg.json")
            win = PcMainWindow(host="127.0.0.1", port=8090, client=client)
            try:
                win.resize(1280, 760)
                win.show()
                self._app.processEvents()

                obj = win.canvas.add_basic_shape("rect", width_mm=40.0, height_mm=30.0, center_mm=(80.0, 60.0))
                self.assertIsNotNone(obj)
                init_xy = (obj.x_mm, obj.y_mm)

                # 1. 放大后使用平板「抓手」工具左键/单指拖动画布平移，且对象坐标不变
                win.canvas.zoom_by(3.0)
                win._select_draw_tool("pan")
                hb0 = win.canvas.horizontalScrollBar().value()
                vb0 = win.canvas.verticalScrollBar().value()
                p_a = QPointF(240.0, 200.0)
                p_b = QPointF(170.0, 145.0)
                win.canvas.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, p_a, p_a, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
                win.canvas.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, p_b, p_b, Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
                win.canvas.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, p_b, p_b, Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
                self.assertNotEqual((win.canvas.horizontalScrollBar().value(), win.canvas.verticalScrollBar().value()), (hb0, vb0))
                self.assertEqual((obj.x_mm, obj.y_mm), init_xy)

                # 2. 在手绘笔模式下模拟双指捏合放大 + 双指平移，验证视图放大且不产生误触手绘对象
                win._select_draw_tool("freehand")
                count_before = len(win.canvas.objects)
                scale_before = win.canvas._view_scale()
                dev = QPointingDevice(
                    "test_touch",
                    1,
                    QPointingDevice.DeviceType.TouchScreen,
                    QPointingDevice.PointerType.Finger,
                    QPointingDevice.Capability.Position,
                    10,
                    0,
                )

                def _make_touch(etype, pos0: QPointF, pos1: QPointF, state):
                    ep0 = QEventPoint(0, state, pos0, pos0)
                    ep1 = QEventPoint(1, state, pos1, pos1)
                    return QTouchEvent(etype, dev, Qt.NoModifier, [ep0, ep1])

                ev_begin = _make_touch(QEvent.TouchBegin, QPointF(200.0, 200.0), QPointF(300.0, 200.0), QEventPoint.State.Pressed)
                ev_upd = _make_touch(QEvent.TouchUpdate, QPointF(180.0, 210.0), QPointF(320.0, 210.0), QEventPoint.State.Updated)
                ev_end = _make_touch(QEvent.TouchEnd, QPointF(180.0, 210.0), QPointF(320.0, 210.0), QEventPoint.State.Released)

                self.assertTrue(win.canvas.viewportEvent(ev_begin))
                self.assertTrue(win.canvas.viewportEvent(ev_upd))
                self.assertTrue(win.canvas.viewportEvent(ev_end))
                self.assertGreater(win.canvas._view_scale(), scale_before * 1.05, "双指张开应放大画布视图")
                self.assertEqual(len(win.canvas.objects), count_before, "双指缩放/平移不得在手绘模式下误增笔画")
            finally:
                win.close()
                self._app.processEvents()

    def test_5_mixed_process_engrave_cut_inner_hole_first_multipass_and_hybrid_raster_mtjob(self):
        """验收 5：混合任务（位图 + 手绘线雕 + 内孔小圆切割 + 外框圆角矩形切割）排序、多遍下沉与围栏校验。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = LanClient(host="127.0.0.1", port=8090, config_path=root / "cfg.json")
            win = PcMainWindow(host="127.0.0.1", port=8090, client=client)
            try:
                # 设定安全打印板围栏 [10..200, 10..150]
                win.canvas.set_region_polygon([[10, 10], [200, 10], [200, 150], [10, 150]])

                # 1. 导入位图（局部置于吊牌内部 [35..65, 35..60]）
                bmp = Image.fromarray(np.full((32, 32), 70, dtype=np.uint8), mode="L")
                win.canvas.add_raster_image(bmp, width_mm=24.0, name="logo", x_mm=38.0, y_mm=38.0)

                # 2. 添加手绘线雕（置于吊牌内部 [70..105, 50..65]，设为线条雕刻）
                win.canvas.set_draw_content_type("vector_engrave")
                win.canvas._commit_freehand_stroke([(72.0 + i * 1.5, 55.0 + 4.0 * math.sin(i * 0.4)) for i in range(20)])

                # 3. 先添加大外框圆角矩形（[25..125, 25..95]，贯穿切割），再添加其内部小挂绳圆孔（[30..38, 30..38]，贯穿切割）
                outer = win.canvas.add_basic_shape(
                    "round_rect",
                    width_mm=100.0,
                    height_mm=70.0,
                    center_mm=(75.0, 60.0),
                    content_type="through_cut",
                    corner_radius_mm=6.0,
                )
                hole = win.canvas.add_basic_shape(
                    "ellipse",
                    width_mm=8.0,
                    height_mm=8.0,
                    center_mm=(34.0, 34.0),
                    content_type="through_cut",
                )
                self.assertIsNotNone(outer)
                self.assertIsNotNone(hole)
                self._app.processEvents()
                self.assertTrue(win.canvas.last_validation.ok)

                # 4. 导出混合 .mtjob，验证：①含原生光栅 + 矢量；②线雕早于切割；③内孔圆早于外框矩形！
                pkg = root / "tag_mixed.mtjob"
                layers = win._build_current_layers()
                r_rows, r_cfg = win._build_current_raster()
                meta, val = export_mtjob_file(
                    pkg,
                    name="handdraw_tag",
                    layers=layers,
                    material_name="3mm 椴木板",
                    region_polygon=win.canvas.region_polygon,
                    raster_rows=r_rows,
                    raster_cfg=r_cfg,
                )
                self.assertTrue(val.ok)
                self.assertGreater(meta["total_raster_rows"], 10)
                self.assertGreater(meta["total_segments"], 20)

                _m = mt_job.read_mtjob_meta(pkg)
                segs = [seg for _idx, seg in mt_job.iter_mtjob_segments(pkg)]
                laser_segs = [s for s in segs if s.laser_permille > 0]
                # 3mm 椴木板：vector_engrave=650‰ (35 mm/s)，through_cut=1000‰ (10 mm/s)
                engrave_indices = [i for i, s in enumerate(laser_segs) if s.laser_permille == 650]
                cut_indices = [i for i, s in enumerate(laser_segs) if s.laser_permille == 1000]
                self.assertTrue(engrave_indices and cut_indices)
                self.assertLess(max(engrave_indices), min(cut_indices), "手绘线条雕刻必须全部排在贯穿切割之前")

                # 在贯穿切割段中，先出现内孔小圆（坐标落于 x<=40, y<=40），最后才是大外框（到达 x>=120）
                cut_segs = [laser_segs[i] for i in cut_indices]
                first_outer_idx = next(i for i, s in enumerate(cut_segs) if s.x_um > 100000)
                hole_in_front = [s for s in cut_segs[:first_outer_idx] if s.x_um <= 40000 and s.y_um <= 40000]
                self.assertGreaterEqual(len(hole_in_front), 8, "即使后画小圆孔，切片仍须严格内孔优先、最后切断外框")

                # 5. 验证选中对象自定义多遍切割 + 逐遍 Z 下沉（含瓦楞纸板档案、0.5 mm/s 极慢速与 >10 遍切割）
                win.canvas.select_object(outer.obj_id)
                win.obj_custom_proc_chk.setChecked(True)
                win.obj_spd_spin.setValue(0.5)
                win.obj_passes_spin.setValue(15)
                win.obj_zstep_spin.setValue(0.5)
                self._app.processEvents()
                self.assertAlmostEqual(outer.speed_mm_s, 0.5, places=1)
                self.assertEqual(outer.passes, 15)

                pkg2 = root / "tag_multipass.mtjob"
                meta2, val2 = export_mtjob_file(
                    pkg2,
                    name="multipass_cut",
                    layers=win._build_current_layers(),
                    material_name="瓦楞纸板 (3mm)",
                    region_polygon=win.canvas.region_polygon,
                    z_focus_mm=-53.0,
                )
                self.assertTrue(val2.ok)
                self.assertEqual(meta2["passes"], 15)
                segs2 = [seg for _idx, seg in mt_job.iter_mtjob_segments(pkg2)]
                self.assertTrue(any(s.feed_um_s == 500 and s.laser_permille > 0 for s in segs2), "应保留 0.5 mm/s (500 µm/s) 低速切割段")
                z_only_segs = [s for s in segs2 if (s.flags & mt_job.SEG_FLAG_Z_ONLY)]
                self.assertGreaterEqual(len(z_only_segs), 5, "多遍 Z 下沉切割应生成关光 Z 换层段")
                self.assertTrue(all(s.laser_permille == 0 for s in z_only_segs))
                self.assertTrue(all(s.z_um >= -55500 for s in segs2), "Z 下沉必须严格钳位 >= -55.5 mm")

                # 6. 将图形拖到围栏外 -> 实时加粗标红并锁定下发按钮
                win.canvas.set_selected_geometry(x_mm=160.0, y_mm=120.0)
                self._app.processEvents()
                self.assertFalse(win.canvas.last_validation.ok)
                self.assertGreater(len(win.canvas.oob_items), 0)
                self.assertFalse(win.export_btn.isEnabled())
                self.assertFalse(win.auto_print_btn.isEnabled())
            finally:
                win.close()
                self._app.processEvents()


if __name__ == "__main__":
    unittest.main()
