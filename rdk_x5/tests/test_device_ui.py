import os
import sys
import unittest
from pathlib import Path
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).parents[1]))
try:
    from PySide6.QtCore import Qt, QEvent
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from mt_laser_device.ui import MainWindow, HoldButton, Keyboard
    from mt_laser_device.preview import PreviewController, PreviewNetworkManager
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
        self.window = MainWindow(self.controller, PreviewNetworkManager(), True, True)
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def test_four_pages_and_screen_size(self):
        self.assertEqual(self.window.pages.count(), 4)
        self.assertEqual((self.window.width(), self.window.height()), (1024, 600))
        for index in range(4):
            self.window.change_page(index)
            self.app.processEvents()
            self.assertEqual(self.window.pages.currentIndex(), index)
        for b in self.window.findChildren(HoldButton):
            self.assertGreaterEqual(b.height(), 50)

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


if __name__ == "__main__":
    unittest.main()
