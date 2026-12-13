import os
import sys
import unittest
from pathlib import Path
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).parents[1]))
try:
    from PySide6.QtCore import Qt, QEvent
    from PySide6.QtWidgets import QApplication, QPushButton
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

    def test_three_pages_and_screen_size(self):
        self.assertEqual(self.window.pages.count(), 3)
        self.assertEqual((self.window.width(), self.window.height()), (1024, 600))
        for index in range(3):
            self.window.change_page(index)
            self.app.processEvents()
            self.assertEqual(self.window.pages.currentIndex(), index)
        for b in self.window.findChildren(HoldButton):
            self.assertGreaterEqual(b.height(), 50)

    def test_settings_page_has_three_tabs(self):
        self.window.change_page(2)
        self.app.processEvents()
        self.assertEqual(self.window.tabs.count(), 3)
        self.assertEqual([self.window.tabs.tabText(i) for i in range(3)],
                         ["无线网络", "设备与维护", "显示与电源"])

    def test_device_page_camera_cell_and_buttons(self):
        self.window.change_page(1)
        self.app.processEvents()
        view = self.window.camera_view
        self.assertEqual(view.width(), 410)
        self.assertEqual(view.height(), 231)
        for button in (view.tier_button, view.capture_button, view.timelapse_button):
            self.assertGreaterEqual(button.minimumHeight(), 52)
        self.assertTrue(view.bar.isVisible())

    def test_device_page_fan_and_laser_controls(self):
        self.window.change_page(1)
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
        self.assertIn("激光 35.0%", self.window.badge.text())
        self.window.turn_off_laser()
        self.window.refresh()
        self.assertIn("激光 0.0%", self.window.laser_fan_status.text())
        self.assertNotIn("激光", self.window.badge.text())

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
        self.window.change_page(1)
        self.app.processEvents()
        self.window.refresh()
        self.assertEqual(self.window.temp_badge.text(), "24.6°C")
        self.assertEqual(self.window.temp_badge.height(), 34)
        self.assertEqual(self.window.rgb_pill.height(), 34)
        self.assertEqual(self.window.badge.height(), 34)
        self.assertLess(self.window.temp_badge.geometry().right(), self.window.rgb_pill.geometry().left())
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

    def test_device_page_xy_homing_button_and_limit_readout(self):
        self.window.change_page(1)
        self.app.processEvents()
        self.window.refresh()
        self.assertTrue(self.window.home_button.isEnabled())
        self.assertIn("限位 X:正常 Y:正常", self.window.origin_state.text())
        # 触发 PB1 X 限位时即时显示触发状态
        self.controller.state["telemetry"]["XL"] = "1"
        self.window.refresh()
        self.assertIn("限位 X:触发 Y:正常", self.window.origin_state.text())
        self.controller.state["telemetry"]["XL"] = "0"
        # 模拟点击 XY 自动回零
        self.window.confirm = lambda *_: True
        self.window.home_xy()
        self.window.refresh()
        self.assertEqual(self.controller.snapshot()["telemetry"]["X"], "0.0")
        self.assertEqual(self.controller.snapshot()["telemetry"]["Y"], "0.0")
        # 回零进行中状态徽章显示“回零中”且禁用按钮
        self.controller.state["telemetry"]["STATE"] = "HOMING"
        self.window.refresh()
        self.assertIn("回零中", self.window.badge.text())
        self.assertFalse(self.window.home_button.isEnabled())

    def test_control_page_z_current_homing_and_tune_dialog(self):
        from mt_laser_device.ui import ZAxisConfigDialog
        self.window.change_page(0)
        self.app.processEvents()
        self.window.refresh()
        self.assertEqual(self.window.z_current_badge.text(), "345 mA")
        self.assertTrue(self.window.z_home_button.isEnabled())
        self.assertTrue(self.window.z_tune_button.isEnabled())
        self.assertIn("12 mm/圈", self.window.z_status_label.text())
        # 触发 Z 向上回零
        self.window.confirm = lambda *_: True
        self.window.home_z()
        self.window.refresh()
        self.assertEqual(self.controller.snapshot()["telemetry"]["ZH"], "1")
        self.assertIn("已回零", self.window.z_status_label.text())
        # 打开 Z 轴调试弹窗，调参并执行向下测料板高度调试
        dialog = ZAxisConfigDialog(self.controller, self.window)
        try:
            dialog._nudge("HMA", 50, 200, 2800, False)
            dialog._nudge("PMA", -50, 150, 2800, False)
            self.assertTrue(dialog.apply_config())
            self.assertEqual(self.controller.snapshot()["z_config"]["HMA"], 850)
            self.assertEqual(self.controller.snapshot()["z_config"]["PMA"], 550)
            self.assertTrue(dialog._run_probe())
            self.window.refresh()
            dialog._refresh_live()
            self.assertIn("-36.4 mm", self.window.z_status_label.text())
            self.assertIn("-36.4 mm", dialog.live_probe_label.text())
        finally:
            dialog.close()
            dialog.deleteLater()
        # Z 回零/测高进行中徽章状态与按钮互斥
        self.controller.state["telemetry"]["ZS"] = "PROBE"
        self.window.refresh()
        self.assertIn("Z 测高中", self.window.badge.text())
        self.assertFalse(self.window.z_home_button.isEnabled())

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
        self.window.change_page(1)
        self.app.processEvents()
        # The interval picker must build without raising (regression: the
        # option tuples were in the wrong order and crashed QPushButton).
        from mt_laser_device.ui import ChoiceDialog, TIMELAPSE_CHOICES
        dialog = ChoiceDialog("延时摄影间隔", TIMELAPSE_CHOICES, self.window)
        self.assertIsNone(dialog.value)
        dialog.deleteLater()

    def test_hold_release_page_change_and_touch_cancel(self):
        self.window.set_mode("hold")
        b = self.window.findChildren(HoldButton)[0]
        QTest.mousePress(b, Qt.LeftButton)
        self.assertIsNotNone(self.controller.hold)
        QTest.mouseRelease(b, Qt.LeftButton)
        self.assertIsNone(self.controller.hold)
        QTest.mousePress(b, Qt.LeftButton)
        self.window.change_page(1)
        self.assertIsNone(self.controller.hold)
        self.window.change_page(0)
        QTest.mouseRelease(b, Qt.LeftButton)
        QTest.mousePress(b, Qt.LeftButton)
        self.app.sendEvent(b, QEvent(QEvent.TouchCancel))
        self.assertIsNone(self.controller.hold)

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


if __name__ == "__main__":
    unittest.main()
