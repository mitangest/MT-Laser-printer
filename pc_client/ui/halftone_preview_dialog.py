"""1:1 实时网点与激光光斑烧蚀对比预览弹窗（阶段 1 · FM/AM 加网调参助手）。"""
from __future__ import annotations

import io
import time

import numpy as np
from PIL import Image
from PySide6.QtCore import Qt, QPoint, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from pc_client.slicer.halftone import (
    AM_HALFTONE_MODES,
    FM_HALFTONE_MODES,
    HalftonePreprocessConfig,
    apply_halftone,
    is_am_mode,
    is_fm_mode,
    preprocess_grayscale,
    simulate_burn_preview,
)

# 与主界面一致的统一模式下拉选项表
RASTER_MODE_CHOICES: tuple[tuple[str, str], ...] = (
    ("256 级真灰度 (8-bit PWM · 推荐)", "grayscale_256"),
    ("16 级真灰度 (4-bit 兼容)", "grayscale_16"),
    ("FM · 蓝噪声调频 (极速·零虫纹)", "blue_noise"),
    ("FM · Ostromoukhov 自适应调频", "ostromoukhov"),
    ("FM · Jarvis 调频 (人像推荐)", "jarvis"),
    ("FM · Stucki 调频 (锐利照片)", "stucki"),
    ("FM · Floyd-Steinberg 蛇形", "floyd_steinberg"),
    ("FM · Atkinson 抖动 (高光通透)", "atkinson"),
    ("AM · 调幅圆点 (45° 抗糊黑·推荐)", "am_euclidean"),
    ("AM · 调幅椭圆点", "am_ellipse"),
    ("AM · 调幅菱形点", "am_diamond"),
    ("AM · 调幅线网 (版画条纹)", "am_line"),
    ("二值阈值", "threshold"),
)


def _pil_to_qpixmap(img: Image.Image) -> QPixmap:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    pm = QPixmap()
    pm.loadFromData(buf.getvalue())
    return pm


class _SyncZoomView(QGraphicsView):
    """支持滚轮缩放与拖拽漫游、并可向对侧视图同步缩放/偏移的轻量图像预览器。"""

    viewChanged = Signal(float, float, float)  # (scale, norm_cx, norm_cy)

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.Antialiasing, False)
        self.setRenderHint(QPainter.SmoothPixmapTransform, False)
        self.setBackgroundBrush(QBrush(QColor("#121316")))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self._pm_item: QGraphicsPixmapItem | None = None
        self._panning = False
        self._pan_last: QPoint | None = None
        self._syncing = False
        self.setToolTip(f"{title}：滚轮放大查看单个网点，按住左键或右键拖动画布")

    def set_pixmap(self, pm: QPixmap, fit: bool = False) -> None:
        first = self._pm_item is None
        if self._pm_item is None:
            self._pm_item = self._scene.addPixmap(pm)
        else:
            self._pm_item.setPixmap(pm)
        self._scene.setSceneRect(0, 0, max(1, pm.width()), max(1, pm.height()))
        if fit or first:
            self.fit_view()

    def fit_view(self) -> None:
        if self._pm_item is None:
            return
        self.resetTransform()
        self.fitInView(self._scene.sceneRect(), Qt.KeepAspectRatio)

    def set_zoom_factor(self, factor: float) -> None:
        if self._pm_item is None:
            return
        f = max(0.15, min(16.0, float(factor)))
        self.resetTransform()
        self.scale(f, f)

    def _emit_sync(self) -> None:
        if self._syncing or self._pm_item is None:
            return
        rect = self._scene.sceneRect()
        if rect.width() <= 0 or rect.height() <= 0:
            return
        center = self.mapToScene(self.viewport().rect().center())
        self.viewChanged.emit(self.transform().m11(), center.x() / rect.width(), center.y() / rect.height())

    def apply_synced_view(self, scale_val: float, norm_cx: float, norm_cy: float) -> None:
        if self._pm_item is None:
            return
        self._syncing = True
        try:
            rect = self._scene.sceneRect()
            self.resetTransform()
            self.scale(scale_val, scale_val)
            self.centerOn(norm_cx * rect.width(), norm_cy * rect.height())
        finally:
            self._syncing = False

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            return
        fac = 1.25 if delta > 0 else 0.8
        cur = self.transform().m11()
        if 0.15 <= cur * fac <= 16.0:
            self.scale(fac, fac)
            self._emit_sync()

    def mousePressEvent(self, event) -> None:
        if event.button() in (Qt.LeftButton, Qt.RightButton):
            self._panning = True
            self._pan_last = event.pos()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._panning and self._pan_last is not None:
            diff = event.pos() - self._pan_last
            self._pan_last = event.pos()
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - diff.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - diff.y())
            self._emit_sync()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._panning:
            self._panning = False
            self._pan_last = None
            self.setCursor(Qt.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)


