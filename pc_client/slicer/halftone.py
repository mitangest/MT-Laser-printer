"""激光雕刻半色调加网引擎（阶段 1 · 方向三）。

提供纯 NumPy + Pillow 零重依赖的工业级激光加网管线：
  1. 图像预处理管线：亮度/对比度、物理 Dot-Gain 网点扩大反演补偿（Murray-Davies 简化模型）、
     Gamma 中间调校正、USM 局部锐化与纯白背景锁死（防纸板/木材底色发黄）；
  2. FM 调频加网族：蛇形 Floyd-Steinberg、蛇形 Atkinson、蛇形 Jarvis-Judice-Ninke、
     蛇形 Stucki、Ostromoukhov 自适应 3 邻域变系数抖动、64×64 蓝噪声有序调频；
  3. AM 调幅加网族：基于物理毫米坐标（天然适配各向异性步距）的 45° 旋转网格加网，
     支持欧氏圆点、椭圆网点、菱形网点、版画线网与精确秩归一化（零亮暗系统偏移）；
  4. 激光光斑物理烧蚀模拟预览：供 1:1 网点预览弹窗实时评估 0.10 mm 光斑热扩散效果。
"""
from __future__ import annotations

import base64
import math
import zlib
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageFilter

# ---------------------------------------------------------------------------
# 模式注册表与分组辅助
# ---------------------------------------------------------------------------

FM_HALFTONE_MODES: dict[str, str] = {
    "blue_noise": "FM · 蓝噪声调频 (极速·零虫纹)",
    "ostromoukhov": "FM · Ostromoukhov 自适应调频",
    "jarvis": "FM · Jarvis 调频 (人像推荐)",
    "stucki": "FM · Stucki 调频 (锐利照片)",
    "floyd_steinberg": "FM · Floyd-Steinberg 蛇形",
    "atkinson": "FM · Atkinson 抖动 (高光通透)",
}

AM_HALFTONE_MODES: dict[str, str] = {
    "am_euclidean": "AM · 调幅圆点 (45° 抗糊黑·推荐)",
    "am_ellipse": "AM · 调幅椭圆点",
    "am_diamond": "AM · 调幅菱形点",
    "am_line": "AM · 调幅线网 (版画条纹)",
}

ALL_HALFTONE_MODES: dict[str, str] = {**FM_HALFTONE_MODES, **AM_HALFTONE_MODES}


def is_fm_mode(mode: str | None) -> bool:
    """判断是否为 FM 调频加网模式。"""
    return str(mode or "").strip().lower() in FM_HALFTONE_MODES


def is_am_mode(mode: str | None) -> bool:
    """判断是否为 AM 调幅加网模式。"""
    return str(mode or "").strip().lower() in AM_HALFTONE_MODES


def is_halftone_mode(mode: str | None) -> bool:
    """判断是否为 1-bit FM/AM 半色调加网模式。"""
    return str(mode or "").strip().lower() in ALL_HALFTONE_MODES


# ---------------------------------------------------------------------------
# 图像预处理与物理 Dot-Gain 预补偿
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HalftonePreprocessConfig:
    """激光加网前图像预处理参数（用于对抗 40W 二极管热炭化非线性与网点扩大）。"""

    gamma: float = 1.0          # 0.4..2.5；>1.0 提亮中间调对抗激光偏黑
    dot_gain: float = 0.0       # 0.0..0.45；物理网点扩大补偿系数（纸板/椴木推荐 0.15..0.25）
    sharpen_amount: float = 0.0 # 0.0..2.0；USM 局部锐化强度
    sharpen_radius: float = 1.2 # USM 高斯模糊半径（像素）
    brightness: int = 0         # -80..+80 亮度微调
    contrast: float = 1.0       # 0.5..2.0 对比度缩放
    white_clip: int = 247       # >= white_clip 强制置 255（纯白不打底，防纸板背景发黄）


