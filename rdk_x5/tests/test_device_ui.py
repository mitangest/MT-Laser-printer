import os
import sys
import unittest
from pathlib import Path
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).parents[1]))
try:
    from PySide6.QtCore import Qt, QEvent
    from PySide6.QtGui import QFocusEvent, QTouchEvent
    from PySide6.QtWidgets import QApplication, QPushButton, QWidget
    from PySide6.QtTest import QTest
    from mt_laser_device.ui import MainWindow, HoldButton, Keyboard
    from mt_laser_device.preview import PreviewController, PreviewNetworkManager, PreviewCamera
    HAS_QT = True
except ImportError:
    HAS_QT = False


@unittest.skipUnless(HAS_QT, "Install PySide6-Essentials to run UI tests")
class UiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.controller = PreviewController()
        self.camera = PreviewCamera()
        self.window = MainWindow(self.controller, PreviewNetworkManager(), True, True,
                                 camera=self.camera, sleep_minutes=5)
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def test_four_pages_and_screen_size(self):
        self.assertEqual(self.window.pages.count(), 4)
        self.assertEqual((self.window.width(), self.window.height()), (1024, 600))
        self.assertEqual([self.window.nav_group.button(i).text() for i in range(4)],
                         ["打印", "控制", "设备", "设置"])
        for i in range(4):
            self.assertGreaterEqual(self.window.nav_group.button(i).minimumHeight(), 52)
        for index in range(4):
            self.window.change_page(index)
            self.app.processEvents()
            self.assertEqual(self.window.pages.currentIndex(), index)
            self.assertLessEqual(self.window.pages.sizeHint().width(), 1024)
            self.assertLessEqual(self.window.height(), 600)
        for b in self.window.findChildren(HoldButton):
            self.assertGreaterEqual(b.height(), 50)

    def test_settings_page_has_four_tabs(self):
        self.window.change_page(3)
        self.app.processEvents()
        self.assertEqual(self.window.tabs.count(), 4)
        self.assertEqual([self.window.tabs.tabText(i) for i in range(4)],
                         ["无线网络", "设备与维护", "显示与电源", "回零与阈值"])

    def test_device_page_camera_cell_and_buttons(self):
        self.window.change_page(2)
        self.app.processEvents()
        view = self.window.camera_view
        self.assertEqual(view.width(), 410)
        self.assertEqual(view.height(), 231)
        for button in (view.tier_button, view.capture_button, view.timelapse_button):
            self.assertGreaterEqual(button.minimumHeight(), 52)
        self.assertTrue(view.bar.isVisible())

    def test_device_page_fan_and_laser_controls(self):
        self.window.change_page(2)
        self.app.processEvents()
        self.assertEqual(self.window.fan_button.text(), "风扇：关")
        self.assertFalse(self.window.fan_button.isChecked())
        self.window.toggle_fan()
        self.window.refresh()
        self.assertEqual(self.window.fan_button.text(), "风扇：开")
        self.assertTrue(self.window.fan_button.isChecked())
        # 调节滑块并应用激光（跳过弹窗确认直接验证交互与关光）
        self.window.laser_slider.setValue(350)
        self.assertEqual(self.window.laser_input.text(), "35.0")
        self.window.confirm = lambda *_: True
        self.window.apply_laser()
        self.window.refresh()
        self.assertIn("35.0%", self.window.laser_fan_status.text())
        # 顶部设备状态胶囊不得跳变显示激光功率，也不再出现「USB」字样
        self.assertNotIn("激光", self.window.badge.text())
        self.assertNotIn("USB", self.window.badge.text())
        self.assertIn("设备空闲", self.window.badge.text())
        self.window.turn_off_laser()
        self.window.refresh()
        self.assertIn("激光 0.0%", self.window.laser_fan_status.text())
        self.assertNotIn("激光", self.window.badge.text())

    def test_sidebar_estop_stable_job_pills_and_cursor_hiding(self):
        # 1. 大号急停按钮固定在左侧深色导航栏底部，位于全部导航按钮下方且高度 >= 120 px
        estop = self.window.estop_button
        self.assertIs(estop.parentWidget(), self.window.sidebar)
        self.assertEqual(estop.text(), "急停")
        self.assertGreaterEqual(estop.height(), 120)
        self.assertGreaterEqual(estop.width(), 120)
        last_nav = self.window.nav_group.button(3)
        self.assertGreater(estop.geometry().top(), last_nav.geometry().bottom())
        self.assertTrue(self.window.sidebar.rect().contains(estop.geometry()))
        # Wi-Fi 面板默认勾选保存密码并自动连接，含忘记网络按钮
        self.assertTrue(self.window.wifi_save_chk.isChecked())
        self.assertTrue(hasattr(self.window, "forget_button"))

        # 2. 打印作业中即使激光瞬时开关跳变，灯光胶囊与设备状态胶囊始终保持稳定「作业状态 / 设备作业中」
        self.controller.job_session_start()
        self.controller.state["telemetry"]["PR"] = "RUN"
        self.controller.state["telemetry"]["LASER"] = "0"
        self.controller._sync_preview_rgb()
        self.window.refresh()
        self.assertIn("作业状态", self.window.rgb_pill.text())
        self.assertIn("设备作业中", self.window.badge.text())
        self.assertNotIn("激光", self.window.badge.text())
        self.assertNotIn("USB", self.window.badge.text())

        self.controller.state["telemetry"]["LASER"] = "750"
        self.controller._sync_preview_rgb()
        self.window.refresh()
        self.assertIn("作业状态", self.window.rgb_pill.text())
        self.assertIn("设备作业中", self.window.badge.text())
        self.assertNotIn("激光", self.window.badge.text())

        # 3. 点击侧栏急停 -> 全红最高优先级立即生效，设备状态变为设备急停
        estop.click()
        self.window.refresh()
        self.assertIn("急停全红", self.window.rgb_pill.text())
        self.assertIn("设备急停", self.window.badge.text())
        self.controller.state["telemetry"]["PR"] = "IDLE"
        self.controller.unlock_controls()
        self.window.refresh()

        # 4. 温度胶囊 0.1°C 细微抖动防闪变，显著变化立即响应
        self.controller.state["telemetry"]["TEMP"] = "24.6"
        self.window.refresh()
        self.assertEqual(self.window.temp_badge.text(), "24.6°C")
        self.controller.state["telemetry"]["TEMP"] = "24.7"
        self.window.refresh()
        self.assertEqual(self.window.temp_badge.text(), "24.6°C")
        self.controller.state["telemetry"]["TEMP"] = "25.0"
        self.window.refresh()
        self.assertEqual(self.window.temp_badge.text(), "25.0°C")

        # 5. hide_cursor=True 时窗口光标隐藏为 BlankCursor
        hidden_win = MainWindow(PreviewController(), PreviewNetworkManager(), True, True,
                                camera=PreviewCamera(), sleep_minutes=5, hide_cursor=True)
        try:
            self.assertEqual(hidden_win.cursor().shape(), Qt.BlankCursor)
        finally:
            hidden_win.close()
            hidden_win.deleteLater()

    def test_header_rgb_pill_dialog_and_estop_red_override(self):
        from mt_laser_device.ui import RgbControlDialog
        from mt_laser_device.controller import parse_rgb_telemetry
        self.window.refresh()
        self.assertTrue(self.window.rgb_pill.isEnabled())
        self.assertIn("状态联动", self.window.rgb_pill.text())
        # 打开方案 A 弹窗，切换手动常亮配色并应用
        initial = parse_rgb_telemetry(self.controller.snapshot()["telemetry"]["RGB"])
        dialog = RgbControlDialog(self.controller, initial, True, self.window.set_rgb_sleep_off, self.window)
        try:
            dialog.pick_preset(255, 200, 120)
            dialog.bri_slider.setValue(60)
            self.assertTrue(dialog.apply_rgb())
            self.window.refresh()
            self.assertIn("常亮 60%", self.window.rgb_pill.text())
            # 触发急停 -> 全红强制覆盖
            self.window.emergency()
            self.window.refresh()
            self.assertIn("急停全红", self.window.rgb_pill.text())
            # 解锁操作锁 -> 自动恢复原手动常亮
            self.controller.unlock_controls()
            self.window.refresh()
            self.assertIn("常亮 60%", self.window.rgb_pill.text())
            # 一键关灯
            dialog.turn_off()
            self.window.refresh()
            self.assertIn("已关", self.window.rgb_pill.text())
        finally:
            dialog.deleteLater()

    def test_header_temp_badge_left_of_rgb_pill(self):
        self.window.change_page(2)
        self.app.processEvents()
        self.window.refresh()
        self.assertEqual(self.window.temp_badge.text(), "24.6°C")
        self.assertEqual(self.window.rh_badge.text(), "48%RH")
        self.assertEqual(self.window.temp_badge.height(), 34)
        self.assertEqual(self.window.rh_badge.height(), 34)
        self.assertEqual(self.window.rgb_pill.height(), 34)
        self.assertEqual(self.window.badge.height(), 34)
        self.assertLess(self.window.temp_badge.geometry().right(), self.window.rh_badge.geometry().left())
        self.assertLess(self.window.rh_badge.geometry().right(), self.window.rgb_pill.geometry().left())
        # 负温、高温与传感器未接入回退
        self.controller.state["telemetry"]["TEMP"] = "-5.2"
        self.window.refresh()
        self.assertEqual(self.window.temp_badge.text(), "-5.2°C")
        self.controller.state["telemetry"]["TEMP"] = "68.5"
        self.window.refresh()
        self.assertEqual(self.window.temp_badge.text(), "68.5°C")
        self.controller.state["telemetry"]["TEMP"] = "NA"
        self.window.refresh()
        self.assertEqual(self.window.temp_badge.text(), "--.-°C")
        # 湿度：细微抖动防闪变、高湿预警着色与 NA 回退
        self.controller.state["telemetry"]["RH"] = "48.8"
        self.window.refresh()
        self.assertEqual(self.window.rh_badge.text(), "48%RH")
        self.controller.state["telemetry"]["RH"] = "74.2"
        self.window.refresh()
        self.assertEqual(self.window.rh_badge.text(), "74%RH")
        self.assertIn("#fff1db", self.window.rh_badge.styleSheet())
        self.controller.state["telemetry"]["RH"] = "NA"
        self.window.refresh()
        self.assertEqual(self.window.rh_badge.text(), "--%RH")

    def test_device_page_one_click_xyz_homing_and_origin_guard(self):
        self.window.change_page(2)
        self.app.processEvents()
        self.window.refresh()
        self.assertEqual(self.window.home_button.text(), "一键回零校准")
        self.assertTrue(self.window.home_button.isEnabled())
        self.assertIn("限位 X:正常 Y:正常", self.window.origin_state.text())
        # 触发 PB1 X 限位时即时显示触发状态
        self.controller.state["telemetry"]["XL"] = "1"
        self.window.refresh()
        self.assertIn("限位 X:触发 Y:正常", self.window.origin_state.text())
        self.controller.state["telemetry"]["XL"] = "0"
        # 模拟点击一键回零校准（先 Z 后 XY）
        self.window.confirm = lambda *_: True
        self.window.home_all()
        self.window.refresh()
        tel = self.controller.snapshot()["telemetry"]
        self.assertEqual(tel["X"], "0.0")
        self.assertEqual(tel["Y"], "0.0")
        self.assertEqual(tel["ZM"], "0.0")
        self.assertEqual(tel["ORG"], "1")
        self.assertEqual(tel["ZH"], "1")
        # 校准原点后禁止越过原点（X<0 / Y<0 / Z>0）
        self.assertFalse(self.controller.step(-1, 0, 20))
        self.assertFalse(self.controller.begin_hold("Z", "U", 60))
        self.assertTrue(self.controller.begin_hold("Z", "D", 60))
        self.controller.release_hold()
        # 一键回零进行中徽章与状态文案
        self.controller.state["telemetry"]["STATE"] = "HOMING"
        self.controller.state["telemetry"]["ZS"] = "HOME"
        self.window.refresh()
        self.assertIn("一键回零", self.window.badge.text())
        self.assertIn("(1/2)", self.window.origin_state.text())
        self.assertFalse(self.window.home_button.isEnabled())

    def test_settings_threshold_tab_and_z_probe(self):
        import tempfile
        from mt_laser_device import settings as device_settings
        self.window.change_page(1)
        self.app.processEvents()
        self.window.refresh()
        self.assertEqual(self.window.z_current_badge.text(), "185 mA")
        self.assertEqual(self.window.xy_current_badge.text(), "M1 120 / M2 115 mA")
        self.assertIn("12 mm/圈", self.window.z_status_label.text())
        # 切换至系统设置 -> 回零与阈值页签，验证个位数微调、直接输入弹窗(50..1000 mA / 1..200 ms)与持久化写入
        with tempfile.TemporaryDirectory() as d:
            from mt_laser_device.ui import ThresholdInputDialog
            self.window.settings_path = Path(d) / "settings.json"
            self.window.change_page(3)
            self.window.tabs.setCurrentIndex(3)
            self.app.processEvents()
            self.window.refresh()
            self.app.processEvents()
            # 0) 像素级防重叠几何校验：1024×600 下双栏卡片、全部步进器与独立工具条严格零重叠且无裁切
            self.assertLessEqual(self.window.width(), 1024)
            self.assertLessEqual(self.window.height(), 600)
            panel = self.window.threshold_panel_widget
            self.assertFalse(hasattr(self.window, "probe_cfg_card"))
            self.assertFalse(hasattr(self.window, "z_cfg_probe_btn"))
            self.assertFalse(hasattr(self.window, "probe_z"))
            cards = (self.window.xy_cfg_card, self.window.home_cfg_card)
            panel_rect = panel.rect()
            for i, c in enumerate(cards):
                g = c.geometry()
                self.assertGreaterEqual(g.width(), 220)
                self.assertGreaterEqual(g.height(), 190)
                self.assertTrue(panel_rect.contains(g), f"card {i} 超出阈值面板边界: {g} vs {panel_rect}")
                for j in range(i + 1, len(cards)):
                    self.assertFalse(g.intersects(cards[j].geometry()), f"cards {i} & {j} 发生重叠")
            # 检查 XY 卡片内部所有可见控件（标题 + 5 行步进器共 21 个控件）两两严格不重叠且完全落于卡片内部
            xy_rect = self.window.xy_cfg_card.rect()
            xy_children = [w for w in self.window.xy_cfg_card.findChildren(QWidget) if w.isVisible()]
            self.assertGreaterEqual(len(xy_children), 16)
            for i, w1 in enumerate(xy_children):
                r1 = w1.geometry()
                self.assertTrue(xy_rect.contains(r1), f"XY 控件超出卡片: {w1.objectName()} {r1} vs {xy_rect}")
                if isinstance(w1, QPushButton):
                    self.assertGreaterEqual(r1.height(), 26, f"XY 步进按钮高度不足: {r1}")
                for j in range(i + 1, len(xy_children)):
                    self.assertFalse(r1.intersects(xy_children[j].geometry()),
                                     f"XY 卡片内控件发生重叠: {w1.objectName()} {r1} vs {xy_children[j].objectName()} {xy_children[j].geometry()}")
            # 独立工具条按钮与卡片、底部操作行均不重叠且高度 >= 30 px
            tool_widgets = (self.window.skew_calc_btn, self.window.phase_calib_btn,
                            self.window.motor_pid_btn, self.window.xy_cfg_status_box)
            action_widgets = (self.window.z_cfg_read_btn, self.window.z_cfg_apply_btn,
                              self.window.z_cfg_home_btn)
            for tw in tool_widgets:
                tg = tw.geometry()
                self.assertGreaterEqual(tg.height(), 30)
                self.assertTrue(panel_rect.contains(tg), f"工具条控件超出边界: {tg}")
                for c in cards:
                    self.assertFalse(tg.intersects(c.geometry()), f"工具条与卡片重叠: {tg} vs {c.geometry()}")
                for aw in action_widgets:
                    self.assertFalse(tg.intersects(aw.geometry()), f"工具条与底部按钮重叠: {tg} vs {aw.geometry()}")
            for i, tw1 in enumerate(tool_widgets):
                for j in range(i + 1, len(tool_widgets)):
                    self.assertFalse(tw1.geometry().intersects(tool_widgets[j].geometry()), "工具条内部控件重叠")
            self.assertIn("185 mA", self.window.z_cfg_cur_label.text())
            self.assertIn("M1 120 / M2 115 mA", self.window.xy_cfg_cur_label.text())
            # 1) 个位数 ±1 步进微调
            self.window._nudge_z_cfg("HMA", 1, 50, 1000, False)
            self.window._nudge_z_cfg("XYMA", 1, 50, 1000, False)
            self.window._nudge_z_cfg("XYMS", -1, 1, 200, False)
            self.assertEqual(self.window.z_cfg_labels["HMA"][0].text(), "301 mA")
            self.assertEqual(self.window.z_cfg_labels["XYMA"][0].text(), "901 mA")
            self.assertEqual(self.window.z_cfg_labels["XYMS"][0].text(), "79 ms")
            # 2) 直接输入弹窗：越界拦截 + 个位数字键盘输入 + 快捷微调
            dlg_ma = ThresholdInputDialog("碰撞电流", 301, 50, 1000, "mA", False, self.window)
            dlg_ma.edit.setText("49")
            self.assertFalse(dlg_ma._try_accept())
            self.assertIn("50 – 1000 mA", dlg_ma.err_label.text())
            dlg_ma.edit.setText("1001")
            self.assertFalse(dlg_ma._try_accept())
            dlg_ma.pad_buttons["清空"].click()
            for ch in "687":
                dlg_ma.pad_buttons[ch].click()
            self.assertTrue(dlg_ma._try_accept())
            self.assertEqual(dlg_ma.parsed_value, 687)
            dlg_ma.deleteLater()

            dlg_ms = ThresholdInputDialog("确认时间", 79, 1, 200, "ms", False, self.window)
            dlg_ms.edit.setText("0")
            self.assertFalse(dlg_ms._try_accept())
            dlg_ms.edit.setText("201")
            self.assertFalse(dlg_ms._try_accept())
            dlg_ms.pad_buttons["清空"].click()
            dlg_ms.pad_buttons["1"].click()
            dlg_ms.pad_buttons["7"].click()
            self.assertTrue(dlg_ms._try_accept())
            self.assertEqual(dlg_ms.parsed_value, 17)
            dlg_ms.deleteLater()

            # 模拟直接输入写入边界与个位数精度并落盘保存
            self.window.z_cfg_values["HMA"] = 687
            self.window.z_cfg_values["XYMA"] = 973
            self.window.z_cfg_values["XYMS"] = 17
            self.window.z_cfg_values["HMS"] = 1
            self.window._nudge_z_cfg("SHZ", 4.5, 5.0, 30.0, True)
            self.assertEqual(self.window.z_cfg_labels["SHZ"][0].text(), "14.5 Hz")
            self.window._nudge_z_cfg("RLAG", 5.5, 0.0, 25.0, True)
            self.assertEqual(self.window.z_cfg_labels["RLAG"][0].text(), "7.5 ms")
            self.window._sync_z_cfg_labels()
            self.assertTrue(self.window.z_cfg_dirty)
            self.assertTrue(self.window.apply_z_config())
            self.assertFalse(self.window.z_cfg_dirty)
            z_cfg = self.controller.snapshot()["z_config"]
            self.assertEqual(z_cfg["HMA"], 687)
            self.assertEqual(z_cfg["XYMA"], 973)
            self.assertEqual(z_cfg["XYMS"], 17)
            self.assertEqual(z_cfg["HMS"], 1)
            self.assertAlmostEqual(z_cfg["SHZ"], 14.5, places=1)
            self.assertAlmostEqual(z_cfg["RLAG"], 7.5, places=1)
            saved = device_settings.load(self.window.settings_path)["thresholds"]
            self.assertEqual(saved["HMA"], 687)
            self.assertEqual(saved["XYMA"], 973)
            self.assertEqual(saved["XYMS"], 17)
            self.assertAlmostEqual(saved["SHZ"], 14.5, places=1)
            self.assertAlmostEqual(saved["RLAG"], 7.5, places=1)
            self.window.confirm = lambda *_: True
            self.assertTrue(self.window.home_z())
            self.window.refresh()
            self.assertIn("-56.0 mm", self.window.z_status_label.text())
            # Z 回零进行中禁用阈值应用与回零按钮
            self.controller.state["telemetry"]["ZS"] = "HOME"
            self.window.refresh()
            self.assertIn("Z 回零中", self.window.badge.text())
            self.assertFalse(self.window.z_cfg_apply_btn.isEnabled())
            self.assertFalse(self.window.z_cfg_home_btn.isEnabled())

    def test_sleep_covers_screen_and_wakes_on_touch(self):
        self.window.enter_sleep()
        self.app.processEvents()
        self.assertTrue(self.window.overlay.isVisible())
        self.assertTrue(self.controller.snapshot()["sleeping"])
        # The heartbeat keeps running while asleep, so the machine is not stopped.
        self.assertTrue(self.controller.snapshot()["telemetry_at"] > 0)
        self.window.note_activity()
        self.app.processEvents()
        self.assertFalse(self.window.overlay.isVisible())
        self.assertFalse(self.controller.snapshot()["sleeping"])
        # Motion stays locked until the operator confirms.
        self.assertTrue(self.controller.snapshot()["inhibited"])

    def test_sleep_is_blocked_while_printing_or_job_session_active(self):
        self.controller.unlock_controls()
        self.window.set_camera_tier("T1", persist=False)
        # 模拟打印运行态：触发休眠定时必须被拦截，不显示遮罩、不锁操作锁、不关摄像头
        self.controller.state["telemetry"]["PR"] = "RUN"
        self.window.enter_sleep()
        self.app.processEvents()
        self.assertFalse(self.window.overlay.isVisible())
        self.assertFalse(self.controller.snapshot()["sleeping"])
        self.assertFalse(self.controller.snapshot()["inhibited"])
        self.assertEqual(self.camera.snapshot()["tier"], "T1")
        # 模拟作业跨阶段（PR=IDLE 但 job_session_start 已激活）同样禁止休眠
        self.controller.state["telemetry"]["PR"] = "IDLE"
        self.controller.job_session_start()
        self.window.enter_sleep()
        self.app.processEvents()
        self.assertFalse(self.window.overlay.isVisible())
        self.assertFalse(self.controller.snapshot()["sleeping"])
        self.assertFalse(self.controller.snapshot()["inhibited"])
        # 作业结束后空闲态可正常进入休眠
        self.controller.job_session_end()
        self.window.enter_sleep()
        self.app.processEvents()
        self.assertTrue(self.window.overlay.isVisible())
        self.assertTrue(self.controller.snapshot()["sleeping"])
        self.window.note_activity()
        self.app.processEvents()

    def test_sleep_minutes_are_applied_and_persisted(self):
        self.window.set_sleep_minutes(10)
        self.assertEqual(self.window.sleep_minutes, 10)
        self.assertTrue(self.window.sleep_buttons[10].isChecked())

    def test_timelapse_choices_are_text_value_pairs(self):
        from mt_laser_device.ui import ChoiceDialog, TIMELAPSE_CHOICES
        for text, value in TIMELAPSE_CHOICES:
            self.assertIsInstance(text, str)
            self.assertIsInstance(value, int)
        dialog = ChoiceDialog("延时摄影间隔", TIMELAPSE_CHOICES, self.window)
        try:
            for child in dialog.findChildren(type(dialog.findChild(QPushButton))):
                self.assertIsInstance(child.text(), str)
        finally:
            dialog.deleteLater()

    def test_timelapse_button_opens_dialog_without_crashing(self):
        self.window.change_page(2)
        self.app.processEvents()
        # The interval picker must build without raising (regression: the
        # option tuples were in the wrong order and crashed QPushButton).
        from mt_laser_device.ui import ChoiceDialog, TIMELAPSE_CHOICES
        dialog = ChoiceDialog("延时摄影间隔", TIMELAPSE_CHOICES, self.window)
        self.assertIsNone(dialog.value)
        dialog.deleteLater()

    def test_hold_release_page_change_and_touch_cancel(self):
        self.window.change_page(1)
        self.window.set_mode("hold")
        b = self.window.findChildren(HoldButton)[0]
        QTest.mousePress(b, Qt.LeftButton)
        self.assertIsNotNone(self.controller.hold)
        QTest.mouseRelease(b, Qt.LeftButton)
        self.assertIsNone(self.controller.hold)
        QTest.mousePress(b, Qt.LeftButton)
        self.window.change_page(2)
        self.assertIsNone(self.controller.hold)
        self.window.change_page(1)
        QTest.mouseRelease(b, Qt.LeftButton)
        QTest.mousePress(b, Qt.LeftButton)
        self.app.sendEvent(b, QEvent(QEvent.TouchCancel))
        self.assertIsNone(self.controller.hold)
        # 触摸松手 TouchEnd（QWindow 级）、滑离按钮释放、失焦 FocusOut、以及触屏漏发 Release 导致 isDown()==False 均须可靠停机
        z_btn = [x for x in self.window.findChildren(HoldButton) if "上升" in x.text() or "下降" in x.text()][0]
        QTest.mousePress(z_btn, Qt.LeftButton)
        self.assertIsNotNone(self.controller.hold)
        self.app.sendEvent(self.window.windowHandle(), QTouchEvent(QEvent.TouchEnd))
        self.assertIsNone(self.controller.hold)
        self.assertFalse(z_btn.engaged)
        QTest.mousePress(z_btn, Qt.LeftButton)
        self.assertIsNotNone(self.controller.hold)
        QTest.mouseRelease(self.window, Qt.LeftButton)  # 模拟手指滑离按钮后在其他区域松手
        self.assertIsNone(self.controller.hold)
        self.assertFalse(z_btn.engaged)
        QTest.mousePress(z_btn, Qt.LeftButton)
        self.assertIsNotNone(self.controller.hold)
        self.app.sendEvent(z_btn, QFocusEvent(QEvent.FocusOut))
        self.assertIsNone(self.controller.hold)
        self.assertFalse(z_btn.engaged)
        QTest.mousePress(z_btn, Qt.LeftButton)
        self.assertIsNotNone(self.controller.hold)
        z_btn.setDown(False)  # 模拟 X11 触屏偶发漏发 mouseReleaseEvent 但按钮视觉已弹起
        self.window.refresh()
        self.assertIsNone(self.controller.hold)
        self.assertFalse(z_btn.engaged)

    def test_stale_status_and_emergency(self):
        self.controller._update(connection="disconnected")
        self.window.refresh()
        self.assertFalse(self.window.goto_button.isEnabled())
        self.assertTrue(all(not b.isEnabled() for b in self.window.motion_buttons))
        self.controller._update(connection="ready")
        self.window.emergency()
        self.window.refresh()
        self.assertFalse(self.window.goto_button.isEnabled())
        self.assertTrue(self.window.unlock.isVisible())

    def test_password_keyboard_mask_and_symbols(self):
        keyboard = Keyboard("", False, True, self.window)
        from PySide6.QtWidgets import QLineEdit
        self.assertEqual(keyboard.edit.echoMode(), QLineEdit.Password)
        keyboard.toggle_symbols()
        self.assertEqual(keyboard.keys[0][0].text(), "!")
        keyboard.deleteLater()

    def test_remote_shutdown_closes_modal_and_stops_controller(self):
        from unittest.mock import Mock
        from PySide6.QtWidgets import QDialog
        from mt_laser_device.shutdown import SignalShutdown
        dialog = QDialog(self.window)
        dialog.show()
        self.controller.close = Mock()
        shutdown = SignalShutdown(self.app, self.window)
        try:
            shutdown.request()
            self.assertTrue(self.window.isVisible())  # handler only sets a flag
            shutdown.poll()
            self.assertFalse(dialog.isVisible())
            self.assertFalse(self.window.isVisible())
            self.controller.close.assert_called_once()
            shutdown.poll()
            self.controller.close.assert_called_once()
        finally:
            shutdown.restore()

    def test_print_page_timelapse_default_off_and_dialogs(self):
        from mt_laser_device.print_ui import MaterialHeightDialog, RegionCalibDialog
        self.window.change_page(0)
        self.app.processEvents()
        self.window.refresh()
        pp = self.window.print_page
        # 预置样例任务加载，且延时摄影严格默认关闭
        self.assertEqual(pp.mode_stack.currentIndex(), 0)
        self.assertGreaterEqual(pp.job_list.count(), 1)
        self.assertFalse(pp.timelapse_enabled)
        self.assertFalse(pp.tl_toggle_btn.isChecked())
        self.assertIn("关", pp.tl_toggle_btn.text())
        self.assertTrue(all(not b.isEnabled() for b in pp.tl_iv_buttons.values()))
        # 勾选开启延时摄影后间隔按钮解锁
        pp.tl_toggle_btn.click()
        self.assertTrue(pp.timelapse_enabled)
        self.assertIn("开", pp.tl_toggle_btn.text())
        self.assertTrue(all(b.isEnabled() for b in pp.tl_iv_buttons.values()))

        # 定料高弹窗：厚度推算（默认空台面 -56.0 + 4.0 = -52.0）与当前 Z 锁存，已移除自动接触测高
        hdlg = MaterialHeightDialog(self.controller, self.window.hub.calibration, self.window)
        try:
            self.assertLessEqual(hdlg.width(), 1024)
            self.assertLessEqual(hdlg.height(), 600)
            self.assertFalse(hasattr(hdlg, "auto_probe_btn"))
            hdlg.apply_thickness(4.0)
            self.assertAlmostEqual(self.window.hub.calibration.get_height_state()["z_focus_mm"], -52.0, places=1)
            self.controller.state["telemetry"]["ZM"] = "-28.5"
            hdlg.latch_current()
            self.assertAlmostEqual(self.window.hub.calibration.get_height_state()["z_focus_mm"], -28.5, places=1)
        finally:
            hdlg.close()
            hdlg.deleteLater()

        # 5% 标点围栏弹窗：开光/采点/自相交拦截/合法闭合与关闭自动关光
        rdlg = RegionCalibDialog(self.controller, self.window.hub.calibration, self.window)
        try:
            self.assertLessEqual(rdlg.width(), 1024)
            self.assertLessEqual(rdlg.height(), 600)
            rdlg.aim_btn.click()
            self.assertEqual(self.controller.snapshot()["telemetry"]["AIM"], "1")
            rdlg.set_kind("polygon")
            # 构造自相交蝴蝶结 -> 必须拦截失败
            rdlg.draft_points = [[20, 20], [100, 100], [100, 20], [20, 100]]
            self.assertFalse(rdlg.commit_region())
            # 合法 L 形异形多边形 -> 必须成功保存
            rdlg.draft_points = [[10, 10], [80, 10], [80, 50], [140, 50], [140, 110], [10, 110]]
            self.assertTrue(rdlg.commit_region())
            self.assertEqual(len(self.window.hub.calibration.get_active_polygon()), 6)
        finally:
            rdlg.reject()
            rdlg.deleteLater()
        self.assertEqual(self.controller.snapshot()["telemetry"]["AIM"], "0")

        # 模拟打印态切换：进度条与实况/轨迹切换
        self.window.hub.job_queue.streamer._set_state(
            status="running", job_name="测试打印", total_segments=20, completed_segments=10, progress_pct=50.0
        )
        self.window.refresh()
        self.assertEqual(pp.mode_stack.currentIndex(), 1)
        self.assertEqual(pp.run_progress.value(), 50)
        pp._toggle_run_visual()
        self.assertTrue(pp._show_camera_in_run)
        self.window.hub.job_queue.streamer._set_state(status="idle")
        self.window.refresh()
        self.assertEqual(pp.mode_stack.currentIndex(), 0)

    def test_settings_lan_pin_and_local_maintenance_lock(self):
        self.window.change_page(3)
        self.window.tabs.setCurrentIndex(1)
        self.app.processEvents()
        self.window.refresh()
        old_pin = self.window.hub.pairing.get_pin()
        self.assertIn(old_pin, self.window.lan_pin_lbl.text())
        self.window.lan_refresh_pin_btn.click()
        new_pin = self.window.hub.pairing.get_pin()
        self.assertEqual(len(new_pin), 6)
        self.assertIn(new_pin, self.window.lan_pin_lbl.text())
        # 本地维护锁切换联动 controller
        self.assertFalse(self.controller.is_local_maintenance_locked())
        self.window.local_lock_btn.click()
        self.assertTrue(self.controller.is_local_maintenance_locked())
        self.window.refresh()
        self.assertIn("开", self.window.local_lock_btn.text())
        self.window.local_lock_btn.click()
        self.assertFalse(self.controller.is_local_maintenance_locked())

    def test_motor_pid_and_drv_dialog(self):
        from mt_laser_device.ui import MotorPidDialog
        # 复现实机严重失配状态（M1 Ki=20, Kd=1024000 vs M2 Ki=10, Kd=18000）
        self.controller.state["motor_pid"].update({
            "M1V": 1, "M1KP": 18000, "M1KI": 20, "M1KD": 1024000, "M1MS": 16,
            "M2V": 1, "M2KP": 18000, "M2KI": 10, "M2KD": 18000, "M2MS": 16,
        })
        dlg = MotorPidDialog(self.controller, self.window)
        try:
            dlg.show()
            self.app.processEvents()
            # 1. 严格适配 800×480 触屏（<= 720×440）且默认填 42 系真实出厂值 18000/10/18000
            self.assertLessEqual(dlg.width(), 720)
            self.assertLessEqual(dlg.height(), 440)
            self.assertEqual(dlg.tabs.count(), 2)
            # 1.5 像素级防重叠几何校验：4 颗 PID 预设按钮严格不重叠、不压扁、不与 live_lbl/输入框相交
            tab0 = dlg.tabs.widget(0)
            tab0_rect = tab0.rect()
            self.assertEqual(len(dlg.preset_buttons), 4)
            for i, btn in enumerate(dlg.preset_buttons):
                g = btn.geometry()
                self.assertGreaterEqual(g.height(), 32, f"PID 预设按钮被压扁: {g}")
                self.assertTrue(tab0_rect.contains(g), f"PID 预设按钮越界: {g} vs {tab0_rect}")
                self.assertFalse(g.intersects(dlg.live_lbl.geometry()), "PID 预设按钮与实况栏重叠")
                self.assertFalse(g.intersects(dlg.kp_edit.geometry()), "PID 预设按钮与输入框重叠")
                for j in range(i + 1, len(dlg.preset_buttons)):
                    self.assertFalse(g.intersects(dlg.preset_buttons[j].geometry()),
                                     f"PID 预设按钮 {i} 与 {j} 发生重叠: {g} vs {dlg.preset_buttons[j].geometry()}")
            self.assertEqual(dlg.kp_edit.text(), "18000")
            self.assertEqual(dlg.ki_edit.text(), "10")
            self.assertEqual(dlg.kd_edit.text(), "18000")
            # 2. 顶部红色失配告警检出 Ki/Kd 不一致
            dlg._sync_live()
            self.assertIn("参数不一致", dlg.mismatch_lbl.text())
            self.assertIn("Ki", dlg.mismatch_lbl.text())
            self.assertIn("Kd", dlg.mismatch_lbl.text())
            # 3. 4 组真实 42 系预设校验并应用出厂对齐，失配告警立即恢复绿色对称
            dlg._fill_pid(12000, 5, 15000)
            self.assertEqual((dlg.kp_edit.text(), dlg.ki_edit.text(), dlg.kd_edit.text()), ("12000", "5", "15000"))
            dlg._fill_pid(18000, 10, 18000)
            dlg._apply_pid_now()
            dlg._sync_live()
            self.assertIn("对称", dlg.mismatch_lbl.text())
            # 4. Tab 2 驱动诊断展示 + 切换 32 细分（自动清原点） + 临时开环测试 / 恢复闭环 FOC
            dlg.tabs.setCurrentIndex(1)
            dlg._sync_live()
            self.assertIn("FOC(闭环)", dlg.drv_info_lbl.text())
            self.assertIn("16细分", dlg.drv_info_lbl.text())
            self.assertIn("0.8°", dlg.drv_info_lbl.text())
            dlg.ms_buttons[32].click()
            dlg._sync_live()
            snap = self.controller.snapshot()
            self.assertEqual(snap["motor_drv"]["M1MS"], 32)
            self.assertEqual(snap["telemetry"]["ORG"], "0")
            self.assertIn("32细分", dlg.drv_info_lbl.text())
            dlg.open_loop_btn.click()
            dlg._sync_live()
            self.assertEqual(self.controller.snapshot()["motor_drv"]["M1PM"], 1)
            self.assertIn("OPEN(开环)", dlg.drv_info_lbl.text())
            dlg.closed_loop_btn.click()
            dlg._sync_live()
            self.assertEqual(self.controller.snapshot()["motor_drv"]["M1PM"], 2)
            self.assertIn("FOC(闭环)", dlg.drv_info_lbl.text())
            # 5. 旧固件 MDRV!=1 时自动降级禁用 Tab 2 操作并提示升级
            self.controller.state["info"]["MDRV"] = "0"
            dlg._sync_live()
            self.assertIn("请先升级固件", dlg.drv_info_lbl.text())
            self.assertFalse(dlg.open_loop_btn.isEnabled())
            self.assertFalse(dlg.closed_loop_btn.isEnabled())
            self.assertFalse(dlg.ms_buttons[32].isEnabled())
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_phase_lag_calib_dialog_and_rbl_apply(self):
        from mt_laser_device.ui import PhaseLagCalibDialog, SkewCalibDialog, MotorPidDialog, TouchInput
        self.window.change_page(3)
        self.window.tabs.setCurrentIndex(3)
        self.app.processEvents()
        self.window.refresh()
        # 校验三大校准/调参弹窗所有输入框均为 TouchInput，点击可弹出触屏虚拟数字键盘
        sdlg = SkewCalibDialog(0.0, self.window)
        mdlg = MotorPidDialog(self.controller, self.window)
        try:
            for ed in (sdlg.ac_edit, sdlg.bd_edit, sdlg.w_edit, sdlg.h_edit,
                       mdlg.kp_edit, mdlg.ki_edit, mdlg.kd_edit):
                self.assertIsInstance(ed, TouchInput)
                self.assertTrue(ed.isReadOnly())
        finally:
            sdlg.close(); sdlg.deleteLater()
            mdlg.close(); mdlg.deleteLater()

        # 验证虚拟数字键盘按钮均为 NoFocus，点按首数字自动覆盖已选中的初始值
        kb = Keyboard("30", True, False, self.window, title="低速 v1")
        try:
            self.assertIn("低速 v1", kb.windowTitle())
            for btn, _ in kb.keys:
                self.assertEqual(btn.focusPolicy(), Qt.NoFocus)
            kb.keys[0][0].click()  # 点击 '7' 应直接覆盖已全选的 "30" -> "7"
            self.assertEqual(kb.edit.text(), "7")
        finally:
            kb.close()
            kb.deleteLater()

        dlg = PhaseLagCalibDialog(current_rlag=2.0, current_rbl=0.0, parent=self.window)
        try:
            self.assertLessEqual(dlg.width(), 720)
            self.assertLessEqual(dlg.height(), 440)
            for ed in (dlg.v1_edit, dlg.d1_edit, dlg.v2_edit, dlg.d2_edit, dlg.rlag_edit, dlg.rbl_edit):
                self.assertIsInstance(ed, TouchInput)
                self.assertTrue(ed.isReadOnly())
            # 模拟触屏点击输入框触发 open_keyboard
            opened = []
            dlg.d1_edit.open_keyboard = lambda: opened.append("d1")
            QTest.mousePress(dlg.d1_edit, Qt.LeftButton)
            self.assertEqual(opened, ["d1"])

            dlg.mode_chk.setChecked(False)
            dlg.v1_edit.setText("30")
            dlg.d1_edit.setText("0.64")
            dlg.v2_edit.setText("60")
            dlg.d2_edit.setText("1.00")
            self.assertEqual(dlg.rlag_edit.text(), "6.0")
            self.assertEqual(dlg.rbl_edit.text(), "0.28")
            dlg._accept_values()
            self.assertAlmostEqual(dlg.result_rlag, 6.0, places=1)
            self.assertAlmostEqual(dlg.result_rbl, 0.28, places=2)
        finally:
            dlg.close()
            dlg.deleteLater()

        # 填入并应用后应写入 controller 并更新独立状态徽标
        self.window.z_cfg_values["RLAG"] = 6.0
        self.window.z_cfg_values["RBL"] = 0.28
        self.window.z_cfg_dirty = True
        self.assertTrue(self.window.apply_z_config())
        self.window.refresh()
        z_cfg = self.controller.snapshot()["z_config"]
        self.assertAlmostEqual(z_cfg["RLAG"], 6.0, places=1)
        self.assertAlmostEqual(z_cfg["RBL"], 0.28, places=2)
        self.assertIn("回差 0.28 mm", self.window.xy_cfg_status_box.text())

    def test_real_cloud_offline_banner_and_recovery_in_touch_ui(self):
        """验证 RDK 触屏 UI 在真实云端离线时唤醒黑屏、亮紫红横幅与胶囊，恢复在线后亮绿横幅并自动收起。"""
        alert_box = [None]
        orig_get_alert = self.window.hub.get_cloud_link_alert
        self.window.hub.get_cloud_link_alert = lambda: alert_box[0]
        try:
            # 先模拟进入休眠遮罩
            self.window.overlay.show()
            self.assertTrue(self.window.overlay.isVisible())

            # 触发真实离线告警 -> 自动唤醒遮罩、显示紫红横幅与「云端离线」胶囊
            alert_box[0] = {
                "state": "offline",
                "pdm_code": "离线自治",
                "badge_text": "云端离线",
                "banner_bg": "#6b21a8",
                "banner_border": "#d8b4fe",
                "banner_title": "云端链路已离线 · 边缘自治运行中（已断联 12s）",
                "banner_sub": "本地操控与安全保护正常（不锁电机） · 离线缓存 3 条待补传",
            }
            self.window.refresh()
            self.assertFalse(self.window.overlay.isVisible())
            self.assertTrue(self.window.fault_banner.isVisible())
            self.assertIn("云端链路已离线", self.window.fault_banner_title.text())
            self.assertEqual(self.window.fault_banner_code.text(), "离线自治")
            self.assertIn("云端离线", self.window.badge.text())
            self.assertIn("云端链路已离线", self.window.message.text())

            # 恢复在线 -> 切换绿色重连提示横幅、胶囊回到空闲
            alert_box[0] = {
                "state": "recovered",
                "pdm_code": "已重连",
                "badge_text": None,
                "banner_bg": "#15803d",
                "banner_border": "#86efac",
                "banner_title": "云端链路已恢复在线 · 64珠灯环已归绿",
                "banner_sub": "边缘断网续传已触发",
            }
            self.window.refresh()
            self.assertTrue(self.window.fault_banner.isVisible())
            self.assertIn("已恢复在线", self.window.fault_banner_title.text())
            self.assertEqual(self.window.fault_banner_code.text(), "已重连")
            self.assertIn("设备空闲", self.window.badge.text())

            # 恢复提示超时后横幅自动隐藏
            alert_box[0] = None
            self.window.refresh()
            self.assertFalse(self.window.fault_banner.isVisible())
        finally:
            self.window.hub.get_cloud_link_alert = orig_get_alert


if __name__ == "__main__":
    unittest.main()
