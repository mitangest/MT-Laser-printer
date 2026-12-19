"""阶段 M3 自动化测试：时序遥测采样节流、降采样聚合、7 天滚动清理、运维大屏权限守卫与零外网 CDN 检查。"""
from __future__ import annotations

import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

WEB_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = WEB_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import CloudWebServer  # noqa: E402
from db import WebDatabase  # noqa: E402


class TestTelemetrySeriesDB(unittest.TestCase):
    """直接验证 SQLite 时序存储、等宽分桶降采样、7 天清理与综合统计聚合。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = WebDatabase(Path(self._tmp.name) / "series.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_downsample_preserves_current_and_laser_peaks(self) -> None:
        did = "mt-laser-test-01"
        base_ts = 1_700_000_000.0
        # 插入 400 条样本（间隔 5s），在第 123 点注入电流尖峰与激光峰值
        for i in range(400):
            is_spike = (i == 123)
            self.db.insert_telemetry_point(
                device_id=did,
                temp_c=25.0 + (i % 4),      # 均值约 26.5°C
                rh_pct=50.0 + (i % 2) * 2,  # 均值约 51.0%RH
                m1_ma=1420.0 if is_spike else 120.0,
                m2_ma=980.0 if is_spike else 115.0,
                z_ma=45.0,
                laser_pct=88.0 if is_spike else 10.0,
                fan_on=is_spike,
                state="RUN" if is_spike else "IDLE",
                ts=base_ts + i * 5.0,
            )

        pts = self.db.query_timeseries(did, base_ts - 1.0, max_points=60)
        self.assertEqual(len(pts), 60)
        # 校验电流峰值与激光峰值未被降采样均值抹平
        self.assertAlmostEqual(max(p["m1_ma"] for p in pts), 1420.0, places=1)
        self.assertAlmostEqual(max(p["m2_ma"] for p in pts), 980.0, places=1)
        self.assertAlmostEqual(max(p["laser_pct"] for p in pts), 88.0, places=1)
        self.assertTrue(any(p["fan_on"] for p in pts))
        # 温湿度取分桶均值，应落在 [25.0, 28.0] 与 [50.0, 52.0]
        for p in pts:
            self.assertGreaterEqual(p["temp_c"], 25.0)
            self.assertLessEqual(p["temp_c"], 28.0)
            self.assertGreaterEqual(p["rh_pct"], 50.0)
            self.assertLessEqual(p["rh_pct"], 52.0)

    def test_prune_removes_only_points_older_than_7_days(self) -> None:
        did = "mt-laser-test-02"
        now = 1_750_000_000.0
        old_ts = now - 8.0 * 86400.0
        fresh_ts = now - 3600.0

        self.db.insert_telemetry_point(device_id=did, temp_c=20.0, rh_pct=40.0, ts=old_ts)
        self.db.insert_telemetry_point(device_id=did, temp_c=21.0, rh_pct=41.0, ts=old_ts + 60.0)
        self.db.insert_telemetry_point(device_id=did, temp_c=26.5, rh_pct=52.0, ts=fresh_ts)
        self.db.insert_telemetry_point(device_id=did, temp_c=27.0, rh_pct=53.0, ts=fresh_ts + 60.0)

        deleted = self.db.prune_telemetry_series(retention_days=7.0, now_ts=now)
        self.assertEqual(deleted, 2)

        rem = self.db.query_timeseries(did, 0.0, max_points=100)
        self.assertEqual(len(rem), 2)
        self.assertAlmostEqual(rem[0]["temp_c"], 26.5, places=1)
        self.assertAlmostEqual(rem[1]["temp_c"], 27.0, places=1)

    def test_query_iot_summary_orders_alarms_and_energy(self) -> None:
        did = "mt-laser-sum"
        now = time.time()
        self.db.upsert_user("u1", "TestPass!1", "user", "测试下单用户")
        self.db.upsert_device(did, name=did, online=True)
        self.db.update_device_energy(did, 3600.0)  # 1.0 h -> 40.0 Wh

        # 创建 2 个今日订单（1 已完成 1 待审核）
        o1 = self.db.create_order(
            username="u1",
            title="今日完成单",
            material="3mm 椴木板",
            thickness_mm=3.0,
            z_mode="manual_thickness",
            notes="",
            object_count=1,
            summary_text="test",
            preview_data_url="",
            project_json="{}",
            device_id=did,
        )
        self.db.update_order_status(o1["order_id"], status="completed")
        self.db.create_order(
            username="u1",
            title="今日待审单",
            material="3mm 椴木板",
            thickness_mm=3.0,
            z_mode="manual_thickness",
            notes="",
            object_count=1,
            summary_text="test",
            preview_data_url="",
            project_json="{}",
            device_id=did,
        )
        # 2 条告警（1 warn 未确认、1 critical 已确认）
        self.db.create_device_event(device_id=did, severity="warn", event_type="temp_warn", title="温度偏高", ts=now - 120)
        e2 = self.db.create_device_event(device_id=did, severity="critical", event_type="over_temp", title="超温急停", ts=now - 60)
        self.db.ack_device_event(e2["id"])
        # 写入若干近 5 分钟遥测点验证在线率估算
        for m in range(5):
            self.db.insert_telemetry_point(device_id=did, temp_c=24.0, rh_pct=48.0, ts=now - (4 - m) * 60.0)

        summary = self.db.query_iot_summary(device_id=did, now_ts=now)
        self.assertEqual(summary["today_orders"], 2)
        self.assertEqual(summary["today_completed"], 1)
        self.assertEqual(summary["week_orders"], 2)
        self.assertEqual(summary["week_completed"], 1)
        self.assertAlmostEqual(summary["completion_rate_pct"], 50.0, places=1)
        self.assertEqual(len(summary["daily_orders"]), 7)
        self.assertEqual(summary["daily_orders"][-1]["total"], 2)
        self.assertEqual(summary["daily_orders"][-1]["completed"], 1)
        self.assertEqual(summary["alarm_24h"], 2)
        self.assertEqual(summary["unacked_events"], 1)
        self.assertAlmostEqual(summary["total_laser_hours"], 1.0, places=3)
        self.assertAlmostEqual(summary["total_energy_wh"], 40.0, places=2)
        self.assertGreater(summary["online_rate_24h_pct"], 80.0)
        self.assertEqual(summary["series_points_24h"], 5)


class TestDashboardAPIsAndGuards(unittest.IsolatedAsyncioTestCase):
    """验证 5 秒节流写入、/dashboard.html 角色门禁、M3 API 权限隔离与零外网 CDN 静态检查。"""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(
            web_root=WEB_ROOT,
            db_path=tmp / "dash.db",
            uploads_dir=tmp / "uploads",
            mqtt_enabled=False,
        )
        self.srv.db.upsert_user("adm_m3", "AdmM3!99", "admin", "大屏管理员")
        self.srv.db.upsert_user("usr_m3", "UsrM3!11", "user", "大屏普通用户")

        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.anon = TestClient(self.server)
        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        for c in (self.anon, self.admin, self.user):
            await c.start_server()

    async def asyncTearDown(self) -> None:
        for c in (self.anon, self.admin, self.user):
            await c.close()
        await self.server.close()
        self._tmp.cleanup()

    async def _login(self, client: TestClient, username: str, password: str) -> None:
        r = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
        self.assertEqual(r.status, 200)

    async def test_5s_telemetry_sampling_throttle(self) -> None:
        did = "mt-laser-throttle"
        self.srv.db.upsert_device(did, name=did, online=True)
        base_wall = time.time() - 60.0

        def _pkt(temp: float, laser_pm: int) -> dict:
            return {
                "device": {
                    "telemetry": {
                        "TEMP": f"{temp:.1f}",
                        "RH": "49.2",
                        "M1C": "135",
                        "M2C": "128",
                        "ZC": "40",
                        "LASER": str(laser_pm),
                        "FAN": "1",
                        "STATE": "RUN",
                    }
                },
                "rules_state": {"energy": {"total_laser_sec": 120.0}},
            }

        # t = 100.0, 101.0, 104.9, 105.0, 110.5 -> 仅 100.0 / 105.0 / 110.5 三条应落库
        self.assertTrue(self.srv.record_telemetry_sample(did, _pkt(24.0, 300), now_mono=100.0, now_wall=base_wall))
        self.assertFalse(self.srv.record_telemetry_sample(did, _pkt(24.5, 400), now_mono=101.0, now_wall=base_wall + 1.0))
        self.assertFalse(self.srv.record_telemetry_sample(did, _pkt(25.0, 500), now_mono=104.9, now_wall=base_wall + 4.9))
        self.assertTrue(self.srv.record_telemetry_sample(did, _pkt(26.0, 600), now_mono=105.0, now_wall=base_wall + 5.0))
        self.assertTrue(self.srv.record_telemetry_sample(did, _pkt(27.0, 800), now_mono=110.5, now_wall=base_wall + 10.5))

        pts = self.srv.db.query_timeseries(did, base_wall - 1.0, max_points=50)
        self.assertEqual(len(pts), 3)
        self.assertEqual([p["temp_c"] for p in pts], [24.0, 26.0, 27.0])
        self.assertEqual([p["laser_pct"] for p in pts], [30.0, 60.0, 80.0])
        dev = self.srv.db.get_device(did)
        self.assertIsNotNone(dev)
        self.assertAlmostEqual(dev["total_laser_sec"], 120.0, places=1)

    async def test_dashboard_page_and_api_rbac_guards(self) -> None:
        # 1. 未登录访问 /dashboard.html -> 302 跳转 /
        r = await self.anon.get("/dashboard.html", allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertEqual(r.headers["Location"], "/")

        # 2. 普通用户访问 /dashboard.html -> 302 跳转 /user.html
        await self._login(self.user, "usr_m3", "UsrM3!11")
        r = await self.user.get("/dashboard.html", allow_redirects=False)
        self.assertEqual(r.status, 302)
        self.assertEqual(r.headers["Location"], "/user.html")

        # 3. 普通用户调用 M3 大屏 API 全部返回 403
        for path in ("/api/v1/iot/overview", "/api/v1/iot/timeseries?window=15m", "/api/v1/iot/mqtt_trace"):
            resp = await self.user.get(path)
            self.assertEqual(resp.status, 403, f"普通用户调用 {path} 必须返回 403，实际 {resp.status}")

        # 4. 管理员访问 /dashboard.html 返回 200，且页面核心画布元素齐全
        await self._login(self.admin, "adm_m3", "AdmM3!99")
        r = await self.admin.get("/dashboard.html", allow_redirects=False)
        self.assertEqual(r.status, 200)
        html = await r.text()
        self.assertIn("chartEnv", html)
        self.assertIn("chartCurrents", html)
        self.assertIn("chartLaserOrders", html)

        # 5. 注入两条遥测点后，管理员调用 3 个 M3 API 全部返回 200 且结构完整
        did = "MT_LP_F407VG_01"
        now = time.time()
        self.srv.db.upsert_device(did, name=did, online=False)
        self.srv.db.insert_telemetry_point(device_id=did, temp_c=23.8, rh_pct=48.1, m1_ma=110, m2_ma=108, z_ma=36, laser_pct=25.0, ts=now - 10)
        self.srv.db.insert_telemetry_point(device_id=did, temp_c=24.2, rh_pct=48.6, m1_ma=140, m2_ma=135, z_ma=40, laser_pct=45.0, ts=now - 5)

        r_ov = await self.admin.get(f"/api/v1/iot/overview?device_id={did}")
        self.assertEqual(r_ov.status, 200)
        ov = await r_ov.json()
        self.assertTrue(ov["ok"])
        self.assertIn("summary", ov)
        self.assertIn("shadow", ov)
        self.assertEqual(len(ov["summary"]["daily_orders"]), 7)

        r_ts = await self.admin.get(f"/api/v1/iot/timeseries?device_id={did}&window=15m&max_points=120")
        self.assertEqual(r_ts.status, 200)
        ts_data = await r_ts.json()
        self.assertTrue(ts_data["ok"])
        self.assertEqual(ts_data["count"], 2)
        self.assertIn("thresholds", ts_data)

        # 异常参数 max_points=bad 应兜底回退而不报 500
        r_ts_bad = await self.admin.get(f"/api/v1/iot/timeseries?device_id={did}&window=1h&max_points=bad")
        self.assertEqual(r_ts_bad.status, 200)

        r_tr = await self.admin.get("/api/v1/iot/mqtt_trace?limit=30")
        self.assertEqual(r_tr.status, 200)
        tr = await r_tr.json()
        self.assertTrue(tr["ok"])
        self.assertIsInstance(tr["trace"], list)

    def test_dashboard_has_zero_external_cdn_references(self) -> None:
        """严格校验大屏 HTML / CSS / JS 零外网 CDN 引用（禁止 http:// 或 https:// 外部依赖）。"""
        for rel in ("dashboard.html", "css/dashboard.css", "js/dashboard.js"):
            content = (WEB_ROOT / rel).read_text(encoding="utf-8")
            ext_urls = re.findall(r"https?://[^\s'\"<>)]+", content)
            self.assertEqual(ext_urls, [], f"{rel} 存在外网 URL/CDN 依赖: {ext_urls}")


if __name__ == "__main__":
    unittest.main()
