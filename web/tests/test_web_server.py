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
            ("admin.html", "js/app.js"),
            ("admin.html", "js/image_convert.js"),
            ("admin.html", "js/slice_preview.js"),
            ("dashboard.html", "js/dashboard.js"),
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
        }
        leaked = sorted(user_ids & forbidden_ids)
        self.assertEqual(leaked, [], f"普通用户页 user.html 不得包含硬件操控控件: {leaked}")


if __name__ == "__main__":
    unittest.main()
