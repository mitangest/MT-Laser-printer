#!/usr/bin/env python3
"""Start the native USB device panel (no HTTP server or BLE)."""
import argparse
import os
import sys
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="explicit STM32 App USB port")
    parser.add_argument("--serial-number", help="bind to this MCU USB serial number")
    parser.add_argument("--windowed", action="store_true", help="1024x600 development window")
    parser.add_argument("--preview", action="store_true", help="offline UI fixture; no hardware operations")
    parser.add_argument("--screenshots", type=Path, help="with --preview: export all four pages, then exit")
    args = parser.parse_args(argv)
    if args.screenshots and not args.preview:
        parser.error("--screenshots requires --preview")
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtGui import QFont, QFontDatabase
    from PySide6.QtWidgets import QApplication
    from mt_laser_device.ui import MainWindow
    from mt_laser_device.controller import DeviceController
    from mt_laser_device.instance import InstanceLock
    from mt_laser_device.preview import PreviewController, PreviewNetworkManager
    app = QApplication(sys.argv[:1])
    available_fonts = QFontDatabase.families()
    families = ("Microsoft YaHei UI", "Noto Sans CJK SC", "Noto Sans SC") if os.name == "nt" else ("Noto Sans CJK SC", "Noto Sans SC")
    for family in families:
        if family in available_fonts:
            app.setFont(QFont(family, 10))
            break
    app.setApplicationName("MT Laser Device")
    lock = None
    if not args.preview:
        lock = InstanceLock()
        lock.__enter__()
    controller = PreviewController() if args.preview else DeviceController(args.serial_number, args.port)
    window = MainWindow(controller, PreviewNetworkManager() if args.preview else None,
                        preview=args.preview, windowed=args.windowed or bool(args.screenshots))
    window.show()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
        names = ["control", "device", "wifi", "maintenance"]
        def capture(index=0):
            window.change_page(index)
            def save():
                window.grab().toImage().scaled(1024, 600, Qt.IgnoreAspectRatio, Qt.SmoothTransformation).save(str(args.screenshots / (names[index] + ".png")))
                if index + 1 < len(names):
                    capture(index + 1)
                else:
                    window.close()
                    app.quit()
            QTimer.singleShot(500, save)
        QTimer.singleShot(200, capture)
    try:
        return app.exec()
    finally:
        controller.close()
        if lock:
            lock.__exit__()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"设备面板启动失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