def preprocess_grayscale(
    gray: np.ndarray,
    cfg: HalftonePreprocessConfig | None = None,
) -> np.ndarray:
    """对 8-bit 灰度图执行亮度/对比度、Dot-Gain 反演补偿、Gamma、USM 锐化与纯白锁死。

    参数：
      - gray: 二维灰度矩阵（`0=纯黑`，`255=纯白`）
      - cfg: 预处理配置；传入 `None` 时使用默认配置（仅执行 `white_clip=247` 纯白锁定）

    返回：
      - `float32` 灰度矩阵，值域 `[0.0, 255.0]`。
    """
    c = cfg if cfg is not None else HalftonePreprocessConfig()
    raw = np.asarray(gray, dtype=np.float32)
    g = np.clip(raw, 0.0, 255.0).copy()

    # 1. 亮度与对比度微调
    contrast = max(0.2, min(3.0, float(c.contrast)))
    brightness = max(-128.0, min(128.0, float(c.brightness)))
    if abs(contrast - 1.0) > 1e-4 or abs(brightness) > 1e-4:
        g = np.clip((g - 127.5) * contrast + 127.5 + brightness, 0.0, 255.0)

    # 2. 物理网点扩大预补偿（Murray-Davies / Yule-Nielsen 简化二次反演）
    #    表观黑度 d_phys = d_comp + k * d_comp * (1 - d_comp)，反解 d_comp
    k_dg = max(0.0, min(0.90, float(c.dot_gain)))
    d = 1.0 - (g * (1.0 / 255.0))
    if k_dg > 1e-4:
        one_plus_k = 1.0 + k_dg
        disc = np.maximum(0.0, one_plus_k * one_plus_k - 4.0 * k_dg * d)
        d_comp = np.clip((one_plus_k - np.sqrt(disc)) / (2.0 * k_dg), 0.0, 1.0)
    else:
        d_comp = d

    # 3. Gamma 校正（>1.0 提亮中间调，0 与 1 端点严格保持不变）
    gamma = max(0.2, min(4.0, float(c.gamma)))
    tone = np.clip(1.0 - d_comp, 0.0, 1.0)
    if abs(gamma - 1.0) > 1e-4:
        tone = np.power(tone, 1.0 / gamma)
    g = tone * 255.0

    # 4. USM 局部锐化（借助 Pillow GaussianBlur，零额外依赖）
    sh_amt = max(0.0, min(3.0, float(c.sharpen_amount)))
    sh_rad = max(0.2, min(8.0, float(c.sharpen_radius)))
    if sh_amt > 1e-4 and g.ndim == 2 and g.shape[0] >= 3 and g.shape[1] >= 3:
        g_u8 = np.clip(np.rint(g), 0.0, 255.0).astype(np.uint8)
        blurred = np.asarray(
            Image.fromarray(g_u8, mode="L").filter(ImageFilter.GaussianBlur(radius=sh_rad)),
            dtype=np.float32,
        )
        g = np.clip(g + sh_amt * (g - blurred), 0.0, 255.0)

    # 5. 原图纯白背景严格锁死为 255.0，防止纸板/浅木板背景泛黄打点
    wclip = int(c.white_clip)
    if wclip <= 255:
        g = np.where(raw >= float(wclip), 255.0, g)

    return g.astype(np.float32, copy=False)


# ---------------------------------------------------------------------------
# FM 调频加网：蛇形误差扩散（零分支边界填充加速）
# ---------------------------------------------------------------------------


def _make_padded_rows(gray: np.ndarray, pad_x: int, pad_y: int) -> tuple[list[list[float]], int, int]:
    """将灰度矩阵转为左右各补 `pad_x`、底部补 `pad_y` 的 Python 浮点行列表以消除内循环边界判断。"""
    arr = np.asarray(gray, dtype=np.float32)
    h, w = arr.shape
    z_left = [0.0] * pad_x
    z_right = [0.0] * pad_x
    rows: list[list[float]] = [z_left + row + z_right for row in arr.tolist()]
    row_len = w + 2 * pad_x
    for _ in range(pad_y):
        rows.append([0.0] * row_len)
    return rows, h, w


