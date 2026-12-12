"""Translate Unix signals to Qt-thread shutdown, including while a dialog is open."""
import signal
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog


class SignalShutdown:
    def __init__(self, app, window):
        self.app, self.window = app, window
        self.requested = False
        self.finished = False
        self.previous = {}
        for signum in (signal.SIGTERM, signal.SIGINT):
            self.previous[signum] = signal.signal(signum, self.request)
        self.timer = QTimer(window)
        self.timer.timeout.connect(self.poll)
        self.timer.start(100)

    def request(self, *_):
        # No Qt/serial/locking work in the signal handler.
        self.requested = True

    def poll(self):
        if not self.requested or self.finished:
            return
        self.finished = True
        self.timer.stop()
        for widget in self.app.topLevelWidgets():
            if isinstance(widget, QDialog):
                widget.reject()
        self.window.close()  # closeEvent stops motion, closes USB and stops timers.
        self.app.quit()

    def restore(self):
        self.timer.stop()
        for signum, handler in self.previous.items():
            signal.signal(signum, handler)
