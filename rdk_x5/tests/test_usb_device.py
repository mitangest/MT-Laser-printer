import importlib.util
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import protocol as p
from mt_laser_device.usb_link import UsbLink, BootLink, Rejected, Interrupted, LinkError, Device
from mt_laser_device.controller import DeviceController


def frame(body):
    data = ("3," + body).encode()
    return b"@" + data + f"*{p.crc16(data):04X}\r\n".encode()


class Clock:
    def __init__(self):
        self.now = 10.0

    def __call__(self):
        return self.now


class Port:
    def __init__(self, clock=None):
        self.data = bytearray()
        self.writes = []
        self.clock = clock or Clock()
        self.closed = False
        self.dtr = True
        self.drop = 0
        self.reject = False
        self.fragment = 13
        self.drv_ms = 16
        self.drv_pm = 2
        self.drv_oma = 1000
        self.pid_vals = (18000, 10, 18000)

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, count):
        self.clock.now += 0.001
        size = min(count, self.fragment)
        out = bytes(self.data[:size])
        del self.data[:size]
        return out

    def write(self, wire):
        self.writes.append(wire)
        decoded = p.decode_text(wire)
        seq, command = decoded[1], ",".join(decoded[2:])
        if self.drop:
            self.drop -= 1
            return len(wire)
        if self.reject:
            self.data += frame(f"NAK,{seq},CMD,3,BAD_ARG")
            return len(wire)
        extra = ""
        if command == "HELLO":
            extra = ",PROTO=3,WINDOW=1"
        elif command == "INFO":
            extra = ",HW=STM32F407VE,USB=1,FW=3.0.0,LIM=1,LASER=1,FAN=1,RGB=1,TEMP=1,Z_CUR=1,XY_OC=1,NVM=1,Z_PITCH=12.0,SKEW=1,MPID=1,MDRV=1,SHZ=1,RLAG=1"
        elif command == "Z_CFG" or command.startswith("Z_CFG="):
            extra = ",HRPM=45,HMA=347,HMS=15,HSLR=300,HTMO=20000,HBACK=2.0,PRPM=25,PMA=223,PMS=1,PMAX=180.0,PRET=3.0,XYMA=955,XYMS=63,PITCH=12.0,NVM=1,SKEW=0.0280,SHZ=14.0,RLAG=7.5,RBL=0.28"
        elif command == "MPID" or command.startswith("MPID="):
            if command.startswith("MPID="):
                kv = dict(tok.split("=", 1) for tok in command[5:].split(",") if "=" in tok)
                self.pid_vals = (
                    int(kv.get("KP", self.pid_vals[0])),
                    int(kv.get("KI", self.pid_vals[1])),
                    int(kv.get("KD", self.pid_vals[2])),
                )
            kp, ki, kd = self.pid_vals
            extra = f",M1MS={self.drv_ms},M2MS={self.drv_ms},M1V=1,M1KP={kp},M1KI={ki},M1KD={kd},M2V=1,M2KP={kp},M2KI={ki},M2KD={kd}"
        elif command == "MDRV" or command.startswith("MDRV="):
            if command.startswith("MDRV="):
                kv = dict(tok.split("=", 1) for tok in command[5:].split(",") if "=" in tok)
                if "MS" in kv:
                    self.drv_ms = int(kv["MS"])
                if "OMA" in kv:
                    self.drv_oma = int(kv["OMA"])
                if kv.get("MODE") == "OPEN":
                    self.drv_pm = 1
                elif kv.get("MODE") == "CLOSED":
                    self.drv_pm = 2
            extra = (
                f",M1CV=1,M1FW=125,M1HW=111,M1PM={self.drv_pm},M1MS={self.drv_ms},M1IP=1,M1OM={self.drv_oma},M1LM=2000,M1PW=8,"
                f"M2CV=1,M2FW=125,M2HW=111,M2PM={self.drv_pm},M2MS={self.drv_ms},M2IP=1,M2OM={self.drv_oma},M2LM=2000,M2PW=8"
            )
        op = command.split("=", 1)[0]
        self.data += frame(f"ACK,{seq},{op}{extra}")
        self.data += frame("TEL,X=10,Y=20,ZT=0,ZM=0.0,EN=1,ORG=1,XH=1,YH=1,XL=0,YL=0,STATE=IDLE,ZS=IDLE,ZH=0,ZC=345,ZP=NA,M1C=120,M2C=115,LASER=0,FAN=0,RGB=AUTO-1E9E6E-90-NONE,TEMP=24.6")
        return len(wire)

    def close(self):
        self.closed = True


