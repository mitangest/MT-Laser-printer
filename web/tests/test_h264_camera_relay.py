"""云端 H.264 fMP4 WSS 直播中继、GOP 零等待秒开、多端 MJPEG 无丢帧与权限隔离测试。"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer

WEB_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = WEB_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import CloudWebServer  # noqa: E402


class TestH264CameraRelayAndMjpegMultiViewer(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(
            web_root=WEB_ROOT,
            db_path=tmp / "test_h264.db",
            uploads_dir=tmp / "uploads",
        )
        self.srv.db.upsert_user("adm_cam", "AdmPass!99", "admin", "管理员")
        self.srv.db.upsert_user("usr_cam", "UsrPass!11", "user", "普通用户")

        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.anon = TestClient(self.server)
        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        for c in (self.anon, self.admin, self.user):
            await c.start_server()

        self.assertEqual((await self.admin.post("/api/v1/auth/login", json={"username": "adm_cam", "password": "AdmPass!99"})).status, 200)
        self.assertEqual((await self.user.post("/api/v1/auth/login", json={"username": "usr_cam", "password": "UsrPass!11"})).status, 200)

    async def asyncTearDown(self) -> None:
        for c in (self.anon, self.admin, self.user):
            await c.close()
        await self.server.close()
        self._tmp.cleanup()

    async def test_h264_fmp4_broadcast_gop_cache_and_demand_lifecycle(self) -> None:
        """校验 H.264 观看触发 want_h264=True、新观众零等待接收缓存 init+GOP，及未鉴权拒绝。"""
        # 1. 未登录访问 /api/v1/ws/camera 必须 401
        r_unauth = await self.anon.get("/api/v1/ws/camera")
        self.assertEqual(r_unauth.status, 401)

        tok = self.srv._get_bridge_token()
        did = "mt-h264-01"
        async with self.anon.ws_connect(f"/api/v1/bridge/ws?device_id={did}&token={tok}") as bridge_ws:
            await bridge_ws.send_json({"type": "hello", "device_id": did, "capabilities": {"h264_fmp4": True}})
            # 读取初始 camera_demand 与 welcome
            got_welcome = False
            for _ in range(3):
                m = await asyncio.wait_for(bridge_ws.receive_json(), timeout=2.0)
                if m.get("type") == "welcome":
                    got_welcome = True
                    break
            self.assertTrue(got_welcome)

            # 2. 观众 1 连接 /api/v1/ws/camera -> 桥接应收到 want_h264=True, want_mjpeg=False
            async with self.user.ws_connect(f"/api/v1/ws/camera?device_id={did}&mode=live") as v1:
                demand = None
                for _ in range(3):
                    m = await asyncio.wait_for(bridge_ws.receive_json(), timeout=2.0)
                    if m.get("type") == "camera_demand" and m.get("active"):
                        demand = m
                        break
                self.assertIsNotNone(demand)
                self.assertTrue(demand["want_h264"])
                self.assertFalse(demand["want_mjpeg"])

                # 3. 桥接推送 0x02 Init + 0x03 Keyframe + 0x03 P-frame
                codec = b"avc1.42C01F"
                init_seg = b"FAKE_FTYP_MOOV_INIT"
                kf_seg = b"FAKE_MOOF_MDAT_IDR"
                pf_seg = b"FAKE_MOOF_MDAT_P1"
                await bridge_ws.send_bytes(bytes([2, 0, len(codec)]) + codec + init_seg)
                await bridge_ws.send_bytes(bytes([3, 0, 1]) + kf_seg)
                await bridge_ws.send_bytes(bytes([3, 0, 0]) + pf_seg)

                # 观众 1 收到 init JSON + 3 个二进制包
                m_init = await asyncio.wait_for(v1.receive_json(), timeout=2.0)
                self.assertEqual(m_init["type"], "init")
                self.assertEqual(m_init["codec"], "avc1.42C01F")
                self.assertEqual((await asyncio.wait_for(v1.receive(), timeout=2.0)).data, init_seg)
                self.assertEqual((await asyncio.wait_for(v1.receive(), timeout=2.0)).data, kf_seg)
                self.assertEqual((await asyncio.wait_for(v1.receive(), timeout=2.0)).data, pf_seg)

                # 4. 观众 2 晚加入：无需 RDK 再发包，立即收到缓存的 init + 完整最新 GOP（零等待秒开）
                async with self.admin.ws_connect(f"/api/v1/ws/camera?device_id={did}&mode=live") as v2:
                    m2_init = await asyncio.wait_for(v2.receive_json(), timeout=2.0)
                    self.assertEqual(m2_init["codec"], "avc1.42C01F")
                    self.assertEqual((await asyncio.wait_for(v2.receive(), timeout=2.0)).data, init_seg)
                    self.assertEqual((await asyncio.wait_for(v2.receive(), timeout=2.0)).data, kf_seg)
                    self.assertEqual((await asyncio.wait_for(v2.receive(), timeout=2.0)).data, pf_seg)

    async def test_status_ws_no_unhashable_dict_crash_and_ping_pong(self) -> None:
        """回归验证：/api/v1/ws 连接不再因 user dict 无法哈希进 set 而崩溃，且正常响应 ping/pong。"""
        async with self.user.ws_connect("/api/v1/ws") as ws:
            first = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
            self.assertEqual(first["type"], "status")
            await ws.send_str("ping")
            pong = await asyncio.wait_for(ws.receive_str(), timeout=2.0)
            self.assertEqual(pong, "pong")

    async def test_h264_mode_switch_isolates_cross_mode_fragments(self) -> None:
        """回归验证：live -> hd -> live 快速切流时，绝不向等待新模式的观众下发跨分辨率旧分片。"""
        tok = self.srv._get_bridge_token()
        did = "mt-h264-switch"
        codec = b"avc1.42C01F"
        async with self.anon.ws_connect(f"/api/v1/bridge/ws?device_id={did}&token={tok}") as bridge_ws:
            await bridge_ws.send_json({"type": "hello", "device_id": did, "capabilities": {"h264_fmp4": True}})
            for _ in range(3):
                m = await asyncio.wait_for(bridge_ws.receive_json(), timeout=2.0)
                if m.get("type") == "welcome":
                    break

            # 1. 先跑 live 流建立缓存
            async with self.user.ws_connect(f"/api/v1/ws/camera?device_id={did}&mode=live") as v_live:
                await asyncio.sleep(0.05)
                await bridge_ws.send_bytes(bytes([2, 0, len(codec)]) + codec + b"LIVE_INIT")
                await bridge_ws.send_bytes(bytes([3, 0, 1]) + b"LIVE_KF")
                m1 = await asyncio.wait_for(v_live.receive_json(), timeout=2.0)
                self.assertEqual(m1["type"], "init")
                self.assertEqual((await asyncio.wait_for(v_live.receive(), timeout=2.0)).data, b"LIVE_INIT")
                self.assertEqual((await asyncio.wait_for(v_live.receive(), timeout=2.0)).data, b"LIVE_KF")

            # 2. 立即切到 hd：即使途中飘来旧 live 分片，hd 观众必须忽略，只收 hd init + hd frag
            async with self.user.ws_connect(f"/api/v1/ws/camera?device_id={did}&mode=hd") as v_hd:
                await asyncio.sleep(0.05)
                await bridge_ws.send_bytes(bytes([3, 0, 0]) + b"STALE_LIVE_P")
                await bridge_ws.send_bytes(bytes([2, 0, len(codec)]) + codec + b"STALE_LIVE_INIT")
                await bridge_ws.send_bytes(bytes([2, 1, len(codec)]) + codec + b"HD_INIT")
                await bridge_ws.send_bytes(bytes([3, 1, 1]) + b"HD_KF")

                m_hd = await asyncio.wait_for(v_hd.receive_json(), timeout=2.0)
                self.assertEqual(m_hd["type"], "init")
                self.assertEqual((await asyncio.wait_for(v_hd.receive(), timeout=2.0)).data, b"HD_INIT")
                self.assertEqual((await asyncio.wait_for(v_hd.receive(), timeout=2.0)).data, b"HD_KF")

            # 3. 立即切回 live：即使途中飘来旧 hd 分片，新 live 观众必须忽略，只收 live init + live frag
            async with self.user.ws_connect(f"/api/v1/ws/camera?device_id={did}&mode=live") as v_live2:
                await asyncio.sleep(0.05)
                await bridge_ws.send_bytes(bytes([3, 1, 0]) + b"STALE_HD_P")
                await bridge_ws.send_bytes(bytes([2, 1, len(codec)]) + codec + b"STALE_HD_INIT")
                await bridge_ws.send_bytes(bytes([2, 0, len(codec)]) + codec + b"LIVE_INIT_2")
                await bridge_ws.send_bytes(bytes([3, 0, 1]) + b"LIVE_KF_2")

                m_l2 = await asyncio.wait_for(v_live2.receive_json(), timeout=2.0)
                self.assertEqual(m_l2["type"], "init")
                self.assertEqual((await asyncio.wait_for(v_live2.receive(), timeout=2.0)).data, b"LIVE_INIT_2")
                self.assertEqual((await asyncio.wait_for(v_live2.receive(), timeout=2.0)).data, b"LIVE_KF_2")

    async def test_mjpeg_multi_viewer_no_event_starvation_and_demo_device_error(self) -> None:
        """校验 2 个 MJPEG 观众并发观看时均能立即收到帧（无 Event.clear 竞态丢帧），且模拟机台返回清晰错误。"""
        # 1. 开启演示集群后访问模拟机台 /api/v1/ws/camera 返回友好 error JSON
        await self.admin.put("/api/v1/admin/demo_fleet", json={"enabled": True})
        async with self.user.ws_connect("/api/v1/ws/camera?device_id=mt-laser-lab-01&mode=live") as v_demo:
            msg = await asyncio.wait_for(v_demo.receive_json(), timeout=2.0)
            self.assertEqual(msg["type"], "error")
            self.assertIn("无实机摄像头", msg["error"])

        # 2. 双 MJPEG 并发观众均立即收到新帧
        tok = self.srv._get_bridge_token()
        did = "mt-mjpeg-01"
        async with self.anon.ws_connect(f"/api/v1/bridge/ws?device_id={did}&token={tok}") as bridge_ws:
            await bridge_ws.send_json({"type": "hello", "device_id": did})
            await asyncio.sleep(0.05)

            r1 = await self.user.get(f"/api/v1/camera/stream?device_id={did}&mode=live")
            r2 = await self.admin.get(f"/api/v1/camera/stream?device_id={did}&mode=live")
            try:
                self.assertEqual(r1.status, 200)
                self.assertEqual(r2.status, 200)
                fake_jpg = b"\xff\xd8\xff\xe0MULTIVIEW\xff\xd9"
                await bridge_ws.send_bytes(b"\x00" + fake_jpg)
                c1, c2 = await asyncio.gather(
                    asyncio.wait_for(r1.content.readany(), timeout=1.5),
                    asyncio.wait_for(r2.content.readany(), timeout=1.5),
                )
                self.assertIn(b"MULTIVIEW", c1)
                self.assertIn(b"MULTIVIEW", c2)
            finally:
                r1.close()
                r2.close()

    async def test_real_device_offline_never_falls_back_to_sim_and_pushes_immediately(self) -> None:
        """回归验证：真机离线后返回 rdk_offline 而非 cloud_sim，控制接口 503 拒绝对仿真执行，且 WS 立即推送离线。"""
        tok = self.srv._get_bridge_token()
        did = "mt-real-offline-test"

        async with self.user.ws_connect(f"/api/v1/ws?device_id={did}") as status_ws:
            # 首次未上线时显式请求真实设备即应返回离线态而非 cloud_sim
            init_pkt = await asyncio.wait_for(status_ws.receive_json(), timeout=2.0)
            self.assertEqual(init_pkt["data"]["source"], "rdk_offline")
            self.assertEqual(init_pkt["data"]["protocol"], "offline")

            # 真机经 WSS 上线
            async with self.anon.ws_connect(f"/api/v1/bridge/ws?device_id={did}&token={tok}") as bridge_ws:
                await bridge_ws.send_json({"type": "hello", "device_id": did})
                await bridge_ws.send_json({
                    "type": "status",
                    "data": {"device": {"connection": "ready", "telemetry": {"X": "12.0", "Y": "8.0", "TEMP": "23.5", "STATE": "IDLE"}}},
                })
                await asyncio.sleep(0.1)
                st_on = await (await self.user.get(f"/api/v1/device/status?device_id={did}")).json()
                self.assertEqual(st_on["source"], "rdk_bridge")

            # 离开 with 后真机断开：1.5s 内状态 WS 应立即主动推来 rdk_offline
            got_off = None
            deadline = asyncio.get_running_loop().time() + 1.5
            while asyncio.get_running_loop().time() < deadline:
                rem = max(0.05, deadline - asyncio.get_running_loop().time())
                pkt = await asyncio.wait_for(status_ws.receive_json(), timeout=rem)
                if pkt.get("type") == "status" and pkt.get("data", {}).get("source") == "rdk_offline":
                    got_off = pkt["data"]
                    break
            self.assertIsNotNone(got_off, "真机断开后状态 WS 未立即推送 rdk_offline")
            self.assertEqual(got_off["protocol"], "offline")
            self.assertEqual(got_off["device"]["connection"], "offline")
            self.assertEqual(got_off["device"]["telemetry"]["STATE"], "OFFLINE")
            self.assertFalse(got_off["orderable"])

        # 不带 device_id 查默认状态也绝不能切到 cloud_sim
        st_default = await (await self.user.get("/api/v1/device/status")).json()
        self.assertEqual(st_default["source"], "rdk_offline")
        self.assertEqual(st_default["device_id"], did)

        # 离线真机的管理员控制/指令/任务下发均应返回 503，绝不落入 vdev 仿真
        r_jog = await self.admin.post("/api/v1/control/jog", json={"action": "home_all", "device_id": did})
        self.assertEqual(r_jog.status, 503)
        r_cmd = await self.admin.post("/api/v1/command", json={"command": "STOP", "device_id": did})
        self.assertEqual(r_cmd.status, 503)
        r_job = await self.admin.post("/api/v1/jobs", json={"name": "offline.mtjob", "device_id": did})
        self.assertEqual(r_job.status, 503)

    async def test_mqtt_stale_heartbeat_marks_offline_even_when_broker_connected(self) -> None:
        """回归验证：MQTT Broker 连接正常时，设备遥测超时仍必须严格判离线并同步写库（修复 or self._connected 漏洞）。"""
        import time
        from mqtt_hub import MqttIoTHub

        hub = MqttIoTHub(self.srv.db, stale_timeout_s=3.0)
        hub._connected = True  # 模拟云端与 localhost Mosquitto 始终保持连接
        did = "mt-stale-test"
        hub.devices[did] = {
            "online": True,
            "last_seen_mono": time.monotonic(),
            "last_seen_wall": time.time(),
            "status": {"device": {"connection": "ready", "telemetry": {"STATE": "IDLE"}}},
            "meta": {},
        }
        self.srv.db.upsert_device(did, name=did, protocol="mqtt", online=True)
        self.assertTrue(hub.is_device_online(did))
        self.assertIsNotNone(hub.get_device_status(did))

        # 模拟设备断电 4 秒未发遥测（早于 45s Broker LWT）
        hub.devices[did]["last_seen_mono"] = time.monotonic() - 4.0
        self.assertFalse(hub.is_device_online(did))
        self.assertIsNone(hub.get_device_status(did))
        expired = hub.reap_stale_devices()
        self.assertEqual(expired, [did])
        self.assertFalse(bool(self.srv.db.get_device(did)["online"]))


if __name__ == "__main__":
    unittest.main()
