"""Explicit offline UI fixture. Never opens USB or changes Wi-Fi."""
import tempfile
import threading
import time
from pathlib import Path
from .controller import (
    DeviceController, DEFAULT_Z_CONFIG, DEFAULT_MOTOR_PID, DEFAULT_MOTOR_DRV,
    Z_CFG_INT_BOUNDS, Z_CFG_FLOAT_BOUNDS, Z_CFG_FLOAT_DECIMALS,
)
from .protocol import validate_image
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
    def __init__(self, *, simulate_ota: bool = False, ota_step_delay_s: float = 0.03, simulated_ota_fw: str = ""):
        super().__init__()
        self._simulate_ota = bool(simulate_ota)
        self._ota_step_delay_s = max(0.005, float(ota_step_delay_s))
        self.simulated_ota_fw = str(simulated_ota_fw or "")
        self._ota_sim_thread: threading.Thread | None = None
        self._rgb_mode = "AUTO"
        self._rgb_user = (30, 158, 110)
        self._rgb_bri = 90
        self._rgb_estop = False
        self._rgb_job = False
        self._update(connection="ready", port="/dev/ttyACM0", serial="MT24001236",
                     info={"HW": "STM32F407VE", "FW": "3.0.0", "PROTO": "3",
                           "LIM": "1", "LASER": "1", "FAN": "1", "RGB": "1", "TEMP": "1",
                           "Z_CUR": "1", "XY_OC": "1", "NVM": "1", "Z_PITCH": "12.0",
                           "PRINT": "1", "PQUEUE": "64", "PVER": "2", "AIM": "1",
                           "RASTER": "1", "RQUEUE": "16", "SKEW": "1", "MPID": "1",
                           "MDRV": "1", "SHZ": "1", "RY": "1", "RLAG": "1", "G8": "1", "JOB": "1"},
                     telemetry={"X": "125.0", "Y": "80.0", "ZT": "0.0", "ZM": "0.0", "ORG": "1",
                                "XH": "1", "YH": "1", "XL": "0", "YL": "0",
                                "EN": "1", "STATE": "IDLE", "ZS": "IDLE",
                                "ZH": "0", "ZC": "185", "ZP": "NA",
                                "M1C": "120", "M2C": "115",
                                "LASER": "0", "FAN": "0", "RGB": "AUTO-1E9E6E-90-NONE",
                                "TEMP": "24.6", "RH": "48.5", "PR": "IDLE", "AIM": "0"},
                     z_config={**DEFAULT_Z_CONFIG, "NVM": 1}, z_config_seq=1,
                     motor_pid={**DEFAULT_MOTOR_PID, "M1V": 1, "M2V": 1}, motor_pid_seq=1,
                     motor_drv={**DEFAULT_MOTOR_DRV, "M1CV": 1, "M2CV": 1,
                                "M1FW": 125, "M1HW": 111, "M2FW": 125, "M2HW": 111}, motor_drv_seq=1,
                     telemetry_at=time.monotonic(), message="预览模式 · 不连接硬件")

    def _sync_preview_rgb(self):
        laser_on = int(self.state["telemetry"].get("LASER", "0") or 0) > 0
        pr_st = self.state["telemetry"].get("PR", "IDLE")
        in_job = self._rgb_job or pr_st in ("BUF", "RUN", "PAUSING", "PAUSED")
        if self._rgb_estop:
            eff, ovr = (255, 0, 0), "ESTOP"
        elif in_job:
            eff, ovr = ((245, 158, 11) if pr_st in ("PAUSED", "PAUSING") else (255, 110, 16)), "JOB"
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

    def home_all_sync(self):
        self.home_all()
        self._emit_event("HOME_DONE", "XYZ", {})
        return {"AXES": "XYZ"}

    def job_session_start(self):
        with self.lock:
            self._job_session_active = True
            self._rgb_estop = False
            self._rgb_job = True
            self._sync_preview_rgb()
        return {"ST": "START"}

    def job_session_end(self):
        with self.lock:
            self._job_session_active = False
            self._rgb_job = False
            self._sync_preview_rgb()
        return {"ST": "END"}

    def job_session_abort(self):
        with self.lock:
            self._job_session_active = False
            self._rgb_job = False
            self._sync_preview_rgb()
        return {"ST": "ABORT"}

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
                dec = Z_CFG_FLOAT_DECIMALS.get(key, 1)
                fv = round(float(val), dec)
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

    def query_motor_pid(self):
        with self.lock:
            self.state["motor_pid_seq"] = self.state.get("motor_pid_seq", 0) + 1
        self._message("预览操作：已读取 XY 电机 PID")
        return True

    def set_motor_pid(self, kp, ki, kd, save=False, target="XY"):
        kp_i, ki_i, kd_i = int(round(float(kp))), int(round(float(ki))), int(round(float(kd)))
        if not (1000 <= kp_i <= 200000 and 0 <= ki_i <= 10000 and 0 <= kd_i <= 200000):
            return False
        tgt = str(target or "XY").upper()
        with self.lock:
            mp = dict(self.state.get("motor_pid") or DEFAULT_MOTOR_PID)
            if tgt in ("XY", "1"):
                mp["M1V"], mp["M1KP"], mp["M1KI"], mp["M1KD"] = 1, kp_i, ki_i, kd_i
            if tgt in ("XY", "2"):
                mp["M2V"], mp["M2KP"], mp["M2KI"], mp["M2KD"] = 1, kp_i, ki_i, kd_i
            self.state["motor_pid"] = mp
            self.state["motor_pid_seq"] = self.state.get("motor_pid_seq", 0) + 1
        self._message(f"预览操作：XY 电机 PID 已设为 {kp_i}/{ki_i}/{kd_i}" + ("（写入 Flash）" if save else "（临时生效）"))
        return True

    def query_motor_drv(self):
        with self.lock:
            self.state["motor_drv_seq"] = self.state.get("motor_drv_seq", 0) + 1
        self._message("预览操作：已读取 XY 驱动诊断")
        return True

    def set_motor_microstep(self, mstep, save=False):
        ms_i = int(round(float(mstep)))
        if ms_i not in (8, 16, 32, 64, 128):
            return False
        with self.lock:
            md = dict(self.state.get("motor_drv") or DEFAULT_MOTOR_DRV)
            mp = dict(self.state.get("motor_pid") or DEFAULT_MOTOR_PID)
            md["M1CV"], md["M2CV"] = 1, 1
            md["M1MS"], md["M2MS"] = ms_i, ms_i
            mp["M1MS"], mp["M2MS"] = ms_i, ms_i
            self.state["motor_drv"] = md
            self.state["motor_pid"] = mp
            self.state["motor_drv_seq"] = self.state.get("motor_drv_seq", 0) + 1
            self.state["telemetry"]["ORG"] = "0"
            self.state["telemetry"]["XH"] = "0"
            self.state["telemetry"]["YH"] = "0"
        self._message(f"预览操作：XY 细分已设为 {ms_i}（原点已清除，请重新回零）")
        return True

    def set_motor_loop_mode(self, closed, open_ma=None, save=False):
        if (not closed) and (open_ma is not None) and not (400 <= int(round(float(open_ma))) <= 1800):
            return False
        with self.lock:
            md = dict(self.state.get("motor_drv") or DEFAULT_MOTOR_DRV)
            md["M1CV"], md["M2CV"] = 1, 1
            md["M1PM"] = 2 if closed else 1
            md["M2PM"] = 2 if closed else 1
            if (not closed) and (open_ma is not None):
                oma_i = int(round(float(open_ma)))
                md["M1OM"], md["M2OM"] = oma_i, oma_i
            self.state["motor_drv"] = md
            self.state["motor_drv_seq"] = self.state.get("motor_drv_seq", 0) + 1
        mode_txt = "FOC 闭环" if closed else "开环测试"
        self._message(f"预览操作：XY 电机已切换为 {mode_txt}")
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

    def set_fault_drill_lock(self, locked: bool, reason: str = "") -> dict:
        res = super().set_fault_drill_lock(locked, reason=reason)
        with self.lock:
            if locked:
                self.state["telemetry"]["LASER"] = "0"
                self._rgb_estop = True
                self._rgb_job = False
            else:
                self._rgb_estop = False
            self._sync_preview_rgb()
        return res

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
                self._rgb_job = False
            self._sync_preview_rgb()
        self._update(inhibited=emergency)
        self._message("预览模式：已停止并关光" if not emergency else "预览模式：急停已关光，全红警示已激活")

    def request_upgrade(self, path):
        if not self._simulate_ota:
            self._message("预览模式不执行升级")
            return False
        image = Path(path).read_bytes()
        validate_image(image)
        with self.lock:
            if self.state["connection"] not in ("ready", "bootloader") or self.state["busy"]:
                return False
            if self.state["connection"] == "ready":
                tel = self.state["telemetry"]
                if tel.get("STATE") != "IDLE" or tel.get("ZS", "IDLE") != "IDLE" or int(tel.get("LASER", "0") or 0) > 0:
                    self._message("预览设备非空闲状态，拒绝升级")
                    return False
            self.state.update(
                connection="upgrading",
                busy=True,
                inhibited=True,
                progress=0,
                upgrade_done=False,
                message="模拟：正在切换 STM32 进入 Bootloader…",
            )

        def _sim_flash():
            steps = [
                (15, "模拟：已连接 Bootloader，正在擦除 App 分区…"),
                (45, "模拟：正在分块写入 Flash（45%）…"),
                (78, "模拟：正在分块写入 Flash（78%）…"),
                (96, "模拟：固件已写入并校验 CRC，正在重启进入 App…"),
            ]
            for pct, msg in steps:
                time.sleep(self._ota_step_delay_s)
                self._update(progress=pct, message=msg)
            time.sleep(self._ota_step_delay_s)
            with self.lock:
                next_info = dict(self.state.get("info") or {})
                if self.simulated_ota_fw:
                    next_info["FW"] = self.simulated_ota_fw
                self.state.update(
                    connection="ready",
                    info=next_info,
                    busy=False,
                    inhibited=True,
                    progress=100,
                    upgrade_done=True,
                    telemetry_at=time.monotonic(),
                    message=f"模拟：固件升级完成，已重新握手（{next_info.get('FW', '')}）",
                )

        self._ota_sim_thread = threading.Thread(target=_sim_flash, daemon=True, name="preview-ota-sim")
        self._ota_sim_thread.start()
        return True

    def aim(self, enabled: bool, permille: int = 50, sync: bool = False):
        with self.lock:
            self.state["telemetry"]["AIM"] = "1" if enabled else "0"
            self.state["telemetry"]["LASER"] = str(permille if enabled else 0)
            self._sync_preview_rgb()
        self._message(f"预览操作：5% 弱光瞄准{'开启' if enabled else '关闭'}")
        return {"EN": "1" if enabled else "0", "PWR": str(permille if enabled else 0)} if sync else True

    def z_goto(self, z_mm: float, rpm: int = 40, sync: bool = False):
        clamped = max(-56.0, min(0.0, float(z_mm)))
        with self.lock:
            self.state["telemetry"]["ZM"] = f"{clamped:.2f}"
            self.state["telemetry"]["ZT"] = f"{clamped / 12.0:.2f}"
        self._message(f"预览操作：Z 定位至 {clamped:.2f} mm")
        return {"Z": f"{clamped:.2f}", "RPM": str(rpm)} if sync else True

    def goto_sync(self, x: float, y: float, rpm: int = 80):
        with self.lock:
            self.state["telemetry"]["X"] = f"{float(x):.1f}"
            self.state["telemetry"]["Y"] = f"{float(y):.1f}"
        return {"X": f"{float(x):.1f}", "Y": f"{float(y):.1f}"}

    def set_fan_sync(self, enabled: bool):
        self.set_fan(enabled)
        return {"EN": "1" if enabled else "0"}

    def print_begin(self, job_id: int, total_segments: int, min_power: int = 0):
        self._p_total = total_segments
        self._p_acc = 0
        with self.lock:
            self.state["telemetry"]["PR"] = "BUF"
        return {"JOB": str(job_id), "CAP": "64", "FREE": "64", "ST": "BUF"}

    def print_seg_batch(self, job_id: int, seg1_id: int, segments):
        cnt = min(3, len(segments))
        self._p_acc = max(getattr(self, "_p_acc", 0), seg1_id + cnt - 1)
        return ({"JOB": str(job_id), "ACC": str(self._p_acc), "FREE": "48"}, cnt)

    def print_start(self, job_id: int):
        with self.lock:
            self.state["telemetry"]["PR"] = "RUN"
        return {"JOB": str(job_id), "ST": "RUN"}

    def print_pause(self, job_id: int):
        with self.lock:
            self.state["telemetry"]["PR"] = "PAUSED"
        return {"JOB": str(job_id), "ST": "PAUSED"}

    def print_resume(self, job_id: int):
        with self.lock:
            self.state["telemetry"]["PR"] = "RUN"
        return {"JOB": str(job_id), "ST": "RUN"}

    def print_fin(self, job_id: int):
        with self.lock:
            self.state["telemetry"]["PR"] = "DONE"
        self._emit_event("PRINT_DONE", f"JOB={job_id},DONE={getattr(self, '_p_total', 1)}", {"JOB": str(job_id)})
        return {"JOB": str(job_id), "CLOSED": "1"}

    def print_abort(self):
        with self.lock:
            self.state["telemetry"]["PR"] = "ABORT"
            self.state["telemetry"]["LASER"] = "0"
            self._rgb_job = False
            self._sync_preview_rgb()
        return {"ST": "ABORTED"}

    def print_stat(self):
        pr = self.state["telemetry"].get("PR", "IDLE")
        return {"ST": pr, "DONE": str(getattr(self, "_p_acc", 0)), "FREE": "48", "FLT": "0"}

    def close(self):
        pass


