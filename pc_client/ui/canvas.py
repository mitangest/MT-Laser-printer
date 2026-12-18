"""PC 端专业 2D 交互式排版与矢量绘图画布（280×180 mm 工作台、无滑块漫游、多图排版、基础图形、手绘与平板触控支持）。"""
from __future__ import annotations

import io
import math
import uuid
from dataclasses import dataclass, field
from typing import Sequence

from PIL import Image
from PySide6.QtCore import QEvent, Qt, QPoint, QPointF, QRectF, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsPolygonItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
)

from pc_client import ensure_shared_mt_job
from pc_client.slicer.halftone import HalftonePreprocessConfig
from pc_client.slicer.material_presets import resolve_process
from pc_client.slicer.raster_slicer import (
    crop_pil_image,
    normalize_crop_box,
    slice_composite_raster_items,
    slice_multi_param_raster_items,
)
from pc_client.slicer.shapes import (
    build_freehand_path,
    constrain_line_endpoint,
    constrain_square_box,
    make_ellipse_path,
    make_line_path,
    make_polyline_path,
    make_rect_path,
    make_regular_polygon_path,
    make_star_path,
    point_to_polyline_distance_mm,
)
from pc_client.slicer.svg_parser import VectorPath

SCENE_SCALE = 3.0  # 1 mm = 3 scene px

# 画布支持的交互工具模式
TOOL_MODES = (
    "select",
    "pan",
    "line",
    "rect",
    "round_rect",
    "ellipse",
    "triangle",
    "polygon_reg",
    "star",
    "polyline",
    "freehand",
    "eraser",
)

# 拖拽两点框选生成的图形工具集合
DRAG_SHAPE_TOOLS = ("line", "rect", "round_rect", "ellipse", "triangle", "polygon_reg", "star")

SHAPE_LABELS = {
    "line": "直线",
    "rect": "矩形",
    "round_rect": "圆角矩形",
    "ellipse": "椭圆",
    "triangle": "三角形",
    "polygon_reg": "正多边形",
    "polygon": "多边形",
    "star": "星形",
    "polyline": "折线",
    "freehand": "手绘",
    "sketch": "手绘草图",
}

PROCESS_SHORT_TAGS = {
    "vector_engrave": "线雕",
    "fill_engrave": "填充",
    "score_halfcut": "半切",
    "through_cut": "切割",
    "raster_engrave": "位图",
}

PROCESS_COLORS = {
    "through_cut": "#38bdf8",
    "score_halfcut": "#a855f7",
    "vector_engrave": "#f59e0b",
    "fill_engrave": "#fb923c",
    "raster_engrave": "#94a3b8",
}


