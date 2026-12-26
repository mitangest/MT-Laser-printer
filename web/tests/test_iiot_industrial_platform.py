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
        self.srv.db.upsert_user("adm_ops", "AdmOps!99", "admin", "运维管理员")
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

    async def test_one_click_fault_drill_inject_pdm_aps_and_instant_recovery(self) -> None:
        """验证工业故障一键演练台：RBAC 403、4 类预设秒级联动 PdM/APS/告警、以及一键秒级归绿恢复。"""
        did = "mt-laser-lab-01"

        # 1. 普通用户调用演练接口必须被后端 RBAC 严格拦截返回 403
        r_forbid_get = await self.user.get("/api/v1/iot/fault_drill")
        self.assertEqual(r_forbid_get.status, 403)
        r_forbid_post = await self.user.post("/api/v1/iot/fault_drill", json={"device_id": did, "fault_type": "xy_motor_mismatch"})
        self.assertEqual(r_forbid_post.status, 403)

        # 2. 管理员查询演练预设应包含全部 4 种工业无损故障模板
        r_cfg = await self.admin.get("/api/v1/iot/fault_drill")
        self.assertEqual(r_cfg.status, 200)
        cfg_data = await r_cfg.json()
        preset_types = {p["fault_type"] for p in cfg_data["presets"]}
        self.assertEqual(preset_types, {"xy_motor_mismatch", "sht4x_disconnect", "cavity_overtemp", "edge_link_drop"})

        # 3. 一键触发 CoreXY 双轴相电流失配 -> PdM 秒出 WO-PDM-XY，APS 自动避开 lab-01 改派 lab-02，手动下单到 lab-01 被 409 拦截
        r_xy = await self.admin.post("/api/v1/iot/fault_drill", json={"device_id": did, "fault_type": "xy_motor_mismatch"})
        self.assertEqual(r_xy.status, 200)
        xy_res = await r_xy.json()
        self.assertEqual(xy_res["action"], "injected")
        self.assertIn(did, xy_res["active_drills"])

        ov_xy = await (await self.admin.get(f"/api/v1/iot/overview?device_id={did}")).json()
        self.assertEqual(ov_xy["pdm"]["overall_level"], "maintenance_required")
        wo_codes = [w["code"] for w in ov_xy["pdm"]["work_orders"]]
        self.assertIn("WO-PDM-XY", wo_codes)
        self.assertIn(did, ov_xy["active_fault_drills"])

        rec_xy = await (await self.admin.get("/api/v1/iiot/dispatch/recommend?prefer_real=1")).json()
        self.assertTrue(rec_xy["ok"])
        self.assertEqual(rec_xy["recommended_device_id"], "mt-laser-lab-02")
        lab1_cand = next(c for c in rec_xy["candidates"] if c["device_id"] == did)
        self.assertFalse(lab1_cand["eligible"])

        r_block_ord = await self.user.post(
            "/api/v1/orders",
            json={
                "title": "隔离测试单",
                "device_id": did,
                "dispatch_mode": "manual",
                "object_count": 1,
                "project": {"objects": [{"id": "v1", "kind": "vector", "x": 20, "y": 20, "w": 30, "h": 20}]},
            },
        )
        self.assertEqual(r_block_ord.status, 409)

        # 4. 依次切换触发 SHT4x 断线 / 腔体过温急停 / 边缘网关失联 LWT
        # 除失联故障外全部应标记 ESTOP + motor_locked=True，且拦截一切运动/解锁/开光指令返回 423
        for ftype, expect_level, expect_wo, expect_locked in (
            ("sht4x_disconnect", "maintenance_required", "WO-PDM-ENV", True),
            ("cavity_overtemp", "maintenance_required", "WO-PDM-ENV", True),
            ("edge_link_drop", "offline", "WO-NET-OFFLINE", False),
        ):
            r_inj = await self.admin.post("/api/v1/iot/fault_drill", json={"device_id": did, "fault_type": ftype})
            self.assertEqual(r_inj.status, 200)
            inj_j = await r_inj.json()
            self.assertEqual(bool(inj_j["drill"]["motor_locked"]), expect_locked, ftype)
            ov = await (await self.admin.get(f"/api/v1/iot/overview?device_id={did}")).json()
            self.assertEqual(ov["pdm"]["overall_level"], expect_level, ftype)
            self.assertIn(expect_wo, [w["code"] for w in ov["pdm"]["work_orders"]], ftype)
            if expect_locked:
                self.assertEqual(ov["status"]["device"]["telemetry"]["STATE"], "ESTOP", ftype)
                self.assertTrue(ov["status"]["device"].get("fault_drill_locked"), ftype)
                r_step = await self.admin.post("/api/v1/control/jog", json={"device_id": did, "action": "step", "dx": 5, "dy": 0})
                self.assertEqual(r_step.status, 423, ftype)
                r_unlk = await self.admin.post("/api/v1/control/jog", json={"device_id": did, "action": "unlock"})
                self.assertEqual(r_unlk.status, 423, ftype)
                r_cmd = await self.admin.post("/api/v1/command", json={"device_id": did, "command": "HOME=XY"})
                self.assertEqual(r_cmd.status, 423, ftype)
            if ftype == "cavity_overtemp":
                self.assertEqual(ov["status"]["device"]["telemetry"]["FAN"], "1")
            if ftype == "edge_link_drop":
                r_jog = await self.admin.post("/api/v1/control/jog", json={"device_id": did, "action": "stop"})
                self.assertEqual(r_jog.status, 503)

        # 5. 一键清除恢复正常 -> PdM 必须 1 秒内彻底归绿 healthy，且演练告警自动归档不拖累健康分
        r_clr = await self.admin.post("/api/v1/iot/fault_drill", json={"device_id": did, "fault_type": "clear"})
        self.assertEqual(r_clr.status, 200)
        clr_res = await r_clr.json()
        self.assertEqual(clr_res["action"], "cleared")
        self.assertEqual(clr_res["active_drills"], {})

        ov_ok = await (await self.admin.get(f"/api/v1/iot/overview?device_id={did}")).json()
        self.assertEqual(ov_ok["pdm"]["overall_level"], "healthy")
        self.assertEqual(ov_ok["active_fault_drills"], {})
        rec_ok = await (await self.admin.get("/api/v1/iiot/dispatch/recommend?prefer_real=1")).json()
        lab1_after = next(c for c in rec_ok["candidates"] if c["device_id"] == did)
        self.assertTrue(lab1_after["eligible"])

        # 6. 验证对真实注册设备注入后清除时，演练异常采样不污染恢复后的 PdM 诊断
        real_did = "mt-laser-real-drill"
        self.srv.db.upsert_device(real_did, name="实机演练工位", online=True)
        self.srv._bridge_sessions[real_did] = {
            "device_id": real_did,
            "ws": type("_W", (), {"closed": False})(),
            "last_seen": time.monotonic(),
            "meta": {"lan_ip": "10.42.0.101"},
            "status": {
                "device": {"connection": "ready", "telemetry": {"TEMP": "25.0", "RH": "48.0", "M1C": "140", "M2C": "142", "ZC": "65", "LASER": "0", "FAN": "0", "STATE": "IDLE"}},
                "rules_state": {"health_score": 100},
                "health_score": 100,
            },
        }
        r_r1 = await self.admin.post("/api/v1/iot/fault_drill", json={"device_id": real_did, "fault_type": "xy_motor_mismatch"})
        self.assertEqual(r_r1.status, 200)
        ov_r1 = await (await self.admin.get(f"/api/v1/iot/overview?device_id={real_did}")).json()
        self.assertEqual(ov_r1["pdm"]["overall_level"], "maintenance_required")
        self.assertEqual(ov_r1["status"]["device"]["telemetry"]["STATE"], "ESTOP")
        self.assertIn("WO-PDM-XY", [w["code"] for w in ov_r1["pdm"]["work_orders"]])
        # 在线真机触发 XY 故障后，云端远控运动/解锁/提交任务全部返回 423 急停锁定，仅安全停机/风扇放行
        r_r1_jog = await self.admin.post("/api/v1/control/jog", json={"device_id": real_did, "action": "home_all"})
        self.assertEqual(r_r1_jog.status, 423)
        r_r1_job = await self.admin.post("/api/v1/jobs", json={"device_id": real_did, "name": "blocked.mtjob"})
        self.assertEqual(r_r1_job.status, 423)

        # 7. 验证云端触发/恢复故障时会同步通过 _bridge_rpc 向在线实机下发 fault_drill 指令
        sent_rpcs: list[tuple[str, dict]] = []

        async def _fake_bridge_rpc(method: str, payload: dict, timeout_s: float = 4.0, device_id: str | None = None):
            sent_rpcs.append((method, dict(payload)))
            if payload.get("fault_type") == "clear":
                return {"ok": True, "data": {"ok": True, "effects": ["64珠灯环恢复绿光", "RDK 触屏告警横幅已清除"]}}
            return {"ok": True, "data": {"ok": True, "effects": ["64珠灯环高亮全红警示", "物理排烟风扇已自动启动"]}}

        orig_rpc = self.srv._bridge_rpc
        self.srv._bridge_rpc = _fake_bridge_rpc  # type: ignore[method-assign]
        try:
            r_sync = await self.admin.post("/api/v1/iot/fault_drill", json={"device_id": real_did, "fault_type": "cavity_overtemp"})
            self.assertEqual(r_sync.status, 200)
            sync_j = await r_sync.json()
            self.assertTrue(sync_j["device_synced"])
            self.assertIn("物理排烟风扇已自动启动", sync_j["device_effects"])
            self.assertEqual(sent_rpcs[-1][0], "fault_drill")
            self.assertEqual(sent_rpcs[-1][1]["fault_type"], "cavity_overtemp")

            r_r2 = await self.admin.post("/api/v1/iot/fault_drill", json={"device_id": real_did, "fault_type": "clear"})
            self.assertEqual(r_r2.status, 200)
            clr_j = await r_r2.json()
            self.assertTrue(clr_j["device_synced"])
            self.assertEqual(sent_rpcs[-1][1]["fault_type"], "clear")
        finally:
            self.srv._bridge_rpc = orig_rpc  # type: ignore[method-assign]

        ov_r2 = await (await self.admin.get(f"/api/v1/iot/overview?device_id={real_did}")).json()
        self.assertEqual(ov_r2["pdm"]["overall_level"], "healthy")
        self.assertGreaterEqual(ov_r2["pdm"]["overall_score"], 95)

    async def test_barcode_scan_page_and_fast_short_alias_passport(self) -> None:
        """验证极速条形码扫码页免登录可访问、2601 短码别名与完整 Handle 解析、无订单严格 404 不造假。"""
        # 1. 免登录访问 /scan 与 /scan.html 均返回 200 且包含 Code 128 扫码组件
        for path in ("/scan", "/scan.html"):
            r_sc = await self.anon.get(path)
            self.assertEqual(r_sc.status, 200, path)
            html = await r_sc.text()
            self.assertIn("barcode_scanner.js", html)
            self.assertIn("Code 128", html)

        # 2. 数据库无真实工单时，访问 /api/v1/public/passport/2601 必须严格返回 404（严禁造假数据）
        r_empty = await self.anon.get("/api/v1/public/passport/2601")
        self.assertEqual(r_empty.status, 404)

        # 3. 写入真实完工工单后，支持精确 SN、完整 IIoT Handle 前缀、及极速演示短码 2601 / MT2601 均精准命中
        r_ord = await self.user.post(
            "/api/v1/orders",
            json={
                "title": "极速条形码吊牌_2601实测",
                "material": "3mm 椴木板",
                "thickness_mm": 3.0,
                "device_id": "mt-laser-lab-01",
                "product_sn": "261223FAST",
                "batch_no": "BATCH-20261223-02",
                "object_count": 1,
                "project": {"objects": [{"id": "v1", "kind": "vector", "x": 30, "y": 30, "w": 86, "h": 38}]},
            },
        )
        self.assertEqual(r_ord.status, 201)
        oid = (await r_ord.json())["order"]["order_id"]
        self.srv.db.update_order_status(oid, status="completed", reviewed_by="adm", review_note="极速条码打印完工")

        for query_key in ("261223FAST", "88.100.MT/PROD-261223FAST", "2601", "MT2601", "1"):
            from urllib.parse import quote

            r_hit = await self.anon.get(f"/api/v1/public/passport/{quote(query_key, safe='')}")
            self.assertEqual(r_hit.status, 200, query_key)
            j = await r_hit.json()
            self.assertTrue(j["ok"], query_key)
            self.assertEqual(j["passport"]["product_sn"], "261223FAST", query_key)

    async def test_cloud_outage_one_click_activate_anti_lockout_and_recover(self) -> None:
        """验证云服务器宕机演练：RBAC 鉴权、全端 503 拦截、WS 秒推、队长永不锁死与一键恢复闭环。"""
        # 1. 非管理员严格禁止查看或触发宕机演练
        self.assertEqual((await self.anon.get("/api/v1/ops/outage")).status, 401)
        self.assertEqual((await self.user.get("/api/v1/ops/outage")).status, 403)
        self.assertEqual((await self.user.post("/api/v1/ops/outage", json={"active": True})).status, 403)

        # 2. 挂接模拟在线 RDK 桥接会话与浏览器 WS 客户端以验证实时联动
        real_did = "mt-laser-outage-rdk"
        self.srv._bridge_sessions[real_did] = {
            "device_id": real_did,
            "ws": type("_W", (), {"closed": False})(),
            "last_seen": time.monotonic(),
            "meta": {"lan_ip": "10.42.0.101"},
            "status": {"device": {"connection": "ready", "telemetry": {"STATE": "IDLE"}}},
        }
        sent_rpcs: list[tuple[str, dict]] = []

        async def _fake_rpc(method: str, payload: dict, timeout_s: float = 4.0, device_id: str | None = None):
            sent_rpcs.append((method, dict(payload)))
            return {"ok": True, "data": {"ok": True, "effects": ["64珠灯环紫红呼吸警示"]}}

        orig_rpc = self.srv._bridge_rpc
        self.srv._bridge_rpc = _fake_rpc  # type: ignore[method-assign]
        try:
            async with self.admin.ws_connect("/api/v1/ws") as ws:
                first_msg = await ws.receive_json(timeout=3.0)
                self.assertEqual(first_msg["type"], "status")

                # 3. 管理员一键启动云服务器宕机（含本地应急服直达地址 + 联动 RDK 离线）
                r_on = await self.admin.post(
                    "/api/v1/ops/outage",
                    json={
                        "active": True,
                        "preset": "cloud_node_down",
                        "disconnect_rdk": True,
                        "local_fallback_url": "http://192.168.137.1:8085",
                        "ttl_s": 600,
                    },
                )
                self.assertEqual(r_on.status, 200)
                on_j = await r_on.json()
                self.assertEqual(on_j["action"], "activated")
                self.assertTrue(on_j["outage"]["active"])
                self.assertEqual(on_j["rdk_synced_count"], 1)
                self.assertEqual(sent_rpcs[-1][0], "fault_drill")
                self.assertEqual(sent_rpcs[-1][1]["fault_type"], "edge_link_drop")

                # 已打开的浏览器 WS 必须立即收到 cloud_outage 推送
                ws_msg = await ws.receive_json(timeout=3.0)
                self.assertEqual(ws_msg["type"], "cloud_outage")
                self.assertTrue(ws_msg["active"])

                # 4. 正常页面与业务 API 全部拦截并返回 503 宕机页 / 503 JSON
                for page_path in ("/", "/admin.html", "/user.html", "/dashboard.html", "/scan"):
                    rp = await self.admin.get(page_path)
                    self.assertEqual(rp.status, 503, page_path)
                    txt = await rp.text()
                    self.assertIn("503", txt)
                    self.assertIn("outage_status", txt)

                r_api = await self.admin.get("/api/v1/device/status")
                self.assertEqual(r_api.status, 503)
                api_j = await r_api.json()
                self.assertTrue(api_j["outage"])

                # 5. 防锁死放行检查：/ops/outage、/api/v1/ops/outage、/api/v1/auth/login、/api/v1/public/outage_status 与 /api/v1/health 均 200 可达
                self.assertEqual((await self.anon.get("/ops/outage")).status, 200)
                self.assertEqual((await self.admin.get("/api/v1/ops/outage")).status, 200)
                r_pub = await self.anon.get("/api/v1/public/outage_status")
                self.assertEqual(r_pub.status, 200)
                pub_j = await r_pub.json()
                self.assertTrue(pub_j["outage"]["active"])
                self.assertEqual(pub_j["outage"]["local_fallback_url"], "http://192.168.137.1:8085")
                r_hlth = await self.anon.get("/api/v1/health")
                self.assertEqual(r_hlth.status, 200)
                self.assertTrue((await r_hlth.json())["outage_active"])
                # 宕机期间匿名新手机仍可在 /ops/outage 登录运维管理员账号（不影响主控端已在线的 adm 会话）
                r_relogin = await self.anon.post("/api/v1/auth/login", json={"username": "adm_ops", "password": "AdmOps!99"})
                self.assertEqual(r_relogin.status, 200)

                # 6. 一键恢复云服务器正常 -> 全端立即归绿 200，RDK 同步收到 clear 复原绿光
                r_off = await self.admin.post("/api/v1/ops/outage", json={"active": False})
                self.assertEqual(r_off.status, 200)
                off_j = await r_off.json()
                self.assertEqual(off_j["action"], "recovered")
                self.assertEqual(off_j["rdk_recovered_count"], 1)
                self.assertEqual(sent_rpcs[-1][1]["fault_type"], "clear")

                self.assertEqual((await self.admin.get("/admin.html")).status, 200)
                self.assertEqual((await self.admin.get("/dashboard.html")).status, 200)
                self.assertFalse((await (await self.anon.get("/api/v1/public/outage_status")).json())["outage"]["active"])
        finally:
            self.srv._bridge_rpc = orig_rpc  # type: ignore[method-assign]


if __name__ == "__main__":
    unittest.main()
