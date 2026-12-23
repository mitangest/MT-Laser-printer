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
        self.estop_calls = 0
        self.inhibited = False
        self.fault_locked = False
        self.fault_reason = ""
        self._prev_inhibited = None
        self.moved = 0
        self.telemetry = {"STATE": "IDLE", "ZS": "IDLE", "LASER": "0", "FAN": "0", "TEMP": "24.5", "RH": "48.0"}

    def snapshot(self) -> dict:
        return {
            "connection": "ready",
            "busy": False,
            "sleeping": False,
            "inhibited": self.inhibited,
            "fault_drill_locked": self.fault_locked,
            "fault_drill_lock_reason": self.fault_reason,
            "info": {"RGB": "1", "FAN": "1", "LASER": "1"},
            "telemetry": dict(self.telemetry),
            "logs": [],
        }

    def wake(self) -> bool:
        self.woke += 1
        return True

    def is_fault_drill_locked(self) -> bool:
        return self.fault_locked

    def fault_drill_lock_reason(self) -> str:
        return self.fault_reason

    def set_fault_drill_lock(self, locked: bool, reason: str = "") -> dict:
        was = self.fault_locked
        if locked:
            if not was:
                self._prev_inhibited = self.inhibited
            self.fault_locked = True
            self.fault_reason = reason or "故障急停"
            self.inhibited = True
            return {"locked": True, "was_locked": was}
        self.fault_locked = False
        self.fault_reason = ""
        if was and self._prev_inhibited is False:
            self.inhibited = False
        self._prev_inhibited = None
        return {"locked": False, "was_locked": was}

    def stop_motion(self, emergency: bool = False) -> None:
        if emergency:
            self.estop_calls += 1
            self.inhibited = True
            self.telemetry["LASER"] = "0"
            self.commands.append("ESTOP")

    def execute_sync(self, command: str, timeout: float = 2.0, allow_inhibited: bool = False) -> dict:
        assert allow_inhibited is True, "安全停机与警示外设指令必须在操作锁状态下也能生效"
        self.commands.append(command)
        if command == "ESTOP":
            self.estop_calls += 1
            self.telemetry["LASER"] = "0"
        elif command == "FAN=1":
            self.telemetry["FAN"] = "1"
        elif command == "FAN=0":
            self.telemetry["FAN"] = "0"
        return {"OK": "1"}

    def step(self, dx: float, dy: float, rpm: int) -> bool:
        self.moved += 1
        return True

    def home_all(self) -> bool:
        self.moved += 1
        return True

    def unlock_controls(self) -> bool:
        if self.fault_locked:
            return False
        self.inhibited = False
        return True

    def set_fan_sync(self, enabled: bool) -> dict:
        self.telemetry["FAN"] = "1" if enabled else "0"
        self.commands.append("FAN=1" if enabled else "FAN=0")
        return {"OK": "1"}

    def aim(self, enabled: bool, permille: int = 50, sync: bool = False) -> dict:
        self.telemetry["LASER"] = str(permille if enabled else 0)
        self.commands.append(f"AIM={'ON' if enabled else 'OFF'}")
        return {"OK": "1"}

    def is_local_maintenance_locked(self) -> bool:
        return False


class _FakeCalib:
    def snapshot(self) -> dict:
        return {"height": {}, "region": {"enabled": False}}

    def aim_on(self, *args, **kwargs):
        return {"ok": True}

    def aim_off(self, *args, **kwargs):
        return {"ok": True}


