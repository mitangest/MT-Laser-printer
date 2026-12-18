"""RDK X5 局域网服务（配对鉴权、自动启动打印、越界拒收、WS 推流与 MJPEG 限流降级）测试。"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).parents[1]))
sys.path.insert(0, str(Path(__file__).parent))
from mt_laser_device import calibration, job_queue, lan_api, mt_job, print_streamer
from test_print_streamer import FakePrintController, make_job_file


class FakeMjpegCamera:
    def __init__(self, running: bool = True):
        self.running = running
        self.tier = "T2" if running else "T0"
        self.tick = 0
        self.rgb = bytes([80, 140, 200]) * (64 * 36)
        self.jpeg = b"\xff\xd8\xff\xe0FAKEHDJPEG\xff\xd9"

    def snapshot(self):
        return {"status": "running" if self.running else "off", "tier": self.tier}

    def latest_preview(self):
        if not self.running:
            return None
        self.tick += 1
        return (self.rgb, 64, 36, float(self.tick))

    def latest_full(self):
        if not self.running:
            return None
        self.tick += 1
        return (self.jpeg, float(self.tick))

    def set_tier(self, tier):
        if tier not in ("T0", "T1", "T2", "T3"):
            return False
        self.tier = tier
        self.running = tier != "T0"
        return True


class LanApiTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.ctrl = FakePrintController(queue_cap=64)
        self.cam = FakeMjpegCamera(running=True)
        self.cal = calibration.CalibrationManager(path=root / "cal.json")
        self.cal.commit_region(points=[[5, 5], [200, 150]], kind="rect", inset_mm=0.0)
        self.strm = print_streamer.PrintStreamer(self.ctrl, calibration=self.cal, camera=self.cam)
        self.jq = job_queue.JobQueueManager(self.strm, calibration=self.cal, controller=self.ctrl, root=root / "jobs")
        self.pairing = lan_api.PairingStore(path=root / "auth.json", device_id="mt-test-rdk")
        self.hub = lan_api.DeviceHubService(
            self.ctrl, self.cal, self.jq, camera=self.cam, pairing=self.pairing
        )
        self.server = lan_api.LanApiServer(self.hub, host="127.0.0.1", port=0, enable_mdns=False)
        self.server.start()
        self.base_url = f"http://127.0.0.1:{self.server.bound_port}"

    def tearDown(self):
        self.server.stop()
        self.ctrl.close()
        self.tmpdir.cleanup()

    def test_pairing_auth_upload_autostart_oob_and_mjpeg_limits(self):
        async def _scenario():
            async with aiohttp.ClientSession() as sess:
                # 1. 健康检查公开；状态接口未认证返回 401
                async with sess.get(f"{self.base_url}/api/v1/health") as r:
                    self.assertEqual(r.status, 200)
                    hdata = await r.json()
                    self.assertEqual(hdata["device_id"], "mt-test-rdk")

                async with sess.get(f"{self.base_url}/api/v1/device/status") as r:
                    self.assertEqual(r.status, 401)

                # 2. 错误 PIN 拒绝；正确 6 位 PIN 配对成功并轮换新 PIN
                old_pin = self.pairing.get_pin()
                async with sess.post(f"{self.base_url}/api/v1/pair", json={"pin": "000000"}) as r:
                    if old_pin != "000000":
                        self.assertEqual(r.status, 401)

                async with sess.post(f"{self.base_url}/api/v1/pair", json={"pin": old_pin, "client_name": "UnitTestPC"}) as r:
                    self.assertEqual(r.status, 200)
                    pdata = await r.json()
                    token = pdata["token"]
                    self.assertTrue(len(token) >= 32)
                self.assertNotEqual(self.pairing.get_pin(), old_pin)

                headers = {"Authorization": f"Bearer {token}"}

                # 3. 鉴权读取设备状态 & WebSocket 收到 status 推送
                async with sess.get(f"{self.base_url}/api/v1/device/status", headers=headers) as r:
                    self.assertEqual(r.status, 200)
                    sdata = await r.json()
                    self.assertEqual(sdata["device"]["connection"], "ready")

                async with sess.ws_connect(f"{self.base_url}/api/v1/ws", headers=headers) as ws:
                    msg = await ws.receive_json(timeout=2.0)
                    self.assertEqual(msg["type"], "status")
                    self.assertIn("device", msg["data"])

                # 4. 上传越界 .mtjob 严格返回 422 与越界详情
                bad_pkg = Path(self.tmpdir.name) / "oob.mtjob"
                mt_job.write_mtjob(
                    bad_pkg,
                    {"name": "bad_oob"},
                    [
                        mt_job.JobSegment(10000, 10000, 0, 40000, 0),
                        mt_job.JobSegment(240000, 10000, 0, 20000, 600),
                    ],
                )
                async with sess.post(
                    f"{self.base_url}/api/v1/jobs?auto_start=true",
                    headers=headers,
                    data=bad_pkg.read_bytes(),
                ) as r:
                    self.assertEqual(r.status, 422)
                    err = await r.json()
                    self.assertGreater(err["details"]["max_oob_mm"], 30.0)

                # 5. 上传合法 .mtjob 并 auto_start=true 自动启动打印
                ok_pkg = make_job_file(Path(self.tmpdir.name) / "good.mtjob", count=18)
                async with sess.post(
                    f"{self.base_url}/api/v1/jobs?auto_start=true",
                    headers=headers,
                    data=ok_pkg.read_bytes(),
                ) as r:
                    self.assertEqual(r.status, 201)
                    jdata = await r.json()
                    self.assertTrue(jdata["auto_started"])
                    job_id = jdata["job_id"]

                # 读取作业预览图
                async with sess.get(f"{self.base_url}/api/v1/jobs/{job_id}/preview.png", headers=headers) as r:
                    self.assertEqual(r.status, 200)
                    png = await r.read()
                    self.assertTrue(png.startswith(b"\x89PNG"))

                self.strm.join(timeout=8.0)
                self.assertEqual(self.jq.get_job(job_id)["status"], "completed")

                # 6. 本地维护锁定拦截远端操控 (423)，但急停始终放行 (200)
                self.ctrl.local_lock = True
                async with sess.post(
                    f"{self.base_url}/api/v1/control/jog",
                    headers=headers,
                    json={"action": "step", "dx": 1, "dy": 0, "rpm": 40},
                ) as r:
                    self.assertEqual(r.status, 423)
                async with sess.post(
                    f"{self.base_url}/api/v1/control/jog",
                    headers=headers,
                    json={"action": "estop"},
                ) as r:
                    self.assertEqual(r.status, 200)
                self.ctrl.local_lock = False

                # 7. MJPEG 实时流：live/hd 均可拉取帧，最多 2 路并发，第 3 路返回 429
                r1 = await sess.get(f"{self.base_url}/api/v1/camera/stream?mode=live", headers=headers)
                r2 = await sess.get(f"{self.base_url}/api/v1/camera/stream?mode=hd", headers=headers)
                try:
                    self.assertEqual(r1.status, 200)
                    self.assertEqual(r2.status, 200)
                    chunk1 = await r1.content.readany()
                    chunk2 = await r2.content.readany()
                    self.assertIn(b"--frame", chunk1)
                    self.assertIn(b"--frame", chunk2)
                    async with sess.get(f"{self.base_url}/api/v1/camera/stream?mode=live", headers=headers) as r3:
                        self.assertEqual(r3.status, 429)
                finally:
                    r1.close()
                    r2.close()
                await asyncio.sleep(0.15)

                # 8. 摄像头关闭后流与抓拍优雅降级返回 503
                self.cam.set_tier("T0")
                async with sess.get(f"{self.base_url}/api/v1/camera/stream?mode=live", headers=headers) as r:
                    self.assertEqual(r.status, 503)
                async with sess.get(f"{self.base_url}/api/v1/camera/snapshot", headers=headers) as r:
                    self.assertEqual(r.status, 503)

                # 9. 远程控制扩展动作（home_xy/home_z/z_step 软限位钳位/laser 5% 安全上限）与局域网围栏读写
                async with sess.post(f"{self.base_url}/api/v1/control/jog", headers=headers, json={"action": "home_xy", "axes": "XY"}) as r:
                    self.assertEqual(r.status, 200)
                async with sess.post(f"{self.base_url}/api/v1/control/jog", headers=headers, json={"action": "home_z"}) as r:
                    self.assertEqual(r.status, 200)
                async with sess.post(f"{self.base_url}/api/v1/control/jog", headers=headers, json={"action": "z_step", "dz_mm": -50.0, "rpm": 35}) as r:
                    self.assertEqual(r.status, 200)
                    zdata = await r.json()
                    self.assertAlmostEqual(zdata["z_mm"], -56.0, places=2)  # 当前 -20 - 50 必须钳位至 -56.0 mm
                # 自动接触测高已取消：probe_z 与 auto_probe 均返回 400
                async with sess.post(f"{self.base_url}/api/v1/control/jog", headers=headers, json={"action": "probe_z"}) as r:
                    self.assertEqual(r.status, 400)
                async with sess.post(f"{self.base_url}/api/v1/calibration/height", headers=headers, json={"action": "auto_probe"}) as r:
                    self.assertEqual(r.status, 400)
                async with sess.post(f"{self.base_url}/api/v1/control/jog", headers=headers, json={"action": "laser", "permille": 50}) as r:
                    self.assertEqual(r.status, 200)
                async with sess.post(f"{self.base_url}/api/v1/control/jog", headers=headers, json={"action": "laser", "permille": 0}) as r:
                    self.assertEqual(r.status, 200)
                async with sess.post(f"{self.base_url}/api/v1/control/jog", headers=headers, json={"action": "laser", "permille": 200}) as r:
                    self.assertEqual(r.status, 400)  # 超出 50‰ 安全定位上限必须拒绝
                self.assertIn(("XY", "XY"), self.ctrl.home_history)
                self.assertIn(("Z",), self.ctrl.home_history)
                self.assertIn((True, 50), self.ctrl.aim_history)
                self.assertIn((False, 0), self.ctrl.aim_history)

                # 10. 局域网 PUT/GET 打印板安全围栏同步更新
                new_rect = [[15.0, 12.0], [215.0, 12.0], [215.0, 142.0], [15.0, 142.0]]
                async with sess.put(
                    f"{self.base_url}/api/v1/calibration/region",
                    headers=headers,
                    json={"points": new_rect, "kind": "rect", "inset_mm": 1.0},
                ) as r:
                    self.assertEqual(r.status, 200)
                    put_res = await r.json()
                    self.assertTrue(put_res["enabled"])
                    self.assertEqual(len(put_res["polygon"]), 4)
                async with sess.get(f"{self.base_url}/api/v1/calibration/region", headers=headers) as r:
                    self.assertEqual(r.status, 200)
                    get_res = await r.json()
                    xs = [p[0] for p in get_res["region"]["polygon"]]
                    self.assertAlmostEqual(min(xs), 16.0, places=2)
                    self.assertAlmostEqual(max(xs), 214.0, places=2)

        asyncio.run(_scenario())


if __name__ == "__main__":
    unittest.main()
