"""1024x600 native touch panel. No embedded browser or network server."""
from __future__ import annotations
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QEvent, Signal
from PySide6.QtGui import QFont, QCursor, QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication, QWidget, QMainWindow, QFrame, QLabel, QPushButton, QVBoxLayout,
    QHBoxLayout, QGridLayout, QStackedWidget, QButtonGroup, QListWidget,
    QListWidgetItem, QLineEdit, QDialog, QDialogButtonBox, QFileDialog,
    QMessageBox, QProgressBar, QPlainTextEdit, QSizePolicy, QTabWidget, QSlider,
    QCheckBox,
)
from .camera_view import CameraView
from .controller import (
    parse_rgb_telemetry, DEFAULT_Z_CONFIG, DEFAULT_MOTOR_PID, DEFAULT_MOTOR_DRV,
    Z_CFG_FLOAT_DECIMALS, calc_skew_from_diagonals, calc_phase_lag_two_speed,
)
from .print_ui import MaterialHeightDialog, PrintPageWidget, RegionCalibDialog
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
#sidebar QPushButton#estop {
    background: #c53030; color: #ffffff;
    border: 3px solid #f87171; border-radius: 16px;
    font-size: 28px; font-weight: 800;
    text-align: center; padding: 0px;
    min-height: 120px; max-height: 128px;
}
#sidebar QPushButton#estop:hover { background: #dc2626; }
#sidebar QPushButton#estop:pressed { background: #991b1b; }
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
#badge { color: #28755f; background: #e2f3eb; border-radius: 12px; padding: 0px 12px; font-size: 13px; }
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
#tempBadge, #rhBadge { background: #f4f8f9; color: #223640; border: 1px solid #c9d9dc;
             border-radius: 12px; padding: 0px 10px; font-size: 13px; font-weight: 600; }
QPushButton#rgbPill { background: #f4f8f9; color: #223640; border: 1px solid #c9d9dc;
                      border-radius: 12px; padding: 0px 12px; min-height: 32px; max-height: 32px; font-size: 13px; font-weight: 600; }
QPushButton#rgbPill:hover { background: #e5f0f2; }
QPushButton#rgbPill:disabled { color: #8c9ca1; background: #f2f4f4; border-color: #e3e9ea; }
QSlider#rgbSliderBri::sub-page:horizontal { background: #247c69; border-radius: 6px; }
QSlider#rgbSliderBri::handle:horizontal { border-color: #247c69; }
QSlider#rgbSliderR::sub-page:horizontal { background: #dc2626; border-radius: 6px; }
QSlider#rgbSliderR::handle:horizontal { border-color: #dc2626; width: 22px; height: 22px; margin: -6px 0; border-radius: 12px; }
QSlider#rgbSliderG::sub-page:horizontal { background: #16a34a; border-radius: 6px; }
QSlider#rgbSliderG::handle:horizontal { border-color: #16a34a; width: 22px; height: 22px; margin: -6px 0; border-radius: 12px; }
QSlider#rgbSliderB::sub-page:horizontal { background: #2563eb; border-radius: 6px; }
QSlider#rgbSliderB::handle:horizontal { border-color: #2563eb; width: 22px; height: 22px; margin: -6px 0; border-radius: 12px; }
QSlider::sub-page:horizontal:disabled { background: #c5d1d4; }
#rgbPreviewBox { background: #101c21; border: 1px solid #2b4249; border-radius: 16px; }
#rgbLegendItem { background: #f4f8f9; border: 1px solid #dce5e7; border-radius: 9px; }
#rgbHardwareTag { color: #4b6770; background: #e8f1f3; border-radius: 8px; padding: 4px 8px; font-size: 12px; }
#zCurPill { background: #eaf4f1; color: #136954; border: 1px solid #b5dcd1;
            border-radius: 10px; padding: 2px 9px; font-size: 13px; font-weight: 700; }
QPushButton#stepBtn { min-height: 28px; max-height: 30px; min-width: 30px; max-width: 30px;
                      padding: 0px; font-size: 16px; font-weight: 700; }
