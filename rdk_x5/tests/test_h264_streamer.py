"""RDK X5 H.264 fMP4 流式切片、AVCC IDR 检测、封包与编码器生命周期单元测试。"""
from __future__ import annotations

import os
import struct
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import h264_streamer


def _box(btype: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), btype) + payload


def _avcc_nal(nal_bytes: bytes) -> bytes:
    return struct.pack(">I", len(nal_bytes)) + nal_bytes


class H264StreamerTests(unittest.TestCase):
    def test_extract_avcc_codec_and_keyframe_detection(self):
        # 构造含 avcC(profile=0x42, compat=0xC0, level=0x1F) 的 moov 盒
        avcc_payload = bytes([0x01, 0x42, 0xC0, 0x1F, 0xFF, 0xE1])
        moov = _box(b"moov", b"prefix" + _box(b"avcC", avcc_payload))
        self.assertEqual(h264_streamer.extract_avcc_codec(moov), "avc1.42C01F")
        self.assertEqual(h264_streamer.extract_avcc_codec(_box(b"moov", b"empty")), "avc1.42C01F")

        # IDR (NAL type = 5) vs P-frame (NAL type = 1) vs SEI(6)+IDR(5)
        mdat_idr = _box(b"mdat", _avcc_nal(bytes([0x65, 0x88, 0x84, 0x00])))
        mdat_p = _box(b"mdat", _avcc_nal(bytes([0x41, 0x9A, 0x11, 0x22])))
        mdat_sei_idr = _box(b"mdat", _avcc_nal(bytes([0x06, 0x05, 0x01])) + _avcc_nal(bytes([0x65, 0xAA, 0xBB])))
        self.assertTrue(h264_streamer.is_avcc_keyframe_mdat(mdat_idr))
        self.assertFalse(h264_streamer.is_avcc_keyframe_mdat(mdat_p))
        self.assertTrue(h264_streamer.is_avcc_keyframe_mdat(mdat_sei_idr))

    def test_iso_bmff_chunk_parser_handles_arbitrary_splits(self):
        ftyp = _box(b"ftyp", b"iso5\x00\x00\x02\x00iso5mp41")
        moov = _box(b"moov", _box(b"avcC", bytes([0x01, 0x42, 0xE0, 0x1E, 0xFF])))
        moof1 = _box(b"moof", b"\x00" * 16)
        mdat1 = _box(b"mdat", _avcc_nal(bytes([0x65, 0x01, 0x02, 0x03])))
        moof2 = _box(b"moof", b"\x00" * 16)
        mdat2 = _box(b"mdat", _avcc_nal(bytes([0x41, 0x04, 0x05, 0x06])))
        stream = ftyp + moov + moof1 + mdat1 + moof2 + mdat2

        parser = h264_streamer.IsoBmffChunkParser()
        events = []
        # 故意按极小 7 字节碎片喂入，验证边界拼接正确性
        for i in range(0, len(stream), 7):
            events.extend(parser.feed(stream[i:i + 7]))

        self.assertEqual(len(events), 3)
        self.assertEqual(events[0][0], "init")
        self.assertEqual(events[0][1], ftyp + moov)
        self.assertEqual(events[0][2], "avc1.42E01E")
        self.assertEqual(events[1], ("frag", moof1 + mdat1, True))
        self.assertEqual(events[2], ("frag", moof2 + mdat2, False))

    def test_wire_packing_and_ffmpeg_cmd(self):
        init_pkt = h264_streamer.pack_h264_init_frame("live", "avc1.42C01F", b"INIT")
        self.assertEqual(init_pkt[0], h264_streamer.BRIDGE_FRAME_H264_INIT)
        self.assertEqual(init_pkt[1], 0)
        self.assertEqual(init_pkt[2], 11)
        self.assertEqual(init_pkt[3:14], b"avc1.42C01F")
        self.assertEqual(init_pkt[14:], b"INIT")

        frag_pkt = h264_streamer.pack_h264_frag_frame("hd", True, b"FRAG")
        self.assertEqual(frag_pkt[:3], bytes([h264_streamer.BRIDGE_FRAME_H264_FRAG, 1, 1]))
        self.assertEqual(frag_pkt[3:], b"FRAG")

        cmd = h264_streamer.build_h264_ffmpeg_cmd(binary="ffmpeg", mode="live", width=640, height=480, fps=10, bitrate_kbps=450)
        self.assertIn("libx264", cmd)
        self.assertIn("zerolatency", cmd)
        self.assertIn("empty_moov+default_base_moof+frag_every_frame", cmd)

    def test_encoder_lifecycle_emits_init_and_fragments_and_stops_cleanly(self):
        ftyp = _box(b"ftyp", b"iso5\x00\x00\x02\x00")
        moov = _box(b"moov", _box(b"avcC", bytes([0x01, 0x42, 0xC0, 0x1F, 0xFF])))
        moof = _box(b"moof", b"\x00" * 12)
        mdat = _box(b"mdat", _avcc_nal(bytes([0x65, 0x11, 0x22, 0x33])))
        sample_stream = ftyp + moov + moof + mdat

        class FakeCam:
            def latest_preview(self):
                return (b"\x00" * (16 * 16 * 3), 16, 16, 1.0)

            def latest_full(self):
                return None

        class FakeHub:
            camera = FakeCam()

        r_fd, w_fd = os.pipe()
        os.write(w_fd, sample_stream)
        os.close(w_fd)
        r_file = os.fdopen(r_fd, "rb", buffering=0)

        class FakeStdin:
            def write(self, _b):
                return len(_b)

            def flush(self):
                pass

            def close(self):
                pass

        class FakeProc:
            def __init__(self):
                self.stdin = FakeStdin()
                self.stdout = r_file
                self._dead = False

            def poll(self):
                return 0 if self._dead else None

            def terminate(self):
                self._dead = True
                try:
                    r_file.close()
                except OSError:
                    pass

            def kill(self):
                self.terminate()

            def wait(self, timeout=None):
                self._dead = True
                return 0

        got = []
        done_evt = threading.Event()

        def on_chunk(kind, mode, payload, meta):
            got.append((kind, mode, payload, meta))
            if len(got) >= 2:
                done_evt.set()

        enc = h264_streamer.H264StreamEncoder(FakeHub(), live_fps=10, binary="fake-ffmpeg")
        with mock.patch.object(h264_streamer.subprocess, "Popen", return_value=FakeProc()):
            self.assertTrue(enc.start("live", on_chunk))
            self.assertTrue(done_evt.wait(timeout=3.0), f"未收到完整 H.264 分片: {got}")
            enc.stop()

        self.assertEqual(got[0][0], "init")
        self.assertEqual(got[0][3], "avc1.42C01F")
        self.assertEqual(got[1][0], "frag")
        self.assertTrue(got[1][3])
        self.assertFalse(enc.snapshot()["running"])

    def test_hd_jpeg_decode_to_even_rgb24(self):
        """回归验证：HD 模式将 JPEG 帧解码为偶数尺寸 rawvideo rgb24，彻底消除 image2pipe probesize 卡死。"""
        import io
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (131, 97), (80, 120, 200)).save(buf, format="JPEG", quality=80)
        dec = h264_streamer.H264StreamEncoder._decode_jpeg_to_rgb24(buf.getvalue())
        self.assertIsNotNone(dec)
        raw_rgb, w, h = dec
        self.assertEqual((w, h), (130, 96))
        self.assertEqual(len(raw_rgb), 130 * 96 * 3)

    def test_mode_switch_isolates_per_run_stop_event(self):
        """回归验证：live -> hd 快速切流时每代 run_stop 独立，旧会话被彻底终止不复活。"""
        import io
        from PIL import Image

        ftyp = _box(b"ftyp", b"iso5\x00\x00\x02\x00")
        moov = _box(b"moov", _box(b"avcC", bytes([0x01, 0x42, 0xC0, 0x1F, 0xFF])))
        moof = _box(b"moof", b"\x00" * 12)
        mdat = _box(b"mdat", _avcc_nal(bytes([0x65, 0x55, 0x66, 0x77])))
        sample_stream = ftyp + moov + moof + mdat

        jpeg_buf = io.BytesIO()
        Image.new("RGB", (32, 32), (10, 20, 30)).save(jpeg_buf, format="JPEG", quality=80)
        hd_jpeg = jpeg_buf.getvalue()

        class FakeCam:
            def latest_preview(self):
                return (b"\x00" * (16 * 16 * 3), 16, 16, 1.0)

            def latest_full(self):
                return (hd_jpeg, 2.0)

        class FakeHub:
            camera = FakeCam()

        class FakeStdin:
            def write(self, b):
                return len(b)

            def flush(self):
                pass

            def close(self):
                pass

        killed_procs = []

        def make_proc(*_args, **_kwargs):
            r_fd, w_fd = os.pipe()
            os.write(w_fd, sample_stream)
            os.close(w_fd)
            r_file = os.fdopen(r_fd, "rb", buffering=0)

            class FakeProc:
                def __init__(self):
                    self.stdin = FakeStdin()
                    self.stdout = r_file
                    self._dead = False

                def poll(self):
                    return 0 if self._dead else None

                def kill(self):
                    self._dead = True
                    killed_procs.append(self)
                    try:
                        r_file.close()
                    except OSError:
                        pass

                def terminate(self):
                    self.kill()

                def wait(self, timeout=None):
                    self._dead = True
                    return 0

            return FakeProc()

        live_evt = threading.Event()
        hd_evt = threading.Event()
        got = []

        def on_chunk(kind, mode, payload, meta):
            got.append((kind, mode))
            if mode == "live" and kind == "frag":
                live_evt.set()
            elif mode == "hd" and kind == "frag":
                hd_evt.set()

        enc = h264_streamer.H264StreamEncoder(FakeHub(), live_fps=10, hd_fps=4, binary="fake-ffmpeg")
        with mock.patch.object(h264_streamer.subprocess, "Popen", side_effect=make_proc):
            self.assertTrue(enc.start("live", on_chunk))
            old_stop_evt = enc._run_stop
            self.assertTrue(live_evt.wait(timeout=2.0), f"live 未产出分片: {got}")

            self.assertTrue(enc.start("hd", on_chunk))
            self.assertTrue(old_stop_evt.is_set(), "切换至 hd 后旧 live 的 run_stop 必须保持已置位")
            self.assertIsNot(old_stop_evt, enc._run_stop)
            self.assertTrue(hd_evt.wait(timeout=2.0), f"切到 hd 后未产出分片: {got}")
            enc.stop()

        self.assertGreaterEqual(len(killed_procs), 2)
        self.assertFalse(enc.snapshot()["running"])

    def test_mqtt_wss_enforces_safe_keepalive_floor(self):
        """回归验证：公网 WSS 隧道强制 >= 30s、非环回直连 WSS 强制 >= 15s，环回与 TCP 保留实配值。"""
        from mt_laser_device.mqtt_bridge import MqttRelayAdapter

        class FakePairing:
            device_id = "mt-test-ka"

        class FakeHub:
            pairing = FakePairing()
            controller = None

        adp_wss = MqttRelayAdapter(FakeHub(), url="wss://example.com/mqtt", keepalive_s=10)
        self.assertGreaterEqual(adp_wss.keepalive_s, 30)
        adp_direct_wss = MqttRelayAdapter(FakeHub(), url="wss://10.42.0.1:8443/mqtt", keepalive_s=6)
        self.assertGreaterEqual(adp_direct_wss.keepalive_s, 15)
        adp_loopback_wss = MqttRelayAdapter(FakeHub(), url="wss://127.0.0.1:8443/mqtt", keepalive_s=6)
        self.assertEqual(adp_loopback_wss.keepalive_s, 6)
        adp_tcp = MqttRelayAdapter(FakeHub(), url="mqtt://127.0.0.1:1883", keepalive_s=10)
        self.assertEqual(adp_tcp.keepalive_s, 10)


if __name__ == "__main__":
    unittest.main()
