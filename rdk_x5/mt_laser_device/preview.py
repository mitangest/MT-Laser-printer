"""Explicit offline UI fixture. Never opens USB or changes Wi-Fi."""
import time
from .controller import DeviceController
from .wifi import Network


class PreviewController(DeviceController):
    def __init__(self):
        super().__init__()
        self._update(connection="ready", port="/dev/ttyACM0", serial="MT24001236",
                     info={"HW": "STM32F407VE", "FW": "3.0.0", "PROTO": "3"},
                     telemetry={"X": "125.0", "Y": "80.0", "ZT": "0.00", "ORG": "1",
                                "EN": "1", "STATE": "IDLE", "ZS": "IDLE"},
                     telemetry_at=time.monotonic(), message="预览模式 · 不连接硬件")

    def start(self):
        pass

    def pulse(self):
        super().pulse()
        self._update(telemetry_at=time.monotonic())

    def _submit(self, command):
        self._message("预览操作：" + command)
        return True

    def stop_motion(self, emergency=False):
        self.hold = None
        self._update(inhibited=emergency)
        self._message("预览模式：已停止" if not emergency else "预览模式：操作已锁定")

    def request_upgrade(self, path):
        self._message("预览模式不执行升级")
        return False

    def close(self):
        pass


class PreviewNetworkManager:
    def scan(self, rescan=False):
        return [Network("wlan0", "AA:BB:CC:DD:EE:01", "Workshop", 92, "WPA2", True),
                Network("wlan0", "AA:BB:CC:DD:EE:02", "MT-Lab", 76, "WPA2", False),
                Network("wlan0", "AA:BB:CC:DD:EE:03", "Guest Network", 48, "--", False)], [
                    {"interface": "wlan0", "state": "100 (connected)", "connection": "Workshop", "ip": "192.168.1.108/24"}]

    def connect(self, network, password=""):
        raise RuntimeError("预览模式不修改网络")

    def disconnect(self, interface):
        raise RuntimeError("预览模式不修改网络")