def dither_floyd_steinberg(gray: np.ndarray, serpentine: bool = True) -> np.ndarray:
    """Floyd-Steinberg 误差扩散抖动（默认启用蛇形双向扫描，消除向右斜向虫纹）。"""
    rows, h, w = _make_padded_rows(gray, pad_x=1, pad_y=1)
    out = np.zeros((h, w), dtype=np.uint8)
    w7 = 7.0 / 16.0
    w3 = 3.0 / 16.0
    w5 = 5.0 / 16.0
    w1 = 1.0 / 16.0
    out_rows: list[list[int]] = []

    for y in range(h):
        r0 = rows[y]
        r1 = rows[y + 1]
        o_row = [0] * w
        if serpentine and (y & 1):
            for c in range(w, 0, -1):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 1] = 1
                    err = old
                else:
                    err = old - 255.0
                r0[c - 1] += err * w7
                r1[c + 1] += err * w3
                r1[c] += err * w5
                r1[c - 1] += err * w1
        else:
            for c in range(1, w + 1):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 1] = 1
                    err = old
                else:
                    err = old - 255.0
                r0[c + 1] += err * w7
                r1[c - 1] += err * w3
                r1[c] += err * w5
                r1[c + 1] += err * w1
        out_rows.append(o_row)

    out[:] = out_rows
    return out


def dither_atkinson(gray: np.ndarray, serpentine: bool = True) -> np.ndarray:
    """Atkinson 误差扩散抖动（扩散 6/8 误差、保留高光通透感，默认蛇形扫描）。"""
    rows, h, w = _make_padded_rows(gray, pad_x=2, pad_y=2)
    out = np.zeros((h, w), dtype=np.uint8)
    out_rows: list[list[int]] = []

    for y in range(h):
        r0 = rows[y]
        r1 = rows[y + 1]
        r2 = rows[y + 2]
        o_row = [0] * w
        if serpentine and (y & 1):
            for c in range(w + 1, 1, -1):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 2] = 1
                    e = old * 0.125
                else:
                    e = (old - 255.0) * 0.125
                r0[c - 1] += e
                r0[c - 2] += e
                r1[c + 1] += e
                r1[c] += e
                r1[c - 1] += e
                r2[c] += e
        else:
            for c in range(2, w + 2):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 2] = 1
                    e = old * 0.125
                else:
                    e = (old - 255.0) * 0.125
                r0[c + 1] += e
                r0[c + 2] += e
                r1[c - 1] += e
                r1[c] += e
                r1[c + 1] += e
                r2[c] += e
        out_rows.append(o_row)

    out[:] = out_rows
    return out


def dither_jarvis(gray: np.ndarray, serpentine: bool = True) -> np.ndarray:
    """Jarvis-Judice-Ninke 12 邻域蛇形调频抖动（人像肤色过渡极为柔和）。"""
    rows, h, w = _make_padded_rows(gray, pad_x=2, pad_y=2)
    out = np.zeros((h, w), dtype=np.uint8)
    inv48 = 1.0 / 48.0
    out_rows: list[list[int]] = []

    for y in range(h):
        r0 = rows[y]
        r1 = rows[y + 1]
        r2 = rows[y + 2]
        o_row = [0] * w
        if serpentine and (y & 1):
            for c in range(w + 1, 1, -1):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 2] = 1
                    e = old * inv48
                else:
                    e = (old - 255.0) * inv48
                r0[c - 1] += e * 7.0
                r0[c - 2] += e * 5.0
                r1[c + 2] += e * 3.0
                r1[c + 1] += e * 5.0
                r1[c] += e * 7.0
                r1[c - 1] += e * 5.0
                r1[c - 2] += e * 3.0
                r2[c + 2] += e
                r2[c + 1] += e * 3.0
                r2[c] += e * 5.0
                r2[c - 1] += e * 3.0
                r2[c - 2] += e
        else:
            for c in range(2, w + 2):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 2] = 1
                    e = old * inv48
                else:
                    e = (old - 255.0) * inv48
                r0[c + 1] += e * 7.0
                r0[c + 2] += e * 5.0
                r1[c - 2] += e * 3.0
                r1[c - 1] += e * 5.0
                r1[c] += e * 7.0
                r1[c + 1] += e * 5.0
                r1[c + 2] += e * 3.0
                r2[c - 2] += e
                r2[c - 1] += e * 3.0
                r2[c] += e * 5.0
                r2[c + 1] += e * 3.0
                r2[c + 2] += e
        out_rows.append(o_row)

    out[:] = out_rows
    return out


