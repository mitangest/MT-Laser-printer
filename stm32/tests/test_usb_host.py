import importlib.util
import struct
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("usb_host", Path(__file__).parents[1] / "tools/usb_host.py")
usb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usb)


def text_frame(payload):
    body = ("3," + payload).encode()
    return b"@" + body + f"*{usb.crc16(body):04X}\r\n".encode()


class FakePort:
    def __init__(self, handler):
        self.handler = handler
        self.writes = []
        self.pending = bytearray()

    @property
    def in_waiting(self):
        return len(self.pending)

    def write(self, wire):
        self.writes.append(wire)
        self.pending.extend(self.handler(wire, len(self.writes)))

    def read(self, count):
        # Force realistic fragmentation even when a complete response exists.
        n = min(count, 7)
        result = bytes(self.pending[:n])
        del self.pending[:n]
        return result


class ProtocolTests(unittest.TestCase):
    def test_crc_and_text(self):
        self.assertEqual(usb.crc16(b"123456789"), 0x29B1)
        self.assertEqual(usb.decode_text(usb.encode_command(1, "HELLO")), ["CMD", "1", "HELLO"])
        for seq in (0, -1, 0x100000000):
            with self.assertRaises(ValueError):
                usb.encode_command(seq, "PING")
        for command in ("", "ping", "PING\n", "X" * 192):
            with self.assertRaises(ValueError):
                usb.encode_command(1, command)
        wire = bytearray(usb.encode_command(1, "PING"))
        wire[9] ^= 1
        with self.assertRaises(ValueError):
            usb.decode_text(bytes(wire))

    def test_ota_fragmentation_and_recovery(self):
        good = usb.encode_ota(0x81, 1, b"\x01\x00hello")
        bad = bytearray(good)
        bad[-1] ^= 1
        stream = b"garbage" + bytes(bad) + good + good
        decoder = usb.OtaDecoder()
        frames = []
        for byte in stream:
            frames += decoder.feed(bytes([byte]))
        self.assertEqual(frames, [(0x81, 1, b"\x01\x00hello")] * 2)

    def test_text_retry_reuses_sequence(self):
        def respond(wire, count):
            if count == 1:
                return b""
            seq = usb.decode_text(wire)[1]
            return text_frame("EVT,NOTICE,TEST") + text_frame(f"ACK,{seq},STEP")
        port = FakePort(respond)
        events = []
        client = usb.HostClient(port, events.append)
        self.assertEqual(client.request("STEP=1,2", timeout=0.002), ["ACK", "1", "STEP"])
        self.assertEqual(port.writes[0], port.writes[1])
        self.assertTrue(events)

    def test_unknown_result_blocks_future_commands(self):
        client = usb.HostClient(FakePort(lambda w, c: b""))
        with self.assertRaises(TimeoutError):
            client.request("STEP=1,2", timeout=0.001, retries=0)
        with self.assertRaises(RuntimeError):
            client.request("STEP=1,2")

    def test_response_must_match_operation(self):
        port = FakePort(lambda wire, count: text_frame("ACK,1,STEP") + text_frame("ACK,1,HELLO"))
        client = usb.HostClient(port, lambda event: None)
        self.assertEqual(client.request("HELLO"), ["ACK", "1", "HELLO"])

    def test_image_validation(self):
        image = struct.pack("<II", 0x2001FFC0, 0x08010101) + bytes(504)
        usb.validate_image(image)
        for invalid in (bytes(511), bytes(usb.APP_MAX + 1), struct.pack("<II", 0x2001FFC0, 0x08000101) + bytes(504)):
            with self.assertRaises(ValueError):
                usb.validate_image(invalid)

    def test_complete_upload(self):
        image = struct.pack("<II", 0x2001FFC0, 0x08010101) + bytes(1016)
        begin_count = 0
        accepted = bytearray()
        decoder = usb.OtaDecoder()

        def respond(wire, count):
            nonlocal begin_count
            cmd, seq, payload = decoder.feed(wire)[0]
            if cmd == 1:
                extra = struct.pack("<IIIIHBBI", 0x10000, usb.APP_BASE, usb.APP_MAX, 0, 512, 1, 0, 0)
            elif cmd == 2:
                begin_count += 1
                extra = struct.pack("<IHH", 65536, 512, 0)
            elif cmd == 3:
                offset = struct.unpack_from("<I", payload)[0]
                self.assertEqual(offset, len(accepted))
                accepted.extend(payload[4:])
                extra = struct.pack("<I", len(accepted))
            elif cmd == 4:
                self.assertEqual(bytes(accepted), image)
                extra = struct.pack("<II", usb.binascii.crc32(image), len(image))
            else:
                extra = b""
            return usb.encode_ota(0x81, seq, bytes([cmd, 0]) + extra)

        client = usb.BootClient(FakePort(respond))
        client.flash(image, 0x30000, lambda s: None)
        self.assertEqual(begin_count, 1)
        self.assertEqual(bytes(accepted), image)

    def test_boot_retry_keeps_exact_request(self):
        def respond(wire, count):
            return b"" if count == 1 else usb.encode_ota(0x81, 1, b"\x02\x00ok")
        port = FakePort(respond)
        self.assertEqual(usb.BootClient(port).request(2, b"test", timeout=0.002), b"ok")
        self.assertEqual(port.writes[0], port.writes[1])


if __name__ == "__main__":
    unittest.main()
