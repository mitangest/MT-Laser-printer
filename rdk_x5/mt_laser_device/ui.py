"""1024x600 native touch panel. No embedded browser or network server."""
from __future__ import annotations
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QEvent, Signal
from PySide6.QtGui import QFont, QCursor
from PySide6.QtWidgets import (
    QApplication, QWidget, QMainWindow, QFrame, QLabel, QPushButton, QVBoxLayout,
    QHBoxLayout, QGridLayout, QStackedWidget, QButtonGroup, QListWidget,
    QListWidgetItem, QLineEdit, QDialog, QDialogButtonBox, QFileDialog,
    QMessageBox, QProgressBar, QPlainTextEdit, QSizePolicy, QTabWidget, QSlider,
)
from .camera_view import CameraView
from .timelapse import TimelapseController
from .wifi import NetworkManager
from . import settings as device_settings


STYLE = """
QWidget { font-size: 16px; color: #223640; }
QMainWindow, #shell { background: #edf2f3; }
#sidebar { background: #152e36; }
#brand { color: #eaf7f3; font-size: 20px; font-weight: 700; }
#brandSub { color: #9eb7bb; font-size: 12px; }
#sidebar QPushButton { color: #b6cbd0; background: transparent; border: none;
                      border-radius: 10px; text-align: left; padding-left: 18px; min-height: 55px; }
#sidebar QPushButton:checked { color: white; background: #28535a; font-weight: 700; }
#sidebar QPushButton:hover { background: #21434c; }
#header { background: #ffffff; border-bottom: 1px solid #dce5e7; }
#title { font-size: 23px; font-weight: 700; }
#subtitle, #muted { color: #75868c; font-size: 13px; }
#card { background: white; border: 1px solid #dce5e7; border-radius: 12px; }
#value { font-size: 29px; font-weight: 700; color: #1b4c53; }
#cardTitle { font-weight: 600; font-size: 16px; }
QPushButton { background: #f0f5f6; border: 1px solid #d4e1e3; border-radius: 9px;
              padding: 7px 13px; min-height: 38px; }
QPushButton:hover { background: #e3eef0; }
QPushButton:pressed { background: #c6e2dd; }
QPushButton:disabled { color: #9da9ad; background: #f2f4f4; border-color: #e7ecec; }
QPushButton:checked { color: #136954; background: #d8efe7; border: 1px solid #67ad99; }
QPushButton#primary { background: #247c69; color: white; border: none; font-weight: 600; }
QPushButton#primary:disabled { background: #baccc6; color: #f0f5f3; }
QPushButton#stop { background: #fff1db; color: #83551c; border: 1px solid #edd0a0; font-weight: 700; }
QPushButton#estop { background: #b33d42; color: white; border: none; font-weight: 700; }
QPushButton#jog { font-size: 23px; font-weight: 600; min-height: 45px; }
#footer { background: white; border-top: 1px solid #dce5e7; }
#badge { color: #28755f; background: #e2f3eb; border-radius: 12px; padding: 5px 12px; font-size: 13px; }
QLineEdit { border: 1px solid #c7d7da; background: white; border-radius: 8px; padding: 10px; font-size: 19px; }
QListWidget { background: white; border: none; outline: none; }
QListWidget::item { border-bottom: 1px solid #e7eeee; padding: 12px 8px; min-height: 36px; }
QListWidget::item:selected { color: #166852; background: #e0f0eb; }
QPlainTextEdit { background: #f6f9f9; border: 1px solid #dce5e7; border-radius: 8px; font-size: 13px; }
QProgressBar { border: none; background: #e6eeed; border-radius: 6px; height: 15px; text-align: center; font-size: 12px; }
QProgressBar::chunk { background: #3b9e84; border-radius: 6px; }
QDialog { background: #edf2f3; }
#camera { background: #10181c; border-radius: 12px; border: 1px solid #dce5e7; }
#cameraImage { background: #10181c; color: #7d8f96; font-size: 13px; }
#cameraBar { background: rgba(12, 22, 26, 205); border-top: 1px solid #2c4149; }
#cameraStatus { color: #e6f2ee; font-size: 13px; }
QPushButton#cameraButton { background: rgba(240, 245, 246, 235); min-width: 56px; }
QTabWidget::pane { border: 1px solid #dce5e7; border-radius: 12px; background: white; top: -1px; }
QTabBar::tab { background: #f0f5f6; border: 1px solid #d4e1e3; border-bottom-left-radius: 9px;
               border-bottom-right-radius: 9px; min-width: 110px; min-height: 46px;
               padding: 6px 18px; font-size: 16px; color: #75868c; }
QTabBar::tab:selected { background: white; color: #136954; font-weight: 700; border: 1px solid #67ad99; }
#sleepOverlay { background: #000000; }
QSlider::groove:horizontal { height: 12px; background: #dce5e7; border-radius: 6px; }
QSlider::sub-page:horizontal { background: #d46b27; border-radius: 6px; }
QSlider::handle:horizontal { background: #ffffff; border: 2px solid #c25a19;
                             width: 26px; height: 26px; margin: -8px 0; border-radius: 14px; }
QSlider::handle:horizontal:disabled { border-color: #b7c4c7; background: #eef2f3; }
QPushButton#laserOff { background: #fff1db; color: #83551c; border: 1px solid #edd0a0; font-weight: 600; }
QPushButton#laserApply { background: #c75b1a; color: white; border: none; font-weight: 600; }
QPushButton#laserApply:disabled { background: #d6c3b6; color: #f6f2ef; }
QPushButton#fanToggle:checked { color: white; background: #247c69; border: none; font-weight: 600; }
QLineEdit#compactInput { padding: 4px 6px; font-size: 17px; }
"""

