"""共享 `.mtjob` 不可变切片包标准与二维围栏几何校验库（零 Qt 依赖）。

同时供 RDK X5 设备指挥端与 PC 桌面切片客户端直接复用：
  - `.mtjob` 为标准 ZIP 归档，包含 `meta.json`、`segments.bin`（28 B/段）与 `preview.png`（480×310）。
  - 提供矩形 2 点规范化、多边形非自相交（Simple Polygon）检测、Shoelace 面积计算、
    安全内缩（Inset）、射线法 Point-in-Polygon 与精确子线段越界拆分，支持凹多边形弦越界识别。
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import struct
import time
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

SCHEMA_VERSION = 1

# STM32 物理行程硬边界（与 stm32/App/app_config.h 严格一致）
WORK_X_MIN_MM = 0.0
WORK_X_MAX_MM = 280.0
WORK_Y_MIN_MM = 0.0
WORK_Y_MAX_MM = 180.0
WORK_Z_MIN_MM = -56.0
WORK_Z_MAX_MM = 0.0

FEED_MIN_UM_S = 500
FEED_MAX_UM_S = 140000
MIN_POLYGON_AREA_MM2 = 10.0
MIN_POLYGON_VERTICES = 3
MAX_POLYGON_VERTICES = 32

# segments.bin 每段固定 28 字节小端结构
SEG_STRUCT = struct.Struct("<iiiIHHHHHH")
SEG_SIZE_BYTES = SEG_STRUCT.size  # 28

SEG_FLAG_DYNAMIC_PWM = 1 << 0
SEG_FLAG_Z_ONLY = 1 << 1
SEG_FLAG_RASTER_RLE = 1 << 2

# 硬件光栅行二进制结构 (raster_rows.bin)：16 字节小端头 + 紧凑像素字节载荷
RASTER_ROW_HDR = struct.Struct("<iiIHBBH")
RASTER_FMT_BINARY = 0  # 1-bit MSB-first 打包（1 hex = 4 px）
RASTER_FMT_GRAY4 = 1   # 4-bit 灰度打包（高半字节=偶像素，低半字节=奇像素，0..15）
RASTER_FMT_GRAY8 = 2   # 8-bit 256 级真灰度打包（1 B/px，2 hex = 1 px，0..255）
RASTER_AXIS_X = 0        # 默认：沿 X 轴横向逐行扫描
RASTER_AXIS_Y = 1        # 沿 Y 轴纵向逐列扫描（抑制 X 轴微振）
RASTER_AXIS_D45 = 2      # 沿 +45° 单电机斜扫（左上->右下，无双电机波浪）
RASTER_AXIS_D135 = 3     # 沿 135° 单电机斜扫（左下->右上，无双电机波浪）
RASTER_AXIS_CROSS45 = 4  # 45°+135° 双遍交叉（每遍半功率叠加）
RASTER_DIAG_INV_SQRT2 = math.sqrt(0.5)
RASTER_MAX_ROW_PX = 2240
RASTER_MIN_PW_UM = 50
RASTER_MAX_PW_UM = 1000


def normalize_raster_scan_axis(value) -> int:
    """将扫描轴向配置规范化为 RASTER_AXIS_X(0)/Y(1)/D45(2)/D135(3)/CROSS45(4)。"""
    if isinstance(value, bool):
        return RASTER_AXIS_Y if value else RASTER_AXIS_X
    if isinstance(value, (int, float)):
        iv = int(value)
        if iv in (RASTER_AXIS_X, RASTER_AXIS_Y, RASTER_AXIS_D45, RASTER_AXIS_D135, RASTER_AXIS_CROSS45):
            return iv
        raise MtJobError(f"不支持的光栅扫描轴向：{value}")
    s = str(value or "x").strip().lower()
    if s in ("x", "0", "horizontal", "row"):
        return RASTER_AXIS_X
    if s in ("y", "1", "vertical", "col", "column"):
        return RASTER_AXIS_Y
    if s in ("d45", "2", "45", "45deg", "diag45", "+45"):
        return RASTER_AXIS_D45
    if s in ("d135", "3", "135", "135deg", "diag135", "-45"):
        return RASTER_AXIS_D135
    if s in ("cross45", "4", "cross", "45+135", "x45", "dual45"):
        return RASTER_AXIS_CROSS45
    raise MtJobError(f"不支持的光栅扫描轴向：{value}")


def raster_scan_axis_name(value) -> str:
    """返回规范的扫描轴名称（'x' / 'y' / 'd45' / 'd135' / 'cross45'）。"""
    ax = normalize_raster_scan_axis(value)
    if ax == RASTER_AXIS_Y:
        return "y"
    if ax == RASTER_AXIS_D45:
        return "d45"
    if ax == RASTER_AXIS_D135:
        return "d135"
    if ax == RASTER_AXIS_CROSS45:
        return "cross45"
    return "x"


def raster_axis_unit_vec(scan_axis) -> tuple[float, float]:
    """返回单遍物理扫描轴的单位方向向量 (ux, uy)。"""
    ax = normalize_raster_scan_axis(scan_axis)
    if ax == RASTER_AXIS_Y:
        return (0.0, 1.0)
    if ax == RASTER_AXIS_D45:
        return (RASTER_DIAG_INV_SQRT2, RASTER_DIAG_INV_SQRT2)
    if ax == RASTER_AXIS_D135:
        return (RASTER_DIAG_INV_SQRT2, -RASTER_DIAG_INV_SQRT2)
    return (1.0, 0.0)


def raster_row_axis_for_index(row_index_0based: int, scan_axis, pass1_rows: int = 0) -> int:
    """解析第 row_index_0based 条光栅行实际所属的物理扫描轴（自动拆分 cross45 两遍）。"""
    ax = normalize_raster_scan_axis(scan_axis)
    if ax == RASTER_AXIS_CROSS45:
        return RASTER_AXIS_D45 if int(row_index_0based) < int(pass1_rows) else RASTER_AXIS_D135
    return ax


def raster_axis_label(value) -> str:
    """返回中文扫描轴描述，用于状态提示与日志。"""
    ax = normalize_raster_scan_axis(value)
    if ax == RASTER_AXIS_Y:
        return "Y轴纵向"
    if ax == RASTER_AXIS_D45:
        return "45°单电机斜扫"
    if ax == RASTER_AXIS_D135:
        return "135°单电机斜扫"
    if ax == RASTER_AXIS_CROSS45:
        return "45°+135°双遍交叉"
    return "X轴横向"


def raster_axis_unit_name(value) -> str:
    """返回扫描单元量词（Y 轴为'列'，其余为'行'）。"""
    return "列" if normalize_raster_scan_axis(value) == RASTER_AXIS_Y else "行"


class MtJobError(ValueError):
    """`.mtjob` 格式、校验和或几何非法异常。"""


@dataclass(frozen=True)
class JobSegment:
    """单段绝对工作坐标与工艺指令（与 STM32 PrintSegment_t 对齐）。"""

    x_um: int
    y_um: int
    z_um: int
    feed_um_s: int
    laser_permille: int
    min_power_permille: int = 0
    fan_flag: int = 1
    pass_idx: int = 0
    flags: int = SEG_FLAG_DYNAMIC_PWM
    reserved: int = 0

    def pack(self) -> bytes:
        return SEG_STRUCT.pack(
            int(self.x_um),
            int(self.y_um),
            int(self.z_um),
            int(self.feed_um_s),
            int(self.laser_permille),
            int(self.min_power_permille),
            int(self.fan_flag),
            int(self.pass_idx),
            int(self.flags),
            int(self.reserved),
        )

    @classmethod
    def unpack(cls, data: bytes, offset: int = 0) -> "JobSegment":
        vals = SEG_STRUCT.unpack_from(data, offset)
        return cls(*vals)

    @property
    def x_mm(self) -> float:
        return self.x_um * 0.001

    @property
    def y_mm(self) -> float:
        return self.y_um * 0.001

    @property
    def z_mm(self) -> float:
        return self.z_um * 0.001


@dataclass(frozen=True)
class RasterRow:
    """单行硬件光栅扫描数据（与 STM32 RasterEngine ENG_ROW/ENG_CONT 协议严格对齐）。"""

    y_um: int
    x0_um: int
    pw_um: int
    npix: int
    direction: int = 0   # 0=L->R (+X), 1=R->L (-X)
    fmt: int = RASTER_FMT_GRAY4
    pixels: bytes = b""

    def expected_payload_len(self) -> int:
        if self.fmt == RASTER_FMT_BINARY:
            return (int(self.npix) + 7) // 8
        if self.fmt == RASTER_FMT_GRAY8:
            return int(self.npix)
        return (int(self.npix) + 1) // 2

    def pack(self) -> bytes:
        data = bytes(self.pixels)
        if len(data) != self.expected_payload_len():
            raise MtJobError(
                f"光栅行像素载荷长度不匹配（实际 {len(data)} B，期望 {self.expected_payload_len()} B）"
            )
        hdr = RASTER_ROW_HDR.pack(
            int(self.y_um),
            int(self.x0_um),
            int(self.pw_um),
            int(self.npix),
            int(self.direction),
            int(self.fmt),
            len(data),
        )
        return hdr + data

    @classmethod
    def unpack_from_stream(cls, stream) -> "RasterRow | None":
        hdr_bytes = stream.read(RASTER_ROW_HDR.size)
        if not hdr_bytes:
            return None
        if len(hdr_bytes) != RASTER_ROW_HDR.size:
            raise MtJobError("raster_rows.bin 末尾存在不完整行头")
        y_um, x0_um, pw_um, npix, direction, fmt, data_len = RASTER_ROW_HDR.unpack(hdr_bytes)
        payload = stream.read(data_len)
        if len(payload) != data_len:
            raise MtJobError("raster_rows.bin 末尾存在截断像素载荷")
        row = cls(
            y_um=y_um,
            x0_um=x0_um,
            pw_um=pw_um,
            npix=npix,
            direction=direction,
            fmt=fmt,
            pixels=payload,
        )
        if len(payload) != row.expected_payload_len():
            raise MtJobError("raster_rows.bin 像素长度与 npix/fmt 不一致")
        return row

    @classmethod
    def from_levels(
        cls,
        y_um: int,
        x0_um: int,
        pw_um: int,
        levels: Sequence[int],
        direction: int = 0,
        fmt: int = RASTER_FMT_GRAY4,
    ) -> "RasterRow":
        """从 0..15 级像素序列打包生成 RasterRow（fmt=BINARY 时 >0 记为 1）。"""
        npix = len(levels)
        if npix <= 0 or npix > RASTER_MAX_ROW_PX:
            raise MtJobError(f"光栅行像素数 {npix} 超出 1..{RASTER_MAX_ROW_PX}")
        if fmt == RASTER_FMT_BINARY:
            out = bytearray((npix + 7) // 8)
            for i, lv in enumerate(levels):
                if int(lv) > 0:
                    out[i >> 3] |= 0x80 >> (i & 7)
            return cls(int(y_um), int(x0_um), int(pw_um), npix, int(direction), RASTER_FMT_BINARY, bytes(out))
        if fmt == RASTER_FMT_GRAY8:
            out = bytes(max(0, min(255, int(lv))) for lv in levels)
            return cls(int(y_um), int(x0_um), int(pw_um), npix, int(direction), RASTER_FMT_GRAY8, out)
        out = bytearray((npix + 1) // 2)
        for i, lv in enumerate(levels):
            nib = max(0, min(15, int(lv)))
            if (i & 1) == 0:
                out[i >> 1] |= nib << 4
            else:
                out[i >> 1] |= nib
        return cls(int(y_um), int(x0_um), int(pw_um), npix, int(direction), RASTER_FMT_GRAY4, bytes(out))

    def pixel_level(self, idx: int) -> int:
        if idx < 0 or idx >= self.npix:
            return 0
        if self.fmt == RASTER_FMT_BINARY:
            return 15 if ((self.pixels[idx >> 3] >> (7 - (idx & 7))) & 1) else 0
        if self.fmt == RASTER_FMT_GRAY8:
            return int(self.pixels[idx])
        b = self.pixels[idx >> 1]
        return (b >> 4) if ((idx & 1) == 0) else (b & 0x0F)

    def pixel_level_255(self, idx: int) -> int:
        """统一归一化返回 0..255 灰度值（BINARY: 0/255，GRAY4: lv*17，GRAY8: 原值）。"""
        if idx < 0 or idx >= self.npix:
            return 0
        if self.fmt == RASTER_FMT_BINARY:
            return 255 if ((self.pixels[idx >> 3] >> (7 - (idx & 7))) & 1) else 0
        if self.fmt == RASTER_FMT_GRAY8:
            return int(self.pixels[idx])
        b = self.pixels[idx >> 1]
        nib = (b >> 4) if ((idx & 1) == 0) else (b & 0x0F)
        return nib * 17

    def to_gray4(self) -> "RasterRow":
        """将 8-bit 256 级灰度行无痛降级量化为 4-bit 16 级灰度（兼容未升级 G8 的旧 STM32 固件）。"""
        if self.fmt != RASTER_FMT_GRAY8:
            return self
        levels_4 = [0 if b == 0 else max(1, (b * 15 + 127) // 255) for b in self.pixels[: self.npix]]
        return RasterRow.from_levels(
            y_um=self.y_um,
            x0_um=self.x0_um,
            pw_um=self.pw_um,
            levels=levels_4,
            direction=self.direction,
            fmt=RASTER_FMT_GRAY4,
        )

    def to_hex_string(self) -> str:
        """导出供 STM32 ENG_ROW/ENG_CONT 使用的大写 HEX 字符串。"""
        full_hex = self.pixels.hex().upper()
        if self.fmt == RASTER_FMT_BINARY:
            need = (self.npix + 3) // 4
            return full_hex[:need]
        if self.fmt == RASTER_FMT_GRAY8:
            return full_hex[: self.npix * 2]
        return full_hex[:self.npix]

    @property
    def y_mm(self) -> float:
        return self.y_um * 0.001

    @property
    def x0_mm(self) -> float:
        return self.x0_um * 0.001

    @property
    def span_mm(self) -> float:
        return (self.npix * self.pw_um) * 0.001

    @property
    def x1_mm(self) -> float:
        return (self.x0_um + self.npix * self.pw_um) * 0.001

    @property
    def y1_mm(self) -> float:
        return (self.y_um + self.npix * self.pw_um) * 0.001

    @property
    def pw_mm(self) -> float:
        return self.pw_um * 0.001

    def burn_segment_mm(self, scan_axis=RASTER_AXIS_X) -> tuple[tuple[float, float], tuple[float, float]]:
        """返回本行/列/斜线的物理烧录线段端点 ((sx, sy), (ex, ey))。"""
        ax = normalize_raster_scan_axis(scan_axis)
        if ax == RASTER_AXIS_Y:
            return (self.x0_mm, self.y_mm), (self.x0_mm, self.y1_mm)
        if ax == RASTER_AXIS_D45:
            d = self.span_mm * RASTER_DIAG_INV_SQRT2
            return (self.x0_mm, self.y_mm), (self.x0_mm + d, self.y_mm + d)
        if ax == RASTER_AXIS_D135:
            d = self.span_mm * RASTER_DIAG_INV_SQRT2
            return (self.x0_mm, self.y_mm), (self.x0_mm + d, self.y_mm - d)
        return (self.x0_mm, self.y_mm), (self.x1_mm, self.y_mm)


@dataclass(frozen=True)
class OobViolation:
    """单条越界加工线段的精确描述（供 PC 画布标红与 RDK 二次拦截）。"""

    segment_index: int  # 1-based
    start_mm: tuple[float, float]
    end_mm: tuple[float, float]
    oob_subsegments: tuple[tuple[tuple[float, float], tuple[float, float]], ...]
    oob_mm: float
    direction: str

    def to_dict(self) -> dict:
        return {
            "segment_index": self.segment_index,
            "start_mm": [round(self.start_mm[0], 3), round(self.start_mm[1], 3)],
            "end_mm": [round(self.end_mm[0], 3), round(self.end_mm[1], 3)],
            "oob_subsegments": [
                [[round(a[0], 3), round(a[1], 3)], [round(b[0], 3), round(b[1], 3)]]
                for a, b in self.oob_subsegments
            ],
            "oob_mm": round(self.oob_mm, 3),
            "direction": self.direction,
        }


@dataclass(frozen=True)
class ValidationResult:
    """行程与围栏校验结果。"""

    ok: bool
    violations: tuple[OobViolation, ...]
    machine_errors: tuple[str, ...]
    max_oob_mm: float
    summary: str

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "max_oob_mm": round(self.max_oob_mm, 3),
            "summary": self.summary,
            "machine_errors": list(self.machine_errors[:32]),
            "violation_count": len(self.violations),
            "violations": [v.to_dict() for v in self.violations[:200]],
        }


# ======================== 二维围栏几何算法 ========================


def normalize_rect(p1: Sequence[float], p2: Sequence[float]) -> list[list[float]]:
    """将对角两点规范化为轴对齐逆时针 4 点矩形。"""
    x0, x1 = sorted((float(p1[0]), float(p2[0])))
    y0, y1 = sorted((float(p1[1]), float(p2[1])))
    return [
        [round(x0, 3), round(y0, 3)],
        [round(x1, 3), round(y0, 3)],
        [round(x1, 3), round(y1, 3)],
        [round(x0, 3), round(y1, 3)],
    ]


def signed_polygon_area(points: Sequence[Sequence[float]]) -> float:
    """Shoelace 有向面积（正值为逆时针，负值为顺时针）。"""
    n = len(points)
    if n < 3:
        return 0.0
    area2 = 0.0
    for i in range(n):
        x1, y1 = float(points[i][0]), float(points[i][1])
        x2, y2 = float(points[(i + 1) % n][0]), float(points[(i + 1) % n][1])
        area2 += x1 * y2 - x2 * y1
    return 0.5 * area2


def polygon_area(points: Sequence[Sequence[float]]) -> float:
    """计算多边形面积绝对值（mm²）。"""
    return abs(signed_polygon_area(points))


def polygon_centroid(points: Sequence[Sequence[float]]) -> tuple[float, float]:
    """计算多边形重心（若凹多边形重心落在外部，则退化返回内部采样点或包围盒中心）。"""
    if not points:
        return (WORK_X_MAX_MM * 0.5, WORK_Y_MAX_MM * 0.5)
    n = len(points)
    area2 = 0.0
    cx = 0.0
    cy = 0.0
    for i in range(n):
        x1, y1 = float(points[i][0]), float(points[i][1])
        x2, y2 = float(points[(i + 1) % n][0]), float(points[(i + 1) % n][1])
        cross = x1 * y2 - x2 * y1
        area2 += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if abs(area2) > 1e-6:
        px = cx / (3.0 * area2)
        py = cy / (3.0 * area2)
        if point_in_polygon(px, py, points):
            return (round(px, 3), round(py, 3))
    xs = [float(p[0]) for p in points]
    ys = [float(p[1]) for p in points]
    bx, by = 0.5 * (min(xs) + max(xs)), 0.5 * (min(ys) + max(ys))
    if point_in_polygon(bx, by, points):
        return (round(bx, 3), round(by, 3))
    # 凹多边形重心在外部时，取最长内弦中点
    min_y, max_y = min(ys), max(ys)
    for frac in (0.5, 0.35, 0.65, 0.25, 0.75):
        sy = min_y + (max_y - min_y) * frac
        hits = []
        for i in range(n):
            x1, y1 = float(points[i][0]), float(points[i][1])
            x2, y2 = float(points[(i + 1) % n][0]), float(points[(i + 1) % n][1])
            if (y1 <= sy < y2) or (y2 <= sy < y1):
                t = (sy - y1) / (y2 - y1)
                hits.append(x1 + t * (x2 - x1))
        hits.sort()
        if len(hits) >= 2:
            mx = 0.5 * (hits[0] + hits[1])
            if point_in_polygon(mx, sy, points):
                return (round(mx, 3), round(sy, 3))
    return (round(float(points[0][0]), 3), round(float(points[0][1]), 3))


def region_polygon_hash(points: Sequence[Sequence[float]] | None) -> str:
    """对围栏顶点序列计算规范 SHA256 摘要，用于 PC 与 RDK 一致性校验。"""
    if not points:
        return ""
    canonical = [[round(float(p[0]), 3), round(float(p[1]), 3)] for p in points]
    raw = json.dumps(canonical, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(raw).hexdigest()


def _cross(ax: float, ay: float, bx: float, by: float) -> float:
    return ax * by - ay * bx


def _point_to_segment_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    len2 = dx * dx + dy * dy
    if len2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / len2
    t = max(0.0, min(1.0, t))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _segments_intersect_params(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
    eps: float = 1e-9,
) -> list[float]:
    """返回线段 AB 与 CD 相交时位于 AB 上的参数 t ∈ [0, 1] 列表。"""
    rx, ry = bx - ax, by - ay
    sx, sy = dx - cx, dy - cy
    denom = _cross(rx, ry, sx, sy)
    qpx, qpy = cx - ax, cy - ay
    if abs(denom) > eps:
        t = _cross(qpx, qpy, sx, sy) / denom
        u = _cross(qpx, qpy, rx, ry) / denom
        if -1e-7 <= t <= 1.0 + 1e-7 and -1e-7 <= u <= 1.0 + 1e-7:
            return [max(0.0, min(1.0, t))]
        return []
    # 共线检查
    if abs(_cross(qpx, qpy, rx, ry)) > 1e-6:
        return []
    r2 = rx * rx + ry * ry
    if r2 <= 1e-12:
        return []
    t0 = (qpx * rx + qpy * ry) / r2
    t1 = ((dx - ax) * rx + (dy - ay) * ry) / r2
    lo, hi = min(t0, t1), max(t0, t1)
    if hi < -1e-7 or lo > 1.0 + 1e-7:
        return []
    out = []
    c0, c1 = max(0.0, lo), min(1.0, hi)
    out.append(c0)
    if abs(c1 - c0) > 1e-7:
        out.append(c1)
    return out


def segments_intersect(
    a: Sequence[float], b: Sequence[float],
    c: Sequence[float], d: Sequence[float],
    strict: bool = False,
) -> bool:
    """判断线段 AB 与 CD 是否相交；strict=True 忽略仅端点重合。"""
    ts = _segments_intersect_params(
        float(a[0]), float(a[1]), float(b[0]), float(b[1]),
        float(c[0]), float(c[1]), float(d[0]), float(d[1]),
    )
    if not ts:
        return False
    if not strict:
        return True
    # 检查是否有非端点交点
    for t in ts:
        if 1e-6 < t < 1.0 - 1e-6:
            return True
    return False


def is_simple_polygon(points: Sequence[Sequence[float]]) -> tuple[bool, str]:
    """校验多边形是否满足 3..32 顶点、工作台内、非自相交且面积 >= 10 mm²。"""
    if not isinstance(points, (list, tuple)):
        return False, "围栏顶点格式无效"
    n = len(points)
    if n < MIN_POLYGON_VERTICES or n > MAX_POLYGON_VERTICES:
        return False, f"围栏顶点数必须在 {MIN_POLYGON_VERTICES}..{MAX_POLYGON_VERTICES} 之间"

    pts: list[tuple[float, float]] = []
    for idx, pt in enumerate(points):
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            return False, f"顶点 #{idx + 1} 格式无效"
        x, y = float(pt[0]), float(pt[1])
        if not (math.isfinite(x) and math.isfinite(y)):
            return False, f"顶点 #{idx + 1} 包含非有限数值"
        if x < WORK_X_MIN_MM - 1e-3 or x > WORK_X_MAX_MM + 1e-3 or y < WORK_Y_MIN_MM - 1e-3 or y > WORK_Y_MAX_MM + 1e-3:
            return False, f"顶点 #{idx + 1} ({x:.1f}, {y:.1f}) 超出工作台范围 [0..280]×[0..180]"
        pts.append((x, y))

    for i in range(n):
        a = pts[i]
        b = pts[(i + 1) % n]
        if math.hypot(b[0] - a[0], b[1] - a[1]) < 0.1:
            return False, f"顶点 #{i + 1} 与相邻顶点重合"

    # 非相邻边不得相交（相邻边检查是否 180° 折返重叠）
    for i in range(n):
        a1, a2 = pts[i], pts[(i + 1) % n]
        for j in range(i + 1, n):
            if j == (i + 1) % n or i == (j + 1) % n:
                # 检查相邻两段是否共线折返重叠
                b1, b2 = pts[j], pts[(j + 1) % n]
                if j == (i + 1) % n:
                    vx1, vy1 = a1[0] - a2[0], a1[1] - a2[1]
                    vx2, vy2 = b2[0] - b1[0], b2[1] - b1[1]
                    l1, l2 = math.hypot(vx1, vy1), math.hypot(vx2, vy2)
                    if l1 > 1e-6 and l2 > 1e-6:
                        cos_a = (vx1 * vx2 + vy1 * vy2) / (l1 * l2)
                        if cos_a > 0.9999:
                            return False, "围栏存在相邻边折返自交"
                continue
            b1, b2 = pts[j], pts[(j + 1) % n]
            if segments_intersect(a1, a2, b1, b2, strict=False):
                return False, f"围栏边 #{i + 1} 与边 #{j + 1} 自相交，请重新标点"

    area = polygon_area(pts)
    if area < MIN_POLYGON_AREA_MM2:
        return False, f"围栏面积过小（{area:.1f} mm² < {MIN_POLYGON_AREA_MM2:.0f} mm²）"
    return True, "OK"


def inset_polygon(points: Sequence[Sequence[float]], margin_mm: float) -> list[list[float]]:
    """对简单多边形执行安全内缩（margin_mm >= 0），返回规范化后的新多边形顶点。"""
    ok, reason = is_simple_polygon(points)
    if not ok:
        raise MtJobError(reason)
    pts = [[round(float(p[0]), 3), round(float(p[1]), 3)] for p in points]
    margin = float(margin_mm)
    if margin <= 1e-4:
        return pts
    if margin > 50.0:
        raise MtJobError("安全内缩边距超出允许范围")

    # 统一为逆时针方向，使左法向量 (-dy/L, dx/L) 始终指向多边形内部
    ccw = list(pts)
    if signed_polygon_area(ccw) < 0.0:
        ccw.reverse()

    n = len(ccw)
    normals: list[tuple[float, float]] = []
    dirs: list[tuple[float, float]] = []
    for i in range(n):
        x1, y1 = ccw[i]
        x2, y2 = ccw[(i + 1) % n]
        dx, dy = x2 - x1, y2 - y1
        length = math.hypot(dx, dy)
        ux, uy = dx / length, dy / length
        dirs.append((ux, uy))
        normals.append((-uy, ux))  # CCW 内部法向

    out: list[list[float]] = []
    miter_limit = margin * 4.0
    for i in range(n):
        prev_i = (i - 1) % n
        x0, y0 = ccw[i]
        n1x, n1y = normals[prev_i]
        n2x, n2y = normals[i]
        d1x, d1y = dirs[prev_i]
        d2x, d2y = dirs[i]

        # 求两条偏移直线的交点：P1 + t*d1 = P2 + s*d2
        p1x, p1y = x0 + n1x * margin, y0 + n1y * margin
        p2x, p2y = x0 + n2x * margin, y0 + n2y * margin
        denom = _cross(d1x, d1y, d2x, d2y)
        if abs(denom) < 1e-6:
            nx, ny = p1x, p1y
        else:
            t = _cross(p2x - p1x, p2y - p1y, d2x, d2y) / denom
            nx, ny = p1x + t * d1x, p1y + t * d1y
            # 锐角斜接限幅防止尖刺穿出
            dist = math.hypot(nx - x0, ny - y0)
            if dist > miter_limit:
                scale = miter_limit / dist
                nx = x0 + (nx - x0) * scale
                ny = y0 + (ny - y0) * scale
        out.append([round(nx, 3), round(ny, 3)])

    ok_out, reason_out = is_simple_polygon(out)
    if not ok_out:
        raise MtJobError(f"内缩 {margin:.1f} mm 后围栏退化或自交：{reason_out}")
    if polygon_area(out) >= polygon_area(ccw):
        raise MtJobError("安全内缩未缩小围栏面积，请检查顶点顺序")
    return out


def point_in_polygon(x: float, y: float, poly: Sequence[Sequence[float]], eps: float = 1e-3) -> bool:
    """射线法判定点是否在简单多边形内部或边上（支持凹多边形）。"""
    n = len(poly)
    if n < 3:
        return False
    # 先判断点是否落在任意边界上
    for i in range(n):
        ax, ay = float(poly[i][0]), float(poly[i][1])
        bx, by = float(poly[(i + 1) % n][0]), float(poly[(i + 1) % n][1])
        if _point_to_segment_dist(x, y, ax, ay, bx, by) <= eps:
            return True

    inside = False
    for i in range(n):
        x1, y1 = float(poly[i][0]), float(poly[i][1])
        x2, y2 = float(poly[(i + 1) % n][0]), float(poly[(i + 1) % n][1])
        if (y1 > y) != (y2 > y):
            x_int = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < x_int:
                inside = not inside
    return inside


def point_outside_distance(x: float, y: float, poly: Sequence[Sequence[float]]) -> float:
    """计算多边形外部点到围栏最近边的欧氏距离（内部点返回 0.0）。"""
    if point_in_polygon(x, y, poly):
        return 0.0
    n = len(poly)
    best = math.inf
    for i in range(n):
        ax, ay = float(poly[i][0]), float(poly[i][1])
        bx, by = float(poly[(i + 1) % n][0]), float(poly[(i + 1) % n][1])
        d = _point_to_segment_dist(x, y, ax, ay, bx, by)
        if d < best:
            best = d
    return 0.0 if not math.isfinite(best) else best


def _oob_direction_label(px: float, py: float, poly: Sequence[Sequence[float]]) -> str:
    xs = [float(p[0]) for p in poly]
    ys = [float(p[1]) for p in poly]
    parts = []
    if px < min(xs) - 1e-3:
        parts.append("左(X-)")
    elif px > max(xs) + 1e-3:
        parts.append("右(X+)")
    if py < min(ys) - 1e-3:
        parts.append("上(Y-)")
    elif py > max(ys) + 1e-3:
        parts.append("下(Y+)")
    return "/".join(parts) if parts else "凹口越界"


def check_segment_in_polygon(
    a: Sequence[float],
    b: Sequence[float],
    poly: Sequence[Sequence[float]],
    eps: float = 1e-3,
) -> tuple[bool, list[tuple[tuple[float, float], tuple[float, float]]], float, str]:
    """精确检测线段 AB 是否 100% 位于多边形内，返回 (合法, 越界子段列表, 最大越界mm, 方向)。

    通过求 AB 与多边形所有边的交点参数 t 并逐段中点判定，完整捕获凹多边形弦越界。
    """
    ax, ay = float(a[0]), float(a[1])
    bx, by = float(b[0]), float(b[1])
    n = len(poly)
    ts = [0.0, 1.0]
    for i in range(n):
        cx, cy = float(poly[i][0]), float(poly[i][1])
        dx, dy = float(poly[(i + 1) % n][0]), float(poly[(i + 1) % n][1])
        ts.extend(_segments_intersect_params(ax, ay, bx, by, cx, cy, dx, dy))
    ts.sort()
    uniq_t = [ts[0]]
    for t in ts[1:]:
        if t - uniq_t[-1] > 1e-6:
            uniq_t.append(t)

    oob_subs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    max_dist = 0.0
    worst_pt = (ax, ay)

    if len(uniq_t) == 1:
        if not point_in_polygon(ax, ay, poly, eps=eps):
            d = point_outside_distance(ax, ay, poly)
            return False, [((ax, ay), (bx, by))], d, _oob_direction_label(ax, ay, poly)
        return True, [], 0.0, ""

    for k in range(len(uniq_t) - 1):
        t0, t1 = uniq_t[k], uniq_t[k + 1]
        tm = 0.5 * (t0 + t1)
        mx = ax + tm * (bx - ax)
        my = ay + tm * (by - ay)
        if not point_in_polygon(mx, my, poly, eps=eps):
            p0 = (ax + t0 * (bx - ax), ay + t0 * (by - ay))
            p1 = (ax + t1 * (bx - ax), ay + t1 * (by - ay))
            if oob_subs and math.hypot(oob_subs[-1][1][0] - p0[0], oob_subs[-1][1][1] - p0[1]) < 1e-4:
                oob_subs[-1] = (oob_subs[-1][0], p1)
            else:
                oob_subs.append((p0, p1))
            for cand in (p0, (mx, my), p1):
                d = point_outside_distance(cand[0], cand[1], poly)
                if d > max_dist:
                    max_dist = d
                    worst_pt = cand

    if not oob_subs:
        # 端点再做一次兜底检查（防止极短段浮点落差）
        for pt in ((ax, ay), (bx, by)):
            if not point_in_polygon(pt[0], pt[1], poly, eps=eps):
                d = point_outside_distance(pt[0], pt[1], poly)
                return False, [((ax, ay), (bx, by))], d, _oob_direction_label(pt[0], pt[1], poly)
        return True, [], 0.0, ""

    return False, oob_subs, max_dist, _oob_direction_label(worst_pt[0], worst_pt[1], poly)


def validate_segments_against_region(
    segments: Iterable[JobSegment],
    region_polygon: Sequence[Sequence[float]] | None = None,
    start_pos_mm: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> ValidationResult:
    """对完整切片轨迹执行工作台硬行程校验 + 多边形围栏严格越界校验（绝不静默裁剪）。"""
    machine_errors: list[str] = []
    violations: list[OobViolation] = []
    max_oob = 0.0

    poly_box = [
        [WORK_X_MIN_MM, WORK_Y_MIN_MM],
        [WORK_X_MAX_MM, WORK_Y_MIN_MM],
        [WORK_X_MAX_MM, WORK_Y_MAX_MM],
        [WORK_X_MIN_MM, WORK_Y_MAX_MM],
    ]
    if region_polygon is not None:
        ok_poly, reason = is_simple_polygon(region_polygon)
        if not ok_poly:
            return ValidationResult(
                ok=False,
                violations=(),
                machine_errors=(f"当前围栏无效：{reason}",),
                max_oob_mm=0.0,
                summary=f"当前围栏无效：{reason}",
            )

    target_poly = region_polygon if region_polygon is not None else poly_box
    # 轴对齐矩形快速通道：凸矩形内两点均在边界内即可 O(1) 判定，万段光栅校验提速 ~30x
    rect_bounds: tuple[float, float, float, float] | None = None
    if len(target_poly) == 4:
        rxs = [float(p[0]) for p in target_poly]
        rys = [float(p[1]) for p in target_poly]
        rx_min, rx_max = min(rxs), max(rxs)
        ry_min, ry_max = min(rys), max(rys)
        if rx_max > rx_min + 1e-3 and ry_max > ry_min + 1e-3:
            if all((abs(x - rx_min) <= 1e-4 or abs(x - rx_max) <= 1e-4) for x in rxs) and all(
                (abs(y - ry_min) <= 1e-4 or abs(y - ry_max) <= 1e-4) for y in rys
            ):
                rect_bounds = (rx_min - 1e-3, rx_max + 1e-3, ry_min - 1e-3, ry_max + 1e-3)

    prev_x_um = int(round(start_pos_mm[0] * 1000.0))
    prev_y_um = int(round(start_pos_mm[1] * 1000.0))
    prev_z_um = int(round(start_pos_mm[2] * 1000.0))

    max_x_um = int(round(WORK_X_MAX_MM * 1000.0))
    max_y_um = int(round(WORK_Y_MAX_MM * 1000.0))
    min_z_um = int(round(WORK_Z_MIN_MM * 1000.0))
    count = 0

    for idx, seg in enumerate(segments, start=1):
        count += 1
        if (count & 0x7FF) == 0:
            time.sleep(0)  # 周期让出 GIL，避免大任务校验饿死触屏 Qt 主线程
        dx = seg.x_um - prev_x_um
        dy = seg.y_um - prev_y_um
        dz = seg.z_um - prev_z_um

        if seg.x_um < 0 or seg.x_um > max_x_um or seg.y_um < 0 or seg.y_um > max_y_um:
            machine_errors.append(f"段 #{idx} XY 超出工作台 [0..280]×[0..180] mm")
        if seg.z_um > 0 or seg.z_um < min_z_um:
            machine_errors.append(f"段 #{idx} Z={seg.z_mm:.2f} mm 超出安全行程 [{WORK_Z_MIN_MM:.1f}..0.0] mm")
        if seg.feed_um_s < FEED_MIN_UM_S or seg.feed_um_s > FEED_MAX_UM_S:
            machine_errors.append(f"段 #{idx} 速度 {seg.feed_um_s} µm/s 超出范围")
        if seg.laser_permille < 0 or seg.laser_permille > 1000:
            machine_errors.append(f"段 #{idx} 激光功率 {seg.laser_permille} 超出 0..1000")
        if dx == 0 and dy == 0 and dz == 0:
            machine_errors.append(f"段 #{idx} 为零长度段")
        if dz != 0 and (seg.laser_permille > 0 or dx != 0 or dy != 0):
            machine_errors.append(f"段 #{idx} 包含带光 Z 移动或 3D 联动")

        if seg.laser_permille > 0:
            sx = prev_x_um * 0.001
            sy = prev_y_um * 0.001
            ex = seg.x_um * 0.001
            ey = seg.y_um * 0.001
            if rect_bounds is not None and (
                rect_bounds[0] <= sx <= rect_bounds[1]
                and rect_bounds[0] <= ex <= rect_bounds[1]
                and rect_bounds[2] <= sy <= rect_bounds[3]
                and rect_bounds[2] <= ey <= rect_bounds[3]
            ):
                pass
            else:
                p_start = (sx, sy)
                p_end = (ex, ey)
                ok_seg, subs, dist, direction = check_segment_in_polygon(p_start, p_end, target_poly)
                if not ok_seg:
                    if dist > max_oob:
                        max_oob = dist
                    violations.append(
                        OobViolation(
                            segment_index=idx,
                            start_mm=p_start,
                            end_mm=p_end,
                            oob_subsegments=tuple(subs),
                            oob_mm=dist,
                            direction=direction,
                        )
                    )

        prev_x_um, prev_y_um, prev_z_um = seg.x_um, seg.y_um, seg.z_um

    if count == 0:
        machine_errors.append("切片任务不包含任何轨迹段")

    ok = (len(machine_errors) == 0) and (len(violations) == 0)
    if ok:
        summary = f"校验通过（共 {count} 段，100% 位于可打印范围内）"
    elif violations:
        dirs = sorted({v.direction for v in violations if v.direction})
        dir_text = "、".join(dirs[:3])
        summary = f"检测到 {len(violations)} 段加工路径越界（{dir_text}，最大超出 {max_oob:.2f} mm），严禁打印"
    else:
        summary = machine_errors[0]

    return ValidationResult(
        ok=ok,
        violations=tuple(violations),
        machine_errors=tuple(machine_errors),
        max_oob_mm=max_oob,
        summary=summary,
    )


def validate_raster_rows_against_region(
    raster_rows: Iterable[RasterRow],
    region_polygon: Sequence[Sequence[float]] | None = None,
    scan_axis: int | str = RASTER_AXIS_X,
    pass1_rows: int = 0,
) -> ValidationResult:
    """对硬件光栅行/列/斜线执行工作台硬行程校验与多边形围栏严格校验（含 X/Y/45°/135°/双遍交叉与凹多边形弦越界识别）。"""
    axis = normalize_raster_scan_axis(scan_axis)
    unit_name = raster_axis_unit_name(axis)
    machine_errors: list[str] = []
    violations: list[OobViolation] = []
    max_oob = 0.0

    poly_box = [
        [WORK_X_MIN_MM, WORK_Y_MIN_MM],
        [WORK_X_MAX_MM, WORK_Y_MIN_MM],
        [WORK_X_MAX_MM, WORK_Y_MAX_MM],
        [WORK_X_MIN_MM, WORK_Y_MAX_MM],
    ]
    if region_polygon is not None:
        ok_poly, reason = is_simple_polygon(region_polygon)
        if not ok_poly:
            return ValidationResult(
                ok=False,
                violations=(),
                machine_errors=(f"当前围栏无效：{reason}",),
                max_oob_mm=0.0,
                summary=f"当前围栏无效：{reason}",
            )

    target_poly = region_polygon if region_polygon is not None else poly_box
    rect_bounds: tuple[float, float, float, float] | None = None
    if len(target_poly) == 4:
        rxs = [float(p[0]) for p in target_poly]
        rys = [float(p[1]) for p in target_poly]
        rx_min, rx_max = min(rxs), max(rxs)
        ry_min, ry_max = min(rys), max(rys)
        if rx_max > rx_min + 1e-3 and ry_max > ry_min + 1e-3:
            if all((abs(x - rx_min) <= 1e-4 or abs(x - rx_max) <= 1e-4) for x in rxs) and all(
                (abs(y - ry_min) <= 1e-4 or abs(y - ry_max) <= 1e-4) for y in rys
            ):
                rect_bounds = (rx_min - 1e-3, rx_max + 1e-3, ry_min - 1e-3, ry_max + 1e-3)

    max_x_um = int(round(WORK_X_MAX_MM * 1000.0))
    max_y_um = int(round(WORK_Y_MAX_MM * 1000.0))
    p1_rows = int(pass1_rows or 0)
    count = 0
    for idx, row in enumerate(raster_rows, start=1):
        count += 1
        if (count & 0x3FF) == 0:
            time.sleep(0)
        row_axis = raster_row_axis_for_index(idx - 1, axis, p1_rows)
        span_um = int(row.npix) * int(row.pw_um)
        if row.npix <= 0 or row.npix > RASTER_MAX_ROW_PX:
            machine_errors.append(f"光栅{unit_name} #{idx} 像素数 {row.npix} 超出 1..{RASTER_MAX_ROW_PX}")
        if row.pw_um < RASTER_MIN_PW_UM or row.pw_um > RASTER_MAX_PW_UM:
            machine_errors.append(f"光栅{unit_name} #{idx} 像素步距 {row.pw_um} µm 超出范围")
        if row.direction not in (0, 1) or row.fmt not in (RASTER_FMT_BINARY, RASTER_FMT_GRAY4, RASTER_FMT_GRAY8):
            machine_errors.append(f"光栅{unit_name} #{idx} 方向或像素格式非法")

        (sx, sy), (ex, ey) = row.burn_segment_mm(row_axis)
        if row_axis == RASTER_AXIS_Y:
            y1_um = int(row.y_um) + span_um
            if row.x0_um < 0 or row.x0_um > max_x_um or row.y_um < 0 or y1_um > max_y_um:
                machine_errors.append(f"光栅{unit_name} #{idx} 烧录范围超出工作台 [0..280]×[0..180] mm")
        elif row_axis in (RASTER_AXIS_D45, RASTER_AXIS_D135):
            if (
                row.x0_um < 0
                or row.x0_um > max_x_um
                or row.y_um < 0
                or row.y_um > max_y_um
                or ex < WORK_X_MIN_MM - 0.005
                or ex > WORK_X_MAX_MM + 0.005
                or ey < WORK_Y_MIN_MM - 0.005
                or ey > WORK_Y_MAX_MM + 0.005
            ):
                machine_errors.append(f"光栅{unit_name} #{idx} 斜向烧录范围超出工作台 [0..280]×[0..180] mm")
        else:
            x1_um = int(row.x0_um) + span_um
            if row.y_um < 0 or row.y_um > max_y_um or row.x0_um < 0 or x1_um > max_x_um:
                machine_errors.append(f"光栅{unit_name} #{idx} 烧录范围超出工作台 [0..280]×[0..180] mm")

        if rect_bounds is not None and (
            rect_bounds[0] <= sx <= rect_bounds[1]
            and rect_bounds[0] <= ex <= rect_bounds[1]
            and rect_bounds[2] <= sy <= rect_bounds[3]
            and rect_bounds[2] <= ey <= rect_bounds[3]
        ):
            continue

        ok_seg, subs, dist, direction = check_segment_in_polygon((sx, sy), (ex, ey), target_poly)
        if not ok_seg:
            if dist > max_oob:
                max_oob = dist
            violations.append(
                OobViolation(
                    segment_index=idx,
                    start_mm=(sx, sy),
                    end_mm=(ex, ey),
                    oob_subsegments=tuple(subs),
                    oob_mm=dist,
                    direction=direction,
                )
            )

    if axis == RASTER_AXIS_CROSS45 and count > 0 and (p1_rows < 0 or p1_rows > count):
        machine_errors.append(f"45°+135° 双遍交叉 pass1_rows={p1_rows} 超出总行数 0..{count}")

    ok = (len(machine_errors) == 0) and (len(violations) == 0)
    if ok:
        summary = f"校验通过（共 {count} {unit_name}光栅，100% 位于可打印范围内）"
    elif violations:
        dirs = sorted({v.direction for v in violations if v.direction})
        dir_text = "、".join(dirs[:3])
        summary = f"检测到 {len(violations)} {unit_name}光栅扫描越界（{dir_text}，最大超出 {max_oob:.2f} mm），严禁打印"
    else:
        summary = machine_errors[0]

    return ValidationResult(
        ok=ok,
        violations=tuple(violations),
        machine_errors=tuple(machine_errors),
        max_oob_mm=max_oob,
        summary=summary,
    )


def validate_job_content(
    segments: Sequence[JobSegment] | None,
    raster_rows: Sequence[RasterRow] | None = (),
    region_polygon: Sequence[Sequence[float]] | None = None,
    start_pos_mm: tuple[float, float, float] = (0.0, 0.0, 0.0),
    raster_cfg: dict | None = None,
) -> ValidationResult:
    """联合校验纯矢量、纯光栅或光栅+矢量混合任务的物理行程与多边形围栏。"""
    segments = segments or ()
    raster_rows = raster_rows or ()
    if not segments and not raster_rows:
        return ValidationResult(
            ok=False,
            violations=(),
            machine_errors=("切片任务不包含任何光栅行或矢量段",),
            max_oob_mm=0.0,
            summary="切片任务不包含任何光栅行或矢量段",
        )
    all_errors: list[str] = []
    all_violations: list[OobViolation] = []
    max_oob = 0.0
    rcfg = raster_cfg or {}
    scan_axis = normalize_raster_scan_axis(rcfg.get("scan_axis", RASTER_AXIS_X))
    pass1_rows = int(rcfg.get("pass1_rows", 0) or 0)
    unit_name = raster_axis_unit_name(scan_axis)

    if raster_rows:
        r_res = validate_raster_rows_against_region(
            raster_rows, region_polygon=region_polygon, scan_axis=scan_axis, pass1_rows=pass1_rows
        )
        all_errors.extend(r_res.machine_errors)
        all_violations.extend(r_res.violations)
        max_oob = max(max_oob, r_res.max_oob_mm)
    if segments:
        v_res = validate_segments_against_region(segments, region_polygon=region_polygon, start_pos_mm=start_pos_mm)
        all_errors.extend(v_res.machine_errors)
        all_violations.extend(v_res.violations)
        max_oob = max(max_oob, v_res.max_oob_mm)

    ok = (len(all_errors) == 0) and (len(all_violations) == 0)
    if ok:
        summary = f"校验通过（光栅 {len(raster_rows)} {unit_name}，矢量 {len(segments)} 段，100% 位于可打印范围内）"
    elif all_violations:
        dirs = sorted({v.direction for v in all_violations if v.direction})
        dir_text = "、".join(dirs[:3])
        summary = f"检测到 {len(all_violations)} 处加工路径越界（{dir_text}，最大超出 {max_oob:.2f} mm），严禁打印"
    else:
        summary = all_errors[0]
    return ValidationResult(
        ok=ok,
        violations=tuple(all_violations),
        machine_errors=tuple(all_errors),
        max_oob_mm=max_oob,
        summary=summary,
    )


# ======================== 预览图渲染与 `.mtjob` 读写 ========================


def render_preview_png(
    segments: Sequence[JobSegment],
    region_polygon: Sequence[Sequence[float]] | None = None,
    width: int = 480,
    height: int = 310,
    raster_rows: Sequence[RasterRow] | None = None,
    raster_cfg: dict | None = None,
) -> bytes:
    """渲染 480×310 轨迹预览图（橙红渐变=光栅灰度，红=矢量路径，灰虚线=空移，绿=标定围栏）。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), (18, 22, 28))
    draw = ImageDraw.Draw(img)
    pad = 16
    scale_x = (width - 2 * pad) / WORK_X_MAX_MM
    scale_y = (height - 2 * pad) / WORK_Y_MAX_MM
    scale = min(scale_x, scale_y)
    ox = (width - WORK_X_MAX_MM * scale) * 0.5
    oy = (height - WORK_Y_MAX_MM * scale) * 0.5

    def to_px(x_mm: float, y_mm: float) -> tuple[float, float]:
        return (ox + x_mm * scale, oy + y_mm * scale)

    # 工作台外框与 20 mm 淡网格
    bx0, by0 = to_px(0.0, 0.0)
    bx1, by1 = to_px(WORK_X_MAX_MM, WORK_Y_MAX_MM)
    draw.rectangle([bx0, by0, bx1, by1], fill=(24, 30, 38), outline=(72, 85, 102), width=1)
    for gx in range(20, int(WORK_X_MAX_MM), 20):
        px, _ = to_px(float(gx), 0.0)
        draw.line([(px, by0), (px, by1)], fill=(34, 42, 52), width=1)
    for gy in range(20, int(WORK_Y_MAX_MM), 20):
        _, py = to_px(0.0, float(gy))
        draw.line([(bx0, py), (bx1, py)], fill=(34, 42, 52), width=1)

    # 绿色标定围栏
    if region_polygon and len(region_polygon) >= 3:
        poly_px = [to_px(float(p[0]), float(p[1])) for p in region_polygon]
        draw.polygon(poly_px, outline=(46, 204, 113))
        for i in range(len(poly_px)):
            draw.line([poly_px[i], poly_px[(i + 1) % len(poly_px)]], fill=(46, 204, 113), width=2)

    # 原生光栅行/列/斜线渲染（按 X/Y/45°/135°/双遍交叉扫描轴正确投影并抽稀保证快速生成）
    if raster_rows:
        rcfg_p = raster_cfg or {}
        scan_axis = normalize_raster_scan_axis(rcfg_p.get("scan_axis", RASTER_AXIS_X))
        pass1_rows = int(rcfg_p.get("pass1_rows", 0) or 0)
        row_step = max(1, len(raster_rows) // 260)
        for r_idx in range(0, len(raster_rows), row_step):
            row = raster_rows[r_idx]
            row_axis = raster_row_axis_for_index(r_idx, scan_axis, pass1_rows)
            ux, uy = raster_axis_unit_vec(row_axis)
            px_step = max(1, row.npix // 240)
            i = 0
            while i < row.npix:
                lv = row.pixel_level_255(i)
                if lv > 0:
                    j = i + px_step
                    while j < row.npix and row.pixel_level_255(j) > 0 and abs(row.pixel_level_255(j) - lv) <= 8:
                        j += px_step
                    t = lv / 255.0
                    col = (int(80 + 175 * t), int(50 + 115 * t), int(24 + 26 * t))
                    s_a = i * row.pw_mm
                    s_b = min(row.npix, j) * row.pw_mm
                    p0 = to_px(row.x0_mm + s_a * ux, row.y_mm + s_a * uy)
                    p1 = to_px(row.x0_mm + s_b * ux, row.y_mm + s_b * uy)
                    if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) < 1.0:
                        p1 = (p0[0] + ux, p0[1] + uy)
                    draw.line([p0, p1], fill=col, width=1)
                    i = j
                else:
                    i += px_step

    # 轨迹线（抽稀超大光栅避免慢速渲染，但完整覆盖外形）
    px_prev, py_prev = 0.0, 0.0
    for seg in (segments or ()):
        x_cur, y_cur = seg.x_mm, seg.y_mm
        if abs(x_cur - px_prev) > 1e-4 or abs(y_cur - py_prev) > 1e-4:
            p0 = to_px(px_prev, py_prev)
            p1 = to_px(x_cur, y_cur)
            if seg.laser_permille > 0:
                draw.line([p0, p1], fill=(239, 68, 68), width=2)
            else:
                # 灰虚线空移
                dist_px = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
                if dist_px > 4.0:
                    steps = max(2, int(dist_px / 6.0))
                    for s in range(0, steps, 2):
                        t0 = s / steps
                        t1 = min(1.0, (s + 1) / steps)
                        q0 = (p0[0] + (p1[0] - p0[0]) * t0, p0[1] + (p1[1] - p0[1]) * t0)
                        q1 = (p0[0] + (p1[0] - p0[0]) * t1, p0[1] + (p1[1] - p0[1]) * t1)
                        draw.line([q0, q1], fill=(100, 116, 139), width=1)
        px_prev, py_prev = x_cur, y_cur

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def compute_segments_stats(segments: Sequence[JobSegment] | None) -> tuple[dict, float]:
    """计算轨迹加工包围盒与预估耗时（秒）。"""
    segments = segments or ()
    min_x, max_x = math.inf, -math.inf
    min_y, max_y = math.inf, -math.inf
    any_laser = False
    est_s = 0.0
    px, py, pz = 0.0, 0.0, 0.0
    for seg in segments:
        x, y, z = seg.x_mm, seg.y_mm, seg.z_mm
        dist = math.hypot(x - px, y - py) + abs(z - pz)
        v = max(0.5, seg.feed_um_s * 0.001)
        est_s += dist / v
        if seg.laser_permille > 0:
            any_laser = True
            min_x = min(min_x, px, x)
            max_x = max(max_x, px, x)
            min_y = min(min_y, py, y)
            max_y = max(max_y, py, y)
        px, py, pz = x, y, z

    if not any_laser:
        if segments:
            xs = [s.x_mm for s in segments]
            ys = [s.y_mm for s in segments]
            min_x, max_x = min(xs), max(xs)
            min_y, max_y = min(ys), max(ys)
        else:
            min_x = max_x = min_y = max_y = 0.0

    bounds = {
        "min_x": round(min_x, 3),
        "max_x": round(max_x, 3),
        "min_y": round(min_y, 3),
        "max_y": round(max_y, 3),
    }
    return bounds, max(1.0, est_s)


def compute_raster_stats(
    raster_rows: Sequence[RasterRow],
    raster_cfg: dict | None = None,
) -> tuple[dict, float]:
    """计算光栅行/列/斜线加工包围盒与预估扫描耗时（秒）。"""
    if not raster_rows:
        return {"min_x": 0.0, "max_x": 0.0, "min_y": 0.0, "max_y": 0.0}, 0.0
    cfg = raster_cfg or {}
    scan_axis = normalize_raster_scan_axis(cfg.get("scan_axis", RASTER_AXIS_X))
    pass1_rows = int(cfg.get("pass1_rows", 0) or 0)
    rpm = max(15.0, float(cfg.get("rpm", 90)))
    v_mms = (rpm * 40.0) / 60.0
    ov = max(1.0, float(cfg.get("overscan_mm", 4.0)))
    min_x, max_x = math.inf, -math.inf
    min_y, max_y = math.inf, -math.inf
    est_s = 0.0
    for idx, r in enumerate(raster_rows):
        row_axis = raster_row_axis_for_index(idx, scan_axis, pass1_rows)
        (sx, sy), (ex, ey) = r.burn_segment_mm(row_axis)
        min_x = min(min_x, sx, ex)
        max_x = max(max_x, sx, ex)
        min_y = min(min_y, sy, ey)
        max_y = max(max_y, sy, ey)
        span = r.span_mm + 2.0 * ov
        est_s += (span / v_mms) + 0.08  # 含加减速与行/列稳态窗
    return {
        "min_x": round(min_x, 3),
        "max_x": round(max_x, 3),
        "min_y": round(min_y, 3),
        "max_y": round(max_y, 3),
    }, max(1.0, est_s)


def write_mtjob(
    path: str | Path,
    meta: dict,
    segments: Sequence[JobSegment] = (),
    preview_png: bytes | None = None,
    region_polygon: Sequence[Sequence[float]] | None = None,
    raster_rows: Sequence[RasterRow] | None = None,
    raster_cfg: dict | None = None,
) -> dict:
    """将元数据、可选光栅行与矢量轨迹段原子打包为标准 `.mtjob` ZIP 文件，返回完整 `meta.json` 字典。"""
    seg_list = list(segments) if segments else []
    row_list = list(raster_rows) if raster_rows else []
    if not seg_list and not row_list:
        raise MtJobError("无法打包空轨迹任务（光栅行与矢量段均为空）")

    buf = bytearray(len(seg_list) * SEG_SIZE_BYTES)
    for i, seg in enumerate(seg_list):
        SEG_STRUCT.pack_into(
            buf,
            i * SEG_SIZE_BYTES,
            int(seg.x_um),
            int(seg.y_um),
            int(seg.z_um),
            int(seg.feed_um_s),
            int(seg.laser_permille),
            int(seg.min_power_permille),
            int(seg.fan_flag),
            int(seg.pass_idx),
            int(seg.flags),
            int(seg.reserved),
        )
    seg_bytes = bytes(buf)
    sha256 = hashlib.sha256(seg_bytes).hexdigest()

    raster_bytes = b""
    raster_sha = ""
    if row_list:
        rbuf = bytearray()
        for r in row_list:
            rbuf.extend(r.pack())
        raster_bytes = bytes(rbuf)
        raster_sha = hashlib.sha256(raster_bytes).hexdigest()

    v_bounds, v_est = compute_segments_stats(seg_list) if seg_list else (None, 0.0)
    r_bounds, r_est = compute_raster_stats(row_list, raster_cfg) if row_list else (None, 0.0)
    if v_bounds and r_bounds:
        bounds = {
            "min_x": min(v_bounds["min_x"], r_bounds["min_x"]),
            "max_x": max(v_bounds["max_x"], r_bounds["max_x"]),
            "min_y": min(v_bounds["min_y"], r_bounds["min_y"]),
            "max_y": max(v_bounds["max_y"], r_bounds["max_y"]),
        }
    else:
        bounds = r_bounds or v_bounds or {"min_x": 0.0, "max_x": 0.0, "min_y": 0.0, "max_y": 0.0}
    est_s = max(1.0, v_est + r_est)

    full_meta = dict(meta)
    full_meta["schema_version"] = SCHEMA_VERSION
    full_meta.setdefault("job_uuid", str(uuid.uuid4()))
    full_meta.setdefault("name", "untitled_job")
    full_meta.setdefault("machine", "MT-Laser-STM32F407")
    full_meta.setdefault("created_at", datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"))
    full_meta.setdefault("material", {"name": "自定义材料", "thickness_mm": 3.0})
    full_meta["bounds_mm"] = bounds
    if region_polygon is not None:
        full_meta["region_hash"] = region_polygon_hash(region_polygon)
    else:
        full_meta.setdefault("region_hash", "")
    full_meta.setdefault(
        "z_policy",
        {"mode": "manual_direct", "thickness_mm": 3.0, "z_step_mm": 0.0},
    )
    tl = dict(full_meta.get("timelapse") or {})
    # 延时摄影严格默认关闭
    tl["enabled"] = bool(tl.get("enabled", False))
    tl["interval_s"] = int(tl.get("interval_s", 5))
    full_meta["timelapse"] = tl
    full_meta.setdefault("fan_cooldown_s", 25)
    full_meta.setdefault("min_power_permille", 40)
    full_meta.setdefault("passes", 1)
    full_meta["total_segments"] = len(seg_list)
    full_meta["total_raster_rows"] = len(row_list)
    full_meta["est_seconds"] = int(round(est_s))
    full_meta["segments_sha256"] = sha256
    if row_list:
        rcfg = dict(raster_cfg or {})
        norm_axis = raster_scan_axis_name(rcfg.get("scan_axis", RASTER_AXIS_X))
        full_meta["raster_sha256"] = raster_sha
        meta_rcfg = {
            "rpm": int(rcfg.get("rpm", 90)),
            "max_permille": int(rcfg.get("max_permille", 300)),
            "overscan_mm": round(float(rcfg.get("overscan_mm", 4.0)), 2),
            "backlash_mm": round(float(rcfg.get("backlash_mm", 0.0)), 3),
            "sweep_mode": int(rcfg.get("sweep_mode", 0)),
            "scan_axis": norm_axis,
        }
        if norm_axis == "cross45" or int(rcfg.get("pass1_rows", 0) or 0) > 0:
            meta_rcfg["pass1_rows"] = max(0, min(len(row_list), int(rcfg.get("pass1_rows", 0) or 0)))
        if "full_power_permille" in rcfg:
            meta_rcfg["full_power_permille"] = int(rcfg["full_power_permille"])
        full_meta["raster_cfg"] = meta_rcfg

    if preview_png is None:
        preview_png = render_preview_png(
            seg_list,
            region_polygon=region_polygon,
            raster_rows=row_list,
            raster_cfg=full_meta.get("raster_cfg"),
        )

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("meta.json", json.dumps(full_meta, ensure_ascii=False, indent=2).encode("utf-8"))
        zf.writestr("segments.bin", seg_bytes)
        if row_list:
            zf.writestr("raster_rows.bin", raster_bytes)
        if preview_png:
            zf.writestr("preview.png", preview_png)
    os.replace(tmp, target)
    return full_meta


def read_mtjob_meta(path: str | Path, verify_sha256: bool = True) -> dict:
    """读取并强校验 `.mtjob` 包内 `meta.json`、`segments.bin` 及可选 `raster_rows.bin` 完整性。"""
    target = Path(path)
    try:
        zf = zipfile.ZipFile(target, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        raise MtJobError(f"无法打开 .mtjob 文件：{exc}") from exc

    with zf:
        names = set(zf.namelist())
        if "meta.json" not in names or "segments.bin" not in names:
            raise MtJobError(".mtjob 缺少必需的 meta.json 或 segments.bin")
        try:
            meta = json.loads(zf.read("meta.json").decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise MtJobError(f"meta.json 解析失败：{exc}") from exc
        if not isinstance(meta, dict):
            raise MtJobError("meta.json 根节点必须为对象")
        if meta.get("schema_version") != SCHEMA_VERSION:
            raise MtJobError(f"不支持的 .mtjob 版本：{meta.get('schema_version')}")

        total_segments = meta.get("total_segments")
        total_raster_rows = int(meta.get("total_raster_rows", 0) or 0)
        if not isinstance(total_segments, int) or total_segments < 0:
            raise MtJobError("meta.json 中的 total_segments 非法")
        if total_raster_rows < 0 or (total_segments == 0 and total_raster_rows == 0):
            raise MtJobError("meta.json 不包含任何矢量段或光栅行")
        expected_sha = str(meta.get("segments_sha256", "")).lower()
        if len(expected_sha) != 64:
            raise MtJobError("meta.json 缺少合法的 segments_sha256")

        info = zf.getinfo("segments.bin")
        if info.file_size != total_segments * SEG_SIZE_BYTES:
            raise MtJobError(
                f"segments.bin 长度不匹配（实际 {info.file_size} B，期望 {total_segments * SEG_SIZE_BYTES} B）"
            )

        if verify_sha256:
            hasher = hashlib.sha256()
            with zf.open("segments.bin", "r") as stream:
                while True:
                    chunk = stream.read(65536)
                    if not chunk:
                        break
                    hasher.update(chunk)
            if hasher.hexdigest() != expected_sha:
                raise MtJobError("segments.bin SHA256 校验失败，文件可能已损坏或被篡改")

        if total_raster_rows > 0:
            if "raster_rows.bin" not in names:
                raise MtJobError(".mtjob 声明了光栅行但缺少 raster_rows.bin")
            expected_rsha = str(meta.get("raster_sha256", "")).lower()
            if len(expected_rsha) != 64:
                raise MtJobError("meta.json 缺少合法的 raster_sha256")
            if verify_sha256:
                rhasher = hashlib.sha256()
                with zf.open("raster_rows.bin", "r") as rstream:
                    while True:
                        chunk = rstream.read(65536)
                        if not chunk:
                            break
                        rhasher.update(chunk)
                if rhasher.hexdigest() != expected_rsha:
                    raise MtJobError("raster_rows.bin SHA256 校验失败，文件可能已损坏或被篡改")

        meta["total_raster_rows"] = total_raster_rows
        # 兜底确保 timelapse 默认关闭语义
        tl = dict(meta.get("timelapse") or {})
        tl["enabled"] = bool(tl.get("enabled", False))
        tl["interval_s"] = int(tl.get("interval_s", 5))
        meta["timelapse"] = tl
        return meta


def iter_mtjob_raster_rows(path: str | Path) -> Iterator[tuple[int, RasterRow]]:
    """流式迭代 `.mtjob` 中的所有原生光栅行（row_id 为 1-based；无光栅数据时为空迭代）。"""
    with zipfile.ZipFile(Path(path), "r") as zf:
        if "raster_rows.bin" not in zf.namelist():
            return
        with zf.open("raster_rows.bin", "r") as stream:
            row_id = 1
            while True:
                row = RasterRow.unpack_from_stream(stream)
                if row is None:
                    break
                yield row_id, row
                row_id += 1


def iter_mtjob_segments(path: str | Path, start_index: int = 1) -> Iterator[tuple[int, JobSegment]]:
    """流式迭代 `.mtjob` 中的所有轨迹段，避免大作业占满内存（segment_id 为 1-based）。"""
    if start_index < 1:
        start_index = 1
    with zipfile.ZipFile(Path(path), "r") as zf:
        with zf.open("segments.bin", "r") as stream:
            skip_bytes = (start_index - 1) * SEG_SIZE_BYTES
            while skip_bytes > 0:
                discarded = stream.read(min(skip_bytes, 65536))
                if not discarded:
                    return
                skip_bytes -= len(discarded)

            seg_id = start_index
            chunk_size = SEG_SIZE_BYTES * 256
            rem = b""
            while True:
                raw = stream.read(chunk_size)
                if not raw:
                    break
                buf = rem + raw
                full_cnt = len(buf) // SEG_SIZE_BYTES
                for i in range(full_cnt):
                    yield seg_id, JobSegment.unpack(buf, i * SEG_SIZE_BYTES)
                    seg_id += 1
                rem = buf[full_cnt * SEG_SIZE_BYTES:]
            if rem:
                raise MtJobError("segments.bin 末尾存在不完整段字节")


def read_mtjob_preview(path: str | Path) -> bytes | None:
    """读取 `.mtjob` 内嵌的 preview.png 字节（不存在时返回 None）。"""
    try:
        with zipfile.ZipFile(Path(path), "r") as zf:
            if "preview.png" in zf.namelist():
                return zf.read("preview.png")
    except (OSError, zipfile.BadZipFile):
        return None
    return None
