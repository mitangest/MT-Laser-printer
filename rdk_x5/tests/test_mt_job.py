"""共享 `.mtjob` 切片包与二维多边形围栏/料高标定单元测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import calibration, mt_job


class MtJobAndGeometryTests(unittest.TestCase):
    def test_mtjob_pack_stream_and_tamper_detection(self):
        segs = [
            mt_job.JobSegment(10000, 10000, 0, 50000, 0, 0, 1, 0),
            mt_job.JobSegment(50000, 10000, 0, 20000, 700, 150, 1, 0),
            mt_job.JobSegment(50000, 40000, 0, 20000, 700, 150, 1, 0),
            mt_job.JobSegment(50000, 40000, -1500, 5000, 0, 0, 1, 1, mt_job.SEG_FLAG_Z_ONLY),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "sample.mtjob"
            meta = mt_job.write_mtjob(pkg, {"name": "test_box"}, segs)
            self.assertEqual(meta["schema_version"], 1)
            self.assertEqual(meta["total_segments"], 4)
            # 延时摄影必须严格默认关闭
            self.assertFalse(meta["timelapse"]["enabled"])

            loaded = mt_job.read_mtjob_meta(pkg, verify_sha256=True)
            self.assertEqual(loaded["segments_sha256"], meta["segments_sha256"])
            preview = mt_job.read_mtjob_preview(pkg)
            self.assertIsNotNone(preview)
            self.assertTrue(preview.startswith(b"\x89PNG"))

            streamed = list(mt_job.iter_mtjob_segments(pkg))
            self.assertEqual(len(streamed), 4)
            self.assertEqual(streamed[1][0], 2)
            self.assertEqual(streamed[1][1], segs[1])

            # 篡改 segments.bin 任意 1 字节必须触发 SHA256 拒绝
            tampered = Path(tmp) / "tampered.mtjob"
            with zipfile.ZipFile(pkg, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
                for name in zin.namelist():
                    raw = bytearray(zin.read(name))
                    if name == "segments.bin":
                        raw[0] ^= 0x01
                    zout.writestr(name, bytes(raw))
            with self.assertRaises(mt_job.MtJobError):
                mt_job.read_mtjob_meta(tampered, verify_sha256=True)

    def test_simple_polygon_self_intersection_and_inset(self):
        # 自相交蝴蝶结必须拒绝
        bowtie = [[10, 10], [80, 80], [80, 10], [10, 80]]
        ok, reason = mt_job.is_simple_polygon(bowtie)
        self.assertFalse(ok)
        self.assertIn("自相交", reason)

        # 超出工作台必须拒绝
        oob_poly = [[10, 10], [290, 10], [290, 50], [10, 50]]
        ok, _ = mt_job.is_simple_polygon(oob_poly)
        self.assertFalse(ok)

        # 面积过小拒绝
        tiny = [[10, 10], [12, 10], [12, 12], [10, 12]]
        ok, _ = mt_job.is_simple_polygon(tiny)
        self.assertFalse(ok)

        # 2 点矩形规范化 + 安全内缩
        rect = mt_job.normalize_rect((100, 80), (20, 10))
        self.assertAlmostEqual(mt_job.polygon_area(rect), 80.0 * 70.0, places=2)
        shrunk = mt_job.inset_polygon(rect, 2.0)
        self.assertAlmostEqual(mt_job.polygon_area(shrunk), 76.0 * 66.0, places=2)

    def test_concave_l_polygon_chord_oob_detection(self):
        # L 形凹多边形：左下大块 + 右上缺口 [60..120]×[0..60]
        l_poly = [
            [10.0, 10.0],
            [60.0, 10.0],
            [60.0, 60.0],
            [120.0, 60.0],
            [120.0, 120.0],
            [10.0, 120.0],
        ]
        ok, _ = mt_job.is_simple_polygon(l_poly)
        self.assertTrue(ok)

        # 端点 A=(30,30) 与 B=(100,90) 均在 L 形内部，但连线穿过外部凹口 (60,60) 附近！
        self.assertTrue(mt_job.point_in_polygon(30.0, 30.0, l_poly))
        self.assertTrue(mt_job.point_in_polygon(100.0, 90.0, l_poly))
        # 验证线段 (40,20) -> (110,70) 明显穿过凹口外部
        segs = [
            mt_job.JobSegment(40000, 20000, 0, 50000, 0),
            mt_job.JobSegment(110000, 70000, 0, 20000, 500),
        ]
        res = mt_job.validate_segments_against_region(segs, region_polygon=l_poly)
        self.assertFalse(res.ok)
        self.assertEqual(len(res.violations), 1)
        self.assertEqual(res.violations[0].segment_index, 2)
        self.assertGreater(res.violations[0].oob_mm, 5.0)
        self.assertGreaterEqual(len(res.violations[0].oob_subsegments), 1)

        # 完全绕过凹口的合法折线应 100% 通过
        legal = [
            mt_job.JobSegment(30000, 20000, 0, 50000, 0),
            mt_job.JobSegment(30000, 90000, 0, 20000, 500),
            mt_job.JobSegment(100000, 90000, 0, 20000, 500),
        ]
        res_ok = mt_job.validate_segments_against_region(legal, region_polygon=l_poly)
        self.assertTrue(res_ok.ok)

    def test_machine_z_limit_and_illegal_segments(self):
        # Z < -55.5 mm 必须拒绝
        bad_z = [mt_job.JobSegment(0, 0, -55600, 5000, 0)]
        res = mt_job.validate_segments_against_region(bad_z)
        self.assertFalse(res.ok)

        # 带光 Z 移动必须拒绝
        bad_lz = [mt_job.JobSegment(0, 0, -5000, 5000, 300)]
        self.assertFalse(mt_job.validate_segments_against_region(bad_lz).ok)

        # 3D 联动必须拒绝
        bad_3d = [mt_job.JobSegment(10000, 0, -5000, 5000, 0)]
        self.assertFalse(mt_job.validate_segments_against_region(bad_3d).ok)

    def test_calibration_height_and_region_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "calib.json"
            cal = calibration.CalibrationManager(path=p)
            # 厚度推算 + 焦距偏置 + Z 钳位
            cal.set_bed_reference(-55.5)
            cal.set_focal_offset(8.0)
            h = cal.set_manual_thickness(3.0)
            self.assertAlmostEqual(h["z_focus_mm"], -44.5, places=2)

            # 自动探针记录
            h2 = cal.record_probe_result(-50.0)
            self.assertAlmostEqual(h2["z_focus_mm"], -42.0, places=2)

            # 矩形标定 + 治具模板保存与重新加载
            reg = cal.commit_region(points=[[20, 20], [180, 120]], kind="rect", inset_mm=1.0)
            self.assertTrue(reg["enabled"])
            self.assertEqual(len(reg["polygon"]), 4)
            cal.save_preset("3mm治具")

            cal2 = calibration.CalibrationManager(path=p)
            self.assertEqual(cal2.get_region_hash(), reg["region_hash"])
            self.assertIn("3mm治具", cal2.snapshot()["region"]["presets"])


if __name__ == "__main__":
    unittest.main()
