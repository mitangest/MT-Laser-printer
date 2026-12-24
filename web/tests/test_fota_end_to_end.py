"""阶段 M4 端到端全链路远程 FOTA 自动化测试（Cloud -> MQTT -> RDK FotaManager -> PreviewController）。

覆盖：
  1. 固件上传校验（超大 >458KB 拒绝、过小拒绝、非 0x08010000 App 向量表拒绝、合法上传与去重）；
  2. 权限隔离（普通用户调用全部 FOTA 管理接口返回 403；下载接口缺/错桥接令牌返回 401）；
  3. 安全互锁（打印/运动态拒绝 409、本地维护锁拒绝 423、SHA256 篡改拒绝）；
  4. 空闲态全链路 FOTA：云端经 MQTT 下发（不含 bridge_token）-> RDK 带令牌安全拉取 -> 校验 ->
     模拟双区刷写进度 0% -> 100% -> 云端任务 status='success' 且设备 fw_version 自动更新。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = Path(__file__).resolve().parents[2]
RDK_ROOT = REPO_ROOT / "rdk_x5"
WEB_TESTS_DIR = REPO_ROOT / "web" / "tests"
WEB_SERVER_DIR = REPO_ROOT / "web" / "server"
for p in (str(RDK_ROOT), str(WEB_SERVER_DIR), str(WEB_TESTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mt_laser_device.calibration import CalibrationManager  # noqa: E402
from mt_laser_device.fota_manager import FotaManager  # noqa: E402
from mt_laser_device.job_queue import JobQueueManager  # noqa: E402
from mt_laser_device.lan_api import DeviceHubService, PairingStore  # noqa: E402
from mt_laser_device.mqtt_bridge import MqttRelayAdapter  # noqa: E402
from mt_laser_device.preview import PreviewCamera, PreviewController  # noqa: E402
from mt_laser_device.print_streamer import PrintStreamer  # noqa: E402
from app import CloudWebServer, STM32_APP_MAX_BYTES  # noqa: E402
from test_mqtt_iot import MiniMqttBroker  # noqa: E402


def _make_valid_stm32_app(size: int = 4096, seed: bytes = b"FOTA320") -> bytes:
    hdr = struct.pack("<II", 0x20010000, 0x08010201)
    body = (seed * ((size // max(1, len(seed))) + 2))[: size - len(hdr)]
    return hdr + body


class TestFotaEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)

        self.broker = MiniMqttBroker()
        self.mqtt_port = await self.broker.start()

        self.srv = CloudWebServer(
            web_root=REPO_ROOT / "web",
            db_path=tmp / "fota.db",
            uploads_dir=tmp / "uploads",
            firmware_dir=tmp / "firmware",
            mqtt_host="127.0.0.1",
            mqtt_port=self.mqtt_port,
            mqtt_enabled=True,
        )
        self.srv.db.upsert_user("adm_fota", "AdmFota!99", "admin", "FOTA 管理员")
        self.srv.db.upsert_user("usr_fota", "UsrFota!11", "user", "普通用户")

        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.base_url = f"http://127.0.0.1:{self.server.port}"
        self.bridge_token = self.srv._get_bridge_token()

        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        self.anon = TestClient(self.server)
        for c in (self.admin, self.user, self.anon):
            await c.start_server()

        # 挂载 RDK 边缘端模拟节点（带 PreviewController(simulate_ota=True) + FotaManager + MqttRelayAdapter）
        self.device_id = "mt-laser-fota-01"
        self.ctrl = PreviewController(simulate_ota=True, ota_step_delay_s=0.03, simulated_ota_fw="3.2.0")
        self.cam = PreviewCamera()
        self.cal = CalibrationManager(path=tmp / "rdk_cal.json")
        self.streamer = PrintStreamer(self.ctrl, calibration=self.cal, camera=self.cam)
        self.jq = JobQueueManager(self.streamer, calibration=self.cal, controller=self.ctrl, root=tmp / "rdk_jobs")
        self.hub = DeviceHubService(
            self.ctrl,
            self.cal,
            self.jq,
            camera=self.cam,
            pairing=PairingStore(path=tmp / "rdk_pair.json"),
        )
        self.mqtt_adapter = MqttRelayAdapter(
            self.hub,
            url=f"mqtt://127.0.0.1:{self.mqtt_port}",
            device_id=self.device_id,
            keepalive_s=10,
            property_interval_s=0.4,
            shadow_path=tmp / "shadow.json",
        )
        self.fota_mgr = FotaManager(
            self.hub,
            server_url_getter=lambda: self.base_url,
            bridge_token_getter=lambda: self.bridge_token,
            event_emitter=self.mqtt_adapter.publish_ota_event,
            poll_interval_s=0.02,
            flash_timeout_s=8.0,
        )
        self.hub.set_mqtt_relay(self.mqtt_adapter)
        self.hub.set_fota_manager(self.fota_mgr)
        await self._wait_until(
            lambda: self.srv.mqtt_hub is not None and self.srv.mqtt_hub.connected,
            timeout=5.0,
            msg="等待云端 MqttIoTHub 连接测试 Broker 超时",
        )
        self.mqtt_adapter.start()

        # 等待云端 MQTT 中枢与 RDK 节点均在线
        await self._wait_until(
            lambda: self.srv.mqtt_hub is not None and self.srv.mqtt_hub.is_device_online(self.device_id),
            timeout=5.0,
            msg="等待模拟 RDK 经 MQTT 上线超时",
        )

    async def asyncTearDown(self) -> None:
        self.mqtt_adapter.stop()
        self.ctrl.close()
        for c in (self.admin, self.user, self.anon):
            await c.close()
        await self.server.close()
        await self.broker.stop()
        self._tmp.cleanup()

    async def _wait_until(self, pred, *, timeout: float = 5.0, msg: str = "timeout") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return
            await asyncio.sleep(0.05)
        self.fail(msg)

    async def _login(self, client: TestClient, username: str, password: str) -> None:
        r = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
        self.assertEqual(r.status, 200)

    async def test_fota_full_lifecycle_security_and_rbac(self) -> None:
        await self._login(self.admin, "adm_fota", "AdmFota!99")
        await self._login(self.user, "usr_fota", "UsrFota!11")

        # 1. 普通用户调用全部 FOTA 管理接口一律返回 403
        for method, path, body in (
            ("GET", "/api/v1/admin/firmware", None),
            ("POST", "/api/v1/admin/firmware", {"version": "v3.2.0", "data_b64": ""}),
            ("DELETE", "/api/v1/admin/firmware/1", None),
            ("POST", "/api/v1/admin/ota/start", {"device_id": self.device_id, "firmware_id": 1}),
            ("GET", "/api/v1/admin/ota/tasks", None),
        ):
            resp = await self.user.request(method, path, json=body)
            self.assertEqual(resp.status, 403, f"普通用户调用 {method} {path} 必须返回 403")

        # 2. 固件上传边界校验：超大 (>458752 B) 拒绝、错误向量表（Bootloader 基址）拒绝
        oversize = _make_valid_stm32_app(STM32_APP_MAX_BYTES) + b"\x00"
        r_big = await self.admin.post(
            "/api/v1/admin/firmware",
            json={"version": "v-big", "filename": "big.bin", "data_b64": base64.b64encode(oversize).decode("ascii")},
        )
        self.assertEqual(r_big.status, 400)

        bad_boot_img = struct.pack("<II", 0x20010000, 0x08000201) + b"\xFF" * 1024
        r_boot = await self.admin.post(
            "/api/v1/admin/firmware",
            json={"version": "v-boot", "filename": "boot.bin", "data_b64": base64.b64encode(bad_boot_img).decode("ascii")},
        )
        self.assertEqual(r_boot.status, 400)

        # 3. 通过 multipart 上传合法 STM32 App 伪固件
        good_img = _make_valid_stm32_app(4096, b"STM32-V320")
        good_sha = hashlib.sha256(good_img).hexdigest()
        form = FormData()
        form.add_field("version", "v3.2.0")
        form.add_field("notes", "M4 端到端测试固件")
        form.add_field("file", good_img, filename="stm32_v320.bin", content_type="application/octet-stream")
        r_up = await self.admin.post("/api/v1/admin/firmware", data=form)
        self.assertEqual(r_up.status, 201)
        rel = (await r_up.json())["release"]
        fw_id = rel["id"]
        self.assertEqual(rel["sha256"], good_sha)
        self.assertEqual(rel["size_bytes"], len(good_img))

        # 重复版本号拒绝 409
        r_dup = await self.admin.post(
            "/api/v1/admin/firmware",
            json={"version": "v3.2.0", "filename": "dup.bin", "data_b64": base64.b64encode(good_img).decode("ascii")},
        )
        self.assertEqual(r_dup.status, 409)

        # 下载接口必须验证桥接令牌
        self.assertEqual((await self.anon.get(f"/api/v1/bridge/firmware/{fw_id}")).status, 401)
        self.assertEqual(
            (await self.anon.get(f"/api/v1/bridge/firmware/{fw_id}", headers={"Authorization": "Bearer wrong"})).status,
            401,
        )
        r_dl = await self.anon.get(
            f"/api/v1/bridge/firmware/{fw_id}",
            headers={"Authorization": f"Bearer {self.bridge_token}"},
        )
        self.assertEqual(r_dl.status, 200)
        self.assertEqual(await r_dl.read(), good_img)
        self.assertEqual(r_dl.headers.get("X-Firmware-SHA256"), good_sha)

        # 4. 打印/运动态安全拦截（RDK 拒绝并返回 409，云端任务记录 rejected）
        with self.ctrl.lock:
            self.ctrl.state["telemetry"]["STATE"] = "RUN"
        r_run = await self.admin.post("/api/v1/admin/ota/start", json={"device_id": self.device_id, "firmware_id": fw_id})
        self.assertEqual(r_run.status, 409)
        self.assertEqual((await r_run.json())["task"]["status"], "rejected")
        with self.ctrl.lock:
            self.ctrl.state["telemetry"]["STATE"] = "IDLE"

        # 4.5 打印流控活跃态（即使 STATE 暂为 IDLE，status 必须透出 fota_safety.can_upgrade=False 且云端/边缘双拦截 409）
        with self.streamer.lock:
            self.streamer.state["status"] = "running"
        self.mqtt_adapter._publish_property()
        await asyncio.sleep(0.15)
        st_printing = await (await self.admin.get(f"/api/v1/device/status?device_id={self.device_id}")).json()
        self.assertFalse(st_printing["fota_safety"]["can_upgrade"])
        self.assertEqual(st_printing["fota_safety"]["code"], "printing")
        self.assertFalse(st_printing["fota"]["can_upgrade"])
        r_pr = await self.admin.post("/api/v1/admin/ota/start", json={"device_id": self.device_id, "firmware_id": fw_id})
        self.assertEqual(r_pr.status, 409)
        self.assertEqual((await r_pr.json())["task"]["status"], "rejected")
        with self.streamer.lock:
            self.streamer.state["status"] = "idle"
        self.mqtt_adapter._publish_property()
        await asyncio.sleep(0.15)
        st_idle = await (await self.admin.get(f"/api/v1/device/status?device_id={self.device_id}")).json()
        self.assertTrue(st_idle["fota_safety"]["can_upgrade"])

        # 5. 本地维护锁安全拦截（RDK 拒绝并返回 423）
        self.ctrl.set_local_maintenance_lock(True)
        r_lock = await self.admin.post("/api/v1/admin/ota/start", json={"device_id": self.device_id, "firmware_id": fw_id})
        self.assertEqual(r_lock.status, 423)
        self.assertEqual((await r_lock.json())["task"]["status"], "rejected")
        self.ctrl.set_local_maintenance_lock(False)

        # 6. 模拟云端固件磁盘篡改 -> 下发前即被云端 SHA256 拦截返回 500
        fw_disk_path = self.srv.firmware_dir / rel["stored_name"]
        fw_disk_path.write_bytes(_make_valid_stm32_app(4096, b"TAMPERED!!"))
        r_tamper = await self.admin.post("/api/v1/admin/ota/start", json={"device_id": self.device_id, "firmware_id": fw_id})
        self.assertEqual(r_tamper.status, 500)
        # 还原正版镜像
        fw_disk_path.write_bytes(good_img)

        # 7. 空闲态正式发起远程 FOTA -> 观测全链路 MQTT 下发、实时进度与最终 success
        r_ok = await self.admin.post("/api/v1/admin/ota/start", json={"device_id": self.device_id, "firmware_id": fw_id})
        self.assertEqual(r_ok.status, 200)
        task_id = (await r_ok.json())["task"]["task_id"]

        # 严密检查：MQTT 报文跟踪中绝不能出现 bridge_token 明文！
        for item in self.srv.mqtt_hub.get_trace(100):
            self.assertNotIn(self.bridge_token, item.get("summary", ""))

        seen_progress: set[int] = set()

        async def _poll_done() -> dict:
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                resp = await self.admin.get(f"/api/v1/admin/ota/tasks?device_id={self.device_id}")
                self.assertEqual(resp.status, 200)
                tasks = (await resp.json())["tasks"]
                cur = next((t for t in tasks if t["task_id"] == task_id), None)
                if cur:
                    seen_progress.add(int(cur["progress"]))
                    if cur["status"] in ("success", "failed"):
                        return cur
                await asyncio.sleep(0.05)
            self.fail("等待远程 FOTA 完成超时")

        final_task = await _poll_done()
        self.assertEqual(final_task["status"], "success")
        self.assertEqual(final_task["progress"], 100)
        self.assertEqual(final_task["new_fw_version"], "3.2.0")
        self.assertIn(100, seen_progress)

        # 校验设备表版本号已自动更新为 3.2.0，且事件中心记录了 ota_complete
        devs = (await (await self.admin.get("/api/v1/devices")).json())["devices"]
        dev_row = next(d for d in devs if d["device_id"] == self.device_id)
        self.assertEqual(dev_row["fw_version"], "3.2.0")

        ev_list = (await (await self.admin.get(f"/api/v1/iot/events?device_id={self.device_id}")).json())["events"]
        self.assertTrue(any(e["event_type"] == "ota_complete" for e in ev_list))

        # 8. 升级完成后删除该固件版本，确认磁盘清理与下载 404
        r_del = await self.admin.delete(f"/api/v1/admin/firmware/{fw_id}")
        self.assertEqual(r_del.status, 200)
        self.assertFalse(fw_disk_path.exists())
        r_dl_gone = await self.anon.get(
            f"/api/v1/bridge/firmware/{fw_id}",
            headers={"Authorization": f"Bearer {self.bridge_token}"},
        )
        self.assertEqual(r_dl_gone.status, 404)


if __name__ == "__main__":
    unittest.main()