#zLiveBar { background: #101c21; border: 1px solid #2b4249; border-radius: 11px; }
#zLiveVal { color: #ffffff; font-size: 14px; font-weight: 700; }
#zLiveSub { color: #9eb7bb; font-size: 12px; }
#faultBanner { background: #b91c1c; border-bottom: 2px solid #fca5a5; }
#faultBannerTitle { color: #ffffff; font-size: 16px; font-weight: 800; }
#faultBannerSub { color: #fee2e2; font-size: 12px; font-weight: 600; }
#faultBannerCode { color: #991b1b; background: #fef2f2; border-radius: 8px; padding: 3px 10px; font-size: 13px; font-weight: 800; }
#zStepVal { font-size: 13px; font-weight: 700; color: #1b4c53; }
QPushButton#zStepValBtn {
    min-height: 28px; max-height: 30px;
    background: #f5f9fa; color: #1b4c53;
    border: 1px solid #c5d6da; border-radius: 6px;
    padding: 0px 4px; font-size: 13px; font-weight: 700;
}
QPushButton#zStepValBtn:pressed { background: #dff1ec; border-color: #247c69; }
QPushButton#zStepValBtn:disabled { background: #f2f4f4; color: #96a4a8; border-color: #e2e8ea; }
QPushButton#zToolBtn {
    min-height: 30px; max-height: 32px;
    padding: 2px 12px; font-size: 13px; font-weight: 600;
    border-radius: 8px;
}
#zHintInline {
    background: #f4f8f9; border: 1px solid #dce5e7; border-radius: 8px;
    padding: 4px 10px; font-size: 12px; color: #526870;
}
QPushButton#numQuickBtn {
    min-height: 36px; max-height: 38px; padding: 2px 6px; font-size: 13px; font-weight: 700;
    background: #eef5f6; color: #1b4c53; border: 1px solid #c7d9dd; border-radius: 8px;
}
QPushButton#numQuickBtn:pressed { background: #d6ece6; }
QPushButton#numPadBtn {
    min-height: 44px; max-height: 48px; padding: 2px 4px; font-size: 18px; font-weight: 700;
}
#zCardTitle { font-weight: 600; font-size: 14px; color: #1b4c53; }
#zHintBox { background: #f4f8f9; border: 1px solid #dce5e7; border-radius: 8px; padding: 6px 8px; font-size: 12px; color: #526870; }
QPushButton#pidPresetBtn {
    min-height: 34px; max-height: 36px; padding: 2px 8px;
    font-size: 13px; font-weight: 600; border-radius: 8px;
}
QPushButton#pidActionBtn {
    min-height: 34px; max-height: 38px; padding: 3px 12px;
    font-size: 14px; font-weight: 600; border-radius: 8px;
}
QPushButton#pidActionBtnPrimary {
    background: #247c69; color: white; border: none;
    min-height: 34px; max-height: 38px; padding: 3px 12px;
    font-size: 14px; font-weight: 600; border-radius: 8px;
}
QPushButton#pidActionBtnPrimary:hover { background: #1e6b5a; }
QPushButton#pidActionBtnPrimary:disabled { background: #baccc6; color: #f0f5f3; }
"""

PAGE_TITLES = ("打印", "控制", "设备", "设置")
PAGE_SUBTITLES = ("作业队列、料高与 5% 围栏标定", "手动调整位置，保护已校准原点", "监控、一键回零、电机与激光风扇", "网络、维护、电源与回零阈值")
CELL_CAMERA = (410, 231)
CELL_TOP = (414, 231)
CELL_BOTTOM = (410, 176)
CELL_BOTTOM_RIGHT = (414, 176)
SLEEP_CHOICES = (1, 5, 10, 30, 0)
TIMELAPSE_CHOICES = (("5 秒", 5), ("15 秒", 15), ("30 秒", 30), ("1 分钟", 60), ("5 分钟", 300))
RGB_PRESETS = (
    ("冷白", 240, 248, 255),
    ("暖白", 255, 200, 120),
    ("翠绿", 30, 158, 110),
    ("冰蓝", 37, 130, 246),
    ("警示橙", 234, 88, 12),
    ("赤红", 220, 38, 38),
    ("青碧", 20, 184, 166),
    ("紫罗兰", 147, 51, 234),
)
_DOT_ICON_CACHE = {}


def color_dot_icon(hex_color, size=14):
    key = (hex_color.upper(), size)
    cached = _DOT_ICON_CACHE.get(key)
    if cached is not None:
        return cached
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setBrush(QColor(hex_color))
    painter.setPen(QColor(0, 0, 0, 48))
    painter.drawEllipse(1, 1, size - 2, size - 2)
    painter.end()
    icon = QIcon(pixmap)
    _DOT_ICON_CACHE[key] = icon
    return icon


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

    def __init__(self, value="", parent=None, numeric=True, secret=False, title=""):
        super().__init__(value, parent)
        self.numeric, self.secret, self.title = numeric, secret, title
        self.setReadOnly(True)
        if secret:
            self.setEchoMode(QLineEdit.Password)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if self.isEnabled():
            self.open_keyboard()

    def open_keyboard(self):
        dialog = Keyboard(self.text(), self.numeric, self.secret, self.window(), title=self.title)
        if dialog.exec() == QDialog.Accepted:
            self.setText(dialog.edit.text())
            self.changed.emit(self.text())
        dialog.edit.clear()
        dialog.deleteLater()


class Keyboard(QDialog):
    def __init__(self, value, numeric, secret, parent, title=""):
        super().__init__(parent)
        self.setWindowTitle(f"输入 {title}" if title else ("输入数值" if numeric else "输入 Wi-Fi 密码"))
        self.setFixedSize(450 if numeric else 900, 460)
        self.upper = False
        self.symbols = False
        layout = QVBoxLayout(self)
        self.edit = QLineEdit(value)
        self.edit.setEchoMode(QLineEdit.Password if secret else QLineEdit.Normal)
        self.edit.setMaxLength(12 if numeric else 64)
        layout.addWidget(self.edit)
        self.edit.setFocus()
        self.edit.selectAll()
        grid = QGridLayout()
        rows = ["789", "456", "123", "-0."] if numeric else ["1234567890", "qwertyuiop", "asdfghjkl", "zxcvbnm"]
        self.keys = []
        for row, chars in enumerate(rows):
            for col, char in enumerate(chars):
                key = button(char)
                key.setMinimumHeight(40)
                key.setFocusPolicy(Qt.NoFocus)
                key.clicked.connect(lambda checked=False, k=key: self.edit.insert(k.text()))
                grid.addWidget(key, row, col)
                self.keys.append((key, char))
        layout.addLayout(grid)
        tools = QHBoxLayout()
        if not numeric:
            for lbl_txt, cb in (("大小写", self.toggle_case), ("符号", self.toggle_symbols),
                                ("空格", lambda: self.edit.insert(" "))):
                tb = button(lbl_txt, cb)
                tb.setFocusPolicy(Qt.NoFocus)
                tools.addWidget(tb)
        if secret:
            show = button("显示密码")
            show.setCheckable(True)
            show.setFocusPolicy(Qt.NoFocus)
            show.toggled.connect(lambda on: self.edit.setEchoMode(QLineEdit.Normal if on else QLineEdit.Password))
            tools.addWidget(show)
        for lbl_txt, cb in (("退格", self.edit.backspace), ("清空", self.edit.clear)):
            tb = button(lbl_txt, cb)
            tb.setFocusPolicy(Qt.NoFocus)
            tools.addWidget(tb)
        layout.addLayout(tools)
        actions = QHBoxLayout()
        cancel_btn = button("取消", self.reject)
        ok_btn = button("确定", self.accept, "primary")
        cancel_btn.setFocusPolicy(Qt.NoFocus)
        ok_btn.setFocusPolicy(Qt.NoFocus)
        actions.addWidget(cancel_btn)
        actions.addWidget(ok_btn)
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


class ThresholdInputDialog(QDialog):
    """触屏与键盘双支持的参数直接输入弹窗（含范围提示、个位/高精度微调与正负号支持）。"""

    def __init__(self, title, value, lo, hi, unit, is_float=False, parent=None, decimals=1):
        super().__init__(parent)
        self.lo = float(lo)
        self.hi = float(hi)
        self.unit = unit
        self.is_float = bool(is_float)
        self.decimals = int(decimals) if self.is_float else 0
        self.allow_neg = self.lo < 0.0
        self.init_value = round(float(value), self.decimals) if self.is_float else int(round(float(value)))
        self.parsed_value = None

        self.setWindowTitle(f"设置 {title}")
        self.setFixedSize(450, 512)

        lo_s = f"{self.lo:.{self.decimals}f}" if self.is_float else str(int(self.lo))
        hi_s = f"{self.hi:.{self.decimals}f}" if self.is_float else str(int(self.hi))
        self.range_text = f"{lo_s} – {hi_s}" + (f" {unit}" if unit else "")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        head = QHBoxLayout()
        head.addWidget(label(f"设置 {title}", "cardTitle"))
        head.addStretch()
        head.addWidget(label(f"范围 {self.range_text}", "muted"))
        layout.addLayout(head)

        edit_row = QHBoxLayout()
        edit_row.setSpacing(8)
        init_txt = f"{self.init_value:.{self.decimals}f}" if self.is_float else str(int(self.init_value))
        self.edit = QLineEdit(init_txt)
        self.edit.setMaxLength(10)
        self.edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.edit.setStyleSheet("font-size: 22px; font-weight: 700; padding: 6px 10px; min-height: 44px;")
        self.edit.selectAll()
        edit_row.addWidget(self.edit, 1)
        if unit:
            unit_lbl = label(unit, "cardTitle")
            unit_lbl.setMinimumWidth(42)
            edit_row.addWidget(unit_lbl)
        layout.addLayout(edit_row)

        self.err_label = label("点击数字直接覆盖输入，或使用下方个位微调", "muted")
        self.err_label.setFixedHeight(20)
        layout.addWidget(self.err_label)

        quick = QHBoxLayout()
        quick.setSpacing(6)
        if self.is_float and self.decimals >= 4:
            deltas = [(-0.0050, "−0.005"), (-0.0010, "−0.001"), (0.0010, "+0.001"), (0.0050, "+0.005")]
        elif self.is_float:
            deltas = [(-1.0, "−1.0"), (-0.1, "−0.1"), (0.1, "+0.1"), (1.0, "+1.0")]
        else:
            deltas = [(-10, "−10"), (-1, "−1"), (1, "+1"), (10, "+10")]
        self.quick_buttons = []
        for delta, text in deltas:
            btn = button(text, lambda checked=False, d=delta: self._step(d), "numQuickBtn")
            btn.setFocusPolicy(Qt.NoFocus)
            quick.addWidget(btn)
            self.quick_buttons.append(btn)
        layout.addLayout(quick)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        pad_rows = [
            ("7", "8", "9"),
            ("4", "5", "6"),
            ("1", "2", "3"),
            ("." if self.is_float else "清空", "0", "退格"),
        ]
        self.pad_buttons = {}
        for r, cols in enumerate(pad_rows):
            for c, tok in enumerate(cols):
                btn = button(tok, name="numPadBtn")
                btn.setFocusPolicy(Qt.NoFocus)
                if tok == "退格":
                    btn.clicked.connect(self._backspace)
                elif tok == "清空":
                    btn.clicked.connect(self._clear)
                else:
                    btn.clicked.connect(lambda checked=False, ch=tok: self._insert_char(ch))
                grid.addWidget(btn, r, c)
                self.pad_buttons[tok] = btn
        layout.addLayout(grid)
        layout.addSpacing(4)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        cancel_btn = button("取消", self.reject)
        cancel_btn.setFocusPolicy(Qt.NoFocus)
        actions.addWidget(cancel_btn, 1)
        if self.allow_neg:
            sign_btn = button("±", self._toggle_sign)
            sign_btn.setFocusPolicy(Qt.NoFocus)
            actions.addWidget(sign_btn, 1)
        if self.is_float:
            clear_btn = button("清空", self._clear)
            clear_btn.setFocusPolicy(Qt.NoFocus)
            actions.addWidget(clear_btn, 1)
        ok_btn = button("确定", self._try_accept, "primary")
        ok_btn.setFocusPolicy(Qt.NoFocus)
        actions.addWidget(ok_btn, 2)
        layout.addLayout(actions)

        self.edit.returnPressed.connect(self._try_accept)
        self.edit.setFocus()

    def _reset_hint(self):
        self.err_label.setText("点击数字直接覆盖输入，或使用下方个位微调")
        self.err_label.setStyleSheet("")

    def _toggle_sign(self):
        txt = self.edit.text().strip()
        if txt.startswith("-"):
            self.edit.setText(txt[1:])
        elif txt:
            self.edit.setText("-" + txt)
        else:
            self.edit.setText("-")
        self._reset_hint()

    def _insert_char(self, ch):
        if ch == ".":
            cur = self.edit.text()
            sel = self.edit.selectedText()
            if "." in cur and "." not in sel:
                return
            if not cur or cur == sel or cur == "-":
                self.edit.insert("0.")
                self._reset_hint()
                return
        self.edit.insert(ch)
        self._reset_hint()

    def _backspace(self):
        self.edit.backspace()
        self._reset_hint()

    def _clear(self):
        self.edit.clear()
        self._reset_hint()

    def _step(self, delta):
        txt = self.edit.text().strip()
        try:
            cur = float(txt)
            if not math.isfinite(cur):
                cur = float(self.init_value)
        except ValueError:
            cur = float(self.init_value)
        nxt = max(self.lo, min(self.hi, cur + delta))
        if self.is_float:
            self.edit.setText(f"{round(nxt, self.decimals):.{self.decimals}f}")
        else:
            self.edit.setText(str(int(round(nxt))))
        self._reset_hint()

    def _try_accept(self):
        txt = self.edit.text().strip()
        val = None
        if txt:
            try:
                if self.is_float:
                    parsed = float(txt)
                    if math.isfinite(parsed):
                        val = round(parsed, self.decimals)
                else:
                    if "." not in txt:
                        val = int(txt)
            except ValueError:
                val = None
        if val is None or val < self.lo - 1e-9 or val > self.hi + 1e-9:
            kind = "数值" if self.is_float else "整数"
            self.err_label.setText(f"超出范围：请输入 {self.range_text} 之间的{kind}")
            self.err_label.setStyleSheet("color: #b33d42; font-weight: 600;")
            self.edit.setFocus()
            self.edit.selectAll()
            return False
        self.parsed_value = val
        self.accept()
        return True


class SkewCalibDialog(QDialog):
    """Klipper 风格 XY 正交斜切对角线自动换算弹窗（量 AC 左上→右下 与 BD 左下→右上）。"""

    def __init__(self, current_skew=0.0, parent=None):
        super().__init__(parent)
        self.setWindowTitle("XY 正交斜切对角线换算")
        self.setFixedSize(480, 390)
        self.computed_skew = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(8)
        lay.addWidget(label("输入测试方框 / 网格的两条实测对角线 (mm)", "cardTitle"))
        lay.addWidget(label("提示：BD > AC 表示左下↔右上拉长，软件将算出正值 SKEW 抵消。", "muted", True))

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.ac_edit = TouchInput("138.2", title="AC 对角线 (mm)")
        self.bd_edit = TouchInput("142.0", title="BD 对角线 (mm)")
        self.w_edit = TouchInput("", title="理论宽 W (mm)")
        self.h_edit = TouchInput("", title="理论高 H (mm)")
        self.w_edit.setPlaceholderText("正方形留空；矩形填宽 mm")
        self.h_edit.setPlaceholderText("正方形留空；矩形填高 mm")
        for ed in (self.ac_edit, self.bd_edit, self.w_edit, self.h_edit):
            ed.setObjectName("compactInput")
            ed.setMinimumHeight(38)
            ed.textChanged.connect(self._recalc)

        grid.addWidget(label("AC（左上→右下）:", "muted"), 0, 0)
        grid.addWidget(self.ac_edit, 0, 1)
        grid.addWidget(label("BD（左下→右上）:", "muted"), 1, 0)
        grid.addWidget(self.bd_edit, 1, 1)
        grid.addWidget(label("理论宽 W（可选）:", "muted"), 2, 0)
        grid.addWidget(self.w_edit, 2, 1)
        grid.addWidget(label("理论高 H（可选）:", "muted"), 3, 0)
        grid.addWidget(self.h_edit, 3, 1)
        lay.addLayout(grid)

        self.result_lbl = label("", "zLiveVal", True)
        self.result_lbl.setMinimumHeight(44)
        lay.addWidget(self.result_lbl)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        zero_btn = button("清零 (0.0000)", self._accept_zero)
        cancel_btn = button("取消", self.reject)
        self.ok_btn = button("填入补偿值", self._accept_calc, "primary")
        btns.addWidget(zero_btn)
        btns.addWidget(cancel_btn)
        btns.addWidget(self.ok_btn, 1)
        lay.addLayout(btns)
        self._recalc()

    def _recalc(self):
        try:
            ac = float(self.ac_edit.text().strip())
            bd = float(self.bd_edit.text().strip())
            wt = self.w_edit.text().strip()
            ht = self.h_edit.text().strip()
            w = float(wt) if wt else None
            h = float(ht) if ht else None
            if (w is None) != (h is None):
                raise ValueError("矩形模式需同时填写理论宽 W 与高 H，正方形请同时留空")
            skew, deg = calc_skew_from_diagonals(ac, bd, w, h)
            self.computed_skew = skew
            self.result_lbl.setText(f"计算结果：SKEW = {skew:+.4f}（偏角 {deg:+.2f}°）\n填入后请点击「保存并应用」写入 Flash。")
            self.result_lbl.setStyleSheet("color: #136954; font-weight: 700;")
            self.ok_btn.setEnabled(True)
        except Exception as exc:
            self.computed_skew = None
            self.result_lbl.setText(f"无法计算：{exc}")
            self.result_lbl.setStyleSheet("color: #b33d42; font-weight: 600;")
            self.ok_btn.setEnabled(False)

    def _accept_zero(self):
        self.computed_skew = 0.0
        self.accept()

    def _accept_calc(self):
        if self.computed_skew is not None:
            self.accept()


class PhaseLagCalibDialog(QDialog):
    """双速双向重影精确标定弹窗：联立解算纯时间相位延迟 RLAG (ms) 与机械双向回差 RBL (mm)。"""

    def __init__(self, current_rlag=2.0, current_rbl=0.0, parent=None):
        super().__init__(parent)
        self.setWindowTitle("双速相位延迟与机械回差标定")
        self.setFixedSize(680, 430)
        self.base_rlag = float(current_rlag)
        self.base_rbl = float(current_rbl)
        self.result_rlag = None
        self.result_rbl = None

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(8)
        lay.addWidget(label("输入两组不同速度下的双向标尺齐平档，自动分离 RLAG(ms) 与 RBL(mm)", "cardTitle", True))
        lay.addWidget(label(
            f"当前参数：RLAG = {self.base_rlag:.1f} ms，RBL = {self.base_rbl:.2f} mm（也可直接修改下方结果值）",
            "muted", True,
        ))

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        self.v1_edit = TouchInput("30", title="低速 v1 (mm/s)")
        self.d1_edit = TouchInput("0.0", title="低速齐平档 d1 (mm)")
        self.v2_edit = TouchInput("60", title="高速 v2 (mm/s)")
        self.d2_edit = TouchInput("0.0", title="高速齐平档 d2 (mm)")
        self.rlag_edit = TouchInput(f"{self.base_rlag:.1f}", title="纯时间 RLAG (ms)")
        self.rbl_edit = TouchInput(f"{self.base_rbl:.2f}", title="机械回差 RBL (mm)")
        for ed in (self.v1_edit, self.d1_edit, self.v2_edit, self.d2_edit, self.rlag_edit, self.rbl_edit):
            ed.setObjectName("compactInput")
            ed.setMinimumHeight(34)

        self.mode_chk = QCheckBox("基于当前设备参数叠加（在现有 RLAG/RBL 下测残余错位）")
        self.mode_chk.setChecked(True)
        self.mode_chk.toggled.connect(self._recalc)

        grid.addWidget(label("低速 v1 (mm/s):", "muted"), 0, 0)
        grid.addWidget(self.v1_edit, 0, 1)
        grid.addWidget(label("齐平档 d1 (mm):", "muted"), 0, 2)
        grid.addWidget(self.d1_edit, 0, 3)
        grid.addWidget(label("高速 v2 (mm/s):", "muted"), 1, 0)
        grid.addWidget(self.v2_edit, 1, 1)
        grid.addWidget(label("齐平档 d2 (mm):", "muted"), 1, 2)
        grid.addWidget(self.d2_edit, 1, 3)
        grid.addWidget(self.mode_chk, 2, 0, 1, 4)

        solve_btn = button("双速自动求解 RLAG + RBL", self._recalc, "pidActionBtn")
        solve_btn.setFixedHeight(34)
        grid.addWidget(solve_btn, 3, 0, 1, 4)

        grid.addWidget(label("纯时间 RLAG (ms):", "muted"), 4, 0)
        grid.addWidget(self.rlag_edit, 4, 1)
        grid.addWidget(label("机械回差 RBL (mm):", "muted"), 4, 2)
        grid.addWidget(self.rbl_edit, 4, 3)
        lay.addLayout(grid)

        self.result_lbl = label("", "zLiveVal", True)
        self.result_lbl.setMinimumHeight(48)
        lay.addWidget(self.result_lbl)
        lay.addSpacing(4)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        reset_btn = button("回差清零", self._zero_rbl)
        cancel_btn = button("取消", self.reject)
        self.ok_btn = button("填入参数", self._accept_values, "primary")
        btns.addWidget(reset_btn)
        btns.addWidget(cancel_btn)
        btns.addWidget(self.ok_btn, 1)
        lay.addLayout(btns)

        for ed in (self.v1_edit, self.d1_edit, self.v2_edit, self.d2_edit):
            ed.textChanged.connect(self._recalc)
        for ed in (self.rlag_edit, self.rbl_edit):
            ed.changed.connect(self._preview_manual)
        self._recalc()

    def _preview_manual(self):
        try:
            lag = round(float(self.rlag_edit.text().strip()), 1)
            bl = round(float(self.rbl_edit.text().strip()), 2)
            if not (0.0 <= lag <= 25.0 and 0.0 <= bl <= 3.0):
                raise ValueError("RLAG 须在 0.0..25.0 ms 且 RBL 须在 0.00..3.00 mm")
            eff30 = lag + (500.0 * bl / 30.0)
            eff60 = lag + (500.0 * bl / 60.0)
            self.result_lbl.setText(
                f"手动设定：RLAG = {lag:.1f} ms，RBL = {bl:.2f} mm\n"
                f"全速生效预览：30 mm/s → {eff30:.1f} ms · 60 mm/s → {eff60:.1f} ms（确认后点「保存并应用」）"
            )
            self.result_lbl.setStyleSheet("color: #136954; font-weight: 700;")
            self.ok_btn.setEnabled(True)
        except Exception as exc:
            self.result_lbl.setText(f"参数无效：{exc}")
            self.result_lbl.setStyleSheet("color: #b33d42; font-weight: 600;")

    def _recalc(self):
        try:
            v1 = float(self.v1_edit.text().strip())
            d1 = float(self.d1_edit.text().strip())
            v2 = float(self.v2_edit.text().strip())
            d2 = float(self.d2_edit.text().strip())
            b_lag = self.base_rlag if self.mode_chk.isChecked() else 0.0
            b_bl = self.base_rbl if self.mode_chk.isChecked() else 0.0
            lag, bl = calc_phase_lag_two_speed(v1, d1, v2, d2, b_lag, b_bl)
            self.rlag_edit.blockSignals(True)
            self.rbl_edit.blockSignals(True)
            self.rlag_edit.setText(f"{lag:.1f}")
            self.rbl_edit.setText(f"{bl:.2f}")
            self.rlag_edit.blockSignals(False)
            self.rbl_edit.blockSignals(False)
            eff30 = lag + (500.0 * bl / 30.0)
            eff60 = lag + (500.0 * bl / 60.0)
            self.result_lbl.setText(
                f"解算结果：RLAG = {lag:.1f} ms，RBL = {bl:.2f} mm\n"
                f"全速生效预览：30 mm/s → {eff30:.1f} ms · 60 mm/s → {eff60:.1f} ms（确认后点「保存并应用」）"
            )
            self.result_lbl.setStyleSheet("color: #136954; font-weight: 700;")
            self.ok_btn.setEnabled(True)
        except Exception as exc:
            self.result_lbl.setText(f"无法解算：{exc}")
            self.result_lbl.setStyleSheet("color: #b33d42; font-weight: 600;")

    def _zero_rbl(self):
        self.rbl_edit.setText("0.00")
        self.result_lbl.setText("已将机械回差 RBL 清零，点击「填入参数」并「保存并应用」生效。")

    def _accept_values(self):
        try:
            lag = round(float(self.rlag_edit.text().strip()), 1)
            bl = round(float(self.rbl_edit.text().strip()), 2)
            if not (0.0 <= lag <= 25.0 and 0.0 <= bl <= 3.0):
                raise ValueError("RLAG 须在 0.0..25.0 ms 且 RBL 须在 0.00..3.00 mm")
            self.result_rlag = lag
            self.result_rbl = bl
            self.accept()
        except Exception as exc:
            self.result_lbl.setText(f"参数无效：{exc}")
            self.result_lbl.setStyleSheet("color: #b33d42; font-weight: 600;")


class MotorPidDialog(QDialog):
    """XY 双电机 Emm42 V5.0 位置环 PID 调优与驱动诊断（细分 / 开闭环）紧凑双页弹窗（适配 800×480）。"""

    PUL_MODE_NAMES = {
        0: "PUL_OFF(关闭)",
        1: "OPEN(开环)",
        2: "FOC(闭环)",
        3: "ESI_RCO",
    }

    PID_PRESETS = [
        ("42系出厂对齐 (18000/10/18000)", 18000, 10, 18000),
        ("弹性皮带阻尼 (12000/5/15000)", 12000, 5, 15000),
        ("柔和防自激 (8000/3/12000)", 8000, 3, 12000),
        ("低微分降噪 (10000/5/8000)", 10000, 5, 8000),
    ]

    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.setWindowTitle("XY 电机阻尼与驱动诊断 (Emm42 V5.0)")
        self.setFixedSize(720, 440)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(6)

        # 顶部双电机对称性告警条（任何 PID/细分/插补/模式失配均红色高亮）
        self.mismatch_lbl = label("正在读取 M1/M2 参数对称性…", "muted", True)
        self.mismatch_lbl.setMinimumHeight(32)
        lay.addWidget(self.mismatch_lbl)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        # 局部收紧弹窗内页签栏高度，确保 720x440 窗口内按钮与输入框留白充裕、绝不挤压重叠
        self.tabs.setStyleSheet(
            "QTabBar::tab { min-width: 120px; min-height: 30px; max-height: 34px; "
            "padding: 3px 14px; font-size: 14px; }"
        )

        # ---------------- Tab 1: 位置环 PID 阻尼 ----------------
        tab_pid = QWidget()
        p_lay = QVBoxLayout(tab_pid)
        p_lay.setContentsMargins(10, 8, 10, 8)
        p_lay.setSpacing(6)

        self.live_lbl = label("正在读取 M1/M2 当前细分与 PID…", "zHintBox", True)
        self.live_lbl.setMinimumHeight(46)
        p_lay.addWidget(self.live_lbl)

        preset_grid = QGridLayout()
        preset_grid.setHorizontalSpacing(8)
        preset_grid.setVerticalSpacing(6)
        self.preset_buttons = []
        for idx, (title, kp_v, ki_v, kd_v) in enumerate(self.PID_PRESETS):
            btn = button(title, lambda checked=False, a=kp_v, b=ki_v, c=kd_v: self._fill_pid(a, b, c), "pidPresetBtn")
            btn.setFixedHeight(35)
            preset_grid.addWidget(btn, idx // 2, idx % 2)
            self.preset_buttons.append(btn)
        p_lay.addLayout(preset_grid)

        edit_grid = QHBoxLayout()
        edit_grid.setSpacing(8)
        self.kp_edit = TouchInput("18000", title="位置环 Kp")
        self.ki_edit = TouchInput("10", title="位置环 Ki")
        self.kd_edit = TouchInput("18000", title="位置环 Kd")
        for ed in (self.kp_edit, self.ki_edit, self.kd_edit):
            ed.setObjectName("compactInput")
            ed.setFixedHeight(35)
        edit_grid.addWidget(label("Kp:", "muted"))
        edit_grid.addWidget(self.kp_edit, 1)
        edit_grid.addWidget(label("Ki:", "muted"))
        edit_grid.addWidget(self.ki_edit, 1)
        edit_grid.addWidget(label("Kd:", "muted"))
        edit_grid.addWidget(self.kd_edit, 1)
        p_lay.addLayout(edit_grid)

        self.save_chk = QCheckBox("PID 写入电机内部 Flash（掉电保留；建议先不勾选测试效果）")
        self.save_chk.setStyleSheet("font-size: 13px;")
        self.save_chk.setChecked(False)
        p_lay.addWidget(self.save_chk)

        p_btns = QHBoxLayout()
        p_btns.setSpacing(8)
        self.read_pid_btn = button("重新读取 PID", self._read_pid_now, "pidActionBtn")
        self.apply_pid_btn = button("下发 PID 到 XY 双电机", self._apply_pid_now, "pidActionBtnPrimary")
        for b in (self.read_pid_btn, self.apply_pid_btn):
            b.setFixedHeight(36)
        p_btns.addWidget(self.read_pid_btn)
        p_btns.addWidget(self.apply_pid_btn, 1)
        p_lay.addLayout(p_btns)

        self.tabs.addTab(tab_pid, "位置环 PID 阻尼")

        # ---------------- Tab 2: 驱动诊断 / 细分 / 开闭环 ----------------
        tab_drv = QWidget()
        d_lay = QVBoxLayout(tab_drv)
        d_lay.setContentsMargins(10, 8, 10, 8)
        d_lay.setSpacing(8)

        self.drv_info_lbl = label("正在读取 M1/M2 驱动配置 (0x42) 与版本 (0x1F)…", "zHintBox", True)
        self.drv_info_lbl.setMinimumHeight(68)
        d_lay.addWidget(self.drv_info_lbl)

        ms_row = QHBoxLayout()
        ms_row.setSpacing(6)
        ms_row.addWidget(label("XY 细分同步:", "muted"))
        self.ms_buttons = {}
        for ms_val in (16, 32, 64):
            b = button(f"{ms_val} 细分", lambda checked=False, v=ms_val: self._apply_microstep(v), "pidActionBtn")
            b.setFixedHeight(35)
            ms_row.addWidget(b, 1)
            self.ms_buttons[ms_val] = b
        self.ms_save_chk = QCheckBox("写入 Flash")
        self.ms_save_chk.setStyleSheet("font-size: 13px;")
        self.ms_save_chk.setChecked(False)
        ms_row.addWidget(self.ms_save_chk)
        d_lay.addLayout(ms_row)

        d_lay.addWidget(label("提示：切换细分后固件将自动清除原点并重锚定，必须重新执行一键回零。", "muted", True))

        loop_row = QHBoxLayout()
        loop_row.setSpacing(8)
        self.open_loop_btn = button("临时切开环测试 (SAVE=0, 1000 mA)", self._switch_open_loop, "pidActionBtn")
        self.closed_loop_btn = button("恢复闭环 FOC", self._switch_closed_loop, "pidActionBtnPrimary")
        self.read_drv_btn = button("读取驱动诊断", self._read_drv_now, "pidActionBtn")
        for b in (self.open_loop_btn, self.closed_loop_btn, self.read_drv_btn):
            b.setFixedHeight(36)
        loop_row.addWidget(self.open_loop_btn, 2)
        loop_row.addWidget(self.closed_loop_btn, 1)
        loop_row.addWidget(self.read_drv_btn)
        d_lay.addLayout(loop_row)

        d_lay.addWidget(label("开环测试强制 SAVE=0（仅 RAM，断电自动恢复闭环），用于定性隔离闭环振荡 vs 机械波浪。", "muted", True))
        d_lay.addStretch(1)
        self.tabs.addTab(tab_drv, "驱动诊断 / 细分 / 开闭环")

        lay.addWidget(self.tabs, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.msg_lbl = label("Kp:1000–200000 · Ki:0–10000 · Kd:0–200000（默认不写 Flash，断电复原）", "muted", True)
        close_btn = button("关闭", self.accept, "pidActionBtn")
        close_btn.setFixedHeight(35)
        close_btn.setFixedWidth(92)
        bottom.addWidget(self.msg_lbl, 1)
        bottom.addWidget(close_btn)
        lay.addLayout(bottom)

        snap0 = self.controller.snapshot()
        self._init_pid_seq = snap0.get("motor_pid_seq", 0)
        self._need_drv_refresh = (snap0.get("info", {}).get("MDRV") == "1")
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(150)
        self._poll_timer.timeout.connect(self._sync_live)
        self._poll_timer.start()
        self._sync_live()
        self._read_pid_now()

    def _fill_pid(self, kp, ki, kd):
        self.kp_edit.setText(str(kp))
        self.ki_edit.setText(str(ki))
        self.kd_edit.setText(str(kd))

    def _read_pid_now(self):
        ok = self.controller.query_motor_pid()
        if not ok:
            self.msg_lbl.setText(self.controller.snapshot().get("message") or "当前不可读取 PID")

    def _apply_pid_now(self):
        try:
            kp = int(self.kp_edit.text().strip())
            ki = int(self.ki_edit.text().strip())
            kd = int(self.kd_edit.text().strip())
        except ValueError:
            self.msg_lbl.setText("请输入整数 Kp / Ki / Kd")
            return
        ok = self.controller.set_motor_pid(kp, ki, kd, save=self.save_chk.isChecked(), target="XY")
        if ok:
            mode = "并写入 Flash" if self.save_chk.isChecked() else "（临时生效）"
            self.msg_lbl.setText(f"已下发 Kp={kp}, Ki={ki}, Kd={kd} {mode}")
        else:
            self.msg_lbl.setText(self.controller.snapshot().get("message") or "下发失败")

    def _read_drv_now(self):
        ok = self.controller.query_motor_drv()
        if not ok:
            self.msg_lbl.setText(self.controller.snapshot().get("message") or "当前不可读取驱动诊断")

    def _apply_microstep(self, ms_val):
        ok = self.controller.set_motor_microstep(ms_val, save=self.ms_save_chk.isChecked())
        if ok:
            mode = "并写入 Flash" if self.ms_save_chk.isChecked() else "（临时生效）"
            self.msg_lbl.setText(f"正在同步 XY 细分为 {ms_val} {mode}，完成后请重新一键回零")
        else:
            self.msg_lbl.setText(self.controller.snapshot().get("message") or "修改细分失败")

    def _switch_open_loop(self):
        # 严格强制 SAVE=0、开环安全电流 1000 mA，断电自动恢复闭环
        ok = self.controller.set_motor_loop_mode(False, open_ma=1000, save=False)
        if ok:
            self.msg_lbl.setText("已下发临时开环测试（SAVE=0, 1000 mA，断电自动恢复闭环）")
        else:
            self.msg_lbl.setText(self.controller.snapshot().get("message") or "切换开环失败")

    def _switch_closed_loop(self):
        ok = self.controller.set_motor_loop_mode(True, open_ma=None, save=False)
        if ok:
            self.msg_lbl.setText("已下发恢复闭环 FOC（SAVE=0）")
        else:
            self.msg_lbl.setText(self.controller.snapshot().get("message") or "恢复闭环失败")

    @staticmethod
    def _has_param_mismatch(mp, md):
        reasons = []
        if mp.get("M1V") and mp.get("M2V"):
            if mp.get("M1KP") != mp.get("M2KP"):
                reasons.append(f"Kp({mp['M1KP']}≠{mp['M2KP']})")
            if mp.get("M1KI") != mp.get("M2KI"):
                reasons.append(f"Ki({mp['M1KI']}≠{mp['M2KI']})")
            if mp.get("M1KD") != mp.get("M2KD"):
                reasons.append(f"Kd({mp['M1KD']}≠{mp['M2KD']})")
        if mp.get("M1MS") and mp.get("M2MS") and mp.get("M1MS") != mp.get("M2MS"):
            reasons.append(f"细分({mp['M1MS']}≠{mp['M2MS']})")
        if md.get("M1CV") and md.get("M2CV"):
            if md.get("M1MS") != md.get("M2MS") and not any(r.startswith("细分") for r in reasons):
                reasons.append(f"细分({md['M1MS']}≠{md['M2MS']})")
            if md.get("M1IP") != md.get("M2IP"):
                reasons.append(f"插补({md['M1IP']}≠{md['M2IP']})")
            if md.get("M1PM") != md.get("M2PM"):
                reasons.append(f"模式({md['M1PM']}≠{md['M2PM']})")
        return reasons

    def _sync_live(self):
        snap = self.controller.snapshot()
        info = snap.get("info") or {}
        mp = snap.get("motor_pid") or DEFAULT_MOTOR_PID
        md = snap.get("motor_drv") or DEFAULT_MOTOR_DRV
        has_mdrv = info.get("MDRV") == "1"

        # 串联顺序读取：等待首包 MPID 读完空闲后自动发起 MDRV 查询，避免与 pending 冲突
        if self._need_drv_refresh and has_mdrv and not snap.get("busy"):
            if snap.get("motor_pid_seq", 0) != self._init_pid_seq or self.tabs.currentIndex() == 1:
                self._need_drv_refresh = False
                self.controller.query_motor_drv()

        m1_ok = mp.get("M1V", 0) != 0
        m2_ok = mp.get("M2V", 0) != 0
        m1_s = f"{mp['M1KP']} / {mp['M1KI']} / {mp['M1KD']}" if m1_ok else "未读取"
        m2_s = f"{mp['M2KP']} / {mp['M2KI']} / {mp['M2KD']}" if m2_ok else "未读取"
        self.live_lbl.setText(
            f"M1（{mp.get('M1MS', 16)} 细分）：Kp / Ki / Kd = {m1_s}\n"
            f"M2（{mp.get('M2MS', 16)} 细分）：Kp / Ki / Kd = {m2_s}"
        )

        # Tab 2 驱动诊断展示与兼容降级
        for b in list(self.ms_buttons.values()) + [self.open_loop_btn, self.closed_loop_btn, self.read_drv_btn]:
            b.setEnabled(has_mdrv and not snap.get("busy"))
        if not has_mdrv:
            self.drv_info_lbl.setText("当前 STM32 固件不支持 MDRV 驱动诊断（0x42/0x1F/0x84/0x46），请先升级固件。")
        else:
            def fmt_drv(prefix):
                if not md.get(f"{prefix}CV"):
                    return f"{prefix}：尚未读取驱动配置"
                pm = self.PUL_MODE_NAMES.get(md.get(f"{prefix}PM", -1), str(md.get(f"{prefix}PM")))
                ip = "开" if md.get(f"{prefix}IP") else "关"
                fw = f"0x{md.get(f'{prefix}FW', 0):02X}" if md.get(f"{prefix}FW") else "—"
                hw = f"0x{md.get(f'{prefix}HW', 0):02X}" if md.get(f"{prefix}HW") else "—"
                pw = md.get(f"{prefix}PW", 0) / 10.0
                return (
                    f"{prefix}：FW={fw}/HW={hw} · 模式={pm} · {md.get(f'{prefix}MS')}细分 · 插补={ip} · "
                    f"开环={md.get(f'{prefix}OM')}mA · 限流={md.get(f'{prefix}LM')}mA · 到位窗={pw:.1f}°"
                )
            self.drv_info_lbl.setText(fmt_drv("M1") + "\n" + fmt_drv("M2"))

        # 顶部失配红色告警判定
        mismatches = self._has_param_mismatch(mp, md)
        if mismatches:
            self.mismatch_lbl.setText(
                "⚠ 检测到 M1/M2 参数不一致：" + "、".join(mismatches)
                + "（CoreXY 会产生波浪），建议先点击「42系出厂对齐」或同步细分！"
            )
            self.mismatch_lbl.setStyleSheet(
                "background: #fdecec; color: #b3261e; border: 1px solid #f2b8b5;"
                "border-radius: 6px; padding: 4px 8px; font-weight: 700;"
            )
        elif m1_ok and m2_ok:
            self.mismatch_lbl.setText("✓ M1 / M2 驱动与位置环 PID 参数对称")
            self.mismatch_lbl.setStyleSheet(
                "background: #e8f5ef; color: #136954; border: 1px solid #b7e1cd;"
                "border-radius: 6px; padding: 4px 8px; font-weight: 700;"
            )
        else:
            self.mismatch_lbl.setText("正在读取 M1/M2 驱动与 PID 参数…")
            self.mismatch_lbl.setStyleSheet("")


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


class RgbControlDialog(QDialog):
    """方案 A 专用：64 颗 PB4 WS2812B 触控调色与安全联动控制弹窗。"""

    def __init__(self, controller, initial_rgb, sleep_off, on_sleep_off_changed, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.on_sleep_off_changed = on_sleep_off_changed
        self.sleep_off = bool(sleep_off)
        self.mode = initial_rgb.get("mode", "AUTO")
        self.override_state = initial_rgb.get("override", "NONE")
        self.r = initial_rgb.get("r", 30)
        self.g = initial_rgb.get("g", 158)
        self.b = initial_rgb.get("b", 110)
        if self.mode in ("OFF", "AUTO") and (self.r, self.g, self.b) == (0, 0, 0):
            self.r, self.g, self.b = 30, 158, 110
        self.brightness = int(round(initial_rgb.get("bri", 90) * 100 / 255))
        self.setWindowTitle("WS2812B 灯光控制（64 颗 · PB4）")
        self.setFixedSize(740, 464)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        body = QHBoxLayout()
        body.setSpacing(12)

        # 左栏：虚拟灯珠光晕预览 + 4 模式切换 + 硬件规格标注
        left_card, left = card()
        left_card.setFixedWidth(232)
        left.setSpacing(10)
        left.addSpacing(4)

        preview_wrap = QHBoxLayout()
        preview_wrap.addStretch()
        preview_box = QFrame()
        preview_box.setObjectName("rgbPreviewBox")
        preview_box.setFixedSize(92, 92)
        pb_layout = QVBoxLayout(preview_box)
        pb_layout.setContentsMargins(0, 0, 0, 0)
        pb_layout.setAlignment(Qt.AlignCenter)
        self.preview_orb = QFrame()
        self.preview_orb.setFixedSize(52, 52)
        pb_layout.addWidget(self.preview_orb)
        preview_wrap.addWidget(preview_box)
        preview_wrap.addStretch()
        left.addLayout(preview_wrap)

        self.status_label = label("状态联动", "cardTitle")
        self.status_label.setAlignment(Qt.AlignCenter)
        left.addWidget(self.status_label)
        self.hex_label = label("#1E9E6E · 亮度 35%", "muted")
        self.hex_label.setAlignment(Qt.AlignCenter)
        left.addWidget(self.hex_label)

        left.addSpacing(4)
        left.addWidget(label("工作模式", "muted"))
        mode_grid = QGridLayout()
        mode_grid.setSpacing(8)
        self.mode_buttons = {}
        for idx, (text, code) in enumerate((("状态联动", "AUTO"), ("手动常亮", "SOLID"),
                                            ("柔和呼吸", "BREATH"), ("关闭灯光", "OFF"))):
            btn = button(text, lambda checked=False, c=code: self.select_mode(c))
            btn.setCheckable(True)
            btn.setMinimumHeight(46)
            self.mode_buttons[code] = btn
            mode_grid.addWidget(btn, idx // 2, idx % 2)
        left.addLayout(mode_grid)
        left.addStretch()
        hw_tag = label("64 颗 WS2812B · PB4 DMA", "rgbHardwareTag")
        hw_tag.setAlignment(Qt.AlignCenter)
        left.addWidget(hw_tag)
        body.addWidget(left_card)

        # 右栏：模式专属区（手动：预设色块 + 独立行 RGB 滑块；自动：2×2 状态联动表）+ 全局亮度 + 操作按钮
        right_card, right = card()
        right.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(10)
        self.right_title = label("预设色块（点击即选中）", "cardTitle")
        head.addWidget(self.right_title)
        head.addStretch()
        self.sleep_off_btn = button("", self.toggle_sleep_off)
        self.sleep_off_btn.setCheckable(True)
        self.sleep_off_btn.setMinimumHeight(34)
        head.addWidget(self.sleep_off_btn)
        right.addLayout(head)

        self.mode_stack = QStackedWidget()
        # Page 0: 手动调色（8 色预设 + 3 独立全宽 RGB 滑块行）
        manual_page = QWidget()
        manual_layout = QVBoxLayout(manual_page)
        manual_layout.setContentsMargins(0, 0, 0, 0)
        manual_layout.setSpacing(10)

        swatch_grid = QGridLayout()
        swatch_grid.setContentsMargins(0, 0, 0, 0)
        swatch_grid.setSpacing(8)
        self.swatch_buttons = []
        for idx, (name, pr, pg, pb) in enumerate(RGB_PRESETS):
            btn = button(name, lambda checked=False, rgb=(pr, pg, pb): self.pick_preset(*rgb))
            btn.setCheckable(True)
            btn.setIcon(color_dot_icon(f"#{pr:02X}{pg:02X}{pb:02X}", 15))
            btn.setMinimumHeight(40)
            swatch_grid.addWidget(btn, idx // 4, idx % 4)
            self.swatch_buttons.append((btn, (pr, pg, pb)))
        manual_layout.addLayout(swatch_grid)

        # 独立三行全宽 R / G / B 滑块，触控调节行程宽裕
        self.rgb_sliders = {}
        self.rgb_labels = {}
        rgb_box = QVBoxLayout()
        rgb_box.setSpacing(6)
        for key, name_text, obj, color_css in (("r", "R 红", "rgbSliderR", "#dc2626"),
                                               ("g", "G 绿", "rgbSliderG", "#16a34a"),
                                               ("b", "B 蓝", "rgbSliderB", "#2563eb")):
            row = QHBoxLayout()
            row.setSpacing(8)
            tag = label(name_text)
            tag.setFixedWidth(40)
            tag.setStyleSheet(f"color: {color_css}; font-weight: 700; font-size: 14px;")
            slider = QSlider(Qt.Horizontal)
            slider.setObjectName(obj)
            slider.setRange(0, 255)
            slider.setMinimumHeight(26)
            slider.valueChanged.connect(lambda val, ch=key: self._on_rgb_changed(ch, val))
            val_lbl = label("0", "muted")
            val_lbl.setFixedWidth(44)
            val_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            row.addWidget(tag)
            row.addWidget(slider, 1)
            row.addWidget(val_lbl)
            rgb_box.addLayout(row)
            self.rgb_sliders[key] = slider
            self.rgb_labels[key] = val_lbl
        manual_layout.addLayout(rgb_box)
        self.mode_stack.addWidget(manual_page)

        # Page 1: 状态联动说明表（自动模式隐藏 RGB 滑块，消除误导并给双行说明留足空间）
        legend_page = QWidget()
        legend_outer = QVBoxLayout(legend_page)
        legend_outer.setContentsMargins(0, 2, 0, 2)
        legend_outer.setSpacing(10)
        legend_grid = QGridLayout()
        legend_grid.setContentsMargins(0, 0, 0, 0)
        legend_grid.setSpacing(10)
        for idx, (dot_hex, title, desc) in enumerate((
            ("#1E9E6E", "空闲就绪", "翠绿常亮"),
            ("#2563EB", "三轴运动", "科技蓝指示"),
            ("#FF6E10", "打印作业", "作业暖橙稳定常驻"),
            ("#FF0000", "急停 / 失联", "64 颗全红覆盖"),
        )):
            item = QFrame()
            item.setObjectName("rgbLegendItem")
            item.setMinimumHeight(64)
            row = QHBoxLayout(item)
            row.setContentsMargins(12, 8, 12, 8)
            row.setSpacing(10)
            dot = QLabel()
            dot.setPixmap(color_dot_icon(dot_hex, 16).pixmap(16, 16))
            dot.setFixedSize(18, 18)
            row.addWidget(dot)
            text_col = QVBoxLayout()
            text_col.setSpacing(2)
            t_lbl = label(title)
            t_lbl.setStyleSheet("font-weight: 700; font-size: 14px; color: #223640;")
            d_lbl = label(desc, "muted", True)
            text_col.addWidget(t_lbl)
            text_col.addWidget(d_lbl)
            row.addLayout(text_col, 1)
            legend_grid.addWidget(item, idx // 2, idx % 2)
        legend_outer.addLayout(legend_grid)
        legend_outer.addWidget(label("自动模式下由 STM32 按设备状态实时切色，仅需调节下方全局亮度。", "muted", True))
        legend_outer.addStretch()
        self.mode_stack.addWidget(legend_page)
        right.addWidget(self.mode_stack, 1)

        # 全局亮度滑块（所有非 OFF 模式通用）
        bri_row = QHBoxLayout()
        bri_row.setSpacing(8)
        bri_tag = label("亮度", "cardTitle")
        bri_tag.setFixedWidth(40)
        bri_row.addWidget(bri_tag)
        self.bri_slider = QSlider(Qt.Horizontal)
        self.bri_slider.setObjectName("rgbSliderBri")
        self.bri_slider.setRange(0, 100)
        self.bri_slider.setMinimumHeight(30)
        self.bri_slider.valueChanged.connect(self._on_bri_changed)
        bri_row.addWidget(self.bri_slider, 1)
        self.bri_label = label("35%", "muted")
        self.bri_label.setFixedWidth(44)
        self.bri_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        bri_row.addWidget(self.bri_label)
        right.addLayout(bri_row)

        right.addWidget(label("高亮请确认 5V 供电裕量 · 急停全红与作业灯效始终优先", "muted", True))

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.off_btn = button("一键关灯", self.turn_off, "laserOff")
        self.off_btn.setMinimumHeight(44)
        self.apply_btn = button("立即应用", self.apply_rgb, "primary")
        self.apply_btn.setMinimumHeight(44)
        self.apply_btn.setMinimumWidth(118)
        close_btn = button("完成", self.accept)
        close_btn.setMinimumHeight(44)
        actions.addWidget(self.off_btn)
        actions.addStretch()
        actions.addWidget(self.apply_btn)
        actions.addWidget(close_btn)
        right.addLayout(actions)

        body.addWidget(right_card, 1)
        root.addLayout(body, 1)
        self._sync_ui()

    def select_mode(self, mode):
        self.mode = mode
        if mode != "OFF" and self.brightness == 0:
            self.brightness = 35
        self._sync_ui()

    def pick_preset(self, r, g, b):
        self.r, self.g, self.b = r, g, b
        if self.mode in ("AUTO", "OFF"):
            self.mode = "SOLID"
        if self.brightness == 0:
            self.brightness = 35
        self._sync_ui()

    def _on_bri_changed(self, value):
        self.brightness = int(value)
        self._sync_ui()

    def _on_rgb_changed(self, channel, value):
        setattr(self, channel, int(value))
        if self.mode in ("AUTO", "OFF"):
            self.mode = "SOLID"
        self._sync_ui()

    def toggle_sleep_off(self):
        self.sleep_off = not self.sleep_off
        if self.on_sleep_off_changed:
            self.on_sleep_off_changed(self.sleep_off)
        self._sync_ui()

    def turn_off(self):
        self.mode = "OFF"
        self.override_state = "NONE"
        self.controller.set_rgb("OFF")
        self._sync_ui()

    def apply_rgb(self):
        bri255 = int(round(self.brightness * 255 / 100))
        if self.mode == "OFF":
            ok = self.controller.set_rgb("OFF")
        elif self.mode == "AUTO":
            ok = self.controller.set_rgb("AUTO", brightness=bri255)
        else:
            ok = self.controller.set_rgb(self.mode, self.r, self.g, self.b, brightness=bri255)
        if ok:
            self.override_state = "NONE"
            self._sync_ui()
        return ok

    def _sync_ui(self):
        for code, btn in self.mode_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(code == self.mode)
            btn.blockSignals(False)
        self.sleep_off_btn.blockSignals(True)
        self.sleep_off_btn.setChecked(self.sleep_off)
        self.sleep_off_btn.setText("休眠熄灯：开" if self.sleep_off else "休眠熄灯：关")
        self.sleep_off_btn.blockSignals(False)

        is_auto = self.mode == "AUTO"
        is_off = self.mode == "OFF"
        self.mode_stack.setCurrentIndex(1 if is_auto else 0)
        self.right_title.setText("状态联动配色表" if is_auto else "预设色块（点击即选中）")

        self.bri_slider.blockSignals(True)
        self.bri_slider.setValue(self.brightness)
        self.bri_slider.setEnabled(not is_off)
        self.bri_slider.blockSignals(False)
        self.bri_label.setText(f"{self.brightness}%")

        rgb_enabled = self.mode in ("SOLID", "BREATH")
        for btn, rgb in self.swatch_buttons:
            btn.blockSignals(True)
            btn.setChecked(rgb_enabled and (self.r, self.g, self.b) == rgb)
            btn.blockSignals(False)
        for ch in ("r", "g", "b"):
            val = getattr(self, ch)
            slider = self.rgb_sliders[ch]
            slider.blockSignals(True)
            slider.setValue(val)
            slider.setEnabled(rgb_enabled)
            slider.blockSignals(False)
            self.rgb_labels[ch].setText(str(val))

        if self.override_state == "ESTOP":
            disp_r, disp_g, disp_b, disp_bri = 255, 0, 0, max(self.brightness, 65)
            status_text = "急停全红强制覆盖"
            status_css = "color: #b33d42; font-weight: 700;"
        elif self.override_state == "JOB":
            disp_r, disp_g, disp_b, disp_bri = 255, 110, 16, max(self.brightness, 50)
            status_text = "打印作业 · 稳定作业状态"
            status_css = "color: #c75b1a; font-weight: 700;"
        elif self.override_state == "LASER":
            disp_r, disp_g, disp_b, disp_bri = 255, 72, 0, max(self.brightness, 55)
            status_text = "激光出光警示橙覆盖"
            status_css = "color: #c75b1a; font-weight: 700;"
        elif is_off or self.brightness == 0:
            disp_r, disp_g, disp_b, disp_bri = 0, 0, 0, 0
            status_text = "已关闭"
            status_css = "color: #75868c; font-weight: 600;"
        elif is_auto:
            disp_r, disp_g, disp_b, disp_bri = 30, 158, 110, self.brightness
            status_text = "状态联动 · 自动"
            status_css = "color: #136954; font-weight: 700;"
        else:
            disp_r, disp_g, disp_b, disp_bri = self.r, self.g, self.b, self.brightness
            status_text = "柔和呼吸" if self.mode == "BREATH" else "手动常亮"
            status_css = "color: #136954; font-weight: 700;"

        self.status_label.setText(status_text)
        self.status_label.setStyleSheet(status_css)
        if disp_bri == 0:
            self.hex_label.setText("OFF · 亮度 0%")
            self.preview_orb.setStyleSheet("background: #26343a; border-radius: 26px; border: 2px solid #35474f;")
        else:
            hex_str = f"#{disp_r:02X}{disp_g:02X}{disp_b:02X}"
            self.hex_label.setText(f"{hex_str} · 亮度 {disp_bri}%")
            self.preview_orb.setStyleSheet(
                f"background: qradialgradient(cx:0.4, cy:0.35, radius:0.75, stop:0 #ffffff, stop:0.35 {hex_str}, stop:1 #16242a);"
                f"border-radius: 26px; border: 2px solid {hex_str};"
            )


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
        kind = event.type()
        if (kind in (QEvent.TouchEnd, QEvent.TouchCancel, QEvent.UngrabMouse,
                     QEvent.FocusOut, QEvent.WindowDeactivate, QEvent.EnabledChange)
                and hasattr(self, "engaged")):
            if kind != QEvent.EnabledChange or not self.isEnabled():
                self.release_control()
        return super().event(event)


class MainWindow(QMainWindow):
    def __init__(self, controller, wifi=None, preview=False, windowed=False,
                 camera=None, sleep_minutes=5, rgb_sleep_off=True, saved_thresholds=None,
                 hub=None, lan_server=None, hide_cursor=False):
        super().__init__()
        self.controller = controller
        self.wifi = wifi or NetworkManager()
        self.preview = preview
        self.hide_cursor = bool(hide_cursor)
        self.camera = camera
        self.lan_server = lan_server
        # 顶部状态胶囊防闪变缓存
        self._temp_disp_val = None
        self._temp_disp_at = -math.inf
        self._temp_pill_key = None
        self._rh_disp_val = None
        self._rh_disp_at = -math.inf
        self._rh_pill_key = None
        self._rgb_pill_key = None
        self._badge_pill_key = None
        if hub is not None:
            self.hub = hub
            self.timelapse = hub.timelapse or (TimelapseController(camera) if camera is not None else None)
        elif preview:
            from .preview import create_preview_hub
            self.hub = create_preview_hub(controller, camera=camera)
            self.timelapse = self.hub.timelapse or (TimelapseController(camera) if camera is not None else None)
        else:
            from .calibration import CalibrationManager
            from .job_queue import JobQueueManager
            from .lan_api import DeviceHubService
            from .print_streamer import PrintStreamer
            self.timelapse = TimelapseController(camera) if camera is not None else None
            cal = CalibrationManager()
            strm = PrintStreamer(controller, calibration=cal, timelapse=self.timelapse, camera=camera)
            jq = JobQueueManager(strm, calibration=cal, controller=controller)
            self.hub = DeviceHubService(controller, cal, jq, camera=camera, timelapse=self.timelapse)
        self.sleep_minutes = sleep_minutes
        self.rgb_sleep_off = bool(rgb_sleep_off)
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
        init_snap = self.controller.snapshot()
        self.z_cfg_specs = {
            "HRPM": (10, 200, "RPM", False),
            "HMA": (50, 1000, "mA", False),
            "HMS": (1, 200, "ms", False),
            "HSLR": (10, 600, "RPM", False),
            "HBACK": (0.0, 20.0, "mm", True),
            "XYMA": (50, 1000, "mA", False),
            "XYMS": (1, 200, "ms", False),
            "SKEW": (-0.1000, 0.1000, "", True),
            "SHZ": (5.0, 30.0, "Hz", True),
            "RLAG": (0.0, 25.0, "ms", True),
            "RBL": (0.0, 3.0, "mm", True),
        }
        self.z_cfg_values = dict(DEFAULT_Z_CONFIG)
        if isinstance(saved_thresholds, dict):
            for k, v in saved_thresholds.items():
                if k in self.z_cfg_specs and isinstance(v, (int, float)) and not isinstance(v, bool):
                    lo, hi, _u, is_f = self.z_cfg_specs[k]
                    clamped = max(lo, min(hi, float(v)))
                    dec = Z_CFG_FLOAT_DECIMALS.get(k, 1)
                    self.z_cfg_values[k] = round(clamped, dec) if is_f else int(round(clamped))
        self.z_cfg_values.update(init_snap.get("z_config") or {})
        self.z_cfg_seq = init_snap.get("z_config_seq", 0)
        self.z_cfg_dirty = False
        self._z_cfg_synced_conn = False
        self.z_cfg_labels = {}
        self.setWindowTitle("MT Laser · 设备控制")
        self.resize(1024, 600)
        self.setMinimumSize(1024, 600)
        self.setStyleSheet(STYLE)
        if self.hide_cursor:
            self.setCursor(Qt.BlankCursor)
        shell = QWidget()
        shell.setObjectName("shell")
        self.setCentralWidget(shell)
        outer = QHBoxLayout(shell)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(148)
        self.sidebar = side
        nav = QVBoxLayout(side)
        nav.setContentsMargins(10, 16, 10, 12)
        nav.setSpacing(8)
        nav.addWidget(label("MT LASER", "brand"))
        nav.addWidget(label("设备控制终端", "brandSub"))
        nav.addSpacing(8)
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        for i, title in enumerate(PAGE_TITLES):
            b = button(title, lambda checked=False, page=i: self.change_page(page))
            b.setMinimumHeight(54)
            b.setCheckable(True)
            self.nav_group.addButton(b, i)
            nav.addWidget(b)
        self.nav_group.button(0).setChecked(True)
        nav.addStretch()
        # 大尺寸急停拍键固定放置于左侧深色导航栏底部，任意页面一拍即停
        self.estop_button = button("急停", self.emergency, "estop")
        self.estop_button.setFixedHeight(124)
        nav.addWidget(self.estop_button)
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
        self.temp_badge = label("--.-°C", "tempBadge")
        self.temp_badge.setFixedHeight(34)
        self.temp_badge.setMinimumWidth(78)
        self.temp_badge.setAlignment(Qt.AlignCenter)
        h.addWidget(self.temp_badge, 0, Qt.AlignVCenter)
        h.addSpacing(6)
        self.rh_badge = label("--%RH", "rhBadge")
        self.rh_badge.setFixedHeight(34)
        self.rh_badge.setMinimumWidth(68)
        self.rh_badge.setAlignment(Qt.AlignCenter)
        h.addWidget(self.rh_badge, 0, Qt.AlignVCenter)
        h.addSpacing(8)
        self.rgb_pill = button("灯光 · 未连接", self.open_rgb_dialog, "rgbPill")
        self.rgb_pill.setIcon(color_dot_icon("#B7C4C7", 14))
        self.rgb_pill.setFixedHeight(34)
        self.rgb_pill.setMinimumWidth(140)
        h.addWidget(self.rgb_pill, 0, Qt.AlignVCenter)
        h.addSpacing(8)
        self.badge = label("设备未连接", "badge")
        self.badge.setFixedHeight(34)
        self.badge.setMinimumWidth(126)
        self.badge.setAlignment(Qt.AlignCenter)
        h.addWidget(self.badge, 0, Qt.AlignVCenter)
        content.addWidget(header)
        # 顶部全宽工业故障告警横幅（默认隐藏；设备故障表现激活时自动唤醒并醒目警示）
        self.fault_banner = QFrame()
        self.fault_banner.setObjectName("faultBanner")
        self.fault_banner.setFixedHeight(58)
        fb = QHBoxLayout(self.fault_banner)
        fb.setContentsMargins(18, 6, 18, 6)
        fb.setSpacing(12)
        fb_txt = QVBoxLayout()
        fb_txt.setSpacing(1)
        self.fault_banner_title = label("", "faultBannerTitle")
        self.fault_banner_sub = label("", "faultBannerSub")
        fb_txt.addWidget(self.fault_banner_title)
        fb_txt.addWidget(self.fault_banner_sub)
        fb.addLayout(fb_txt, 1)
        self.fault_banner_code = label("", "faultBannerCode")
        self.fault_banner_code.setAlignment(Qt.AlignCenter)
        fb.addWidget(self.fault_banner_code, 0, Qt.AlignVCenter)
        self.fault_banner.setVisible(False)
        self._fault_banner_key = None
        self._cloud_offline_woke = False
        content.addWidget(self.fault_banner)
        self.pages = QStackedWidget()
        content.addWidget(self.pages, 1)
        self.print_page = PrintPageWidget(self.hub, self.controller, camera=self.camera)
        self.pages.addWidget(self.print_page)
        self.pages.addWidget(self.control_page())
        self.pages.addWidget(self.device_page())
        self.pages.addWidget(self.settings_page())
        if self.camera is not None:
            self.camera_tier = self.camera.snapshot().get("tier", "T1")
        footer = QFrame()
        footer.setObjectName("footer")
        footer.setFixedHeight(72)
        f = QHBoxLayout(footer)
        f.setContentsMargins(20, 10, 20, 10)
        self.message = label("等待 STM32 USB 设备", "muted", True)
        self.message.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        f.addWidget(self.message, 1)
        self.unlock = button("允许操作", self.unlock_controls)
        f.addWidget(self.unlock)
        self.stop_button = button("停止运动", self.stop_all, "stop")
        self.stop_button.setFixedWidth(126)
        f.addWidget(self.stop_button)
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
            self.setWindowState(self.windowState() | Qt.WindowFullScreen)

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
        for axis, unit in (("X", "mm"), ("Y", "mm"), ("ZM", "mm")):
            box, items = card()
            row = QHBoxLayout()
            row.addWidget(label("Z 位置" if axis == "ZM" else axis + " 位置", "muted"))
            row.addStretch()
            row.addWidget(label(unit, "muted"))
            items.addLayout(row)
            self.coords[axis] = label("—", "value")
            items.addWidget(self.coords[axis])
            coords.addWidget(box)
        layout.addLayout(coords)
        body = QHBoxLayout()
        xy, xy_layout = card()
        xy_head = QHBoxLayout()
        xy_head.addWidget(label("XY 工作台", "cardTitle"))
        xy_head.addStretch()
        self.xy_current_badge = label("M1 — / M2 — mA", "zCurPill")
        self.xy_current_badge.setFixedHeight(26)
        xy_head.addWidget(self.xy_current_badge, 0, Qt.AlignVCenter)
        xy_layout.addLayout(xy_head)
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
        z_layout.setSpacing(10)
        z_head = QHBoxLayout()
        z_head.addWidget(label("Z 轴升降", "cardTitle"))
        z_head.addStretch()
        self.z_current_badge = label("— mA", "zCurPill")
        self.z_current_badge.setFixedHeight(26)
        z_head.addWidget(self.z_current_badge, 0, Qt.AlignVCenter)
        z_layout.addLayout(z_head)
        for text, direction in [("↑  按住上升", "U"), ("↓  按住下降", "D")]:
            b = HoldButton(text)
            b.begun.connect(lambda d=direction, btn=b: self.jog_press(btn, "Z", d))
            b.ended.connect(self.release_hold)
            self.motion_buttons.append(b)
            z_layout.addWidget(b, 1)
        self.z_status_label = label("12 mm/圈 · 未回零 · 阈值见系统设置", "muted")
        z_layout.addWidget(self.z_status_label)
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
        self.home_button = button("一键回零校准", self.home_all, "primary")
        origin_buttons.addWidget(self.home_button)
        for text, mode in [("设 XY 原点", "XY"), ("设 Z 零点", "Z")]:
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
        clear_btn = button("清除标定", lambda checked=False: self.set_origin("CLEAR"))
        self.motion_buttons.append(clear_btn)
        motor_buttons.addWidget(clear_btn)
        items.addLayout(motor_buttons)
        self.origin_state = label("XY 原点：未校准 · 限位状态未知", "muted")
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
        self.tabs.addTab(self.threshold_panel(), "回零与阈值")
        self.tabs.currentChanged.connect(self.tab_changed)
        layout.addWidget(self.tabs)
        return page

    def _add_threshold_stepper(self, layout, key, title, lo, hi, step, unit, is_float):
        row = QHBoxLayout()
        row.setSpacing(4)
        lbl = label(title, "muted")
        lbl.setFixedWidth(58)
        row.addWidget(lbl)
        minus_btn = button("−", lambda checked=False, k=key, d=-step, a=lo, b=hi, fl=is_float: self._nudge_z_cfg(k, d, a, b, fl), "stepBtn")
        plus_btn = button("+", lambda checked=False, k=key, d=step, a=lo, b=hi, fl=is_float: self._nudge_z_cfg(k, d, a, b, fl), "stepBtn")
        for b in (minus_btn, plus_btn):
            b.setAutoRepeat(True)
            b.setAutoRepeatDelay(350)
            b.setAutoRepeatInterval(45)
        val_btn = button(
            "—",
            lambda checked=False, k=key, t=title, a=lo, b=hi, u=unit, fl=is_float: self._edit_z_cfg_direct(k, t, a, b, u, fl),
            "zStepValBtn",
        )
        val_btn.setToolTip(f"点击直接输入 {title}（{lo}–{hi} {unit}）")
        row.addWidget(minus_btn)
        row.addWidget(val_btn, 1)
        row.addWidget(plus_btn)
        layout.addLayout(row)
        self.z_cfg_labels[key] = (val_btn, unit, is_float)

    def threshold_panel(self):
        panel = QWidget()
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(10, 6, 10, 6)
        outer.setSpacing(6)

        # 顶部单行实时监测条（XY 双电机 + Z 相电流与高度）
        live_bar = QFrame()
        live_bar.setObjectName("zLiveBar")
        live_bar.setFixedHeight(38)
        lb = QHBoxLayout(live_bar)
        lb.setContentsMargins(12, 4, 12, 4)
        lb.setSpacing(12)
        self.xy_cfg_cur_label = label("XY：M1 — / M2 — mA", "zLiveVal")
        self.z_cfg_cur_label = label("Z：— mA · 0.0 mm", "zLiveVal")
        lb.addWidget(self.xy_cfg_cur_label, 1)
        lb.addWidget(self.z_cfg_cur_label, 1)
        outer.addWidget(live_bar)

        # 中部双栏对称卡片（XY 防撞校准 + Z 向上回零）
        cols = QHBoxLayout()
        cols.setSpacing(10)

        xy_card, xy_lay = card()
        self.xy_cfg_card = xy_card
        xy_lay.setContentsMargins(10, 7, 10, 7)
        xy_lay.setSpacing(5)
        xy_lay.addWidget(label("XY 防撞与正交校准", "zCardTitle"))
        self._add_threshold_stepper(xy_lay, "XYMA", "过流电流", 50, 1000, 1, "mA", False)
        self._add_threshold_stepper(xy_lay, "XYMS", "确认时间", 1, 200, 1, "ms", False)
        self._add_threshold_stepper(xy_lay, "SKEW", "正交斜切", -0.1000, 0.1000, 0.0010, "", True)
        self._add_threshold_stepper(xy_lay, "SHZ", "整形频率", 5.0, 30.0, 0.5, "Hz", True)
        self._add_threshold_stepper(xy_lay, "RLAG", "相位延迟", 0.0, 25.0, 0.5, "ms", True)
        xy_lay.addStretch(1)
        cols.addWidget(xy_card, 1)

        home_card, home_lay = card()
        self.home_cfg_card = home_card
        home_lay.setContentsMargins(10, 7, 10, 7)
        home_lay.setSpacing(5)
        home_lay.addWidget(label("Z 向上回零（0x9A）", "zCardTitle"))
        self._add_threshold_stepper(home_lay, "HRPM", "回零转速", 10, 200, 1, "RPM", False)
        self._add_threshold_stepper(home_lay, "HMA", "碰撞电流", 50, 1000, 1, "mA", False)
        self._add_threshold_stepper(home_lay, "HMS", "确认时间", 1, 200, 1, "ms", False)
        self._add_threshold_stepper(home_lay, "HSLR", "检测转速", 10, 600, 1, "RPM", False)
        self._add_threshold_stepper(home_lay, "HBACK", "触顶回退", 0.0, 20.0, 0.1, "mm", True)
        home_lay.addStretch(1)
        cols.addWidget(home_card, 1)

        outer.addLayout(cols, 1)

        # 独立 XY 校准辅助工具条（脱离卡片，与参数步进器完全分离、绝不重叠）
        xy_tools = QHBoxLayout()
        xy_tools.setSpacing(8)
        self.skew_calc_btn = button("对角线换算", self._open_skew_calc_dialog, "zToolBtn")
        self.phase_calib_btn = button("双速相位/回差", self._open_phase_calib_dialog, "zToolBtn")
        self.motor_pid_btn = button("电机阻尼/诊断", self._open_motor_pid_dialog, "zToolBtn")
        self.skew_calc_btn.setFixedHeight(32)
        self.phase_calib_btn.setFixedHeight(32)
        self.motor_pid_btn.setFixedHeight(32)
        self.xy_cfg_status_box = label(
            "延迟 2.0 ms · 回差 0.00 mm（全速自适应）",
            "zHintInline",
            False,
        )
        self.xy_cfg_status_box.setMinimumWidth(0)
        self.xy_cfg_status_box.setFixedHeight(32)
        self.xy_cfg_status_box.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        xy_tools.addWidget(self.skew_calc_btn)
        xy_tools.addWidget(self.phase_calib_btn)
        xy_tools.addWidget(self.motor_pid_btn)
        xy_tools.addWidget(self.xy_cfg_status_box, 1)
        outer.addLayout(xy_tools)

        # 底部操作行
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.z_cfg_read_btn = button("读取设备参数", self.read_z_config)
        self.z_cfg_apply_btn = button("保存并应用", self.apply_z_config, "primary")
        self.z_cfg_apply_btn.setMinimumWidth(122)
        self.z_cfg_home_btn = button("单测 Z 回零", self.home_z)
        for b in (self.z_cfg_read_btn, self.z_cfg_apply_btn, self.z_cfg_home_btn):
            b.setFixedHeight(38)
        actions.addWidget(self.z_cfg_read_btn)
        actions.addWidget(self.z_cfg_apply_btn)
        actions.addStretch()
        actions.addWidget(self.z_cfg_home_btn)
        outer.addLayout(actions)

        self._sync_z_cfg_labels()
        self.threshold_panel_widget = panel
        return panel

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
        self.wifi_save_chk = QCheckBox("保存密码并下次自动连接")
        self.wifi_save_chk.setChecked(True)
        self.wifi_save_chk.setStyleSheet(
            "QCheckBox { font-size: 14px; font-weight: 600; spacing: 8px; } "
            "QCheckBox::indicator { width: 20px; height: 20px; }"
        )
        items.addWidget(self.wifi_save_chk)
        self.connect_button = button("连接网络", self.connect_wifi, "primary")
        self.disconnect_button = button("断开此网络", self.disconnect_wifi)
        self.forget_button = button("忘记此网络", self.forget_wifi)
        items.addWidget(self.connect_button)
        sub_ops = QHBoxLayout()
        sub_ops.setSpacing(8)
        sub_ops.addWidget(self.disconnect_button, 1)
        sub_ops.addWidget(self.forget_button, 1)
        items.addLayout(sub_ops)
        items.addWidget(label("勾选保存密码后，设备下次开机将自动重连。\n不会更改设备的 USB 控制连接。", "muted", True))
        body.addWidget(details, 2)
        outer.addLayout(body, 1)
        self.wifi_message = label("支持开放网络与 WPA 个人网络", "muted", True)
        outer.addWidget(self.wifi_message)
        return panel

    def maintenance_panel(self):
        panel = QWidget()
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(10)
        top_row = QHBoxLayout()
        top_row.setSpacing(10)
        info, items = card()
        items.setContentsMargins(12, 8, 12, 8)
        self.device_info = label("等待 USB 设备连接", "cardTitle", True)
        items.addWidget(self.device_info)
        top_row.addWidget(info, 3)

        lan_card, lan_items = card()
        lan_items.setContentsMargins(12, 8, 12, 8)
        lan_items.setSpacing(6)
        self.lan_info_lbl = label("局域网服务：就绪", "zCardTitle", True)
        lan_items.addWidget(self.lan_info_lbl)
        lan_ops = QHBoxLayout()
        lan_ops.setSpacing(8)
        self.lan_pin_lbl = label("配对码：------", "zCurPill")
        self.lan_refresh_pin_btn = button("刷新配对码", self._refresh_lan_pin)
        self.lan_refresh_pin_btn.setMinimumHeight(34)
        self.local_lock_btn = button("本地维护锁：关", self._toggle_local_lock)
        self.local_lock_btn.setCheckable(True)
        self.local_lock_btn.setMinimumHeight(34)
        lan_ops.addWidget(self.lan_pin_lbl)
        lan_ops.addWidget(self.lan_refresh_pin_btn)
        lan_ops.addWidget(self.local_lock_btn)
        lan_items.addLayout(lan_ops)
        top_row.addWidget(lan_card, 4)
        outer.addLayout(top_row)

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

    def _refresh_lan_pin(self):
        pin = self.hub.pairing.refresh_pin()
        self.lan_pin_lbl.setText(f"配对码：{pin}")

    def _toggle_local_lock(self):
        locked = bool(self.local_lock_btn.isChecked())
        self.controller.set_local_maintenance_lock(locked)
        self.local_lock_btn.setText("本地维护锁：开" if locked else "本地维护锁：关")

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
        if index == 3 and self.tabs.currentIndex() == 0:
            self.wifi_scan()
        elif index == 3 and self.tabs.currentIndex() == 3 and not self.z_cfg_dirty:
            self.controller.query_z_config()

    def tab_changed(self, index):
        if index == 0:
            self.wifi_scan()
        elif index == 3 and not self.z_cfg_dirty:
            self.controller.query_z_config()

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
        held = self.held
        self.held = None
        if held is not None:
            held.engaged = False
            held.setDown(False)
        self.controller.release_hold()

    def stop_all(self):
        self.held = None
        for btn in self.motion_buttons:
            if isinstance(btn, HoldButton):
                btn.engaged = False
                btn.setDown(False)
        self.controller.stop_motion()

    def emergency(self):
        self.held = None
        for btn in self.motion_buttons:
            if isinstance(btn, HoldButton):
                btn.engaged = False
                btn.setDown(False)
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
        if self.confirm("确认标定", "清除 XYZ 原点标定和防越界软限位？" if mode == "CLEAR" else "将当前位置设置为工作零点？这不会自动寻找限位开关。"):
            self.controller.set_origin(mode)

    def home_all(self):
        cfg = self.controller.snapshot().get("z_config") or DEFAULT_Z_CONFIG
        if self.confirm(
            "确认一键回零校准",
            f"设备将先关闭激光，按安全顺序：\n"
            f"1. 先将 Z 轴向上多次轻触回零（粗触 {int(cfg.get('HRPM', 40))} RPM → 微退 3 mm → 慢速 12 RPM 精校，阈值 {int(cfg.get('HMA', 300))} mA）并下退 {float(cfg.get('HBACK', 2.0)):.1f} mm 设顶零；\n"
            f"2. 再顺序向左(X−)与向上(Y−)回零至左上角限位设零。\n"
            f"校准后将自动禁止越过已校准原点，确认开始？",
        ):
            self.controller.home_all()

    def home_xy(self):
        if self.confirm(
            "确认 XY 自动回零",
            "设备将先关闭激光，再顺序向左(X−)与向上(Y−)寻零至左上角限位并退离设零（不动 Z 轴）。\n过程中可随时点击停止或急停，确认开始？",
        ):
            self.controller.home_xy("XY")

    def _nudge_z_cfg(self, key, delta, lo, hi, is_float):
        cur = float(self.z_cfg_values.get(key, lo))
        nxt = max(lo, min(hi, cur + delta))
        dec = Z_CFG_FLOAT_DECIMALS.get(key, 1)
        self.z_cfg_values[key] = round(nxt, dec) if is_float else int(round(nxt))
        self.z_cfg_dirty = True
        self._sync_z_cfg_labels()

    def _edit_z_cfg_direct(self, key, title, lo, hi, unit, is_float):
        cur = self.z_cfg_values.get(key, lo)
        dec = Z_CFG_FLOAT_DECIMALS.get(key, 1)
        dialog = ThresholdInputDialog(title, cur, lo, hi, unit, is_float, self, decimals=dec)
        accepted = dialog.exec() == QDialog.Accepted and dialog.parsed_value is not None
        value = dialog.parsed_value
        dialog.deleteLater()
        if accepted:
            self.z_cfg_values[key] = value
            self.z_cfg_dirty = True
            self._sync_z_cfg_labels()
            return True
        return False

    def _open_skew_calc_dialog(self):
        cur = float(self.z_cfg_values.get("SKEW", 0.0))
        dlg = SkewCalibDialog(cur, self)
        accepted = dlg.exec() == QDialog.Accepted and dlg.computed_skew is not None
        val = dlg.computed_skew
        dlg.deleteLater()
        if accepted:
            self.z_cfg_values["SKEW"] = round(float(val), 4)
            self.z_cfg_dirty = True
            self._sync_z_cfg_labels()
            return True
        return False

    def _open_phase_calib_dialog(self):
        cur_lag = float(self.z_cfg_values.get("RLAG", 2.0))
        cur_bl = float(self.z_cfg_values.get("RBL", 0.0))
        dlg = PhaseLagCalibDialog(cur_lag, cur_bl, self)
        accepted = dlg.exec() == QDialog.Accepted and dlg.result_rlag is not None
        rlag_val, rbl_val = dlg.result_rlag, dlg.result_rbl
        dlg.deleteLater()
        if accepted:
            self.z_cfg_values["RLAG"] = round(float(rlag_val), 1)
            self.z_cfg_values["RBL"] = round(float(rbl_val), 2)
            self.z_cfg_dirty = True
            self._sync_z_cfg_labels()
            return True
        return False

    def _open_motor_pid_dialog(self):
        dlg = MotorPidDialog(self.controller, self)
        dlg.exec()
        dlg.deleteLater()

    def _sync_z_cfg_labels(self):
        for key, (lbl, unit, is_float) in self.z_cfg_labels.items():
            val = self.z_cfg_values.get(key, 0)
            if is_float:
                dec = Z_CFG_FLOAT_DECIMALS.get(key, 1)
                txt = f"{float(val):+.{dec}f}" if key == "SKEW" else f"{float(val):.{dec}f}"
                lbl.setText(f"{txt} {unit}".strip())
            else:
                lbl.setText(f"{int(round(val))} {unit}".strip())
        if hasattr(self, "xy_cfg_status_box"):
            rbl = float(self.z_cfg_values.get("RBL", 0.0))
            rlag = float(self.z_cfg_values.get("RLAG", 2.0))
            self.xy_cfg_status_box.setText(
                f"延迟 {rlag:.1f} ms · 回差 {rbl:.2f} mm（全速自适应）"
            )
        if hasattr(self, "z_cfg_apply_btn"):
            self.z_cfg_apply_btn.setText("保存并应用*" if self.z_cfg_dirty else "保存并应用")

    def read_z_config(self):
        self.z_cfg_dirty = False
        self._sync_z_cfg_labels()
        return self.controller.query_z_config()

    def apply_z_config(self):
        snap = self.controller.snapshot()
        has_xy_oc = snap["info"].get("XY_OC") == "1"
        has_skew = snap["info"].get("SKEW") == "1"
        has_shz = snap["info"].get("SHZ") == "1"
        has_rlag = snap["info"].get("RLAG") == "1"
        payload = {k: self.z_cfg_values[k] for k in self.z_cfg_specs
                   if (has_xy_oc or k not in ("XYMA", "XYMS"))
                   and (has_skew or k != "SKEW")
                   and (has_shz or k != "SHZ")
                   and (has_rlag or k not in ("RLAG", "RBL"))}
        ok = self.controller.set_z_config(**payload)
        if ok:
            self.z_cfg_dirty = False
            self._sync_z_cfg_labels()
            if (not self.preview) or (self.settings_path is not None):
                self.write_settings()
        return ok

    def home_z(self):
        if self.z_cfg_dirty:
            self.notify("请先保存参数", "检测到尚未下发的新参数，请先点击「保存并应用*」后再执行 Z 向上回零。")
            return False
        cfg = self.z_cfg_values
        if self.confirm(
            "确认单测 Z 轴向上回零",
            f"设备将先关闭激光，执行 Z 轴向上多次轻触回零（粗触 {int(cfg.get('HRPM', 40))} RPM → 微退 3.0 mm → 慢速 12 RPM 二次精校，阈值 {int(cfg.get('HMA', 300))} mA），触顶确认后下退 {float(cfg.get('HBACK', 2.0)):.1f} mm 设零。\n确认开始？",
        ):
            return self.controller.home_z()
        return False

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

    def set_rgb_sleep_off(self, enabled, persist=True):
        self.rgb_sleep_off = bool(enabled)
        if persist:
            self.write_settings()

    def open_rgb_dialog(self):
        self.release_hold()
        state = self.controller.snapshot()
        if state["connection"] != "ready" or state["info"].get("RGB") != "1":
            self.notify("灯光不可用", "当前未连接设备，或 STM32 固件不支持 WS2812B 灯光控制。")
            return
        initial_rgb = parse_rgb_telemetry(state["telemetry"].get("RGB", ""))
        dialog = RgbControlDialog(
            self.controller,
            initial_rgb,
            self.rgb_sleep_off,
            self.set_rgb_sleep_off,
            self,
        )
        dialog.exec()
        dialog.deleteLater()
        self.refresh()

    def goto(self):
        try:
            x, y = float(self.x_input.text()), float(self.y_input.text())
        except ValueError:
            self.notify("数值无效", "请输入有效的 X/Y 数值。")
            return
        self.controller.goto(x, y, self.rpm)

    def unlock_controls(self):
        if getattr(self.controller, "is_fault_drill_locked", lambda: False)():
            reason = getattr(self.controller, "fault_drill_lock_reason", lambda: "")() or "工业故障演练"
            self.notify("故障急停锁定中", f"当前存在未排除的工业故障（{reason}），电机与激光已急停锁定；请先在管理员端排除故障后再操作。")
            return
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
        thresholds = {k: self.z_cfg_values[k] for k in self.z_cfg_specs if k in self.z_cfg_values}
        device_settings.save({"sleep_minutes": self.sleep_minutes,
                              "camera_tier": self.camera_tier,
                              "rgb_sleep_off": self.rgb_sleep_off,
                              "thresholds": thresholds}, self.settings_path)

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

    def _is_busy_for_sleep(self):
        """判断设备是否正忙（延时摄影/打印队列/流控作业/轴运动中），忙时严禁自动休眠。"""
        if self.timelapse and self.timelapse.snapshot().get("active"):
            return True
        if self.hub is not None and getattr(self.hub, "job_queue", None) is not None:
            jq = self.hub.job_queue
            strm = getattr(jq, "streamer", None)
            if strm is not None and strm.is_active():
                return True
            try:
                if (jq.snapshot() or {}).get("active") is not None:
                    return True
            except Exception:
                pass
        if hasattr(self.controller, "is_print_or_motion_active") and self.controller.is_print_or_motion_active():
            return True
        tel = (self.controller.snapshot() or {}).get("telemetry") or {}
        if tel.get("PR", "IDLE") in ("BUF", "RUN", "PAUSING", "PAUSED"):
            return True
        if tel.get("STATE", "IDLE") not in ("IDLE", "") or tel.get("ZS", "IDLE") not in ("IDLE", ""):
            return True
        return False

    def enter_sleep(self):
        if self.sleep_minutes <= 0:
            return
        if self._is_busy_for_sleep():
            # 打印、回零、延时摄影或运动期间延后休眠，绝不锁操作锁或中断打印
            self.reset_idle()
            return
        if not self.controller.enter_sleep(rgb_off=self.rgb_sleep_off):
            self.reset_idle()
            return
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
            saved_tag = "已保存（自动连接）" if network.saved else "未保存"
            self.network_detail.setText(
                f"{'已连接' if network.active else '可连接'} · 信号 {network.signal}% · {saved_tag}\n"
                f"{network.security or '开放网络'} · {network.interface}"
            )
        else:
            self.network_name.setText("选择 Wi-Fi 网络")
            self.network_detail.setText("选择后可连接、断开或忘记该网络。")

    def connect_wifi(self):
        row = self.network_list.currentRow()
        if self.wifi_future or not 0 <= row < len(self.networks):
            return
        self.release_hold()
        network = self.networks[row]
        save_pwd = bool(self.wifi_save_chk.isChecked())
        password = ""
        if network.saved:
            self.wifi_action = "connect"
            self.wifi_future = self.worker.submit(self.wifi.connect, network, "", save_pwd)
            self.wifi_message.setText("正在使用已保存密码连接，请稍候…")
            return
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
        self.wifi_future = self.worker.submit(self.wifi.connect, network, password, save_pwd)
        password = ""
        self.wifi_message.setText("正在连接并保存密码，请稍候…" if save_pwd else "正在临时连接，请稍候…")

    def forget_wifi(self):
        row = self.network_list.currentRow()
        if self.wifi_future or not 0 <= row < len(self.networks):
            return
        network = self.networks[row]
        if network.saved and self.confirm("忘记 Wi-Fi", f"删除已保存的 {network.ssid} 密码并取消下次自动连接？"):
            self.wifi_action = "forget"
            self.wifi_future = self.worker.submit(self.wifi.forget, network)
            self.wifi_message.setText("正在删除已保存网络配置…")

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
                        st_txt = "已连接" if network.active else f"{network.signal}%"
                        if network.saved:
                            st_txt += " · 已保存"
                        item = QListWidgetItem(f"{network.ssid}    {st_txt}    {network.security or '开放'}")
                        item.setData(Qt.UserRole, network.bssid)
                        self.network_list.addItem(item)
                        if network.bssid == identity:
                            self.network_list.setCurrentItem(item)
                    summary = "  /  ".join(f"{s['interface']}  {s['connection']}  ·  {s['ip']}" for s in self.network_status)
                    self.wifi_summary.setText(summary or "尚未连接")
                    self.wifi_message.setText(f"发现 {len(self.networks)} 个接入点 · 支持保存密码与开机自动连接")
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
        if hasattr(self, "forget_button"):
            self.forget_button.setEnabled(self.wifi_future is None and network is not None and network.saved)
        visible = self.pages.currentIndex() == 3 and self.tabs.currentIndex() == 0
        if visible and time.monotonic() >= self.next_wifi_refresh:
            self.next_wifi_refresh = time.monotonic() + 15
            self.wifi_scan()

    # ---------------------------------------------------------------- refresh
    def refresh(self):
        self.controller.pulse()
        if self.held:
            if (self.held.engaged and self.held.isDown()
                    and self.held.isVisible() and self.held.isEnabled()):
                self.controller.renew_hold()
            else:
                self.release_hold()
        state = self.controller.snapshot()
        tel = dict(state["telemetry"])
        drill = self.hub.get_active_fault_drill() if (self.hub is not None and hasattr(self.hub, "get_active_fault_drill")) else None
        drill_type = str(drill.get("fault_type") or "") if isinstance(drill, dict) else ""
        cloud_alert = (
            self.hub.get_cloud_link_alert()
            if (not drill and self.hub is not None and hasattr(self.hub, "get_cloud_link_alert"))
            else None
        )
        if drill:
            self._cloud_offline_woke = False
            if self.overlay.isVisible():
                self.overlay.hide()
                if self.camera is not None:
                    self.camera.set_tier(self.camera_tier)
            self.reset_idle()
            b_bg = str(drill.get("banner_bg") or "#b91c1c")
            b_title = f"🚨 工业故障告警 · {drill.get('banner_title', '')}"
            b_sub = str(drill.get("banner_sub") or "")
            b_code = str(drill.get("pdm_code") or "ALARM")
            b_key = (b_bg, "#fca5a5", b_title, b_sub, b_code)
            if b_key != self._fault_banner_key:
                self._fault_banner_key = b_key
                self.fault_banner.setStyleSheet(f"#faultBanner {{ background: {b_bg}; border-bottom: 2px solid #fca5a5; }}")
                self.fault_banner_title.setText(b_title)
                self.fault_banner_sub.setText(b_sub)
                self.fault_banner_code.setText(b_code)
            if not self.fault_banner.isVisible():
                self.fault_banner.setVisible(True)
            now_wave = time.time()
            if drill_type == "xy_motor_mismatch":
                tel["M1C"] = str(int(round(754.0 + 18.0 * math.sin(now_wave * 1.7))))
                tel["M2C"] = str(int(round(192.0 + 6.0 * math.cos(now_wave * 1.3))))
            elif drill_type == "sht4x_disconnect":
                tel["TEMP"] = "NA"
                tel["RH"] = "NA"
            elif drill_type == "cavity_overtemp":
                tel["TEMP"] = f"{58.6 + 0.3 * math.sin(now_wave * 1.7):.1f}"
                tel["RH"] = "36.2"
        elif cloud_alert:
            ca_state = str(cloud_alert.get("state") or "")
            if ca_state == "offline":
                if not self._cloud_offline_woke:
                    self._cloud_offline_woke = True
                    if self.overlay.isVisible():
                        self.overlay.hide()
                        if self.camera is not None:
                            self.camera.set_tier(self.camera_tier)
                    self.reset_idle()
                icon = "📡"
            else:
                self._cloud_offline_woke = False
                icon = "✅"
            b_bg = str(cloud_alert.get("banner_bg") or "#6b21a8")
            b_border = str(cloud_alert.get("banner_border") or "#d8b4fe")
            b_title = f"{icon} {cloud_alert.get('banner_title', '')}"
            b_sub = str(cloud_alert.get("banner_sub") or "")
            b_code = str(cloud_alert.get("pdm_code") or "离线自治")
            b_key = (b_bg, b_border, b_title, b_sub, b_code)
            if b_key != self._fault_banner_key:
                self._fault_banner_key = b_key
                self.fault_banner.setStyleSheet(f"#faultBanner {{ background: {b_bg}; border-bottom: 2px solid {b_border}; }}")
                self.fault_banner_title.setText(b_title)
                self.fault_banner_sub.setText(b_sub)
                self.fault_banner_code.setText(b_code)
            if not self.fault_banner.isVisible():
                self.fault_banner.setVisible(True)
        else:
            self._cloud_offline_woke = False
            if self.fault_banner.isVisible():
                self.fault_banner.setVisible(False)
                self._fault_banner_key = None
        ready = state["connection"] == "ready" and state["fresh"]
        allowed = ready and not state["inhibited"] and not state["busy"]
        try:
            laser_permille = max(0, min(1000, int(tel.get("LASER", "0"))))
        except ValueError:
            laser_permille = 0
        fan_on = tel.get("FAN") == "1"
        has_laser = state["info"].get("LASER") == "1"
        has_fan = state["info"].get("FAN") == "1"
        has_rgb = state["info"].get("RGB") == "1"

        # 读取本机打印流状态，使任务跨阶段（回零→光栅→矢量→冷却）时胶囊稳定不闪回空闲
        streamer_st = ""
        if self.hub is not None and getattr(self.hub, "job_queue", None) is not None:
            strm = getattr(self.hub.job_queue, "streamer", None)
            if strm is not None:
                streamer_st = str((strm.snapshot() or {}).get("status", ""))
        job_paused = (streamer_st in ("pausing", "paused")) or (tel.get("PR") == "PAUSED")
        job_running = (streamer_st in ("preparing", "prefilling", "running", "cooldown")) or (
            tel.get("PR") in ("RUN", "BUF", "PAUSING")
        )
        # 若远程批准打印自动唤醒了控制器，同步撤掉触屏休眠遮罩并恢复摄像头档位
        if self.overlay.isVisible() and not state.get("sleeping"):
            self.overlay.hide()
            if self.camera is not None:
                self.camera.set_tier(self.camera_tier)
            self.reset_idle()
        # 打印作业或轴运动活跃期间持续重置无操作休眠计时器，确保打印全程绝不触发休眠
        if job_running or job_paused or tel.get("STATE", "IDLE") not in ("IDLE", "") or tel.get("ZS", "IDLE") not in ("IDLE", ""):
            self.reset_idle()

        # 1) 顶部温度胶囊（带温和防抖与变更判定，杜绝 10 Hz 末位跳字闪烁）
        raw_temp = tel.get("TEMP", "")
        temp_val = None
        if ready and raw_temp and raw_temp != "NA":
            try:
                parsed = float(raw_temp)
                if parsed == parsed and -100.0 <= parsed <= 200.0:
                    temp_val = round(parsed, 1)
            except ValueError:
                temp_val = None
        now_mono = time.monotonic()
        if temp_val is None:
            self._temp_disp_val = None
            self._temp_disp_at = now_mono
            temp_text = "--.-°C"
            temp_css = "background: #f2f4f4; color: #8c9ca1; border: 1px solid #e3e9ea;"
            temp_zone = "na"
        else:
            zone_of = lambda v: "high" if v >= 65.0 else ("warn" if v >= 50.0 else "ok")
            need_update = (
                self._temp_disp_val is None
                or abs(temp_val - self._temp_disp_val) >= 0.3
                or zone_of(temp_val) != zone_of(self._temp_disp_val)
                or (now_mono - self._temp_disp_at) >= 2.0
            )
            if need_update:
                self._temp_disp_val = temp_val
                self._temp_disp_at = now_mono
            disp_t = self._temp_disp_val
            temp_text = f"{disp_t:.1f}°C"
            temp_zone = zone_of(disp_t)
            if temp_zone == "high":
                temp_css = "background: #fde8e8; color: #b33d42; border: 1px solid #e5a3a6; font-weight: 700;"
            elif temp_zone == "warn":
                temp_css = "background: #fff1db; color: #86521e; border: 1px solid #edd0a0; font-weight: 700;"
            else:
                temp_css = ""
        if drill_type == "sht4x_disconnect":
            temp_text = "传感断线"
            temp_css = "background: #fde8e8; color: #b33d42; border: 1px solid #e5a3a6; font-weight: 800;"
            temp_zone = "fault_na"
        elif drill_type == "cavity_overtemp":
            temp_text = f"{tel.get('TEMP', '58.6')}°C"
            temp_css = "background: #dc2626; color: #ffffff; border: 1px solid #f87171; font-weight: 800;"
            temp_zone = "fault_hot"
        temp_key = (temp_text, temp_zone)
        if temp_key != self._temp_pill_key:
            self._temp_pill_key = temp_key
            self.temp_badge.setText(temp_text)
            self.temp_badge.setStyleSheet(temp_css)

        # 1b) 顶部湿度胶囊（位于温度胶囊旁，带防抖与高湿受潮预警着色）
        raw_rh = tel.get("RH", "")
        rh_val = None
        if ready and raw_rh and raw_rh != "NA":
            try:
                parsed_rh = float(raw_rh)
                if parsed_rh == parsed_rh and 0.0 <= parsed_rh <= 100.0:
                    rh_val = round(parsed_rh, 1)
            except ValueError:
                rh_val = None
        if rh_val is None:
            self._rh_disp_val = None
            self._rh_disp_at = now_mono
            rh_text = "--%RH"
            rh_css = "background: #f2f4f4; color: #8c9ca1; border: 1px solid #e3e9ea;"
            rh_zone = "na"
        else:
            rh_warn_lim = 70.0
            if self.hub is not None and getattr(self.hub, "edge_rules", None) is not None:
                try:
                    rh_warn_lim = float(self.hub.edge_rules.get_config().get("rh_warn_pct", 70.0))
                except Exception:
                    rh_warn_lim = 70.0
            rh_zone_of = lambda v: "high" if v >= rh_warn_lim else "ok"
            rh_need_update = (
                self._rh_disp_val is None
                or abs(rh_val - self._rh_disp_val) >= 0.5
                or rh_zone_of(rh_val) != rh_zone_of(self._rh_disp_val)
                or (now_mono - self._rh_disp_at) >= 2.0
            )
            if rh_need_update:
                self._rh_disp_val = rh_val
                self._rh_disp_at = now_mono
            disp_rh = self._rh_disp_val
            rh_text = f"{disp_rh:.0f}%RH"
            rh_zone = rh_zone_of(disp_rh)
            if rh_zone == "high":
                rh_css = "background: #fff1db; color: #86521e; border: 1px solid #edd0a0; font-weight: 700;"
            else:
                rh_css = ""
        if drill_type == "sht4x_disconnect":
            rh_text = "NA"
            rh_css = "background: #fde8e8; color: #b33d42; border: 1px solid #e5a3a6; font-weight: 800;"
            rh_zone = "fault_na"
        rh_key = (rh_text, rh_zone)
        if rh_key != self._rh_pill_key:
            self._rh_pill_key = rh_key
            self.rh_badge.setText(rh_text)
            self.rh_badge.setStyleSheet(rh_css)

        # 2) 顶部灯光胶囊（打印作业期全程稳定显示「作业状态」，绝不随瞬时激光开关闪烁）
        rgb_state = parse_rgb_telemetry(tel.get("RGB", ""))
        if ready and has_rgb:
            ovr = rgb_state["override"]
            if ovr == "ESTOP":
                rgb_icon, rgb_text = "#FF0000", "灯光 · 急停全红"
                rgb_css = "background: #fde8e8; color: #b33d42; border: 1px solid #e5a3a6; font-weight: 700;"
            elif ovr == "JOB" or job_running or job_paused:
                rgb_icon = "#F59E0B" if job_paused else "#FF6E10"
                rgb_text = "灯光 · 作业暂停" if job_paused else "灯光 · 作业状态"
                rgb_css = "background: #fff4e8; color: #9a4412; border: 1px solid #f0cba8; font-weight: 700;"
            elif ovr == "LASER":
                rgb_icon, rgb_text = "#FF4800", "灯光 · 出光警示"
                rgb_css = "background: #fff1db; color: #b54708; border: 1px solid #edd0a0; font-weight: 700;"
            elif rgb_state["mode"] == "OFF":
                rgb_icon, rgb_text, rgb_css = "#9AAEB4", "灯光 · 已关", ""
            elif rgb_state["mode"] == "AUTO":
                rgb_icon, rgb_text, rgb_css = "#" + rgb_state["hex"], "灯光 · 状态联动", ""
            else:
                pct = int(round(rgb_state["bri"] * 100 / 255))
                tag = "呼吸" if rgb_state["mode"] == "BREATH" else "常亮"
                rgb_icon, rgb_text, rgb_css = "#" + rgb_state["hex"], f"灯光 · {tag} {pct}%", ""
            rgb_enabled = not state["busy"]
        elif ready:
            rgb_icon, rgb_text, rgb_css, rgb_enabled = "#B7C4C7", "灯光 · 请升级", "", False
        else:
            rgb_icon, rgb_text, rgb_css, rgb_enabled = "#B7C4C7", "灯光 · 未连接", "", False
        rgb_key = (rgb_icon, rgb_text, rgb_css, rgb_enabled)
        if rgb_key != self._rgb_pill_key:
            self._rgb_pill_key = rgb_key
            self.rgb_pill.setIcon(color_dot_icon(rgb_icon, 14))
            self.rgb_pill.setText(rgb_text)
            self.rgb_pill.setStyleSheet(rgb_css)
            self.rgb_pill.setEnabled(rgb_enabled)

        # 3) 顶部设备状态胶囊（由「USB 状态」升级为稳定「设备状态」，不跳变显示激光功率）
        conn_st = state["connection"]
        if not ready:
            dev_map = {
                "disconnected": ("设备未连接", "color: #86521e; background: #fff1db;"),
                "connecting": ("正在连接", "color: #86521e; background: #fff1db;"),
                "ready": ("状态同步中", "color: #86521e; background: #fff1db;"),
                "bootloader": ("引导模式", "color: #86521e; background: #fff1db;"),
                "upgrading": ("正在升级", "color: #155e75; background: #dff2f5; font-weight: 700;"),
            }
            dev_text, dev_css = dev_map.get(conn_st, ("设备未连接", "color: #86521e; background: #fff1db;"))
        elif rgb_state["override"] == "ESTOP":
            dev_text, dev_css = "设备急停", "color: #b33d42; background: #fde8e8; font-weight: 700;"
        elif job_running:
            dev_text, dev_css = "设备作业中", "color: #155e75; background: #dff2f5; font-weight: 700;"
        elif job_paused:
            dev_text, dev_css = "作业已暂停", "color: #86521e; background: #fff1db; font-weight: 700;"
        elif tel.get("STATE") == "HOMING" and tel.get("ZS") == "HOME":
            dev_text, dev_css = "一键回零中", "color: #0369a1; background: #e0f2fe; font-weight: 700;"
        elif tel.get("STATE") == "HOMING":
            dev_text, dev_css = "设备回零中", "color: #0369a1; background: #e0f2fe; font-weight: 700;"
        elif tel.get("ZS") == "HOME":
            dev_text, dev_css = "Z 回零中", "color: #0369a1; background: #e0f2fe; font-weight: 700;"
        elif tel.get("AIM") == "1":
            dev_text, dev_css = "弱光瞄准", "color: #86521e; background: #fff1db; font-weight: 600;"
        elif tel.get("STATE") == "IDLE" and tel.get("ZS") == "IDLE":
            dev_text, dev_css = "设备空闲", "color: #28755f; background: #e2f3eb;"
        else:
            dev_text, dev_css = "设备运动中", "color: #0369a1; background: #e0f2fe;"
        if drill:
            dev_text = str(drill.get("badge_text") or "设备故障")
            dev_css = "color: #ffffff; background: #dc2626; font-weight: 800;"
        elif (
            cloud_alert
            and cloud_alert.get("state") == "offline"
            and ready
            and rgb_state["override"] != "ESTOP"
            and not job_running
            and not job_paused
            and tel.get("STATE") != "HOMING"
            and tel.get("ZS") != "HOME"
        ):
            dev_text = str(cloud_alert.get("badge_text") or "云端离线")
            dev_css = "color: #ffffff; background: #7e22ce; font-weight: 800;"
        badge_text = ("预览 · " if self.preview else "") + dev_text
        badge_key = (badge_text, dev_css)
        if badge_key != self._badge_pill_key:
            self._badge_pill_key = badge_key
            self.badge.setText(badge_text)
            self.badge.setStyleSheet(dev_css)
        for axis, widget in self.coords.items():
            try:
                if axis == "ZM":
                    value = float(tel["ZM"]) if "ZM" in tel else float(tel["ZT"]) * 12.0
                    widget.setText(f"{value:.1f}")
                else:
                    value = float(tel[axis])
                    widget.setText(f"{value:.1f}")
            except (KeyError, ValueError):
                widget.setText("—")
            widget.setStyleSheet("" if ready else "color: #a9b1b4;")
        has_z_cur = state["info"].get("Z_CUR") == "1"
        if not ready:
            self._z_cfg_synced_conn = False
        elif has_z_cur and not self._z_cfg_synced_conn and not state["busy"] and not self.z_cfg_dirty:
            if self.controller.query_z_config():
                self._z_cfg_synced_conn = True
        if state.get("z_config_seq", 0) != self.z_cfg_seq:
            self.z_cfg_seq = state.get("z_config_seq", 0)
            if not self.z_cfg_dirty:
                self.z_cfg_values.update(state.get("z_config") or {})
                self._sync_z_cfg_labels()
                if (not self.preview) or (self.settings_path is not None):
                    self.write_settings()
        z_cfg = state.get("z_config") or DEFAULT_Z_CONFIG
        # 刷新 XY 双电机实时相电流胶囊与顶部监测栏
        m1_ma = m2_ma = None
        if ready:
            for raw_k, target_name in (("M1C", "m1"), ("M2C", "m2")):
                rv = tel.get(raw_k, "NA")
                if rv not in ("", "NA"):
                    try:
                        if target_name == "m1":
                            m1_ma = int(rv)
                        else:
                            m2_ma = int(rv)
                    except ValueError:
                        pass
        xy_oc_ma = int(self.z_cfg_values.get("XYMA", z_cfg.get("XYMA", 900)))
        if m1_ma is not None or m2_ma is not None:
            m1_s = str(m1_ma) if m1_ma is not None else "—"
            m2_s = str(m2_ma) if m2_ma is not None else "—"
            peak_xy = max(m1_ma or 0, m2_ma or 0)
            self.xy_current_badge.setText(f"M1 {m1_s} / M2 {m2_s} mA")
            self.xy_cfg_cur_label.setText(f"XY：M1 {m1_s} / M2 {m2_s} mA")
            if peak_xy >= xy_oc_ma or drill_type == "xy_motor_mismatch":
                self.xy_current_badge.setStyleSheet(
                    "background: #fde8e8; color: #b33d42; border: 1px solid #e5a3a6; font-weight: 700;"
                )
                self.xy_cfg_cur_label.setStyleSheet("color: #f87171; font-size: 14px; font-weight: 700;")
            elif peak_xy >= int(xy_oc_ma * 0.75):
                self.xy_current_badge.setStyleSheet(
                    "background: #fff1db; color: #b54708; border: 1px solid #edd0a0; font-weight: 700;"
                )
                self.xy_cfg_cur_label.setStyleSheet("color: #fbbf24; font-size: 14px; font-weight: 700;")
            else:
                self.xy_current_badge.setStyleSheet("")
                self.xy_cfg_cur_label.setStyleSheet("color: #6ee7b7; font-size: 14px; font-weight: 700;")
        else:
            self.xy_current_badge.setText("M1 — / M2 — mA")
            self.xy_current_badge.setStyleSheet("background: #f2f4f4; color: #8c9ca1; border: 1px solid #e3e9ea;")
            self.xy_cfg_cur_label.setText("XY：M1 — / M2 — mA")
            self.xy_cfg_cur_label.setStyleSheet("color: #9eb7bb; font-size: 14px; font-weight: 700;")
        raw_zc = tel.get("ZC", "NA")
        zc_ma = None
        if ready and raw_zc not in ("", "NA"):
            try:
                zc_ma = int(raw_zc)
                self.z_current_badge.setText(f"{zc_ma} mA")
                if zc_ma >= int(z_cfg.get("HMA", 300)):
                    self.z_current_badge.setStyleSheet(
                        "background: #fde8e8; color: #b33d42; border: 1px solid #e5a3a6; font-weight: 700;"
                    )
                elif zc_ma >= int(int(z_cfg.get("HMA", 300)) * 0.75):
                    self.z_current_badge.setStyleSheet(
                        "background: #fff1db; color: #b54708; border: 1px solid #edd0a0; font-weight: 700;"
                    )
                else:
                    self.z_current_badge.setStyleSheet("")
            except ValueError:
                zc_ma = None
                self.z_current_badge.setText("— mA")
                self.z_current_badge.setStyleSheet("background: #f2f4f4; color: #8c9ca1; border: 1px solid #e3e9ea;")
        else:
            self.z_current_badge.setText("— mA")
            self.z_current_badge.setStyleSheet("background: #f2f4f4; color: #8c9ca1; border: 1px solid #e3e9ea;")
        zs_code = tel.get("ZS", "IDLE")
        zh_ok = tel.get("ZH") == "1"
        if ready and zs_code == "HOME":
            self.z_status_label.setText("正在向上碰撞回零(0x9A)… 可随时停止")
            self.z_status_label.setStyleSheet("color: #136954; font-weight: 600;")
        elif ready:
            self.z_status_label.setText(
                "12 mm/圈 · 已回零 · 0 ~ -56.0 mm 保护" if zh_ok else "12 mm/圈 · 未回零 · 阈值见系统设置"
            )
            self.z_status_label.setStyleSheet("color: #136954; font-weight: 600;" if zh_ok else "")
        else:
            self.z_status_label.setText("12 mm/圈 · 状态未就绪")
            self.z_status_label.setStyleSheet("")
        # 同步刷新系统设置「回零与阈值」页签的顶部实时栏
        try:
            zm_live = float(tel["ZM"]) if "ZM" in tel else float(tel["ZT"]) * 12.0
            zm_str = f"{zm_live:.1f} mm"
        except (KeyError, ValueError):
            zm_str = "— mm"
        if zc_ma is not None:
            self.z_cfg_cur_label.setText(f"Z：{zc_ma} mA · {zm_str}")
            if zc_ma >= int(self.z_cfg_values.get("HMA", 300)):
                self.z_cfg_cur_label.setStyleSheet("color: #f87171; font-size: 14px; font-weight: 700;")
            elif zc_ma >= int(int(self.z_cfg_values.get("HMA", 300)) * 0.75):
                self.z_cfg_cur_label.setStyleSheet("color: #fbbf24; font-size: 14px; font-weight: 700;")
            else:
                self.z_cfg_cur_label.setStyleSheet("color: #6ee7b7; font-size: 14px; font-weight: 700;")
        else:
            self.z_cfg_cur_label.setText(f"Z：— mA · {zm_str}")
            self.z_cfg_cur_label.setStyleSheet("color: #9eb7bb; font-size: 14px; font-weight: 700;")
        has_lim = state["info"].get("LIM") == "1"
        xl_hit = tel.get("XL") == "1"
        yl_hit = tel.get("YL") == "1"
        self.origin_status.setText("正在一键回零…" if ready and tel.get("STATE") == "HOMING" else
                                   "XYZ 原点已保护" if (ready and tel.get("ORG") == "1" and zh_ok) else
                                   "XY 已校 · Z 未回零" if (ready and tel.get("ORG") == "1") else
                                   "原点未校准" if ready else "状态已失效")
        if ready and tel.get("STATE") == "HOMING" and zs_code == "HOME":
            self.origin_state.setText("一键回零中 (1/2)：Z 轴向上碰撞回零…")
            self.origin_state.setStyleSheet("color: #136954; font-weight: 600;")
        elif ready and tel.get("STATE") == "HOMING":
            self.origin_state.setText("一键回零中 (2/2)：XY 左上角限位寻零…")
            self.origin_state.setStyleSheet("color: #136954; font-weight: 600;")
        elif ready and has_lim:
            xy_txt = "已校" if tel.get("ORG") == "1" else "未校"
            z_txt = "已校" if zh_ok else "未校"
            lim_txt = f"限位 X:{'触发' if xl_hit else '正常'} Y:{'触发' if yl_hit else '正常'}"
            self.origin_state.setText(f"原点 XY:{xy_txt} Z:{z_txt} · {lim_txt}")
            self.origin_state.setStyleSheet("color: #b54708; font-weight: 600;" if (xl_hit or yl_hit) else "")
        else:
            self.origin_state.setText("XY 原点：已设置 · 绝对定位可用" if tel.get("ORG") == "1" else "XY 原点：未校准 · 请先一键回零或设零")
            self.origin_state.setStyleSheet("")
        self.motor_status.setText("电机已使能" if ready and tel.get("EN") == "1" else "电机已松开" if ready else "状态未知")
        idle = tel.get("STATE") == "IDLE" and tel.get("ZS") == "IDLE"
        for b in self.motion_buttons:
            b.setEnabled(allowed and (idle or b is self.held))
        self.home_button.setEnabled(allowed and idle and has_lim and has_z_cur)
        self.z_cfg_read_btn.setEnabled(ready and not state["busy"] and has_z_cur)
        self.z_cfg_apply_btn.setEnabled(allowed and idle and has_z_cur)
        self.z_cfg_home_btn.setEnabled(allowed and idle and has_z_cur)
        has_mpid = state["info"].get("MPID") == "1"
        has_mdrv = state["info"].get("MDRV") == "1"
        if hasattr(self, "motor_pid_btn"):
            self.motor_pid_btn.setEnabled(allowed and idle and (has_mpid or has_mdrv))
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
        fault_locked = bool(state.get("fault_drill_locked"))
        self.unlock.setVisible((state["inhibited"] or fault_locked) and state["connection"] != "upgrading")
        if fault_locked:
            self.unlock.setText("故障急停锁定中")
            self.unlock.setEnabled(False)
        else:
            self.unlock.setText("允许操作")
            self.unlock.setEnabled(ready and not state["busy"])
        if drill:
            self.message.setText(f"🚨 {drill.get('banner_title', '')}")
        elif cloud_alert and cloud_alert.get("state") == "offline":
            self.message.setText(f"📡 {cloud_alert.get('banner_title', '')}")
        elif cloud_alert and cloud_alert.get("state") == "recovered":
            self.message.setText(f"✅ {cloud_alert.get('banner_title', '')}")
        else:
            self.message.setText(state["message"])
        self.device_info.setText(f"{state['info'].get('HW', 'STM32')}   ·   固件 {state['info'].get('FW', '—')}   ·   USB v3\n{state['port'] or '未连接'}   ·   序列号 {state['serial'] or '—'}")
        log_text = "\n".join(state["logs"][-60:])
        if self.logs.toPlainText() != log_text:
            self.logs.setPlainText(log_text)
            self.logs.verticalScrollBar().setValue(self.logs.verticalScrollBar().maximum())
        self.progress.setValue(state["progress"])
        self.choose_button.setEnabled(not state["busy"])
        self.upgrade_button.setEnabled(bool(self.file_path) and not state["busy"] and state["connection"] in ("ready", "bootloader"))
        # 刷新局域网状态、6 位配对码、本地维护锁与打印主页（IPv4 缓存 10 秒，避免 10 Hz 建 socket）
        if hasattr(self, "lan_info_lbl"):
            now_ip = time.monotonic()
            if not hasattr(self, "_cached_lan_ip") or now_ip - getattr(self, "_cached_lan_ip_at", 0.0) >= 10.0:
                from .lan_api import get_local_ipv4
                self._cached_lan_ip = get_local_ipv4()
                self._cached_lan_ip_at = now_ip
            p_sum = self.hub.pairing.summary()
            lan_on = self.lan_server is not None or self.preview
            lan_st = "运行中" if lan_on else "未启动"
            port = self.lan_server.bound_port if self.lan_server is not None else self.hub._lan_port
            self.lan_info_lbl.setText(f"局域网 {lan_st} · {self._cached_lan_ip}:{port} · 已配对 {p_sum['paired_clients']} 台")
            self.lan_pin_lbl.setText(f"配对码：{p_sum['pin']}")
            locked = self.controller.is_local_maintenance_locked()
            self.local_lock_btn.blockSignals(True)
            self.local_lock_btn.setChecked(locked)
            self.local_lock_btn.setText("本地维护锁：开" if locked else "本地维护锁：关")
            self.local_lock_btn.blockSignals(False)
        if hasattr(self, "print_page"):
            self.print_page.refresh()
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
        elif self.held is not None and kind in (QEvent.TouchEnd, QEvent.TouchCancel, QEvent.MouseButtonRelease):
            # 应用级兜底：X11 触屏手指滑离按钮或漏发控件级 Release 时，任意松手/触控结束立即释放长按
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
