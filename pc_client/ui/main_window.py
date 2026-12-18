"""PC 桌面切片与远程监控客户端主窗口（PySide6）。

核心特性：
  - 支持导入多张位图（256 级 8-bit 真灰度 + 原图分辨率保持 + 无损裁剪 + 自由缩放旋转）/ SVG / G-code / 测试网格 / 双向对齐标尺。
  - 无滑块专业 2D 画布：右键按住自由拖动画布、滚轮缩放、左键拖图移动与 8 手柄自由缩放/可视化裁剪、越界精确加粗标红。
  - 局域网 PC 远程设备控制（XY/Z 点动、直达、回零、定料高、排烟风扇、5% 弱光）与可视化/数值调节打印板安全围栏。
  - 局域网 mDNS 发现、6 位 PIN 配对、WS 10 Hz 实时状态同步、「仅加入队列」/「发送并自动打印」、实时摄像头监控与延时 MP4 下载。
"""
from __future__ import annotations

import tempfile
import threading
import uuid
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pc_client.net import LanClient, discover_lan_devices
from pc_client.slicer import (
    CONTENT_TYPES,
    HalftonePreprocessConfig,
    SliceLayerSpec,
    export_mtjob_file,
    generate_bidir_calibration_pattern,
    generate_power_speed_test_grid,
    get_material_names,
    is_am_mode,
    is_fm_mode,
    parse_gcode_file,
    parse_svg_file,
    resolve_process,
)
from pc_client.ui.camera_panel import CameraMonitorPanel
from pc_client.ui.canvas import CanvasObject, PROCESS_SHORT_TAGS, SHAPE_LABELS, WorkspaceCanvas
from pc_client.ui.device_control_panel import DeviceControlPanel
from pc_client.ui.artistic_fill_dialog import CrossHatchDialog, HybridComicDialog
from pc_client.ui.halftone_preview_dialog import HalftonePreviewDialog, RASTER_MODE_CHOICES
from pc_client.ui.vectorize_dialog import VectorizeDialog

DARK_STYLE = """
QMainWindow, QWidget {
    background: #0f172a; color: #e2e8f0; font-size: 13px;
    font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI Symbol", "PingFang SC", "Noto Sans CJK SC", sans-serif;
}
QGroupBox { border: 1px solid #334155; border-radius: 8px; margin-top: 10px; padding-top: 10px; font-weight: 600; color: #93c5fd; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
QPushButton { background: #1e293b; border: 1px solid #475569; border-radius: 6px; padding: 4px 8px; color: #f1f5f9; }
QPushButton:hover { background: #334155; }
QPushButton:checked { background: #0e7490; border-color: #38bdf8; color: #ffffff; font-weight: 700; }
QPushButton:disabled { background: #1e293b; color: #64748b; border-color: #334155; }
QPushButton#primary { background: #0f766e; border: none; font-weight: 700; color: #ffffff; }
QPushButton#primary:hover { background: #0d9488; }
QPushButton#primary:disabled { background: #334155; color: #64748b; }
QPushButton#estop { background: #dc2626; border: none; font-weight: 700; color: #ffffff; }
QPushButton[drawTool="true"] { min-height: 29px; padding: 3px 6px; font-size: 12px; }
QPushButton[drawTool="true"]:checked { background: #0284c7; border-color: #7dd3fc; color: #ffffff; font-weight: 700; }
QPushButton[procBtn="engrave"]:checked { background: #b45309; border-color: #fbbf24; color: #ffffff; font-weight: 700; }
QPushButton[procBtn="fill"]:checked { background: #c2410c; border-color: #fb923c; color: #ffffff; font-weight: 700; }
QPushButton[procBtn="halfcut"]:checked { background: #7e22ce; border-color: #d8b4fe; color: #ffffff; font-weight: 700; }
QPushButton[procBtn="cut"]:checked { background: #0369a1; border-color: #38bdf8; color: #ffffff; font-weight: 700; }
QPushButton[groupBtn="true"] { background: #312e81; border-color: #818cf8; color: #e0e7ff; font-weight: 600; }
QPushButton[groupBtn="true"]:hover { background: #4338ca; }
QPushButton[groupBtn="true"]:disabled { background: #1e293b; border-color: #334155; color: #64748b; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QListWidget, QTreeWidget {
    background: #1e293b; border: 1px solid #475569; border-radius: 5px; padding: 3px 6px; color: #f8fafc;
}
QTreeWidget::item { padding: 3px 4px; border-radius: 4px; }
QTreeWidget::item:selected { background: #0e7490; color: #ffffff; }
QTabWidget::pane { border: 1px solid #334155; border-radius: 6px; }
QTabBar::tab { background: #1e293b; color: #94a3b8; padding: 7px 12px; border-top-left-radius: 6px; border-top-right-radius: 6px; }
QTabBar::tab:selected { background: #0f766e; color: #ffffff; font-weight: 700; }
QProgressBar { background: #1e293b; border: 1px solid #475569; border-radius: 5px; text-align: center; }
QProgressBar::chunk { background: #14b8a6; }
"""


