"""阶段 1（FM 调频 / 45° AM 调幅 / Dot-Gain 预补偿 / 1:1 预览弹窗）单元测试与验收套件。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from collections import deque
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pc_client import ensure_shared_mt_job
from pc_client.slicer import (
    ALL_HALFTONE_MODES,
    AM_HALFTONE_MODES,
    FM_HALFTONE_MODES,
    HalftonePreprocessConfig,
    apply_halftone,
    dither_am_halftone,
    dither_floyd_steinberg,
    export_mtjob_file,
    generate_void_and_cluster_mask,
    get_blue_noise_mask,
    preprocess_grayscale,
    simulate_burn_preview,
    slice_raster_rows,
)


def _extract_blobs_mm(mask: np.ndarray, dx_mm: float, dy_mm: float) -> list[tuple[float, float, int]]:
    """提取二值掩膜中不碰图像边界的独立 4-连通黑点，返回 (width_mm, height_mm, pixel_count)。"""
    h, w = mask.shape
    vis = np.zeros((h, w), dtype=bool)
    blobs: list[tuple[float, float, int]] = []
    for y in range(h):
        for x in range(w):
            if mask[y, x] == 0 or vis[y, x]:
                continue
            q = deque([(y, x)])
            vis[y, x] = True
            min_x = max_x = x
            min_y = max_y = y
            cnt = 0
            touches_border = False
            while q:
                cy, cx = q.popleft()
                cnt += 1
                if cx == 0 or cx == w - 1 or cy == 0 or cy == h - 1:
                    touches_border = True
                if cx < min_x:
                    min_x = cx
                if cx > max_x:
                    max_x = cx
                if cy < min_y:
                    min_y = cy
                if cy > max_y:
                    max_y = cy
                for ny, nx in ((cy - 1, cx), (cy + 1, cx), (cy, cx - 1), (cy, cx + 1)):
                    if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not vis[ny, nx]:
                        vis[ny, nx] = True
                        q.append((ny, nx))
            if not touches_border and cnt >= 8:
                blobs.append(((max_x - min_x + 1) * dx_mm, (max_y - min_y + 1) * dy_mm, cnt))
    return blobs


class HalftoneTests(unittest.TestCase):
    def test_1_mean_gray_conservation_and_white_black_endpoints(self):
        """验收 1：25%/50%/75% 灰场占空比误差 < 2.5%，纯白 (>=247) 严格 0 点，纯黑 (0) 接近 100%。"""
        pre_default = HalftonePreprocessConfig()
        for mode in ALL_HALFTONE_MODES:
            # 纯白与纯黑端点校验
            white_mask = apply_halftone(
                np.full((64, 64), 248, dtype=np.uint8),
                mode=mode,
                width_mm=20.0,
                height_mm=20.0,
                preprocess_cfg=pre_default,
            )
            self.assertEqual(int(white_mask.sum()), 0, f"mode={mode} 对纯白 (>=247) 必须严格输出 0 点")

            black_mask = apply_halftone(
                np.full((64, 64), 0, dtype=np.uint8),
                mode=mode,
                width_mm=20.0,
                height_mm=20.0,
                preprocess_cfg=pre_default,
            )
            self.assertGreaterEqual(float(black_mask.mean()), 0.99, f"mode={mode} 对纯黑必须接近 100%")

            if mode == "atkinson":
                # Atkinson 刻意丢弃 25% 误差以保高光通透，验证其 50% 居中、单调递增即可
                d25 = float(apply_halftone(np.full((128, 128), 191, dtype=np.uint8), mode=mode).mean())
                d50 = float(apply_halftone(np.full((128, 128), 128, dtype=np.uint8), mode=mode).mean())
                d75 = float(apply_halftone(np.full((128, 128), 64, dtype=np.uint8), mode=mode).mean())
                self.assertLess(d25, d50)
                self.assertLess(d50, d75)
                self.assertLess(abs(d50 - 0.50), 0.025)
                continue

            for target_dark in (0.25, 0.50, 0.75):
                g_val = int(round((1.0 - target_dark) * 255))
                patch = np.full((128, 128), g_val, dtype=np.uint8)
                mask = apply_halftone(patch, mode=mode, width_mm=20.0, height_mm=20.0, preprocess_cfg=pre_default)
                duty = float(mask.mean())
                self.assertLess(
                    abs(duty - target_dark),
                    0.025,
                    f"mode={mode} target={target_dark:.2f} 实际占空比={duty:.4f} 超出 ±2.5% 容差",
                )

    def test_2_blue_noise_rapsd_highpass_and_reproducibility(self):
        """验收 2：64×64 蓝噪声预置表低频能量 < 0.15 × 高频能量，且离线生成器严格可复现。"""
        bm = get_blue_noise_mask()
        self.assertEqual(bm.shape, (64, 64))
        self.assertEqual(bm.dtype, np.uint8)
        self.assertEqual(len(np.unique(bm)), 256)

        # 验证离线 Void-and-Cluster 生成器可复现预置表
        regen = generate_void_and_cluster_mask(size=64, sigma=1.5, seed=42)
        np.testing.assert_array_equal(bm, regen)

        # 径向平均功率谱（RAPSD）检验：低频段 (0 < f < 0.15) 远低于高频段 (0.35 < f <= 0.50)
        for label, field in (
            ("threshold_matrix", bm.astype(np.float64) - float(bm.mean())),
            ("binary_50pct", (bm >= 128).astype(np.float64) - 0.5),
        ):
            spec = np.fft.fftshift(np.fft.fft2(field))
            psd = (np.abs(spec) ** 2) / float(field.size)
            fy = np.fft.fftshift(np.fft.fftfreq(64))
            fx = np.fft.fftshift(np.fft.fftfreq(64))
            fr = np.hypot(fx[None, :], fy[:, None])
            low_p = float(psd[(fr > 0.0) & (fr < 0.15)].mean())
            high_p = float(psd[(fr > 0.35) & (fr <= 0.50)].mean())
            self.assertGreater(high_p, 0.0)
            self.assertLess(
                low_p / high_p,
                0.15,
                f"蓝噪声 {label} 低/高频能量比={low_p / high_p:.4f} 不满足 < 0.15",
            )

    def test_3_am_anisotropic_dot_circularity(self):
        """验收 3：在 pw_um=50, line_interval=0.10 (2:1 纵横比) 下，am_euclidean 单个黑点物理 X/Y 直径比在 [0.85, 1.15]。"""
        # 物理 10×10 mm，X 步距 0.05 mm (200 px)，Y 行距 0.10 mm (100 px) -> 2:1 像素纵横比
        w_mm, h_mm = 10.0, 10.0
        cols, rows = 200, 100
        # 25% 黑度（浅灰，am_euclidean 为彼此分离的独立正圆黑点），35 LPI 周期 ~0.726 mm
        gray = np.full((rows, cols), 191, dtype=np.uint8)
        mask = dither_am_halftone(gray, width_mm=w_mm, height_mm=h_mm, mode="am_euclidean", lpi=35.0, angle_deg=45.0)

        blobs = _extract_blobs_mm(mask, dx_mm=w_mm / cols, dy_mm=h_mm / rows)
        self.assertGreaterEqual(len(blobs), 20, "应提取到足够数量的完整独立圆形网点")
        ratios = [bw / bh for bw, bh, _ in blobs]
        mean_ratio = float(np.mean(ratios))
        self.assertGreaterEqual(mean_ratio, 0.85)
        self.assertLessEqual(mean_ratio, 1.15)
        # 绝大部分单个圆点也严格落入 [0.85, 1.15]
        in_range = sum(1 for r in ratios if 0.85 <= r <= 1.15)
        self.assertGreaterEqual(in_range / len(ratios), 0.90)

    def test_4_dot_gain_monotonicity_gamma_and_usm(self):
        """验收 4：dot_gain=0.25 使 50% 灰场占空比降低约 10%-15%，0%/100% 端点不变；Gamma/USM 行为正确。"""
        mid_patch = np.full((128, 128), 128, dtype=np.uint8)
        duty_0 = float(
            apply_halftone(mid_patch, mode="blue_noise", preprocess_cfg=HalftonePreprocessConfig(dot_gain=0.0)).mean()
        )
        duty_25 = float(
            apply_halftone(mid_patch, mode="blue_noise", preprocess_cfg=HalftonePreprocessConfig(dot_gain=0.25)).mean()
        )
        rel_drop = (duty_0 - duty_25) / duty_0
        self.assertGreaterEqual(rel_drop, 0.10, f"dot_gain=0.25 相对降幅 {rel_drop:.3f} 偏小")
        self.assertLessEqual(rel_drop, 0.15, f"dot_gain=0.25 相对降幅 {rel_drop:.3f} 偏大")

        # 单调递减：dot_gain 0.0 -> 0.15 -> 0.30 -> 0.45 占空比严格递减
        duties = [
            float(apply_halftone(mid_patch, mode="blue_noise", preprocess_cfg=HalftonePreprocessConfig(dot_gain=dg)).mean())
            for dg in (0.0, 0.15, 0.30, 0.45)
        ]
        self.assertTrue(duties[0] > duties[1] > duties[2] > duties[3])

        # 0% 与 100% 端点严格不变
        g_ends = preprocess_grayscale(np.array([[0, 255]], dtype=np.uint8), HalftonePreprocessConfig(dot_gain=0.35, gamma=1.5))
        self.assertAlmostEqual(float(g_ends[0, 0]), 0.0, places=4)
        self.assertAlmostEqual(float(g_ends[0, 1]), 255.0, places=4)

        # USM 锐化增强阶跃边缘两侧对比度
        step = np.full((32, 32), 180, dtype=np.uint8)
        step[:, :16] = 80
        sharp = preprocess_grayscale(step, HalftonePreprocessConfig(sharpen_amount=1.2, sharpen_radius=1.2))
        self.assertLess(float(sharp[16, 15]), 80.0)
        self.assertGreater(float(sharp[16, 16]), 180.0)

        # 蛇形 vs 非蛇形 Floyd-Steinberg 兼容性
        fs_serp = dither_floyd_steinberg(mid_patch, serpentine=True)
        fs_uni = dither_floyd_steinberg(mid_patch, serpentine=False)
        self.assertLess(abs(float(fs_serp.mean()) - 0.5), 0.02)
        self.assertLess(abs(float(fs_uni.mean()) - 0.5), 0.02)

    def test_5_end_to_end_mtjob_export_all_modes_and_res_policy(self):
        """验收 5：全部 FM/AM 模式经 slice_raster_rows -> export_mtjob_file -> validate_job_content 100% 通过。"""
        mt_job = ensure_shared_mt_job()
        # 构造带渐变 + 白边的 240×160 测试图
        arr = np.full((160, 240), 255, dtype=np.uint8)
        grad = np.linspace(15, 225, 180, dtype=np.uint8)
        arr[20:140, 30:210] = grad[None, :]
        img = Image.fromarray(arr, mode="L")
        region = [[10, 10], [100, 10], [100, 80], [10, 80]]

        with tempfile.TemporaryDirectory() as tmp:
            for mode in ALL_HALFTONE_MODES:
                rows, rcfg = slice_raster_rows(
                    img,
                    origin_x_mm=20.0,
                    origin_y_mm=20.0,
                    width_mm=24.0,
                    height_mm=16.0,
                    line_interval_mm=0.20,
                    dither_mode=mode,
                    overscan_mm=6.0,
                    power_permille=260,
                    speed_mm_s=55.0,
                    scan_axis="y" if mode in ("blue_noise", "am_euclidean") else "x",
                    preserve_native_res=True,
                    preprocess_cfg=HalftonePreprocessConfig(gamma=1.1, dot_gain=0.15),
                    am_lpi=45.0,
                    am_angle_deg=45.0,
                    fm_isotropic=True,
                )
                self.assertGreater(len(rows), 10, f"mode={mode} 应产出有效光栅行")
                self.assertTrue(all(r.fmt == mt_job.RASTER_FMT_BINARY for r in rows), f"mode={mode} 必须为 1-bit BINARY")
                self.assertEqual(rcfg["gray_bits"], 1)
                self.assertEqual(rcfg["dither_mode"], mode)

                # 分辨率策略验证：FM 默认等方网格 (200 µm)，AM 默认沿扫描轴提升至 50 µm
                if mode in FM_HALFTONE_MODES:
                    self.assertEqual(rcfg["pw_um"], 200, f"FM 模式 {mode} 应默认采用行距等方步距")
                if mode in AM_HALFTONE_MODES:
                    self.assertEqual(rcfg["pw_um"], 50, f"AM 模式 {mode} 开启原图分辨率时应自动提升至 50 µm")

                out = Path(tmp) / f"ht_{mode}.mtjob"
                meta, val = export_mtjob_file(
                    out,
                    name=f"test_{mode}",
                    layers=[],
                    material_name="3mm 椴木板",
                    region_polygon=region,
                    raster_rows=rows,
                    raster_cfg=rcfg,
                )
                self.assertTrue(val.ok, f"mode={mode} 导出校验失败: {val.summary}")
                self.assertEqual(meta["total_raster_rows"], len(rows))
                loaded = [row for _rid, row in mt_job.iter_mtjob_raster_rows(out)]
                self.assertEqual(len(loaded), len(rows))
                self.assertTrue(all(r.fmt == mt_job.RASTER_FMT_BINARY for r in loaded))

        # 烧蚀模拟图接口校验
        sim = simulate_burn_preview(np.eye(40, dtype=np.uint8), 20.0, 20.0, simulate_spot=True)
        self.assertEqual(sim.mode, "RGB")
        self.assertGreaterEqual(sim.width, 40)

    def test_6_headless_ui_halftone_controls_and_preview_dialog(self):
        """离屏 Qt GUI 验证：主界面 FM/AM 条件控件、Dot-Gain 自动推荐与 1:1 预览弹窗实时渲染。"""
        from PySide6.QtWidgets import QApplication
        from pc_client.ui.halftone_preview_dialog import HalftonePreviewDialog
        from pc_client.ui.main_window import PcMainWindow

        app = QApplication.instance() or QApplication([])
        img = Image.fromarray(np.tile(np.linspace(10, 230, 120, dtype=np.uint8)[None, :], (80, 1)), mode="L")

        # 1. 独立验证 1:1 网点预览弹窗（蓝噪声 / AM 欧氏 / Jarvis 实时刷新）
        dlg = HalftonePreviewDialog(img, width_mm=30.0, height_mm=20.0, dither_mode="blue_noise")
        try:
            app.processEvents()
            st_bn = dlg.render_preview_now()
            self.assertEqual(st_bn["mode"], "blue_noise")
            self.assertGreater(st_bn["duty_pct"], 20.0)

            idx_am = dlg.mode_combo.findData("am_euclidean")
            dlg.mode_combo.setCurrentIndex(idx_am)
            dlg.am_lpi_spin.setValue(50.0)
            dlg.dot_gain_spin.setValue(20)
            st_am = dlg.render_preview_now()
            self.assertEqual(st_am["mode"], "am_euclidean")
            self.assertEqual(st_am["pw_um"], 50)
            self.assertTrue(dlg.am_box.isVisibleTo(dlg))

            params = dlg.selected_params()
            self.assertEqual(params["dither_mode"], "am_euclidean")
            self.assertAlmostEqual(params["preprocess_cfg"].dot_gain, 0.20, places=3)
        finally:
            dlg.close()

        # 2. 验证主窗口联动：切换 FM/AM 自动推荐 15% Dot-Gain、切出 1-bit RasterRow
        win = PcMainWindow(host="127.0.0.1", port=8090)
        try:
            win.canvas.set_raster_image(img, width_mm=30.0)
            app.processEvents()
            self.assertTrue(win.halftone_preview_btn.isEnabled())
            self.assertEqual(win.dot_gain_spin.value(), 0)

            win.raster_mode_combo.setCurrentIndex(win.raster_mode_combo.findData("blue_noise"))
            app.processEvents()
            self.assertEqual(win.dot_gain_spin.value(), 15)
            self.assertTrue(win.fm_isotropic_chk.isVisibleTo(win))
            self.assertFalse(win.am_row_w.isVisibleTo(win))

            rows_bn, cfg_bn = win._build_current_raster()
            self.assertEqual(cfg_bn["gray_bits"], 1)
            self.assertEqual(cfg_bn["dither_mode"], "blue_noise")
            self.assertGreater(len(rows_bn), 20)

            win.raster_mode_combo.setCurrentIndex(win.raster_mode_combo.findData("am_euclidean"))
            app.processEvents()
            self.assertTrue(win.am_row_w.isVisibleTo(win))
            rows_am, cfg_am = win._build_current_raster()
            self.assertEqual(cfg_am["gray_bits"], 1)
            self.assertEqual(cfg_am["pw_um"], 50)
            self.assertGreater(len(rows_am), 20)
        finally:
            win.close()
            app.processEvents()


if __name__ == "__main__":
    unittest.main()
