"""MT-Laser 云端完整切片与图片转换自动化单测（全轴向 X/Y/45°/135°/交叉45°、矢量混合、转线雕/排线/先勾后涂）。"""
from __future__ import annotations

import base64
import io
import sys
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, ImageDraw

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "web"
for p in (str(WEB_ROOT / "server"), str(REPO_ROOT), str(REPO_ROOT / "rdk_x5")):
    if p not in sys.path:
        sys.path.insert(0, p)

from mt_laser_device.mt_job import read_mtjob_meta  # noqa: E402
from app import CloudWebServer  # noqa: E402
import web_slicer  # noqa: E402


def _make_sample_drawing_data_url() -> str:
    """生成带深黑轮廓与中灰阴影的合成测试图（模拟线稿+阴影插画）。"""
    im = Image.new("RGBA", (120, 120), (255, 255, 255, 0))
    draw = ImageDraw.Draw(im)
    # 浅灰阴影圆
    draw.ellipse((24, 24, 96, 96), fill=(150, 150, 150, 255))
    # 深黑粗轮廓框与对角线
    draw.rectangle((14, 14, 106, 106), outline=(15, 15, 15, 255), width=4)
    draw.line((20, 60, 100, 60), fill=(10, 10, 10, 255), width=4)
    draw.line((60, 20, 60, 100), fill=(10, 10, 10, 255), width=4)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


class TestWebSlicerAllAxesAndMixedVector(unittest.TestCase):
    def setUp(self) -> None:
        self.img_url = _make_sample_drawing_data_url()
        self.fence = [[10.0, 10.0], [260.0, 10.0], [260.0, 170.0], [10.0, 170.0]]

    def test_all_five_scan_axes_preserved_in_mtjob(self) -> None:
        for axis in ("x", "y", "d45", "d135", "cross45"):
            proj = {
                "objects": [
                    {
                        "id": "ras_1",
                        "kind": "raster",
                        "name": f"img_{axis}",
                        "x": 35.0,
                        "y": 35.0,
                        "w": 30.0,
                        "h": 30.0,
                        "rotation": 0,
                        "cropBox": [0, 0, 1, 1],
                        "rasterDataUrl": self.img_url,
                        "rasterParams": {
                            "power": 420,
                            "speed": 40.0,
                            "mode": "grayscale_256",
                            "gamma": 1.1,
                            "dotGain": 10,
                            "sharpen": 0.2,
                            "preserveNativeRes": True,
                            "islandMode": False,
                            "lineInterval": 0.25,
                            "overscan": 5.0,
                            "backlash": 0.0,
                            "scanAxis": axis,
                            "bidirectional": False,
                        },
                    }
                ]
            }
            raw, meta = web_slicer.slice_web_project_to_mtjob(
                proj,
                name=f"test_{axis}",
                material="瓦楞纸板 (3mm)",
                thickness_mm=3.0,
                region_polygon=self.fence,
            )
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / f"{axis}.mtjob"
                p.write_bytes(raw)
                verified = read_mtjob_meta(p, verify_sha256=True)
                self.assertEqual(verified["raster_cfg"]["scan_axis"], axis)
                self.assertGreater(verified["total_raster_rows"], 10)
                if axis == "cross45":
                    self.assertGreater(int(verified["raster_cfg"].get("pass1_rows", 0)), 5)

    def test_mixed_diagonal_raster_and_multipass_vector_cut(self) -> None:
        proj = {
            "objects": [
                {
                    "id": "ras_1",
                    "kind": "raster",
                    "name": "底图",
                    "x": 40.0,
                    "y": 40.0,
                    "w": 28.0,
                    "h": 28.0,
                    "rotation": 0,
                    "rasterDataUrl": self.img_url,
                    "rasterParams": {
                        "power": 380,
                        "speed": 45.0,
                        "mode": "grayscale_256",
                        "lineInterval": 0.25,
                        "overscan": 5.0,
                        "scanAxis": "d45",
                        "bidirectional": False,
                    },
                },
                {
                    "id": "vec_1",
                    "kind": "vector",
                    "name": "外框切割",
                    "x": 38.0,
                    "y": 38.0,
                    "w": 32.0,
                    "h": 32.0,
                    "rotation": 0,
                    "processType": "through_cut",
                    "power": 900,
                    "minPower": 0,
                    "speed": 6.0,
                    "passes": 2,
                    "zStep": 1.0,
                    "paths": [{"closed": True, "points": [[0, 0], [32, 0], [32, 32], [0, 32], [0, 0]]}],
                },
            ]
        }
        raw, meta = web_slicer.slice_web_project_to_mtjob(
            proj,
            name="mixed_d45_cut",
            material="瓦楞纸板 (3mm)",
            thickness_mm=3.0,
            region_polygon=self.fence,
        )
        self.assertEqual(meta["raster_cfg"]["scan_axis"], "d45")
        self.assertGreater(meta["total_raster_rows"], 10)
        self.assertGreaterEqual(meta["total_segments"], 10)
        self.assertEqual(meta["passes"], 2)


