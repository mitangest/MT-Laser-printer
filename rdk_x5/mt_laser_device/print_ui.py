"""RDK X5 1024×600 触控屏「打印」页、5% 激光围栏标定向导与双模料高弹窗。"""
from __future__ import annotations

import math
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QPointF, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSlider,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .calibration import CalibrationError
from .mt_job import (
    WORK_X_MAX_MM,
    WORK_Y_MAX_MM,
    WORK_Z_MIN_MM,
    is_simple_polygon,
    normalize_rect,
    polygon_area,
)

TIMELAPSE_PRINT_INTERVALS = (("5 秒", 5), ("15 秒", 15), ("30 秒", 30), ("1 分钟", 60))


def _label(text: str, name: str | None = None, wrap: bool = False) -> QLabel:
    w = QLabel(text)
    if name:
        w.setObjectName(name)
    w.setWordWrap(wrap)
    return w


def _btn(text: str, slot=None, name: str | None = None, min_h: int = 44) -> QPushButton:
    b = QPushButton(text)
    if name:
        b.setObjectName(name)
    b.setMinimumHeight(min_h)
    if slot is not None:
        b.clicked.connect(slot)
    return b


def _card() -> tuple[QFrame, QVBoxLayout]:
    box = QFrame()
    box.setObjectName("card")
    lay = QVBoxLayout(box)
    lay.setContentsMargins(12, 10, 12, 10)
    lay.setSpacing(8)
    return box, lay


