"""P0+P1 工业互联网底座升级端到端自动化单测。

覆盖：
  1. 异构标准 Modbus TCP (FC=0x03) 真实 TCP 握手、保持寄存器 40001~40006 采集、原始十六进制帧与物模型归一化；
  2. 显式标准物模型 TSL (3 类异构设备) 与三主体多租户档案；
  3. 低代码/无代码场景规则编排（发布 + 自动同步边缘 Shadow + 跨厂区试跑评估 + 启停/删除 + 普通用户 403 拦截）；
  4. A厂↔B厂跨厂区协同排产（APS 自动跨厂调拨）与免登录数字质量护照 4 节点供应链追溯链；
  5. 模型驱动退化趋势预测 (RUL / 回归斜率 / Z-Score) 与可量化降本/提效/降碳价值指标。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "web"
SERVER_DIR = WEB_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import CloudWebServer  # noqa: E402
import iiot_analytics  # noqa: E402


class TestIIoTP0P1Upgrade(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(web_root=WEB_ROOT, db_path=tmp / "p0p1.db", uploads_dir=tmp / "uploads")
        self.srv.db.upsert_user("adm", "AdmPass!99", "admin", "产线管理员")
        self.srv.db.upsert_user("op1", "OpPass!11", "user", "工艺员甲")
        self.srv.demo_fleet.set_enabled(True)
        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.anon = TestClient(self.server)
        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        for c in (self.anon, self.admin, self.user):
            await c.start_server()
        r1 = await self.admin.post("/api/v1/auth/login", json={"username": "adm", "password": "AdmPass!99"})
        r2 = await self.user.post("/api/v1/auth/login", json={"username": "op1", "password": "OpPass!11"})
        self.assertEqual(r1.status, 200)
        self.assertEqual(r2.status, 200)

    async def asyncTearDown(self) -> None:
        for c in (self.anon, self.admin, self.user):
            await c.close()
        await self.server.close()
        self._tmp.cleanup()

    async def test_modbus_tcp_heterogeneous_poll_and_thing_models(self) -> None:
        # 1. 普通用户越权读取物模型与 Modbus 轮询强制返回 403
        r_forbid = await self.user.get("/api/v1/iiot/thing_models")
        self.assertEqual(r_forbid.status, 403)
        r_forbid2 = await self.user.post("/api/v1/iiot/modbus/poll", json={})
        self.assertEqual(r_forbid2.status, 403)

        # 2. 管理员拉取标准物模型 TSL + 异构接入源 + 实时 Modbus TCP 快照
        r_tm = await self.admin.get("/api/v1/iiot/thing_models")
        self.assertEqual(r_tm.status, 200)
        tm = await r_tm.json()
        self.assertTrue(tm["ok"])
        self.assertEqual(len(tm["thing_models"]), 3)
        self.assertEqual(len(tm["tenants"]), 3)
        self.assertEqual(len(tm["heterogeneous_sources"]), 3)

        # 3. 主动执行一次标准 Modbus TCP FC=0x03 真实 TCP 握手采集
        r_poll = await self.admin.post("/api/v1/iiot/modbus/poll", json={})
        self.assertEqual(r_poll.status, 200)
        mb = (await r_poll.json())["modbus_node"]
        self.assertTrue(mb["online"])
        self.assertEqual(len(mb["registers"]), 6)
        self.assertIn("03 00 00 00 06", mb["tx_hex"])
        self.assertIn("03 0C", mb["rx_hex"])
        props = mb["normalized_properties"]
        self.assertGreater(props["bus_voltage_v"], 20.0)
        self.assertGreater(props["active_power_w"], 5.0)
        self.assertGreaterEqual(props["exhaust_pressure_pa"], 10)

    async def test_lowcode_rule_orchestration_publish_evaluate_and_lifecycle(self) -> None:
        r_list = await self.admin.get("/api/v1/iiot/rules")
        self.assertEqual(r_list.status, 200)
        init_rules = (await r_list.json())["rules"]
        self.assertGreaterEqual(len(init_rules), 3)

        # 现场低代码编排一条规则（设置低阈值以便立即在试跑中命中 B 厂或 Modbus 节点）
        r_pub = await self.admin.post(
            "/api/v1/iiot/rules",
            json={
                "name": "竞赛演示·低功耗监测验证规则",
                "scope_tenant": "all_tenants",
                "metric": "active_power_w",
                "operator": ">=",
                "threshold": 5.0,
                "actions": ["audit_alert", "pdm_workorder"],
            },
        )
        self.assertEqual(r_pub.status, 200)
        pub_data = await r_pub.json()
        rid = pub_data["rule"]["rule_id"]
        self.assertTrue(rid.startswith("rule-"))

        # 跨厂区跨异构设备试跑评估：应命中 Modbus 节点与 B 厂异常 3 号机
        r_ev = await self.admin.post("/api/v1/iiot/rules/evaluate", json={})
        self.assertEqual(r_ev.status, 200)
        ev = (await r_ev.json())["evaluation"]
        self.assertGreaterEqual(ev["hit_count"], 1)
        self.assertTrue(any(h["rule_id"] == rid and h["device_id"] == "modbus-plc-a01" for h in ev["hits"]))

        # 停用并删除自定义编排规则
        r_tog = await self.admin.post(f"/api/v1/iiot/rules/{rid}/toggle", json={"enabled": False})
        self.assertEqual(r_tog.status, 200)
        self.assertFalse((await r_tog.json())["rule"]["enabled"])

        r_del = await self.admin.delete(f"/api/v1/iiot/rules/{rid}")
        self.assertEqual(r_del.status, 200)
        self.assertFalse(any(x["rule_id"] == rid for x in (await r_del.json())["rules"]))

    async def test_overview_rul_value_metrics_cross_plant_and_supply_chain_passport(self) -> None:
        # 1. 验证 SCADA overview 携带 RUL 模型、降本提效降碳指标、Modbus 异构节点与多租户信息
        r_ov = await self.admin.get("/api/v1/iot/overview?device_id=mt-laser-lab-03")
        self.assertEqual(r_ov.status, 200)
        ov = await r_ov.json()
        self.assertTrue(ov["ok"])
        pm = ov["pdm"]["predictive_model"]
        self.assertIn("baseline_calibration", pm)
        self.assertLess(pm["estimated_rul_hours"], 10.0)  # 故障机 RUL 必须低
        vm = ov["value_metrics"]
        self.assertGreater(vm["cost_reduction"]["scrap_reduction_pct"], 0)
        self.assertGreater(vm["carbon_reduction"]["carbon_g_co2_per_unit"], 0)
        self.assertTrue(ov["modbus_node"]["online"])
        self.assertTrue(any(d.get("tenant_id") == "tenant-plant-b" for d in ov["devices"]))

        # 2. 验证 A 厂全部不可用时 APS-Lite 自动跨厂调拨至 B 厂健康空闲工位
        cross_res = iiot_analytics.recommend_dispatch_device(
            [
                {"device_id": "mt-laser-ubuntu", "name": "A厂真机", "tenant_id": "tenant-plant-a", "tenant_name": "A厂·主基地", "online": True, "orderable": False, "fleet_status": "maintenance", "health_score": 46, "is_demo": False},
                {"device_id": "mt-laser-lab-02", "name": "B厂-01号机", "tenant_id": "tenant-plant-b", "tenant_name": "B厂·协作厂", "online": True, "orderable": True, "fleet_status": "normal", "health_score": 99, "is_demo": True},
            ]
        )
        self.assertTrue(cross_res["ok"])
        self.assertTrue(cross_res["cross_plant_reroute"])
        self.assertEqual(cross_res["recommended_device_id"], "mt-laser-lab-02")
        self.assertIn("跨厂区协同排产", cross_res["reason"])

        # 3. 创建订单并校验免登录数字质量护照返回 4 节点供应链追溯且零敏感泄漏
        r_sn = await self.user.post("/api/v1/iiot/reserve_sn", json={})
        sn = (await r_sn.json())["product_sn"]
        r_ord = await self.user.post(
            "/api/v1/orders",
            json={
                "title": "跨主体追溯验证铭牌",
                "material": "椴木板",
                "thickness_mm": 3.0,
                "z_mode": "thickness",
                "product_sn": sn,
                "dispatch_mode": "auto",
                "project": {"objects": [{"id": "o1", "type": "rect", "x": 10, "y": 10, "w": 30, "h": 20, "process": "vector_engrave"}]},
            },
        )
        self.assertIn(r_ord.status, (200, 201))
        r_pass = await self.anon.get(f"/api/v1/public/passport/{sn}")
        self.assertEqual(r_pass.status, 200)
        p_data = (await r_pass.json())["passport"]
        self.assertEqual(len(p_data["supply_chain_trace"]), 4)
        raw_txt = str(p_data)
        self.assertNotIn("AdmPass!99", raw_txt)
        self.assertNotIn("OpPass!11", raw_txt)
        self.assertNotIn("username", p_data)


if __name__ == "__main__":
    unittest.main()
