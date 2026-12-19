"""多机台演示模拟集群（2 正常 / 1 异常待维修 / 1 离线）自动化测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

WEB_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = WEB_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import CloudWebServer  # noqa: E402


class TestDemoFleetCluster(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(
            web_root=WEB_ROOT,
            db_path=tmp / "test_demo_fleet.db",
            uploads_dir=tmp / "uploads",
        )
        self.srv.db.upsert_user("adm_fleet", "AdmPass!99", "admin", "集群管理员")
        self.srv.db.upsert_user("usr_demo", "UsrPass!11", "user", "普通用户")

        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        await self.admin.start_server()
        await self.user.start_server()

        r1 = await self.admin.post("/api/v1/auth/login", json={"username": "adm_fleet", "password": "AdmPass!99"})
        self.assertEqual(r1.status, 200)
        r2 = await self.user.post("/api/v1/auth/login", json={"username": "usr_demo", "password": "UsrPass!11"})
        self.assertEqual(r2.status, 200)

    async def asyncTearDown(self) -> None:
        await self.admin.close()
        await self.user.close()
        await self.server.close()
        self._tmp.cleanup()

    def _order_payload(self, device_id: str) -> dict:
        return {
            "device_id": device_id,
            "title": f"测试订单-{device_id}",
            "material": "3mm 椴木板",
            "thickness_mm": 3.0,
            "z_mode": "manual_thickness",
            "object_count": 1,
            "project": {
                "summary": {"rasterCount": 0, "vectorCount": 4},
                "objects": [{"id": "v1", "kind": "vector", "name": "矩形_1", "x": 20, "y": 20, "w": 30, "h": 20}],
            },
        }

    async def test_demo_fleet_toggle_rbac_distribution_and_clean_shutdown(self) -> None:
        """校验默认关闭、普通用户 403、开启后精确呈现 2正常/1异常待维修/1离线，且关闭后数据库零残留。"""
        # 1. 默认关闭，不污染空设备列表
        r = await self.admin.get("/api/v1/devices")
        self.assertEqual(r.status, 200)
        d0 = await r.json()
        self.assertFalse(d0["demo_fleet_enabled"])
        self.assertEqual(len(d0["devices"]), 0)

        # 2. 普通用户禁止读写演示集群开关
        self.assertEqual((await self.user.get("/api/v1/admin/demo_fleet")).status, 403)
        self.assertEqual((await self.user.put("/api/v1/admin/demo_fleet", json={"enabled": True})).status, 403)

        # 3. 管理员一键开启演示集群
        r_on = await self.admin.put("/api/v1/admin/demo_fleet", json={"enabled": True})
        self.assertEqual(r_on.status, 200)
        self.assertTrue((await r_on.json())["enabled"])

        # 4. 校验 4 台机台分布：2 正常 / 1 异常待维修 / 1 离线
        r_list = await self.admin.get("/api/v1/devices")
        data = await r_list.json()
        self.assertTrue(data["demo_fleet_enabled"])
        self.assertEqual(data["fleet_counts"], {"total": 4, "online": 3, "normal": 2, "maintenance": 1, "offline": 1})
        by_id = {d["device_id"]: d for d in data["devices"]}
        self.assertEqual(by_id["mt-laser-lab-01"]["fleet_status"], "normal")
        self.assertEqual(by_id["mt-laser-lab-01"]["state"], "IDLE")
        self.assertTrue(by_id["mt-laser-lab-01"]["orderable"])
        self.assertEqual(by_id["mt-laser-lab-02"]["fleet_status"], "normal")
        self.assertEqual(by_id["mt-laser-lab-02"]["state"], "IDLE")
        self.assertTrue(by_id["mt-laser-lab-02"]["orderable"])
        self.assertEqual(by_id["mt-laser-lab-03"]["fleet_status"], "maintenance")
        self.assertIsNone(by_id["mt-laser-lab-03"]["temp_c"])
        self.assertIsNone(by_id["mt-laser-lab-03"]["rh_pct"])
        self.assertFalse(by_id["mt-laser-lab-03"]["orderable"])
        self.assertEqual(by_id["mt-laser-lab-04"]["fleet_status"], "offline")
        self.assertFalse(by_id["mt-laser-lab-04"]["online"])
        self.assertFalse(by_id["mt-laser-lab-04"]["orderable"])

        # 5. 大屏总览、时序波形、告警确认与影子更新全部可用
        ov3 = await (await self.admin.get("/api/v1/iot/overview?device_id=mt-laser-lab-03")).json()
        self.assertEqual(ov3["health_score"], 38)
        self.assertEqual(ov3["status"]["fleet_status"], "maintenance")
        self.assertTrue(ov3["status"]["rules_state"]["sensor_fault"])
        self.assertEqual(ov3["status"]["rules_state"]["motor_warn_axes"], ["M1", "M2"])

        ts3 = await (await self.admin.get("/api/v1/iot/timeseries?device_id=mt-laser-lab-03&window=15m")).json()
        self.assertGreaterEqual(ts3["count"], 24)
        self.assertIsNone(ts3["points"][-1]["temp_c"])
        self.assertIsNone(ts3["points"][-1]["rh_pct"])
        self.assertGreater(max(p["m1_ma"] for p in ts3["points"]), 800.0)
        self.assertGreater(max(p["m2_ma"] for p in ts3["points"]), 800.0)

        ts4 = await (await self.admin.get("/api/v1/iot/timeseries?device_id=mt-laser-lab-04&window=1h")).json()
        self.assertGreater(ts4["count"], 0)

        evs3 = await (await self.admin.get("/api/v1/iot/events?device_id=mt-laser-lab-03")).json()
        self.assertEqual(len(evs3["events"]), 2)
        self.assertEqual({e["event_type"] for e in evs3["events"]}, {"sensor_fault", "motor_fault"})
        self.assertEqual(evs3["unacked_count"], 2)
        ev_id = evs3["events"][0]["id"]
        ack_res = await self.admin.post(f"/api/v1/iot/events/{ev_id}/ack")
        self.assertEqual(ack_res.status, 200)
        evs3_after = await (await self.admin.get("/api/v1/iot/events?device_id=mt-laser-lab-03")).json()
        self.assertEqual(evs3_after["unacked_count"], 1)

        # 在线模拟机台影子即时同步，离线机台保留 delta
        sh1 = await (await self.admin.put(
            "/api/v1/devices/mt-laser-lab-01/shadow/desired",
            json={"desired": {"rules": {"temp_fan_on_c": 41.0}}},
        )).json()
        self.assertEqual(sh1["shadow"]["delta"], {})
        sh4 = await (await self.admin.put(
            "/api/v1/devices/mt-laser-lab-04/shadow/desired",
            json={"desired": {"rules": {"temp_fan_on_c": 40.0}}},
        )).json()
        self.assertIn("rules", sh4["shadow"]["delta"])

        # 6. 关闭开关后立即恢复纯净状态，且 SQLite 真实表零残留
        r_off = await self.admin.put("/api/v1/admin/demo_fleet", json={"enabled": False})
        self.assertEqual(r_off.status, 200)
        d_after = await (await self.admin.get("/api/v1/devices")).json()
        self.assertFalse(d_after["demo_fleet_enabled"])
        self.assertEqual(len(d_after["devices"]), 0)
        self.assertEqual(len(self.srv.db.list_devices()), 0)
        self.assertEqual(len(self.srv.db.list_device_events()), 0)

    async def test_order_guard_and_hardware_isolation_on_demo_devices(self) -> None:
        """校验异常待维修/离线机台后端 409 禁下单，正常模拟机台可下单入虚拟队列，硬件控制/摄像头严禁穿透真机。"""
        await self.admin.put("/api/v1/admin/demo_fleet", json={"enabled": True})

        # 异常待维修机台 -> 用户下单 409
        r_maint = await self.user.post("/api/v1/orders", json=self._order_payload("mt-laser-lab-03"))
        self.assertEqual(r_maint.status, 409)
        self.assertIn("异常待维修", (await r_maint.json())["error"])

        # 离线机台 -> 用户下单 409
        r_off = await self.user.post("/api/v1/orders", json=self._order_payload("mt-laser-lab-04"))
        self.assertEqual(r_off.status, 409)
        self.assertIn("离线", (await r_off.json())["error"])

        # 正常模拟机台 -> 用户下单 201 且管理员审核安全派发至模拟队列
        r_ok = await self.user.post("/api/v1/orders", json=self._order_payload("mt-laser-lab-01"))
        self.assertEqual(r_ok.status, 201)
        oid = (await r_ok.json())["order"]["order_id"]
        r_app = await self.admin.post(f"/api/v1/orders/{oid}/approve", json={"auto_start": True})
        self.assertEqual(r_app.status, 200)
        app_data = await r_app.json()
        self.assertTrue(app_data["job"]["simulated"])

        # 硬件控制与摄像头对模拟机台隔离拦截（不穿透真机）
        r_jog = await self.admin.post("/api/v1/control/jog", json={"action": "home_all", "device_id": "mt-laser-lab-01"})
        self.assertEqual(r_jog.status, 409)
        r_cam = await self.user.get("/api/v1/camera/snapshot?device_id=mt-laser-lab-01")
        self.assertEqual(r_cam.status, 503)


if __name__ == "__main__":
    unittest.main()