def create_preview_hub(controller, camera=None):
    """构建离线预览模式用的标定、持久化样例队列与局域网状态门面。"""
    from .calibration import CalibrationManager
    from .job_queue import JobQueueManager
    from .lan_api import DeviceHubService, PairingStore
    from .mt_job import JobSegment, write_mtjob
    from .print_streamer import PrintStreamer
    from .timelapse import TimelapseController

    tmp_dir = Path(tempfile.mkdtemp(prefix="mt-preview-hub-"))
    cal = CalibrationManager(path=tmp_dir / "calibration.json")
    cal.set_manual_direct(-24.0)
    cal.commit_region(points=[[20.0, 15.0], [220.0, 145.0]], kind="rect", inset_mm=1.0)
    tl = TimelapseController(camera, root=tmp_dir / "timelapse") if camera is not None else None
    strm = PrintStreamer(controller, calibration=cal, timelapse=tl, camera=camera)
    jq = JobQueueManager(strm, calibration=cal, controller=controller, root=tmp_dir / "jobs")
    pairing = PairingStore(path=tmp_dir / "auth.json", device_id="mt-laser-preview")

    # 预置 1 个标准 3mm 椴木板样例任务，便于离线直览与 UI 验收
    sample_path = tmp_dir / "logo_3mm_basswood.mtjob"
    segs = [
        JobSegment(40000, 30000, 0, 50000, 0, 0, 1, 0),
        JobSegment(140000, 30000, 0, 20000, 700, 140, 1, 0),
        JobSegment(140000, 100000, 0, 20000, 700, 140, 1, 0),
        JobSegment(40000, 100000, 0, 20000, 700, 140, 1, 0),
        JobSegment(40000, 30000, 0, 20000, 700, 140, 1, 0),
    ]
    write_mtjob(
        sample_path,
        {
            "name": "3mm椴木牌_样例",
            "material": {"name": "3mm 椴木板", "thickness_mm": 3.0},
            "timelapse": {"enabled": False, "interval_s": 5},
            "fan_cooldown_s": 0,
        },
        segs,
        region_polygon=cal.get_active_polygon(),
    )
    jq.enqueue(sample_path, auto_start=False, source="local")
    return DeviceHubService(controller, cal, jq, camera=camera, timelapse=tl, pairing=pairing)


class PreviewNetworkManager:
    def scan(self, rescan=False):
        return [Network("wlan0", "AA:BB:CC:DD:EE:01", "Workshop", 92, "WPA2", True, saved=True, saved_profile="Workshop"),
                Network("wlan0", "AA:BB:CC:DD:EE:02", "MT-Lab", 76, "WPA2", False, saved=True, saved_profile="MT-Lab"),
                Network("wlan0", "AA:BB:CC:DD:EE:03", "Guest Network", 48, "--", False)], [
                    {"interface": "wlan0", "state": "100 (connected)", "connection": "Workshop", "ip": "192.168.1.108/24"}]

    def connect(self, network, password="", save_password=True):
        raise RuntimeError("预览模式不修改网络")

    def forget(self, network):
        raise RuntimeError("预览模式不修改网络")

    def disconnect(self, interface):
        raise RuntimeError("预览模式不修改网络")
