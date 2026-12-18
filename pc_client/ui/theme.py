"""MT-Laser Studio 深色工业控制台设计体系与复用组件库。

视觉基准严格对齐网页端 `user/index.html` + `user/css/style.css`：
  - 炭黑主背景 (#111214) / 顶栏 (#161719) / 一级卡片 (#1B1C1F) / 子卡片 (#24262A)
  - 翡翠绿主高亮 (#22C55E)、柔和红框急停 (#EF4444)、琥珀预警 (#F59E0B)、天蓝数据 (#38BDF8)
  - 统一提供 ToggleSwitch、StatusDot、JobThumbIcon、PanelCard、SubCard 及接口配置 / 设备信息弹窗。
"""
from __future__ import annotations

import json
from typing import Callable

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

# ======================== 设计 Token（与 style.css 一一对应） ========================

BG_PAGE = "#111214"
BG_TOPBAR = "#161719"
BG_PANEL = "#1B1C1F"
BG_SUBCARD = "#24262A"
BG_SUBCARD_HOVER = "#2B2D32"
BG_INPUT = "#17181B"
BG_VIEWPORT = "#141517"
BG_CANVAS_OUTER = "#121316"
BG_CANVAS_BED = "#181A1F"

BORDER_SUBTLE = "#2A2C31"
BORDER_STRONG = "#373A40"

TEXT_PRIMARY = "#F3F4F6"
TEXT_SECONDARY = "#9CA3AF"
TEXT_MUTED = "#6B7280"

ACCENT_GREEN = "#22C55E"
ACCENT_GREEN_DARK = "#16A34A"
ACCENT_RED = "#EF4444"
ACCENT_AMBER = "#F59E0B"
ACCENT_BLUE = "#38BDF8"
ACCENT_CYAN = "#60A5FA"

FONT_SANS = '"Inter", "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Segoe UI", sans-serif'
FONT_MONO = '"JetBrains Mono", "Cascadia Code", "Consolas", monospace'


# ======================== 全局 QSS 样式表 ========================

