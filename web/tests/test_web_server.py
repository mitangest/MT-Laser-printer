"""MT-Laser 云端远程控制与订单审核服务端自动化测试（RBAC 隔离、订单审核闭环、前端 DOM 完整性）。"""
from __future__ import annotations

import re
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


class TestWebServerRBACAndOrders(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(
            web_root=WEB_ROOT,
            db_path=tmp / "test.db",
            uploads_dir=tmp / "uploads",
        )
        # 仅在测试数据库注入测试用账号（绝不使用真实生产密码）
        self.srv.db.upsert_user("adm_test", "AdmPass!99", "admin", "测试管理员")
        self.srv.db.upsert_user("usr_alice", "UsrPass!11", "user", "测试用户A")
        self.srv.db.upsert_user("usr_bob", "UsrPass!22", "user", "测试用户B")

        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.anon = TestClient(self.server)
        self.admin = TestClient(self.server)
        self.alice = TestClient(self.server)
        self.bob = TestClient(self.server)
        await self.anon.start_server()
        await self.admin.start_server()
        await self.alice.start_server()
        await self.bob.start_server()

    async def asyncTearDown(self) -> None:
        for c in (self.anon, self.admin, self.alice, self.bob):
            await c.close()
        await self.server.close()
        self._tmp.cleanup()

    async def _login(self, client: TestClient, username: str, password: str) -> dict:
        resp = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status, 200)
        return await resp.json()

    async def test_auth_and_page_role_guards(self) -> None:
        # 健康检查公开可用
        r = await self.anon.get("/api/v1/health")
        self.assertEqual(r.status, 200)
        self.assertTrue((await r.json())["ok"])

        # 未登录访问受保护页面必须 302 跳转登录页
        r = await self.anon.get("/", allow_redirects=False)
        self.assertEqual(r.status, 200)
        r = await self.anon.get("/admin.html", allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertEqual(r.headers["Location"], "/")
        r = await self.anon.get("/user.html", allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertEqual(r.headers["Location"], "/")

        # 服务端源码绝不作为静态文件暴露
        r = await self.anon.get("/server/app.py")
        self.assertEqual(r.status, 404)
        r = await self.anon.get("/server/db.py")
        self.assertEqual(r.status, 404)

        # 错误密码拒绝
        r = await self.anon.post("/api/v1/auth/login", json={"username": "usr_alice", "password": "wrong"})
        self.assertEqual(r.status, 401)

        # 普通用户登录后：/ -> /user.html，强访 /admin.html -> 302 /user.html
        data = await self._login(self.alice, "usr_alice", "UsrPass!11")
        self.assertEqual(data["redirect"], "/user.html")
        r = await self.alice.get("/admin.html", allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertEqual(r.headers["Location"], "/user.html")
        r = await self.alice.get("/user.html", allow_redirects=False)
        self.assertEqual(r.status, 200)

        # 管理员登录后：/ -> /admin.html，可访问 /admin.html 和 /user.html
        adm_data = await self._login(self.admin, "adm_test", "AdmPass!99")
        self.assertEqual(adm_data["redirect"], "/admin.html")
        r = await self.admin.get("/admin.html", allow_redirects=False)
        self.assertEqual(r.status, 200)
        r = await self.admin.get("/user.html", allow_redirects=False)
        self.assertEqual(r.status, 200)

        # 登出后会话失效
        r = await self.alice.post("/api/v1/auth/logout")
        self.assertEqual(r.status, 200)
        r = await self.alice.get("/api/v1/auth/me")
        self.assertEqual(r.status, 401)

    async def test_user_strict_rbac_forbidden_on_all_controls(self) -> None:
        await self._login(self.alice, "usr_alice", "UsrPass!11")

        # 只读状态与围栏读取必须放行
        r = await self.alice.get("/api/v1/device/status")
        self.assertEqual(r.status, 200)
        st = await r.json()
        self.assertEqual(st["role"], "user")
        self.assertIn("device", st)

        r = await self.alice.get("/api/v1/calibration/region")
        self.assertEqual(r.status, 200)

        # 所有设备控制、围栏修改、直接下发任务、原始指令、后台管理与审核接口必须全部 403
        forbidden_calls = [
            ("POST", "/api/v1/control/jog", {"action": "estop"}),
            ("POST", "/api/v1/control/jog", {"action": "step", "dx": 5, "dy": 0}),
            ("POST", "/api/v1/control/jog", {"action": "fan", "enabled": True}),
            ("POST", "/api/v1/control/jog", {"action": "laser", "permille": 50}),
            ("POST", "/api/v1/control/jog", {"action": "home_all"}),
            ("POST", "/api/v1/calibration/height", {"action": "set_bed"}),
            ("PUT", "/api/v1/calibration/region", {"points": [[10, 10], [200, 10], [200, 150], [10, 150]]}),
            ("POST", "/api/v1/calibration/region", {"action": "clear_region"}),
            ("POST", "/api/v1/jobs", {"name": "hack.mtjob", "auto_start": True}),
            ("POST", "/api/v1/jobs/job_1/action", {"action": "start"}),
            ("POST", "/api/v1/command", {"command": "ESTOP"}),
            ("GET", "/api/v1/logs", None),
            ("GET", "/api/v1/admin/users", None),
            ("GET", "/api/v1/admin/upstream", None),
            ("PUT", "/api/v1/admin/upstream", {"base_url": "http://127.0.0.1:9999"}),
            ("POST", "/api/v1/orders/ORD-FAKE/approve", {"auto_start": True}),
            ("POST", "/api/v1/orders/ORD-FAKE/reject", {"review_note": "nope"}),
            ("DELETE", "/api/v1/orders/ORD-FAKE", None),
            ("GET", "/api/v1/admin/firmware", None),
            ("POST", "/api/v1/admin/firmware", {"version": "v9.9.9", "data_b64": ""}),
            ("DELETE", "/api/v1/admin/firmware/1", None),
            ("POST", "/api/v1/admin/ota/start", {"firmware_id": 1}),
            ("GET", "/api/v1/admin/ota/tasks", None),
            ("GET", "/api/v1/admin/vision/status", None),
            ("PUT", "/api/v1/admin/vision/config", {"confirm_frames": 4}),
            ("POST", "/api/v1/admin/vision/test_frame", {"scenario": "flame_drill", "drill_only": True}),
        ]
        for method, path, payload in forbidden_calls:
            resp = await self.alice.request(method, path, json=payload)
            self.assertEqual(resp.status, 403, f"普通用户调用 {method} {path} 必须返回 403，实际 {resp.status}")

    async def test_order_lifecycle_isolation_and_admin_review(self) -> None:
        await self._login(self.admin, "adm_test", "AdmPass!99")
        await self._login(self.alice, "usr_alice", "UsrPass!11")
        await self._login(self.bob, "usr_bob", "UsrPass!22")

        sample_order = {
            "title": "椴木钥匙扣牌",
            "material": "3mm 椴木板",
            "thickness_mm": 3.0,
            "z_mode": "manual_thickness",
            "notes": "请帮核对板材位置",
            "object_count": 1,
            "summary_text": "矢量×1 · 3mm 椴木板 (3.0mm)",
            "preview_data_url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
            "project": {
                "summary": {"rasterCount": 0, "vectorCount": 24},
                "objects": [{"id": "v1", "kind": "vector", "name": "矩形_1", "x": 30, "y": 30, "w": 40, "h": 30}],
            },
        }

        # 1. Alice 提交订单
        r = await self.alice.post("/api/v1/orders", json=sample_order)
        self.assertEqual(r.status, 201)
        ord1 = (await r.json())["order"]
        oid1 = ord1["order_id"]
        self.assertEqual(ord1["status"], "pending")

        # 2. Bob 看不到 Alice 的订单，也不能查详情或撤回
        r = await self.bob.get("/api/v1/orders")
        self.assertEqual(len((await r.json())["orders"]), 0)
        r = await self.bob.get(f"/api/v1/orders/{oid1}")
        self.assertEqual(r.status, 403)
        r = await self.bob.post(f"/api/v1/orders/{oid1}/cancel")
        self.assertEqual(r.status, 403)

        # 3. 管理员能看到待审订单并批准直接开始打印
        r = await self.admin.get("/api/v1/orders?status=pending")
        d = await r.json()
        self.assertEqual(d["pending_count"], 1)
        self.assertEqual(d["orders"][0]["order_id"], oid1)

        r = await self.admin.post(f"/api/v1/orders/{oid1}/approve", json={"auto_start": True, "review_note": "排版安全，开始加工"})
        self.assertEqual(r.status, 200)
        res = await r.json()
        self.assertEqual(res["order"]["status"], "printing")
        self.assertTrue(res["job"]["auto_started"])

        # 设备状态已进入 running，普通用户只读状态立即可见
        r = await self.alice.get("/api/v1/device/status")
        st = await r.json()
        self.assertEqual(st["queue"]["streamer"]["status"], "running")

        # 4. Alice 再提交一单，管理员驳回并附原因
        r = await self.alice.post("/api/v1/orders", json={**sample_order, "title": "过高功率测试"})
        oid2 = (await r.json())["order"]["order_id"]
        r = await self.admin.post(f"/api/v1/orders/{oid2}/reject", json={"review_note": "功率过高请调整"})
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["order"]["status"], "rejected")

        r = await self.alice.get(f"/api/v1/orders/{oid2}")
        self.assertEqual((await r.json())["order"]["review_note"], "功率过高请调整")

        # 5. Alice 提交第三单并自行撤回
        r = await self.alice.post("/api/v1/orders", json={**sample_order, "title": "临时草稿"})
        oid3 = (await r.json())["order"]["order_id"]
        r = await self.alice.post(f"/api/v1/orders/{oid3}/cancel")
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["order"]["status"], "cancelled")

        # 6. 管理员更新围栏与上游配置并删除测试记录
        r = await self.admin.put("/api/v1/calibration/region", json={"points": [[20, 20], [220, 20], [220, 150], [20, 150]]})
        self.assertEqual(r.status, 200)
        r = await self.alice.get("/api/v1/calibration/region")
        self.assertEqual((await r.json())["region"]["polygon"][0], [20.0, 20.0])

        r = await self.admin.put("/api/v1/admin/upstream", json={"base_url": "", "camera_url": "", "token": "secret_tok"})
        self.assertEqual(r.status, 200)
        r = await self.admin.get("/api/v1/admin/upstream")
        up = (await r.json())["upstream"]
        self.assertTrue(up["has_token"])
        self.assertNotIn("token", up)

        r = await self.admin.delete(f"/api/v1/orders/{oid3}")
        self.assertEqual(r.status, 200)

    async def test_bridge_rpc_mqtt_timeout_fallbacks_to_wss_and_running_order_sync(self) -> None:
        """验证 MQTT RPC 遇 504/超时自动回退 WSS，以及顺延开打任务自动同步 approved 订单为 printing。"""
        await self._login(self.alice, "usr_alice", "UsrPass!11")
        r = await self.alice.post(
            "/api/v1/orders",
            json={
                "title": "顺延同步验证单",
                "material": "3mm 椴木板",
                "thickness_mm": 3.0,
                "z_mode": "manual_thickness",
                "object_count": 1,
                "project": {"objects": [{"id": "v1", "kind": "vector", "name": "框", "x": 30, "y": 30, "w": 30, "h": 20}]},
            },
        )
        self.assertEqual(r.status, 201)
        oid = (await r.json())["order"]["order_id"]
        # 模拟管理员批准时因前单正忙而暂为 approved + 绑定了 job_id
        self.srv.db.update_order_status(oid, status="approved", reviewed_by="adm_test", review_note="排队中", job_id="job-chain-99")
        self.assertEqual(self.srv.db.get_order(oid)["status"], "approved")
        # 当设备遥测报告该任务已自动顺延开始打印时，订单自动升级为 printing
        changed = self.srv.db.sync_running_job_order("job-chain-99")
        self.assertEqual(changed, 1)
        self.assertEqual(self.srv.db.get_order(oid)["status"], "printing")

        # 模拟 MQTT 通道瞬时超时（504），同时 WSS 通道在线 -> _bridge_rpc 自动回退 WSS 成功返回
        import asyncio

        class FakeMqttTimeout:
            def is_device_online(self, _did: str) -> bool:
                return True

            async def invoke_service(self, _did: str, _method: str, _payload: dict, timeout_s: float = 15.0):
                return {"ok": False, "error": "MQTT timeout", "_status": 504}

            def stop(self) -> None:
                pass

        class FakeWs:
            def __init__(self, srv_ref):
                self.closed = False
                self.srv_ref = srv_ref

            async def send_json(self, msg: dict) -> None:
                req_id = msg["id"]
                fut = self.srv_ref._bridge_rpcs.get(req_id)
                if fut is not None and not fut.done():
                    fut.set_result({"ok": True, "via": "wss_fallback", "method": msg["method"]})

            async def close(self) -> None:
                self.closed = True

        self.srv.mqtt_hub = FakeMqttTimeout()
        did = "rdk-fallback-test"
        self.srv._bridge_sessions[did] = {
            "device_id": did,
            "ws": FakeWs(self.srv),
            "ws_lock": asyncio.Lock(),
            "last_seen": 1e18,
        }
        res = await self.srv._bridge_rpc("queue_enqueue", {"order_id": oid}, timeout_s=3.0, device_id=did)
        self.assertIsNotNone(res)
        self.assertTrue(res["ok"])
        self.assertEqual(res["via"], "wss_fallback")

    async def test_hold_renew_release_virtual_jog_and_renew_skips_audit_spam(self) -> None:
        await self._login(self.admin, "adm_test", "AdmPass!99")
        logs_before = len(self.srv.db.list_logs(limit=200))
        r_hold = await self.admin.post(
            "/api/v1/control/jog",
            json={"action": "hold", "axis": "XY", "direction": "DR", "rpm": 60, "lease_s": 0.9},
        )
        self.assertEqual(r_hold.status, 200)
        self.assertTrue((await r_hold.json())["ok"])
        x1, y1 = self.srv.vdev.x, self.srv.vdev.y

        r_renew = await self.admin.post(
            "/api/v1/control/jog",
            json={"action": "renew", "axis": "XY", "direction": "DR", "rpm": 60, "lease_s": 0.9},
        )
        self.assertEqual(r_renew.status, 200)
        d_renew = await r_renew.json()
        self.assertTrue(d_renew["ok"] and d_renew["active"])
        self.assertGreater(self.srv.vdev.x, x1)
        self.assertGreater(self.srv.vdev.y, y1)

        r_rel = await self.admin.post("/api/v1/control/jog", json={"action": "release"})
        self.assertEqual(r_rel.status, 200)
        self.assertEqual(self.srv.vdev.state, "IDLE")

        # 仅 hold 与 release 记入审计日志，高频 renew 不刷屏
        logs_after = self.srv.db.list_logs(limit=200)
        self.assertEqual(len(logs_after) - logs_before, 2)


class TestWebFrontendIntegrity(unittest.TestCase):
    """校验前端三个 HTML 与 JS 的 DOM ID 一致性及普通用户界面无硬件操控元素。"""

    def _extract_html_ids(self, html_path: Path) -> set[str]:
        text = html_path.read_text(encoding="utf-8")
        return set(re.findall(r'\bid="([^"]+)"', text))

    def _extract_js_dollar_ids(self, js_path: Path) -> set[str]:
        text = js_path.read_text(encoding="utf-8")
        return set(re.findall(r"\$\('([^']+)'\)", text))

    def test_dom_id_matching_for_all_pages(self) -> None:
        pairs = [
            ("index.html", "js/login.js"),
            ("user.html", "js/user_app.js"),
            ("user.html", "js/image_convert.js"),
            ("user.html", "js/slice_preview.js"),
            ("user.html", "js/nameplate.js"),
            ("admin.html", "js/app.js"),
            ("admin.html", "js/fault_drill.js"),
            ("admin.html", "js/image_convert.js"),
            ("admin.html", "js/slice_preview.js"),
            ("admin.html", "js/nameplate.js"),
            ("dashboard.html", "js/dashboard.js"),
            ("passport.html", "js/passport.js"),
        ]
        for html_rel, js_rel in pairs:
            html_ids = self._extract_html_ids(WEB_ROOT / html_rel)
            js_ids = self._extract_js_dollar_ids(WEB_ROOT / js_rel)
            missing = sorted(js_ids - html_ids)
            self.assertEqual(missing, [], f"{js_rel} 引用了 {html_rel} 中不存在的 ID: {missing}")

    def test_user_page_contains_zero_hardware_controls(self) -> None:
        user_ids = self._extract_html_ids(WEB_ROOT / "user.html")
        forbidden_ids = {
            "btnGlobalEstop",
            "btnOpenApiConfig",
            "btnQuickFenceEdit",
            "btnQuickHomeAll",
            "btnQuickUnlock",
            "chkWeakLight",
            "chkFan",
            "btnJobPause",
            "btnJobResume",
            "btnJobStop",
            "xyJogGrid",
            "btnCamAim",
            "inpRawCmd",
            "btnSendRawCmd",
            "btnSaveRegion",
            "btnClearRegion",
            "btnFaultDrill",
            "faultDrillModal",
        }
        leaked = sorted(user_ids & forbidden_ids)
        self.assertEqual(leaked, [], f"普通用户页 user.html 不得包含硬件操控控件: {leaked}")

    def test_dashboard_hides_fault_drill_controls_admin_only(self) -> None:
        dash_ids = self._extract_html_ids(WEB_ROOT / "dashboard.html")
        admin_html = (WEB_ROOT / "admin.html").read_text(encoding="utf-8")
        admin_ids = self._extract_html_ids(WEB_ROOT / "admin.html")
        self.assertNotIn("btnFaultDrill", dash_ids, "SCADA 大屏 dashboard.html 不应显示故障演练按钮")
        self.assertNotIn("faultDrillModal", dash_ids, "SCADA 大屏 dashboard.html 不应包含故障演练弹窗")
        self.assertIn("btnFaultDrill", admin_ids, "管理员端 admin.html 必须保留故障演练按钮")
        self.assertIn("faultDrillModal", admin_ids, "管理员端 admin.html 必须保留故障演练弹窗")
        # 顶栏收纳回归保护：故障演练已迁入右侧「设备状态与快捷设置」，运维工具收纳至下拉菜单，避免挤出退出按钮
        topbar_block = admin_html.split("</header>", 1)[0]
        self.assertNotIn('id="btnFaultDrill"', topbar_block, "故障演练按钮不应挤占顶栏，应置于设备状态与快捷设置卡片")
        self.assertIn('id="btnOpsMenu"', topbar_block, "顶栏应保留运维工具下拉菜单入口")
        self.assertIn('id="btnLogout"', topbar_block, "顶栏必须保留退出按钮")

    def test_frontend_jog_hold_mode_wires_pointer_and_release_guards(self) -> None:
        app_js = (WEB_ROOT / "js" / "app.js").read_text(encoding="utf-8")
        for needle in (
            "startJogHold",
            "stopJogHold",
            "REMOTE_HOLD_LEASE_S",
            "api.jog('hold'",
            "api.jog('renew'",
            "api.jog('release')",
            "pointerdown",
            "pointerup",
            "lostpointercapture",
        ):
            self.assertIn(needle, app_js, f"管理端 app.js 缺少按住连移关键逻辑: {needle}")

    def test_frontend_import_mtjob_controls_present_and_rbac_isolated(self) -> None:
        admin_ids = self._extract_html_ids(WEB_ROOT / "admin.html")
        user_ids = self._extract_html_ids(WEB_ROOT / "user.html")
        for eid in (
            "inpImportMtjob",
            "actImportMtjob",
            "inpImportProject",
            "actImportProject",
            "sliceMtjobTuningPanel",
            "inpMtjobEngPower",
            "inpMtjobEngSpeed",
            "inpMtjobEngMinPower",
            "inpMtjobCutPower",
            "inpMtjobCutSpeed",
            "inpMtjobCutPasses",
            "chkMtjobHolesFirst",
            "btnMtjobApplyParams",
            "btnMtjobDownloadTuned",
            "sliceMtjobAdminOps",
            "btnMtjobQueueOnly",
            "btnMtjobAutoPrint",
        ):
            self.assertIn(eid, admin_ids, f"admin.html 缺少导入切片/调参控件: {eid}")
        for eid in (
            "inpImportMtjob",
            "actImportMtjob",
            "inpImportProject",
            "actImportProject",
            "sliceMtjobTuningPanel",
            "inpMtjobEngMinPower",
            "inpMtjobCutPasses",
            "chkMtjobHolesFirst",
            "sliceMtjobUserForm",
            "sliceMtjobUserOps",
            "btnMtjobSubmitOrder",
        ):
            self.assertIn(eid, user_ids, f"user.html 缺少导入切片/调参下单控件: {eid}")
        # 严格权限隔离：普通用户页不得出现管理员直发打印按钮
        for forbidden in ("sliceMtjobAdminOps", "btnMtjobQueueOnly", "btnMtjobAutoPrint"):
            self.assertNotIn(forbidden, user_ids, f"user.html 不得泄漏管理员切片直发控件: {forbidden}")


if __name__ == "__main__":
    unittest.main()
