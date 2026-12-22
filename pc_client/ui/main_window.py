"""PC 桌面切片与远程监控客户端主窗口（PySide6）。

核心特性：
  - 支持导入多张位图（256 级 8-bit 真灰度 + 原图分辨率保持 + 无损裁剪 + 自由缩放旋转）/ SVG / G-code / 测试网格 / 双向对齐标尺。
  - 无滑块专业 2D 画布：右键按住自由拖动画布、滚轮缩放、左键拖图移动与 8 手柄自由缩放/可视化裁剪、越界精确加粗标红。
  - 局域网 PC 远程设备控制（XY/Z 点动、直达、回零、定料高、排烟风扇、5% 弱光）与可视化/数值调节打印板安全围栏。
  - 局域网 mDNS 发现、6 位 PIN 配对、WS 10 Hz 实时状态同步、「仅加入队列」/「发送并自动打印」、实时摄像头监控与延时 MP4 下载。
"""
from __future__ import annotations

import datetime
import tempfile
import threading
import uuid
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPixmap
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
    QPlainTextEdit,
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

from pc_client import ensure_shared_mt_job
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
from pc_client.ui.artistic_fill_dialog import CrossHatchDialog, HybridComicDialog
from pc_client.ui.camera_panel import CameraMonitorPanel
from pc_client.ui.canvas import CanvasObject, PROCESS_SHORT_TAGS, SHAPE_LABELS, WorkspaceCanvas
from pc_client.ui.device_control_panel import DeviceControlPanel
from pc_client.ui.halftone_preview_dialog import HalftonePreviewDialog, RASTER_MODE_CHOICES
from pc_client.ui.theme import (
    ACCENT_AMBER,
    ACCENT_BLUE,
    ACCENT_CYAN,
    ACCENT_GREEN,
    ACCENT_RED,
    BG_INPUT,
    BG_PANEL,
    BG_SUBCARD,
    BORDER_SUBTLE,
    FONT_MONO,
    TEXT_MUTED,
    TEXT_PRIMARY,
    TEXT_SECONDARY,
    WEB_CONSOLE_STYLE,
    ApiConfigDialog,
    DeviceInfoDialog,
    JobThumbIcon,
    PanelCard,
    StatusDot,
    SubCard,
    ToggleSwitch,
    set_dynamic_prop,
)
from pc_client.ui.vectorize_dialog import VectorizeDialog

DARK_STYLE = WEB_CONSOLE_STYLE


