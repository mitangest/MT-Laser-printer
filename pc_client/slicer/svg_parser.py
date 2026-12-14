"""纯 Python SVG 矢量路径解析器（支持 path/rect/circle/ellipse/line/polyline/polygon 与变换矩阵，弦高 <= 0.05 mm）。"""
from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

CHORD_TOL_MM = 0.05
PX_TO_MM = 25.4 / 96.0


@dataclass
class VectorPath:
    """归一化毫米坐标下的单条矢量折线。"""

    points: list[tuple[float, float]]
    closed: bool = False
    layer_id: str = "default"
    content_type: str = "vector_engrave"
    power_permille: int | None = None
    speed_mm_s: float | None = None
    min_power_permille: int | None = None
    is_raster: bool = False
    meta: dict = field(default_factory=dict)


# ======================== 2D 仿射矩阵 (a, b, c, d, e, f) ========================


def _mat_identity() -> tuple[float, float, float, float, float, float]:
    return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def _mat_mul(m1, m2):
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + c1 * b2,
        b1 * a2 + d1 * b2,
        a1 * c2 + c1 * d2,
        b1 * c2 + d1 * d2,
        a1 * e2 + c1 * f2 + e1,
        b1 * e2 + d1 * f2 + f1,
    )


def _mat_apply(m, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = m
    return (a * x + c * y + e, b * x + d * y + f)


def _parse_transform(attr: str | None):
    if not attr:
        return _mat_identity()
    cur = _mat_identity()
    for match in re.finditer(r"(matrix|translate|scale|rotate)\s*\(([^)]*)\)", attr):
        kind = match.group(1)
        nums = [float(v) for v in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", match.group(2))]
        if kind == "matrix" and len(nums) == 6:
            m = tuple(nums)
        elif kind == "translate" and len(nums) >= 1:
            tx = nums[0]
            ty = nums[1] if len(nums) >= 2 else 0.0
            m = (1.0, 0.0, 0.0, 1.0, tx, ty)
        elif kind == "scale" and len(nums) >= 1:
            sx = nums[0]
            sy = nums[1] if len(nums) >= 2 else sx
            m = (sx, 0.0, 0.0, sy, 0.0, 0.0)
        elif kind == "rotate" and len(nums) >= 1:
            rad = math.radians(nums[0])
            co, si = math.cos(rad), math.sin(rad)
            if len(nums) >= 3:
                cx, cy = nums[1], nums[2]
                m = _mat_mul((1, 0, 0, 1, cx, cy), _mat_mul((co, si, -si, co, 0, 0), (1, 0, 0, 1, -cx, -cy)))
            else:
                m = (co, si, -si, co, 0.0, 0.0)
        else:
            continue
        cur = _mat_mul(cur, m)
    return cur


def _parse_length_mm(raw: str | None, default: float = 0.0) -> float:
    if not raw:
        return default
    m = re.match(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*(mm|cm|in|pt|px|%)?\s*$", raw)
    if not m:
        return default
    val = float(m.group(1))
    unit = (m.group(2) or "px").lower()
    if unit == "mm":
        return val
    if unit == "cm":
        return val * 10.0
    if unit == "in":
        return val * 25.4
    if unit == "pt":
        return val * 25.4 / 72.0
    return val * PX_TO_MM


# ======================== 曲线自适应离散（弦高 <= 0.05 mm） ========================


def _point_line_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    return abs(dx * (ay - py) - (ax - px) * dy) / math.sqrt(l2)


def _subdivide_cubic(p0, p1, p2, p3, out: list[tuple[float, float]], tol: float, depth: int = 0):
    d1 = _point_line_dist(p1[0], p1[1], p0[0], p0[1], p3[0], p3[1])
    d2 = _point_line_dist(p2[0], p2[1], p0[0], p0[1], p3[0], p3[1])
    if (max(d1, d2) <= tol) or depth >= 10:
        out.append(p3)
        return
    p01 = ((p0[0] + p1[0]) * 0.5, (p0[1] + p1[1]) * 0.5)
    p12 = ((p1[0] + p2[0]) * 0.5, (p1[1] + p2[1]) * 0.5)
    p23 = ((p2[0] + p3[0]) * 0.5, (p2[1] + p3[1]) * 0.5)
    p012 = ((p01[0] + p12[0]) * 0.5, (p01[1] + p12[1]) * 0.5)
    p123 = ((p12[0] + p23[0]) * 0.5, (p12[1] + p23[1]) * 0.5)
    mid = ((p012[0] + p123[0]) * 0.5, (p012[1] + p123[1]) * 0.5)
    _subdivide_cubic(p0, p01, p012, mid, out, tol, depth + 1)
    _subdivide_cubic(mid, p123, p23, p3, out, tol, depth + 1)


def _subdivide_quad(p0, p1, p2, out: list[tuple[float, float]], tol: float, depth: int = 0):
    c1 = (p0[0] + 2.0 / 3.0 * (p1[0] - p0[0]), p0[1] + 2.0 / 3.0 * (p1[1] - p0[1]))
    c2 = (p2[0] + 2.0 / 3.0 * (p1[0] - p2[0]), p2[1] + 2.0 / 3.0 * (p1[1] - p2[1]))
    _subdivide_cubic(p0, c1, c2, p2, out, tol, depth)


def _sample_ellipse_arc(x0, y0, rx, ry, phi_deg, large_arc, sweep, x1, y1, out, tol):
    """按 SVG 规范 F.6.5/F.6.6 参数化圆弧并按弦高 <= tol 离散。"""
    if abs(x0 - x1) < 1e-9 and abs(y0 - y1) < 1e-9:
        return
    rx, ry = abs(rx), abs(ry)
    if rx < 1e-9 or ry < 1e-9:
        out.append((x1, y1))
        return
    phi = math.radians(phi_deg)
    c_phi, s_phi = math.cos(phi), math.sin(phi)
    dx2, dy2 = (x0 - x1) * 0.5, (y0 - y1) * 0.5
    x1p = c_phi * dx2 + s_phi * dy2
    y1p = -s_phi * dx2 + c_phi * dy2
    lam = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
    if lam > 1.0:
        scale = math.sqrt(lam)
        rx *= scale
        ry *= scale
    num = max(0.0, rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p)
    den = rx * rx * y1p * y1p + ry * ry * x1p * x1p
    coef = math.sqrt(num / den) if den > 1e-12 else 0.0
    if bool(large_arc) == bool(sweep):
        coef = -coef
    cxp = coef * (rx * y1p) / ry
    cyp = coef * (-(ry * x1p) / rx)
    cx = c_phi * cxp - s_phi * cyp + (x0 + x1) * 0.5
    cy = s_phi * cxp + c_phi * cyp + (y0 + y1) * 0.5

    def _angle(ux, uy, vx, vy):
        dot = ux * vx + uy * vy
        n = math.hypot(ux, uy) * math.hypot(vx, vy)
        ang = math.acos(max(-1.0, min(1.0, dot / max(1e-12, n))))
        if ux * vy - uy * vx < 0:
            ang = -ang
        return ang

    vx0, vy0 = (x1p - cxp) / rx, (y1p - cyp) / ry
    vx1, vy1 = (-x1p - cxp) / rx, (-y1p - cyp) / ry
    theta1 = _angle(1.0, 0.0, vx0, vy0)
    dtheta = _angle(vx0, vy0, vx1, vy1)
    if not sweep and dtheta > 0:
        dtheta -= 2.0 * math.pi
    elif sweep and dtheta < 0:
        dtheta += 2.0 * math.pi

    r_max = max(rx, ry)
    step_ang = 2.0 * math.acos(max(-1.0, min(1.0, 1.0 - tol / max(r_max, tol * 2.0))))
    steps = max(4, int(math.ceil(abs(dtheta) / max(step_ang, 1e-3))))
    for i in range(1, steps + 1):
        th = theta1 + dtheta * (i / steps)
        ct, st = math.cos(th), math.sin(th)
        px = cx + c_phi * rx * ct - s_phi * ry * st
        py = cy + s_phi * rx * ct + c_phi * ry * st
        out.append((px, py))


_PATH_TOKEN_RE = re.compile(r"[MmZzLlHhVvCcSsQqTtAa]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _parse_path_d(d_str: str, tol: float) -> list[tuple[list[tuple[float, float]], bool]]:
    tokens = _PATH_TOKEN_RE.findall(d_str or "")
    idx = 0
    n = len(tokens)
    cmd = ""
    cx = cy = 0.0
    sx = sy = 0.0
    last_ctrl = None
    last_cmd = ""
    subpaths: list[tuple[list[tuple[float, float]], bool]] = []
    cur_pts: list[tuple[float, float]] = []

    def _num() -> float:
        nonlocal idx
        v = float(tokens[idx])
        idx += 1
        return v

    def _has_num() -> bool:
        return idx < n and not tokens[idx][0].isalpha()

    while idx < n:
        if tokens[idx][0].isalpha():
            cmd = tokens[idx]
            idx += 1
        if cmd in ("M", "m"):
            if cur_pts:
                subpaths.append((cur_pts, False))
                cur_pts = []
            x, y = _num(), _num()
            if cmd == "m":
                x += cx
                y += cy
            cx, cy = x, y
            sx, sy = x, y
            cur_pts = [(cx, cy)]
            last_ctrl = None
            last_cmd = cmd
            cmd = "L" if cmd == "M" else "l"
            continue
        if cmd in ("Z", "z"):
            if cur_pts:
                if math.hypot(cur_pts[-1][0] - sx, cur_pts[-1][1] - sy) > 1e-6:
                    cur_pts.append((sx, sy))
                subpaths.append((cur_pts, True))
                cur_pts = []
            cx, cy = sx, sy
            last_ctrl = None
            last_cmd = cmd
            cmd = ""
            continue
        if not _has_num():
            break
        if cmd in ("L", "l"):
            x, y = _num(), _num()
            if cmd == "l":
                x += cx
                y += cy
            cx, cy = x, y
            cur_pts.append((cx, cy))
            last_ctrl = None
        elif cmd in ("H", "h"):
            x = _num() + (cx if cmd == "h" else 0.0)
            cx = x
            cur_pts.append((cx, cy))
            last_ctrl = None
        elif cmd in ("V", "v"):
            y = _num() + (cy if cmd == "v" else 0.0)
            cy = y
            cur_pts.append((cx, cy))
            last_ctrl = None
        elif cmd in ("C", "c"):
            x1, y1, x2, y2, x, y = _num(), _num(), _num(), _num(), _num(), _num()
            if cmd == "c":
                x1 += cx; y1 += cy; x2 += cx; y2 += cy; x += cx; y += cy
            _subdivide_cubic((cx, cy), (x1, y1), (x2, y2), (x, y), cur_pts, tol)
            last_ctrl = (x2, y2)
            cx, cy = x, y
        elif cmd in ("S", "s"):
            x2, y2, x, y = _num(), _num(), _num(), _num()
            if cmd == "s":
                x2 += cx; y2 += cy; x += cx; y += cy
            if last_cmd in ("C", "c", "S", "s") and last_ctrl is not None:
                x1, y1 = 2 * cx - last_ctrl[0], 2 * cy - last_ctrl[1]
            else:
                x1, y1 = cx, cy
            _subdivide_cubic((cx, cy), (x1, y1), (x2, y2), (x, y), cur_pts, tol)
            last_ctrl = (x2, y2)
            cx, cy = x, y
        elif cmd in ("Q", "q"):
            x1, y1, x, y = _num(), _num(), _num(), _num()
            if cmd == "q":
                x1 += cx; y1 += cy; x += cx; y += cy
            _subdivide_quad((cx, cy), (x1, y1), (x, y), cur_pts, tol)
            last_ctrl = (x1, y1)
            cx, cy = x, y
        elif cmd in ("T", "t"):
            x, y = _num(), _num()
            if cmd == "t":
                x += cx; y += cy
            if last_cmd in ("Q", "q", "T", "t") and last_ctrl is not None:
                x1, y1 = 2 * cx - last_ctrl[0], 2 * cy - last_ctrl[1]
            else:
                x1, y1 = cx, cy
            _subdivide_quad((cx, cy), (x1, y1), (x, y), cur_pts, tol)
            last_ctrl = (x1, y1)
            cx, cy = x, y
        elif cmd in ("A", "a"):
            rx, ry, rot, la, sw, x, y = _num(), _num(), _num(), int(_num()), int(_num()), _num(), _num()
            if cmd == "a":
                x += cx; y += cy
            _sample_ellipse_arc(cx, cy, rx, ry, rot, la, sw, x, y, cur_pts, tol)
            cx, cy = x, y
            last_ctrl = None
        else:
            break
        last_cmd = cmd

    if cur_pts:
        subpaths.append((cur_pts, False))
    return subpaths


def _tag_name(elem: ET.Element) -> str:
    tag = elem.tag
    return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _infer_content_type(elem: ET.Element, layer_id: str) -> str:
    lid = layer_id.lower()
    if "cut" in lid or "切" in lid:
        return "through_cut"
    if "score" in lid or "折" in lid:
        return "score_halfcut"
    if "fill" in lid or "填" in lid:
        return "fill_engrave"
    stroke = (elem.attrib.get("stroke") or "").lower()
    style = (elem.attrib.get("style") or "").lower()
    if "#ff0000" in stroke or "red" in stroke or "#ff0000" in style or "stroke:red" in style:
        return "through_cut"
    return "vector_engrave"


def parse_svg_string(svg_text: str, chord_tol_mm: float = CHORD_TOL_MM) -> list[VectorPath]:
    """解析 SVG 字符串，返回毫米坐标系下的 VectorPath 列表。"""
    root = ET.fromstring(svg_text)
    # 计算根级 viewBox / width / height 到毫米的缩放系数
    w_mm = _parse_length_mm(root.attrib.get("width"), 0.0)
    h_mm = _parse_length_mm(root.attrib.get("height"), 0.0)
    vb_raw = root.attrib.get("viewBox")
    base_mat = (PX_TO_MM, 0.0, 0.0, PX_TO_MM, 0.0, 0.0)
    if vb_raw:
        vb = [float(v) for v in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)", vb_raw)]
        if len(vb) == 4 and vb[2] > 0 and vb[3] > 0:
            vx, vy, vw, vh = vb
            sx = (w_mm / vw) if w_mm > 0 else PX_TO_MM
            sy = (h_mm / vh) if h_mm > 0 else sx
            base_mat = (sx, 0.0, 0.0, sy, -vx * sx, -vy * sy)

    # 局部坐标系离散容差折算，确保变换到毫米后弦高 <= chord_tol_mm
    scale_est = max(1e-4, math.hypot(base_mat[0], base_mat[1]))
    local_tol = max(1e-3, chord_tol_mm / scale_est)

    results: list[VectorPath] = []

    def _walk(elem: ET.Element, cur_mat, layer_id: str):
        tag = _tag_name(elem)
        if tag in ("defs", "style", "title", "desc", "metadata", "clippath"):
            return
        mat = _mat_mul(cur_mat, _parse_transform(elem.attrib.get("transform")))
        next_layer = elem.attrib.get("id") or elem.attrib.get("{http://www.inkscape.org/namespaces/inkscape}label") or layer_id

        ctype = _infer_content_type(elem, next_layer)
        raw_subs: list[tuple[list[tuple[float, float]], bool]] = []

        if tag == "path":
            raw_subs = _parse_path_d(elem.attrib.get("d", ""), local_tol)
        elif tag == "rect":
            x = float(elem.attrib.get("x", 0) or 0)
            y = float(elem.attrib.get("y", 0) or 0)
            w = float(elem.attrib.get("width", 0) or 0)
            h = float(elem.attrib.get("height", 0) or 0)
            if w > 0 and h > 0:
                raw_subs = [([(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)], True)]
        elif tag == "line":
            x1 = float(elem.attrib.get("x1", 0) or 0)
            y1 = float(elem.attrib.get("y1", 0) or 0)
            x2 = float(elem.attrib.get("x2", 0) or 0)
            y2 = float(elem.attrib.get("y2", 0) or 0)
            raw_subs = [([(x1, y1), (x2, y2)], False)]
        elif tag in ("polyline", "polygon"):
            nums = [float(v) for v in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?", elem.attrib.get("points", ""))]
            pts = [(nums[i], nums[i + 1]) for i in range(0, len(nums) - 1, 2)]
            if len(pts) >= 2:
                closed = tag == "polygon"
                if closed and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) > 1e-6:
                    pts.append(pts[0])
                raw_subs = [(pts, closed)]
        elif tag in ("circle", "ellipse"):
            cx = float(elem.attrib.get("cx", 0) or 0)
            cy = float(elem.attrib.get("cy", 0) or 0)
            if tag == "circle":
                rx = ry = float(elem.attrib.get("r", 0) or 0)
            else:
                rx = float(elem.attrib.get("rx", 0) or 0)
                ry = float(elem.attrib.get("ry", 0) or 0)
            if rx > 0 and ry > 0:
                r_max = max(rx, ry)
                step_ang = 2.0 * math.acos(max(-1.0, min(1.0, 1.0 - local_tol / max(r_max, local_tol * 2.0))))
                steps = max(16, int(math.ceil(2.0 * math.pi / max(step_ang, 1e-3))))
                pts = [
                    (cx + rx * math.cos(2.0 * math.pi * i / steps), cy + ry * math.sin(2.0 * math.pi * i / steps))
                    for i in range(steps + 1)
                ]
                raw_subs = [(pts, True)]

        for pts, closed in raw_subs:
            if len(pts) >= 2:
                transformed = [_mat_apply(mat, px, py) for px, py in pts]
                results.append(VectorPath(points=transformed, closed=closed, layer_id=next_layer, content_type=ctype))

        for child in elem:
            _walk(child, mat, next_layer)

    _walk(root, base_mat, "svg_default")
    return results


def parse_svg_file(path: str | Path, chord_tol_mm: float = CHORD_TOL_MM) -> list[VectorPath]:
    return parse_svg_string(Path(path).read_text(encoding="utf-8"), chord_tol_mm=chord_tol_mm)