def dither_stucki(gray: np.ndarray, serpentine: bool = True) -> np.ndarray:
    """Stucki 12 邻域蛇形调频抖动（较 Jarvis 边缘更锐利，适合风景与动漫细节）。"""
    rows, h, w = _make_padded_rows(gray, pad_x=2, pad_y=2)
    out = np.zeros((h, w), dtype=np.uint8)
    inv42 = 1.0 / 42.0
    out_rows: list[list[int]] = []

    for y in range(h):
        r0 = rows[y]
        r1 = rows[y + 1]
        r2 = rows[y + 2]
        o_row = [0] * w
        if serpentine and (y & 1):
            for c in range(w + 1, 1, -1):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 2] = 1
                    e = old * inv42
                else:
                    e = (old - 255.0) * inv42
                r0[c - 1] += e * 8.0
                r0[c - 2] += e * 4.0
                r1[c + 2] += e * 2.0
                r1[c + 1] += e * 4.0
                r1[c] += e * 8.0
                r1[c - 1] += e * 4.0
                r1[c - 2] += e * 2.0
                r2[c + 2] += e
                r2[c + 1] += e * 2.0
                r2[c] += e * 4.0
                r2[c - 1] += e * 2.0
                r2[c - 2] += e
        else:
            for c in range(2, w + 2):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 2] = 1
                    e = old * inv42
                else:
                    e = (old - 255.0) * inv42
                r0[c + 1] += e * 8.0
                r0[c + 2] += e * 4.0
                r1[c - 2] += e * 2.0
                r1[c - 1] += e * 4.0
                r1[c] += e * 8.0
                r1[c + 1] += e * 4.0
                r1[c + 2] += e * 2.0
                r2[c - 2] += e
                r2[c - 1] += e * 2.0
                r2[c] += e * 4.0
                r2[c + 1] += e * 2.0
                r2[c + 2] += e
        out_rows.append(o_row)

    out[:] = out_rows
    return out


# Ostromoukhov (SIGGRAPH 2001) 经典变系数关键灰阶节点 (level, d1_right, d2_down_left, d3_down)
# 节点间线性插值并严格归一化，v > 127 按对称性取 255 - v
_OSTROMOUKHOV_KEY_NODES: tuple[tuple[int, int, int, int], ...] = (
    (0, 13, 0, 5),
    (1, 13, 0, 5),
    (2, 21, 0, 10),
    (3, 7, 0, 4),
    (4, 8, 0, 5),
    (5, 47, 3, 28),
    (6, 23, 3, 13),
    (7, 15, 3, 8),
    (8, 22, 6, 11),
    (9, 43, 15, 20),
    (10, 7, 3, 3),
    (11, 501, 224, 211),
    (12, 249, 116, 103),
    (16, 165, 80, 67),
    (24, 23, 12, 9),
    (32, 18, 10, 7),
    (48, 48, 30, 19),
    (64, 24, 16, 10),
    (80, 74, 48, 28),
    (96, 45, 28, 15),
    (112, 58, 34, 15),
    (127, 700, 354, 116),
)


def _build_ostromoukhov_lut() -> tuple[tuple[float, float, float], ...]:
    """构建 256 级对称归一化 Ostromoukhov (w1, w2, w3) 权重查找表。"""
    norm_nodes: list[tuple[int, float, float, float]] = []
    for lv, d1, d2, d3 in _OSTROMOUKHOV_KEY_NODES:
        s = float(d1 + d2 + d3)
        norm_nodes.append((lv, d1 / s, d2 / s, d3 / s))

    half: list[tuple[float, float, float]] = []
    idx = 0
    for v in range(128):
        while idx + 1 < len(norm_nodes) and norm_nodes[idx + 1][0] < v:
            idx += 1
        lv0, a0, b0, c0 = norm_nodes[idx]
        if idx + 1 < len(norm_nodes) and norm_nodes[idx + 1][0] > lv0:
            lv1, a1, b1, c1 = norm_nodes[idx + 1]
            t = (v - lv0) / float(lv1 - lv0)
            w1 = a0 + (a1 - a0) * t
            w2 = b0 + (b1 - b0) * t
            w3 = c0 + (c1 - c0) * t
        else:
            w1, w2, w3 = a0, b0, c0
        s = w1 + w2 + w3
        half.append((w1 / s, w2 / s, w3 / s))

    full = half + list(reversed(half))
    return tuple(full)


_OSTROMOUKHOV_LUT: tuple[tuple[float, float, float], ...] = _build_ostromoukhov_lut()


