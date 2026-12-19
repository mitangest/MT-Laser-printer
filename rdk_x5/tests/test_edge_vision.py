"""阶段 M5 单元测试：RDK X5 端侧视觉明火/浓烟安全哨兵（抗 450nm 蓝紫光斑误报 + 离线自治急停）。"""
from __future__ import annotations

import base64
import sys
import tempfile
import unittest
from pathlib import Path

RDK_ROOT = Path(__file__).resolve().parents[1]
if str(RDK_ROOT) not in sys.path:
    sys.path.insert(0, str(RDK_ROOT))

from mt_laser_device.edge_vision import (  # noqa: E402
    ANALYSIS_H,
    ANALYSIS_W,
    EdgeVisionSentinel,
    generate_wood_background,
    make_blue_laser_frame,
    make_flame_frame,
    make_smoke_frame,
)


class _DummyController:
    def __init__(self) -> None:
        self.estop_calls = 0
        self.fan_calls: list[bool] = []

    def stop_motion(self, emergency: bool = False) -> None:
        if emergency:
            self.estop_calls += 1

    def set_fan(self, enabled: bool) -> bool:
        self.fan_calls.append(bool(enabled))
        return True


class _DummyJobQueue:
    def __init__(self) -> None:
        self.abort_calls = 0

    def abort_active(self, emergency: bool = False) -> bool:
        if emergency:
            self.abort_calls += 1
        return True