WEB_CONSOLE_STYLE = f"""
/* ---------- 全局基底 ---------- */
QMainWindow, QDialog {{
    background-color: {BG_PAGE};
    color: {TEXT_PRIMARY};
    font-family: {FONT_SANS};
    font-size: 12px;
}}

QWidget {{
    color: {TEXT_PRIMARY};
    font-family: {FONT_SANS};
    font-size: 12px;
}}

QLabel {{
    background: transparent;
}}

QScrollArea {{
    background: transparent;
    border: none;
}}
QScrollArea > QWidget > QWidget {{
    background: transparent;
}}

/* ---------- 细滚动条 ---------- */
QScrollBar:vertical {{
    background: transparent;
    width: 6px;
    margin: 2px 0;
}}
QScrollBar::handle:vertical {{
    background: #3E424B;
    min-height: 28px;
    border-radius: 3px;
}}
QScrollBar::handle:vertical:hover {{
    background: #565B67;
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}

QScrollBar:horizontal {{
    background: transparent;
    height: 6px;
    margin: 0 2px;
}}
QScrollBar::handle:horizontal {{
    background: #33363C;
    min-width: 28px;
    border-radius: 3px;
}}
QScrollBar::handle:horizontal:hover {{
    background: #464A52;
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}

/* ---------- 分栏拖拽柄 ---------- */
QSplitter::handle {{
    background: {BG_PAGE};
}}
QSplitter::handle:horizontal {{
    width: 8px;
}}
QSplitter::handle:hover {{
    background: {BORDER_SUBTLE};
    border-radius: 3px;
}}

/* ---------- 顶部导航栏 ---------- */
QFrame#topbar {{
    background-color: {BG_TOPBAR};
    border-bottom: 1px solid {BORDER_SUBTLE};
}}

QFrame#deviceTab {{
    background-color: {BG_SUBCARD};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
}}

QLabel#topDeviceId {{
    color: {TEXT_PRIMARY};
    font-family: {FONT_MONO};
    font-size: 12px;
    font-weight: 600;
}}

QLabel#connBadge {{
    background-color: rgba(255, 255, 255, 0.06);
    color: {TEXT_SECONDARY};
    border-radius: 9px;
    padding: 2px 8px;
    font-size: 11px;
}}
QLabel#connBadge[state="online"] {{
    background-color: rgba(34, 197, 94, 0.16);
    color: #86EFAC;
    font-weight: 600;
}}
QLabel#connBadge[state="warn"] {{
    background-color: rgba(245, 158, 11, 0.16);
    color: #FCD34D;
    font-weight: 600;
}}
QLabel#connBadge[state="error"] {{
    background-color: rgba(239, 68, 68, 0.16);
    color: #FCA5A5;
    font-weight: 600;
}}

/* ---------- 一级卡片 & 子卡片 ---------- */
QFrame#panelCard {{
    background-color: {BG_PANEL};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 10px;
}}

QFrame#panelHeader {{
    background: transparent;
    border: none;
    border-bottom: 1px solid #24262A;
}}

QLabel#panelTitle {{
    color: {TEXT_PRIMARY};
    font-size: 13px;
    font-weight: 600;
}}

QFrame#subCard {{
    background-color: {BG_SUBCARD};
    border: 1px solid #2C2F35;
    border-radius: 8px;
}}
QFrame#subCard:hover {{
    border-color: {BORDER_STRONG};
}}

QFrame#kvCell {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
}}
QFrame#kvCell QLabel {{
    border: none;
    background: transparent;
    padding: 0px;
}}

QFrame#toolbarStrip {{
    background-color: #151619;
    border-bottom: 1px solid #23252A;
}}

QFrame#segContainer {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
}}

/* ---------- GroupBox 统一暗灰卡片风 ---------- */
QGroupBox {{
    background-color: {BG_SUBCARD};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 8px;
    margin-top: 11px;
    padding: 12px 8px 8px 8px;
    font-size: 12px;
    font-weight: 600;
    color: {TEXT_PRIMARY};
}}
QGroupBox::title {{
    subcontrol-origin: margin;
    subcontrol-position: top left;
    left: 10px;
    padding: 0 5px;
    background-color: {BG_PANEL};
    color: #D1D5DB;
    border-radius: 3px;
}}
QGroupBox QPushButton {{
    padding: 3px 6px;
}}

/* ---------- 按钮体系（复刻 style.css 按钮规范） ---------- */
QPushButton {{
    background-color: #2C2F35;
    border: 1px solid {BORDER_STRONG};
    border-radius: 6px;
    padding: 4px 10px;
    min-height: 22px;
    color: {TEXT_PRIMARY};
    font-size: 12px;
}}
QPushButton:hover {{
    background-color: #373B42;
    border-color: #4B505A;
}}
QPushButton:pressed {{
    background-color: #23262B;
}}
QPushButton:checked {{
    background-color: rgba(34, 197, 94, 0.16);
    border-color: {ACCENT_GREEN};
    color: {ACCENT_GREEN};
    font-weight: 600;
}}
QPushButton:disabled {{
    background-color: #1D1F23;
    border-color: #27292E;
    color: #525760;
}}

/* 主操作按钮（翡翠绿实底 + 深黑字） */
QPushButton#primary {{
    background-color: {ACCENT_GREEN};
    border: 1px solid {ACCENT_GREEN};
    color: #09130C;
    font-weight: 700;
    border-radius: 6px;
}}
QPushButton#primary:hover {{
    background-color: #2ED06A;
    border-color: #2ED06A;
}}
QPushButton#primary:pressed {{
    background-color: {ACCENT_GREEN_DARK};
}}
QPushButton#primary:disabled {{
    background-color: #24262A;
    border-color: #2E3138;
    color: #6B7280;
}}

/* 急停按钮（柔和红框，悬停实红） */
QPushButton#estop {{
    background-color: rgba(239, 68, 68, 0.14);
    border: 1px solid rgba(239, 68, 68, 0.58);
    color: #FCA5A5;
    font-weight: 700;
    border-radius: 6px;
    padding: 4px 12px;
}}
QPushButton#estop:hover {{
    background-color: {ACCENT_RED};
    border-color: {ACCENT_RED};
    color: #FFFFFF;
}}
QPushButton#estop:pressed {{
    background-color: #DC2626;
}}

/* 轻质幽灵按钮 */
QPushButton[btnVariant="ghost"] {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    color: {TEXT_SECONDARY};
    padding: 3px 8px;
    font-size: 11px;
}}
QPushButton[btnVariant="ghost"]:hover {{
    border-color: {BORDER_STRONG};
    color: {TEXT_PRIMARY};
    background-color: {BG_SUBCARD};
}}
QPushButton[btnVariant="ghost"]:checked {{
    border-color: rgba(34, 197, 94, 0.6);
    background-color: rgba(34, 197, 94, 0.16);
    color: {ACCENT_GREEN};
    font-weight: 600;
}}

/* 柔绿主次操作小按钮 */
QPushButton[btnVariant="primarySm"] {{
    background-color: rgba(34, 197, 94, 0.16);
    border: 1px solid {ACCENT_GREEN};
    color: {ACCENT_GREEN};
    font-weight: 600;
    font-size: 11px;
    padding: 3px 10px;
}}
QPushButton[btnVariant="primarySm"]:hover {{
    background-color: {ACCENT_GREEN};
    color: #09130C;
}}

/* 危险小按钮 */
QPushButton[btnVariant="dangerSm"] {{
    background-color: rgba(239, 68, 68, 0.14);
    border: 1px solid rgba(239, 68, 68, 0.45);
    color: #FCA5A5;
    font-size: 11px;
    padding: 3px 10px;
}}
QPushButton[btnVariant="dangerSm"]:hover {{
    background-color: {ACCENT_RED};
    border-color: {ACCENT_RED};
    color: #FFFFFF;
}}

/* 顶栏链接按钮 */
QPushButton[topbarLink="true"] {{
    background: transparent;
    border: 1px solid transparent;
    color: {TEXT_SECONDARY};
    padding: 3px 9px;
    border-radius: 6px;
    font-size: 12px;
}}
QPushButton[topbarLink="true"]:hover {{
    background-color: {BG_SUBCARD};
    color: {TEXT_PRIMARY};
}}

/* 分段胶囊按钮 */
QPushButton[segBtn="true"] {{
    background: transparent;
    border: none;
    border-radius: 4px;
    padding: 3px 10px;
    min-height: 18px;
    color: {TEXT_SECONDARY};
    font-size: 11px;
}}
QPushButton[segBtn="true"]:hover {{
    color: {TEXT_PRIMARY};
}}
QPushButton[segBtn="true"]:checked {{
    background-color: {BG_SUBCARD_HOVER};
    color: {TEXT_PRIMARY};
    font-weight: 600;
}}

/* 小图标按钮 */
QPushButton[iconBtn="true"] {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 5px;
    padding: 2px 7px;
    min-height: 20px;
    color: {TEXT_SECONDARY};
    font-size: 11px;
}}
QPushButton[iconBtn="true"]:hover {{
    border-color: {BORDER_STRONG};
    color: {TEXT_PRIMARY};
}}
QPushButton[iconBtn="true"]:checked {{
    border-color: rgba(34, 197, 94, 0.55);
    background-color: rgba(34, 197, 94, 0.16);
    color: {ACCENT_GREEN};
    font-weight: 600;
}}

/* 方形纯符号图标按钮（零水平挤压 padding） */
QPushButton[squareIcon="true"] {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 5px;
    padding: 0px;
    min-height: 22px;
    color: {TEXT_SECONDARY};
    font-size: 13px;
    font-weight: 600;
}}
QPushButton[squareIcon="true"]:hover {{
    border-color: {BORDER_STRONG};
    background-color: {BG_SUBCARD};
    color: {TEXT_PRIMARY};
}}

/* 绘图工具条按钮 */
QPushButton[drawTool="true"] {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 5px;
    min-height: 24px;
    padding: 2px 6px;
    font-size: 11px;
    color: #D1D5DB;
}}
QPushButton[drawTool="true"]:hover {{
    background-color: {BG_SUBCARD};
    border-color: {BORDER_STRONG};
    color: {TEXT_PRIMARY};
}}
QPushButton[drawTool="true"]:checked {{
    background-color: rgba(34, 197, 94, 0.18);
    border-color: {ACCENT_GREEN};
    color: {ACCENT_GREEN};
    font-weight: 700;
}}

/* 工艺选择按钮（保留清晰工艺色标识） */
QPushButton[procBtn="engrave"]:checked {{
    background-color: rgba(245, 158, 11, 0.22);
    border-color: #F59E0B;
    color: #FDE68A;
    font-weight: 700;
}}
QPushButton[procBtn="fill"]:checked {{
    background-color: rgba(249, 115, 22, 0.22);
    border-color: #FB923C;
    color: #FDBA74;
    font-weight: 700;
}}
QPushButton[procBtn="halfcut"]:checked {{
    background-color: rgba(168, 85, 247, 0.22);
    border-color: #C084FC;
    color: #E9D5FF;
    font-weight: 700;
}}
QPushButton[procBtn="cut"]:checked {{
    background-color: rgba(56, 189, 248, 0.20);
    border-color: #38BDF8;
    color: #BAE6FD;
    font-weight: 700;
}}

/* 组合操作按钮 */
QPushButton[groupBtn="true"] {{
    background-color: rgba(129, 140, 248, 0.14);
    border: 1px solid rgba(129, 140, 248, 0.45);
    color: #C7D2FE;
    font-weight: 600;
}}
QPushButton[groupBtn="true"]:hover {{
    background-color: rgba(129, 140, 248, 0.26);
    border-color: #818CF8;
    color: #FFFFFF;
}}
QPushButton[groupBtn="true"]:disabled {{
    background-color: #1D1F23;
    border-color: #27292E;
    color: #525760;
}}

/* XYZ 方向盘按钮（复刻 .jog-btn） */
QPushButton[jogBtn="true"] {{
    background-color: {BG_SUBCARD};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 8px;
    min-height: 40px;
    font-size: 14px;
    font-weight: 600;
    color: {TEXT_PRIMARY};
}}
QPushButton[jogBtn="true"]:hover {{
    background-color: {BG_SUBCARD_HOVER};
    border-color: {BORDER_STRONG};
}}
QPushButton[jogBtn="true"]:pressed {{
    background-color: rgba(34, 197, 94, 0.18);
    border-color: {ACCENT_GREEN};
    color: {ACCENT_GREEN};
}}
QPushButton[jogBtn="home"] {{
    background-color: {BG_SUBCARD};
    border: 1px solid rgba(34, 197, 94, 0.40);
    border-radius: 8px;
    min-height: 40px;
    font-size: 12px;
    font-weight: 600;
    color: {ACCENT_GREEN};
}}
QPushButton[jogBtn="home"]:hover {{
    background-color: rgba(34, 197, 94, 0.16);
    border-color: {ACCENT_GREEN};
}}

/* 步距胶囊按钮 */
QPushButton[stepPill="true"] {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 4px;
    min-height: 20px;
    padding: 2px 7px;
    font-family: {FONT_MONO};
    font-size: 11px;
    color: {TEXT_SECONDARY};
}}
QPushButton[stepPill="true"]:checked {{
    background-color: rgba(34, 197, 94, 0.16);
    border-color: {ACCENT_GREEN};
    color: {ACCENT_GREEN};
    font-weight: 600;
}}

/* ---------- 输入框、下拉框、数值框 ---------- */
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 6px;
    padding: 3px 7px;
    min-height: 22px;
    color: {TEXT_PRIMARY};
    selection-background-color: rgba(34, 197, 94, 0.32);
}}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border-color: {ACCENT_GREEN};
}}
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled {{
    color: #525760;
    background-color: #141518;
    border-color: #23252A;
}}

QComboBox::drop-down {{
    border: none;
    width: 18px;
}}
QComboBox QAbstractItemView {{
    background-color: {BG_PANEL};
    border: 1px solid {BORDER_STRONG};
    color: {TEXT_PRIMARY};
    selection-background-color: rgba(34, 197, 94, 0.22);
    selection-color: {ACCENT_GREEN};
    outline: none;
    padding: 2px;
}}

QSpinBox::up-button, QSpinBox::down-button,
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
    width: 15px;
    border: none;
    background: transparent;
}}
QSpinBox::up-button:hover, QSpinBox::down-button:hover,
QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{
    background: #2B2D32;
    border-radius: 3px;
}}

/* ---------- 树形列表、普通列表与日志文本框 ---------- */
QTreeWidget, QListWidget, QPlainTextEdit {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 7px;
    padding: 4px;
    color: {TEXT_PRIMARY};
    outline: none;
}}
QTreeWidget::item, QListWidget::item {{
    padding: 4px 6px;
    border-radius: 5px;
    margin: 1px 0;
}}
QTreeWidget::item:hover, QListWidget::item:hover {{
    background-color: rgba(255, 255, 255, 0.04);
}}
QTreeWidget::item:selected, QListWidget::item:selected {{
    background-color: rgba(34, 197, 94, 0.18);
    color: #ECFDF5;
}}

/* ---------- 复选框 ---------- */
QCheckBox {{
    spacing: 6px;
    color: #D1D5DB;
}}
QCheckBox::indicator {{
    width: 15px;
    height: 15px;
    border-radius: 4px;
    border: 1px solid {BORDER_STRONG};
    background-color: {BG_INPUT};
}}
QCheckBox::indicator:hover {{
    border-color: {ACCENT_GREEN};
}}
QCheckBox::indicator:checked {{
    background-color: {ACCENT_GREEN};
    border-color: {ACCENT_GREEN};
}}

/* ---------- 网页同款下划线多标签面板 ---------- */
QTabWidget#webTabs::pane {{
    border: none;
    background: transparent;
    margin-top: 2px;
}}
QTabWidget#webTabs > QTabBar {{
    background: transparent;
    border-bottom: 1px solid {BORDER_SUBTLE};
}}
QTabWidget#webTabs > QTabBar::tab {{
    background: transparent;
    color: {TEXT_SECONDARY};
    padding: 9px 14px;
    margin-right: 4px;
    border: none;
    border-bottom: 2px solid transparent;
    font-size: 12px;
    font-weight: 500;
}}
QTabWidget#webTabs > QTabBar::tab:hover {{
    color: {TEXT_PRIMARY};
}}
QTabWidget#webTabs > QTabBar::tab:selected {{
    color: {ACCENT_GREEN};
    font-weight: 600;
    border-bottom: 2px solid {ACCENT_GREEN};
}}

/* 兜底标准 QTabWidget */
QTabWidget::pane {{
    border: 1px solid {BORDER_SUBTLE};
    border-radius: 8px;
    background-color: {BG_PANEL};
}}
QTabBar::tab {{
    background: transparent;
    color: {TEXT_SECONDARY};
    padding: 8px 12px;
    border-bottom: 2px solid transparent;
}}
QTabBar::tab:selected {{
    color: {ACCENT_GREEN};
    font-weight: 600;
    border-bottom: 2px solid {ACCENT_GREEN};
}}

/* ---------- 进度条（翡翠绿胶囊渐变） ---------- */
QProgressBar {{
    background-color: #2C2F35;
    border: none;
    border-radius: 3px;
    text-align: center;
    color: {TEXT_PRIMARY};
}}
QProgressBar::chunk {{
    border-radius: 3px;
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 {ACCENT_GREEN_DARK}, stop:1 {ACCENT_GREEN});
}}

/* ---------- 弹出菜单 ---------- */
QMenu {{
    background-color: {BG_PANEL};
    border: 1px solid {BORDER_STRONG};
    border-radius: 8px;
    padding: 4px;
    color: {TEXT_PRIMARY};
}}
QMenu::item {{
    padding: 6px 14px;
    border-radius: 5px;
}}
QMenu::item:selected {{
    background-color: rgba(34, 197, 94, 0.18);
    color: {ACCENT_GREEN};
}}
QMenu::separator {{
    height: 1px;
    background: {BORDER_SUBTLE};
    margin: 4px 6px;
}}

/* ---------- 安全状态胶囊 & 徽章 ---------- */
QLabel[safetyChip="ok"] {{
    background-color: rgba(34, 197, 94, 0.10);
    border: 1px solid rgba(34, 197, 94, 0.36);
    color: #86EFAC;
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 10px;
    font-family: {FONT_MONO};
}}
QLabel[safetyChip="warn"] {{
    background-color: rgba(245, 158, 11, 0.12);
    border: 1px solid rgba(245, 158, 11, 0.40);
    color: #FCD34D;
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 10px;
    font-family: {FONT_MONO};
}}
QLabel[safetyChip="err"] {{
    background-color: rgba(239, 68, 68, 0.16);
    border: 1px solid rgba(239, 68, 68, 0.50);
    color: #FCA5A5;
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 10px;
    font-family: {FONT_MONO};
}}
QLabel[safetyChip="idle"] {{
    background-color: {BG_INPUT};
    border: 1px solid {BORDER_SUBTLE};
    color: {TEXT_MUTED};
    border-radius: 4px;
    padding: 1px 6px;
    font-size: 10px;
    font-family: {FONT_MONO};
}}

QLabel[pillBadge="ok"] {{
    background-color: rgba(34, 197, 94, 0.16);
    color: {ACCENT_GREEN};
    border-radius: 8px;
    padding: 1px 7px;
    font-size: 10px;
    font-weight: 600;
}}
QLabel[pillBadge="warn"] {{
    background-color: rgba(245, 158, 11, 0.16);
    color: {ACCENT_AMBER};
    border-radius: 8px;
    padding: 1px 7px;
    font-size: 10px;
    font-weight: 600;
}}
QLabel[pillBadge="idle"] {{
    background-color: {BG_INPUT};
    color: {TEXT_MUTED};
    border-radius: 8px;
    padding: 1px 7px;
    font-size: 10px;
}}

/* ---------- 悬浮 HUD 芯片 ---------- */
QFrame#hudChip {{
    background-color: rgba(20, 21, 24, 0.92);
    border: 1px solid #32353D;
    border-radius: 6px;
}}
QFrame#hudChip QLabel {{
    border: none;
    background: transparent;
}}

QToolTip {{
    background-color: #23262B;
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_STRONG};
    border-radius: 6px;
    padding: 5px 8px;
    font-size: 11px;
}}
"""


