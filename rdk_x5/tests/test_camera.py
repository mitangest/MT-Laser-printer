import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import camera


class CameraTests(unittest.TestCase):
    def test_preview_keeps_source_aspect(self):
        self.assertEqual(camera.preview_size("1920x1080"), (640, 360))
        self.assertEqual(camera.preview_size("640x480"), (640, 480))

    def test_command_has_two_outputs_and_never_audio(self):
        command = camera.build_command("ffmpeg", "/dev/video0", "640x480", 5, 2, "/tmp/tx.mjpeg")
        self.assertIn("-an", command)
        self.assertNotIn("audio", " ".join(command))
        self.assertIn("pipe:1", command)
        self.assertIn("/tmp/tx.mjpeg", command)
        self.assertIn("scale=640:480", " ".join(command))
        self.assertIn("fps=2", " ".join(command))

    def test_preview_output_is_rgb24(self):
        # The reader splits the raw stream by w*h*3 bytes, so the muxer must
        # emit rgb24; the ffmpeg default (yuv420p) corrupts every frame.
        for with_tx in (True, False):
            command = camera.build_command("ffmpeg", "/dev/video0", "640x480", 5, 2,
                                           "/tmp/tx.mjpeg" if with_tx else None,
                                           with_tx=with_tx)
            self.assertIn("-pix_fmt", command)
            self.assertIn("rgb24", command)
            self.assertLess(command.index("-pix_fmt"), command.index("pipe:1"))

    def test_jpeg_split_keeps_incomplete_tail(self):
        data = b"\xff\xd8" + b"a" * 10 + b"\xff\xd9" + b"\xff\xd8" + b"b" * 5
        frames, rest = camera.split_jpegs(data)
        self.assertEqual(len(frames), 1)
        self.assertEqual(rest, b"\xff\xd8" + b"b" * 5)
        frames, rest = camera.split_jpegs(rest + b"\xff\xd9")
        self.assertEqual(len(frames), 1)
        self.assertEqual(rest, b"")

    def test_jpeg_split_across_reads(self):
        first = b"\xff\xd8" + b"x" * 8
        second = b"\xff\xd9" + b"\xff\xd8" + b"y" * 4 + b"\xff\xd9"
        frames, rest = camera.split_jpegs(first)
        self.assertEqual(frames, [])
        frames, rest = camera.split_jpegs(rest + second)
        self.assertEqual(len(frames), 2)

    def test_preview_only_command_has_single_output(self):
        command = camera.build_command("ffmpeg", "/dev/video0", "640x480", 5, 2, None,
                                       with_tx=False)
        joined = " ".join(command)
        self.assertNotIn("filter_complex", joined)
        self.assertNotIn("split", joined)
        self.assertIn("pipe:1", joined)
        self.assertIn("-an", command)

    def test_missing_binary_reports_error_without_traceback(self):
        controller = camera.CameraController(device="/dev/video0", binary="not-an-ffmpeg-binary")
        controller.start()
        state = controller.snapshot()
        self.assertEqual(state["status"], "error")
        self.assertIn("ffmpeg", state["message"])

    def test_tier_switch_reports_and_keeps_state(self):
        controller = camera.CameraController(device="/dev/video0", binary="not-an-ffmpeg-binary")
        controller.start()
        controller.set_tier("T2")
        self.assertEqual(controller.snapshot()["tier"], "T2")
        controller.set_tier("T0")
        state = controller.snapshot()
        self.assertEqual(state["status"], "off")
        self.assertEqual(state["width"], 0)

    def test_unknown_tier_is_rejected(self):
        controller = camera.CameraController(device="/dev/video0", binary="not-an-ffmpeg-binary")
        self.assertFalse(controller.set_tier("T9"))


if __name__ == "__main__":
    unittest.main()
