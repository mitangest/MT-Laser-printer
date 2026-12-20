"""阶段 M5 云-边-端全链路端到端集成测试：视觉演练、带检测框存证抓拍、Shadow 配置同步与 RBAC。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = Path(__file__).resolve().parents[2]
RDK_ROOT = REPO_ROOT / "rdk_x5"
WEB_TESTS_DIR = REPO_ROOT / "web" / "tests"
WEB_SERVER_DIR = REPO_ROOT / "web" / "server"
for p in (str(RDK_ROOT), str(WEB_SERVER_DIR), str(WEB_TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mt_laser_device.calibration import CalibrationManager  # noqa: E402
from mt_laser_device.edge_vision import EdgeVisionSentinel  # noqa: E402
from mt_laser_device.job_queue import JobQueueManager  # noqa: E402
from mt_laser_device.lan_api import DeviceHubService, PairingStore  # noqa: E402
from mt_laser_device.mqtt_bridge import MqttRelayAdapter  # noqa: E402
from mt_laser_device.preview import PreviewCamera, PreviewController  # noqa: E402
from mt_laser_device.print_streamer import PrintStreamer  # noqa: E402
from app import CloudWebServer  # noqa: E402
from test_mqtt_iot import MiniMqttBroker  # noqa: E402


class TestVisionEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)

        self.broker = MiniMqttBroker()
        self.mqtt_port = await self.broker.start()

        self.srv = CloudWebServer(
            web_root=REPO_ROOT / "web",
            db_path=tmp / "vision.db",
            uploads_dir=tmp / "uploads",
            mqtt_host="127.0.0.1",
            mqtt_port=self.mqtt_port,
            mqtt_enabled=True,
        )
        self.srv.db.upsert_user("adm_v", "AdmV!99", "admin", "视觉管理员")
        self.srv.db.upsert_user("usr_v", "UsrV!11", "user", "普通用户")

        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        await self.admin.start_server()
        await self.user.start_server()

        self.device_id = "mt-laser-vision-01"
        self.ctrl = PreviewController()
        self.cam = PreviewCamera()
        self.cal = CalibrationManager(path=tmp / "cal.json")
        self.streamer = PrintStreamer(self.ctrl, calibration=self.cal, camera=self.cam)
        self.jq = JobQueueManager(self.streamer, calibration=self.cal, controller=self.ctrl, root=tmp / "jobs")
        self.hub = DeviceHubService(
            self.ctrl,
            self.cal,
            self.jq,
            camera=self.cam,
            pairing=PairingStore(path=tmp / "pair.json", device_id=self.device_id),
        )
        self.vision = EdgeVisionSentinel(
            self.cam,
            controller=self.ctrl,
            job_queue=self.jq,
            config_path=tmp / "vision.json",
            bpu_model_path=tmp / "none.bin",
            snapshot_dir=tmp / "snaps",
        )
        self.hub.set_edge_vision(self.vision)
        self.mqtt_adapter = MqttRelayAdapter(
            self.hub,
            url=f"mqtt://127.0.0.1:{self.mqtt_port}",
            device_id=self.device_id,
            keepalive_s=10,
            property_interval_s=0.3,
            shadow_path=tmp / "shadow.json",
        )
        self.vision.add_event_listener(self.mqtt_adapter.publish_rule_event)
        self.hub.set_mqtt_relay(self.mqtt_adapter)

        await self._wait_until(lambda: bool(self.srv.mqtt_hub and self.srv.mqtt_hub.connected), "Broker connect timeout")
        self.mqtt_adapter.start()
        await self._wait_until(lambda: self.srv.mqtt_hub.is_device_online(self.device_id), "Device online timeout")

    async def asyncTearDown(self) -> None:
        self.mqtt_adapter.stop()
        self.ctrl.close()
        await self.admin.close()
        await self.user.close()
        await self.server.close()
        await self.broker.stop()
        self._tmp.cleanup()

    async def _wait_until(self, pred, msg: str, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return
            await asyncio.sleep(0.05)
        self.fail(msg)

    async def _login(self, client: TestClient, u: str, p: str) -> None:
        r = await client.post("/api/v1/auth/login", json={"username": u, "password": p})
        self.assertEqual(r.status, 200)

    async def test_vision_drill_annotated_snapshot_shadow_sync_and_rbac(self) -> None:
        await self._login(self.admin, "adm_v", "AdmV!99")
        await self._login(self.user, "usr_v", "UsrV!11")

        # 1. 普通用户调用视觉管理与演练接口一律 403
        for m, p, b in (
            ("GET", "/api/v1/admin/vision/status", None),
            ("PUT", "/api/v1/admin/vision/config", {"confirm_frames": 4}),
            ("POST", "/api/v1/admin/vision/test_frame", {"scenario": "flame_drill", "drill_only": True}),
        ):
            resp = await self.user.request(m, p, json=b)
            self.assertEqual(resp.status, 403)

        # 2. 450nm 蓝光抗误报演练 -> 0 误报
        r_blue = await self.admin.post(
            "/api/v1/admin/vision/test_frame",
            json={"device_id": self.device_id, "scenario": "blue_laser_safe", "drill_only": True},
        )
        self.assertEqual(r_blue.status, 200)
        b_res = (await r_blue.json())["result"]
        self.assertFalse(b_res["fire_detected"])
        self.assertEqual(b_res["events_emitted"], 0)

        # 3. 明火安全演练 (drill_only=True) -> 识别成功、未急停真机、自动上报带红框抓拍事件
        r_fire = await self.admin.post(
            "/api/v1/admin/vision/test_frame",
            json={"device_id": self.device_id, "scenario": "flame_drill", "drill_only": True},
        )
        self.assertEqual(r_fire.status, 200)
        f_res = (await r_fire.json())["result"]
        self.assertTrue(f_res["fire_detected"])
        self.assertFalse(f_res["estop_executed"])
        self.assertFalse(self.ctrl.snapshot()["inhibited"])

        # 等待 MQTT 事件落库并校验云端自动保存的带框 JPEG 抓拍可下载
        await self._wait_until(
            lambda: any(
                e["event_type"] == "fire_smoke" and e["has_snapshot"]
                for e in self.srv.db.list_device_events(device_id=self.device_id)
            ),
            "等待 fire_smoke 带框抓拍事件落库超时",
        )
        evs = self.srv.db.list_device_events(device_id=self.device_id)
        fire_ev = next(e for e in evs if e["event_type"] == "fire_smoke")
        r_snap = await self.admin.get(fire_ev["snapshot_url"])
        self.assertEqual(r_snap.status, 200)
        jpg = await r_snap.read()
        self.assertTrue(jpg.startswith(b"\xff\xd8"))

        # 4. 通过云端接口更新视觉演练参数 -> 经 MQTT Shadow 同步到 RDK 端（实时监测始终保持关闭）
        r_cfg = await self.admin.put(
            "/api/v1/admin/vision/config",
            json={"device_id": self.device_id, "confirm_frames": 4, "fire_area_pct": 1.2, "enabled": True},
        )
        self.assertEqual(r_cfg.status, 200)
        await self._wait_until(
            lambda: self.vision.get_config().get("confirm_frames") == 4,
            "等待 MQTT Shadow 同步 vision 配置超时",
        )
        self.assertAlmostEqual(self.vision.get_config()["fire_area_pct"], 1.2, places=2)
        self.assertFalse(self.vision.get_config()["enabled"])
        self.assertTrue(self.vision.get_config()["drill_only_mode"])


if __name__ == "__main__":
    unittest.main()