class HalftonePreviewDialog(QDialog):
    """1:1 激光网点与物理光斑烧蚀对比预览弹窗（支持实时调节 Gamma / Dot-Gain / USM / LPI / 网角）。"""

    def __init__(
        self,
        source_image: Image.Image,
        width_mm: float,
        height_mm: float,
        *,
        dither_mode: str = "blue_noise",
        line_interval_mm: float = 0.15,
        preserve_native_res: bool = True,
        scan_axis: str = "x",
        preprocess_cfg: HalftonePreprocessConfig | None = None,
        threshold: int = 128,
        am_lpi: float = 45.0,
        am_angle_deg: float = 45.0,
        fm_isotropic: bool = True,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("1:1 网点与光斑烧蚀预览（FM 调频 / AM 调幅 / Dot-Gain 调优）")
        self.resize(1120, 680)
        self._src_img = source_image.convert("L")
        self._width_mm = max(1.0, float(width_mm))
        self._height_mm = max(1.0, float(height_mm))
        self._scan_axis = str(scan_axis or "x").lower()
        self._last_stats: dict = {}

        cfg = preprocess_cfg if preprocess_cfg is not None else HalftonePreprocessConfig()

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.timeout.connect(self.render_preview_now)

        root = QHBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        # ======================== 左侧：原图 vs 加网同步缩放对比区 ========================
        left_w = QWidget()
        left_lay = QVBoxLayout(left_w)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.fit_btn = QPushButton("适应窗口")
        self.z1_btn = QPushButton("1:1 像素")
        self.z2_btn = QPushButton("200%")
        self.z4_btn = QPushButton("400% 看网点")
        self.sim_spot_chk = QCheckBox("模拟 0.10 mm 激光光斑热扩散")
        self.sim_spot_chk.setChecked(True)
        self.sim_spot_chk.toggled.connect(lambda _: self._schedule_render(fast=True))

        self.fit_btn.clicked.connect(self._fit_both)
        self.z1_btn.clicked.connect(lambda: self._zoom_both(1.0))
        self.z2_btn.clicked.connect(lambda: self._zoom_both(2.0))
        self.z4_btn.clicked.connect(lambda: self._zoom_both(4.0))

        for b in (self.fit_btn, self.z1_btn, self.z2_btn, self.z4_btn):
            bar.addWidget(b)
        bar.addSpacing(8)
        bar.addWidget(self.sim_spot_chk)
        bar.addStretch()
        left_lay.addLayout(bar)

        split = QSplitter(Qt.Horizontal)
        orig_box = QGroupBox("原图（裁剪/旋转后灰度）")
        orig_lay = QVBoxLayout(orig_box)
        orig_lay.setContentsMargins(4, 6, 4, 4)
        self.orig_view = _SyncZoomView("原图预览")
        orig_lay.addWidget(self.orig_view)

        ht_box = QGroupBox("实时加网 / 烧蚀模拟效果")
        ht_lay = QVBoxLayout(ht_box)
        ht_lay.setContentsMargins(4, 6, 4, 4)
        self.halftone_view = _SyncZoomView("加网预览")
        ht_lay.addWidget(self.halftone_view)

        self.orig_view.viewChanged.connect(self.halftone_view.apply_synced_view)
        self.halftone_view.viewChanged.connect(self.orig_view.apply_synced_view)

        split.addWidget(orig_box)
        split.addWidget(ht_box)
        split.setSizes([420, 420])
        left_lay.addWidget(split, 1)

        self.stats_lbl = QLabel("就绪")
        self.stats_lbl.setStyleSheet(
            "color:#86EFAC; font-size:12px; padding:5px 8px; background:#24262A; border:1px solid #2A2C31; border-radius:6px;"
        )
        left_lay.addWidget(self.stats_lbl)
        root.addWidget(left_w, 1)

        # ======================== 右侧：参数调节栏 ========================
        ctrl_w = QWidget()
        ctrl_w.setFixedWidth(310)
        ctrl_lay = QVBoxLayout(ctrl_w)
        ctrl_lay.setContentsMargins(0, 0, 0, 0)
        ctrl_lay.setSpacing(8)

        alg_box = QGroupBox("加网算法与分辨率")
        aform = QFormLayout(alg_box)
        aform.setSpacing(6)
        self.mode_combo = QComboBox()
        for label, key in RASTER_MODE_CHOICES:
            self.mode_combo.addItem(label, key)
        idx = self.mode_combo.findData(str(dither_mode or "blue_noise").lower())
        if idx >= 0:
            self.mode_combo.setCurrentIndex(idx)
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        aform.addRow("算法:", self.mode_combo)

        self.line_interval_spin = QDoubleSpinBox()
        self.line_interval_spin.setRange(0.05, 0.50)
        self.line_interval_spin.setSingleStep(0.05)
        self.line_interval_spin.setValue(float(line_interval_mm))
        self.line_interval_spin.setSuffix(" mm")
        self.line_interval_spin.valueChanged.connect(lambda _: self._schedule_render())
        aform.addRow("行距:", self.line_interval_spin)

        self.preserve_native_chk = QCheckBox("保持原图分辨率 / AM 50µm")
        self.preserve_native_chk.setChecked(bool(preserve_native_res))
        self.preserve_native_chk.toggled.connect(lambda _: self._schedule_render())
        aform.addRow(self.preserve_native_chk)

        self.fm_iso_chk = QCheckBox("FM 按行距等方网格（防糊黑推荐）")
        self.fm_iso_chk.setChecked(bool(fm_isotropic))
        self.fm_iso_chk.toggled.connect(lambda _: self._schedule_render())
        aform.addRow(self.fm_iso_chk)
        ctrl_lay.addWidget(alg_box)

        pre_box = QGroupBox("图像预处理与网点扩大补偿")
        pform = QFormLayout(pre_box)
        pform.setSpacing(6)

        self.gamma_spin = QDoubleSpinBox()
        self.gamma_spin.setRange(0.40, 2.50)
        self.gamma_spin.setSingleStep(0.05)
        self.gamma_spin.setDecimals(2)
        self.gamma_spin.setValue(float(cfg.gamma))
        self.gamma_spin.setToolTip(">1.0 提亮中间调，对抗 40W 激光木材/纸板偏黑")
        self.gamma_spin.valueChanged.connect(lambda _: self._schedule_render())
        pform.addRow("Gamma 伽马:", self.gamma_spin)

        self.dot_gain_spin = QSpinBox()
        self.dot_gain_spin.setRange(0, 45)
        self.dot_gain_spin.setSingleStep(1)
        self.dot_gain_spin.setValue(int(round(cfg.dot_gain * 100.0)))
        self.dot_gain_spin.setSuffix(" %")
        self.dot_gain_spin.setToolTip("预收缩中间调黑度抵消激光热扩散（纸板/椴木推荐 15–25%）")
        self.dot_gain_spin.valueChanged.connect(lambda _: self._schedule_render())
        pform.addRow("Dot-Gain 补偿:", self.dot_gain_spin)

        self.sharpen_spin = QDoubleSpinBox()
        self.sharpen_spin.setRange(0.0, 2.0)
        self.sharpen_spin.setSingleStep(0.1)
        self.sharpen_spin.setDecimals(1)
        self.sharpen_spin.setValue(float(cfg.sharpen_amount))
        self.sharpen_spin.valueChanged.connect(lambda _: self._schedule_render())
        pform.addRow("USM 锐化:", self.sharpen_spin)

        self.brightness_spin = QSpinBox()
        self.brightness_spin.setRange(-80, 80)
        self.brightness_spin.setSingleStep(5)
        self.brightness_spin.setValue(int(cfg.brightness))
        self.brightness_spin.valueChanged.connect(lambda _: self._schedule_render())
        pform.addRow("亮度微调:", self.brightness_spin)

        self.contrast_spin = QDoubleSpinBox()
        self.contrast_spin.setRange(0.50, 2.00)
        self.contrast_spin.setSingleStep(0.05)
        self.contrast_spin.setDecimals(2)
        self.contrast_spin.setValue(float(cfg.contrast))
        self.contrast_spin.valueChanged.connect(lambda _: self._schedule_render())
        pform.addRow("对比度:", self.contrast_spin)

        self.threshold_lbl = QLabel("二值阈值:")
        self.threshold_spin = QSpinBox()
        self.threshold_spin.setRange(1, 254)
        self.threshold_spin.setValue(int(threshold))
        self.threshold_spin.valueChanged.connect(lambda _: self._schedule_render(fast=True))
        pform.addRow(self.threshold_lbl, self.threshold_spin)
        ctrl_lay.addWidget(pre_box)

        self.am_box = QGroupBox("AM 调幅网屏参数")
        amform = QFormLayout(self.am_box)
        amform.setSpacing(6)
        self.am_lpi_spin = QDoubleSpinBox()
        self.am_lpi_spin.setRange(20.0, 90.0)
        self.am_lpi_spin.setSingleStep(5.0)
        self.am_lpi_spin.setDecimals(1)
        self.am_lpi_spin.setValue(float(am_lpi))
        self.am_lpi_spin.setSuffix(" LPI")
        self.am_lpi_spin.valueChanged.connect(lambda _: self._schedule_render(fast=True))
        amform.addRow("网线频率:", self.am_lpi_spin)

        self.am_angle_spin = QDoubleSpinBox()
        self.am_angle_spin.setRange(0.0, 90.0)
        self.am_angle_spin.setSingleStep(5.0)
        self.am_angle_spin.setDecimals(1)
        self.am_angle_spin.setValue(float(am_angle_deg))
        self.am_angle_spin.setSuffix(" °")
        self.am_angle_spin.valueChanged.connect(lambda _: self._schedule_render(fast=True))
        amform.addRow("网屏角度:", self.am_angle_spin)
        ctrl_lay.addWidget(self.am_box)

        ctrl_lay.addStretch()

        btn_row = QHBoxLayout()
        self.reset_btn = QPushButton("重置预处理")
        self.reset_btn.clicked.connect(self._reset_preprocess)
        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)
        self.apply_btn = QPushButton("应用参数")
        self.apply_btn.setObjectName("primary")
        self.apply_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.reset_btn)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.apply_btn)
        ctrl_lay.addLayout(btn_row)
        root.addWidget(ctrl_w)

        self._update_mode_visibility()
        self.render_preview_now(fit=True)

    def _fit_both(self) -> None:
        self.orig_view.fit_view()
        self.halftone_view.fit_view()

    def _zoom_both(self, factor: float) -> None:
        self.orig_view.set_zoom_factor(factor)
        self.halftone_view.set_zoom_factor(factor)

    def _reset_preprocess(self) -> None:
        mode = self.mode_combo.currentData() or "blue_noise"
        self.gamma_spin.setValue(1.0)
        self.dot_gain_spin.setValue(15 if (is_fm_mode(mode) or is_am_mode(mode)) else 0)
        self.sharpen_spin.setValue(0.0)
        self.brightness_spin.setValue(0)
        self.contrast_spin.setValue(1.0)

    def _update_mode_visibility(self) -> None:
        mode = str(self.mode_combo.currentData() or "blue_noise").lower()
        self.am_box.setVisible(is_am_mode(mode))
        self.fm_iso_chk.setVisible(is_fm_mode(mode))
        is_thresh = mode == "threshold"
        self.threshold_lbl.setVisible(is_thresh)
        self.threshold_spin.setVisible(is_thresh)

    def _on_mode_changed(self) -> None:
        self._update_mode_visibility()
        self._schedule_render()

    def _schedule_render(self, fast: bool = False) -> None:
        mode = str(self.mode_combo.currentData() or "blue_noise").lower()
        instant = fast or mode in ("blue_noise", "grayscale_256", "grayscale_16", "threshold") or is_am_mode(mode)
        self._debounce.start(15 if instant else 120)

    def selected_params(self) -> dict:
        """返回用户在预览弹窗中确认的全套光栅加网与预处理参数。"""
        return {
            "dither_mode": str(self.mode_combo.currentData() or "blue_noise"),
            "line_interval_mm": float(self.line_interval_spin.value()),
            "preserve_native_res": bool(self.preserve_native_chk.isChecked()),
            "fm_isotropic": bool(self.fm_iso_chk.isChecked()),
            "threshold": int(self.threshold_spin.value()),
            "am_lpi": float(self.am_lpi_spin.value()),
            "am_angle_deg": float(self.am_angle_spin.value()),
            "preprocess_cfg": HalftonePreprocessConfig(
                gamma=float(self.gamma_spin.value()),
                dot_gain=float(self.dot_gain_spin.value()) * 0.01,
                sharpen_amount=float(self.sharpen_spin.value()),
                brightness=int(self.brightness_spin.value()),
                contrast=float(self.contrast_spin.value()),
                white_clip=247,
            ),
        }

    def render_preview_now(self, fit: bool = False) -> dict:
        """立即执行一次实时预览渲染并返回统计信息（同时供离屏单元测试调用）。"""
        t0 = time.perf_counter()
        p = self.selected_params()
        mode = p["dither_mode"]
        step_mm = max(0.05, min(1.0, p["line_interval_mm"]))
        is_y = self._scan_axis == "y"
        is_diag = self._scan_axis in ("d45", "d135", "cross45")
        w_mm, h_mm = self._width_mm, self._height_mm
        src_w, src_h = self._src_img.size

        use_fm_iso = is_fm_mode(mode) and p["fm_isotropic"]
        use_am_hires = is_am_mode(mode) and p["preserve_native_res"]

        # 计算与真实切片一致的物理采样网格（预览中对串行误差扩散模式设置上限 450 px 保持交互流畅）
        max_serial = 450
        is_serial_ed = mode in ("floyd_steinberg", "atkinson", "jarvis", "stucki", "ostromoukhov")

        if is_diag:
            max_diag_mm = min(w_mm, h_mm) * 1.41421356
            hw_min_pw = max(50, min(1000, int((max_diag_mm * 1000.0 + 2239.0) // 2240)))
            src_diag_mm = ((w_mm / max(1, src_w)) ** 2 * 0.5 + (h_mm / max(1, src_h)) ** 2 * 0.5) ** 0.5
            if use_fm_iso:
                pw_um = max(hw_min_pw, min(1000, int(round(step_mm * 1000.0))))
            elif use_am_hires:
                pw_um = hw_min_pw
            elif p["preserve_native_res"]:
                pw_um = max(hw_min_pw, min(1000, int(round(min(step_mm, src_diag_mm) * 1000.0))))
            else:
                pw_um = max(hw_min_pw, min(1000, int(round(step_mm * 1000.0))))
            grid_step = max(0.05, min(step_mm, pw_um * 0.001))
            cols = max(2, min(2240, int(round(w_mm / grid_step))))
            rows_n = max(2, min(2240, int(round(h_mm / grid_step))))
        elif is_y:
            cols = max(2, int(round(w_mm / step_mm)))
            base_rows = max(2, min(2240, int(round(h_mm / step_mm))))
            hw_max = max(2, min(2240, int((h_mm * 1000.0) // 50)))
            if use_fm_iso:
                rows_n = base_rows
            elif use_am_hires:
                rows_n = max(base_rows, hw_max)
            elif p["preserve_native_res"]:
                rows_n = max(2, min(hw_max, max(base_rows, src_h)))
            else:
                rows_n = base_rows
            pw_um = max(50, min(1000, int(round((h_mm / rows_n) * 1000.0))))
        else:
            rows_n = max(2, int(round(h_mm / step_mm)))
            base_cols = max(2, min(2240, int(round(w_mm / step_mm))))
            hw_max = max(2, min(2240, int((w_mm * 1000.0) // 50)))
            if use_fm_iso:
                cols = base_cols
            elif use_am_hires:
                cols = max(base_cols, hw_max)
            elif p["preserve_native_res"]:
                cols = max(2, min(hw_max, max(base_cols, src_w)))
            else:
                cols = base_cols
            pw_um = max(50, min(1000, int(round((w_mm / cols) * 1000.0))))

        # 若为串行误差扩散且超大图，等比轻度降采样到预览预算内保持流畅
        eval_cols, eval_rows = cols, rows_n
        if is_serial_ed and max(eval_cols, eval_rows) > max_serial:
            scale = max_serial / float(max(eval_cols, eval_rows))
            eval_cols = max(2, int(round(eval_cols * scale)))
            eval_rows = max(2, int(round(eval_rows * scale)))

        work_img = self._src_img.resize((eval_cols, eval_rows), Image.Resampling.LANCZOS)
        gray = np.asarray(work_img, dtype=np.uint8)
        pre_cfg = p["preprocess_cfg"]

        if mode == "grayscale_256":
            work_g = preprocess_grayscale(gray, pre_cfg)
            burn_map = np.clip(np.rint(255.0 - work_g), 0.0, 255.0).astype(np.uint8)
            burn_map[work_g >= 254.5] = 0
            duty = float(burn_map.mean() / 255.0)
            sim_img = simulate_burn_preview(
                burn_map,
                w_mm,
                h_mm,
                is_grayscale_255=True,
                simulate_spot=self.sim_spot_chk.isChecked(),
            )
        elif mode == "grayscale_16":
            work_g = preprocess_grayscale(gray, pre_cfg)
            q4 = np.clip(np.rint((255.0 - work_g) * (15.0 / 255.0)), 0.0, 15.0).astype(np.uint8)
            q4[work_g >= 254.5] = 0
            burn_map = (q4 * 17).astype(np.uint8)
            duty = float(burn_map.mean() / 255.0)
            sim_img = simulate_burn_preview(
                burn_map,
                w_mm,
                h_mm,
                is_grayscale_255=True,
                simulate_spot=self.sim_spot_chk.isChecked(),
            )
        else:
            mask = apply_halftone(
                gray,
                mode=mode,
                width_mm=w_mm,
                height_mm=h_mm,
                preprocess_cfg=pre_cfg,
                threshold=p["threshold"],
                am_lpi=p["am_lpi"],
                am_angle_deg=p["am_angle_deg"],
            )
            duty = float(mask.mean())
            sim_img = simulate_burn_preview(
                mask,
                w_mm,
                h_mm,
                is_grayscale_255=False,
                simulate_spot=self.sim_spot_chk.isChecked(),
            )

        # 原图渲染到与右侧相同的等比例尺寸，保证双窗同步缩放 1:1 严格对齐
        orig_disp = self._src_img.resize(sim_img.size, Image.Resampling.LANCZOS).convert("RGB")
        self.orig_view.set_pixmap(_pil_to_qpixmap(orig_disp), fit=fit)
        self.halftone_view.set_pixmap(_pil_to_qpixmap(sim_img), fit=fit)

        dt_ms = (time.perf_counter() - t0) * 1000.0
        dpi = int(round(25400.0 / max(1, pw_um)))
        self._last_stats = {
            "mode": mode,
            "cols": cols,
            "rows": rows_n,
            "pw_um": pw_um,
            "dpi": dpi,
            "duty_pct": round(duty * 100.0, 1),
            "elapsed_ms": round(dt_ms, 1),
        }
        self.stats_lbl.setText(
            f"物理尺寸 {w_mm:.1f}×{h_mm:.1f} mm ｜ 切片网格 {cols}×{rows_n} px（步距 {pw_um} µm ≈ {dpi} DPI）"
            f" ｜ 预测黑度占空比 {duty * 100.0:.1f}% ｜ 耗时 {dt_ms:.1f} ms"
        )
        return dict(self._last_stats)
