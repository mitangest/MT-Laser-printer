"""RDK X5 边缘自治规则引擎（EdgeRulesEngine）全场景单元测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

RDK_ROOT = Path(__file__).resolve().parents[1]
if str(RDK_ROOT) not in sys.path:
    sys.path.insert(0, str(RDK_ROOT))

from mt_laser_device.edge_rules import EdgeRulesEngine, sanitize_rules_config  # noqa: E402


class _FakeController:
    def __init__(self) -> None:
        self.fan_calls: list[bool] = []
        self.stop_calls: list[bool] = []

    def set_fan(self, enabled: bool) -> None:
        self.fan_calls.append(bool(enabled))

    def stop_motion(self, emergency: bool = False) -> None:
        self.stop_calls.append(bool(emergency))

    def snapshot(self) -> dict:
        return {"connection": "ready", "telemetry": {}}


class _FakeJobQueue:
    def __init__(self) -> None:
        self.aborts: list[bool] = []

    def abort_active(self, emergency: bool = False) -> bool:
        self.aborts.append(bool(emergency))
        return True


def _make_snap(
    *,
    conn: str = "ready",
    state: str = "IDLE",
    temp: str = "24.0",
    rh: str = "48.0",
    m1c: str = "120",
    m2c: str = "115",
    zc: str = "50",
    laser: str = "0",
    fan: str = "0",
    org: str = "1",
) -> dict:
    return {
        "connection": conn,
        "telemetry": {
            "STATE": state,
            "TEMP": temp,
            "RH": rh,
            "M1C": m1c,
            "M2C": m2c,
            "ZC": zc,
            "LASER": laser,
            "FAN": fan,
            "ORG": org,
        },
    }


class TestEdgeRulesEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ctrl = _FakeController()
        self.jq = _FakeJobQueue()
        self.now = 100.0
        self.engine = EdgeRulesEngine(
            self.ctrl,
            job_queue=self.jq,
            config_path=self.tmp / "edge_rules.json",
            energy_path=self.tmp / "laser_energy.json",
            clock=lambda: self.now,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_config_sanitization_and_persistence(self) -> None:
        cfg = sanitize_rules_config({"temp_fan_on_c": 50.0, "temp_estop_c": 51.0, "motor_warn_ma": 9999})
        self.assertEqual(cfg["temp_fan_on_c"], 50.0)
        self.assertEqual(cfg["temp_estop_c"], 53.0)  # 强保证 >= temp_fan_on_c + 3°C
        self.assertEqual(cfg["motor_warn_ma"], 1800)

        self.engine.update_config({"temp_fan_on_c": 40.0, "rh_warn_pct": 68.0}, persist=True)
        reloaded = EdgeRulesEngine(
            self.ctrl,
            config_path=self.tmp / "edge_rules.json",
            energy_path=self.tmp / "laser_energy.json",
        )
        self.assertEqual(reloaded.get_config()["temp_fan_on_c"], 40.0)
        self.assertEqual(reloaded.get_config()["rh_warn_pct"], 68.0)

    def test_temp_two_stage_and_hysteresis(self) -> None:
        # 正常温度：无告警，无动作
        evs = self.engine.evaluate(_make_snap(temp="36.0", fan="0"), now_mono=101.0)
        self.assertEqual(evs, [])
        self.assertEqual(self.ctrl.fan_calls, [])

        # 升至 42.5°C：一级联动自动开排烟风扇 + 触发 over_temp_warn
        evs = self.engine.evaluate(_make_snap(temp="42.5", fan="0"), now_mono=102.0)
        self.assertEqual([e["event_type"] for e in evs], ["over_temp_warn"])
        self.assertEqual(self.ctrl.fan_calls, [True])
        self.assertTrue(self.engine.snapshot()["temp_warn_active"])

        # 温度在迟滞区内（40.0°C > 42.0 - 3.0 = 39.0°C）抖动后再升至 43.0°C：绝不重复刷屏
        self.assertEqual(self.engine.evaluate(_make_snap(temp="40.0", fan="1"), now_mono=103.0), [])
        self.assertEqual(self.engine.evaluate(_make_snap(temp="43.0", fan="1"), now_mono=104.0), [])
        self.assertEqual(len(self.ctrl.fan_calls), 1)

        # 升至 55.2°C：二级过温急停，中止任务 + 急停运动 + CRITICAL over_temp
        evs = self.engine.evaluate(_make_snap(temp="55.2", fan="1"), now_mono=105.0)
        self.assertEqual([e["event_type"] for e in evs], ["over_temp"])
        self.assertEqual(evs[0]["severity"], "CRITICAL")
        self.assertEqual(self.jq.aborts, [True])
        self.assertEqual(self.ctrl.stop_calls, [True])
        self.assertTrue(self.engine.snapshot()["temp_estop_active"])
        self.assertLessEqual(self.engine.snapshot()["health_score"], 70)

        # 降温至 38.5°C（低于 39.0°C 与 52.0°C）：两级状态全部复归
        self.assertEqual(self.engine.evaluate(_make_snap(temp="38.5", fan="1"), now_mono=106.0), [])
        st = self.engine.snapshot()
        self.assertFalse(st["temp_warn_active"])
        self.assertFalse(st["temp_estop_active"])
        self.assertEqual(st["health_score"], 100)

    def test_humidity_warn_and_na_no_false_alarm(self) -> None:
        # 传感器 NA 不误报
        self.assertEqual(self.engine.evaluate(_make_snap(rh="NA"), now_mono=101.0), [])
        self.assertFalse(self.engine.snapshot()["humidity_warn"])

        # 升至 71.5%RH 触发受潮提醒
        evs = self.engine.evaluate(_make_snap(rh="71.5"), now_mono=102.0)
        self.assertEqual([e["event_type"] for e in evs], ["humidity_warn"])
        self.assertTrue(self.engine.snapshot()["humidity_warn"])

        # 迟滞区（68.5%RH > 70 - 3）不复归、不重复触发
        self.assertEqual(self.engine.evaluate(_make_snap(rh="68.5"), now_mono=103.0), [])
        self.assertTrue(self.engine.snapshot()["humidity_warn"])

        # 低于 67.0%RH 自动解除
        self.assertEqual(self.engine.evaluate(_make_snap(rh="66.8"), now_mono=104.0), [])
        self.assertFalse(self.engine.snapshot()["humidity_warn"])

    def test_motor_load_warn_sustained_and_exempt_states(self) -> None:
        # 1. HOMING 保护态下高电流持续 8 秒：必须 0 误报
        t = 101.0
        for _ in range(8):
            evs = self.engine.evaluate(_make_snap(state="HOMING", m1c="820"), now_mono=t)
            self.assertEqual(evs, [])
            t += 1.0

        # 2. 正常打印态下短时 3 秒尖峰后回落：不误报
        for _ in range(3):
            self.assertEqual(self.engine.evaluate(_make_snap(state="PRINT_RUN", m1c="760"), now_mono=t), [])
            t += 1.0
        for _ in range(6):
            self.assertEqual(self.engine.evaluate(_make_snap(state="PRINT_RUN", m1c="200"), now_mono=t), [])
            t += 1.0

        # 3. M2 持续 6 秒高于 650 mA：必须触发 motor_load_warn
        triggered = []
        for _ in range(7):
            triggered.extend(self.engine.evaluate(_make_snap(state="PRINT_RUN", m2c="720"), now_mono=t))
            t += 1.0
        self.assertEqual(len(triggered), 1)
        self.assertEqual(triggered[0]["event_type"], "motor_load_warn")
        self.assertEqual(triggered[0]["fields"]["axis"], "M2")
        self.assertIn("M2", self.engine.snapshot()["motor_warn_axes"])

        # 4. 电流回落至低负载，滑动窗口稳定后自动复归
        for _ in range(10):
            self.engine.evaluate(_make_snap(state="IDLE", m2c="100"), now_mono=t)
            t += 1.0
        self.assertEqual(self.engine.snapshot()["motor_warn_axes"], [])

    def test_laser_energy_integration_and_persistence(self) -> None:
        # 首次建立基准时间戳
        self.engine.evaluate(_make_snap(laser="0"), now_mono=200.0)
        # 500‰（20W）持续 3.0 秒 * 2 次 = 6 秒出光，折算满载 3.0 秒，能耗 = 20W * 6s / 3600 = 0.0333 Wh
        self.engine.evaluate(_make_snap(laser="500"), now_mono=203.0)
        self.engine.evaluate(_make_snap(laser="500"), now_mono=206.0)
        # 超大时间跳变（休眠 500s）应钳位到 5s 且激光 0 时不增能耗
        self.engine.evaluate(_make_snap(laser="0"), now_mono=706.0)

        eng = self.engine.snapshot()["energy"]
        self.assertAlmostEqual(eng["total_laser_sec"], 3.0, places=1)
        self.assertAlmostEqual(eng["active_emission_sec"], 6.0, places=1)
        self.assertAlmostEqual(eng["total_energy_wh"], 20.0 * 6.0 / 3600.0, places=3)

        self.engine.save_energy()
        reloaded = EdgeRulesEngine(
            self.ctrl,
            config_path=self.tmp / "edge_rules.json",
            energy_path=self.tmp / "laser_energy.json",
        )
        self.assertAlmostEqual(reloaded.snapshot()["energy"]["total_laser_sec"], 3.0, places=1)


if __name__ == "__main__":
    unittest.main()
