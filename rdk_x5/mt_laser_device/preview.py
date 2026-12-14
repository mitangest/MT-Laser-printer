"""Explicit offline UI fixture. Never opens USB or changes Wi-Fi."""
import threading
import time
from .controller import DeviceController, DEFAULT_Z_CONFIG, Z_CFG_INT_BOUNDS, Z_CFG_FLOAT_BOUNDS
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
        self._rgb_mode = "AUTO"
        self._rgb_user = (30, 158, 110)
        self._rgb_bri = 90
        self._rgb_estop = False
        self._update(connection="ready", port="/dev/ttyACM0", serial="MT24001236",
                     info={"HW": "STM32F407VE", "FW": "3.0.0", "PROTO": "3",
                           "LIM": "1", "LASER": "1", "FAN": "1", "RGB": "1", "TEMP": "1",
                           "Z_CUR": "1", "XY_OC": "1", "NVM": "1", "Z_PITCH": "12.0"},
                     telemetry={"X": "125.0", "Y": "80.0", "ZT": "0.0", "ZM": "0.0", "ORG": "1",
                                "XH": "1", "YH": "1", "XL": "0", "YL": "0",
                                "EN": "1", "STATE": "IDLE", "ZS": "IDLE",
                                "ZH": "0", "ZC": "185", "ZP": "NA",
                                "M1C": "120", "M2C": "115",
                                "LASER": "0", "FAN": "0", "RGB": "AUTO-1E9E6E-90-NONE",
                                "TEMP": "24.6"},
                     z_config={**DEFAULT_Z_CONFIG, "NVM": 1}, z_config_seq=1,
                     telemetry_at=time.monotonic(), message="预览模式 · 不连接硬件")

    def _sync_preview_rgb(self):
        laser_on = int(self.state["telemetry"].get("LASER", "0") or 0) > 0
        if self._rgb_estop:
            eff, ovr = (255, 0, 0), "ESTOP"
        elif laser_on:
            eff, ovr = (255, 72, 0), "LASER"
        elif self._rgb_mode == "OFF":
            eff, ovr = (0, 0, 0), "NONE"
        elif self._rgb_mode == "AUTO":
            eff, ovr = (30, 158, 110), "NONE"
        else:
            eff, ovr = self._rgb_user, "NONE"
        hex_str = f"{eff[0]:02X}{eff[1]:02X}{eff[2]:02X}"
        self.state["telemetry"]["RGB"] = f"{self._rgb_mode}-{hex_str}-{self._rgb_bri}-{ovr}"

    def start(self):
        pass

    def pulse(self):
        super().pulse()
        self._update(telemetry_at=time.monotonic())

    def _submit(self, command):
        with self.lock:
            if command == "SET_ZERO=CLEAR":
                self.state["telemetry"]["ORG"] = "0"
                self.state["telemetry"]["XH"] = "0"
                self.state["telemetry"]["YH"] = "0"
                self.state["telemetry"]["ZH"] = "0"
            elif command == "Z_ZERO":
                self.state["telemetry"]["ZT"] = "0.0"
                self.state["telemetry"]["ZM"] = "0.0"
                self.state["telemetry"]["ZH"] = "1"
                self.state["telemetry"]["ZP"] = "NA"
        self._message("预览操作：" + command)
        return True

    def home_all(self):
        with self.lock:
            self.state["telemetry"]["LASER"] = "0"
            self.state["telemetry"]["X"] = "0.0"
            self.state["telemetry"]["Y"] = "0.0"
            self.state["telemetry"]["XH"] = "1"
            self.state["telemetry"]["YH"] = "1"
            self.state["telemetry"]["ORG"] = "1"
            self.state["telemetry"]["ZT"] = "0.0"
            self.state["telemetry"]["ZM"] = "0.0"
            self.state["telemetry"]["ZH"] = "1"
            self.state["telemetry"]["ZP"] = "NA"
            self.state["telemetry"]["ZC"] = "180"
            self._sync_preview_rgb()
        self._message("预览操作：一键回零校准完成，XYZ 工作原点与防越界保护已激活")
        return True

    def home_xy(self, axes="XY"):
        axes_up = str(axes).upper()
        if axes_up not in ("XY", "X", "Y"):
            return False
        with self.lock:
            self.state["telemetry"]["LASER"] = "0"
            if axes_up in ("XY", "X"):
                self.state["telemetry"]["X"] = "0.0"
                self.state["telemetry"]["XH"] = "1"
            if axes_up in ("XY", "Y"):
                self.state["telemetry"]["Y"] = "0.0"
                self.state["telemetry"]["YH"] = "1"
            if self.state["telemetry"].get("XH") == "1" and self.state["telemetry"].get("YH") == "1":
                self.state["telemetry"]["ORG"] = "1"
            self._sync_preview_rgb()
        self._message(f"预览操作：{axes_up} 自动回零完成，工作原点已校准")
        return True

    def home_z(self):
        with self.lock:
            self.state["telemetry"]["LASER"] = "0"
            self.state["telemetry"]["ZT"] = "0.0"
            self.state["telemetry"]["ZM"] = "0.0"
            self.state["telemetry"]["ZH"] = "1"
            self.state["telemetry"]["ZP"] = "NA"
            self.state["telemetry"]["ZC"] = "180"
            self._sync_preview_rgb()
        self._message("预览操作：Z 轴向上回零完成，已设顶部零点（峰值 340 mA）")
        return True

    def probe_z(self):
        with self.lock:
            ret_mm = float(self.state["z_config"].get("PRET", 2.0))
            probe_mm = -36.4
            cur_mm = probe_mm + ret_mm
            self.state["telemetry"]["LASER"] = "0"
            self.state["telemetry"]["ZP"] = f"{probe_mm:.1f}"
            self.state["telemetry"]["ZM"] = f"{cur_mm:.1f}"
            self.state["telemetry"]["ZT"] = f"{cur_mm / 12.0:.1f}"
            self.state["telemetry"]["ZC"] = "190"
            self._sync_preview_rgb()
        self._message(f"预览操作：料板高度检测完成：Z={probe_mm:.1f} mm（峰值 290 mA，已回退 {ret_mm:.1f} mm）")
        return True

    def query_z_config(self):
        with self.lock:
            self.state["z_config_seq"] = self.state.get("z_config_seq", 0) + 1
        self._message("预览操作：已读取 Z 轴电流参数")
        return True

    def set_z_config(self, **params):
        if not params:
            return False
        updated = dict(self.state["z_config"])
        for raw_key, val in params.items():
            key = str(raw_key).upper()
            if key in Z_CFG_INT_BOUNDS:
                lo, hi = Z_CFG_INT_BOUNDS[key]
                iv = int(round(val))
                if not lo <= iv <= hi:
                    return False
                updated[key] = iv
            elif key in Z_CFG_FLOAT_BOUNDS:
                lo, hi = Z_CFG_FLOAT_BOUNDS[key]
                fv = round(float(val), 1)
                if not lo <= fv <= hi:
                    return False
                updated[key] = fv
            else:
                return False
        with self.lock:
            updated["NVM"] = 1
            self.state["z_config"] = updated
            self.state["z_config_seq"] = self.state.get("z_config_seq", 0) + 1
        self._message("预览操作：阈值已应用并写入 Flash（掉电不丢失）")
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
            if permille > 0:
                self._rgb_estop = False
            self._sync_preview_rgb()
        self._message(f"预览操作：激光强度 {permille / 10:.1f}%")
        return True

    def set_rgb(self, mode, r=0, g=0, b=0, brightness=None):
        mode_up = str(mode).upper()
        if mode_up not in ("OFF", "AUTO", "SOLID", "BREATH", "BRI", "RESUME"):
            return False
        with self.lock:
            if mode_up == "RESUME":
                self._rgb_estop = False
            elif mode_up == "OFF":
                self._rgb_estop = False
                self._rgb_mode = "OFF"
            elif mode_up == "AUTO":
                self._rgb_estop = False
                self._rgb_mode = "AUTO"
                if brightness is not None:
                    self._rgb_bri = int(brightness)
            elif mode_up == "BRI":
                if brightness is not None:
                    self._rgb_bri = int(brightness)
            else:
                self._rgb_estop = False
                self._rgb_mode = mode_up
                self._rgb_user = (int(r), int(g), int(b))
                if brightness is not None:
                    self._rgb_bri = int(brightness)
            self._sync_preview_rgb()
        self._message(f"预览操作：WS2812B 灯光 {mode_up}")
        return True

    def unlock_controls(self):
        ok = super().unlock_controls()
        if ok:
            with self.lock:
                self._rgb_estop = False
                self._sync_preview_rgb()
        return ok

    def release_hold(self):
        with self.lock:
            self.hold = None
            self.urgent = None

    def stop_motion(self, emergency=False):
        with self.lock:
            self.hold = None
            self.urgent = None
            self.state["telemetry"]["LASER"] = "0"
            if emergency:
                self._rgb_estop = True
            self._sync_preview_rgb()
        self._update(inhibited=emergency)
        self._message("预览模式：已停止并关光" if not emergency else "预览模式：急停已关光，全红警示已激活")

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
