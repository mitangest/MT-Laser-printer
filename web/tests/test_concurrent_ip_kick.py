"""同账号设备与 IP 双校验（单账号单设备互斥）强制踢下线与“请联系管理员”提示自动化单测。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "web"
SERVER_DIR = WEB_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import CLIENT_ID_COOKIE_NAME, CONCURRENT_IP_KICK_CODE, SESSION_COOKIE_NAME, CloudWebServer  # noqa: E402

UA_WIN_CHROME = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
UA_AND_CHROME = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
UA_IOS_SAFARI = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Mobile/15E148 Safari/604.1"


class TestConcurrentDeviceIpDualCheck(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(
            web_root=WEB_ROOT,
            db_path=self.tmp / "device_ip_dual.db",
            uploads_dir=self.tmp / "uploads",
            concurrent_online_window_s=180.0,
        )
        self.srv.db.upsert_user("adm", "AdmPass!99", "admin", "产线管理员")
        self.srv.db.upsert_user("op1", "OpPass!11", "user", "工艺员一号")
        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.client_a = TestClient(self.server)
        self.client_b = TestClient(self.server)
        for c in (self.client_a, self.client_b):
            await c.start_server()

    async def asyncTearDown(self) -> None:
        for c in (self.client_a, self.client_b):
            await c.close()
        await self.server.close()
        self._tmp.cleanup()

    async def test_same_device_multiple_tabs_and_relogin_allowed(self) -> None:
        """同一设备（同 mt_client_id + 同设备指纹）多标签页/重复登录应正常放行，绝不误踢。"""
        hdr_v4 = {"CF-Connecting-IP": "198.51.100.10", "User-Agent": UA_WIN_CHROME}
        hdr_mapped = {"CF-Connecting-IP": "::ffff:198.51.100.10", "User-Agent": UA_WIN_CHROME}

        r1 = await self.client_a.post("/api/v1/auth/login", json={"username": "op1", "password": "OpPass!11"}, headers=hdr_v4)
        self.assertEqual(r1.status, 200)
        tok1 = (await r1.json())["token"]

        r2 = await self.client_a.post("/api/v1/auth/login", json={"username": "op1", "password": "OpPass!11"}, headers=hdr_mapped)
        self.assertEqual(r2.status, 200)
        tok2 = (await r2.json())["token"]

        self.assertEqual((await self.client_a.get("/api/v1/auth/me", headers={**hdr_v4, "Authorization": f"Bearer {tok1}"})).status, 200)
        self.assertEqual((await self.client_a.get("/api/v1/auth/me", headers={**hdr_v4, "Authorization": f"Bearer {tok2}"})).status, 200)

    async def test_same_device_5g_cgnat_drift_wifi_switch_and_dual_stack_no_false_kick(self) -> None:
        """同一设备在 5G 热点 CGNAT 漂移（.58 -> .60）、Wi-Fi 切 5G 及 IPv4<->IPv6 双栈切换均自动续绑，零误踢。"""
        wifi_v6 = "2408:8469:2450:4112:4408:d3fe:b2f1:508e"
        mobile_v6 = "2409:8962:2559:2a71:fc0e:f6bf:6f89:6e09"
        cgnat_v4_1 = "223.104.220.58"
        cgnat_v4_2 = "223.104.220.60"

        # 1. Wi-Fi IPv6 登录并建连 WS
        r1 = await self.client_a.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": wifi_v6, "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(r1.status, 200)
        tok = (await r1.json())["token"]

        ws_a = await self.client_a.ws_connect(
            f"/api/v1/ws?token={tok}",
            headers={"CF-Connecting-IP": wifi_v6, "User-Agent": UA_WIN_CHROME},
        )
        first = await asyncio.wait_for(ws_a.receive_json(), timeout=3.0)
        self.assertEqual(first["type"], "status")

        # 2. 同设备切到 5G 热点 IPv6（跨 /64）-> 放行并自动续绑
        r_m6 = await self.client_a.get("/api/v1/auth/me", headers={"CF-Connecting-IP": mobile_v6, "User-Agent": UA_WIN_CHROME})
        self.assertEqual(r_m6.status, 200)

        # 3. 同设备双栈切到 5G CGNAT IPv4 (.58) -> 放行并伴生绑定
        r_v4_1 = await self.client_a.get("/api/v1/auth/me", headers={"CF-Connecting-IP": cgnat_v4_1, "User-Agent": UA_WIN_CHROME})
        self.assertEqual(r_v4_1.status, 200)

        # 4. 同设备 5G 运营商 CGNAT 出口 IP 漂移 (.58 -> .60) -> 放行并续绑，零误踢
        r_v4_2 = await self.client_a.get("/api/v1/auth/me", headers={"CF-Connecting-IP": cgnat_v4_2, "User-Agent": UA_WIN_CHROME})
        self.assertEqual(r_v4_2.status, 200)

        # 5. 同设备在漂移后的 IPv4 (.60) 上新开标签页再次登录 -> 放行
        r_re = await self.client_a.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": cgnat_v4_2, "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(r_re.status, 200)

        # 审计日志应有“同设备网络续绑”与“双栈伴生绑定”留痕，且无任何踢下线记录
        logs = self.srv.db.list_logs(limit=25)
        self.assertTrue(any("同设备网络续绑" in str(x.get("msg", "")) for x in logs))
        self.assertTrue(any("双栈伴生绑定" in str(x.get("msg", "")) for x in logs))
        self.assertFalse(any("强制踢下线" in str(x.get("msg", "")) for x in logs))
        await ws_a.close()

    async def test_different_device_same_ip_also_kicks_all_and_notifies(self) -> None:
        """单账号单设备互斥：不同设备即使连同一 Wi-Fi/热点（同 IP），同时登录也必须全端踢下线并提示联系管理员。"""
        shared_wifi_ip = "116.169.7.192"

        r1 = await self.client_a.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": shared_wifi_ip, "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(r1.status, 200)
        tok_a = (await r1.json())["token"]

        ws_a = await self.client_a.ws_connect(
            f"/api/v1/ws?token={tok_a}",
            headers={"CF-Connecting-IP": shared_wifi_ip, "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual((await asyncio.wait_for(ws_a.receive_json(), timeout=3.0))["type"], "status")

        # 另一台手机连在同一个 Wi-Fi（完全相同的公网 IP）登录同一账号
        r2 = await self.client_b.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": shared_wifi_ip, "User-Agent": UA_AND_CHROME},
        )
        self.assertEqual(r2.status, 403)
        d2 = await r2.json()
        self.assertEqual(d2["code"], CONCURRENT_IP_KICK_CODE)
        self.assertTrue(d2["kicked"])
        self.assertIn("请联系管理员", d2["error"])

        # 原设备 WS 秒收 session_kicked 并断开
        kicked_evt = None
        for _ in range(5):
            msg = await asyncio.wait_for(ws_a.receive(), timeout=3.0)
            if msg.type == WSMsgType.TEXT:
                obj = json.loads(msg.data)
                if obj.get("type") == "session_kicked":
                    kicked_evt = obj
                    break
            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED):
                break
        self.assertIsNotNone(kicked_evt)
        self.assertEqual(kicked_evt["code"], CONCURRENT_IP_KICK_CODE)
        self.assertIn("请联系管理员", kicked_evt["message"])
        await ws_a.close()

        # 原设备旧令牌继续发 HTTP 请求收到 401 CONCURRENT_IP_KICK
        m_a = await self.client_a.get(
            "/api/v1/auth/me",
            headers={"CF-Connecting-IP": shared_wifi_ip, "User-Agent": UA_WIN_CHROME, "Authorization": f"Bearer {tok_a}"},
        )
        self.assertEqual(m_a.status, 401)
        dm_a = await m_a.json()
        self.assertEqual(dm_a["code"], CONCURRENT_IP_KICK_CODE)
        self.assertIn("请联系管理员", dm_a["error"])

        # 审计日志与安全态势应记录双校验拦截与设备标签
        self.assertEqual(self.srv.db.list_active_sessions("op1"), [])
        logs = self.srv.db.list_logs(limit=20)
        self.assertTrue(any("设备与 IP 双校验强制踢下线" in str(x.get("msg", "")) for x in logs))
        sec_snap = self.srv.security_defense.snapshot(limit=10)
        self.assertTrue(any("设备与 IP 双校验拦截" in str(ev.get("attack_label", "")) for ev in sec_snap["recent_events"]))

        # 踢下线后单设备重新登录可恢复正常（不永久锁死）
        r3 = await self.client_a.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": shared_wifi_ip, "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(r3.status, 200)

    async def test_different_device_different_ip_kicks_all(self) -> None:
        """不同设备且不同 IP（如电脑 Wi-Fi IPv4 + 手机 5G IPv6）同时登录应强制踢下线。"""
        r1 = await self.client_a.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": "116.169.7.192", "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(r1.status, 200)

        r2 = await self.client_b.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": "2409:8a00:5555:6666::1", "User-Agent": UA_IOS_SAFARI},
        )
        self.assertEqual(r2.status, 403)
        d2 = await r2.json()
        self.assertEqual(d2["code"], CONCURRENT_IP_KICK_CODE)
        self.assertIn("请联系管理员", d2["error"])

    async def test_wrong_password_from_different_device_does_not_kick_online_user(self) -> None:
        """其他设备输错密码不得误踢正常在线设备（防未认证恶意踢人）。"""
        r1 = await self.client_a.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": "198.51.100.10", "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(r1.status, 200)

        r_bad = await self.client_b.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "WrongPassword!"},
            headers={"CF-Connecting-IP": "203.0.113.99", "User-Agent": UA_AND_CHROME},
        )
        self.assertEqual(r_bad.status, 401)

        m_a = await self.client_a.get(
            "/api/v1/auth/me",
            headers={"CF-Connecting-IP": "198.51.100.10", "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(m_a.status, 200)

    async def test_stolen_token_and_cloned_cookie_blocked_by_dual_check(self) -> None:
        """测试三种令牌/Cookie 盗用攻击均被双校验强制踢下线：
        1) 另一设备（不同 mt_client_id）在同 IP 复用 Bearer 令牌；
        2) 无 Cookie 脚本在不同 IP 复用 Bearer 令牌；
        3) 完整克隆 session + mt_client_id Cookie 到不同 OS/浏览器设备。
        """
        ip_a = "198.51.100.10"

        # 场景 1：另一浏览器（先访问健康接口拿到自身 mt_client_id）在同 IP 盗用 A 的 Bearer 令牌
        await self.client_b.get("/api/v1/health", headers={"CF-Connecting-IP": ip_a, "User-Agent": UA_WIN_CHROME})
        r1 = await self.client_a.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": ip_a, "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(r1.status, 200)
        tok1 = (await r1.json())["token"]

        r_s1 = await self.client_b.get(
            "/api/v1/auth/me",
            headers={"CF-Connecting-IP": ip_a, "User-Agent": UA_WIN_CHROME, "Authorization": f"Bearer {tok1}"},
        )
        self.assertEqual(r_s1.status, 401)
        self.assertEqual((await r_s1.json())["code"], CONCURRENT_IP_KICK_CODE)

        # 场景 2：无 Cookie 外部客户端从不同 IP 盗用 Bearer 令牌
        raw_client = TestClient(self.server)
        await raw_client.start_server()
        try:
            r2 = await self.client_a.post(
                "/api/v1/auth/login",
                json={"username": "op1", "password": "OpPass!11"},
                headers={"CF-Connecting-IP": ip_a, "User-Agent": UA_WIN_CHROME},
            )
            self.assertEqual(r2.status, 200)
            tok2 = (await r2.json())["token"]
            r_s2 = await raw_client.get(
                "/api/v1/auth/me",
                headers={"CF-Connecting-IP": "203.0.113.55", "User-Agent": UA_WIN_CHROME, "Authorization": f"Bearer {tok2}"},
            )
            self.assertEqual(r_s2.status, 401)
            self.assertEqual((await r_s2.json())["code"], CONCURRENT_IP_KICK_CODE)

            # 场景 3：完整克隆 mt_laser_session + mt_client_id Cookie 到不同设备（iOS Safari）
            r3 = await self.client_a.post(
                "/api/v1/auth/login",
                json={"username": "op1", "password": "OpPass!11"},
                headers={"CF-Connecting-IP": ip_a, "User-Agent": UA_WIN_CHROME},
            )
            self.assertEqual(r3.status, 200)
            tok3 = (await r3.json())["token"]
            cid_val = ""
            for c in self.client_a.session.cookie_jar:
                if c.key == CLIENT_ID_COOKIE_NAME:
                    cid_val = c.value
            self.assertTrue(bool(cid_val))

            clone_client = TestClient(self.server)
            await clone_client.start_server()
            try:
                r_s3 = await clone_client.get(
                    "/api/v1/auth/me",
                    headers={
                        "CF-Connecting-IP": ip_a,
                        "User-Agent": UA_IOS_SAFARI,
                        "Cookie": f"{SESSION_COOKIE_NAME}={tok3}; {CLIENT_ID_COOKIE_NAME}={cid_val}",
                    },
                )
                self.assertEqual(r_s3.status, 401)
                self.assertEqual((await r_s3.json())["code"], CONCURRENT_IP_KICK_CODE)
            finally:
                await clone_client.close()
        finally:
            await raw_client.close()

    async def test_stale_inactive_session_and_logout_allow_new_device(self) -> None:
        """旧设备超时非活跃或主动退出后，新设备登录应正常放行。"""
        # 1. 超时陈旧会话不误踢
        r1 = await self.client_a.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": "198.51.100.10", "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(r1.status, 200)
        tok1 = (await r1.json())["token"]
        old_ts = time.time() - 600.0
        with self.srv.db._lock, self.srv.db._connect() as conn:
            conn.execute("UPDATE sessions SET created_at = ?, last_seen = ? WHERE token = ?", (old_ts, old_ts, tok1))
            conn.commit()

        r2 = await self.client_b.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": "203.0.113.30", "User-Agent": UA_AND_CHROME},
        )
        self.assertEqual(r2.status, 200)

        # 2. 主动退出后另一设备立即登录放行
        r_out = await self.client_b.post(
            "/api/v1/auth/logout",
            headers={"CF-Connecting-IP": "203.0.113.30", "User-Agent": UA_AND_CHROME},
        )
        self.assertEqual(r_out.status, 200)

        r3 = await self.client_a.post(
            "/api/v1/auth/login",
            json={"username": "op1", "password": "OpPass!11"},
            headers={"CF-Connecting-IP": "198.51.100.10", "User-Agent": UA_WIN_CHROME},
        )
        self.assertEqual(r3.status, 200)

    async def test_frontend_kick_wiring_present(self) -> None:
        """确认登录页、api.js 及两个运维独立页均已接入被踢下线“请联系管理员”前端提示。"""
        api_js = (WEB_ROOT / "js" / "api.js").read_text(encoding="utf-8")
        login_js = (WEB_ROOT / "js" / "login.js").read_text(encoding="utf-8")
        mon_html = (WEB_ROOT / "ops_monitor.html").read_text(encoding="utf-8")
        out_html = (WEB_ROOT / "ops_outage.html").read_text(encoding="utf-8")
        for txt in (api_js, login_js, mon_html, out_html):
            self.assertIn("CONCURRENT_IP_KICK", txt)
            self.assertIn("请联系管理员", txt)
        self.assertIn("session_kicked", api_js)


if __name__ == "__main__":
    unittest.main()