class PcMainWindow(QMainWindow):
    """MT-Laser PC 桌面切片与远程监控主窗口（对齐网页端工业控制台视觉与双栏工作区）。"""

    wsStatusReceived = Signal(dict)
    wsEventReceived = Signal(dict)
    asyncMessage = Signal(str)
    discoveredEndpoint = Signal(str, int)
    uploadFinished = Signal()

    def __init__(self, host: str = "10.42.0.101", port: int = 8090, client: LanClient | None = None):
        super().__init__()
        self.setWindowTitle("MT Laser printer — 设备监控与 256 级激光切片控制中心")
        self.resize(1380, 860)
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
        self._active_api_dialog: ApiConfigDialog | None = None
        self._diag_logs: list[tuple[str, str, str]] = []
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

        # 保留原有连接控制属性供测试与接口配置弹窗双向复用
        self.host_edit = QLineEdit(f"{self.client.host}:{self.client.port}")
        self.host_edit.setVisible(False)
        self.discover_btn = QPushButton("扫描设备")
        self.discover_btn.setVisible(False)
        self.discover_btn.clicked.connect(self._discover_devices)
        self.pair_btn = QPushButton("PIN 配对连接")
        self.pair_btn.setVisible(False)
        self.pair_btn.clicked.connect(self._pair_and_connect)

        central = QWidget()
        self.setCentralWidget(central)
        main_lay = QVBoxLayout(central)
        main_lay.setContentsMargins(0, 0, 0, 0)
        main_lay.setSpacing(0)

        # ======================== 1. 网页同款顶部导航栏 (.topbar) ========================
        main_lay.addWidget(self._build_topbar())

        # ======================== 2. 主体双栏工作区 (.workspace-grid) ========================
        body_wrap = QWidget()
        body_lay = QVBoxLayout(body_wrap)
        body_lay.setContentsMargins(10, 10, 10, 6)
        body_lay.setSpacing(6)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)

        # ---- 左侧列：左上大视口卡片（2D 排版画布 / 实时画面切换） + 左下当前打印卡片 ----
        left_w = QWidget()
        left_lay = QVBoxLayout(left_w)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(10)

        left_lay.addWidget(self._build_viewport_card(), 1)
        left_lay.addWidget(self._build_current_job_card(), 0)
        split.addWidget(left_w)

        # ---- 右侧列：右上设备设置速览卡片（2×3 深灰子卡） + 右下多标签工作区 ----
        right_w = QWidget()
        right_lay = QVBoxLayout(right_w)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(10)

        right_lay.addWidget(self._build_quick_settings_card(), 0)
        right_lay.addWidget(self._build_right_tabs_card(), 1)
        right_w.setMinimumWidth(465)
        split.addWidget(right_w)
        split.setSizes([830, 520])
        body_lay.addWidget(split, 1)
        main_lay.addWidget(body_wrap, 1)

        # ======================== 3. 底部细状态栏 ========================
        self.footer_lbl = QLabel("就绪 · MT Laser printer 工业控制台 · 256 级真灰度切片 / 45°单电机斜扫 / 手绘矢量 / 局域网实时监控")
        self.footer_lbl.setMinimumWidth(0)
        self.footer_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.footer_lbl.setStyleSheet(
            f"background:#141518; color:{TEXT_MUTED}; font-size:11px; border-top:1px solid {BORDER_SUBTLE}; padding:3px 12px;"
        )
        main_lay.addWidget(self.footer_lbl)

        self.wsStatusReceived.connect(self._on_ws_status)
        self.wsEventReceived.connect(self._on_ws_event)
        self.asyncMessage.connect(self._set_status_msg)
        self.discoveredEndpoint.connect(self._apply_discovered_endpoint)
        self.uploadFinished.connect(self._on_upload_finished)
        self._append_diag_log("INFO", "MT-Laser Studio 已就绪，支持局域网 mDNS 发现与 6 位 PIN 配对连接")
        self._on_material_changed()
        self._refresh_object_list()

    # ======================== 顶部导航栏构建 ========================

    def _build_topbar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("topbar")
        bar.setFixedHeight(46)
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(12, 0, 12, 0)
        lay.setSpacing(8)

        # 刷新/重连按钮
        self.top_refresh_btn = QPushButton("刷新")
        self.top_refresh_btn.setProperty("iconBtn", True)
        self.top_refresh_btn.setToolTip("刷新设备状态或重新连接 RDK")
        self.top_refresh_btn.clicked.connect(self._on_top_refresh_clicked)
        lay.addWidget(self.top_refresh_btn)

        # 设备状态胶囊（圆点 + 设备ID + 连接徽章）
        dev_tab = QFrame()
        dev_tab.setObjectName("deviceTab")
        dev_tab.setFixedHeight(30)
        dt_lay = QHBoxLayout(dev_tab)
        dt_lay.setContentsMargins(9, 0, 8, 0)
        dt_lay.setSpacing(8)
        self.conn_dot = StatusDot("idle")
        self.top_device_id = QLabel(self.client.device_id or "MT_LP_F407VG_01")
        self.top_device_id.setObjectName("topDeviceId")
        self.conn_badge = QLabel("未连接")
        self.conn_badge.setObjectName("connBadge")
        set_dynamic_prop(self.conn_badge, "state", "idle")
        dt_lay.addWidget(self.conn_dot)
        dt_lay.addWidget(self.top_device_id)
        dt_lay.addWidget(self.conn_badge)
        lay.addWidget(dev_tab)

        # 快捷遥测条（竖线分隔：X / Y / Z / 状态）
        vsep1 = QFrame()
        vsep1.setFixedSize(1, 16)
        vsep1.setStyleSheet(f"background:{BORDER_SUBTLE};")
        lay.addWidget(vsep1)

        strip = QHBoxLayout()
        strip.setSpacing(9)
        self.strip_x_lbl = self._make_strip_kv("X", "0.0")
        self.strip_y_lbl = self._make_strip_kv("Y", "0.0")
        self.strip_z_lbl = self._make_strip_kv("Z", "0.0")
        self.strip_state_lbl = QLabel("IDLE")
        self.strip_state_lbl.setStyleSheet(
            f"color:{ACCENT_GREEN}; font-family:{FONT_MONO}; font-size:12px; font-weight:700;"
        )
        for w_kv in (self.strip_x_lbl, self.strip_y_lbl, self.strip_z_lbl):
            strip.addWidget(w_kv)
        st_wrap = QWidget()
        st_l = QHBoxLayout(st_wrap)
        st_l.setContentsMargins(0, 0, 0, 0)
        st_l.setSpacing(4)
        st_k = QLabel("状态")
        st_k.setStyleSheet(f"color:{TEXT_MUTED}; font-size:11px;")
        st_l.addWidget(st_k)
        st_l.addWidget(self.strip_state_lbl)
        strip.addWidget(st_wrap)
        lay.addLayout(strip)

        lay.addStretch(1)

        # 快捷图稿导入按钮组（顶栏极简：+ 位图 + 矢量/预设▾，同时保留所有单测兼容属性）
        self.import_img_btn = QPushButton("+ 位图")
        self.import_img_btn.setProperty("btnVariant", "ghost")
        self.import_img_btn.setToolTip("支持一次多选或连续导入多张图片同台自由排版（256 级真灰度）")
        self.import_img_btn.clicked.connect(self._import_raster)

        self.import_svg_btn = QPushButton("+ SVG")
        self.import_svg_btn.setVisible(False)
        self.import_svg_btn.clicked.connect(self._import_svg)

        self.import_gc_btn = QPushButton("+ G-code")
        self.import_gc_btn.setVisible(False)
        self.import_gc_btn.clicked.connect(self._import_gcode)

        self.test_grid_btn = QPushButton("40W 测试网格")
        self.test_grid_btn.setVisible(False)
        self.test_grid_btn.clicked.connect(self.load_test_grid)
        self.bidir_calib_btn = QPushButton("双向对齐标尺")
        self.bidir_calib_btn.setVisible(False)
        self.bidir_calib_btn.clicked.connect(self.load_bidir_calibration)

        self.preset_menu_btn = QPushButton("+ 矢量/预设")
        self.preset_menu_btn.setProperty("btnVariant", "ghost")
        self.preset_menu_btn.setToolTip("导入 SVG / G-code，或加载 40W 测试网格与双向游标对齐标尺")
        p_menu = QMenu(self)
        p_menu.addAction("导入 SVG 矢量图…", self._import_svg)
        p_menu.addAction("导入 GRBL G-code…", self._import_gcode)
        p_menu.addAction("导入 .mtjob 切片包…", self._import_mtjob)
        p_menu.addSeparator()
        p_menu.addAction("40W 功率-速度测试网格", self.load_test_grid)
        p_menu.addAction("双向游标对齐标尺 (RLAG 校准)", self.load_bidir_calibration)
        self.preset_menu_btn.setMenu(p_menu)

        lay.addWidget(self.import_img_btn)
        lay.addWidget(self.preset_menu_btn)

        vsep2 = QFrame()
        vsep2.setFixedSize(1, 16)
        vsep2.setStyleSheet(f"background:{BORDER_SUBTLE};")
        lay.addWidget(vsep2)

        # 急停按钮（复刻 .btn-estop）
        self.estop_btn = QPushButton("ESTOP 急停")
        self.estop_btn.setObjectName("estop")
        self.estop_btn.setToolTip("立即急停所有电机并关闭激光 (ESTOP)")
        self.estop_btn.clicked.connect(self._send_estop)
        lay.addWidget(self.estop_btn)

        # 顶栏右侧链接：接口配置 / 设备信息
        self.api_cfg_btn = QPushButton("接口配置")
        self.api_cfg_btn.setProperty("topbarLink", True)
        self.api_cfg_btn.setToolTip("配置 RDK 局域网地址、自动扫描与 6 位 PIN 配对连接")
        self.api_cfg_btn.clicked.connect(self._open_api_config_dialog)
        lay.addWidget(self.api_cfg_btn)

        self.dev_info_btn = QPushButton("设备信息")
        self.dev_info_btn.setProperty("topbarLink", True)
        self.dev_info_btn.setToolTip("查看硬件参数、焦面基准与实时遥测快照")
        self.dev_info_btn.clicked.connect(self._open_device_info_dialog)
        lay.addWidget(self.dev_info_btn)

        return bar

    @staticmethod
    def _make_strip_kv(key: str, val: str) -> QWidget:
        w = QWidget()
        l = QHBoxLayout(w)
        l.setContentsMargins(0, 0, 0, 0)
        l.setSpacing(4)
        lk = QLabel(key)
        lk.setStyleSheet(f"color:{TEXT_MUTED}; font-size:11px;")
        lv = QLabel(val)
        lv.setObjectName("stripVal")
        lv.setStyleSheet(f"color:{TEXT_PRIMARY}; font-family:{FONT_MONO}; font-size:12px; font-weight:600;")
        l.addWidget(lk)
        l.addWidget(lv)
        w._val_label = lv  # type: ignore[attr-defined]
        return w

    # ======================== 左上卡片：2D 排版画布 / 实时画面切换 ========================

    def _build_viewport_card(self) -> PanelCard:
        card = PanelCard()
        lay = QVBoxLayout(card)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # 面板头部（复刻 .panel-header）
        head = QFrame()
        head.setObjectName("panelHeader")
        head.setFixedHeight(40)
        hlay = QHBoxLayout(head)
        hlay.setContentsMargins(12, 0, 10, 0)
        hlay.setSpacing(8)

        self.viewport_title_lbl = QLabel("2D 排版工作台")
        self.viewport_title_lbl.setObjectName("panelTitle")
        hlay.addWidget(self.viewport_title_lbl)
        hlay.addStretch(1)

        # 分段切换胶囊：2D 排版画布 | 实时画面
        seg_box = QFrame()
        seg_box.setObjectName("segContainer")
        seg_lay = QHBoxLayout(seg_box)
        seg_lay.setContentsMargins(2, 2, 2, 2)
        seg_lay.setSpacing(2)
        self.viewport_seg_group = QButtonGroup(self)
        self.viewport_seg_group.setExclusive(True)
        self.btn_view_canvas = QPushButton("2D 排版画布")
        self.btn_view_camera = QPushButton("实时画面")
        for idx, b in enumerate((self.btn_view_canvas, self.btn_view_camera)):
            b.setCheckable(True)
            b.setProperty("segBtn", True)
            self.viewport_seg_group.addButton(b, idx)
            seg_lay.addWidget(b)
        self.btn_view_canvas.setChecked(True)
        self.btn_view_canvas.clicked.connect(lambda: self._switch_viewport_view(0))
        self.btn_view_camera.clicked.connect(lambda: self._switch_viewport_view(1))
        hlay.addWidget(seg_box)

        # 视口小图标按钮：HUD / 围栏 / 缩放 / 适应
        self.hud_toggle_btn = QPushButton("HUD")
        self.hud_toggle_btn.setCheckable(True)
        self.hud_toggle_btn.setChecked(True)
        self.hud_toggle_btn.setProperty("iconBtn", True)
        self.hud_toggle_btn.setToolTip("开关画布左上角悬浮坐标 HUD 叠加")
        self.hud_toggle_btn.toggled.connect(self._on_hud_toggled)

        self.edit_fence_quick_btn = QPushButton("调节围栏")
        self.edit_fence_quick_btn.setCheckable(True)
        self.edit_fence_quick_btn.setProperty("iconBtn", True)
        self.edit_fence_quick_btn.setToolTip("直接在画布拖拽绿色打印板围栏角点，并在「XYZ 与围栏」页同步保存到 RDK")
        self.edit_fence_quick_btn.clicked.connect(self._toggle_quick_fence_edit)

        self.zoom_out_btn = QPushButton("-")
        self.zoom_out_btn.setProperty("squareIcon", True)
        self.zoom_out_btn.setFixedSize(26, 24)
        self.zoom_out_btn.setToolTip("缩小画布（平板也可用双指捏合）")
        self.zoom_out_btn.clicked.connect(lambda: self.canvas.zoom_by(1.0 / 1.25))

        self.zoom_in_btn = QPushButton("+")
        self.zoom_in_btn.setProperty("squareIcon", True)
        self.zoom_in_btn.setFixedSize(26, 24)
        self.zoom_in_btn.setToolTip("放大画布（平板也可用双指张开）")
        self.zoom_in_btn.clicked.connect(lambda: self.canvas.zoom_by(1.25))

        self.fit_btn = QPushButton("适应台面")
        self.fit_btn.setProperty("iconBtn", True)
        self.fit_btn.clicked.connect(lambda: self.canvas.fit_bed())

        for b in (
            self.hud_toggle_btn,
            self.edit_fence_quick_btn,
            self.zoom_out_btn,
            self.zoom_in_btn,
            self.fit_btn,
        ):
            hlay.addWidget(b)
        lay.addWidget(head)

        # 视口内容栈：0 = 2D 排版画布 | 1 = 实时摄像头画面
        self.viewport_stack = QStackedWidget()

        # ---- 视图 0：2D 排版画布工作区 ----
        canvas_page = QWidget()
        cp_lay = QVBoxLayout(canvas_page)
        cp_lay.setContentsMargins(0, 0, 0, 0)
        cp_lay.setSpacing(0)

        # 顶部紧凑工具区（变换 + 图像加工 + 基础图形与手绘）
        tb_frame = QFrame()
        tb_frame.setObjectName("toolbarStrip")
        tb_lay = QVBoxLayout(tb_frame)
        tb_lay.setContentsMargins(10, 5, 10, 5)
        tb_lay.setSpacing(4)

        # 行 1：几何变换 + 图像处理快捷入口
        t_bar = QHBoxLayout()
        t_bar.setSpacing(4)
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

        for w_ctl in (self.x_spin, self.y_spin):
            w_ctl.setMaximumWidth(96)
            w_ctl.setMinimumWidth(0)
        for w_ctl in (self.w_spin, self.h_spin):
            w_ctl.setMaximumWidth(114)
            w_ctl.setMinimumWidth(0)
        for w_ctl in (self.scale_spin, self.rot_spin):
            w_ctl.setMaximumWidth(86)
            w_ctl.setMinimumWidth(0)
        for w_ctl in (self.x_spin, self.y_spin, self.w_spin, self.h_spin, self.lock_aspect_chk, self.scale_spin, self.rot_spin):
            t_bar.addWidget(w_ctl)
        t_bar.addStretch()
        tb_lay.addLayout(t_bar)

        # 行 2：基础图形与手绘画图工具条 + 图像转换快捷按钮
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
            ("round_rect", "圆角", "拖拽绘制圆角矩形（可随时调节圆角半径）"),
            ("ellipse", "圆/椭", "拖拽绘制圆或椭圆（按住 Shift 绘制正圆，弦高误差 <= 0.05 mm）"),
            ("triangle", "三角", "拖拽绘制闭合三角形"),
            ("polygon_reg", "多边", "拖拽绘制正多边形（3~16 边）"),
            ("star", "星形", "拖拽绘制五角星"),
            ("polyline", "折线", "连续点击添加顶点，靠近起点闭合，双击或点「完成折线」结束"),
            ("freehand", "手绘", "鼠标/平板手指/触控笔自由手绘，抬笔自动平滑抽稀为激光矢量"),
            ("eraser", "橡皮", "点击或划过矢量图形/手绘笔画精确擦除（支持撤销）"),
        )
        for mode_key, label, tip in tool_defs:
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setProperty("drawTool", True)
            btn.setMinimumWidth(0)
            btn.setToolTip(tip)
            if mode_key == "select":
                btn.setChecked(True)
            btn.clicked.connect(lambda _chk, m=mode_key: self._select_draw_tool(m))
            self.draw_tool_group.addButton(btn)
            self.tool_buttons[mode_key] = btn
            draw_bar.addWidget(btn)

        sep = QFrame()
        sep.setFixedSize(1, 16)
        sep.setStyleSheet(f"background:{BORDER_SUBTLE};")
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
        tb_lay.addLayout(draw_bar)

        # 行 3：图像加工快捷操作 + 绘图上下文子条
        draw_opt = QHBoxLayout()
        draw_opt.setSpacing(4)

        self.crop_mode_btn = QPushButton("裁剪图片")
        self.crop_mode_btn.setCheckable(True)
        self.crop_mode_btn.setProperty("btnVariant", "ghost")
        self.crop_mode_btn.setToolTip("选中位图后点击进入画布自由裁剪模式，直接拖动金色边角手柄无损裁剪")
        self.crop_mode_btn.clicked.connect(self._toggle_crop_mode)
        self.reset_crop_btn = QPushButton("重置裁剪")
        self.reset_crop_btn.setProperty("btnVariant", "ghost")
        self.reset_crop_btn.clicked.connect(self._reset_crop)
        self.vectorize_btn = QPushButton("转线雕")
        self.vectorize_btn.setProperty("btnVariant", "ghost")
        self.vectorize_btn.setToolTip("将选中位图提取为中心线单线或亚像素轮廓矢量")
        self.vectorize_btn.setEnabled(False)
        self.vectorize_btn.clicked.connect(self._open_vectorize_dialog)
        self.cross_hatch_btn = QPushButton("45°排线")
        self.cross_hatch_btn.setProperty("btnVariant", "ghost")
        self.cross_hatch_btn.setToolTip("利用 CoreXY ±45° 单电机零振动红利生成多级素描交叉排线")
        self.cross_hatch_btn.setEnabled(False)
        self.cross_hatch_btn.clicked.connect(self._open_cross_hatch_dialog)
        self.hybrid_comic_btn = QPushButton("先勾后涂")
        self.hybrid_comic_btn.setProperty("btnVariant", "ghost")
        self.hybrid_comic_btn.setToolTip("动漫/插画混合模式：矢量主墨线 + 淡化阴影光栅/排线上色")
        self.hybrid_comic_btn.setEnabled(False)
        self.hybrid_comic_btn.clicked.connect(self._open_hybrid_comic_dialog)

        for b in (
            self.crop_mode_btn,
            self.reset_crop_btn,
            self.vectorize_btn,
            self.cross_hatch_btn,
            self.hybrid_comic_btn,
        ):
            b.setMinimumWidth(0)
            draw_opt.addWidget(b)

        sep2 = QFrame()
        sep2.setFixedSize(1, 14)
        sep2.setStyleSheet(f"background:{BORDER_SUBTLE};")
        draw_opt.addWidget(sep2)

        self.draw_proc_combo = QComboBox()
        self.draw_proc_combo.addItem("新绘：线条雕刻", "vector_engrave")
        self.draw_proc_combo.addItem("新绘：折痕半切", "score_halfcut")
        self.draw_proc_combo.addItem("新绘：贯穿切割", "through_cut")
        self.draw_proc_combo.setMinimumWidth(0)
        self.draw_proc_combo.setToolTip("新绘制图形或手绘笔画的默认加工用途")
        self.draw_proc_combo.currentIndexChanged.connect(self._on_draw_proc_changed)
        draw_opt.addWidget(self.draw_proc_combo)

        # 手绘专用参数容器
        self.freehand_opt_w = QWidget()
        fh_lay = QHBoxLayout(self.freehand_opt_w)
        fh_lay.setContentsMargins(0, 0, 0, 0)
        fh_lay.setSpacing(4)
        self.fh_smooth_spin = QSpinBox()
        self.fh_smooth_spin.setRange(0, 5)
        self.fh_smooth_spin.setValue(2)
        self.fh_smooth_spin.setPrefix("平滑 ")
        self.fh_smooth_spin.valueChanged.connect(self._on_freehand_opt_changed)

        self.fh_close_spin = QDoubleSpinBox()
        self.fh_close_spin.setRange(0.0, 15.0)
        self.fh_close_spin.setSingleStep(1.0)
        self.fh_close_spin.setDecimals(1)
        self.fh_close_spin.setValue(3.0)
        self.fh_close_spin.setPrefix("自闭 ")
        self.fh_close_spin.setSuffix("mm")
        self.fh_close_spin.valueChanged.connect(self._on_freehand_opt_changed)

        self.fh_merge_chk = QCheckBox("合图")
        self.fh_merge_chk.setChecked(True)
        self.fh_merge_chk.toggled.connect(self._on_freehand_opt_changed)

        self.fh_new_sketch_btn = QPushButton("新起")
        self.fh_new_sketch_btn.setProperty("btnVariant", "ghost")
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
        self.draw_radius_spin.setPrefix("R ")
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

        # 折线/多边形触控完成操作区
        self.polyline_opt_w = QWidget()
        pl_lay = QHBoxLayout(self.polyline_opt_w)
        pl_lay.setContentsMargins(0, 0, 0, 0)
        pl_lay.setSpacing(4)
        self.pl_finish_open_btn = QPushButton("完成折线")
        self.pl_finish_open_btn.setProperty("btnVariant", "primarySm")
        self.pl_finish_open_btn.clicked.connect(lambda: self.canvas.finish_polyline(close_path=False))
        self.pl_finish_close_btn = QPushButton("闭合完成")
        self.pl_finish_close_btn.setProperty("btnVariant", "primarySm")
        self.pl_finish_close_btn.clicked.connect(lambda: self.canvas.finish_polyline(close_path=True))
        self.pl_cancel_btn = QPushButton("取消")
        self.pl_cancel_btn.setProperty("btnVariant", "ghost")
        self.pl_cancel_btn.clicked.connect(lambda: self.canvas.cancel_active_draft())
        for b in (self.pl_finish_open_btn, self.pl_finish_close_btn, self.pl_cancel_btn):
            pl_lay.addWidget(b)
        self.polyline_opt_w.setVisible(False)
        draw_opt.addWidget(self.polyline_opt_w)

        self.tool_hint_lbl = QLabel("左键拖图/缩放 · 右键拖画布 · 双指缩放")
        self.tool_hint_lbl.setStyleSheet(f"color:{TEXT_MUTED}; font-size:11px;")
        self.tool_hint_lbl.setMinimumWidth(0)
        self.tool_hint_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        draw_opt.addWidget(self.tool_hint_lbl, 1)
        tb_lay.addLayout(draw_opt)
        cp_lay.addWidget(tb_frame)

        # 画布舞台 + 左上角悬浮 HUD 芯片层
        stage_wrap = QWidget()
        stage_grid = QGridLayout(stage_wrap)
        stage_grid.setContentsMargins(10, 8, 10, 8)
        stage_grid.setSpacing(0)

        canvas_frame = QFrame()
        canvas_frame.setStyleSheet(
            f"background:#121316; border:1px solid #24262A; border-radius:8px;"
        )
        cf_grid = QGridLayout(canvas_frame)
        cf_grid.setContentsMargins(1, 1, 1, 1)
        cf_grid.setSpacing(0)

        self.canvas = WorkspaceCanvas()
        self.canvas.validationChanged.connect(self._on_validation_changed)
        self.canvas.transformChanged.connect(self._on_canvas_transform)
        self.canvas.objectsChanged.connect(self._refresh_object_list)
        self.canvas.selectionChanged.connect(self._on_canvas_selection_changed)
        self.canvas.regionEdited.connect(self._on_canvas_region_edited)
        self.canvas.toolModeChanged.connect(self._on_canvas_tool_changed)
        self.canvas.historyChanged.connect(self._on_canvas_history_changed)
        self.canvas.drawingStatusChanged.connect(self._set_status_msg)
        cf_grid.addWidget(self.canvas, 0, 0)

        # 悬浮半透明 HUD 状态条（复刻 .viewport-hud，鼠标穿透绝不干扰绘图/拖拽）
        self.hud_overlay = QWidget()
        self.hud_overlay.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.hud_overlay.setStyleSheet("background:transparent;")
        hud_lay = QHBoxLayout(self.hud_overlay)
        hud_lay.setContentsMargins(10, 8, 10, 8)
        hud_lay.setSpacing(8)
        hud_lay.setSizeConstraint(QHBoxLayout.SetFixedSize)

        self.hud_chip1 = QFrame()
        self.hud_chip1.setObjectName("hudChip")
        c1_lay = QHBoxLayout(self.hud_chip1)
        c1_lay.setContentsMargins(10, 4, 10, 4)
        c1_lay.setSizeConstraint(QHBoxLayout.SetFixedSize)
        self.hud_xyz_lbl = QLabel("X 0.0 | Y 0.0 | Z 0.0 mm")
        self.hud_xyz_lbl.setStyleSheet(
            f"color:{TEXT_PRIMARY}; font-family:{FONT_MONO}; font-size:11px; font-weight:600;"
        )
        c1_lay.addWidget(self.hud_xyz_lbl)

        self.hud_chip2 = QFrame()
        self.hud_chip2.setObjectName("hudChip")
        c2_lay = QHBoxLayout(self.hud_chip2)
        c2_lay.setContentsMargins(10, 4, 10, 4)
        c2_lay.setSizeConstraint(QHBoxLayout.SetFixedSize)
        self.hud_pwr_lbl = QLabel("激光 0% | 温度 --°C")
        self.hud_pwr_lbl.setStyleSheet(
            f"color:{TEXT_SECONDARY}; font-family:{FONT_MONO}; font-size:11px; font-weight:600;"
        )
        c2_lay.addWidget(self.hud_pwr_lbl)

        hud_lay.addWidget(self.hud_chip1)
        hud_lay.addWidget(self.hud_chip2)
        cf_grid.addWidget(self.hud_overlay, 0, 0, Qt.AlignTop | Qt.AlignLeft)

        stage_grid.addWidget(canvas_frame, 0, 0)
        cp_lay.addWidget(stage_wrap, 1)

        # 底部越界检查横幅
        oob_wrap = QWidget()
        oob_lay = QHBoxLayout(oob_wrap)
        oob_lay.setContentsMargins(10, 0, 10, 10)
        self.oob_banner = QLabel("尚未导入图稿（绿色框为 RDK 打印板围栏，任意越界部分将精确加粗标红并禁止下发）")
        self.oob_banner.setWordWrap(True)
        self.oob_banner.setMinimumWidth(0)
        self.oob_banner.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.oob_banner.setStyleSheet(
            f"background:{BG_SUBCARD}; color:{TEXT_SECONDARY}; border:1px solid {BORDER_SUBTLE}; "
            "padding:6px 10px; border-radius:6px; font-size:11px; font-weight:600;"
        )
        oob_lay.addWidget(self.oob_banner)
        cp_lay.addWidget(oob_wrap)

        self.viewport_stack.addWidget(canvas_page)  # index 0

        # ---- 视图 1：实时摄像头监控面板 ----
        self.camera_panel = CameraMonitorPanel(self.client)
        self.camera_panel.underlayRequested.connect(self._on_camera_underlay_captured)
        self.camera_panel.remoteNotice.connect(self._set_status_msg)
        self.viewport_stack.addWidget(self.camera_panel)  # index 1

        lay.addWidget(self.viewport_stack, 1)
        return card

    # ======================== 左下卡片：当前打印 (.card-job) ========================

    def _build_current_job_card(self) -> PanelCard:
        card = PanelCard()
        lay = QVBoxLayout(card)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        head = QFrame()
        head.setObjectName("panelHeader")
        head.setFixedHeight(38)
        hlay = QHBoxLayout(head)
        hlay.setContentsMargins(12, 0, 10, 0)
        hlay.setSpacing(6)
        title = QLabel("当前打印")
        title.setObjectName("panelTitle")
        hlay.addWidget(title)
        hlay.addStretch(1)

        self.pause_btn = QPushButton("暂停")
        self.pause_btn.setProperty("btnVariant", "ghost")
        self.resume_btn = QPushButton("继续")
        self.resume_btn.setProperty("btnVariant", "primarySm")
        self.abort_btn = QPushButton("停止")
        self.abort_btn.setProperty("btnVariant", "dangerSm")
        self.pause_btn.clicked.connect(lambda: self._active_action("pause"))
        self.resume_btn.clicked.connect(lambda: self._active_action("resume"))
        self.abort_btn.clicked.connect(lambda: self._active_action("abort"))
        for b in (self.pause_btn, self.resume_btn, self.abort_btn):
            hlay.addWidget(b)
        lay.addWidget(head)

        body = QWidget()
        blay = QHBoxLayout(body)
        blay.setContentsMargins(12, 10, 12, 12)
        blay.setSpacing(14)

        self.job_thumb = JobThumbIcon(size=82)
        blay.addWidget(self.job_thumb)

        info = QVBoxLayout()
        info.setSpacing(6)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.active_lbl = QLabel("当前无活动打印任务")
        self.active_lbl.setStyleSheet(f"color:{TEXT_PRIMARY}; font-size:13px; font-weight:600;")
        self.active_lbl.setMinimumWidth(0)
        self.active_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.job_elapsed_lbl = QLabel("耗时 --h --m")
        self.job_elapsed_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-family:{FONT_MONO}; font-size:11px;")
        row1.addWidget(self.active_lbl, 1)
        row1.addWidget(self.job_elapsed_lbl)
        info.addLayout(row1)

        row2 = QHBoxLayout()
        self.job_state_lbl = QLabel("空闲")
        self.job_state_lbl.setStyleSheet(f"color:{ACCENT_GREEN}; font-size:12px; font-weight:600;")
        self.job_eta_lbl = QLabel("等待队列任务")
        self.job_eta_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        row2.addWidget(self.job_state_lbl)
        row2.addStretch()
        row2.addWidget(self.job_eta_lbl)
        info.addLayout(row2)

        self.active_prog = QProgressBar()
        self.active_prog.setRange(0, 100)
        self.active_prog.setValue(0)
        self.active_prog.setTextVisible(False)
        self.active_prog.setFixedHeight(7)
        info.addWidget(self.active_prog)

        row3 = QHBoxLayout()
        self.job_pct_lbl = QLabel("0%")
        self.job_pct_lbl.setStyleSheet(
            f"color:{ACCENT_CYAN}; font-family:{FONT_MONO}; font-size:12px; font-weight:700;"
        )
        self.job_layers_lbl = QLabel("待打 0 · 历史 0")
        self.job_layers_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-family:{FONT_MONO}; font-size:11px;")
        self.job_remain_lbl = QLabel("--min")
        self.job_remain_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-family:{FONT_MONO}; font-size:11px;")
        row3.addWidget(self.job_pct_lbl)
        row3.addStretch()
        row3.addWidget(self.job_layers_lbl)
        row3.addStretch()
        row3.addWidget(self.job_remain_lbl)
        info.addLayout(row3)

        blay.addLayout(info, 1)
        lay.addWidget(body)
        return card

    # ======================== 右上卡片：设备设置与 2×3 实时子卡片 ========================

    def _build_quick_settings_card(self) -> PanelCard:
        card = PanelCard()
        lay = QVBoxLayout(card)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        head = QFrame()
        head.setObjectName("panelHeader")
        head.setFixedHeight(36)
        hlay = QHBoxLayout(head)
        hlay.setContentsMargins(12, 0, 10, 0)
        hlay.setSpacing(8)

        title = QLabel("设备状态与快捷设置")
        title.setObjectName("panelTitle")
        hlay.addWidget(title)
        hlay.addStretch(1)

        self.quick_home_btn = QPushButton("XYZ 回零")
        self.quick_home_btn.setProperty("btnVariant", "primarySm")
        self.quick_home_btn.clicked.connect(
            lambda: self._run_quick_device_cmd(lambda: self.client.jog("home_all"), "已启动 XYZ 一键回零")
        )
        self.quick_unlock_btn = QPushButton("解锁急停")
        self.quick_unlock_btn.setProperty("btnVariant", "ghost")
        self.quick_unlock_btn.clicked.connect(
            lambda: self._run_quick_device_cmd(lambda: self.client.jog("unlock"), "已发送解除急停锁存")
        )
        hlay.addWidget(self.quick_home_btn)
        hlay.addWidget(self.quick_unlock_btn)
        lay.addWidget(head)

        # 2 行 × 3 列深灰圆角子卡片网格（复刻 .subcards-grid）
        grid_wrap = QWidget()
        grid = QGridLayout(grid_wrap)
        grid.setContentsMargins(10, 8, 10, 10)
        grid.setSpacing(8)

        # 卡 1：激光功率 & 5% 弱光
        c_laser = SubCard()
        c_laser.setFixedHeight(66)
        cl1 = QVBoxLayout(c_laser)
        cl1.setContentsMargins(10, 7, 10, 7)
        cl1.setSpacing(4)
        h1 = QHBoxLayout()
        t1 = QLabel("激光功率")
        t1.setStyleSheet(f"color:{TEXT_PRIMARY}; font-size:11px; font-weight:600;")
        self.quick_aim_sw = ToggleSwitch()
        self.quick_aim_sw.setToolTip("开关 5% 安全弱光辅助对焦定位")
        self.quick_aim_sw.clicked.connect(self._on_quick_aim_toggled)
        h1.addWidget(t1)
        h1.addStretch()
        h1.addWidget(self.quick_aim_sw)
        cl1.addLayout(h1)
        b1 = QHBoxLayout()
        self.card_laser_val = QLabel("0 %")
        self.card_laser_val.setStyleSheet(
            f"color:{TEXT_PRIMARY}; font-family:{FONT_MONO}; font-size:15px; font-weight:700;"
        )
        self.card_aim_sub = QLabel("5%弱光 关")
        self.card_aim_sub.setStyleSheet(f"color:{TEXT_MUTED}; font-size:10px;")
        b1.addWidget(self.card_laser_val)
        b1.addStretch()
        b1.addWidget(self.card_aim_sub)
        cl1.addLayout(b1)
        grid.addWidget(c_laser, 0, 0)

        # 卡 2：模组温度 & 当前 Z 高度
        c_temp = SubCard()
        c_temp.setFixedHeight(66)
        cl2 = QVBoxLayout(c_temp)
        cl2.setContentsMargins(10, 7, 10, 7)
        cl2.setSpacing(4)
        h2 = QHBoxLayout()
        t2 = QLabel("舱内温度")
        t2.setStyleSheet(f"color:{TEXT_PRIMARY}; font-size:11px; font-weight:600;")
        self.card_z_val = QLabel("Z --")
        self.card_z_val.setStyleSheet(f"color:{TEXT_MUTED}; font-family:{FONT_MONO}; font-size:10px;")
        h2.addWidget(t2)
        h2.addStretch()
        h2.addWidget(self.card_z_val)
        cl2.addLayout(h2)
        b2 = QHBoxLayout()
        self.card_temp_val = QLabel("-- °C")
        self.card_temp_val.setStyleSheet(
            f"color:{TEXT_PRIMARY}; font-family:{FONT_MONO}; font-size:15px; font-weight:700;"
        )
        sub2 = QLabel("SHT4x")
        sub2.setStyleSheet(f"color:{TEXT_MUTED}; font-size:10px;")
        b2.addWidget(self.card_temp_val)
        b2.addStretch()
        b2.addWidget(sub2)
        cl2.addLayout(b2)
        grid.addWidget(c_temp, 0, 1)

        # 卡 3：排烟风扇
        c_fan = SubCard()
        c_fan.setFixedHeight(66)
        cl3 = QVBoxLayout(c_fan)
        cl3.setContentsMargins(10, 7, 10, 7)
        cl3.setSpacing(4)
        h3 = QHBoxLayout()
        t3 = QLabel("排烟风扇")
        t3.setStyleSheet(f"color:{TEXT_PRIMARY}; font-size:11px; font-weight:600;")
        self.quick_fan_sw = ToggleSwitch()
        self.quick_fan_sw.setToolTip("开关机舱排烟风扇")
        self.quick_fan_sw.clicked.connect(self._on_quick_fan_toggled)
        h3.addWidget(t3)
        h3.addStretch()
        h3.addWidget(self.quick_fan_sw)
        cl3.addLayout(h3)
        self.card_fan_txt = QLabel("排烟待机关闭")
        self.card_fan_txt.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        cl3.addWidget(self.card_fan_txt)
        grid.addWidget(c_fan, 0, 2)

        # 卡 4：限位与回零状态
        c_home = SubCard()
        c_home.setFixedHeight(64)
        cl4 = QVBoxLayout(c_home)
        cl4.setContentsMargins(10, 7, 10, 7)
        cl4.setSpacing(5)
        h4 = QHBoxLayout()
        t4 = QLabel("回零联锁")
        t4.setStyleSheet(f"color:{TEXT_PRIMARY}; font-size:11px; font-weight:600;")
        self.card_origin_badge = QLabel("未连接")
        set_dynamic_prop(self.card_origin_badge, "pillBadge", "idle")
        h4.addWidget(t4)
        h4.addStretch()
        h4.addWidget(self.card_origin_badge)
        cl4.addLayout(h4)
        chips = QHBoxLayout()
        chips.setSpacing(4)
        self.chip_xh = QLabel("XH")
        self.chip_yh = QLabel("YH")
        self.chip_zh = QLabel("ZH")
        for ch in (self.chip_xh, self.chip_yh, self.chip_zh):
            ch.setAlignment(Qt.AlignCenter)
            set_dynamic_prop(ch, "safetyChip", "idle")
            chips.addWidget(ch, 1)
        cl4.addLayout(chips)
        grid.addWidget(c_home, 1, 0)

        # 卡 5：打印板安全围栏
        c_fence = SubCard()
        c_fence.setFixedHeight(64)
        cl5 = QVBoxLayout(c_fence)
        cl5.setContentsMargins(10, 7, 10, 7)
        cl5.setSpacing(5)
        h5 = QHBoxLayout()
        t5 = QLabel("安全围栏")
        t5.setStyleSheet(f"color:{TEXT_PRIMARY}; font-size:11px; font-weight:600;")
        self.card_fence_badge = QLabel("全幅面")
        set_dynamic_prop(self.card_fence_badge, "pillBadge", "idle")
        h5.addWidget(t5)
        h5.addStretch()
        h5.addWidget(self.card_fence_badge)
        cl5.addLayout(h5)
        self.card_fence_val = QLabel("280 × 180 mm")
        self.card_fence_val.setStyleSheet(f"color:{TEXT_SECONDARY}; font-family:{FONT_MONO}; font-size:11px;")
        cl5.addWidget(self.card_fence_val)
        grid.addWidget(c_fence, 1, 1)

        # 卡 6：画布与切片概览
        c_slice = SubCard()
        c_slice.setFixedHeight(64)
        cl6 = QVBoxLayout(c_slice)
        cl6.setContentsMargins(10, 7, 10, 7)
        cl6.setSpacing(5)
        h6 = QHBoxLayout()
        t6 = QLabel("切片工作台")
        t6.setStyleSheet(f"color:{TEXT_PRIMARY}; font-size:11px; font-weight:600;")
        b6 = QLabel("256 级")
        set_dynamic_prop(b6, "pillBadge", "ok")
        h6.addWidget(t6)
        h6.addStretch()
        h6.addWidget(b6)
        cl6.addLayout(h6)
        self.card_slice_val = QLabel("0 对象 · 空台面")
        self.card_slice_val.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        cl6.addWidget(self.card_slice_val)
        grid.addWidget(c_slice, 1, 2)

        for col in range(3):
            grid.setColumnStretch(col, 1)
        lay.addWidget(grid_wrap)
        return card

    # ======================== 右下卡片：网页同款下划线多标签面板 ========================

    def _build_right_tabs_card(self) -> PanelCard:
        card = PanelCard()
        lay = QVBoxLayout(card)
        lay.setContentsMargins(6, 2, 6, 6)
        lay.setSpacing(0)

        self.right_tabs = QTabWidget()
        self.right_tabs.setObjectName("webTabs")
        self.right_tabs.addTab(self._build_process_tab(), "排版与工艺")

        self.device_panel = DeviceControlPanel(self.client)
        self.device_panel.remoteNotice.connect(self._set_status_msg)
        self.device_panel.regionPreviewRequested.connect(self._on_panel_region_preview)
        self.device_panel.fenceEditToggled.connect(self._on_panel_fence_edit_toggled)
        self.device_panel.regionSyncedFromDevice.connect(self._on_device_region_synced)
        self.right_tabs.addTab(self.device_panel, "XYZ 与围栏")

        self.right_tabs.addTab(self._build_queue_tab(), "队列与历史")
        self.right_tabs.addTab(self._build_diag_tab(), "硬件诊断")

        lay.addWidget(self.right_tabs, 1)
        return card

    def _build_diag_tab(self) -> QWidget:
        """硬件状态摘要与实时事件日志页（复刻网页 pane-diag 与日志区风格）。"""
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 8, 6, 6)
        lay.setSpacing(8)

        info_box = QGroupBox("实时连接与硬件摘要")
        ig = QGridLayout(info_box)
        ig.setSpacing(6)
        self.diag_conn_lbl = QLabel("未连接")
        self.diag_addr_lbl = QLabel(f"{self.client.host}:{self.client.port}")
        self.diag_zbase_lbl = QLabel("-56.0 mm（物理空台板基准）")
        self.diag_coord_lbl = QLabel("X 0.0 / Y 0.0 / Z 0.0 mm")
        for idx, (k, lv) in enumerate(
            (
                ("链路状态", self.diag_conn_lbl),
                ("RDK 端点", self.diag_addr_lbl),
                ("焦面基准", self.diag_zbase_lbl),
                ("实时坐标", self.diag_coord_lbl),
            )
        ):
            cell = QFrame()
            cell.setObjectName("kvCell")
            cl = QVBoxLayout(cell)
            cl.setContentsMargins(10, 6, 10, 6)
            cl.setSpacing(3)
            lk = QLabel(k)
            lk.setStyleSheet(f"color:{TEXT_MUTED}; font-size:10px;")
            lv.setWordWrap(True)
            lv.setStyleSheet(f"color:{TEXT_PRIMARY}; font-family:{FONT_MONO}; font-size:11px; font-weight:600;")
            cl.addWidget(lk)
            cl.addWidget(lv)
            ig.addWidget(cell, idx // 2, idx % 2)
        ig.setColumnStretch(0, 1)
        ig.setColumnStretch(1, 1)
        lay.addWidget(info_box)

        log_head = QHBoxLayout()
        lh_lbl = QLabel("系统事件与操作日志")
        lh_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:12px; font-weight:600;")
        clear_log_btn = QPushButton("清空日志")
        clear_log_btn.setProperty("btnVariant", "ghost")
        clear_log_btn.clicked.connect(self._clear_diag_logs)
        log_head.addWidget(lh_lbl)
        log_head.addStretch()
        log_head.addWidget(clear_log_btn)
        lay.addLayout(log_head)

        self.diag_log_list = QPlainTextEdit()
        self.diag_log_list.setReadOnly(True)
        self.diag_log_list.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        self.diag_log_list.setMaximumBlockCount(120)
        self.diag_log_list.setStyleSheet(f"font-family:{FONT_MONO}; font-size:11px;")
        lay.addWidget(self.diag_log_list, 1)
        return w

    def _append_diag_log(self, level: str, msg: str) -> None:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._diag_logs.append((ts, level, msg))
        if len(self._diag_logs) > 80:
            self._diag_logs = self._diag_logs[-80:]
        if hasattr(self, "diag_log_list"):
            color = ACCENT_GREEN if level == "INFO" else (ACCENT_AMBER if level == "WARN" else ACCENT_RED)
            safe_msg = (
                str(msg)
                .replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
            )
            self.diag_log_list.appendHtml(
                f'<span style="color:{TEXT_MUTED};">[{ts}]</span> '
                f'<span style="color:{color}; font-weight:600;">[{level}]</span> '
                f'<span style="color:{TEXT_PRIMARY};">{safe_msg}</span>'
            )

    def _clear_diag_logs(self) -> None:
        self._diag_logs.clear()
        if hasattr(self, "diag_log_list"):
            self.diag_log_list.clear()

    def _switch_viewport_view(self, index: int) -> None:
        self.viewport_stack.setCurrentIndex(index)
        is_canvas = index == 0
        self.btn_view_canvas.setChecked(is_canvas)
        self.btn_view_camera.setChecked(not is_canvas)
        self.viewport_title_lbl.setText("2D 排版工作台" if is_canvas else "实时摄像头监控")
        for b in (self.hud_toggle_btn, self.edit_fence_quick_btn, self.zoom_out_btn, self.zoom_in_btn, self.fit_btn):
            b.setVisible(is_canvas)

    def _on_hud_toggled(self, checked: bool) -> None:
        self.hud_overlay.setVisible(bool(checked))

    def _on_camera_underlay_captured(self, jpeg: bytes) -> None:
        self.canvas.set_background_image(jpeg)
        self._switch_viewport_view(0)

    def _on_top_refresh_clicked(self) -> None:
        if not self.client.token:
            self._open_api_config_dialog()
            return
        self._run_quick_device_cmd(lambda: self.client.get_status(), "已刷新设备实时状态", on_done=self.wsStatusReceived.emit)

    def _run_quick_device_cmd(self, fn, ok_msg: str, on_done=None) -> None:
        def _work():
            try:
                res = fn()
                self.asyncMessage.emit(ok_msg)
                if on_done is not None:
                    on_done(res)
            except Exception as exc:
                self.asyncMessage.emit(f"远程操作失败：{exc}")

        threading.Thread(target=_work, daemon=True, name="pc-quick-cmd").start()

    def _on_quick_fan_toggled(self, checked: bool) -> None:
        self.card_fan_txt.setText("排烟运行中" if checked else "排烟待机关闭")
        self._run_quick_device_cmd(
            lambda: self.client.jog("fan", enabled=bool(checked)),
            "排烟风扇已开启" if checked else "排烟风扇已关闭",
        )

    def _on_quick_aim_toggled(self, checked: bool) -> None:
        self.card_aim_sub.setText("5%弱光 开" if checked else "5%弱光 关")
        self._run_quick_device_cmd(
            lambda: self.client.jog("laser", permille=50 if checked else 0),
            "5% 安全弱光定位已开启" if checked else "弱光定位已关闭",
        )

    def _open_api_config_dialog(self) -> None:
        dlg = ApiConfigDialog(
            host_port=self.host_edit.text().strip() or f"{self.client.host}:{self.client.port}",
            token_saved=bool(self.client.token),
            device_id=self.client.device_id or "MT_LP_F407VG_01",
            on_discover=self._discover_devices,
            on_connect=self._connect_from_dialog,
            parent=self,
        )
        self._active_api_dialog = dlg
        try:
            dlg.exec()
        finally:
            self._active_api_dialog = None

    def _connect_from_dialog(self, addr: str) -> None:
        if addr:
            self.host_edit.setText(addr)
        self._pair_and_connect()

    def _open_device_info_dialog(self) -> None:
        dev = (self.last_status.get("device") or {}) if self.last_status else {}
        tel = dev.get("telemetry") or {}
        cal = (self.last_status.get("calibration") or {}) if self.last_status else {}
        reg = cal.get("region") or {}
        info_pairs = [
            ("设备标识", self.client.device_id or "MT_LP_F407VG_01"),
            ("连接地址", f"{self.client.host}:{self.client.port}"),
            ("通信状态", str(dev.get("connection", "未连接"))),
            ("实时坐标", f"X {tel.get('X', '--')} · Y {tel.get('Y', '--')} · Z {tel.get('ZM', tel.get('Z', '--'))} mm"),
            ("回零标志", f"XH={tel.get('XH', '?')} · YH={tel.get('YH', '?')} · ZH={tel.get('ZH', '?')}"),
            ("舱内温度", f"{tel.get('TEMP', '--')} °C"),
            ("空台面基准", "-56.0 mm（固定物理基准）"),
            ("安全围栏", f"已启用 ({len(reg.get('polygon') or [])} 点)" if reg.get("enabled") else "全幅面 280×180 mm"),
        ]
        dlg = DeviceInfoDialog(info_pairs, self.last_status or {"host": self.client.host, "port": self.client.port}, parent=self)
        dlg.exec()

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
        lay.setContentsMargins(4, 10, 10, 6)
        lay.setSpacing(8)

        # 1. 全局参数区：料板材质（仅提供建议功率/板厚）与定料高策略；实际功率完全由各对象独立设定
        self.global_box = QGroupBox("全局参数（材料 · 定料高）")
        mlay = QVBoxLayout(self.global_box)
        mlay.setSpacing(6)

        mat_row1 = QHBoxLayout()
        mat_row1.setSpacing(5)
        mat_lbl = QLabel("料板材质:")
        self.mat_combo = QComboBox()
        self.mat_combo.setMinimumWidth(0)
        self.mat_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.mat_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.mat_combo.setMinimumContentsLength(6)
        self.mat_combo.addItems(get_material_names())
        self.mat_combo.currentTextChanged.connect(self._on_material_changed)

        self.apply_mat_all_btn = QPushButton("套用建议")
        self.apply_mat_all_btn.setProperty("btnVariant", "ghost")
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
        self.z_mode_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.z_mode_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.z_mode_combo.setMinimumContentsLength(6)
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
        self.thick_spin.setSuffix("mm")
        self.thick_spin.setMinimumWidth(0)
        self.thick_spin.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.thick_spin.setToolTip("当前放置料板的厚度（mm），按板厚推算焦面时生效（自动同步至 RDK）")
        self.thick_spin.valueChanged.connect(self._on_thickness_changed)

        z_row.addWidget(z_lbl)
        z_row.addWidget(self.z_mode_combo, 3)
        z_row.addWidget(self.thick_spin, 2)
        mlay.addLayout(z_row)

        self.z_focus_preview_lbl = QLabel("")
        self.z_focus_preview_lbl.setWordWrap(True)
        self.z_focus_preview_lbl.setMinimumWidth(0)
        self.z_focus_preview_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.z_focus_preview_lbl.setStyleSheet(f"color:{ACCENT_GREEN}; font-size:11px;")
        mlay.addWidget(self.z_focus_preview_lbl)

        self.mat_ref_lbl = QLabel("")
        self.mat_ref_lbl.setWordWrap(True)
        self.mat_ref_lbl.setMinimumWidth(0)
        self.mat_ref_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.mat_ref_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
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
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            obj_ops1.addWidget(b, 0, idx)
        for idx, b in enumerate((self.obj_up_btn, self.obj_dn_btn, self.obj_clr_btn)):
            b.setMinimumWidth(0)
            b.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            obj_ops1.addWidget(b, 1, idx)
        self.obj_count_lbl = QLabel("0 对象")
        self.obj_count_lbl.setAlignment(Qt.AlignCenter)
        self.obj_count_lbl.setMinimumWidth(0)
        self.obj_count_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.obj_count_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        obj_ops1.addWidget(self.obj_count_lbl, 1, 3)
        for col in range(4):
            obj_ops1.setColumnStretch(col, 1)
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
            ctl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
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
        self.raster_mode_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.raster_mode_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.raster_mode_combo.setMinimumContentsLength(6)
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
            sp.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            pre_row.addWidget(sp, 1)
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
            sp.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            ras_row.addWidget(sp, 1)
        rform.addRow(ras_row)

        self.raster_scan_axis_combo = QComboBox()
        self.raster_scan_axis_combo.setMinimumWidth(0)
        self.raster_scan_axis_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.raster_scan_axis_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.raster_scan_axis_combo.setMinimumContentsLength(6)
        self.raster_scan_axis_combo.addItem("沿 X 轴横向扫描 (默认)", "x")
        self.raster_scan_axis_combo.addItem("沿 Y 轴纵向扫描 (抑制 X 轴微振)", "y")
        self.raster_scan_axis_combo.addItem("沿 45° 单电机斜扫 (256级·无波浪)", "d45")
        self.raster_scan_axis_combo.addItem("沿 135° 单电机斜扫 (256级·无波浪)", "d135")
        self.raster_scan_axis_combo.addItem("45°+135° 双遍交叉 (每遍半功率·256级)", "cross45")
        self.raster_scan_axis_combo.currentIndexChanged.connect(self._on_scan_axis_changed)
        rform.addRow("扫描轴向:", self.raster_scan_axis_combo)

        self.raster_scan_dir_combo = QComboBox()
        self.raster_scan_dir_combo.setMinimumWidth(0)
        self.raster_scan_dir_combo.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.raster_scan_dir_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.raster_scan_dir_combo.setMinimumContentsLength(6)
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
            sp.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            sp.valueChanged.connect(self._on_crop_spin_changed)
        crop_row.addWidget(self.crop_l_spin, 0, 0)
        crop_row.addWidget(self.crop_t_spin, 0, 1)
        crop_row.addWidget(self.crop_r_spin, 0, 2)
        crop_row.addWidget(self.crop_b_spin, 0, 3)
        for col in range(4):
            crop_row.setColumnStretch(col, 1)
        rlay.addLayout(crop_row)

        self.res_info_lbl = QLabel("原图分辨率：—")
        self.res_info_lbl.setWordWrap(True)
        self.res_info_lbl.setMinimumWidth(0)
        self.res_info_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.res_info_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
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
            ctl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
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
            ctl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            geom_row.addWidget(ctl, 1)
        vlay.addLayout(geom_row)

        self.obj_proc_summary_lbl = QLabel("")
        self.obj_proc_summary_lbl.setWordWrap(True)
        self.obj_proc_summary_lbl.setMinimumWidth(0)
        self.obj_proc_summary_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.obj_proc_summary_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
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
        foot_sep.setStyleSheet(f"color:{BORDER_SUBTLE};")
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

        self.export_btn = QPushButton("导出本地 .mtjob")
        self.export_btn.setProperty("btnVariant", "ghost")
        self.export_btn.clicked.connect(self._export_local_mtjob)
        self.queue_only_btn = QPushButton("仅加入队列")
        self.queue_only_btn.clicked.connect(lambda: self._send_to_rdk(auto_start=False))
        self.auto_print_btn = QPushButton("发送并自动打印")
        self.auto_print_btn.setObjectName("primary")
        self.auto_print_btn.setMinimumHeight(36)
        self.auto_print_btn.clicked.connect(lambda: self._send_to_rdk(auto_start=True))

        self.export_btn.setEnabled(False)
        self.queue_only_btn.setEnabled(False)
        self.auto_print_btn.setEnabled(False)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        btn_row.addWidget(self.export_btn, 2)
        btn_row.addWidget(self.queue_only_btn, 2)
        btn_row.addWidget(self.auto_print_btn, 3)
        flay.addLayout(btn_row)
        outer_lay.addWidget(foot)
        return outer_w

    # ======================== 右侧队列与历史监控页 ========================

    def _build_queue_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(6, 8, 6, 6)
        lay.setSpacing(8)

        q_head = QHBoxLayout()
        qh_lbl = QLabel("RDK 打印队列与历史加工记录")
        qh_lbl.setStyleSheet(f"color:{TEXT_PRIMARY}; font-size:12px; font-weight:600;")
        self.import_mtjob_btn = QPushButton("导入 .mtjob 切片")
        self.import_mtjob_btn.setProperty("btnVariant", "ghost")
        self.import_mtjob_btn.setToolTip("导入已切片的 .mtjob 文件，预览校验安全围栏后直接入队或启动打印")
        self.import_mtjob_btn.clicked.connect(self._import_mtjob)
        q_head.addWidget(qh_lbl)
        q_head.addStretch()
        q_head.addWidget(self.import_mtjob_btn)
        lay.addLayout(q_head)

        self.queue_list = QListWidget()
        lay.addWidget(self.queue_list, 1)

        q_ops = QHBoxLayout()
        q_ops.setSpacing(6)
        self.dl_tl_btn = QPushButton("下载延时 MP4")
        self.dl_tl_btn.setProperty("btnVariant", "ghost")
        self.requeue_btn = QPushButton("历史复打")
        self.start_q_btn = QPushButton("启动选中")
        self.start_q_btn.setObjectName("primary")
        self.start_q_btn.clicked.connect(lambda: self._selected_job_action("start"))
        self.requeue_btn.clicked.connect(lambda: self._selected_job_action("requeue"))
        self.dl_tl_btn.clicked.connect(self._download_selected_timelapse)
        for b in (self.dl_tl_btn, self.requeue_btn, self.start_q_btn):
            b.setMinimumWidth(0)
            q_ops.addWidget(b)
        lay.addLayout(q_ops)
        return w

    def _set_status_msg(self, msg: str) -> None:
        self.footer_lbl.setText(msg)
        self._append_diag_log("INFO", msg)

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
                f"QFrame {{ background:{BG_INPUT}; border:1px solid {BORDER_SUBTLE}; border-radius:6px; }}"
            )
            rl = QHBoxLayout(row_f)
            rl.setContentsMargins(7, 4, 5, 4)
            rl.setSpacing(6)
            lbl = QLabel(self._format_object_node_text(m))
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color:{TEXT_PRIMARY}; font-size:11px; border:none; background:transparent;")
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
        n_obj = len(self.canvas.objects)
        if ok:
            self.oob_banner.setText(f"√ {result.summary}")
            self.oob_banner.setStyleSheet(
                "background:rgba(34,197,94,0.12); color:#86EFAC; border:1px solid rgba(34,197,94,0.38); "
                "padding:6px 10px; border-radius:6px; font-size:11px; font-weight:600;"
            )
            if hasattr(self, "card_slice_val"):
                self.card_slice_val.setText(f"{n_obj} 对象 · 校验通过")
        else:
            self.oob_banner.setText(f"× {result.summary}（越界路径已加粗标红，下发按钮已锁定）")
            self.oob_banner.setStyleSheet(
                "background:rgba(239,68,68,0.16); color:#FCA5A5; border:1px solid rgba(239,68,68,0.55); "
                "padding:6px 10px; border-radius:6px; font-size:11px; font-weight:600;"
            )
            if hasattr(self, "card_slice_val"):
                self.card_slice_val.setText(f"{n_obj} 对象 · 越界拦截" if n_obj else "0 对象 · 空台面")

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

    def inspect_local_mtjob_file(self, path: str | Path) -> dict:
        """校验本地 `.mtjob` 切片包的 SHA-256 与当前打印板围栏，并生成预览 PNG 与元数据摘要。"""
        pkg = Path(path)
        mt_job = ensure_shared_mt_job()
        meta = mt_job.read_mtjob_meta(pkg, verify_sha256=True)
        segments = [seg for _sid, seg in mt_job.iter_mtjob_segments(pkg)]
        raster_rows = [row for _rid, row in mt_job.iter_mtjob_raster_rows(pkg)]
        raster_cfg = dict(meta.get("raster_cfg") or {}) if raster_rows else None
        val = mt_job.validate_job_content(
            segments,
            raster_rows=raster_rows if raster_rows else None,
            region_polygon=self.canvas.region_polygon,
            raster_cfg=raster_cfg,
        )
        preview_png = mt_job.render_preview_png(
            segments,
            region_polygon=self.canvas.region_polygon,
            width=640,
            height=412,
            raster_rows=raster_rows if raster_rows else None,
            raster_cfg=raster_cfg,
        )
        bounds = meta.get("bounds") or {}
        if not bounds and segments:
            bounds, _ = mt_job.compute_segments_stats(segments)
        return {
            "path": pkg,
            "name": str(meta.get("name") or pkg.stem),
            "filename": pkg.name,
            "file_size_bytes": pkg.stat().st_size,
            "meta": meta,
            "total_raster_rows": len(raster_rows),
            "total_segments": len(segments),
            "est_seconds": float(meta.get("est_seconds") or 0.0),
            "passes": int(meta.get("passes") or 1),
            "bounds": bounds,
            "validation_ok": bool(val.ok),
            "validation_summary": str(val.summary or ("安全围栏校验通过" if val.ok else "存在越界轨迹")),
            "preview_png": preview_png,
        }

    def _import_mtjob(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入 .mtjob 切片包", "", "MT Job (*.mtjob)")
        if not path:
            return
        try:
            info = self.inspect_local_mtjob_file(path)
        except Exception as exc:
            QMessageBox.warning(self, "切片包校验失败", f"无法导入该 .mtjob 切片包：\n{exc}")
            return

        dlg = QDialog(self)
        dlg.setWindowTitle(f"导入切片包预览 — {info['filename']}")
        dlg.resize(700, 610)
        vlay = QVBoxLayout(dlg)
        vlay.setSpacing(10)

        banner = QLabel(
            f"√ SHA-256 完整校验通过 · {info['validation_summary']}"
            if info["validation_ok"]
            else f"× 安全围栏拦截：{info['validation_summary']}"
        )
        banner.setWordWrap(True)
        banner.setStyleSheet(
            f"padding:8px 10px; border-radius:6px; font-weight:600; "
            f"background:{'#123524' if info['validation_ok'] else '#3B1518'}; "
            f"color:{ACCENT_GREEN if info['validation_ok'] else ACCENT_RED};"
        )
        vlay.addWidget(banner)

        img_lbl = QLabel()
        img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        img_lbl.setStyleSheet(f"background:{BG_INPUT}; border:1px solid {BORDER_SUBTLE}; border-radius:6px; padding:6px;")
        pix = QPixmap()
        if pix.loadFromData(info["preview_png"]):
            img_lbl.setPixmap(pix.scaled(640, 380, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation))
        vlay.addWidget(img_lbl)

        mat_raw = info["meta"].get("material")
        mat_name = mat_raw.get("name", "--") if isinstance(mat_raw, dict) else str(mat_raw or "--")
        z_pol = info["meta"].get("z_policy") or {}
        thick = float(z_pol.get("thickness_mm", mat_raw.get("thickness_mm", 3.0) if isinstance(mat_raw, dict) else 3.0))
        b = info["bounds"] or {}
        bw = max(0.0, float(b.get("max_x", 0.0)) - float(b.get("min_x", 0.0)))
        bh = max(0.0, float(b.get("max_y", 0.0)) - float(b.get("min_y", 0.0)))
        est_s = info["est_seconds"]
        est_txt = f"{est_s:.0f} 秒" if est_s < 60 else f"{int(est_s // 60)} 分 {int(est_s % 60)} 秒"
        meta_lbl = QLabel(
            f"任务名：{info['name']}   |   文件大小：{info['file_size_bytes'] / 1024:.1f} KB\n"
            f"光栅 / 矢量：{info['total_raster_rows']} 行 / {info['total_segments']} 段   |   遍数：{info['passes']} 遍   |   预估耗时：约 {est_txt}\n"
            f"材料 / 板厚：{mat_name} ({thick:.1f} mm)   |   加工包围盒：{bw:.1f} × {bh:.1f} mm"
        )
        meta_lbl.setStyleSheet(f"color:{TEXT_PRIMARY}; background:{BG_SUBCARD}; padding:8px 10px; border-radius:6px; font-size:12px;")
        vlay.addWidget(meta_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        queue_btn = QPushButton("仅加入 RDK 队列")
        print_btn = QPushButton("导入并自动打印")
        print_btn.setObjectName("primary")
        close_btn = QPushButton("取消")
        queue_btn.setEnabled(info["validation_ok"])
        print_btn.setEnabled(info["validation_ok"])
        chosen: dict[str, bool | None] = {"auto_start": None}

        def _accept_with(auto_start: bool) -> None:
            chosen["auto_start"] = auto_start
            dlg.accept()

        queue_btn.clicked.connect(lambda: _accept_with(False))
        print_btn.clicked.connect(lambda: _accept_with(True))
        close_btn.clicked.connect(dlg.reject)
        btn_row.addWidget(queue_btn)
        btn_row.addWidget(print_btn)
        btn_row.addStretch()
        btn_row.addWidget(close_btn)
        vlay.addLayout(btn_row)

        if dlg.exec() == QDialog.DialogCode.Accepted and chosen["auto_start"] is not None:
            self._upload_existing_mtjob(info["path"], auto_start=bool(chosen["auto_start"]))

    def _upload_existing_mtjob(self, pkg_path: Path, auto_start: bool) -> None:
        if self._uploading:
            self._set_status_msg("正在上传上一份任务，请稍候…")
            return
        if not self.client.token:
            QMessageBox.information(self, "未配对设备", "请先点击顶部「接口配置」完成 RDK 局域网 6 位 PIN 配对连接。")
            return
        self._uploading = True
        tl_en = self.timelapse_chk.isChecked()
        tl_iv = int(self.timelapse_iv_combo.currentData() or 5)
        self._set_status_msg(f"正在上传本地切片包 {pkg_path.name} 至 RDK X5…")

        def _work():
            try:
                res = self.client.upload_job(
                    pkg_path,
                    auto_start=auto_start,
                    timelapse_enabled=tl_en,
                    timelapse_interval_s=tl_iv,
                )
                if res.get("auto_started"):
                    self.asyncMessage.emit(f"已导入并自动启动打印：{res.get('name', pkg_path.name)}")
                else:
                    reason = res.get("auto_reason", "")
                    self.asyncMessage.emit(
                        f"已导入切片至 RDK 队列：{res.get('name', pkg_path.name)}" + (f"（{reason}）" if reason else "")
                    )
            except Exception as exc:
                self.asyncMessage.emit(f"切片包上传失败：{exc}")
            finally:
                self.uploadFinished.emit()

        threading.Thread(target=_work, daemon=True, name="pc-mtjob-import").start()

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
        # 物理空台板基准固定为 -56.0 mm，按板厚推算始终从 -56.0 mm 起算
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
        addr = f"{host}:{port}"
        self.host_edit.setText(addr)
        self.client.set_endpoint(host, port)
        if hasattr(self, "diag_addr_lbl"):
            self.diag_addr_lbl.setText(addr)
        if self._active_api_dialog is not None:
            self._active_api_dialog.set_discovered_addr(addr)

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
        conn = str(dev.get("connection", "disconnected"))
        x_txt = str(tel.get("X", "0.0"))
        y_txt = str(tel.get("Y", "0.0"))
        z_txt = str(tel.get("ZM", tel.get("Z", "0.0")))
        temp_txt = str(tel.get("TEMP", "--"))
        state_txt = str(tel.get("ST", tel.get("STATE", "IDLE"))).upper()
        try:
            laser_pm = int(tel.get("LASER", "0") or 0)
        except (TypeError, ValueError):
            laser_pm = 0
        laser_pct = int(round(laser_pm / 10.0)) if laser_pm > 100 else laser_pm
        fan_on = str(tel.get("FAN", "0")) == "1"
        aim_on = str(tel.get("AIM", "0")) == "1"
        xh = str(tel.get("XH", "0"))
        yh = str(tel.get("YH", "0"))
        zh = str(tel.get("ZH", "0"))

        # 顶栏设备胶囊 & 快捷遥测条
        if self.client.device_id:
            self.top_device_id.setText(self.client.device_id)
        self.conn_badge.setText(f"已连接 · {conn} · T={temp_txt}°C")
        if conn in ("ready", "connected", "online"):
            self.conn_dot.set_state("online")
            set_dynamic_prop(self.conn_badge, "state", "online")
        elif conn in ("bootloader", "connecting"):
            self.conn_dot.set_state("warn")
            set_dynamic_prop(self.conn_badge, "state", "warn")
        else:
            self.conn_dot.set_state("offline")
            set_dynamic_prop(self.conn_badge, "state", "error")

        self.strip_x_lbl._val_label.setText(x_txt)  # type: ignore[attr-defined]
        self.strip_y_lbl._val_label.setText(y_txt)  # type: ignore[attr-defined]
        self.strip_z_lbl._val_label.setText(z_txt)  # type: ignore[attr-defined]
        self.strip_state_lbl.setText(state_txt)
        st_color = ACCENT_RED if "ESTOP" in state_txt else (ACCENT_GREEN if state_txt == "IDLE" else ACCENT_AMBER)
        self.strip_state_lbl.setStyleSheet(
            f"color:{st_color}; font-family:{FONT_MONO}; font-size:12px; font-weight:700;"
        )

        # 画布悬浮 HUD 芯片（自动撑开胶囊宽度，防止长坐标溢出或互相重叠）
        self.hud_xyz_lbl.setText(f"X {x_txt} | Y {y_txt} | Z {z_txt} mm")
        self.hud_pwr_lbl.setText(f"激光 {laser_pct}% | 温度 {temp_txt}°C")
        self.hud_chip1.adjustSize()
        self.hud_chip2.adjustSize()
        self.hud_overlay.adjustSize()

        # 右上 2×3 实时子卡片
        self.card_laser_val.setText(f"{laser_pct} %")
        self.card_temp_val.setText(f"{temp_txt} °C")
        self.card_z_val.setText(f"Z {z_txt}mm")
        if not self.quick_fan_sw.isDown():
            self.quick_fan_sw.blockSignals(True)
            self.quick_fan_sw.setChecked(fan_on)
            self.quick_fan_sw.blockSignals(False)
        self.card_fan_txt.setText("排烟运行中" if fan_on else "排烟待机关闭")
        if not self.quick_aim_sw.isDown():
            self.quick_aim_sw.blockSignals(True)
            self.quick_aim_sw.setChecked(aim_on)
            self.quick_aim_sw.blockSignals(False)
        self.card_aim_sub.setText("5%弱光 开" if aim_on else "5%弱光 关")

        all_homed = (xh == "1" and yh == "1" and zh == "1")
        self.card_origin_badge.setText("已回零" if all_homed else "未回零")
        set_dynamic_prop(self.card_origin_badge, "pillBadge", "ok" if all_homed else "warn")
        for lbl_c, flag, tag in ((self.chip_xh, xh, "XH"), (self.chip_yh, yh, "YH"), (self.chip_zh, zh, "ZH")):
            lbl_c.setText(f"{tag}✓" if flag == "1" else tag)
            set_dynamic_prop(lbl_c, "safetyChip", "ok" if flag == "1" else "idle")

        # 硬件诊断页摘要
        if hasattr(self, "diag_conn_lbl"):
            self.diag_conn_lbl.setText(f"{conn} ({state_txt})")
            self.diag_addr_lbl.setText(f"{self.client.host}:{self.client.port}")
            self.diag_coord_lbl.setText(f"X {x_txt} / Y {y_txt} / Z {z_txt} mm")

        # 同步设备控制面板与料高标定基准状态
        self.device_panel.update_from_status(data)
        h_state = (data.get("calibration") or {}).get("height")
        if isinstance(h_state, dict):
            self._rdk_height_state = dict(h_state)
            self._refresh_z_focus_preview()

        # 未在画布围栏拖拽草稿态时，同步设备围栏与激光头位置到画布
        reg = (data.get("calibration") or {}).get("region") or {}
        poly = reg.get("polygon") if reg.get("enabled") else None
        if poly and len(poly) >= 3:
            xs = [float(p[0]) for p in poly]
            ys = [float(p[1]) for p in poly]
            self.card_fence_badge.setText("已启用")
            set_dynamic_prop(self.card_fence_badge, "pillBadge", "ok")
            self.card_fence_val.setText(f"{max(xs) - min(xs):.0f} × {max(ys) - min(ys):.0f} mm")
        else:
            self.card_fence_badge.setText("全幅面")
            set_dynamic_prop(self.card_fence_badge, "pillBadge", "idle")
            self.card_fence_val.setText("280 × 180 mm")

        if not self.canvas.fence_edit_mode:
            if poly != self.canvas.region_polygon:
                self.canvas.set_region_polygon(poly)
        try:
            hx, hy = float(tel.get("X", 0.0)), float(tel.get("Y", 0.0))
            self.canvas.set_head_position(hx, hy, laser_on=(laser_pm > 0))
        except ValueError:
            pass

        # 刷新左下「当前打印」卡片与队列页
        jq = data.get("queue") or {}
        strm = jq.get("streamer") or {}
        st = str(strm.get("status", "idle"))
        queued_items = jq.get("queued") or []
        hist_items = jq.get("history") or []
        if st in ("preparing", "prefilling", "running", "pausing", "paused", "cooldown"):
            pct = int(round(float(strm.get("progress_pct", 0.0))))
            self.active_lbl.setText(f"{strm.get('job_name', '')} · {strm.get('message', st)}")
            self.active_prog.setValue(pct)
            self.job_pct_lbl.setText(f"{pct}%")
            is_paused = st in ("pausing", "paused")
            self.job_state_lbl.setText("已暂停" if is_paused else "加工中")
            self.job_state_lbl.setStyleSheet(
                f"color:{ACCENT_AMBER if is_paused else ACCENT_GREEN}; font-size:12px; font-weight:600;"
            )
            self.job_eta_lbl.setText(str(strm.get("message", st)))
        else:
            self.active_lbl.setText("当前无活动打印任务")
            self.active_prog.setValue(0)
            self.job_pct_lbl.setText("0%")
            if "ESTOP" in state_txt:
                self.job_state_lbl.setText("急停锁存")
                self.job_state_lbl.setStyleSheet(f"color:{ACCENT_RED}; font-size:12px; font-weight:600;")
            else:
                self.job_state_lbl.setText("空闲")
                self.job_state_lbl.setStyleSheet(f"color:{ACCENT_GREEN}; font-size:12px; font-weight:600;")
            self.job_eta_lbl.setText("等待队列任务")
        self.job_layers_lbl.setText(f"待打 {len(queued_items)} · 历史 {len(hist_items)}")

        self.queue_list.clear()
        for grp_name, items in (("待打", queued_items), ("历史", hist_items)):
            for j in items:
                r_rows = int(j.get("total_raster_rows", 0) or 0)
                v_segs = int(j.get("total_segments", 0) or 0)
                cnt_txt = f"{r_rows}行+{v_segs}段" if (r_rows and v_segs) else (f"光栅{r_rows}行" if r_rows else f"{v_segs}段")
                it = QListWidgetItem(f"[{grp_name}/{j.get('status')}] {j.get('name')} ({cnt_txt})")
                it.setData(Qt.UserRole, j.get("job_id"))
                self.queue_list.addItem(it)

    def _on_ws_event(self, ev: dict) -> None:
        code = str(ev.get("code", ""))
        detail = str(ev.get("detail", ""))
        lv = "ERROR" if any(k in code.upper() for k in ("ERR", "ESTOP", "FAIL", "ABORT")) else "WARN"
        self._append_diag_log(lv, f"{code} {detail}".strip())
        self.footer_lbl.setText(f"设备事件：{code} {detail}")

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
