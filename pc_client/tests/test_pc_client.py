"""PC 客户端端到端测试：局域网配对/上传/越界 422/MJPEG 断线重连/延时下载 + 离屏 UI 越界标红拦截。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parents[2]
RDK_DIR = REPO_ROOT / "rdk_x5"
RDK_TESTS_DIR = RDK_DIR / "tests"
for p in (str(REPO_ROOT), str(RDK_DIR), str(RDK_TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from PySide6.QtWidgets import QApplication

from mt_laser_device import calibration, job_queue, lan_api, mt_job, print_streamer, timelapse
from test_lan_api import FakeMjpegCamera
from test_print_streamer import FakePrintController

from pc_client.net import LanClient, TransportError
from pc_client.slicer import SliceLayerSpec, VectorPath, export_mtjob_file
from pc_client.ui.main_window import PcMainWindow


class PcClientEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.ctrl = FakePrintController(queue_cap=64)
        self.cam = FakeMjpegCamera(running=True)
        self.cal = calibration.CalibrationManager(path=self.root / "cal.json")
        # 凹 L 型围栏：允许 (10..110, 10..50) 与 (10..50, 50..110)，拒绝 (50..110, 50..110) 凹口
        self.l_poly = [[10, 10], [110, 10], [110, 50], [50, 50], [50, 110], [10, 110]]
        self.cal.commit_region(points=self.l_poly, kind="polygon", inset_mm=0.0)
        self.tl = timelapse.TimelapseController(self.cam, root=self.root / "timelapse")
        self.strm = print_streamer.PrintStreamer(self.ctrl, calibration=self.cal, camera=self.cam, timelapse=self.tl)
        self.jq = job_queue.JobQueueManager(self.strm, calibration=self.cal, controller=self.ctrl, root=self.root / "jobs")
        self.pairing = lan_api.PairingStore(path=self.root / "auth.json", device_id="mt-test-pc-rdk")
        self.hub = lan_api.DeviceHubService(
            self.ctrl, self.cal, self.jq, camera=self.cam, timelapse=self.tl, pairing=self.pairing
        )
        self.server = lan_api.LanApiServer(self.hub, host="127.0.0.1", port=0, enable_mdns=False)
        self.server.start()
        self.port = self.server.bound_port
        self.cfg_path = self.root / "pc_client.json"

    def tearDown(self):
        self.server.stop()
        self.ctrl.close()
        self.tmpdir.cleanup()

    def test_lan_client_pair_persist_upload_autostart_oob_ws_and_timelapse(self):
        client = LanClient(host="127.0.0.1", port=self.port, config_path=self.cfg_path)

        # 1. 健康检查 + 6 位 PIN 配对 + 令牌持久化免密重连
        health = client.check_health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["device_id"], "mt-test-pc-rdk")

        pin = self.pairing.get_pin()
        pair_res = client.pair(pin, client_name="PcUnitTest")
        self.assertTrue(len(pair_res["token"]) >= 32)
        self.assertTrue(self.cfg_path.exists())

        # 新实例自动加载本地持久化令牌，无需再次输入 PIN
        client2 = LanClient(host="127.0.0.1", port=self.port, config_path=self.cfg_path)
        self.assertEqual(client2.token, client.token)
        status = client2.get_status()
        self.assertEqual(status["device"]["connection"], "ready")
        self.assertEqual(status["calibration"]["region"]["polygon"], self.l_poly)

        # 2. 越界 .mtjob 上传必须被 RDK 严格拒收 (HTTP 422 + violations 详情)
        oob_pkg = self.root / "oob.mtjob"
        mt_job.write_mtjob(
            oob_pkg,
            {"name": "oob_job"},
            [
                mt_job.JobSegment(20000, 70000, 0, 50000, 0),
                mt_job.JobSegment(90000, 70000, 0, 25000, 400),  # 穿越凹口越界
            ],
        )
        with self.assertRaises(TransportError) as ctx:
            client2.upload_job(oob_pkg, auto_start=False)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertTrue(ctx.exception.details.get("violations"))

        # 3. 启动 WS 10 Hz 订阅并上传合法 .mtjob（自动打印、延时摄影默认关闭）
        ws_statuses: list[dict] = []
        client2.start_ws(on_status=lambda d: ws_statuses.append(d))
        try:
            ok_pkg = self.root / "valid.mtjob"
            ok_layer = SliceLayerSpec(
                layer_id="v1",
                content_type="vector_engrave",
                paths=[VectorPath(points=[(20, 20), (40, 20), (40, 40), (20, 40), (20, 20)], closed=True)],
            )
            export_mtjob_file(
                ok_pkg,
                name="valid_pc_job",
                layers=[ok_layer],
                region_polygon=self.l_poly,
                fan_cooldown_s_override=0,
            )
            res = client2.upload_job(ok_pkg, auto_start=True, timelapse_enabled=False)
            self.assertTrue(res["auto_started"])
            jid = res["job_id"]

            # 等待打印完成并收到 WS 推送
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                snap = self.jq.snapshot()
                if snap["active"] is None and any(h["job_id"] == jid for h in snap["history"]):
                    break
                time.sleep(0.05)
            snap = self.jq.snapshot()
            hist = [h for h in snap["history"] if h["job_id"] == jid]
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["status"], "completed")
            self.assertGreaterEqual(len(ws_statuses), 1)

            # 4. 模拟存在历史延时 MP4 并验证 PC 客户端下载
            safe_id = "".join(c for c in str(jid) if c.isalnum() or c in ("-", "_"))[:24]
            tl_folder = self.root / "timelapse" / f"20261214-120000_{safe_id}"
            tl_folder.mkdir(parents=True, exist_ok=True)
            fake_mp4 = tl_folder / "timelapse.mp4"
            fake_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42FAKE_TIMELAPSE")
            dl_dest = self.root / "downloaded.mp4"
            saved = client2.download_timelapse(jid, dl_dest)
            self.assertEqual(saved.read_bytes(), b"\x00\x00\x00\x18ftypmp42FAKE_TIMELAPSE")
        finally:
            client2.stop_ws()

    def test_mjpeg_stream_worker_live_hd_and_reconnect_recovery(self):
        client = LanClient(host="127.0.0.1", port=self.port, config_path=self.cfg_path)
        client.pair(self.pairing.get_pin())

        frames: list[bytes] = []
        statuses: list[str] = []
        worker = client.create_mjpeg_worker(
            on_frame=lambda f: frames.append(f),
            on_status=lambda s: statuses.append(s),
            mode="live",
        )
        worker.start()
        try:
            # 1. 收到流畅模式 JPEG 帧
            deadline = time.monotonic() + 4.0
            while len(frames) < 2 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreaterEqual(len(frames), 2)
            self.assertTrue(frames[0].startswith(b"\xff\xd8") and frames[0].endswith(b"\xff\xd9"))

            # 2. 切换高清 2fps 模式收到 HD JPEG
            frames.clear()
            worker.set_mode("hd")
            deadline = time.monotonic() + 4.0
            while not any(b"FAKEHDJPEG" in f for f in frames) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(any(b"FAKEHDJPEG" in f for f in frames))

            # 3. 模拟摄像头断流 (T0 -> 503)，再恢复 (T2)，验证自动退避重连恢复拉流
            self.cam.set_tier("T0")
            deadline = time.monotonic() + 4.0
            while worker.reconnect_count < 1 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreaterEqual(worker.reconnect_count, 1)

            frames.clear()
            self.cam.set_tier("T2")
            deadline = time.monotonic() + 5.0
            while len(frames) < 1 and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreaterEqual(len(frames), 1)
        finally:
            worker.stop()

    def test_pc_main_window_oob_red_highlight_lock_and_unlock(self):
        client = LanClient(host="127.0.0.1", port=self.port, config_path=self.cfg_path)
        win = PcMainWindow(host="127.0.0.1", port=self.port, client=client)
        try:
            self._app.processEvents()
            # 1. 本次延时摄影开关严格默认关闭
            self.assertFalse(win.timelapse_chk.isChecked())
            self.assertFalse(win.timelapse_iv_combo.isEnabled())

            # 2. 加载凹 L 型围栏与跨越凹口的图形 -> 必须精确标红且全面锁定三个下发/导出按钮
            win.canvas.set_region_polygon(self.l_poly)
            sq = [VectorPath(points=[(0, 0), (40, 0), (40, 40), (0, 40), (0, 0)], closed=True, content_type="vector_engrave")]
            win.canvas.set_design_paths(sq, reset_transform=False)
            win.canvas.set_transform(offset_x=40.0, offset_y=40.0, scale_factor=1.0, rotation_deg=0.0)
            self._app.processEvents()

            self.assertIsNotNone(win.canvas.last_validation)
            self.assertFalse(win.canvas.last_validation.ok)
            self.assertGreater(len(win.canvas.oob_items), 0, "越界子段必须在画布上生成加粗标红图元")
            self.assertIn("加粗标红", win.oob_banner.text())
            self.assertFalse(win.export_btn.isEnabled())
            self.assertFalse(win.queue_only_btn.isEnabled())
            self.assertFalse(win.auto_print_btn.isEnabled())

            # 3. 缩放并移入 L 型围栏左上合法区内 (15..35, 15..35) -> 红线清除且按钮立即解锁
            win.canvas.set_transform(offset_x=15.0, offset_y=15.0, scale_factor=0.5, rotation_deg=0.0)
            self._app.processEvents()

            self.assertTrue(win.canvas.last_validation.ok)
            self.assertEqual(len(win.canvas.oob_items), 0)
            self.assertTrue(win.export_btn.isEnabled())
            self.assertTrue(win.queue_only_btn.isEnabled())
            self.assertTrue(win.auto_print_btn.isEnabled())

            # 4. 测试 WS 状态同步刷新围栏、光头标记与队列显示
            win._on_ws_status(
                {
                    "device": {"connection": "ready", "telemetry": {"X": "25.0", "Y": "30.0", "TEMP": "26.4", "LASER": "0"}},
                    "calibration": {"region": {"enabled": True, "polygon": self.l_poly}},
                    "queue": {"streamer": {"status": "idle"}, "queued": [], "history": []},
                }
            )
            self._app.processEvents()
            self.assertIn("26.4", win.conn_badge.text())
            self.assertIsNotNone(win.canvas.head_marker)

            # 5. 原生位图在画布上的凹 L 型围栏越界标红拦截与合法区内解锁导出原生 RasterRow
            import numpy as np
            from PIL import Image
            bmp = Image.fromarray(np.full((30, 30), 60, dtype=np.uint8), mode="L")
            win.canvas.set_raster_image(bmp, width_mm=40.0)
            win.canvas.set_transform(offset_x=40.0, offset_y=40.0, scale_factor=1.0, rotation_deg=0.0)
            self._app.processEvents()
            self.assertFalse(win.canvas.last_validation.ok)
            self.assertGreater(len(win.canvas.oob_items), 0)
            self.assertFalse(win.auto_print_btn.isEnabled())

            win.canvas.set_transform(offset_x=15.0, offset_y=15.0, scale_factor=0.5, rotation_deg=0.0)
            self._app.processEvents()
            self.assertTrue(win.canvas.last_validation.ok)
            self.assertTrue(win.auto_print_btn.isEnabled())
            r_rows, r_cfg = win._build_current_raster()
            self.assertGreater(len(r_rows), 20)
            self.assertGreaterEqual(r_cfg["rpm"], 15)
            self.assertEqual(r_cfg["scan_axis"], "x")

            # 切换「扫描轴向」为沿 Y 轴纵向扫描并验证切片输出
            self.assertEqual(win.raster_scan_axis_combo.currentData(), "x")
            win.raster_scan_axis_combo.setCurrentIndex(1)
            self.assertEqual(win.raster_scan_axis_combo.currentData(), "y")
            y_rows, y_cfg = win._build_current_raster()
            self.assertEqual(y_cfg["scan_axis"], "y")
            self.assertGreater(len(y_rows), 20)
            # Y 轴扫描时每列固定 X 递增，烧录段落在 Y 区间 [15, 35] mm 内
            self.assertLess(y_rows[0].x0_mm, y_rows[-1].x0_mm)
            self.assertTrue(all(14.9 <= r.y_mm and r.y1_mm <= 35.1 for r in y_rows))

            # 6. 验证双向零回差重影防呆提示：单向隐藏、双向+0回差显示、填入回差后隐藏
            self.assertFalse(win.raster_ghost_hint.isVisibleTo(win))
            win.raster_scan_dir_combo.setCurrentIndex(1)  # 切到双向扫描
            self._app.processEvents()
            self.assertTrue(win.raster_ghost_hint.isVisibleTo(win))
            win.backlash_spin.setValue(0.60)
            self._app.processEvents()
            self.assertFalse(win.raster_ghost_hint.isVisibleTo(win))
            win.backlash_spin.setValue(0.00)
            win.raster_scan_dir_combo.setCurrentIndex(0)
            self._app.processEvents()

            # 7. 一键加载「双向对齐标尺」（Y 扫）：验证 144 列预置光栅 + 矢量刻度、强制 backlash=0 & 单遍、以及越界拦截
            win.raster_scan_axis_combo.setCurrentIndex(1)
            win.backlash_spin.setValue(0.50)
            win.load_bidir_calibration()
            self._app.processEvents()
            self.assertTrue(win.canvas.has_preset_raster())
            c_rows, c_cfg = win._build_current_raster()
            c_layers = win._build_current_layers()
            self.assertEqual(len(c_rows), 9 * 16)
            self.assertEqual(c_cfg["scan_axis"], "y")
            self.assertEqual(c_cfg["backlash_mm"], 0.0)
            self.assertEqual(len(c_layers), 1)
            self.assertEqual(c_layers[0].passes_override, 1)
            # 移至 L 型围栏上方合法区 [15..67, 15..31] -> 通过；移入右下凹口 -> 标红拦截
            win.canvas.set_transform(offset_x=15.0, offset_y=15.0, scale_factor=2.0, rotation_deg=45.0)
            self._app.processEvents()
            self.assertAlmostEqual(win.canvas.scale_factor, 1.0, places=3)
            self.assertTrue(win.canvas.last_validation.ok)
            self.assertTrue(win.auto_print_btn.isEnabled())
            win.canvas.set_transform(offset_x=55.0, offset_y=55.0, scale_factor=1.0, rotation_deg=0.0)
            self._app.processEvents()
            self.assertFalse(win.canvas.last_validation.ok)
            self.assertGreater(len(win.canvas.oob_items), 0)
            self.assertFalse(win.auto_print_btn.isEnabled())
        finally:
            win.close()
            self._app.processEvents()

    def test_multi_image_crop_free_resize_no_scrollbar_right_pan_and_lan_device_control(self):
        import numpy as np
        from PIL import Image
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QMouseEvent

        client = LanClient(host="127.0.0.1", port=self.port, config_path=self.cfg_path)
        client.pair(self.pairing.get_pin(), client_name="PcUiTest")
        win = PcMainWindow(host="127.0.0.1", port=self.port, client=client)
        try:
            win.resize(1280, 760)
            win.show()
            self._app.processEvents()

            # 1. 画布隐藏底部与右侧滑块；放大后右键按住拖拽可平稳漫游视口，且不改变图片坐标
            self.assertEqual(win.canvas.horizontalScrollBarPolicy(), Qt.ScrollBarAlwaysOff)
            self.assertEqual(win.canvas.verticalScrollBarPolicy(), Qt.ScrollBarAlwaysOff)

            img1 = Image.fromarray(np.tile(np.linspace(0, 220, 160, dtype=np.uint8)[None, :], (80, 1)), mode="L")
            img2 = Image.fromarray(np.full((60, 90), 80, dtype=np.uint8), mode="L")
            o1 = win.canvas.add_raster_image(img1, width_mm=24.0, name="图1.png", x_mm=15.0, y_mm=15.0)
            o2 = win.canvas.add_raster_image(img2, width_mm=20.0, name="图2.png", x_mm=55.0, y_mm=16.0)
            self._app.processEvents()
            self.assertEqual(len(win.canvas.objects), 2)
            self.assertEqual(win.canvas.selected_id, o2.obj_id)

            # 放大后执行右键按住拖拽漫游
            win.canvas.scale(3.0, 3.0)
            self._app.processEvents()
            hb_before = win.canvas.horizontalScrollBar().value()
            vb_before = win.canvas.verticalScrollBar().value()
            ev_down = QMouseEvent(QEvent.MouseButtonPress, QPointF(200, 180), QPointF(200, 180), Qt.RightButton, Qt.RightButton, Qt.NoModifier)
            ev_move = QMouseEvent(QEvent.MouseMove, QPointF(140, 130), QPointF(140, 130), Qt.NoButton, Qt.RightButton, Qt.NoModifier)
            ev_up = QMouseEvent(QEvent.MouseButtonRelease, QPointF(140, 130), QPointF(140, 130), Qt.RightButton, Qt.NoButton, Qt.NoModifier)
            win.canvas.mousePressEvent(ev_down)
            win.canvas.mouseMoveEvent(ev_move)
            win.canvas.mouseReleaseEvent(ev_up)
            self._app.processEvents()
            self.assertNotEqual(
                (win.canvas.horizontalScrollBar().value(), win.canvas.verticalScrollBar().value()),
                (hb_before, vb_before),
                "右键拖拽应平移缩放后的视口",
            )
            self.assertAlmostEqual(o2.x_mm, 55.0, places=2)
            self.assertAlmostEqual(o2.y_mm, 16.0, places=2)

            # 2. 多图独立自由缩放（关闭锁比例）、无损裁剪、复制与 256 级原生灰度合成切片
            win.canvas.select_object(o1.obj_id)
            win.lock_aspect_chk.setChecked(False)
            win.canvas.set_selected_geometry(x_mm=16.0, y_mm=15.0, width_mm=30.0, height_mm=18.0)
            w1, h1 = o1.effective_size_mm()
            self.assertAlmostEqual(w1, 30.0, places=1)
            self.assertAlmostEqual(h1, 18.0, places=1)

            self.assertTrue(win.canvas.set_crop_mode(True))
            win.canvas.set_selected_crop(0.1, 0.15, 0.85, 0.9)
            self._app.processEvents()
            self.assertEqual(o1.crop_box, (0.1, 0.15, 0.85, 0.9))
            self.assertEqual(win.crop_l_spin.value(), 10)
            self.assertEqual(win.crop_r_spin.value(), 85)
            win.canvas.set_crop_mode(False)

            o3 = win.canvas.duplicate_selected_object()
            self.assertIsNotNone(o3)
            self.assertEqual(len(win.canvas.objects), 3)
            win.canvas.remove_selected_object()
            self.assertEqual(len(win.canvas.objects), 2)

            # 默认切片算法为 256 级灰度 + 保持原图分辨率
            self.assertEqual(win.raster_mode_combo.currentData(), "grayscale_256")
            self.assertTrue(win.preserve_native_res_chk.isChecked())
            rows, rcfg = win._build_current_raster()
            self.assertEqual(rcfg["gray_bits"], 8)
            self.assertGreater(len(rows), 15)
            self.assertTrue(all(r.fmt == mt_job.RASTER_FMT_GRAY8 for r in rows))

            # 3. PC 端远程控制与局域网打印板（安全围栏）范围调节
            win.device_panel.reg_x0.setValue(12.0)
            win.device_panel.reg_y0.setValue(10.0)
            win.device_panel.reg_x1.setValue(190.0)
            win.device_panel.reg_y1.setValue(130.0)
            win.device_panel.reg_inset.setValue(0.0)
            pts = win.device_panel.current_region_points()
            put_res = client.set_region_polygon(pts, kind="rect", inset_mm=0.0)
            self.assertTrue(put_res["enabled"])
            got = client.get_region()
            xs = [p[0] for p in got["region"]["polygon"]]
            ys = [p[1] for p in got["region"]["polygon"]]
            self.assertAlmostEqual(min(xs), 12.0, places=1)
            self.assertAlmostEqual(max(xs), 190.0, places=1)
            self.assertAlmostEqual(min(ys), 10.0, places=1)
            self.assertAlmostEqual(max(ys), 130.0, places=1)

            # 远程点动、回零与 5% 安全弱光验证
            self.assertTrue(client.jog("home_xy", axes="XY")["ok"])
            self.assertTrue(client.jog("home_z")["ok"])
            self.assertTrue(client.jog("laser", permille=50)["ok"])
            self.assertTrue(client.jog("laser", permille=0)["ok"])
            with self.assertRaises(TransportError) as bad_laser:
                client.jog("laser", permille=250)
            self.assertEqual(bad_laser.exception.status_code, 400)
        finally:
            win.close()
            self._app.processEvents()

    def test_diagonal_45_135_and_cross45_256_gray_slicer_and_ui_options(self):
        """验证 45° / 135° / 45°+135° 双遍交叉 256 级真灰度切片、半功率叠加、零越界与默认轴向不变。"""
        from PIL import Image
        from pc_client.slicer.raster_slicer import (
            generate_bidir_calibration_pattern,
            slice_multi_param_raster_items,
            slice_raster_rows,
        )

        # 构造带连续 0..255 灰度渐变的测试图（左上深黑、右下浅灰）
        w_px, h_px = 128, 96
        img = Image.new("L", (w_px, h_px), 255)
        for y in range(h_px):
            for x in range(w_px):
                v = int(round((x / (w_px - 1) * 0.6 + y / (h_px - 1) * 0.4) * 235))
                img.putpixel((x, y), v)

        ox, oy, w_mm, h_mm = 20.0, 25.0, 40.0, 30.0
        tight_rect = [[ox, oy], [ox + w_mm, oy], [ox + w_mm, oy + h_mm], [ox, oy + h_mm]]

        for ax in ("d45", "d135"):
            rows, cfg = slice_raster_rows(
                img,
                origin_x_mm=ox,
                origin_y_mm=oy,
                width_mm=w_mm,
                height_mm=h_mm,
                line_interval_mm=0.25,
                dither_mode="grayscale_256",
                power_permille=420,
                speed_mm_s=45.0,
                scan_axis=ax,
                bidirectional=True,
                preserve_native_res=True,
            )
            self.assertEqual(cfg["scan_axis"], ax)
            self.assertEqual(cfg["gray_bits"], 8)
            self.assertEqual(cfg["max_permille"], 420)
            self.assertGreater(len(rows), 80)
            self.assertTrue(all(r.fmt == mt_job.RASTER_FMT_GRAY8 for r in rows))
            # 验证真实产生丰富多档 256 级灰度（非二值、非 16 级）
            unique_lv = {r.pixel_level(i) for r in rows[::4] for i in range(r.npix)}
            self.assertGreater(len(unique_lv), 40)
            # 严格校验每条斜线起终点 100% 位于原图精确包围盒内，零越界
            val = mt_job.validate_job_content((), rows, region_polygon=tight_rect, raster_cfg=cfg)
            self.assertTrue(val.ok, val.summary)

        # 验证 45°+135° 双遍交叉：自动拆为 D45 + D135 两遍且单遍功率折半
        rows_x, cfg_x = slice_raster_rows(
            img,
            origin_x_mm=ox,
            origin_y_mm=oy,
            width_mm=w_mm,
            height_mm=h_mm,
            line_interval_mm=0.30,
            dither_mode="grayscale_256",
            power_permille=460,
            speed_mm_s=45.0,
            scan_axis="cross45",
            bidirectional=True,
        )
        self.assertEqual(cfg_x["scan_axis"], "cross45")
        self.assertEqual(cfg_x["max_permille"], 230)
        self.assertEqual(cfg_x["full_power_permille"], 460)
        self.assertGreater(cfg_x["pass1_rows"], 50)
        self.assertLess(cfg_x["pass1_rows"], len(rows_x))
        val_x = mt_job.validate_job_content((), rows_x, region_polygon=tight_rect, raster_cfg=cfg_x)
        self.assertTrue(val_x.ok, val_x.summary)

        # 完整打包为 .mtjob 并验证往返与预览 PNG
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "cross45_256.mtjob"
            meta = mt_job.write_mtjob(pkg, {"name": "cross45_256"}, (), raster_rows=rows_x, raster_cfg=cfg_x, region_polygon=tight_rect)
            self.assertEqual(meta["raster_cfg"]["scan_axis"], "cross45")
            self.assertEqual(meta["raster_cfg"]["pass1_rows"], cfg_x["pass1_rows"])
            self.assertTrue(mt_job.read_mtjob_preview(pkg).startswith(b"\x89PNG"))

        # 验证多图差异化参数下的 cross45 合并（pass1 统一在前、pass2 统一在后且功率不重复折半）
        mp_rows, mp_cfg = slice_multi_param_raster_items(
            [
                {"image": img, "x_mm": 15.0, "y_mm": 15.0, "width_mm": 25.0, "height_mm": 20.0,
                 "params": {"power_permille": 400, "speed_mm_s": 40.0, "scan_axis": "cross45", "line_interval_mm": 0.4}},
                {"image": img, "x_mm": 50.0, "y_mm": 15.0, "width_mm": 25.0, "height_mm": 20.0,
                 "params": {"power_permille": 200, "speed_mm_s": 40.0, "scan_axis": "cross45", "line_interval_mm": 0.4}},
            ]
        )
        self.assertEqual(mp_cfg["scan_axis"], "cross45")
        self.assertEqual(mp_cfg["max_permille"], 200)
        self.assertEqual(mp_cfg["full_power_permille"], 400)
        self.assertGreater(mp_cfg["pass1_rows"], 0)
        self.assertLess(mp_cfg["pass1_rows"], len(mp_rows))

        # 验证 45° / 135° 双向游标标尺可正常生成且完全合法
        for ax in ("d45", "d135"):
            c_rows, c_cfg, c_labels = generate_bidir_calibration_pattern(scan_axis=ax, speed_mm_s=40.0, power_permille=250)
            self.assertEqual(c_cfg["scan_axis"], ax)
            self.assertGreater(len(c_rows), 50)
            self.assertGreater(len(c_labels), 5)
            val_c = mt_job.validate_job_content((), c_rows, raster_cfg=c_cfg)
            self.assertTrue(val_c.ok, val_c.summary)

        # 验证 UI 下拉框保持默认 "x" 且包含全部 5 种扫描轴向选项
        client = LanClient(host="127.0.0.1", port=self.port, config_path=self.cfg_path)
        win = PcMainWindow(host="127.0.0.1", port=self.port, client=client)
        try:
            self.assertEqual(win.raster_scan_axis_combo.currentData(), "x")
            opts = [win.raster_scan_axis_combo.itemData(i) for i in range(win.raster_scan_axis_combo.count())]
            self.assertEqual(opts, ["x", "y", "d45", "d135", "cross45"])
        finally:
            win.close()
            self._app.processEvents()

    def test_web_console_ui_refactor_panels_hud_and_dialogs(self):
        """验证网页工业控制台重构后的顶栏遥测、视口切换、HUD、当前打印卡片、2×3 状态卡与配置/信息弹窗。"""
        from pc_client.ui.theme import ApiConfigDialog, DeviceInfoDialog

        client = LanClient(host="127.0.0.1", port=self.port, config_path=self.cfg_path)
        client.device_id = "MT_LP_TEST_01"
        win = PcMainWindow(host="127.0.0.1", port=self.port, client=client)
        try:
            win.resize(1380, 860)
            win.show()
            self._app.processEvents()

            # 1. 默认视口为 2D 排版画布，可一键切换实时画面并切回
            self.assertEqual(win.viewport_stack.currentIndex(), 0)
            win.btn_view_camera.click()
            self._app.processEvents()
            self.assertEqual(win.viewport_stack.currentIndex(), 1)
            win.btn_view_canvas.click()
            self._app.processEvents()
            self.assertEqual(win.viewport_stack.currentIndex(), 0)

            # 2. HUD 悬浮芯片默认可见，点击 HUD 按钮可切换显隐
            self.assertTrue(win.hud_overlay.isVisibleTo(win))
            win.hud_toggle_btn.click()
            self._app.processEvents()
            self.assertFalse(win.hud_overlay.isVisibleTo(win))
            win.hud_toggle_btn.click()
            self._app.processEvents()
            self.assertTrue(win.hud_overlay.isVisibleTo(win))

            # 3. 模拟 WS 在线遥测，验证顶栏、HUD、右上 2×3 卡片与左下当前打印卡片同步联动
            win._on_ws_status({
                "device": {
                    "connection": "ready",
                    "telemetry": {
                        "X": "123.5", "Y": "88.0", "ZM": "-52.5", "TEMP": "27.8",
                        "LASER": "400", "FAN": "1", "AIM": "1",
                        "XH": "1", "YH": "1", "ZH": "1", "ST": "RUN",
                    },
                },
                "calibration": {
                    "height": {"mode": "manual_thickness", "z_bed_mm": -56.0, "focal_offset_mm": 0.0, "z_focus_mm": -52.5},
                    "region": {"enabled": True, "polygon": [[10, 10], [210, 10], [210, 150], [10, 150]]},
                },
                "queue": {
                    "streamer": {"status": "running", "job_name": "demo_45.mtjob", "message": "雕刻中", "progress_pct": 63.0},
                    "queued": [{"job_id": "q1", "name": "next.mtjob", "status": "queued", "total_segments": 50}],
                    "history": [],
                },
            })
            self._app.processEvents()

            self.assertEqual(win.top_device_id.text(), "MT_LP_TEST_01")
            self.assertIn("27.8", win.conn_badge.text())
            self.assertEqual(win.strip_state_lbl.text(), "RUN")
            self.assertIn("123.5", win.hud_xyz_lbl.text())
            self.assertEqual(win.card_laser_val.text(), "40 %")
            self.assertEqual(win.card_temp_val.text(), "27.8 °C")
            self.assertTrue(win.quick_fan_sw.isChecked())
            self.assertTrue(win.quick_aim_sw.isChecked())
            self.assertEqual(win.card_origin_badge.text(), "已回零")
            self.assertEqual(win.card_fence_badge.text(), "已启用")
            self.assertEqual(win.active_prog.value(), 63)
            self.assertEqual(win.job_pct_lbl.text(), "63%")
            self.assertEqual(win.job_state_lbl.text(), "加工中")

            # 4. 验证顶栏两个弹窗（接口配置 / 设备信息）均可正常实例化并展示
            dlg_api = ApiConfigDialog(
                host_port="127.0.0.1:8090",
                token_saved=False,
                device_id="MT_LP_TEST_01",
                on_discover=lambda: None,
                on_connect=lambda _a: None,
                parent=win,
            )
            dlg_api.show()
            self._app.processEvents()
            self.assertEqual(dlg_api.addr_edit.text(), "127.0.0.1:8090")
            dlg_api.close()

            dlg_info = DeviceInfoDialog([("设备标识", "MT_LP_TEST_01"), ("空台面基准", "-56.0 mm")], {"ok": True}, parent=win)
            dlg_info.show()
            self._app.processEvents()
            dlg_info.close()

            # 5. 验证 PC 端导入本地 .mtjob 切片包（SHA-256 校验、预览渲染与安全围栏越界拦截）
            self.assertIsNotNone(win.import_mtjob_btn)
            with tempfile.TemporaryDirectory() as td:
                pkg_path = Path(td) / "demo_import.mtjob"
                box_path = VectorPath(
                    points=[(40.0, 40.0), (90.0, 40.0), (90.0, 75.0), (40.0, 75.0), (40.0, 40.0)],
                    closed=True,
                    layer_id="cut_box",
                    content_type="through_cut",
                )
                export_mtjob_file(
                    pkg_path,
                    name="demo_import",
                    layers=[SliceLayerSpec(layer_id="cut_box", content_type="through_cut", paths=[box_path], power_override=850, speed_override=10.0, passes_override=5)],
                    material_name="瓦楞纸板 (3mm)",
                )
                win.canvas.set_region_polygon(None)
                info_ok = win.inspect_local_mtjob_file(pkg_path)
                self.assertTrue(info_ok["validation_ok"])
                self.assertEqual(info_ok["passes"], 5)
                self.assertTrue(info_ok["preview_png"].startswith(b"\x89PNG"))

                # 收紧安全围栏使其越界时必须严格标记 validation_ok=False
                win.canvas.set_region_polygon([(150.0, 100.0), (240.0, 100.0), (240.0, 160.0), (150.0, 160.0)])
                info_oob = win.inspect_local_mtjob_file(pkg_path)
                self.assertFalse(info_oob["validation_ok"])
        finally:
            win.close()
            self._app.processEvents()


if __name__ == "__main__":
    unittest.main()