def dither_ostromoukhov(gray: np.ndarray, serpentine: bool = True) -> np.ndarray:
    """Ostromoukhov (SIGGRAPH 2001) 自适应 3 邻域蛇形调频抖动（零虫纹且较 12 邻域快 3 倍）。"""
    arr = np.asarray(gray, dtype=np.float32)
    h, w = arr.shape
    rows, _, _ = _make_padded_rows(arr, pad_x=1, pad_y=1)
    # 严格按输入像素原始灰阶索引变系数表，避免误差累积引发系数抖振
    orig_u8_rows = np.clip(np.rint(arr), 0.0, 255.0).astype(np.uint8).tolist()
    lut = _OSTROMOUKHOV_LUT
    out = np.zeros((h, w), dtype=np.uint8)
    out_rows: list[list[int]] = []

    for y in range(h):
        r0 = rows[y]
        r1 = rows[y + 1]
        in_row = orig_u8_rows[y]
        o_row = [0] * w
        if serpentine and (y & 1):
            for c in range(w, 0, -1):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 1] = 1
                    err = old
                else:
                    err = old - 255.0
                w1, w2, w3 = lut[in_row[c - 1]]
                r0[c - 1] += err * w1
                r1[c + 1] += err * w2
                r1[c] += err * w3
        else:
            for c in range(1, w + 1):
                old = r0[c]
                if old < 128.0:
                    o_row[c - 1] = 1
                    err = old
                else:
                    err = old - 255.0
                w1, w2, w3 = lut[in_row[c - 1]]
                r0[c + 1] += err * w1
                r1[c - 1] += err * w2
                r1[c] += err * w3
        out_rows.append(o_row)

    out[:] = out_rows
    return out


# ---------------------------------------------------------------------------
# FM 调频加网：64×64 Void-and-Cluster 蓝噪声有序调频
# ---------------------------------------------------------------------------


def generate_void_and_cluster_mask(size: int = 64, sigma: float = 1.5, seed: int = 42) -> np.ndarray:
    """离线可复现 Ulichney (1993) Void-and-Cluster 周期蓝噪声阈值矩阵生成器（纯 NumPy）。

    返回：
      - 形状 `(size, size)` 的 `uint8` 矩阵，各灰阶 `0..255` 严格均匀分布且满足各向同性高通蓝噪声频谱。
    """
    n = max(8, int(size))
    m = n * n
    rng = np.random.default_rng(int(seed))

    idx = np.arange(n, dtype=np.float64)
    d = np.minimum(idx, n - idx)
    dx2, dy2 = np.meshgrid(d * d, d * d)
    kernel = np.exp(-(dx2 + dy2) / (2.0 * float(sigma) * float(sigma)))
    fft_k = np.fft.fft2(kernel)
    k2 = np.tile(kernel, (2, 2))

    def _k_at(y: int, x: int) -> np.ndarray:
        return k2[n - y : 2 * n - y, n - x : 2 * n - x]

    # Phase 0：生成 10% 密度的初始均匀二值原型图
    n_init = max(1, int(round(0.10 * m)))
    pb = np.zeros((n, n), dtype=bool)
    pb.ravel()[rng.choice(m, size=n_init, replace=False)] = True
    energy = np.fft.ifft2(np.fft.fft2(pb.astype(np.float64)) * fft_k).real

    for _ in range(m * 2):
        cy, cx = np.unravel_index(int(np.argmax(np.where(pb, energy, -np.inf))), (n, n))
        pb[cy, cx] = False
        energy -= _k_at(cy, cx)
        vy, vx = np.unravel_index(int(np.argmin(np.where(~pb, energy, np.inf))), (n, n))
        if vy == cy and vx == cx:
            pb[cy, cx] = True
            energy += _k_at(cy, cx)
            break
        pb[vy, vx] = True
        energy += _k_at(vy, vx)

    ranks = np.empty((n, n), dtype=np.int32)

    # Phase 1：从初始二值图逐一移除最密团簇，写入秩 [n_init-1 .. 0]
    pb1 = pb.copy()
    e1 = energy.copy()
    for r in range(n_init - 1, -1, -1):
        cy, cx = np.unravel_index(int(np.argmax(np.where(pb1, e1, -np.inf))), (n, n))
        pb1[cy, cx] = False
        e1 -= _k_at(cy, cx)
        ranks[cy, cx] = r

    # Phase 2：向最大空洞逐一补点至半满，写入秩 [n_init .. m//2 - 1]
    pb2 = pb.copy()
    e2 = energy.copy()
    half = m // 2
    for r in range(n_init, half):
        vy, vx = np.unravel_index(int(np.argmin(np.where(~pb2, e2, np.inf))), (n, n))
        pb2[vy, vx] = True
        e2 += _k_at(vy, vx)
        ranks[vy, vx] = r

    # Phase 3：反转极性统计 0 像素最密团簇，写入秩 [m//2 .. m-1]
    e3 = np.fft.ifft2(np.fft.fft2((~pb2).astype(np.float64)) * fft_k).real
    for r in range(half, m):
        cy, cx = np.unravel_index(int(np.argmax(np.where(~pb2, e3, -np.inf))), (n, n))
        pb2[cy, cx] = True
        e3 -= _k_at(cy, cx)
        ranks[cy, cx] = r

    return np.floor((ranks.astype(np.float64) + 0.5) * 256.0 / float(m)).astype(np.uint8)