class _FakeQueue:
    def __init__(self) -> None:
        self.status = "idle"
        self.aborted_emergency = 0

    def snapshot(self) -> dict:
        return {"streamer": {"status": self.status}, "jobs": []}

    def abort_active(self, emergency: bool = False) -> bool:
        if emergency:
            self.aborted_emergency += 1
        self.status = "idle"
        return True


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

    def test_rpc_inject_all_four_presets_motor_lock_and_clean_recovery(self) -> None:
        # 1. CoreXY 电流失配：先急停锁定电机与激光，再点亮红橙呼吸灯环并拉响蜂鸣器警报，不启动风扇
        r1 = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "xy_motor_mismatch", "ttl_s": 120})
        self.assertEqual(r1["action"], "injected")
        self.assertTrue(r1["motor_locked"])
        self.assertTrue(self.ctrl.is_fault_drill_locked())
        self.assertEqual(self.ctrl.commands, ["ESTOP", "RGB=BREATH,255,35,0,235", "BUZZ=ALARM"])
        self.assertIn("蜂鸣器急促警报已拉响", r1["effects"])
        self.assertIsNotNone(self.hub.get_active_fault_drill())
        self.assertEqual(self.hub.get_active_fault_drill()["pdm_code"], "WO-PDM-XY")

        # 急停锁定期间：运动/回零/解锁/开弱光/巡边全部被拒绝，仅安全停机与风扇/关光放行
        for blocked_jog in (
            {"action": "step", "dx": 5, "dy": 0, "rpm": 40},
            {"action": "home_all"},
            {"action": "unlock"},
            {"action": "laser", "permille": 20},
        ):
            with self.assertRaises(PermissionError):
                self.hub.handle_jog(blocked_jog)
        with self.assertRaises(PermissionError):
            self.hub.handle_calibration_region({"action": "aim_on", "permille": 30})
        self.assertEqual(self.ctrl.moved, 0)
        self.assertTrue(self.hub.handle_jog({"action": "stop"})["ok"])
        self.assertTrue(self.hub.handle_jog({"action": "laser", "permille": 0})["ok"])

        # 2. 切换为腔体过温：硬件急停锁定 + 纯红常亮灯环 + 蜂鸣器警报 + 开启真实排烟风扇
        self.ctrl.commands.clear()
        r2 = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "cavity_overtemp", "ttl_s": 120})
        self.assertTrue(r2["motor_locked"])
        self.assertTrue(self.ctrl.is_fault_drill_locked())
        self.assertEqual(self.ctrl.commands, ["ESTOP", "RGB=SOLID,255,10,10,250", "BUZZ=ALARM", "FAN=1"])
        self.assertIn("物理排烟风扇已自动启动", r2["effects"])

        # 3. 切换为 SHT4x 断线：硬件急停锁定 + 琥珀呼吸灯 + 蜂鸣器警报 + 自动关闭刚才因过温开启的排烟风扇
        self.ctrl.commands.clear()
        r3 = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "sht4x_disconnect", "ttl_s": 120})
        self.assertTrue(r3["motor_locked"])
        self.assertTrue(self.ctrl.is_fault_drill_locked())
        self.assertEqual(self.ctrl.commands, ["ESTOP", "RGB=BREATH,255,140,0,220", "BUZZ=ALARM", "FAN=0"])
        self.assertEqual(r3["fault_type"], "sht4x_disconnect")

        # 4. 切换为网关失联 LWT：不触发急停、解除本地电机急停锁（边缘自治）、自动关闭蜂鸣器，仅亮紫红呼吸灯
        self.ctrl.commands.clear()
        r4 = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "edge_link_drop", "ttl_s": 120})
        self.assertFalse(r4["motor_locked"])
        self.assertFalse(self.ctrl.is_fault_drill_locked())
        self.assertEqual(self.ctrl.commands, ["RGB=BREATH,168,40,255,210", "BUZZ=OFF"])
        self.assertNotIn("BUZZ=ALARM", self.ctrl.commands)
        self.assertEqual(r4["drill"]["pdm_code"], "WO-NET-OFFLINE")
        # 失联故障期间本地仍可正常操作（不锁电机）
        self.assertTrue(self.hub.handle_jog({"action": "step", "dx": 2, "dy": 0, "rpm": 30})["ok"])
        self.assertEqual(self.ctrl.moved, 1)

        # 5. 一键恢复：灯环回归 RGB=AUTO，故障态清空（此前已静音不再重复发 BUZZ=OFF）
        self.ctrl.commands.clear()
        rc = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "clear"})
        self.assertEqual(rc["action"], "cleared")
        self.assertFalse(self.ctrl.is_fault_drill_locked())
        self.assertEqual(self.ctrl.commands, ["RGB=AUTO"])
        self.assertIsNone(self.hub.get_active_fault_drill())

    def test_edge_link_drop_direct_never_sounds_buzzer(self) -> None:
        r = execute_hub_rpc(self.hub, "fault_drill", {"fault_type": "edge_link_drop", "ttl_s": 120})
        self.assertFalse(r["motor_locked"])
        self.assertEqual(self.ctrl.commands, ["RGB=BREATH,168,40,255,210"])
        self.assertNotIn("BUZZ=ALARM", self.ctrl.commands)

    def test_active_job_triggers_immediate_estop_abort_for_non_link_faults(self) -> None:
        self.ctrl.telemetry["LASER"] = "400"
        self.jq.status = "running"
        res = self.hub.apply_fault_drill({"fault_type": "cavity_overtemp", "ttl_s": 120})
        self.assertTrue(res["motor_locked"])
        self.assertEqual(self.jq.aborted_emergency, 1)
        self.assertGreaterEqual(self.ctrl.estop_calls, 1)
        self.assertTrue(self.ctrl.is_fault_drill_locked())
        self.assertEqual(self.ctrl.telemetry["LASER"], "0")

    def test_ttl_auto_expiry_unlocks_motors_and_restores_rgb_and_fan(self) -> None:
        self.hub.apply_fault_drill({"fault_type": "cavity_overtemp", "ttl_s": 60})
        self.assertTrue(self.ctrl.is_fault_drill_locked())
        self.ctrl.commands.clear()
        # 模拟超时到期
        self.hub._fault_drill["expires_mono"] = time.monotonic() - 1.0
        self.assertIsNone(self.hub.get_active_fault_drill())
        self.assertFalse(self.ctrl.is_fault_drill_locked())
        self.assertEqual(self.ctrl.commands, ["BUZZ=OFF", "RGB=AUTO", "FAN=0"])

    def test_real_device_controller_enforces_fault_drill_lock(self) -> None:
        from mt_laser_device.controller import DeviceController
        from mt_laser_device.usb_link import Rejected

        ctrl = DeviceController(lambda **kw: None, lambda d: None, clock=lambda: 100.0)
        ctrl.state.update(
            connection="ready",
            telemetry={"STATE": "IDLE", "ZS": "IDLE", "LASER": "0"},
            telemetry_at=100.0,
            inhibited=False,
            info={"LIM": "1", "Z_CUR": "1", "LASER": "1", "RGB": "1", "FAN": "1"},
        )
        ctrl.set_fault_drill_lock(True, reason="XY 电流失配")
        self.assertTrue(ctrl.is_fault_drill_locked())
        self.assertTrue(ctrl.snapshot()["inhibited"])
        self.assertFalse(ctrl.unlock_controls())
        self.assertFalse(ctrl.step(5.0, 0.0, 40))
        self.assertFalse(ctrl.home_all())
        self.assertFalse(ctrl.begin_hold("XY", "R", 40))
        with self.assertRaises(Rejected):
            ctrl.execute_sync("GOTO=10.0,10.0,40", allow_inhibited=True)
        # 安全白名单应放行 BUZZ= 与 RGB=，不因急停锁拦截
        from mt_laser_device.controller import _is_cmd_allowed_under_fault_drill_lock
        self.assertTrue(_is_cmd_allowed_under_fault_drill_lock("BUZZ=ALARM"))
        self.assertTrue(_is_cmd_allowed_under_fault_drill_lock("BUZZ=OFF"))
        self.assertFalse(_is_cmd_allowed_under_fault_drill_lock("GOTO=10,10,40"))

        # 解除锁定后还原为原先未锁定态
        ctrl.set_fault_drill_lock(False)
        self.assertFalse(ctrl.is_fault_drill_locked())
        self.assertFalse(ctrl.snapshot()["inhibited"])

    def test_real_cloud_offline_triggers_purple_ring_alert_and_auto_recovers(self) -> None:
        """验证 RDK 真实断网时自动亮紫红呼吸灯环、不锁电机不响警报、不中断打印，重连后自动归绿恢复。"""
        class _FakeRelay:
            def __init__(self, enabled: bool = True, connected: bool = True, buffered: int = 0, err: str = "") -> None:
                self.enabled = enabled
                self.connected = connected
                self.buffered = buffered
                self.replayed = 0
                self.err = err

            def snapshot(self) -> dict:
                return {
                    "enabled": self.enabled,
                    "connected": self.connected,
                    "offline_buffered": self.buffered,
                    "replayed_total": self.replayed,
                    "last_error": self.err,
                }

        mqtt_r = _FakeRelay(enabled=True, connected=True)
        wss_r = _FakeRelay(enabled=True, connected=True)
        self.hub.set_mqtt_relay(mqtt_r)
        self.hub.set_cloud_relay(wss_r)

        # 1. 初始在线 -> 标记曾经连上过云端，不触发离线警示
        st0 = self.hub.sync_cloud_link_state(now_mono=100.0)
        self.assertFalse(st0["offline"])
        self.assertIsNone(self.hub.get_cloud_link_alert(now_mono=100.0))
        self.assertEqual(self.ctrl.commands, [])

        # 2. 双链路突然真断开 -> 1 秒短抖动在防抖窗内不误报
        mqtt_r.connected = False
        mqtt_r.err = "MQTT 链路意外中断"
        mqtt_r.buffered = 4
        wss_r.connected = False
        wss_r.err = "云端 WSS 10s 无响应"
        st1 = self.hub.sync_cloud_link_state(now_mono=101.0)
        self.assertFalse(st1["offline"])
        self.assertEqual(self.ctrl.commands, [])

        # 3. 持续断网超过防抖窗 (2.0s) -> 唤醒屏幕、亮紫红呼吸灯环、暴露离线横幅，且绝不锁电机/绝不响蜂鸣器警报
        st2 = self.hub.sync_cloud_link_state(now_mono=103.5)
        self.assertTrue(st2["offline"])
        self.assertEqual(self.ctrl.commands, ["RGB=BREATH,168,40,255,210"])
        self.assertNotIn("BUZZ=ALARM", self.ctrl.commands)
        self.assertNotIn("ESTOP", self.ctrl.commands)
        self.assertFalse(self.ctrl.is_fault_drill_locked())
        self.assertEqual(self.ctrl.woke, 1)
        # 边缘自治：本地步进操控仍正常放行
        self.assertTrue(self.hub.handle_jog({"action": "step", "dx": 3, "dy": 0, "rpm": 30})["ok"])
        self.assertEqual(self.ctrl.moved, 1)

        alert = self.hub.get_cloud_link_alert(now_mono=103.5)
        self.assertIsNotNone(alert)
        self.assertEqual(alert["state"], "offline")
        self.assertEqual(alert["badge_text"], "云端离线")
        self.assertEqual(alert["offline_buffered"], 4)
        self.assertIn("MQTT 链路意外中断", alert["banner_sub"])

        # 4. 若此时叠加高优先级硬件故障演练并清除，清除后仍真离线则必须保持紫红灯环而非误归绿
        self.ctrl.commands.clear()
        self.hub.apply_fault_drill({"fault_type": "cavity_overtemp", "ttl_s": 60})
        self.ctrl.commands.clear()
        self.hub.clear_fault_drill(reason="manual")
        self.assertIn("RGB=BREATH,168,40,255,210", self.ctrl.commands)
        self.assertNotIn("RGB=AUTO", self.ctrl.commands)

        # 5. 网络恢复重新上线 -> 自动下发 RGB=AUTO 恢复绿光，展示 4.5s 绿色重连横幅后自动消失
        self.ctrl.commands.clear()
        mqtt_r.connected = True
        mqtt_r.err = ""
        mqtt_r.buffered = 0
        mqtt_r.replayed = 4
        st3 = self.hub.sync_cloud_link_state(now_mono=120.0)
        self.assertFalse(st3["offline"])
        self.assertEqual(self.ctrl.commands, ["RGB=AUTO"])
        rec_alert = self.hub.get_cloud_link_alert(now_mono=121.0)
        self.assertIsNotNone(rec_alert)
        self.assertEqual(rec_alert["state"], "recovered")
        self.assertIsNone(self.hub.get_cloud_link_alert(now_mono=126.0))

    def test_real_cloud_offline_defers_rgb_during_active_print_and_applies_after_finish(self) -> None:
        """打印过程中发生真离线：绝不中断打印或覆盖作业安全灯，作业结束后若仍离线再切紫红呼吸警示。"""
        class _FakeRelay:
            def __init__(self, connected: bool) -> None:
                self.connected = connected

            def snapshot(self) -> dict:
                return {"enabled": True, "connected": self.connected, "offline_buffered": 2, "last_error": "timeout"}

        relay = _FakeRelay(connected=True)
        self.hub.set_mqtt_relay(relay)
        self.hub.sync_cloud_link_state(now_mono=200.0)

        # 模拟打印进行中时断网
        self.ctrl.telemetry["LASER"] = "500"
        self.jq.status = "running"
        relay.connected = False
        self.hub.sync_cloud_link_state(now_mono=201.0)
        st_run = self.hub.sync_cloud_link_state(now_mono=204.0)
        self.assertTrue(st_run["offline"])
        self.assertEqual(self.jq.aborted_emergency, 0)
        self.assertEqual(self.ctrl.estop_calls, 0)
        self.assertEqual(self.ctrl.commands, [])  # 作业中不抢灯环

        # 作业结束回到空闲，且仍离线 -> 立刻补发紫红呼吸警示灯环
        self.ctrl.telemetry["LASER"] = "0"
        self.jq.status = "idle"
        self.hub.sync_cloud_link_state(now_mono=206.0)
        self.assertEqual(self.ctrl.commands, ["RGB=BREATH,168,40,255,210"])

    def test_local_only_mode_never_triggers_cloud_offline_alert(self) -> None:
        """未启用云端中继的纯本地模式下绝不误报离线或修改灯环。"""
        st = self.hub.sync_cloud_link_state(now_mono=500.0)
        self.assertFalse(st["enabled"])
        self.assertFalse(st["offline"])
        self.assertIsNone(self.hub.get_cloud_link_alert(now_mono=500.0))
        self.assertEqual(self.ctrl.commands, [])

    def test_clock_jump_triggers_immediate_cloud_reconnect_and_sntp_parser(self) -> None:
        """验证开机系统时钟从 2000 年跳变到当前年份时立即触发快连，且 SNTP 解包准确。"""
        import struct
        sys.path.insert(0, str(RDK_ROOT / "deploy"))
        import fast_time_sync as fts  # noqa: E402

        # 1. 验证标准 48 字节 SNTP 包解析与年份边界过滤
        target_unix = 1798022400  # 2026-12-23
        pkt_ok = struct.pack("!12I", 0x1C000000, 0, 0, 0, 0, 0, 0, 0, 0, 0, target_unix + fts.NTP_EPOCH_DELTA, 0x80000000)
        parsed = fts.parse_sntp_packet(pkt_ok)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed, target_unix + 0.5, places=2)
        # 2000 年无效包必须被拒收
        pkt_old = struct.pack("!12I", 0x1C000000, 0, 0, 0, 0, 0, 0, 0, 0, 0, 946684800 + fts.NTP_EPOCH_DELTA, 0)
        self.assertIsNone(fts.parse_sntp_packet(pkt_old))

        # 2. 验证断连态下系统时钟发生大幅跳变（>5s）时，hub 自动唤醒所有中继跳过退避重连
        class _WakeRelay:
            def __init__(self) -> None:
                self.reconn_calls = 0

            def snapshot(self) -> dict:
                return {"enabled": True, "connected": False, "last_error": "cert not yet valid"}

            def trigger_reconnect(self) -> None:
                self.reconn_calls += 1

        r_mq = _WakeRelay()
        r_ws = _WakeRelay()
        self.hub.set_mqtt_relay(r_mq)
        self.hub.set_cloud_relay(r_ws)
        # 模拟上次记录的 wall clock 停留在 2000-01-01，而此刻已跳变至当前年份
        self.hub._cloud_last_wall_ts = 946684800.0
        self.hub._cloud_last_mono_ts = 100.0
        self.hub.sync_cloud_link_state(now_mono=101.0)
        self.assertGreaterEqual(r_mq.reconn_calls, 1)
        self.assertGreaterEqual(r_ws.reconn_calls, 1)


if __name__ == "__main__":
    unittest.main()