def set_dynamic_prop(widget: QWidget, prop: str, value: str) -> None:
    """更新动态 QSS 属性并立即触发样式刷新。"""
    widget.setProperty(prop, value)
    st = widget.style()
    if st is not None:
        st.unpolish(widget)
        st.polish(widget)
    widget.update()


# ======================== 网页同款自定义矢量组件 ========================


class StatusDot(QWidget):
    """7px 圆形状态指示灯（复刻 .status-dot：online / warn / offline / idle）。"""

    def __init__(self, state: str = "idle", parent: QWidget | None = None):
        super().__init__(parent)
        self._state = state
        self.setFixedSize(12, 12)

    def set_state(self, state: str) -> None:
        if state != self._state:
            self._state = state
            self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        colors = {
            "online": (QColor(ACCENT_GREEN), QColor(34, 197, 94, 75)),
            "warn": (QColor(ACCENT_AMBER), QColor(245, 158, 11, 75)),
            "offline": (QColor(ACCENT_RED), QColor(239, 68, 68, 65)),
            "idle": (QColor(TEXT_MUTED), QColor(107, 114, 128, 30)),
        }
        fg, halo = colors.get(self._state, colors["idle"])
        c = QPointF(self.width() * 0.5, self.height() * 0.5)
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(halo))
        p.drawEllipse(c, 5.2, 5.2)
        p.setBrush(QBrush(fg))
        p.drawEllipse(c, 3.3, 3.3)


