"""位图转线条雕刻交互式预览弹窗（阶段 2 · 中心线单线 / 亚像素轮廓矢量化）。"""
from __future__ import annotations

import io

from PIL import Image
from PySide6.QtCore import Qt, QPoint, QTimer
from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen, QPixmap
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
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from pc_client.slicer.svg_parser import VectorPath
from pc_client.slicer.vectorize import VectorizeConfig, vectorize_bitmap_with_stats

_PREVIEW_SCALE = 6.0  # 1 mm = 6 scene px


def _pil_to_qpixmap(img: Image.Image) -> QPixmap:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    pm = QPixmap()
    pm.loadFromData(buf.getvalue())
    return pm


class _VectorizePreviewCanvas(QGraphicsView):
    """支持滚轮缩放与拖拽漫游的“灰度底图 + 亮青色矢量路径叠加”实时预览视图。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setRenderHint(QPainter.SmoothPixmapTransform, True)
        self.setBackgroundBrush(QBrush(QColor("#121316")))
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self._bg_item: QGraphicsPixmapItem | None = None
        self._vec_items: list = []
        self._panning = False
        self._pan_last: QPoint | None = None
        self._fitted_once = False

    def set_underlay(self, img: Image.Image, width_mm: float, height_mm: float, visible: bool = True) -> None:
        if self._bg_item is not None:
            self._scene.removeItem(self._bg_item)
            self._bg_item = None
        pm = _pil_to_qpixmap(img.convert("RGB"))
        sw = max(2, int(round(width_mm * _PREVIEW_SCALE)))
        sh = max(2, int(round(height_mm * _PREVIEW_SCALE)))
        item = QGraphicsPixmapItem(pm.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
        item.setOpacity(0.45)
        item.setZValue(1)
        item.setVisible(visible)
        self._scene.addItem(item)
        self._bg_item = item
        self._scene.setSceneRect(0, 0, sw, sh)
        if not self._fitted_once:
            self.fit_view()
            self._fitted_once = True

    def set_underlay_visible(self, visible: bool) -> None:
        if self._bg_item is not None:
            self._bg_item.setVisible(bool(visible))

    def set_vector_paths(self, paths: list[VectorPath]) -> None:
        for it in self._vec_items:
            self._scene.removeItem(it)
        self._vec_items.clear()

        if not paths:
            return
        stroke_qp = QPainterPath()
        start_qp = QPainterPath()
        for vp in paths:
            if len(vp.points) < 2:
                continue
            sx, sy = vp.points[0]
            stroke_qp.moveTo(sx * _PREVIEW_SCALE, sy * _PREVIEW_SCALE)
            for px, py in vp.points[1:]:
                stroke_qp.lineTo(px * _PREVIEW_SCALE, py * _PREVIEW_SCALE)
            start_qp.addEllipse(sx * _PREVIEW_SCALE - 1.6, sy * _PREVIEW_SCALE - 1.6, 3.2, 3.2)

        line_pen = QPen(QColor("#22d3ee"), 1.6)
        line_pen.setCosmetic(True)
        li = self._scene.addPath(stroke_qp, line_pen)
        li.setZValue(10)
        self._vec_items.append(li)

        dot_pen = QPen(QColor("#f59e0b"), 1.0)
        dot_pen.setCosmetic(True)
        di = self._scene.addPath(start_qp, dot_pen, QBrush(QColor("#f59e0b")))
        di.setZValue(11)
        self._vec_items.append(di)

    def fit_view(self) -> None:
        rect = self._scene.sceneRect()
        if rect.width() > 0 and rect.height() > 0:
            self.resetTransform()
            self.fitInView(rect, Qt.KeepAspectRatio)

    def set_zoom(self, factor: float) -> None:
        self.resetTransform()
        f = max(0.15, min(20.0, float(factor)))
        self.scale(f, f)

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            return
        fac = 1.25 if delta > 0 else 0.8
        cur = self.transform().m11()
        if 0.15 <= cur * fac <= 20.0:
            self.scale(fac, fac)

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


class VectorizeDialog(QDialog):
    """位图转线条雕刻交互式弹窗：实时叠加对比预览 + 一键替换或叠加线稿层。"""

    def __init__(
        self,
        source_image: Image.Image,
        width_mm: float,
        height_mm: float,
        *,
        speed_mm_s: float = 35.0,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("位图转为线条雕刻（中心线单线 / 亚像素轮廓矢量化）")
        self.resize(1060, 660)
        self._src_img = source_image.convert("L")
        self._width_mm = max(1.0, float(width_mm))
        self._height_mm = max(1.0, float(height_mm))
        self._speed_mm_s = max(5.0, float(speed_mm_s))

        self.result_action: str = ""  # "replace" | "overlay"
        self.result_paths: list[VectorPath] = []
        self.result_stats: dict = {}

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.timeout.connect(self.run_vectorize_now)

        root = QHBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        # ======================== 左侧：叠加预览画布 ========================
        left_w = QWidget()
        left_lay = QVBoxLayout(left_w)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)

        top_bar = QHBoxLayout()
        top_bar.setSpacing(6)
        self.fit_btn = QPushButton("适应窗口")
        self.z1_btn = QPushButton("100%")
        self.z2_btn = QPushButton("200%")
        self.z4_btn = QPushButton("400% 看细节")
        self.show_bg_chk = QCheckBox("显示半透明原图底图")
        self.show_bg_chk.setChecked(True)
        self.fit_btn.clicked.connect(lambda: self.preview_view.fit_view())
        self.z1_btn.clicked.connect(lambda: self.preview_view.set_zoom(1.0))
        self.z2_btn.clicked.connect(lambda: self.preview_view.set_zoom(2.0))
        self.z4_btn.clicked.connect(lambda: self.preview_view.set_zoom(4.0))
        self.show_bg_chk.toggled.connect(lambda v: self.preview_view.set_underlay_visible(v))
        for b in (self.fit_btn, self.z1_btn, self.z2_btn, self.z4_btn):
            top_bar.addWidget(b)
        top_bar.addSpacing(8)
        top_bar.addWidget(self.show_bg_chk)
        top_bar.addStretch()
        left_lay.addLayout(top_bar)

        self.preview_view = _VectorizePreviewCanvas()
        self.preview_view.set_underlay(self._src_img, self._width_mm, self._height_mm, visible=True)
        left_lay.addWidget(self.preview_view, 1)

        self.stats_lbl = QLabel("正在分析线稿…")
        self.stats_lbl.setStyleSheet(
            "color:#86EFAC; font-size:12px; padding:5px 8px; background:#24262A; border:1px solid #2A2C31; border-radius:6px;"
        )
        left_lay.addWidget(self.stats_lbl)
        root.addWidget(left_w, 1)

        # ======================== 右侧：参数调节面板 ========================
        right_w = QWidget()
        right_w.setFixedWidth(330)
        right_lay = QVBoxLayout(right_w)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(8)

        mode_box = QGroupBox("提取模式与二值化")
        mform = QFormLayout(mode_box)
        mform.setSpacing(6)

        self.mode_combo = QComboBox()
        self.mode_combo.addItem("中心线 · 单线雕刻（防双轨 · 线稿默认）", "centerline")
        self.mode_combo.addItem("轮廓 · 亚像素双边描边 / 切割", "outline")
        self.mode_combo.currentIndexChanged.connect(self._on_controls_changed)
        mform.addRow("提取模式:", self.mode_combo)

        self.thresh_mode_combo = QComboBox()
        self.thresh_mode_combo.addItem("自动 Otsu（白底黑线推荐）", "otsu")
        self.thresh_mode_combo.addItem("局部自适应（适合手机拍照草图）", "adaptive")
        self.thresh_mode_combo.addItem("手动固定阈值", "manual")
        self.thresh_mode_combo.currentIndexChanged.connect(self._on_controls_changed)
        mform.addRow("阈值方式:", self.thresh_mode_combo)

        # 手动阈值滑块
        self.manual_row_w = QWidget()
        mlay = QHBoxLayout(self.manual_row_w)
        mlay.setContentsMargins(0, 0, 0, 0)
        self.manual_slider = QSlider(Qt.Horizontal)
        self.manual_slider.setRange(10, 245)
        self.manual_slider.setValue(160)
        self.manual_spin = QSpinBox()
        self.manual_spin.setRange(10, 245)
        self.manual_spin.setValue(160)
        self.manual_slider.valueChanged.connect(self.manual_spin.setValue)
        self.manual_spin.valueChanged.connect(self.manual_slider.setValue)
        self.manual_spin.valueChanged.connect(lambda _: self._schedule())
        mlay.addWidget(self.manual_slider, 1)
        mlay.addWidget(self.manual_spin)
        self.manual_lbl = QLabel("手动阈值:")
        mform.addRow(self.manual_lbl, self.manual_row_w)

        # 自适应窗口参数
        self.adapt_blk_lbl = QLabel("局部窗口:")
        self.adapt_blk_spin = QSpinBox()
        self.adapt_blk_spin.setRange(7, 101)
        self.adapt_blk_spin.setSingleStep(4)
        self.adapt_blk_spin.setValue(31)
        self.adapt_blk_spin.setSuffix(" px")
        self.adapt_blk_spin.valueChanged.connect(lambda _: self._schedule())
        mform.addRow(self.adapt_blk_lbl, self.adapt_blk_spin)

        self.adapt_off_lbl = QLabel("对比偏置:")
        self.adapt_off_spin = QDoubleSpinBox()
        self.adapt_off_spin.setRange(2.0, 50.0)
        self.adapt_off_spin.setSingleStep(2.0)
        self.adapt_off_spin.setValue(12.0)
        self.adapt_off_spin.valueChanged.connect(lambda _: self._schedule())
        mform.addRow(self.adapt_off_lbl, self.adapt_off_spin)

        self.invert_chk = QCheckBox("反色（提取黑底白线）")
        self.invert_chk.setChecked(False)
        self.invert_chk.toggled.connect(lambda _: self._schedule())
        mform.addRow(self.invert_chk)
        right_lay.addWidget(mode_box)

        clean_box = QGroupBox("去噪、剪枝与路径简化")
        cform = QFormLayout(clean_box)
        cform.setSpacing(6)

        self.denoise_spin = QSpinBox()
        self.denoise_spin.setRange(0, 2)
        self.denoise_spin.setValue(1)
        self.denoise_spin.setToolTip("0=关闭，1=3×3 中值去噪，2=5×5 强去噪")
        self.denoise_spin.valueChanged.connect(lambda _: self._schedule())
        cform.addRow("去噪半径:", self.denoise_spin)

        self.min_blob_spin = QSpinBox()
        self.min_blob_spin.setRange(0, 200)
        self.min_blob_spin.setSingleStep(4)
        self.min_blob_spin.setValue(12)
        self.min_blob_spin.setSuffix(" px")
        self.min_blob_spin.valueChanged.connect(lambda _: self._schedule())
        cform.addRow("过滤小杂点:", self.min_blob_spin)

        self.spur_lbl = QLabel("毛刺剪枝:")
        self.spur_spin = QDoubleSpinBox()
        self.spur_spin.setRange(0.0, 3.0)
        self.spur_spin.setSingleStep(0.1)
        self.spur_spin.setDecimals(2)
        self.spur_spin.setValue(0.60)
        self.spur_spin.setSuffix(" mm")
        self.spur_spin.setToolTip("移除交叉口处长度小于该值的短毛刺，不删除独立短笔画")
        self.spur_spin.valueChanged.connect(lambda _: self._schedule())
        cform.addRow(self.spur_lbl, self.spur_spin)

        self.tol_spin = QDoubleSpinBox()
        self.tol_spin.setRange(0.02, 0.50)
        self.tol_spin.setSingleStep(0.02)
        self.tol_spin.setDecimals(2)
        self.tol_spin.setValue(0.10)
        self.tol_spin.setSuffix(" mm")
        self.tol_spin.setToolTip("RDP 折线简化容差（越小越贴合曲线、越大段数越少速度越快，推荐 0.08–0.15 mm）")
        self.tol_spin.valueChanged.connect(lambda _: self._schedule())
        cform.addRow("简化精度:", self.tol_spin)

        self.smooth_spin = QSpinBox()
        self.smooth_spin.setRange(0, 2)
        self.smooth_spin.setValue(1)
        self.smooth_spin.setToolTip("保锐角 Chaikin 圆滑遍数（自动保留 90° 直角并平滑圆弧）")
        self.smooth_spin.valueChanged.connect(lambda _: self._schedule())
        cform.addRow("弧线圆滑:", self.smooth_spin)
        right_lay.addWidget(clean_box)

        tip = QLabel(
            "提示：\n"
            "• 「替换为矢量对象」直接用干净矢量线稿替换原位图（位置与尺寸精确一致），雕刻提速 5–20 倍。\n"
            "• 「叠加为线稿层」保留原位图并在原位叠加矢量线稿，可实现「先扫阴影、再勾黑线」。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#94a3b8; font-size:11px; padding:4px;")
        right_lay.addWidget(tip)
        right_lay.addStretch()

        self.replace_btn = QPushButton("替换为矢量对象")
        self.replace_btn.setObjectName("primary")
        self.replace_btn.setMinimumHeight(36)
        self.replace_btn.clicked.connect(lambda: self._confirm("replace"))

        self.overlay_btn = QPushButton("叠加为线稿层（保留原图）")
        self.overlay_btn.setMinimumHeight(34)
        self.overlay_btn.clicked.connect(lambda: self._confirm("overlay"))

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)

        right_lay.addWidget(self.replace_btn)
        right_lay.addWidget(self.overlay_btn)
        right_lay.addWidget(self.cancel_btn)
        root.addWidget(right_w)

        self._update_control_visibility()
        self.run_vectorize_now()

    def _update_control_visibility(self) -> None:
        is_cl = (self.mode_combo.currentData() or "centerline") == "centerline"
        self.spur_lbl.setVisible(is_cl)
        self.spur_spin.setVisible(is_cl)

        tm = self.thresh_mode_combo.currentData() or "otsu"
        is_man = tm == "manual"
        is_adp = tm == "adaptive"
        self.manual_lbl.setVisible(is_man)
        self.manual_row_w.setVisible(is_man)
        self.adapt_blk_lbl.setVisible(is_adp)
        self.adapt_blk_spin.setVisible(is_adp)
        self.adapt_off_lbl.setVisible(is_adp)
        self.adapt_off_spin.setVisible(is_adp)

    def _on_controls_changed(self) -> None:
        self._update_control_visibility()
        self._schedule()

    def _schedule(self) -> None:
        self._debounce.start(80)

    def current_config(self) -> VectorizeConfig:
        """获取当前 UI 对应的 `VectorizeConfig`。"""
        return VectorizeConfig(
            mode=str(self.mode_combo.currentData() or "centerline"),
            threshold_mode=str(self.thresh_mode_combo.currentData() or "otsu"),
            manual_threshold=int(self.manual_spin.value()),
            adaptive_block_px=int(self.adapt_blk_spin.value()) | 1,
            adaptive_offset=float(self.adapt_off_spin.value()),
            denoise_radius=int(self.denoise_spin.value()),
            min_blob_px=int(self.min_blob_spin.value()),
            prune_spur_mm=float(self.spur_spin.value()),
            simplify_tol_mm=float(self.tol_spin.value()),
            smooth_passes=int(self.smooth_spin.value()),
            invert=bool(self.invert_chk.isChecked()),
        )

    def run_vectorize_now(self) -> dict:
        """立即执行矢量化并刷新预览画布与统计栏（供实时回调及离屏测试调用）。"""
        cfg = self.current_config()
        paths, stats = vectorize_bitmap_with_stats(
            self._src_img,
            width_mm=self._width_mm,
            height_mm=self._height_mm,
            cfg=cfg,
            speed_mm_s=self._speed_mm_s,
        )
        self.result_paths = paths
        self.result_stats = stats
        self.preview_view.set_vector_paths(paths)
        has_paths = len(paths) > 0
        self.replace_btn.setEnabled(has_paths)
        self.overlay_btn.setEnabled(has_paths)

        th_info = f"阈值 {stats['threshold_used']}" if stats.get("threshold_used") is not None else "局部自适应"
        self.stats_lbl.setText(
            f"提取 {stats['path_count']} 条路径 / {stats['segment_count']} 段折线"
            f" ｜ 总长 {stats['total_length_mm']:.1f} mm ｜ 预估雕刻 {stats['est_seconds']:.1f} s"
            f" ｜ {th_info} ｜ 耗时 {stats['elapsed_ms']:.0f} ms"
        )
        return dict(stats)

    def _confirm(self, action: str) -> None:
        if not self.result_paths:
            return
        self.result_action = action
        self.accept()
