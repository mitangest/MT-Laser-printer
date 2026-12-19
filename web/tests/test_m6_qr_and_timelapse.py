"""M6 专项自动化测试：一机一码扫码重定向、纯本地 QR SVG 编码器、延时摄影云画廊与 RBAC 隔离。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from aiohttp.test_utils import TestClient, TestServer

WEB_ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = WEB_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import CloudWebServer  # noqa: E402


VALID_SAMPLE_MP4 = (
    b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isommp41"
    b"\x00\x00\x00\x08free\x00\x00\x00\x08mdat"
)


class TestM6QrAndTimelapse(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.srv = CloudWebServer(
            web_root=WEB_ROOT,
            db_path=tmp / "test_m6.db",
            uploads_dir=tmp / "uploads",
        )
        self.srv.db.upsert_user("adm_m6", "AdmPass!99", "admin", "M6管理员")
        self.srv.db.upsert_user("usr_alice", "UsrPass!11", "user", "测试用户A")
        self.srv.db.upsert_user("usr_bob", "UsrPass!22", "user", "测试用户B")

        self.server = TestServer(self.srv.build_app())
        await self.server.start_server()
        self.anon = TestClient(self.server)
        self.admin = TestClient(self.server)
        self.alice = TestClient(self.server)
        self.bob = TestClient(self.server)
        for c in (self.anon, self.admin, self.alice, self.bob):
            await c.start_server()

    async def asyncTearDown(self) -> None:
        for c in (self.anon, self.admin, self.alice, self.bob):
            await c.close()
        await self.server.close()
        self._tmp.cleanup()

    async def _login(self, client: TestClient, username: str, password: str) -> dict:
        resp = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status, 200)
        return await resp.json()

    def _sample_order_payload(self, title: str = "M6 扫码延时作品") -> dict:
        return {
            "title": title,
            "material": "3mm 椴木板",
            "thickness_mm": 3.0,
            "z_mode": "manual_thickness",
            "notes": "M6 自动化测试",
            "object_count": 1,
            "summary_text": "矢量×1 · 3mm 椴木板 (3.0mm)",
            "project": {
                "timelapse_enabled": True,
                "timelapse_interval_s": 5,
                "summary": {"rasterCount": 0, "vectorCount": 4},
                "objects": [{"id": "v1", "kind": "vector", "name": "矩形_1", "x": 30, "y": 30, "w": 40, "h": 30}],
            },
        }

    async def test_qr_scan_redirect_preserves_device_id_and_compat_no_query(self) -> None:
        """未登录扫码带 device_id 跳转 /?next=...；无 query 保持 302 -> / 兼容旧逻辑。"""
        r_qr = await self.anon.get("/user.html?device_id=mt-laser-ubuntu", allow_redirects=False)
        self.assertEqual(r_qr.status, 302)
        loc = urlparse(r_qr.headers["Location"])
        self.assertEqual(loc.path, "/")
        self.assertEqual(parse_qs(loc.query).get("next"), ["/user.html?device_id=mt-laser-ubuntu"])

        r_plain = await self.anon.get("/user.html", allow_redirects=False)
        self.assertEqual(r_plain.status, 302)
        self.assertEqual(r_plain.headers["Location"], "/")

        # 验证关键页面包含一机一码与延时画廊 DOM 元素
        admin_html = (WEB_ROOT / "admin.html").read_text(encoding="utf-8")
        user_html = (WEB_ROOT / "user.html").read_text(encoding="utf-8")
        for needle in ("btnOpenQrModal", "deviceQrModal", "qrSvgContainer", "qrTargetUrl", "btnDownloadQrSvg"):
            self.assertIn(needle, admin_html)
        for needle in ("qrBindBadge", "chkUserTimelapse", "timelapsePlayerModal", "timelapseVideoEl", "btnDownloadOrderTl"):
            self.assertIn(needle, user_html)

    async def test_bridge_timelapse_upload_validation_and_rbac_gallery(self) -> None:
        """验证延时摄影桥接上传鉴权/MP4魔数校验/按 order_id 或 job_id 关联，以及本人/管理员播放与越权 403。"""
        await self._login(self.admin, "adm_m6", "AdmPass!99")
        await self._login(self.alice, "usr_alice", "UsrPass!11")
        await self._login(self.bob, "usr_bob", "UsrPass!22")

        # 1. Alice 提交订单 1 并由管理员批准进入 printing
        r = await self.alice.post("/api/v1/orders", json=self._sample_order_payload("订单1"))
        self.assertEqual(r.status, 201)
        oid1 = (await r.json())["order"]["order_id"]
        r = await self.admin.post(f"/api/v1/orders/{oid1}/approve", json={"auto_start": True})
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["order"]["status"], "printing")

        bridge_tok = self.srv._get_bridge_token()

        # 2. 无令牌 / 错误令牌 -> 401
        r_no_tok = await self.anon.post(f"/api/v1/bridge/media/timelapse/{oid1}", data=VALID_SAMPLE_MP4)
        self.assertEqual(r_no_tok.status, 401)
        r_bad_tok = await self.anon.post(
            f"/api/v1/bridge/media/timelapse/{oid1}",
            data=VALID_SAMPLE_MP4,
            headers={"Authorization": "Bearer wrong_token"},
        )
        self.assertEqual(r_bad_tok.status, 401)

        # 3. 未知订单号 -> 404
        r_404 = await self.anon.post(
            "/api/v1/bridge/media/timelapse/ORD-NOT-EXIST",
            data=VALID_SAMPLE_MP4,
            headers={"Authorization": f"Bearer {bridge_tok}"},
        )
        self.assertEqual(r_404.status, 404)

        # 4. 非 MP4 字节流（缺少 ftyp 头）-> 400
        r_bad_mp4 = await self.anon.post(
            f"/api/v1/bridge/media/timelapse/{oid1}",
            data=b"definitely_not_an_mp4_payload_12345",
            headers={"Authorization": f"Bearer {bridge_tok}", "Content-Type": "video/mp4"},
        )
        self.assertEqual(r_bad_mp4.status, 400)

        # 5. 合法 ftyp MP4 按 order_id 上传 -> 201 且订单自动转为 completed
        r_ok = await self.anon.post(
            f"/api/v1/bridge/media/timelapse/{oid1}",
            data=VALID_SAMPLE_MP4,
            headers={"Authorization": f"Bearer {bridge_tok}", "Content-Type": "video/mp4"},
        )
        self.assertEqual(r_ok.status, 201)
        up_json = await r_ok.json()
        self.assertTrue(up_json["ok"])
        self.assertEqual(up_json["order_id"], oid1)
        self.assertEqual(up_json["timelapse_url"], f"/api/v1/orders/{oid1}/timelapse")
        self.assertEqual(up_json["order"]["status"], "completed")
        self.assertTrue(up_json["order"]["has_timelapse"])

        # 6. 画廊播放与下载权限隔离：未登录 401，Bob 越权 403，Alice 本人 200，Admin 200
        r_anon_get = await self.anon.get(f"/api/v1/orders/{oid1}/timelapse")
        self.assertEqual(r_anon_get.status, 401)

        r_bob_get = await self.bob.get(f"/api/v1/orders/{oid1}/timelapse")
        self.assertEqual(r_bob_get.status, 403)

        r_alice_get = await self.alice.get(f"/api/v1/orders/{oid1}/timelapse")
        self.assertEqual(r_alice_get.status, 200)
        self.assertIn("video/mp4", r_alice_get.headers.get("Content-Type", ""))
        self.assertEqual(await r_alice_get.read(), VALID_SAMPLE_MP4)

        r_alice_dl = await self.alice.get(f"/api/v1/orders/{oid1}/timelapse?download=1")
        self.assertEqual(r_alice_dl.status, 200)
        self.assertIn("attachment;", r_alice_dl.headers.get("Content-Disposition", ""))
        self.assertIn(f"{oid1}_timelapse.mp4", r_alice_dl.headers.get("Content-Disposition", ""))

        r_adm_get = await self.admin.get(f"/api/v1/orders/{oid1}/timelapse")
        self.assertEqual(r_adm_get.status, 200)
        self.assertEqual(await r_adm_get.read(), VALID_SAMPLE_MP4)

        # 7. 订单 2 按 job_id 反查关联上传同样返回 201
        r2 = await self.alice.post("/api/v1/orders", json=self._sample_order_payload("订单2"))
        oid2 = (await r2.json())["order"]["order_id"]
        r2_app = await self.admin.post(f"/api/v1/orders/{oid2}/approve", json={"auto_start": True})
        job_id2 = (await r2_app.json())["job"]["job_id"]
        self.assertTrue(job_id2)

        r_by_job = await self.anon.post(
            f"/api/v1/bridge/media/timelapse/{job_id2}",
            data=VALID_SAMPLE_MP4,
            headers={"Authorization": f"Bearer {bridge_tok}", "Content-Type": "video/mp4"},
        )
        self.assertEqual(r_by_job.status, 201)
        self.assertEqual((await r_by_job.json())["order_id"], oid2)

    async def test_telemetry_sync_marks_completed_job_order(self) -> None:
        """设备遥测 queue.history 报告 completed 后，关联的 printing 订单应自动更新为 completed。"""
        await self._login(self.admin, "adm_m6", "AdmPass!99")
        await self._login(self.alice, "usr_alice", "UsrPass!11")

        r = await self.alice.post("/api/v1/orders", json=self._sample_order_payload("遥测完成同步单"))
        oid = (await r.json())["order"]["order_id"]
        r_app = await self.admin.post(f"/api/v1/orders/{oid}/approve", json={"auto_start": True})
        job_id = (await r_app.json())["job"]["job_id"]
        self.assertEqual(self.srv.db.get_order(oid)["status"], "printing")

        self.srv.record_telemetry_sample(
            "mt-laser-ubuntu",
            {
                "device": {"telemetry": {"TEMP": "24.5", "RH": "48.0", "STATE": "IDLE"}},
                "queue": {"history": [{"job_id": job_id, "status": "completed"}]},
            },
            force=True,
        )
        self.assertEqual(self.srv.db.get_order(oid)["status"], "completed")


class TestLocalQrSvgEncoder(unittest.TestCase):
    """使用 Node.js 校验纯本地 web/js/qr_svg.js 符合 ISO/IEC 18004 结构且零外网依赖。"""

    def test_qr_svg_matrix_structure_and_zero_external_deps(self) -> None:
        qr_path = WEB_ROOT / "js" / "qr_svg.js"
        target_url = "https://mitangest.work/user.html?device_id=mt-laser-ubuntu"
        script = f"""