class ToggleSwitch(QCheckBox):
    """网页同款 34×18 翡翠绿胶囊开关（复刻 .switch-slider）。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(36, 20)

    def sizeHint(self) -> QSize:
        return QSize(36, 20)

    def hitButton(self, pos) -> bool:
        return self.rect().contains(pos)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        checked = self.isChecked()
        enabled = self.isEnabled()

        track_rect = QRectF(1.0, 1.0, 34.0, 18.0)
        if not enabled:
            track_color = QColor("#2B2D32")
            knob_color = QColor("#6B7280")
        elif checked:
            track_color = QColor(ACCENT_GREEN)
            knob_color = QColor("#FFFFFF")
        else:
            track_color = QColor("#3F4249")
            knob_color = QColor("#E5E7EB")

        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(track_color))
        p.drawRoundedRect(track_rect, 9.0, 9.0)

        kx = 19.0 if checked else 3.0
        p.setBrush(QBrush(knob_color))
        p.drawEllipse(QRectF(kx, 3.0, 14.0, 14.0))


class JobThumbIcon(QWidget):
    """复刻 index.html 左下「当前打印」卡片中的 3D 等轴测立方体矢量缩略图。"""

    def __init__(self, size: int = 86, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedSize(size, size)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        p.setBrush(QBrush(QColor(BG_VIEWPORT)))
        p.setPen(QPen(QColor(BORDER_SUBTLE), 1.0))
        p.drawRoundedRect(r, 8.0, 8.0)

        # 按 64×64 视口等比居中绘制等轴测立方体
        s = min(self.width(), self.height()) * 0.68 / 64.0
        ox = (self.width() - 64.0 * s) * 0.5
        oy = (self.height() - 64.0 * s) * 0.5

        def poly(pts: list[tuple[float, float]]) -> QPolygonF:
            return QPolygonF([QPointF(ox + x * s, oy + y * s) for x, y in pts])

        p.setPen(Qt.NoPen)
        # 顶面
        p.setBrush(QColor("#F9FAFB"))
        p.drawPolygon(poly([(32, 8), (54, 20), (32, 32), (10, 20)]))
        # 左侧面
        p.setBrush(QColor("#9CA3AF"))
        p.drawPolygon(poly([(32, 32), (32, 56), (10, 44), (10, 20)]))
        # 右侧面
        p.setBrush(QColor("#E5E7EB"))
        p.drawPolygon(poly([(32, 32), (54, 20), (54, 44), (32, 56)]))
        # 顶部深色内菱形
        p.setBrush(QColor("#18191B"))
        p.drawPolygon(poly([(32, 17), (43, 23), (32, 29), (21, 23)]))


class PanelCard(QFrame):
    """网页同款一级圆角深色卡片容器（#1B1C1F + 1px #2A2C31 + 10px 圆角）。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("panelCard")


