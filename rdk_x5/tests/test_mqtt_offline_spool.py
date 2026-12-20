"""RDK X5 边缘断网持久化环形缓存与恢复自动补传（Store-and-Forward）单测。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

RDK_ROOT = Path(__file__).resolve().parents[1]
if str(RDK_ROOT) not in sys.path:
    sys.path.insert(0, str(RDK_ROOT))

from mt_laser_device.mqtt_bridge import MqttRelayAdapter, topic_event_post, topic_property_post  # noqa: E402


class _FakeHub:
    def __init__(self) -> None:
        self.controller = None
        self.edge_rules = None
        self.pairing = type("_P", (), {"device_id": "mt-laser-test"})()

    def status_payload(self) -> dict:
        return {
            "device": {
                "telemetry": {
                    "TEMP": "32.4",
                    "RH": "47.2",
                    "M1C": "160",
                    "M2C": "165",
                    "ZC": "85",
                    "LASER": "0",
                    "FAN": "0",
                    "STATE": "IDLE",
                }
            },
            "rules_state": {"rh_pct": 47.2, "health_score": 98, "sensor_fault": False},
        }


class TestMqttOfflineSpool(unittest.TestCase):
    def test_offline_buffer_persist_reload_and_fifo_replay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            spool = tmp / "offline_spool.jsonl"
            shadow = tmp / "shadow.json"
            hub = _FakeHub()

            # 1. 断网状态下产生规则事件与精简遥测，必须落盘到 offline_spool.jsonl
            adapter = MqttRelayAdapter(
                hub,
                url="mqtt://127.0.0.1:1883",
                device_id="mt-laser-test",
                shadow_path=shadow,
                spool_path=spool,
                max_spool_items=32,
            )
            adapter.publish_rule_event(
                {"event_type": "over_temp", "severity": "WARN", "title": "本地过温自治", "detail": "已开启排烟"}
            )
            compact = adapter._build_compact_offline_property()
            adapter._enqueue_offline("property", topic_property_post("mt-laser-test"), compact, qos=1)
            self.assertEqual(adapter.snapshot()["offline_buffered"], 2)
            self.assertTrue(spool.is_file())

            # 2. 模拟 RDK 重启：新实例必须自动从磁盘恢复这 2 条待补传记录
            restarted = MqttRelayAdapter(
                hub,
                url="mqtt://127.0.0.1:1883",
                device_id="mt-laser-test",
                shadow_path=shadow,
                spool_path=spool,
                max_spool_items=32,
            )
            self.assertEqual(restarted.snapshot()["offline_buffered"], 2)

            # 3. 模拟恢复联网：按 FIFO 顺序补传、每条带 replayed=True，并追加汇总通知事件且清空磁盘缓存
            sent: list[tuple[str, dict]] = []

            def _fake_publish(topic: str, payload: dict, *, qos: int = 0, retain: bool = False) -> bool:
                sent.append((topic, payload))
                return True

            restarted._connected = True
            restarted._publish_json = _fake_publish  # type: ignore[method-assign]
            n_prop, n_evt = restarted.flush_offline_spool()
            self.assertEqual((n_prop, n_evt), (1, 1))
            self.assertEqual(restarted.snapshot()["offline_buffered"], 0)
            self.assertEqual(restarted.snapshot()["replayed_total"], 2)
            self.assertFalse(spool.exists())

            # 发送顺序：事件(replayed) -> 遥测(replayed) -> 补传完成汇总通知(edge_offline_replayed)
            self.assertEqual(len(sent), 3)
            self.assertEqual(sent[0][0], topic_event_post("mt-laser-test"))
            self.assertTrue(sent[0][1]["replayed"])
            self.assertEqual(sent[1][0], topic_property_post("mt-laser-test"))
            self.assertTrue(sent[1][1]["replayed"])
            self.assertEqual(sent[2][1]["event_type"], "edge_offline_replayed")

    def test_mid_flush_disconnect_preserves_remaining_items(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            spool = tmp / "offline_spool.jsonl"
            adapter = MqttRelayAdapter(
                _FakeHub(),
                url="mqtt://127.0.0.1:1883",
                device_id="mt-laser-test",
                shadow_path=tmp / "shadow.json",
                spool_path=spool,
            )
            for i in range(3):
                adapter.publish_rule_event({"event_type": f"evt_{i}", "severity": "INFO", "title": f"事件{i}"})
            self.assertEqual(adapter.snapshot()["offline_buffered"], 3)

            calls = 0

            def _flaky_publish(topic: str, payload: dict, *, qos: int = 0, retain: bool = False) -> bool:
                nonlocal calls
                calls += 1
                return calls == 1  # 第 1 条成功，第 2 条途中再次断网

            adapter._connected = True
            adapter._publish_json = _flaky_publish  # type: ignore[method-assign]
            n_prop, n_evt = adapter.flush_offline_spool()
            self.assertEqual((n_prop, n_evt), (0, 1))
            self.assertEqual(adapter.snapshot()["offline_buffered"], 2)
            remaining_lines = [ln for ln in spool.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(remaining_lines), 2)
            self.assertEqual(json.loads(remaining_lines[0])["payload"]["event_type"], "evt_1")


if __name__ == "__main__":
    unittest.main()
