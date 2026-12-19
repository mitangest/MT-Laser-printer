import json
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import cloud_relay, timelapse


class FakeCamera:
    def __init__(self):
        self.counter = 0

    def latest_full(self):
        self.counter += 1
        return (b"\xff\xd8frame\xff\xd9", self.counter)


class TimelapseTests(unittest.TestCase):
    def test_session_writes_frames_and_stops(self):
        with tempfile.TemporaryDirectory() as directory:
            camera = FakeCamera()
            session = timelapse.TimelapseController(camera, root=Path(directory),
                                                    binary="not-an-ffmpeg-binary")
            self.assertTrue(session.start(5))
            self.assertTrue(session.snapshot()["active"])
            time.sleep(0.3)
            self.assertTrue(session.stop())
            frames = sorted(Path(directory).rglob("frame_*.jpg"))
            self.assertGreaterEqual(len(frames), 1)
            self.assertFalse(session.snapshot()["active"])
            self.assertEqual(session.snapshot()["frames"], len(frames))

    def test_invalid_interval_is_rejected(self):
        session = timelapse.TimelapseController(FakeCamera())
        self.assertFalse(session.start(7))
        self.assertFalse(session.snapshot()["active"])

    def test_stop_without_session_is_noop(self):
        session = timelapse.TimelapseController(FakeCamera())
        self.assertFalse(session.stop())

    def test_on_video_ready_callback_receives_order_id_and_mp4(self):
        """合成延时摄影 MP4 成功后应异步回调 on_video_ready，并透传 job_id 与 order_id。"""
        ready_evt = threading.Event()
        received = {}

        def _on_ready(job_id, order_id, mp4_path):
            received["job_id"] = job_id
            received["order_id"] = order_id
            received["mp4_path"] = Path(mp4_path)
            ready_evt.set()

        fake_mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41\x00\x00\x00\x08free"

        def _fake_ffmpeg(cmd, **kwargs):
            out_file = Path(cmd[-1])
            out_file.write_bytes(fake_mp4)
            return mock.MagicMock(returncode=0)

        with tempfile.TemporaryDirectory() as directory:
            camera = FakeCamera()
            session = timelapse.TimelapseController(
                camera,
                root=Path(directory),
                binary="fake-ffmpeg",
                on_video_ready=_on_ready,
            )
            with mock.patch.object(timelapse.subprocess, "run", side_effect=_fake_ffmpeg):
                self.assertTrue(session.start(5, job_id="job_42", order_id="ORD-20261219-001"))
                # 手动补拍第 2 帧以满足 frames >= 2 合成条件
                session._shoot()
                self.assertTrue(session.stop())
                self.assertTrue(ready_evt.wait(timeout=3.0), "未触发 on_video_ready 回调")
                self.assertEqual(received["job_id"], "job_42")
                self.assertEqual(received["order_id"], "ORD-20261219-001")
                self.assertTrue(received["mp4_path"].is_file())
                self.assertEqual(received["mp4_path"].read_bytes(), fake_mp4)

    def test_upload_timelapse_to_cloud_success_and_oversize_guard(self):
        """验证 upload_timelapse_to_cloud 携带桥接令牌成功回传 MP4，并对缺失/超限文件拦截。"""
        captured = {}
        fake_mp4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41\x00\x00\x00\x08free"

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                captured["path"] = self.path
                captured["auth"] = self.headers.get("Authorization", "")
                captured["ctype"] = self.headers.get("Content-Type", "")
                captured["body"] = self.rfile.read(length)
                body = json.dumps({"ok": True, "order_id": "ORD-88", "size_bytes": length}).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_port}"
            with tempfile.TemporaryDirectory() as directory:
                mp4 = Path(directory) / "timelapse.mp4"
                mp4.write_bytes(fake_mp4)
                res = cloud_relay.upload_timelapse_to_cloud(base, "bridge_tok_123", "ORD-88", mp4, timeout_s=5.0)
                self.assertTrue(res.get("ok"), res)
                self.assertEqual(captured["path"], "/api/v1/bridge/media/timelapse/ORD-88")
                self.assertEqual(captured["auth"], "Bearer bridge_tok_123")
                self.assertEqual(captured["ctype"], "video/mp4")
                self.assertEqual(captured["body"], fake_mp4)

                # 缺失文件拦截
                miss = cloud_relay.upload_timelapse_to_cloud(base, "bridge_tok_123", "ORD-88", Path(directory) / "none.mp4")
                self.assertFalse(miss.get("ok"))

                # 超过 25 MB 上限拦截
                big = Path(directory) / "too_big.mp4"
                big.write_bytes(b"\x00" * (25 * 1024 * 1024 + 16))
                over = cloud_relay.upload_timelapse_to_cloud(base, "bridge_tok_123", "ORD-88", big)
                self.assertFalse(over.get("ok"))
                self.assertIn("25 MB", over.get("error", ""))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