class RegionCanvasWidget(QWidget):
    """280×180 mm 工作台、绿色已生效围栏、青色草稿多边形与当前激光光斑实时预览画布。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(320, 210)
        self.active_poly: list[list[float]] = []
        self.draft_points: list[list[float]] = []
        self.kind: str = "polygon"
        self.cur_xy: tuple[float, float] = (0.0, 0.0)
        self.aim_on: bool = False

    def set_data(
        self,
        active_poly: list[list[float]] | None,
        draft_points: list[list[float]] | None,
        kind: str,
        cur_xy: tuple[float, float],
        aim_on: bool,
    ) -> None:
        self.active_poly = list(active_poly or [])
        self.draft_points = list(draft_points or [])
        self.kind = kind
        self.cur_xy = cur_xy
        self.aim_on = aim_on
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        w, h = self.width(), self.height()
        painter.fillRect(0, 0, w, h, QColor("#111a20"))

        pad = 14.0
        scale = min((w - 2 * pad) / WORK_X_MAX_MM, (h - 2 * pad) / WORK_Y_MAX_MM)
        ox = (w - WORK_X_MAX_MM * scale) * 0.5
        oy = (h - WORK_Y_MAX_MM * scale) * 0.5

        def to_pt(x_mm: float, y_mm: float) -> QPointF:
            return QPointF(ox + x_mm * scale, oy + y_mm * scale)

        # 工作台边框与网格
        bed_w, bed_h = WORK_X_MAX_MM * scale, WORK_Y_MAX_MM * scale
        painter.fillRect(int(ox), int(oy), int(bed_w), int(bed_h), QColor("#18242c"))
        painter.setPen(QPen(QColor("#263844"), 1))
        for gx in range(20, int(WORK_X_MAX_MM), 20):
            p0, p1 = to_pt(gx, 0), to_pt(gx, WORK_Y_MAX_MM)
            painter.drawLine(p0, p1)
        for gy in range(20, int(WORK_Y_MAX_MM), 20):
            p0, p1 = to_pt(0, gy), to_pt(WORK_X_MAX_MM, gy)
            painter.drawLine(p0, p1)
        painter.setPen(QPen(QColor("#4e6a7a"), 1.5))
        painter.drawRect(int(ox), int(oy), int(bed_w), int(bed_h))

        # 已生效绿色围栏
        if len(self.active_poly) >= 3:
            poly_f = QPolygonF([to_pt(p[0], p[1]) for p in self.active_poly])
            painter.setBrush(QColor(46, 204, 113, 35))
            painter.setPen(QPen(QColor("#2ecc71"), 2))
            painter.drawPolygon(poly_f)

        # 草稿采点
        if self.draft_points:
            preview_pts = self.draft_points
            if self.kind == "rect" and len(self.draft_points) == 2:
                preview_pts = normalize_rect(self.draft_points[0], self.draft_points[1])
            qpts = [to_pt(p[0], p[1]) for p in preview_pts]
            painter.setPen(QPen(QColor("#38bdf8"), 2, Qt.DashLine))
            for i in range(len(qpts) - 1):
                painter.drawLine(qpts[i], qpts[i + 1])
            if len(qpts) >= 3:
                painter.drawLine(qpts[-1], qpts[0])
            painter.setBrush(QColor("#38bdf8"))
            painter.setPen(QPen(QColor("#ffffff"), 1))
            for idx, p in enumerate(self.draft_points):
                qp = to_pt(p[0], p[1])
                painter.drawEllipse(qp, 4.5, 4.5)
                painter.drawText(qp + QPointF(6, -4), f"P{idx + 1}")

        # 当前激光头位置十字准星
        cx, cy = self.cur_xy
        cp = to_pt(max(0.0, min(WORK_X_MAX_MM, cx)), max(0.0, min(WORK_Y_MAX_MM, cy)))
        cross_color = QColor("#f97316") if self.aim_on else QColor("#eab308")
        painter.setPen(QPen(cross_color, 2))
        painter.drawLine(cp - QPointF(8, 0), cp + QPointF(8, 0))
        painter.drawLine(cp - QPointF(0, 8), cp + QPointF(0, 8))
        if self.aim_on:
            painter.setBrush(QColor(249, 115, 22, 160))
            painter.drawEllipse(cp, 4.0, 4.0)


class RegionCalibDialog(QDialog):
    """5% 激光标点定矩形 / 异形多边形范围向导弹窗（适配 1024×600）。"""

    _async_done = Signal(str)

    def __init__(self, controller, calibration, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.calibration = calibration
        self.setWindowTitle("5% 激光标点 · 可打印范围标定")
        self.setFixedSize(920, 540)
        self.step_mm = 5.0
        self.aim_permille = 50
        self.kind = "rect"
        self.inset_mm = 1.0
        self.draft_points: list[list[float]] = []

        snap = self.calibration.snapshot()
        reg = snap.get("region") or {}
        if reg.get("kind") in ("rect", "polygon"):
            self.kind = reg["kind"]
        self.inset_mm = float(reg.get("inset_mm", 1.0))

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # 顶栏：5% 激光开关 + 功率微调 + 模式切换
        top = QHBoxLayout()
        top.setSpacing(8)
        self.aim_btn = _btn("开启 5% 瞄准弱光", self.toggle_aim, "laserApply", 44)
        self.aim_btn.setCheckable(True)
        self.aim_btn.setMinimumWidth(165)
        top.addWidget(self.aim_btn)

        self.pwr_label = _label("5.0%", "zStepVal")
        self.pwr_slider = QSlider(Qt.Horizontal)
        self.pwr_slider.setRange(5, 50)
        self.pwr_slider.setValue(50)
        self.pwr_slider.setFixedWidth(130)
        self.pwr_slider.valueChanged.connect(self._on_pwr_changed)
        top.addWidget(_label("弱光:", "muted"))
        top.addWidget(self.pwr_slider)
        top.addWidget(self.pwr_label)

        top.addSpacing(12)
        self.mode_group = QButtonGroup(self)
        self.rect_btn = _btn("矩形 (2点)", lambda: self.set_kind("rect"), min_h=42)
        self.poly_btn = _btn("异形多边形 (3-32点)", lambda: self.set_kind("polygon"), min_h=42)
        for b in (self.rect_btn, self.poly_btn):
            b.setCheckable(True)
            self.mode_group.addButton(b)
            top.addWidget(b)
        self.rect_btn.setChecked(self.kind == "rect")
        self.poly_btn.setChecked(self.kind == "polygon")
        top.addStretch()
        self.pos_label = _label("X 0.0 · Y 0.0 mm", "zCurPill")
        top.addWidget(self.pos_label)
        root.addLayout(top)

        # 中部双列：左画布+草稿列表，右 XY 点动垫+采点控制
        mid = QHBoxLayout()
        mid.setSpacing(12)

        left_card, left_lay = _card()
        self.canvas = RegionCanvasWidget()
        left_lay.addWidget(self.canvas, 1)
        self.info_label = _label("提示：开启 5% 弱光，移至边界角点后点击「采集当前点」", "muted", True)
        left_lay.addWidget(self.info_label)
        mid.addWidget(left_card, 5)

        right_card, right_lay = _card()
        # 步距选择
        step_row = QHBoxLayout()
        step_row.addWidget(_label("点动步距:", "muted"))
        self.step_group = QButtonGroup(self)
        for val in (1.0, 5.0, 10.0):
            sb = _btn(f"{int(val)}mm", lambda _=False, v=val: self._set_step(v), min_h=34)
            sb.setCheckable(True)
            sb.setChecked(val == self.step_mm)
            self.step_group.addButton(sb)
            step_row.addWidget(sb)
        right_lay.addLayout(step_row)

        # 内嵌 XY 四向点动垫
        jog_grid = QGridLayout()
        jog_grid.setSpacing(6)
        jog_grid.addWidget(_btn("↑ Y-", lambda: self._step_xy(0, -1), "jog", 42), 0, 1)
        jog_grid.addWidget(_btn("← X-", lambda: self._step_xy(-1, 0), "jog", 42), 1, 0)
        self.record_btn = _btn("采集当前点", self.record_point, "primary", 46)
        jog_grid.addWidget(self.record_btn, 1, 1)
        jog_grid.addWidget(_btn("→ X+", lambda: self._step_xy(1, 0), "jog", 42), 1, 2)
        jog_grid.addWidget(_btn("↓ Y+", lambda: self._step_xy(0, 1), "jog", 42), 2, 1)
        right_lay.addLayout(jog_grid)

        # 内缩边距与编辑按钮
        inset_row = QHBoxLayout()
        inset_row.addWidget(_label("安全内缩:", "muted"))
        self.inset_group = QButtonGroup(self)
        for val in (0.0, 1.0, 2.0):
            ib = _btn(f"{val:.0f}mm", lambda _=False, v=val: self._set_inset(v), min_h=34)
            ib.setCheckable(True)
            ib.setChecked(abs(val - self.inset_mm) < 0.05)
            self.inset_group.addButton(ib)
            inset_row.addWidget(ib)
        right_lay.addLayout(inset_row)

        edit_row = QHBoxLayout()
        self.undo_btn = _btn("撤销一点", self.undo_point, min_h=38)
        self.clear_pts_btn = _btn("清空草稿", self.clear_draft, min_h=38)
        self.clear_reg_btn = _btn("取消围栏", self.clear_region, min_h=38)
        edit_row.addWidget(self.undo_btn)
        edit_row.addWidget(self.clear_pts_btn)
        edit_row.addWidget(self.clear_reg_btn)
        right_lay.addLayout(edit_row)

        # 治具模板与巡检
        preset_row = QHBoxLayout()
        self.trace_btn = _btn("5% 沿边巡检", self.trace_boundary, min_h=42)
        self.save_preset_btn = _btn("存为治具模板", self.save_preset, min_h=42)
        preset_row.addWidget(self.trace_btn)
        preset_row.addWidget(self.save_preset_btn)
        right_lay.addLayout(preset_row)

        mid.addWidget(right_card, 4)
        root.addLayout(mid, 1)

        # 底栏：闭合保存与关闭
        bottom = QHBoxLayout()
        self.status_label = _label("当前已采 0 点", "muted")
        bottom.addWidget(self.status_label, 1)
        self.commit_btn = _btn("闭合并保存可打印围栏", self.commit_region, "primary", 46)
        self.close_btn = _btn("关光并关闭", self.reject, min_h=46)
        bottom.addWidget(self.commit_btn)
        bottom.addWidget(self.close_btn)
        root.addLayout(bottom)

        self._async_done.connect(self._on_async_done)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(150)
        self._refresh()

    def _on_pwr_changed(self, val: int) -> None:
        self.aim_permille = int(val)
        self.pwr_label.setText(f"{val / 10.0:.1f}%")
        if self.aim_btn.isChecked():
            try:
                self.calibration.aim_on(self.controller, permille=self.aim_permille, kind=self.kind)
            except Exception as exc:
                self.info_label.setText(f"调节瞄准弱光失败：{exc}")

    def set_kind(self, kind: str) -> None:
        self.kind = kind
        self.rect_btn.setChecked(kind == "rect")
        self.poly_btn.setChecked(kind == "polygon")
        self.draft_points.clear()
        self._refresh()

    def _set_step(self, step_mm: float) -> None:
        self.step_mm = step_mm

    def _set_inset(self, inset_mm: float) -> None:
        self.inset_mm = inset_mm

    def _step_xy(self, sx: int, sy: int) -> None:
        self.controller.step(sx * self.step_mm, sy * self.step_mm, 55)

    def toggle_aim(self) -> None:
        want = self.aim_btn.isChecked()
        try:
            if want:
                self.calibration.aim_on(self.controller, permille=self.aim_permille, kind=self.kind)
                self.aim_btn.setText(f"关闭瞄准 ({self.aim_permille / 10.0:.1f}%)")
                self.info_label.setText("5% 弱光已开启（连续 30 秒无移动将自动安全关光）")
            else:
                self.calibration.aim_off(self.controller)
                self.aim_btn.setText("开启 5% 瞄准弱光")
                self.info_label.setText("弱光瞄准已关闭")
        except Exception as exc:
            self.aim_btn.setChecked(False)
            self.aim_btn.setText("开启 5% 瞄准弱光")
            self.info_label.setText(f"弱光瞄准失败：{exc}")
        self._refresh()

    def record_point(self) -> None:
        snap = self.controller.snapshot()
        tel = snap.get("telemetry") or {}
        try:
            x, y = round(float(tel["X"]), 2), round(float(tel["Y"]), 2)
        except (KeyError, ValueError):
            self.info_label.setText("当前设备坐标不可用，无法采点")
            return
        if self.kind == "rect" and len(self.draft_points) >= 2:
            self.draft_points = [self.draft_points[0], [x, y]]
        else:
            if len(self.draft_points) >= 32:
                self.info_label.setText("最多支持 32 个顶点")
                return
            self.draft_points.append([x, y])
        self.info_label.setText(f"已记录 P{len(self.draft_points)} ({x:.1f}, {y:.1f} mm)")
        self._refresh()

    def undo_point(self) -> None:
        if self.draft_points:
            self.draft_points.pop()
            self.info_label.setText("已撤销上一个采样点")
        self._refresh()

    def clear_draft(self) -> None:
        self.draft_points.clear()
        self.info_label.setText("已清空草稿采样点")
        self._refresh()

    def clear_region(self) -> None:
        self.calibration.clear_region()
        self.draft_points.clear()
        self.info_label.setText("已清除已保存围栏（将使用全工作台范围校验）")
        self._refresh()

    def commit_region(self) -> bool:
        try:
            reg = self.calibration.commit_region(
                points=self.draft_points,
                kind=self.kind,
                inset_mm=self.inset_mm,
            )
            self.info_label.setText(
                f"围栏保存成功：{len(reg['polygon'])} 顶点，面积 {reg['area_mm2']:.1f} mm²，内缩 {reg['inset_mm']:.1f} mm"
            )
            self._refresh()
            return True
        except CalibrationError as exc:
            self.info_label.setText(f"围栏校验失败：{exc}")
            return False

    def save_preset(self) -> None:
        try:
            idx = len((self.calibration.snapshot().get("region") or {}).get("presets") or {}) + 1
            name = f"治具模板{idx}"
            self.calibration.save_preset(name)
            self.info_label.setText(f"已保存为常用治具模板：{name}")
        except CalibrationError as exc:
            self.info_label.setText(str(exc))

    def trace_boundary(self) -> None:
        poly = self.calibration.get_active_polygon()
        if not poly and len(self.draft_points) >= (2 if self.kind == "rect" else 3):
            if not self.commit_region():
                return
            poly = self.calibration.get_active_polygon()
        if not poly:
            self.info_label.setText("请先采集并闭合围栏后再沿边巡检")
            return
        self.trace_btn.setEnabled(False)
        self.info_label.setText("正在以 5% 弱光沿围栏边界巡检…")

        def _work():
            try:
                self.calibration.trace_boundary(self.controller, rpm=45, permille=self.aim_permille, points=poly)
                self._async_done.emit("5% 弱光沿边巡检完成，已自动关光")
            except Exception as exc:
                self._async_done.emit(f"巡检中止：{exc}")

        threading.Thread(target=_work, daemon=True, name="region-trace").start()

    def _on_async_done(self, msg: str) -> None:
        self.trace_btn.setEnabled(True)
        self.aim_btn.setChecked(False)
        self.aim_btn.setText("开启 5% 瞄准弱光")
        self.info_label.setText(msg)
        self._refresh()

    def _refresh(self) -> None:
        snap = self.controller.snapshot()
        tel = snap.get("telemetry") or {}
        try:
            cx, cy = float(tel.get("X", 0.0)), float(tel.get("Y", 0.0))
        except ValueError:
            cx, cy = 0.0, 0.0
        self.pos_label.setText(f"X {cx:.1f} · Y {cy:.1f} mm")
        aim_live = tel.get("AIM") == "1" or self.aim_btn.isChecked()
        reg = (self.calibration.snapshot().get("region") or {})
        active_poly = reg.get("polygon") if reg.get("enabled") else []
        self.canvas.set_data(active_poly, self.draft_points, self.kind, (cx, cy), aim_live)

        need = 2 if self.kind == "rect" else 3
        ready_txt = f"草稿 {len(self.draft_points)} 点（至少 {need} 点）"
        if active_poly:
            ready_txt += f" · 当前围栏 {len(active_poly)} 顶点 / {reg.get('area_mm2', 0):.0f} mm²"
        self.status_label.setText(ready_txt)

    def closeEvent(self, event) -> None:
        self._timer.stop()
        try:
            self.calibration.aim_off(self.controller)
        except Exception:
            pass
        super().closeEvent(event)

    def reject(self) -> None:
        self._timer.stop()
        try:
            self.calibration.aim_off(self.controller)
        except Exception:
            pass
        super().reject()


class MaterialHeightDialog(QDialog):
    """自动 / 手动双模定料高弹窗（支持自动多触测高、手动直锁焦面与料厚推算）。"""

    _probe_done = Signal(bool, str)

    def __init__(self, controller, calibration, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.calibration = calibration
        self.setWindowTitle("双模定料高与焦面设置")
        self.setFixedSize(860, 500)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        # 顶栏实时高度摘要
        hdr_card, hdr_lay = _card()
        hdr_row = QHBoxLayout()
        self.live_z_lbl = _label("当前 Z：— mm", "value")
        self.focus_lbl = _label("工作焦面：未设定", "zCurPill")
        self.bed_lbl = _label("空台面基准：-55.5 mm", "muted")
        self.offset_lbl = _label("焦距偏置：0.0 mm", "muted")
        hdr_row.addWidget(self.live_z_lbl)
        hdr_row.addStretch()
        hdr_row.addWidget(self.focus_lbl)
        hdr_row.addSpacing(8)
        hdr_row.addWidget(self.bed_lbl)
        hdr_row.addSpacing(8)
        hdr_row.addWidget(self.offset_lbl)
        hdr_lay.addLayout(hdr_row)
        root.addWidget(hdr_card)

        # 中部三块：A 自动测高 | B1 手动直锁 | B2 料厚推算 + 焦距偏置
        grid = QHBoxLayout()
        grid.setSpacing(10)

        # 模式 A
        card_a, lay_a = _card()
        lay_a.addWidget(_label("模式 A：自动多触测高对焦", "cardTitle"))
        lay_a.addWidget(_label("移至围栏中心执行多触轻测 Z_PROBE，叠加焦距偏置自动算出焦面并就位。", "muted", True))
        self.auto_probe_btn = _btn("执行自动测高对焦", self.run_auto_probe, "primary", 52)
        lay_a.addWidget(self.auto_probe_btn)
        lay_a.addStretch()
        grid.addWidget(card_a, 1)

        # 模式 B1
        card_b1, lay_b1 = _card()
        lay_b1.addWidget(_label("模式 B1：手动调焦直锁", "cardTitle"))
        lay_b1.addWidget(_label("微调 Z 轴到最小光斑或定焦柱贴合后，直接锁存当前 Z 为焦面。", "muted", True))
        z_row = QHBoxLayout()
        z_row.addWidget(_btn("Z +1mm", lambda: self._nudge_z(1.0), min_h=44))
        z_row.addWidget(_btn("Z -1mm", lambda: self._nudge_z(-1.0), min_h=44))
        lay_b1.addLayout(z_row)
        z_fine = QHBoxLayout()
        z_fine.addWidget(_btn("Z +0.2", lambda: self._nudge_z(0.2), min_h=38))
        z_fine.addWidget(_btn("Z -0.2", lambda: self._nudge_z(-0.2), min_h=38))
        lay_b1.addLayout(z_fine)
        self.latch_btn = _btn("将当前 Z 设为焦面", self.latch_current, "primary", 46)
        lay_b1.addWidget(self.latch_btn)
        grid.addWidget(card_b1, 1)

        # 模式 B2 + 焦距偏置
        card_b2, lay_b2 = _card()
        lay_b2.addWidget(_label("模式 B2：输入料板厚度推算", "cardTitle"))
        lay_b2.addWidget(_label("焦面 = 钳位(空台面基准 + 料厚 + 焦距偏置, -55.5..0.0)", "muted", True))
        th_row = QHBoxLayout()
        for t_mm in (1.5, 2.0, 3.0, 5.0):
            th_row.addWidget(_btn(f"{t_mm:g}mm", lambda _=False, v=t_mm: self.apply_thickness(v), min_h=40))
        lay_b2.addLayout(th_row)
        off_row = QHBoxLayout()
        off_row.addWidget(_label("焦距偏置:", "muted"))
        off_row.addWidget(_btn("-0.5", lambda: self._nudge_offset(-0.5), min_h=36))
        off_row.addWidget(_btn("+0.5", lambda: self._nudge_offset(0.5), min_h=36))
        lay_b2.addLayout(off_row)
        self.set_bed_btn = _btn("将当前 Z 设为空台面基准", self.set_current_as_bed, min_h=40)
        lay_b2.addWidget(self.set_bed_btn)
        grid.addWidget(card_b2, 1)

        root.addLayout(grid, 1)

        # 底栏
        bot = QHBoxLayout()
        self.msg_lbl = _label("提示：所有 Z 目标严格保护在 [-55.5, 0.0] mm 内", "muted", True)
        bot.addWidget(self.msg_lbl, 1)
        bot.addWidget(_btn("完成关闭", self.accept, min_h=44))
        root.addLayout(bot)

        self._probe_done.connect(self._on_probe_done)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(150)
        self._refresh()

    def _current_zm(self) -> float | None:
        tel = self.controller.snapshot().get("telemetry") or {}
        try:
            return float(tel["ZM"]) if "ZM" in tel else float(tel["ZT"]) * 12.0
        except (KeyError, ValueError):
            return None

    def _nudge_z(self, delta_mm: float) -> None:
        zm = self._current_zm()
        if zm is None:
            self.msg_lbl.setText("无法读取当前 Z 坐标")
            return
        target = max(WORK_Z_MIN_MM, min(0.0, zm + delta_mm))
        try:
            self.controller.z_goto(target, rpm=30, sync=False)
            self.msg_lbl.setText(f"已请求 Z 移动至 {target:.2f} mm")
        except Exception as exc:
            self.msg_lbl.setText(f"Z 移动受限：{exc}")

    def latch_current(self) -> None:
        try:
            h = self.calibration.latch_current_z_as_focus(self.controller)
            self.msg_lbl.setText(f"已锁存当前 Z 为工作焦面：{h['z_focus_mm']:.2f} mm")
        except CalibrationError as exc:
            self.msg_lbl.setText(str(exc))
        self._refresh()

    def apply_thickness(self, thickness_mm: float) -> None:
        try:
            h = self.calibration.set_manual_thickness(thickness_mm)
            self.msg_lbl.setText(f"已按 {thickness_mm:g} mm 料厚推算焦面：Z={h['z_focus_mm']:.2f} mm")
        except CalibrationError as exc:
            self.msg_lbl.setText(str(exc))
        self._refresh()

    def _nudge_offset(self, delta_mm: float) -> None:
        h = self.calibration.get_height_state()
        try:
            nh = self.calibration.set_focal_offset(float(h.get("focal_offset_mm", 0.0)) + delta_mm)
            self.msg_lbl.setText(f"焦距偏置已设为 {nh['focal_offset_mm']:+.1f} mm")
        except CalibrationError as exc:
            self.msg_lbl.setText(str(exc))
        self._refresh()

    def set_current_as_bed(self) -> None:
        zm = self._current_zm()
        if zm is None:
            self.msg_lbl.setText("无法读取当前 Z 坐标")
            return
        try:
            h = self.calibration.set_bed_reference(zm)
            self.msg_lbl.setText(f"已将空台面基准设为 {h['z_bed_mm']:.2f} mm")
        except CalibrationError as exc:
            self.msg_lbl.setText(str(exc))
        self._refresh()

    def run_auto_probe(self) -> None:
        self.auto_probe_btn.setEnabled(False)
        self.msg_lbl.setText("正在移至围栏中心执行多触轻测料板高度…")

        def _work():
            try:
                h = self.calibration.run_auto_probe(self.controller, move_to_focus=True)
                self._probe_done.emit(True, f"自动测高完成：工作焦面 Z={h['z_focus_mm']:.2f} mm")
            except Exception as exc:
                self._probe_done.emit(False, f"自动测高失败：{exc}")

        threading.Thread(target=_work, daemon=True, name="height-probe").start()

    def _on_probe_done(self, ok: bool, msg: str) -> None:
        self.auto_probe_btn.setEnabled(True)
        self.msg_lbl.setText(msg)
        self._refresh()

    def _refresh(self) -> None:
        zm = self._current_zm()
        self.live_z_lbl.setText(f"当前 Z：{zm:.2f} mm" if zm is not None else "当前 Z：— mm")
        h = self.calibration.get_height_state()
        zf = h.get("z_focus_mm")
        self.focus_lbl.setText(f"工作焦面：{zf:.2f} mm" if zf is not None else "工作焦面：未设定")
        self.bed_lbl.setText(f"空台面：{h.get('z_bed_mm', WORK_Z_MIN_MM):.1f} mm")
        self.offset_lbl.setText(f"焦距偏置：{h.get('focal_offset_mm', 0.0):+.1f} mm")

    def closeEvent(self, event) -> None:
        self._timer.stop()
        super().closeEvent(event)


class PrintPageWidget(QWidget):
    """RDK 1024×600 本地触控屏「打印」主页（支持待机队列态与打印运行态自动切换）。"""

    def __init__(self, hub, controller, camera=None, parent=None):
        super().__init__(parent)
        self.hub = hub
        self.controller = controller
        self.camera = camera
        self.selected_job_id: str | None = None
        self._last_jobs_sig = None
        self.timelapse_enabled: bool = False  # 严格默认关闭
        self.timelapse_interval_s: int = 5
        self._show_camera_in_run: bool = False
        self._cached_run_preview: tuple[str, tuple[int, int], QPixmap] | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(0)

        self.mode_stack = QStackedWidget()
        outer.addWidget(self.mode_stack, 1)

        self.idle_page = self._build_idle_page()
        self.run_page = self._build_run_page()
        self.mode_stack.addWidget(self.idle_page)
        self.mode_stack.addWidget(self.run_page)

    def _build_idle_page(self) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        # 左列：作业队列列表与顺序控制
        q_card, q_lay = _card()
        q_hdr = QHBoxLayout()
        q_hdr.addWidget(_label("打印作业队列", "cardTitle"))
        q_hdr.addStretch()
        self.queue_count_lbl = _label("0 项待打", "muted")
        q_hdr.addWidget(self.queue_count_lbl)
        q_lay.addLayout(q_hdr)

        self.job_list = QListWidget()
        self.job_list.currentRowChanged.connect(self._on_job_selected)
        q_lay.addWidget(self.job_list, 1)

        q_ops = QHBoxLayout()
        q_ops.setSpacing(6)
        self.up_btn = _btn("上移", lambda: self._reorder_selected(-1), min_h=40)
        self.down_btn = _btn("下移", lambda: self._reorder_selected(1), min_h=40)
        self.requeue_btn = _btn("复打", self._requeue_selected, min_h=40)
        self.del_btn = _btn("删除", self._delete_selected, min_h=40)
        for b in (self.up_btn, self.down_btn, self.requeue_btn, self.del_btn):
            q_ops.addWidget(b)
        q_lay.addLayout(q_ops)
        lay.addWidget(q_card, 4)

        # 右列：预览 + 料高/围栏摘要 + 本次延时摄影开关(默认关) + 弱光走边/开始打印
        right = QVBoxLayout()
        right.setSpacing(10)

        prev_card, prev_lay = _card()
        prev_row = QHBoxLayout()
        prev_row.setSpacing(10)
        self.preview_img = QLabel("请从左侧选择任务\n或由 PC 客户端下发 .mtjob")
        self.preview_img.setFixedSize(210, 136)
        self.preview_img.setAlignment(Qt.AlignCenter)
        self.preview_img.setStyleSheet("background:#111a20; color:#8ba1aa; border-radius:8px; font-size:12px;")
        prev_row.addWidget(self.preview_img)

        meta_col = QVBoxLayout()
        meta_col.setSpacing(4)
        self.job_title_lbl = _label("暂无选中任务", "cardTitle", True)
        self.job_meta_lbl = _label("支持 PC 端切片局域网一键下发并自动打印。", "muted", True)
        meta_col.addWidget(self.job_title_lbl)
        meta_col.addWidget(self.job_meta_lbl, 1)
        prev_row.addLayout(meta_col, 1)
        prev_lay.addLayout(prev_row)
        right.addWidget(prev_card)

        # 料高与围栏摘要卡片并排
        cal_row = QHBoxLayout()
        cal_row.setSpacing(10)

        h_card, h_lay = _card()
        h_top = QHBoxLayout()
        h_top.addWidget(_label("料高焦面", "zCardTitle"))
        h_top.addStretch()
        self.height_btn = _btn("定料高", self.open_height_dialog, min_h=34)
        h_top.addWidget(self.height_btn)
        h_lay.addLayout(h_top)
        self.height_summary_lbl = _label("焦面：未设定", "muted", True)
        h_lay.addWidget(self.height_summary_lbl)
        cal_row.addWidget(h_card, 1)

        r_card, r_lay = _card()
        r_top = QHBoxLayout()
        r_top.addWidget(_label("可打印围栏", "zCardTitle"))
        r_top.addStretch()
        self.region_btn = _btn("5% 标定", self.open_region_dialog, min_h=34)
        r_top.addWidget(self.region_btn)
        r_lay.addLayout(r_top)
        self.region_summary_lbl = _label("围栏：未设定（全工作台）", "muted", True)
        r_lay.addWidget(self.region_summary_lbl)
        cal_row.addWidget(r_card, 1)
        right.addLayout(cal_row)

        # 本次延时摄影开关（严格默认关闭）+ 间隔选择
        tl_card, tl_lay = _card()
        tl_row = QHBoxLayout()
        tl_row.setSpacing(6)
        self.tl_toggle_btn = _btn("本次延时摄影：关", self._toggle_timelapse, min_h=38)
        self.tl_toggle_btn.setCheckable(True)
        self.tl_toggle_btn.setChecked(False)
        tl_row.addWidget(self.tl_toggle_btn)

        self.tl_iv_group = QButtonGroup(self)
        self.tl_iv_buttons: dict[int, QPushButton] = {}
        for text, sec in TIMELAPSE_PRINT_INTERVALS:
            b = _btn(text, lambda _=False, s=sec: self._set_tl_interval(s), min_h=36)
            b.setCheckable(True)
            b.setChecked(sec == self.timelapse_interval_s)
            b.setEnabled(False)
            self.tl_iv_group.addButton(b)
            self.tl_iv_buttons[sec] = b
            tl_row.addWidget(b)
        tl_lay.addLayout(tl_row)
        right.addWidget(tl_card)

        # 底部主操作栏
        act_row = QHBoxLayout()
        act_row.setSpacing(10)
        self.trace_btn = _btn("5% 弱光走边", self._trace_region_quick, min_h=50)
        self.start_btn = _btn("开始打印", self.start_selected_job, "primary", 50)
        act_row.addWidget(self.trace_btn, 1)
        act_row.addWidget(self.start_btn, 2)
        right.addLayout(act_row)

        lay.addLayout(right, 6)
        return w

    def _build_run_page(self) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        # 左侧实时视觉区（2D 进度预览 ↔ H200S 实况切换）
        vis_card, vis_lay = _card()
        v_hdr = QHBoxLayout()
        self.run_vis_title = _label("实时加工轨迹视图", "cardTitle")
        v_hdr.addWidget(self.run_vis_title)
        v_hdr.addStretch()
        self.switch_vis_btn = _btn("切换实况画面", self._toggle_run_visual, min_h=36)
        v_hdr.addWidget(self.switch_vis_btn)
        vis_lay.addLayout(v_hdr)

        self.run_vis_label = QLabel("打印监控画面")
        self.run_vis_label.setAlignment(Qt.AlignCenter)
        self.run_vis_label.setStyleSheet("background:#10181c; color:#9eb7bb; border-radius:10px;")
        self.run_vis_label.setMinimumSize(460, 320)
        vis_lay.addWidget(self.run_vis_label, 1)
        lay.addWidget(vis_card, 6)

        # 右侧进度与控制列
        ctrl_card, ctrl_lay = _card()
        self.run_job_name = _label("正在打印任务", "cardTitle", True)
        self.run_state_badge = _label("打印中", "zCurPill")
        ctrl_lay.addWidget(self.run_job_name)
        ctrl_lay.addWidget(self.run_state_badge)

        self.run_progress = QProgressBar()
        self.run_progress.setRange(0, 100)
        self.run_progress.setMinimumHeight(28)
        ctrl_lay.addWidget(self.run_progress)

        self.run_stats_lbl = _label("进度：0 / 0 段\n耗时：0 s\n激光：0.0%", "muted", True)
        ctrl_lay.addWidget(self.run_stats_lbl)
        self.run_tl_lbl = _label("延时摄影：关闭", "muted", True)
        ctrl_lay.addWidget(self.run_tl_lbl)
        ctrl_lay.addStretch()

        self.pause_resume_btn = _btn("暂停打印", self._toggle_pause_resume, "stop", 54)
        self.abort_print_btn = _btn("终止打印", self._abort_print, "estop", 54)
        ctrl_lay.addWidget(self.pause_resume_btn)
        ctrl_lay.addWidget(self.abort_print_btn)
        lay.addWidget(ctrl_card, 4)
        return w

    # ======================== 交互操作 ========================

    def _toggle_timelapse(self) -> None:
        self.timelapse_enabled = bool(self.tl_toggle_btn.isChecked())
        self.tl_toggle_btn.setText("本次延时摄影：开" if self.timelapse_enabled else "本次延时摄影：关")
        for b in self.tl_iv_buttons.values():
            b.setEnabled(self.timelapse_enabled)

    def _set_tl_interval(self, sec: int) -> None:
        self.timelapse_interval_s = int(sec)

    def _toggle_run_visual(self) -> None:
        self._show_camera_in_run = not self._show_camera_in_run
        self.run_vis_title.setText("H200S 实况监控" if self._show_camera_in_run else "实时加工轨迹视图")
        self.switch_vis_btn.setText("切换轨迹视图" if self._show_camera_in_run else "切换实况画面")

    def open_region_dialog(self) -> RegionCalibDialog:
        dlg = RegionCalibDialog(self.controller, self.hub.calibration, self)
        dlg.exec()
        self.refresh()
        return dlg

    def open_height_dialog(self) -> MaterialHeightDialog:
        dlg = MaterialHeightDialog(self.controller, self.hub.calibration, self)
        dlg.exec()
        self.refresh()
        return dlg

    def _trace_region_quick(self) -> None:
        poly = self.hub.calibration.get_active_polygon()
        if not poly:
            QMessageBox.information(self, "未标定围栏", "请先点击「5% 标定」采集矩形或异形多边形范围。")
            return
        self.trace_btn.setEnabled(False)

        def _work():
            try:
                self.hub.calibration.trace_boundary(self.controller, rpm=45, permille=50)
            except Exception:
                pass
            finally:
                QTimer.singleShot(0, lambda: self.trace_btn.setEnabled(True))

        threading.Thread(target=_work, daemon=True, name="quick-trace").start()

    def _on_job_selected(self, row: int) -> None:
        item = self.job_list.item(row) if row >= 0 else None
        self.selected_job_id = item.data(Qt.UserRole) if item is not None else None
        self._refresh_selected_preview()

    def _refresh_selected_preview(self) -> None:
        job = self.hub.job_queue.get_job(self.selected_job_id) if self.selected_job_id else None
        if not job:
            self.job_title_lbl.setText("暂无选中任务")
            self.job_meta_lbl.setText("支持 PC 端切片局域网一键下发并自动打印。")
            self.preview_img.setPixmap(QPixmap())
            self.preview_img.setText("请从左侧选择任务\n或由 PC 客户端下发 .mtjob")
            return
        st_map = {"queued": "排队中", "running": "打印中", "paused": "已暂停",
                  "completed": "已完成", "aborted": "已中止", "failed": "失败"}
        mat = (job.get("material") or {}).get("name", "自定义材料")
        self.job_title_lbl.setText(f"{job['name']}  [{st_map.get(job['status'], job['status'])}]")
        b = job.get("bounds_mm") or {}
        w_mm = float(b.get("max_x", 0)) - float(b.get("min_x", 0))
        h_mm = float(b.get("max_y", 0)) - float(b.get("min_y", 0))
        self.job_meta_lbl.setText(
            f"材料：{mat} · {job.get('passes', 1)} 遍\n"
            f"尺寸：{w_mm:.1f} × {h_mm:.1f} mm · 共 {job.get('total_segments', 0)} 段\n"
            f"预计耗时：{job.get('est_seconds', 0)} 秒 · {job.get('message', '')}"
        )
        png = self.hub.job_queue.get_preview_bytes(job["job_id"])
        if png:
            pm = QPixmap()
            if pm.loadFromData(png):
                self.preview_img.setPixmap(pm.scaled(self.preview_img.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
                return
        self.preview_img.setPixmap(QPixmap())
        self.preview_img.setText("无预览图")

    def _reorder_selected(self, delta: int) -> None:
        if not self.selected_job_id:
            return
        queued = self.hub.job_queue.snapshot().get("queued") or []
        idx = next((i for i, j in enumerate(queued) if j["job_id"] == self.selected_job_id), -1)
        if idx < 0:
            return
        target = max(0, min(len(queued) - 1, idx + delta))
        if target != idx:
            try:
                self.hub.job_queue.reorder(self.selected_job_id, target)
                self._last_jobs_sig = None
                self.refresh()
            except Exception:
                pass

    def _requeue_selected(self) -> None:
        if not self.selected_job_id:
            return
        try:
            new_job = self.hub.job_queue.requeue(self.selected_job_id)
            self.selected_job_id = new_job["job_id"]
            self._last_jobs_sig = None
            self.refresh()
        except Exception as exc:
            QMessageBox.warning(self, "无法复打", str(exc))

    def _delete_selected(self) -> None:
        if not self.selected_job_id:
            return
        try:
            self.hub.job_queue.delete(self.selected_job_id)
            self.selected_job_id = None
            self._last_jobs_sig = None
            self.refresh()
        except Exception as exc:
            QMessageBox.warning(self, "无法删除", str(exc))

    def start_selected_job(self) -> bool:
        if not self.selected_job_id:
            return False
        try:
            self.hub.job_queue.start_job(
                self.selected_job_id,
                timelapse_enabled=self.timelapse_enabled,
                timelapse_interval_s=self.timelapse_interval_s,
                remote=False,
            )
            self.refresh()
            return True
        except Exception as exc:
            QMessageBox.warning(self, "无法启动打印", str(exc))
            return False

    def _toggle_pause_resume(self) -> None:
        st = (self.hub.job_queue.snapshot().get("streamer") or {}).get("status", "")
        if st in ("paused", "pausing"):
            self.hub.job_queue.resume_active()
        else:
            self.hub.job_queue.pause_active()
        self.refresh()

    def _abort_print(self) -> None:
        self.hub.job_queue.abort_active(emergency=False)
        self.refresh()

    # ======================== 100ms 刷新同步 ========================

    def refresh(self) -> None:
        jq_snap = self.hub.job_queue.snapshot()
        s_snap = jq_snap.get("streamer") or {}
        active_job = jq_snap.get("active")
        running = s_snap.get("status") in ("preparing", "prefilling", "running", "pausing", "paused", "cooldown")

        self.mode_stack.setCurrentIndex(1 if running else 0)

        # 刷新料高与围栏摘要
        cal = self.hub.calibration.snapshot()
        h = cal.get("height") or {}
        mode_names = {"auto_probe": "自动测高", "manual_direct": "手动直锁", "manual_thickness": "料厚推算"}
        zf = h.get("z_focus_mm")
        self.height_summary_lbl.setText(
            f"{mode_names.get(h.get('mode', ''), '手动')} · 焦面 {zf:.2f} mm" if zf is not None else "焦面未设定 · 点击配置"
        )
        reg = cal.get("region") or {}
        if reg.get("enabled") and reg.get("polygon"):
            k_txt = "矩形" if reg.get("kind") == "rect" else f"{len(reg['polygon'])}边形"
            self.region_summary_lbl.setText(f"{k_txt} · {reg.get('area_mm2', 0):.0f} mm²（内缩 {reg.get('inset_mm', 0):.1f}mm）")
        else:
            self.region_summary_lbl.setText("未标定（使用 280×180 全台面）")

        if running:
            self._refresh_run_view(active_job, s_snap)
            return

        # 刷新待机队列列表
        queued = jq_snap.get("queued") or []
        history = jq_snap.get("history") or []
        combined = queued + history[:10]
        self.queue_count_lbl.setText(f"{len(queued)} 待打 · {len(history)} 历史")

        sig = [(j["job_id"], j["status"], j["name"]) for j in combined]
        if sig != self._last_jobs_sig:
            self._last_jobs_sig = sig
            self.job_list.blockSignals(True)
            self.job_list.clear()
            sel_row = -1
            for i, job in enumerate(combined):
                tag = "待打" if job["status"] == "queued" else ("完成" if job["status"] == "completed" else "历史")
                item = QListWidgetItem(f"[{tag}] {job['name']}  ({job.get('total_segments', 0)}段)")
                item.setData(Qt.UserRole, job["job_id"])
                self.job_list.addItem(item)
                if job["job_id"] == self.selected_job_id:
                    sel_row = i
            if sel_row < 0 and combined:
                sel_row = 0
                self.selected_job_id = combined[0]["job_id"]
            if sel_row >= 0:
                self.job_list.setCurrentRow(sel_row)
            self.job_list.blockSignals(False)
            self._refresh_selected_preview()

        sel_job = self.hub.job_queue.get_job(self.selected_job_id) if self.selected_job_id else None
        is_queued = bool(sel_job and sel_job.get("status") == "queued")
        c_snap = self.controller.snapshot()
        can_start = is_queued and c_snap.get("connection") == "ready" and not c_snap.get("inhibited")
        self.start_btn.setEnabled(can_start)
        self.up_btn.setEnabled(is_queued)
        self.down_btn.setEnabled(is_queued)
        self.requeue_btn.setEnabled(bool(sel_job and not is_queued))
        self.del_btn.setEnabled(bool(sel_job))

    def _refresh_run_view(self, active_job: dict | None, s_snap: dict) -> None:
        self.run_job_name.setText(s_snap.get("job_name") or (active_job["name"] if active_job else "打印任务"))
        st_map = {
            "preparing": "准备中（料高/排烟）",
            "prefilling": "预填充队列…",
            "running": "激光打印中",
            "pausing": "正在暂停…",
            "paused": "已暂停（激光已关）",
            "cooldown": f"延时排烟冷却（{s_snap.get('fan_cooldown_remaining_s', 0)}s）",
        }
        st = s_snap.get("status", "running")
        self.run_state_badge.setText(st_map.get(st, st))
        pct = int(round(float(s_snap.get("progress_pct", 0.0))))
        self.run_progress.setValue(max(0, min(100, pct)))

        tel = self.controller.snapshot().get("telemetry") or {}
        laser_pct = int(tel.get("LASER", "0") or 0) / 10.0
        self.run_stats_lbl.setText(
            f"进度：{s_snap.get('completed_segments', 0)} / {s_snap.get('total_segments', 0)} 段 ({pct}%)\n"
            f"已耗时：{s_snap.get('elapsed_s', 0):.0f} s · 队列空位：{s_snap.get('queue_free', 0)}\n"
            f"位置：X {tel.get('X', '—')} · Y {tel.get('Y', '—')} · 激光 {laser_pct:.1f}%"
        )
        if s_snap.get("timelapse_enabled"):
            warn = s_snap.get("timelapse_warning", "")
            iv = s_snap.get("timelapse_interval_s", 5)
            tl_text = f"延时摄影：告警 - {warn}" if warn else f"延时摄影：开启（每 {iv}s）"
            self.run_tl_lbl.setText(tl_text)
        else:
            self.run_tl_lbl.setText("延时摄影：本次关闭")

        self.pause_resume_btn.setText("继续打印" if st in ("paused", "pausing") else "暂停打印")
        self.pause_resume_btn.setEnabled(st in ("running", "paused", "pausing"))

        # 实时画面（H200S 预览或任务轨迹图）
        if self._show_camera_in_run and self.camera is not None:
            frame = self.camera.latest_preview()
            if frame is not None:
                rgb, fw, fh, _ = frame
                img = QImage(rgb, fw, fh, fw * 3, QImage.Format_RGB888).copy()
                pm = QPixmap.fromImage(img)
                self.run_vis_label.setPixmap(pm.scaled(self.run_vis_label.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))
                return
            self.run_vis_label.setText("等待摄像头画面…")
        else:
            jid = s_snap.get("job_uuid", "")
            sz = self.run_vis_label.size()
            sz_key = (sz.width(), sz.height())
            if jid and self._cached_run_preview and self._cached_run_preview[0] == jid and self._cached_run_preview[1] == sz_key:
                self.run_vis_label.setPixmap(self._cached_run_preview[2])
                return
            png = self.hub.job_queue.get_preview_bytes(jid) if jid else None
            if png:
                pm = QPixmap()
                if pm.loadFromData(png):
                    scaled = pm.scaled(sz, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    self._cached_run_preview = (jid, sz_key, scaled)
                    self.run_vis_label.setPixmap(scaled)
                    return
            self.run_vis_label.setText("实时轨迹预览")
