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
        self.srv.db.upsert_user("adm", "Admin!123", "admin", "管理员")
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

    async def test_slice_preview_endpoint_returns_burn_and_toolpath_pngs(self) -> None:
        """验证网页端 /api/v1/slice/preview 返回真实双视图 PNG（烧灼放大图 + 全幅刀路图）与精确围栏校验。"""
        # 1. 未登录匿名客户端必须 401
        import aiohttp
        async with aiohttp.ClientSession() as anon_sess:
            async with anon_sess.post(self.server.make_url("/api/v1/slice/preview"), json={"objects": []}) as r_unauth:
                self.assertEqual(r_unauth.status, 401)

        # 2. 已登录普通用户提交 45°斜扫256级位图 + 外框切割矢量混合工程

        project = {
            "name": "测试杯垫预览.mtjob",
            "material": "3mm 椴木板",
            "z_policy": {"mode": "manual_thickness", "thickness_mm": 3.0},
            "objects": [
                {
                    "id": "r_prev",
                    "kind": "raster",
                    "name": "测试位图",
                    "x": 40.0,
                    "y": 40.0,
                    "w": 36.0,
                    "h": 36.0,
                    "rotation": 0.0,
                    "rasterDataUrl": self.img_url,
                    "rasterParams": {
                        "mode": "grayscale_256",
                        "scanAxis": "d45",
                        "lineInterval": 0.25,
                        "power": 420,
                        "speed": 45.0,
                        "overscan": 4.0,
                    },
                },
                {
                    "id": "v_cut",
                    "kind": "vector",
                    "name": "外框切割",
                    "x": 38.0,
                    "y": 38.0,
                    "w": 40.0,
                    "h": 40.0,
                    "processType": "through_cut",
                    "power": 920,
                    "speed": 10.0,
                    "passes": 2,
                    "paths": [{"closed": True, "points": [[0, 0], [40, 0], [40, 40], [0, 40], [0, 0]]}],
                },
            ],
        }
        fence = [[20.0, 20.0], [200.0, 20.0], [200.0, 150.0], [20.0, 150.0]]
        resp = await self.client.post(
            "/api/v1/slice/preview",
            json={"project": project, "region_polygon": fence, "material": "3mm 椴木板", "thickness_mm": 3.0},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["burn_preview_data_url"].startswith("data:image/jpeg;base64,"))
        self.assertTrue(data["toolpath_preview_data_url"].startswith("data:image/png;base64,"))
        burn_bytes = base64.b64decode(data["burn_preview_data_url"].split(",", 1)[1])
        path_bytes = base64.b64decode(data["toolpath_preview_data_url"].split(",", 1)[1])
        self.assertTrue(burn_bytes.startswith(b"\xff\xd8"))
        self.assertLess(len(burn_bytes), 150_000)
        self.assertTrue(path_bytes.startswith(b"\x89PNG"))

        meta = data["meta"]
        self.assertEqual(meta["scan_axis"], "d45")
        self.assertGreater(meta["total_raster_rows"], 10)
        self.assertGreater(meta["total_segments"], 4)
        self.assertTrue(meta["validation_ok"])

        # 3. 同步校验 /api/v1/slice/export_mtjob 直接导出合法可验签 .mtjob 二进制切片包
        async with aiohttp.ClientSession() as anon_sess:
            async with anon_sess.post(self.server.make_url("/api/v1/slice/export_mtjob"), json={"objects": []}) as r_u2:
                self.assertEqual(r_u2.status, 401)

        r_empty = await self.client.post("/api/v1/slice/export_mtjob", json={"objects": []})
        self.assertEqual(r_empty.status, 400)

        r_exp = await self.client.post(
            "/api/v1/slice/export_mtjob",
            json={"project": project, "region_polygon": fence, "material": "3mm 椴木板", "thickness_mm": 3.0},
        )
        self.assertEqual(r_exp.status, 200)
        self.assertIn(".mtjob", r_exp.headers.get("Content-Disposition", ""))
        self.assertGreater(int(r_exp.headers.get("X-Mtjob-Raster-Rows", "0")), 10)
        self.assertGreater(int(r_exp.headers.get("X-Mtjob-Segments", "0")), 4)
        raw_mtjob = await r_exp.read()
        self.assertTrue(raw_mtjob.startswith(b"PK"))
        with tempfile.TemporaryDirectory() as td:
            p_out = Path(td) / "exported.mtjob"
            p_out.write_bytes(raw_mtjob)
            m_exp = read_mtjob_meta(p_out, verify_sha256=True)
            self.assertEqual(m_exp["raster_cfg"]["scan_axis"], "d45")
            self.assertGreater(m_exp["total_raster_rows"], 10)
            self.assertGreater(m_exp["total_segments"], 4)
        self.assertGreater(meta["est_seconds"], 1.0)
        self.assertGreaterEqual(meta["bounds"]["width_mm"], 35.0)

        # 3. 越界对象依然返回可视切片预览图，但 validation_ok 必须为 False 以警示用户
        tight_fence = [[100.0, 100.0], [160.0, 100.0], [160.0, 150.0], [100.0, 150.0]]
        resp_oob = await self.client.post(
            "/api/v1/slice/preview",
            json={"project": project, "region_polygon": tight_fence},
        )
        self.assertEqual(resp_oob.status, 200)
        oob_data = await resp_oob.json()
        self.assertTrue(oob_data["ok"])
        self.assertFalse(oob_data["meta"]["validation_ok"])
        self.assertTrue(oob_data["burn_preview_data_url"].startswith("data:image/jpeg;base64,"))

    async def test_slice_preview_tolerates_blank_or_nan_numeric_fields(self) -> None:
        """验证前端输入框临时留空/NaN 时后端切片预览安全回退默认值，不返回 400。"""
        project = {
            "name": "空参数防呆测试",
            "material": "3mm 椴木板",
            "z_policy": {"mode": "manual_thickness", "thickness_mm": ""},
            "objects": [
                {
                    "id": "r_blank",
                    "kind": "raster",
                    "name": "空参位图",
                    "x": "",
                    "y": None,
                    "w": "30",
                    "h": "30",
                    "rotation": "nan",
                    "rasterDataUrl": self.img_url,
                    "rasterParams": {
                        "mode": "grayscale_256",
                        "scanAxis": "d45",
                        "lineInterval": "",
                        "power": "",
                        "speed": None,
                        "overscan": "NaN",
                    },
                }
            ],
        }
        resp = await self.client.post(
            "/api/v1/slice/preview",
            json={"project": project, "material": "3mm 椴木板", "thickness_mm": ""},
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["burn_preview_data_url"].startswith("data:image/jpeg;base64,"))

    async def test_slice_preview_pure_vector_and_pure_raster_objects(self) -> None:
        """回归验证：纯矢量画布（无位图对象）与纯位图画布（无矢量对象）切片预览均不触发 NoneType len() 异常。"""
        pure_vec = {
            "name": "纯矢量矩形切割",
            "material": "3mm 椴木板",
            "objects": [
                {
                    "id": "v_only",
                    "kind": "vector",
                    "name": "外框",
                    "x": 40.0,
                    "y": 40.0,
                    "w": 50.0,
                    "h": 35.0,
                    "processType": "through_cut",
                    "power": 900,
                    "speed": 10.0,
                    "passes": 1,
                    "paths": [{"closed": True, "points": [[0, 0], [50, 0], [50, 35], [0, 35], [0, 0]]}],
                }
            ],
        }
        r_vec = await self.client.post("/api/v1/slice/preview", json={"project": pure_vec})
        self.assertEqual(r_vec.status, 200)
        d_vec = await r_vec.json()
        self.assertTrue(d_vec["ok"])
        self.assertEqual(d_vec["meta"]["total_raster_rows"], 0)
        self.assertGreaterEqual(d_vec["meta"]["total_segments"], 4)
        self.assertTrue(d_vec["burn_preview_data_url"].startswith("data:image/jpeg;base64,"))
        self.assertTrue(d_vec["toolpath_preview_data_url"].startswith("data:image/png;base64,"))

        pure_ras = {
            "name": "纯位图雕刻",
            "material": "3mm 椴木板",
            "objects": [
                {
                    "id": "r_only",
                    "kind": "raster",
                    "name": "位图",
                    "x": 40.0,
                    "y": 40.0,
                    "w": 30.0,
                    "h": 30.0,
                    "rasterDataUrl": self.img_url,
                    "rasterParams": {"mode": "grayscale_256", "scanAxis": "d45", "lineInterval": 0.25, "power": 400, "speed": 40.0},
                }
            ],
        }
        r_ras = await self.client.post("/api/v1/slice/preview", json={"project": pure_ras})
        self.assertEqual(r_ras.status, 200)
        d_ras = await r_ras.json()
        self.assertTrue(d_ras["ok"])
        self.assertGreater(d_ras["meta"]["total_raster_rows"], 10)
        self.assertEqual(d_ras["meta"]["total_segments"], 0)

    async def test_import_mtjob_inspect_upload_and_order_flow(self) -> None:
        """端到端验证导入 .mtjob 切片文件：解析双视图预览、坏包拦截、围栏拦截、管理员直传与用户下单审核直发。"""
        import aiohttp

        # 构造一份合法的混合工艺 .mtjob 二进制包（位于 X∈[40..90], Y∈[40..75]）
        proj = {
            "name": "吊牌极速导入测试",
            "material": "瓦楞纸板 (3mm)",
            "objects": [
                {
                    "id": "v_outline",
                    "kind": "vector",
                    "name": "勾线",
                    "x": 40.0,
                    "y": 40.0,
                    "w": 50.0,
                    "h": 35.0,
                    "processType": "vector_engrave",
                    "power": 700,
                    "speed": 80.0,
                    "passes": 1,
                    "paths": [{"closed": True, "points": [[4, 4], [46, 4], [46, 31], [4, 31], [4, 4]]}],
                },
                {
                    "id": "v_cut",
                    "kind": "vector",
                    "name": "外框5遍切割",
                    "x": 40.0,
                    "y": 40.0,
                    "w": 50.0,
                    "h": 35.0,
                    "processType": "through_cut",
                    "power": 850,
                    "speed": 10.0,
                    "passes": 5,
                    "zStep": 0.3,
                    "paths": [{"closed": True, "points": [[0, 0], [50, 0], [50, 35], [0, 35], [0, 0]]}],
                },
            ],
        }
        mtjob_bytes, _ = web_slicer.slice_web_project_to_mtjob(
            proj, name="吊牌极速导入测试", material="瓦楞纸板 (3mm)", thickness_mm=3.0
        )

        # 1. 未登录访问 /api/v1/slice/inspect_mtjob 必须 401
        async with aiohttp.ClientSession() as anon_sess:
            async with anon_sess.post(
                self.server.make_url("/api/v1/slice/inspect_mtjob?filename=test.mtjob"),
                data=mtjob_bytes,
                headers={"Content-Type": "application/octet-stream"},
            ) as r_anon:
                self.assertEqual(r_anon.status, 401)

        # 2. 损坏/伪造 .mtjob 必须被 422 严格拦截
        r_bad = await self.client.post(
            "/api/v1/slice/inspect_mtjob?filename=broken.mtjob",
            data=b"NOT_A_VALID_MTJOB_ARCHIVE_CONTENT_AT_ALL_0123456789" * 4,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(r_bad.status, 422)

        # 3. 已登录用户导入合法 .mtjob，实时获取双视图高清预览 + 完整工艺元数据
        r_ins = await self.client.post(
            "/api/v1/slice/inspect_mtjob?filename=tag_5pass.mtjob",
            data=mtjob_bytes,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(r_ins.status, 200)
        ins_data = await r_ins.json()
        self.assertTrue(ins_data["ok"])
        self.assertTrue(ins_data["burn_preview_data_url"].startswith("data:image/jpeg;base64,"))
        self.assertTrue(ins_data["toolpath_preview_data_url"].startswith("data:image/png;base64,"))
        meta = ins_data["meta"]
        self.assertEqual(meta["source"], "imported_mtjob")
        self.assertTrue(meta["sha256_verified"])
        self.assertTrue(meta["validation_ok"])
        self.assertEqual(meta["passes"], 5)
        self.assertGreater(meta["total_segments"], 20)
        self.assertIn("700‰ @ 80mm/s", meta["process_summary"])
        self.assertIn("850‰ @ 10mm/s", meta["process_summary"])

        # 4. 用户直接以导入 .mtjob 方式提交打印订单，文件独立落盘至 uploads/orders/
        r_ord = await self.client.post(
            "/api/v1/orders",
            json={
                "title": "吊牌5遍切片工单",
                "notes": "导入切片直打",
                "mtjob_b64": base64.b64encode(mtjob_bytes).decode("ascii"),
                "mtjob_filename": "tag_5pass.mtjob",
                "preview_data_url": ins_data["burn_preview_data_url"],
            },
        )
        self.assertEqual(r_ord.status, 201)
        ord_obj = (await r_ord.json())["order"]
        oid = ord_obj["order_id"]
        det = await self.client.get(f"/api/v1/orders/{oid}")
        self.assertEqual(det.status, 200)
        full_ord = (await det.json())["order"]
        self.assertEqual(full_ord["project"]["kind"], "mtjob_package")
        stored_name = full_ord["project"]["mtjob_stored_file"]
        stored_path = self.srv.uploads_dir / "orders" / stored_name
        self.assertTrue(stored_path.is_file())
        self.assertEqual(stored_path.read_bytes(), mtjob_bytes)

        # 5. 切片预览接口同样无缝支持已存 mtjob_package 订单
        r_oprev = await self.client.post("/api/v1/slice/preview", json={"project": full_ord["project"]})
        self.assertEqual(r_oprev.status, 200)
        oprev_data = await r_oprev.json()
        self.assertTrue(oprev_data["ok"])
        self.assertEqual(oprev_data["meta"]["passes"], 5)

        # 6. 管理员端测试：设置收紧围栏时上传越界 .mtjob 被 422 拦截；清除围栏后上传直接入队且保留真实段数
        r_admin = await self.client.post("/api/v1/auth/login", json={"username": "adm", "password": "Admin!123"})
        self.assertEqual(r_admin.status, 200)
        self.srv.vdev.set_region([[140.0, 100.0], [220.0, 100.0], [220.0, 160.0], [140.0, 160.0]])
        r_oob_up = await self.client.post(
            "/api/v1/jobs?filename=tag_5pass.mtjob&auto_start=false",
            data=mtjob_bytes,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(r_oob_up.status, 422)

        self.srv.vdev.set_region(None)
        r_ok_up = await self.client.post(
            "/api/v1/jobs?filename=tag_5pass.mtjob&auto_start=false",
            data=mtjob_bytes,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(r_ok_up.status, 200)
        up_data = await r_ok_up.json()
        self.assertTrue(up_data["ok"])
        self.assertEqual(up_data["slice_meta"]["total_segments"], meta["total_segments"])

        # 7. 管理员审批普通用户提交的 .mtjob 切片订单：桥接在线时必须原样直发原二进制字节，绝不二次重新切片
        captured: list[dict] = []
        orig_online = self.srv._bridge_is_online
        orig_rpc = self.srv._bridge_rpc
        try:
            self.srv._bridge_is_online = lambda _did=None: True

            async def _fake_rpc(method, params=None, timeout_s=15.0, device_id=None):
                captured.append({"method": method, "params": params, "device_id": device_id})
                return {"ok": True, "data": {"ok": True, "job_id": "rdk_direct_1", "auto_started": True, "auto_reason": ""}}

            self.srv._bridge_rpc = _fake_rpc
            r_app = await self.client.post(f"/api/v1/orders/{oid}/approve", json={"auto_start": True, "review_note": "切片核验放行"})
            self.assertEqual(r_app.status, 200)
            app_data = await r_app.json()
            self.assertTrue(app_data["ok"])
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["method"], "job_upload_b64")
            sent_raw = base64.b64decode(captured[0]["params"]["data_b64"])
            self.assertEqual(sent_raw, mtjob_bytes, "审批 .mtjob 切片工单必须原字节直发，不得重复切片篡改")
        finally:
            self.srv._bridge_is_online = orig_online
            self.srv._bridge_rpc = orig_rpc

    async def test_import_mtjob_live_parameter_overrides_and_hole_first_repack(self) -> None:
        """验证导入 .mtjob 实时参数调节：修改雕刻功率/速度/底限、切割遍数/Z下沉、XY平移及强制先开孔再切外框。"""
        import json
        from urllib.parse import quote
        from mt_laser_device import mt_job as mtj

        # 构造含雕刻勾线 + 内部挂孔 + 外部轮廓的 .mtjob（外框故意排在内孔前，3遍切割）
        proj = {
            "name": "调参测试吊牌",
            "material": "3mm 椴木板",
            "objects": [
                {
                    "id": "eng_1",
                    "kind": "vector",
                    "x": 40.0,
                    "y": 40.0,
                    "w": 60.0,
                    "h": 40.0,
                    "processType": "vector_engrave",
                    "power": 700,
                    "minPower": 0,
                    "speed": 80.0,
                    "passes": 1,
                    "paths": [{"closed": False, "points": [[15, 10], [50, 10], [50, 30]]}],
                },
                {
                    "id": "cut_1",
                    "kind": "vector",
                    "x": 40.0,
                    "y": 40.0,
                    "w": 60.0,
                    "h": 40.0,
                    "processType": "through_cut",
                    "power": 850,
                    "minPower": 0,
                    "speed": 10.0,
                    "passes": 3,
                    "zStep": 0.2,
                    "paths": [
                        {"closed": True, "points": [[0, 0], [60, 0], [60, 40], [0, 40], [0, 0]]},
                        {"closed": True, "points": [[5, 17], [10, 17], [10, 22], [5, 22], [5, 17]]},
                    ],
                },
            ],
        }
        orig_bytes, _ = web_slicer.slice_web_project_to_mtjob(proj, name="调参测试吊牌", material="3mm 椴木板", thickness_mm=3.0)

        # 1. 初次解析应自动回显真实可调参数 editable_params
        r0 = await self.client.post(
            "/api/v1/slice/inspect_mtjob?filename=tune.mtjob",
            data=orig_bytes,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(r0.status, 200)
        d0 = await r0.json()
        ep = d0["editable_params"]
        self.assertTrue(ep["has_engrave"] and ep["has_cut"])
        self.assertEqual(ep["engrave_power"], 700)
        self.assertEqual(ep["engrave_speed"], 80.0)
        self.assertEqual(ep["cut_power"], 850)
        self.assertEqual(ep["cut_passes"], 3)

        # 2. 用户实时调参：雕刻 760‰ @ 50mm/s (底限 280‰)，切割 900‰ @ 8mm/s × 6遍 + 下沉 0.35mm + 先孔后框 + ΔX=+12mm
        ov = {
            "engrave_power": 760,
            "engrave_speed": 50.0,
            "engrave_min_power": 280,
            "cut_power": 900,
            "cut_speed": 8.0,
            "cut_min_power": 100,
            "cut_passes": 6,
            "cut_z_step": 0.35,
            "cut_holes_first": True,
            "thickness_mm": 3.5,
            "offset_x_mm": 12.0,
            "offset_y_mm": 5.0,
        }
        q_ov = quote(json.dumps(ov))
        r_ins = await self.client.post(
            f"/api/v1/slice/inspect_mtjob?filename=tune.mtjob&overrides={q_ov}",
            data=orig_bytes,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(r_ins.status, 200)
        d_ins = await r_ins.json()
        self.assertTrue(d_ins["ok"] and d_ins["meta"]["validation_ok"])
        self.assertEqual(d_ins["meta"]["passes"], 6)
        self.assertAlmostEqual(d_ins["meta"]["bounds"]["min_x"], 52.0, places=1)
        self.assertAlmostEqual(d_ins["meta"]["bounds"]["min_y"], 45.0, places=1)
        self.assertIn("760‰ @ 50mm/s(底280‰)", d_ins["meta"]["process_summary"])
        self.assertIn("900‰ @ 8mm/s(底100‰)", d_ins["meta"]["process_summary"])

        # 3. 下载调参后 .mtjob 并解包逐段核查 SHA-256、雕刻底限、以及先切完挂孔全部 6 遍再切外框 6 遍
        r_dl = await self.client.post(
            f"/api/v1/slice/repack_mtjob?filename=tune.mtjob&overrides={q_ov}",
            data=orig_bytes,
            headers={"Content-Type": "application/octet-stream"},
        )
        self.assertEqual(r_dl.status, 200)
        tuned_bytes = await r_dl.read()
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "tuned.mtjob"
            p.write_bytes(tuned_bytes)
            meta = mtj.read_mtjob_meta(p, verify_sha256=True)
            self.assertEqual(meta["passes"], 6)
            self.assertAlmostEqual(meta["z_policy"]["thickness_mm"], 3.5, places=1)
            segs = [s for _, s in mtj.iter_mtjob_segments(p)]
        eng_segs = [s for s in segs if s.laser_permille == 760]
        cut_segs = [s for s in segs if s.laser_permille == 900]
        self.assertGreaterEqual(len(eng_segs), 2)
        self.assertTrue(all(s.min_power_permille == 280 for s in eng_segs))
        self.assertEqual(len(cut_segs), 4 * 6 + 4 * 6)
        # 前 24 段必须全部在平移后的内孔内 (x ∈ [57..62])，后 24 段才切平移后的外框 (max_x = 112)
        self.assertTrue(all(s.x_mm <= 62.1 for s in cut_segs[:24]))
        self.assertTrue(any(s.x_mm >= 111.9 for s in cut_segs[24:]))
        # 重打包后 meta.min_power_permille 必须同步更新为非零最小底限 (100)，绝不残留旧值 0
        self.assertEqual(meta["min_power_permille"], 100)

    async def test_repack_raster_power_syncs_max_permille_and_telemetry_laser_scaling(self) -> None:
        """回归验证：光栅 .mtjob 重打包调功率同步更新 max_permille；遥测 LASER<=100‰ 正确按千分比除以 10 显示而非放大 10 倍。"""
        import tempfile
        from pathlib import Path
        from mt_laser_device import mt_job as mtj

        ras_proj = {
            "name": "纯光栅功率调参回归",
            "material": "3mm 椴木板",
            "objects": [
                {
                    "id": "r1",
                    "kind": "raster",
                    "name": "光栅图",
                    "x": 40.0,
                    "y": 40.0,
                    "w": 25.0,
                    "h": 25.0,
                    "rasterDataUrl": self.img_url,
                    "rasterParams": {"mode": "grayscale_256", "scanAxis": "d45", "lineInterval": 0.25, "power": 380, "speed": 45.0},
                }
            ],
        }
        orig_ras_bytes, _ = web_slicer.slice_web_project_to_mtjob(ras_proj, name="光栅调参", material="3mm 椴木板", thickness_mm=3.0)
        new_ras_bytes, ras_info = web_slicer.repack_mtjob_bytes(
            orig_ras_bytes,
            overrides={"raster_power": 720, "raster_speed": 60.0},
            filename="ras_tune.mtjob",
            render_previews=False,
        )
        self.assertEqual(ras_info["editable_params"]["raster_power"], 720)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ras_tuned.mtjob"
            p.write_bytes(new_ras_bytes)
            rmeta = mtj.read_mtjob_meta(p, verify_sha256=True)
        self.assertEqual(rmeta["raster_cfg"]["max_permille"], 720)

        # 验证后端遥测解析：90‰ -> 9.0%（绝不误显 90.0%），800‰ -> 80.0%
        pts_low = self.srv._build_drill_synthetic_points({"device": {"telemetry": {"LASER": "90", "TEMP": "20.0"}}}, 1000.0)
        pts_hi = self.srv._build_drill_synthetic_points({"device": {"telemetry": {"LASER": "800", "TEMP": "20.0"}}}, 1000.0)
        self.assertEqual(pts_low[0]["laser_pct"], 9.0)
        self.assertEqual(pts_hi[0]["laser_pct"], 80.0)


if __name__ == "__main__":
    unittest.main()
