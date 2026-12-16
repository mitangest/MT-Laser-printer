"""PC 端 2D 交互式排版画布（280×180 mm 工作台、绿色异形围栏、摄像头底图与实时越界精确标红）。"""
from __future__ import annotations

import io
import math
from typing import Sequence

from PIL import Image
from PySide6.QtCore import Qt, QPointF, QRectF, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QGraphicsItem,
    QGraphicsPathItem,
    QGraphicsPixmapItem,
    QGraphicsPolygonItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsView,
)

from pc_client import ensure_shared_mt_job
from pc_client.slicer.svg_parser import VectorPath

SCENE_SCALE = 3.0  # 1 mm = 3 scene px


class WorkspaceCanvas(QGraphicsView):
    """支持缩放、拖拽平移图稿、显示绿色围栏及精确加粗标红越界线段的 2D 排版画布。"""

    validationChanged = Signal(bool, object)  # (is_valid, ValidationResult)
    transformChanged = Signal(float, float, float, float, float)  # (x, y, w, h, angle_deg)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.mt_job = ensure_shared_mt_job()
        self.scene = QGraphicsScene(self)
        self.setScene(self.scene)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setBackgroundBrush(QBrush(QColor("#0f172a")))
        self.setDragMode(QGraphicsView.NoDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)

        self.raw_paths: list[VectorPath] = []
        self.raw_raster_image: Image.Image | None = None
        self.preset_raster_rows: list = []
        self.preset_raster_cfg: dict = {}
        self.raster_base_w_mm: float = 60.0
        self.raster_base_h_mm: float = 60.0
        self.raster_item: QGraphicsPixmapItem | None = None
        self.region_polygon: list[list[float]] | None = None
        self.bg_pixmap_item: QGraphicsPixmapItem | None = None
        self.fence_item: QGraphicsPolygonItem | None = None
        self.path_items: list[QGraphicsPathItem] = []
        self.oob_items: list[QGraphicsPathItem] = []
        self.head_marker: QGraphicsPathItem | None = None

        # 当前图稿整体排版变换参数（毫米）
        self.offset_x_mm: float = 20.0
        self.offset_y_mm: float = 20.0
        self.scale_factor: float = 1.0
        self.rotation_deg: float = 0.0
        self._dragging_design = False
        self._drag_last_mm: tuple[float, float] | None = None
        self.last_validation = None

        self._draw_bed()
        self.fit_bed()

    def _draw_bed(self) -> None:
        w = self.mt_job.WORK_X_MAX_MM * SCENE_SCALE
        h = self.mt_job.WORK_Y_MAX_MM * SCENE_SCALE
        self.scene.setSceneRect(-40, -40, w + 80, h + 80)

        bed = QGraphicsRectItem(0, 0, w, h)
        bed.setBrush(QBrush(QColor("#16202c")))
        bed.setPen(QPen(QColor("#64748b"), 1.5))
        bed.setZValue(0)
        self.scene.addItem(bed)

        grid_pen = QPen(QColor("#233245"), 0.8)
        for x in range(10, int(self.mt_job.WORK_X_MAX_MM), 10):
            p = QPainterPath()
            p.moveTo(x * SCENE_SCALE, 0)
            p.lineTo(x * SCENE_SCALE, h)
            item = self.scene.addPath(p, grid_pen)
            item.setZValue(1)
        for y in range(10, int(self.mt_job.WORK_Y_MAX_MM), 10):
            p = QPainterPath()
            p.moveTo(0, y * SCENE_SCALE)
            p.lineTo(w, y * SCENE_SCALE)
            item = self.scene.addPath(p, grid_pen)
            item.setZValue(1)

    def fit_bed(self) -> None:
        w = self.mt_job.WORK_X_MAX_MM * SCENE_SCALE
        h = self.mt_job.WORK_Y_MAX_MM * SCENE_SCALE
        self.fitInView(QRectF(-20, -20, w + 40, h + 40), Qt.KeepAspectRatio)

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

    def set_region_polygon(self, polygon: Sequence[Sequence[float]] | None) -> None:
        self.region_polygon = [[float(p[0]), float(p[1])] for p in polygon] if polygon and len(polygon) >= 3 else None
        if self.fence_item is not None:
            self.scene.removeItem(self.fence_item)
            self.fence_item = None
        if self.region_polygon:
            qpoly = QPolygonF([QPointF(p[0] * SCENE_SCALE, p[1] * SCENE_SCALE) for p in self.region_polygon])
            item = QGraphicsPolygonItem(qpoly)
            item.setBrush(QBrush(QColor(34, 197, 94, 24)))
            item.setPen(QPen(QColor("#22c55e"), 2.2))
            item.setZValue(5)
            self.scene.addItem(item)
            self.fence_item = item
        self.rebuild_and_validate()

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
        item.setZValue(30)
        self.head_marker = item

    def set_design_paths(self, paths: list[VectorPath], reset_transform: bool = True, keep_raster: bool = False) -> None:
        self.raw_paths = list(paths)
        if not keep_raster:
            self.raw_raster_image = None
            self.preset_raster_rows = []
            self.preset_raster_cfg = {}
            if self.raster_item is not None:
                self.scene.removeItem(self.raster_item)
                self.raster_item = None
        if reset_transform and self.raw_paths:
            # 归一化原始图稿左上角到 (0, 0) 并放到围栏重心或 (20, 20)
            xs = [pt[0] for vp in self.raw_paths for pt in vp.points]
            ys = [pt[1] for vp in self.raw_paths for pt in vp.points]
            if xs and ys:
                min_x, min_y = min(xs), min(ys)
                max_x, max_y = max(xs), max(ys)
                for vp in self.raw_paths:
                    vp.points = [(p[0] - min_x, p[1] - min_y) for p in vp.points]
                w, h = max(1.0, max_x - min_x), max(1.0, max_y - min_y)
                self.scale_factor = 1.0
                self.rotation_deg = 0.0
                if self.region_polygon:
                    cx, cy = self.mt_job.polygon_centroid(self.region_polygon)
                    self.offset_x_mm = round(max(0.0, cx - w * 0.5), 2)
                    self.offset_y_mm = round(max(0.0, cy - h * 0.5), 2)
                else:
                    self.offset_x_mm = 20.0
                    self.offset_y_mm = 20.0
        self.rebuild_and_validate()

    def set_raster_image(
        self,
        image_source: str | object,
        width_mm: float = 60.0,
        keep_vectors: bool = False,
    ) -> None:
        """加载原生位图至画布（支持交互拖拽/缩放/旋转、实时凹多边形越界标红与原生 16 级灰度导出）。"""
        img = image_source.convert("L") if isinstance(image_source, Image.Image) else Image.open(image_source).convert("L")
        src_w, src_h = img.size
        if src_w <= 0 or src_h <= 0:
            raise ValueError("位图尺寸无效")
        if not keep_vectors:
            self.raw_paths = []
        self.preset_raster_rows = []
        self.preset_raster_cfg = {}
        self.raw_raster_image = img
        self.raster_base_w_mm = max(2.0, float(width_mm))
        self.raster_base_h_mm = max(2.0, self.raster_base_w_mm * src_h / src_w)
        self.scale_factor = 1.0
        self.rotation_deg = 0.0
        if self.region_polygon:
            cx, cy = self.mt_job.polygon_centroid(self.region_polygon)
            self.offset_x_mm = round(max(0.0, cx - self.raster_base_w_mm * 0.5), 2)
            self.offset_y_mm = round(max(0.0, cy - self.raster_base_h_mm * 0.5), 2)
        else:
            self.offset_x_mm = 20.0
            self.offset_y_mm = 20.0
        self.rebuild_and_validate()

    def set_preset_raster(
        self,
        raster_rows: Sequence,
        raster_cfg: dict,
        label_paths: Sequence[VectorPath] = (),
    ) -> None:
        """加载预构造硬件光栅图稿（如双向对齐校准标尺）及配套矢量刻度，支持拖拽平移并锁定 1:1 精密刻度。"""
        self.raw_raster_image = None
        if self.raster_item is not None:
            self.scene.removeItem(self.raster_item)
            self.raster_item = None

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
            self.preset_raster_rows = []
            self.preset_raster_cfg = {}
            self.raw_paths = labels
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

        min_x = min(xs)
        min_y = min(ys)
        max_x = max(xs)
        max_y = max(ys)
        dx_um = int(round(min_x * 1000.0))
        dy_um = int(round(min_y * 1000.0))

        RasterRow = self.mt_job.RasterRow
        self.preset_raster_rows = [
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
        self.preset_raster_cfg = dict(raster_cfg or {})
        for vp in labels:
            vp.points = [(p[0] - min_x, p[1] - min_y) for p in vp.points]
        self.raw_paths = labels

        w_mm = max(1.0, max_x - min_x)
        h_mm = max(1.0, max_y - min_y)
        self.scale_factor = 1.0
        self.rotation_deg = 0.0
        if self.region_polygon:
            cx, cy = self.mt_job.polygon_centroid(self.region_polygon)
            self.offset_x_mm = round(max(10.0, cx - w_mm * 0.5), 2)
            self.offset_y_mm = round(max(10.0, cy - h_mm * 0.5), 2)
        else:
            self.offset_x_mm = 25.0
            self.offset_y_mm = 25.0
        self.rebuild_and_validate()

    def has_preset_raster(self) -> bool:
        return bool(self.preset_raster_rows)

    def has_raster_image(self) -> bool:
        return (self.raw_raster_image is not None) or bool(self.preset_raster_rows)

    def get_raster_effective_size_mm(self) -> tuple[float, float]:
        w = self.raster_base_w_mm * self.scale_factor
        h = self.raster_base_h_mm * self.scale_factor
        rad = math.radians(self.rotation_deg)
        co, si = abs(math.cos(rad)), abs(math.sin(rad))
        return (max(1.0, w * co + h * si), max(1.0, w * si + h * co))

    def _get_shifted_preset_rows(self) -> list:
        if not self.preset_raster_rows:
            return []
        ox_um = int(round(self.offset_x_mm * 1000.0))
        oy_um = int(round(self.offset_y_mm * 1000.0))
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
            for r in self.preset_raster_rows
        ]

    def get_transformed_raster_rows(
        self,
        line_interval_mm: float = 0.15,
        dither_mode: str = "grayscale_16",
        overscan_mm: float = 6.0,
        backlash_mm: float = 0.0,
        power_permille: int = 140,
        speed_mm_s: float = 70.0,
        bidirectional: bool = True,
        scan_axis: str = "x",
    ) -> tuple[list, dict]:
        """按当前画布排版位置、缩放与旋转实时切片生成原生 RasterRow 列表与 raster_cfg。"""
        if self.preset_raster_rows:
            shifted = self._get_shifted_preset_rows()
            cfg = dict(self.preset_raster_cfg)
            rpm = max(15, min(220, int(round(float(speed_mm_s) * 60.0 / 40.0))))
            cfg["rpm"] = rpm
            cfg["max_permille"] = max(60, min(1000, int(power_permille)))
            cfg["overscan_mm"] = round(max(1.0, min(15.0, float(overscan_mm))), 2)
            # 校准标尺内部自带 0.0..1.6 mm 游标阶梯，导出时强制保持 backlash=0 以免双重叠加干扰读数
            cfg["backlash_mm"] = 0.0
            return shifted, cfg
        if self.raw_raster_image is None:
            return [], {}
        from pc_client.slicer.raster_slicer import slice_raster_rows

        eff_w, eff_h = self.get_raster_effective_size_mm()
        return slice_raster_rows(
            self.raw_raster_image,
            origin_x_mm=self.offset_x_mm,
            origin_y_mm=self.offset_y_mm,
            width_mm=eff_w,
            height_mm=eff_h,
            line_interval_mm=line_interval_mm,
            dither_mode=dither_mode,
            overscan_mm=overscan_mm,
            backlash_mm=backlash_mm,
            power_permille=power_permille,
            speed_mm_s=speed_mm_s,
            rotation_deg=self.rotation_deg,
            bidirectional=bidirectional,
            scan_axis=scan_axis,
        )

    def set_transform(self, offset_x: float, offset_y: float, scale_factor: float, rotation_deg: float) -> None:
        self.offset_x_mm = float(offset_x)
        self.offset_y_mm = float(offset_y)
        if self.preset_raster_rows:
            # 预设校准标尺锁定 1:1 毫米刻度与 0° 方向，避免误缩放导致读数失准
            self.scale_factor = 1.0
            self.rotation_deg = 0.0
        else:
            self.scale_factor = max(0.05, min(20.0, float(scale_factor)))
            self.rotation_deg = float(rotation_deg)
        self.rebuild_and_validate()

    def get_transformed_paths(self) -> list[VectorPath]:
        """返回应用当前平移、缩放、旋转后的毫米级轨迹副本。"""
        if not self.raw_paths:
            return []
        if self.preset_raster_rows:
            # 与预置光栅共享同一 (0, 0) 左上基准，严格保持 1:1 纯平移对齐
            return [
                VectorPath(
                    points=[(px + self.offset_x_mm, py + self.offset_y_mm) for px, py in vp.points],
                    closed=vp.closed,
                    layer_id=vp.layer_id,
                    content_type=vp.content_type,
                    power_permille=vp.power_permille,
                    speed_mm_s=vp.speed_mm_s,
                    min_power_permille=vp.min_power_permille,
                    is_raster=vp.is_raster,
                    meta=dict(vp.meta),
                )
                for vp in self.raw_paths
            ]
        xs = [pt[0] for vp in self.raw_paths for pt in vp.points]
        ys = [pt[1] for vp in self.raw_paths for pt in vp.points]
        if not xs or not ys:
            return []
        cx = 0.5 * (min(xs) + max(xs))
        cy = 0.5 * (min(ys) + max(ys))
        rad = math.radians(self.rotation_deg)
        co, si = math.cos(rad), math.sin(rad)
        sc = self.scale_factor

        # 计算旋转缩放后的左上角以保证 offset_x/offset_y 为准确左上基准
        def _rot_scale(px: float, py: float) -> tuple[float, float]:
            dx = (px - cx) * sc
            dy = (py - cy) * sc
            return (dx * co - dy * si, dx * si + dy * co)

        rs_all = [_rot_scale(x, y) for x, y in zip(xs, ys)]
        min_rx = min(p[0] for p in rs_all)
        min_ry = min(p[1] for p in rs_all)

        out: list[VectorPath] = []
        for vp in self.raw_paths:
            new_pts = []
            for px, py in vp.points:
                rx, ry = _rot_scale(px, py)
                new_pts.append((rx - min_rx + self.offset_x_mm, ry - min_ry + self.offset_y_mm))
            meta = dict(vp.meta)
            # 同步更新光栅 Overscan X 偏移
            if vp.is_raster and len(new_pts) >= 2:
                over = 6.0
                rev = bool(meta.get("reverse", False))
                if "overscan_in_x" in meta:
                    sx = new_pts[0][0]
                    meta["overscan_in_x"] = max(0.0, min(280.0, sx + over if rev else sx - over))
                if "overscan_out_x" in meta:
                    ex = new_pts[-1][0]
                    meta["overscan_out_x"] = max(0.0, min(280.0, ex - over if rev else ex + over))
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

    def rebuild_and_validate(self):
        """重绘全部轨迹与原生位图、实时执行多边形包含+边相交校验，并将所有越界子段精确加粗标红。"""
        for it in self.path_items:
            self.scene.removeItem(it)
        for it in self.oob_items:
            self.scene.removeItem(it)
        if self.raster_item is not None:
            self.scene.removeItem(self.raster_item)
            self.raster_item = None
        self.path_items.clear()
        self.oob_items.clear()

        transformed = self.get_transformed_paths()
        has_raster = self.raw_raster_image is not None
        has_preset = bool(self.preset_raster_rows)
        if not transformed and not has_raster and not has_preset:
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

        # 收集边界并通知外层属性栏
        all_x = [p[0] for vp in transformed for p in vp.points]
        all_y = [p[1] for vp in transformed for p in vp.points]
        check_segs = []
        shifted_preset_rows = self._get_shifted_preset_rows() if has_preset else []
        JobSegment = self.mt_job.JobSegment

        # 若加载了预置校准光栅，逐行绘制正/反向双色预览并纳入联合围栏校验
        if shifted_preset_rows:
            p_axis = self.mt_job.normalize_raster_scan_axis(self.preset_raster_cfg.get("scan_axis", "x"))
            fwd_qp = QPainterPath()
            rev_qp = QPainterPath()
            px_all: list[float] = []
            py_all: list[float] = []
            for r in shifted_preset_rows:
                (sx, sy), (ex, ey) = r.burn_segment_mm(p_axis)
                px_all.extend((sx, ex))
                py_all.extend((sy, ey))
                target_qp = rev_qp if r.direction != 0 else fwd_qp
                target_qp.moveTo(sx * SCENE_SCALE, sy * SCENE_SCALE)
                target_qp.lineTo(ex * SCENE_SCALE, ey * SCENE_SCALE)
            if px_all and py_all:
                all_x.extend((min(px_all), max(px_all)))
                all_y.extend((min(py_all), max(py_all)))
                border_qp = QPainterPath()
                border_qp.addRect(
                    min(px_all) * SCENE_SCALE,
                    min(py_all) * SCENE_SCALE,
                    max(0.5, max(px_all) - min(px_all)) * SCENE_SCALE,
                    max(0.5, max(py_all) - min(py_all)) * SCENE_SCALE,
                )
                b_item = self.scene.addPath(border_qp, QPen(QColor("#fb923c"), 1.0, Qt.DashLine))
                b_item.setZValue(8)
                self.path_items.append(b_item)
            if not fwd_qp.isEmpty():
                f_item = self.scene.addPath(fwd_qp, QPen(QColor("#38bdf8"), 1.0))
                f_item.setZValue(9)
                self.path_items.append(f_item)
            if not rev_qp.isEmpty():
                r_item = self.scene.addPath(rev_qp, QPen(QColor("#fb923c"), 1.0))
                r_item.setZValue(9)
                self.path_items.append(r_item)

        # 若加载了原生位图，绘制灰度图预览并采样扫描线纳入实时围栏校验
        if has_raster and self.raw_raster_image is not None:
            eff_w, eff_h = self.get_raster_effective_size_mm()
            rx0, ry0 = self.offset_x_mm, self.offset_y_mm
            rx1, ry1 = rx0 + eff_w, ry0 + eff_h
            all_x.extend((rx0, rx1))
            all_y.extend((ry0, ry1))

            disp_img = self.raw_raster_image
            if abs(self.rotation_deg) > 1e-3:
                disp_img = disp_img.rotate(-self.rotation_deg, resample=Image.Resampling.BILINEAR, expand=True, fillcolor=255)
            buf = io.BytesIO()
            disp_img.save(buf, format="PNG")
            pm = QPixmap()
            if pm.loadFromData(buf.getvalue()):
                sw = max(2, int(round(eff_w * SCENE_SCALE)))
                sh = max(2, int(round(eff_h * SCENE_SCALE)))
                item = QGraphicsPixmapItem(pm.scaled(sw, sh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation))
                item.setOffset(rx0 * SCENE_SCALE, ry0 * SCENE_SCALE)
                item.setOpacity(0.88)
                item.setZValue(8)
                self.scene.addItem(item)
                self.raster_item = item

            border_qp = QPainterPath()
            border_qp.addRect(rx0 * SCENE_SCALE, ry0 * SCENE_SCALE, eff_w * SCENE_SCALE, eff_h * SCENE_SCALE)
            b_item = self.scene.addPath(border_qp, QPen(QColor("#fb923c"), 1.2, Qt.DashLine))
            b_item.setZValue(9)
            self.path_items.append(b_item)

            n_scan = max(4, min(32, int(round(eff_h / 2.0)) + 1))
            for k in range(n_scan):
                yy = ry0 + eff_h * (k / max(1, n_scan - 1))
                sx_um = int(round(rx0 * 1000.0))
                ex_um = int(round(rx1 * 1000.0))
                yy_um = int(round(yy * 1000.0))
                check_segs.append(JobSegment(sx_um, yy_um, 0, 50000, 0))
                if ex_um != sx_um:
                    check_segs.append(JobSegment(ex_um, yy_um, 0, 40000, 300))

        w_mm = max(all_x) - min(all_x)
        h_mm = max(all_y) - min(all_y)
        self.transformChanged.emit(min(all_x), min(all_y), w_mm, h_mm, self.rotation_deg)

        # 绘制正常矢量轨迹（按内容类型着色）
        color_map = {
            "through_cut": QColor("#38bdf8"),
            "score_halfcut": QColor("#a855f7"),
            "vector_engrave": QColor("#f59e0b"),
            "fill_engrave": QColor("#fb923c"),
            "raster_engrave": QColor("#94a3b8"),
        }
        for vp in transformed:
            if len(vp.points) < 2:
                continue
            qp = QPainterPath()
            qp.moveTo(vp.points[0][0] * SCENE_SCALE, vp.points[0][1] * SCENE_SCALE)
            for px, py in vp.points[1:]:
                qp.lineTo(px * SCENE_SCALE, py * SCENE_SCALE)
            pen = QPen(color_map.get(vp.content_type, QColor("#38bdf8")), 1.6)
            item = self.scene.addPath(qp, pen)
            item.setZValue(10)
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

        if shifted_preset_rows:
            val = self.mt_job.validate_job_content(
                check_segs,
                shifted_preset_rows,
                region_polygon=self.region_polygon,
                raster_cfg=self.preset_raster_cfg,
            )
        else:
            val = self.mt_job.validate_segments_against_region(check_segs, region_polygon=self.region_polygon)
        self.last_validation = val

        # 精确加粗标红所有越界子线段！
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

    # ======================== 鼠标滚轮缩放与拖拽排版 ========================

    def wheelEvent(self, event) -> None:
        factor = 1.15 if event.angleDelta().y() > 0 else 1.0 / 1.15
        self.scale(factor, factor)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and (self.raw_paths or self.raw_raster_image is not None or bool(self.preset_raster_rows)):
            sp = self.mapToScene(event.position().toPoint())
            self._dragging_design = True
            self._drag_last_mm = (sp.x() / SCENE_SCALE, sp.y() / SCENE_SCALE)
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._dragging_design and self._drag_last_mm is not None:
            sp = self.mapToScene(event.position().toPoint())
            cur_mm = (sp.x() / SCENE_SCALE, sp.y() / SCENE_SCALE)
            dx = cur_mm[0] - self._drag_last_mm[0]
            dy = cur_mm[1] - self._drag_last_mm[1]
            self._drag_last_mm = cur_mm
            self.offset_x_mm += dx
            self.offset_y_mm += dy
            self.rebuild_and_validate()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._dragging_design:
            self._dragging_design = False
            self._drag_last_mm = None
            self.setCursor(Qt.ArrowCursor)
            event.accept()
            return
        super().mouseReleaseEvent(event)