def _clone_vector_path(vp: VectorPath) -> VectorPath:
    return VectorPath(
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


@dataclass
class RasterObjectParams:
    """单个位图（或校准标尺）对象的独立硬件光栅与加网打印参数。"""

    power_permille: int = 550
    speed_mm_s: float = 30.0
    dither_mode: str = "grayscale_256"
    line_interval_mm: float = 0.15
    overscan_mm: float = 6.0
    backlash_mm: float = 0.0
    scan_axis: str = "x"
    bidirectional: bool = False
    preserve_native_res: bool = True
    threshold: int = 128
    gamma: float = 1.0
    dot_gain_pct: int = 0
    dot_gain_user_edited: bool = False
    sharpen: float = 0.0
    brightness: int = 0
    contrast: float = 1.0
    am_lpi: float = 45.0
    am_angle_deg: float = 45.0
    fm_isotropic: bool = True
    island_mode: bool = False
    island_gap_mm: float = 6.0
    custom_power_speed: bool = False

    def clone(self) -> RasterObjectParams:
        return RasterObjectParams(
            power_permille=self.power_permille,
            speed_mm_s=self.speed_mm_s,
            dither_mode=self.dither_mode,
            line_interval_mm=self.line_interval_mm,
            overscan_mm=self.overscan_mm,
            backlash_mm=self.backlash_mm,
            scan_axis=self.scan_axis,
            bidirectional=self.bidirectional,
            preserve_native_res=self.preserve_native_res,
            threshold=self.threshold,
            gamma=self.gamma,
            dot_gain_pct=self.dot_gain_pct,
            dot_gain_user_edited=self.dot_gain_user_edited,
            sharpen=self.sharpen,
            brightness=self.brightness,
            contrast=self.contrast,
            am_lpi=self.am_lpi,
            am_angle_deg=self.am_angle_deg,
            fm_isotropic=self.fm_isotropic,
            island_mode=self.island_mode,
            island_gap_mm=self.island_gap_mm,
            custom_power_speed=self.custom_power_speed,
        )

    def to_preprocess_cfg(self, mode: str | None = None) -> HalftonePreprocessConfig | None:
        m = str(mode or self.dither_mode or "grayscale_256").strip().lower()
        dg = float(self.dot_gain_pct) * 0.01
        is_default = (
            abs(float(self.gamma) - 1.0) < 1e-4
            and dg < 1e-4
            and float(self.sharpen) < 1e-4
            and int(self.brightness) == 0
            and abs(float(self.contrast) - 1.0) < 1e-4
        )
        if is_default and m in ("grayscale_256", "grayscale_16", "threshold"):
            return None
        return HalftonePreprocessConfig(
            gamma=float(self.gamma),
            dot_gain=dg,
            sharpen_amount=float(self.sharpen),
            brightness=int(self.brightness),
            contrast=float(self.contrast),
            white_clip=247,
        )


@dataclass
class CanvasObject:
    """画布上单个独立可排版对象（位图 / 矢量图形 / 手绘草图 / 预设校准标尺）。"""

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
    # 组合分组元数据（同组对象在画布中整体同步拖动/缩放/旋转，右侧支持逐子层单独调参）
    group_id: str | None = None
    group_name: str = ""
    # 位图对象级独立光栅/加网打印参数
    raster_params: RasterObjectParams = field(default_factory=RasterObjectParams)
    # 矢量/手绘对象级工艺与几何元数据
    process_type: str | None = None
    custom_process: bool = False
    power_permille: int | None = None
    speed_mm_s: float | None = None
    min_power_permille: int | None = None
    passes: int | None = None
    z_step_mm: float | None = None
    power_scale: float = 1.0  # 相对料板默认功率的比例系数（如 45° 排线上色默认 0.70~0.80）
    shape_kind: str = ""
    corner_radius_mm: float = 0.0

    def clone(self, *, new_id: str | None = None, copy_image: bool = False) -> CanvasObject:
        """深拷贝对象状态（撤销/重做栈共享只读位图引用以节省内存）。"""
        return CanvasObject(
            obj_id=self.obj_id if new_id is None else new_id,
            name=self.name,
            kind=self.kind,
            x_mm=self.x_mm,
            y_mm=self.y_mm,
            base_w_mm=self.base_w_mm,
            base_h_mm=self.base_h_mm,
            scale_x=self.scale_x,
            scale_y=self.scale_y,
            rotation_deg=self.rotation_deg,
            lock_aspect=self.lock_aspect,
            crop_box=self.crop_box,
            invert=self.invert,
            visible=self.visible,
            raw_image=(self.raw_image.copy() if (copy_image and self.raw_image is not None) else self.raw_image),
            raw_paths=[_clone_vector_path(vp) for vp in self.raw_paths],
            preset_rows=list(self.preset_rows),
            preset_cfg=dict(self.preset_cfg),
            group_id=self.group_id,
            group_name=self.group_name,
            raster_params=self.raster_params.clone(),
            process_type=self.process_type,
            custom_process=self.custom_process,
            power_permille=self.power_permille,
            speed_mm_s=self.speed_mm_s,
            min_power_permille=self.min_power_permille,
            passes=self.passes,
            z_step_mm=self.z_step_mm,
            power_scale=self.power_scale,
            shape_kind=self.shape_kind,
            corner_radius_mm=self.corner_radius_mm,
        )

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
    toolModeChanged = Signal(str)
    historyChanged = Signal(bool, bool)  # (can_undo, can_redo)
    drawingStatusChanged = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.mt_job = ensure_shared_mt_job()
        self.scene = QGraphicsScene(self)
        self.setScene(self.scene)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setRenderHint(QPainter.SmoothPixmapTransform, True)
        self.setBackgroundBrush(QBrush(QColor("#121316")))
        self.setFrameShape(QGraphicsView.NoFrame)
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.AnchorViewCenter)
        # 彻底禁用右侧与底部滚动条滑块，改由右键按住或平板抓手/双指自由拖动画布
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        # 启用平板多点触控事件（支持双指捏合缩放 + 双指平移，单指交由标准鼠标合成驱动绘图/拖图）
        self.viewport().setAttribute(Qt.WA_AcceptTouchEvents, True)

        self.objects: list[CanvasObject] = []
        self.selected_id: str | None = None
        self.selected_group_id: str | None = None
        self.default_material_name: str = "3mm 椴木板"
        self.crop_mode: bool = False
        self.fence_edit_mode: bool = False
        self.fence_edit_kind: str = "rect"  # "rect" | "polygon"

        # 交互式绘图与手绘状态
        self.tool_mode: str = "select"
        self.draw_content_type: str = "vector_engrave"
        self.draw_corner_radius_mm: float = 4.0
        self.draw_polygon_sides: int = 6
        self.freehand_smooth_level: int = 2
        self.freehand_auto_close_mm: float = 3.0
        self.freehand_merge_strokes: bool = True
        self._active_sketch_id: str | None = None
        self._shape_seq: int = 0

        # 撤销 / 重做历史栈（最多保存 50 步快照）
        self._undo_stack: list[tuple[list[CanvasObject], str | None, str | None, str | None]] = []
        self._redo_stack: list[tuple[list[CanvasObject], str | None, str | None, str | None]] = []
        self._max_history: int = 50
        self._pending_drag_undo: tuple[list[CanvasObject], str | None, str | None, str | None] | None = None
        self._drag_mutated: bool = False

        # 实时绘制草稿预览图元（独立于主场景重绘，确保手绘高频采样丝滑不卡顿）
        self._draft_item: QGraphicsPathItem | None = None
        self._draft_label: QGraphicsSimpleTextItem | None = None
        self._draft_start_mm: tuple[float, float] | None = None
        self._draft_curr_mm: tuple[float, float] | None = None
        self._draft_points_mm: list[tuple[float, float]] = []
        self._drawing_active: bool = False
        self._erasing_active: bool = False
        self._erase_mutated: bool = False
        self._erase_undo_snapshot: tuple[list[CanvasObject], str | None, str | None, str | None] | None = None

        # 平板双指手势状态
        self._touch_two_finger: bool = False
        self._touch_last_center: QPointF | None = None
        self._touch_last_dist: float = 0.0

        self.region_polygon: list[list[float]] | None = None
        self.bg_pixmap_item: QGraphicsPixmapItem | None = None
        self.fence_item: QGraphicsPolygonItem | None = None
        self.fence_handle_items: list = []
        self.path_items: list = []
        self.overlay_items: list = []
        self.oob_items: list[QGraphicsPathItem] = []
        self.head_marker: QGraphicsPathItem | None = None
        self.last_validation = None

        # 交互状态（左键拖图/缩放/裁剪/改围栏/绘图；右键拖动画布视口）
        self._panning: bool = False
        self._pan_button: Qt.MouseButton = Qt.NoButton
        self._pan_last_pos: QPoint | None = None
        self._drag_mode: str = ""  # "move" | "resize:<h>" | "crop:<h>" | "fence_pt:<i>" | "fence_move"
        self._drag_start_mm: tuple[float, float] | None = None
        self._drag_last_mm: tuple[float, float] | None = None
        self._drag_init_state: dict = {}

        self._draw_bed()
        self.fit_bed()

    # ======================== 兼容旧属性、组合查询与对象访问器 ========================

    def set_default_material(self, material_name: str) -> None:
        if material_name:
            self.default_material_name = str(material_name)

    def _make_default_raster_params(self) -> RasterObjectParams:
        proc = resolve_process(self.default_material_name, "raster_engrave")
        return RasterObjectParams(
            power_permille=proc.power_permille,
            speed_mm_s=proc.speed_mm_s,
        )

    def get_object(self, obj_id: str | None) -> CanvasObject | None:
        if not obj_id:
            return None
        for obj in self.objects:
            if obj.obj_id == obj_id:
                return obj
        return None

    def selected_object(self) -> CanvasObject | None:
        if self.selected_id:
            for obj in self.objects:
                if obj.obj_id == self.selected_id:
                    return obj
        return self.objects[-1] if self.objects else None

    def get_group_members(self, group_id: str | None) -> list[CanvasObject]:
        if not group_id:
            return []
        return [o for o in self.objects if o.group_id == group_id]

    def is_grouped(self, obj: CanvasObject | None) -> bool:
        if obj is None or not obj.group_id:
            return False
        return len(self.get_group_members(obj.group_id)) >= 2

    def get_active_group_id(self) -> str | None:
        if self.selected_group_id and len(self.get_group_members(self.selected_group_id)) >= 2:
            return self.selected_group_id
        sel = self.selected_object()
        if sel is not None and self.is_grouped(sel):
            return sel.group_id
        return None

    def group_bounds_mm(self, group_id: str) -> tuple[float, float, float, float] | None:
        members = [m for m in self.get_group_members(group_id) if m.visible]
        if not members:
            members = self.get_group_members(group_id)
        if not members:
            return None
        b_list = [m.bounds_mm() for m in members]
        return (
            min(b[0] for b in b_list),
            min(b[1] for b in b_list),
            max(b[2] for b in b_list),
            max(b[3] for b in b_list),
        )

    def get_active_transform_members(self, obj: CanvasObject | None = None) -> list[CanvasObject]:
        """返回参与当前平移/缩放/旋转的对象集合（属于组合且未裁剪时自动联动整组）。"""
        target = self.selected_object() if obj is None else obj
        if target is None:
            return []
        if self.crop_mode and target.kind == "raster":
            return [target]
        if target.group_id:
            members = self.get_group_members(target.group_id)
            if len(members) >= 2:
                return members
        return [target]

    def active_selection_bounds_mm(self) -> tuple[float, float, float, float] | None:
        members = self.get_active_transform_members()
        if not members:
            return None
        b_list = [m.bounds_mm() for m in members]
        return (
            min(b[0] for b in b_list),
            min(b[1] for b in b_list),
            max(b[2] for b in b_list),
            max(b[3] for b in b_list),
        )

    def _cleanup_singleton_groups(self) -> None:
        counts: dict[str, int] = {}
        for o in self.objects:
            if o.group_id:
                counts[o.group_id] = counts.get(o.group_id, 0) + 1
        for o in self.objects:
            if o.group_id and counts.get(o.group_id, 0) < 2:
                o.group_id = None
                o.group_name = ""
        if self.selected_group_id and counts.get(self.selected_group_id, 0) < 2:
            self.selected_group_id = None

    @staticmethod
    def _clean_group_base_name(raw_name: str) -> str:
        s = str(raw_name or "组合").strip()
        for suffix in (
            "_阴影底图",
            "_主墨线层",
            "_主墨线",
            "_45°上色排线",
            "_45°排线",
            "_轮廓矢量",
            "_单线矢量",
            "_副本",
        ):
            if s.endswith(suffix) and len(s) > len(suffix):
                s = s[: -len(suffix)]
        return s or "组合"

    def group_objects(
        self,
        obj_ids: Sequence[str],
        name: str | None = None,
        *,
        record_undo: bool = True,
        select_group: bool = True,
    ) -> str | None:
        """将多个不同打印方式的对象组合为一个整体（拖动/缩放/旋转严格同步，支持子层独立调参）。"""
        id_set = {str(oid) for oid in obj_ids if oid}
        if not id_set:
            return None
        # 若选中对象已属于某个组合，自动把该组合其余成员一并纳入合并
        expanded_gids = {o.group_id for o in self.objects if o.obj_id in id_set and o.group_id}
        members = [
            o
            for o in self.objects
            if o.kind != "preset_raster" and (o.obj_id in id_set or (o.group_id and o.group_id in expanded_gids))
        ]
        if len(members) < 2:
            return None

        if record_undo:
            self._push_undo_snapshot()

        gid = uuid.uuid4().hex[:8]
        gname = str(name or "").strip() or self._clean_group_base_name(members[0].name)
        member_ids = {m.obj_id for m in members}
        first_idx = next(i for i, o in enumerate(self.objects) if o.obj_id in member_ids)
        others = [o for o in self.objects if o.obj_id not in member_ids]
        for m in members:
            m.group_id = gid
            m.group_name = gname
        # 将同组成员在顺序列表中相邻聚拢，保持位图在下、矢量在上的清晰层级
        insert_at = min(first_idx, len(others))
        self.objects = others[:insert_at] + members + others[insert_at:]
        self._cleanup_singleton_groups()

        self.crop_mode = False
        self.selected_id = members[0].obj_id
        self.selected_group_id = gid if select_group else None
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return gid

    def ungroup_objects(self, group_id: str | None = None, *, record_undo: bool = True) -> bool:
        """解散组合，恢复组内各对象独立拖动与编辑（坐标与参数原样保留）。"""
        gid = group_id or self.get_active_group_id()
        if not gid:
            return False
        members = self.get_group_members(gid)
        if not members:
            return False
        if record_undo:
            self._push_undo_snapshot()
        for m in members:
            m.group_id = None
            m.group_name = ""
        if self.selected_group_id == gid:
            self.selected_group_id = None
        if self.selected_id is None and members:
            self.selected_id = members[0].obj_id
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return True

    def rename_group(self, group_id: str, new_name: str, *, record_undo: bool = True) -> bool:
        members = self.get_group_members(group_id)
        cleaned = str(new_name or "").strip()
        if not members or not cleaned:
            return False
        if record_undo:
            self._push_undo_snapshot()
        for m in members:
            m.group_name = cleaned
        self.objectsChanged.emit()
        return True

    def select_group(self, group_id: str | None) -> list[CanvasObject]:
        """选中组合整体节点（右侧切至组合概览，画布显示组合整体 8 手柄）。"""
        members = self.get_group_members(group_id)
        if len(members) < 2:
            self.selected_group_id = None
            self.selectionChanged.emit(self.selected_object())
            self.rebuild_and_validate()
            return []
        self.selected_group_id = group_id
        self.selected_id = members[0].obj_id
        self.crop_mode = False
        self.selectionChanged.emit(members[0])
        self.rebuild_and_validate()
        return members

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

        # 工作台底板（与网页 js/canvas.js 炭黑控制台保持一致）
        bed = QGraphicsRectItem(0, 0, w, h)
        bed.setBrush(QBrush(QColor("#181A1F")))
        bed.setPen(QPen(QColor("#333842"), 1.6))
        bed.setZValue(0)
        self.scene.addItem(bed)

        # 20 mm 细网格 + 40 mm 主网格及标尺刻度
        grid_pen = QPen(QColor(255, 255, 255, 10), 0.8)
        major_pen = QPen(QColor(255, 255, 255, 22), 1.0)
        tick_font = QFont("Consolas", 8)
        tick_color = QColor("#6B7280")

        max_x = int(self.mt_job.WORK_X_MAX_MM)
        max_y = int(self.mt_job.WORK_Y_MAX_MM)
        for x in range(0, max_x + 1, 20):
            if 0 < x < max_x:
                p = QPainterPath()
                p.moveTo(x * SCENE_SCALE, 0)
                p.lineTo(x * SCENE_SCALE, h)
                item = self.scene.addPath(p, major_pen if (x % 40 == 0) else grid_pen)
                item.setZValue(1)
            if x % 40 == 0:
                lbl = self.scene.addSimpleText(str(x), tick_font)
                lbl.setBrush(QBrush(tick_color))
                br = lbl.boundingRect()
                lbl.setPos(x * SCENE_SCALE - br.width() * 0.5, -br.height() - 4)
                lbl.setZValue(2)
        for y in range(0, max_y + 1, 20):
            if 0 < y < max_y:
                p = QPainterPath()
                p.moveTo(0, y * SCENE_SCALE)
                p.lineTo(w, y * SCENE_SCALE)
                item = self.scene.addPath(p, major_pen if (y % 40 == 0) else grid_pen)
                item.setZValue(1)
            if y % 40 == 0:
                lbl = self.scene.addSimpleText(str(y), tick_font)
                lbl.setBrush(QBrush(tick_color))
                br = lbl.boundingRect()
                lbl.setPos(-br.width() - 6, y * SCENE_SCALE - br.height() * 0.5)
                lbl.setZValue(2)

        # X 左限位 & Y 上限位翡翠绿参考高亮边（复刻 js/canvas.js 限位边条）
        lim_pen = QPen(QColor(34, 197, 94, 145), 2.4)
        lim_path = QPainterPath()
        lim_path.moveTo(0, h)
        lim_path.lineTo(0, 0)
        lim_path.lineTo(w, 0)
        lim_item = self.scene.addPath(lim_path, lim_pen)
        lim_item.setZValue(2)

        # 原点 (0,0) 与工作台中心十字标记
        org_lbl = self.scene.addSimpleText("(0,0)", tick_font)
        org_lbl.setBrush(QBrush(QColor("#9CA3AF")))
        org_lbl.setPos(5, 4)
        org_lbl.setZValue(2)

        cx, cy = w * 0.5, h * 0.5
        cp = QPainterPath()
        cp.moveTo(cx - 8, cy)
        cp.lineTo(cx + 8, cy)
        cp.moveTo(cx, cy - 8)
        cp.lineTo(cx, cy + 8)
        c_item = self.scene.addPath(cp, QPen(QColor(255, 255, 255, 36), 1.0))
        c_item.setZValue(2)

    def fit_bed(self) -> None:
        w = self.mt_job.WORK_X_MAX_MM * SCENE_SCALE
        h = self.mt_job.WORK_Y_MAX_MM * SCENE_SCALE
        # 顶部预留充足安全边距，确保 1280×760 紧凑窗口下工作台标尺也不与悬浮 HUD 芯片重叠
        self.fitInView(QRectF(-34, -96, w + 68, h + 126), Qt.KeepAspectRatio)

    def zoom_by(self, factor: float) -> bool:
        """按倍率缩放画布视图（供滚轮、平板双指捏合与界面 +/- 按钮共用）。"""
        cur_scale = self._view_scale()
        nxt = cur_scale * float(factor)
        if not (0.15 <= nxt <= 25.0):
            return False
        self.scale(float(factor), float(factor))
        if self.fence_edit_mode:
            self._redraw_fence()
        elif self.selected_object() is not None:
            self.rebuild_and_validate()
        return True

    # ======================== 撤销 / 重做快照与绘图工具控制 ========================

    def _capture_snapshot(self) -> tuple[list[CanvasObject], str | None, str | None, str | None]:
        return (
            [o.clone(copy_image=False) for o in self.objects],
            self.selected_id,
            self._active_sketch_id,
            self.selected_group_id,
        )

    def _emit_history_state(self) -> None:
        self.historyChanged.emit(bool(self._undo_stack), bool(self._redo_stack))

    def _push_undo_snapshot(
        self, snap: tuple[list[CanvasObject], str | None, str | None, str | None] | None = None
    ) -> None:
        entry = self._capture_snapshot() if snap is None else snap
        self._undo_stack.append(entry)
        if len(self._undo_stack) > self._max_history:
            self._undo_stack.pop(0)
        self._redo_stack.clear()
        self._emit_history_state()

    def can_undo(self) -> bool:
        return bool(self._undo_stack)

    def can_redo(self) -> bool:
        return bool(self._redo_stack)

    def undo(self) -> bool:
        """撤销最近一次画布对象/绘图/组合/变换操作。"""
        if not self._undo_stack:
            return False
        self._clear_draft_preview()
        self._redo_stack.append(self._capture_snapshot())
        objs, sel_id, sketch_id, grp_id = self._undo_stack.pop()
        self.objects = [o.clone(copy_image=False) for o in objs]
        self.selected_id = sel_id
        self._active_sketch_id = sketch_id
        self.selected_group_id = grp_id
        self.crop_mode = False
        self._emit_history_state()
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return True

    def redo(self) -> bool:
        """重做被撤销的画布操作。"""
        if not self._redo_stack:
            return False
        self._clear_draft_preview()
        self._undo_stack.append(self._capture_snapshot())
        objs, sel_id, sketch_id, grp_id = self._redo_stack.pop()
        self.objects = [o.clone(copy_image=False) for o in objs]
        self.selected_id = sel_id
        self._active_sketch_id = sketch_id
        self.selected_group_id = grp_id
        self.crop_mode = False
        self._emit_history_state()
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return True

    def _clear_draft_preview(self) -> None:
        if self._draft_item is not None:
            self.scene.removeItem(self._draft_item)
            self._draft_item = None
        if self._draft_label is not None:
            self.scene.removeItem(self._draft_label)
            self._draft_label = None
        self._draft_start_mm = None
        self._draft_curr_mm = None
        self._draft_points_mm.clear()
        self._drawing_active = False

    def cancel_active_draft(self) -> None:
        """取消当前尚未提交的拖拽/多边形/手绘预览草稿。"""
        self._clear_draft_preview()

    def _update_cursor_for_tool(self) -> None:
        if self.tool_mode == "pan":
            self.setCursor(Qt.OpenHandCursor)
        elif self.tool_mode in DRAG_SHAPE_TOOLS or self.tool_mode in ("polyline", "freehand", "eraser"):
            self.setCursor(Qt.CrossCursor)
        else:
            self.setCursor(Qt.ArrowCursor)

    def set_tool_mode(self, mode: str) -> str:
        """切换画布当前交互工具（选择 / 平移 / 直线 / 矩形 / 圆角矩形 / 椭圆 / 三角形 / 正多边形 / 星形 / 折线 / 手绘 / 橡皮擦）。"""
        m = str(mode or "select")
        if m not in TOOL_MODES:
            m = "select"
        if m != self.tool_mode:
            self._clear_draft_preview()
        self.tool_mode = m
        if m != "select":
            self.crop_mode = False
            if self.fence_edit_mode:
                self.fence_edit_mode = False
                self._redraw_fence()
        self._update_cursor_for_tool()
        self.toolModeChanged.emit(self.tool_mode)
        self.rebuild_and_validate()
        return self.tool_mode

    def set_draw_content_type(self, content_type: str) -> None:
        if content_type in ("vector_engrave", "score_halfcut", "through_cut"):
            self.draw_content_type = content_type

    def set_draw_corner_radius(self, radius_mm: float) -> None:
        self.draw_corner_radius_mm = max(0.0, min(50.0, float(radius_mm)))

    def set_draw_polygon_sides(self, sides: int) -> None:
        self.draw_polygon_sides = max(3, min(16, int(sides)))

    def set_freehand_options(
        self,
        *,
        smooth_level: int | None = None,
        auto_close_mm: float | None = None,
        merge_strokes: bool | None = None,
    ) -> None:
        if smooth_level is not None:
            self.freehand_smooth_level = max(0, min(5, int(smooth_level)))
        if auto_close_mm is not None:
            self.freehand_auto_close_mm = max(0.0, min(15.0, float(auto_close_mm)))
        if merge_strokes is not None:
            self.freehand_merge_strokes = bool(merge_strokes)

    def start_new_sketch(self) -> None:
        """断开当前手绘合笔目标，下一笔手绘将创建新的独立手绘草图对象。"""
        self._active_sketch_id = None
        self.drawingStatusChanged.emit("已开启新手绘草图：下一笔将生成独立手绘对象")

    def _next_shape_name(self, kind: str) -> str:
        self._shape_seq += 1
        label = SHAPE_LABELS.get(kind, "图形")
        return f"{label}_{self._shape_seq}"

    def _draft_pen(self) -> QPen:
        color = QColor(PROCESS_COLORS.get(self.draw_content_type, "#fbbf24"))
        pen = QPen(color, 2.2)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        return pen

    def _render_draft_preview(
        self,
        pts: Sequence[tuple[float, float]],
        *,
        closed: bool = False,
        label_text: str = "",
        label_anchor_mm: tuple[float, float] | None = None,
    ) -> None:
        """轻量更新实时绘图预览路径与毫米标注（不触发全场景重绘与围栏校验）。"""
        if len(pts) < 2:
            if self._draft_item is not None:
                self.scene.removeItem(self._draft_item)
                self._draft_item = None
            return
        qp = QPainterPath()
        qp.moveTo(pts[0][0] * SCENE_SCALE, pts[0][1] * SCENE_SCALE)
        for px, py in pts[1:]:
            qp.lineTo(px * SCENE_SCALE, py * SCENE_SCALE)
        if closed:
            qp.lineTo(pts[0][0] * SCENE_SCALE, pts[0][1] * SCENE_SCALE)

        if self._draft_item is None:
            self._draft_item = self.scene.addPath(qp, self._draft_pen())
            self._draft_item.setZValue(32)
        else:
            self._draft_item.setPen(self._draft_pen())
            self._draft_item.setPath(qp)

        if label_text and label_anchor_mm is not None:
            if self._draft_label is None:
                self._draft_label = QGraphicsSimpleTextItem()
                f = QFont()
                f.setPointSizeF(9.0 / max(0.35, min(2.5, self._view_scale())))
                f.setBold(True)
                self._draft_label.setFont(f)
                self._draft_label.setBrush(QBrush(QColor("#f8fafc")))
                self._draft_label.setZValue(33)
                self.scene.addItem(self._draft_label)
            self._draft_label.setText(label_text)
            self._draft_label.setPos(
                label_anchor_mm[0] * SCENE_SCALE + 8.0,
                max(2.0, label_anchor_mm[1] * SCENE_SCALE - 18.0),
            )
        elif self._draft_label is not None:
            self.scene.removeItem(self._draft_label)
            self._draft_label = None

    def _build_drag_shape_path(
        self,
        tool: str,
        p0: tuple[float, float],
        p1: tuple[float, float],
        *,
        constrain: bool = False,
    ) -> VectorPath | None:
        ctype = self.draw_content_type
        if tool == "line":
            end = constrain_line_endpoint(p0, p1) if constrain else p1
            if math.hypot(end[0] - p0[0], end[1] - p0[1]) < 1.0:
                return None
            return make_line_path(p0, end, content_type=ctype)
        q0, q1 = constrain_square_box(p0, p1) if constrain else (p0, p1)
        w = abs(q1[0] - q0[0])
        h = abs(q1[1] - q0[1])
        if max(w, h) < 1.0 or (tool != "line" and (w < 0.8 or h < 0.8)):
            return None
        if tool == "rect":
            return make_rect_path(q0, q1, corner_radius_mm=0.0, content_type=ctype)
        if tool == "round_rect":
            return make_rect_path(q0, q1, corner_radius_mm=self.draw_corner_radius_mm, content_type=ctype)
        if tool == "ellipse":
            return make_ellipse_path(q0, q1, content_type=ctype)
        if tool == "triangle":
            return make_regular_polygon_path(q0, q1, sides=3, content_type=ctype)
        if tool == "polygon_reg":
            return make_regular_polygon_path(q0, q1, sides=self.draw_polygon_sides, content_type=ctype)
        if tool == "star":
            return make_star_path(q0, q1, points_count=5, content_type=ctype)
        return None

    def add_basic_shape(
        self,
        shape_kind: str,
        *,
        width_mm: float = 40.0,
        height_mm: float | None = None,
        center_mm: tuple[float, float] | None = None,
        content_type: str | None = None,
        corner_radius_mm: float | None = None,
        sides: int | None = None,
    ) -> CanvasObject | None:
        """一键在画布工作区（或指定中心）插入标准基础矢量图形，平板点按即用。"""
        ctype = content_type or self.draw_content_type
        w = max(2.0, float(width_mm))
        h = max(2.0, float(height_mm if height_mm is not None else w))
        if center_mm is None:
            ox, oy = self._default_place_xy(w, h, stagger_idx=len(self.objects))
            p0, p1 = (ox, oy), (ox + w, oy + h)
        else:
            cx, cy = float(center_mm[0]), float(center_mm[1])
            p0, p1 = (cx - 0.5 * w, cy - 0.5 * h), (cx + 0.5 * w, cy + 0.5 * h)

        cr = self.draw_corner_radius_mm if corner_radius_mm is None else max(0.0, float(corner_radius_mm))
        n_sides = self.draw_polygon_sides if sides is None else max(3, int(sides))
        vp: VectorPath | None = None
        if shape_kind == "line":
            ym = 0.5 * (p0[1] + p1[1])
            vp = make_line_path((p0[0], ym), (p1[0], ym), content_type=ctype)
        elif shape_kind == "rect":
            vp = make_rect_path(p0, p1, corner_radius_mm=0.0, content_type=ctype)
            cr = 0.0
        elif shape_kind == "round_rect":
            vp = make_rect_path(p0, p1, corner_radius_mm=cr, content_type=ctype)
        elif shape_kind == "ellipse":
            vp = make_ellipse_path(p0, p1, content_type=ctype)
        elif shape_kind == "triangle":
            vp = make_regular_polygon_path(p0, p1, sides=3, content_type=ctype)
        elif shape_kind in ("polygon_reg", "polygon"):
            vp = make_regular_polygon_path(p0, p1, sides=n_sides, content_type=ctype)
        elif shape_kind == "star":
            vp = make_star_path(p0, p1, points_count=5, content_type=ctype)
        if vp is None:
            return None

        return self.add_design_paths(
            [vp],
            name=self._next_shape_name(shape_kind),
            reset_transform=False,
            auto_select=True,
            process_type=ctype,
            shape_kind=shape_kind,
            corner_radius_mm=cr if shape_kind in ("rect", "round_rect") else 0.0,
        )

    def finish_polyline(self, *, close_path: bool = False) -> CanvasObject | None:
        """提交当前逐点绘制的折线/多边形草稿（供双击、右键、Enter 或平板完成按钮调用）。"""
        pts = list(self._draft_points_mm)
        self._clear_draft_preview()
        if len(pts) < 2:
            return None
        vp = make_polyline_path(pts, closed=bool(close_path and len(pts) >= 3), content_type=self.draw_content_type)
        if vp is None:
            return None
        sk = "polygon" if vp.closed else "polyline"
        obj = self.add_design_paths(
            [vp],
            name=self._next_shape_name(sk),
            reset_transform=False,
            auto_select=True,
            process_type=self.draw_content_type,
            shape_kind=sk,
        )
        if obj is not None:
            self.drawingStatusChanged.emit(
                f"已添加{SHAPE_LABELS.get(sk, '折线')}（{len(vp.points)} 顶点，工艺：{PROCESS_SHORT_TAGS.get(self.draw_content_type, '')}）"
            )
        return obj

    def _commit_freehand_stroke(self, raw_pts_mm: Sequence[tuple[float, float]]) -> CanvasObject | None:
        """将抬笔时的原始手绘轨迹平滑抽稀后提交到画布（支持合笔草图或独立对象）。"""
        vp = build_freehand_path(
            raw_pts_mm,
            smooth_level=self.freehand_smooth_level,
            auto_close_mm=self.freehand_auto_close_mm,
            content_type=self.draw_content_type,
        )
        if vp is None:
            return None

        # 连笔合并模式：若存在活跃且工艺一致的手绘草图对象，自动将新笔画精准归并进去
        target_sketch: CanvasObject | None = None
        if self.freehand_merge_strokes and self._active_sketch_id:
            for o in self.objects:
                if (
                    o.obj_id == self._active_sketch_id
                    and o.kind == "vector"
                    and o.visible
                    and o.shape_kind in ("freehand", "sketch")
                    and (o.process_type or self.draw_content_type) == self.draw_content_type
                ):
                    target_sketch = o
                    break

        if target_sketch is not None:
            self._push_undo_snapshot()
            combined = self._transform_object_paths(target_sketch) + [vp]
            xs = [pt[0] for p in combined for pt in p.points]
            ys = [pt[1] for p in combined for pt in p.points]
            min_x, min_y = min(xs), min(ys)
            norm, w_mm, h_mm = self._normalize_vector_paths(combined)
            target_sketch.x_mm = round(min_x, 3)
            target_sketch.y_mm = round(min_y, 3)
            target_sketch.base_w_mm = w_mm
            target_sketch.base_h_mm = h_mm
            target_sketch.scale_x = 1.0
            target_sketch.scale_y = 1.0
            target_sketch.rotation_deg = 0.0
            target_sketch.raw_paths = norm
            target_sketch.shape_kind = "sketch"
            self.selected_id = target_sketch.obj_id
            self.objectsChanged.emit()
            self.selectionChanged.emit(target_sketch)
            self.rebuild_and_validate()
            self.drawingStatusChanged.emit(
                f"已合笔至「{target_sketch.name}」（共 {len(target_sketch.raw_paths)} 笔，本次简化至 {len(vp.points)} 点"
                + (" · 已自动闭合" if vp.closed else "")
                + "）"
            )
            return target_sketch

        obj = self.add_design_paths(
            [vp],
            name=self._next_shape_name("sketch" if self.freehand_merge_strokes else "freehand"),
            reset_transform=False,
            auto_select=True,
            process_type=self.draw_content_type,
            shape_kind="sketch" if self.freehand_merge_strokes else "freehand",
        )
        if obj is not None:
            self._active_sketch_id = obj.obj_id if self.freehand_merge_strokes else None
            self.drawingStatusChanged.emit(
                f"已生成手绘矢量「{obj.name}」（{len(vp.points)} 点"
                + (" · 自动闭合" if vp.closed else "")
                + f"，{PROCESS_SHORT_TAGS.get(self.draw_content_type, '')}）"
            )
        return obj

    def _erase_at_point(self, pt_mm: tuple[float, float]) -> bool:
        """橡皮擦擦除命中该点的矢量笔画（多笔画草图支持逐笔擦除，单路径图形整件移除）。"""
        tol = max(2.2, self._handle_half_mm() * 1.65)
        for idx in range(len(self.objects) - 1, -1, -1):
            obj = self.objects[idx]
            if not obj.visible or obj.kind != "vector" or not obj.raw_paths:
                continue
            bx0, by0, bx1, by1 = obj.bounds_mm()
            if not (bx0 - tol <= pt_mm[0] <= bx1 + tol and by0 - tol <= pt_mm[1] <= by1 + tol):
                continue
            world_paths = self._transform_object_paths(obj)
            hit_sub = -1
            best_d = tol
            for sub_i, wp in enumerate(world_paths):
                d = point_to_polyline_distance_mm(pt_mm, wp.points)
                if d <= best_d:
                    best_d = d
                    hit_sub = sub_i
            if hit_sub < 0:
                continue

            if len(world_paths) <= 1:
                removed_id = obj.obj_id
                self.objects.pop(idx)
                self._cleanup_singleton_groups()
                if self._active_sketch_id == removed_id:
                    self._active_sketch_id = None
                if self.selected_id == removed_id:
                    self.selected_id = self.objects[-1].obj_id if self.objects else None
                    self.selected_group_id = None
            else:
                remain = [wp for i, wp in enumerate(world_paths) if i != hit_sub]
                xs = [pt[0] for p in remain for pt in p.points]
                ys = [pt[1] for p in remain for pt in p.points]
                min_x, min_y = min(xs), min(ys)
                norm, w_mm, h_mm = self._normalize_vector_paths(remain)
                obj.x_mm = round(min_x, 3)
                obj.y_mm = round(min_y, 3)
                obj.base_w_mm = w_mm
                obj.base_h_mm = h_mm
                obj.scale_x = 1.0
                obj.scale_y = 1.0
                obj.rotation_deg = 0.0
                obj.raw_paths = norm

            self.objectsChanged.emit()
            self.selectionChanged.emit(self.selected_object())
            self.rebuild_and_validate()
            return True
        return False

    # ======================== 矢量对象工艺与几何编辑接口 ========================

    def set_selected_process(
        self,
        process_type: str | None,
        *,
        custom_process: bool | None = None,
        power_permille: int | None = None,
        speed_mm_s: float | None = None,
        min_power_permille: int | None = None,
        passes: int | None = None,
        z_step_mm: float | None = None,
        record_undo: bool = True,
    ) -> bool:
        """设置当前选中矢量/手绘对象的加工用途（线条雕刻 / 折痕半切 / 贯穿切割）及可选独立参数覆盖。"""
        sel = self.selected_object()
        if sel is None or sel.kind != "vector":
            return False
        if record_undo:
            self._push_undo_snapshot()
        sel.process_type = process_type
        if custom_process is not None:
            sel.custom_process = bool(custom_process)
        if power_permille is not None:
            sel.power_permille = max(0, min(1000, int(power_permille)))
        if speed_mm_s is not None:
            sel.speed_mm_s = max(0.5, min(100.0, float(speed_mm_s)))
        if min_power_permille is not None:
            sel.min_power_permille = max(0, min(1000, int(min_power_permille)))
        if passes is not None:
            sel.passes = max(1, min(50, int(passes)))
        if z_step_mm is not None:
            sel.z_step_mm = max(0.0, min(10.0, float(z_step_mm)))

        if process_type in ("vector_engrave", "fill_engrave", "score_halfcut", "through_cut"):
            for vp in sel.raw_paths:
                vp.content_type = process_type
        self.objectsChanged.emit()
        self.selectionChanged.emit(sel)
        self.rebuild_and_validate()
        return True

    def set_selected_raster_params(
        self,
        *,
        record_undo: bool = False,
        **kwargs,
    ) -> bool:
        """更新当前选中位图（或校准标尺）对象的独立硬件光栅与加网打印参数。"""
        sel = self.selected_object()
        if sel is None or sel.kind not in ("raster", "preset_raster"):
            return False
        if record_undo:
            self._push_undo_snapshot()
        rp = sel.raster_params
        changed = False
        for key, val in kwargs.items():
            if not hasattr(rp, key):
                continue
            if getattr(rp, key) != val:
                setattr(rp, key, val)
                changed = True
        if changed:
            self.objectsChanged.emit()
        return changed

    def set_selected_corner_radius(self, radius_mm: float) -> bool:
        """实时调整选中矩形/圆角矩形的圆角半径（保持台面外框尺寸与旋转角度）。"""
        sel = self.selected_object()
        if sel is None or sel.kind != "vector" or sel.shape_kind not in ("rect", "round_rect"):
            return False
        uw, uh = sel.unrotated_size_mm()
        r = max(0.0, min(float(radius_mm), 0.5 * min(uw, uh)))
        if abs(r - sel.corner_radius_mm) < 1e-3:
            return False
        self._push_undo_snapshot()
        ctype = sel.process_type or (sel.raw_paths[0].content_type if sel.raw_paths else "vector_engrave")
        vp = make_rect_path((0.0, 0.0), (uw, uh), corner_radius_mm=r, content_type=ctype)
        sel.raw_paths = [vp]
        sel.base_w_mm = uw
        sel.base_h_mm = uh
        sel.scale_x = 1.0
        sel.scale_y = 1.0
        sel.corner_radius_mm = round(r, 2)
        sel.shape_kind = "round_rect" if r >= 0.05 else "rect"
        self.objectsChanged.emit()
        self.selectionChanged.emit(sel)
        self.rebuild_and_validate()
        return True

    def set_selected_closed(self, closed: bool) -> bool:
        """将当前选中手绘/折线对象的路径闭合或断开（方便手绘轮廓直接用于切割）。"""
        sel = self.selected_object()
        if sel is None or sel.kind != "vector" or not sel.raw_paths:
            return False
        self._push_undo_snapshot()
        changed = False
        for vp in sel.raw_paths:
            if len(vp.points) < 3:
                continue
            if closed:
                if math.hypot(vp.points[-1][0] - vp.points[0][0], vp.points[-1][1] - vp.points[0][1]) > 1e-4:
                    vp.points.append(vp.points[0])
                if not vp.closed:
                    vp.closed = True
                    changed = True
            else:
                if vp.closed:
                    if len(vp.points) >= 4 and math.hypot(
                        vp.points[-1][0] - vp.points[0][0], vp.points[-1][1] - vp.points[0][1]
                    ) < 1e-3:
                        vp.points.pop()
                    vp.closed = False
                    changed = True
        if changed:
            self.objectsChanged.emit()
            self.selectionChanged.emit(sel)
            self.rebuild_and_validate()
        return changed

    def split_selected_strokes(self) -> list[CanvasObject]:
        """将包含多条笔画的手绘草图/矢量组拆分为独立可编辑对象。"""
        sel = self.selected_object()
        if sel is None or sel.kind != "vector" or len(sel.raw_paths) <= 1:
            return []
        self._push_undo_snapshot()
        world_paths = self._transform_object_paths(sel)
        idx = next((i for i, o in enumerate(self.objects) if o.obj_id == sel.obj_id), len(self.objects) - 1)
        self.objects.pop(idx)
        if self._active_sketch_id == sel.obj_id:
            self._active_sketch_id = None
        created: list[CanvasObject] = []
        for k, wp in enumerate(world_paths):
            xs = [p[0] for p in wp.points]
            ys = [p[1] for p in wp.points]
            min_x, min_y = min(xs), min(ys)
            norm, w_mm, h_mm = self._normalize_vector_paths([wp])
            child = CanvasObject(
                obj_id=uuid.uuid4().hex[:8],
                name=f"{sel.name}_{k + 1}",
                kind="vector",
                x_mm=round(min_x, 3),
                y_mm=round(min_y, 3),
                base_w_mm=w_mm,
                base_h_mm=h_mm,
                raw_paths=norm,
                group_id=sel.group_id,
                group_name=sel.group_name,
                process_type=sel.process_type,
                custom_process=sel.custom_process,
                power_permille=sel.power_permille,
                speed_mm_s=sel.speed_mm_s,
                min_power_permille=sel.min_power_permille,
                passes=sel.passes,
                z_step_mm=sel.z_step_mm,
                shape_kind="freehand" if sel.shape_kind in ("freehand", "sketch") else sel.shape_kind,
            )
            self.objects.insert(idx + k, child)
            created.append(child)
        if created:
            self.selected_id = created[-1].obj_id
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return created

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
            self._clear_draft_preview()
            if self.tool_mode != "select":
                self.tool_mode = "select"
                self.toolModeChanged.emit("select")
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
            self._clear_draft_preview()
            if self.tool_mode != "select":
                self.tool_mode = "select"
                self.toolModeChanged.emit("select")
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
        path.moveTo(sx - 12, sy)
        path.lineTo(sx + 12, sy)
        path.moveTo(sx, sy - 12)
        path.lineTo(sx, sy + 12)
        path.addEllipse(QPointF(sx, sy), 5.0, 5.0)
        color = QColor("#F97316") if laser_on else QColor("#22C55E")
        pen = QPen(color, 1.8)
        brush = QBrush(color)
        item = self.scene.addPath(path, pen, brush)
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
        *,
        process_type: str | None = None,
        custom_process: bool = False,
        power_permille: int | None = None,
        speed_mm_s: float | None = None,
        min_power_permille: int | None = None,
        passes: int | None = None,
        z_step_mm: float | None = None,
        power_scale: float = 1.0,
        shape_kind: str = "",
        corner_radius_mm: float = 0.0,
        group_id: str | None = None,
        group_name: str = "",
        record_undo: bool = True,
    ) -> CanvasObject | None:
        if not paths:
            return None
        if record_undo:
            self._push_undo_snapshot()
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

        eff_ptype = process_type
        if eff_ptype is None:
            first_ct = norm[0].content_type if norm else "vector_engrave"
            eff_ptype = first_ct if first_ct in ("vector_engrave", "fill_engrave", "score_halfcut", "through_cut") else "vector_engrave"

        if eff_ptype in ("vector_engrave", "fill_engrave", "score_halfcut", "through_cut"):
            for vp in norm:
                vp.content_type = eff_ptype

        obj = CanvasObject(
            obj_id=uuid.uuid4().hex[:8],
            name=str(name or "矢量图稿"),
            kind="vector",
            x_mm=ox,
            y_mm=oy,
            base_w_mm=w_mm,
            base_h_mm=h_mm,
            raw_paths=norm,
            group_id=group_id,
            group_name=str(group_name or ""),
            process_type=eff_ptype,
            custom_process=bool(custom_process),
            power_permille=(None if power_permille is None else max(0, min(1000, int(power_permille)))),
            speed_mm_s=(None if speed_mm_s is None else max(0.5, min(100.0, float(speed_mm_s)))),
            min_power_permille=(None if min_power_permille is None else max(0, min(1000, int(min_power_permille)))),
            passes=(None if passes is None else max(1, min(50, int(passes)))),
            z_step_mm=(None if z_step_mm is None else max(0.0, min(10.0, float(z_step_mm)))),
            power_scale=max(0.1, min(1.0, float(power_scale))),
            shape_kind=str(shape_kind or ""),
            corner_radius_mm=float(corner_radius_mm),
        )
        self.objects.append(obj)
        if auto_select:
            self.selected_id = obj.obj_id
            self.selected_group_id = None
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
        self._push_undo_snapshot()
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
            raster_params=self._make_default_raster_params(),
        )
        self.objects.append(obj)
        if auto_select:
            self.selected_id = obj.obj_id
            self.selected_group_id = None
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
        pass1_rows = int((raster_cfg or {}).get("pass1_rows", 0) or 0)
        xs: list[float] = []
        ys: list[float] = []
        for r_idx, r in enumerate(rows):
            row_ax = self.mt_job.raster_row_axis_for_index(r_idx, scan_axis, pass1_rows)
            (sx, sy), (ex, ey) = r.burn_segment_mm(row_ax)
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
        preset_rp = self._make_default_raster_params()
        if raster_cfg:
            if "full_power_permille" in raster_cfg:
                preset_rp.power_permille = max(60, min(1000, int(raster_cfg["full_power_permille"])))
            elif "max_permille" in raster_cfg:
                preset_rp.power_permille = max(60, min(1000, int(raster_cfg["max_permille"])))
            if "rpm" in raster_cfg:
                preset_rp.speed_mm_s = round(max(10.0, min(100.0, float(raster_cfg["rpm"]) * 40.0 / 60.0)), 1)
            if "overscan_mm" in raster_cfg:
                preset_rp.overscan_mm = float(raster_cfg["overscan_mm"])
            if "scan_axis" in raster_cfg:
                preset_rp.scan_axis = str(raster_cfg["scan_axis"])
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
            raster_params=preset_rp,
        )
        self.objects.append(obj)
        self.selected_id = obj.obj_id
        self.selected_group_id = None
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
        process_type: str | None = None,
        custom_process: bool = False,
        power_permille: int | None = None,
        speed_mm_s: float | None = None,
        min_power_permille: int | None = None,
        passes: int | None = None,
        z_step_mm: float | None = None,
        power_scale: float = 1.0,
        clear_per_path_overrides: bool = False,
        auto_group: bool = False,
        group_id: str | None = None,
        group_name: str | None = None,
        select_group: bool = False,
        record_undo: bool = True,
    ) -> CanvasObject | None:
        """将局部坐标 `[0..eff_w, 0..eff_h]` 的矢量路径与参照位图 `ref_obj` 原位精准对齐添加到画布。

        `replace_ref=True` 时原位替换参照位图；`False` 时保留原图并在其上方叠加为线稿层。
        `auto_group=True`（或传入 `group_id`）时自动将同图生成的多个打印层组合为一个整体，便于整体拖动与分对象调参。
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
                power_permille=(None if clear_per_path_overrides else vp.power_permille),
                speed_mm_s=(None if clear_per_path_overrides else vp.speed_mm_s),
                min_power_permille=vp.min_power_permille,
                is_raster=False,
                meta=dict(vp.meta),
            )
            for vp in local_paths
            if len(vp.points) >= 2
        ]
        if not shifted:
            return None

        if record_undo:
            self._push_undo_snapshot()

        eff_gid = group_id
        eff_gname = str(group_name or "").strip()
        if not replace_ref and auto_group:
            if ref_obj.group_id:
                eff_gid = ref_obj.group_id
                eff_gname = eff_gname or ref_obj.group_name or self._clean_group_base_name(ref_obj.name)
            else:
                eff_gid = eff_gid or uuid.uuid4().hex[:8]
                eff_gname = eff_gname or self._clean_group_base_name(ref_obj.name)
                ref_obj.group_id = eff_gid
                ref_obj.group_name = eff_gname
        elif eff_gid and not eff_gname:
            eff_gname = self._clean_group_base_name(ref_obj.name)

        if replace_ref:
            self.objects = [o for o in self.objects if o.obj_id != ref_obj.obj_id]
        created = self.add_design_paths(
            shifted,
            name=name,
            reset_transform=False,
            auto_select=True,
            process_type=process_type,
            custom_process=custom_process,
            power_permille=power_permille,
            speed_mm_s=speed_mm_s,
            min_power_permille=min_power_permille,
            passes=passes,
            z_step_mm=z_step_mm,
            power_scale=power_scale,
            group_id=eff_gid,
            group_name=eff_gname,
            record_undo=False,
        )
        if created is not None and eff_gid and select_group and len(self.get_group_members(eff_gid)) >= 2:
            self.selected_group_id = eff_gid
            self.selectionChanged.emit(created)
            self.rebuild_and_validate()
        return created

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

    def select_object(self, obj_id: str | None, *, focus_group: bool = False) -> CanvasObject | None:
        self.selected_id = obj_id
        sel = self.selected_object()
        if focus_group and sel is not None and self.is_grouped(sel):
            self.selected_group_id = sel.group_id
        else:
            self.selected_group_id = None
        if self.crop_mode and (sel is None or sel.kind != "raster"):
            self.crop_mode = False
        self.selectionChanged.emit(sel)
        self.rebuild_and_validate()
        return sel

    def remove_selected_group(self) -> bool:
        """删除当前选中组合（若未分组则删除当前单个对象）。"""
        gid = self.get_active_group_id()
        if not gid:
            return self.remove_selected_object()
        members = self.get_group_members(gid)
        if not members:
            return False
        self._push_undo_snapshot()
        rem_ids = {m.obj_id for m in members}
        if self._active_sketch_id in rem_ids:
            self._active_sketch_id = None
        self.objects = [o for o in self.objects if o.obj_id not in rem_ids]
        self.selected_group_id = None
        self.selected_id = self.objects[-1].obj_id if self.objects else None
        self.crop_mode = False
        self._cleanup_singleton_groups()
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return True

    def remove_selected_object(self) -> bool:
        if self.selected_group_id and len(self.get_group_members(self.selected_group_id)) >= 2:
            return self.remove_selected_group()
        sel = self.selected_object()
        if sel is None:
            return False
        self._push_undo_snapshot()
        if self._active_sketch_id == sel.obj_id:
            self._active_sketch_id = None
        self.objects = [o for o in self.objects if o.obj_id != sel.obj_id]
        self._cleanup_singleton_groups()
        self.selected_id = self.objects[-1].obj_id if self.objects else None
        self.selected_group_id = None
        self.crop_mode = False
        self.objectsChanged.emit()
        self.selectionChanged.emit(self.selected_object())
        self.rebuild_and_validate()
        return True

    def clear_all_objects(self) -> None:
        if self.objects:
            self._push_undo_snapshot()
        self._clear_draft_preview()
        self.objects.clear()
        self.selected_id = None
        self.selected_group_id = None
        self._active_sketch_id = None
        self.crop_mode = False
        self.objectsChanged.emit()
        self.selectionChanged.emit(None)
        self.rebuild_and_validate()

    def duplicate_selected_object(self, *, whole_group: bool = True) -> CanvasObject | None:
        sel = self.selected_object()
        if sel is None or sel.kind == "preset_raster":
            return None
        members = self.get_active_transform_members(sel) if whole_group else [sel]
        if len(members) >= 2:
            self._push_undo_snapshot()
            new_gid = uuid.uuid4().hex[:8]
            base_gname = members[0].group_name or self._clean_group_base_name(members[0].name)
            new_gname = f"{base_gname}_副本"
            gb = self.group_bounds_mm(members[0].group_id or "")
            dx = 10.0 if (gb is None or gb[2] + 10.0 <= self.mt_job.WORK_X_MAX_MM) else max(0.0, self.mt_job.WORK_X_MAX_MM - gb[2])
            dy = 10.0 if (gb is None or gb[3] + 10.0 <= self.mt_job.WORK_Y_MAX_MM) else max(0.0, self.mt_job.WORK_Y_MAX_MM - gb[3])
            dups: list[CanvasObject] = []
            for m in members:
                d = m.clone(new_id=uuid.uuid4().hex[:8], copy_image=True)
                d.group_id = new_gid
                d.group_name = new_gname
                d.x_mm = round(d.x_mm + dx, 2)
                d.y_mm = round(d.y_mm + dy, 2)
                self.objects.append(d)
                dups.append(d)
            self.selected_id = dups[0].obj_id
            self.selected_group_id = new_gid
            self.objectsChanged.emit()
            self.selectionChanged.emit(dups[0])
            self.rebuild_and_validate()
            return dups[0]

        self._push_undo_snapshot()
        dup = sel.clone(new_id=uuid.uuid4().hex[:8], copy_image=True)
        dup.group_id = None
        dup.group_name = ""
        dup.name = f"{sel.name}_副本"
        dup.x_mm = round(min(self.mt_job.WORK_X_MAX_MM - 5.0, sel.x_mm + 10.0), 2)
        dup.y_mm = round(min(self.mt_job.WORK_Y_MAX_MM - 5.0, sel.y_mm + 10.0), 2)
        self.objects.append(dup)
        self.selected_id = dup.obj_id
        self.selected_group_id = None
        self.objectsChanged.emit()
        self.selectionChanged.emit(dup)
        self.rebuild_and_validate()
        return dup

    def move_selected_order(self, delta: int) -> bool:
        if self.selected_group_id and len(self.get_group_members(self.selected_group_id)) >= 2:
            gid = self.selected_group_id
            idxs = [i for i, o in enumerate(self.objects) if o.group_id == gid]
            if not idxs:
                return False
            first, last = idxs[0], idxs[-1]
            block = [o for o in self.objects if o.group_id == gid]
            rest = [o for o in self.objects if o.group_id != gid]
            if delta < 0:
                if first == 0:
                    return False
                new_pos = max(0, first - 1)
            else:
                if last >= len(self.objects) - 1:
                    return False
                new_pos = min(len(rest), first + 1)
            self._push_undo_snapshot()
            self.objects = rest[:new_pos] + block + rest[new_pos:]
            self.objectsChanged.emit()
            self.rebuild_and_validate()
            return True

        sel = self.selected_object()
        if sel is None:
            return False
        idx = next((i for i, o in enumerate(self.objects) if o.obj_id == sel.obj_id), -1)
        nxt = idx + int(delta)
        if idx < 0 or nxt < 0 or nxt >= len(self.objects):
            return False
        self._push_undo_snapshot()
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
        members = self.get_active_transform_members(sel)
        if len(members) >= 2:
            b_list = [m.bounds_mm() for m in members]
            gx0 = min(b[0] for b in b_list)
            gy0 = min(b[1] for b in b_list)
            gx1 = max(b[2] for b in b_list)
            gy1 = max(b[3] for b in b_list)
            gw = max(1.0, gx1 - gx0)
            gh = max(1.0, gy1 - gy0)

            if lock_aspect is not None:
                for m in members:
                    m.lock_aspect = bool(lock_aspect)

            if x_mm is not None:
                dx = float(x_mm) - gx0
                for m in members:
                    m.x_mm = round(m.x_mm + dx, 2)
                gx0 += dx
                gx1 += dx
            if y_mm is not None:
                dy = float(y_mm) - gy0
                for m in members:
                    m.y_mm = round(m.y_mm + dy, 2)
                gy0 += dy
                gy1 += dy

            if width_mm is not None or height_mm is not None:
                rx = max(0.05, float(width_mm) / gw) if width_mm is not None else 1.0
                ry = max(0.05, float(height_mm) / gh) if height_mm is not None else 1.0
                if width_mm is not None and height_mm is None and sel.lock_aspect:
                    ry = rx
                elif height_mm is not None and width_mm is None and sel.lock_aspect:
                    rx = ry
                for m in members:
                    if m.kind == "preset_raster":
                        continue
                    m.x_mm = round(gx0 + (m.x_mm - gx0) * rx, 2)
                    m.y_mm = round(gy0 + (m.y_mm - gy0) * ry, 2)
                    m.scale_x = max(0.05, min(20.0, m.scale_x * rx))
                    m.scale_y = max(0.05, min(20.0, m.scale_y * ry))

            if rotation_deg is not None:
                d_deg = float(rotation_deg) - float(sel.rotation_deg)
                if abs(d_deg) > 1e-4:
                    b2 = [m.bounds_mm() for m in members]
                    gcx = 0.5 * (min(b[0] for b in b2) + max(b[2] for b in b2))
                    gcy = 0.5 * (min(b[1] for b in b2) + max(b[3] for b in b2))
                    rad = math.radians(d_deg)
                    co, si = math.cos(rad), math.sin(rad)
                    for m in members:
                        if m.kind == "preset_raster":
                            continue
                        mx0, my0, mx1, my1 = m.bounds_mm()
                        mcx, mcy = 0.5 * (mx0 + mx1), 0.5 * (my0 + my1)
                        ddx, ddy = mcx - gcx, mcy - gcy
                        ncx = gcx + ddx * co - ddy * si
                        ncy = gcy + ddx * si + ddy * co
                        ang = ((m.rotation_deg + d_deg + 180.0) % 360.0) - 180.0
                        m.rotation_deg = round(ang, 2)
                        nw, nh = m.effective_size_mm()
                        m.x_mm = round(ncx - 0.5 * nw, 2)
                        m.y_mm = round(ncy - 0.5 * nh, 2)
            self.rebuild_and_validate()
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
        """兼容接口：修改当前选中对象（或所属组合）的平移、等比缩放与旋转。"""
        sel = self.selected_object()
        if sel is None:
            return
        members = self.get_active_transform_members(sel)
        if len(members) >= 2:
            b_list = [m.bounds_mm() for m in members]
            gx0 = min(b[0] for b in b_list)
            gy0 = min(b[1] for b in b_list)
            gw = max(1.0, max(b[2] for b in b_list) - gx0)
            ratio = max(0.05, min(20.0, float(scale_factor))) / max(1e-6, sel.scale_x)
            self.set_selected_geometry(
                x_mm=float(offset_x),
                y_mm=float(offset_y),
                width_mm=gw * ratio,
                rotation_deg=float(rotation_deg),
            )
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
        *,
        use_object_params: bool = False,
    ) -> tuple[list, dict]:
        """按画布全部可见位图对象（支持分对象独立光栅参数、多图合成、裁剪、缩放、旋转）或预设标尺实时切片生成原生 RasterRow。"""
        preset_objs = [o for o in self.objects if o.visible and o.kind == "preset_raster" and o.preset_rows]
        if preset_objs:
            pobj = preset_objs[-1]
            shifted = self._get_shifted_preset_rows(pobj)
            cfg = dict(pobj.preset_cfg)
            eff_spd = pobj.raster_params.speed_mm_s if use_object_params else speed_mm_s
            eff_pwr = pobj.raster_params.power_permille if use_object_params else power_permille
            eff_over = pobj.raster_params.overscan_mm if use_object_params else overscan_mm
            eff_pwr = max(60, min(1000, int(eff_pwr)))
            rpm = max(15, min(220, int(round(float(eff_spd) * 60.0 / 40.0))))
            cfg["rpm"] = rpm
            cfg["max_permille"] = eff_pwr
            cfg["overscan_mm"] = round(max(1.0, min(15.0, float(eff_over))), 2)
            cfg["backlash_mm"] = 0.0
            return shifted, cfg

        raster_items = []
        for o in self.objects:
            if not o.visible or o.kind != "raster" or o.raw_image is None:
                continue
            eff_w, eff_h = o.effective_size_mm()
            item: dict = {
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
            if use_object_params:
                rp = o.raster_params.clone()
                rp.power_permille = max(1, min(1000, int(rp.power_permille)))
                item["params"] = rp
            raster_items.append(item)
        if not raster_items:
            return [], {}
        if use_object_params:
            return slice_multi_param_raster_items(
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
                    content_type=(obj.process_type or vp.content_type),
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

    def get_vector_object_paths(self) -> list[tuple[CanvasObject, list[VectorPath]]]:
        """按对象返回变换后的矢量路径组，保留每个图形/手绘对象的独立雕刻或切割工艺配置。"""
        out: list[tuple[CanvasObject, list[VectorPath]]] = []
        for obj in self.objects:
            if obj.visible and obj.raw_paths:
                t_paths = self._transform_object_paths(obj)
                if t_paths:
                    out.append((obj, t_paths))
        return out

    # ======================== 绘制与实时越界围栏校验 ========================

    def _pil_to_pixmap(self, img: Image.Image) -> QPixmap:
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        pm = QPixmap()
        pm.loadFromData(buf.getvalue())
        return pm

    def _draw_selection_handles(self, obj: CanvasObject) -> None:
        hs = self._handle_half_mm() * SCENE_SCALE

        if self.crop_mode and obj.kind == "raster":
            x0, y0, x1, y1 = obj.bounds_mm()
            w_mm = x1 - x0
            h_mm = y1 - y0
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

        members = self.get_active_transform_members(obj)
        is_grp = len(members) >= 2
        if is_grp:
            b_list = [m.bounds_mm() for m in members]
            x0 = min(b[0] for b in b_list)
            y0 = min(b[1] for b in b_list)
            x1 = max(b[2] for b in b_list)
            y1 = max(b[3] for b in b_list)
            w_mm = x1 - x0
            h_mm = y1 - y0

            # 组合整体紫青色联合高亮框 + 8 个组合缩放手柄
            grp_r = self.scene.addRect(
                x0 * SCENE_SCALE, y0 * SCENE_SCALE, w_mm * SCENE_SCALE, h_mm * SCENE_SCALE,
                QPen(QColor("#a78bfa"), 2.1, Qt.DashLine),
            )
            grp_r.setZValue(22)
            self.overlay_items.append(grp_r)

            # 若当前聚焦到组合内某个子层调参，给该子层补画高对比度橙金虚线框（浅色/深色底图均清晰可见）
            if self.selected_group_id is None:
                sx0, sy0, sx1, sy1 = obj.bounds_mm()
                sub_bg = self.scene.addRect(
                    sx0 * SCENE_SCALE, sy0 * SCENE_SCALE, (sx1 - sx0) * SCENE_SCALE, (sy1 - sy0) * SCENE_SCALE,
                    QPen(QColor("#78350f"), 2.2),
                )
                sub_bg.setZValue(21.4)
                self.overlay_items.append(sub_bg)
                sub_r = self.scene.addRect(
                    sx0 * SCENE_SCALE, sy0 * SCENE_SCALE, (sx1 - sx0) * SCENE_SCALE, (sy1 - sy0) * SCENE_SCALE,
                    QPen(QColor("#fbbf24"), 1.6, Qt.DashLine),
                )
                sub_r.setZValue(21.6)
                self.overlay_items.append(sub_r)

            for hx, hy in self._object_handle_points(x0, y0, x1, y1).values():
                hi = self.scene.addRect(
                    hx * SCENE_SCALE - hs, hy * SCENE_SCALE - hs, 2 * hs, 2 * hs,
                    QPen(QColor("#7c3aed"), 1.5), QBrush(QColor("#f5f3ff")),
                )
                hi.setZValue(23)
                self.overlay_items.append(hi)
            return

        x0, y0, x1, y1 = obj.bounds_mm()
        w_mm = x1 - x0
        h_mm = y1 - y0
        # 常规单对象选中青色高亮框 + 8 个缩放手柄（预设标尺仅高亮框不显示缩放手柄）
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
                p1_rows = int(obj.preset_cfg.get("pass1_rows", 0) or 0)
                fwd_qp = QPainterPath()
                rev_qp = QPainterPath()
                for r_idx, r in enumerate(rows):
                    row_ax = self.mt_job.raster_row_axis_for_index(r_idx, p_axis, p1_rows)
                    (sx, sy), (ex, ey) = r.burn_segment_mm(row_ax)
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
                is_sel_obj = sel is not None and obj.obj_id == sel.obj_id
                for vp in self._transform_object_paths(obj):
                    if len(vp.points) < 2:
                        continue
                    qp = QPainterPath()
                    qp.moveTo(vp.points[0][0] * SCENE_SCALE, vp.points[0][1] * SCENE_SCALE)
                    for px, py in vp.points[1:]:
                        qp.lineTo(px * SCENE_SCALE, py * SCENE_SCALE)
                    eff_ctype = obj.process_type or vp.content_type
                    stroke_w = 2.2 if (eff_ctype == "through_cut" or is_sel_obj) else 1.7
                    pen = QPen(color_map.get(eff_ctype, QColor("#38bdf8")), stroke_w)
                    pen.setCapStyle(Qt.RoundCap)
                    pen.setJoinStyle(Qt.RoundJoin)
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

        # 绘制选中对象（或所属组合整体）控制手柄（围栏编辑模式下隐藏对象手柄以免干扰）
        if sel is not None and sel.visible and not self.fence_edit_mode:
            self._draw_selection_handles(sel)
            ab = self.active_selection_bounds_mm() or sel.bounds_mm()
            bx0, by0, bx1, by1 = ab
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

    # ======================== 滚轮、触控手势、键盘、绘图与选择交互 ========================

    @staticmethod
    def _extract_touch_positions(event) -> list[QPointF]:
        """兼容提取多点触控屏幕坐标（viewport 坐标系，兼容真实触屏与离屏合成事件）。"""
        pts = []
        if hasattr(event, "points"):
            for tp in event.points():
                pos = tp.position()
                if pos.isNull() and hasattr(tp, "scenePosition") and not tp.scenePosition().isNull():
                    pos = tp.scenePosition()
                pts.append(pos)
        elif hasattr(event, "touchPoints"):
            for tp in event.touchPoints():
                pts.append(tp.pos())
        return pts

    def viewportEvent(self, event) -> bool:
        etype = event.type()
        if etype in (QEvent.TouchBegin, QEvent.TouchUpdate, QEvent.TouchEnd, QEvent.TouchCancel):
            pts = self._extract_touch_positions(event)
            if etype in (QEvent.TouchEnd, QEvent.TouchCancel):
                if self._touch_two_finger:
                    self._touch_two_finger = False
                    self._touch_last_center = None
                    self._touch_last_dist = 0.0
                    event.accept()
                    return True
                return super().viewportEvent(event)

            if len(pts) >= 2:
                p0, p1 = pts[0], pts[1]
                center = QPointF(0.5 * (p0.x() + p1.x()), 0.5 * (p0.y() + p1.y()))
                dist = math.hypot(p1.x() - p0.x(), p1.y() - p0.y())
                if not self._touch_two_finger:
                    # 第二根手指落下时立即取消可能误触的短笔迹/草稿，平滑转入双指缩放与平移
                    self._touch_two_finger = True
                    if self._drawing_active and len(self._draft_points_mm) < 12:
                        self._clear_draft_preview()
                    self._drag_mode = ""
                    self._panning = False
                    self._touch_last_center = center
                    self._touch_last_dist = dist
                else:
                    if self._touch_last_center is not None:
                        dx = center.x() - self._touch_last_center.x()
                        dy = center.y() - self._touch_last_center.y()
                        hb = self.horizontalScrollBar()
                        vb = self.verticalScrollBar()
                        hb.setValue(int(round(hb.value() - dx)))
                        vb.setValue(int(round(vb.value() - dy)))
                    if self._touch_last_dist > 14.0 and dist > 14.0:
                        factor = max(0.85, min(1.18, dist / self._touch_last_dist))
                        if abs(factor - 1.0) > 0.005:
                            self.zoom_by(factor)
                    self._touch_last_center = center
                    self._touch_last_dist = dist
                event.accept()
                return True

            if self._touch_two_finger:
                # 双指手势尚未完全抬起前吞掉残留单指事件，避免抬指瞬间误画笔画
                event.accept()
                return True
        return super().viewportEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.Undo):
            if self.undo():
                event.accept()
                return
        elif event.matches(QKeySequence.Redo) or (
            event.key() == Qt.Key_Y and bool(event.modifiers() & Qt.ControlModifier)
        ):
            if self.redo():
                event.accept()
                return
        elif event.key() == Qt.Key_Escape:
            if self._drawing_active or self._draft_points_mm:
                self._clear_draft_preview()
                self.drawingStatusChanged.emit("已取消当前绘制草稿")
                event.accept()
                return
            if self.tool_mode != "select":
                self.set_tool_mode("select")
                event.accept()
                return
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if self.tool_mode == "polyline" and len(self._draft_points_mm) >= 2:
                self.finish_polyline(close_path=False)
                event.accept()
                return
        elif event.key() == Qt.Key_G and bool(event.modifiers() & Qt.ControlModifier) and bool(event.modifiers() & Qt.ShiftModifier):
            if self.ungroup_objects():
                self.drawingStatusChanged.emit("已解散当前组合（各子对象已恢复独立移动）")
                event.accept()
                return
        elif event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            if self.tool_mode == "select" and self.selected_object() is not None:
                self.remove_selected_object()
                event.accept()
                return
        super().keyPressEvent(event)

    def wheelEvent(self, event) -> None:
        factor = 1.15 if event.angleDelta().y() > 0 else (1.0 / 1.15)
        self.zoom_by(factor)
        event.accept()

    def _hit_test_handles(self, pt_mm: tuple[float, float], x0: float, y0: float, x1: float, y1: float) -> str | None:
        # 略放宽容差以兼顾平板手指/触控笔抓取
        tol = self._handle_half_mm() * 1.6
        for name, (hx, hy) in self._object_handle_points(x0, y0, x1, y1).items():
            if abs(pt_mm[0] - hx) <= tol and abs(pt_mm[1] - hy) <= tol:
                return name
        return None

    def _hit_test_object(self, pt_mm: tuple[float, float]) -> CanvasObject | None:
        # 阶段 1：优先检测矢量路径线段精确命中（避免大外框矩形挡住内部小圆孔或手绘签名）
        line_tol = max(1.8, self._handle_half_mm() * 1.35)
        for obj in reversed(self.objects):
            if not obj.visible or obj.kind != "vector" or not obj.raw_paths:
                continue
            x0, y0, x1, y1 = obj.bounds_mm()
            if not (x0 - line_tol <= pt_mm[0] <= x1 + line_tol and y0 - line_tol <= pt_mm[1] <= y1 + line_tol):
                continue
            for wp in self._transform_object_paths(obj):
                if point_to_polyline_distance_mm(pt_mm, wp.points) <= line_tol:
                    return obj

        # 阶段 2：位图/标尺按从上到下外接框命中；闭合矢量按包含关系且优先最小面积对象
        vec_candidates: list[tuple[float, CanvasObject]] = []
        for obj in reversed(self.objects):
            if not obj.visible:
                continue
            x0, y0, x1, y1 = obj.bounds_mm()
            if obj.kind != "vector":
                if x0 <= pt_mm[0] <= x1 and y0 <= pt_mm[1] <= y1:
                    return obj
            elif x0 <= pt_mm[0] <= x1 and y0 <= pt_mm[1] <= y1:
                vec_candidates.append(((x1 - x0) * (y1 - y0), obj))
        if vec_candidates:
            vec_candidates.sort(key=lambda pair: pair[0])
            return vec_candidates[0][1]
        return None

    def _hit_test_fence_vertex(self, pt_mm: tuple[float, float]) -> int:
        if not self.region_polygon:
            return -1
        tol = self._handle_half_mm() * 1.6
        for idx, (px, py) in enumerate(self.region_polygon):
            if abs(pt_mm[0] - px) <= tol and abs(pt_mm[1] - py) <= tol:
                return idx
        return -1

    def _event_mm(self, event) -> tuple[float, float]:
        sp = self.mapToScene(event.position().toPoint())
        return (sp.x() / SCENE_SCALE, sp.y() / SCENE_SCALE)

    def _format_drag_label(self, tool: str, p0: tuple[float, float], p1: tuple[float, float], constrain: bool) -> str:
        if tool == "line":
            end = constrain_line_endpoint(p0, p1) if constrain else p1
            dx, dy = end[0] - p0[0], end[1] - p0[1]
            ang = math.degrees(math.atan2(dy, dx))
            return f"L {math.hypot(dx, dy):.1f} mm · {ang:.0f}°"
        q0, q1 = constrain_square_box(p0, p1) if constrain else (p0, p1)
        w = abs(q1[0] - q0[0])
        h = abs(q1[1] - q0[1])
        return f"{w:.1f} × {h:.1f} mm"

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.tool_mode == "polyline" and len(self._draft_points_mm) >= 2:
            self.finish_polyline(close_path=False)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event) -> None:
        if self._touch_two_finger:
            event.accept()
            return

        # 1. 右键：多边形绘制中右键结束折线；其余状态按住自由平移缩放后的整个画布视口
        if event.button() == Qt.RightButton:
            if self.tool_mode == "polyline" and len(self._draft_points_mm) >= 2:
                self.finish_polyline(close_path=False)
                event.accept()
                return
            self._panning = True
            self._pan_button = Qt.RightButton
            self._pan_last_pos = event.position().toPoint()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return

        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return

        # 2. 平板抓手平移模式：左键/单指直接平移视口
        if self.tool_mode == "pan":
            self._panning = True
            self._pan_button = Qt.LeftButton
            self._pan_last_pos = event.position().toPoint()
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return

        pt_mm = self._event_mm(event)

        # 3. 绘图工具（直线 / 矩形 / 圆角矩形 / 椭圆 / 三角形 / 正多边形 / 星形）
        if self.tool_mode in DRAG_SHAPE_TOOLS:
            self._clear_draft_preview()
            self._draft_start_mm = pt_mm
            self._draft_curr_mm = pt_mm
            self._drawing_active = True
            event.accept()
            return

        # 4. 逐点折线 / 多边形绘制模式
        if self.tool_mode == "polyline":
            if len(self._draft_points_mm) >= 3:
                close_tol = max(2.5, self._handle_half_mm() * 1.8)
                p_first = self._draft_points_mm[0]
                if math.hypot(pt_mm[0] - p_first[0], pt_mm[1] - p_first[1]) <= close_tol:
                    self.finish_polyline(close_path=True)
                    event.accept()
                    return
            self._draft_points_mm.append(pt_mm)
            self._drawing_active = True
            if len(self._draft_points_mm) >= 2:
                self._render_draft_preview(
                    self._draft_points_mm,
                    label_text=f"{len(self._draft_points_mm)} 顶点（点击起点闭合 · 双击/完成按钮结束）",
                    label_anchor_mm=pt_mm,
                )
            else:
                self.drawingStatusChanged.emit("折线/多边形：继续点击添加顶点，靠近起点点击闭合，双击或点「完成折线」结束")
            event.accept()
            return

        # 5. 手绘画笔模式
        if self.tool_mode == "freehand":
            self._clear_draft_preview()
            self._draft_points_mm = [pt_mm]
            self._drawing_active = True
            event.accept()
            return

        # 6. 矢量橡皮擦模式（点击或按住划过擦除矢量笔画）
        if self.tool_mode == "eraser":
            self._erasing_active = True
            self._erase_mutated = False
            self._erase_undo_snapshot = self._capture_snapshot()
            if self._erase_at_point(pt_mm):
                self._erase_mutated = True
            event.accept()
            return

        # 7. 打印板围栏可视化编辑模式：左键拖顶点或整体移围栏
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

        # 8. 位图裁剪模式：左键拖裁剪边/角手柄
        sel = self.selected_object()
        if self.crop_mode and sel is not None and sel.kind == "raster":
            x0, y0, x1, y1 = sel.bounds_mm()
            h = self._hit_test_handles(pt_mm, x0, y0, x1, y1)
            if h is not None:
                self._pending_drag_undo = self._capture_snapshot()
                self._drag_mutated = False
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

        # 9. 常规选择模式：优先检测当前选中对象（或所属组合整体）的 8 个缩放手柄
        if sel is not None and sel.visible and sel.kind != "preset_raster":
            members = self.get_active_transform_members(sel)
            ab = self.active_selection_bounds_mm() or sel.bounds_mm()
            x0, y0, x1, y1 = ab
            h = self._hit_test_handles(pt_mm, x0, y0, x1, y1)
            if h is not None:
                self._pending_drag_undo = self._capture_snapshot()
                self._drag_mutated = False
                self._drag_mode = f"resize:{h}"
                self._drag_start_mm = pt_mm
                self._drag_last_mm = pt_mm
                self._drag_init_state = {
                    "x": x0,
                    "y": y0,
                    "sx": sel.scale_x,
                    "sy": sel.scale_y,
                    "bounds": (x0, y0, x1, y1),
                    "members": [
                        (m.obj_id, m.x_mm, m.y_mm, m.scale_x, m.scale_y)
                        for m in members
                    ],
                }
                self.setCursor(Qt.SizeFDiagCursor)
                event.accept()
                return

        # 10. 左键点中任意图片/图形对象 -> 选中（同组自动联动）并立即开始拖动位置
        hit = self._hit_test_object(pt_mm)
        if hit is not None:
            if self.is_grouped(hit):
                # 若尚未选中该组任一成员，点选画布默认聚焦该组合整体；若已在调某子层参数则保持子层焦点但仍整组移动
                cur_sel = self.selected_object()
                if cur_sel is None or cur_sel.group_id != hit.group_id:
                    self.selected_id = hit.obj_id
                    self.selected_group_id = hit.group_id
                    self.selectionChanged.emit(hit)
                    self.rebuild_and_validate()
                drag_members = self.get_active_transform_members(hit)
            else:
                if hit.obj_id != self.selected_id or self.selected_group_id is not None:
                    self.selected_id = hit.obj_id
                    self.selected_group_id = None
                    self.selectionChanged.emit(hit)
                    self.rebuild_and_validate()
                drag_members = [hit]
            self._pending_drag_undo = self._capture_snapshot()
            self._drag_mutated = False
            self._drag_mode = "move"
            self._drag_start_mm = pt_mm
            self._drag_last_mm = pt_mm
            self._drag_init_state = {
                "member_ids": [m.obj_id for m in drag_members],
            }
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return

        # 点击空白处
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._touch_two_finger:
            event.accept()
            return

        # 1. 画布视口漫游（右键或平板抓手模式）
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

        pt_mm = self._event_mm(event)

        # 2. 拖拽绘制基础图形实时预览
        if self._drawing_active and self.tool_mode in DRAG_SHAPE_TOOLS and self._draft_start_mm is not None:
            self._draft_curr_mm = pt_mm
            constrain = bool(event.modifiers() & Qt.ShiftModifier)
            vp = self._build_drag_shape_path(self.tool_mode, self._draft_start_mm, pt_mm, constrain=constrain)
            if vp is not None:
                lbl = self._format_drag_label(self.tool_mode, self._draft_start_mm, pt_mm, constrain)
                self._render_draft_preview(vp.points, closed=vp.closed, label_text=lbl, label_anchor_mm=pt_mm)
            event.accept()
            return

        # 3. 折线/多边形橡皮筋跟随预览
        if self._drawing_active and self.tool_mode == "polyline" and self._draft_points_mm:
            preview_pts = self._draft_points_mm + [pt_mm]
            seg_len = math.hypot(pt_mm[0] - self._draft_points_mm[-1][0], pt_mm[1] - self._draft_points_mm[-1][1])
            self._render_draft_preview(
                preview_pts,
                label_text=f"{len(self._draft_points_mm)} 顶点 · 当前段 {seg_len:.1f} mm",
                label_anchor_mm=pt_mm,
            )
            event.accept()
            return

        # 4. 手绘画笔高频采样实时预览
        if self._drawing_active and self.tool_mode == "freehand" and self._draft_points_mm:
            last_pt = self._draft_points_mm[-1]
            if math.hypot(pt_mm[0] - last_pt[0], pt_mm[1] - last_pt[1]) >= 0.25:
                self._draft_points_mm.append(pt_mm)
                close_hint = ""
                if (
                    self.freehand_auto_close_mm > 0.0
                    and len(self._draft_points_mm) >= 6
                    and math.hypot(pt_mm[0] - self._draft_points_mm[0][0], pt_mm[1] - self._draft_points_mm[0][1])
                    <= self.freehand_auto_close_mm
                ):
                    close_hint = " · 松手闭合"
                self._render_draft_preview(
                    self._draft_points_mm,
                    label_text=f"手绘 {len(self._draft_points_mm)} 点{close_hint}",
                    label_anchor_mm=pt_mm,
                )
            event.accept()
            return

        # 5. 橡皮擦按住滑过擦除
        if self._erasing_active and self.tool_mode == "eraser":
            if self._erase_at_point(pt_mm):
                self._erase_mutated = True
            event.accept()
            return

        if not self._drag_mode:
            super().mouseMoveEvent(event)
            return

        # 6. 围栏顶点/整体拖动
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

        # 7. 左键移动选中图片/图稿（若属于组合则整组所有成员同步平移，保持像素级对齐）
        if self._drag_mode == "move":
            dx = pt_mm[0] - self._drag_last_mm[0]
            dy = pt_mm[1] - self._drag_last_mm[1]
            self._drag_last_mm = pt_mm
            if abs(dx) > 1e-4 or abs(dy) > 1e-4:
                self._drag_mutated = True
            m_ids = self._drag_init_state.get("member_ids")
            if m_ids:
                for oid in m_ids:
                    m = self.get_object(oid)
                    if m is not None:
                        m.x_mm = round(m.x_mm + dx, 2)
                        m.y_mm = round(m.y_mm + dy, 2)
            else:
                sel.x_mm = round(sel.x_mm + dx, 2)
                sel.y_mm = round(sel.y_mm + dy, 2)
            self.rebuild_and_validate()
            event.accept()
            return

        # 8. 左键裁剪位图边/角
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
            self._drag_mutated = True
            self.set_selected_crop(l, t, r, b)
            event.accept()
            return

        # 9. 左键拖手柄缩放对象或组合整体（四角支持锁比例或按住 Shift 自由拉伸，四边单向自由缩放）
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

            self._drag_mutated = True
            init_members = self._drag_init_state.get("members") or []
            if len(init_members) >= 2:
                for oid, mx0, my0, msx, msy in init_members:
                    m = self.get_object(oid)
                    if m is None or m.kind == "preset_raster":
                        continue
                    m.scale_x = max(0.05, min(20.0, msx * rx))
                    m.scale_y = max(0.05, min(20.0, msy * ry))
                    m.x_mm = round(nx0 + (mx0 - bx0) * rx, 2)
                    m.y_mm = round(ny0 + (my0 - by0) * ry, 2)
            else:
                sel.scale_x = max(0.05, min(20.0, init_sx * rx))
                sel.scale_y = max(0.05, min(20.0, init_sy * ry))
                sel.x_mm = round(nx0, 2)
                sel.y_mm = round(ny0, 2)
            self.rebuild_and_validate()
            event.accept()
            return

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._panning and event.button() == self._pan_button:
            self._panning = False
            self._pan_button = Qt.NoButton
            self._pan_last_pos = None
            self._update_cursor_for_tool()
            event.accept()
            return

        if event.button() == Qt.LeftButton and self._drawing_active and self.tool_mode in DRAG_SHAPE_TOOLS:
            start_pt = self._draft_start_mm
            end_pt = self._event_mm(event)
            constrain = bool(event.modifiers() & Qt.ShiftModifier)
            tool = self.tool_mode
            self._clear_draft_preview()
            if start_pt is not None:
                vp = self._build_drag_shape_path(tool, start_pt, end_pt, constrain=constrain)
                if vp is not None:
                    cr = self.draw_corner_radius_mm if tool == "round_rect" else 0.0
                    obj = self.add_design_paths(
                        [vp],
                        name=self._next_shape_name(tool),
                        reset_transform=False,
                        auto_select=True,
                        process_type=self.draw_content_type,
                        shape_kind=tool,
                        corner_radius_mm=cr,
                    )
                    if obj is not None:
                        ew, eh = obj.effective_size_mm()
                        self.drawingStatusChanged.emit(
                            f"已绘制「{obj.name}」({ew:.1f}×{eh:.1f} mm · {PROCESS_SHORT_TAGS.get(self.draw_content_type, '')})"
                        )
            event.accept()
            return

        if event.button() == Qt.LeftButton and self._drawing_active and self.tool_mode == "freehand":
            end_pt = self._event_mm(event)
            pts = list(self._draft_points_mm)
            if not pts or math.hypot(end_pt[0] - pts[-1][0], end_pt[1] - pts[-1][1]) >= 0.15:
                pts.append(end_pt)
            self._clear_draft_preview()
            self._commit_freehand_stroke(pts)
            event.accept()
            return

        if event.button() == Qt.LeftButton and self._erasing_active:
            self._erasing_active = False
            if self._erase_mutated and self._erase_undo_snapshot is not None:
                self._push_undo_snapshot(self._erase_undo_snapshot)
                self.drawingStatusChanged.emit("橡皮擦已移除选中笔画（可 Ctrl+Z 撤销）")
            self._erase_mutated = False
            self._erase_undo_snapshot = None
            event.accept()
            return

        if event.button() == Qt.LeftButton and self._drag_mode:
            if self._drag_mutated and self._pending_drag_undo is not None:
                self._push_undo_snapshot(self._pending_drag_undo)
            self._pending_drag_undo = None
            self._drag_mutated = False
            self._drag_mode = ""
            self._drag_start_mm = None
            self._drag_last_mm = None
            self._drag_init_state = {}
            self._update_cursor_for_tool()
            event.accept()
            return
        super().mouseReleaseEvent(event)
