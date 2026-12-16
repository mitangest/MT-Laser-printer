"""PC 桌面切片与远程监控客户端主窗口（PySide6）。

核心特性：
  - 导入 SVG / PNG·JPG·BMP 位图 / LightBurn·GRBL G-code / 40W 功率×速度测试网格。
  - 2D 交互画布实时叠加 RDK 绿色矩形/异形围栏与摄像头底图，任意带光越界精确加粗标红并禁用下发按钮。
  - 40W 料板×内容两级动态调光配置、料高模式选择、本次延时摄影开关（严格默认关闭）。
  - 局域网 mDNS 发现、6 位 PIN 配对、WS 10 Hz 实时状态同步、「仅加入队列」/「发送并自动打印」、
    实时摄像头监控与延时摄影 MP4 下载。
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
    QFrame,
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
    QSpinBox,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from pc_client.net import LanClient, discover_lan_devices
from pc_client.slicer import (
    CONTENT_TYPES,
    SliceLayerSpec,
    export_mtjob_file,
    generate_bidir_calibration_pattern,
    generate_power_speed_test_grid,
    get_material_names,
    parse_gcode_file,
    parse_svg_file,
    resolve_process,
    slice_raster_image,
)
from pc_client.ui.camera_panel import CameraMonitorPanel
from pc_client.ui.canvas import WorkspaceCanvas

DARK_STYLE = """
QMainWindow, QWidget { background: #0f172a; color: #e2e8f0; font-size: 13px; }
QGroupBox { border: 1px solid #334155; border-radius: 8px; margin-top: 10px; padding-top: 10px; font-weight: 600; color: #93c5fd; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
QPushButton { background: #1e293b; border: 1px solid #475569; border-radius: 6px; padding: 6px 12px; color: #f1f5f9; }
QPushButton:hover { background: #334155; }
QPushButton:disabled { background: #1e293b; color: #64748b; border-color: #334155; }
QPushButton#primary { background: #0f766e; border: none; font-weight: 700; color: #ffffff; }
QPushButton#primary:hover { background: #0d9488; }
QPushButton#primary:disabled { background: #334155; color: #64748b; }
QPushButton#estop { background: #dc2626; border: none; font-weight: 700; color: #ffffff; }
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QListWidget {
    background: #1e293b; border: 1px solid #475569; border-radius: 5px; padding: 4px 6px; color: #f8fafc;
}
QTabWidget::pane { border: 1px solid #334155; border-radius: 6px; }
QTabBar::tab { background: #1e293b; color: #94a3b8; padding: 7px 14px; border-top-left-radius: 6px; border-top-right-radius: 6px; }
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
        self.setWindowTitle("MT-Laser Studio · 40W 切片与局域网远程打印客户端")
        self.resize(1360, 820)
        self.setStyleSheet(DARK_STYLE)

        self.client = client or LanClient(host=host, port=port)
        self.design_name = "untitled_job"
        self.layer_settings: dict[str, dict] = {}
        self.last_status: dict = {}
        self._validation_ok: bool = False
        self._uploading: bool = False
        self._syncing_transform = False

        central = QWidget()
        self.setCentralWidget(central)
        main_lay = QVBoxLayout(central)
        main_lay.setContentsMargins(10, 8, 10, 8)
        main_lay.setSpacing(8)

        # ======================== 顶部工具栏 ========================
        top = QHBoxLayout()
        top.setSpacing(6)
        self.discover_btn = QPushButton("扫描局域网设备")
        self.discover_btn.clicked.connect(self._discover_devices)
        self.host_edit = QLineEdit(f"{self.client.host}:{self.client.port}")
        self.host_edit.setFixedWidth(160)
        self.pair_btn = QPushButton("PIN 配对连接")
        self.pair_btn.clicked.connect(self._pair_and_connect)
        self.conn_badge = QLabel("未连接")
        self.conn_badge.setStyleSheet("background:#334155; padding:4px 10px; border-radius:10px;")

        top.addWidget(self.discover_btn)
        top.addWidget(self.host_edit)
        top.addWidget(self.pair_btn)
        top.addWidget(self.conn_badge)
        top.addSpacing(14)

        self.import_svg_btn = QPushButton("导入 SVG")
        self.import_svg_btn.clicked.connect(self._import_svg)
        self.import_img_btn = QPushButton("导入位图")
        self.import_img_btn.clicked.connect(self._import_raster)
        self.import_gc_btn = QPushButton("导入 G-code")
        self.import_gc_btn.clicked.connect(self._import_gcode)
        self.test_grid_btn = QPushButton("40W 测试网格")
        self.test_grid_btn.clicked.connect(self.load_test_grid)
        self.bidir_calib_btn = QPushButton("双向对齐标尺")
        self.bidir_calib_btn.setToolTip("生成约 15 秒的 9 档（0.0~1.6 mm）双向游标对齐标尺，快速实测相位延迟 RLAG / 回差")
        self.bidir_calib_btn.clicked.connect(self.load_bidir_calibration)
        for b in (self.import_svg_btn, self.import_img_btn, self.import_gc_btn, self.test_grid_btn, self.bidir_calib_btn):
            top.addWidget(b)
        top.addStretch()

        self.estop_btn = QPushButton("急停 E-STOP")
        self.estop_btn.setObjectName("estop")
        self.estop_btn.setMinimumWidth(115)
        self.estop_btn.clicked.connect(self._send_estop)
        top.addWidget(self.estop_btn)
        main_lay.addLayout(top)

        # ======================== 主分栏：左 2D 画布 | 右工艺/监控/队列 ========================
        split = QSplitter(Qt.Horizontal)

        # 左区：画布 + 变换栏 + 越界红条警告
        left_w = QWidget()
        left_lay = QVBoxLayout(left_w)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)

        t_bar = QHBoxLayout()
        self.x_spin = QDoubleSpinBox(); self.x_spin.setRange(-200, 300); self.x_spin.setValue(20.0); self.x_spin.setPrefix("X ")
        self.y_spin = QDoubleSpinBox(); self.y_spin.setRange(-200, 250); self.y_spin.setValue(20.0); self.y_spin.setPrefix("Y ")
        self.scale_spin = QDoubleSpinBox(); self.scale_spin.setRange(0.1, 10.0); self.scale_spin.setSingleStep(0.1); self.scale_spin.setValue(1.0); self.scale_spin.setPrefix("缩放 ×")
        self.rot_spin = QDoubleSpinBox(); self.rot_spin.setRange(-180, 180); self.rot_spin.setSingleStep(15); self.rot_spin.setValue(0.0); self.rot_spin.setSuffix("°")
        for sp in (self.x_spin, self.y_spin, self.scale_spin, self.rot_spin):
            sp.valueChanged.connect(self._on_transform_spin)
            t_bar.addWidget(sp)
        self.fit_btn = QPushButton("适应台面")
        self.fit_btn.clicked.connect(lambda: self.canvas.fit_bed())
        t_bar.addWidget(self.fit_btn)
        t_bar.addStretch()
        left_lay.addLayout(t_bar)

        self.canvas = WorkspaceCanvas()
        self.canvas.validationChanged.connect(self._on_validation_changed)
        self.canvas.transformChanged.connect(self._on_canvas_transform)
        left_lay.addWidget(self.canvas, 1)

        self.oob_banner = QLabel("尚未导入图稿（绿色框为 RDK 已标定围栏，任意越界部分将精确加粗标红并禁止下发）")
        self.oob_banner.setWordWrap(True)
        self.oob_banner.setStyleSheet("background:#1e293b; color:#cbd5e1; padding:8px 12px; border-radius:6px; font-weight:600;")
        left_lay.addWidget(self.oob_banner)
        split.addWidget(left_w)

        # 右区：三页签（工艺与下发 / 实时监控与标定 / 队列与历史）
        self.right_tabs = QTabWidget()
        self.right_tabs.addTab(self._build_process_tab(), "工艺与下发")
        self.camera_panel = CameraMonitorPanel(self.client)
        self.camera_panel.underlayRequested.connect(self.canvas.set_background_image)
        self.camera_panel.remoteNotice.connect(self._set_status_msg)
        self.right_tabs.addTab(self.camera_panel, "实时监控与标定")
        self.right_tabs.addTab(self._build_queue_tab(), "队列与历史")
        split.addWidget(self.right_tabs)
        split.setSizes([840, 480])
        main_lay.addWidget(split, 1)

        # 底部状态栏
        self.footer_lbl = QLabel("就绪 · 支持离线切片导出 .mtjob 或连接 RDK X5 局域网一键打印")
        self.footer_lbl.setStyleSheet("color:#94a3b8; font-size:12px;")
        main_lay.addWidget(self.footer_lbl)

        self.wsStatusReceived.connect(self._on_ws_status)
        self.wsEventReceived.connect(self._on_ws_event)
        self.asyncMessage.connect(self._set_status_msg)
        self.discoveredEndpoint.connect(self._apply_discovered_endpoint)
        self.uploadFinished.connect(self._on_upload_finished)
        self._apply_material_defaults()

    # ======================== 右侧工艺与下发页 ========================

    def _build_process_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(8)

        # 1. 40W 材料与内容工艺参数
        mat_box = QGroupBox("40W 料板档案 × 内容类型动态调光")
        form = QFormLayout(mat_box)
        self.mat_combo = QComboBox()
        self.mat_combo.addItems(get_material_names())
        self.mat_combo.currentTextChanged.connect(self._apply_material_defaults)
        form.addRow("料板材质:", self.mat_combo)

        self.content_combo = QComboBox()
        for key, info in CONTENT_TYPES.items():
            self.content_combo.addItem(info["label"], key)
        self.content_combo.setCurrentIndex(1)  # 默认线条雕刻
        self.content_combo.currentIndexChanged.connect(self._apply_material_defaults)
        form.addRow("内容类型:", self.content_combo)

        self.pwr_spin = QSpinBox(); self.pwr_spin.setRange(0, 1000); self.pwr_spin.setSuffix(" ‰ (×0.04W)")
        self.pwr_spin.setToolTip("激光基准功率 (0..1000‰，1000‰ = 100% 满功率)")
        self.min_pwr_spin = QSpinBox(); self.min_pwr_spin.setRange(0, 1000); self.min_pwr_spin.setSuffix(" ‰")
        self.min_pwr_spin.setToolTip("设为 0 启用恒定线能量密度 M4 动态调光（推荐，消除线段两头过烧）")
        self.spd_spin = QDoubleSpinBox(); self.spd_spin.setRange(0.5, 100.0); self.spd_spin.setSuffix(" mm/s")
        self.passes_spin = QSpinBox(); self.passes_spin.setRange(1, 10)
        self.z_step_spin = QDoubleSpinBox(); self.z_step_spin.setRange(0.0, 10.0); self.z_step_spin.setSingleStep(0.5); self.z_step_spin.setSuffix(" mm")

        form.addRow("基准功率:", self.pwr_spin)
        form.addRow("拐角底限:", self.min_pwr_spin)
        form.addRow("加工速度:", self.spd_spin)
        form.addRow("加工遍数:", self.passes_spin)
        form.addRow("逐遍下沉:", self.z_step_spin)
        lay.addWidget(mat_box)

        # 1.5 原生硬件光栅参数（位图 16 级真灰度 / 抖动 / 行距 / 过冲 / 双向回差补偿）
        ras_box = QGroupBox("位图硬件光栅参数 (1 kHz 亚像素扫描)")
        rform = QFormLayout(ras_box)
        self.raster_mode_combo = QComboBox()
        self.raster_mode_combo.addItem("16 级真灰度 (推荐)", "grayscale_16")
        self.raster_mode_combo.addItem("Floyd-Steinberg 抖动", "floyd_steinberg")
        self.raster_mode_combo.addItem("Atkinson 抖动", "atkinson")
        self.raster_mode_combo.addItem("二值阈值", "threshold")
        rform.addRow("灰度/抖动:", self.raster_mode_combo)

        ras_row = QHBoxLayout()
        self.line_interval_spin = QDoubleSpinBox()
        self.line_interval_spin.setRange(0.05, 0.50)
        self.line_interval_spin.setSingleStep(0.05)
        self.line_interval_spin.setValue(0.15)
        self.line_interval_spin.setPrefix("行距 ")
        self.line_interval_spin.setSuffix(" mm")
        self.line_interval_spin.setToolTip("光栅行距：细字/动漫线稿建议 0.10~0.15 mm")

        self.overscan_spin = QDoubleSpinBox()
        self.overscan_spin.setRange(1.0, 15.0)
        self.overscan_spin.setSingleStep(0.5)
        self.overscan_spin.setValue(6.0)
        self.overscan_spin.setPrefix("过冲 ")
        self.overscan_spin.setSuffix(" mm")
        self.overscan_spin.setToolTip("行首/行尾关光过冲跑道，推荐 6.0 mm 以完整容纳 200 ms 宽带 EI 双峰零振加速段")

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
        self.raster_scan_axis_combo.setToolTip(
            "沿 Y 轴纵向逐列扫描、X 轴逐列微步进给，可避开 X 轴高速往复微振（需 STM32 最新固件 RY=1）"
        )
        self.raster_scan_axis_combo.currentIndexChanged.connect(self._on_scan_axis_changed)
        rform.addRow("扫描轴向:", self.raster_scan_axis_combo)

        self.raster_scan_dir_combo = QComboBox()
        self.raster_scan_dir_combo.addItem("单向高精度 (消波浪/零回差 · 推荐)", False)
        self.raster_scan_dir_combo.addItem("双向扫描 (更快)", True)
        self.raster_scan_dir_combo.setToolTip(
            "单向扫描使所有相邻扫描行/列同相位且双向回差严格归零，显著消除光栅波浪条纹与边缘毛刺"
        )
        self.raster_scan_dir_combo.currentIndexChanged.connect(self._update_raster_ghost_hint)
        self.backlash_spin.valueChanged.connect(self._update_raster_ghost_hint)
        rform.addRow("扫描方向:", self.raster_scan_dir_combo)

        self.raster_ghost_hint = QLabel(
            "提示：当前为「双向扫描」且回差为 0.00 mm。若实机出现重影，请先点击顶部「双向对齐标尺」"
            "测出齐平档位 d mm，并在 RDK 设置调大「相位延迟 RLAG」（或填回差=d）；精细图推荐切回「单向高精度」。"
        )
        self.raster_ghost_hint.setWordWrap(True)
        self.raster_ghost_hint.setStyleSheet(
            "background:#451a03; color:#fde68a; border:1px solid #d97706; border-radius:5px; padding:5px 8px; font-size:11px;"
        )
        self.raster_ghost_hint.setVisible(False)
        rform.addRow(self.raster_ghost_hint)
        lay.addWidget(ras_box)

        # 2. 打印前选项：料高模式 + 本次延时摄影开关（严格默认关闭）
        opt_box = QGroupBox("打印前选项（料高 & 延时摄影）")
        oform = QFormLayout(opt_box)
        self.z_mode_combo = QComboBox()
        self.z_mode_combo.addItem("自动多触测高对焦 (auto_probe)", "auto_probe")
        self.z_mode_combo.addItem("沿用已锁存手动焦面 (manual_direct)", "manual_direct")
        self.z_mode_combo.addItem("按料板厚度推算焦面 (manual_thickness)", "manual_thickness")
        oform.addRow("定料高模式:", self.z_mode_combo)

        self.thick_spin = QDoubleSpinBox(); self.thick_spin.setRange(0.0, 55.5); self.thick_spin.setValue(3.0); self.thick_spin.setSuffix(" mm")
        oform.addRow("料板厚度:", self.thick_spin)

        tl_row = QHBoxLayout()
        self.timelapse_chk = QCheckBox("开启本次延时摄影（默认关闭）")
        self.timelapse_chk.setChecked(False)  # 严格默认关闭！
        self.timelapse_iv_combo = QComboBox()
        for sec in (5, 15, 30, 60):
            self.timelapse_iv_combo.addItem(f"每 {sec} 秒", sec)
        self.timelapse_iv_combo.setEnabled(False)
        self.timelapse_chk.toggled.connect(self.timelapse_iv_combo.setEnabled)
        tl_row.addWidget(self.timelapse_chk)
        tl_row.addWidget(self.timelapse_iv_combo)
        oform.addRow(tl_row)
        lay.addWidget(opt_box)

        # 3. 导出与下发按钮（越界时强制禁用）
        self.export_btn = QPushButton("导出本地 .mtjob 切片包")
        self.export_btn.clicked.connect(self._export_local_mtjob)
        self.queue_only_btn = QPushButton("仅加入 RDK 队列")
        self.queue_only_btn.clicked.connect(lambda: self._send_to_rdk(auto_start=False))
        self.auto_print_btn = QPushButton("发送并自动打印")
        self.auto_print_btn.setObjectName("primary")
        self.auto_print_btn.setMinimumHeight(42)
        self.auto_print_btn.clicked.connect(lambda: self._send_to_rdk(auto_start=True))

        self.export_btn.setEnabled(False)
        self.queue_only_btn.setEnabled(False)
        self.auto_print_btn.setEnabled(False)

        lay.addWidget(self.export_btn)
        btn_row = QHBoxLayout()
        btn_row.addWidget(self.queue_only_btn, 1)
        btn_row.addWidget(self.auto_print_btn, 2)
        lay.addLayout(btn_row)
        lay.addStretch()
        return w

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

    # ======================== 核心业务逻辑 ========================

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

    def _on_canvas_transform(self, x: float, y: float, w: float, h: float, rot: float) -> None:
        self._syncing_transform = True
        self.x_spin.setValue(round(x, 2))
        self.y_spin.setValue(round(y, 2))
        self.rot_spin.setValue(round(rot, 1))
        self._syncing_transform = False

    def _on_transform_spin(self) -> None:
        if self._syncing_transform:
            return
        self.canvas.set_transform(
            self.x_spin.value(),
            self.y_spin.value(),
            self.scale_spin.value(),
            self.rot_spin.value(),
        )

    def _on_validation_changed(self, ok: bool, result) -> None:
        self._validation_ok = bool(ok)
        self.export_btn.setEnabled(ok)
        self.queue_only_btn.setEnabled(ok and not self._uploading)
        self.auto_print_btn.setEnabled(ok and not self._uploading)
        if ok:
            self.oob_banner.setText(f"✓ {result.summary}")
            self.oob_banner.setStyleSheet("background:#064e3b; color:#a7f3d0; padding:8px 12px; border-radius:6px; font-weight:700;")
        else:
            self.oob_banner.setText(f"✕ {result.summary}（越界路径已加粗标红，下发按钮已锁定）")
            self.oob_banner.setStyleSheet("background:#7f1d1d; color:#fecaca; padding:8px 12px; border-radius:6px; font-weight:700;")

    def _import_svg(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入 SVG 矢量图", "", "SVG Files (*.svg)")
        if not path:
            return
        try:
            paths = parse_svg_file(path)
            self.design_name = Path(path).stem
            self.canvas.set_design_paths(paths, reset_transform=True)
            self._set_status_msg(f"已导入 SVG：{self.design_name}（{len(paths)} 条路径）")
        except Exception as exc:
            QMessageBox.warning(self, "SVG 导入失败", str(exc))

    def _import_raster(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入位图", "", "Images (*.png *.jpg *.jpeg *.bmp)")
        if not path:
            return
        try:
            self.design_name = Path(path).stem
            self.content_combo.setCurrentIndex(0)  # 切换至位图浅雕预设
            self.canvas.set_raster_image(path, width_mm=60.0, keep_vectors=False)
            eff_w, eff_h = self.canvas.get_raster_effective_size_mm()
            self._set_status_msg(
                f"已导入原生硬件光栅位图：{self.design_name}（{eff_w:.1f}×{eff_h:.1f} mm，支持拖拽缩放与 16 级真灰度）"
            )
        except Exception as exc:
            QMessageBox.warning(self, "位图导入失败", str(exc))

    def _import_gcode(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "导入 GRBL G-code", "", "G-code (*.gc *.gcode *.nc *.txt)")
        if not path:
            return
        try:
            paths = parse_gcode_file(path)
            self.design_name = Path(path).stem
            self.canvas.set_design_paths(paths, reset_transform=True)
            self._set_status_msg(f"已导入 G-code：{self.design_name}（{len(paths)} 条路径）")
        except Exception as exc:
            QMessageBox.warning(self, "G-code 导入失败", str(exc))

    def _update_raster_ghost_hint(self) -> None:
        is_bidir = bool(self.raster_scan_dir_combo.currentData())
        zero_backlash = self.backlash_spin.value() < 0.005
        self.raster_ghost_hint.setVisible(is_bidir and zero_backlash)

    def _on_scan_axis_changed(self) -> None:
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
        self.canvas.set_preset_raster(rows, cfg, label_paths=labels)
        self._set_status_msg(
            f"已生成 {str(axis).upper()} 轴双向对齐标尺（0.0~1.6 mm，{spd:g} mm/s / {pwr}‰）："
            f"推荐 40 mm/s 标定一次基准 RLAG（齐平档 d mm -> 增 d/80×1000 ms），其余速度固件自动自适应"
        )

    def load_test_grid(self) -> None:
        mat = self.mat_combo.currentText()
        paths = generate_power_speed_test_grid(
            origin_x=20.0,
            origin_y=20.0,
            material_name=mat,
        )
        pwrs = sorted({int(p.power_permille) for p in paths if p.power_permille is not None})
        spds = sorted({float(p.speed_mm_s) for p in paths if p.speed_mm_s is not None})
        p_str = "/".join(str(p) for p in pwrs)
        s_str = "/".join(f"{s:g}" for s in spds)
        self.design_name = f"40W_测试网格_{mat}"
        self.canvas.set_design_paths(paths, reset_transform=True)
        self._set_status_msg(
            f"已生成测试网格（{mat}）：左→右功率 {p_str}‰ ｜ 上→下速度 {s_str} mm/s（右上最慢最强，左下最快最弱）"
        )

    def _build_current_layers(self) -> list[SliceLayerSpec]:
        paths = self.canvas.get_transformed_paths()
        ctype = self.content_combo.currentData() or "vector_engrave"
        by_layer: dict[str, list] = {}
        for vp in paths:
            by_layer.setdefault(vp.layer_id, []).append(vp)
        specs = []
        is_preset = self.canvas.has_preset_raster()
        for lid, plist in by_layer.items():
            eff_type = "raster_engrave" if all(p.is_raster for p in plist) else ctype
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
            dither_mode=self.raster_mode_combo.currentData() or "grayscale_16",
            overscan_mm=self.overscan_spin.value(),
            backlash_mm=self.backlash_spin.value(),
            power_permille=self.pwr_spin.value(),
            speed_mm_s=self.spd_spin.value(),
            bidirectional=bool(self.raster_scan_dir_combo.currentData()),
            scan_axis=self.raster_scan_axis_combo.currentData() or "x",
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
            axis_tag = "列·Y扫" if (meta.get("raster_cfg") or {}).get("scan_axis") == "y" else "行·X扫"
            self._set_status_msg(f"已导出 {Path(out).name}（光栅 {r_cnt} {axis_tag} / 矢量 {v_cnt} 段，预估 {meta['est_seconds']} s）")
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
        self._set_status_msg("正在切片校验并上传至 RDK X5…")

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

        # 同步围栏与激光头位置到画布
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
