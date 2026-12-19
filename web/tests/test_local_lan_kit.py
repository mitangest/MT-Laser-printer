"""MT-Laser 赛场纯局域网应急全栈套件（EmbeddedMqttBroker + run_local_hub）端到端测试。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

import paho.mqtt.client as mqtt
from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "web"
SERVER_DIR = WEB_ROOT / "server"
KIT_DIR = REPO_ROOT / "local_lan_kit"
for p in (str(SERVER_DIR), str(KIT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from app import CloudWebServer  # noqa: E402
from embedded_mqtt import EmbeddedMqttBroker  # noqa: E402
import run_local_hub  # noqa: E402
import rdk_switch_mode  # noqa: E402


class TestEmbeddedMqttAndLocalLanKit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.broker = EmbeddedMqttBroker(
            host="127.0.0.1",
            port=0,
            credentials={"mt_cloud": "cloud_secret", "mt-dev": "dev_secret"},
            allow_anonymous=False,
        )
        self.mqtt_port = await self.broker.start()

        self.srv = CloudWebServer(
            web_root=WEB_ROOT,
            db_path=self.tmp_dir / "local.db",
            uploads_dir=self.tmp_dir / "uploads",
            firmware_dir=self.tmp_dir / "firmware",
            mqtt_enabled=True,
            mqtt_host="127.0.0.1",
            mqtt_port=self.mqtt_port,
            mqtt_username="mt_cloud",
            mqtt_password="cloud_secret",
        )
        self.srv.db.upsert_user("adm_lan", "AdmLan!99", "admin", "队长")
        self.srv.db.upsert_user("usr_lan", "UsrLan!11", "user", "队员")

        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        await self.admin.start_server()
        await self.user.start_server()

    async def asyncTearDown(self) -> None:
        await self.admin.close()
        await self.user.close()
        await self.server.close()
        await self.broker.stop()
        self._tmp.cleanup()

    async def test_embedded_mqtt_auth_rejection_and_valid_device_lwt(self) -> None:
        """验证内置 MQTT Broker 拒绝错误密码，合法设备接入上线与异常断连触发 LWT 离线。"""
        bad_rc = []
        bad_done = asyncio.Event()
        loop = asyncio.get_running_loop()

        c_bad = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2, client_id="bad-dev")
        c_bad.username_pw_set("mt-dev", "wrong_pass")
        c_bad.on_connect = lambda _c, _u, _f, rc, _p=None: (bad_rc.append(rc), loop.call_soon_threadsafe(bad_done.set))
        c_bad.connect("127.0.0.1", self.mqtt_port, keepalive=10)
        c_bad.loop_start()
        try:
            await asyncio.wait_for(bad_done.wait(), timeout=3.0)
            self.assertTrue(getattr(bad_rc[0], "is_failure", False), f"错误密码必须被拒绝，实际: {bad_rc}")
        finally:
            c_bad.loop_stop()
            c_bad.disconnect()

        # 合法凭据设备发布上线与遥测，验证云端识别为在线
        good_done = asyncio.Event()
        c_good = mqtt.Client(callback_api_version=mqtt.CallbackAPIVersion.VERSION2, client_id="mt-lan-dev-1")
        c_good.username_pw_set("mt-dev", "dev_secret")
        c_good.will_set(
            "mtlaser/v1/mt-lan-01/status/lwt",
            json.dumps({"online": False, "reason": "lwt_disconnect"}),
            qos=1,
            retain=True,
        )
        c_good.on_connect = lambda _c, _u, _f, _rc, _p=None: loop.call_soon_threadsafe(good_done.set)
        c_good.connect("127.0.0.1", self.mqtt_port, keepalive=10)
        c_good.loop_start()
        try:
            await asyncio.wait_for(good_done.wait(), timeout=3.0)
            c_good.publish("mtlaser/v1/mt-lan-01/status/lwt", json.dumps({"online": True, "lan_ip": "192.168.137.55"}), qos=1, retain=True)
            c_good.publish(
                "mtlaser/v1/mt-lan-01/thing/property/post",
                json.dumps({"properties": {"device": {"connection": "ready", "telemetry": {"TEMP": "22.5", "STATE": "IDLE"}}}}),
                qos=0,
            )
            for _ in range(30):
                if self.srv.mqtt_hub and self.srv.mqtt_hub.is_device_online("mt-lan-01"):
                    break
                await asyncio.sleep(0.05)
            self.assertTrue(self.srv.mqtt_hub.is_device_online("mt-lan-01"))

            # 模拟突然断电关闭底层 socket -> 内置 Broker 立即发 LWT 令设备离线
            sock = c_good.socket()
            c_good._thread_terminate = True  # type: ignore[attr-defined]
            if sock is not None:
                sock.close()
            for _ in range(30):
                if not self.srv.mqtt_hub.is_device_online("mt-lan-01"):
                    break
                await asyncio.sleep(0.05)
            self.assertFalse(self.srv.mqtt_hub.is_device_online("mt-lan-01"))
        finally:
            c_good.loop_stop()

    async def test_local_secrets_and_rdk_lan_config_builder(self) -> None:
        """验证隔离密钥生成与 RDK 本地热点配置拼接正确性。"""
        sec = run_local_hub.ensure_local_secrets(self.tmp_dir / "rt")
        self.assertEqual(sec["hotspot_ssid"], "MT-Laser-LAN")
        self.assertTrue(len(sec["bridge_token"]) >= 20)
        sec2 = run_local_hub.ensure_local_secrets(self.tmp_dir / "rt")
        self.assertEqual(sec["bridge_token"], sec2["bridge_token"])

        lan_cfg = rdk_switch_mode._build_lan_cfg(
            {"mqtt": {"device_id": "mt-laser-ubuntu"}},
            hub_host="192.168.137.1",
            web_port=8085,
            mqtt_port=1883,
            bridge_token=sec["bridge_token"],
            mqtt_user=sec["mqtt_device_user"],
            mqtt_pass=sec["mqtt_device_pass"],
        )
        self.assertEqual(lan_cfg["server_url"], "http://192.168.137.1:8085")
        self.assertEqual(lan_cfg["mqtt"]["url"], "mqtt://192.168.137.1:1883")
        self.assertEqual(lan_cfg["mqtt"]["keepalive_s"], 10)

    async def test_local_hub_defaults_demo_fleet_enabled_with_four_virtual_devices(self) -> None:
        """验证本地方案首次启动默认开启 4 台虚拟设备（2 正常 / 1 异常待维修 / 1 离线）且保留管理员手动开关。"""
        # 1. 全新隔离库默认自动启用 4 台虚拟设备
        enabled = run_local_hub.ensure_demo_fleet_default(self.srv, mode="auto")
        self.assertTrue(enabled)
        self.assertTrue(self.srv.demo_fleet.is_enabled())

        # 登录管理员查询设备列表与大屏概览
        r_login = await self.admin.post("/api/v1/auth/login", json={"username": "adm_lan", "password": "AdmLan!99"})
        self.assertEqual(r_login.status, 200)

        r_devs = await self.admin.get("/api/v1/devices")
        self.assertEqual(r_devs.status, 200)
        devs_data = await r_devs.json()
        self.assertTrue(devs_data.get("demo_fleet_enabled"))
        sim_devs = [d for d in devs_data.get("devices", []) if d.get("simulated")]
        self.assertEqual(len(sim_devs), 4)
        status_map = {d["device_id"]: d["fleet_status"] for d in sim_devs}
        self.assertEqual(
            status_map,
            {
                "mt-laser-lab-01": "normal",
                "mt-laser-lab-02": "normal",
                "mt-laser-lab-03": "maintenance",
                "mt-laser-lab-04": "offline",
            },
        )

        r_ov = await self.admin.get("/api/v1/iot/overview")
        self.assertEqual(r_ov.status, 200)
        ov = await r_ov.json()
        self.assertTrue(ov.get("demo_fleet_enabled"))
        counts = ov.get("fleet_counts", {})
        self.assertEqual(counts.get("normal"), 2)
        self.assertEqual(counts.get("maintenance"), 1)
        self.assertEqual(counts.get("offline"), 1)

        # 2. 若管理员在页面上手动关闭，再次以 auto 模式启动应尊重关闭设置
        r_off = await self.admin.put("/api/v1/admin/demo_fleet", json={"enabled": False})
        self.assertEqual(r_off.status, 200)
        self.assertFalse(run_local_hub.ensure_demo_fleet_default(self.srv, mode="auto"))

        # 3. 传 mode="on" 可强制重新开启
        self.assertTrue(run_local_hub.ensure_demo_fleet_default(self.srv, mode="on"))


if __name__ == "__main__":
    unittest.main()
