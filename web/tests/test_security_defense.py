"""工业互联网主动安全防线、防弱口令爆破 429、异常高频扫描限流与红蓝演练端到端单测。"""
from __future__ import annotations

import importlib.util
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


class TestSecurityDefense(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(web_root=WEB_ROOT, db_path=tmp / "sec.db", uploads_dir=tmp / "uploads")
        self.srv.db.upsert_user("adm", "AdmPass!99", "admin", "产线管理员")
        self.srv.db.upsert_user("adm_ops", "AdmOps!99", "admin", "运维管理员")
        self.srv.db.upsert_user("op1", "OpPass!11", "user", "工艺员甲")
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

    async def test_bruteforce_429_does_not_lock_admin_and_can_unblock(self) -> None:
        # 演练账号 attacker_probe 连续输错弱口令，第 5 次即触发 429 临时封禁
        statuses = []
        for idx in range(6):
            r = await self.anon.post(
                "/api/v1/auth/login",
                json={"username": "attacker_probe", "password": f"weak{idx}"},
            )
            statuses.append(r.status)
        self.assertEqual(statuses[:4], [401, 401, 401, 401])
        self.assertEqual(statuses[4], 429)
        self.assertEqual(statuses[5], 429)

        # 同源 IP 下，正常管理员登录绝不被测试账号封禁波及（单账号单设备互斥下使用独立运维管理员账号验证）
        r_adm = await self.anon.post("/api/v1/auth/login", json={"username": "adm_ops", "password": "AdmOps!99"})
        self.assertEqual(r_adm.status, 200)

        # 管理员拉取安全态势，确认计数、5 阶段防御轨迹、活跃滑动窗口和活跃黑名单已入账
        r_st = await self.admin.get("/api/v1/security/status")
        self.assertEqual(r_st.status, 200)
        sec = (await r_st.json())["security"]
        self.assertGreaterEqual(sec["counters"]["bruteforce_429"], 2)
        self.assertTrue(any(b["actor"] == "attacker_probe" for b in sec["active_blocks"]))
        self.assertTrue(any(w["actor"] == "attacker_probe" and w["locked"] for w in sec.get("active_windows", [])))
        ev0 = sec["recent_events"][0]
        self.assertEqual(len(ev0.get("stages", [])), 5)
        self.assertEqual([s["key"] for s in ev0["stages"]], ["capture", "inspect", "match", "block", "audit"])
        self.assertTrue(bool(ev0.get("engine")))
        self.assertTrue(bool(ev0.get("rule_expr")))

        # 管理员一键应急解封后，attacker_probe 恢复正常 401 响应（不再 429）
        r_ub = await self.admin.post("/api/v1/security/unblock", json={})
        self.assertEqual(r_ub.status, 200)
        self.assertGreaterEqual((await r_ub.json())["unblocked"], 1)
        r_after = await self.anon.post(
            "/api/v1/auth/login",
            json={"username": "attacker_probe", "password": "still_wrong"},
        )
        self.assertEqual(r_after.status, 401)

    async def test_probe_flood_and_sensitive_path_scan_429(self) -> None:
        # 敏感路径盲扫 /.env 被中间件拒接 403 并记入安全态势
        r_env = await self.anon.get("/.env")
        self.assertEqual(r_env.status, 403)

        # 高频扫描 /api/v1/security/probe 超过阈值 (12次/30s) 命中 429 限流
        hit_429 = False
        for _ in range(15):
            r = await self.anon.get("/api/v1/security/probe")
            if r.status == 429:
                hit_429 = True
                self.assertIn("Retry-After", r.headers)
                break
        self.assertTrue(hit_429)

        r_st = await self.admin.get("/api/v1/security/status")
        sec = (await r_st.json())["security"]
        self.assertEqual(sec["policy"]["probe_window_s"], 30)
        self.assertGreaterEqual(sec["counters"]["rate_limit_429"], 1)
        self.assertGreaterEqual(sec["counters"]["illegal_access_401"], 1)

    async def test_rbac_403_and_illegal_bridge_401_and_drill_api(self) -> None:
        # 1. 普通用户越权控机 & 越权调用安全演练接口均被 403 拦截
        r_jog = await self.user.post("/api/v1/control/jog", json={"action": "laser", "permille": 500})
        self.assertEqual(r_jog.status, 403)
        r_user_drill = await self.user.post("/api/v1/security/drill", json={"scenario": "all"})
        self.assertEqual(r_user_drill.status, 403)

        # 2. 伪造设备令牌非法接入桥接返回 401
        r_br = await self.anon.get("/api/v1/bridge/ws?token=FAKE_ROGUE_TOKEN")
        self.assertEqual(r_br.status, 401)

        # 3. 管理员一键全链红蓝自检返回 4/4 拦截，且随后可一键清零重置
        r_all = await self.admin.post("/api/v1/security/drill", json={"scenario": "all"})
        self.assertEqual(r_all.status, 200)
        payload = await r_all.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["results"]), 4)
        self.assertTrue(all(item["blocked"] for item in payload["results"]))
        sec = payload["security"]
        self.assertGreaterEqual(sec["counters"]["rbac_403"], 3)
        self.assertGreaterEqual(sec["counters"]["illegal_access_401"], 2)
        self.assertGreaterEqual(sec["counters"]["bruteforce_429"], 1)
        self.assertGreaterEqual(sec["counters"]["rate_limit_429"], 1)

        # 4. 一键重置演练计数
        r_rst = await self.admin.post("/api/v1/security/unblock", json={"reset_stats": True})
        self.assertEqual(r_rst.status, 200)
        sec2 = (await r_rst.json())["security"]
        self.assertEqual(sec2["total_blocked"], 0)
        self.assertEqual(sec2["active_blocks"], [])

    async def test_admin_ws_receives_realtime_defense_process_and_user_ws_isolated(self) -> None:
        """管理员 WS 应毫秒级收到窗口爬升与拦截 5 步轨迹，普通用户 WS 绝不收到安全态势告警。"""
        import asyncio

        ws_admin = await self.admin.ws_connect("/api/v1/ws")
        ws_user = await self.user.ws_connect("/api/v1/ws")
        try:
            # 消费各自建连首帧 status
            await ws_admin.receive_json(timeout=3)
            await ws_user.receive_json(timeout=3)

            # 1. 触发一次登录失败（窗口爬升 1/5）+ 一次普通用户越权 403
            r_fail = await self.anon.post("/api/v1/auth/login", json={"username": "ws_probe", "password": "bad"})
            self.assertEqual(r_fail.status, 401)
            r_jog = await self.user.post("/api/v1/control/jog", json={"action": "laser", "permille": 200})
            self.assertEqual(r_jog.status, 403)

            got_kinds: list[str] = []
            got_blocked_ev = None
            deadline = asyncio.get_running_loop().time() + 3.0
            while asyncio.get_running_loop().time() < deadline and ("window_progress" not in got_kinds or "blocked" not in got_kinds):
                msg = await ws_admin.receive_json(timeout=2.0)
                if msg.get("type") == "security_alert":
                    kind = str(msg.get("kind") or "")
                    got_kinds.append(kind)
                    if kind == "blocked" and msg.get("event"):
                        got_blocked_ev = msg["event"]

            self.assertIn("window_progress", got_kinds)
            self.assertIn("blocked", got_kinds)
            assert got_blocked_ev is not None
            self.assertEqual(got_blocked_ev["category"], "rbac_403")
            self.assertEqual(len(got_blocked_ev["stages"]), 5)

            # 确认普通用户 WS 不会收到任何 security_alert 帧
            user_saw_alert = False
            try:
                for _ in range(3):
                    umsg = await ws_user.receive_json(timeout=0.25)
                    if umsg.get("type") == "security_alert":
                        user_saw_alert = True
            except asyncio.TimeoutError:
                pass
            self.assertFalse(user_saw_alert)
        finally:
            await ws_admin.close()
            await ws_user.close()

    def test_ui_isolation_and_redteam_cli_whitelist(self) -> None:
        # SCADA 大屏绝不露出安全攻防演练控件；仅管理员页具备实况防御条与 5 步追踪器
        admin_html = (WEB_ROOT / "admin.html").read_text(encoding="utf-8")
        dash_html = (WEB_ROOT / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("securityDrillModal", admin_html)
        self.assertIn("btnSecurityDrill", admin_html)
        self.assertIn("adminSecLiveBar", admin_html)
        self.assertIn("secDefenseFlow", admin_html)
        self.assertIn("secWindowMeters", admin_html)
        self.assertNotIn("securityDrillModal", dash_html)
        self.assertNotIn("btnSecurityDrill", dash_html)
        self.assertNotIn("adminSecLiveBar", dash_html)

        # 红队脚本严格锁定白名单，拒绝未授权第三方域名
        cli_path = REPO_ROOT / "scripts" / "redteam_demo_cli.py"
        spec = importlib.util.spec_from_file_location("redteam_demo_cli", cli_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.assert_authorized_target("http://127.0.0.1:8085/"), "http://127.0.0.1:8085")
        self.assertEqual(mod.assert_authorized_target("https://mitangest.work"), "https://mitangest.work")
        with self.assertRaises(SystemExit):
            mod.assert_authorized_target("https://example.com")


if __name__ == "__main__":
    unittest.main()
