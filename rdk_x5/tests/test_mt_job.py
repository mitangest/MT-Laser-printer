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
        # Z = -56.0 mm 合法，Z < -56.0 mm 必须拒绝
        ok_z = [mt_job.JobSegment(0, 0, -56000, 5000, 0)]
        self.assertTrue(mt_job.validate_segments_against_region(ok_z).ok)
        bad_z = [mt_job.JobSegment(0, 0, -56100, 5000, 0)]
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
            # 厚度推算 + 焦距偏置 + Z 钳位 (-56.0..0.0)
            cal.set_bed_reference(-56.0)
            cal.set_focal_offset(8.0)
            h = cal.set_manual_thickness(3.0)
            self.assertAlmostEqual(h["z_focus_mm"], -45.0, places=2)
            self.assertFalse(hasattr(cal, "run_auto_probe"))
            self.assertFalse(hasattr(cal, "record_probe_result"))

            # 矩形标定 + 治具模板保存与重新加载
            reg = cal.commit_region(points=[[20, 20], [180, 120]], kind="rect", inset_mm=1.0)
            self.assertTrue(reg["enabled"])
            self.assertEqual(len(reg["polygon"]), 4)
            cal.save_preset("3mm治具")

            cal2 = calibration.CalibrationManager(path=p)
            self.assertEqual(cal2.get_region_hash(), reg["region_hash"])
            self.assertIn("3mm治具", cal2.snapshot()["region"]["presets"])

            # 兼容历史 calibration.json 中的 mode=auto_probe 与旧 z_bed_mm=-51.6：自动迁移为 -56.0 空台板基准
            legacy_p = Path(tmp) / "legacy_calib.json"
            legacy_p.write_text(
                '{"height": {"mode": "auto_probe", "z_bed_mm": -51.6, "last_probe_z_mm": -42.0, "z_focus_mm": -42.0}}',
                encoding="utf-8",
            )
            cal_legacy = calibration.CalibrationManager(path=legacy_p)
            lh = cal_legacy.get_height_state()
            self.assertEqual(lh["mode"], "manual_direct")
            self.assertAlmostEqual(lh["z_bed_mm"], -56.0, places=2)
            # 即使历史存有非 -56.0 的 z_bed_mm，按板厚推算也必须固定从 -56.0 mm 开始
            th_h = cal_legacy.set_manual_thickness(4.0)
            self.assertAlmostEqual(th_h["z_bed_mm"], -56.0, places=2)
            self.assertAlmostEqual(th_h["z_focus_mm"], -52.0, places=2)
            self.assertNotIn("last_probe_z_mm", lh)
            self.assertAlmostEqual(lh["z_focus_mm"], -42.0, places=2)

    def test_raster_mtjob_pack_tamper_and_concave_oob(self):
        from mt_laser_device import protocol

        # 构造 1 行 4-bit 灰度（200 像素，必须触发 ENG_ROW + ENG_CONT 拆包）与 1 行 1-bit 二值
        gray_levels = [(i % 16) for i in range(200)]
        r1 = mt_job.RasterRow.from_levels(20000, 15000, 150, gray_levels, direction=0, fmt=mt_job.RASTER_FMT_GRAY4)
        r2 = mt_job.RasterRow.from_levels(20150, 15000, 150, [15, 0, 15, 15, 0, 0, 15, 0], direction=1, fmt=mt_job.RASTER_FMT_BINARY)
        pkts_gray = protocol.format_eng_row_packets(3, 1, r1)
        self.assertGreaterEqual(len(pkts_gray), 2)
        for p in pkts_gray:
            self.assertLessEqual(len(p), protocol.MAX_COMMAND)
            self.assertTrue(protocol.encode_command(1, p).startswith(b"@3,CMD,1,"))
        pkts_bin = protocol.format_eng_row_packets(3, 2, r2)
        self.assertEqual(len(pkts_bin), 1)
        self.assertIn(",B,B2", pkts_bin[0])

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "raster_only.mtjob"
            meta = mt_job.write_mtjob(
                pkg,
                {"name": "gray_photo"},
                segments=(),
                raster_rows=[r1, r2],
                raster_cfg={"rpm": 95, "max_permille": 280, "overscan_mm": 4.0, "backlash_mm": 0.25},
            )
            self.assertEqual(meta["total_segments"], 0)
            self.assertEqual(meta["total_raster_rows"], 2)
            self.assertEqual(meta["raster_cfg"]["rpm"], 95)
            loaded = mt_job.read_mtjob_meta(pkg, verify_sha256=True)
            self.assertEqual(loaded["raster_sha256"], meta["raster_sha256"])
            rows_back = list(mt_job.iter_mtjob_raster_rows(pkg))
            self.assertEqual(len(rows_back), 2)
            self.assertEqual(rows_back[0][1], r1)
            self.assertEqual(rows_back[1][1], r2)
            self.assertTrue(mt_job.read_mtjob_preview(pkg).startswith(b"\x89PNG"))

            # 篡改 raster_rows.bin 任意 1 字节必须触发 SHA256 拒绝
            tampered = Path(tmp) / "tampered_r.mtjob"
            with zipfile.ZipFile(pkg, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
                for name in zin.namelist():
                    raw = bytearray(zin.read(name))
                    if name == "raster_rows.bin":
                        raw[-1] ^= 0x0F
                    zout.writestr(name, bytes(raw))
            with self.assertRaises(mt_job.MtJobError):
                mt_job.read_mtjob_meta(tampered, verify_sha256=True)

        # 凹 L 形围栏必须拦截穿过凹口的光栅行
        l_poly = [[10.0, 10.0], [60.0, 10.0], [60.0, 60.0], [120.0, 60.0], [120.0, 120.0], [10.0, 120.0]]
        oob_row = mt_job.RasterRow.from_levels(30000, 40000, 1000, [15] * 40, direction=0, fmt=mt_job.RASTER_FMT_GRAY4)  # x=40..80 @ y=30 穿出凹口
        val_bad = mt_job.validate_raster_rows_against_region([oob_row], region_polygon=l_poly)
        self.assertFalse(val_bad.ok)
        self.assertGreater(val_bad.max_oob_mm, 15.0)
        ok_row = mt_job.RasterRow.from_levels(80000, 20000, 1000, [15] * 80, direction=0, fmt=mt_job.RASTER_FMT_GRAY4)  # x=20..100 @ y=80 全在 L 内
        val_ok = mt_job.validate_raster_rows_against_region([ok_row], region_polygon=l_poly)
        self.assertTrue(val_ok.ok)

    def test_raster_y_axis_pack_bounds_preview_and_concave_oob(self):
        from mt_laser_device import protocol

        # 1. ENG_BEGIN 编码：X 扫保持 7 参数向下兼容，Y/45°/135° 追加第 8 参数 ,1/,2/,3，非法值报错
        self.assertEqual(
            protocol.format_eng_begin(5, 100, 90, 300, 6000, 0, 0, scan_axis=0),
            "ENG_BEGIN=5,100,90,300,6000,0,0",
        )
        self.assertEqual(
            protocol.format_eng_begin(5, 100, 90, 300, 6000, 0, 0, scan_axis=1),
            "ENG_BEGIN=5,100,90,300,6000,0,0,1",
        )
        self.assertEqual(
            protocol.format_eng_begin(5, 100, 90, 300, 6000, 0, 0, scan_axis=2),
            "ENG_BEGIN=5,100,90,300,6000,0,0,2",
        )
        self.assertEqual(
            protocol.format_eng_begin(5, 100, 90, 300, 6000, 0, 0, scan_axis=3),
            "ENG_BEGIN=5,100,90,300,6000,0,0,3",
        )
        with self.assertRaises(ValueError):
            protocol.format_eng_begin(5, 100, 90, 300, 6000, 0, 0, scan_axis=4)

        # 2. Y 轴纵向列打包、包围盒计算与竖向预览图渲染
        c1 = mt_job.RasterRow.from_levels(20000, 30000, 500, [15] * 60, direction=0, fmt=mt_job.RASTER_FMT_GRAY4)  # x=30, y=20..50
        c2 = mt_job.RasterRow.from_levels(25000, 35000, 500, [10] * 40, direction=1, fmt=mt_job.RASTER_FMT_GRAY4)  # x=35, y=25..45
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "y_scan.mtjob"
            meta = mt_job.write_mtjob(
                pkg,
                {"name": "y_photo"},
                segments=(),
                raster_rows=[c1, c2],
                raster_cfg={"rpm": 75, "max_permille": 250, "overscan_mm": 6.0, "backlash_mm": 0.0, "scan_axis": "y"},
            )
            self.assertEqual(meta["raster_cfg"]["scan_axis"], "y")
            self.assertAlmostEqual(meta["bounds_mm"]["min_x"], 30.0, places=2)
            self.assertAlmostEqual(meta["bounds_mm"]["max_x"], 35.0, places=2)
            self.assertAlmostEqual(meta["bounds_mm"]["min_y"], 20.0, places=2)
            self.assertAlmostEqual(meta["bounds_mm"]["max_y"], 50.0, places=2)
            self.assertTrue(mt_job.read_mtjob_preview(pkg).startswith(b"\x89PNG"))

        # 3. 凹 L 型围栏与 180 mm 物理 Y 上限校验
        l_poly = [[10.0, 10.0], [60.0, 10.0], [60.0, 60.0], [120.0, 60.0], [120.0, 120.0], [10.0, 120.0]]
        oob_col = mt_job.RasterRow.from_levels(40000, 80000, 1000, [15] * 40, direction=0)  # x=80, y=40..80 穿入右上凹口
        val_oob = mt_job.validate_job_content((), [oob_col], region_polygon=l_poly, raster_cfg={"scan_axis": "y"})
        self.assertFalse(val_oob.ok)
        self.assertGreater(val_oob.max_oob_mm, 15.0)

        ok_col = mt_job.RasterRow.from_levels(20000, 30000, 1000, [15] * 80, direction=0)   # x=30, y=20..100 全在 L 内
        val_y_ok = mt_job.validate_job_content((), [ok_col], region_polygon=l_poly, raster_cfg={"scan_axis": "y"})
        self.assertTrue(val_y_ok.ok)

        tall_col = mt_job.RasterRow.from_levels(150000, 250000, 1000, [15] * 35, direction=0)  # y=150..185 > 180 mm 物理行程
        val_tall = mt_job.validate_raster_rows_against_region([tall_col], scan_axis="y")
        self.assertFalse(val_tall.ok)

    def test_raster_gray8_256_levels_even_hex_chunking_downgrade_and_preview(self):
        from mt_laser_device import protocol

        # 覆盖完整 0..255 全部 256 级灰度（256 像素，每像素 2 位十六进制共 512 字符，必须拆成多包且每包偶数字节对齐）
        levels = list(range(256))
        r8 = mt_job.RasterRow.from_levels(25000, 18000, 100, levels, direction=0, fmt=mt_job.RASTER_FMT_GRAY8)
        self.assertEqual(r8.fmt, mt_job.RASTER_FMT_GRAY8)
        self.assertEqual(len(r8.pixels), 256)
        self.assertEqual([r8.pixel_level(i) for i in (0, 1, 127, 128, 254, 255)], [0, 1, 127, 128, 254, 255])
        self.assertEqual(r8.pixel_level_255(137), 137)

        # 验证 ENG_ROW / ENG_CONT 拆包：每包 <= MAX_COMMAND，且十六进制段长度恒为偶数不劈裂单字节像素
        pkts = protocol.format_eng_row_packets(7, 1, r8)
        self.assertGreaterEqual(len(pkts), 4)
        reassembled = []
        for idx, pkt in enumerate(pkts):
            self.assertLessEqual(len(pkt), protocol.MAX_COMMAND)
            self.assertTrue(protocol.encode_command(1, pkt).startswith(b"@3,CMD,1,"))
            parts = pkt.split("=", 1)[1].split(",")
            hex_chunk = parts[8] if idx == 0 else parts[3]
            if idx == 0:
                self.assertEqual(parts[7], "8")
            self.assertEqual(len(hex_chunk) % 2, 0)
            reassembled.append(hex_chunk)
        self.assertEqual("".join(reassembled), r8.to_hex_string())

        # 验证旧固件自动降级到 4-bit GRAY4
        r4 = r8.to_gray4()
        self.assertEqual(r4.fmt, mt_job.RASTER_FMT_GRAY4)
        self.assertEqual(r4.npix, 256)
        self.assertEqual(r4.pixel_level(0), 0)
        self.assertEqual(r4.pixel_level(255), 15)
        self.assertTrue(7 <= r4.pixel_level(128) <= 8)

        # 验证 .mtjob 打包、预览 PNG 渲染与无损解包往返
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "gray8.mtjob"
            meta = mt_job.write_mtjob(
                pkg,
                {"name": "gray8_demo"},
                segments=(),
                raster_rows=[r8],
                raster_cfg={"rpm": 80, "max_permille": 320, "overscan_mm": 6.0, "gray_bits": 8},
            )
            self.assertEqual(meta["total_raster_rows"], 1)
            loaded = list(mt_job.iter_mtjob_raster_rows(pkg))
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0][1], r8)
            png = mt_job.read_mtjob_preview(pkg)
            self.assertIsNotNone(png)
            self.assertTrue(png.startswith(b"\x89PNG"))

    def test_raster_d45_d135_and_cross45_bounds_preview_and_oob(self):
        """验证 45° / 135° / 45°+135° 双遍交叉 256 级光栅的线段投影、包围盒、预览渲染与越界校验。"""
        # D45: 起点 (20, 30)，长 20 mm -> 终点 (34.142, 44.142)
        r45 = mt_job.RasterRow.from_levels(30000, 20000, 500, [100 + i for i in range(40)], direction=0, fmt=mt_job.RASTER_FMT_GRAY8)
        (sx, sy), (ex, ey) = r45.burn_segment_mm("d45")
        self.assertAlmostEqual(sx, 20.0, places=3)
        self.assertAlmostEqual(sy, 30.0, places=3)
        self.assertAlmostEqual(ex, 20.0 + 20.0 * mt_job.RASTER_DIAG_INV_SQRT2, places=3)
        self.assertAlmostEqual(ey, 30.0 + 20.0 * mt_job.RASTER_DIAG_INV_SQRT2, places=3)

        # D135: 起点 (20, 44.142)，长 20 mm -> 终点 (34.142, 30.0)
        r135 = mt_job.RasterRow.from_levels(44142, 20000, 500, [120 + i for i in range(40)], direction=1, fmt=mt_job.RASTER_FMT_GRAY8)
        (sx2, sy2), (ex2, ey2) = r135.burn_segment_mm("d135")
        self.assertAlmostEqual(ex2, 20.0 + 20.0 * mt_job.RASTER_DIAG_INV_SQRT2, places=3)
        self.assertAlmostEqual(ey2, 44.142 - 20.0 * mt_job.RASTER_DIAG_INV_SQRT2, places=2)

        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "cross45.mtjob"
            meta = mt_job.write_mtjob(
                pkg,
                {"name": "cross45_demo"},
                segments=(),
                raster_rows=[r45, r135],
                raster_cfg={
                    "rpm": 60,
                    "max_permille": 200,
                    "full_power_permille": 400,
                    "overscan_mm": 4.0,
                    "scan_axis": "cross45",
                    "pass1_rows": 1,
                },
            )
            self.assertEqual(meta["raster_cfg"]["scan_axis"], "cross45")
            self.assertEqual(meta["raster_cfg"]["pass1_rows"], 1)
            self.assertEqual(meta["raster_cfg"]["max_permille"], 200)
            self.assertAlmostEqual(meta["bounds_mm"]["min_x"], 20.0, places=2)
            self.assertAlmostEqual(meta["bounds_mm"]["max_x"], 34.142, places=2)
            self.assertAlmostEqual(meta["bounds_mm"]["min_y"], 30.0, places=2)
            self.assertAlmostEqual(meta["bounds_mm"]["max_y"], 44.142, places=2)
            self.assertTrue(mt_job.read_mtjob_preview(pkg).startswith(b"\x89PNG"))

        # 凹 L 型围栏越界识别（135° 斜线穿过右上凹口必须拒绝）
        l_poly = [[10.0, 10.0], [60.0, 10.0], [60.0, 60.0], [120.0, 60.0], [120.0, 120.0], [10.0, 120.0]]
        oob_135 = mt_job.RasterRow.from_levels(80000, 50000, 1000, [200] * 50, direction=0, fmt=mt_job.RASTER_FMT_GRAY8)
        val_bad = mt_job.validate_job_content((), [oob_135], region_polygon=l_poly, raster_cfg={"scan_axis": "d135"})
        self.assertFalse(val_bad.ok)
        self.assertGreater(val_bad.max_oob_mm, 5.0)

        # 物理行程越界识别（D135 向上冲出 Y<0 必须报错）
        oob_top = mt_job.RasterRow.from_levels(5000, 30000, 1000, [200] * 20, direction=0, fmt=mt_job.RASTER_FMT_GRAY8)
        val_top = mt_job.validate_raster_rows_against_region([oob_top], scan_axis="d135")
        self.assertFalse(val_top.ok)


if __name__ == "__main__":
    unittest.main()