import {{ pathToFileURL }} from 'node:url';
const mod = await import(pathToFileURL({json.dumps(str(qr_path))}).href);
const text = {json.dumps(target_url)};
const res = mod.encodeQrMatrix(text);
const svg = mod.renderQrSvg(text, {{ size: 220, title: 'mt-laser-ubuntu' }});
const matrix = res.matrix.map((row) => Array.from(row));
console.log(JSON.stringify({{
  version: res.version,
  size: res.size,
  mask: res.mask,
  matrix,
  svg,
}}));
"""
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)

        # 58 字节 UTF-8 URL 在 EC Level M 下精确落在 Version 4 (33x33)
        self.assertEqual(data["version"], 4)
        self.assertEqual(data["size"], 33)
        self.assertIn(data["mask"], range(8))

        mat = data["matrix"]
        n = data["size"]
        self.assertEqual(len(mat), n)
        self.assertTrue(all(len(row) == n for row in mat))

        # 校验三个 7x7 Finder Pattern 定位块精确符合标准环结构
        for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
            for dr in range(7):
                for dc in range(7):
                    expected = 1 if (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)) else 0
                    self.assertEqual(mat[r0 + dr][c0 + dc], expected, f"Finder mismatch at ({r0+dr},{c0+dc})")

        # 校验第 6 行/列定时图形（Timing Pattern）与固定暗模块 (4*V+9, 8)
        for i in range(8, n - 8):
            self.assertEqual(mat[6][i], 1 if i % 2 == 0 else 0)
            self.assertEqual(mat[i][6], 1 if i % 2 == 0 else 0)
        self.assertEqual(mat[n - 8][8], 1)

        # 校验 SVG 矢量格式与零外部依赖（不含外链图片/脚本）
        svg = data["svg"]
        self.assertTrue(svg.startswith("<svg ") and svg.endswith("</svg>"))
        self.assertIn('viewBox="0 0 41 41"', svg)
        self.assertIn("<path d=", svg)
        self.assertNotIn("http://", svg.replace("http://www.w3.org/2000/svg", ""))
        self.assertNotIn("https://", svg)

        # 独立按 ISO/IEC 18004 完整解调：校验双份格式信息 BCH、反掩码、双块解交织、RS 校验子全为 0 并还原原始 URL
        self._verify_iso18004_v4_m_decode(mat, target_url)

    def _verify_iso18004_v4_m_decode(self, mat: list[list[int]], expected_text: str) -> None:
        n = len(mat)
        self.assertEqual(n, 33)
        coords_a = [
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        ]
        coords_b = [
            (n - 1, 8), (n - 2, 8), (n - 3, 8), (n - 4, 8), (n - 5, 8), (n - 6, 8), (n - 7, 8),
            (8, n - 8), (8, n - 7), (8, n - 6), (8, n - 5), (8, n - 4), (8, n - 3), (8, n - 2), (8, n - 1),
        ]
        fmt_a = 0
        fmt_b = 0
        for (ra, ca), (rb, cb) in zip(coords_a, coords_b):
            fmt_a = (fmt_a << 1) | mat[ra][ca]
            fmt_b = (fmt_b << 1) | mat[rb][cb]
        self.assertEqual(fmt_a, fmt_b, "两份格式信息不一致")
        unmasked_fmt = fmt_a ^ 0x5412
        # 验证 BCH(15,5) G(x)=0x537 余数为 0
        rem = unmasked_fmt
        for i in range(14, 9, -1):
            if (rem >> i) & 1:
                rem ^= 0x537 << (i - 10)
        self.assertEqual(rem, 0, "格式信息 BCH(15,5) 校验失败")
        ec_bits = (unmasked_fmt >> 13) & 0x3
        mask_idx = (unmasked_fmt >> 10) & 0x7
        self.assertEqual(ec_bits, 0, "EC 等级应为 M (0b00)")

        # 标记功能区并按标准之字形反掩码提取 100 字节码字
        is_func = [[False] * n for _ in range(n)]
        for r in range(9):
            for c in range(9):
                is_func[r][c] = True
        for r in range(9):
            for c in range(n - 8, n):
                is_func[r][c] = True
        for r in range(n - 8, n):
            for c in range(9):
                is_func[r][c] = True
        for i in range(n):
            is_func[6][i] = True
            is_func[i][6] = True
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                is_func[26 + dr][26 + dc] = True

        mask_fns = [
            lambda r, c: (r + c) % 2 == 0,
            lambda r, c: r % 2 == 0,
            lambda r, c: c % 3 == 0,
            lambda r, c: (r + c) % 3 == 0,
            lambda r, c: ((r // 2) + (c // 3)) % 2 == 0,
            lambda r, c: ((r * c) % 2) + ((r * c) % 3) == 0,
            lambda r, c: (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
            lambda r, c: (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
        ]
        bits = []
        upward = True
        right = n - 1
        while right >= 1:
            if right == 6:
                right = 5
            for step in range(n):
                r = (n - 1 - step) if upward else step
                for dc in (0, 1):
                    c = right - dc
                    if is_func[r][c]:
                        continue
                    v = mat[r][c] ^ (1 if mask_fns[mask_idx](r, c) else 0)
                    bits.append(v)
            upward = not upward
            right -= 2

        cw = [sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, 100 * 8, 8)]
        # Version 4-M: 2 块，每块 32 数据码字 + 18 EC 码字，验证全部 18 个 Reed-Solomon 伴随式全为 0
        gf_exp = [0] * 512
        gf_log = [0] * 256
        x = 1
        for i in range(255):
            gf_exp[i] = x
            gf_log[x] = i
            x <<= 1
            if x & 0x100:
                x ^= 0x11D
        for i in range(255, 512):
            gf_exp[i] = gf_exp[i - 255]

        def gf_mul(a: int, b: int) -> int:
            return 0 if (a == 0 or b == 0) else gf_exp[gf_log[a] + gf_log[b]]

        data_stream = []
        for b in range(2):
            d_blk = [cw[i * 2 + b] for i in range(32)]
            e_blk = [cw[64 + i * 2 + b] for i in range(18)]
            full_blk = d_blk + e_blk
            for j in range(18):
                root = gf_exp[j]
                syn = 0
                for byte_val in full_blk:
                    syn = gf_mul(syn, root) ^ byte_val
                self.assertEqual(syn, 0, f"块 {b} 的 RS 伴随式 S_{j} 非零 ({syn})")
            data_stream.extend(d_blk)

        # 解析 Byte Mode (0100) + 8-bit 长度 + UTF-8 载荷
        dbits = "".join(f"{b:08b}" for b in data_stream)
        self.assertEqual(dbits[:4], "0100")
        length = int(dbits[4:12], 2)
        payload = bytes(int(dbits[12 + i * 8: 20 + i * 8], 2) for i in range(length))
        self.assertEqual(payload.decode("utf-8"), expected_text)


if __name__ == "__main__":
    unittest.main()
