import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import timelapse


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


if __name__ == "__main__":
    unittest.main()
