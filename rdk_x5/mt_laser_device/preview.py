"""Explicit offline UI fixture. Never opens USB or changes Wi-Fi."""
import threading
import time
from .controller import DeviceController
from .wifi import Network


class PreviewCamera:
    """Offline stand-in for the camera controller."""

    def __init__(self, width=320, height=180):
        self.lock = threading.Lock()
        self.width = width
        self.height = height
        self.tier = "T1"
        self.shots = 0
        self.frame = self._gradient()
        self.state = dict(status="running", tier="T1", device="/dev/video0（预览）",
                          width=width, height=height, fps=5,
                          message="预览模式 · 摄像头为离线数据", shots=0)

    def _gradient(self):
        data = bytearray(self.width * self.height * 3)
        for y in range(self.height):
            row = y * self.width * 3
            for x in range(self.width):
                offset = row + x * 3
                data[offset] = (x * 255) // max(1, self.width - 1)
                data[offset + 1] = (y * 255) // max(1, self.height - 1)
                data[offset + 2] = 90
        return bytes(data)

    def start(self):
        pass

    def close(self):
        pass

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def latest_preview(self):
        return (self.frame, self.width, self.height, time.monotonic())

    def latest_full(self):
        return None

    def set_tier(self, tier):
        with self.lock:
            self.tier = tier
            self.state["tier"] = tier
        return True

    def capture(self, tag="manual", directory=None):
        with self.lock:
            self.state["message"] = "预览模式不保存图片"
        return None


class PreviewController(DeviceController):
    def __init__(self):
        super().__init__()
        self._update(connection="ready", port="/dev/ttyACM0", serial="MT24001236",
                     info={"HW": "STM32F407VE", "FW": "3.0.0", "PROTO": "3",
                           "LASER": "1", "FAN": "1"},
                     telemetry={"X": "125.0", "Y": "80.0", "ZT": "0.00", "ORG": "1",
                                "EN": "1", "STATE": "IDLE", "ZS": "IDLE",
                                "LASER": "0", "FAN": "0"},
                     telemetry_at=time.monotonic(), message="预览模式 · 不连接硬件")

    def start(self):
        pass

    def pulse(self):
        super().pulse()
        self._update(telemetry_at=time.monotonic())

    def _submit(self, command):
        self._message("预览操作：" + command)
        return True

    def set_fan(self, enabled):
        flag = bool(enabled)
        with self.lock:
            self.state["telemetry"]["FAN"] = "1" if flag else "0"
        self._message(f"预览操作：排烟风扇已{'开启' if flag else '关闭'}")
        return True

    def set_laser(self, permille):
        if isinstance(permille, bool) or not isinstance(permille, int) or not 0 <= permille <= 1000:
            return False
        with self.lock:
            self.state["telemetry"]["LASER"] = str(permille)
        self._message(f"预览操作：激光强度 {permille / 10:.1f}%")
        return True

    def stop_motion(self, emergency=False):
        self.hold = None
        with self.lock:
            self.state["telemetry"]["LASER"] = "0"
        self._update(inhibited=emergency)
        self._message("预览模式：已停止并关光" if not emergency else "预览模式：急停已关光，操作已锁定")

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
