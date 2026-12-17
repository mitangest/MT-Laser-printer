"""PC 桌面切片与远程监控客户端主窗口（PySide6）。

核心特性：
  - 支持导入多张位图（256 级 8-bit 真灰度 + 原图分辨率保持 + 无损裁剪 + 自由缩放旋转）/ SVG / G-code / 测试网格 / 双向对齐标尺。
  - 无滑块专业 2D 画布：右键按住自由拖动画布、滚轮缩放、左键拖图移动与 8 手柄自由缩放/可视化裁剪、越界精确加粗标红。
  - 局域网 PC 远程设备控制（XY/Z 点动、直达、回零、测高、排烟风扇、5% 弱光）与可视化/数值调节打印板安全围栏。
  - 局域网 mDNS 发现、6 位 PIN 配对、WS 10 Hz 实时状态同步、「仅加入队列」/「发送并自动打印」、实时摄像头监控与延时 MP4 下载。
"""
from __future__ import annotations

import tempfile
import threading
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTabWidget,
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
from pc_client.ui.canvas import CanvasObject, WorkspaceCanvas
from pc_client.ui.device_control_panel import DeviceControlPanel
from pc_client.ui.artistic_fill_dialog import CrossHatchDialog, HybridComicDialog
from pc_client.ui.halftone_preview_dialog import HalftonePreviewDialog, RASTER_MODE_CHOICES
from pc_client.ui.vectorize_dialog import VectorizeDialog