PAGE_TITLES = ("基础控制", "设备设置", "系统设置")
PAGE_SUBTITLES = ("手动调整位置，设置工作原点", "监控、原点、电机与激光风扇", "网络、维护与电源")
CELL_CAMERA = (410, 231)
CELL_TOP = (414, 231)
CELL_BOTTOM = (410, 176)
CELL_BOTTOM_RIGHT = (414, 176)
SLEEP_CHOICES = (1, 5, 10, 30, 0)
TIMELAPSE_CHOICES = (("5 秒", 5), ("15 秒", 15), ("30 秒", 30), ("1 分钟", 60), ("5 分钟", 300))


def label(text, name=None, wrap=False):
    widget = QLabel(text)
    if name:
        widget.setObjectName(name)
    widget.setWordWrap(wrap)
    return widget


def button(text, callback=None, name=None):
    widget = QPushButton(text)
    widget.setCursor(Qt.PointingHandCursor)
    if callback:
        widget.clicked.connect(callback)
    if name:
        widget.setObjectName(name)
    return widget


def card():
    widget = QFrame()
    widget.setObjectName("card")
    layout = QVBoxLayout(widget)
    layout.setContentsMargins(16, 13, 16, 13)
    layout.setSpacing(10)
    return widget, layout


class TouchInput(QLineEdit):
    changed = Signal(str)

    def __init__(self, value="", parent=None, numeric=True, secret=False):
        super().__init__(value, parent)
        self.numeric, self.secret = numeric, secret
        self.setReadOnly(True)
        if secret:
            self.setEchoMode(QLineEdit.Password)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if self.isEnabled():
            self.open_keyboard()

    def open_keyboard(self):
        dialog = Keyboard(self.text(), self.numeric, self.secret, self.window())
        if dialog.exec() == QDialog.Accepted:
            self.setText(dialog.edit.text())
            self.changed.emit(self.text())
        dialog.edit.clear()
        dialog.deleteLater()


