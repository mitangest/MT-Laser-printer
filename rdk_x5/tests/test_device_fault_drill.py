"""RDK X5 设备端无损故障声光屏表现（64珠灯环 / 排烟风扇 / 触屏横幅 / 安全互锁 / TTL 兜底）单测。"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

RDK_ROOT = Path(__file__).resolve().parents[1]
if str(RDK_ROOT) not in sys.path:
    sys.path.insert(0, str(RDK_ROOT))

from mt_laser_device.cloud_relay import execute_hub_rpc  # noqa: E402
from mt_laser_device.lan_api import DeviceHubService, PairingStore  # noqa: E402


class _FakeController:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.woke = 0
        self.telemetry = {"STATE": "IDLE", "ZS": "IDLE", "LASER": "0", "FAN": "0", "TEMP": "24.5", "RH": "48.0"}

    def snapshot(self) -> dict:
        return {
            "connection": "ready",
            "busy": False,
            "sleeping": False,
            "inhibited": True,
            "info": {"RGB": "1", "FAN": "1", "LASER": "1"},
            "telemetry": dict(self.telemetry),
            "logs": [],
        }

    def wake(self) -> bool:
        self.woke += 1
        return True

    def execute_sync(self, command: str, timeout: float = 2.0, allow_inhibited: bool = False) -> dict:
        assert allow_inhibited is True, "安全警示外设指令必须在操作锁状态下也能生效"
        self.commands.append(command)
        if command == "FAN=1":
            self.telemetry["FAN"] = "1"
        elif command == "FAN=0":
            self.telemetry["FAN"] = "0"
        return {"OK": "1"}

    def is_local_maintenance_locked(self) -> bool:
        return False


class _FakeCalib:
    def snapshot(self) -> dict:
        return {"height": {}, "region": {"enabled": False}}


class _FakeQueue:
    def __init__(self) -> None:
        self.status = "idle"

    def snapshot(self) -> dict:
        return {"streamer": {"status": self.status}, "jobs": []}


class TestDeviceFaultDrillEffects(unittest.TestCase):
    def setUp(self) -> None:
        self.ctrl = _FakeController()
        self.jq = _FakeQueue()
        self.hub = DeviceHubService(
            self.ctrl,
            _FakeCalib(),
            self.jq,
            pairing=PairingStore(path=RDK_ROOT / "tests" / "_tmp_ignore_auth.json", device_id="mt-test-rdk"),
        )

    def test_whitelist_forbids_motion_and_laser_commands(self) -> None:
        for forbidden in ("LASER=500", "GOTO=10,10,40", "HOME=ALL", "ESTOP", "AIM=ON,50"):
            self.assertFalse(self.hub._send_safe_fault_indicator_cmd(forbidden))
        self.assertEqual(self.ctrl.commands, [])

    def test_rpc_inject_all_four_presets_and_clean_recovery(self) -> None:
        # 1. CoreXY 电流失配：仅点亮红橙呼吸灯环，不启动风扇
        r1 = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "xy_motor_mismatch", "ttl_s": 120})
        self.assertEqual(r1["action"], "injected")
        self.assertEqual(self.ctrl.commands, ["RGB=BREATH,255,35,0,235"])
        self.assertIsNotNone(self.hub.get_active_fault_drill())
        self.assertEqual(self.hub.get_active_fault_drill()["pdm_code"], "WO-PDM-XY")

        # 2. 切换为腔体过温：点亮纯红常亮灯环 + 开启真实排烟风扇
        self.ctrl.commands.clear()
        r2 = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "cavity_overtemp", "ttl_s": 120})
        self.assertEqual(self.ctrl.commands, ["RGB=SOLID,255,10,10,250", "FAN=1"])
        self.assertIn("物理排烟风扇已自动启动", r2["effects"])

        # 3. 切换为 SHT4x 断线：自动关闭刚才因过温开启的排烟风扇 + 琥珀呼吸灯
        self.ctrl.commands.clear()
        r3 = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "sht4x_disconnect", "ttl_s": 120})
        self.assertEqual(self.ctrl.commands, ["RGB=BREATH,255,140,0,220", "FAN=0"])
        self.assertEqual(r3["fault_type"], "sht4x_disconnect")

        # 4. 切换为网关失联 LWT：紫红呼吸灯
        self.ctrl.commands.clear()
        r4 = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "edge_link_drop", "ttl_s": 120})
        self.assertEqual(self.ctrl.commands, ["RGB=BREATH,168,40,255,210"])
        self.assertEqual(r4["drill"]["pdm_code"], "WO-NET-OFFLINE")

        # 5. 一键恢复：灯环回归 RGB=AUTO，故障态清空
        self.ctrl.commands.clear()
        rc = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "clear"})
        self.assertEqual(rc["action"], "cleared")
        self.assertEqual(self.ctrl.commands, ["RGB=AUTO"])
        self.assertIsNone(self.hub.get_active_fault_drill())

    def test_refuses_injection_while_printing_or_laser_active(self) -> None:
        self.ctrl.telemetry["LASER"] = "400"
        with self.assertRaises(ValueError):
            self.hub.apply_fault_drill({"fault_type": "xy_motor_mismatch"})
        self.ctrl.telemetry["LASER"] = "0"
        self.jq.status = "running"
        with self.assertRaises(ValueError):
            self.hub.apply_fault_drill({"fault_type": "cavity_overtemp"})
        self.assertEqual(self.ctrl.commands, [])

    def test_ttl_auto_expiry_restores_rgb_and_fan(self) -> None:
        self.hub.apply_fault_drill({"fault_type": "cavity_overtemp", "ttl_s": 60})
        self.ctrl.commands.clear()
        # 模拟超时到期
        self.hub._fault_drill["expires_mono"] = time.monotonic() - 1.0
        self.assertIsNone(self.hub.get_active_fault_drill())
        self.assertEqual(self.ctrl.commands, ["RGB=AUTO", "FAN=0"])


if __name__ == "__main__":
    unittest.main()