class TestEdgeVisionSentinel(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.ctrl = _DummyController()
        self.jq = _DummyJobQueue()
        self.now = 100.0
        self.sentinel = EdgeVisionSentinel(
            camera=None,
            controller=self.ctrl,
            job_queue=self.jq,
            config_path=self.tmp / "vision.json",
            bpu_model_path=self.tmp / "no_model.bin",
            snapshot_dir=self.tmp / "snaps",
            clock=lambda: self.now,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_450nm_blue_laser_spot_has_zero_false_positive(self) -> None:
        events: list[dict] = []
        self.sentinel.add_event_listener(events.append)
        for i in range(6):
            self.now += 0.4
            rgb = make_blue_laser_frame(320, 180, frame_idx=i)
            res = self.sentinel.analyze_rgb_frame(rgb, 320, 180)
            self.assertFalse(res["fire_hit"], f"第 {i + 1} 帧蓝紫激光光斑不应命中火焰")
            self.assertFalse(res["fire_triggered"])
            self.assertGreater(res["blue_ratio"], 0.005)
        self.assertEqual(events, [])
        self.assertEqual(self.ctrl.estop_calls, 0)
        self.assertEqual(self.jq.abort_calls, 0)

    def test_flame_three_consecutive_frames_triggers_offline_estop_without_network(self) -> None:
        # 故意不绑定任何网络/MQTT 事件监听器，验证完全断网状态下仍 100% 执行边缘离线自治急停！
        res1 = self.sentinel.analyze_rgb_frame(make_flame_frame(320, 180, frame_idx=0), 320, 180)
        self.now += 0.4
        res2 = self.sentinel.analyze_rgb_frame(make_flame_frame(320, 180, frame_idx=1), 320, 180)
        self.assertFalse(res1["fire_triggered"])
        self.assertFalse(res2["fire_triggered"])
        self.assertEqual(self.ctrl.estop_calls, 0)

        self.now += 0.4
        res3 = self.sentinel.analyze_rgb_frame(make_flame_frame(320, 180, frame_idx=2), 320, 180)
        self.assertTrue(res3["fire_triggered"])
        self.assertTrue(res3["estop_executed"])
        self.assertGreaterEqual(res3["fire_score"], 0.70)
        self.assertIsNotNone(res3["fire_bbox"])
        # 验证断网状态下已毫秒级执行本地急停 + 中止队列 + 开启排烟
        self.assertEqual(self.ctrl.estop_calls, 1)
        self.assertEqual(self.jq.abort_calls, 1)
        self.assertEqual(self.ctrl.fan_calls, [True])

        # 验证生成的事件载荷包含合法带框 JPEG 抓拍图
        self.assertEqual(len(res3["events"]), 1)
        ev = res3["events"][0]
        self.assertEqual(ev["event_type"], "fire_smoke")
        self.assertEqual(ev["severity"], "CRITICAL")
        jpg = base64.b64decode(ev["fields"]["snapshot_b64"])
        self.assertTrue(jpg.startswith(b"\xff\xd8"))
        self.assertTrue(Path(ev["fields"]["local_snapshot"]).is_file())

    def test_static_small_warm_patch_without_flicker_does_not_false_alarm(self) -> None:
        # 构造静态无闪烁中小暖色贴纸（约 1.5% 面积，连续帧像素完全静止不动）
        buf = generate_wood_background(ANALYSIS_W, ANALYSIS_H, seed=0)
        y0, y1 = int(ANALYSIS_H * 0.40), int(ANALYSIS_H * 0.58)
        x0, x1 = int(ANALYSIS_W * 0.44), int(ANALYSIS_W * 0.54)
        for y in range(y0, y1):
            row = y * ANALYSIS_W * 3
            for x in range(x0, x1):
                idx = row + x * 3
                buf[idx], buf[idx + 1], buf[idx + 2] = 240, 150, 30
        static_frame = bytes(buf)
        # 首帧 prev_r 为空可能命中 1 帧，但第 2、3、4 帧无闪烁也无面积增长应归零不触发 3 帧告警
        triggered = False
        for _ in range(5):
            self.now += 0.4
            r = self.sentinel.analyze_rgb_frame(static_frame, ANALYSIS_W, ANALYSIS_H)
            triggered = triggered or r["fire_triggered"]
        self.assertFalse(triggered)
        self.assertEqual(self.ctrl.estop_calls, 0)

    def test_warm_cardboard_with_cmos_noise_has_zero_false_positive(self) -> None:
        """回归真机实测场景：暖光照明下的瓦楞纸板 RGB~(218,133,105) 叠加 USB 摄像头强抖动必须 0 误报。"""
        events: list[dict] = []
        self.sentinel.add_event_listener(events.append)
        for frame_idx in range(10):
            self.now += 0.4
            buf = bytearray(ANALYSIS_W * ANALYSIS_H * 3)
            for y in range(ANALYSIS_H):
                row = y * ANALYSIS_W * 3
                for x in range(ANALYSIS_W):
                    noise = ((x * 17 + y * 13 + frame_idx * 29) % 24) - 12
                    idx = row + x * 3
                    if 10 <= y <= 34 and 15 <= x <= 55:
                        buf[idx] = max(0, min(232, 216 + noise))
                        buf[idx + 1] = max(0, min(200, 135 + noise))
                        buf[idx + 2] = max(0, min(160, 100 + noise))
                    else:
                        buf[idx], buf[idx + 1], buf[idx + 2] = 128, 118, 108
            res = self.sentinel.analyze_rgb_frame(bytes(buf), ANALYSIS_W, ANALYSIS_H)
            self.assertFalse(res["fire_hit"], f"第 {frame_idx + 1} 帧暖色纸板+噪点不应命中明火")
        self.assertEqual(events, [])
        self.assertEqual(self.ctrl.estop_calls, 0)

    def test_smoke_haze_sequence_triggers_smoke_warn_and_fan(self) -> None:
        events: list[dict] = []
        self.sentinel.add_event_listener(events.append)
        # 先喂 2 帧清晰高纹理木板建立基线
        for i in range(2):
            self.now += 0.4
            bg = bytes(generate_wood_background(320, 180, seed=i))
            self.sentinel.analyze_rgb_frame(bg, 320, 180)
        # 再喂连续 3 帧浓烟雾化画面
        last_res = None
        for i in range(3):
            self.now += 0.4
            sm = make_smoke_frame(320, 180, density=0.82, frame_idx=i)
            last_res = self.sentinel.analyze_rgb_frame(sm, 320, 180)

        self.assertIsNotNone(last_res)
        self.assertTrue(last_res["smoke_triggered"])
        self.assertTrue(last_res["fan_executed"])
        self.assertEqual(self.ctrl.fan_calls, [True])
        self.assertEqual(self.ctrl.estop_calls, 0)
        self.assertTrue(any(e["event_type"] == "smoke_warn" for e in events))

    def test_demo_injection_drill_only_never_triggers_hardware_estop(self) -> None:
        events: list[dict] = []
        self.sentinel.add_event_listener(events.append)
        res = self.sentinel.inject_demo_scenario("flame_drill", drill_only=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["fire_detected"])
        self.assertFalse(res["estop_executed"])
        self.assertEqual(res["events_emitted"], 1)
        self.assertEqual(self.ctrl.estop_calls, 0)
        self.assertEqual(self.jq.abort_calls, 0)

        res_blue = self.sentinel.inject_demo_scenario("blue_laser_safe", drill_only=True)
        self.assertTrue(res_blue["ok"])
        self.assertFalse(res_blue["fire_detected"])
        self.assertEqual(res_blue["events_emitted"], 0)


if __name__ == "__main__":
    unittest.main()