DARK_STYLE = """
QMainWindow, QWidget { background: #0f172a; color: #e2e8f0; font-size: 13px; }
QGroupBox { border: 1px solid #334155; border-radius: 8px; margin-top: 10px; padding-top: 10px; font-weight: 600; color: #93c5fd; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
QPushButton { background: #1e293b; border: 1px solid #475569; border-radius: 6px; padding: 5px 10px; color: #f1f5f9; }
QPushButton:hover { background: #334155; }
QPushButton:checked { background: #0e7490; border-color: #38bdf8; color: #ffffff; font-weight: 700; }
QPushButton:disabled { background: #1e293b; color: #64748b; border-color: #334155; }
QPushButton#primary { background: #0f766e; border: none; font-weight: 700; color: #ffffff; }
QPushButton#primary:hover { background: #0d9488; }
QPushButton#primary:disabled { background: #334155; color: #64748b; }
QPushButton#estop { background: #dc2626; border: none; font-weight: 700; color: #ffffff; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QListWidget {
    background: #1e293b; border: 1px solid #475569; border-radius: 5px; padding: 3px 6px; color: #f8fafc;
}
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
        self._dot_gain_user_edited = False
        self._halftone_brightness: int = 0
        self._halftone_contrast: float = 1.0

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
        hint_lbl = QLabel("左键拖图/拖手柄缩放 · 右键按住拖画布 · 滚轮缩放")
        hint_lbl.setStyleSheet("color:#94a3b8; font-size:12px;")

        for b in (
            self.crop_mode_btn,
            self.reset_crop_btn,
            self.vectorize_btn,
            self.cross_hatch_btn,
            self.hybrid_comic_btn,
            self.edit_fence_quick_btn,
            self.fit_btn,
        ):
            t_bar2.addWidget(b)
        t_bar2.addStretch()
        t_bar2.addWidget(hint_lbl)
        left_lay.addLayout(t_bar2)

        self.canvas = WorkspaceCanvas()
        self.canvas.validationChanged.connect(self._on_validation_changed)
        self.canvas.transformChanged.connect(self._on_canvas_transform)
        self.canvas.objectsChanged.connect(self._refresh_object_list)
        self.canvas.selectionChanged.connect(self._on_canvas_selection_changed)
        self.canvas.regionEdited.connect(self._on_canvas_region_edited)
        left_lay.addWidget(self.canvas, 1)

        self.oob_banner = QLabel("尚未导入图稿（绿色框为 RDK 打印板围栏，任意越界部分将精确加粗标红并禁止下发）")
        self.oob_banner.setWordWrap(True)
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
        split.addWidget(self.right_tabs)
        split.setSizes([860, 490])
        main_lay.addWidget(split, 1)

        # 底部状态栏
        self.footer_lbl = QLabel("就绪 · 256 级真灰度切片 · 支持多图排版裁剪、局域网设备操控与围栏调节")
        self.footer_lbl.setStyleSheet("color:#94a3b8; font-size:12px;")
        main_lay.addWidget(self.footer_lbl)

        self.wsStatusReceived.connect(self._on_ws_status)
        self.wsEventReceived.connect(self._on_ws_event)
        self.asyncMessage.connect(self._set_status_msg)
        self.discoveredEndpoint.connect(self._apply_discovered_endpoint)
        self.uploadFinished.connect(self._on_upload_finished)
        self._apply_material_defaults()
        self._refresh_object_list()

    # ======================== 右侧排版与工艺页 ========================

    def _build_process_tab(self) -> QWidget:
        outer_w = QWidget()
        outer_lay = QVBoxLayout(outer_w)
        outer_lay.setContentsMargins(0, 0, 0, 0)
        outer_lay.setSpacing(6)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(7)

        # 0. 多图画布对象管理 & 裁剪精调
        obj_box = QGroupBox("画布图稿列表（多图自由排版与裁剪）")
        obj_lay = QVBoxLayout(obj_box)
        obj_lay.setSpacing(5)
        self.object_list = QListWidget()
        self.object_list.setMaximumHeight(96)
        self.object_list.currentRowChanged.connect(self._on_object_list_row_changed)
        obj_lay.addWidget(self.object_list)

        obj_ops = QHBoxLayout()
        obj_ops.setSpacing(4)
        self.obj_dup_btn = QPushButton("复制")
        self.obj_up_btn = QPushButton("上移")
        self.obj_dn_btn = QPushButton("下移")
        self.obj_del_btn = QPushButton("删除")
        self.obj_clr_btn = QPushButton("清空")
        self.obj_dup_btn.clicked.connect(lambda: self.canvas.duplicate_selected_object())
        self.obj_up_btn.clicked.connect(lambda: self.canvas.move_selected_order(1))
        self.obj_dn_btn.clicked.connect(lambda: self.canvas.move_selected_order(-1))
        self.obj_del_btn.clicked.connect(lambda: self.canvas.remove_selected_object())
        self.obj_clr_btn.clicked.connect(lambda: self.canvas.clear_all_objects())
        for b in (self.obj_dup_btn, self.obj_up_btn, self.obj_dn_btn, self.obj_del_btn, self.obj_clr_btn):
            obj_ops.addWidget(b)
        obj_lay.addLayout(obj_ops)

        crop_row = QGridLayout()
        crop_row.setSpacing(4)
        self.crop_l_spin = QSpinBox(); self.crop_l_spin.setRange(0, 95); self.crop_l_spin.setPrefix("左 "); self.crop_l_spin.setSuffix("%")
        self.crop_t_spin = QSpinBox(); self.crop_t_spin.setRange(0, 95); self.crop_t_spin.setPrefix("上 "); self.crop_t_spin.setSuffix("%")
        self.crop_r_spin = QSpinBox(); self.crop_r_spin.setRange(5, 100); self.crop_r_spin.setValue(100); self.crop_r_spin.setPrefix("右 "); self.crop_r_spin.setSuffix("%")
        self.crop_b_spin = QSpinBox(); self.crop_b_spin.setRange(5, 100); self.crop_b_spin.setValue(100); self.crop_b_spin.setPrefix("下 "); self.crop_b_spin.setSuffix("%")
        for sp in (self.crop_l_spin, self.crop_t_spin, self.crop_r_spin, self.crop_b_spin):
            sp.valueChanged.connect(self._on_crop_spin_changed)
        crop_row.addWidget(self.crop_l_spin, 0, 0)
        crop_row.addWidget(self.crop_t_spin, 0, 1)
        crop_row.addWidget(self.crop_r_spin, 0, 2)
        crop_row.addWidget(self.crop_b_spin, 0, 3)
        obj_lay.addLayout(crop_row)

        self.res_info_lbl = QLabel("原图分辨率：—")
        self.res_info_lbl.setStyleSheet("color:#94a3b8; font-size:11px;")
        obj_lay.addWidget(self.res_info_lbl)
        lay.addWidget(obj_box)

        # 1. 原生硬件光栅参数（256 级真灰度 / FM 调频 / 45° AM 调幅 / Dot-Gain 补偿 / 行距 / 过冲 / 回差）
        ras_box = QGroupBox("位图硬件光栅与加网参数 (256级 / FM调频 / 45°AM)")
        rform = QFormLayout(ras_box)
        rform.setSpacing(5)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(4)
        self.raster_mode_combo = QComboBox()
        for label, key in RASTER_MODE_CHOICES:
            self.raster_mode_combo.addItem(label, key)
        self.raster_mode_combo.currentIndexChanged.connect(self._on_raster_mode_changed)
        self.halftone_preview_btn = QPushButton("1:1 网点预览…")
        self.halftone_preview_btn.setToolTip("打开原图 vs 实时加网/0.10mm 光斑烧蚀模拟对比弹窗，支持滚轮放大查看单个网点")
        self.halftone_preview_btn.setEnabled(False)
        self.halftone_preview_btn.clicked.connect(self._open_halftone_preview)
        mode_row.addWidget(self.raster_mode_combo, 1)
        mode_row.addWidget(self.halftone_preview_btn)
        rform.addRow("灰度/加网:", mode_row)

        # 预处理紧凑调节行：Gamma / Dot-Gain 网点扩大补偿 / USM 锐化
        pre_row = QHBoxLayout()
        pre_row.setSpacing(4)
        self.gamma_spin = QDoubleSpinBox()
        self.gamma_spin.setRange(0.40, 2.50)
        self.gamma_spin.setSingleStep(0.05)
        self.gamma_spin.setDecimals(2)
        self.gamma_spin.setValue(1.00)
        self.gamma_spin.setPrefix("γ ")
        self.gamma_spin.setToolTip("Gamma 中间调校正（>1.0 提亮中间调对抗激光木材/纸板偏黑）")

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

        for sp in (self.gamma_spin, self.dot_gain_spin, self.sharpen_spin):
            pre_row.addWidget(sp)
        rform.addRow("预处理:", pre_row)

        # 条件联动区：二值阈值（仅 threshold 显示）
        self.threshold_row_w = QWidget()
        th_lay = QHBoxLayout(self.threshold_row_w)
        th_lay.setContentsMargins(0, 0, 0, 0)
        th_lay.setSpacing(6)
        self.threshold_spin = QSpinBox()
        self.threshold_spin.setRange(1, 254)
        self.threshold_spin.setValue(128)
        self.threshold_spin.setPrefix("二值阈值 ")
        th_lay.addWidget(self.threshold_spin)
        th_lay.addStretch()
        self.threshold_row_w.setVisible(False)
        rform.addRow(self.threshold_row_w)

        # 条件联动区：FM 等方网格开关（仅 FM 模式显示）
        self.fm_isotropic_chk = QCheckBox("FM 按行距等方网格（防 50µm 孤立点重叠糊黑 · 推荐）")
        self.fm_isotropic_chk.setChecked(True)
        self.fm_isotropic_chk.toggled.connect(self._update_res_info_label)
        self.fm_isotropic_chk.setVisible(False)
        rform.addRow(self.fm_isotropic_chk)

        # 条件联动区：AM 网屏参数（仅 AM 模式显示）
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

        self.am_angle_spin = QDoubleSpinBox()
        self.am_angle_spin.setRange(0.0, 90.0)
        self.am_angle_spin.setSingleStep(5.0)
        self.am_angle_spin.setDecimals(1)
        self.am_angle_spin.setValue(45.0)
        self.am_angle_spin.setPrefix("网角 ")
        self.am_angle_spin.setSuffix("°")

        am_lay.addWidget(self.am_lpi_spin)
        am_lay.addWidget(self.am_angle_spin)
        self.am_row_w.setVisible(False)
        rform.addRow(self.am_row_w)

        self.preserve_native_res_chk = QCheckBox("保持原图分辨率（沿扫描轴最高 50 µm / 508 DPI）")
        self.preserve_native_res_chk.setChecked(True)
        self.preserve_native_res_chk.setToolTip("开启后沿扫描轴尽量保留导入图片的原始像素密度（AM 自动提升至 50 µm，单行上限 2240 px）")
        self.preserve_native_res_chk.toggled.connect(self._update_res_info_label)
        rform.addRow(self.preserve_native_res_chk)

        # 3A 孤岛式智能分区光栅（跳过大片空白，支持合并间距调节）
        island_row = QHBoxLayout()
        island_row.setSpacing(6)
        self.island_mode_chk = QCheckBox("孤岛智能分区扫描（跳过空白）")
        self.island_mode_chk.setChecked(False)
        self.island_mode_chk.setToolTip("对分离图文/多图排版自动分岛逐块扫描并 TSP 排序，大幅跳过中间空白且零拼接缝")
        self.island_gap_spin = QDoubleSpinBox()
        self.island_gap_spin.setRange(2.0, 20.0)
        self.island_gap_spin.setSingleStep(1.0)
        self.island_gap_spin.setDecimals(1)
        self.island_gap_spin.setValue(6.0)
        self.island_gap_spin.setPrefix("合并间距 ")
        self.island_gap_spin.setSuffix(" mm")
        self.island_gap_spin.setEnabled(False)
        self.island_mode_chk.toggled.connect(self.island_gap_spin.setEnabled)
        island_row.addWidget(self.island_mode_chk, 1)
        island_row.addWidget(self.island_gap_spin)
        rform.addRow(island_row)

        ras_row = QHBoxLayout()
        self.line_interval_spin = QDoubleSpinBox()
        self.line_interval_spin.setRange(0.05, 0.50)
        self.line_interval_spin.setSingleStep(0.05)
        self.line_interval_spin.setValue(0.15)
        self.line_interval_spin.setPrefix("行距 ")
        self.line_interval_spin.setSuffix(" mm")
        self.line_interval_spin.valueChanged.connect(self._update_res_info_label)

        self.overscan_spin = QDoubleSpinBox()
        self.overscan_spin.setRange(1.0, 15.0)
        self.overscan_spin.setSingleStep(0.5)
        self.overscan_spin.setValue(6.0)
        self.overscan_spin.setPrefix("过冲 ")
        self.overscan_spin.setSuffix(" mm")

        self.backlash_spin = QDoubleSpinBox()
        self.backlash_spin.setRange(0.0, 3.0)
        self.backlash_spin.setSingleStep(0.05)
        self.backlash_spin.setDecimals(2)
        self.backlash_spin.setValue(0.00)
        self.backlash_spin.setPrefix("回差 ")
        self.backlash_spin.setSuffix(" mm")

        for sp in (self.line_interval_spin, self.overscan_spin, self.backlash_spin):
            ras_row.addWidget(sp)
        rform.addRow(ras_row)

        self.raster_scan_axis_combo = QComboBox()
        self.raster_scan_axis_combo.addItem("沿 X 轴横向扫描 (默认)", "x")
        self.raster_scan_axis_combo.addItem("沿 Y 轴纵向扫描 (抑制 X 轴微振)", "y")
        self.raster_scan_axis_combo.currentIndexChanged.connect(self._on_scan_axis_changed)
        rform.addRow("扫描轴向:", self.raster_scan_axis_combo)

        self.raster_scan_dir_combo = QComboBox()
        self.raster_scan_dir_combo.addItem("单向高精度 (消波浪/零回差 · 推荐)", False)
        self.raster_scan_dir_combo.addItem("双向扫描 (更快)", True)
        self.raster_scan_dir_combo.currentIndexChanged.connect(self._update_raster_ghost_hint)
        self.backlash_spin.valueChanged.connect(self._update_raster_ghost_hint)
        rform.addRow("扫描方向:", self.raster_scan_dir_combo)

        self.raster_ghost_hint = QLabel(
            "提示：当前为「双向扫描」且回差为 0.00 mm。若实机出现重影，请先点击顶部「双向对齐标尺」"
            "在 40 mm/s 下标定基准相位延迟 RLAG（其余速度固件自动适配），精细图优先用「单向高精度」。"
        )
        self.raster_ghost_hint.setWordWrap(True)
        self.raster_ghost_hint.setStyleSheet(
            "background:#451a03; color:#fde68a; border:1px solid #d97706; border-radius:5px; padding:5px 8px; font-size:11px;"
        )
        self.raster_ghost_hint.setVisible(False)
        rform.addRow(self.raster_ghost_hint)
        lay.addWidget(ras_box)

        # 2. 40W 材料与内容工艺参数
        mat_box = QGroupBox("40W 料板档案 × 内容类型动态调光")
        form = QFormLayout(mat_box)
        form.setSpacing(5)
        self.mat_combo = QComboBox()
        self.mat_combo.addItems(get_material_names())
        self.mat_combo.currentTextChanged.connect(self._apply_material_defaults)
        form.addRow("料板材质:", self.mat_combo)

        self.content_combo = QComboBox()
        for key, info in CONTENT_TYPES.items():
            self.content_combo.addItem(info["label"], key)
        self.content_combo.setCurrentIndex(1)
        self.content_combo.currentIndexChanged.connect(self._apply_material_defaults)
        form.addRow("内容类型:", self.content_combo)

        self.pwr_spin = QSpinBox(); self.pwr_spin.setRange(0, 1000); self.pwr_spin.setSuffix(" ‰ (×0.04W)")
        self.min_pwr_spin = QSpinBox(); self.min_pwr_spin.setRange(0, 1000); self.min_pwr_spin.setSuffix(" ‰")
        self.spd_spin = QDoubleSpinBox(); self.spd_spin.setRange(0.5, 100.0); self.spd_spin.setSuffix(" mm/s")
        self.passes_spin = QSpinBox(); self.passes_spin.setRange(1, 10)
        self.z_step_spin = QDoubleSpinBox(); self.z_step_spin.setRange(0.0, 10.0); self.z_step_spin.setSingleStep(0.5); self.z_step_spin.setSuffix(" mm")

        form.addRow("基准功率:", self.pwr_spin)
        form.addRow("拐角底限:", self.min_pwr_spin)
        form.addRow("加工速度:", self.spd_spin)
        form.addRow("加工遍数:", self.passes_spin)
        form.addRow("逐遍下沉:", self.z_step_spin)
        lay.addWidget(mat_box)

        # 3. 打印前选项：料高模式 + 本次延时摄影开关（严格默认关闭）
        opt_box = QGroupBox("打印前选项（料高 & 延时摄影）")
        oform = QFormLayout(opt_box)
        oform.setSpacing(5)
        self.z_mode_combo = QComboBox()
        self.z_mode_combo.addItem("自动多触测高对焦 (auto_probe)", "auto_probe")
        self.z_mode_combo.addItem("沿用已锁存手动焦面 (manual_direct)", "manual_direct")
        self.z_mode_combo.addItem("按料板厚度推算焦面 (manual_thickness)", "manual_thickness")
        oform.addRow("定料高模式:", self.z_mode_combo)

        self.thick_spin = QDoubleSpinBox(); self.thick_spin.setRange(0.0, 55.5); self.thick_spin.setValue(3.0); self.thick_spin.setSuffix(" mm")
        oform.addRow("料板厚度:", self.thick_spin)

        tl_row = QHBoxLayout()
        self.timelapse_chk = QCheckBox("开启本次延时摄影（默认关闭）")
        self.timelapse_chk.setChecked(False)
        self.timelapse_iv_combo = QComboBox()
        for sec in (5, 15, 30, 60):
            self.timelapse_iv_combo.addItem(f"每 {sec} 秒", sec)
        self.timelapse_iv_combo.setEnabled(False)
        self.timelapse_chk.toggled.connect(self.timelapse_iv_combo.setEnabled)
        tl_row.addWidget(self.timelapse_chk)
        tl_row.addWidget(self.timelapse_iv_combo)
        oform.addRow(tl_row)
        lay.addWidget(opt_box)
        lay.addStretch()

        scroll.setWidget(w)
        outer_lay.addWidget(scroll, 1)

        # 底部常驻下发按钮（越界时强制禁用）
        foot = QWidget()
        flay = QVBoxLayout(foot)
        flay.setContentsMargins(6, 4, 6, 4)
        flay.setSpacing(5)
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

    # ======================== 多图列表、变换、裁剪与围栏联动 ========================

    def _set_status_msg(self, msg: str) -> None:
        self.footer_lbl.setText(msg)

    def _apply_material_defaults(self) -> None:
        mat = self.mat_combo.currentText()
        ctype = self.content_combo.currentData() or "vector_engrave"
        proc = resolve_process(mat, ctype)
        self.pwr_spin.setMaximum(proc.p_cap_permille)
        self.pwr_spin.setValue(proc.power_permille)
        self.min_pwr_spin.setValue(proc.min_power_permille)
        self.spd_spin.setValue(proc.speed_mm_s)
        self.passes_spin.setValue(proc.passes)
        self.z_step_spin.setValue(proc.z_step_mm)
        self.thick_spin.setValue(proc.thickness_mm)

    def _refresh_object_list(self) -> None:
        self.object_list.blockSignals(True)
        self.object_list.clear()
        sel = self.canvas.selected_object()
        sel_row = -1
        for idx, obj in enumerate(self.canvas.objects):
            ew, eh = obj.effective_size_mm()
            if obj.kind == "raster":
                pw, ph = obj.src_resolution_px()
                tag = f"[图 {pw}×{ph}px]"
            elif obj.kind == "preset_raster":
                tag = "[标尺]"
            else:
                tag = f"[矢量 {len(obj.raw_paths)}段]"
            it = QListWidgetItem(f"{idx + 1}. {tag} {obj.name} ({ew:.1f}×{eh:.1f}mm)")
            it.setData(Qt.UserRole, obj.obj_id)
            self.object_list.addItem(it)
            if sel is not None and obj.obj_id == sel.obj_id:
                sel_row = idx
        if sel_row >= 0:
            self.object_list.setCurrentRow(sel_row)
        self.object_list.blockSignals(False)
        self._sync_selected_controls(sel)

    def _on_object_list_row_changed(self, row: int) -> None:
        if row < 0 or row >= self.object_list.count():
            return
        it = self.object_list.item(row)
        oid = it.data(Qt.UserRole) if it is not None else None
        if oid:
            self.canvas.select_object(oid)

    def _on_canvas_selection_changed(self, obj: CanvasObject | None) -> None:
        self._refresh_object_list()
        self._sync_selected_controls(obj)

    def _sync_selected_controls(self, sel: CanvasObject | None) -> None:
        self._syncing_transform = True
        is_raster = sel is not None and sel.kind == "raster"
        for sp in (self.crop_l_spin, self.crop_t_spin, self.crop_r_spin, self.crop_b_spin):
            sp.setEnabled(is_raster)
        self.crop_mode_btn.setEnabled(is_raster)
        self.reset_crop_btn.setEnabled(is_raster)
        self.vectorize_btn.setEnabled(is_raster)
        self.cross_hatch_btn.setEnabled(is_raster)
        self.hybrid_comic_btn.setEnabled(is_raster)
        self.halftone_preview_btn.setEnabled(self.canvas.get_selected_raster_source() is not None)
        if not is_raster and self.crop_mode_btn.isChecked():
            self.crop_mode_btn.setChecked(False)
            self.crop_mode_btn.setText("裁剪图片")

        if sel is not None:
            bx0, by0, bx1, by1 = sel.bounds_mm()
            self.x_spin.setValue(round(bx0, 2))
            self.y_spin.setValue(round(by0, 2))
            self.w_spin.setValue(round(max(1.0, bx1 - bx0), 2))
            self.h_spin.setValue(round(max(1.0, by1 - by0), 2))
            self.scale_spin.setValue(round(sel.scale_x, 2))
            self.rot_spin.setValue(round(sel.rotation_deg, 1))
            self.lock_aspect_chk.setChecked(bool(sel.lock_aspect))
            if is_raster:
                l, t, r, b = sel.crop_box
                self.crop_l_spin.setValue(int(round(l * 100)))
                self.crop_t_spin.setValue(int(round(t * 100)))
                self.crop_r_spin.setValue(int(round(r * 100)))
                self.crop_b_spin.setValue(int(round(b * 100)))
        self._syncing_transform = False
        self._update_res_info_label()

    def _update_res_info_label(self) -> None:
        sel = self.canvas.selected_object()
        if sel is None or sel.kind != "raster":
            self.res_info_lbl.setText(f"画布共 {len(self.canvas.objects)} 个对象（选中位图可查看原生分辨率与有效 DPI）")
            return
        src_w, src_h = sel.src_resolution_px()
        ew, eh = sel.effective_size_mm()
        axis = self.raster_scan_axis_combo.currentData() or "x"
        mode = str(self.raster_mode_combo.currentData() or "grayscale_256").lower()
        step_mm = self.line_interval_spin.value()
        scan_mm = eh if axis == "y" else ew
        src_scan = src_h if axis == "y" else src_w
        hw_max = max(2, min(2240, int((scan_mm * 1000.0) // 50)))
        base_n = max(2, min(2240, int(round(scan_mm / step_mm))))
        if is_fm_mode(mode) and self.fm_isotropic_chk.isChecked():
            eff_px = base_n
        elif is_am_mode(mode) and self.preserve_native_res_chk.isChecked():
            eff_px = max(base_n, hw_max)
        elif self.preserve_native_res_chk.isChecked():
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
            if sel.kind == "raster":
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
        if self._syncing_transform:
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
        dlg = VectorizeDialog(
            img,
            eff_w,
            eff_h,
            speed_mm_s=self.spd_spin.value(),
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
            )
            st = dlg.result_stats
            verb = "原位替换为" if is_replace else "原位叠加"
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
        dlg = CrossHatchDialog(
            img,
            eff_w,
            eff_h,
            base_power_permille=self.pwr_spin.value(),
            speed_mm_s=self.spd_spin.value(),
            parent=self,
        )
        if dlg.exec() == CrossHatchDialog.Accepted and dlg.result_paths:
            is_replace = dlg.result_action == "replace"
            self.canvas.add_aligned_vector_paths(
                dlg.result_paths,
                ref_obj,
                name=f"{ref_obj.name}_45°排线",
                replace_ref=is_replace,
            )
            st = dlg.result_stats
            verb = "原位替换为" if is_replace else "原位叠加"
            self._set_status_msg(
                f"已{verb} 45° 艺术排线：{st.get('path_count', len(dlg.result_paths))} 条斜线"
                f"（总长 {st.get('total_length_mm', 0):.1f} mm，功率已按交叉热叠加折减至 {st.get('recommended_power_permille')}‰）"
            )

    def _open_hybrid_comic_dialog(self) -> None:
        src = self.canvas.get_selected_raster_source()
        if src is None:
            QMessageBox.information(self, "暂无位图", "请先导入或选中一张位图，再使用「先勾线后上色」混合模式。")
            return
        ref_obj, img, eff_w, eff_h = src
        dlg = HybridComicDialog(
            img,
            eff_w,
            eff_h,
            base_power_permille=self.pwr_spin.value(),
            speed_mm_s=self.spd_spin.value(),
            parent=self,
        )
        if dlg.exec() == HybridComicDialog.Accepted:
            cfg = dlg.current_config()
            if cfg.fill_mode == "cross_hatch":
                combined = list(dlg.result_fill_paths) + list(dlg.result_outline_paths)
                if combined:
                    self.canvas.add_aligned_vector_paths(
                        combined,
                        ref_obj,
                        name=f"{ref_obj.name}_勾线排线混合",
                        replace_ref=True,
                    )
                    self._set_status_msg(
                        f"已生成纯矢量混合排版：主墨线 {len(dlg.result_outline_paths)} 条 + 45° 排线 {len(dlg.result_fill_paths)} 条"
                    )
            else:
                # 光栅上色 + 矢量勾线：先用淡化阴影图更新原位图对象，再原位叠加 hybrid_outline 矢量层，并自动开启孤岛扫描
                if cfg.mask_outline_from_fill and dlg.result_fill_image is not None:
                    self.canvas.update_raster_object_image(
                        ref_obj,
                        dlg.result_fill_image,
                        eff_w,
                        eff_h,
                        new_name=f"{ref_obj.name}_阴影底图",
                    )
                if dlg.result_outline_paths:
                    self.canvas.add_aligned_vector_paths(
                        dlg.result_outline_paths,
                        ref_obj,
                        name=f"{ref_obj.name}_主墨线层",
                        replace_ref=False,
                    )
                self.island_mode_chk.setChecked(True)
                self._set_status_msg(
                    f"已生成「先勾线后上色」混合排版：阴影底图 + 主墨线 {len(dlg.result_outline_paths)} 条矢量路径（已自动开启孤岛跳空白扫描）"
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
            self.oob_banner.setText(f"✓ {result.summary}")
            self.oob_banner.setStyleSheet("background:#064e3b; color:#a7f3d0; padding:7px 12px; border-radius:6px; font-weight:700;")
        else:
            self.oob_banner.setText(f"✕ {result.summary}（越界路径已加粗标红，下发按钮已锁定）")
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
            self.content_combo.setCurrentIndex(0)
            for path in paths_sel:
                stem = Path(path).stem
                self.design_name = stem if len(self.canvas.objects) == 0 else f"{self.design_name}+{stem}"
                self.canvas.add_raster_image(path, width_mm=60.0, name=stem)
            self._set_status_msg(
                f"已添加 {len(paths_sel)} 张位图至画布（当前共 {len(self.canvas.objects)} 个对象，256 级真灰度 + 原图分辨率保持）"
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

    def _on_dot_gain_changed(self, _val: int) -> None:
        if not self._syncing_transform:
            self._dot_gain_user_edited = True

    def _on_raster_mode_changed(self) -> None:
        mode = str(self.raster_mode_combo.currentData() or "grayscale_256").lower()
        self.threshold_row_w.setVisible(mode == "threshold")
        self.fm_isotropic_chk.setVisible(is_fm_mode(mode))
        self.am_row_w.setVisible(is_am_mode(mode))
        # FM/AM 模式下自动推荐 15% Dot-Gain（若用户尚未手动改过）
        if not self._dot_gain_user_edited:
            self._syncing_transform = True
            self.dot_gain_spin.setValue(15 if (is_fm_mode(mode) or is_am_mode(mode)) else 0)
            self._syncing_transform = False
        self._update_res_info_label()

    def _current_preprocess_cfg(self) -> HalftonePreprocessConfig | None:
        gamma = float(self.gamma_spin.value())
        dg = float(self.dot_gain_spin.value()) * 0.01
        sh = float(self.sharpen_spin.value())
        br = int(self._halftone_brightness)
        co = float(self._halftone_contrast)
        mode = str(self.raster_mode_combo.currentData() or "grayscale_256").lower()
        is_default = (
            abs(gamma - 1.0) < 1e-4
            and dg < 1e-4
            and sh < 1e-4
            and br == 0
            and abs(co - 1.0) < 1e-4
        )
        if is_default and mode in ("grayscale_256", "grayscale_16", "threshold"):
            return None
        return HalftonePreprocessConfig(
            gamma=gamma,
            dot_gain=dg,
            sharpen_amount=sh,
            brightness=br,
            contrast=co,
            white_clip=247,
        )

    def _open_halftone_preview(self) -> None:
        src = self.canvas.get_selected_raster_source()
        if src is None:
            QMessageBox.information(self, "暂无位图", "请先导入或选中一张位图，再打开 1:1 网点预览。")
            return
        _obj, img, eff_w, eff_h = src
        dlg = HalftonePreviewDialog(
            img,
            eff_w,
            eff_h,
            dither_mode=str(self.raster_mode_combo.currentData() or "grayscale_256"),
            line_interval_mm=self.line_interval_spin.value(),
            preserve_native_res=self.preserve_native_res_chk.isChecked(),
            scan_axis=str(self.raster_scan_axis_combo.currentData() or "x"),
            preprocess_cfg=self._current_preprocess_cfg() or HalftonePreprocessConfig(),
            threshold=self.threshold_spin.value(),
            am_lpi=self.am_lpi_spin.value(),
            am_angle_deg=self.am_angle_spin.value(),
            fm_isotropic=self.fm_isotropic_chk.isChecked(),
            parent=self,
        )
        if dlg.exec() == HalftonePreviewDialog.Accepted:
            p = dlg.selected_params()
            self._syncing_transform = True
            idx = self.raster_mode_combo.findData(p["dither_mode"])
            if idx >= 0:
                self.raster_mode_combo.setCurrentIndex(idx)
            self.line_interval_spin.setValue(p["line_interval_mm"])
            self.preserve_native_res_chk.setChecked(p["preserve_native_res"])
            self.fm_isotropic_chk.setChecked(p["fm_isotropic"])
            self.threshold_spin.setValue(p["threshold"])
            self.am_lpi_spin.setValue(p["am_lpi"])
            self.am_angle_spin.setValue(p["am_angle_deg"])
            pre: HalftonePreprocessConfig = p["preprocess_cfg"]
            self.gamma_spin.setValue(pre.gamma)
            self.dot_gain_spin.setValue(int(round(pre.dot_gain * 100.0)))
            self.sharpen_spin.setValue(pre.sharpen_amount)
            self._halftone_brightness = pre.brightness
            self._halftone_contrast = pre.contrast
            self._dot_gain_user_edited = True
            self._syncing_transform = False
            self._on_raster_mode_changed()
            self._set_status_msg(f"已应用 1:1 网点预览参数（模式 {p['dither_mode']}，Dot-Gain {int(round(pre.dot_gain*100))}%，Gamma {pre.gamma:.2f}）")

    def _update_raster_ghost_hint(self) -> None:
        is_bidir = bool(self.raster_scan_dir_combo.currentData())
        zero_backlash = self.backlash_spin.value() < 0.005
        self.raster_ghost_hint.setVisible(is_bidir and zero_backlash)

    def _on_scan_axis_changed(self) -> None:
        self._update_res_info_label()
        if self.canvas.has_preset_raster():
            self.load_bidir_calibration()

    def load_bidir_calibration(self) -> None:
        axis = self.raster_scan_axis_combo.currentData() or "y"
        spd = max(10.0, min(100.0, float(self.spd_spin.value())))
        pwr = max(80, min(1000, int(self.pwr_spin.value())))
        rows, cfg, labels = generate_bidir_calibration_pattern(
            origin_x_mm=25.0,
            origin_y_mm=25.0,
            scan_axis=axis,
            speed_mm_s=spd,
            power_permille=pwr,
            overscan_mm=self.overscan_spin.value(),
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

    # ======================== 切片打包与局域网下发 ========================

    def _build_current_layers(self) -> list[SliceLayerSpec]:
        paths = self.canvas.get_transformed_paths()
        ctype = self.content_combo.currentData() or "vector_engrave"
        by_layer: dict[str, list] = {}
        for vp in paths:
            by_layer.setdefault(vp.layer_id, []).append(vp)
        specs = []
        is_preset = self.canvas.has_preset_raster()
        for lid, plist in by_layer.items():
            if all(p.is_raster for p in plist):
                eff_type = "raster_engrave"
            elif ctype == "raster_engrave" and plist[0].content_type in CONTENT_TYPES:
                # 混合排版（光栅+矢量勾线/排线）时，保留矢量路径自身的雕刻内容类型
                eff_type = plist[0].content_type
            else:
                eff_type = ctype
            specs.append(
                SliceLayerSpec(
                    layer_id=lid,
                    content_type=eff_type,
                    paths=plist,
                    power_override=self.pwr_spin.value(),
                    speed_override=self.spd_spin.value(),
                    min_power_override=self.min_pwr_spin.value(),
                    passes_override=1 if is_preset else self.passes_spin.value(),
                    z_step_override=0.0 if is_preset else self.z_step_spin.value(),
                )
            )
        return specs

    def _build_z_policy(self) -> dict:
        mode = self.z_mode_combo.currentData() or "auto_probe"
        return {
            "mode": mode,
            "thickness_mm": round(self.thick_spin.value(), 2),
            "z_step_mm": round(self.z_step_spin.value(), 2),
        }

    def _build_current_raster(self) -> tuple[list, dict]:
        if not self.canvas.has_raster_image():
            return [], {}
        return self.canvas.get_transformed_raster_rows(
            line_interval_mm=self.line_interval_spin.value(),
            dither_mode=self.raster_mode_combo.currentData() or "grayscale_256",
            overscan_mm=self.overscan_spin.value(),
            backlash_mm=self.backlash_spin.value(),
            power_permille=self.pwr_spin.value(),
            speed_mm_s=self.spd_spin.value(),
            bidirectional=bool(self.raster_scan_dir_combo.currentData()),
            scan_axis=self.raster_scan_axis_combo.currentData() or "x",
            preserve_native_res=self.preserve_native_res_chk.isChecked(),
            threshold=self.threshold_spin.value(),
            preprocess_cfg=self._current_preprocess_cfg(),
            am_lpi=self.am_lpi_spin.value(),
            am_angle_deg=self.am_angle_spin.value(),
            fm_isotropic=self.fm_isotropic_chk.isChecked(),
            island_mode=self.island_mode_chk.isChecked(),
            island_gap_mm=self.island_gap_spin.value(),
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
            axis_tag = "列·Y扫" if rc.get("scan_axis") == "y" else "行·X扫"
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

        # 同步设备控制面板状态
        self.device_panel.update_from_status(data)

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