class TestWebImageConversionEndpoints(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(web_root=WEB_ROOT, db_path=tmp / "img.db", uploads_dir=tmp / "uploads")
        self.srv.db.upsert_user("usr", "Pass!123", "user", "用户")
        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.client = TestClient(self.server)
        await self.client.start_server()
        r = await self.client.post("/api/v1/auth/login", json={"username": "usr", "password": "Pass!123"})
        self.assertEqual(r.status, 200)
        self.img_url = _make_sample_drawing_data_url()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await self.server.close()
        self._tmp.cleanup()

    async def test_vectorize_cross_hatch_hybrid_and_large_order_json(self) -> None:
        # 1. 转线雕（中心线 + 双边轮廓）
        r = await self.client.post(
            "/api/v1/image/vectorize",
            json={"image_data_url": self.img_url, "width_mm": 50.0, "height_mm": 50.0, "mode": "centerline", "threshold_mode": "manual", "manual_threshold": 90},
        )
        self.assertEqual(r.status, 200)
        vec = await r.json()
        self.assertTrue(vec["ok"])
        self.assertGreaterEqual(len(vec["paths"]), 1)
        self.assertGreater(float(vec["stats"].get("total_length_mm", 0)), 40.0)

        r_out = await self.client.post(
            "/api/v1/image/vectorize",
            json={"image_data_url": self.img_url, "width_mm": 50.0, "height_mm": 50.0, "mode": "outline"},
        )
        self.assertEqual(r_out.status, 200)
        vout = await r_out.json()
        self.assertTrue(vout["ok"])
        self.assertGreaterEqual(len(vout["paths"]), 1)

        # 2. 45° 艺术排线
        r = await self.client.post(
            "/api/v1/image/cross_hatch",
            json={"image_data_url": self.img_url, "width_mm": 50.0, "height_mm": 50.0, "base_spacing_mm": 0.4, "levels": 4},
        )
        self.assertEqual(r.status, 200)
        hatch = await r.json()
        self.assertTrue(hatch["ok"])
        self.assertGreater(len(hatch["paths"]), 20)

        # 3. 先勾后涂
        r = await self.client.post(
            "/api/v1/image/hybrid_comic",
            json={"image_data_url": self.img_url, "width_mm": 50.0, "height_mm": 50.0, "fill_mode": "raster"},
        )
        self.assertEqual(r.status, 200)
        hyb = await r.json()
        self.assertTrue(hyb["ok"])
        self.assertGreater(len(hyb["outline_paths"]), 0)
        self.assertTrue(hyb["fill_image_data_url"].startswith("data:image/png;base64,"))

        # 4. 超 500 KB 的大工程 JSON 下单不应被数据库截断损坏
        big_pad = "A" * 620_000
        ord_r = await self.client.post(
            "/api/v1/orders",
            json={
                "title": "大工程防截断校验",
                "material": "3mm 椴木板",
                "thickness_mm": 3.0,
                "object_count": 1,
                "project": {"objects": [{"id": "v1", "kind": "vector", "name": "排线", "paths": hatch["paths"], "pad": big_pad}]},
            },
        )
        self.assertEqual(ord_r.status, 201)
        oid = (await ord_r.json())["order"]["order_id"]
        det = await self.client.get(f"/api/v1/orders/{oid}")
        self.assertEqual(det.status, 200)
        got = (await det.json())["order"]
        self.assertEqual(len(got["project"]["objects"][0]["pad"]), 620_000)


if __name__ == "__main__":
    unittest.main()