# 离线预计算固化的 64×64 Void-and-Cluster 蓝噪声阈值表（size=64, sigma=1.5, seed=42，zlib+base64）
_BLUE_NOISE_64_ZLIB_B64 = (
    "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"
    "uPhq"
)
_BLUE_NOISE_CACHE: np.ndarray | None = None


def get_blue_noise_mask() -> np.ndarray:
    """获取内置 64×64 蓝噪声阈值矩阵（运行时零计算开销，首次调用仅解压 4 KB 常量）。"""
    global _BLUE_NOISE_CACHE
    if _BLUE_NOISE_CACHE is None:
        raw = zlib.decompress(base64.b64decode(_BLUE_NOISE_64_ZLIB_B64))
        arr = np.frombuffer(raw, dtype=np.uint8).reshape((64, 64)).copy()
        arr.setflags(write=False)
        _BLUE_NOISE_CACHE = arr
    return _BLUE_NOISE_CACHE


def dither_blue_noise(gray: np.ndarray, mask: np.ndarray | None = None) -> np.ndarray:
    """64×64 蓝噪声有序调频加网（纯 NumPy 周期平铺比较，百万像素 < 5 ms，零方向性虫纹）。"""
    g = np.asarray(gray, dtype=np.float32)
    h, w = g.shape
    bm = get_blue_noise_mask() if mask is None else np.asarray(mask, dtype=np.uint8)
    bh, bw = bm.shape
    tile_u8 = bm[np.arange(h)[:, None] % bh, np.arange(w)[None, :] % bw]
    # 映射到 (0.498 .. 254.502)，确保纯黑 0 严格 100%、纯白 255 严格 0%、任意中间灰阶零系统偏移
    tile_thresh = (tile_u8.astype(np.float32) + 0.5) * (255.0 / 256.0)
    out = ((g < tile_thresh) & (g < 255.0)) | (g <= 0.0)
    return out.astype(np.uint8)


# ---------------------------------------------------------------------------
# AM 调幅加网：物理毫米坐标旋转网格 + 4 种经典网点函数 + 精确秩归一化
# ---------------------------------------------------------------------------

_AM_CDF_CACHE: dict[str, tuple[np.ndarray, np.ndarray]] = {}


