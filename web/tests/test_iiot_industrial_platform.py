"""MT-Laser 工业互联网升级（P0 + P1）全栈自动化单测。

覆盖：
  1. 工业标识预签发 (/api/v1/iiot/reserve_sn) 与产品数字质量护照 (/p/{sn} + 免登录脱敏 API + Range MP4)；
  2. 加工窗口真实遥测固化 QC 快照（均温/峰值电流/质检印章）；
  3. SCADA 大屏 OEE 三因子与 PdM 预测性维护诊断（含故障工位 lab-03 维保工单生成）；
  4. 多工位 APS-Lite 智能排产寻优（严格淘汰故障机与离线机、自动派单与审批改派）；
  5. 标准工业台账 UTF-8 BOM CSV 导出（RBAC 403 拦截普通用户）。
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "web"
SERVER_DIR = WEB_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import CloudWebServer  # noqa: E402


class TestIIoTIndustrialPlatform(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(web_root=WEB_ROOT, db_path=tmp / "iiot.db", uploads_dir=tmp / "uploads")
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

    async def test_reserve_sn_passport_qc_snapshot_and_privacy_masking(self) -> None:
        # 1. 预签发工业标识短码
        r_sn = await self.user.post("/api/v1/iiot/reserve_sn", json={})
        self.assertEqual(r_sn.status, 200)
        sn_data = await r_sn.json()
        self.assertTrue(sn_data["ok"])
        sn = sn_data["product_sn"]
        self.assertTrue(sn_data["product_handle"].startswith("88.100.MT/PROD-"))
        self.assertEqual(sn_data["passport_path"], f"/p/{sn}")

        # 2. 绑定预签发 sn 提报工单并经 APS-Lite 自动排产
        r_ord = await self.user.post(
            "/api/v1/orders",
            json={
                "title": "工业铭牌_MT-NODE-01",
                "material": "3mm 椴木板",
                "thickness_mm": 3.0,
                "dispatch_mode": "auto",
                "product_sn": sn,
                "batch_no": "BATCH-20261220-08",
                "object_count": 2,
                "project": {"objects": [{"id": "v1", "kind": "vector", "x": 30, "y": 30, "w": 60, "h": 36}]},
            },
        )
        self.assertEqual(r_ord.status, 201)
        ord_obj = (await r_ord.json())["order"]
        oid = ord_obj["order_id"]
        assigned_did = ord_obj["device_id"]
        self.assertEqual(ord_obj["product_sn"], sn)
        self.assertEqual(ord_obj["batch_no"], "BATCH-20261220-08")
        self.assertEqual(ord_obj["dispatch_mode"], "auto")
        # 必须自动避开故障机 lab-03 和离线机 lab-04，派往健康在线工位
        self.assertIn(assigned_did, ("mt-laser-lab-01", "mt-laser-lab-02"))

        # 3. 未完工时免登录公开护照延时视频必须 404 防越权
        r_tl_early = await self.anon.get(f"/api/v1/public/passport/{sn}/timelapse")
        self.assertEqual(r_tl_early.status, 404)

        # 4. 模拟工单开工并写入加工时间窗真实遥测采样
        self.srv.db.update_order_status(oid, status="printing", reviewed_by="adm", review_note="审批通过")
        now = time.time()
        for i in range(4):
            self.srv.db.insert_telemetry_point(
                device_id=assigned_did,
                ts=now - 1.5 + i * 0.4,
                temp_c=31.2 + i * 0.4,
                rh_pct=46.0,
                m1_ma=210.0 + i * 10,
                m2_ma=215.0 + i * 8,
                z_ma=95.0,
                laser_pct=45.0,
                fan_on=True,
                state="PRINTING",
            )

        # 5. 模拟加工完成 + 归档合法延时 MP4 文件 -> 自动固化真实 QC 快照
        tl_file = self.srv.timelapse_dir / f"{oid}.mp4"
        tl_file.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 64)
        self.srv.db.update_order_timelapse(oid, tl_file.name, mark_completed_if_printing=True)

        # 6. 免登录匿名客户端直接访问 /p/{sn} 页面与公开脱敏 JSON 与延时视频流
        r_page = await self.anon.get(f"/p/{sn}")
        self.assertEqual(r_page.status, 200)
        html = await r_page.text()
        self.assertIn("产品数字质量护照", html)

        r_pub = await self.anon.get(f"/api/v1/public/passport/{sn}")
        self.assertEqual(r_pub.status, 200)
        pub_json = await r_pub.json()
        self.assertTrue(pub_json["ok"])
        p = pub_json["passport"]
        self.assertEqual(p["product_sn"], sn)
        self.assertEqual(p["product_handle"], f"88.100.MT/PROD-{sn}")
        self.assertEqual(p["batch_no"], "BATCH-20261220-08")
        self.assertEqual(p["qc_snapshot"]["verdict"], "PASS")
        self.assertEqual(p["qc_snapshot"]["sample_count"], 4)
        self.assertTrue(p["has_timelapse"])
        # 严格脱敏检查：绝不能泄露操作员账号、密码、Token 或内网 IP
        for secret_key in ("username", "reviewed_by", "password", "token", "lan_ip"):
            self.assertNotIn(secret_key, p)

        r_mp4 = await self.anon.get(f"/api/v1/public/passport/{sn}/timelapse")
        self.assertEqual(r_mp4.status, 200)
        self.assertEqual(r_mp4.headers.get("Content-Type"), "video/mp4")
        self.assertTrue((await r_mp4.read()).startswith(b"\x00\x00\x00\x18ftyp"))

    async def test_oee_pdm_dispatch_recommend_and_bom_csv_export(self) -> None:
        # 1. 健康工位 OEE + PdM
        r_ok = await self.admin.get("/api/v1/iot/overview?device_id=mt-laser-lab-01")
        self.assertEqual(r_ok.status, 200)
        d_ok = await r_ok.json()
        self.assertEqual(d_ok["device_handle"], "88.100.MT/DEV-mt-laser-lab-01")
        self.assertGreater(d_ok["oee"]["oee_pct"], 50.0)
        self.assertEqual(d_ok["pdm"]["overall_level"], "healthy")

        # 2. 故障待检工位 lab-03 必须自动触发 PdM 维保建议工单（温湿度 + XY 电机）
        r_fault = await self.admin.get("/api/v1/iot/overview?device_id=mt-laser-lab-03")
        self.assertEqual(r_fault.status, 200)
        d_fault = await r_fault.json()
        self.assertEqual(d_fault["pdm"]["overall_level"], "maintenance_required")
        wo_codes = {w["code"] for w in d_fault["pdm"]["work_orders"]}
        self.assertIn("WO-PDM-XY", wo_codes)
        self.assertIn("WO-PDM-ENV", wo_codes)

        # 3. APS-Lite 智能排产推荐必须自动淘汰 lab-03（故障）与 lab-04（离线）
        r_rec = await self.user.get("/api/v1/iiot/dispatch/recommend")
        self.assertEqual(r_rec.status, 200)
        rec = await r_rec.json()
        self.assertTrue(rec["ok"])
        self.assertIn(rec["recommended_device_id"], ("mt-laser-lab-01", "mt-laser-lab-02"))
        c_map = {c["device_id"]: c for c in rec["candidates"]}
        self.assertFalse(c_map["mt-laser-lab-03"]["eligible"])
        self.assertFalse(c_map["mt-laser-lab-04"]["eligible"])

        # 4. CSV 台账导出：普通用户 403，管理员 200 且带 UTF-8 BOM
        r_forbid = await self.user.get("/api/v1/iot/export/report?type=orders")
        self.assertEqual(r_forbid.status, 403)
        for rtype in ("orders", "events", "telemetry"):
            r_csv = await self.admin.get(f"/api/v1/iot/export/report?type={rtype}&device_id=mt-laser-lab-01")
            self.assertEqual(r_csv.status, 200)
            raw = await r_csv.read()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), f"{rtype} CSV 必须带 UTF-8 BOM 防止 WPS/Excel 乱码")

    async def test_reassign_failure_preserves_order_device_and_nameplate_qr_contract(self) -> None:
        # 1. 改派到故障机 lab-03 失败 (409) 时，绝不能污染原待审工单的目标工位
        r_ord = await self.user.post(
            "/api/v1/orders",
            json={
                "title": "改派回滚验证工单",
                "material": "3mm 椴木板",
                "thickness_mm": 3.0,
                "device_id": "mt-laser-lab-01",
                "object_count": 1,
                "project": {"objects": [{"id": "v1", "kind": "vector", "x": 30, "y": 30, "w": 40, "h": 24}]},
            },
        )
        self.assertEqual(r_ord.status, 201)
        oid = (await r_ord.json())["order"]["order_id"]

        r_bad = await self.admin.post(
            f"/api/v1/orders/{oid}/approve",
            json={"auto_start": False, "device_id": "mt-laser-lab-03"},
        )
        self.assertEqual(r_bad.status, 409)
        unchanged = self.srv.db.get_order(oid, include_project=False)
        self.assertEqual(unchanged["device_id"], "mt-laser-lab-01")
        self.assertEqual(unchanged["status"], "pending")

        # 2. 合法改派到健康工位 lab-02 审批通过并校验护照遥测兜底
        r_ok = await self.admin.post(
            f"/api/v1/orders/{oid}/approve",
            json={"auto_start": False, "device_id": "mt-laser-lab-02"},
        )
        self.assertEqual(r_ok.status, 200)
        approved = (await r_ok.json())["order"]
        self.assertEqual(approved["device_id"], "mt-laser-lab-02")
        r_pub = await self.anon.get(f"/api/v1/public/passport/{approved['product_sn']}")
        self.assertEqual(r_pub.status, 200)
        pub = (await r_pub.json())["passport"]
        self.assertGreater(pub["qc_snapshot"]["sample_count"], 0)

        # 3. 回归防线：nameplate.js 必须正确解构 encodeQrMatrix() 的 { size, matrix } 且静音区为 4 模块
        np_src = (WEB_ROOT / "js" / "nameplate.js").read_text(encoding="utf-8")
        self.assertIn("qrResult.matrix", np_src)
        self.assertIn("qrResult.size", np_src)
        self.assertIn("const quiet = 4;", np_src)
        self.assertNotIn("matrix.length", np_src)

    async def test_edge_offline_replayed_telemetry_and_event_backfill(self) -> None:
        """验证云端接收边缘端断网补传（replayed=True）时，按原始时间戳无损回填时序库与事件时间线。"""
        did = "mt-laser-ubuntu"
        t_hist_1 = time.time() - 45.0
        t_hist_2 = time.time() - 35.0
        self.srv._on_mqtt_property_threadsafe(
            did,
            {
                "_replayed": True,
                "_ts": t_hist_1,
                "device": {"telemetry": {"TEMP": "33.5", "RH": "48.0", "M1C": "180", "M2C": "184", "ZC": "80", "LASER": "0", "FAN": "0", "STATE": "IDLE"}},
            },
        )
        self.srv._on_mqtt_property_threadsafe(
            did,
            {
                "_replayed": True,
                "_ts": t_hist_2,
                "device": {"telemetry": {"TEMP": "34.1", "RH": "49.5", "M1C": "195", "M2C": "192", "ZC": "82", "LASER": "0", "FAN": "1", "STATE": "IDLE"}},
            },
        )
        pts = self.srv.db.query_telemetry_window(did, t_hist_1 - 2.0, t_hist_2 + 2.0)
        self.assertEqual(len(pts), 2)
        self.assertAlmostEqual(pts[0]["temp_c"], 33.5, places=1)
        self.assertAlmostEqual(pts[1]["temp_c"], 34.1, places=1)

        ev = await self.srv._ingest_device_event(
            did,
            {
                "replayed": True,
                "ts": t_hist_1,
                "event_type": "over_temp",
                "severity": "WARN",
                "title": "腔体温度偏高触发本地排烟",
                "detail": "断网期间本地规则自治已自动开启排烟",
            },
        )
        self.assertTrue(str(ev.get("title", "")).startswith("[补传]"))
        self.assertAlmostEqual(float(ev["ts"]), t_hist_1, delta=0.5)


if __name__ == "__main__":
    unittest.main()
