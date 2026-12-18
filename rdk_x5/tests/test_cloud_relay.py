"""RDK X5 主动出站云端桥接（CloudRelayAdapter ↔ CloudWebServer）端到端集成单测。"""
from __future__ import annotations

import asyncio
import base64
import io
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = Path(__file__).resolve().parents[2]
RDK_ROOT = REPO_ROOT / "rdk_x5"
WEB_SERVER_DIR = REPO_ROOT / "web" / "server"
for p in (str(RDK_ROOT), str(WEB_SERVER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mt_laser_device.calibration import CalibrationManager  # noqa: E402
from mt_laser_device.cloud_relay import (  # noqa: E402
    CloudRelayAdapter,
    compile_web_project_to_mtjob,
    derive_bridge_ws_url,
    load_cloud_relay_config,
    save_cloud_relay_config,
)
from mt_laser_device.job_queue import JobQueueManager  # noqa: E402
from mt_laser_device.lan_api import DeviceHubService, PairingStore  # noqa: E402
from mt_laser_device.mt_job import read_mtjob_meta  # noqa: E402
from mt_laser_device.preview import PreviewCamera, PreviewController  # noqa: E402
from mt_laser_device.print_streamer import PrintStreamer  # noqa: E402
from app import CloudWebServer  # noqa: E402


class TestCloudRelayHelpers(unittest.TestCase):
    def test_ws_url_derivation_and_config_roundtrip(self) -> None:
        self.assertEqual(derive_bridge_ws_url("https://mitangest.work"), "wss://mitangest.work/api/v1/bridge/ws")
        self.assertEqual(derive_bridge_ws_url("http://127.0.0.1:8085/"), "ws://127.0.0.1:8085/api/v1/bridge/ws")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cloud_relay.json"
            save_cloud_relay_config({"enabled": True, "server_url": "https://mitangest.work", "bridge_token": "tok_test_123"}, p)
            loaded = load_cloud_relay_config(p)
            self.assertTrue(loaded["enabled"])
            self.assertEqual(loaded["server_url"], "https://mitangest.work")
            self.assertEqual(loaded["bridge_token"], "tok_test_123")

    def test_compile_web_project_to_mtjob_vector_and_raster(self) -> None:
        from PIL import Image

        buf = io.BytesIO()
        Image.new("L", (20, 20), color=64).save(buf, format="PNG")
        data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        project = {
            "objects": [
                {
                    "id": "v1",
                    "kind": "vector",
                    "name": "外框",
                    "x": 30.0,
                    "y": 30.0,
                    "w": 40.0,
                    "h": 30.0,
                    "rotation": 0,
                    "power": 600,
                    "minPower": 0,
                    "speed": 25.0,
                    "passes": 2,
                    "zStep": 0.5,
                    "paths": [{"closed": True, "points": [[0, 0], [40, 0], [40, 30], [0, 30], [0, 0]]}],
                },
                {
                    "id": "r1",
                    "kind": "raster",
                    "name": "小图",
                    "x": 80.0,
                    "y": 40.0,
                    "w": 12.0,
                    "h": 12.0,
                    "rasterThumbUrl": data_url,
                    "rasterParams": {"power": 420, "speed": 40.0, "lineInterval": 0.3, "overscan": 5.0},
                },
            ]
        }
        raw = compile_web_project_to_mtjob(project, name="测试审核单", material="3mm 椴木板", thickness_mm=3.0)
        with tempfile.TemporaryDirectory() as td:
            jp = Path(td) / "out.mtjob"
            jp.write_bytes(raw)
            meta = read_mtjob_meta(jp, verify_sha256=True)
            self.assertEqual(meta["name"], "测试审核单.mtjob")
            self.assertGreater(meta["total_segments"], 0)
            self.assertGreater(meta["total_raster_rows"], 0)
            self.assertEqual(meta["z_policy"]["z_bed_mm"], -56.0)


class TestCloudRelayEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)

        # 启动云端服务端
        self.cloud = CloudWebServer(
            web_root=REPO_ROOT / "web",
            db_path=tmp / "cloud.db",
            uploads_dir=tmp / "uploads",
        )
        self.cloud.db.upsert_user("adm", "Adm!1234", "admin", "管理员")
        self.cloud.db.upsert_user("usr", "Usr!1234", "user", "普通用户")
        self.server = TestServer(self.cloud.build_app())
        await self.server.start_server()
        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        await self.admin.start_server()
        await self.user.start_server()

        # 构建 RDK 端仿真 DeviceHubService + PreviewCamera + CloudRelayAdapter
        self.ctrl = PreviewController()
        self.cam = PreviewCamera()
        self.cal = CalibrationManager(path=tmp / "cal.json")
        self.cal.commit_region([[15.0, 15.0], [245.0, 15.0], [245.0, 165.0], [15.0, 165.0]], kind="rect")
        self.strm = PrintStreamer(self.ctrl, calibration=self.cal, camera=self.cam)
        self.jq = JobQueueManager(self.strm, calibration=self.cal, controller=self.ctrl, root=tmp / "jobs")
        self.hub = DeviceHubService(
            self.ctrl,
            self.cal,
            self.jq,
            camera=self.cam,
            pairing=PairingStore(path=tmp / "lan_auth.json", device_id="mt-rdk-test"),
        )
        base_url = str(self.server.make_url("/")).rstrip("/")
        self.relay = CloudRelayAdapter(
            self.hub,
            server_url=base_url,
            bridge_token=self.cloud._get_bridge_token(),
            status_interval_s=0.2,
            live_fps=10.0,
        )
        self.hub.set_cloud_relay(self.relay)
        self.relay.start()

    async def asyncTearDown(self) -> None:
        self.relay.stop()
        self.ctrl.close()
        await self.admin.close()
        await self.user.close()
        await self.server.close()
        self._tmp.cleanup()

    async def _wait_bridge_online(self, timeout_s: float = 5.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.cloud._bridge_is_online() and self.cloud._bridge_status is not None:
                return
            await asyncio.sleep(0.05)
        self.fail("等待 RDK CloudRelayAdapter 主动连接超时")

    async def test_active_push_status_camera_rpc_and_rbac(self) -> None:
        await self._wait_bridge_online()

        # 登录管理员与普通用户
        self.assertEqual((await self.admin.post("/api/v1/auth/login", json={"username": "adm", "password": "Adm!1234"})).status, 200)
        self.assertEqual((await self.user.post("/api/v1/auth/login", json={"username": "usr", "password": "Usr!1234"})).status, 200)

        # 1. 普通用户读取状态应实时看到 RDK 主动上报的实机数据，且严禁访问桥接管理接口
        r = await self.user.get("/api/v1/device/status")
        self.assertEqual(r.status, 200)
        st = await r.json()
        self.assertEqual(st["source"], "rdk_bridge")
        self.assertTrue(st["bridge_online"])
        self.assertEqual(st["device_id"], "mt-rdk-test")

        self.assertEqual((await self.user.get("/api/v1/admin/bridge")).status, 403)
        self.assertEqual((await self.user.post("/api/v1/admin/bridge/rotate")).status, 403)
        self.assertEqual((await self.user.post("/api/v1/control/jog", json={"action": "fan", "enabled": True})).status, 403)

        # 非法桥接令牌必须 401
        bad = await self.admin.get("/api/v1/bridge/ws?token=wrong_token")
        self.assertEqual(bad.status, 401)

        # 2. 管理员查询桥接摘要
        r = await self.admin.get("/api/v1/admin/bridge")
        self.assertEqual(r.status, 200)
        br = (await r.json())["bridge"]
        self.assertTrue(br["online"])
        self.assertEqual(br["device_id"], "mt-rdk-test")

        # 3. 管理员经云端反向 RPC 操控 RDK 排烟风扇开关，验证真实落到 RDK 控制器
        r = await self.admin.post("/api/v1/control/jog", json={"action": "fan", "enabled": True})
        self.assertEqual(r.status, 200)
        self.assertTrue((await r.json()).get("ok"))
        await asyncio.sleep(0.25)
        r = await self.user.get("/api/v1/device/status")
        self.assertEqual((await r.json())["device"]["telemetry"]["FAN"], "1")

        # 4. 普通用户按需拉取摄像头抓拍与实况 MJPEG 流（来自 RDK 主动推送的真实 JPEG 帧）
        snap = await self.user.get("/api/v1/camera/snapshot")
        self.assertEqual(snap.status, 200)
        jpg = await snap.read()
        self.assertTrue(jpg.startswith(b"\xff\xd8"), "抓拍必须是有效 JPEG 字节流")

        async with self.user.get("/api/v1/camera/stream?mode=live") as stream_resp:
            self.assertEqual(stream_resp.status, 200)
            chunk = await asyncio.wait_for(stream_resp.content.readany(), timeout=4.0)
            self.assertIn(b"image/jpeg", chunk)

        # 5. 普通用户提交「45°斜扫位图 + 矢量外框」混合订单 -> 管理员审核批准仅入队 -> RDK 真实 .mtjob 保留 d45 与矢量段
        from PIL import Image, ImageDraw
        sample_im = Image.new("L", (80, 80), 255)
        ImageDraw.Draw(sample_im).rectangle((12, 12, 68, 68), fill=40)
        ibuf = io.BytesIO()
        sample_im.save(ibuf, format="PNG")
        img_url = "data:image/png;base64," + base64.b64encode(ibuf.getvalue()).decode("ascii")

        ord_res = await self.user.post(
            "/api/v1/orders",
            json={
                "title": "桥接45度与矢量混合单",
                "material": "3mm 椴木板",
                "thickness_mm": 3.0,
                "object_count": 2,
                "project": {
                    "objects": [
                        {
                            "id": "r1",
                            "kind": "raster",
                            "name": "斜扫图",
                            "x": 45.0,
                            "y": 45.0,
                            "w": 24.0,
                            "h": 24.0,
                            "rasterDataUrl": img_url,
                            "rasterParams": {
                                "power": 400,
                                "speed": 40.0,
                                "mode": "grayscale_256",
                                "lineInterval": 0.25,
                                "overscan": 5.0,
                                "scanAxis": "d45",
                                "bidirectional": False,
                            },
                        },
                        {
                            "id": "v1",
                            "kind": "vector",
                            "name": "矩形_1",
                            "x": 40.0,
                            "y": 40.0,
                            "w": 34.0,
                            "h": 34.0,
                            "processType": "vector_engrave",
                            "power": 500,
                            "speed": 30.0,
                            "passes": 1,
                            "paths": [{"closed": True, "points": [[0, 0], [34, 0], [34, 34], [0, 34], [0, 0]]}],
                        },
                    ]
                },
            },
        )
        self.assertEqual(ord_res.status, 201)
        oid = (await ord_res.json())["order"]["order_id"]

        app_res = await self.admin.post(f"/api/v1/orders/{oid}/approve", json={"auto_start": False, "review_note": "审核入队"})
        self.assertEqual(app_res.status, 200)
        jq_snap = self.jq.snapshot()
        self.assertEqual(len(jq_snap["queued"]), 1)
        q_item = jq_snap["queued"][0]
        self.assertIn("桥接45度与矢量混合单", q_item["name"])
        mt_meta = read_mtjob_meta(q_item["file_path"], verify_sha256=True)
        self.assertEqual(mt_meta["raster_cfg"]["scan_axis"], "d45")
        self.assertGreater(mt_meta["total_raster_rows"], 10)
        self.assertGreater(mt_meta["total_segments"], 4)


if __name__ == "__main__":
    unittest.main()
