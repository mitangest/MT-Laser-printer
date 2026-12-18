"""绘画感与混合模式交互预览弹窗（阶段 3 · 3B 45° 艺术排线 & 3C 先勾线后上色）。"""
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

from pc_client.slicer.artistic_fill import (
    CrossHatchConfig,
    HybridComicConfig,
    build_faded_fill_image,
    generate_cross_hatch_paths_with_stats,
)
from pc_client.slicer.svg_parser import VectorPath
from pc_client.slicer.vectorize import VectorizeConfig, vectorize_bitmap_with_stats

_PREVIEW_SCALE = 6.0


def _pil_to_qpixmap(img: Image.Image) -> QPixmap:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    pm = QPixmap()
    pm.loadFromData(buf.getvalue())
    return pm


class _ArtisticPreviewCanvas(QGraphicsView):
    """通用滚轮缩放/拖拽漫游矢量叠加预览视图（按档位或图层自动着色）。"""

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

    def set_underlay(self, img: Image.Image, width_mm: float, height_mm: float, opacity: float = 0.35, visible: bool = True) -> None:
        if self._bg_item is not None:
            self._scene.removeItem(self._bg_item)
            self._bg_item = None
        pm = _pil_to_qpixmap(img.convert("RGB"))
        sw = max(2, int(round(width_mm * _PREVIEW_SCALE)))
        sh = max(2, int(round(height_mm * _PREVIEW_SCALE)))
        item = QGraphicsPixmapItem(pm.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
        item.setOpacity(opacity)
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

    def set_colored_groups(self, groups: list[tuple[list[VectorPath], str, float]]) -> None:
        """按颜色分组绘制矢量预览：`[(paths, hex_color, line_width), ...]`。"""
        for it in self._vec_items:
            self._scene.removeItem(it)
        self._vec_items.clear()

        z = 10.0
        for paths, color_hex, lw in groups:
            if not paths:
                continue
            qp = QPainterPath()
            for vp in paths:
                if len(vp.points) < 2:
                    continue
                qp.moveTo(vp.points[0][0] * _PREVIEW_SCALE, vp.points[0][1] * _PREVIEW_SCALE)
                for px, py in vp.points[1:]:
                    qp.lineTo(px * _PREVIEW_SCALE, py * _PREVIEW_SCALE)
            pen = QPen(QColor(color_hex), lw)
            pen.setCosmetic(True)
            item = self._scene.addPath(qp, pen)
            item.setZValue(z)
            z += 0.5
            self._vec_items.append(item)

    def fit_view(self) -> None:
        rect = self._scene.sceneRect()
        if rect.width() > 0 and rect.height() > 0:
            self.resetTransform()
            self.fitInView(rect, Qt.KeepAspectRatio)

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


class CrossHatchDialog(QDialog):
    """3B：CoreXY 45° 单电机多级艺术素描排线交互预览弹窗。"""

    def __init__(
        self,
        source_image: Image.Image,
        width_mm: float,
        height_mm: float,
        *,
        base_power_permille: int = 300,
        speed_mm_s: float = 45.0,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("45° CoreXY 艺术素描排线（单电机零振动多级交叉阴影）")
        self.resize(1040, 640)
        self._src_img = source_image.convert("L")
        self._width_mm = max(1.0, float(width_mm))
        self._height_mm = max(1.0, float(height_mm))
        self._base_power = max(1, min(1000, int(base_power_permille)))
        self._speed_mm_s = max(5.0, float(speed_mm_s))

        self.result_action: str = ""  # "replace" | "overlay"
        self.result_paths: list[VectorPath] = []
        self.result_stats: dict = {}

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.timeout.connect(self.run_hatch_now)

        root = QHBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        left_w = QWidget()
        left_lay = QVBoxLayout(left_w)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)

        bar = QHBoxLayout()
        self.fit_btn = QPushButton("适应窗口")
        self.fit_btn.clicked.connect(lambda: self.preview_view.fit_view())
        self.bg_chk = QCheckBox("显示半透明原图")
        self.bg_chk.setChecked(True)
        self.bg_chk.toggled.connect(lambda v: self.preview_view.set_underlay_visible(v))
        bar.addWidget(self.fit_btn)
        bar.addWidget(self.bg_chk)
        bar.addStretch()
        left_lay.addLayout(bar)

        self.preview_view = _ArtisticPreviewCanvas()
        self.preview_view.set_underlay(self._src_img, self._width_mm, self._height_mm, opacity=0.25, visible=True)
        left_lay.addWidget(self.preview_view, 1)

        self.stats_lbl = QLabel("正在生成 45° 素描排线…")
        self.stats_lbl.setStyleSheet(
            "color:#FDE68A; font-size:12px; padding:5px 8px; background:#24262A; border:1px solid #2A2C31; border-radius:6px;"
        )
        left_lay.addWidget(self.stats_lbl)
        root.addWidget(left_w, 1)

        right_w = QWidget()
        right_w.setFixedWidth(320)
        right_lay = QVBoxLayout(right_w)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(8)

        box = QGroupBox("CoreXY ±45° 多级排线参数")
        form = QFormLayout(box)
        form.setSpacing(6)

        self.levels_spin = QSpinBox()
        self.levels_spin.setRange(2, 4)
        self.levels_spin.setValue(4)
        self.levels_spin.setSuffix(" 档明暗")
        self.levels_spin.valueChanged.connect(lambda _: self._debounce.start(80))
        form.addRow("明暗层次:", self.levels_spin)

        self.spacing_spin = QDoubleSpinBox()
        self.spacing_spin.setRange(0.08, 2.00)
        self.spacing_spin.setSingleStep(0.02)
        self.spacing_spin.setDecimals(2)
        self.spacing_spin.setValue(0.30)
        self.spacing_spin.setSuffix(" mm")
        self.spacing_spin.setToolTip(
            "最暗区域排线间距（最低支持 0.08 mm 贴近蓝光光斑；浅灰区自动使用 2 倍间距，深灰区居中加密，推荐 0.20–0.35 mm）"
        )
        self.spacing_spin.valueChanged.connect(lambda _: self._debounce.start(80))
        form.addRow("最密线距:", self.spacing_spin)

        self.min_seg_spin = QDoubleSpinBox()
        self.min_seg_spin.setRange(0.10, 2.00)
        self.min_seg_spin.setSingleStep(0.05)
        self.min_seg_spin.setDecimals(2)
        self.min_seg_spin.setValue(0.35)
        self.min_seg_spin.setSuffix(" mm")
        self.min_seg_spin.valueChanged.connect(lambda _: self._debounce.start(80))
        form.addRow("最小线段:", self.min_seg_spin)

        self.bridge_spin = QDoubleSpinBox()
        self.bridge_spin.setRange(0.0, 1.50)
        self.bridge_spin.setSingleStep(0.05)
        self.bridge_spin.setDecimals(2)
        self.bridge_spin.setValue(0.30)
        self.bridge_spin.setSuffix(" mm")
        self.bridge_spin.valueChanged.connect(lambda _: self._debounce.start(80))
        form.addRow("断线桥接:", self.bridge_spin)

        self.power_scale_spin = QSpinBox()
        self.power_scale_spin.setRange(30, 100)
        self.power_scale_spin.setSingleStep(5)
        self.power_scale_spin.setValue(70)
        self.power_scale_spin.setSuffix(" %")
        self.power_scale_spin.setToolTip("交叉排线交点存在 2× 热叠加，默认按当前功率的 70% 自动折减防烧穿")
        self.power_scale_spin.valueChanged.connect(lambda _: self._debounce.start(80))
        form.addRow("交叉降功率:", self.power_scale_spin)

        self.invert_chk = QCheckBox("反色（暗底浅排线）")
        self.invert_chk.toggled.connect(lambda _: self._debounce.start(80))
        form.addRow(self.invert_chk)
        right_lay.addWidget(box)

        tip = QLabel(
            "CoreXY 物理优势：沿 +45° / 135° 斜线移动时仅单电机转动、另一电机静止，零双电机量化失配与微振。\n"
            "• 蓝/青：浅灰 45° 主线\n"
            "• 橙/黄：中暗 135° 交叉加密线"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#94a3b8; font-size:11px; padding:4px;")
        right_lay.addWidget(tip)
        right_lay.addStretch()

        self.replace_btn = QPushButton("替换为 45° 排线矢量")
        self.replace_btn.setObjectName("primary")
        self.replace_btn.setMinimumHeight(36)
        self.replace_btn.clicked.connect(lambda: self._confirm("replace"))

        self.overlay_btn = QPushButton("叠加为排线层（保留原图）")
        self.overlay_btn.setMinimumHeight(34)
        self.overlay_btn.clicked.connect(lambda: self._confirm("overlay"))

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)

        right_lay.addWidget(self.replace_btn)
        right_lay.addWidget(self.overlay_btn)
        right_lay.addWidget(self.cancel_btn)
        root.addWidget(right_w)

        self.run_hatch_now()

    def current_config(self) -> CrossHatchConfig:
        return CrossHatchConfig(
            levels=int(self.levels_spin.value()),
            base_spacing_mm=float(self.spacing_spin.value()),
            min_seg_mm=float(self.min_seg_spin.value()),
            bridge_gap_mm=float(self.bridge_spin.value()),
            power_scale=float(self.power_scale_spin.value()) * 0.01,
            invert=bool(self.invert_chk.isChecked()),
        )

    def run_hatch_now(self) -> dict:
        cfg = self.current_config()
        paths, stats = generate_cross_hatch_paths_with_stats(
            self._src_img,
            width_mm=self._width_mm,
            height_mm=self._height_mm,
            cfg=cfg,
            base_power_permille=self._base_power,
            speed_mm_s=self._speed_mm_s,
        )
        self.result_paths = paths
        self.result_stats = stats

        palette = ("#38bdf8", "#f59e0b", "#22d3ee", "#fb7185")
        groups = []
        for t_idx in range(4):
            t_paths = [p for p in paths if p.meta.get("hatch_tier") == t_idx]
            if t_paths:
                groups.append((t_paths, palette[t_idx], 1.2))
        self.preview_view.set_colored_groups(groups)

        ok = len(paths) > 0
        self.replace_btn.setEnabled(ok)
        self.overlay_btn.setEnabled(ok)
        self.stats_lbl.setText(
            f"共 {stats['path_count']} 条 ±45° 排线（各档 {stats['tier_counts']}）"
            f" ｜ 总长 {stats['total_length_mm']:.1f} mm ｜ 建议功率 {stats['recommended_power_permille']}‰"
            f" ｜ 预估 {stats['est_seconds']:.1f} s ｜ {stats['elapsed_ms']:.0f} ms"
        )
        return dict(stats)

    def _confirm(self, action: str) -> None:
        if not self.result_paths:
            return
        self.result_action = action
        self.accept()


class HybridComicDialog(QDialog):
    """3C：动漫/插画「先勾线后上色」混合切片交互预览弹窗。"""

    def __init__(
        self,
        source_image: Image.Image,
        width_mm: float,
        height_mm: float,
        *,
        base_power_permille: int = 240,
        speed_mm_s: float = 45.0,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("先勾线后上色（动漫/插画混合模式 · 矢量主墨线 + 阴影光栅/排线）")
        self.resize(1060, 660)
        self._src_img = source_image.convert("L")
        self._width_mm = max(1.0, float(width_mm))
        self._height_mm = max(1.0, float(height_mm))
        self._base_power = max(1, min(1000, int(base_power_permille)))
        self._speed_mm_s = max(5.0, float(speed_mm_s))

        self.result_outline_paths: list[VectorPath] = []
        self.result_fill_paths: list[VectorPath] = []
        self.result_fill_image: Image.Image | None = None
        self.result_stats: dict = {}

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.timeout.connect(self.run_preview_now)

        root = QHBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        left_w = QWidget()
        left_lay = QVBoxLayout(left_w)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(6)

        bar = QHBoxLayout()
        self.fit_btn = QPushButton("适应窗口")
        self.fit_btn.clicked.connect(lambda: self.preview_view.fit_view())
        bar.addWidget(self.fit_btn)
        bar.addWidget(QLabel("底图：淡化后的上色阴影层 ｜ 亮青色：矢量主墨线 ｜ 橙色：45° 排线（如选用）"))
        bar.addStretch()
        left_lay.addLayout(bar)

        self.preview_view = _ArtisticPreviewCanvas()
        left_lay.addWidget(self.preview_view, 1)

        self.stats_lbl = QLabel("正在分离主墨线与阴影层…")
        self.stats_lbl.setStyleSheet(
            "color:#86EFAC; font-size:12px; padding:5px 8px; background:#24262A; border:1px solid #2A2C31; border-radius:6px;"
        )
        left_lay.addWidget(self.stats_lbl)
        root.addWidget(left_w, 1)

        right_w = QWidget()
        right_w.setFixedWidth(330)
        right_lay = QVBoxLayout(right_w)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(8)

        ink_box = QGroupBox("1. 矢量主墨线提取（深黑边缘）")
        iform = QFormLayout(ink_box)
        iform.setSpacing(6)

        th_row = QWidget()
        th_lay = QHBoxLayout(th_row)
        th_lay.setContentsMargins(0, 0, 0, 0)
        self.ink_slider = QSlider(Qt.Horizontal)
        self.ink_slider.setRange(20, 200)
        self.ink_slider.setValue(95)
        self.ink_spin = QSpinBox()
        self.ink_spin.setRange(20, 200)
        self.ink_spin.setValue(95)
        self.ink_slider.valueChanged.connect(self.ink_spin.setValue)
        self.ink_spin.valueChanged.connect(self.ink_slider.setValue)
        self.ink_spin.valueChanged.connect(lambda _: self._debounce.start(90))
        th_lay.addWidget(self.ink_slider, 1)
        th_lay.addWidget(self.ink_spin)
        iform.addRow("墨线阈值:", th_row)

        self.outline_mode_combo = QComboBox()
        self.outline_mode_combo.addItem("中心线单线勾边（推荐）", "centerline")
        self.outline_mode_combo.addItem("亚像素轮廓描边", "outline")
        self.outline_mode_combo.currentIndexChanged.connect(lambda _: self._debounce.start(80))
        iform.addRow("勾线方式:", self.outline_mode_combo)

        self.tol_spin = QDoubleSpinBox()
        self.tol_spin.setRange(0.03, 0.40)
        self.tol_spin.setSingleStep(0.02)
        self.tol_spin.setDecimals(2)
        self.tol_spin.setValue(0.10)
        self.tol_spin.setSuffix(" mm")
        self.tol_spin.valueChanged.connect(lambda _: self._debounce.start(80))
        iform.addRow("线稿精度:", self.tol_spin)
        right_lay.addWidget(ink_box)

        fill_box = QGroupBox("2. 阴影上色层设置")
        fform = QFormLayout(fill_box)
        fform.setSpacing(6)

        self.fill_mode_combo = QComboBox()
        self.fill_mode_combo.addItem("光栅/加网上色（256级/FM/AM + 孤岛跳白）", "raster")
        self.fill_mode_combo.addItem("45° CoreXY 艺术排线上色（纯矢量）", "cross_hatch")
        self.fill_mode_combo.currentIndexChanged.connect(self._on_fill_mode_changed)
        fform.addRow("上色方式:", self.fill_mode_combo)

        self.mask_ink_chk = QCheckBox("淡化上色层已勾线区域（防双重过烧焦糊）")
        self.mask_ink_chk.setChecked(True)
        self.mask_ink_chk.toggled.connect(lambda _: self._debounce.start(80))
        fform.addRow(self.mask_ink_chk)

        self.fade_spin = QSpinBox()
        self.fade_spin.setRange(0, 100)
        self.fade_spin.setSingleStep(5)
        self.fade_spin.setValue(85)
        self.fade_spin.setSuffix(" %")
        self.fade_spin.setToolTip("100%=完全挖白，85%=保留少许过渡防接缝发白")
        self.fade_spin.valueChanged.connect(lambda _: self._debounce.start(80))
        fform.addRow("淡化强度:", self.fade_spin)

        self.hatch_sp_lbl = QLabel("排线间距:")
        self.hatch_sp_spin = QDoubleSpinBox()
        self.hatch_sp_spin.setRange(0.08, 1.50)
        self.hatch_sp_spin.setSingleStep(0.02)
        self.hatch_sp_spin.setDecimals(2)
        self.hatch_sp_spin.setValue(0.35)
        self.hatch_sp_spin.setSuffix(" mm")
        self.hatch_sp_spin.setToolTip("45° 上色排线最密间距（最低 0.08 mm，推荐 0.20–0.40 mm）")
        self.hatch_sp_spin.valueChanged.connect(lambda _: self._debounce.start(80))
        fform.addRow(self.hatch_sp_lbl, self.hatch_sp_spin)

        self.hatch_pwr_lbl = QLabel("上色功率比:")
        self.hatch_pwr_spin = QSpinBox()
        self.hatch_pwr_spin.setRange(40, 100)
        self.hatch_pwr_spin.setSingleStep(5)
        self.hatch_pwr_spin.setValue(80)
        self.hatch_pwr_spin.setSuffix(" %")
        self.hatch_pwr_spin.setToolTip(
            "45° 排线上色层相对料板推荐线雕功率的默认比例（生成后自动组合为一个整体，展开组合即可分别调整每层功率与速度）"
        )
        self.hatch_pwr_spin.valueChanged.connect(lambda _: self._debounce.start(80))
        fform.addRow(self.hatch_pwr_lbl, self.hatch_pwr_spin)
        right_lay.addWidget(fill_box)

        tip = QLabel(
            "说明：点击「生成混合排版」后将自动组合为一个整体（画布拖动同步，右侧可展开分对象单独设参数）：\n"
            "• 光栅上色模式：仅淡化细墨线防焦糊，完整保留大面积黑发/阴影给阴影底图，并叠加主墨线矢量层；导出单份 `.mtjob` 自动先光栅上色再矢量勾线！\n"
            "• 45° 排线模式：生成「45° 上色排线」与「主墨线」两个子层并自动组合，可分别设置功率、速度与遍数。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#94a3b8; font-size:11px; padding:4px;")
        right_lay.addWidget(tip)
        right_lay.addStretch()

        self.apply_btn = QPushButton("生成混合排版到画布")
        self.apply_btn.setObjectName("primary")
        self.apply_btn.setMinimumHeight(38)
        self.apply_btn.clicked.connect(self.accept)

        self.cancel_btn = QPushButton("取消")
        self.cancel_btn.clicked.connect(self.reject)

        right_lay.addWidget(self.apply_btn)
        right_lay.addWidget(self.cancel_btn)
        root.addWidget(right_w)

        self._on_fill_mode_changed()
        self.run_preview_now()

    def _on_fill_mode_changed(self) -> None:
        is_hatch = (self.fill_mode_combo.currentData() or "raster") == "cross_hatch"
        self.hatch_sp_lbl.setVisible(is_hatch)
        self.hatch_sp_spin.setVisible(is_hatch)
        self.hatch_pwr_lbl.setVisible(is_hatch)
        self.hatch_pwr_spin.setVisible(is_hatch)
        self._debounce.start(80)

    def hatch_power_scale(self) -> float:
        return max(0.4, min(1.0, float(self.hatch_pwr_spin.value()) * 0.01))

    def current_config(self) -> HybridComicConfig:
        return HybridComicConfig(
            outline_threshold=int(self.ink_spin.value()),
            outline_mode=str(self.outline_mode_combo.currentData() or "centerline"),
            outline_simplify_mm=float(self.tol_spin.value()),
            mask_outline_from_fill=bool(self.mask_ink_chk.isChecked()),
            outline_fade_factor=float(self.fade_spin.value()) * 0.01,
            fill_mode=str(self.fill_mode_combo.currentData() or "raster"),
        )

    def run_preview_now(self) -> dict:
        cfg = self.current_config()
        vcfg = VectorizeConfig(
            mode=cfg.outline_mode,
            threshold_mode="manual",
            manual_threshold=cfg.outline_threshold,
            denoise_radius=cfg.outline_denoise_radius,
            prune_spur_mm=cfg.outline_prune_mm,
            simplify_tol_mm=cfg.outline_simplify_mm,
            smooth_passes=1,
        )
        outlines, vstats = vectorize_bitmap_with_stats(
            self._src_img,
            width_mm=self._width_mm,
            height_mm=self._height_mm,
            cfg=vcfg,
            layer_id="hybrid_outline",
            content_type="vector_engrave",
            speed_mm_s=min(35.0, self._speed_mm_s),
        )
        fill_img = (
            build_faded_fill_image(
                self._src_img,
                outline_threshold=cfg.outline_threshold,
                dilate_px=cfg.outline_mask_dilate_px,
                fade_factor=cfg.outline_fade_factor,
            )
            if cfg.mask_outline_from_fill
            else self._src_img.copy()
        )

        fill_paths: list[VectorPath] = []
        if cfg.fill_mode == "cross_hatch":
            hcfg = CrossHatchConfig(
                levels=3,
                base_spacing_mm=float(self.hatch_sp_spin.value()),
                power_scale=self.hatch_power_scale(),
            )
            fill_paths, _ = generate_cross_hatch_paths_with_stats(
                fill_img,
                width_mm=self._width_mm,
                height_mm=self._height_mm,
                cfg=hcfg,
                base_power_permille=self._base_power,
                speed_mm_s=self._speed_mm_s,
                layer_prefix="hybrid_fill_hatch",
            )
            for vp in fill_paths:
                vp.content_type = "fill_engrave"

        self.result_outline_paths = outlines
        self.result_fill_paths = fill_paths
        self.result_fill_image = fill_img

        self.preview_view.set_underlay(fill_img, self._width_mm, self._height_mm, opacity=0.72, visible=True)
        groups: list[tuple[list[VectorPath], str, float]] = []
        if fill_paths:
            groups.append((fill_paths, "#fb923c", 1.1))
        if outlines:
            groups.append((outlines, "#22d3ee", 1.8))
        self.preview_view.set_colored_groups(groups)

        self.result_stats = {
            "outline_paths": len(outlines),
            "outline_segments": vstats.get("segment_count", 0),
            "fill_mode": cfg.fill_mode,
            "fill_paths": len(fill_paths),
        }
        fill_desc = f"45° 排线 {len(fill_paths)} 条" if cfg.fill_mode == "cross_hatch" else "阴影光栅（淡化防焦）"
        self.stats_lbl.setText(
            f"矢量主墨线：{len(outlines)} 条路径 / {vstats.get('segment_count', 0)} 段"
            f" ｜ 上色层：{fill_desc} ｜ 墨线阈值 < {cfg.outline_threshold}"
        )
        return dict(self.result_stats)