class PcMainWindow(QMainWindow):
    """MT-Laser PC 桌面切片与远程监控主窗口。"""

    wsStatusReceived = Signal(dict)
    wsEventReceived = Signal(dict)
    asyncMessage = Signal(str)
    discoveredEndpoint = Signal(str, int)
    uploadFinished = Signal()

    def __init__(self, host: str = "10.42.0.101", port: int = 8090, client: LanClient | None = None):
        super().__init__()
        self.setWindowTitle("MT-Laser Studio · 256级真灰度切片与局域网远程控制客户端")
        self.resize(1380, 840)
        self.setStyleSheet(DARK_STYLE)

        self.client = client or LanClient(host=host, port=port)
        self.design_name = "untitled_job"
        self.layer_settings: dict[str, dict] = {}
        self.last_status: dict = {}
        self._validation_ok: bool = False
        self._uploading: bool = False
        self._syncing_transform = False
        self._syncing_obj_params = False
        self._group_row_widgets: list[QWidget] = []
        self._rdk_height_state: dict = {
            "mode": "manual_thickness",
            "z_bed_mm": -56.0,
            "focal_offset_mm": 0.0,
            "z_focus_mm": None,
        }
        self._thick_sync_timer = QTimer(self)
        self._thick_sync_timer.setSingleShot(True)
        self._thick_sync_timer.setInterval(350)
        self._thick_sync_timer.timeout.connect(self._sync_thickness_to_rdk)

        central = QWidget()
        self.setCentralWidget(central)
        main_lay = QVBoxLayout(central)
        main_lay.setContentsMargins(10, 8, 10, 8)
        main_lay.setSpacing(6)

        # ======================== 顶部工具栏 ========================
        top = QHBoxLayout()
        top.setSpacing(6)
        self.discover_btn = QPushButton("扫描设备")
        self.discover_btn.clicked.connect(self._discover_devices)
        self.host_edit = QLineEdit(f"{self.client.host}:{self.client.port}")
        self.host_edit.setFixedWidth(155)
        self.pair_btn = QPushButton("PIN 配对连接")
        self.pair_btn.clicked.connect(self._pair_and_connect)
        self.conn_badge = QLabel("未连接")
        self.conn_badge.setStyleSheet("background:#334155; padding:4px 10px; border-radius:10px;")

        top.addWidget(self.discover_btn)
        top.addWidget(self.host_edit)
        top.addWidget(self.pair_btn)
        top.addWidget(self.conn_badge)
        top.addSpacing(10)

        self.import_img_btn = QPushButton("+ 导入位图")
        self.import_img_btn.setToolTip("支持一次多选或连续导入多张图片同台自由排版（256 级真灰度）")
        self.import_img_btn.clicked.connect(self._import_raster)
        self.import_svg_btn = QPushButton("+ 导入 SVG")
        self.import_svg_btn.clicked.connect(self._import_svg)
        self.import_gc_btn = QPushButton("+ 导入 G-code")
        self.import_gc_btn.clicked.connect(self._import_gcode)
        self.test_grid_btn = QPushButton("40W 测试网格")
        self.test_grid_btn.clicked.connect(self.load_test_grid)
        self.bidir_calib_btn = QPushButton("双向对齐标尺")
        self.bidir_calib_btn.setToolTip("生成约 15 秒的 9 档（0.0~1.6 mm）双向游标对齐标尺，快速校准基准相位延迟 RLAG")
        self.bidir_calib_btn.clicked.connect(self.load_bidir_calibration)
        for b in (self.import_img_btn, self.import_svg_btn, self.import_gc_btn, self.test_grid_btn, self.bidir_calib_btn):
            top.addWidget(b)
        top.addStretch()

        self.estop_btn = QPushButton("急停 E-STOP")
        self.estop_btn.setObjectName("estop")
        self.estop_btn.setMinimumWidth(110)
        self.estop_btn.clicked.connect(self._send_estop)
        top.addWidget(self.estop_btn)
        main_lay.addLayout(top)

        # ======================== 主分栏：左 2D 画布 | 右排版工艺/设备控制/监控/队列 ========================
        split = QSplitter(Qt.Horizontal)

        # 左区：变换栏 + 交互工具条 + 无滑块 2D 画布 + 越界红条警告
        left_w = QWidget()
        left_lay = QVBoxLayout(left_w)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(5)

        t_bar = QHBoxLayout()
        t_bar.setSpacing(5)
        self.x_spin = QDoubleSpinBox(); self.x_spin.setRange(-200, 300); self.x_spin.setValue(20.0); self.x_spin.setPrefix("X ")
        self.y_spin = QDoubleSpinBox(); self.y_spin.setRange(-200, 250); self.y_spin.setValue(20.0); self.y_spin.setPrefix("Y ")
        self.w_spin = QDoubleSpinBox(); self.w_spin.setRange(1.0, 280.0); self.w_spin.setValue(60.0); self.w_spin.setPrefix("宽 "); self.w_spin.setSuffix("mm")
        self.h_spin = QDoubleSpinBox(); self.h_spin.setRange(1.0, 180.0); self.h_spin.setValue(60.0); self.h_spin.setPrefix("高 "); self.h_spin.setSuffix("mm")
        self.lock_aspect_chk = QCheckBox("锁比例")
        self.lock_aspect_chk.setChecked(True)
        self.scale_spin = QDoubleSpinBox(); self.scale_spin.setRange(0.1, 10.0); self.scale_spin.setSingleStep(0.1); self.scale_spin.setValue(1.0); self.scale_spin.setPrefix("×")
        self.rot_spin = QDoubleSpinBox(); self.rot_spin.setRange(-180, 180); self.rot_spin.setSingleStep(15); self.rot_spin.setValue(0.0); self.rot_spin.setSuffix("°")

        self.x_spin.valueChanged.connect(self._on_pos_spin)
        self.y_spin.valueChanged.connect(self._on_pos_spin)
        self.w_spin.valueChanged.connect(self._on_width_spin)
        self.h_spin.valueChanged.connect(self._on_height_spin)
        self.lock_aspect_chk.toggled.connect(self._on_lock_aspect_toggled)
        self.scale_spin.valueChanged.connect(self._on_transform_spin)
        self.rot_spin.valueChanged.connect(self._on_rot_spin)

        for w_ctl in (self.x_spin, self.y_spin, self.w_spin, self.h_spin, self.scale_spin, self.rot_spin):
            w_ctl.setMaximumWidth(104)
        for w_ctl in (self.x_spin, self.y_spin, self.w_spin, self.h_spin, self.lock_aspect_chk, self.scale_spin, self.rot_spin):
            t_bar.addWidget(w_ctl)
        t_bar.addStretch()
        left_lay.addLayout(t_bar)

        t_bar2 = QHBoxLayout()
        t_bar2.setSpacing(6)
        self.crop_mode_btn = QPushButton("裁剪图片")
        self.crop_mode_btn.setCheckable(True)
        self.crop_mode_btn.setToolTip("选中位图后点击进入画布自由裁剪模式，直接拖动金色边角手柄无损裁剪")
        self.crop_mode_btn.clicked.connect(self._toggle_crop_mode)
        self.reset_crop_btn = QPushButton("重置裁剪")
        self.reset_crop_btn.clicked.connect(self._reset_crop)
        self.vectorize_btn = QPushButton("转为线条雕刻…")
        self.vectorize_btn.setToolTip("将选中位图提取为中心线单线或亚像素轮廓矢量（线稿雕刻提速 5–20 倍，支持替换或叠加线稿层）")
        self.vectorize_btn.setEnabled(False)
        self.vectorize_btn.clicked.connect(self._open_vectorize_dialog)
        self.cross_hatch_btn = QPushButton("45° 艺术排线…")
        self.cross_hatch_btn.setToolTip("利用 CoreXY ±45° 单电机零振动红利生成多级素描交叉排线")
        self.cross_hatch_btn.setEnabled(False)
        self.cross_hatch_btn.clicked.connect(self._open_cross_hatch_dialog)
        self.hybrid_comic_btn = QPushButton("先勾线后上色…")
        self.hybrid_comic_btn.setToolTip("动漫/插画混合模式：矢量主墨线 + 淡化阴影光栅/排线上色，单份 .mtjob 自动先上色再勾线")
        self.hybrid_comic_btn.setEnabled(False)
        self.hybrid_comic_btn.clicked.connect(self._open_hybrid_comic_dialog)
        self.edit_fence_quick_btn = QPushButton("调节打印板范围")
        self.edit_fence_quick_btn.setCheckable(True)
        self.edit_fence_quick_btn.setToolTip("直接在画布拖拽绿色打印板围栏角点，并在「设备控制与围栏」页同步保存到 RDK")
        self.edit_fence_quick_btn.clicked.connect(self._toggle_quick_fence_edit)
        self.fit_btn = QPushButton("适应台面")
        self.fit_btn.clicked.connect(lambda: self.canvas.fit_bed())
        self.zoom_out_btn = QPushButton("−")
        self.zoom_out_btn.setFixedWidth(34)
        self.zoom_out_btn.setToolTip("缩小画布（平板也可用双指捏合）")
        self.zoom_out_btn.clicked.connect(lambda: self.canvas.zoom_by(1.0 / 1.25))
        self.zoom_in_btn = QPushButton("＋")
        self.zoom_in_btn.setFixedWidth(34)
        self.zoom_in_btn.setToolTip("放大画布（平板也可用双指张开）")
        self.zoom_in_btn.clicked.connect(lambda: self.canvas.zoom_by(1.25))

        for b in (
            self.crop_mode_btn,
            self.reset_crop_btn,
            self.vectorize_btn,
            self.cross_hatch_btn,
            self.hybrid_comic_btn,
            self.edit_fence_quick_btn,
            self.zoom_out_btn,
            self.zoom_in_btn,
            self.fit_btn,
        ):
            t_bar2.addWidget(b)
        t_bar2.addStretch()
        left_lay.addLayout(t_bar2)

        # 行 3：平板触控友好「基础图形与手绘画图工具条」
        draw_bar = QHBoxLayout()
        draw_bar.setSpacing(3)
        self.draw_tool_group = QButtonGroup(self)
        self.draw_tool_group.setExclusive(True)
        self.tool_buttons: dict[str, QPushButton] = {}
        tool_defs = (
            ("select", "选择", "选择、拖拽移动与 8 手柄缩放对象（快捷键 Esc 回到选择）"),
            ("pan", "抓手", "平板单指/左键拖动画布平移（桌面端右键拖动平移与双指缩放随时可用）"),
            ("line", "直线", "拖拽绘制直线段（按住 Shift 吸附 0°/45°/90°）"),
            ("rect", "矩形", "拖拽绘制闭合矩形（按住 Shift 绘制正方形）"),
            ("round_rect", "圆角", "拖拽绘制圆角矩形（可在下方或右侧随时调节圆角半径，适合切牌子外框）"),
            ("ellipse", "圆/椭", "拖拽绘制圆或椭圆（按住 Shift 绘制正圆，弦高误差 <= 0.05 mm）"),
            ("triangle", "三角", "拖拽绘制闭合三角形"),
            ("polygon_reg", "多边", "拖拽绘制正多边形（下方可设置 3~16 边）"),
            ("star", "星形", "拖拽绘制五角星"),
            ("polyline", "折线", "连续点击添加顶点，靠近起点点击闭合，双击或点「完成折线」结束"),
            ("freehand", "手绘", "鼠标/平板手指/触控笔自由手绘，抬笔自动平滑抽稀为激光矢量（双指捏合缩放平移）"),
            ("eraser", "橡皮", "点击或划过矢量图形/手绘笔画即可精确擦除（支持撤销）"),
        )
        for mode_key, label, tip in tool_defs:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setProperty("drawTool", True)
            btn.setToolTip(tip)
            if mode_key == "select":
                btn.setChecked(True)
            btn.clicked.connect(lambda _chk, m=mode_key: self._select_draw_tool(m))
            self.draw_tool_group.addButton(btn)
            self.tool_buttons[mode_key] = btn
            draw_bar.addWidget(btn)

        sep = QFrame()
        sep.setFrameShape(QFrame.VLine)
        sep.setStyleSheet("color:#334155;")
        draw_bar.addWidget(sep)

        self.undo_btn = QPushButton("撤销")
        self.undo_btn.setProperty("drawTool", True)
        self.undo_btn.setToolTip("撤销上一步绘图或排版操作 (Ctrl+Z)")
        self.undo_btn.setEnabled(False)
        self.undo_btn.clicked.connect(self._on_undo)
        self.redo_btn = QPushButton("重做")
        self.redo_btn.setProperty("drawTool", True)
        self.redo_btn.setToolTip("重做 (Ctrl+Y)")
        self.redo_btn.setEnabled(False)
        self.redo_btn.clicked.connect(self._on_redo)
        draw_bar.addWidget(self.undo_btn)
        draw_bar.addWidget(self.redo_btn)

        self.quick_shape_btn = QPushButton("+图形")
        self.quick_shape_btn.setProperty("drawTool", True)
        self.quick_shape_btn.setToolTip("平板一键在工作区中心放入标准尺寸基础图形，可直接拖手柄调整")
        q_menu = QMenu(self)
        q_menu.addAction("矩形 (40×30 mm)", lambda: self._quick_insert_shape("rect", 40.0, 30.0))
        q_menu.addAction("圆角矩形 (50×35 mm)", lambda: self._quick_insert_shape("round_rect", 50.0, 35.0))
        q_menu.addAction("正圆 (Ø30 mm)", lambda: self._quick_insert_shape("ellipse", 30.0, 30.0))
        q_menu.addAction("水平直线 (50 mm)", lambda: self._quick_insert_shape("line", 50.0, 1.0))
        q_menu.addAction("三角形 (35×30 mm)", lambda: self._quick_insert_shape("triangle", 35.0, 30.0))
        q_menu.addAction("正六边形 (Ø36 mm)", lambda: self._quick_insert_shape("polygon_reg", 36.0, 36.0))
        q_menu.addAction("五角星 (Ø36 mm)", lambda: self._quick_insert_shape("star", 36.0, 36.0))
        self.quick_shape_btn.setMenu(q_menu)
        draw_bar.addWidget(self.quick_shape_btn)
        draw_bar.addStretch()
        left_lay.addLayout(draw_bar)

        # 行 4：绘图上下文选项子条（新绘用途 + 手绘平滑/闭合/合笔 + 圆角/边数 + 折线触控完成按钮）
        draw_opt = QHBoxLayout()
        draw_opt.setSpacing(6)
        self.draw_proc_combo = QComboBox()
        self.draw_proc_combo.addItem("新绘：线条雕刻 (橙)", "vector_engrave")
        self.draw_proc_combo.addItem("新绘：折痕半切 (紫)", "score_halfcut")
        self.draw_proc_combo.addItem("新绘：贯穿切割 (青)", "through_cut")
        self.draw_proc_combo.setToolTip("新绘制图形或手绘笔画的默认加工用途（画完后也可随时在右侧一键转换）")
        self.draw_proc_combo.currentIndexChanged.connect(self._on_draw_proc_changed)
        draw_opt.addWidget(self.draw_proc_combo)

        # 手绘专用参数容器
        self.freehand_opt_w = QWidget()
        fh_lay = QHBoxLayout(self.freehand_opt_w)
        fh_lay.setContentsMargins(0, 0, 0, 0)
        fh_lay.setSpacing(5)
        self.fh_smooth_spin = QSpinBox()
        self.fh_smooth_spin.setRange(0, 5)
        self.fh_smooth_spin.setValue(2)
        self.fh_smooth_spin.setPrefix("平滑 ")
        self.fh_smooth_spin.setToolTip("手绘平滑与抽稀等级（0=原始折线，2=平衡流畅，4–5=强力滤抖）")
        self.fh_smooth_spin.valueChanged.connect(self._on_freehand_opt_changed)

        self.fh_close_spin = QDoubleSpinBox()
        self.fh_close_spin.setRange(0.0, 15.0)
        self.fh_close_spin.setSingleStep(1.0)
        self.fh_close_spin.setDecimals(1)
        self.fh_close_spin.setValue(3.0)
        self.fh_close_spin.setPrefix("自闭 ")
        self.fh_close_spin.setSuffix("mm")
        self.fh_close_spin.setToolTip("手绘起终点距离小于该值时自动闭合为封闭图形（设为 0 关闭）")
        self.fh_close_spin.valueChanged.connect(self._on_freehand_opt_changed)

        self.fh_merge_chk = QCheckBox("连笔合图")
        self.fh_merge_chk.setChecked(True)
        self.fh_merge_chk.setToolTip("开启后连续多笔手绘自动归入同一张手绘草图，便于整体移动缩放与逐笔撤销")
        self.fh_merge_chk.toggled.connect(self._on_freehand_opt_changed)

        self.fh_new_sketch_btn = QPushButton("新起草图")
        self.fh_new_sketch_btn.setToolTip("结束当前合笔草图，下一笔手绘将创建新对象")
        self.fh_new_sketch_btn.clicked.connect(lambda: self.canvas.start_new_sketch())

        for ctl in (self.fh_smooth_spin, self.fh_close_spin, self.fh_merge_chk, self.fh_new_sketch_btn):
            fh_lay.addWidget(ctl)
        self.freehand_opt_w.setVisible(False)
        draw_opt.addWidget(self.freehand_opt_w)

        # 圆角矩形参数
        self.round_rect_opt_w = QWidget()
        rr_lay = QHBoxLayout(self.round_rect_opt_w)
        rr_lay.setContentsMargins(0, 0, 0, 0)
        self.draw_radius_spin = QDoubleSpinBox()
        self.draw_radius_spin.setRange(0.0, 50.0)
        self.draw_radius_spin.setSingleStep(1.0)
        self.draw_radius_spin.setDecimals(1)
        self.draw_radius_spin.setValue(4.0)
        self.draw_radius_spin.setPrefix("圆角 R ")
        self.draw_radius_spin.setSuffix("mm")
        self.draw_radius_spin.valueChanged.connect(lambda v: self.canvas.set_draw_corner_radius(v))
        rr_lay.addWidget(self.draw_radius_spin)
        self.round_rect_opt_w.setVisible(False)
        draw_opt.addWidget(self.round_rect_opt_w)

        # 正多边形边数参数
        self.poly_reg_opt_w = QWidget()
        pr_lay = QHBoxLayout(self.poly_reg_opt_w)
        pr_lay.setContentsMargins(0, 0, 0, 0)
        self.draw_sides_spin = QSpinBox()
        self.draw_sides_spin.setRange(3, 16)
        self.draw_sides_spin.setValue(6)
        self.draw_sides_spin.setPrefix("边数 ")
        self.draw_sides_spin.valueChanged.connect(lambda v: self.canvas.set_draw_polygon_sides(v))
        pr_lay.addWidget(self.draw_sides_spin)
        self.poly_reg_opt_w.setVisible(False)
        draw_opt.addWidget(self.poly_reg_opt_w)

        # 折线/多边形触控完成操作区（平板无右键/回车键时一键结束）
        self.polyline_opt_w = QWidget()
        pl_lay = QHBoxLayout(self.polyline_opt_w)
        pl_lay.setContentsMargins(0, 0, 0, 0)
        pl_lay.setSpacing(4)
        self.pl_finish_open_btn = QPushButton("完成折线")
        self.pl_finish_open_btn.clicked.connect(lambda: self.canvas.finish_polyline(close_path=False))
        self.pl_finish_close_btn = QPushButton("闭合完成")
        self.pl_finish_close_btn.clicked.connect(lambda: self.canvas.finish_polyline(close_path=True))
        self.pl_cancel_btn = QPushButton("取消")
        self.pl_cancel_btn.clicked.connect(lambda: self.canvas.cancel_active_draft())
        for b in (self.pl_finish_open_btn, self.pl_finish_close_btn, self.pl_cancel_btn):
            pl_lay.addWidget(b)
        self.polyline_opt_w.setVisible(False)
        draw_opt.addWidget(self.polyline_opt_w)

        self.tool_hint_lbl = QLabel("左键拖图/拖手柄缩放 · 右键拖画布 · 平板支持双指缩放平移")
        self.tool_hint_lbl.setStyleSheet("color:#94a3b8; font-size:12px;")
        self.tool_hint_lbl.setMinimumWidth(0)
        self.tool_hint_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        draw_opt.addWidget(self.tool_hint_lbl, 1)
        left_lay.addLayout(draw_opt)

        self.canvas = WorkspaceCanvas()
        self.canvas.validationChanged.connect(self._on_validation_changed)
        self.canvas.transformChanged.connect(self._on_canvas_transform)
        self.canvas.objectsChanged.connect(self._refresh_object_list)
        self.canvas.selectionChanged.connect(self._on_canvas_selection_changed)
        self.canvas.regionEdited.connect(self._on_canvas_region_edited)
        self.canvas.toolModeChanged.connect(self._on_canvas_tool_changed)
        self.canvas.historyChanged.connect(self._on_canvas_history_changed)
        self.canvas.drawingStatusChanged.connect(self._set_status_msg)
        left_lay.addWidget(self.canvas, 1)

        self.oob_banner = QLabel("尚未导入图稿（绿色框为 RDK 打印板围栏，任意越界部分将精确加粗标红并禁止下发）")
        self.oob_banner.setWordWrap(True)
        self.oob_banner.setMinimumWidth(0)
        self.oob_banner.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.oob_banner.setStyleSheet("background:#1e293b; color:#cbd5e1; padding:7px 12px; border-radius:6px; font-weight:600;")
        left_lay.addWidget(self.oob_banner)
        split.addWidget(left_w)

        # 右区：四页签（排版与工艺 / 设备控制与围栏 / 实时监控 / 队列与历史）
        self.right_tabs = QTabWidget()
        self.right_tabs.addTab(self._build_process_tab(), "排版与工艺")

        self.device_panel = DeviceControlPanel(self.client)
        self.device_panel.remoteNotice.connect(self._set_status_msg)
        self.device_panel.regionPreviewRequested.connect(self._on_panel_region_preview)
        self.device_panel.fenceEditToggled.connect(self._on_panel_fence_edit_toggled)
        self.device_panel.regionSyncedFromDevice.connect(self._on_device_region_synced)
        self.right_tabs.addTab(self.device_panel, "设备控制与围栏")

        self.camera_panel = CameraMonitorPanel(self.client)
        self.camera_panel.underlayRequested.connect(self.canvas.set_background_image)
        self.camera_panel.remoteNotice.connect(self._set_status_msg)
        self.right_tabs.addTab(self.camera_panel, "实时监控")

        self.right_tabs.addTab(self._build_queue_tab(), "队列与历史")
        self.right_tabs.setMinimumWidth(455)
        split.addWidget(self.right_tabs)
        split.setSizes([880, 470])
        main_lay.addWidget(split, 1)

        # 底部状态栏
        self.footer_lbl = QLabel("就绪 · 256 级真灰度切片 · 支持基础图形与手绘画图、多图排版裁剪与局域网设备操控")
        self.footer_lbl.setMinimumWidth(0)
        self.footer_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.footer_lbl.setStyleSheet(
            "color:#94a3b8; font-size:12px; border-top:1px solid #1e293b; padding:3px 4px 1px 4px;"
        )
        main_lay.addWidget(self.footer_lbl)

        self.wsStatusReceived.connect(self._on_ws_status)
        self.wsEventReceived.connect(self._on_ws_event)
        self.asyncMessage.connect(self._set_status_msg)
        self.discoveredEndpoint.connect(self._apply_discovered_endpoint)
        self.uploadFinished.connect(self._on_upload_finished)
        self._on_material_changed()
        self._refresh_object_list()

    # ======================== 右侧排版与工艺页（材料功率基准 + 组合树 + 分对象专属参数） ========================

    def _build_process_tab(self) -> QWidget:
        outer_w = QWidget()
        outer_lay = QVBoxLayout(outer_w)
        outer_lay.setContentsMargins(0, 0, 0, 0)
        outer_lay.setSpacing(6)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        w = QWidget()
        w.setMinimumWidth(0)
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 4, 12, 4)
        lay.setSpacing(6)

        # 1. 全局参数区：料板材质（仅提供建议功率/板厚）与定料高策略；实际功率完全由各对象独立设定
        self.global_box = QGroupBox("全局参数（材料 · 定料高）")
        mlay = QVBoxLayout(self.global_box)
        mlay.setSpacing(5)

        mat_row1 = QHBoxLayout()
        mat_row1.setSpacing(5)
        mat_lbl = QLabel("料板材质:")
        self.mat_combo = QComboBox()
        self.mat_combo.setMinimumWidth(0)
        self.mat_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.mat_combo.setMinimumContentsLength(8)
        self.mat_combo.addItems(get_material_names())
        self.mat_combo.currentTextChanged.connect(self._on_material_changed)

        self.apply_mat_all_btn = QPushButton("全对象套用建议")
        self.apply_mat_all_btn.setMinimumWidth(0)
        self.apply_mat_all_btn.setToolTip("将画布上全部对象的功率、速度与遍数重置为当前料板的建议参数")
        self.apply_mat_all_btn.clicked.connect(self._apply_material_to_all_objects)
        mat_row1.addWidget(mat_lbl)
        mat_row1.addWidget(self.mat_combo, 1)
        mat_row1.addWidget(self.apply_mat_all_btn)
        mlay.addLayout(mat_row1)

        # 全局定料高模式与料板厚度（紧随材料档案展示，切换材质自动联动默认板厚）
        z_row = QHBoxLayout()
        z_row.setSpacing(5)
        z_lbl = QLabel("定料高:")
        self.z_mode_combo = QComboBox()
        self.z_mode_combo.setMinimumWidth(0)
        self.z_mode_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.z_mode_combo.setMinimumContentsLength(8)
        self.z_mode_combo.addItem("按板厚推算 (manual_thickness)", "manual_thickness")
        self.z_mode_combo.addItem("沿用手动焦面 (manual_direct)", "manual_direct")
        self.z_mode_combo.setToolTip("打印前 Z 轴定料高对焦策略（全局作用于本次任务）")
        self.z_mode_combo.currentIndexChanged.connect(self._on_z_policy_changed)

        self.thick_spin = QDoubleSpinBox()
        self.thick_spin.setRange(0.0, 56.0)
        self.thick_spin.setSingleStep(0.5)
        self.thick_spin.setDecimals(1)
        self.thick_spin.setValue(3.0)
        self.thick_spin.setPrefix("板厚 ")
        self.thick_spin.setSuffix(" mm")
        self.thick_spin.setMinimumWidth(0)
        self.thick_spin.setToolTip("当前放置料板的厚度（mm），按板厚推算焦面时生效（自动同步至 RDK）")
        self.thick_spin.valueChanged.connect(self._on_thickness_changed)

        z_row.addWidget(z_lbl)
        z_row.addWidget(self.z_mode_combo, 3)
        z_row.addWidget(self.thick_spin, 2)
        mlay.addLayout(z_row)

        self.z_focus_preview_lbl = QLabel("")
        self.z_focus_preview_lbl.setWordWrap(True)
        self.z_focus_preview_lbl.setStyleSheet("color:#38bdf8; font-size:11px;")
        mlay.addWidget(self.z_focus_preview_lbl)

        self.mat_ref_lbl = QLabel("")
        self.mat_ref_lbl.setWordWrap(True)
        self.mat_ref_lbl.setStyleSheet("color:#94a3b8; font-size:11px;")
        mlay.addWidget(self.mat_ref_lbl)
        lay.addWidget(self.global_box)

        # 2. 画布图稿与组合列表（支持组合折叠/展开与多选编组）
        obj_box = QGroupBox("画布图稿与组合（拖动整组联动 · 点击子层单独调参）")
        obj_lay = QVBoxLayout(obj_box)
        obj_lay.setSpacing(5)

        self.object_tree = QTreeWidget()
        self.object_tree.setHeaderHidden(True)
        self.object_tree.setIndentation(16)
        self.object_tree.setRootIsDecorated(True)
        self.object_tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.object_tree.setMinimumHeight(96)
        self.object_tree.setMaximumHeight(140)
        self.object_tree.itemSelectionChanged.connect(self._on_object_tree_selection_changed)
        obj_lay.addWidget(self.object_tree)

        obj_ops1 = QGridLayout()
        obj_ops1.setSpacing(4)
        self.obj_group_btn = QPushButton("组合")
        self.obj_group_btn.setProperty("groupBtn", True)
        self.obj_group_btn.setToolTip("将多选的对象（或点击弹出勾选）组合为一个整体，画布拖动同步、参数可分对象设置")
        self.obj_group_btn.clicked.connect(self._on_group_clicked)

        self.obj_ungroup_btn = QPushButton("解散")
        self.obj_ungroup_btn.setProperty("groupBtn", True)
        self.obj_ungroup_btn.setToolTip("解散当前组合，恢复各子对象独立自由拖动 (Ctrl+Shift+G)")
        self.obj_ungroup_btn.clicked.connect(self._on_ungroup_clicked)

        self.obj_dup_btn = QPushButton("复制")
        self.obj_dup_btn.setToolTip("复制当前选中对象（属于组合时自动整组复制）")
        self.obj_dup_btn.clicked.connect(lambda: self.canvas.duplicate_selected_object())

        self.obj_del_btn = QPushButton("删除")
        self.obj_del_btn.setToolTip("删除选中组合（选组节点时）或当前单个子层")
        self.obj_del_btn.clicked.connect(lambda: self.canvas.remove_selected_object())

        self.obj_up_btn = QPushButton("上移")
        self.obj_dn_btn = QPushButton("下移")
        self.obj_clr_btn = QPushButton("清空")
        self.obj_up_btn.clicked.connect(lambda: self.canvas.move_selected_order(-1))
        self.obj_dn_btn.clicked.connect(lambda: self.canvas.move_selected_order(1))
        self.obj_clr_btn.clicked.connect(lambda: self.canvas.clear_all_objects())

        for idx, b in enumerate((self.obj_group_btn, self.obj_ungroup_btn, self.obj_dup_btn, self.obj_del_btn)):
            b.setMinimumWidth(0)
            obj_ops1.addWidget(b, 0, idx)
        for idx, b in enumerate((self.obj_up_btn, self.obj_dn_btn, self.obj_clr_btn)):
            b.setMinimumWidth(0)
            obj_ops1.addWidget(b, 1, idx)
        self.obj_count_lbl = QLabel("0 对象")
        self.obj_count_lbl.setAlignment(Qt.AlignCenter)
        self.obj_count_lbl.setStyleSheet("color:#94a3b8; font-size:11px;")
        obj_ops1.addWidget(self.obj_count_lbl, 1, 3)
        obj_lay.addLayout(obj_ops1)
        lay.addWidget(obj_box)

        # 3. 当前选中对象的专属打印参数面板（按空态 / 组合 / 位图 / 矢量 / 标尺动态切换）
        self.obj_param_box = QGroupBox("对象打印参数（分对象独立设置）")
        op_lay = QVBoxLayout(self.obj_param_box)
        op_lay.setSpacing(5)

        self.obj_param_stack = QStackedWidget()
        self.obj_param_stack.setMinimumWidth(0)
        op_lay.addWidget(self.obj_param_stack)

        # ---- 页 0：未选中对象空态 ----
        self.obj_page_empty = QWidget()
        empty_lay = QVBoxLayout(self.obj_page_empty)
        empty_lay.setContentsMargins(4, 10, 4, 10)
        empty_lbl = QLabel(
            "尚未选中对象。\n"
            "请点击顶部导入位图 / SVG / G-code，或使用左侧绘图工具绘制图形。\n"
            "选中任意对象（或展开组合点击单个子层）即可在此单独设置其工艺、功率与速度。"
        )
        empty_lbl.setWordWrap(True)
        empty_lbl.setStyleSheet("color:#94a3b8; font-size:12px; line-height:1.45;")
        empty_lay.addWidget(empty_lbl)
        empty_lay.addStretch()
        self.obj_param_stack.addWidget(self.obj_page_empty)  # index 0

        # ---- 页 1：组合整体概览页 ----
        self.obj_page_group = QWidget()
        glay = QVBoxLayout(self.obj_page_group)
        glay.setContentsMargins(0, 0, 0, 0)
        glay.setSpacing(6)

        grp_name_row = QHBoxLayout()
        grp_name_row.setSpacing(4)
        self.grp_name_edit = QLineEdit()
        self.grp_name_edit.setPlaceholderText("组合名称")
        self.grp_name_edit.setMinimumWidth(0)
        self.grp_rename_btn = QPushButton("重命名")
        self.grp_rename_btn.setMinimumWidth(0)
        self.grp_rename_btn.clicked.connect(self._on_rename_active_group)
        self.grp_ungroup_inline_btn = QPushButton("解散组合")
        self.grp_ungroup_inline_btn.setProperty("groupBtn", True)
        self.grp_ungroup_inline_btn.setMinimumWidth(0)
        self.grp_ungroup_inline_btn.clicked.connect(self._on_ungroup_clicked)
        grp_name_row.addWidget(self.grp_name_edit, 1)
        grp_name_row.addWidget(self.grp_rename_btn)
        grp_name_row.addWidget(self.grp_ungroup_inline_btn)
        glay.addLayout(grp_name_row)

        grp_tip = QLabel("拖动/缩放/旋转画布时组内各层严格同步对齐；点击下方任一子层可单独设置打印参数：")
        grp_tip.setWordWrap(True)
        grp_tip.setStyleSheet("color:#c4b5fd; font-size:11px;")
        glay.addWidget(grp_tip)

        self.grp_members_box = QWidget()
        self.grp_members_lay = QVBoxLayout(self.grp_members_box)
        self.grp_members_lay.setContentsMargins(0, 0, 0, 0)
        self.grp_members_lay.setSpacing(4)
        glay.addWidget(self.grp_members_box)

        self.grp_reset_mat_btn = QPushButton("整组套用当前料板推荐参数")
        self.grp_reset_mat_btn.setMinimumWidth(0)
        self.grp_reset_mat_btn.clicked.connect(self._apply_material_to_active_group)
        glay.addWidget(self.grp_reset_mat_btn)
        glay.addStretch()
        self.obj_param_stack.addWidget(self.obj_page_group)  # index 1

        # ---- 页 2：位图对象专属光栅与加网参数页 ----
        self.obj_page_raster = QWidget()
        rlay = QVBoxLayout(self.obj_page_raster)
        rlay.setContentsMargins(0, 0, 0, 0)
        rlay.setSpacing(5)

        self.ras_group_bar = QFrame()
        self.ras_group_bar.setStyleSheet(
            "QFrame { background:#2e1065; border:1px solid #7c3aed; border-radius:6px; padding:2px 6px; }"
        )
        rgb_lay = QHBoxLayout(self.ras_group_bar)
        rgb_lay.setContentsMargins(4, 2, 4, 2)
        rgb_lay.setSpacing(6)
        self.ras_group_bar_lbl = QLabel("所属组合")
        self.ras_group_bar_lbl.setStyleSheet("color:#ddd6fe; font-size:11px; border:none; background:transparent;")
        self.ras_back_grp_btn = QPushButton("查看组合")
        self.ras_back_grp_btn.setProperty("groupBtn", True)
        self.ras_back_grp_btn.setMinimumWidth(0)
        self.ras_back_grp_btn.clicked.connect(self._on_back_to_parent_group)
        rgb_lay.addWidget(self.ras_group_bar_lbl, 1)
        rgb_lay.addWidget(self.ras_back_grp_btn)
        self.ras_group_bar.setVisible(False)
        rlay.addWidget(self.ras_group_bar)

        # 位图对象独立功率 / 扫描速度行
        rp_grid = QGridLayout()
        rp_grid.setSpacing(4)
        self.raster_pwr_spin = QSpinBox()
        self.raster_pwr_spin.setRange(0, 1000)
        self.raster_pwr_spin.setValue(550)
        self.raster_pwr_spin.setPrefix("功率 ")
        self.raster_pwr_spin.setSuffix(" ‰")
        self.raster_pwr_spin.setToolTip("当前位图对象的独立光栅最大功率 (0..1000 ‰)")
        self.raster_pwr_spin.valueChanged.connect(self._on_raster_power_speed_changed)

        self.raster_spd_spin = QDoubleSpinBox()
        self.raster_spd_spin.setRange(5.0, 100.0)
        self.raster_spd_spin.setSingleStep(5.0)
        self.raster_spd_spin.setDecimals(1)
        self.raster_spd_spin.setValue(30.0)
        self.raster_spd_spin.setPrefix("速度 ")
        self.raster_spd_spin.setSuffix("mm/s")
        self.raster_spd_spin.setToolTip("当前位图对象的独立光栅扫描速度 (mm/s)")
        self.raster_spd_spin.valueChanged.connect(self._on_raster_power_speed_changed)

        self.raster_reset_mat_btn = QPushButton("料板默认")
        self.raster_reset_mat_btn.setToolTip("将当前位图功率与速度重置为当前料板推荐值")
        self.raster_reset_mat_btn.clicked.connect(self._reset_selected_raster_to_material)

        for ctl in (self.raster_pwr_spin, self.raster_spd_spin, self.raster_reset_mat_btn):
            ctl.setMinimumWidth(0)
        rp_grid.addWidget(self.raster_pwr_spin, 0, 0)
        rp_grid.addWidget(self.raster_spd_spin, 0, 1)
        rp_grid.addWidget(self.raster_reset_mat_btn, 0, 2)
        rp_grid.setColumnStretch(0, 2)
        rp_grid.setColumnStretch(1, 2)
        rp_grid.setColumnStretch(2, 1)
        rlay.addLayout(rp_grid)

        rform = QFormLayout()
        rform.setSpacing(5)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(4)
        self.raster_mode_combo = QComboBox()
        self.raster_mode_combo.setMinimumWidth(0)
        self.raster_mode_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.raster_mode_combo.setMinimumContentsLength(10)
        for label, key in RASTER_MODE_CHOICES:
            self.raster_mode_combo.addItem(label, key)
        self.raster_mode_combo.currentIndexChanged.connect(self._on_raster_mode_changed)
        self.halftone_preview_btn = QPushButton("网点预览…")
        self.halftone_preview_btn.setToolTip("打开原图 vs 实时加网/0.10mm 光斑烧蚀模拟对比弹窗")
        self.halftone_preview_btn.setEnabled(False)
        self.halftone_preview_btn.clicked.connect(self._open_halftone_preview)
        mode_row.addWidget(self.raster_mode_combo, 1)
        mode_row.addWidget(self.halftone_preview_btn)
        rform.addRow("灰度/加网:", mode_row)

        pre_row = QHBoxLayout()
        pre_row.setSpacing(4)
        self.gamma_spin = QDoubleSpinBox()
        self.gamma_spin.setRange(0.40, 2.50)
        self.gamma_spin.setSingleStep(0.05)
        self.gamma_spin.setDecimals(2)
        self.gamma_spin.setValue(1.00)
        self.gamma_spin.setPrefix("γ ")
        self.gamma_spin.setToolTip("Gamma 中间调校正（>1.0 提亮中间调对抗木材/纸板偏黑）")
        self.gamma_spin.valueChanged.connect(self._on_raster_param_changed)

        self.dot_gain_spin = QSpinBox()
        self.dot_gain_spin.setRange(0, 45)
        self.dot_gain_spin.setSingleStep(1)
        self.dot_gain_spin.setValue(0)
        self.dot_gain_spin.setPrefix("扩点 ")
        self.dot_gain_spin.setSuffix("%")
        self.dot_gain_spin.setToolTip("物理网点扩大预补偿 Dot-Gain（纸板/椴木 FM/AM 推荐 15–25%）")
        self.dot_gain_spin.valueChanged.connect(self._on_dot_gain_changed)

        self.sharpen_spin = QDoubleSpinBox()
        self.sharpen_spin.setRange(0.0, 2.0)
        self.sharpen_spin.setSingleStep(0.1)
        self.sharpen_spin.setDecimals(1)
        self.sharpen_spin.setValue(0.0)
        self.sharpen_spin.setPrefix("锐化 ")
        self.sharpen_spin.setToolTip("USM 局部锐化强度（增强人像与线条细节）")
        self.sharpen_spin.valueChanged.connect(self._on_raster_param_changed)

        for sp in (self.gamma_spin, self.dot_gain_spin, self.sharpen_spin):
            sp.setMinimumWidth(0)
            pre_row.addWidget(sp)
        rform.addRow("预处理:", pre_row)

        self.threshold_row_w = QWidget()
        th_lay = QHBoxLayout(self.threshold_row_w)
        th_lay.setContentsMargins(0, 0, 0, 0)
        th_lay.setSpacing(6)
        self.threshold_spin = QSpinBox()
        self.threshold_spin.setRange(1, 254)
        self.threshold_spin.setValue(128)
        self.threshold_spin.setPrefix("二值阈值 ")
        self.threshold_spin.valueChanged.connect(self._on_raster_param_changed)
        th_lay.addWidget(self.threshold_spin)
        th_lay.addStretch()
        self.threshold_row_w.setVisible(False)
        rform.addRow(self.threshold_row_w)

        self.fm_isotropic_chk = QCheckBox("FM 按行距等方网格（防孤点糊黑 · 推荐）")
        self.fm_isotropic_chk.setChecked(True)
        self.fm_isotropic_chk.toggled.connect(self._on_raster_param_changed)
        self.fm_isotropic_chk.setVisible(False)
        rform.addRow(self.fm_isotropic_chk)

        self.am_row_w = QWidget()
        am_lay = QHBoxLayout(self.am_row_w)
        am_lay.setContentsMargins(0, 0, 0, 0)
        am_lay.setSpacing(6)
        self.am_lpi_spin = QDoubleSpinBox()
        self.am_lpi_spin.setRange(20.0, 90.0)
        self.am_lpi_spin.setSingleStep(5.0)
        self.am_lpi_spin.setDecimals(1)
        self.am_lpi_spin.setValue(45.0)
        self.am_lpi_spin.setPrefix("网频 ")
        self.am_lpi_spin.setSuffix(" LPI")
        self.am_lpi_spin.valueChanged.connect(self._on_raster_param_changed)

        self.am_angle_spin = QDoubleSpinBox()
        self.am_angle_spin.setRange(0.0, 90.0)
        self.am_angle_spin.setSingleStep(5.0)
        self.am_angle_spin.setDecimals(1)
        self.am_angle_spin.setValue(45.0)
        self.am_angle_spin.setPrefix("网角 ")
        self.am_angle_spin.setSuffix("°")
        self.am_angle_spin.valueChanged.connect(self._on_raster_param_changed)

        am_lay.addWidget(self.am_lpi_spin)
        am_lay.addWidget(self.am_angle_spin)
        self.am_row_w.setVisible(False)
        rform.addRow(self.am_row_w)

        self.preserve_native_res_chk = QCheckBox("保持原图分辨率（最高 50µm / 508 DPI）")
        self.preserve_native_res_chk.setChecked(True)
        self.preserve_native_res_chk.toggled.connect(self._on_raster_param_changed)
        rform.addRow(self.preserve_native_res_chk)

        island_row = QHBoxLayout()
        island_row.setSpacing(6)
        self.island_mode_chk = QCheckBox("孤岛智能分区（跳过空白）")
        self.island_mode_chk.setChecked(False)
        self.island_mode_chk.setToolTip("对分离图文自动分岛逐块扫描并 TSP 排序，大幅跳过空白")
        self.island_gap_spin = QDoubleSpinBox()
        self.island_gap_spin.setRange(2.0, 20.0)
        self.island_gap_spin.setSingleStep(1.0)
        self.island_gap_spin.setDecimals(1)
        self.island_gap_spin.setValue(6.0)
        self.island_gap_spin.setPrefix("间距 ")
        self.island_gap_spin.setSuffix("mm")
        self.island_gap_spin.setMinimumWidth(0)
        self.island_gap_spin.setEnabled(False)
        self.island_mode_chk.toggled.connect(self.island_gap_spin.setEnabled)
        self.island_mode_chk.toggled.connect(self._on_raster_param_changed)
        self.island_gap_spin.valueChanged.connect(self._on_raster_param_changed)
        island_row.addWidget(self.island_mode_chk, 1)
        island_row.addWidget(self.island_gap_spin)
        rform.addRow(island_row)

        ras_row = QHBoxLayout()
        ras_row.setSpacing(4)
        self.line_interval_spin = QDoubleSpinBox()
        self.line_interval_spin.setRange(0.05, 0.50)
        self.line_interval_spin.setSingleStep(0.05)
        self.line_interval_spin.setValue(0.15)
        self.line_interval_spin.setPrefix("行距 ")
        self.line_interval_spin.setSuffix("mm")
        self.line_interval_spin.valueChanged.connect(self._on_raster_param_changed)

        self.overscan_spin = QDoubleSpinBox()
        self.overscan_spin.setRange(1.0, 15.0)
        self.overscan_spin.setSingleStep(0.5)
        self.overscan_spin.setValue(6.0)
        self.overscan_spin.setPrefix("过冲 ")
        self.overscan_spin.setSuffix("mm")
        self.overscan_spin.valueChanged.connect(self._on_raster_param_changed)

        self.backlash_spin = QDoubleSpinBox()
        self.backlash_spin.setRange(0.0, 3.0)
        self.backlash_spin.setSingleStep(0.05)
        self.backlash_spin.setDecimals(2)
        self.backlash_spin.setValue(0.00)
        self.backlash_spin.setPrefix("回差 ")
        self.backlash_spin.setSuffix("mm")
        self.backlash_spin.valueChanged.connect(self._on_raster_param_changed)

        for sp in (self.line_interval_spin, self.overscan_spin, self.backlash_spin):
            sp.setMinimumWidth(0)
            ras_row.addWidget(sp)
        rform.addRow(ras_row)

        self.raster_scan_axis_combo = QComboBox()
        self.raster_scan_axis_combo.setMinimumWidth(0)
        self.raster_scan_axis_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.raster_scan_axis_combo.setMinimumContentsLength(10)
        self.raster_scan_axis_combo.addItem("沿 X 轴横向扫描 (默认)", "x")
        self.raster_scan_axis_combo.addItem("沿 Y 轴纵向扫描 (抑制 X 轴微振)", "y")
        self.raster_scan_axis_combo.addItem("沿 45° 单电机斜扫 (256级·无波浪)", "d45")
        self.raster_scan_axis_combo.addItem("沿 135° 单电机斜扫 (256级·无波浪)", "d135")
        self.raster_scan_axis_combo.addItem("45°+135° 双遍交叉 (每遍半功率·256级)", "cross45")
        self.raster_scan_axis_combo.currentIndexChanged.connect(self._on_scan_axis_changed)
        rform.addRow("扫描轴向:", self.raster_scan_axis_combo)

        self.raster_scan_dir_combo = QComboBox()
        self.raster_scan_dir_combo.setMinimumWidth(0)
        self.raster_scan_dir_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.raster_scan_dir_combo.setMinimumContentsLength(10)
        self.raster_scan_dir_combo.addItem("单向高精度 (消波浪/零回差 · 推荐)", False)
        self.raster_scan_dir_combo.addItem("双向扫描 (更快)", True)
        self.raster_scan_dir_combo.currentIndexChanged.connect(self._on_raster_param_changed)
        rform.addRow("扫描方向:", self.raster_scan_dir_combo)

        self.raster_ghost_hint = QLabel(
            "提示：当前为「双向扫描」且回差为 0.00 mm。若实机出现重影，请先点击顶部「双向对齐标尺」"
            "标定基准相位延迟 RLAG，精细图优先用「单向高精度」。"
        )
        self.raster_ghost_hint.setWordWrap(True)
        self.raster_ghost_hint.setStyleSheet(
            "background:#451a03; color:#fde68a; border:1px solid #d97706; border-radius:5px; padding:5px 8px; font-size:11px;"
        )
        self.raster_ghost_hint.setVisible(False)
        rform.addRow(self.raster_ghost_hint)
        rlay.addLayout(rform)

        # 位图裁剪精调（直接归属位图对象参数页）
        crop_row = QGridLayout()
        crop_row.setSpacing(4)
        self.crop_l_spin = QSpinBox(); self.crop_l_spin.setRange(0, 95); self.crop_l_spin.setPrefix("左 "); self.crop_l_spin.setSuffix("%")
        self.crop_t_spin = QSpinBox(); self.crop_t_spin.setRange(0, 95); self.crop_t_spin.setPrefix("上 "); self.crop_t_spin.setSuffix("%")
        self.crop_r_spin = QSpinBox(); self.crop_r_spin.setRange(5, 100); self.crop_r_spin.setValue(100); self.crop_r_spin.setPrefix("右 "); self.crop_r_spin.setSuffix("%")
        self.crop_b_spin = QSpinBox(); self.crop_b_spin.setRange(5, 100); self.crop_b_spin.setValue(100); self.crop_b_spin.setPrefix("下 "); self.crop_b_spin.setSuffix("%")
        for sp in (self.crop_l_spin, self.crop_t_spin, self.crop_r_spin, self.crop_b_spin):
            sp.setMinimumWidth(0)
            sp.valueChanged.connect(self._on_crop_spin_changed)
        crop_row.addWidget(self.crop_l_spin, 0, 0)
        crop_row.addWidget(self.crop_t_spin, 0, 1)
        crop_row.addWidget(self.crop_r_spin, 0, 2)
        crop_row.addWidget(self.crop_b_spin, 0, 3)
        rlay.addLayout(crop_row)

        self.res_info_lbl = QLabel("原图分辨率：—")
        self.res_info_lbl.setWordWrap(True)
        self.res_info_lbl.setStyleSheet("color:#94a3b8; font-size:11px;")
        rlay.addWidget(self.res_info_lbl)
        rlay.addStretch()
        self.obj_param_stack.addWidget(self.obj_page_raster)  # index 2

        # ---- 页 3：矢量 / 手绘 / 排线对象专属工艺与参数页 ----
        self.obj_page_vector = QWidget()
        vlay = QVBoxLayout(self.obj_page_vector)
        vlay.setContentsMargins(0, 0, 0, 0)
        vlay.setSpacing(6)

        self.vec_group_bar = QFrame()
        self.vec_group_bar.setStyleSheet(
            "QFrame { background:#2e1065; border:1px solid #7c3aed; border-radius:6px; padding:2px 6px; }"
        )
        vgb_lay = QHBoxLayout(self.vec_group_bar)
        vgb_lay.setContentsMargins(4, 2, 4, 2)
        vgb_lay.setSpacing(6)
        self.vec_group_bar_lbl = QLabel("所属组合")
        self.vec_group_bar_lbl.setStyleSheet("color:#ddd6fe; font-size:11px; border:none; background:transparent;")
        self.vec_back_grp_btn = QPushButton("查看组合")
        self.vec_back_grp_btn.setProperty("groupBtn", True)
        self.vec_back_grp_btn.setMinimumWidth(0)
        self.vec_back_grp_btn.clicked.connect(self._on_back_to_parent_group)
        vgb_lay.addWidget(self.vec_group_bar_lbl, 1)
        vgb_lay.addWidget(self.vec_back_grp_btn)
        self.vec_group_bar.setVisible(False)
        vlay.addWidget(self.vec_group_bar)

        proc_grid = QGridLayout()
        proc_grid.setSpacing(4)
        self.obj_proc_engrave_btn = QPushButton("线条雕刻")
        self.obj_proc_engrave_btn.setCheckable(True)
        self.obj_proc_engrave_btn.setProperty("procBtn", "engrave")
        self.obj_proc_engrave_btn.setToolTip("将当前对象设为「线条雕刻」工艺（优先于切割执行）")
        self.obj_proc_engrave_btn.clicked.connect(lambda: self._apply_selected_vector_process("vector_engrave"))

        self.obj_proc_fill_btn = QPushButton("填充深雕")
        self.obj_proc_fill_btn.setCheckable(True)
        self.obj_proc_fill_btn.setProperty("procBtn", "fill")
        self.obj_proc_fill_btn.setToolTip("将当前对象设为「填充深雕」工艺")
        self.obj_proc_fill_btn.clicked.connect(lambda: self._apply_selected_vector_process("fill_engrave"))

        self.obj_proc_halfcut_btn = QPushButton("折痕半切")
        self.obj_proc_halfcut_btn.setCheckable(True)
        self.obj_proc_halfcut_btn.setProperty("procBtn", "halfcut")
        self.obj_proc_halfcut_btn.setToolTip("将当前对象设为「折痕半切」工艺")
        self.obj_proc_halfcut_btn.clicked.connect(lambda: self._apply_selected_vector_process("score_halfcut"))

        self.obj_proc_cut_btn = QPushButton("贯穿切割")
        self.obj_proc_cut_btn.setCheckable(True)
        self.obj_proc_cut_btn.setProperty("procBtn", "cut")
        self.obj_proc_cut_btn.setToolTip("将当前对象设为「贯穿切割」（自动内孔优先、最后切断外框）")
        self.obj_proc_cut_btn.clicked.connect(lambda: self._apply_selected_vector_process("through_cut"))

        for col_i, b in enumerate(
            (
                self.obj_proc_engrave_btn,
                self.obj_proc_fill_btn,
                self.obj_proc_halfcut_btn,
                self.obj_proc_cut_btn,
            )
        ):
            b.setMinimumWidth(0)
            proc_grid.addWidget(b, col_i // 2, col_i % 2)
        vlay.addLayout(proc_grid)

        # 矢量对象独立打印参数（始终直接可编辑，改即生效！）
        self.obj_custom_grid_w = QWidget()
        cg = QGridLayout(self.obj_custom_grid_w)
        cg.setContentsMargins(0, 0, 0, 0)
        cg.setSpacing(4)
        self.obj_pwr_spin = QSpinBox(); self.obj_pwr_spin.setRange(0, 1000); self.obj_pwr_spin.setPrefix("功率 "); self.obj_pwr_spin.setSuffix(" ‰")
        self.obj_min_pwr_spin = QSpinBox(); self.obj_min_pwr_spin.setRange(0, 1000); self.obj_min_pwr_spin.setPrefix("底限 "); self.obj_min_pwr_spin.setSuffix(" ‰")
        self.obj_min_pwr_spin.setToolTip("拐角动态调光底限功率（默认 0‰ 启用恒定线能量密度）")
        self.obj_spd_spin = QDoubleSpinBox(); self.obj_spd_spin.setRange(0.5, 100.0); self.obj_spd_spin.setSingleStep(0.5); self.obj_spd_spin.setDecimals(1); self.obj_spd_spin.setPrefix("速度 "); self.obj_spd_spin.setSuffix("mm/s")
        self.obj_spd_spin.setToolTip("矢量切割/雕刻速度（最低 0.5 mm/s，对应实机最低 1 RPM ≈ 0.67 mm/s）")
        self.obj_passes_spin = QSpinBox(); self.obj_passes_spin.setRange(1, 50); self.obj_passes_spin.setPrefix("遍数 ")
        self.obj_passes_spin.setToolTip("多遍重复切割遍数（最高 50 遍）")
        self.obj_zstep_spin = QDoubleSpinBox(); self.obj_zstep_spin.setRange(0.0, 10.0); self.obj_zstep_spin.setSingleStep(0.5); self.obj_zstep_spin.setPrefix("下沉 "); self.obj_zstep_spin.setSuffix("mm")
        self.obj_reset_mat_btn = QPushButton("套用料板推荐")
        self.obj_reset_mat_btn.setToolTip("按当前所选料板档案重置本对象的功率、速度、遍数与下沉")
        self.obj_reset_mat_btn.clicked.connect(self._reset_selected_vector_to_material)

        for ctl in (
            self.obj_pwr_spin,
            self.obj_min_pwr_spin,
            self.obj_spd_spin,
            self.obj_passes_spin,
            self.obj_zstep_spin,
            self.obj_reset_mat_btn,
        ):
            ctl.setMinimumWidth(0)
        for sp in (self.obj_pwr_spin, self.obj_min_pwr_spin, self.obj_spd_spin, self.obj_passes_spin, self.obj_zstep_spin):
            sp.valueChanged.connect(self._on_obj_custom_param_changed)
        cg.addWidget(self.obj_pwr_spin, 0, 0)
        cg.addWidget(self.obj_min_pwr_spin, 0, 1)
        cg.addWidget(self.obj_spd_spin, 1, 0)
        cg.addWidget(self.obj_passes_spin, 1, 1)
        cg.addWidget(self.obj_zstep_spin, 2, 0)
        cg.addWidget(self.obj_reset_mat_btn, 2, 1)
        vlay.addWidget(self.obj_custom_grid_w)

        self.obj_custom_proc_chk = QCheckBox("锁定自定义参数（切换料板时不重置）")
        self.obj_custom_proc_chk.setToolTip("修改上方任意参数将自动勾选；取消勾选将恢复跟随当前料板推荐值")
        self.obj_custom_proc_chk.toggled.connect(self._on_obj_custom_proc_toggled)
        vlay.addWidget(self.obj_custom_proc_chk)

        geom_row = QHBoxLayout()
        geom_row.setSpacing(4)
        self.obj_close_path_btn = QPushButton("闭合")
        self.obj_close_path_btn.setMinimumWidth(0)
        self.obj_close_path_btn.setToolTip("将手绘或折线首尾闭合，便于作为封闭轮廓切割")
        self.obj_close_path_btn.clicked.connect(lambda: self._on_set_selected_closed(True))
        self.obj_open_path_btn = QPushButton("断开")
        self.obj_open_path_btn.setMinimumWidth(0)
        self.obj_open_path_btn.setToolTip("断开选中闭合路径")
        self.obj_open_path_btn.clicked.connect(lambda: self._on_set_selected_closed(False))
        self.obj_split_strokes_btn = QPushButton("拆笔画")
        self.obj_split_strokes_btn.setMinimumWidth(0)
        self.obj_split_strokes_btn.setToolTip("将合笔手绘草图拆分为多条可单独移动/设置工艺的独立笔画")
        self.obj_split_strokes_btn.clicked.connect(self._on_split_selected_strokes)
        self.obj_radius_spin = QDoubleSpinBox()
        self.obj_radius_spin.setMinimumWidth(0)
        self.obj_radius_spin.setRange(0.0, 50.0)
        self.obj_radius_spin.setSingleStep(1.0)
        self.obj_radius_spin.setDecimals(1)
        self.obj_radius_spin.setPrefix("R ")
        self.obj_radius_spin.setSuffix("mm")
        self.obj_radius_spin.setToolTip("实时修改选中矩形/圆角矩形的圆角半径")
        self.obj_radius_spin.valueChanged.connect(self._on_selected_radius_changed)
        for ctl in (self.obj_close_path_btn, self.obj_open_path_btn, self.obj_split_strokes_btn, self.obj_radius_spin):
            geom_row.addWidget(ctl, 1)
        vlay.addLayout(geom_row)

        self.obj_proc_summary_lbl = QLabel("")
        self.obj_proc_summary_lbl.setWordWrap(True)
        self.obj_proc_summary_lbl.setStyleSheet("color:#94a3b8; font-size:11px;")
        vlay.addWidget(self.obj_proc_summary_lbl)
        vlay.addStretch()
        self.obj_param_stack.addWidget(self.obj_page_vector)  # index 3

        # ---- 页 4：双向对齐标尺专属参数页 ----
        self.obj_page_preset = QWidget()
        play = QFormLayout(self.obj_page_preset)
        play.setContentsMargins(0, 0, 0, 0)
        play.setSpacing(5)
        self.preset_pwr_spin = QSpinBox(); self.preset_pwr_spin.setRange(60, 1000); self.preset_pwr_spin.setValue(300); self.preset_pwr_spin.setSuffix(" ‰")
        self.preset_spd_spin = QDoubleSpinBox(); self.preset_spd_spin.setRange(10.0, 100.0); self.preset_spd_spin.setSingleStep(5.0); self.preset_spd_spin.setValue(40.0); self.preset_spd_spin.setSuffix(" mm/s")
        self.preset_overscan_spin = QDoubleSpinBox(); self.preset_overscan_spin.setRange(1.0, 15.0); self.preset_overscan_spin.setSingleStep(0.5); self.preset_overscan_spin.setValue(6.0); self.preset_overscan_spin.setSuffix(" mm")
        self.preset_axis_combo = QComboBox()
        self.preset_axis_combo.addItem("沿 X 轴横向校准", "x")
        self.preset_axis_combo.addItem("沿 Y 轴纵向校准", "y")
        self.preset_axis_combo.addItem("沿 45° 单电机斜扫校准", "d45")
        self.preset_axis_combo.addItem("沿 135° 单电机斜扫校准", "d135")
        self.preset_pwr_spin.valueChanged.connect(self._on_preset_param_changed)
        self.preset_spd_spin.valueChanged.connect(self._on_preset_param_changed)
        self.preset_overscan_spin.valueChanged.connect(self._on_preset_param_changed)
        self.preset_axis_combo.currentIndexChanged.connect(self._on_preset_axis_changed)
        play.addRow("标尺功率:", self.preset_pwr_spin)
        play.addRow("扫描速度:", self.preset_spd_spin)
        play.addRow("加减速过冲:", self.preset_overscan_spin)
        play.addRow("校准轴向:", self.preset_axis_combo)
        preset_tip = QLabel("提示：标尺锁定 1:1 比例、单遍雕刻且强制 0 mm 回差，支持拖动至安全区内任意位置。")
        preset_tip.setWordWrap(True)
        preset_tip.setStyleSheet("color:#94a3b8; font-size:11px;")
        play.addRow(preset_tip)
        self.obj_param_stack.addWidget(self.obj_page_preset)  # index 4

        lay.addWidget(self.obj_param_box)
        lay.addStretch()

        scroll.setWidget(w)
        outer_lay.addWidget(scroll, 1)

        # 底部常驻区：本次延时摄影开关（默认关闭） + 下发与导出按钮（越界时强制禁用）
        foot = QWidget()
        flay = QVBoxLayout(foot)
        flay.setContentsMargins(6, 4, 6, 4)
        flay.setSpacing(5)

        foot_sep = QFrame()
        foot_sep.setFrameShape(QFrame.HLine)
        foot_sep.setStyleSheet("color:#334155;")
        flay.addWidget(foot_sep)

        tl_row = QHBoxLayout()
        tl_row.setSpacing(6)
        self.timelapse_chk = QCheckBox("开启本次延时摄影（默认关闭）")
        self.timelapse_chk.setChecked(False)
        self.timelapse_iv_combo = QComboBox()
        self.timelapse_iv_combo.setMinimumWidth(0)
        for sec in (5, 15, 30, 60):
            self.timelapse_iv_combo.addItem(f"每 {sec} 秒", sec)
        self.timelapse_iv_combo.setEnabled(False)
        self.timelapse_chk.toggled.connect(self.timelapse_iv_combo.setEnabled)
        tl_row.addWidget(self.timelapse_chk, 1)
        tl_row.addWidget(self.timelapse_iv_combo)
        flay.addLayout(tl_row)

        self.export_btn = QPushButton("导出本地 .mtjob 切片包")
        self.export_btn.clicked.connect(self._export_local_mtjob)
        self.queue_only_btn = QPushButton("仅加入 RDK 队列")
        self.queue_only_btn.clicked.connect(lambda: self._send_to_rdk(auto_start=False))
        self.auto_print_btn = QPushButton("发送并自动打印")
        self.auto_print_btn.setObjectName("primary")
        self.auto_print_btn.setMinimumHeight(40)
        self.auto_print_btn.clicked.connect(lambda: self._send_to_rdk(auto_start=True))

        self.export_btn.setEnabled(False)
        self.queue_only_btn.setEnabled(False)
        self.auto_print_btn.setEnabled(False)

        flay.addWidget(self.export_btn)
        btn_row = QHBoxLayout()
        btn_row.addWidget(self.queue_only_btn, 1)
        btn_row.addWidget(self.auto_print_btn, 2)
        flay.addLayout(btn_row)
        outer_lay.addWidget(foot)
        return outer_w

    # ======================== 右侧队列与历史监控页 ========================

    def _build_queue_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(8)

        self.active_lbl = QLabel("当前无活动打印任务")
        self.active_prog = QProgressBar()
        self.active_prog.setRange(0, 100)
        lay.addWidget(self.active_lbl)
        lay.addWidget(self.active_prog)

        ctl_row = QHBoxLayout()
        self.pause_btn = QPushButton("暂停")
        self.resume_btn = QPushButton("继续")
        self.abort_btn = QPushButton("终止")
        self.pause_btn.clicked.connect(lambda: self._active_action("pause"))
        self.resume_btn.clicked.connect(lambda: self._active_action("resume"))
        self.abort_btn.clicked.connect(lambda: self._active_action("abort"))
        for b in (self.pause_btn, self.resume_btn, self.abort_btn):
            ctl_row.addWidget(b)
        lay.addLayout(ctl_row)

        self.queue_list = QListWidget()
        lay.addWidget(self.queue_list, 1)

        q_ops = QHBoxLayout()
        self.start_q_btn = QPushButton("启动选中")
        self.requeue_btn = QPushButton("历史复打")
        self.dl_tl_btn = QPushButton("下载延时 MP4")
        self.start_q_btn.clicked.connect(lambda: self._selected_job_action("start"))
        self.requeue_btn.clicked.connect(lambda: self._selected_job_action("requeue"))
        self.dl_tl_btn.clicked.connect(self._download_selected_timelapse)
        for b in (self.start_q_btn, self.requeue_btn, self.dl_tl_btn):
            q_ops.addWidget(b)
        lay.addLayout(q_ops)
        return w

    # ======================== 材料基准、组合树、变换与分对象参数联动 ========================

    def _set_status_msg(self, msg: str) -> None:
        self.footer_lbl.setText(msg)

    def _effective_vector_params(self, obj: CanvasObject) -> dict:
        """解析单个矢量对象的当前生效工艺参数（与导出 `.mtjob` 100% 严格一致，无隐式倍率或材料截断）。"""
        mat = self.mat_combo.currentText()
        ctype = obj.process_type or (obj.raw_paths[0].content_type if obj.raw_paths else "vector_engrave")
        if ctype not in CONTENT_TYPES or ctype == "raster_engrave":
            ctype = "vector_engrave"

        if obj.custom_process:
            proc = resolve_process(
                mat,
                ctype,
                power_override=obj.power_permille,
                speed_override=obj.speed_mm_s,
                min_power_override=obj.min_power_permille,
                passes_override=obj.passes,
                z_step_override=obj.z_step_mm,
            )
            eff_pwr = proc.power_permille
        else:
            proc = resolve_process(mat, ctype)
            ps = max(0.1, min(1.0, float(obj.power_scale)))
            eff_pwr = proc.power_permille if abs(ps - 1.0) < 1e-3 else max(1, int(round(proc.power_permille * ps)))

        return {
            "content_type": ctype,
            "power": max(0, min(1000, int(eff_pwr))),
            "min_power": min(eff_pwr, proc.min_power_permille),
            "speed": proc.speed_mm_s,
            "passes": proc.passes,
            "z_step": proc.z_step_mm,
        }

    def _effective_raster_power(self, obj: CanvasObject) -> int:
        return max(0, min(1000, int(obj.raster_params.power_permille)))

    def _format_object_node_text(self, obj: CanvasObject) -> str:
        ew, eh = obj.effective_size_mm()
        if obj.kind == "raster":
            rp = obj.raster_params
            eff_p = self._effective_raster_power(obj)
            mode_short = {
                "grayscale_256": "256灰",
                "grayscale_16": "16灰",
                "blue_noise": "蓝噪声",
                "ostromoukhov": "FM",
                "jarvis": "Jarvis",
                "stucki": "Stucki",
                "floyd_steinberg": "FS",
                "atkinson": "Atkinson",
                "am_euclidean": "45°AM",
                "am_ellipse": "椭圆AM",
                "am_diamond": "菱形AM",
                "am_line": "线网AM",
                "threshold": "二值",
            }.get(rp.dither_mode, rp.dither_mode)
            isl = "·孤岛" if rp.island_mode else ""
            return f"[光栅] {obj.name} · {eff_p}‰·{rp.speed_mm_s:g}mm/s ({mode_short}{isl})"
        if obj.kind == "preset_raster":
            rp = obj.raster_params
            return f"[标尺] {obj.name} · {rp.power_permille}‰·{rp.speed_mm_s:g}mm/s"
        ep = self._effective_vector_params(obj)
        proc_tag = PROCESS_SHORT_TAGS.get(ep["content_type"], "矢量")
        if obj.shape_kind in ("sketch", "freehand"):
            prefix = f"[{proc_tag}·手绘]"
        elif obj.shape_kind:
            prefix = f"[{proc_tag}·{SHAPE_LABELS.get(obj.shape_kind, '图形')}]"
        else:
            prefix = f"[{proc_tag}]"
        pass_txt = f"·{ep['passes']}遍" if ep["passes"] > 1 else ""
        return f"{prefix} {obj.name} · {ep['power']}‰·{ep['speed']:g}mm/s{pass_txt} ({ew:.0f}×{eh:.0f})"

    def _on_material_changed(self) -> None:
        mat = self.mat_combo.currentText()
        self.canvas.set_default_material(mat)
        p_ras = resolve_process(mat, "raster_engrave")
        p_vec = resolve_process(mat, "vector_engrave")
        p_cut = resolve_process(mat, "through_cut")
        self.mat_ref_lbl.setText(
            f"建议功率：光栅 {p_ras.power_permille}‰·{p_ras.speed_mm_s:g} ｜ "
            f"线雕 {p_vec.power_permille}‰·{p_vec.speed_mm_s:g} ｜ "
            f"切割 {p_cut.power_permille}‰·{p_cut.speed_mm_s:g}·{p_cut.passes}遍 (mm/s)"
        )
        self.thick_spin.setValue(p_vec.thickness_mm)
        self._refresh_z_focus_preview()

        # 仅更新未自定义锁定的位图对象至新料板建议值；已由用户手动设定的对象功率完整保留、绝不截断
        for obj in self.canvas.objects:
            if obj.kind == "raster" and not obj.raster_params.custom_power_speed:
                obj.raster_params.power_permille = p_ras.power_permille
                obj.raster_params.speed_mm_s = p_ras.speed_mm_s

        self._refresh_object_list()

    def _apply_material_defaults(self) -> None:
        """兼容入口：刷新料板建议基准。"""
        self._on_material_changed()

    def _apply_material_to_all_objects(self) -> None:
        if not self.canvas.objects:
            self._set_status_msg("当前画布暂无对象")
            return
        mat = self.mat_combo.currentText()
        p_ras = resolve_process(mat, "raster_engrave")
        self.canvas._push_undo_snapshot()
        for obj in self.canvas.objects:
            if obj.kind == "raster":
                obj.raster_params.power_permille = p_ras.power_permille
                obj.raster_params.speed_mm_s = p_ras.speed_mm_s
                obj.raster_params.custom_power_speed = False
            elif obj.kind == "vector":
                obj.custom_process = False
                obj.power_permille = None
                obj.speed_mm_s = None
                obj.min_power_permille = None
                obj.passes = None
                obj.z_step_mm = None
        self._refresh_object_list()
        self._set_status_msg(f"已将画布全部 {len(self.canvas.objects)} 个对象套用「{mat}」建议参数")

    def _apply_material_to_active_group(self) -> None:
        gid = self.canvas.get_active_group_id()
        if not gid:
            return
        members = self.canvas.get_group_members(gid)
        if not members:
            return
        mat = self.mat_combo.currentText()
        p_ras = resolve_process(mat, "raster_engrave")
        self.canvas._push_undo_snapshot()
        for obj in members:
            if obj.kind == "raster":
                obj.raster_params.power_permille = p_ras.power_permille
                obj.raster_params.speed_mm_s = p_ras.speed_mm_s
                obj.raster_params.custom_power_speed = False
            elif obj.kind == "vector":
                obj.custom_process = False
                obj.power_permille = None
                obj.speed_mm_s = None
                obj.min_power_permille = None
                obj.passes = None
                obj.z_step_mm = None
        self._refresh_object_list()
        self._set_status_msg(f"已将组合「{members[0].group_name or '组合'}」全部子层重置为「{mat}」推荐参数")

    def _refresh_object_list(self) -> None:
        self.object_tree.blockSignals(True)
        self.object_tree.clear()

        sel = self.canvas.selected_object()
        sel_gid = self.canvas.selected_group_id
        seen_groups: set[str] = set()
        target_item: QTreeWidgetItem | None = None
        grp_count = 0

        for obj in self.canvas.objects:
            if obj.group_id and len(self.canvas.get_group_members(obj.group_id)) >= 2:
                gid = obj.group_id
                if gid in seen_groups:
                    continue
                seen_groups.add(gid)
                grp_count += 1
                members = self.canvas.get_group_members(gid)
                gb = self.canvas.group_bounds_mm(gid) or obj.bounds_mm()
                gw = max(1.0, gb[2] - gb[0])
                gh = max(1.0, gb[3] - gb[1])
                gname = members[0].group_name or "组合"
                g_item = QTreeWidgetItem([f"[组合·{len(members)}层] {gname} ({gw:.1f}×{gh:.1f}mm)"])
                g_item.setData(0, Qt.UserRole, ("group", gid))
                f = g_item.font(0)
                f.setBold(True)
                g_item.setFont(0, f)
                g_item.setForeground(0, QColor("#c4b5fd"))
                self.object_tree.addTopLevelItem(g_item)
                g_item.setExpanded(True)
                if sel_gid == gid:
                    target_item = g_item

                for m in members:
                    c_item = QTreeWidgetItem([self._format_object_node_text(m)])
                    c_item.setData(0, Qt.UserRole, ("obj", m.obj_id))
                    g_item.addChild(c_item)
                    if sel_gid is None and sel is not None and m.obj_id == sel.obj_id:
                        target_item = c_item
            else:
                it = QTreeWidgetItem([self._format_object_node_text(obj)])
                it.setData(0, Qt.UserRole, ("obj", obj.obj_id))
                self.object_tree.addTopLevelItem(it)
                if sel_gid is None and sel is not None and obj.obj_id == sel.obj_id:
                    target_item = it

        if target_item is not None:
            self.object_tree.setCurrentItem(target_item)
            target_item.setSelected(True)
        self.object_tree.blockSignals(False)

        n_obj = len(self.canvas.objects)
        self.obj_count_lbl.setText(f"{n_obj} 对象" + (f" · {grp_count} 组" if grp_count else ""))
        self._update_group_action_buttons()
        self._sync_selected_controls(sel)

    def _update_group_action_buttons(self) -> None:
        non_preset = [o for o in self.canvas.objects if o.kind != "preset_raster"]
        self.obj_group_btn.setEnabled(len(non_preset) >= 2)
        self.obj_ungroup_btn.setEnabled(self.canvas.get_active_group_id() is not None)
        has_sel = self.canvas.selected_object() is not None
        self.obj_dup_btn.setEnabled(has_sel and self.canvas.selected_object().kind != "preset_raster")
        self.obj_del_btn.setEnabled(has_sel)
        self.obj_up_btn.setEnabled(has_sel and len(self.canvas.objects) >= 2)
        self.obj_dn_btn.setEnabled(has_sel and len(self.canvas.objects) >= 2)
        self.obj_clr_btn.setEnabled(bool(self.canvas.objects))

    def _collect_tree_selected_obj_ids(self) -> list[str]:
        ids: list[str] = []
        seen: set[str] = set()
        for it in self.object_tree.selectedItems():
            payload = it.data(0, Qt.UserRole)
            if not isinstance(payload, tuple) or len(payload) != 2:
                continue
            kind, ident = payload
            if kind == "group":
                for m in self.canvas.get_group_members(ident):
                    if m.obj_id not in seen:
                        seen.add(m.obj_id)
                        ids.append(m.obj_id)
            elif kind == "obj":
                if ident not in seen:
                    seen.add(ident)
                    ids.append(ident)
        return ids

    def _on_object_tree_selection_changed(self) -> None:
        items = self.object_tree.selectedItems()
        self._update_group_action_buttons()
        if not items:
            return
        # 多选时保留多选状态供用户点击「组合」，仅聚焦最后一项到画布
        last = items[-1]
        payload = last.data(0, Qt.UserRole)
        if not isinstance(payload, tuple) or len(payload) != 2:
            return
        kind, ident = payload
        if len(items) == 1:
            if kind == "group":
                self.canvas.select_group(ident)
            elif kind == "obj":
                self.canvas.select_object(ident)

    def _on_group_clicked(self) -> None:
        selected_ids = self._collect_tree_selected_obj_ids()
        # 若树中直接多选了 >= 2 个非标尺对象，直接组合
        valid_sel = [
            oid for oid in selected_ids
            if (o := self.canvas.get_object(oid)) is not None and o.kind != "preset_raster"
        ]
        # 仅当选中对象尚未全属于同一个组时直接合并
        gids_in_sel = {self.canvas.get_object(oid).group_id for oid in valid_sel if self.canvas.get_object(oid)}
        already_same_group = len(gids_in_sel) == 1 and next(iter(gids_in_sel)) is not None
        if len(valid_sel) >= 2 and not already_same_group:
            gid = self.canvas.group_objects(valid_sel, select_group=True)
            if gid:
                members = self.canvas.get_group_members(gid)
                self._set_status_msg(
                    f"已将 {len(members)} 个对象组合为「{members[0].group_name}」（拖动整体联动，点击子层可单独调参）"
                )
            return

        # 单选或平板触屏下：弹出简洁的复选组合对话框
        candidates = [o for o in self.canvas.objects if o.kind != "preset_raster"]
        if len(candidates) < 2:
            self._set_status_msg("画布上至少需要 2 个对象才能组合")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("组合画布对象")
        dlg.setMinimumWidth(340)
        dlay = QVBoxLayout(dlg)
        dlay.addWidget(QLabel("勾选要组合为一个整体的对象（不同打印方式可自由组合，参数仍可分对象单独设置）："))

        name_edit = QLineEdit()
        cur_sel = self.canvas.selected_object()
        default_gname = self.canvas._clean_group_base_name(cur_sel.name if cur_sel else candidates[0].name)
        name_edit.setText(default_gname)
        name_edit.setPlaceholderText("输入组合名称")
        dlay.addWidget(name_edit)

        chk_list = QListWidget()
        chk_list.setMaximumHeight(220)
        cur_id = cur_sel.obj_id if cur_sel is not None else None
        for o in candidates:
            it = QListWidgetItem(self._format_object_node_text(o))
            it.setData(Qt.UserRole, o.obj_id)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            checked = (o.obj_id == cur_id) or (len(candidates) == 2)
            it.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            chk_list.addItem(it)
        dlay.addWidget(chk_list)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Ok).setText("确认组合")
        btns.button(QDialogButtonBox.Cancel).setText("取消")
        btns.accepted.connect(dlg.accept)
        btns.rejected.connect(dlg.reject)
        dlay.addWidget(btns)

        if dlg.exec() == QDialog.Accepted:
            chosen = [
                chk_list.item(i).data(Qt.UserRole)
                for i in range(chk_list.count())
                if chk_list.item(i).checkState() == Qt.Checked
            ]
            if len(chosen) < 2:
                self._set_status_msg("请至少勾选 2 个对象进行组合")
                return
            gid = self.canvas.group_objects(chosen, name=name_edit.text().strip() or None, select_group=True)
            if gid:
                members = self.canvas.get_group_members(gid)
                self._set_status_msg(
                    f"已将 {len(members)} 个对象组合为「{members[0].group_name}」（拖动整体联动，点击子层可单独调参）"
                )

    def _on_ungroup_clicked(self) -> None:
        gid = self.canvas.get_active_group_id()
        if not gid:
            return
        members = self.canvas.get_group_members(gid)
        gname = members[0].group_name if members else "组合"
        if self.canvas.ungroup_objects(gid):
            self._set_status_msg(f"已解散组合「{gname}」，{len(members)} 个对象已恢复独立移动")

    def _on_rename_active_group(self) -> None:
        gid = self.canvas.get_active_group_id()
        if not gid:
            return
        new_name = self.grp_name_edit.text().strip()
        if new_name and self.canvas.rename_group(gid, new_name):
            self._set_status_msg(f"组合已重命名为「{new_name}」")

    def _on_back_to_parent_group(self) -> None:
        gid = self.canvas.get_active_group_id()
        if gid:
            self.canvas.select_group(gid)

    def _on_canvas_selection_changed(self, obj: CanvasObject | None) -> None:
        self._refresh_object_list()
        self._sync_selected_controls(obj)

    def _sync_group_overview_page(self, gid: str) -> None:
        members = self.canvas.get_group_members(gid)
        if len(members) < 2:
            self.obj_param_stack.setCurrentIndex(0)
            return
        gname = members[0].group_name or "组合"
        self.obj_param_box.setTitle(f"组合整体：{gname}（{len(members)} 层 · 拖动联动）")
        self.grp_name_edit.setText(gname)

        # 清空旧成员卡片行并重新渲染
        for w in self._group_row_widgets:
            self.grp_members_lay.removeWidget(w)
            w.setParent(None)
            w.deleteLater()
        self._group_row_widgets.clear()

        for m in members:
            row_f = QFrame()
            row_f.setStyleSheet(
                "QFrame { background:#1e293b; border:1px solid #334155; border-radius:6px; }"
            )
            rl = QHBoxLayout(row_f)
            rl.setContentsMargins(7, 4, 5, 4)
            rl.setSpacing(6)
            lbl = QLabel(self._format_object_node_text(m))
            lbl.setWordWrap(True)
            lbl.setStyleSheet("color:#e2e8f0; font-size:11px; border:none; background:transparent;")
            btn = QPushButton("调参 →")
            btn.setMinimumWidth(0)
            btn.setFixedWidth(60)
            btn.setToolTip(f"单独编辑「{m.name}」的打印参数（拖动仍整组同步）")
            btn.clicked.connect(lambda _chk=False, oid=m.obj_id: self.canvas.select_object(oid))
            rl.addWidget(lbl, 1)
            rl.addWidget(btn)
            self.grp_members_lay.addWidget(row_f)
            self._group_row_widgets.append(row_f)

        self.obj_param_stack.setCurrentIndex(1)

    def _sync_raster_object_controls(self, sel: CanvasObject) -> None:
        self._syncing_obj_params = True
        try:
            rp = sel.raster_params
            in_grp = self.canvas.is_grouped(sel)
            self.ras_group_bar.setVisible(in_grp)
            if in_grp:
                gname = sel.group_name or "组合"
                self.ras_group_bar_lbl.setText(f"属于组合「{gname}」· 画布拖动整组联动")
                self.obj_param_box.setTitle(f"位图参数：{sel.name}（组：{gname}）")
            else:
                self.obj_param_box.setTitle(f"位图光栅参数：{sel.name}")

            self.raster_pwr_spin.setMaximum(1000)
            self.raster_pwr_spin.setValue(max(0, min(1000, int(rp.power_permille))))
            self.raster_spd_spin.setValue(float(rp.speed_mm_s))

            idx_m = self.raster_mode_combo.findData(rp.dither_mode)
            if idx_m >= 0:
                self.raster_mode_combo.setCurrentIndex(idx_m)
            self.gamma_spin.setValue(float(rp.gamma))
            self.dot_gain_spin.setValue(int(rp.dot_gain_pct))
            self.sharpen_spin.setValue(float(rp.sharpen))
            self.threshold_spin.setValue(int(rp.threshold))
            self.fm_isotropic_chk.setChecked(bool(rp.fm_isotropic))
            self.am_lpi_spin.setValue(float(rp.am_lpi))
            self.am_angle_spin.setValue(float(rp.am_angle_deg))
            self.preserve_native_res_chk.setChecked(bool(rp.preserve_native_res))
            self.island_mode_chk.setChecked(bool(rp.island_mode))
            self.island_gap_spin.setValue(float(rp.island_gap_mm))
            self.island_gap_spin.setEnabled(bool(rp.island_mode))
            self.line_interval_spin.setValue(float(rp.line_interval_mm))
            self.overscan_spin.setValue(float(rp.overscan_mm))
            self.backlash_spin.setValue(float(rp.backlash_mm))

            idx_ax = self.raster_scan_axis_combo.findData(rp.scan_axis)
            if idx_ax >= 0:
                self.raster_scan_axis_combo.setCurrentIndex(idx_ax)
            idx_dir = self.raster_scan_dir_combo.findData(bool(rp.bidirectional))
            if idx_dir >= 0:
                self.raster_scan_dir_combo.setCurrentIndex(idx_dir)

            mode = str(rp.dither_mode or "grayscale_256").lower()
            self.threshold_row_w.setVisible(mode == "threshold")
            self.fm_isotropic_chk.setVisible(is_fm_mode(mode))
            self.am_row_w.setVisible(is_am_mode(mode))

            l, t, r, b = sel.crop_box
            self.crop_l_spin.setValue(int(round(l * 100)))
            self.crop_t_spin.setValue(int(round(t * 100)))
            self.crop_r_spin.setValue(int(round(r * 100)))
            self.crop_b_spin.setValue(int(round(b * 100)))
        finally:
            self._syncing_obj_params = False
        self.obj_param_stack.setCurrentIndex(2)
        self._update_raster_ghost_hint()
        self._update_res_info_label()

    def _sync_preset_object_controls(self, sel: CanvasObject) -> None:
        self._syncing_obj_params = True
        try:
            rp = sel.raster_params
            self.obj_param_box.setTitle(f"校准标尺参数：{sel.name}")
            self.preset_pwr_spin.setMaximum(1000)
            self.preset_pwr_spin.setValue(min(1000, max(60, int(rp.power_permille))))
            self.preset_spd_spin.setValue(float(rp.speed_mm_s))
            self.preset_overscan_spin.setValue(float(rp.overscan_mm))
            idx_ax = self.preset_axis_combo.findData(rp.scan_axis)
            if idx_ax >= 0:
                self.preset_axis_combo.setCurrentIndex(idx_ax)
        finally:
            self._syncing_obj_params = False
        self.obj_param_stack.setCurrentIndex(4)

    def _sync_selected_controls(self, sel: CanvasObject | None) -> None:
        self._syncing_transform = True
        is_raster_focus = sel is not None and sel.kind == "raster" and self.canvas.selected_group_id is None
        any_raster_in_focus = is_raster_focus or (
            self.canvas.selected_group_id is not None
            and any(m.kind == "raster" for m in self.canvas.get_group_members(self.canvas.selected_group_id))
        )
        for sp in (self.crop_l_spin, self.crop_t_spin, self.crop_r_spin, self.crop_b_spin):
            sp.setEnabled(is_raster_focus)
        self.crop_mode_btn.setEnabled(is_raster_focus)
        self.reset_crop_btn.setEnabled(is_raster_focus)
        self.vectorize_btn.setEnabled(any_raster_in_focus)
        self.cross_hatch_btn.setEnabled(any_raster_in_focus)
        self.hybrid_comic_btn.setEnabled(any_raster_in_focus)
        self.halftone_preview_btn.setEnabled(self.canvas.get_selected_raster_source() is not None)
        if not is_raster_focus and self.crop_mode_btn.isChecked():
            self.crop_mode_btn.setChecked(False)
            self.crop_mode_btn.setText("裁剪图片")

        if sel is not None:
            ab = self.canvas.active_selection_bounds_mm() or sel.bounds_mm()
            bx0, by0, bx1, by1 = ab
            self.x_spin.setValue(round(bx0, 2))
            self.y_spin.setValue(round(by0, 2))
            self.w_spin.setValue(round(max(1.0, bx1 - bx0), 2))
            self.h_spin.setValue(round(max(1.0, by1 - by0), 2))
            self.scale_spin.setValue(round(sel.scale_x, 2))
            self.rot_spin.setValue(round(sel.rotation_deg, 1))
            self.lock_aspect_chk.setChecked(bool(sel.lock_aspect))
        self._syncing_transform = False

        # 根据当前焦点类型切换右侧「对象打印参数」专属页面
        if sel is None:
            self.obj_param_box.setTitle("对象打印参数（分对象独立设置）")
            self.obj_param_stack.setCurrentIndex(0)
            return

        if self.canvas.selected_group_id and len(self.canvas.get_group_members(self.canvas.selected_group_id)) >= 2:
            self._sync_group_overview_page(self.canvas.selected_group_id)
        elif sel.kind == "raster":
            self._sync_raster_object_controls(sel)
        elif sel.kind == "preset_raster":
            self._sync_preset_object_controls(sel)
        else:
            self._sync_vector_process_controls(sel)

    # ======================== 交互式绘图工具与选中图形工艺联动 ========================

    def _select_draw_tool(self, mode: str) -> None:
        if mode != "select":
            if self.crop_mode_btn.isChecked():
                self.crop_mode_btn.setChecked(False)
                self.crop_mode_btn.setText("裁剪图片")
            if self.edit_fence_quick_btn.isChecked():
                self._apply_fence_edit_mode(False)
        self.canvas.set_tool_mode(mode)

    def _on_canvas_tool_changed(self, mode: str) -> None:
        btn = self.tool_buttons.get(mode)
        if btn is not None and not btn.isChecked():
            btn.blockSignals(True)
            btn.setChecked(True)
            btn.blockSignals(False)

        self.freehand_opt_w.setVisible(mode == "freehand")
        self.round_rect_opt_w.setVisible(mode == "round_rect")
        self.poly_reg_opt_w.setVisible(mode == "polygon_reg")
        self.polyline_opt_w.setVisible(mode == "polyline")

        hints = {
            "select": "左键拖图/拖组合同步移动 · 右键拖画布 · 双指缩放平移",
            "pan": "单指/左键拖动画布 · 双指捏合缩放",
            "line": "拖拽画线 · Shift 吸附 0°/45°/90°",
            "rect": "拖拽画矩形 · Shift 正方形",
            "round_rect": "拖拽画圆角矩形 · 可调圆角 R",
            "ellipse": "拖拽画圆/椭圆 · Shift 正圆",
            "triangle": "拖拽画三角形 · Shift 等宽等高",
            "polygon_reg": "拖拽画正多边形 · 可设 3~16 边",
            "star": "拖拽画五角星",
            "polyline": "依次点击加顶点 · 点起点闭合 · 双击结束",
            "freehand": "单指/笔手绘 · 抬笔自动平滑 · 双指缩放",
            "eraser": "点击或划过矢量笔画擦除 · 可撤销",
        }
        self.tool_hint_lbl.setText(hints.get(mode, ""))

    def _on_canvas_history_changed(self, can_undo: bool, can_redo: bool) -> None:
        self.undo_btn.setEnabled(bool(can_undo))
        self.redo_btn.setEnabled(bool(can_redo))

    def _on_undo(self) -> None:
        if self.canvas.undo():
            self._set_status_msg("已撤销上一步画布操作")

    def _on_redo(self) -> None:
        if self.canvas.redo():
            self._set_status_msg("已重做画布操作")

    def _on_draw_proc_changed(self) -> None:
        ctype = self.draw_proc_combo.currentData() or "vector_engrave"
        self.canvas.set_draw_content_type(str(ctype))

    def _on_freehand_opt_changed(self) -> None:
        self.canvas.set_freehand_options(
            smooth_level=self.fh_smooth_spin.value(),
            auto_close_mm=self.fh_close_spin.value(),
            merge_strokes=self.fh_merge_chk.isChecked(),
        )

    def _quick_insert_shape(self, shape_kind: str, w_mm: float, h_mm: float) -> None:
        obj = self.canvas.add_basic_shape(shape_kind, width_mm=w_mm, height_mm=h_mm)
        if obj is not None:
            self.canvas.set_tool_mode("select")
            self._set_status_msg(
                f"已插入「{obj.name}」({w_mm:g}×{h_mm:g} mm，用途：{PROCESS_SHORT_TAGS.get(obj.process_type or '', '线雕')})"
            )

    def _sync_vector_process_controls(self, sel: CanvasObject | None) -> None:
        if sel is None or sel.kind != "vector":
            return
        self._syncing_obj_params = True
        try:
            in_grp = self.canvas.is_grouped(sel)
            self.vec_group_bar.setVisible(in_grp)
            if in_grp:
                gname = sel.group_name or "组合"
                self.vec_group_bar_lbl.setText(f"属于组合「{gname}」· 画布拖动整组联动")
                self.obj_param_box.setTitle(f"矢量参数：{sel.name}（组：{gname}）")
            else:
                self.obj_param_box.setTitle(f"矢量工艺参数：{sel.name}")

            ptype = sel.process_type or "vector_engrave"
            self.obj_proc_engrave_btn.setChecked(ptype == "vector_engrave")
            self.obj_proc_fill_btn.setChecked(ptype == "fill_engrave")
            self.obj_proc_halfcut_btn.setChecked(ptype == "score_halfcut")
            self.obj_proc_cut_btn.setChecked(ptype == "through_cut")

            is_rect_like = sel.shape_kind in ("rect", "round_rect")
            self.obj_radius_spin.setEnabled(is_rect_like)
            if is_rect_like:
                self.obj_radius_spin.setValue(round(sel.corner_radius_mm, 1))
            self.obj_split_strokes_btn.setEnabled(len(sel.raw_paths) > 1)
            can_close_toggle = any(len(vp.points) >= 3 for vp in sel.raw_paths)
            self.obj_close_path_btn.setEnabled(can_close_toggle)
            self.obj_open_path_btn.setEnabled(can_close_toggle and any(vp.closed for vp in sel.raw_paths))

            ep = self._effective_vector_params(sel)
            self.obj_custom_proc_chk.setEnabled(True)
            self.obj_custom_proc_chk.setChecked(bool(sel.custom_process))
            self.obj_pwr_spin.setMaximum(1000)
            self.obj_pwr_spin.setValue(int(ep["power"]))
            self.obj_min_pwr_spin.setMaximum(1000)
            self.obj_min_pwr_spin.setValue(int(ep["min_power"]))
            self.obj_spd_spin.setValue(float(ep["speed"]))
            self.obj_passes_spin.setValue(int(ep["passes"]))
            self.obj_zstep_spin.setValue(float(ep["z_step"]))
        finally:
            self._syncing_obj_params = False
        self.obj_param_stack.setCurrentIndex(3)
        self._update_selected_vector_summary(sel)

    def _update_selected_vector_summary(self, sel: CanvasObject | None) -> None:
        if sel is None or sel.kind != "vector":
            self.obj_proc_summary_lbl.setText("")
            return
        mat = self.mat_combo.currentText()
        ep = self._effective_vector_params(sel)
        mode_tag = "独立设定" if sel.custom_process else f"{mat}建议"
        z_note = f"（下沉 {ep['z_step']:g}mm）" if ep["passes"] > 1 and ep["z_step"] > 0 else ""
        self.obj_proc_summary_lbl.setText(
            f"当前生效（{mode_tag}）：{CONTENT_TYPES[ep['content_type']]['label']} · "
            f"{ep['power']}‰ · {ep['speed']:g} mm/s · {ep['passes']}遍{z_note}"
        )

    def _apply_selected_vector_process(self, process_type: str) -> None:
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "vector":
            return
        mat = self.mat_combo.currentText()
        base = resolve_process(mat, process_type)
        kwargs: dict = {}
        if not sel.custom_process:
            kwargs.update(
                power_permille=None,
                speed_mm_s=None,
                min_power_permille=None,
                passes=None,
                z_step_mm=None,
            )
        else:
            # 切换工艺类型时若已自定义，把新工艺默认值填给未超出范围的合理初始并保持可立即微调
            kwargs.update(
                custom_process=False,
                power_permille=base.power_permille,
                speed_mm_s=base.speed_mm_s,
                min_power_permille=base.min_power_permille,
                passes=base.passes,
                z_step_mm=base.z_step_mm,
            )
        self.canvas.set_selected_process(process_type, **kwargs)
        label = CONTENT_TYPES[process_type]["label"] if process_type in CONTENT_TYPES else process_type
        self._set_status_msg(f"已将「{sel.name}」切换为：{label}（{base.power_permille}‰ · {base.speed_mm_s:g} mm/s）")

    def _reset_selected_vector_to_material(self) -> None:
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "vector":
            return
        ptype = sel.process_type or "vector_engrave"
        self.canvas._push_undo_snapshot()
        sel.custom_process = False
        sel.power_permille = None
        sel.speed_mm_s = None
        sel.min_power_permille = None
        sel.passes = None
        sel.z_step_mm = None
        self._refresh_object_list()
        self._set_status_msg(f"已将「{sel.name}」重置为「{self.mat_combo.currentText()}」推荐参数")

    def _on_obj_custom_proc_toggled(self, checked: bool) -> None:
        if self._syncing_obj_params:
            return
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "vector":
            return
        ptype = sel.process_type or "vector_engrave"
        if checked:
            self.canvas.set_selected_process(
                ptype,
                custom_process=True,
                power_permille=self.obj_pwr_spin.value(),
                min_power_permille=self.obj_min_pwr_spin.value(),
                speed_mm_s=self.obj_spd_spin.value(),
                passes=self.obj_passes_spin.value(),
                z_step_mm=self.obj_zstep_spin.value(),
                record_undo=False,
            )
        else:
            sel.custom_process = False
            sel.power_permille = None
            sel.speed_mm_s = None
            sel.min_power_permille = None
            sel.passes = None
            sel.z_step_mm = None
            self._refresh_object_list()

    def _on_obj_custom_param_changed(self) -> None:
        if self._syncing_obj_params:
            return
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "vector":
            return
        ptype = sel.process_type or "vector_engrave"
        self.canvas.set_selected_process(
            ptype,
            custom_process=True,
            power_permille=self.obj_pwr_spin.value(),
            min_power_permille=self.obj_min_pwr_spin.value(),
            speed_mm_s=self.obj_spd_spin.value(),
            passes=self.obj_passes_spin.value(),
            z_step_mm=self.obj_zstep_spin.value(),
            record_undo=False,
        )

    def _on_selected_radius_changed(self, val: float) -> None:
        if self._syncing_obj_params or self._syncing_transform:
            return
        self.canvas.set_selected_corner_radius(val)

    def _on_set_selected_closed(self, closed: bool) -> None:
        if self.canvas.set_selected_closed(closed):
            self._set_status_msg("已将选中路径闭合（可直接设为贯穿切割）" if closed else "已断开选中路径闭合")

    def _on_split_selected_strokes(self) -> None:
        created = self.canvas.split_selected_strokes()
        if created:
            self._set_status_msg(f"已将手绘草图拆分为 {len(created)} 条独立笔画对象")

    def _update_res_info_label(self) -> None:
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "raster":
            self.res_info_lbl.setText("原图分辨率：—")
            return
        rp = sel.raster_params
        src_w, src_h = sel.src_resolution_px()
        ew, eh = sel.effective_size_mm()
        axis = str(rp.scan_axis or "x").strip().lower()
        mode = str(rp.dither_mode or "grayscale_256").lower()
        step_mm = rp.line_interval_mm
        if axis in ("d45", "d135", "cross45"):
            max_diag_mm = min(ew, eh) * 1.41421356
            hw_min_pw = max(50, min(1000, int((max_diag_mm * 1000.0 + 2239.0) // 2240)))
            src_diag_mm = ((ew / max(1, src_w)) ** 2 * 0.5 + (eh / max(1, src_h)) ** 2 * 0.5) ** 0.5
            if is_fm_mode(mode) and rp.fm_isotropic:
                pw_um = max(hw_min_pw, min(1000, int(round(step_mm * 1000.0))))
            elif is_am_mode(mode) and rp.preserve_native_res:
                pw_um = hw_min_pw
            elif rp.preserve_native_res:
                pw_um = max(hw_min_pw, min(1000, int(round(min(step_mm, src_diag_mm) * 1000.0))))
            else:
                pw_um = max(hw_min_pw, min(1000, int(round(step_mm * 1000.0))))
            eff_px = max(2, min(2240, int((max_diag_mm * 1000.0) // max(50, pw_um))))
            dpi = int(round(25400.0 / pw_um))
            extra = " · 双遍交叉(每遍自动半功率)" if axis == "cross45" else " · 单电机斜扫"
            self.res_info_lbl.setText(
                f"裁剪后原图 {src_w}×{src_h}px -> 斜线最长 {eff_px}px（步距 {pw_um} µm ≈ {dpi} DPI{extra}）"
            )
            return
        scan_mm = eh if axis == "y" else ew
        src_scan = src_h if axis == "y" else src_w
        hw_max = max(2, min(2240, int((scan_mm * 1000.0) // 50)))
        base_n = max(2, min(2240, int(round(scan_mm / step_mm))))
        if is_fm_mode(mode) and rp.fm_isotropic:
            eff_px = base_n
        elif is_am_mode(mode) and rp.preserve_native_res:
            eff_px = max(base_n, hw_max)
        elif rp.preserve_native_res:
            eff_px = min(hw_max, max(base_n, src_scan))
        else:
            eff_px = base_n
        pw_um = max(50, min(1000, int(round((scan_mm / max(1, eff_px)) * 1000.0))))
        dpi = int(round(25400.0 / pw_um))
        self.res_info_lbl.setText(
            f"裁剪后原图 {src_w}×{src_h}px -> 扫描轴 {eff_px}px（步距 {pw_um} µm ≈ {dpi} DPI）"
        )

    def _on_canvas_transform(self, x: float, y: float, w: float, h: float, rot: float) -> None:
        self._syncing_transform = True
        self.x_spin.setValue(round(x, 2))
        self.y_spin.setValue(round(y, 2))
        self.w_spin.setValue(round(max(1.0, w), 2))
        self.h_spin.setValue(round(max(1.0, h), 2))
        self.rot_spin.setValue(round(rot, 1))
        sel = self.canvas.selected_object()
        if sel is not None:
            self.scale_spin.setValue(round(sel.scale_x, 2))
            if sel.kind == "raster" and self.canvas.selected_group_id is None:
                l, t, r, b = sel.crop_box
                self.crop_l_spin.setValue(int(round(l * 100)))
                self.crop_t_spin.setValue(int(round(t * 100)))
                self.crop_r_spin.setValue(int(round(r * 100)))
                self.crop_b_spin.setValue(int(round(b * 100)))
        self._syncing_transform = False
        self._update_res_info_label()

    def _on_pos_spin(self) -> None:
        if self._syncing_transform:
            return
        self.canvas.set_selected_geometry(x_mm=self.x_spin.value(), y_mm=self.y_spin.value())

    def _on_width_spin(self) -> None:
        if self._syncing_transform:
            return
        self.canvas.set_selected_geometry(width_mm=self.w_spin.value())

    def _on_height_spin(self) -> None:
        if self._syncing_transform:
            return
        self.canvas.set_selected_geometry(height_mm=self.h_spin.value())

    def _on_rot_spin(self) -> None:
        if self._syncing_transform:
            return
        self.canvas.set_selected_geometry(rotation_deg=self.rot_spin.value())

    def _on_lock_aspect_toggled(self, checked: bool) -> None:
        if self._syncing_transform:
            return
        self.canvas.set_selected_geometry(lock_aspect=checked)

    def _on_transform_spin(self) -> None:
        if self._syncing_transform:
            return
        self.canvas.set_transform(
            self.x_spin.value(),
            self.y_spin.value(),
            self.scale_spin.value(),
            self.rot_spin.value(),
        )

    def _on_crop_spin_changed(self) -> None:
        if self._syncing_transform or self._syncing_obj_params:
            return
        l = self.crop_l_spin.value() / 100.0
        t = self.crop_t_spin.value() / 100.0
        r = max(l + 0.04, self.crop_r_spin.value() / 100.0)
        b = max(t + 0.04, self.crop_b_spin.value() / 100.0)
        self.canvas.set_selected_crop(l, t, r, b)

    def _toggle_crop_mode(self) -> None:
        want = self.crop_mode_btn.isChecked()
        ok = self.canvas.set_crop_mode(want)
        self.crop_mode_btn.setChecked(ok)
        self.crop_mode_btn.setText("完成裁剪" if ok else "裁剪图片")
        if ok:
            self.edit_fence_quick_btn.setChecked(False)
            self.device_panel.set_fence_edit_checked(False)
            self._set_status_msg("已进入图片裁剪模式：直接拖动金色边/角手柄即可无损裁剪，再次点击「完成裁剪」退出")

    def _reset_crop(self) -> None:
        self.canvas.reset_selected_crop()
        self._set_status_msg("已重置当前位图裁剪框，恢复 100% 原图")

    def _open_vectorize_dialog(self) -> None:
        src = self.canvas.get_selected_raster_source()
        if src is None:
            QMessageBox.information(self, "暂无位图", "请先导入或选中一张位图，再执行「转为线条雕刻」。")
            return
        ref_obj, img, eff_w, eff_h = src
        vec_def = resolve_process(self.mat_combo.currentText(), "vector_engrave")
        dlg = VectorizeDialog(
            img,
            eff_w,
            eff_h,
            speed_mm_s=vec_def.speed_mm_s,
            parent=self,
        )
        if dlg.exec() == VectorizeDialog.Accepted and dlg.result_paths:
            is_replace = dlg.result_action == "replace"
            mode_tag = "轮廓" if dlg.current_config().mode == "outline" else "单线"
            self.canvas.add_aligned_vector_paths(
                dlg.result_paths,
                ref_obj,
                name=f"{ref_obj.name}_{mode_tag}矢量",
                replace_ref=is_replace,
                process_type="vector_engrave",
                clear_per_path_overrides=True,
                auto_group=(not is_replace),
                select_group=(not is_replace),
            )
            st = dlg.result_stats
            verb = "原位替换为" if is_replace else "原位叠加并自动组合"
            self._set_status_msg(
                f"已{verb}{mode_tag}矢量对象：{st.get('path_count', len(dlg.result_paths))} 条路径 / "
                f"{st.get('segment_count', 0)} 段折线（总长 {st.get('total_length_mm', 0):.1f} mm）"
            )

    def _open_cross_hatch_dialog(self) -> None:
        src = self.canvas.get_selected_raster_source()
        if src is None:
            QMessageBox.information(self, "暂无位图", "请先导入或选中一张位图，再生成 45° 艺术排线。")
            return
        ref_obj, img, eff_w, eff_h = src
        vec_def = resolve_process(self.mat_combo.currentText(), "vector_engrave")
        dlg = CrossHatchDialog(
            img,
            eff_w,
            eff_h,
            base_power_permille=vec_def.power_permille,
            speed_mm_s=vec_def.speed_mm_s,
            parent=self,
        )
        if dlg.exec() == CrossHatchDialog.Accepted and dlg.result_paths:
            is_replace = dlg.result_action == "replace"
            scale = dlg.current_config().power_scale
            self.canvas.add_aligned_vector_paths(
                dlg.result_paths,
                ref_obj,
                name=f"{ref_obj.name}_45°排线",
                replace_ref=is_replace,
                process_type="vector_engrave",
                power_scale=scale,
                clear_per_path_overrides=True,
                auto_group=(not is_replace),
                select_group=(not is_replace),
            )
            st = dlg.result_stats
            verb = "原位替换为" if is_replace else "原位叠加并自动组合"
            self._set_status_msg(
                f"已{verb} 45° 艺术排线：{st.get('path_count', len(dlg.result_paths))} 条斜线"
                f"（总长 {st.get('total_length_mm', 0):.1f} mm，点击对象可单独调节功率与速度）"
            )

    def _open_hybrid_comic_dialog(self) -> None:
        src = self.canvas.get_selected_raster_source()
        if src is None:
            QMessageBox.information(self, "暂无位图", "请先导入或选中一张位图，再使用「先勾线后上色」混合模式。")
            return
        ref_obj, img, eff_w, eff_h = src
        vec_def = resolve_process(self.mat_combo.currentText(), "vector_engrave")
        dlg = HybridComicDialog(
            img,
            eff_w,
            eff_h,
            base_power_permille=vec_def.power_permille,
            speed_mm_s=vec_def.speed_mm_s,
            parent=self,
        )
        if dlg.exec() == HybridComicDialog.Accepted:
            cfg = dlg.current_config()
            base_gname = self.canvas._clean_group_base_name(ref_obj.name)
            if cfg.fill_mode == "cross_hatch":
                # 拆分为独立可单独调参的「45° 上色排线层」与「主墨线层」，并自动组合为一个整体！
                h_scale = dlg.hatch_power_scale()
                shared_gid = (
                    uuid.uuid4().hex[:8]
                    if (dlg.result_fill_paths and dlg.result_outline_paths)
                    else None
                )
                replaced = False
                if dlg.result_fill_paths:
                    self.canvas.add_aligned_vector_paths(
                        dlg.result_fill_paths,
                        ref_obj,
                        name=f"{base_gname}_45°上色排线",
                        replace_ref=True,
                        process_type="vector_engrave",
                        power_scale=h_scale,
                        clear_per_path_overrides=True,
                        group_id=shared_gid,
                        group_name=base_gname,
                    )
                    replaced = True
                if dlg.result_outline_paths:
                    self.canvas.add_aligned_vector_paths(
                        dlg.result_outline_paths,
                        ref_obj,
                        name=f"{base_gname}_主墨线层",
                        replace_ref=(not replaced),
                        process_type="vector_engrave",
                        power_scale=1.0,
                        clear_per_path_overrides=True,
                        group_id=shared_gid,
                        group_name=base_gname,
                        select_group=bool(shared_gid),
                        record_undo=(not replaced),
                    )
                self._set_status_msg(
                    f"已生成组合「{base_gname}」：45° 上色排线 {len(dlg.result_fill_paths)} 条 + "
                    f"主墨线 {len(dlg.result_outline_paths)} 条（拖动整组同步，右侧可分别调整各层功率与速度）"
                )
            else:
                # 光栅上色 + 矢量勾线：淡化阴影底图 + 主墨线自动组合为同一整体，并自动开启该底图孤岛扫描
                if cfg.mask_outline_from_fill and dlg.result_fill_image is not None:
                    self.canvas.update_raster_object_image(
                        ref_obj,
                        dlg.result_fill_image,
                        eff_w,
                        eff_h,
                        new_name=f"{base_gname}_阴影底图",
                    )
                ref_obj.raster_params.island_mode = True
                if dlg.result_outline_paths:
                    self.canvas.add_aligned_vector_paths(
                        dlg.result_outline_paths,
                        ref_obj,
                        name=f"{base_gname}_主墨线层",
                        replace_ref=False,
                        process_type="vector_engrave",
                        clear_per_path_overrides=True,
                        auto_group=True,
                        group_name=base_gname,
                        select_group=True,
                    )
                else:
                    self._refresh_object_list()
                self._set_status_msg(
                    f"已生成组合「{base_gname}」：阴影底图 + 主墨线 {len(dlg.result_outline_paths)} 条矢量（拖动整组联动，可点子层独立调参）"
                )

    def _toggle_quick_fence_edit(self) -> None:
        want = self.edit_fence_quick_btn.isChecked()
        self._apply_fence_edit_mode(want)
        if want:
            self.right_tabs.setCurrentIndex(1)  # 自动切到「设备控制与围栏」方便点击保存到设备

    def _on_panel_fence_edit_toggled(self, enabled: bool, kind: str) -> None:
        self._apply_fence_edit_mode(enabled, kind)

    def _apply_fence_edit_mode(self, enabled: bool, kind: str | None = None) -> None:
        self.edit_fence_quick_btn.blockSignals(True)
        self.edit_fence_quick_btn.setChecked(bool(enabled))
        self.edit_fence_quick_btn.setText("退出围栏编辑" if enabled else "调节打印板范围")
        self.edit_fence_quick_btn.blockSignals(False)
        self.device_panel.set_fence_edit_checked(bool(enabled))
        if enabled:
            self.crop_mode_btn.setChecked(False)
            self.crop_mode_btn.setText("裁剪图片")
        self.canvas.set_fence_edit_mode(enabled, kind=kind)
        if enabled:
            self._set_status_msg("已进入打印板围栏编辑模式：拖动绿色角点或整体移动，完成后在右侧点击「保存打印板范围到设备」")

    def _on_canvas_region_edited(self, polygon, kind: str) -> None:
        self.device_panel.sync_region_from_canvas(polygon, kind)

    def _on_panel_region_preview(self, polygon, kind: str) -> None:
        self.canvas.set_region_polygon(polygon, kind=kind)

    def _on_device_region_synced(self, polygon) -> None:
        self._apply_fence_edit_mode(False)
        self.canvas.set_region_polygon(polygon)

    def _on_validation_changed(self, ok: bool, result) -> None:
        self._validation_ok = bool(ok)
        self.export_btn.setEnabled(ok)
        self.queue_only_btn.setEnabled(ok and not self._uploading)
        self.auto_print_btn.setEnabled(ok and not self._uploading)
        if ok:
            self.oob_banner.setText(f"√ {result.summary}")
            self.oob_banner.setStyleSheet("background:#064e3b; color:#a7f3d0; padding:7px 12px; border-radius:6px; font-weight:700;")
        else:
            self.oob_banner.setText(f"× {result.summary}（越界路径已加粗标红，下发按钮已锁定）")
            self.oob_banner.setStyleSheet("background:#7f1d1d; color:#fecaca; padding:7px 12px; border-radius:6px; font-weight:700;")

    # ======================== 图稿导入（支持多图叠加排版） ========================

    def _import_svg(self) -> None:
        paths_sel, _ = QFileDialog.getOpenFileNames(self, "导入 SVG 矢量图（支持多选）", "", "SVG Files (*.svg)")
        if not paths_sel:
            return
        try:
            total_p = 0
            for path in paths_sel:
                vpaths = parse_svg_file(path)
                stem = Path(path).stem
                self.design_name = stem if len(self.canvas.objects) == 0 else f"{self.design_name}+{stem}"
                self.canvas.add_design_paths(vpaths, name=stem, reset_transform=True)
                total_p += len(vpaths)
            self._set_status_msg(f"已添加 {len(paths_sel)} 份 SVG（共 {total_p} 条路径，当前画布 {len(self.canvas.objects)} 个对象）")
        except Exception as exc:
            QMessageBox.warning(self, "SVG 导入失败", str(exc))

    def _import_raster(self) -> None:
        paths_sel, _ = QFileDialog.getOpenFileNames(
            self, "导入位图（支持多选叠加排版）", "", "Images (*.png *.jpg *.jpeg *.bmp *.webp)"
        )
        if not paths_sel:
            return
        try:
            for path in paths_sel:
                stem = Path(path).stem
                self.design_name = stem if len(self.canvas.objects) == 0 else f"{self.design_name}+{stem}"
                self.canvas.add_raster_image(path, width_mm=60.0, name=stem)
            self._set_status_msg(
                f"已添加 {len(paths_sel)} 张位图至画布（当前共 {len(self.canvas.objects)} 个对象，可在右侧单独设置每张图的功率与加网）"
            )
        except Exception as exc:
            QMessageBox.warning(self, "位图导入失败", str(exc))

    def _import_gcode(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入 GRBL G-code", "", "G-code (*.gc *.gcode *.nc *.txt)")
        if not path:
            return
        try:
            vpaths = parse_gcode_file(path)
            stem = Path(path).stem
            self.design_name = stem if len(self.canvas.objects) == 0 else f"{self.design_name}+{stem}"
            self.canvas.add_design_paths(vpaths, name=stem, reset_transform=True)
            self._set_status_msg(f"已添加 G-code：{stem}（{len(vpaths)} 条路径）")
        except Exception as exc:
            QMessageBox.warning(self, "G-code 导入失败", str(exc))

    # ======================== 位图对象独立光栅参数槽函数 ========================

    def _on_raster_power_speed_changed(self) -> None:
        if self._syncing_obj_params:
            return
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "raster":
            return
        self.canvas.set_selected_raster_params(
            power_permille=self.raster_pwr_spin.value(),
            speed_mm_s=self.raster_spd_spin.value(),
            custom_power_speed=True,
        )

    def _reset_selected_raster_to_material(self) -> None:
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "raster":
            return
        p_ras = resolve_process(self.mat_combo.currentText(), "raster_engrave")
        self.canvas.set_selected_raster_params(
            power_permille=p_ras.power_permille,
            speed_mm_s=p_ras.speed_mm_s,
            custom_power_speed=False,
            record_undo=True,
        )
        self._set_status_msg(f"已将「{sel.name}」光栅功率与速度重置为「{self.mat_combo.currentText()}」推荐值")

    def _on_dot_gain_changed(self, val: int) -> None:
        if self._syncing_obj_params:
            return
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "raster":
            return
        self.canvas.set_selected_raster_params(
            dot_gain_pct=int(val),
            dot_gain_user_edited=True,
        )

    def _on_raster_mode_changed(self) -> None:
        mode = str(self.raster_mode_combo.currentData() or "grayscale_256").lower()
        self.threshold_row_w.setVisible(mode == "threshold")
        self.fm_isotropic_chk.setVisible(is_fm_mode(mode))
        self.am_row_w.setVisible(is_am_mode(mode))
        if self._syncing_obj_params:
            self._update_res_info_label()
            return
        sel = self.canvas.selected_object()
        if sel is not None and sel.kind == "raster":
            dg = sel.raster_params.dot_gain_pct
            if not sel.raster_params.dot_gain_user_edited:
                dg = 15 if (is_fm_mode(mode) or is_am_mode(mode)) else 0
                self._syncing_obj_params = True
                self.dot_gain_spin.setValue(dg)
                self._syncing_obj_params = False
            self.canvas.set_selected_raster_params(dither_mode=mode, dot_gain_pct=dg)
        self._update_res_info_label()

    def _on_raster_param_changed(self, *_args) -> None:
        if self._syncing_obj_params:
            return
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "raster":
            return
        self.canvas.set_selected_raster_params(
            gamma=float(self.gamma_spin.value()),
            sharpen=float(self.sharpen_spin.value()),
            threshold=int(self.threshold_spin.value()),
            fm_isotropic=bool(self.fm_isotropic_chk.isChecked()),
            am_lpi=float(self.am_lpi_spin.value()),
            am_angle_deg=float(self.am_angle_spin.value()),
            preserve_native_res=bool(self.preserve_native_res_chk.isChecked()),
            island_mode=bool(self.island_mode_chk.isChecked()),
            island_gap_mm=float(self.island_gap_spin.value()),
            line_interval_mm=float(self.line_interval_spin.value()),
            overscan_mm=float(self.overscan_spin.value()),
            backlash_mm=float(self.backlash_spin.value()),
            bidirectional=bool(self.raster_scan_dir_combo.currentData()),
        )
        self._update_raster_ghost_hint()
        self._update_res_info_label()

    def _on_scan_axis_changed(self) -> None:
        if self._syncing_obj_params:
            self._update_res_info_label()
            return
        axis = str(self.raster_scan_axis_combo.currentData() or "x")
        sel = self.canvas.selected_object()
        if sel is not None and sel.kind == "raster":
            self.canvas.set_selected_raster_params(scan_axis=axis)
        self._update_res_info_label()
        if self.canvas.has_preset_raster():
            self.load_bidir_calibration(scan_axis=axis)

    def _on_preset_param_changed(self) -> None:
        if self._syncing_obj_params:
            return
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "preset_raster":
            return
        self.canvas.set_selected_raster_params(
            power_permille=self.preset_pwr_spin.value(),
            speed_mm_s=self.preset_spd_spin.value(),
            overscan_mm=self.preset_overscan_spin.value(),
        )

    def _on_preset_axis_changed(self) -> None:
        if self._syncing_obj_params:
            return
        axis = str(self.preset_axis_combo.currentData() or "y")
        if self.canvas.has_preset_raster():
            self.load_bidir_calibration(scan_axis=axis)

    def _current_preprocess_cfg(self) -> HalftonePreprocessConfig | None:
        sel = self.canvas.selected_object()
        if sel is not None and sel.kind == "raster":
            return sel.raster_params.to_preprocess_cfg()
        return None

    def _open_halftone_preview(self) -> None:
        src = self.canvas.get_selected_raster_source()
        if src is None:
            QMessageBox.information(self, "暂无位图", "请先导入或选中一张位图，再打开 1:1 网点预览。")
            return
        target_obj, img, eff_w, eff_h = src
        rp = target_obj.raster_params
        dlg = HalftonePreviewDialog(
            img,
            eff_w,
            eff_h,
            dither_mode=rp.dither_mode,
            line_interval_mm=rp.line_interval_mm,
            preserve_native_res=rp.preserve_native_res,
            scan_axis=rp.scan_axis,
            preprocess_cfg=rp.to_preprocess_cfg() or HalftonePreprocessConfig(),
            threshold=rp.threshold,
            am_lpi=rp.am_lpi,
            am_angle_deg=rp.am_angle_deg,
            fm_isotropic=rp.fm_isotropic,
            parent=self,
        )
        if dlg.exec() == HalftonePreviewDialog.Accepted:
            p = dlg.selected_params()
            pre: HalftonePreprocessConfig = p["preprocess_cfg"]
            self.canvas._push_undo_snapshot()
            rp.dither_mode = str(p["dither_mode"])
            rp.line_interval_mm = float(p["line_interval_mm"])
            rp.preserve_native_res = bool(p["preserve_native_res"])
            rp.fm_isotropic = bool(p["fm_isotropic"])
            rp.threshold = int(p["threshold"])
            rp.am_lpi = float(p["am_lpi"])
            rp.am_angle_deg = float(p["am_angle_deg"])
            rp.gamma = float(pre.gamma)
            rp.dot_gain_pct = int(round(pre.dot_gain * 100.0))
            rp.dot_gain_user_edited = True
            rp.sharpen = float(pre.sharpen_amount)
            rp.brightness = int(pre.brightness)
            rp.contrast = float(pre.contrast)
            self._refresh_object_list()
            self._set_status_msg(
                f"已为「{target_obj.name}」应用 1:1 网点参数（模式 {rp.dither_mode}，扩点 {rp.dot_gain_pct}%，γ {rp.gamma:.2f}）"
            )

    def _update_raster_ghost_hint(self) -> None:
        is_bidir = bool(self.raster_scan_dir_combo.currentData())
        zero_backlash = self.backlash_spin.value() < 0.005
        self.raster_ghost_hint.setVisible(is_bidir and zero_backlash)

    def load_bidir_calibration(self, *, scan_axis: str | None = None) -> None:
        sel = self.canvas.selected_object()
        p_ras = resolve_process(self.mat_combo.currentText(), "raster_engrave")
        if scan_axis is not None:
            axis = str(scan_axis)
        elif sel is not None and sel.kind in ("raster", "preset_raster"):
            axis = sel.raster_params.scan_axis or "y"
        else:
            axis = str(self.raster_scan_axis_combo.currentData() or "y")
        if sel is not None and sel.kind in ("raster", "preset_raster"):
            spd = max(10.0, min(100.0, float(sel.raster_params.speed_mm_s)))
            pwr = max(80, min(1000, int(sel.raster_params.power_permille)))
            overscan = float(sel.raster_params.overscan_mm)
        else:
            spd = max(10.0, min(100.0, float(p_ras.speed_mm_s)))
            pwr = max(80, min(1000, int(p_ras.power_permille)))
            overscan = 6.0
        rows, cfg, labels = generate_bidir_calibration_pattern(
            origin_x_mm=25.0,
            origin_y_mm=25.0,
            scan_axis=axis,
            speed_mm_s=spd,
            power_permille=pwr,
            overscan_mm=overscan,
        )
        self.design_name = f"双向对齐标尺_{str(axis).upper()}扫_{spd:g}mms"
        self.canvas.set_preset_raster(rows, cfg, label_paths=labels, name=self.design_name)
        self._set_status_msg(
            f"已生成 {str(axis).upper()} 轴双向对齐标尺（0.0~1.6 mm，{spd:g} mm/s / {pwr}‰）："
            f"在 30 与 60 mm/s 各测一次并填入 RDK「双速相位/回差」即可精确分离 RLAG(ms) 与 RBL(mm)，全速零重影"
        )

    def load_test_grid(self) -> None:
        mat = self.mat_combo.currentText()
        paths = generate_power_speed_test_grid(origin_x=20.0, origin_y=20.0, material_name=mat)
        pwrs = sorted({int(p.power_permille) for p in paths if p.power_permille is not None})
        spds = sorted({float(p.speed_mm_s) for p in paths if p.speed_mm_s is not None})
        p_str = "/".join(str(p) for p in pwrs)
        s_str = "/".join(f"{s:g}" for s in spds)
        self.design_name = f"40W_测试网格_{mat}"
        self.canvas.set_design_paths(paths, reset_transform=True, name=self.design_name)
        self._set_status_msg(
            f"已生成测试网格（{mat}）：左→右功率 {p_str}‰ ｜ 上→下速度 {s_str} mm/s（右上最慢最强，左下最快最弱）"
        )

    # ======================== 切片打包与局域网下发（全分对象独立参数） ========================

    def _build_current_layers(self) -> list[SliceLayerSpec]:
        obj_groups = self.canvas.get_vector_object_paths()
        is_preset = self.canvas.has_preset_raster()

        # 按生效工艺与参数分组归并，相同切割工艺的多个对象（如内孔小圆 + 外框矩形）自动合并启用内孔优先与 TSP
        typed_groups: dict[tuple, list] = {}
        for obj, paths in obj_groups:
            if obj.kind == "preset_raster":
                key = ("vector_engrave", None, None, None, 1, 0.0)
                typed_groups.setdefault(key, []).extend(paths)
                continue

            ctype = obj.process_type or (paths[0].content_type if paths else "vector_engrave")
            if ctype not in CONTENT_TYPES or ctype == "raster_engrave":
                ctype = "vector_engrave"

            if obj.custom_process or abs(float(obj.power_scale) - 1.0) >= 1e-3:
                ep = self._effective_vector_params(obj)
                key = (
                    ep["content_type"],
                    ep["power"],
                    ep["speed"],
                    ep["min_power"],
                    1 if is_preset else ep["passes"],
                    0.0 if is_preset else ep["z_step"],
                )
            else:
                key = (
                    ctype,
                    None,
                    None,
                    None,
                    1 if is_preset else None,
                    0.0 if is_preset else None,
                )
            typed_groups.setdefault(key, []).extend(paths)

        specs: list[SliceLayerSpec] = []
        for idx, (key, plist) in enumerate(typed_groups.items()):
            eff_type, pwr_ov, spd_ov, min_ov, pass_ov, zstep_ov = key
            specs.append(
                SliceLayerSpec(
                    layer_id=f"obj_{eff_type}_{idx}",
                    content_type=eff_type,
                    paths=plist,
                    power_override=pwr_ov,
                    speed_override=spd_ov,
                    min_power_override=min_ov,
                    passes_override=pass_ov,
                    z_step_override=zstep_ov,
                )
            )
        return specs

    def _refresh_z_focus_preview(self) -> None:
        """实时展示当前定料高策略推算出的目标工作焦面 Z。"""
        if not hasattr(self, "z_focus_preview_lbl"):
            return
        mode = self.z_mode_combo.currentData() or "manual_thickness"
        h = self._rdk_height_state or {}
        try:
            z_bed = float(h.get("z_bed_mm", -56.0))
        except (TypeError, ValueError):
            z_bed = -56.0
        try:
            offset = float(h.get("focal_offset_mm", 0.0))
        except (TypeError, ValueError):
            offset = 0.0
        if mode == "manual_thickness":
            th = round(float(self.thick_spin.value()), 2)
            target_z = max(-56.0, min(0.0, z_bed + th + offset))
            off_txt = f" + 偏置 {offset:+.1f}" if abs(offset) >= 0.01 else ""
            self.z_focus_preview_lbl.setText(
                f"推算焦面：空台面 {z_bed:.1f} + 板厚 {th:.1f}{off_txt} = Z {target_z:.2f} mm（打印前自动就位）"
            )
        else:
            zf = h.get("z_focus_mm")
            if zf is not None:
                try:
                    self.z_focus_preview_lbl.setText(f"沿用手动焦面：Z {float(zf):.2f} mm（打印前自动就位）")
                    return
                except (TypeError, ValueError):
                    pass
            self.z_focus_preview_lbl.setText("沿用手动焦面：未锁存（打印前保持当前 Z 位置）")

    def _on_z_policy_changed(self) -> None:
        self._refresh_z_focus_preview()
        if (self.z_mode_combo.currentData() == "manual_thickness") and self.client.token and self.last_status:
            self._thick_sync_timer.start()

    def _on_thickness_changed(self) -> None:
        self._refresh_z_focus_preview()
        if (self.z_mode_combo.currentData() == "manual_thickness") and self.client.token and self.last_status:
            self._thick_sync_timer.start()

    def _sync_thickness_to_rdk(self) -> None:
        """将 PC 调整后的料板厚度防抖同步到 RDK 标定状态（仅更新推算参数，不主动移动电机）。"""
        if not self.client.token or not self.last_status:
            return
        if self.z_mode_combo.currentData() != "manual_thickness":
            return
        th = round(float(self.thick_spin.value()), 2)

        def _work():
            try:
                self.client.calibration_height("set_thickness", thickness_mm=th)
            except Exception:
                pass

        threading.Thread(target=_work, daemon=True, name="pc-sync-thickness").start()

    def _build_z_policy(self) -> dict:
        mode = self.z_mode_combo.currentData() or "manual_thickness"
        max_z_step = 0.0
        for obj in self.canvas.objects:
            if obj.visible and obj.kind == "vector":
                ep = self._effective_vector_params(obj)
                if ep["passes"] > 1:
                    max_z_step = max(max_z_step, float(ep["z_step"]))
        return {
            "mode": mode,
            "thickness_mm": round(self.thick_spin.value(), 2),
            "z_step_mm": round(max_z_step, 2),
        }

    def _build_current_raster(self) -> tuple[list, dict]:
        if not self.canvas.has_raster_image():
            return [], {}
        p_ras = resolve_process(self.mat_combo.currentText(), "raster_engrave")
        return self.canvas.get_transformed_raster_rows(
            power_permille=p_ras.power_permille,
            speed_mm_s=p_ras.speed_mm_s,
            use_object_params=True,
        )

    def _export_local_mtjob(self) -> None:
        if not self._validation_ok:
            return
        out, _ = QFileDialog.getSaveFileName(self, "导出 .mtjob 切片包", f"{self.design_name}.mtjob", "MT Job (*.mtjob)")
        if not out:
            return
        try:
            raster_rows, raster_cfg = self._build_current_raster()
            meta, _ = export_mtjob_file(
                out,
                name=self.design_name,
                layers=self._build_current_layers(),
                material_name=self.mat_combo.currentText(),
                region_polygon=self.canvas.region_polygon,
                z_policy=self._build_z_policy(),
                timelapse_enabled=self.timelapse_chk.isChecked(),
                timelapse_interval_s=int(self.timelapse_iv_combo.currentData() or 5),
                raster_rows=raster_rows,
                raster_cfg=raster_cfg,
            )
            r_cnt = int(meta.get("total_raster_rows", 0))
            v_cnt = int(meta.get("total_segments", 0))
            rc = meta.get("raster_cfg") or {}
            ax_name = str(rc.get("scan_axis", "x"))
            axis_tag = {
                "y": "列·Y扫",
                "d45": "行·45°斜扫",
                "d135": "行·135°斜扫",
                "cross45": "行·45°+135°双遍",
            }.get(ax_name, "行·X扫")
            bits_tag = f"{rc.get('gray_bits', 8)}bit" if r_cnt else ""
            self._set_status_msg(
                f"已导出 {Path(out).name}（光栅 {r_cnt} {axis_tag} {bits_tag} / 矢量 {v_cnt} 段，预估 {meta['est_seconds']} s）"
            )
        except Exception as exc:
            QMessageBox.warning(self, "切片导出被拦截", str(exc))

    def _on_upload_finished(self) -> None:
        self._uploading = False
        self.queue_only_btn.setEnabled(self._validation_ok)
        self.auto_print_btn.setEnabled(self._validation_ok)

    def _send_to_rdk(self, auto_start: bool) -> None:
        if self._uploading:
            self._set_status_msg("正在切片并上传上一份任务，请稍候…")
            return
        if not self._validation_ok:
            QMessageBox.warning(self, "禁止下发", "图稿存在越界线段，请调整至 100% 位于围栏内再下发。")
            return
        if not self.client.token:
            QMessageBox.information(self, "未配对设备", "请先点击顶部「PIN 配对连接」输入 RDK 屏幕上的 6 位配对码。")
            return

        self._uploading = True
        self.queue_only_btn.setEnabled(False)
        self.auto_print_btn.setEnabled(False)
        self._set_status_msg("正在 256 级真灰度切片校验并上传至 RDK X5…")

        layers = self._build_current_layers()
        raster_rows, raster_cfg = self._build_current_raster()
        mat = self.mat_combo.currentText()
        poly = self.canvas.region_polygon
        z_pol = self._build_z_policy()
        tl_en = self.timelapse_chk.isChecked()
        tl_iv = int(self.timelapse_iv_combo.currentData() or 5)
        name = self.design_name

        def _work():
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    pkg = Path(tmp) / "upload.mtjob"
                    export_mtjob_file(
                        pkg,
                        name=name,
                        layers=layers,
                        material_name=mat,
                        region_polygon=poly,
                        z_policy=z_pol,
                        timelapse_enabled=tl_en,
                        timelapse_interval_s=tl_iv,
                        raster_rows=raster_rows,
                        raster_cfg=raster_cfg,
                    )
                    res = self.client.upload_job(
                        pkg,
                        auto_start=auto_start,
                        timelapse_enabled=tl_en,
                        timelapse_interval_s=tl_iv,
                    )
                if res.get("auto_started"):
                    self.asyncMessage.emit(f"已下发并自动启动打印：{res.get('name')}")
                else:
                    reason = res.get("auto_reason", "")
                    self.asyncMessage.emit(f"已加入 RDK 打印队列：{res.get('name')}" + (f"（{reason}）" if reason else ""))
            except Exception as exc:
                self.asyncMessage.emit(f"下发失败：{exc}")
            finally:
                self.uploadFinished.emit()

        threading.Thread(target=_work, daemon=True, name="pc-upload").start()

    # ======================== 局域网发现、配对与实时同步 ========================

    def _discover_devices(self) -> None:
        self._set_status_msg("正在通过 mDNS 扫描局域网 RDK X5 设备…")

        def _work():
            devs = discover_lan_devices(timeout_s=1.5)
            if devs:
                d = devs[0]
                self.discoveredEndpoint.emit(d.host, d.port)
                self.asyncMessage.emit(f"发现设备 {d.device_id} ({d.host}:{d.port})")
            else:
                self.asyncMessage.emit("未自动发现 mDNS 设备，可手动输入 RDK IP:8090 配对")

        threading.Thread(target=_work, daemon=True).start()

    def _apply_discovered_endpoint(self, host: str, port: int) -> None:
        self.host_edit.setText(f"{host}:{port}")
        self.client.set_endpoint(host, port)

    def _parse_host_port(self) -> tuple[str, int]:
        raw = self.host_edit.text().strip()
        if ":" in raw:
            h, p = raw.rsplit(":", 1)
            return h.strip(), int(p)
        return raw, 8090

    def _pair_and_connect(self) -> None:
        try:
            host, port = self._parse_host_port()
        except ValueError:
            QMessageBox.warning(self, "地址无效", "请按 IP:端口 格式输入，例如 10.42.0.101:8090")
            return
        self.client.set_endpoint(host, port)
        try:
            health = self.client.check_health()
        except Exception as exc:
            QMessageBox.warning(self, "无法连接设备", str(exc))
            return

        if self.client.token:
            try:
                status = self.client.get_status()
                self._on_ws_status(status)
                self.client.start_ws(
                    on_status=lambda d: self.wsStatusReceived.emit(d),
                    on_event=lambda e: self.wsEventReceived.emit(e),
                )
                self._set_status_msg(f"已免密重连 {health.get('device_id', host)}")
                return
            except Exception:
                pass

        pin, ok = QInputDialog.getText(self, "输入 6 位配对码", "请输入 RDK 触屏「设置 → 设备与维护」显示的 6 位配对码：")
        if not ok or not pin.strip():
            return
        try:
            self.client.pair(pin.strip())
            status = self.client.get_status()
            self._on_ws_status(status)
            self.client.start_ws(
                on_status=lambda d: self.wsStatusReceived.emit(d),
                on_event=lambda e: self.wsEventReceived.emit(e),
            )
            self._set_status_msg(f"配对成功并已连接 {host}:{port}")
        except Exception as exc:
            QMessageBox.warning(self, "配对失败", str(exc))

    def _on_ws_status(self, data: dict) -> None:
        self.last_status = data
        dev = data.get("device") or {}
        tel = dev.get("telemetry") or {}
        conn = dev.get("connection", "disconnected")
        self.conn_badge.setText(f"已连接 · {conn} · T={tel.get('TEMP', '--')}°C")
        self.conn_badge.setStyleSheet("background:#065f46; color:#a7f3d0; padding:4px 10px; border-radius:10px; font-weight:700;")

        # 同步设备控制面板与料高标定基准状态
        self.device_panel.update_from_status(data)
        h_state = (data.get("calibration") or {}).get("height")
        if isinstance(h_state, dict):
            self._rdk_height_state = dict(h_state)
            self._refresh_z_focus_preview()

        # 未在画布围栏拖拽草稿态时，同步设备围栏与激光头位置到画布
        if not self.canvas.fence_edit_mode:
            reg = (data.get("calibration") or {}).get("region") or {}
            poly = reg.get("polygon") if reg.get("enabled") else None
            if poly != self.canvas.region_polygon:
                self.canvas.set_region_polygon(poly)
        try:
            hx, hy = float(tel.get("X", 0.0)), float(tel.get("Y", 0.0))
            laser_on = int(tel.get("LASER", "0") or 0) > 0
            self.canvas.set_head_position(hx, hy, laser_on=laser_on)
        except ValueError:
            pass

        # 刷新队列页
        jq = data.get("queue") or {}
        strm = jq.get("streamer") or {}
        st = strm.get("status", "idle")
        if st in ("preparing", "prefilling", "running", "pausing", "paused", "cooldown"):
            self.active_lbl.setText(f"{strm.get('job_name', '')} · {strm.get('message', st)}")
            self.active_prog.setValue(int(round(float(strm.get("progress_pct", 0.0)))))
        else:
            self.active_lbl.setText("当前无活动打印任务")
            self.active_prog.setValue(0)

        self.queue_list.clear()
        for grp_name, items in (("待打", jq.get("queued") or []), ("历史", jq.get("history") or [])):
            for j in items:
                r_rows = int(j.get("total_raster_rows", 0) or 0)
                v_segs = int(j.get("total_segments", 0) or 0)
                cnt_txt = f"{r_rows}行+{v_segs}段" if (r_rows and v_segs) else (f"光栅{r_rows}行" if r_rows else f"{v_segs}段")
                it = QListWidgetItem(f"[{grp_name}/{j.get('status')}] {j.get('name')} ({cnt_txt})")
                it.setData(Qt.UserRole, j.get("job_id"))
                self.queue_list.addItem(it)

    def _on_ws_event(self, ev: dict) -> None:
        self._set_status_msg(f"设备事件：{ev.get('code', '')} {ev.get('detail', '')}")

    def _send_estop(self) -> None:
        threading.Thread(target=lambda: self.client.jog("estop"), daemon=True).start()
        self._set_status_msg("已发送急停 E-STOP！")

    def _active_action(self, action: str) -> None:
        active = (self.last_status.get("queue") or {}).get("active")
        jid = active["job_id"] if active else "active"
        threading.Thread(target=lambda: self.client.job_action(jid, action), daemon=True).start()

    def _selected_job_action(self, action: str) -> None:
        it = self.queue_list.currentItem()
        if it is None:
            return
        jid = it.data(Qt.UserRole)
        threading.Thread(
            target=lambda: self.client.job_action(
                jid,
                action,
                timelapse_enabled=self.timelapse_chk.isChecked(),
                timelapse_interval_s=int(self.timelapse_iv_combo.currentData() or 5),
            ),
            daemon=True,
        ).start()

    def _download_selected_timelapse(self) -> None:
        it = self.queue_list.currentItem()
        if it is None:
            return
        jid = it.data(Qt.UserRole)
        dest, _ = QFileDialog.getSaveFileName(self, "保存延时摄影视频", f"timelapse_{jid[:8]}.mp4", "MP4 (*.mp4)")
        if not dest:
            return

        def _work():
            try:
                p = self.client.download_timelapse(jid, dest)
                self.asyncMessage.emit(f"延时摄影已下载至 {p}")
            except Exception as exc:
                self.asyncMessage.emit(f"下载失败：{exc}")

        threading.Thread(target=_work, daemon=True).start()

    def closeEvent(self, event) -> None:
        self.camera_panel.stop_stream()
        self.client.stop_ws()
        super().closeEvent(event)
