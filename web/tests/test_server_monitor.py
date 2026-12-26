"""云端服务器实时监控与安全运维控制台（/ops/monitor）端到端自动化单测。"""
from __future__ import annotations

import os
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


class TestServerMonitorAndOps(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(
            web_root=WEB_ROOT,
            db_path=self.tmp / "ops_mon.db",
            uploads_dir=self.tmp / "uploads",
        )
        self.srv.db.upsert_user("adm", "AdmPass!99", "admin", "产线管理员")
        self.srv.db.upsert_user("op1", "OpPass!11", "user", "工艺员")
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

    async def test_rbac_blocks_anon_and_normal_user(self) -> None:
        # 匿名 401、普通工艺员 403
        self.assertEqual((await self.anon.get("/api/v1/ops/server_metrics")).status, 401)
        self.assertEqual((await self.anon.post("/api/v1/ops/maintenance", json={"action": "health_check"})).status, 401)
        self.assertEqual((await self.user.get("/api/v1/ops/server_metrics")).status, 403)
        self.assertEqual((await self.user.post("/api/v1/ops/maintenance", json={"action": "health_check"})).status, 403)

    async def test_metrics_snapshot_and_all_safe_maintenance_actions(self) -> None:
        # 构造 1 个 10 分钟前的过期 .tmp 文件与 1 个正常保留文件，验证清理仅删过期临时文件
        stale_tmp = self.srv.uploads_dir / "orphan_preview.tmp"
        keep_file = self.srv.uploads_dir / "keep_order.json"
        stale_tmp.write_bytes(b"x" * 2048)
        keep_file.write_text('{"ok":true}', encoding="utf-8")
        old_ts = time.time() - 600.0
        os.utime(stale_tmp, (old_ts, old_ts))

        r_page = await self.admin.get("/ops/monitor")
        self.assertEqual(r_page.status, 200)
        self.assertIn("工业云平台服务器实时监控与运维台", await r_page.text())

        r_met = await self.admin.get("/api/v1/ops/server_metrics")
        self.assertEqual(r_met.status, 200)
        mon = (await r_met.json())["monitor"]
        self.assertGreater(mon["memory"]["total_mb"], 0)
        self.assertGreater(mon["disk"]["total_gb"], 0)
        self.assertGreater(mon["process"]["pid"], 0)
        self.assertIn("orders", mon["storage"]["sqlite"]["tables"])
        self.assertGreaterEqual(len(mon["history"]), 1)

        # 依次执行全部 5 项安全维护动作
        for act in ("health_check", "db_checkpoint", "cleanup_temp", "gc_collect", "prune_stale_ws"):
            r_act = await self.admin.post("/api/v1/ops/maintenance", json={"action": act})
            self.assertEqual(r_act.status, 200, f"action={act}")
            data = await r_act.json()
            self.assertTrue(data["ok"])
            self.assertEqual(data["result"]["action"], act)
            if act == "health_check":
                self.assertEqual(len(data["result"]["checks"]), 6)
                self.assertGreaterEqual(data["result"]["score"], 0)
            if act == "cleanup_temp":
                self.assertEqual(data["result"]["removed_files"], 1)

        # 验证过期 .tmp 已清理，正常文件安然无恙
        self.assertFalse(stale_tmp.exists())
        self.assertTrue(keep_file.exists())

        # 非法运维动作返回 400
        r_bad = await self.admin.post("/api/v1/ops/maintenance", json={"action": "rm_rf"})
        self.assertEqual(r_bad.status, 400)

    async def test_exempt_during_503_outage_and_ui_isolation(self) -> None:
        # 开启 503 云端容灾演练态后，/ops/monitor 与监控 API 依然免拦截，保障管理员排查
        r_down = await self.admin.post("/api/v1/ops/outage", json={"action": "start", "preset": "cloud_node_down"})
        self.assertEqual(r_down.status, 200)
        try:
            r_p = await self.admin.get("/ops/monitor")
            self.assertEqual(r_p.status, 200)
            r_m = await self.admin.get("/api/v1/ops/server_metrics")
            self.assertEqual(r_m.status, 200)
            mon = (await r_m.json())["monitor"]
            self.assertTrue(mon["runtime"]["outage_active"])
            self.assertEqual(mon["overall_status"], "critical")
        finally:
            await self.admin.post("/api/v1/ops/outage", json={"action": "recover"})

        # UI 权限隔离校验：仅 admin/ops_outage 露出入口，SCADA 大屏与工艺员页绝不露出
        admin_html = (WEB_ROOT / "admin.html").read_text(encoding="utf-8")
        outage_html = (WEB_ROOT / "ops_outage.html").read_text(encoding="utf-8")
        dash_html = (WEB_ROOT / "dashboard.html").read_text(encoding="utf-8")
        user_html = (WEB_ROOT / "user.html").read_text(encoding="utf-8")
        self.assertIn("/ops/monitor", admin_html)
        self.assertIn("/ops/monitor", outage_html)
        self.assertNotIn("/ops/monitor", dash_html)
        self.assertNotIn("/ops/monitor", user_html)


if __name__ == "__main__":
    unittest.main()