def _eval_spot_function(mode: str, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """计算局部网点单元 `(u, v) ∈ [-1, 1]^2` 上的经典网点标量场 `S(u, v)`（越大越优先烧灼）。"""
    m = str(mode or "am_euclidean").strip().lower()
    if m == "am_ellipse":
        return 1.0 - (0.75 * u * u + 1.33 * v * v)
    if m == "am_diamond":
        return 1.0 - (np.abs(u) + np.abs(v))
    if m == "am_line":
        return 1.0 - 2.0 * np.abs(v)
    # 默认 am_euclidean：PostScript 经典欧氏圆点（亮部独立圆点、50% 棋盘、暗部白圆孔）
    au = np.abs(u)
    av = np.abs(v)
    inside = (au + av) <= 1.0
    return np.where(inside, 1.0 - (u * u + v * v), (au - 1.0) ** 2 + (av - 1.0) ** 2 - 1.0)


def _get_am_cdf_lut(mode: str) -> tuple[np.ndarray, np.ndarray]:
    """懒加载某网点函数在均匀单元 `[-1, 1]^2` 上的高分辨率经验 CDF（1025 分位点，保证恒定灰场占空比零偏移）。"""
    key = str(mode or "am_euclidean").strip().lower()
    if key not in AM_HALFTONE_MODES:
        key = "am_euclidean"
    cached = _AM_CDF_CACHE.get(key)
    if cached is not None:
        return cached

    n = 256
    coords = (np.arange(n, dtype=np.float64) + 0.5) * (2.0 / n) - 1.0
    ug, vg = np.meshgrid(coords, coords)
    s_vals = _eval_spot_function(key, ug, vg).ravel()
    q_vals = np.linspace(0.0, 1.0, 1025, dtype=np.float64)
    s_quantiles = np.quantile(s_vals, q_vals)
    pair = (s_quantiles.astype(np.float32), q_vals.astype(np.float32))
    _AM_CDF_CACHE[key] = pair
    return pair


def dither_am_halftone(
    gray: np.ndarray,
    width_mm: float,
    height_mm: float,
    mode: str = "am_euclidean",
    lpi: float = 45.0,
    angle_deg: float = 45.0,
) -> np.ndarray:
    """基于物理毫米坐标的 AM 调幅旋转加网（天然免疫各向异性步距拉扁，百万像素 < 15 ms）。

    参数：
      - gray: 预处理后的二维灰度矩阵（`0=黑, 255=白`）
      - width_mm, height_mm: 图像对应的真实物理宽高（mm）
      - mode: `am_euclidean` | `am_ellipse` | `am_diamond` | `am_line`
      - lpi: 网线频率（线/英寸，范围 `20..90`，默认 `45`）
      - angle_deg: 网屏旋转角度（度，范围 `0..90`，默认 `45°` 利用人眼斜效应最小化颗粒感）
    """
    g = np.asarray(gray, dtype=np.float32)
    h, w = g.shape
    if h <= 0 or w <= 0:
        return np.zeros((h, w), dtype=np.uint8)

    eff_lpi = max(10.0, min(150.0, float(lpi)))
    p_mm = 25.4 / eff_lpi
    rad = math.radians(float(angle_deg))
    cos_t = math.cos(rad)
    sin_t = math.sin(rad)

    dx_mm = max(1e-4, float(width_mm)) / float(w)
    dy_mm = max(1e-4, float(height_mm)) / float(h)
    xs = ((np.arange(w, dtype=np.float32) + 0.5) * dx_mm)[None, :]
    ys = ((np.arange(h, dtype=np.float32) + 0.5) * dy_mm)[:, None]

    inv_p = np.float32(1.0 / p_mm)
    xr = (xs * np.float32(cos_t) + ys * np.float32(sin_t)) * inv_p
    yr = (-xs * np.float32(sin_t) + ys * np.float32(cos_t)) * inv_p
    u = 2.0 * (xr - np.floor(xr)) - 1.0
    v = 2.0 * (yr - np.floor(yr)) - 1.0

    spot = _eval_spot_function(mode, u, v)
    s_quantiles, q_vals = _get_am_cdf_lut(mode)
    cdf = np.interp(spot, s_quantiles, q_vals).astype(np.float32)
    thresh = cdf * 255.0

    out = ((g < thresh) & (g < 255.0)) | (g <= 0.0)
    return out.astype(np.uint8)


# ---------------------------------------------------------------------------
# 统一调度入口与物理光斑烧蚀预览模拟
# ---------------------------------------------------------------------------


def apply_halftone(
    gray: np.ndarray,
    mode: str = "blue_noise",
    *,
    width_mm: float = 60.0,
    height_mm: float = 60.0,
    preprocess_cfg: HalftonePreprocessConfig | None = None,
    threshold: int = 128,
    am_lpi: float = 45.0,
    am_angle_deg: float = 45.0,
    serpentine: bool = True,
) -> np.ndarray:
    """统一执行预处理与指定二值/FM/AM 加网算法，返回 `uint8` 烧灼掩膜（`1=出光, 0=灭光`）。"""
    m = str(mode or "blue_noise").strip().lower()
    work = preprocess_grayscale(gray, preprocess_cfg) if preprocess_cfg is not None else np.asarray(gray, dtype=np.float32)

    if m == "threshold":
        return (work < float(int(threshold))).astype(np.uint8)
    if m == "floyd_steinberg":
        return dither_floyd_steinberg(work, serpentine=serpentine)
    if m == "atkinson":
        return dither_atkinson(work, serpentine=serpentine)
    if m == "jarvis":
        return dither_jarvis(work, serpentine=serpentine)
    if m == "stucki":
        return dither_stucki(work, serpentine=serpentine)
    if m == "ostromoukhov":
        return dither_ostromoukhov(work, serpentine=serpentine)
    if m == "blue_noise":
        return dither_blue_noise(work)
    if is_am_mode(m):
        return dither_am_halftone(
            work,
            width_mm=width_mm,
            height_mm=height_mm,
            mode=m,
            lpi=am_lpi,
            angle_deg=am_angle_deg,
        )
    # 兜底回退蛇形 Floyd-Steinberg
    return dither_floyd_steinberg(work, serpentine=serpentine)


def simulate_burn_preview(
    burn_map: np.ndarray,
    width_mm: float,
    height_mm: float,
    *,
    spot_mm: float = 0.10,
    is_grayscale_255: bool = False,
    simulate_spot: bool = True,
    max_preview_px: int = 900,
) -> Image.Image:
    """将二值加网掩膜或 0..255 黑度图渲染为等比例物理烧蚀效果预览（模拟 40W 蓝光光斑热扩散）。

    参数：
      - burn_map: `0/1` 二值掩膜（`is_grayscale_255=False`）或 `0..255` 烧灼深度图（`is_grayscale_255=True`）
      - width_mm, height_mm: 图像物理尺寸（mm）
      - spot_mm: 激光聚焦光斑与横向热扩散表观直径（mm，默认 `0.10 mm`）
      - simulate_spot: `True` 时按物理光斑尺寸施加暖木色底板 + 焦痕高斯热晕模拟；`False` 时显示纯净黑白像素点阵
    """
    arr = np.asarray(burn_map, dtype=np.float32)
    h, w = arr.shape
    if h <= 0 or w <= 0:
        return Image.new("RGB", (64, 64), color=(245, 236, 220))

    # 归一化为黑度 [0=未烧, 1=满功率炭化]
    dark = np.clip(arr / 255.0, 0.0, 1.0) if is_grayscale_255 else np.clip(arr, 0.0, 1.0)

    # 先重采样到等方物理像素网格（确保各向异性 AM/光栅步距在预览中呈现真实 1:1 几何比例）
    w_mm = max(1.0, float(width_mm))
    h_mm = max(1.0, float(height_mm))
    native_px_per_mm = max(w / w_mm, h / h_mm)
    target_px_per_mm = min(native_px_per_mm, float(max_preview_px) / max(w_mm, h_mm))
    out_w = max(4, int(round(w_mm * target_px_per_mm)))
    out_h = max(4, int(round(h_mm * target_px_per_mm)))

    gray_u8 = np.clip(np.rint((1.0 - dark) * 255.0), 0.0, 255.0).astype(np.uint8)
    iso_img = Image.fromarray(gray_u8, mode="L")
    if (out_w, out_h) != (w, h):
        resample = Image.Resampling.NEAREST if (not simulate_spot and not is_grayscale_255) else Image.Resampling.BILINEAR
        iso_img = iso_img.resize((out_w, out_h), resample)

    if not simulate_spot:
        return iso_img.convert("RGB")

    # 模拟激光光斑横向热扩散（轻微暗化扩张 + 暖木板/牛皮纸炭化色调）
    spot_px = max(0.35, float(spot_mm) * target_px_per_mm * 0.42)
    blurred = np.asarray(iso_img.filter(ImageFilter.GaussianBlur(radius=spot_px)), dtype=np.float32)
    raw_iso = np.asarray(iso_img, dtype=np.float32)
    # 热扩散使炭化边缘向外轻度膨胀，同时保留中心焦黑度
    burn_dark = 1.0 - (0.58 * raw_iso + 0.42 * blurred) / 255.0
    burn_dark = np.clip(burn_dark * 1.10, 0.0, 1.0)

    # 椴木/牛皮纸暖色基底 (242, 228, 202) -> 深焦褐 (34, 21, 14)
    r = np.clip(242.0 - burn_dark * 208.0, 0.0, 255.0)
    g = np.clip(228.0 - burn_dark * 207.0, 0.0, 255.0)
    b = np.clip(202.0 - burn_dark * 188.0, 0.0, 255.0)
    rgb = np.stack([r, g, b], axis=-1).astype(np.uint8)
    return Image.fromarray(rgb, mode="RGB")
