"""PC 端实时摄像头监控窗格（流畅 10fps / 高清 2fps 切换、抓拍设画布底图与 5% 远程标点/调焦联动）。"""
from __future__ import annotations

import threading

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class CameraMonitorPanel(QWidget):
    """实时 H200S MJPEG 监控窗格 + 远程 5% 标点与手动调焦工具栏。"""

    frameArrived = Signal(bytes)
    statusChanged = Signal(str)
    underlayRequested = Signal(bytes)
    remoteNotice = Signal(str)

    def __init__(self, client, parent=None):
        super().__init__(parent)
        self.client = client
        self._worker = None
        self._last_jpeg: bytes = b""

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(8)

        # 顶栏：流畅/高清切换 + 开关流 + 抓拍设为画布底图
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.stream_btn = QPushButton("开启实况流")
        self.stream_btn.setCheckable(True)
        self.stream_btn.clicked.connect(self.toggle_stream)
        bar.addWidget(self.stream_btn)

        self.mode_group = QButtonGroup(self)
        self.live_btn = QPushButton("流畅 10fps")
        self.hd_btn = QPushButton("高清 2fps")
        for b, m in ((self.live_btn, "live"), (self.hd_btn, "hd")):
            b.setCheckable(True)
            self.mode_group.addButton(b)
            b.clicked.connect(lambda _=False, mode=m: self.set_mode(mode))
            bar.addWidget(b)
        self.live_btn.setChecked(True)

        self.underlay_btn = QPushButton("抓拍设为画布底图")
        self.underlay_btn.clicked.connect(self.capture_to_underlay)
        bar.addWidget(self.underlay_btn)
        root.addLayout(bar)

        # 画面显示区
        self.video_label = QLabel("点击「开启实况流」查看 RDK H200S 实时画面\n（流畅 640×360@10fps / 高清 720P@2fps）")
        self.video_label.setAlignment(Qt.AlignCenter)
        self.video_label.setMinimumSize(360, 220)
        self.video_label.setStyleSheet("background:#0b1120; color:#94a3b8; border:1px solid #334155; border-radius:8px;")
        root.addWidget(self.video_label, 1)

        self.status_lbl = QLabel("摄像头流未启动")
        self.status_lbl.setStyleSheet("color:#94a3b8; font-size:12px;")
        root.addWidget(self.status_lbl)

        # 远程辅助 5% 标点与手动微调栏
        aux = QGridLayout()
        aux.setSpacing(6)
        self.aim_btn = QPushButton("5% 瞄准开")
        self.aim_btn.setCheckable(True)
        self.aim_btn.clicked.connect(self._toggle_aim)
        self.rec_pt_btn = QPushButton("记录围栏顶点")
        self.rec_pt_btn.clicked.connect(lambda: self._call_bg(lambda: self.client.calibration_region("record_point"), "已记录围栏顶点"))
        self.commit_reg_btn = QPushButton("闭合保存围栏")
        self.commit_reg_btn.clicked.connect(lambda: self._call_bg(lambda: self.client.calibration_region("commit"), "已闭合保存围栏"))
        self.trace_btn = QPushButton("5% 沿边巡检")
        self.trace_btn.clicked.connect(lambda: self._call_bg(lambda: self.client.calibration_region("trace_boundary"), "沿边巡检完成"))

        self.set_bed_btn = QPushButton("重置基准(-56mm)")
        self.set_bed_btn.clicked.connect(lambda: self._call_bg(lambda: self.client.calibration_height("set_bed"), "已重置空台面基准为 -56.0 mm 并清零偏置"))
        self.latch_z_btn = QPushButton("锁存当前 Z 焦面")
        self.latch_z_btn.clicked.connect(lambda: self._call_bg(lambda: self.client.calibration_height("latch_current"), "已锁存当前 Z 为焦面"))
        self.step_xm = QPushButton("X-5mm")
        self.step_xm.clicked.connect(lambda: self._call_bg(lambda: self.client.jog("step", dx=-5, dy=0, rpm=45), "X -5mm"))
        self.step_xp = QPushButton("X+5mm")
        self.step_xp.clicked.connect(lambda: self._call_bg(lambda: self.client.jog("step", dx=5, dy=0, rpm=45), "X +5mm"))

        aux.addWidget(self.aim_btn, 0, 0)
        aux.addWidget(self.rec_pt_btn, 0, 1)
        aux.addWidget(self.commit_reg_btn, 0, 2)
        aux.addWidget(self.trace_btn, 0, 3)
        aux.addWidget(self.set_bed_btn, 1, 0)
        aux.addWidget(self.latch_z_btn, 1, 1)
        aux.addWidget(self.step_xm, 1, 2)
        aux.addWidget(self.step_xp, 1, 3)
        root.addLayout(aux)

        self.frameArrived.connect(self._on_frame_ui)
        self.statusChanged.connect(self.status_lbl.setText)

    def _call_bg(self, fn, ok_msg: str) -> None:
        def _run():
            try:
                fn()
                self.remoteNotice.emit(ok_msg)
            except Exception as exc:
                self.remoteNotice.emit(f"远程操作失败：{exc}")

        threading.Thread(target=_run, daemon=True).start()

    def _toggle_aim(self) -> None:
        want = self.aim_btn.isChecked()
        self.aim_btn.setText("5% 瞄准关" if want else "5% 瞄准开")
        self._call_bg(
            lambda: self.client.calibration_region("aim_on" if want else "aim_off", permille=50),
            "5% 弱光瞄准已开启" if want else "5% 弱光瞄准已关闭",
        )

    def toggle_stream(self) -> None:
        if self.stream_btn.isChecked():
            self.start_stream()
        else:
            self.stop_stream()

    def start_stream(self) -> None:
        if self._worker is not None:
            return
        mode = "hd" if self.hd_btn.isChecked() else "live"
        self._worker = self.client.create_mjpeg_worker(
            on_frame=lambda jpeg: self.frameArrived.emit(jpeg),
            on_status=lambda msg: self.statusChanged.emit(msg),
            mode=mode,
        )
        self._worker.start()
        self.stream_btn.setChecked(True)
        self.stream_btn.setText("停止实况流")

    def stop_stream(self) -> None:
        if self._worker is not None:
            self._worker.stop()
            self._worker = None
        self.stream_btn.setChecked(False)
        self.stream_btn.setText("开启实况流")
        self.status_lbl.setText("摄像头流已停止")

    def set_mode(self, mode: str) -> None:
        self.live_btn.setChecked(mode == "live")
        self.hd_btn.setChecked(mode == "hd")
        if self._worker is not None:
            self._worker.set_mode(mode)

    def _on_frame_ui(self, jpeg: bytes) -> None:
        self._last_jpeg = jpeg
        pm = QPixmap()
        if pm.loadFromData(jpeg):
            self.video_label.setPixmap(pm.scaled(self.video_label.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation))

    def capture_to_underlay(self) -> None:
        def _work():
            try:
                jpeg = self.client.camera_snapshot()
                self.underlayRequested.emit(jpeg)
                self.remoteNotice.emit("已更新工作台摄像头底图")
            except Exception as exc:
                if self._last_jpeg:
                    self.underlayRequested.emit(self._last_jpeg)
                    self.remoteNotice.emit("已使用当前实况帧作为画布底图")
                else:
                    self.remoteNotice.emit(f"抓拍底图失败：{exc}")

        threading.Thread(target=_work, daemon=True).start()