class Keyboard(QDialog):
    def __init__(self, value, numeric, secret, parent):
        super().__init__(parent)
        self.setWindowTitle("输入数值" if numeric else "输入 Wi-Fi 密码")
        self.setFixedSize(450 if numeric else 900, 460)
        self.upper = False
        self.symbols = False
        layout = QVBoxLayout(self)
        self.edit = QLineEdit(value)
        self.edit.setEchoMode(QLineEdit.Password if secret else QLineEdit.Normal)
        self.edit.setMaxLength(12 if numeric else 64)
        layout.addWidget(self.edit)
        self.edit.selectAll()
        grid = QGridLayout()
        rows = ["789", "456", "123", "-0."] if numeric else ["1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm"]
        self.keys = []
        for row, chars in enumerate(rows):
            for col, char in enumerate(chars):
                key = button(char)
                key.setMinimumHeight(40)
                key.clicked.connect(lambda checked=False, k=key: self.edit.insert(k.text()))
                grid.addWidget(key, row, col)
                self.keys.append((key, char))
        layout.addLayout(grid)
        tools = QHBoxLayout()
        if not numeric:
            tools.addWidget(button("大小写", self.toggle_case))
            tools.addWidget(button("符号", self.toggle_symbols))
            tools.addWidget(button("空格", lambda: self.edit.insert(" ")))
        if secret:
            show = button("显示密码")
            show.setCheckable(True)
            show.toggled.connect(lambda on: self.edit.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
            tools.addWidget(show)
        tools.addWidget(button("退格", self.edit.backspace))
        tools.addWidget(button("清空", self.edit.clear))
        layout.addLayout(tools)
        actions = QHBoxLayout()
        actions.addWidget(button("取消", self.reject))
        actions.addWidget(button("确定", self.accept, "primary"))
        layout.addLayout(actions)
        self.edit.returnPressed.connect(self.accept)

    def toggle_case(self):
        self.upper = not self.upper
        self._keys()

    def toggle_symbols(self):
        self.symbols = not self.symbols
        self._keys()

    def _keys(self):
        symbols = "!@#$%^&*()_+-=[]{};:'\",.<>/?\\|`~"
        for i, (key, char) in enumerate(self.keys):
            key.setText(symbols[i % len(symbols)] if self.symbols else char.upper() if self.upper else char)


class ChoiceDialog(QDialog):
    """Touch friendly option picker."""

    def __init__(self, title, options, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setFixedSize(560, 320)
        self.value = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        grid = QGridLayout()
        grid.setSpacing(12)
        for index, (text, value) in enumerate(options):
            item = button(text, lambda checked=False, v=value: self.choose(v))
            item.setMinimumHeight(56)
            grid.addWidget(item, index // 2, index % 2)
        layout.addLayout(grid)
        layout.addWidget(button("取消", self.reject))

    def choose(self, value):
        self.value = value
        self.accept()


class HoldButton(QPushButton):
    begun = Signal()
    ended = Signal()

    def __init__(self, text):
        super().__init__(text)
        self.setObjectName("jog")
        self.engaged = False
        self.setAutoRepeat(False)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.isEnabled():
            self.engaged = True
            self.begun.emit()
        super().mousePressEvent(event)

    def release_control(self):
        if self.engaged:
            self.engaged = False
            self.ended.emit()

    def mouseReleaseEvent(self, event):
        self.release_control()
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        self.release_control()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.release_control()
        super().hideEvent(event)

    def event(self, event):
        if event.type() in (QEvent.TouchCancel, QEvent.UngrabMouse) and hasattr(self, "engaged"):
            self.release_control()
        return super().event(event)


class MainWindow(QMainWindow):
    def __init__(self, controller, wifi=None, preview=False, windowed=False,
                 camera=None, sleep_minutes=5):
        super().__init__()
        self.controller = controller
        self.wifi = wifi or NetworkManager()
        self.preview = preview
        self.camera = camera
        self.timelapse = TimelapseController(camera) if camera is not None else None
        self.sleep_minutes = sleep_minutes
        self.camera_tier = "T1"
        self.settings_path = None
        self.last_frame_stamp = None
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="wifi")
        self.wifi_future = None
        self.wifi_action = ""
        self.networks = []
        self.network_status = []
        self.next_wifi_refresh = 0.0
        self.held = None
        self.motion_buttons = []
        self.mode = "step"
        self.step_size = 1
        self.rpm = 20
        self.file_path = None
        self.setWindowTitle("MT Laser · 设备控制")
        self.resize(1024, 600)
        self.setMinimumSize(1024, 600)
        self.setStyleSheet(STYLE)
        shell = QWidget()
        shell.setObjectName("shell")
        self.setCentralWidget(shell)
        outer = QHBoxLayout(shell)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(148)
        nav = QVBoxLayout(side)
        nav.setContentsMargins(14, 25, 14, 18)
        nav.setSpacing(12)
        nav.addWidget(label("MT LASER", "brand"))
        nav.addWidget(label("设备控制终端", "brandSub"))
        nav.addSpacing(30)
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        for i, title in enumerate(PAGE_TITLES):
            b = button(title, lambda checked=False, page=i: self.change_page(page))
            b.setCheckable(True)
            self.nav_group.addButton(b, i)
            nav.addWidget(b)
        self.nav_group.button(0).setChecked(True)
        nav.addStretch()
        nav.addWidget(label("RDK X5\nUSB DIRECT", "brandSub"))
        outer.addWidget(side)
        content = QVBoxLayout()
        content.setSpacing(0)
        outer.addLayout(content, 1)
        header = QFrame()
        header.setObjectName("header")
        header.setFixedHeight(72)
        h = QHBoxLayout(header)
        h.setContentsMargins(22, 10, 22, 10)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        self.title = label(PAGE_TITLES[0], "title")
        self.subtitle = label(PAGE_SUBTITLES[0], "subtitle")
        titles.addWidget(self.title)
        titles.addWidget(self.subtitle)
        h.addLayout(titles)
        h.addStretch()
        self.badge = label("等待连接", "badge")
        h.addWidget(self.badge)
        content.addWidget(header)
        self.pages = QStackedWidget()
        content.addWidget(self.pages, 1)
        self.pages.addWidget(self.control_page())
        self.pages.addWidget(self.device_page())
        self.pages.addWidget(self.settings_page())
        if self.camera is not None:
            self.camera_tier = self.camera.snapshot().get("tier", "T1")
        footer = QFrame()
        footer.setObjectName("footer")
        footer.setFixedHeight(77)
        f = QHBoxLayout(footer)
        f.setContentsMargins(20, 10, 20, 10)
        self.message = label("等待 STM32 USB 设备", "muted", True)
        self.message.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        f.addWidget(self.message, 1)
        self.unlock = button("允许操作", self.unlock_controls)
        f.addWidget(self.unlock)
        self.stop_button = button("停止运动", self.stop_all, "stop")
        self.stop_button.setFixedWidth(120)
        f.addWidget(self.stop_button)
        estop = button("急停", self.emergency, "estop")
        estop.setFixedWidth(135)
        estop.setMinimumHeight(43)
        f.addWidget(estop)
        content.addWidget(footer)

        self.overlay = QWidget(self)
        self.overlay.setObjectName("sleepOverlay")
        self.overlay.hide()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(100)
        self.idle = QTimer(self)
        self.idle.setSingleShot(True)
        self.idle.timeout.connect(self.enter_sleep)
        self.reset_idle()
        QApplication.instance().installEventFilter(self)
        self.controller.pulse()
        self.controller.start()
        self.set_camera_tier(self.camera_tier, persist=False)
        self.set_sleep_minutes(self.sleep_minutes, persist=False)
        self.refresh()
        if not windowed:
            self.showFullScreen()

    def page(self):
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)
        return w, layout

    # ------------------------------------------------------------------ pages
    def control_page(self):
        page, layout = self.page()
        coords = QHBoxLayout()
        self.coords = {}
        for axis, unit in (("X", "mm"), ("Y", "mm"), ("ZT", "圈")):
            box, items = card()
            row = QHBoxLayout()
            row.addWidget(label("Z 位置" if axis == "ZT" else axis + " 位置", "muted"))
            row.addStretch()
            row.addWidget(label(unit, "muted"))
            items.addLayout(row)
            self.coords[axis] = label("—", "value")
            items.addWidget(self.coords[axis])
            coords.addWidget(box)
        layout.addLayout(coords)
        body = QHBoxLayout()
        xy, xy_layout = card()
        xy_layout.addWidget(label("XY 工作台", "cardTitle"))
        pad = QGridLayout()
        pad.setSpacing(7)
        for text, direction, row, col in [("Y−", "U", 0, 1), ("X−", "L", 1, 0), ("X+", "R", 1, 2), ("Y+", "D", 2, 1)]:
            b = HoldButton(text)
            b.begun.connect(lambda d=direction, btn=b: self.jog_press(btn, "XY", d))
            b.ended.connect(self.release_hold)
            self.motion_buttons.append(b)
            pad.addWidget(b, row, col)
        pad.addWidget(button("停止", self.stop_all), 1, 1)
        xy_layout.addLayout(pad)
        body.addWidget(xy, 3)
        z, z_layout = card()
        z_layout.addWidget(label("Z 轴升降", "cardTitle"))
        for text, direction in [("↑  按住上升", "U"), ("↓  按住下降", "D")]:
            b = HoldButton(text)
            b.begun.connect(lambda d=direction, btn=b: self.jog_press(btn, "Z", d))
            b.ended.connect(self.release_hold)
            self.motion_buttons.append(b)
            z_layout.addWidget(b)
        z_layout.addWidget(label("松手即停止 · 当前以圈计量", "muted"))
        body.addWidget(z, 2)
        layout.addLayout(body, 1)
        options = QHBoxLayout()
        self.mode_group = QButtonGroup(self)
        for text, value in [("单步", "step"), ("按住", "hold")]:
            b = button(text, lambda checked=False, v=value: self.set_mode(v))
            b.setCheckable(True)
            b.setChecked(value == "step")
            self.mode_group.addButton(b)
            options.addWidget(b)
        self.step_button = button("步长 1 mm", self.cycle_step)
        options.addWidget(self.step_button)
        self.speed_button = button("低速", self.cycle_speed)
        options.addWidget(self.speed_button)
        self.origin_status = label("原点未设置", "muted")
        options.addWidget(self.origin_status)
        layout.addLayout(options)
        return page

    def device_page(self):
        page, layout = self.page()
        grid = QGridLayout()
        grid.setSpacing(12)

        self.camera_view = CameraView()
        self.camera_view.setFixedSize(*CELL_CAMERA)
        self.camera_view.tierRequested.connect(self.toggle_camera_tier)
        self.camera_view.captureRequested.connect(self.camera_capture)
        self.camera_view.timelapseRequested.connect(self.camera_timelapse)
        grid.addWidget(self.camera_view, 0, 0)

        origin, items = card()
        origin.setFixedSize(*CELL_TOP)
        items.setSpacing(8)
        origin_head = QHBoxLayout()
        origin_head.addWidget(label("工作原点与电机", "cardTitle"))
        origin_head.addStretch()
        self.motor_status = label("等待设备状态", "muted")
        origin_head.addWidget(self.motor_status)
        items.addLayout(origin_head)
        origin_buttons = QHBoxLayout()
        origin_buttons.setSpacing(8)
        for text, mode in [("设 XY 原点", "XY"), ("设 Z 零点", "Z"), ("清除标定", "CLEAR")]:
            b = button(text, lambda checked=False, m=mode: self.set_origin(m))
            self.motion_buttons.append(b)
            origin_buttons.addWidget(b)
        items.addLayout(origin_buttons)
        motor_buttons = QHBoxLayout()
        motor_buttons.setSpacing(8)
        for text, value in [("使能电机", True), ("松开电机", False)]:
            b = button(text, lambda checked=False, v=value: self.set_enabled(v))
            self.motion_buttons.append(b)
            motor_buttons.addWidget(b)
        items.addLayout(motor_buttons)
        self.origin_state = label("XY 原点：未设置 · 设原点不自动回零", "muted")
        items.addWidget(self.origin_state)
        grid.addWidget(origin, 0, 1)

        aux, items = card()
        aux.setFixedSize(*CELL_BOTTOM)
        items.setSpacing(8)
        aux_head = QHBoxLayout()
        aux_head.addWidget(label("激光与排烟风扇", "cardTitle"))
        aux_head.addStretch()
        self.laser_fan_status = label("等待设备状态", "muted")
        aux_head.addWidget(self.laser_fan_status)
        items.addLayout(aux_head)
        slider_row = QHBoxLayout()
        slider_row.setSpacing(8)
        self.laser_slider = QSlider(Qt.Horizontal)
        self.laser_slider.setRange(0, 1000)
        self.laser_slider.setSingleStep(10)
        self.laser_slider.setPageStep(50)
        self.laser_slider.setValue(0)
        self.laser_slider.setMinimumHeight(34)
        self.laser_slider.valueChanged.connect(self._laser_slider_changed)
        slider_row.addWidget(self.laser_slider, 1)
        self.laser_input = TouchInput("0.0")
        self.laser_input.setObjectName("compactInput")
        self.laser_input.setFixedWidth(82)
        self.laser_input.setAlignment(Qt.AlignCenter)
        self.laser_input.changed.connect(self._laser_input_changed)
        slider_row.addWidget(self.laser_input)
        slider_row.addWidget(label("%", "muted"))
        items.addLayout(slider_row)
        aux_buttons = QHBoxLayout()
        aux_buttons.setSpacing(8)
        self.laser_off_button = button("关闭激光", self.turn_off_laser, "laserOff")
        self.laser_off_button.setMinimumHeight(44)
        self.laser_apply_button = button("应用强度", self.apply_laser, "laserApply")
        self.laser_apply_button.setMinimumHeight(44)
        self.fan_button = button("风扇：关", self.toggle_fan, "fanToggle")
        self.fan_button.setCheckable(True)
        self.fan_button.setMinimumHeight(44)
        aux_buttons.addWidget(self.laser_off_button)
        aux_buttons.addWidget(self.laser_apply_button)
        aux_buttons.addWidget(self.fan_button)
        items.addLayout(aux_buttons)
        grid.addWidget(aux, 1, 0)

        target, items = card()
        target.setFixedSize(*CELL_BOTTOM_RIGHT)
        items.addWidget(label("XY 指定位置", "cardTitle"))
        inputs = QHBoxLayout()
        self.x_input, self.y_input = TouchInput("0"), TouchInput("0")
        for axis, field in [("X / mm", self.x_input), ("Y / mm", self.y_input)]:
            inputs.addWidget(label(axis, "muted"))
            inputs.addWidget(field)
            field.setFixedWidth(90)
        inputs.addStretch()
        items.addLayout(inputs)
        move = QHBoxLayout()
        self.goto_button = button("移动至目标", self.goto, "primary")
        self.goto_button.setFixedWidth(120)
        move.addWidget(self.goto_button)
        move.addWidget(label("范围 X 0–280 / Y 0–180 mm", "muted"))
        items.addLayout(move)
        grid.addWidget(target, 1, 1)

        layout.addLayout(grid)
        return page

    def settings_page(self):
        page, layout = self.page()
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self.wifi_panel(), "无线网络")
        self.tabs.addTab(self.maintenance_panel(), "设备与维护")
        self.tabs.addTab(self.power_panel(), "显示与电源")
        self.tabs.currentChanged.connect(self.tab_changed)
        layout.addWidget(self.tabs)
        return page

    def wifi_panel(self):
        panel = QWidget()
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(10)
        body = QHBoxLayout()
        body.setSpacing(12)
        networks, items = card()
        head = QHBoxLayout()
        self.wifi_summary = label("正在读取无线网络状态", "cardTitle", True)
        head.addWidget(self.wifi_summary, 1)
        self.scan_button = button("刷新网络", lambda: self.wifi_scan(True))
        head.addWidget(self.scan_button)
        items.addLayout(head)
        self.network_list = QListWidget()
        self.network_list.currentRowChanged.connect(self.network_selected)
        items.addWidget(self.network_list)
        body.addWidget(networks, 3)
        details, items = card()
        self.network_name = label("选择 Wi-Fi 网络", "cardTitle", True)
        self.network_detail = label("网络列表将显示信号与认证方式。", "muted", True)
        items.addWidget(self.network_name)
        items.addWidget(self.network_detail)
        items.addStretch()
        self.connect_button = button("连接网络", self.connect_wifi, "primary")
        self.disconnect_button = button("断开此网络", self.disconnect_wifi)
        items.addWidget(self.connect_button)
        items.addWidget(self.disconnect_button)
        items.addWidget(label("新连接仅本次生效，不保存密码。\n不会更改设备的 USB 控制连接。", "muted", True))
        body.addWidget(details, 2)
        outer.addLayout(body, 1)
        self.wifi_message = label("支持开放网络与 WPA 个人网络", "muted", True)
        outer.addWidget(self.wifi_message)
        return panel

    def maintenance_panel(self):
        panel = QWidget()
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(12)
        info, items = card()
        self.device_info = label("等待 USB 设备连接", "cardTitle", True)
        items.addWidget(self.device_info)
        outer.addWidget(info)
        row = QHBoxLayout()
        row.setSpacing(12)
        upgrade, items = card()
        items.addWidget(label("STM32 固件升级", "cardTitle"))
        self.firmware_label = label("选择 App .bin 固件文件", "muted", True)
        items.addWidget(self.firmware_label)
        self.choose_button = button("选择固件", self.choose_firmware)
        self.upgrade_button = button("开始升级", self.upgrade, "primary")
        items.addWidget(self.choose_button)
        items.addWidget(self.upgrade_button)
        self.progress = QProgressBar()
        items.addWidget(self.progress)
        items.addWidget(label("完整镜像 / Bootloader 镜像不能通过此处升级。", "muted", True))
        row.addWidget(upgrade, 2)
        logs, items = card()
        items.addWidget(label("近期设备事件", "cardTitle"))
        self.logs = QPlainTextEdit()
        self.logs.setReadOnly(True)
        items.addWidget(self.logs)
        actions = QHBoxLayout()
        actions.addWidget(button("导出日志", self.export_logs))
        actions.addWidget(button("查看图库", self.open_gallery))
        items.addLayout(actions)
        row.addWidget(logs, 3)
        outer.addLayout(row, 1)
        return panel

    def power_panel(self):
        panel = QWidget()
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(14, 14, 14, 14)
        outer.setSpacing(12)
        sleep_card, items = card()
        items.addWidget(label("无操作休眠时长", "cardTitle"))
        items.addWidget(label("休眠时关闭摄像头并以纯黑遮罩覆盖全屏，点击触屏唤醒；机器保持运行，"
                              "运动操作在唤醒后需重新允许。", "muted", True))
        self.sleep_group = QButtonGroup(self)
        sleep_row = QHBoxLayout()
        self.sleep_buttons = {}
        for minutes in SLEEP_CHOICES:
            text = "不自动休眠" if minutes == 0 else f"{minutes} 分钟"
            b = button(text, lambda checked=False, m=minutes: self.set_sleep_minutes(m))
            b.setCheckable(True)
            b.setMinimumHeight(52)
            self.sleep_group.addButton(b)
            self.sleep_buttons[minutes] = b
            sleep_row.addWidget(b)
        items.addLayout(sleep_row)
        outer.addWidget(sleep_card)
        camera_card, items = card()
        items.addWidget(label("摄像头默认档位", "cardTitle"))
        items.addWidget(label("采集分辨率越高越清晰，CPU 开销也越大；面板预览固定 10fps。"
                              "切换会重启采集进程。", "muted", True))
        self.tier_group = QButtonGroup(self)
        tier_row = QHBoxLayout()
        self.tier_buttons = {}
        for tier, text in (("T1", "T1 标准"), ("T2", "T2 流畅"), ("T3", "T3 高清")):
            b = button(text, lambda checked=False, t=tier: self.set_camera_tier(t))
            b.setCheckable(True)
            b.setMinimumHeight(52)
            self.tier_group.addButton(b)
            self.tier_buttons[tier] = b
            tier_row.addWidget(b)
        tier_row.addStretch()
        items.addLayout(tier_row)
        outer.addWidget(camera_card)
        outer.addStretch()
        return panel

    # ---------------------------------------------------------------- actions
    def change_page(self, index):
        self.release_hold()
        self.pages.setCurrentIndex(index)
        self.nav_group.button(index).setChecked(True)
        self.title.setText(PAGE_TITLES[index])
        self.subtitle.setText(PAGE_SUBTITLES[index])
        if index == 2 and self.tabs.currentIndex() == 0:
            self.wifi_scan()

    def tab_changed(self, index):
        if index == 0:
            self.wifi_scan()

    def set_mode(self, mode):
        self.release_hold()
        self.mode = mode

    def cycle_step(self):
        self.release_hold()
        self.step_size = {1: 5, 5: 10, 10: 1}[self.step_size]
        self.step_button.setText(f"步长 {self.step_size} mm")

    def cycle_speed(self):
        self.release_hold()
        self.rpm = {20: 60, 60: 120, 120: 20}[self.rpm]
        self.speed_button.setText({20: "低速", 60: "中速", 120: "高速"}[self.rpm])

    def jog_press(self, btn, axis, direction):
        self.release_hold()
        state = self.controller.snapshot()
        rpm = 20 if state["telemetry"].get("ORG") != "1" else self.rpm
        if axis == "XY" and self.mode == "step":
            dx, dy = {"L": (-1, 0), "R": (1, 0), "U": (0, -1), "D": (0, 1)}[direction]
            self.controller.step(dx * self.step_size, dy * self.step_size, rpm)
        elif self.controller.begin_hold(axis, direction, rpm):
            self.held = btn

    def release_hold(self):
        self.held = None
        self.controller.release_hold()

    def stop_all(self):
        self.held = None
        self.controller.stop_motion()

    def emergency(self):
        self.held = None
        self.controller.stop_motion(True)

    def confirm(self, title, text):
        self.release_hold()
        dialog = QMessageBox(QMessageBox.Question, title, text, parent=self)
        dialog.addButton("取消", QMessageBox.RejectRole)
        confirm = dialog.addButton("确认", QMessageBox.AcceptRole)
        dialog.exec()
        return dialog.clickedButton() is confirm

    def notify(self, title, message):
        self.release_hold()
        QMessageBox.information(self, title, message)

    def set_origin(self, mode):
        if self.confirm("确认标定", "清除 XY 原点和软件限位标定？" if mode == "CLEAR" else "将当前位置设置为工作零点？这不会自动寻找限位开关。"):
            self.controller.set_origin(mode)

    def set_enabled(self, enabled):
        if enabled or self.confirm("松开电机", "确认松轴？请先支撑可能因失去保持力而移动的机构。"):
            self.controller.enable(enabled)

    def _laser_slider_changed(self, value):
        self.laser_input.setText(f"{value / 10:.1f}")

    def _laser_input_changed(self, text):
        try:
            pct = float(text)
        except ValueError:
            self.laser_input.setText(f"{self.laser_slider.value() / 10:.1f}")
            self.notify("数值无效", "请输入 0 到 100 之间的激光强度百分比。")
            return
        if not 0.0 <= pct <= 100.0:
            self.laser_input.setText(f"{self.laser_slider.value() / 10:.1f}")
            self.notify("超出范围", "激光强度范围必须为 0%–100%。")
            return
        permille = int(round(pct * 10))
        self.laser_slider.blockSignals(True)
        self.laser_slider.setValue(permille)
        self.laser_slider.blockSignals(False)
        self.laser_input.setText(f"{permille / 10:.1f}")

    def turn_off_laser(self):
        self.release_hold()
        self.laser_slider.blockSignals(True)
        self.laser_slider.setValue(0)
        self.laser_slider.blockSignals(False)
        self.laser_input.setText("0.0")
        self.controller.set_laser(0)

    def apply_laser(self):
        self.release_hold()
        try:
            pct = float(self.laser_input.text())
        except ValueError:
            self.notify("数值无效", "请输入 0 到 100 之间的激光强度百分比。")
            return
        if not 0.0 <= pct <= 100.0:
            self.notify("超出范围", "激光强度范围必须为 0%–100%。")
            return
        permille = int(round(pct * 10))
        if permille == 0:
            self.turn_off_laser()
            return
        current = int(self.controller.snapshot()["telemetry"].get("LASER", "0") or 0)
        if current == 0:
            if not self.confirm(
                "确认开启激光",
                f"确认将激光强度设为 {permille / 10:.1f}%？\n请确认已佩戴 450nm 护目镜并远离光路。",
            ):
                return
        self.controller.set_laser(permille)

    def toggle_fan(self):
        self.release_hold()
        tel = self.controller.snapshot()["telemetry"]
        currently_on = tel.get("FAN") == "1"
        self.controller.set_fan(not currently_on)

    def goto(self):
        try:
            x, y = float(self.x_input.text()), float(self.y_input.text())
        except ValueError:
            self.notify("数值无效", "请输入有效的 X/Y 数值。")
            return
        self.controller.goto(x, y, self.rpm)

    def unlock_controls(self):
        if self.confirm("允许本地操作", "确认设备与当前位置后，重新允许操作。不会恢复之前的移动。"):
            self.controller.unlock_controls()

    def choose_firmware(self):
        self.release_hold()
        name, _ = QFileDialog.getOpenFileName(self, "选择 App 固件", str(Path.home()), "App firmware (*.bin)")
        if name:
            self.file_path = name
            self.firmware_label.setText(Path(name).name)

    def upgrade(self):
        if not self.file_path:
            return
        if not self.confirm("升级 STM32", "设备将停止运动并重新枚举 USB。确认使用所选 App 固件升级？"):
            return
        try:
            if not self.controller.request_upgrade(self.file_path):
                self.notify("无法开始升级", self.controller.snapshot()["message"])
        except (ValueError, OSError) as exc:
            self.notify("固件检查失败", str(exc))

    def export_logs(self):
        name, _ = QFileDialog.getSaveFileName(self, "导出设备日志", str(Path.home() / "mt-laser.log"), "Log (*.log)")
        if name:
            try:
                Path(name).write_text("\n".join(self.controller.snapshot()["logs"]) + "\n", encoding="utf-8")
            except OSError as exc:
                self.notify("导出失败", str(exc))

    def open_gallery(self):
        self.notify("图库", "图像库目录：~/Pictures/mt-laser-camera")

    # ----------------------------------------------------------------- camera
    def toggle_camera_tier(self):
        order = ("T1", "T2", "T3")
        if self.camera_tier not in order:
            self.set_camera_tier("T1")
            return
        index = (order.index(self.camera_tier) + 1) % len(order)
        self.set_camera_tier(order[index])

    def set_camera_tier(self, tier, persist=True):
        self.camera_tier = tier
        for name, b in self.tier_buttons.items():
            b.setChecked(name == tier)
        if self.camera is not None:
            current = self.camera.snapshot().get("tier")
            if current != tier:
                self.camera.set_tier(tier)
        if persist:
            self.write_settings()

    def write_settings(self):
        device_settings.save({"sleep_minutes": self.sleep_minutes,
                              "camera_tier": self.camera_tier}, self.settings_path)

    def camera_capture(self):
        if self.camera is None:
            self.notify("摄像头未启用", "当前没有可用的摄像头设备。")
            return
        path = self.camera.capture("manual")
        if path is None:
            self.notify("无法抓拍", self.camera.snapshot().get("message", ""))

    def camera_timelapse(self):
        if self.timelapse is None:
            self.notify("摄像头未启用", "当前没有可用的摄像头设备。")
            return
        if self.timelapse.snapshot()["active"]:
            self.timelapse.stop()
            return
        dialog = ChoiceDialog("延时摄影间隔", TIMELAPSE_CHOICES, self)
        if dialog.exec() == QDialog.Accepted and dialog.value:
            self.timelapse.start(dialog.value)

    def _camera_poll(self):
        if self.camera is None:
            self.camera_view.set_message("摄像头未启用")
            self.camera_view.show_bar(False)
            return
        state = self.camera.snapshot()
        frame = self.camera.latest_preview()
        if frame and frame[3] != self.last_frame_stamp:
            self.last_frame_stamp = frame[3]
            self.camera_view.set_frame(frame[0], frame[1], frame[2])
        if state.get("status") == "running":
            text = f"{state['width']}×{state['height']} · {state.get('preview_fps', 10)}fps"
        else:
            text = state.get("message", "—")
        if self.timelapse:
            active = self.timelapse.snapshot()
            if active["active"]:
                text = f"延时 {active['frames']} 帧 · 每 {active['interval']} 秒"
                self.camera_view.timelapse_button.setText("停止延时")
            else:
                self.camera_view.timelapse_button.setText("延时摄影")
        self.camera_view.set_status(text)
        self.camera_view.set_tier_label(f"档位 {state.get('tier', self.camera_tier)}")

    # ------------------------------------------------------------------ sleep
    def reset_idle(self):
        if self.sleep_minutes > 0:
            self.idle.start(self.sleep_minutes * 60 * 1000)

    def set_sleep_minutes(self, minutes, persist=True):
        self.sleep_minutes = minutes
        for value, b in self.sleep_buttons.items():
            b.setChecked(value == minutes)
        self.reset_idle()
        if persist:
            self.write_settings()

    def enter_sleep(self):
        if self.sleep_minutes <= 0:
            return
        if self.timelapse and self.timelapse.snapshot()["active"]:
            return
        self.controller.enter_sleep()
        if self.camera is not None:
            self.camera.set_tier("T0")
        self.overlay.setGeometry(self.rect())
        self.overlay.show()
        self.overlay.raise_()

    def wake(self):
        if not self.controller.snapshot().get("sleeping"):
            return
        self.overlay.hide()
        self.controller.wake()
        if self.camera is not None:
            self.camera.set_tier(self.camera_tier)
        self.reset_idle()

    # ------------------------------------------------------------------- wifi
    def wifi_scan(self, rescan=False):
        if self.wifi_future:
            return
        self.wifi_action = "scan"
        self.wifi_future = self.worker.submit(self.wifi.scan, rescan)
        self.wifi_message.setText("正在扫描附近网络…" if rescan else "正在读取网络状态…")

    def network_selected(self, index):
        if 0 <= index < len(self.networks):
            network = self.networks[index]
            self.network_name.setText(network.ssid)
            self.network_detail.setText(f"{'已连接' if network.active else '可连接'} · 信号 {network.signal}%\n{network.security or '开放网络'} · {network.interface}")
        else:
            self.network_name.setText("选择 Wi-Fi 网络")
            self.network_detail.setText("选择后可连接或断开该网络。")

    def connect_wifi(self):
        row = self.network_list.currentRow()
        if self.wifi_future or not 0 <= row < len(self.networks):
            return
        self.release_hold()
        network = self.networks[row]
        password = ""
        if network.security not in ("", "--"):
            keyboard = Keyboard("", False, True, self)
            if keyboard.exec() != QDialog.Accepted:
                keyboard.edit.clear()
                keyboard.deleteLater()
                return
            password = keyboard.edit.text()
            keyboard.edit.clear()
            keyboard.deleteLater()
        elif not self.confirm("连接开放网络", f"连接 {network.ssid}？此网络没有 Wi-Fi 密码保护。"):
            return
        self.wifi_action = "connect"
        self.wifi_future = self.worker.submit(self.wifi.connect, network, password)
        password = ""
        self.wifi_message.setText("正在连接，请稍候…")

    def disconnect_wifi(self):
        row = self.network_list.currentRow()
        if self.wifi_future or not 0 <= row < len(self.networks):
            return
        network = self.networks[row]
        if network.active and self.confirm("断开 Wi-Fi", f"断开 {network.ssid}？USB 设备控制不受影响。"):
            self.wifi_action = "disconnect"
            self.wifi_future = self.worker.submit(self.wifi.disconnect, network.interface)

    def _wifi_poll(self):
        if self.wifi_future and self.wifi_future.done():
            future, action = self.wifi_future, self.wifi_action
            self.wifi_future = None
            try:
                result = future.result()
                if action == "scan":
                    selected = self.network_list.currentItem()
                    identity = selected.data(Qt.UserRole) if selected else None
                    self.networks, self.network_status = result
                    self.network_list.clear()
                    for network in self.networks:
                        item = QListWidgetItem(f"{network.ssid}    {'已连接' if network.active else str(network.signal) + '%'}    {network.security or '开放'}")
                        item.setData(Qt.UserRole, network.bssid)
                        self.network_list.addItem(item)
                        if network.bssid == identity:
                            self.network_list.setCurrentItem(item)
                    summary = "  /  ".join(f"{s['interface']}  {s['connection']}  ·  {s['ip']}" for s in self.network_status)
                    self.wifi_summary.setText(summary or "尚未连接")
                    self.wifi_message.setText(f"发现 {len(self.networks)} 个接入点 · 新连接不保存密码")
                    if self.networks and self.network_list.currentRow() < 0:
                        self.network_list.setCurrentRow(0)
                else:
                    self.wifi_message.setText("网络操作完成")
                    self.wifi_scan()
            except Exception as exc:
                self.wifi_message.setText(str(exc))
                if action == "scan":
                    self.networks = []
                    self.network_list.clear()
                    self.wifi_summary.setText("无线网络暂不可用")
            self.next_wifi_refresh = time.monotonic() + 15
        selected = self.network_list.currentRow()
        network = self.networks[selected] if 0 <= selected < len(self.networks) else None
        self.scan_button.setEnabled(self.wifi_future is None)
        self.connect_button.setEnabled(self.wifi_future is None and network is not None and not network.active)
        self.disconnect_button.setEnabled(self.wifi_future is None and network is not None and network.active)
        visible = self.pages.currentIndex() == 2 and self.tabs.currentIndex() == 0
        if visible and time.monotonic() >= self.next_wifi_refresh:
            self.next_wifi_refresh = time.monotonic() + 15
            self.wifi_scan()

    # ---------------------------------------------------------------- refresh
    def refresh(self):
        self.controller.pulse()
        if self.held:
            if self.held.engaged and self.held.isVisible() and self.held.isEnabled():
                self.controller.renew_hold()
            else:
                self.release_hold()
        state = self.controller.snapshot()
        tel = state["telemetry"]
        ready = state["connection"] == "ready" and state["fresh"]
        allowed = ready and not state["inhibited"] and not state["busy"]
        connection = {"disconnected": "未连接", "connecting": "正在连接", "ready": "USB 已连接",
                      "bootloader": "引导模式", "upgrading": "正在升级"}[state["connection"]]
        motion = "空闲" if tel.get("STATE") == "IDLE" and tel.get("ZS") == "IDLE" else "运动中"
        try:
            laser_permille = max(0, min(1000, int(tel.get("LASER", "0"))))
        except ValueError:
            laser_permille = 0
        fan_on = tel.get("FAN") == "1"
        has_laser = state["info"].get("LASER") == "1"
        has_fan = state["info"].get("FAN") == "1"
        laser_tag = f" · 激光 {laser_permille / 10:.1f}%" if ready and laser_permille > 0 else ""
        self.badge.setText(("预览 · " if self.preview else "") + connection + (" · " + motion if ready else "") + laser_tag)
        if ready and laser_permille > 0:
            self.badge.setStyleSheet("color: white; background: #c75b1a; font-weight: 700;")
        else:
            self.badge.setStyleSheet("color: #28755f; background: #e2f3eb;" if ready else
                                    "color: #86521e; background: #fff1db;")
        for axis, widget in self.coords.items():
            try:
                value = float(tel[axis])
                widget.setText(f"{value:.2f}" if axis == "ZT" else f"{value:.1f}")
            except (KeyError, ValueError):
                widget.setText("—")
            widget.setStyleSheet("" if ready else "color: #a9b1b4;")
        self.origin_status.setText("原点已设置" if tel.get("ORG") == "1" and ready else "原点未设置" if ready else "状态已失效")
        self.origin_state.setText("XY 原点：已设置 · 绝对定位可用" if tel.get("ORG") == "1" else "XY 原点：未设置 · 设原点不自动回零")
        self.motor_status.setText("电机已使能" if ready and tel.get("EN") == "1" else "电机已松开" if ready else "状态未知")
        idle = tel.get("STATE") == "IDLE" and tel.get("ZS") == "IDLE"
        for b in self.motion_buttons:
            b.setEnabled(allowed and (idle or b is self.held))
        self.goto_button.setEnabled(allowed and idle and tel.get("ORG") == "1")
        if ready and (has_laser or has_fan):
            self.laser_fan_status.setText(f"激光 {laser_permille / 10:.1f}% · 风扇 {'开' if fan_on else '关'}")
            self.laser_fan_status.setStyleSheet("color: #b33d42; font-weight: 700;" if laser_permille > 0 else "")
        elif ready:
            self.laser_fan_status.setText("当前固件不支持 · 请升级")
            self.laser_fan_status.setStyleSheet("color: #86521e;")
        else:
            self.laser_fan_status.setText("等待设备状态")
            self.laser_fan_status.setStyleSheet("")
        self.laser_off_button.setEnabled(ready and has_laser and not state["busy"])
        laser_ctrl_ok = allowed and idle and has_laser
        self.laser_slider.setEnabled(laser_ctrl_ok)
        self.laser_input.setEnabled(laser_ctrl_ok)
        self.laser_apply_button.setEnabled(laser_ctrl_ok)
        self.fan_button.blockSignals(True)
        self.fan_button.setChecked(ready and fan_on)
        self.fan_button.setText("风扇：开" if (ready and fan_on) else "风扇：关")
        self.fan_button.blockSignals(False)
        self.fan_button.setEnabled(ready and has_fan and not state["busy"] and not state["sleeping"] and (fan_on or not state["inhibited"]))
        self.unlock.setVisible(state["inhibited"] and state["connection"] != "upgrading")
        self.unlock.setEnabled(ready and not state["busy"])
        self.message.setText(state["message"])
        self.device_info.setText(f"{state['info'].get('HW', 'STM32')}   ·   固件 {state['info'].get('FW', '—')}   ·   USB v3\n{state['port'] or '未连接'}   ·   序列号 {state['serial'] or '—'}")
        log_text = "\n".join(state["logs"][-60:])
        if self.logs.toPlainText() != log_text:
            self.logs.setPlainText(log_text)
            self.logs.verticalScrollBar().setValue(self.logs.verticalScrollBar().maximum())
        self.progress.setValue(state["progress"])
        self.choose_button.setEnabled(not state["busy"])
        self.upgrade_button.setEnabled(bool(self.file_path) and not state["busy"] and state["connection"] in ("ready", "bootloader"))
        self._wifi_poll()
        self._camera_poll()

    def note_activity(self):
        self.reset_idle()
        if self.overlay.isVisible():
            self.wake()

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind in (QEvent.ApplicationDeactivate, QEvent.WindowDeactivate) and obj in (self, QApplication.instance()):
            self.release_hold()
        if kind in (QEvent.TouchBegin, QEvent.MouseButtonPress, QEvent.KeyPress):
            self.note_activity()
        return super().eventFilter(obj, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.overlay.setGeometry(self.rect())

    def closeEvent(self, event):
        self.timer.stop()
        self.idle.stop()
        self.release_hold()
        self.controller.close()
        if self.timelapse:
            self.timelapse.stop()
        self.worker.shutdown(wait=False, cancel_futures=True)
        event.accept()
