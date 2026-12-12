"""Camera preview widget for the device panel."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton,
                               QSizePolicy, QVBoxLayout, QWidget)

BAR_HEIGHT = 60


class CameraView(QWidget):
    """Live frame with a translucent control bar pinned to the bottom."""

    tierRequested = Signal(str)
    captureRequested = Signal()
    timelapseRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("camera")
        self.setMinimumSize(300, 169)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.image = QLabel()
        self.image.setObjectName("cameraImage")
        self.image.setAlignment(Qt.AlignCenter)
        self.image.setText("摄像头未启动")
        layout.addWidget(self.image, 1)

        self.bar = QFrame(self)
        self.bar.setObjectName("cameraBar")
        bar = QHBoxLayout(self.bar)
        bar.setContentsMargins(10, 4, 10, 4)
        bar.setSpacing(8)
        self.status = QLabel("—")
        self.status.setObjectName("cameraStatus")
        bar.addWidget(self.status, 1)
        self.tier_button = QPushButton("档位")
        self.tier_button.setObjectName("cameraButton")
        self.tier_button.setMinimumHeight(52)
        self.tier_button.clicked.connect(self._request_tier)
        bar.addWidget(self.tier_button)
        self.capture_button = QPushButton("拍摄")
        self.capture_button.setObjectName("cameraButton")
        self.capture_button.setMinimumHeight(52)
        self.capture_button.clicked.connect(self.captureRequested)
        bar.addWidget(self.capture_button)
        self.timelapse_button = QPushButton("延时摄影")
        self.timelapse_button.setObjectName("cameraButton")
        self.timelapse_button.setMinimumHeight(52)
        self.timelapse_button.clicked.connect(self.timelapseRequested)
        bar.addWidget(self.timelapse_button)
        self._pixmap = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.bar.setGeometry(0, max(0, self.height() - BAR_HEIGHT), self.width(), BAR_HEIGHT)
        self.bar.raise_()
        self._paint()

    def _request_tier(self):
        self.tierRequested.emit("toggle")

    def show_bar(self, visible):
        self.bar.setVisible(visible)
        if visible:
            self.bar.raise_()

    def set_status(self, text):
        self.status.setText(text)

    def set_tier_label(self, label):
        self.tier_button.setText(label)

    def set_message(self, text):
        if self._pixmap is None:
            self.image.setText(text)

    def set_frame(self, data, width, height):
        image = QImage(data, width, height, width * 3, QImage.Format_RGB888).copy()
        self._pixmap = QPixmap.fromImage(image)
        self._paint()

    def _paint(self):
        if self._pixmap is None:
            return
        self.image.setPixmap(self._pixmap.scaled(self.image.size(),
                                                 Qt.KeepAspectRatio,
                                                 Qt.SmoothTransformation))
