"""PC 端专业 2D 交互式排版画布（280×180 mm 工作台、无滑块右键漫游、多图自由缩放裁剪与可视化打印板围栏编辑）。"""
from __future__ import annotations

import io
import math
import uuid
from dataclasses import dataclass, field
from typing import Sequence

from PIL import Image
from PySide6.QtCore import Qt, QPoint, QPointF, QRectF, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsPolygonItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
)

from pc_client import ensure_shared_mt_job
from pc_client.slicer.raster_slicer import crop_pil_image, normalize_crop_box, slice_composite_raster_items
from pc_client.slicer.svg_parser import VectorPath

SCENE_SCALE = 3.0  # 1 mm = 3 scene px


@dataclass
class CanvasObject:
    """画布上单个独立可排版对象（位图 / 矢量组 / 预设校准标尺）。"""

    obj_id: str
    name: str
    kind: str  # "raster" | "vector" | "preset_raster"
    x_mm: float = 20.0
    y_mm: float = 20.0
    base_w_mm: float = 60.0
    base_h_mm: float = 60.0
    scale_x: float = 1.0
    scale_y: float = 1.0
    rotation_deg: float = 0.0
    lock_aspect: bool = True
    crop_box: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    invert: bool = False
    visible: bool = True
    raw_image: Image.Image | None = None
    raw_paths: list[VectorPath] = field(default_factory=list)
    preset_rows: list = field(default_factory=list)
    preset_cfg: dict = field(default_factory=dict)

    def unrotated_size_mm(self) -> tuple[float, float]:
        if self.kind == "raster":
            l, t, r, b = normalize_crop_box(self.crop_box)
            return (
                max(1.0, self.base_w_mm * self.scale_x * (r - l)),
                max(1.0, self.base_h_mm * self.scale_y * (b - t)),
            )
        return (
            max(1.0, self.base_w_mm * self.scale_x),
            max(1.0, self.base_h_mm * self.scale_y),
        )

    def effective_size_mm(self) -> tuple[float, float]:
        w, h = self.unrotated_size_mm()
        if self.kind == "preset_raster" or abs(self.rotation_deg) <= 1e-3:
            return (w, h)
        rad = math.radians(self.rotation_deg)
        co, si = abs(math.cos(rad)), abs(math.sin(rad))
        return (max(1.0, w * co + h * si), max(1.0, w * si + h * co))

    def bounds_mm(self) -> tuple[float, float, float, float]:
        w, h = self.effective_size_mm()
        return (self.x_mm, self.y_mm, self.x_mm + w, self.y_mm + h)

    def full_uncropped_rect_mm(self) -> tuple[float, float, float, float]:
        """返回位图裁剪模式下的未裁剪完整物理矩形（仅旋转=0时精确贴合裁剪框）。"""
        l, t, r, b = normalize_crop_box(self.crop_box)
        full_w = max(1.0, self.base_w_mm * self.scale_x)
        full_h = max(1.0, self.base_h_mm * self.scale_y)
        fx0 = self.x_mm - l * full_w
        fy0 = self.y_mm - t * full_h
        return (fx0, fy0, fx0 + full_w, fy0 + full_h)

    def src_resolution_px(self) -> tuple[int, int]:
        if self.raw_image is None:
            return (0, 0)
        cropped = crop_pil_image(self.raw_image, self.crop_box)
        return cropped.size


