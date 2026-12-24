"""RDK X5 边缘端 FotaManager 单元测试（四重安全互锁、SHA256 校验、向量表校验与模拟刷写进度）。"""
from __future__ import annotations

import hashlib
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

RDK_ROOT = Path(__file__).resolve().parents[1]
if str(RDK_ROOT) not in sys.path:
    sys.path.insert(0, str(RDK_ROOT))

from mt_laser_device.calibration import CalibrationManager  # noqa: E402
from mt_laser_device.fota_manager import FotaManager  # noqa: E402
from mt_laser_device.job_queue import JobQueueManager  # noqa: E402
from mt_laser_device.lan_api import DeviceHubService, PairingStore  # noqa: E402
from mt_laser_device.preview import PreviewCamera, PreviewController  # noqa: E402
from mt_laser_device.print_streamer import PrintStreamer  # noqa: E402
from mt_laser_device.usb_link import Rejected  # noqa: E402


def make_valid_app_image(size: int = 2048, tag: bytes = b"MT-APP-TEST") -> bytes:
    """构造满足 STM32F407 App 向量表约束（MSP 合法 + Reset 位于 0x08010000 区间 Thumb 位=1）的测试镜像。"""
    hdr = struct.pack("<II", 0x20010000, 0x08010201)
    body = (tag * ((size // max(1, len(tag))) + 2))[: size - len(hdr)]
    return hdr + body


class TestFotaManager(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.ctrl = PreviewController(simulate_ota=True, ota_step_delay_s=0.02, simulated_ota_fw="3.1.0")
        self.cam = PreviewCamera()
        self.cal = CalibrationManager(path=tmp / "cal.json")
        self.streamer = PrintStreamer(self.ctrl, calibration=self.cal, camera=self.cam)
        self.jq = JobQueueManager(self.streamer, calibration=self.cal, controller=self.ctrl, root=tmp / "jobs")
        self.hub = DeviceHubService(
            self.ctrl,
            self.cal,
            self.jq,
            camera=self.cam,
            pairing=PairingStore(path=tmp / "pair.json"),
        )
        self.events: list[dict] = []

    def tearDown(self) -> None:
        self.ctrl.close()
        self._tmp.cleanup()

    def _build_mgr(self, payload_bytes: bytes) -> FotaManager:
        return FotaManager(
            self.hub,
            server_url_getter=lambda: "https://example.invalid",
            bridge_token_getter=lambda: "test_bridge_tok_123456",
            event_emitter=lambda ev: self.events.append(ev),
            downloader=lambda _url, _tok, _max: payload_bytes,
            poll_interval_s=0.015,
            flash_timeout_s=5.0,
        )

    def _wait_fota_idle(self, mgr: FotaManager, timeout: float = 3.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not mgr.snapshot()["active"]:
                return
            time.sleep(0.02)
        self.fail("等待 FOTA 后台线程结束超时")

    def test_preconditions_block_maintenance_lock_and_busy_states(self) -> None:
        img = make_valid_app_image(2048)
        sha = hashlib.sha256(img).hexdigest()
        req = {
            "task_id": "OTA-LOCK-1",
            "version": "v3.1.0",
            "url_path": "/api/v1/bridge/firmware/1",
            "sha256": sha,
            "size": len(img),
        }
        mgr = self._build_mgr(img)

        # 1. 本地维护锁开启 -> PermissionError
        self.ctrl.set_local_maintenance_lock(True)
        with self.assertRaises(PermissionError):
            mgr.start_upgrade(req)
        self.ctrl.set_local_maintenance_lock(False)

        # 2. STM32 运行态 STATE=RUN -> Rejected
        with self.ctrl.lock:
            self.ctrl.state["telemetry"]["STATE"] = "RUN"
        with self.assertRaises(Rejected):
            mgr.start_upgrade(req)
        with self.ctrl.lock:
            self.ctrl.state["telemetry"]["STATE"] = "IDLE"

        # 3. 激光开启态 LASER>0 -> Rejected
        with self.ctrl.lock:
            self.ctrl.state["telemetry"]["LASER"] = "250"
        self.assertFalse(mgr.snapshot()["can_upgrade"])
        self.assertEqual(mgr.snapshot()["block_code"], "laser_on")
        with self.assertRaises(Rejected):
            mgr.start_upgrade(req)
        with self.ctrl.lock:
            self.ctrl.state["telemetry"]["LASER"] = "0"

        # 3.5 打印流控活跃态（即使 STATE 暂为 IDLE 也必须拦截并上报不可升级）
        with self.streamer.lock:
            self.streamer.state["status"] = "running"
        snap_printing = mgr.snapshot()
        self.assertFalse(snap_printing["can_upgrade"])
        self.assertEqual(snap_printing["block_code"], "printing")
        with self.assertRaises(Rejected):
            mgr.start_upgrade(req)
        with self.streamer.lock:
            self.streamer.state["status"] = "failed"
        # 打印失败终态后应允许恢复升级
        self.assertTrue(mgr.snapshot()["can_upgrade"])
        with self.streamer.lock:
            self.streamer.state["status"] = "idle"

        # 4. 超大体积声明 (>458752 B) -> ValueError
        with self.assertRaises(ValueError):
            mgr.start_upgrade({**req, "size": 458753})

    def test_tampered_sha256_rejected_before_flashing(self) -> None:
        orig = make_valid_app_image(2048, b"GOOD")
        tampered = make_valid_app_image(2048, b"EVIL")
        mgr = self._build_mgr(tampered)
        res = mgr.start_upgrade(
            {
                "task_id": "OTA-SHA-FAIL",
                "version": "v3.1.0",
                "url_path": "/api/v1/bridge/firmware/2",
                "sha256": hashlib.sha256(orig).hexdigest(),
                "size": len(orig),
            }
        )
        self.assertTrue(res["accepted"])
        self._wait_fota_idle(mgr)
        self.assertTrue(any(e["event_type"] == "ota_failed" and "SHA256" in e["detail"] for e in self.events))
        # 设备固件版本不得被变更
        self.assertEqual(self.ctrl.snapshot()["info"]["FW"], "3.0.0")

    def test_idle_full_fota_progress_0_to_100_and_complete(self) -> None:
        img = make_valid_app_image(4096, b"V310")
        mgr = self._build_mgr(img)
        res = mgr.start_upgrade(
            {
                "task_id": "OTA-OK-1",
                "version": "v3.1.0",
                "url_path": "/api/v1/bridge/firmware/3",
                "sha256": hashlib.sha256(img).hexdigest(),
                "size": len(img),
            }
        )
        self.assertTrue(res["accepted"])
        self._wait_fota_idle(mgr)

        progs = [e["fields"]["progress"] for e in self.events]
        self.assertGreaterEqual(len(progs), 3)
        self.assertEqual(progs[-1], 100)
        self.assertEqual(self.events[-1]["event_type"], "ota_complete")
        self.assertEqual(self.events[-1]["fields"]["fw_version"], "3.1.0")
        self.assertEqual(self.ctrl.snapshot()["info"]["FW"], "3.1.0")


if __name__ == "__main__":
    unittest.main()
