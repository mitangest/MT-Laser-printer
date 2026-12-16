import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import settings


class SettingsTests(unittest.TestCase):
    def test_defaults_when_file_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            values = settings.load(Path(directory) / "settings.json")
            self.assertEqual(values, settings.DEFAULTS)

    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            self.assertTrue(settings.save({"sleep_minutes": 30, "camera_tier": "T2"}, path))
            values = settings.load(path)
            self.assertEqual(values["sleep_minutes"], 30)
            self.assertEqual(values["camera_tier"], "T2")

    def test_invalid_values_fall_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"sleep_minutes": 7, "camera_tier": "T9"}', encoding="utf-8")
            values = settings.load(path)
            self.assertEqual(values["sleep_minutes"], settings.DEFAULTS["sleep_minutes"])
            self.assertEqual(values["camera_tier"], settings.DEFAULTS["camera_tier"])

    def test_zero_minutes_means_no_automatic_sleep(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            settings.save({"sleep_minutes": 0, "camera_tier": "T1"}, path)
            self.assertEqual(settings.load(path)["sleep_minutes"], 0)

    def test_thresholds_roundtrip_and_sanitization(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            self.assertTrue(settings.save({
                "sleep_minutes": 5,
                "camera_tier": "T2",
                "thresholds": {"hma": 340, "pma": 220, "xyma": 1100, "hback": 2.5, "skew": 0.0283, "shz": 14.5, "rlag": 7.5, "rbl": 0.284, "bad": True, "str": "x"},
            }, path))
            loaded = settings.load(path)["thresholds"]
            self.assertEqual(loaded, {"HMA": 340, "PMA": 220, "XYMA": 1100, "HBACK": 2.5, "SKEW": 0.0283, "SHZ": 14.5, "RLAG": 7.5, "RBL": 0.28})


if __name__ == "__main__":
    unittest.main()