class WorkspaceCanvas(QGraphicsView):
    """支持无滑块右键拖动画布、滚轮缩放、多图左键拖拽/自由缩放/裁剪、可视化打印板围栏编辑与越界标红的 2D 画布。"""

    validationChanged = Signal(bool, object)  # (is_valid, ValidationResult)
    transformChanged = Signal(float, float, float, float, float)  # (x, y, w, h, angle_deg)
    objectsChanged = Signal()
    selectionChanged = Signal(object)  # CanvasObject | None
    regionEdited = Signal(object, str)  # (polygon_list, kind)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.mt_job = ensure_shared_mt_job()
        self.scene = QGraphicsScene(self)
        self.setScene(self.scene)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setRenderHint(QPainter.SmoothPixmapTransform, True)
        self.setBackgroundBrush(QBrush(QColor("#0f172a")))
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        # 彻底禁用右侧与底部滚动条滑块，改由右键按住自由拖动画布
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setMouseTracking(True)

        self.objects: list[CanvasObject] = []
        self.selected_id: str | None = None
        self.crop_mode: bool = False
        self.fence_edit_mode: bool = False
        self.fence_edit_kind: str = "rect"  # "rect" | "polygon"

        self.region_polygon: list[list[float]] | None = None
        self.bg_pixmap_item: QGraphicsPixmapItem | None = None
        self.fence_item: QGraphicsPolygonItem | None = None
        self.fence_handle_items: list = []
        self.path_items: list = []
        self.overlay_items: list = []
        self.oob_items: list[QGraphicsPathItem] = []
        self.head_marker: QGraphicsPathItem | None = None
        self.last_validation = None

        # 交互状态（左键拖图/缩放/裁剪/改围栏；右键拖动画布视口）
        self._panning: bool = False
        self._pan_last_pos: QPoint | None = None
        self._drag_mode: str = ""  # "move" | "resize:<h>" | "crop:<h>" | "fence_pt:<i>" | "fence_move"
        self._drag_start_mm: tuple[float, float] | None = None
        self._drag_last_mm: tuple[float, float] | None = None
        self._drag_init_state: dict = {}

        self._draw_bed()
        self.fit_bed()

    # ======================== 兼容旧属性与对象访问器 ========================

    def selected_object(self) -> CanvasObject | None:
        if self.selected_id:
            for obj in self.objects:
                if obj.obj_id == self.selected_id:
                    return obj
        return self.objects[-1] if self.objects else None

    @property
    def raw_paths(self) -> list[VectorPath]:
        out: list[VectorPath] = []
        for obj in self.objects:
            if obj.visible and obj.raw_paths:
                out.extend(obj.raw_paths)
        return out

    @raw_paths.setter
    def raw_paths(self, paths: list[VectorPath]) -> None:
        self.objects = [o for o in self.objects if o.kind == "raster"]
        if paths:
            self.add_design_paths(paths, name="矢量图稿", auto_select=True)

    @property
    def raw_raster_image(self) -> Image.Image | None:
        sel = self.selected_object()
        if sel is not None and sel.kind == "raster":
            return sel.raw_image
        for obj in reversed(self.objects):
            if obj.kind == "raster" and obj.raw_image is not None:
                return obj.raw_image
        return None

    @property
    def offset_x_mm(self) -> float:
        sel = self.selected_object()
        return sel.x_mm if sel is not None else 20.0

    @offset_x_mm.setter
    def offset_x_mm(self, val: float) -> None:
        sel = self.selected_object()
        if sel is not None:
            sel.x_mm = float(val)

    @property
    def offset_y_mm(self) -> float:
        sel = self.selected_object()
        return sel.y_mm if sel is not None else 20.0

    @offset_y_mm.setter
    def offset_y_mm(self, val: float) -> None:
        sel = self.selected_object()
        if sel is not None:
            sel.y_mm = float(val)

    @property
    def scale_factor(self) -> float:
        sel = self.selected_object()
        return sel.scale_x if sel is not None else 1.0

    @scale_factor.setter
    def scale_factor(self, val: float) -> None:
        sel = self.selected_object()
        if sel is not None:
            sc = max(0.05, min(20.0, float(val)))
            sel.scale_x = sc
            sel.scale_y = sc

    @property
    def rotation_deg(self) -> float:
        sel = self.selected_object()
        return sel.rotation_deg if sel is not None else 0.0

    @rotation_deg.setter
    def rotation_deg(self, val: float) -> None:
        sel = self.selected_object()
        if sel is not None:
            sel.rotation_deg = float(val)

    def _draw_bed(self) -> None:
        w = self.mt_job.WORK_X_MAX_MM * SCENE_SCALE
        h = self.mt_job.WORK_Y_MAX_MM * SCENE_SCALE
        # 预留宽裕画布四周留白，确保放大后右键全向拖动画布不被场景边界卡死
        self.scene.setSceneRect(-600, -450, w + 1200, h + 900)

        bed = QGraphicsRectItem(0, 0, w, h)
        bed.setBrush(QBrush(QColor("#16202c")))
        bed.setPen(QPen(QColor("#64748b"), 1.5))
        bed.setZValue(0)
        self.scene.addItem(bed)

        grid_pen = QPen(QColor("#233245"), 0.8)
        major_pen = QPen(QColor("#31455e"), 1.0)
        for x in range(10, int(self.mt_job.WORK_X_MAX_MM), 10):
            p = QPainterPath()
            p.moveTo(x * SCENE_SCALE, 0)
            p.lineTo(x * SCENE_SCALE, h)
            item = self.scene.addPath(p, major_pen if (x % 50 == 0) else grid_pen)
            item.setZValue(1)
        for y in range(10, int(self.mt_job.WORK_Y_MAX_MM), 10):
            p = QPainterPath()
            p.moveTo(0, y * SCENE_SCALE)
            p.lineTo(w, y * SCENE_SCALE)
            item = self.scene.addPath(p, major_pen if (y % 50 == 0) else grid_pen)
            item.setZValue(1)

    def fit_bed(self) -> None:
        w = self.mt_job.WORK_X_MAX_MM * SCENE_SCALE
        h = self.mt_job.WORK_Y_MAX_MM * SCENE_SCALE
        self.fitInView(QRectF(-24, -24, w + 48, h + 48), Qt.KeepAspectRatio)

    def _view_scale(self) -> float:
        m = self.transform()
        return max(0.05, math.hypot(m.m11(), m.m12()))

    def _handle_half_mm(self) -> float:
        # 让手柄在任意缩放倍率下都保持约 6~7 像素半宽，方便鼠标精准抓取
        return max(0.8, min(14.0, 6.5 / (SCENE_SCALE * self._view_scale())))

    def set_background_image(self, jpeg_bytes: bytes | None) -> None:
        if self.bg_pixmap_item is not None:
            self.scene.removeItem(self.bg_pixmap_item)
            self.bg_pixmap_item = None
        if not jpeg_bytes:
            return
        pm = QPixmap()
        if not pm.loadFromData(jpeg_bytes):
            return
        w = self.mt_job.WORK_X_MAX_MM * SCENE_SCALE
        h = self.mt_job.WORK_Y_MAX_MM * SCENE_SCALE
        scaled = pm.scaled(int(w), int(h), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        item = QGraphicsPixmapItem(scaled)
        item.setOpacity(0.42)
        item.setZValue(2)
        self.scene.addItem(item)
        self.bg_pixmap_item = item

    def _redraw_fence(self) -> None:
        if self.fence_item is not None:
            self.scene.removeItem(self.fence_item)
            self.fence_item = None
        for it in self.fence_handle_items:
            self.scene.removeItem(it)
        self.fence_handle_items.clear()

        if not self.region_polygon:
            return
        qpoly = QPolygonF([QPointF(p[0] * SCENE_SCALE, p[1] * SCENE_SCALE) for p in self.region_polygon])
        item = QGraphicsPolygonItem(qpoly)
        if self.fence_edit_mode:
            item.setBrush(QBrush(QColor(34, 197, 94, 42)))
            item.setPen(QPen(QColor("#4ade80"), 2.6, Qt.DashLine))
            item.setZValue(28)
        else:
            item.setBrush(QBrush(QColor(34, 197, 94, 24)))
            item.setPen(QPen(QColor("#22c55e"), 2.2))
            item.setZValue(5)
        self.scene.addItem(item)
        self.fence_item = item

        if self.fence_edit_mode:
            hs = self._handle_half_mm() * SCENE_SCALE * 1.15
            h_pen = QPen(QColor("#052e16"), 1.6)
            h_brush = QBrush(QColor("#4ade80"))
            for px, py in self.region_polygon:
                r_item = self.scene.addRect(
                    px * SCENE_SCALE - hs,
                    py * SCENE_SCALE - hs,
                    2 * hs,
                    2 * hs,
                    h_pen,
                    h_brush,
                )
                r_item.setZValue(29)
                self.fence_handle_items.append(r_item)

    def set_region_polygon(self, polygon: Sequence[Sequence[float]] | None, kind: str | None = None) -> None:
        self.region_polygon = [[round(float(p[0]), 2), round(float(p[1]), 2)] for p in polygon] if polygon and len(polygon) >= 3 else None
        if kind in ("rect", "polygon"):
            self.fence_edit_kind = kind
        elif self.region_polygon and self._is_axis_rect(self.region_polygon):
            self.fence_edit_kind = "rect"
        self._redraw_fence()
        self.rebuild_and_validate()

    @staticmethod
    def _is_axis_rect(poly: Sequence[Sequence[float]]) -> bool:
        if len(poly) != 4:
            return False
        xs = sorted({round(float(p[0]), 2) for p in poly})
        ys = sorted({round(float(p[1]), 2) for p in poly})
        return len(xs) == 2 and len(ys) == 2

    def set_fence_edit_mode(self, enabled: bool, kind: str | None = None) -> None:
        self.fence_edit_mode = bool(enabled)
        if kind in ("rect", "polygon"):
            self.fence_edit_kind = kind
        if self.fence_edit_mode:
            self.crop_mode = False
            if not self.region_polygon:
                self.region_polygon = [[20.0, 20.0], [260.0, 20.0], [260.0, 160.0], [20.0, 160.0]]
                self.fence_edit_kind = "rect"
                self.regionEdited.emit(self.region_polygon, self.fence_edit_kind)
            elif self.fence_edit_kind == "rect" and not self._is_axis_rect(self.region_polygon):
                xs = [p[0] for p in self.region_polygon]
                ys = [p[1] for p in self.region_polygon]
                self.region_polygon = self.mt_job.normalize_rect((min(xs), min(ys)), (max(xs), max(ys)))
                self.regionEdited.emit(self.region_polygon, "rect")
        self._redraw_fence()
        self.rebuild_and_validate()

    def set_crop_mode(self, enabled: bool) -> bool:
        sel = self.selected_object()
        if enabled and (sel is None or sel.kind != "raster"):
            self.crop_mode = False
            self.rebuild_and_validate()
            return False
        self.crop_mode = bool(enabled)
        if self.crop_mode:
            self.fence_edit_mode = False
            if sel is not None and abs(sel.rotation_deg) > 1e-3:
                # 进入可视化裁剪时自动归正 0° 便于精确对齐裁剪边
                sel.rotation_deg = 0.0
            self._redraw_fence()
        self.rebuild_and_validate()
        return self.crop_mode

    def set_head_position(self, x_mm: float, y_mm: float, laser_on: bool = False) -> None:
        if self.head_marker is not None:
            self.scene.removeItem(self.head_marker)
            self.head_marker = None
        sx, sy = x_mm * SCENE_SCALE, y_mm * SCENE_SCALE
        path = QPainterPath()
        path.moveTo(sx - 9, sy)
        path.lineTo(sx + 9, sy)
        path.moveTo(sx, sy - 9)
        path.lineTo(sx, sy + 9)
        pen = QPen(QColor("#f97316") if laser_on else QColor("#eab308"), 2.0)
        item = self.scene.addPath(path, pen)
        item.setZValue(35)
        self.head_marker = item

    # ======================== 多对象导入、管理与变换接口 ========================

    def _default_place_xy(self, w_mm: float, h_mm: float, stagger_idx: int = 0) -> tuple[float, float]:
        shift = (stagger_idx % 6) * 8.0
        if self.region_polygon:
            cx, cy = self.mt_job.polygon_centroid(self.region_polygon)
            ox = round(max(2.0, min(self.mt_job.WORK_X_MAX_MM - w_mm, cx - w_mm * 0.5 + shift)), 2)
            oy = round(max(2.0, min(self.mt_job.WORK_Y_MAX_MM - h_mm, cy - h_mm * 0.5 + shift)), 2)
            return ox, oy
        ox = round(min(max(10.0, 20.0 + shift), max(10.0, self.mt_job.WORK_X_MAX_MM - w_mm)), 2)
        oy = round(min(max(10.0, 20.0 + shift), max(10.0, self.mt_job.WORK_Y_MAX_MM - h_mm)), 2)
        return ox, oy

    @staticmethod
    def _normalize_vector_paths(paths: list[VectorPath]) -> tuple[list[VectorPath], float, float]:
        xs = [pt[0] for vp in paths for pt in vp.points]
        ys = [pt[1] for vp in paths for pt in vp.points]
        if not xs or not ys:
            return [], 1.0, 1.0
        min_x, min_y = min(xs), min(ys)
        max_x, max_y = max(xs), max(ys)
        norm: list[VectorPath] = []
        for vp in paths:
            norm.append(
                VectorPath(
                    points=[(p[0] - min_x, p[1] - min_y) for p in vp.points],
                    closed=vp.closed,
                    layer_id=vp.layer_id,
                    content_type=vp.content_type,
                    power_permille=vp.power_permille,
                    speed_mm_s=vp.speed_mm_s,
                    min_power_permille=vp.min_power_permille,
                    is_raster=vp.is_raster,
                    meta=dict(vp.meta),
                )
            )
        return norm, max(1.0, max_x - min_x), max(1.0, max_y - min_y)

    def add_design_paths(
        self,
        paths: list[VectorPath],
        name: str = "矢量图稿",
        reset_transform: bool = True,
        auto_select: bool = True,
    ) -> CanvasObject | None:
        if not paths:
            return None
        # 若画布当前只有预置标尺，叠加普通图稿时先清掉标尺
        self.objects = [o for o in self.objects if o.kind != "preset_raster"]
        if reset_transform:
            norm, w_mm, h_mm = self._normalize_vector_paths(paths)
            ox, oy = self._default_place_xy(w_mm, h_mm, stagger_idx=len(self.objects))
        else:
            xs = [pt[0] for vp in paths for pt in vp.points]
            ys = [pt[1] for vp in paths for pt in vp.points]
            min_x, min_y = (min(xs), min(ys)) if xs and ys else (0.0, 0.0)
            norm, w_mm, h_mm = self._normalize_vector_paths(paths)
            ox, oy = min_x, min_y

        obj = CanvasObject(
            obj_id=uuid.uuid4().hex[:8],
            name=str(name or "矢量图稿"),
            kind="vector",
            x_mm=ox,
            y_mm=oy,
            base_w_mm=w_mm,
            base_h_mm=h_mm,
            raw_paths=norm,
        )
        self.objects.append(obj)
        if auto_select:
            self.selected_id = obj.obj_id
            self.crop_mode = False
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return obj

    def set_design_paths(
        self,
        paths: list[VectorPath],
        reset_transform: bool = True,
        keep_raster: bool = False,
        name: str = "矢量图稿",
    ) -> None:
        self.crop_mode = False
        if keep_raster:
            self.objects = [o for o in self.objects if o.kind == "raster"]
        else:
            self.objects = []
        if paths:
            self.add_design_paths(paths, name=name, reset_transform=reset_transform, auto_select=True)
        else:
            self.selected_id = self.objects[-1].obj_id if self.objects else None
            self.objectsChanged.emit()
            self.selectionChanged.emit(self.selected_object())
            self.rebuild_and_validate()

    def add_raster_image(
        self,
        image_source: str | object,
        width_mm: float = 60.0,
        name: str = "位图",
        auto_select: bool = True,
        x_mm: float | None = None,
        y_mm: float | None = None,
    ) -> CanvasObject:
        """向画布新增一张独立可拖拽/自由缩放/裁剪的位图对象（支持多图同台排版）。"""
        img = image_source.convert("L") if isinstance(image_source, Image.Image) else Image.open(image_source).convert("L")
        src_w, src_h = img.size
        if src_w <= 0 or src_h <= 0:
            raise ValueError("位图尺寸无效")
        self.objects = [o for o in self.objects if o.kind != "preset_raster"]
        w_mm = max(2.0, float(width_mm))
        h_mm = max(2.0, w_mm * src_h / src_w)
        def_x, def_y = self._default_place_xy(w_mm, h_mm, stagger_idx=len(self.objects))
        ox = def_x if x_mm is None else float(x_mm)
        oy = def_y if y_mm is None else float(y_mm)
        obj = CanvasObject(
            obj_id=uuid.uuid4().hex[:8],
            name=str(name or "位图"),
            kind="raster",
            x_mm=ox,
            y_mm=oy,
            base_w_mm=w_mm,
            base_h_mm=h_mm,
            raw_image=img,
        )
        self.objects.append(obj)
        if auto_select:
            self.selected_id = obj.obj_id
            self.crop_mode = False
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return obj

    def set_raster_image(
        self,
        image_source: str | object,
        width_mm: float = 60.0,
        keep_vectors: bool = False,
        name: str = "位图",
    ) -> CanvasObject:
        """兼容接口：替换画布位图（若需保留已有图叠加排版请调用 `add_raster_image`）。"""
        self.crop_mode = False
        if keep_vectors:
            self.objects = [o for o in self.objects if o.kind == "vector"]
        else:
            self.objects = []
        return self.add_raster_image(image_source, width_mm=width_mm, name=name, auto_select=True)

    def set_preset_raster(
        self,
        raster_rows: Sequence,
        raster_cfg: dict,
        label_paths: Sequence[VectorPath] = (),
        name: str = "双向对齐标尺",
    ) -> None:
        """加载预构造硬件光栅图稿（如双向对齐校准标尺）及配套矢量刻度，支持拖拽平移并锁定 1:1 精密刻度。"""
        self.crop_mode = False
        self.objects = []
        rows = list(raster_rows)
        labels = [
            VectorPath(
                points=list(vp.points),
                closed=vp.closed,
                layer_id=vp.layer_id,
                content_type=vp.content_type,
                power_permille=vp.power_permille,
                speed_mm_s=vp.speed_mm_s,
                min_power_permille=vp.min_power_permille,
                is_raster=vp.is_raster,
                meta=dict(vp.meta),
            )
            for vp in label_paths
        ]
        if not rows:
            if labels:
                self.add_design_paths(labels, name=name)
            else:
                self.selected_id = None
                self.objectsChanged.emit()
                self.selectionChanged.emit(None)
                self.rebuild_and_validate()
            return

        scan_axis = self.mt_job.normalize_raster_scan_axis((raster_cfg or {}).get("scan_axis", "x"))
        xs: list[float] = []
        ys: list[float] = []
        for r in rows:
            (sx, sy), (ex, ey) = r.burn_segment_mm(scan_axis)
            xs.extend((sx, ex))
            ys.extend((sy, ey))
        for vp in labels:
            for px, py in vp.points:
                xs.append(px)
                ys.append(py)

        min_x, min_y = min(xs), min(ys)
        max_x, max_y = max(xs), max(ys)
        dx_um = int(round(min_x * 1000.0))
        dy_um = int(round(min_y * 1000.0))
        RasterRow = self.mt_job.RasterRow
        norm_rows = [
            RasterRow(
                y_um=r.y_um - dy_um,
                x0_um=r.x0_um - dx_um,
                pw_um=r.pw_um,
                npix=r.npix,
                direction=r.direction,
                fmt=r.fmt,
                pixels=r.pixels,
            )
            for r in rows
        ]
        for vp in labels:
            vp.points = [(p[0] - min_x, p[1] - min_y) for p in vp.points]

        w_mm = max(1.0, max_x - min_x)
        h_mm = max(1.0, max_y - min_y)
        ox, oy = self._default_place_xy(w_mm, h_mm, stagger_idx=0)
        obj = CanvasObject(
            obj_id=uuid.uuid4().hex[:8],
            name=name,
            kind="preset_raster",
            x_mm=ox,
            y_mm=oy,
            base_w_mm=w_mm,
            base_h_mm=h_mm,
            raw_paths=labels,
            preset_rows=norm_rows,
            preset_cfg=dict(raster_cfg or {}),
        )
        self.objects.append(obj)
        self.selected_id = obj.obj_id
        self.objectsChanged.emit()
        self.selectionChanged.emit(obj)
        self.rebuild_and_validate()

    def add_aligned_vector_paths(
        self,
        local_paths: Sequence[VectorPath],
        ref_obj: CanvasObject,
        *,
        name: str = "矢量化线稿",
        replace_ref: bool = False,
    ) -> CanvasObject | None:
        """将局部坐标 `[0..eff_w, 0..eff_h]` 的矢量路径与参照位图 `ref_obj` 原位精准对齐添加到画布。

        `replace_ref=True` 时原位替换参照位图；`False` 时保留原图并在其上方叠加为线稿层。
        """
        if not local_paths:
            return None
        ox, oy = float(ref_obj.x_mm), float(ref_obj.y_mm)
        shifted = [
            VectorPath(
                points=[(px + ox, py + oy) for px, py in vp.points],
                closed=vp.closed,
                layer_id=vp.layer_id,
                content_type=vp.content_type,
                power_permille=vp.power_permille,
                speed_mm_s=vp.speed_mm_s,
                min_power_permille=vp.min_power_permille,
                is_raster=False,
                meta=dict(vp.meta),
            )
            for vp in local_paths
            if len(vp.points) >= 2
        ]
        if not shifted:
            return None

        if replace_ref:
            self.objects = [o for o in self.objects if o.obj_id != ref_obj.obj_id]
        return self.add_design_paths(shifted, name=name, reset_transform=False, auto_select=True)

    def update_raster_object_image(
        self,
        ref_obj: CanvasObject,
        new_image: Image.Image,
        eff_w_mm: float,
        eff_h_mm: float,
        *,
        new_name: str | None = None,
    ) -> None:
        """用已裁剪/旋转后的新位图（如混合模式淡化阴影层）原位更新指定位图对象，保持台面物理矩形丝毫不差。"""
        ref_obj.raw_image = new_image.convert("L")
        ref_obj.base_w_mm = max(1.0, float(eff_w_mm))
        ref_obj.base_h_mm = max(1.0, float(eff_h_mm))
        ref_obj.scale_x = 1.0
        ref_obj.scale_y = 1.0
        ref_obj.rotation_deg = 0.0
        ref_obj.crop_box = (0.0, 0.0, 1.0, 1.0)
        ref_obj.invert = False
        if new_name:
            ref_obj.name = str(new_name)
        self.objectsChanged.emit()
        self.rebuild_and_validate()

    def select_object(self, obj_id: str | None) -> CanvasObject | None:
        self.selected_id = obj_id
        sel = self.selected_object()
        if self.crop_mode and (sel is None or sel.kind != "raster"):
            self.crop_mode = False
        self.selectionChanged.emit(sel)
        self.rebuild_and_validate()
        return sel

    def remove_selected_object(self) -> bool:
        sel = self.selected_object()
        if sel is None:
            return False
        self.objects = [o for o in self.objects if o.obj_id != sel.obj_id]
        self.selected_id = self.objects[-1].obj_id if self.objects else None
        self.crop_mode = False
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return True

    def clear_all_objects(self) -> None:
        self.objects.clear()
        self.selected_id = None
        self.crop_mode = False
        self.objectsChanged.emit()
        self.selectionChanged.emit(None)
        self.rebuild_and_validate()

    def duplicate_selected_object(self) -> CanvasObject | None:
        sel = self.selected_object()
        if sel is None or sel.kind == "preset_raster":
            return None
        dup = CanvasObject(
            obj_id=uuid.uuid4().hex[:8],
            name=f"{sel.name}_副本",
            kind=sel.kind,
            x_mm=round(min(self.mt_job.WORK_X_MAX_MM - 5.0, sel.x_mm + 10.0), 2),
            y_mm=round(min(self.mt_job.WORK_Y_MAX_MM - 5.0, sel.y_mm + 10.0), 2),
            base_w_mm=sel.base_w_mm,
            base_h_mm=sel.base_h_mm,
            scale_x=sel.scale_x,
            scale_y=sel.scale_y,
            rotation_deg=sel.rotation_deg,
            lock_aspect=sel.lock_aspect,
            crop_box=sel.crop_box,
            invert=sel.invert,
            visible=sel.visible,
            raw_image=sel.raw_image.copy() if sel.raw_image is not None else None,
            raw_paths=[
                VectorPath(
                    points=list(vp.points),
                    closed=vp.closed,
                    layer_id=vp.layer_id,
                    content_type=vp.content_type,
                    power_permille=vp.power_permille,
                    speed_mm_s=vp.speed_mm_s,
                    min_power_permille=vp.min_power_permille,
                    is_raster=vp.is_raster,
                    meta=dict(vp.meta),
                )
                for vp in sel.raw_paths
            ],
        )
        self.objects.append(dup)
        self.selected_id = dup.obj_id
        self.objectsChanged.emit()
        self.selectionChanged.emit(dup)
        self.rebuild_and_validate()
        return dup

    def move_selected_order(self, delta: int) -> bool:
        sel = self.selected_object()
        if sel is None:
            return False
        idx = next((i for i, o in enumerate(self.objects) if o.obj_id == sel.obj_id), -1)
        nxt = idx + int(delta)
        if idx < 0 or nxt < 0 or nxt >= len(self.objects):
            return False
        self.objects[idx], self.objects[nxt] = self.objects[nxt], self.objects[idx]
        self.objectsChanged.emit()
        self.rebuild_and_validate()
        return True

    def set_selected_geometry(
        self,
        x_mm: float | None = None,
        y_mm: float | None = None,
        width_mm: float | None = None,
        height_mm: float | None = None,
        rotation_deg: float | None = None,
        lock_aspect: bool | None = None,
    ) -> None:
        sel = self.selected_object()
        if sel is None:
            return
        if x_mm is not None:
            sel.x_mm = float(x_mm)
        if y_mm is not None:
            sel.y_mm = float(y_mm)
        if lock_aspect is not None:
            sel.lock_aspect = bool(lock_aspect)
        if sel.kind != "preset_raster":
            if rotation_deg is not None:
                sel.rotation_deg = float(rotation_deg)
            l, t, r, b = normalize_crop_box(sel.crop_box) if sel.kind == "raster" else (0.0, 0.0, 1.0, 1.0)
            cw = max(0.02, r - l)
            ch = max(0.02, b - t)
            cur_uw, cur_uh = sel.unrotated_size_mm()
            if width_mm is not None and height_mm is not None:
                sel.scale_x = max(0.05, min(20.0, float(width_mm) / (sel.base_w_mm * cw)))
                sel.scale_y = max(0.05, min(20.0, float(height_mm) / (sel.base_h_mm * ch)))
            elif width_mm is not None:
                new_sx = max(0.05, min(20.0, float(width_mm) / (sel.base_w_mm * cw)))
                ratio = new_sx / max(1e-6, sel.scale_x)
                sel.scale_x = new_sx
                if sel.lock_aspect:
                    sel.scale_y = max(0.05, min(20.0, sel.scale_y * ratio))
            elif height_mm is not None:
                new_sy = max(0.05, min(20.0, float(height_mm) / (sel.base_h_mm * ch)))
                ratio = new_sy / max(1e-6, sel.scale_y)
                sel.scale_y = new_sy
                if sel.lock_aspect:
                    sel.scale_x = max(0.05, min(20.0, sel.scale_x * ratio))
            _ = (cur_uw, cur_uh)
        self.rebuild_and_validate()

    def set_selected_crop(self, left: float, top: float, right: float, bottom: float) -> None:
        sel = self.selected_object()
        if sel is None or sel.kind != "raster":
            return
        old_l, old_t, _old_r, _old_b = normalize_crop_box(sel.crop_box)
        nl, nt, nr, nb = normalize_crop_box((left, top, right, bottom))
        full_w = sel.base_w_mm * sel.scale_x
        full_h = sel.base_h_mm * sel.scale_y
        # 保持裁剪窗口在工作台上的物理锚点不漂移
        sel.x_mm = round(sel.x_mm + (nl - old_l) * full_w, 2)
        sel.y_mm = round(sel.y_mm + (nt - old_t) * full_h, 2)
        sel.crop_box = (nl, nt, nr, nb)
        self.rebuild_and_validate()

    def reset_selected_crop(self) -> None:
        self.set_selected_crop(0.0, 0.0, 1.0, 1.0)

    def set_transform(self, offset_x: float, offset_y: float, scale_factor: float, rotation_deg: float) -> None:
        """兼容接口：修改当前选中对象的平移、等比缩放与旋转。"""
        sel = self.selected_object()
        if sel is None:
            return
        sel.x_mm = float(offset_x)
        sel.y_mm = float(offset_y)
        if sel.kind == "preset_raster":
            sel.scale_x = 1.0
            sel.scale_y = 1.0
            sel.rotation_deg = 0.0
        else:
            sc = max(0.05, min(20.0, float(scale_factor)))
            sel.scale_x = sc
            sel.scale_y = sc
            sel.rotation_deg = float(rotation_deg)
        self.rebuild_and_validate()

    def has_preset_raster(self) -> bool:
        return any(o.visible and o.kind == "preset_raster" and bool(o.preset_rows) for o in self.objects)

    def has_raster_image(self) -> bool:
        return any(
            o.visible and ((o.kind == "raster" and o.raw_image is not None) or (o.kind == "preset_raster" and bool(o.preset_rows)))
            for o in self.objects
        )

    def get_raster_effective_size_mm(self) -> tuple[float, float]:
        sel = self.selected_object()
        if sel is not None and sel.kind == "raster":
            return sel.effective_size_mm()
        for o in reversed(self.objects):
            if o.kind == "raster":
                return o.effective_size_mm()
        return (60.0, 60.0)

    def _get_shifted_preset_rows(self, obj: CanvasObject) -> list:
        ox_um = int(round(obj.x_mm * 1000.0))
        oy_um = int(round(obj.y_mm * 1000.0))
        RasterRow = self.mt_job.RasterRow
        return [
            RasterRow(
                y_um=r.y_um + oy_um,
                x0_um=r.x0_um + ox_um,
                pw_um=r.pw_um,
                npix=r.npix,
                direction=r.direction,
                fmt=r.fmt,
                pixels=r.pixels,
            )
            for r in obj.preset_rows
        ]

    def get_selected_raster_source(self) -> tuple[CanvasObject, Image.Image, float, float] | None:
        """返回当前选中（或最后一张可见）位图对象的裁剪/旋转后灰度图与有效物理尺寸（mm）。"""
        target = self.selected_object()
        if target is None or target.kind != "raster" or target.raw_image is None:
            target = next(
                (o for o in reversed(self.objects) if o.visible and o.kind == "raster" and o.raw_image is not None),
                None,
            )
        if target is None or target.raw_image is None:
            return None
        img = crop_pil_image(target.raw_image.convert("L"), target.crop_box)
        if target.invert:
            import numpy as np
            img = Image.fromarray(255 - np.asarray(img, dtype=np.uint8), mode="L")
        if abs(target.rotation_deg) > 1e-3:
            img = img.rotate(-target.rotation_deg, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=255)
        eff_w, eff_h = target.effective_size_mm()
        return target, img, eff_w, eff_h

    def get_transformed_raster_rows(
        self,
        line_interval_mm: float = 0.15,
        dither_mode: str = "grayscale_256",
        overscan_mm: float = 6.0,
        backlash_mm: float = 0.0,
        power_permille: int = 140,
        speed_mm_s: float = 70.0,
        bidirectional: bool = True,
        scan_axis: str = "x",
        preserve_native_res: bool = True,
        threshold: int = 128,
        preprocess_cfg=None,
        am_lpi: float = 45.0,
        am_angle_deg: float = 45.0,
        fm_isotropic: bool = True,
        island_mode: bool = False,
        island_gap_mm: float = 6.0,
    ) -> tuple[list, dict]:
        """按画布全部可见位图对象（支持多图合成、裁剪、缩放、旋转）或预设标尺实时切片生成原生 RasterRow。"""
        preset_objs = [o for o in self.objects if o.visible and o.kind == "preset_raster" and o.preset_rows]
        if preset_objs:
            pobj = preset_objs[-1]
            shifted = self._get_shifted_preset_rows(pobj)
            cfg = dict(pobj.preset_cfg)
            rpm = max(15, min(220, int(round(float(speed_mm_s) * 60.0 / 40.0))))
            cfg["rpm"] = rpm
            cfg["max_permille"] = max(60, min(1000, int(power_permille)))
            cfg["overscan_mm"] = round(max(1.0, min(15.0, float(overscan_mm))), 2)
            cfg["backlash_mm"] = 0.0
            return shifted, cfg

        raster_items = []
        for o in self.objects:
            if not o.visible or o.kind != "raster" or o.raw_image is None:
                continue
            eff_w, eff_h = o.effective_size_mm()
            raster_items.append(
                {
                    "image": o.raw_image,
                    "x_mm": o.x_mm,
                    "y_mm": o.y_mm,
                    "width_mm": eff_w,
                    "height_mm": eff_h,
                    "rotation_deg": o.rotation_deg,
                    "crop_box": o.crop_box,
                    "invert": o.invert,
                    "visible": True,
                }
            )
        if not raster_items:
            return [], {}
        return slice_composite_raster_items(
            raster_items,
            line_interval_mm=line_interval_mm,
            dither_mode=dither_mode,
            threshold=threshold,
            overscan_mm=overscan_mm,
            backlash_mm=backlash_mm,
            power_permille=power_permille,
            speed_mm_s=speed_mm_s,
            bidirectional=bidirectional,
            scan_axis=scan_axis,
            preserve_native_res=preserve_native_res,
            preprocess_cfg=preprocess_cfg,
            am_lpi=am_lpi,
            am_angle_deg=am_angle_deg,
            fm_isotropic=fm_isotropic,
            island_mode=island_mode,
            island_gap_mm=island_gap_mm,
        )

    def _transform_object_paths(self, obj: CanvasObject) -> list[VectorPath]:
        if not obj.raw_paths:
            return []
        if obj.kind == "preset_raster":
            return [
                VectorPath(
                    points=[(px + obj.x_mm, py + obj.y_mm) for px, py in vp.points],
                    closed=vp.closed,
                    layer_id=vp.layer_id,
                    content_type=vp.content_type,
                    power_permille=vp.power_permille,
                    speed_mm_s=vp.speed_mm_s,
                    min_power_permille=vp.min_power_permille,
                    is_raster=vp.is_raster,
                    meta=dict(vp.meta),
                )
                for vp in obj.raw_paths
            ]
        xs = [pt[0] for vp in obj.raw_paths for pt in vp.points]
        ys = [pt[1] for vp in obj.raw_paths for pt in vp.points]
        if not xs or not ys:
            return []
        cx = 0.5 * (min(xs) + max(xs))
        cy = 0.5 * (min(ys) + max(ys))
        rad = math.radians(obj.rotation_deg)
        co, si = math.cos(rad), math.sin(rad)
        sx, sy = obj.scale_x, obj.scale_y

        def _rs(px: float, py: float) -> tuple[float, float]:
            dx = (px - cx) * sx
            dy = (py - cy) * sy
            return (dx * co - dy * si, dx * si + dy * co)

        rs_all = [_rs(x, y) for x, y in zip(xs, ys)]
        min_rx = min(p[0] for p in rs_all)
        min_ry = min(p[1] for p in rs_all)

        out: list[VectorPath] = []
        for vp in obj.raw_paths:
            new_pts = []
            for px, py in vp.points:
                rx, ry = _rs(px, py)
                new_pts.append((rx - min_rx + obj.x_mm, ry - min_ry + obj.y_mm))
            meta = dict(vp.meta)
            if vp.is_raster and len(new_pts) >= 2:
                over = 6.0
                rev = bool(meta.get("reverse", False))
                if "overscan_in_x" in meta:
                    meta["overscan_in_x"] = max(0.0, min(280.0, new_pts[0][0] + over if rev else new_pts[0][0] - over))
                if "overscan_out_x" in meta:
                    meta["overscan_out_x"] = max(0.0, min(280.0, new_pts[-1][0] - over if rev else new_pts[-1][0] + over))
            out.append(
                VectorPath(
                    points=new_pts,
                    closed=vp.closed,
                    layer_id=vp.layer_id,
                    content_type=vp.content_type,
                    power_permille=vp.power_permille,
                    speed_mm_s=vp.speed_mm_s,
                    min_power_permille=vp.min_power_permille,
                    is_raster=vp.is_raster,
                    meta=meta,
                )
            )
        return out

    def get_transformed_paths(self) -> list[VectorPath]:
        out: list[VectorPath] = []
        for obj in self.objects:
            if obj.visible and obj.raw_paths:
                out.extend(self._transform_object_paths(obj))
        return out

    # ======================== 绘制与实时越界围栏校验 ========================

    def _pil_to_pixmap(self, img: Image.Image) -> QPixmap:
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        pm = QPixmap()
        pm.loadFromData(buf.getvalue())
        return pm

    def _draw_selection_handles(self, obj: CanvasObject) -> None:
        x0, y0, x1, y1 = obj.bounds_mm()
        w_mm = x1 - x0
        h_mm = y1 - y0
        hs = self._handle_half_mm() * SCENE_SCALE

        if self.crop_mode and obj.kind == "raster":
            fx0, fy0, fx1, fy1 = obj.full_uncropped_rect_mm()
            # 全图外框虚线 + 裁剪区金色实框 + 8 个金色裁剪手柄
            full_r = self.scene.addRect(
                fx0 * SCENE_SCALE, fy0 * SCENE_SCALE, (fx1 - fx0) * SCENE_SCALE, (fy1 - fy0) * SCENE_SCALE,
                QPen(QColor("#94a3b8"), 1.0, Qt.DashLine),
            )
            full_r.setZValue(21)
            self.overlay_items.append(full_r)

            crop_r = self.scene.addRect(
                x0 * SCENE_SCALE, y0 * SCENE_SCALE, w_mm * SCENE_SCALE, h_mm * SCENE_SCALE,
                QPen(QColor("#f59e0b"), 2.2),
            )
            crop_r.setZValue(22)
            self.overlay_items.append(crop_r)

            for hx, hy in self._object_handle_points(x0, y0, x1, y1).values():
                hi = self.scene.addRect(
                    hx * SCENE_SCALE - hs, hy * SCENE_SCALE - hs, 2 * hs, 2 * hs,
                    QPen(QColor("#451a03"), 1.4), QBrush(QColor("#fbbf24")),
                )
                hi.setZValue(23)
                self.overlay_items.append(hi)
            return

        # 常规选中青色高亮框 + 8 个缩放手柄（预设标尺仅高亮框不显示缩放手柄）
        sel_r = self.scene.addRect(
            x0 * SCENE_SCALE, y0 * SCENE_SCALE, w_mm * SCENE_SCALE, h_mm * SCENE_SCALE,
            QPen(QColor("#38bdf8"), 1.8, Qt.DashLine),
        )
        sel_r.setZValue(22)
        self.overlay_items.append(sel_r)

        if obj.kind != "preset_raster":
            for hx, hy in self._object_handle_points(x0, y0, x1, y1).values():
                hi = self.scene.addRect(
                    hx * SCENE_SCALE - hs, hy * SCENE_SCALE - hs, 2 * hs, 2 * hs,
                    QPen(QColor("#0284c7"), 1.4), QBrush(QColor("#f8fafc")),
                )
                hi.setZValue(23)
                self.overlay_items.append(hi)

    @staticmethod
    def _object_handle_points(x0: float, y0: float, x1: float, y1: float) -> dict[str, tuple[float, float]]:
        mx = 0.5 * (x0 + x1)
        my = 0.5 * (y0 + y1)
        return {
            "tl": (x0, y0),
            "tm": (mx, y0),
            "tr": (x1, y0),
            "ml": (x0, my),
            "mr": (x1, my),
            "bl": (x0, y1),
            "bm": (mx, y1),
            "br": (x1, y1),
        }

    def rebuild_and_validate(self):
        """重绘全部多对象（位图/矢量/标尺/裁剪框/选中手柄）、实时多边形校验并加粗标红越界子段。"""
        for it in self.path_items:
            self.scene.removeItem(it)
        for it in self.overlay_items:
            self.scene.removeItem(it)
        for it in self.oob_items:
            self.scene.removeItem(it)
        self.path_items.clear()
        self.overlay_items.clear()
        self.oob_items.clear()

        visible_objs = [o for o in self.objects if o.visible]
        if not visible_objs:
            val = self.mt_job.ValidationResult(
                ok=False,
                violations=(),
                machine_errors=("尚未导入图稿",),
                max_oob_mm=0.0,
                summary="尚未导入图稿",
            )
            self.last_validation = val
            self.validationChanged.emit(False, val)
            return val

        check_segs = []
        shifted_preset_rows = []
        preset_cfg = None
        JobSegment = self.mt_job.JobSegment
        color_map = {
            "through_cut": QColor("#38bdf8"),
            "score_halfcut": QColor("#a855f7"),
            "vector_engrave": QColor("#f59e0b"),
            "fill_engrave": QColor("#fb923c"),
            "raster_engrave": QColor("#94a3b8"),
        }

        sel = self.selected_object()
        z_layer = 8.0

        for obj in visible_objs:
            z_layer += 0.2
            if obj.kind == "raster" and obj.raw_image is not None:
                eff_w, eff_h = obj.effective_size_mm()
                rx0, ry0 = obj.x_mm, obj.y_mm
                rx1, ry1 = rx0 + eff_w, ry0 + eff_h

                # 裁剪模式下先叠加半透明未裁剪完整原图底影
                if self.crop_mode and sel is not None and obj.obj_id == sel.obj_id:
                    fx0, fy0, fx1, fy1 = obj.full_uncropped_rect_mm()
                    pm_full = self._pil_to_pixmap(obj.raw_image)
                    if not pm_full.isNull():
                        sw_f = max(2, int(round((fx1 - fx0) * SCENE_SCALE)))
                        sh_f = max(2, int(round((fy1 - fy0) * SCENE_SCALE)))
                        bg_it = QGraphicsPixmapItem(pm_full.scaled(sw_f, sh_f, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
                        bg_it.setOffset(fx0 * SCENE_SCALE, fy0 * SCENE_SCALE)
                        bg_it.setOpacity(0.28)
                        bg_it.setZValue(z_layer)
                        self.scene.addItem(bg_it)
                        self.path_items.append(bg_it)

                disp_img = crop_pil_image(obj.raw_image, obj.crop_box)
                if abs(obj.rotation_deg) > 1e-3:
                    disp_rgba = disp_img.convert("RGBA").rotate(
                        -obj.rotation_deg, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=(255, 255, 255, 0)
                    )
                    pm = self._pil_to_pixmap(disp_rgba)
                else:
                    pm = self._pil_to_pixmap(disp_img)
                if not pm.isNull():
                    sw = max(2, int(round(eff_w * SCENE_SCALE)))
                    sh = max(2, int(round(eff_h * SCENE_SCALE)))
                    p_it = QGraphicsPixmapItem(pm.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
                    p_it.setOffset(rx0 * SCENE_SCALE, ry0 * SCENE_SCALE)
                    p_it.setOpacity(0.92)
                    p_it.setZValue(z_layer + 0.05)
                    self.scene.addItem(p_it)
                    self.path_items.append(p_it)

                border_qp = QPainterPath()
                border_qp.addRect(rx0 * SCENE_SCALE, ry0 * SCENE_SCALE, eff_w * SCENE_SCALE, eff_h * SCENE_SCALE)
                b_item = self.scene.addPath(border_qp, QPen(QColor("#fb923c"), 1.0, Qt.DashLine))
                b_item.setZValue(z_layer + 0.1)
                self.path_items.append(b_item)

                n_scan = max(4, min(28, int(round(eff_h / 2.5)) + 1))
                for k in range(n_scan):
                    yy = ry0 + eff_h * (k / max(1, n_scan - 1))
                    sx_um = int(round(rx0 * 1000.0))
                    ex_um = int(round(rx1 * 1000.0))
                    yy_um = int(round(yy * 1000.0))
                    check_segs.append(JobSegment(sx_um, yy_um, 0, 50000, 0))
                    if ex_um != sx_um:
                        check_segs.append(JobSegment(ex_um, yy_um, 0, 40000, 300))

            elif obj.kind == "preset_raster" and obj.preset_rows:
                rows = self._get_shifted_preset_rows(obj)
                shifted_preset_rows.extend(rows)
                preset_cfg = obj.preset_cfg
                p_axis = self.mt_job.normalize_raster_scan_axis(obj.preset_cfg.get("scan_axis", "x"))
                fwd_qp = QPainterPath()
                rev_qp = QPainterPath()
                for r in rows:
                    (sx, sy), (ex, ey) = r.burn_segment_mm(p_axis)
                    target_qp = rev_qp if r.direction != 0 else fwd_qp
                    target_qp.moveTo(sx * SCENE_SCALE, sy * SCENE_SCALE)
                    target_qp.lineTo(ex * SCENE_SCALE, ey * SCENE_SCALE)
                if not fwd_qp.isEmpty():
                    fi = self.scene.addPath(fwd_qp, QPen(QColor("#38bdf8"), 1.0))
                    fi.setZValue(z_layer)
                    self.path_items.append(fi)
                if not rev_qp.isEmpty():
                    ri = self.scene.addPath(rev_qp, QPen(QColor("#fb923c"), 1.0))
                    ri.setZValue(z_layer)
                    self.path_items.append(ri)

            if obj.raw_paths:
                for vp in self._transform_object_paths(obj):
                    if len(vp.points) < 2:
                        continue
                    qp = QPainterPath()
                    qp.moveTo(vp.points[0][0] * SCENE_SCALE, vp.points[0][1] * SCENE_SCALE)
                    for px, py in vp.points[1:]:
                        qp.lineTo(px * SCENE_SCALE, py * SCENE_SCALE)
                    pen = QPen(color_map.get(vp.content_type, QColor("#38bdf8")), 1.6)
                    item = self.scene.addPath(qp, pen)
                    item.setZValue(z_layer + 0.15)
                    self.path_items.append(item)

                    sx_um = int(round(vp.points[0][0] * 1000.0))
                    sy_um = int(round(vp.points[0][1] * 1000.0))
                    if not check_segs or (check_segs[-1].x_um != sx_um or check_segs[-1].y_um != sy_um):
                        check_segs.append(JobSegment(sx_um, sy_um, 0, 50000, 0))
                    for px, py in vp.points[1:]:
                        ex_um = int(round(px * 1000.0))
                        ey_um = int(round(py * 1000.0))
                        if ex_um != check_segs[-1].x_um or ey_um != check_segs[-1].y_um:
                            check_segs.append(JobSegment(ex_um, ey_um, 0, 30000, vp.power_permille or 500))

        # 绘制选中对象控制手柄（围栏编辑模式下隐藏对象手柄以免干扰）
        if sel is not None and sel.visible and not self.fence_edit_mode:
            self._draw_selection_handles(sel)
            bx0, by0, bx1, by1 = sel.bounds_mm()
            self.transformChanged.emit(bx0, by0, bx1 - bx0, by1 - by0, sel.rotation_deg)

        if shifted_preset_rows:
            val = self.mt_job.validate_job_content(
                check_segs,
                shifted_preset_rows,
                region_polygon=self.region_polygon,
                raster_cfg=preset_cfg,
            )
        else:
            val = self.mt_job.validate_segments_against_region(check_segs, region_polygon=self.region_polygon)
        self.last_validation = val

        if val.violations:
            red_path = QPainterPath()
            for v in val.violations:
                for p0, p1 in v.oob_subsegments:
                    red_path.moveTo(p0[0] * SCENE_SCALE, p0[1] * SCENE_SCALE)
                    red_path.lineTo(p1[0] * SCENE_SCALE, p1[1] * SCENE_SCALE)
            red_pen = QPen(QColor("#ef4444"), 3.6)
            red_pen.setCapStyle(Qt.RoundCap)
            red_item = self.scene.addPath(red_path, red_pen)
            red_item.setZValue(25)
            self.oob_items.append(red_item)

        self.validationChanged.emit(val.ok, val)
        return val

    # ======================== 鼠标滚轮缩放、右键漫游、左键拖图/缩放/裁剪/改围栏 ========================

    def wheelEvent(self, event) -> None:
        cur_scale = self._view_scale()
        factor = 1.15 if event.angleDelta().y() > 0 else (1.0 / 1.15)
        nxt = cur_scale * factor
        if 0.15 <= nxt <= 25.0:
            self.scale(factor, factor)
            # 缩放后同步刷新手柄屏幕尺寸
            if self.fence_edit_mode:
                self._redraw_fence()
            elif self.selected_object() is not None:
                self.rebuild_and_validate()
        event.accept()

    def _hit_test_handles(self, pt_mm: tuple[float, float], x0: float, y0: float, x1: float, y1: float) -> str | None:
        tol = self._handle_half_mm() * 1.45
        for name, (hx, hy) in self._object_handle_points(x0, y0, x1, y1).items():
            if abs(pt_mm[0] - hx) <= tol and abs(pt_mm[1] - hy) <= tol:
                return name
        return None

    def _hit_test_object(self, pt_mm: tuple[float, float]) -> CanvasObject | None:
        for obj in reversed(self.objects):
            if not obj.visible:
                continue
            x0, y0, x1, y1 = obj.bounds_mm()
            if x0 <= pt_mm[0] <= x1 and y0 <= pt_mm[1] <= y1:
                return obj
        return None

    def _hit_test_fence_vertex(self, pt_mm: tuple[float, float]) -> int:
        if not self.region_polygon:
            return -1
        tol = self._handle_half_mm() * 1.6
        for idx, (px, py) in enumerate(self.region_polygon):
            if abs(pt_mm[0] - px) <= tol and abs(pt_mm[1] - py) <= tol:
                return idx
        return -1

    def mousePressEvent(self, event) -> None:
        # 1. 右键按住：自由平移缩放后的整个画布视口（取代滚动条滑块）
        if event.button() == Qt.RightButton:
            self._panning = True
            self._pan_last_pos = event.position().toPoint()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return

        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return

        sp = self.mapToScene(event.position().toPoint())
        pt_mm = (sp.x() / SCENE_SCALE, sp.y() / SCENE_SCALE)

        # 2. 打印板围栏可视化编辑模式：左键拖顶点或整体移围栏
        if self.fence_edit_mode and self.region_polygon:
            v_idx = self._hit_test_fence_vertex(pt_mm)
            if v_idx >= 0:
                self._drag_mode = f"fence_pt:{v_idx}"
                self._drag_start_mm = pt_mm
                self._drag_last_mm = pt_mm
                self._drag_init_state = {"poly": [list(p) for p in self.region_polygon]}
                self.setCursor(Qt.SizeAllCursor)
                event.accept()
                return
            if self.mt_job.point_in_polygon(pt_mm[0], pt_mm[1], self.region_polygon):
                self._drag_mode = "fence_move"
                self._drag_start_mm = pt_mm
                self._drag_last_mm = pt_mm
                self._drag_init_state = {"poly": [list(p) for p in self.region_polygon]}
                self.setCursor(Qt.ClosedHandCursor)
                event.accept()
                return
            event.accept()
            return

        # 3. 位图裁剪模式：左键拖裁剪边/角手柄
        sel = self.selected_object()
        if self.crop_mode and sel is not None and sel.kind == "raster":
            x0, y0, x1, y1 = sel.bounds_mm()
            h = self._hit_test_handles(pt_mm, x0, y0, x1, y1)
            if h is not None:
                self._drag_mode = f"crop:{h}"
                self._drag_start_mm = pt_mm
                self._drag_last_mm = pt_mm
                self._drag_init_state = {
                    "crop": normalize_crop_box(sel.crop_box),
                    "full_rect": sel.full_uncropped_rect_mm(),
                }
                self.setCursor(Qt.SizeAllCursor)
                event.accept()
                return

        # 4. 常规模式：优先检测当前选中对象的 8 个缩放手柄
        if sel is not None and sel.visible and sel.kind != "preset_raster":
            x0, y0, x1, y1 = sel.bounds_mm()
            h = self._hit_test_handles(pt_mm, x0, y0, x1, y1)
            if h is not None:
                self._drag_mode = f"resize:{h}"
                self._drag_start_mm = pt_mm
                self._drag_last_mm = pt_mm
                self._drag_init_state = {
                    "x": sel.x_mm,
                    "y": sel.y_mm,
                    "sx": sel.scale_x,
                    "sy": sel.scale_y,
                    "bounds": (x0, y0, x1, y1),
                }
                self.setCursor(Qt.SizeFDiagCursor)
                event.accept()
                return

        # 5. 左键点中任意图片/对象 -> 选中并立即开始拖动位置
        hit = self._hit_test_object(pt_mm)
        if hit is not None:
            if hit.obj_id != self.selected_id:
                self.selected_id = hit.obj_id
                self.selectionChanged.emit(hit)
                self.rebuild_and_validate()
            self._drag_mode = "move"
            self._drag_start_mm = pt_mm
            self._drag_last_mm = pt_mm
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return

        # 点击空白处
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        # 1. 右键漫游画布视口
        if self._panning and self._pan_last_pos is not None:
            cur = event.position().toPoint()
            delta = cur - self._pan_last_pos
            self._pan_last_pos = cur
            hb = self.horizontalScrollBar()
            vb = self.verticalScrollBar()
            hb.setValue(hb.value() - delta.x())
            vb.setValue(vb.value() - delta.y())
            event.accept()
            return

        sp = self.mapToScene(event.position().toPoint())
        pt_mm = (sp.x() / SCENE_SCALE, sp.y() / SCENE_SCALE)

        if not self._drag_mode:
            super().mouseMoveEvent(event)
            return

        # 2. 围栏顶点/整体拖动
        if self._drag_mode.startswith("fence_pt:") and self.region_polygon:
            idx = int(self._drag_mode.split(":")[1])
            nx = round(max(0.0, min(self.mt_job.WORK_X_MAX_MM, pt_mm[0])), 1)
            ny = round(max(0.0, min(self.mt_job.WORK_Y_MAX_MM, pt_mm[1])), 1)
            init_poly = self._drag_init_state["poly"]
            if self.fence_edit_kind == "rect" and len(init_poly) == 4:
                opp = init_poly[(idx + 2) % 4]
                if abs(nx - opp[0]) >= 5.0 and abs(ny - opp[1]) >= 5.0:
                    self.region_polygon = self.mt_job.normalize_rect((nx, ny), opp)
            else:
                poly = [list(p) for p in init_poly]
                poly[idx] = [nx, ny]
                self.region_polygon = poly
            self._redraw_fence()
            self.rebuild_and_validate()
            self.regionEdited.emit(self.region_polygon, self.fence_edit_kind)
            event.accept()
            return

        if self._drag_mode == "fence_move" and self.region_polygon and self._drag_start_mm is not None:
            init_poly = self._drag_init_state["poly"]
            dx = pt_mm[0] - self._drag_start_mm[0]
            dy = pt_mm[1] - self._drag_start_mm[1]
            xs = [p[0] for p in init_poly]
            ys = [p[1] for p in init_poly]
            dx = max(-min(xs), min(self.mt_job.WORK_X_MAX_MM - max(xs), dx))
            dy = max(-min(ys), min(self.mt_job.WORK_Y_MAX_MM - max(ys), dy))
            self.region_polygon = [[round(p[0] + dx, 1), round(p[1] + dy, 1)] for p in init_poly]
            self._redraw_fence()
            self.rebuild_and_validate()
            self.regionEdited.emit(self.region_polygon, self.fence_edit_kind)
            event.accept()
            return

        sel = self.selected_object()
        if sel is None or self._drag_last_mm is None:
            return

        # 3. 左键移动选中图片/图稿
        if self._drag_mode == "move":
            dx = pt_mm[0] - self._drag_last_mm[0]
            dy = pt_mm[1] - self._drag_last_mm[1]
            self._drag_last_mm = pt_mm
            sel.x_mm = round(sel.x_mm + dx, 2)
            sel.y_mm = round(sel.y_mm + dy, 2)
            self.rebuild_and_validate()
            event.accept()
            return

        # 4. 左键裁剪位图边/角
        if self._drag_mode.startswith("crop:") and sel.kind == "raster":
            h = self._drag_mode.split(":")[1]
            fx0, fy0, fx1, fy1 = self._drag_init_state["full_rect"]
            fw = max(1.0, fx1 - fx0)
            fh = max(1.0, fy1 - fy0)
            l, t, r, b = self._drag_init_state["crop"]
            u = max(0.0, min(1.0, (pt_mm[0] - fx0) / fw))
            v = max(0.0, min(1.0, (pt_mm[1] - fy0) / fh))
            if "l" in h:
                l = min(r - 0.04, u)
            if "r" in h:
                r = max(l + 0.04, u)
            if "t" in h:
                t = min(b - 0.04, v)
            if "b" in h:
                b = max(t + 0.04, v)
            self.set_selected_crop(l, t, r, b)
            event.accept()
            return

        # 5. 左键拖手柄缩放对象（四角支持锁比例或按住 Shift 自由拉伸，四边单向自由缩放）
        if self._drag_mode.startswith("resize:") and sel.kind != "preset_raster":
            h = self._drag_mode.split(":")[1]
            bx0, by0, bx1, by1 = self._drag_init_state["bounds"]
            init_w = max(1.0, bx1 - bx0)
            init_h = max(1.0, by1 - by0)
            init_sx = self._drag_init_state["sx"]
            init_sy = self._drag_init_state["sy"]

            nx0, ny0, nx1, ny1 = bx0, by0, bx1, by1
            if "l" in h:
                nx0 = min(bx1 - 2.0, pt_mm[0])
            if "r" in h:
                nx1 = max(bx0 + 2.0, pt_mm[0])
            if "t" in h:
                ny0 = min(by1 - 2.0, pt_mm[1])
            if "b" in h:
                ny1 = max(by0 + 2.0, pt_mm[1])

            rx = max(0.05, (nx1 - nx0) / init_w)
            ry = max(0.05, (ny1 - ny0) / init_h)
            is_corner = h in ("tl", "tr", "bl", "br")
            shift_free = bool(event.modifiers() & Qt.ShiftModifier)
            if is_corner and sel.lock_aspect and not shift_free:
                rr = max(0.05, rx if abs(rx - 1.0) >= abs(ry - 1.0) else ry)
                rx = ry = rr
                if "l" in h:
                    nx0 = bx1 - init_w * rr
                if "t" in h:
                    ny0 = by1 - init_h * rr

            sel.scale_x = max(0.05, min(20.0, init_sx * rx))
            sel.scale_y = max(0.05, min(20.0, init_sy * ry))
            sel.x_mm = round(nx0, 2)
            sel.y_mm = round(ny0, 2)
            self.rebuild_and_validate()
            event.accept()
            return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.RightButton and self._panning:
            self._panning = False
            self._pan_last_pos = None
            self.setCursor(Qt.ArrowCursor)
            event.accept()
            return
        if event.button() == Qt.LeftButton and self._drag_mode:
            self._drag_mode = ""
            self._drag_start_mm = None
            self._drag_last_mm = None
            self._drag_init_state = {}
            self.setCursor(Qt.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)