class UsbTests(unittest.TestCase):
    def test_reference_codec_conformance(self):
        path = Path(__file__).parents[2] / "stm32/tools/usb_host.py"
        spec = importlib.util.spec_from_file_location("reference", path)
        ref = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ref)
        for seq, command in [(1, "HELLO"), (4294967295, "STEP=-1.25,5,60"), (8, "ESTOP")]:
            self.assertEqual(p.encode_command(seq, command), ref.encode_command(seq, command))
        for command in range(1, 8):
            self.assertEqual(p.encode_ota(command, 1024, bytes(range(255))), ref.encode_ota(command, 1024, bytes(range(255))))

    def test_retry_and_fragmented_telemetry(self):
        clock = Clock()
        port = Port(clock)
        port.drop = 1
        events = []
        link = UsbLink(port, events.append, clock)
        self.assertEqual(link.request("STEP=1,2", timeout=0.01)[0], "ACK")
        self.assertEqual(port.writes[0], port.writes[1])
        while port.in_waiting:
            link.poll()
        self.assertTrue(any(f[0] == "TEL" for f in events))

    def test_crc_overflow_and_timeout_discard(self):
        clock = Clock()
        port = Port(clock)
        port.fragment = 1024
        events = []
        link = UsbLink(port, events.append, clock)
        port.data += frame("ACK,1,PING")[:-5] + b"0000\n"
        link.poll()
        self.assertFalse(events)
        port.data += b"@3,TEL,X="
        link.poll()
        clock.now += 0.3
        port.data += b"1*0000\n" + frame("TEL,X=2")
        link.poll()
        self.assertEqual(events, [["TEL", "X=2"]])
        port.data += b"X" * 350 + frame("TEL,X=3")
        link.poll()
        self.assertEqual(len(events), 1)

    def test_rejection_and_unknown_result(self):
        port = Port()
        link = UsbLink(port, clock=port.clock)
        port.reject = True
        with self.assertRaises(Rejected):
            link.request("STEP=1,2")
        self.assertFalse(link.failed)
        port.reject = False
        port.drop = 10
        with self.assertRaises(LinkError):
            link.request("STEP=1,2", timeout=0.005, retries=0)
        with self.assertRaises(LinkError):
            link.request("PING")
        port.drop = 0
        self.assertEqual(link.request("ESTOP")[2], "ESTOP")

    def test_cancel_before_write(self):
        port = Port()
        with self.assertRaises(Interrupted):
            UsbLink(port).request("STEP=1,2", cancel=lambda: True)
        self.assertEqual(port.writes, [])

    def test_multiple_frames_not_lost_after_ack(self):
        port = Port()
        port.fragment = 1024
        events = []
        link = UsbLink(port, events.append)
        link.request("PING")
        self.assertEqual([f[0] for f in events], ["ACK", "TEL"])

    def test_write_timeout_recovers_without_false_estop(self):
        class SerialTimeoutException(OSError):
            pass

        # 场景 A：Linux pyserial 已写入内核但 select 抖动抛 Write timeout，紧接着收到同 seq ACK -> 零重发零故障直接恢复
        class DeliveredWriteTimeoutPort(Port):
            def __init__(self, clock):
                super().__init__(clock)
                self.raise_once = True

            def write(self, wire):
                super().write(wire)
                if self.raise_once:
                    self.raise_once = False
                    raise SerialTimeoutException("Write timeout")
                return len(wire)

        clock = Clock()
        port_a = DeliveredWriteTimeoutPort(clock)
        link_a = UsbLink(port_a, clock=clock)
        reply = link_a.request("PING", timeout=0.1, retries=2)
        self.assertEqual(reply[0], "ACK")
        self.assertEqual(reply[2], "PING")
        self.assertFalse(link_a.failed)
        self.assertEqual(len(port_a.writes), 1)

        # 场景 B：首包写超时未送达 -> 补前导 \n 清残帧并以相同 seq 幂等重发恢复，绝不误触发断连急停
        class DroppedWriteTimeoutPort(Port):
            def __init__(self, clock):
                super().__init__(clock)
                self.timeout_left = 1

            def write(self, wire):
                if self.timeout_left > 0:
                    self.timeout_left -= 1
                    self.writes.append(wire)
                    raise SerialTimeoutException("Write timeout")
                self.writes.append(wire)
                clean = wire.lstrip(b"\n")
                decoded = p.decode_text(clean)
                seq, command = decoded[1], ",".join(decoded[2:])
                op = command.split("=", 1)[0]
                self.data += frame(f"ACK,{seq},{op}")
                return len(wire)

        port_b = DroppedWriteTimeoutPort(clock)
        link_b = UsbLink(port_b, clock=clock)
        reply_b = link_b.request("PING", timeout=0.05, retries=2)
        self.assertEqual(reply_b[0], "ACK")
        self.assertEqual(reply_b[2], "PING")
        self.assertFalse(link_b.failed)
        self.assertEqual(len(port_b.writes), 2)
        self.assertTrue(port_b.writes[1].startswith(b"\n@3,CMD,1,PING"))

        # 场景 C：持续写超时耗尽重试次数 -> 正确上抛 LinkError 并置 failed=True
        port_c = DroppedWriteTimeoutPort(clock)
        port_c.timeout_left = 10
        link_c = UsbLink(port_c, clock=clock)
        with self.assertRaises(LinkError):
            link_c.request("PING", timeout=0.01, retries=1)
        self.assertTrue(link_c.failed)

    def test_upgrade_crc_and_ack_offsets(self):
        image = struct.pack("<II", 0x2001FFC0, 0x08010101) + bytes(1016)
        class BootPort(Port):
            def write(self, wire):
                self.writes.append(wire)
                cmd, seq, body = p.OtaDecoder().feed(wire)[0]
                if cmd == 1:
                    extra = struct.pack("<IIIIHBBI", 0, p.APP_BASE, p.APP_MAX, 0, 512, 0, 0, 0)
                elif cmd == 2:
                    extra = struct.pack("<IHH", 65536, 512, 0)
                elif cmd == 3:
                    extra = struct.pack("<I", struct.unpack_from("<I", body)[0] + len(body) - 4)
                elif cmd == 4:
                    extra = struct.pack("<II", p.binascii.crc32(image), len(image))
                else:
                    extra = b""
                self.data += p.encode_ota(0x81, seq, bytes([cmd, 0]) + extra)
                return len(wire)
        port = BootPort()
        progress = []
        BootLink(port, clock=port.clock).flash(image, lambda n, m: progress.append(n))
        self.assertIn(96, progress)
        self.assertEqual(len(port.writes), 6)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.port = Port(self.clock)
        self.port.fragment = 1024
        self.controller = DeviceController(clock=self.clock)
        self.controller.link = UsbLink(self.port, self.controller._frame, self.clock)
        self.controller.connected_at = self.clock()
        self.controller._update(connection="ready",
                                info={"LIM": "1", "LASER": "1", "FAN": "1", "RGB": "1", "TEMP": "1",
                                      "Z_CUR": "1", "XY_OC": "1", "NVM": "1", "Z_PITCH": "12.0",
                                      "SKEW": "1", "MPID": "1", "MDRV": "1", "SHZ": "1", "RLAG": "1"},
                                telemetry={"ORG": "1", "XH": "1", "YH": "1", "XL": "0", "YL": "0",
                                           "STATE": "IDLE", "ZS": "IDLE", "ZM": "0.0", "ZH": "0",
                                           "ZC": "345", "ZP": "NA", "M1C": "120", "M2C": "115",
                                           "LASER": "0", "FAN": "0", "RGB": "AUTO-1E9E6E-90-NONE", "TEMP": "24.6"},
                                telemetry_at=self.clock())
        self.controller.pulse()

    def test_command_queue_does_not_accumulate(self):
        self.assertTrue(self.controller.step(1, 0, 60))
        self.assertFalse(self.controller.step(1, 0, 60))
        self.controller.stop_motion(True)
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "ESTOP")
        self.assertIsNone(self.controller.pending)
        self.assertTrue(self.controller.snapshot()["inhibited"])

    def test_ui_freeze_stops_hold_and_closes(self):
        self.controller.begin_hold("XY", "R", 60)
        self.clock.now += 0.6
        self.controller._cycle()
        self.assertTrue(self.port.closed)
        self.assertIsNone(self.controller.hold)
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "ESTOP")

    def test_idle_ui_hitch_does_not_false_estop_until_idle_lease(self):
        # 非长按状态下 1.0 s 界面抖动不应误触发急停，超过 IDLE_UI_LEASE(2.5s) 才急停断开
        self.clock.now += 1.0
        self.controller.state["telemetry_at"] = self.clock.now
        self.controller._cycle()
        self.assertFalse(self.port.closed)
        self.clock.now += 1.8
        self.controller._cycle()
        self.assertTrue(self.port.closed)
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "ESTOP")

    def test_hold_lease_expires_with_ui_still_alive(self):
        self.controller.begin_hold("Z", "U", 60)
        self.clock.now += 0.3
        self.controller.pulse()
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "STOP")
        self.assertIsNone(self.controller.hold)

    def test_remote_hold_supports_8_directions_custom_lease_and_diagonal_origin_guard(self):
        # 远程网页按住连移：支持斜向 UL/UR/DL/DR 且使用较长租约（0.9s）容忍公网 RTT
        self.controller.state["telemetry"].update({"X": "50.0", "Y": "50.0", "XH": "1", "YH": "1"})
        self.assertTrue(self.controller.begin_hold("XY", "DR", 45, lease_s=0.9))
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2:], ["HOLD=DR", "45"])
        # 经过 0.45s（超过本地 0.25s 但在远程 0.9s 内）续约不应被提前停机
        self.clock.now += 0.45
        self.controller.pulse()
        self.assertTrue(self.controller.renew_hold(lease_s=0.9))
        self.controller._cycle()
        self.assertEqual(self.controller.hold, "HOLD=DR,45")
        # 超过 0.9s 无续约仍强制安全停机
        self.clock.now += 0.95
        self.controller.pulse()
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "STOP")
        self.assertIsNone(self.controller.hold)
        # 在已校准原点 (0, 0) 处斜向 UL/UR/DL 越界必须被前置拦截，DR 向内正常放行
        self.controller.state["telemetry"].update({"X": "0.0", "Y": "0.0", "XH": "1", "YH": "1"})
        self.assertFalse(self.controller.begin_hold("XY", "UL", 45, lease_s=0.9))
        self.assertFalse(self.controller.begin_hold("XY", "UR", 45, lease_s=0.9))
        self.assertFalse(self.controller.begin_hold("XY", "DL", 45, lease_s=0.9))
        self.assertTrue(self.controller.begin_hold("XY", "DR", 45, lease_s=0.9))
        self.controller.release_hold()
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "HOLD=STOP")

    def test_goto_requires_origin_and_bounds(self):
        self.controller.state["telemetry"]["ORG"] = "0"
        self.assertFalse(self.controller.goto(5, 5, 60))
        self.controller.state["telemetry"]["ORG"] = "1"
        self.assertFalse(self.controller.goto(281, 5, 60))
        self.assertFalse(self.controller.goto(float("nan"), 5, 60))
        self.assertTrue(self.controller.goto(5, 5, 60))

    def test_stale_telemetry_closes_motion(self):
        self.controller.state["telemetry_at"] = 1
        self.controller.connected_at = 1
        self.assertFalse(self.controller.step(1, 0, 60))
        with self.assertRaises(LinkError):
            self.controller._cycle()

    def test_reconnect_discards_old_queue(self):
        self.controller.step(1, 0, 60)
        self.controller._disconnect("拔线")
        self.assertIsNone(self.controller.pending)
        self.assertTrue(self.controller.snapshot()["inhibited"])

    def test_upgrade_waits_for_same_serial_and_app_handshake(self):
        # Target identity is mandatory across boot/app PID transitions.
        image = struct.pack("<II", 0x2001FFC0, 0x08010101) + bytes(504)
        with self.assertRaises(LinkError):
            self.controller._flash(image)
        self.assertFalse(any("OTA_ENTER" in str(w) for w in self.port.writes))

    def test_full_upgrade_reenumerates_same_board(self):
        image = struct.pack("<II", 0x2001FFC0, 0x08010101) + bytes(504)
        class BootPort(Port):
            def write(self, wire):
                self.writes.append(wire)
                cmd, seq, body = p.OtaDecoder().feed(wire)[0]
                if cmd == 1:
                    extra = struct.pack("<IIIIHBBI", 0, p.APP_BASE, p.APP_MAX, 0, 512, 0, 0, 0)
                elif cmd == 2:
                    extra = struct.pack("<IHH", 65536, 512, 0)
                elif cmd == 3:
                    extra = struct.pack("<I", struct.unpack_from("<I", body)[0] + len(body) - 4)
                elif cmd == 4:
                    extra = struct.pack("<II", p.binascii.crc32(image), len(image))
                else:
                    extra = b""
                self.data += p.encode_ota(0x81, seq, bytes([cmd, 0]) + extra)
                return len(wire)
        boot = BootPort(self.clock)
        app = Port(self.clock)
        identities = []
        def find(pid, serial_number):
            identities.append((pid, serial_number))
            return Device("COM8" if pid == p.BOOT_PID else "COM9", serial_number, pid)
        self.controller.serial_number = "MCU-123"
        self.controller.finder = find
        self.controller.opener = lambda device: boot if device.pid == p.BOOT_PID else app
        self.controller._flash(image)
        self.assertEqual(identities, [(p.BOOT_PID, "MCU-123"), (p.APP_PID, "MCU-123")])
        self.assertTrue(boot.closed)
        self.assertTrue(self.port.closed)
        state = self.controller.snapshot()
        self.assertEqual(state["port"], "COM9")
        self.assertTrue(state["upgrade_done"])
        self.assertEqual(state["progress"], 100)

    def test_release_hold_uses_axis_stop_while_stop_motion_uses_global_stop(self):
        self.assertTrue(self.controller.begin_hold("Z", "D", 60))
        self.controller.release_hold()
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "Z_HOLD=STOP")

        self.assertTrue(self.controller.begin_hold("XY", "R", 60))
        self.controller.release_hold()
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "HOLD=STOP")

        self.controller.stop_motion()
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "STOP")

    def test_upgrade_survives_dtr_eio_ota_disconnect_and_udev_retry(self):
        # 复现实机 OTA 升级失败链路：OTA_ENTER 后 USB 立即断连、dtr=False 抛 EIO、
        # Bootloader 延迟枚举且 /dev/ttyACM0 首次 open 触发 udev 权限/握手短暂错误 -> 应一次点击成功升级
        image = struct.pack("<II", 0x2001FFC0, 0x08010101) + bytes(504)

        class DisconnectOnOtaPort(Port):
            @property
            def dtr(self):
                return self._dtr

            @dtr.setter
            def dtr(self, value):
                self._dtr = value
                if value is False:
                    raise OSError(5, "Input/output error")

            def write(self, wire):
                self.writes.append(wire)
                decoded = p.decode_text(wire)
                if decoded[2] == "OTA_ENTER":
                    # 模拟 STM32 收到 OTA_ENTER 后立即软断开 USB，主机读取 ACK 前即断开
                    raise OSError(5, "device disconnected")
                return super().write(wire)

        class BootPort(Port):
            def __init__(self, clock):
                super().__init__(clock)
                self.hello_flaky = 1

            def write(self, wire):
                self.writes.append(wire)
                cmd, seq, body = p.OtaDecoder().feed(wire)[0]
                if cmd == 1 and self.hello_flaky > 0:
                    self.hello_flaky -= 1
                    raise OSError(5, "cdc not ready yet")
                if cmd == 1:
                    extra = struct.pack("<IIIIHBBI", 0, p.APP_BASE, p.APP_MAX, 0, 512, 0, 0, 0)
                elif cmd == 2:
                    extra = struct.pack("<IHH", 65536, 512, 0)
                elif cmd == 3:
                    extra = struct.pack("<I", struct.unpack_from("<I", body)[0] + len(body) - 4)
                elif cmd == 4:
                    extra = struct.pack("<II", p.binascii.crc32(image), len(image))
                else:
                    extra = b""
                self.data += p.encode_ota(0x81, seq, bytes([cmd, 0]) + extra)
                return len(wire)

        old_port = DisconnectOnOtaPort(self.clock)
        old_port._dtr = True
        self.controller.link = UsbLink(old_port, self.controller._frame, self.clock)
        self.controller.serial_number = "MCU-123"
        boot = BootPort(self.clock)
        app = Port(self.clock)
        find_counts = {p.BOOT_PID: 0, p.APP_PID: 0}
        open_counts = {p.BOOT_PID: 0, p.APP_PID: 0}

        def find(pid, serial_number):
            self.controller.pulse()
            find_counts[pid] += 1
            if pid == p.BOOT_PID and find_counts[pid] <= 2:
                raise FileNotFoundError("still rebooting to bootloader")
            if pid == p.APP_PID and find_counts[pid] <= 2:
                raise FileNotFoundError("still booting app")
            return Device("/dev/ttyACM0", serial_number, pid)

        def open_dev(device):
            self.controller.pulse()
            open_counts[device.pid] += 1
            if device.pid == p.BOOT_PID and open_counts[device.pid] <= 2:
                raise PermissionError("udev chmod pending")
            if device.pid == p.APP_PID and open_counts[device.pid] == 1:
                raise PermissionError("udev chmod pending")
            return boot if device.pid == p.BOOT_PID else app

        self.controller.finder = find
        self.controller.opener = open_dev
        self.controller._flash(image)
        self.assertTrue(old_port.closed)
        self.assertTrue(boot.closed)
        state = self.controller.snapshot()
        self.assertEqual(state["connection"], "ready")
        self.assertTrue(state["upgrade_done"])
        self.assertEqual(state["progress"], 100)
        self.assertGreaterEqual(open_counts[p.BOOT_PID], 4)
        self.assertEqual(open_counts[p.APP_PID], 2)

    def test_upgrade_rejected_ota_enter_aborts_without_waiting_boot(self):
        image = struct.pack("<II", 0x2001FFC0, 0x08010101) + bytes(504)
        self.port.reject = True
        self.controller.serial_number = "MCU-123"
        found = []
        self.controller.finder = lambda **kw: found.append(kw)
        with self.assertRaises(Rejected):
            self.controller._flash(image)
        self.assertEqual(found, [])

    def test_release_cancels_inflight_hold(self):
        self.assertTrue(self.controller.begin_hold("XY", "R", 60))
        epoch = self.controller.epoch
        self.controller.release_hold()
        self.assertTrue(self.controller._cancelled(epoch))
        self.assertIsNone(self.controller.hold)

    def test_stop_between_dequeue_and_write_prevents_old_command(self):
        self.controller.stop_motion()
        # Simulate _request starting after the stop changed epoch but before
        # the worker consumed the urgent stop. The old motion must not be sent.
        with self.assertRaises(Interrupted):
            self.controller._request("STEP=1,0,60")
        self.assertEqual(self.port.writes, [])

    def test_moving_state_rejects_new_motion(self):
        self.controller.state["telemetry"]["STATE"] = "GOTO"
        self.assertFalse(self.controller.step(1, 0, 60))
        self.assertFalse(self.controller.begin_hold("Z", "U", 60))

    def test_fan_and_laser_commands_and_safety(self):
        self.assertTrue(self.controller.set_fan(True))
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "FAN=1")
        self.assertTrue(self.controller.set_laser(250))
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "LASER=250")
        self.assertFalse(self.controller.set_laser(1001))
        self.assertFalse(self.controller.set_laser(-1))
        self.assertFalse(self.controller.set_laser(True))
        # 非空闲禁止调高激光，但关光 (0) 与开关风扇允许
        self.controller.state["telemetry"]["STATE"] = "GOTO"
        self.assertFalse(self.controller.set_laser(300))
        self.assertTrue(self.controller.set_laser(0))
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "LASER=0")
        self.assertTrue(self.controller.set_fan(False))
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "FAN=0")
        # 休眠自动关闭开启中的激光
        self.controller.state["telemetry"]["STATE"] = "IDLE"
        self.controller.state["telemetry"]["LASER"] = "400"
        self.assertTrue(self.controller.enter_sleep())
        self.controller._cycle()
        self.assertEqual(p.decode_text(self.port.writes[-1])[2], "LASER=0")
        self.controller.wake()
        self.controller.unlock_controls()
        # 回归测试：打印运行中 / 打印会话期间严禁触发休眠（不置 inhibited、不递增 epoch、不关光）
        epoch_before = self.controller.epoch
        self.controller.state["telemetry"]["PR"] = "RUN"
        self.controller.state["telemetry"]["LASER"] = "500"
        self.assertFalse(self.controller.enter_sleep(rgb_off=True))
        self.assertFalse(self.controller.snapshot()["sleeping"])
        self.assertFalse(self.controller.snapshot()["inhibited"])
        self.assertEqual(self.controller.epoch, epoch_before)
        # 跨阶段 job_session 期间即使 PR 暂时为 IDLE（如前置回零/冷却）同样拦截休眠
        self.controller.state["telemetry"]["PR"] = "IDLE"
        self.controller._job_session_active = True
        self.assertFalse(self.controller.enter_sleep(rgb_off=True))
        self.assertFalse(self.controller.snapshot()["sleeping"])
        self.assertFalse(self.controller.snapshot()["inhibited"])
        self.controller._job_session_active = False
        self.controller.state["telemetry"]["LASER"] = "0"
        # 旧固件未声明能力时明确拒绝
        self.controller._update(info={"HW": "STM32F407VE", "USB": "1"})
        self.assertFalse(self.controller.set_fan(True))
        self.assertFalse(self.controller.set_laser(100))
        self.assertFalse(self.controller.set_rgb("OFF"))

    def test_rgb_commands_estop_resume_and_sleep(self):
        last_cmd = lambda: ",".join(p.decode_text(self.port.writes[-1])[2:])
        self.assertTrue(self.controller.set_rgb("SOLID", 255, 200, 120, 180))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "RGB=SOLID,255,200,120,180")
        self.assertTrue(self.controller.set_rgb("BREATH", 30, 158, 110, 120))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "RGB=BREATH,30,158,110,120")
        self.assertTrue(self.controller.set_rgb("AUTO", brightness=90))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "RGB=AUTO,90")
        self.assertFalse(self.controller.set_rgb("SOLID", 256, 0, 0, 100))
        self.assertFalse(self.controller.set_rgb("BAD"))
        # 急停全红锁止后解除操作锁应自动发送 RGB=RESUME
        self.controller.state["inhibited"] = True
        self.controller.state["telemetry"]["RGB"] = "SOLID-FF0000-160-ESTOP"
        self.assertFalse(self.controller.set_rgb("SOLID", 10, 20, 30, 100))
        self.assertTrue(self.controller.unlock_controls())
        self.controller._cycle()
        self.assertEqual(last_cmd(), "RGB=RESUME")
        # 休眠开启自动熄灯时下发 RGB=OFF
        self.controller.state["telemetry"]["RGB"] = "AUTO-1E9E6E-90-NONE"
        self.assertTrue(self.controller.enter_sleep(rgb_off=True))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "RGB=OFF")

    def test_xy_homing_command_and_safety(self):
        last_cmd = lambda: ",".join(p.decode_text(self.port.writes[-1])[2:])
        self.assertTrue(self.controller.home_xy("XY"))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "HOME=XY")
        self.assertTrue(self.controller.home_xy("X"))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "HOME=X")
        self.assertFalse(self.controller.home_xy("Z"))
        self.controller.state["telemetry"]["STATE"] = "HOMING"
        self.assertFalse(self.controller.home_xy("XY"))
        self.assertFalse(self.controller.step(1, 0, 60))
        self.controller.state["telemetry"]["STATE"] = "IDLE"
        self.controller._update(info={"HW": "STM32F407VE", "LIM": "0"})
        self.assertFalse(self.controller.home_xy("XY"))

    def test_z_current_homing_and_config(self):
        last_cmd = lambda: ",".join(p.decode_text(self.port.writes[-1])[2:])
        self.assertFalse(hasattr(self.controller, "probe_z"))
        self.assertFalse(hasattr(self.controller, "probe_z_sync"))
        self.assertTrue(self.controller.home_all())
        self.controller._cycle()
        self.assertEqual(last_cmd(), "HOME=XYZ")
        self.assertTrue(self.controller.home_z())
        self.controller._cycle()
        self.assertEqual(last_cmd(), "Z_HOME")
        self.assertTrue(self.controller.query_z_config())
        self.controller._cycle()
        self.assertEqual(last_cmd(), "Z_CFG")
        snap = self.controller.snapshot()
        self.assertEqual(snap["z_config"]["HRPM"], 45)
        self.assertEqual(snap["z_config"]["HMA"], 347)
        self.assertEqual(snap["z_config"]["HMS"], 15)
        self.assertEqual(snap["z_config"]["XYMA"], 955)
        self.assertEqual(snap["z_config"]["XYMS"], 63)
        self.assertEqual(snap["z_config"]["NVM"], 1)
        self.assertAlmostEqual(snap["z_config"]["SKEW"], 0.0280, places=4)
        self.assertAlmostEqual(snap["z_config"]["SHZ"], 14.0, places=1)
        self.assertAlmostEqual(snap["z_config"]["RLAG"], 7.5, places=1)
        self.assertAlmostEqual(snap["z_config"]["RBL"], 0.28, places=2)
        self.assertTrue(self.controller.set_z_config(HRPM=50, HMA=687, HMS=199, XYMA=973, XYMS=17, SKEW=0.028, SHZ=14.5, RLAG=8.5, RBL=0.35))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "Z_CFG=HRPM=50,HMA=687,HMS=199,XYMA=973,XYMS=17,SKEW=0.0280,SHZ=14.5,RLAG=8.5,RBL=0.35")
        self.assertFalse(self.controller.set_z_config(SKEW=0.15))
        self.assertFalse(self.controller.set_z_config(SKEW=-0.12))
        self.assertFalse(self.controller.set_z_config(SHZ=4.9))
        self.assertFalse(self.controller.set_z_config(SHZ=30.5))
        self.assertFalse(self.controller.set_z_config(RLAG=-0.1))
        self.assertFalse(self.controller.set_z_config(RLAG=25.1))
        self.assertFalse(self.controller.set_z_config(RBL=-0.01))
        self.assertFalse(self.controller.set_z_config(RBL=3.01))
        # 验证双速相位/回差精确联立求解器（零基准、当前值叠加、负回差钳位与速差校验）
        from mt_laser_device.controller import calc_phase_lag_two_speed
        self.assertEqual(calc_phase_lag_two_speed(30, 0.64, 60, 1.00), (6.0, 0.28))
        self.assertEqual(calc_phase_lag_two_speed(30, 0.30, 60, 0.42, base_rlag_ms=4.0, base_rbl_mm=0.10), (6.0, 0.28))
        neg_lag, neg_bl = calc_phase_lag_two_speed(30, 0.28, 60, 0.62)
        self.assertEqual(neg_bl, 0.0)
        self.assertGreater(neg_lag, 4.5)
        with self.assertRaises(ValueError):
            calc_phase_lag_two_speed(40, 0.4, 42, 0.5)
        # 验证对角线换算公式与 MPID 读写（含 Kd=0 低微分测试）
        from mt_laser_device.controller import calc_skew_from_diagonals
        sk_sq, deg_sq = calc_skew_from_diagonals(138.22, 142.00)
        self.assertAlmostEqual(sk_sq, 0.0270, places=3)
        self.assertGreater(deg_sq, 1.4)
        self.assertTrue(self.controller.query_motor_pid())
        self.controller._cycle()
        self.assertEqual(last_cmd(), "MPID")
        self.assertEqual(self.controller.snapshot()["motor_pid"]["M1KP"], 18000)
        self.assertTrue(self.controller.set_motor_pid(10000, 5, 0, save=False, target="XY"))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "MPID=KP=10000,KI=5,KD=0,SAVE=0,M=XY")
        self.assertEqual(self.controller.snapshot()["motor_pid"]["M1KD"], 0)
        self.assertFalse(self.controller.set_motor_pid(500, 50, 45000))
        self.assertFalse(self.controller.set_z_config(HMA=49))
        self.assertFalse(self.controller.set_z_config(HMA=1001))
        self.assertFalse(self.controller.set_z_config(PMA=49))
        self.assertFalse(self.controller.set_z_config(PMA=1001))
        self.assertFalse(self.controller.set_z_config(XYMA=49))
        self.assertFalse(self.controller.set_z_config(XYMA=1001))
        self.assertFalse(self.controller.set_z_config(XYMS=0))
        self.assertFalse(self.controller.set_z_config(XYMS=201))
        self.assertFalse(self.controller.set_z_config(HMS=0))
        self.assertFalse(self.controller.set_z_config(PMS=201))
        self.assertFalse(self.controller.set_z_config(UNKNOWN=1))
        # 验证过流事件、Z 向上回零与 Z_GOTO 失败事件播报
        self.controller._frame(["EVT", "OVERCURRENT", "XY", "MA=1150", "M1=1150", "M2=1120"])
        self.assertIn("XY 过流防撞保护", self.controller.snapshot()["message"])
        self.controller._frame(["EVT", "Z_HOME_DONE", "Z=0.0", "MA=260", "N=2"])
        self.assertIn("2 次轻触确认", self.controller.snapshot()["message"])
        self.controller._frame(["EVT", "Z_GOTO_FAIL", "NO_ACK"])
        self.assertIn("Z 轴精准定位失败", self.controller.snapshot()["message"])
        self.controller._frame(["EVT", "HOME_FAIL", "M1_NO_ACK"])
        self.assertIn("M1 电机未应答", self.controller.snapshot()["message"])
        # 原点与底板防越界保护：X/Y=0 时禁止负向点动与长按，Z=0且ZH=1 时禁止上升，Z=-56.0且ZH=1 时禁止下降
        self.controller.state["telemetry"].update({"X": "0.0", "Y": "0.0", "XH": "1", "YH": "1", "ZM": "0.0", "ZH": "1"})
        self.assertFalse(self.controller.step(-1, 0, 60))
        self.assertFalse(self.controller.step(0, -1, 60))
        self.assertFalse(self.controller.begin_hold("XY", "L", 60))
        self.assertFalse(self.controller.begin_hold("XY", "U", 60))
        self.assertFalse(self.controller.begin_hold("Z", "U", 60))
        self.assertEqual(p.format_z_goto_command(-56.0, 45), "Z_GOTO=-56.00,45")
        with self.assertRaises(ValueError):
            p.format_z_goto_command(-56.1, 45)
        self.controller.state["telemetry"]["ZM"] = "-56.0"
        self.assertFalse(self.controller.begin_hold("Z", "D", 60))
        self.assertTrue(self.controller.begin_hold("Z", "U", 60))
        self.controller.release_hold()
        self.controller._cycle()
        self.controller._frame(["EVT", "SOFT_LIMIT", "Z_MIN"])
        self.assertIn("-56.0 mm", self.controller.snapshot()["message"])
        self.controller.state["telemetry"]["ZM"] = "0.0"
        # 向工作区内部移动和 Z 向下移动正常放行
        self.assertTrue(self.controller.step(5, 0, 60))
        self.controller._cycle()
        self.assertTrue(self.controller.begin_hold("Z", "D", 60))
        self.controller.release_hold()
        self.controller._cycle()
        # Z 运动期间拒绝发新命令
        self.controller.state["telemetry"]["ZS"] = "HOME"
        self.assertFalse(self.controller.home_z())
        self.assertFalse(self.controller.home_all())
        self.assertFalse(self.controller.set_z_config(HMA=260))
        self.controller.state["telemetry"]["ZS"] = "IDLE"
        self.controller._update(info={"HW": "STM32F407VE", "Z_CUR": "0", "LIM": "1"})
        self.assertFalse(self.controller.home_all())
        self.assertFalse(self.controller.home_z())
        self.assertFalse(self.controller.query_z_config())

    def test_motor_drv_diagnostics_microstep_and_loop_mode(self):
        last_cmd = lambda: ",".join(p.decode_text(self.port.writes[-1])[2:])
        # 1. 查询 0x42 + 0x1F 诊断快照
        self.assertTrue(self.controller.query_motor_drv())
        self.controller._cycle()
        self.assertEqual(last_cmd(), "MDRV")
        snap = self.controller.snapshot()
        md = snap["motor_drv"]
        self.assertEqual(md["M1CV"], 1)
        self.assertEqual(md["M1FW"], 125)
        self.assertEqual(md["M1HW"], 111)
        self.assertEqual(md["M1PM"], 2)
        self.assertEqual(md["M1MS"], 16)
        self.assertEqual(md["M1IP"], 1)
        self.assertEqual(md["M1OM"], 1000)
        self.assertEqual(md["M1LM"], 2000)
        self.assertEqual(md["M1PW"], 8)
        # 2. 同步切换细分为 32 并联动更新 motor_pid 中的 M1MS/M2MS；非法细分拒绝
        self.assertFalse(self.controller.set_motor_microstep(24))
        self.assertTrue(self.controller.set_motor_microstep(32, save=False))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "MDRV=MS=32,SAVE=0")
        snap = self.controller.snapshot()
        self.assertEqual(snap["motor_drv"]["M1MS"], 32)
        self.assertEqual(snap["motor_pid"]["M1MS"], 32)
        self.assertEqual(snap["motor_pid"]["M2MS"], 32)
        self.controller._frame(["EVT", "MDRV_REHOME_REQ", "MS=32"])
        self.assertIn("重新执行一键回零", self.controller.snapshot()["message"])
        # 3. 临时切开环测试 (SAVE=0, 1000 mA) 与恢复闭环 FOC
        self.assertFalse(self.controller.set_motor_loop_mode(False, open_ma=300))
        self.assertTrue(self.controller.set_motor_loop_mode(False, open_ma=1000, save=False))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "MDRV=MODE=OPEN,OMA=1000,SAVE=0")
        self.assertEqual(self.controller.snapshot()["motor_drv"]["M1PM"], 1)
        self.assertTrue(self.controller.set_motor_loop_mode(True, save=False))
        self.controller._cycle()
        self.assertEqual(last_cmd(), "MDRV=MODE=CLOSED,SAVE=0")
        self.assertEqual(self.controller.snapshot()["motor_drv"]["M1PM"], 2)
        # 4. 非空闲或旧固件 (MDRV!=1) 必须拒绝
        self.controller.state["telemetry"]["STATE"] = "GOTO"
        self.assertFalse(self.controller.query_motor_drv())
        self.assertFalse(self.controller.set_motor_microstep(64))
        self.assertFalse(self.controller.set_motor_loop_mode(False, open_ma=1000))
        self.controller.state["telemetry"]["STATE"] = "IDLE"
        self.controller._update(info={"HW": "STM32F407VE", "MPID": "1", "MDRV": "0"})
        self.assertFalse(self.controller.query_motor_drv())
        self.assertFalse(self.controller.set_motor_microstep(32))
        self.assertFalse(self.controller.set_motor_loop_mode(True))

    def test_first_connect_auto_home_once_and_job_session_rgb_parse(self):
        from mt_laser_device.controller import parse_rgb_telemetry
        # 1. JOB 覆盖态遥测解析
        rgb = parse_rgb_telemetry("AUTO-FF6E10-120-JOB")
        self.assertEqual(rgb["override"], "JOB")
        self.assertEqual((rgb["r"], rgb["g"], rgb["b"]), (255, 110, 16))

        # 2. 首次上电正常连接且未回零时：约 0.8s 稳定后仅自动下发 1 次 HOME=XYZ，并写入 tmpfs 开机标记防止服务重启重复触发
        import tempfile
        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "mt-laser-boot-homed.flag"
            clock = Clock()
            port = Port(clock)
            port.fragment = 1024
            ctrl = DeviceController(clock=clock, auto_home_on_first_connect=True, boot_home_marker_path=marker)
            ctrl.link = UsbLink(port, ctrl._frame, clock)
            ctrl.connected_at = clock()
            ctrl._update(
                connection="ready",
                info={"LIM": "1", "Z_CUR": "1", "JOB": "1"},
                telemetry={"X": "0.0", "Y": "0.0", "ZT": "0.0", "ZM": "0.0",
                           "ORG": "0", "XH": "0", "YH": "0", "ZH": "0",
                           "STATE": "IDLE", "ZS": "IDLE", "PR": "IDLE"},
                telemetry_at=clock(),
            )
            ctrl.pulse()
            ctrl._cycle()  # 首次看到未校准，排定 0.8s 后执行
            cmds_before = [",".join(p.decode_text(w)[2:]) for w in port.writes]
            self.assertNotIn("HOME=XYZ", cmds_before)
            self.assertFalse(marker.exists())

            clock.now += 0.85
            ctrl.pulse()
            ctrl.state["telemetry_at"] = clock()
            ctrl._cycle()  # 满 0.8s 自动触发一次 HOME=XYZ 并写开机标记
            cmds_after = [",".join(p.decode_text(w)[2:]) for w in port.writes]
            self.assertEqual(cmds_after.count("HOME=XYZ"), 1)
            self.assertTrue(marker.exists())

            # 后续轮询绝不重复触发第二次自动回零
            clock.now += 1.0
            ctrl.pulse()
            ctrl.state["telemetry_at"] = clock()
            ctrl._cycle()
            cmds_later = [",".join(p.decode_text(w)[2:]) for w in port.writes]
            self.assertEqual(cmds_later.count("HOME=XYZ"), 1)

            # 同一次通电周期内重开面板进程（标记仍存在）不重复自动回零
            clock_re = Clock()
            port_re = Port(clock_re)
            port_re.fragment = 1024
            ctrl_re = DeviceController(clock=clock_re, auto_home_on_first_connect=True, boot_home_marker_path=marker)
            ctrl_re.link = UsbLink(port_re, ctrl_re._frame, clock_re)
            ctrl_re.connected_at = clock_re()
            ctrl_re._update(
                connection="ready",
                info={"LIM": "1", "Z_CUR": "1"},
                telemetry={"X": "0.0", "Y": "0.0", "ZT": "0.0", "ZM": "0.0",
                           "ORG": "0", "XH": "0", "YH": "0", "ZH": "0",
                           "STATE": "IDLE", "ZS": "IDLE", "PR": "IDLE"},
                telemetry_at=clock_re(),
            )
            ctrl_re.pulse()
            ctrl_re._cycle()
            clock_re.now += 1.0
            ctrl_re.pulse()
            ctrl_re.state["telemetry_at"] = clock_re()
            ctrl_re._cycle()
            self.assertFalse(any("HOME=XYZ" in ",".join(p.decode_text(w)[2:]) for w in port_re.writes))

        # 3. 已经三轴校准过（XH=YH=ZH=1）时不触发重复自动回零
        clock2 = Clock()
        port2 = Port(clock2)
        port2.fragment = 1024
        ctrl2 = DeviceController(clock=clock2, auto_home_on_first_connect=True)
        ctrl2.link = UsbLink(port2, ctrl2._frame, clock2)
        ctrl2.connected_at = clock2()
        ctrl2._update(
            connection="ready",
            info={"LIM": "1", "Z_CUR": "1"},
            telemetry={"X": "0.0", "Y": "0.0", "ZT": "0.0", "ZM": "0.0",
                       "ORG": "1", "XH": "1", "YH": "1", "ZH": "1",
                       "STATE": "IDLE", "ZS": "IDLE", "PR": "IDLE"},
            telemetry_at=clock2(),
        )
        ctrl2.pulse()
        ctrl2._cycle()
        clock2.now += 1.0
        ctrl2.pulse()
        ctrl2.state["telemetry_at"] = clock2()
        ctrl2._cycle()
        self.assertFalse(any("HOME=XYZ" in ",".join(p.decode_text(w)[2:]) for w in port2.writes))

    def test_sleep_only_inhibit_allows_authorized_print_wake_but_estop_does_not(self):
        """验证单纯屏幕休眠锁允许管理员批准打印自动唤醒，但急停/硬安全锁绝不允许绕过。"""
        # 1. 正常空闲休眠 -> 管理员批准打印可直接唤醒解除休眠锁
        self.controller.state["telemetry"]["RGB"] = "AUTO-1E9E6E-90-NONE"
        self.assertTrue(self.controller.enter_sleep(rgb_off=True))
        self.assertTrue(self.controller.state["sleeping"])
        self.assertTrue(self.controller.state["inhibited"])
        self.controller._cycle()
        self.controller.state["telemetry"]["RGB"] = "OFF-000000-0-NONE"
        self.assertTrue(self.controller.wake_for_authorized_print())
        self.assertFalse(self.controller.state["sleeping"])
        self.assertFalse(self.controller.state["inhibited"])

        # 2. 休眠后仅触屏 wake() 尚未点解锁 -> 依然保留单纯休眠锁标记，批准打印仍可自动解锁
        self.assertTrue(self.controller.enter_sleep(rgb_off=False))
        self.assertTrue(self.controller.wake())
        self.assertFalse(self.controller.state["sleeping"])
        self.assertTrue(self.controller.state["inhibited"])
        self.assertTrue(self.controller.wake_for_authorized_print())
        self.assertFalse(self.controller.state["inhibited"])

        # 3. 急停触发硬安全锁（即使后续又休眠）-> wake_for_authorized_print 必须坚决拒绝
        self.controller.stop_motion(emergency=True)
        self.controller._cycle()
        self.assertTrue(self.controller.state["inhibited"])
        self.assertFalse(self.controller.wake_for_authorized_print())
        self.assertTrue(self.controller.enter_sleep(rgb_off=False))
        self.assertFalse(self.controller.wake_for_authorized_print())
        self.assertTrue(self.controller.state["inhibited"])

    def test_auto_park_z_to_minus_1mm_after_homing_when_at_zero(self):
        """验证回零后若 Z 轴仍停在 0.0 mm，RDK 自动发 Z_GOTO=-1.00 停靠防过流；若固件已在 -1.0 mm 则不重复下发。"""
        # 1. 旧固件场景：回零结束后 ZM=0.0 mm -> 0.15 s 后自动下发 Z_GOTO=-1.00,35
        self.port.writes.clear()
        self.controller.state["telemetry"].update({"ZM": "0.0", "ZT": "0.0", "ZH": "1", "STATE": "IDLE", "ZS": "IDLE", "PR": "IDLE"})
        self.controller._frame(["EVT", "HOME_START", "XYZ"])
        self.controller._frame(["EVT", "Z_HOME_DONE", "Z=0.0", "MA=220", "N=2"])
        # XYZ 回零中间态 Z_HOME_DONE 不提前触发停靠
        self.clock.now += 0.3
        self.controller.pulse()
        self.controller.state["telemetry_at"] = self.clock()
        self.controller._cycle()
        self.assertFalse(any("Z_GOTO=-1.00" in ",".join(p.decode_text(w)[2:]) for w in self.port.writes))

        # XYZ 全部回零完成后触发一次 Z_GOTO=-1.00,35
        self.controller._frame(["EVT", "HOME_DONE", "XYZ"])
        self.controller.state["telemetry"].update({"ZM": "0.0", "ZT": "0.0", "ZH": "1", "STATE": "IDLE", "ZS": "IDLE", "PR": "IDLE"})
        self.clock.now += 0.2
        self.controller.pulse()
        self.controller.state["telemetry_at"] = self.clock()
        self.controller._cycle()
        cmds = [",".join(p.decode_text(w)[2:]) for w in self.port.writes]
        self.assertTrue(any("Z_GOTO=-1.00,35" in c for c in cmds), f"Expected Z_GOTO=-1.00,35 in {cmds}")

        # 2. 新固件场景：回零完成后已在 ZM=-1.0 mm -> 绝不重复发 Z_GOTO
        self.port.writes.clear()
        self.controller.state["telemetry"].update({"ZM": "-1.0", "ZT": "-0.083", "ZH": "1", "STATE": "IDLE", "ZS": "IDLE"})
        self.controller._frame(["EVT", "Z_HOME_DONE", "Z=-1.0", "MA=220", "N=2"])
        self.clock.now += 0.25
        self.controller.pulse()
        self.controller.state["telemetry_at"] = self.clock()
        self.controller._cycle()
        cmds2 = [",".join(p.decode_text(w)[2:]) for w in self.port.writes]
        self.assertFalse(any("Z_GOTO" in c for c in cmds2), f"Should not double-move when already at -1.0 mm: {cmds2}")


if __name__ == "__main__":
    unittest.main()
