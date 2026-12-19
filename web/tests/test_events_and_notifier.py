"""MT-Laser 阶段 M2：云端告警中心、现场自动抓拍、Webhook 推送与冷却防刷屏端到端单测。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = Path(__file__).resolve().parents[2]
RDK_ROOT = REPO_ROOT / "rdk_x5"
WEB_SERVER_DIR = REPO_ROOT / "web" / "server"
TESTS_DIR = Path(__file__).resolve().parent
for p in (str(RDK_ROOT), str(WEB_SERVER_DIR), str(TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mt_laser_device.calibration import CalibrationManager  # noqa: E402
from mt_laser_device.edge_rules import EdgeRulesEngine  # noqa: E402
from mt_laser_device.job_queue import JobQueueManager  # noqa: E402
from mt_laser_device.lan_api import DeviceHubService, PairingStore  # noqa: E402
from mt_laser_device.mqtt_bridge import MqttRelayAdapter  # noqa: E402
from mt_laser_device.preview import PreviewCamera, PreviewController  # noqa: E402
from mt_laser_device.print_streamer import PrintStreamer  # noqa: E402
from app import CloudWebServer  # noqa: E402
from notifier import build_webhook_payload, mask_webhook_url  # noqa: E402
from test_mqtt_iot import MiniMqttBroker  # noqa: E402


class TestNotifierHelpers(unittest.TestCase):
    def test_mask_webhook_url_and_provider_payloads(self) -> None:
        secret = "secret_key_987654321"
        masked_q = mask_webhook_url(f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={secret}")
        self.assertNotIn(secret, masked_q)
        self.assertIn("****", masked_q)

        masked_p = mask_webhook_url(f"https://open.feishu.cn/open-apis/bot/v2/hook/{secret}")
        self.assertNotIn(secret, masked_p)
        self.assertIn("****", masked_p)

        ev = {
            "id": 7,
            "device_id": "mt-laser-01",
            "severity": "critical",
            "event_type": "over_temp",
            "title": "严重过温急停",
            "detail": "56.2°C >= 55.0°C",
            "has_snapshot": True,
            "snapshot_url": "/api/v1/iot/events/7/snapshot",
        }
        self.assertEqual(build_webhook_payload("wecom", ev)["msgtype"], "markdown")
        self.assertEqual(build_webhook_payload("dingtalk", ev)["msgtype"], "markdown")
        self.assertEqual(build_webhook_payload("feishu", ev)["msg_type"], "text")
        gen = build_webhook_payload("generic", ev)
        self.assertEqual(gen["event_type"], "over_temp")
        self.assertTrue(gen["has_snapshot"])


class TestEventsAndNotifierEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

        # 1. 启动 Mock Webhook 接收服务器
        self.received_webhooks: list[dict[str, Any]] = []
        wh_app = web.Application()

        async def _hook_handler(req: web.Request) -> web.Response:
            self.received_webhooks.append(await req.json())
            return web.json_response({"errcode": 0, "errmsg": "ok"})

        wh_app.router.add_post("/hook/token_secret_abc123456", _hook_handler)
        self.wh_server = TestServer(wh_app)
        await self.wh_server.start_server()
        self.wh_url = str(self.wh_server.make_url("/hook/token_secret_abc123456"))

        # 2. 启动内置 MQTT 测试 Broker + 云端 Web 服务端
        self.broker = MiniMqttBroker()
        self.broker_port = await self.broker.start()
        self.cloud = CloudWebServer(
            web_root=REPO_ROOT / "web",
            db_path=self.tmp / "cloud.db",
            uploads_dir=self.tmp / "uploads",
            mqtt_enabled=True,
            mqtt_host="127.0.0.1",
            mqtt_port=self.broker_port,
        )
        self.cloud.db.upsert_user("adm", "Adm!1234", "admin", "管理员")
        self.cloud.db.upsert_user("usr", "Usr!1234", "user", "普通用户")
        self.server = TestServer(self.cloud.build_app())
        await self.server.start_server()
        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        await self.admin.start_server()
        await self.user.start_server()

        # 3. 启动仿真 RDK 设备（带 PreviewCamera + EdgeRulesEngine + MqttRelayAdapter）
        self.ctrl = PreviewController()
        self.cam = PreviewCamera()
        self.cal = CalibrationManager(path=self.tmp / "cal.json")
        self.strm = PrintStreamer(self.ctrl, calibration=self.cal, camera=self.cam)
        self.jq = JobQueueManager(self.strm, calibration=self.cal, controller=self.ctrl, root=self.tmp / "jobs")
        self.rules = EdgeRulesEngine(
            self.ctrl,
            job_queue=self.jq,
            config_path=self.tmp / "edge_rules.json",
            energy_path=self.tmp / "laser_energy.json",
        )
        self.hub = DeviceHubService(
            self.ctrl,
            self.cal,
            self.jq,
            camera=self.cam,
            pairing=PairingStore(path=self.tmp / "lan_auth.json", device_id="mt-laser-m2"),
        )
        self.hub.set_edge_rules(self.rules)
        self.mqtt = MqttRelayAdapter(
            self.hub,
            url=f"mqtt://127.0.0.1:{self.broker_port}",
            device_id="mt-laser-m2",
            keepalive_s=10,
            property_interval_s=0.25,
            shadow_path=self.tmp / "shadow.json",
        )
        self.hub.set_mqtt_relay(self.mqtt)
        self.rules.add_event_listener(self.mqtt.publish_rule_event)

        await self._wait_until(
            lambda: bool(self.cloud.mqtt_hub and self.cloud.mqtt_hub.connected),
            "云端 MQTT 连接超时",
        )
        self.mqtt.start()
        await self._wait_until(
            lambda: bool(
                self.cloud.mqtt_hub
                and self.cloud.mqtt_hub.is_device_online("mt-laser-m2")
                and self.cloud.mqtt_hub.get_device_status("mt-laser-m2") is not None
            ),
            "仿真 RDK 设备 MQTT 上线超时",
        )

    async def asyncTearDown(self) -> None:
        try:
            self.mqtt.stop()
        except Exception:
            pass
        try:
            self.ctrl.close()
        except Exception:
            pass
        await self.admin.close()
        await self.user.close()
        await self.server.close()
        await self.wh_server.close()
        await self.broker.stop()
        self._tmp.cleanup()

    async def _wait_until(self, pred, err_msg: str, timeout_s: float = 4.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if pred():
                return
            await asyncio.sleep(0.05)
        self.fail(err_msg)

    async def test_events_snapshot_webhook_cooldown_shadow_and_rbac(self) -> None:
        self.assertEqual((await self.admin.post("/api/v1/auth/login", json={"username": "adm", "password": "Adm!1234"})).status, 200)
        self.assertEqual((await self.user.post("/api/v1/auth/login", json={"username": "usr", "password": "Usr!1234"})).status, 200)

        # 1. RBAC 拦截：普通用户禁止读写 Webhook 与测试推送
        self.assertEqual((await self.user.get("/api/v1/admin/webhook")).status, 403)
        self.assertEqual((await self.user.put("/api/v1/admin/webhook", json={"enabled": True})).status, 403)
        self.assertEqual((await self.user.post("/api/v1/admin/webhook/test")).status, 403)

        # 2. 管理员配置 Webhook 并校验 URL 脱敏回显
        put_wh = await self.admin.put(
            "/api/v1/admin/webhook",
            json={
                "enabled": True,
                "provider": "generic",
                "url": self.wh_url,
                "cooldown_s": 60,
                "notify_alarm": True,
                "notify_order": True,
            },
        )
        self.assertEqual(put_wh.status, 200)
        wh_pub = (await put_wh.json())["webhook"]
        self.assertTrue(wh_pub["has_url"])
        self.assertNotIn("token_secret_abc123456", wh_pub["url_masked"])
        self.assertIn("****", wh_pub["url_masked"])

        # 3. 边缘规则触发严重过温事件 -> MQTT 上报 -> 云端落库 + 自动抓拍现场 JPEG + Webhook 推送
        self.rules.evaluate(
            {"connection": "ready", "telemetry": {"STATE": "IDLE", "TEMP": "56.8", "RH": "48.0", "FAN": "0", "ORG": "1"}},
            now_mono=100.0,
        )
        await self._wait_until(
            lambda: any(e["event_type"] == "over_temp" and e["has_snapshot"] for e in self.cloud.db.list_device_events(device_id="mt-laser-m2")),
            "等待 over_temp 事件落库与现场抓拍存盘超时",
        )
        await self._wait_until(
            lambda: any(p.get("event_type") == "over_temp" for p in self.received_webhooks),
            "等待 Mock Webhook 收到 over_temp 推送超时",
        )

        evs_resp = await self.user.get("/api/v1/iot/events?device_id=mt-laser-m2")
        self.assertEqual(evs_resp.status, 200)
        evs_data = await evs_resp.json()
        over_ev = next(e for e in evs_data["events"] if e["event_type"] == "over_temp")
        self.assertEqual(over_ev["severity"], "critical")
        self.assertTrue(over_ev["has_snapshot"])
        self.assertFalse(over_ev["acked"])

        # 校验现场抓拍图片接口返回真实 JPEG
        snap_resp = await self.user.get(over_ev["snapshot_url"])
        self.assertEqual(snap_resp.status, 200)
        jpg = await snap_resp.read()
        self.assertTrue(jpg.startswith(b"\xff\xd8"), "告警抓拍图必须是有效 JPEG")

        # 4. 冷却防刷屏验证：立即再发一条同类 over_temp，数据库多 1 条，但 Webhook 推送次数不增加
        sent_before = sum(1 for p in self.received_webhooks if p.get("event_type") == "over_temp")
        self.mqtt.publish_rule_event(
            {"event_type": "over_temp", "severity": "CRITICAL", "title": "重复过温测试", "detail": "57.0°C"}
        )
        await self._wait_until(
            lambda: sum(1 for e in self.cloud.db.list_device_events(device_id="mt-laser-m2") if e["event_type"] == "over_temp") >= 2,
            "等待第 2 条 over_temp 事件落库超时",
        )
        await asyncio.sleep(0.2)
        sent_after = sum(1 for p in self.received_webhooks if p.get("event_type") == "over_temp")
        self.assertEqual(sent_after, sent_before, "60 秒冷却期内同类告警不得重复触发 Webhook 刷屏")

        # 5. 普通用户确认告警返回 403；管理员确认告警成功
        self.assertEqual((await self.user.post(f"/api/v1/iot/events/{over_ev['id']}/ack")).status, 403)
        ack_r = await self.admin.post(f"/api/v1/iot/events/{over_ev['id']}/ack")
        self.assertEqual(ack_r.status, 200)
        self.assertTrue((await ack_r.json())["event"]["acked"])

        # 6. MQTT Shadow desired.rules 双向同步至 RDK EdgeRulesEngine
        put_sh = await self.admin.put(
            "/api/v1/devices/mt-laser-m2/shadow/desired",
            json={"desired": {"rules": {"temp_fan_on_c": 40.5, "rh_warn_pct": 68.0}}},
        )
        self.assertEqual(put_sh.status, 200)
        await self._wait_until(
            lambda: (
                self.rules.get_config()["temp_fan_on_c"] == 40.5
                and self.rules.get_config()["rh_warn_pct"] == 68.0
                and self.cloud.db.get_device_shadow("mt-laser-m2").get("delta") == {}
            ),
            "等待 Shadow desired.rules 同步至 EdgeRulesEngine 并使 delta 归零超时",
        )

        # 7. 手动测试 Webhook 推送接口（force=True 不受冷却限制）
        cnt_before_test = len(self.received_webhooks)
        test_r = await self.admin.post("/api/v1/admin/webhook/test")
        self.assertEqual(test_r.status, 200)
        self.assertTrue((await test_r.json())["ok"])
        self.assertEqual(len(self.received_webhooks), cnt_before_test + 1)
        self.assertEqual(self.received_webhooks[-1]["event_type"], "webhook_test")


if __name__ == "__main__":
    unittest.main()