class SubCard(QFrame):
    """网页同款二级深灰子卡片（#24262A + 8px 圆角）。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("subCard")


# ======================== 顶栏弹窗：接口配置 & 设备信息 ========================


class ApiConfigDialog(QDialog):
    """局域网设备连接与接口配置弹窗（复刻网页顶栏「接口配置」弹窗）。"""

    def __init__(
        self,
        *,
        host_port: str,
        token_saved: bool,
        device_id: str,
        on_discover: Callable[[], None],
        on_connect: Callable[[str], None],
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle("服务器与设备接口配置")
        self.setMinimumWidth(520)
        self._on_discover = on_discover
        self._on_connect = on_connect

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        head = QLabel("RDK X5 局域网接口连接与 6 位 PIN 配对")
        head.setStyleSheet(f"font-size:14px; font-weight:600; color:{TEXT_PRIMARY};")
        root.addWidget(head)

        sub = QLabel("支持 mDNS 自动发现与局域网直连（默认端口 8090，配对后自动持久化免密重连）。")
        sub.setWordWrap(True)
        sub.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:12px;")
        root.addWidget(sub)

        card = SubCard()
        clay = QVBoxLayout(card)
        clay.setContentsMargins(12, 12, 12, 12)
        clay.setSpacing(10)

        addr_lbl = QLabel("RDK 设备地址（IP:端口）")
        addr_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        clay.addWidget(addr_lbl)

        addr_row = QHBoxLayout()
        addr_row.setSpacing(8)
        self.addr_edit = QLineEdit(host_port)
        self.addr_edit.setPlaceholderText("例如 10.42.0.101:8090")
        self.addr_edit.setStyleSheet(f"font-family:{FONT_MONO};")
        self.scan_btn = QPushButton("扫描局域网设备")
        self.scan_btn.setProperty("btnVariant", "ghost")
        self.scan_btn.clicked.connect(self._handle_discover)
        addr_row.addWidget(self.addr_edit, 1)
        addr_row.addWidget(self.scan_btn)
        clay.addLayout(addr_row)

        meta_grid = QGridLayout()
        meta_grid.setSpacing(8)
        info_items = [
            ("设备标识", device_id or "MT_LP_F407VG_01"),
            ("本地令牌", "已保存（支持免密重连）" if token_saved else "未配对（需输入 6 位 PIN）"),
            ("遥测推送", "WebSocket 10 Hz + HTTP REST"),
            ("摄像头流", "/api/v1/camera/stream (MJPEG)"),
        ]
        for idx, (k, v) in enumerate(info_items):
            cell = QFrame()
            cell.setObjectName("kvCell")
            cl = QVBoxLayout(cell)
            cl.setContentsMargins(10, 7, 10, 7)
            cl.setSpacing(3)
            lk = QLabel(k)
            lk.setStyleSheet(f"color:{TEXT_MUTED}; font-size:11px;")
            lv = QLabel(v)
            lv.setWordWrap(True)
            lv.setStyleSheet(f"color:{TEXT_PRIMARY}; font-family:{FONT_MONO}; font-size:11px; font-weight:600;")
            cl.addWidget(lk)
            cl.addWidget(lv)
            meta_grid.addWidget(cell, idx // 2, idx % 2)
        clay.addLayout(meta_grid)
        root.addWidget(card)

        self.status_hint = QLabel("")
        self.status_hint.setStyleSheet(f"color:{ACCENT_GREEN}; font-size:11px;")
        root.addWidget(self.status_hint)

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton("关闭")
        cancel_btn.clicked.connect(self.reject)
        connect_btn = QPushButton("保存并连接 / PIN 配对")
        connect_btn.setObjectName("primary")
        connect_btn.clicked.connect(self._handle_connect)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(connect_btn)
        root.addLayout(btn_row)

    def _handle_discover(self) -> None:
        self.status_hint.setText("正在通过 mDNS 扫描局域网 RDK X5 设备…")
        self._on_discover()

    def set_discovered_addr(self, addr: str) -> None:
        self.addr_edit.setText(addr)
        self.status_hint.setText(f"已自动发现设备：{addr}")

    def _handle_connect(self) -> None:
        addr = self.addr_edit.text().strip()
        self.accept()
        self._on_connect(addr)


class DeviceInfoDialog(QDialog):
    """硬件参数与设备状态详情弹窗（复刻网页顶栏「设备信息」弹窗）。"""

    def __init__(self, info_pairs: list[tuple[str, str]], raw_payload: dict, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("设备信息 — MT Laser printer")
        self.setMinimumWidth(560)
        self._raw_payload = raw_payload

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(12)

        head = QLabel("设备硬件参数与实时状态快照")
        head.setStyleSheet(f"font-size:14px; font-weight:600; color:{TEXT_PRIMARY};")
        root.addWidget(head)

        grid = QGridLayout()
        grid.setSpacing(8)
        for idx, (label, val) in enumerate(info_pairs):
            card = SubCard()
            cl = QVBoxLayout(card)
            cl.setContentsMargins(12, 9, 12, 9)
            cl.setSpacing(4)
            lk = QLabel(label)
            lk.setStyleSheet(f"color:{TEXT_MUTED}; font-size:11px; border:none; background:transparent;")
            lv = QLabel(str(val))
            lv.setWordWrap(True)
            lv.setStyleSheet(
                f"color:{TEXT_PRIMARY}; font-family:{FONT_MONO}; font-size:12px; font-weight:600; "
                "border:none; background:transparent;"
            )
            cl.addWidget(lk)
            cl.addWidget(lv)
            grid.addWidget(card, idx // 2, idx % 2)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        root.addLayout(grid)

        self.copy_hint = QLabel("")
        self.copy_hint.setStyleSheet(f"color:{ACCENT_GREEN}; font-size:11px;")
        root.addWidget(self.copy_hint)

        footer = QHBoxLayout()
        copy_btn = QPushButton("复制设备 JSON")
        copy_btn.clicked.connect(self._copy_json)
        close_btn = QPushButton("关闭")
        close_btn.setObjectName("primary")
        close_btn.clicked.connect(self.accept)
        footer.addWidget(copy_btn)
        footer.addStretch()
        footer.addWidget(close_btn)
        root.addLayout(footer)

    def _copy_json(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(json.dumps(self._raw_payload, ensure_ascii=False, indent=2))
            self.copy_hint.setText("已复制当前设备状态 JSON 到剪贴板")
