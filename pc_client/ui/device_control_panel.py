"""PC 端远程设备控制与局域网打印板（安全围栏）范围调节面板（网页工业控制台风格）。"""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from pc_client import ensure_shared_mt_job
from pc_client.ui.theme import ACCENT_GREEN, BG_INPUT, BORDER_SUBTLE, FONT_MONO, TEXT_MUTED, TEXT_PRIMARY, TEXT_SECONDARY


class DeviceControlPanel(QWidget):
    """局域网 PC 远程控制面板（网页同款 8 向方向盘、步距胶囊、Z 轴直达、回零、外设与安全围栏调节）。"""

    remoteNotice = Signal(str)
    regionPreviewRequested = Signal(object, str)  # (polygon | None, kind)
    fenceEditToggled = Signal(bool, str)  # (enabled, kind)
    regionSyncedFromDevice = Signal(object)  # polygon | None

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client
        self.mt_job = ensure_shared_mt_job()
        self._syncing_region = False
        self._custom_polygon: list[list[float]] | None = None
        self._region_kind: str = "rect"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        body = QWidget()
        body.setMinimumWidth(0)
        lay = QVBoxLayout(body)
        lay.setContentsMargins(4, 10, 10, 6)
        lay.setSpacing(8)

        # ======================== 1. 实时状态概览条 ========================
        st_box = QGroupBox("设备实时遥测")
        st_lay = QVBoxLayout(st_box)
        st_lay.setSpacing(4)
        self.pos_lbl = QLabel("坐标：X --  Y --  Z -- mm")
        self.pos_lbl.setStyleSheet(
            f"font-weight:700; color:{ACCENT_GREEN}; font-family:{FONT_MONO}; font-size:13px;"
        )
        self.flags_lbl = QLabel("状态：未连接 · 回零 X:-- Y:-- Z:-- · 风扇:-- · 温度:--")
        self.flags_lbl.setWordWrap(True)
        self.flags_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        st_lay.addWidget(self.pos_lbl)
        st_lay.addWidget(self.flags_lbl)
        lay.addWidget(st_box)

        # ======================== 2. XY / Z 远程运动控制（复刻网页 pane-xyz） ========================
        jog_box = QGroupBox("XYZ 方向盘与远程外设")
        jog_lay = QVBoxLayout(jog_box)
        jog_lay.setSpacing(8)

        # 步距胶囊按钮 + 兼容 step_combo + 转速
        step_row = QHBoxLayout()
        step_row.setSpacing(4)
        step_lbl = QLabel("步距")
        step_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        step_row.addWidget(step_lbl)

        self.step_combo = QComboBox()
        self._step_pills: list[QPushButton] = []
        self._step_pill_group = QButtonGroup(self)
        self._step_pill_group.setExclusive(True)
        step_vals = (0.5, 1.0, 5.0, 10.0, 25.0)
        for idx, v in enumerate(step_vals):
            self.step_combo.addItem(f"{v:g} mm", v)
            pill = QPushButton(f"{v:g}")
            pill.setCheckable(True)
            pill.setProperty("stepPill", True)
            if idx == 2:
                pill.setChecked(True)
            pill.clicked.connect(lambda _=False, i=idx: self._select_step_index(i))
            self._step_pill_group.addButton(pill, idx)
            self._step_pills.append(pill)
            step_row.addWidget(pill)
        self.step_combo.setCurrentIndex(2)  # 默认 5 mm
        self.step_combo.currentIndexChanged.connect(self._sync_step_pills_from_combo)
        self.step_combo.setVisible(False)

        mm_lbl = QLabel("mm")
        mm_lbl.setStyleSheet(f"color:{TEXT_MUTED}; font-size:11px;")
        step_row.addWidget(mm_lbl)
        step_row.addStretch()

        rpm_lbl = QLabel("转速")
        rpm_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        step_row.addWidget(rpm_lbl)
        self.jog_rpm_spin = QSpinBox()
        self.jog_rpm_spin.setRange(10, 180)
        self.jog_rpm_spin.setValue(45)
        self.jog_rpm_spin.setSuffix(" RPM")
        self.jog_rpm_spin.setMinimumWidth(86)
        step_row.addWidget(self.jog_rpm_spin)
        jog_lay.addLayout(step_row)

        # 左：3×3 8 向方向盘 | 右：Z 轴升降与快捷回零
        pad_split = QHBoxLayout()
        pad_split.setSpacing(10)

        pad = QGridLayout()
        pad.setSpacing(6)
        self.btn_ul = QPushButton("↖")
        self.btn_y_neg = QPushButton("↑ Y-")
        self.btn_ur = QPushButton("↗")
        self.btn_x_neg = QPushButton("← X-")
        self.btn_stop = QPushButton("停 STOP")
        self.btn_x_pos = QPushButton("→ X+")
        self.btn_dl = QPushButton("↙")
        self.btn_y_pos = QPushButton("↓ Y+")
        self.btn_dr = QPushButton("↘")

        for b in (self.btn_ul, self.btn_y_neg, self.btn_ur, self.btn_x_neg, self.btn_x_pos, self.btn_dl, self.btn_y_pos, self.btn_dr):
            b.setProperty("jogBtn", "true")
            b.setMinimumWidth(0)
        self.btn_stop.setProperty("jogBtn", "home")
        self.btn_stop.setMinimumWidth(0)

        self.btn_ul.clicked.connect(lambda: self._step_xy(-1.0, -1.0))
        self.btn_y_neg.clicked.connect(lambda: self._step_xy(0.0, -1.0))
        self.btn_ur.clicked.connect(lambda: self._step_xy(1.0, -1.0))
        self.btn_x_neg.clicked.connect(lambda: self._step_xy(-1.0, 0.0))
        self.btn_stop.clicked.connect(lambda: self._call_bg(lambda: self.client.jog("stop"), "已发送平稳停止"))
        self.btn_x_pos.clicked.connect(lambda: self._step_xy(1.0, 0.0))
        self.btn_dl.clicked.connect(lambda: self._step_xy(-1.0, 1.0))
        self.btn_y_pos.clicked.connect(lambda: self._step_xy(0.0, 1.0))
        self.btn_dr.clicked.connect(lambda: self._step_xy(1.0, 1.0))

        pad.addWidget(self.btn_ul, 0, 0)
        pad.addWidget(self.btn_y_neg, 0, 1)
        pad.addWidget(self.btn_ur, 0, 2)
        pad.addWidget(self.btn_x_neg, 1, 0)
        pad.addWidget(self.btn_stop, 1, 1)
        pad.addWidget(self.btn_x_pos, 1, 2)
        pad.addWidget(self.btn_dl, 2, 0)
        pad.addWidget(self.btn_y_pos, 2, 1)
        pad.addWidget(self.btn_dr, 2, 2)
        pad_split.addLayout(pad, 3)

        # 右侧 Z 轴控制盒
        z_col = QVBoxLayout()
        z_col.setSpacing(6)
        z_card = QFrame()
        z_card.setObjectName("kvCell")
        z_card_lay = QVBoxLayout(z_card)
        z_card_lay.setContentsMargins(6, 6, 6, 6)
        z_card_lay.setSpacing(6)
        z_title = QLabel("Z 轴升降")
        z_title.setAlignment(Qt.AlignCenter)
        z_title.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        z_card_lay.addWidget(z_title)

        self.btn_z_up = QPushButton("Z↑ 上升")
        self.btn_z_dn = QPushButton("Z↓ 下降")
        for b in (self.btn_z_up, self.btn_z_dn):
            b.setProperty("jogBtn", "true")
            b.setMinimumHeight(44)
        self.btn_z_up.clicked.connect(lambda: self._step_z(1.0))
        self.btn_z_dn.clicked.connect(lambda: self._step_z(-1.0))
        z_card_lay.addWidget(self.btn_z_up)
        z_card_lay.addWidget(self.btn_z_dn)
        z_col.addWidget(z_card, 1)
        pad_split.addLayout(z_col, 2)
        jog_lay.addLayout(pad_split)

        # 定点 GOTO XY / GOTO Z
        goto_row = QHBoxLayout()
        goto_row.setSpacing(5)
        self.goto_x_spin = QDoubleSpinBox()
        self.goto_x_spin.setRange(0.0, 280.0)
        self.goto_x_spin.setPrefix("X ")
        self.goto_x_spin.setValue(50.0)
        self.goto_y_spin = QDoubleSpinBox()
        self.goto_y_spin.setRange(0.0, 180.0)
        self.goto_y_spin.setPrefix("Y ")
        self.goto_y_spin.setValue(50.0)
        self.goto_xy_btn = QPushButton("前往 XY")
        self.goto_xy_btn.setProperty("btnVariant", "primarySm")
        self.goto_xy_btn.clicked.connect(self._goto_xy)
        for ctl in (self.goto_x_spin, self.goto_y_spin, self.goto_xy_btn):
            ctl.setMinimumWidth(0)
        goto_row.addWidget(self.goto_x_spin, 2)
        goto_row.addWidget(self.goto_y_spin, 2)
        goto_row.addWidget(self.goto_xy_btn, 1)
        jog_lay.addLayout(goto_row)

        zgoto_row = QHBoxLayout()
        zgoto_row.setSpacing(5)
        self.goto_z_spin = QDoubleSpinBox()
        self.goto_z_spin.setRange(-56.0, 0.0)
        self.goto_z_spin.setPrefix("Z ")
        self.goto_z_spin.setSuffix(" mm")
        self.goto_z_spin.setValue(0.0)
        self.goto_z_btn = QPushButton("前往 Z")
        self.goto_z_btn.setProperty("btnVariant", "primarySm")
        self.goto_z_btn.clicked.connect(self._goto_z)
        self.set_bed_btn = QPushButton("重置台面基准(-56mm)")
        self.set_bed_btn.setProperty("btnVariant", "ghost")
        self.set_bed_btn.setToolTip("将空台面基准重置为 -56.0 mm 并清零焦距偏置")
        self.set_bed_btn.clicked.connect(
            lambda: self._call_bg(
                lambda: self.client.calibration_height("set_bed"),
                "已重置空台面基准为 -56.0 mm 并清零偏置",
            )
        )
        for ctl in (self.goto_z_spin, self.goto_z_btn, self.set_bed_btn):
            ctl.setMinimumWidth(0)
        zgoto_row.addWidget(self.goto_z_spin, 2)
        zgoto_row.addWidget(self.goto_z_btn, 1)
        zgoto_row.addWidget(self.set_bed_btn, 2)
        jog_lay.addLayout(zgoto_row)

        # 回零与外设快捷键
        ops = QGridLayout()
        ops.setSpacing(5)
        self.home_all_btn = QPushButton("一键回零 XYZ")
        self.home_all_btn.setProperty("btnVariant", "primarySm")
        self.home_all_btn.clicked.connect(lambda: self._call_bg(lambda: self.client.jog("home_all"), "已启动 XYZ 一键回零"))
        self.home_xy_btn = QPushButton("仅 XY 回零")
        self.home_xy_btn.setProperty("btnVariant", "ghost")
        self.home_xy_btn.clicked.connect(
            lambda: self._call_bg(lambda: self.client.jog("home_xy", axes="XY"), "已启动 XY 回零")
        )
        self.home_z_btn = QPushButton("仅 Z 回零")
        self.home_z_btn.setProperty("btnVariant", "ghost")
        self.home_z_btn.clicked.connect(lambda: self._call_bg(lambda: self.client.jog("home_z"), "已启动 Z 回零"))
        self.unlock_btn = QPushButton("解除急停/解锁")
        self.unlock_btn.setProperty("btnVariant", "ghost")
        self.unlock_btn.clicked.connect(lambda: self._call_bg(lambda: self.client.jog("unlock"), "已尝试解除急停锁定"))
        self.fan_btn = QPushButton("排烟风扇：关")
        self.fan_btn.setCheckable(True)
        self.fan_btn.setProperty("btnVariant", "ghost")
        self.fan_btn.clicked.connect(self._toggle_fan)
        self.aim_btn = QPushButton("5% 弱光定位：关")
        self.aim_btn.setCheckable(True)
        self.aim_btn.setProperty("btnVariant", "ghost")
        self.aim_btn.clicked.connect(self._toggle_aim)

        for b in (self.home_all_btn, self.home_xy_btn, self.home_z_btn, self.fan_btn, self.aim_btn, self.unlock_btn):
            b.setMinimumWidth(0)
        ops.addWidget(self.home_all_btn, 0, 0)
        ops.addWidget(self.home_xy_btn, 0, 1)
        ops.addWidget(self.home_z_btn, 0, 2)
        ops.addWidget(self.fan_btn, 1, 0)
        ops.addWidget(self.aim_btn, 1, 1)
        ops.addWidget(self.unlock_btn, 1, 2)
        jog_lay.addLayout(ops)
        lay.addWidget(jog_box)

        # ======================== 3. 局域网调节打印板（安全围栏）范围 ========================
        reg_box = QGroupBox("打印板安全围栏调节（同步 RDK）")
        reg_lay = QVBoxLayout(reg_box)
        reg_lay.setSpacing(6)

        edit_row = QHBoxLayout()
        edit_row.setSpacing(6)
        self.edit_fence_btn = QPushButton("在画布上拖拽调节围栏")
        self.edit_fence_btn.setCheckable(True)
        self.edit_fence_btn.setMinimumWidth(0)
        self.edit_fence_btn.clicked.connect(self._on_edit_fence_toggled)
        self.full_bed_btn = QPushButton("铺满全板")
        self.full_bed_btn.setProperty("btnVariant", "ghost")
        self.full_bed_btn.setMinimumWidth(0)
        self.full_bed_btn.clicked.connect(self._set_full_bed_rect)
        edit_row.addWidget(self.edit_fence_btn, 2)
        edit_row.addWidget(self.full_bed_btn, 1)
        reg_lay.addLayout(edit_row)

        rg = QGridLayout()
        rg.setSpacing(5)
        self.reg_x0 = QDoubleSpinBox()
        self.reg_x0.setRange(0.0, 275.0)
        self.reg_x0.setPrefix("X起 ")
        self.reg_x0.setValue(20.0)
        self.reg_x1 = QDoubleSpinBox()
        self.reg_x1.setRange(5.0, 280.0)
        self.reg_x1.setPrefix("X止 ")
        self.reg_x1.setValue(260.0)
        self.reg_y0 = QDoubleSpinBox()
        self.reg_y0.setRange(0.0, 175.0)
        self.reg_y0.setPrefix("Y起 ")
        self.reg_y0.setValue(20.0)
        self.reg_y1 = QDoubleSpinBox()
        self.reg_y1.setRange(5.0, 180.0)
        self.reg_y1.setPrefix("Y止 ")
        self.reg_y1.setValue(160.0)
        self.reg_inset = QDoubleSpinBox()
        self.reg_inset.setRange(0.0, 20.0)
        self.reg_inset.setSingleStep(0.5)
        self.reg_inset.setPrefix("安全内缩 ")
        self.reg_inset.setSuffix(" mm")
        for sp in (self.reg_x0, self.reg_x1, self.reg_y0, self.reg_y1, self.reg_inset):
            sp.setMinimumWidth(0)
        for sp in (self.reg_x0, self.reg_x1, self.reg_y0, self.reg_y1):
            sp.valueChanged.connect(self._on_rect_spin_changed)
        rg.addWidget(self.reg_x0, 0, 0)
        rg.addWidget(self.reg_x1, 0, 1)
        rg.addWidget(self.reg_y0, 1, 0)
        rg.addWidget(self.reg_y1, 1, 1)
        rg.addWidget(self.reg_inset, 2, 0, 1, 2)
        reg_lay.addLayout(rg)

        self.reg_summary_lbl = QLabel("当前围栏：未读取（可拖拽画布绿色角点或直接改坐标后点「保存到设备」）")
        self.reg_summary_lbl.setWordWrap(True)
        self.reg_summary_lbl.setStyleSheet(f"color:{TEXT_SECONDARY}; font-size:11px;")
        reg_lay.addWidget(self.reg_summary_lbl)

        r_ops = QGridLayout()
        r_ops.setSpacing(5)
        self.read_reg_btn = QPushButton("从设备读取")
        self.read_reg_btn.setProperty("btnVariant", "ghost")
        self.read_reg_btn.clicked.connect(self.load_region_from_device)
        self.save_reg_btn = QPushButton("保存打印板范围到设备")
        self.save_reg_btn.setObjectName("primary")
        self.save_reg_btn.clicked.connect(self.save_region_to_device)
        self.clear_reg_btn = QPushButton("清除围栏（恢复 280×180）")
        self.clear_reg_btn.setProperty("btnVariant", "dangerSm")
        self.clear_reg_btn.clicked.connect(self.clear_region_on_device)
        self.rec_pt_btn = QPushButton("光头采点")
        self.rec_pt_btn.setProperty("btnVariant", "ghost")
        self.rec_pt_btn.clicked.connect(
            lambda: self._call_bg(lambda: self.client.calibration_region("record_point"), "已采集当前激光头为围栏角点")
        )
        self.commit_pts_btn = QPushButton("闭合采点")
        self.commit_pts_btn.setProperty("btnVariant", "ghost")
        self.commit_pts_btn.clicked.connect(
            lambda: self._call_bg(
                lambda: self.client.calibration_region("commit", inset_mm=self.reg_inset.value()),
                "已闭合保存采点围栏",
            )
        )
        self.trace_reg_btn = QPushButton("5% 沿边巡检")
        self.trace_reg_btn.setProperty("btnVariant", "ghost")
        self.trace_reg_btn.clicked.connect(
            lambda: self._call_bg(lambda: self.client.calibration_region("trace_boundary"), "沿边巡检完成")
        )

        for b in (
            self.read_reg_btn,
            self.save_reg_btn,
            self.rec_pt_btn,
            self.commit_pts_btn,
            self.trace_reg_btn,
            self.clear_reg_btn,
        ):
            b.setMinimumWidth(0)
        r_ops.addWidget(self.read_reg_btn, 0, 0)
        r_ops.addWidget(self.save_reg_btn, 0, 1, 1, 2)
        r_ops.addWidget(self.rec_pt_btn, 1, 0)
        r_ops.addWidget(self.commit_pts_btn, 1, 1)
        r_ops.addWidget(self.trace_reg_btn, 1, 2)
        r_ops.addWidget(self.clear_reg_btn, 2, 0, 1, 3)
        reg_lay.addLayout(r_ops)

        lay.addWidget(reg_box)
        lay.addStretch(1)

        scroll.setWidget(body)
        outer.addWidget(scroll)

    # ======================== 步距胶囊与 step_combo 联动 ========================

    def _select_step_index(self, idx: int) -> None:
        if 0 <= idx < self.step_combo.count():
            self.step_combo.setCurrentIndex(idx)

    def _sync_step_pills_from_combo(self, idx: int) -> None:
        if 0 <= idx < len(self._step_pills):
            self._step_pills[idx].setChecked(True)

    # ======================== 后台指令封装 ========================

    def _call_bg(self, fn, ok_msg: str, on_done=None) -> None:
        def _run():
            try:
                res = fn()
                self.remoteNotice.emit(ok_msg)
                if on_done is not None:
                    on_done(res)
            except Exception as exc:
                self.remoteNotice.emit(f"远程操作失败：{exc}")

        threading.Thread(target=_run, daemon=True, name="pc-dev-ctrl").start()

    def _step_xy(self, sx: float, sy: float) -> None:
        dist = float(self.step_combo.currentData() or 5.0)
        rpm = int(self.jog_rpm_spin.value())
        dx, dy = sx * dist, sy * dist
        self._call_bg(lambda: self.client.jog("step", dx=dx, dy=dy, rpm=rpm), f"点动 dX={dx:g} dY={dy:g} mm")

    def _step_z(self, sign: float) -> None:
        dist = float(self.step_combo.currentData() or 5.0)
        dz = sign * min(dist, 10.0)
        self._call_bg(lambda: self.client.jog("z_step", dz_mm=dz, rpm=35), f"Z 轴点动 {dz:+g} mm")

    def _goto_xy(self) -> None:
        x, y = self.goto_x_spin.value(), self.goto_y_spin.value()
        rpm = int(self.jog_rpm_spin.value())
        self._call_bg(lambda: self.client.jog("goto", x=x, y=y, rpm=rpm), f"正在前往 X={x:.1f} Y={y:.1f} mm")

    def _goto_z(self) -> None:
        z = self.goto_z_spin.value()
        self._call_bg(lambda: self.client.jog("z_goto", z_mm=z, rpm=35), f"正在移动 Z={z:.2f} mm")

    def _toggle_fan(self) -> None:
        want = self.fan_btn.isChecked()
        self.fan_btn.setText("排烟风扇：开" if want else "排烟风扇：关")
        self._call_bg(lambda: self.client.jog("fan", enabled=want), "排烟风扇已开启" if want else "排烟风扇已关闭")

    def _toggle_aim(self) -> None:
        want = self.aim_btn.isChecked()
        self.aim_btn.setText("5% 弱光定位：开" if want else "5% 弱光定位：关")
        self._call_bg(
            lambda: self.client.jog("laser", permille=50 if want else 0),
            "5% 安全弱光定位已开启" if want else "弱光定位已关闭",
        )

    # ======================== 围栏双向联动 ========================

    def current_region_points(self) -> list[list[float]]:
        if self._region_kind == "polygon" and self._custom_polygon and len(self._custom_polygon) >= 3:
            return [list(p) for p in self._custom_polygon]
        x0, x1 = sorted((self.reg_x0.value(), self.reg_x1.value()))
        y0, y1 = sorted((self.reg_y0.value(), self.reg_y1.value()))
        if x1 - x0 < 5.0:
            x1 = min(280.0, x0 + 5.0)
        if y1 - y0 < 5.0:
            y1 = min(180.0, y0 + 5.0)
        return self.mt_job.normalize_rect((x0, y0), (x1, y1))

    def _on_edit_fence_toggled(self) -> None:
        enabled = self.edit_fence_btn.isChecked()
        self.edit_fence_btn.setText("退出围栏拖拽编辑" if enabled else "在画布上拖拽调节围栏")
        self.fenceEditToggled.emit(enabled, self._region_kind)

    def set_fence_edit_checked(self, checked: bool) -> None:
        self.edit_fence_btn.blockSignals(True)
        self.edit_fence_btn.setChecked(bool(checked))
        self.edit_fence_btn.setText("退出围栏拖拽编辑" if checked else "在画布上拖拽调节围栏")
        self.edit_fence_btn.blockSignals(False)

    def _set_full_bed_rect(self) -> None:
        self._region_kind = "rect"
        self._custom_polygon = None
        self._syncing_region = True
        self.reg_x0.setValue(0.0)
        self.reg_y0.setValue(0.0)
        self.reg_x1.setValue(280.0)
        self.reg_y1.setValue(180.0)
        self._syncing_region = False
        self._emit_rect_preview()

    def _on_rect_spin_changed(self) -> None:
        if self._syncing_region:
            return
        self._region_kind = "rect"
        self._custom_polygon = None
        self._emit_rect_preview()

    def _emit_rect_preview(self) -> None:
        pts = self.current_region_points()
        w = max(p[0] for p in pts) - min(p[0] for p in pts)
        h = max(p[1] for p in pts) - min(p[1] for p in pts)
        self.reg_summary_lbl.setText(f"草稿围栏：矩形 {w:.1f}×{h:.1f} mm（未保存到设备，点击「保存打印板范围到设备」生效）")
        self.regionPreviewRequested.emit(pts, "rect")

    def sync_region_from_canvas(self, polygon: list[list[float]] | None, kind: str = "rect") -> None:
        if not polygon or len(polygon) < 3:
            return
        self._region_kind = kind
        self._custom_polygon = [list(p) for p in polygon] if kind == "polygon" else None
        xs = [float(p[0]) for p in polygon]
        ys = [float(p[1]) for p in polygon]
        self._syncing_region = True
        self.reg_x0.setValue(round(min(xs), 1))
        self.reg_x1.setValue(round(max(xs), 1))
        self.reg_y0.setValue(round(min(ys), 1))
        self.reg_y1.setValue(round(max(ys), 1))
        self._syncing_region = False
        w, h = max(xs) - min(xs), max(ys) - min(ys)
        self.reg_summary_lbl.setText(f"已拖拽调整（{len(polygon)} 点，{w:.1f}×{h:.1f} mm），点击「保存打印板范围到设备」同步 RDK")

    def load_region_from_device(self) -> None:
        def _do():
            res = self.client.get_region()
            reg = res.get("region") or {}
            poly = reg.get("polygon") if reg.get("enabled") else None
            self.regionSyncedFromDevice.emit(poly)
            return res

        self._call_bg(_do, "已从 RDK 读取当前打印板围栏")

    def save_region_to_device(self) -> None:
        pts = self.current_region_points()
        kind = self._region_kind
        inset = round(self.reg_inset.value(), 2)

        def _do():
            res = self.client.set_region_polygon(pts, kind=kind, inset_mm=inset)
            poly = res.get("polygon") if isinstance(res, dict) else pts
            self.regionSyncedFromDevice.emit(poly)
            return res

        self._call_bg(_do, f"打印板围栏已同步保存至 RDK（{len(pts)} 顶点，内缩 {inset:.1f} mm）")

    def clear_region_on_device(self) -> None:
        def _do():
            res = self.client.calibration_region("clear_region")
            self.regionSyncedFromDevice.emit(None)
            return res

        self._call_bg(_do, "已清除设备打印板围栏（恢复全幅面 280×180 mm）")

    # ======================== WS 实时状态刷新 ========================

    def update_from_status(self, data: dict) -> None:
        dev = data.get("device") or {}
        tel = dev.get("telemetry") or {}
        conn = dev.get("connection", "disconnected")
        x = tel.get("X", "--")
        y = tel.get("Y", "--")
        z = tel.get("ZM", tel.get("Z", "--"))
        temp = tel.get("TEMP", "--")
        xh, yh, zh = tel.get("XH", "?"), tel.get("YH", "?"), tel.get("ZH", "?")
        fan = "开" if str(tel.get("FAN", "0")) == "1" else "关"
        aim = "开" if str(tel.get("AIM", "0")) == "1" else "关"
        self.pos_lbl.setText(f"坐标：X {x}  Y {y}  Z {z} mm")
        self.flags_lbl.setText(f"连接:{conn} · 回零 X:{xh} Y:{yh} Z:{zh} · 风扇:{fan} · 弱光:{aim} · 温度:{temp}°C")

        if not self.fan_btn.isDown():
            self.fan_btn.blockSignals(True)
            self.fan_btn.setChecked(fan == "开")
            self.fan_btn.setText(f"排烟风扇：{fan}")
            self.fan_btn.blockSignals(False)
        if not self.aim_btn.isDown():
            self.aim_btn.blockSignals(True)
            self.aim_btn.setChecked(aim == "开")
            self.aim_btn.setText(f"5% 弱光定位：{aim}")
            self.aim_btn.blockSignals(False)

        # 未处于画布围栏编辑模式时同步设备端真实围栏数值
        if not self.edit_fence_btn.isChecked():
            reg = (data.get("calibration") or {}).get("region") or {}
            poly = reg.get("polygon") if reg.get("enabled") else None
            if poly and len(poly) >= 3:
                xs = [float(p[0]) for p in poly]
                ys = [float(p[1]) for p in poly]
                self._syncing_region = True
                self.reg_x0.setValue(round(min(xs), 1))
                self.reg_x1.setValue(round(max(xs), 1))
                self.reg_y0.setValue(round(min(ys), 1))
                self.reg_y1.setValue(round(max(ys), 1))
                self._syncing_region = False
                self.reg_summary_lbl.setText(
                    f"设备围栏已启用：{len(poly)} 顶点，范围 X[{min(xs):.1f}..{max(xs):.1f}] × Y[{min(ys):.1f}..{max(ys):.1f}] mm"
                )
            else:
                self.reg_summary_lbl.setText("设备当前未设置围栏（默认全幅面 280×180 mm，可点上方按钮拖拽框选）")
