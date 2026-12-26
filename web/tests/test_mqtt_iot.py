"""MT-Laser 阶段 M1：标准 MQTT 物模型、设备影子、LWT 断线感知与多设备集群端到端单测。

内置轻量级纯 Python asyncio MQTT 3.1.1 测试 Broker（支持 Will/LWT、Retain、QoS 0/1、通配符路由），
无需外部 mosquitto 进程即可在 Windows / Linux 宿主机稳定跑通全链路闭环测试。
"""
from __future__ import annotations

import asyncio
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from aiohttp.test_utils import TestClient, TestServer

REPO_ROOT = Path(__file__).resolve().parents[2]
RDK_ROOT = REPO_ROOT / "rdk_x5"
WEB_SERVER_DIR = REPO_ROOT / "web" / "server"
for p in (str(RDK_ROOT), str(WEB_SERVER_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mt_laser_device.calibration import CalibrationManager  # noqa: E402
from mt_laser_device.cloud_relay import load_cloud_relay_config, save_cloud_relay_config  # noqa: E402
from mt_laser_device.job_queue import JobQueueManager  # noqa: E402
from mt_laser_device.lan_api import DeviceHubService, PairingStore  # noqa: E402
from mt_laser_device.mqtt_bridge import MqttRelayAdapter, parse_mqtt_url  # noqa: E402
from mt_laser_device.preview import PreviewCamera, PreviewController  # noqa: E402
from mt_laser_device.print_streamer import PrintStreamer  # noqa: E402
from app import CloudWebServer  # noqa: E402


# ==================== 内置 MQTT 3.1.1 测试 Broker ====================


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        if n > 0:
            b |= 0x80
        out.append(b)
        if n == 0:
            break
    return bytes(out)


async def _read_varint(reader: asyncio.StreamReader) -> int:
    mult = 1
    val = 0
    for _ in range(4):
        b = (await reader.readexactly(1))[0]
        val += (b & 0x7F) * mult
        if (b & 0x80) == 0:
            return val
        mult *= 128
    raise ValueError("Invalid MQTT Remaining Length")


def _read_utf8(buf: bytes, pos: int) -> tuple[str, int]:
    ln = struct.unpack_from("!H", buf, pos)[0]
    pos += 2
    s = buf[pos : pos + ln].decode("utf-8")
    return s, pos + ln


def _read_bytes(buf: bytes, pos: int) -> tuple[bytes, int]:
    ln = struct.unpack_from("!H", buf, pos)[0]
    pos += 2
    return buf[pos : pos + ln], pos + ln


def _topic_matches(sub_filter: str, topic: str) -> bool:
    f_parts = sub_filter.split("/")
    t_parts = topic.split("/")
    for i, fp in enumerate(f_parts):
        if fp == "#":
            return True
        if i >= len(t_parts):
            return False
        if fp != "+" and fp != t_parts[i]:
            return False
    return len(f_parts) == len(t_parts)


def _build_publish_packet(topic: str, payload: bytes, *, qos: int = 0, retain: bool = False, packet_id: int = 1) -> bytes:
    t_bytes = topic.encode("utf-8")
    var_hdr = struct.pack("!H", len(t_bytes)) + t_bytes
    if qos > 0:
        var_hdr += struct.pack("!H", packet_id & 0xFFFF)
    body = var_hdr + payload
    hdr_byte = 0x30 | ((qos & 0x03) << 1) | (0x01 if retain else 0x00)
    return bytes([hdr_byte]) + _encode_varint(len(body)) + body


class MiniMqttBroker:
    """轻量纯 Python MQTT 3.1.1 测试 Broker（支持 LWT 遗嘱、Retain、QoS 0/1 与通配符路由）。"""

    def __init__(self) -> None:
        self._server: asyncio.AbstractServer | None = None
        self.port: int = 0
        self._clients: dict[asyncio.StreamWriter, dict[str, Any]] = {}
        self._retained: dict[str, bytes] = {}
        self._next_pid = 1

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sockets = self._server.sockets or []
        self.port = int(sockets[0].getsockname()[1])
        return self.port

    async def stop(self) -> None:
        for writer in list(self._clients.keys()):
            try:
                writer.close()
            except Exception:
                pass
        self._clients.clear()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def _alloc_pid(self) -> int:
        self._next_pid = (self._next_pid % 65000) + 1
        return self._next_pid

    async def _send_publish(self, writer: asyncio.StreamWriter, topic: str, payload: bytes, qos: int, retain: bool) -> None:
        pkt = _build_publish_packet(topic, payload, qos=qos, retain=retain, packet_id=self._alloc_pid())
        try:
            writer.write(pkt)
            await writer.drain()
        except Exception:
            pass

    async def _route_publish(self, topic: str, payload: bytes, *, qos: int = 0, retain: bool = False) -> None:
        if retain:
            if payload:
                self._retained[topic] = payload
            else:
                self._retained.pop(topic, None)
        for writer, cinfo in list(self._clients.items()):
            matched_qos = None
            for filt, sub_qos in cinfo["subs"]:
                if _topic_matches(filt, topic):
                    matched_qos = min(qos, sub_qos)
                    break
            if matched_qos is not None:
                await self._send_publish(writer, topic, payload, matched_qos, False)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        cinfo: dict[str, Any] = {
            "client_id": "",
            "subs": [],
            "will": None,
            "clean_disconnect": False,
        }
        self._clients[writer] = cinfo
        try:
            while True:
                hdr_raw = await reader.readexactly(1)
                hdr = hdr_raw[0]
                ptype = (hdr >> 4) & 0x0F
                flags = hdr & 0x0F
                rem_len = await _read_varint(reader)
                body = await reader.readexactly(rem_len) if rem_len > 0 else b""

                if ptype == 1:  # CONNECT
                    _proto, pos = _read_utf8(body, 0)
                    _level = body[pos]
                    conn_flags = body[pos + 1]
                    pos += 4  # level(1) + flags(1) + keepalive(2)
                    client_id, pos = _read_utf8(body, pos)
                    cinfo["client_id"] = client_id
                    if conn_flags & 0x04:  # Will Flag
                        will_topic, pos = _read_utf8(body, pos)
                        will_payload, pos = _read_bytes(body, pos)
                        will_qos = (conn_flags >> 3) & 0x03
                        will_retain = bool(conn_flags & 0x20)
                        cinfo["will"] = (will_topic, will_payload, will_qos, will_retain)
                    writer.write(b"\x20\x02\x00\x00")  # CONNACK accepted
                    await writer.drain()

                elif ptype == 3:  # PUBLISH
                    qos = (flags >> 1) & 0x03
                    retain = bool(flags & 0x01)
                    topic, pos = _read_utf8(body, 0)
                    pid = 0
                    if qos > 0:
                        pid = struct.unpack_from("!H", body, pos)[0]
                        pos += 2
                    payload = body[pos:]
                    if qos == 1:
                        writer.write(struct.pack("!BBH", 0x40, 0x02, pid))  # PUBACK
                        await writer.drain()
                    await self._route_publish(topic, payload, qos=qos, retain=retain)

                elif ptype == 4:  # PUBACK
                    pass

                elif ptype == 8:  # SUBSCRIBE
                    pid = struct.unpack_from("!H", body, 0)[0]
                    pos = 2
                    granted = bytearray()
                    new_subs = []
                    while pos < len(body):
                        filt, pos = _read_utf8(body, pos)
                        req_qos = body[pos] & 0x03
                        pos += 1
                        cinfo["subs"] = [(f, q) for (f, q) in cinfo["subs"] if f != filt]
                        cinfo["subs"].append((filt, min(req_qos, 1)))
                        new_subs.append((filt, min(req_qos, 1)))
                        granted.append(min(req_qos, 1))
                    suback_body = struct.pack("!H", pid) + bytes(granted)
                    writer.write(bytes([0x90]) + _encode_varint(len(suback_body)) + suback_body)
                    await writer.drain()
                    # 立即向订阅者投递所有匹配的保留消息（Retained）
                    for filt, sub_qos in new_subs:
                        for r_topic, r_payload in list(self._retained.items()):
                            if _topic_matches(filt, r_topic):
                                await self._send_publish(writer, r_topic, r_payload, sub_qos, True)

                elif ptype == 12:  # PINGREQ
                    writer.write(b"\xD0\x00")
                    await writer.drain()

                elif ptype == 14:  # DISCONNECT
                    cinfo["clean_disconnect"] = True
                    break
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self._clients.pop(writer, None)
            try:
                writer.close()
            except Exception:
                pass
            # 客户端异常断开时自动触发 LWT 遗嘱发布
            if not cinfo["clean_disconnect"] and cinfo["will"] is not None:
                wt, wp, wq, wr = cinfo["will"]
                await self._route_publish(wt, wp, qos=wq, retain=wr)


# ==================== 单元测试用例 ====================


class TestMqttHelpers(unittest.TestCase):
    def test_parse_mqtt_url_and_config_roundtrip(self) -> None:
        wss = parse_mqtt_url("wss://mitangest.work/mqtt")
        self.assertEqual(wss["transport"], "websockets")
        self.assertTrue(wss["use_tls"])
        self.assertEqual(wss["host"], "mitangest.work")
        self.assertEqual(wss["port"], 443)
        self.assertEqual(wss["ws_path"], "/mqtt")

        tcp = parse_mqtt_url("mqtt://127.0.0.1:1883")
        self.assertEqual(tcp["transport"], "tcp")
        self.assertFalse(tcp["use_tls"])
        self.assertEqual(tcp["port"], 1883)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cloud_relay.json"
            save_cloud_relay_config(
                {
                    "enabled": True,
                    "server_url": "https://mitangest.work",
                    "bridge_token": "tok_xyz",
                    "mqtt": {
                        "enabled": True,
                        "url": "wss://mitangest.work/mqtt",
                        "username": "mt-laser-01",
                        "password": "secret",
                        "device_id": "mt-laser-01",
                        "keepalive_s": 10,
                        "property_interval_s": 0.5,
                    },
                },
                p,
            )
            loaded = load_cloud_relay_config(p)
            self.assertTrue(loaded["mqtt"]["enabled"])
            self.assertEqual(loaded["mqtt"]["url"], "wss://mitangest.work/mqtt")
            self.assertEqual(loaded["mqtt"]["device_id"], "mt-laser-01")


class TestMqttIoTPlatform(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

        # 1. 启动内置 MQTT 3.1.1 测试 Broker
        self.broker = MiniMqttBroker()
        self.broker_port = await self.broker.start()

        # 2. 启动云端 Web 服务端并启用 MqttIoTHub
        self.cloud = CloudWebServer(
            web_root=REPO_ROOT / "web",
            db_path=self.tmp / "cloud.db",
            uploads_dir=self.tmp / "uploads",
            mqtt_enabled=True,
            mqtt_host="127.0.0.1",
            mqtt_port=self.broker_port,
        )
        self.cloud.db.upsert_user("adm", "Adm!1234", "admin", "管理员")
        self.cloud.db.upsert_user("usr", "Usr!1234", "user", "普通用户")
        self.server = TestServer(self.cloud.build_app())
        await self.server.start_server()
        self.admin = TestClient(self.server)
        self.user = TestClient(self.server)
        await self.admin.start_server()
        await self.user.start_server()

        # 3. 构建 2 台独立仿真 RDK 设备并接入同一 MQTT Broker
        self.dev1 = self._create_sim_device("mt-laser-01", [[10.0, 10.0], [200.0, 10.0], [200.0, 140.0], [10.0, 140.0]])
        self.dev2 = self._create_sim_device("mt-laser-02", [[20.0, 20.0], [250.0, 20.0], [250.0, 160.0], [20.0, 160.0]])

        await self._wait_until(
            lambda: bool(self.cloud.mqtt_hub and self.cloud.mqtt_hub.connected),
            "云端 MqttIoTHub 连接 Broker 超时",
        )
        self.dev1["mqtt"].start()
        self.dev2["mqtt"].start()

    def _create_sim_device(self, device_id: str, polygon: list[list[float]]) -> dict[str, Any]:
        droot = self.tmp / device_id
        droot.mkdir(parents=True, exist_ok=True)
        ctrl = PreviewController()
        cam = PreviewCamera()
        cal = CalibrationManager(path=droot / "cal.json")
        cal.commit_region(polygon, kind="rect", inset_mm=0.0)
        strm = PrintStreamer(ctrl, calibration=cal, camera=cam)
        jq = JobQueueManager(strm, calibration=cal, controller=ctrl, root=droot / "jobs")
        hub = DeviceHubService(
            ctrl,
            cal,
            jq,
            camera=cam,
            pairing=PairingStore(path=droot / "lan_auth.json", device_id=device_id),
        )
        adapter = MqttRelayAdapter(
            hub,
            url=f"mqtt://127.0.0.1:{self.broker_port}",
            device_id=device_id,
            keepalive_s=10,
            property_interval_s=0.2,
            shadow_path=droot / "shadow.json",
        )
        hub.set_mqtt_relay(adapter)
        return {"id": device_id, "ctrl": ctrl, "hub": hub, "mqtt": adapter, "shadow_path": droot / "shadow.json"}

    async def asyncTearDown(self) -> None:
        for d in (self.dev1, self.dev2):
            try:
                d["mqtt"].stop()
            except Exception:
                pass
            try:
                d["ctrl"].close()
            except Exception:
                pass
        await self.admin.close()
        await self.user.close()
        await self.server.close()
        await self.broker.stop()
        self._tmp.cleanup()

    async def _wait_until(self, pred, err_msg: str, timeout_s: float = 4.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if pred():
                return
            await asyncio.sleep(0.05)
        self.fail(err_msg)

    async def test_multi_device_mqtt_lwt_shadow_rpc_and_rbac(self) -> None:
        # 等待 2 台设备都完成上线且已上报首帧属性
        await self._wait_until(
            lambda: (
                self.cloud.mqtt_hub is not None
                and self.cloud.mqtt_hub.is_device_online("mt-laser-01")
                and self.cloud.mqtt_hub.is_device_online("mt-laser-02")
                and self.cloud.mqtt_hub.get_device_status("mt-laser-01") is not None
                and self.cloud.mqtt_hub.get_device_status("mt-laser-02") is not None
            ),
            "等待 2 台仿真 RDK 设备通过 MQTT 上线超时",
        )

        # 登录管理员与普通用户
        self.assertEqual((await self.admin.post("/api/v1/auth/login", json={"username": "adm", "password": "Adm!1234"})).status, 200)
        self.assertEqual((await self.user.post("/api/v1/auth/login", json={"username": "usr", "password": "Usr!1234"})).status, 200)

        # 1. 多设备列表：两台机台同时在线且协议为 mqtt
        r = await self.user.get("/api/v1/devices")
        self.assertEqual(r.status, 200)
        dev_res = await r.json()
        dev_map = {d["device_id"]: d for d in dev_res["devices"]}
        self.assertIn("mt-laser-01", dev_map)
        self.assertIn("mt-laser-02", dev_map)
        self.assertTrue(dev_map["mt-laser-01"]["online"])
        self.assertTrue(dev_map["mt-laser-02"]["online"])
        self.assertEqual(dev_map["mt-laser-01"]["protocol"], "mqtt")
        self.assertEqual(dev_map["mt-laser-02"]["protocol"], "mqtt")

        # 2. 多设备状态与安全围栏严格隔离
        st1 = await (await self.user.get("/api/v1/device/status?device_id=mt-laser-01")).json()
        st2 = await (await self.user.get("/api/v1/device/status?device_id=mt-laser-02")).json()
        self.assertEqual(st1["device_id"], "mt-laser-01")
        self.assertEqual(st2["device_id"], "mt-laser-02")
        self.assertEqual(st1["calibration"]["region"]["polygon"][1][0], 200.0)
        self.assertEqual(st2["calibration"]["region"]["polygon"][1][0], 250.0)

        # 3. 管理员通过 MQTT service/invoke 定向开启 mt-laser-02 风扇，确认 mt-laser-01 不受影响
        jog_r = await self.admin.post(
            "/api/v1/control/jog?device_id=mt-laser-02",
            json={"action": "fan", "enabled": True},
        )
        self.assertEqual(jog_r.status, 200)
        self.assertTrue((await jog_r.json()).get("ok"))
        await self._wait_until(
            lambda: (self.cloud.mqtt_hub.get_device_status("mt-laser-02") or {}).get("device", {}).get("telemetry", {}).get("FAN") == "1",
            "等待 mt-laser-02 风扇状态同步超时",
        )
        st1_after = await (await self.user.get("/api/v1/device/status?device_id=mt-laser-01")).json()
        st2_after = await (await self.user.get("/api/v1/device/status?device_id=mt-laser-02")).json()
        self.assertEqual(st1_after["device"]["telemetry"]["FAN"], "0")
        self.assertEqual(st2_after["device"]["telemetry"]["FAN"], "1")

        # 4. RBAC 权限隔离：普通用户禁止改写影子 desired 或拉取 MQTT 管理报文追踪
        self.assertEqual(
            (await self.user.put("/api/v1/devices/mt-laser-01/shadow/desired", json={"desired": {"sleep_minutes": 5}})).status,
            403,
        )
        self.assertEqual((await self.user.get("/api/v1/admin/mqtt/trace")).status, 403)
        self.assertEqual((await self.user.get("/api/v1/devices/mt-laser-01/shadow")).status, 200)

        # 5. LWT 断线秒级感知：对 mt-laser-02 执行非正常断连（不发 DISCONNECT 直接关 socket）
        t0 = time.monotonic()
        self.dev2["mqtt"].abort_unclean()
        await self._wait_until(
            lambda: not self.cloud.mqtt_hub.is_device_online("mt-laser-02"),
            "等待 Broker LWT 遗嘱将 mt-laser-02 置为离线超时",
            timeout_s=3.0,
        )
        lwt_latency = time.monotonic() - t0
        self.assertLess(lwt_latency, 3.0)
        # 核验 API 列表显示 mt-laser-02 离线，mt-laser-01 仍在线
        dev_after_lwt = {d["device_id"]: d for d in (await (await self.user.get("/api/v1/devices")).json())["devices"]}
        self.assertTrue(dev_after_lwt["mt-laser-01"]["online"])
        self.assertFalse(dev_after_lwt["mt-laser-02"]["online"])
        self.assertEqual(dev_after_lwt["mt-laser-02"]["protocol"], "offline")

        # 6. 设备影子（Shadow）离线期望下发 -> 重连后自动同步并令 delta 归零
        desired_patch = {"sleep_minutes": 15, "rules": {"temp_fan_on_c": 42.0}}
        put_sh = await self.admin.put(
            "/api/v1/devices/mt-laser-02/shadow/desired",
            json={"desired": desired_patch},
        )
        self.assertEqual(put_sh.status, 200)
        sh_offline = (await put_sh.json())["shadow"]
        self.assertEqual(sh_offline["desired"]["sleep_minutes"], 15)
        self.assertIn("sleep_minutes", sh_offline["delta"])

        # 重新创建并上线 mt-laser-02，验证其自动接收 Retained 期望影子并回写 reported
        reconnected = MqttRelayAdapter(
            self.dev2["hub"],
            url=f"mqtt://127.0.0.1:{self.broker_port}",
            device_id="mt-laser-02",
            keepalive_s=10,
            property_interval_s=0.2,
            shadow_path=self.dev2["shadow_path"],
        )
        self.dev2["mqtt"] = reconnected
        self.dev2["hub"].set_mqtt_relay(reconnected)
        reconnected.start()

        await self._wait_until(
            lambda: (
                self.cloud.mqtt_hub.is_device_online("mt-laser-02")
                and self.cloud.db.get_device_shadow("mt-laser-02").get("delta") == {}
            ),
            "等待 mt-laser-02 重连后同步期望影子并使 delta 归零超时",
            timeout_s=4.0,
        )
        sh_synced = (await (await self.user.get("/api/v1/devices/mt-laser-02/shadow")).json())["shadow"]
        self.assertEqual(sh_synced["delta"], {})
        self.assertEqual(sh_synced["reported"]["sleep_minutes"], 15)
        self.assertEqual(sh_synced["reported"]["rules"]["temp_fan_on_c"], 42.0)
        self.assertEqual(reconnected.get_shadow_config()["sleep_minutes"], 15)

        # 7. 管理员可查询最近 MQTT 报文轨迹，覆盖标准物模型/影子/LWT/RPC Topic
        tr_resp = await self.admin.get("/api/v1/admin/mqtt/trace?limit=100")
        self.assertEqual(tr_resp.status, 200)
        tr_topics = {item["topic"] for item in (await tr_resp.json())["trace"]}
        self.assertTrue(any(t.endswith("/status/lwt") for t in tr_topics))
        self.assertTrue(any(t.endswith("/thing/property/post") for t in tr_topics))
        self.assertTrue(any(t.endswith("/shadow/desired") for t in tr_topics))
        self.assertTrue(any(t.endswith("/shadow/reported") for t in tr_topics))
        self.assertTrue(any(t.endswith("/service/invoke") for t in tr_topics))
        self.assertTrue(any(t.endswith("/service/reply") for t in tr_topics))

    async def test_lwt_session_id_and_grace_suppress_reconnect_flap(self) -> None:
        """回归验证：旧会话迟到 LWT 与短宽限期内瞬时重连均不会触发误报离线，真离线仍可靠感知。"""
        hub = self.cloud.mqtt_hub
        assert hub is not None
        did = "mt-laser-flap"

        # 1. 新会话 s2 已上线，随后旧半开连接 s1 的迟到 LWT 到达 -> 直接忽略，保持在线
        hub._handle_lwt(did, {"online": True, "session_id": "s2", "lan_ip": "172.26.44.128", "reason": "connect"})
        self.assertTrue(hub.is_device_online(did))
        hub._handle_lwt(did, {"online": False, "session_id": "s1", "reason": "lwt_disconnect"})
        self.assertTrue(hub.is_device_online(did))

        # 2. 同一会话 s2 触发 lwt_disconnect，但 0.2s 后新会话 s3 立刻上线（< lwt_grace_s）-> 取消离线计时，不闪断
        hub._handle_lwt(did, {"online": False, "session_id": "s2", "reason": "lwt_disconnect"})
        await asyncio.sleep(0.2)
        hub._handle_lwt(did, {"online": True, "session_id": "s3", "lan_ip": "172.26.44.128", "reason": "connect"})
        await asyncio.sleep(1.0)
        self.assertTrue(hub.is_device_online(did))

        # 3. s3 真正断网（lwt_grace_s 后无重连）-> 可靠转离线
        hub._handle_lwt(did, {"online": False, "session_id": "s3", "reason": "lwt_disconnect"})
        await self._wait_until(lambda: not hub.is_device_online(did), "真断网 LWT 未按期落地离线", timeout_s=2.5)
        self.assertFalse(hub.is_device_online(did))


if __name__ == "__main__":
    unittest.main()
