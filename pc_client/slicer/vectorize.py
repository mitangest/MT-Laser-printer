"""位图转矢量雕刻引擎（阶段 2 · 方向一，纯 NumPy + Pillow 零重依赖）。

核心能力：
  1. 预处理与自适应二值化：降采样控精、中值去噪、Otsu 类间方差最优阈值、
     2D 积分图局部自适应阈值（抗手机拍照光照阴影）与极速游程并查集小噪点剔除；
  2. 中心线提取（Centerline，线稿默认，彻底消除“单线变双轨”）：
     - 向量化 Zhang-Suen 迭代骨架细化 + 4 方向 L-角冗余清理（严格单像素宽度）；
     - 骨架无向图建模（自动合并相邻度>=3 交叉像素团为单一逻辑节点）；
     - 悬挂短毛刺迭代剪枝（不误删独立短笔画）；
     - 交叉口切向穿通合并（夹角最接近 180° 且 cos < -0.75 连续直通，消除路口黑点）；
  3. 亚像素轮廓追踪（Outline，剪影/描边/外框切割）：
     - 16 态行进方格法（Marching Squares）线性插值求亚像素等值点 + 鞍点消歧 + 闭环拼接；
  4. 路径规整：迭代版 RDP 折线抽稀 + 保留锐角（<115°）的 Chaikin 轻度圆滑，直接输出标准 `VectorPath`。
"""
from __future__ import annotations

import math
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import numpy as np
from PIL import Image, ImageFilter

from .path_opt import filter_and_merge_points
from .svg_parser import VectorPath


@dataclass(frozen=True)
class VectorizeConfig:
    """位图矢量化参数配置。"""

    mode: str = "centerline"        # "centerline" (单线中心线) | "outline" (双边闭合轮廓)
    threshold_mode: str = "otsu"    # "otsu" | "adaptive" | "manual"
    manual_threshold: int = 160     # manual 模式阈值 1..254
    adaptive_block_px: int = 31     # 自适应阈值局部窗口大小（奇数，抗光照不均）
    adaptive_offset: float = 12.0   # 局部均值偏置（前景需比局部均值暗该值）
    denoise_radius: int = 1         # 0=关闭, 1..2=Pillow MedianFilter 降噪
    min_blob_px: int = 12           # 过滤面积小于该像素数的孤立杂点
    prune_spur_mm: float = 0.6      # 中心线模式：短毛刺剪枝长度上限 (mm)
    simplify_tol_mm: float = 0.10   # RDP 折线简化容差 (mm，建议 0.08..0.15)
    smooth_passes: int = 1          # 0..2 次 Chaikin 拐角轻度圆滑（仅对非锐角节点）
    invert: bool = False            # True=提取白线（黑底白字）
    max_trace_px: int = 1200        # 内部矢量化最大边长上限（防 4K 原图过慢，保证亚 0.05 mm 精度）


# ---------------------------------------------------------------------------
# Step 1：阈值分割与游程并查集连通域降噪
# ---------------------------------------------------------------------------


def otsu_threshold(gray: np.ndarray) -> int:
    """纯 NumPy Otsu 类间方差最大化求最优二值化阈值（返回 0..255）。"""
    g = np.asarray(gray, dtype=np.uint8)
    if g.size == 0 or int(g.min()) == int(g.max()):
        return 128
    hist = np.bincount(g.ravel(), minlength=256).astype(np.float64)
    total = float(g.size)
    bins = np.arange(256, dtype=np.float64)
    w0 = np.cumsum(hist)
    w1 = total - w0
    sum_total = float(np.dot(bins, hist))
    sum0 = np.cumsum(bins * hist)

    valid = (w0 > 0.0) & (w1 > 0.0)
    var_b = np.zeros(256, dtype=np.float64)
    m0 = np.zeros(256, dtype=np.float64)
    m1 = np.zeros(256, dtype=np.float64)
    m0[valid] = sum0[valid] / w0[valid]
    m1[valid] = (sum_total - sum0[valid]) / w1[valid]
    var_b[valid] = w0[valid] * w1[valid] * (m0[valid] - m1[valid]) ** 2
    return int(np.argmax(var_b))


def adaptive_threshold_mask(
    gray: np.ndarray,
    block_px: int = 31,
    offset: float = 12.0,
) -> np.ndarray:
    """基于 2D 积分图的 O(HW) 局部自适应二值化（轻松应对手机拍照纸面草图阴影渐变）。"""
    g = np.asarray(gray, dtype=np.float64)
    h, w = g.shape
    blk = max(3, int(block_px) | 1)
    # 窗口不超过短边的两倍，避免极小图越界
    blk = min(blk, max(3, (min(h, w) * 2 - 1) | 1))
    half = blk // 2

    padded = np.pad(g, ((half, half), (half, half)), mode="edge")
    ii = np.zeros((padded.shape[0] + 1, padded.shape[1] + 1), dtype=np.float64)
    np.cumsum(padded, axis=0, out=ii[1:, 1:])
    np.cumsum(ii[1:, 1:], axis=1, out=ii[1:, 1:])

    local_sum = ii[blk:, blk:] - ii[:-blk, blk:] - ii[blk:, :-blk] + ii[:-blk, :-blk]
    local_mean = local_sum / float(blk * blk)
    return g < (local_mean - float(offset))


def remove_small_blobs(fg: np.ndarray, min_blob_px: int = 12, connectivity: int = 8) -> np.ndarray:
    """基于行游程并查集的高速连通域面积过滤（纯 NumPy+Python，1000×1000 约 <10 ms）。"""
    mask = np.asarray(fg, dtype=bool)
    min_area = int(min_blob_px)
    if min_area <= 1 or not mask.any():
        return mask.copy()

    h, w = mask.shape
    pad = np.zeros((h, w + 2), dtype=np.uint8)
    pad[:, 1 : w + 1] = mask
    diffs = np.diff(pad.astype(np.int8), axis=1)
    sy, sx = np.nonzero(diffs == 1)
    ey, ex = np.nonzero(diffs == -1)
    n_runs = int(sy.size)
    if n_runs == 0:
        return np.zeros_like(mask)

    run_y = sy.tolist()
    run_x0 = sx.tolist()
    run_x1 = ex.tolist()

    # 按行索引游程区间 [row_start[y], row_end[y])
    row_ranges: list[tuple[int, int]] = [(0, 0)] * h
    idx = 0
    while idx < n_runs:
        y = run_y[idx]
        start = idx
        idx += 1
        while idx < n_runs and run_y[idx] == y:
            idx += 1
        row_ranges[y] = (start, idx)

    parent = list(range(n_runs))
    area = [run_x1[i] - run_x0[i] for i in range(n_runs)]

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra == rb:
            return
        if area[ra] < area[rb]:
            ra, rb = rb, ra
        parent[rb] = ra
        area[ra] += area[rb]

    touch = 1 if connectivity == 8 else 0
    for y in range(1, h):
        p0, p1 = row_ranges[y - 1]
        c0, c1 = row_ranges[y]
        if p0 == p1 or c0 == c1:
            continue
        i, j = p0, c0
        while i < p1 and j < c1:
            # 游程区间 [a0, a1) 与 [b0, b1)：8-连通允许对角接触 (b0 <= a1 and a0 <= b1)
            a0, a1 = run_x0[i], run_x1[i]
            b0, b1 = run_x0[j], run_x1[j]
            if b0 <= a1 - 1 + touch and a0 <= b1 - 1 + touch:
                _union(i, j)
            if a1 < b1:
                i += 1
            else:
                j += 1

    out = np.zeros_like(mask)
    for k in range(n_runs):
        if area[_find(k)] >= min_area:
            out[run_y[k], run_x0[k] : run_x1[k]] = True
    return out


# ---------------------------------------------------------------------------
# Step 2A：中心线提取（Zhang-Suen 细化 + 骨架图 + 毛刺剪枝 + 交叉穿通）
# ---------------------------------------------------------------------------


def zhang_suen_thin(fg: np.ndarray) -> np.ndarray:
    """纯 NumPy 布尔移位向量化 Zhang-Suen 骨架细化 + 4 方向 L-角单像素清理。"""
    src = np.asarray(fg, dtype=bool)
    h, w = src.shape
    if h < 3 or w < 3 or not src.any():
        return src.copy()

    img = np.zeros((h + 2, w + 2), dtype=bool)
    img[1:-1, 1:-1] = src

    def _neighbors(buf: np.ndarray):
        c = buf[1:-1, 1:-1]
        p2 = buf[:-2, 1:-1]
        p3 = buf[:-2, 2:]
        p4 = buf[1:-1, 2:]
        p5 = buf[2:, 2:]
        p6 = buf[2:, 1:-1]
        p7 = buf[2:, :-2]
        p8 = buf[1:-1, :-2]
        p9 = buf[:-2, :-2]
        return c, p2, p3, p4, p5, p6, p7, p8, p9

    while True:
        changed = False
        # Sub-iter 1
        c, p2, p3, p4, p5, p6, p7, p8, p9 = _neighbors(img)
        b = (
            p2.astype(np.uint8) + p3 + p4 + p5
            + p6 + p7 + p8 + p9
        )
        a = (
            (~p2 & p3).astype(np.uint8)
            + (~p3 & p4)
            + (~p4 & p5)
            + (~p5 & p6)
            + (~p6 & p7)
            + (~p7 & p8)
            + (~p8 & p9)
            + (~p9 & p2)
        )
        m1 = c & (b >= 2) & (b <= 6) & (a == 1) & ~(p2 & p4 & p6) & ~(p4 & p6 & p8)
        if m1.any():
            img[1:-1, 1:-1] &= ~m1
            changed = True

        # Sub-iter 2
        c, p2, p3, p4, p5, p6, p7, p8, p9 = _neighbors(img)
        b = (
            p2.astype(np.uint8) + p3 + p4 + p5
            + p6 + p7 + p8 + p9
        )
        a = (
            (~p2 & p3).astype(np.uint8)
            + (~p3 & p4)
            + (~p4 & p5)
            + (~p5 & p6)
            + (~p6 & p7)
            + (~p7 & p8)
            + (~p8 & p9)
            + (~p9 & p2)
        )
        m2 = c & (b >= 2) & (b <= 6) & (a == 1) & ~(p2 & p4 & p8) & ~(p2 & p6 & p8)
        if m2.any():
            img[1:-1, 1:-1] &= ~m2
            changed = True

        if not changed:
            break

    # 4 方向 L-角冗余清理：在绝不破坏 8-连通的前提下消除斜线阶梯伪分叉像素
    for corner_dir in range(4):
        c, p2, p3, p4, p5, p6, p7, p8, p9 = _neighbors(img)
        if corner_dir == 0:
            rm = c & p2 & p4 & (~p6) & (~p7) & (~p8)
        elif corner_dir == 1:
            rm = c & p4 & p6 & (~p8) & (~p9) & (~p2)
        elif corner_dir == 2:
            rm = c & p6 & p8 & (~p2) & (~p3) & (~p4)
        else:
            rm = c & p8 & p2 & (~p4) & (~p5) & (~p6)
        if rm.any():
            img[1:-1, 1:-1] &= ~rm

    return img[1:-1, 1:-1]


def _polyline_length(pts: Sequence[tuple[float, float]]) -> float:
    total = 0.0
    for i in range(len(pts) - 1):
        total += math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
    return total


def _unit_tangent_from_start(pts: Sequence[tuple[float, float]], probe_mm: float = 1.0) -> tuple[float, float]:
    """计算折线从起点出发在 `probe_mm` 距离处的单位切向量（用于交叉口 180° 穿通匹配）。"""
    if len(pts) < 2:
        return (0.0, 0.0)
    x0, y0 = pts[0]
    acc = 0.0
    tx, ty = pts[-1]
    for i in range(1, len(pts)):
        x1, y1 = pts[i]
        seg = math.hypot(x1 - pts[i - 1][0], y1 - pts[i - 1][1])
        acc += seg
        tx, ty = x1, y1
        if acc >= probe_mm:
            break
    dx, dy = tx - x0, ty - y0
    norm = math.hypot(dx, dy)
    if norm < 1e-9:
        return (0.0, 0.0)
    return (dx / norm, dy / norm)


def _extract_skeleton_polylines(
    skel: np.ndarray,
    mm_per_px_x: float,
    mm_per_px_y: float,
    prune_spur_mm: float = 0.6,
) -> list[tuple[list[tuple[float, float]], bool]]:
    """将单像素骨架转为物理毫米坐标折线列表 `(points, closed)`，含交叉团合并、毛刺剪枝与交叉穿通。"""
    ys, xs = np.nonzero(skel)
    if ys.size == 0:
        return []

    pix_set: set[tuple[int, int]] = set(zip(ys.tolist(), xs.tolist()))
    nbrs: dict[tuple[int, int], list[tuple[int, int]]] = {}
    offsets = ((-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1))
    for p in pix_set:
        py, px = p
        nl = []
        for dy, dx in offsets:
            q = (py + dy, px + dx)
            if q in pix_set:
                nl.append(q)
        nbrs[p] = nl

    def _to_mm(p: tuple[int, int]) -> tuple[float, float]:
        return ((p[1] + 0.5) * mm_per_px_x, (p[0] + 0.5) * mm_per_px_y)

    # 1. 节点构建：合并相邻的 deg>=3 交叉像素团为单个逻辑交叉节点，deg==1 为端点节点
    pix_to_node: dict[tuple[int, int], int] = {}
    node_pos: dict[int, tuple[float, float]] = {}
    node_pixels: dict[int, list[tuple[int, int]]] = {}
    next_nid = 0

    junc_unvis = {p for p, nl in nbrs.items() if len(nl) >= 3}
    while junc_unvis:
        seed = next(iter(junc_unvis))
        stack = [seed]
        junc_unvis.remove(seed)
        cluster: list[tuple[int, int]] = []
        while stack:
            cur = stack.pop()
            cluster.append(cur)
            for q in nbrs[cur]:
                if q in junc_unvis:
                    junc_unvis.remove(q)
                    stack.append(q)
        nid = next_nid
        next_nid += 1
        cx = sum((p[1] + 0.5) * mm_per_px_x for p in cluster) / len(cluster)
        cy = sum((p[0] + 0.5) * mm_per_px_y for p in cluster) / len(cluster)
        node_pos[nid] = (cx, cy)
        node_pixels[nid] = cluster
        for p in cluster:
            pix_to_node[p] = nid

    for p, nl in nbrs.items():
        if len(nl) == 1:
            nid = next_nid
            next_nid += 1
            node_pos[nid] = _to_mm(p)
            node_pixels[nid] = [p]
            pix_to_node[p] = nid

    # 2. 提取全部节点间枝段与独立闭合环
    #    edges: edge_id -> [u, v, pts_mm]
    edges: dict[int, list] = {}
    next_eid = 0
    visited_dir_steps: set[tuple[tuple[int, int], tuple[int, int]]] = set()
    visited_chain_pix: set[tuple[int, int]] = set()
    direct_node_pairs: set[tuple[int, int]] = set()
    pure_loops: list[list[tuple[float, float]]] = []

    for nid, plist in node_pixels.items():
        for p in plist:
            for q in nbrs[p]:
                if q in pix_to_node:
                    v = pix_to_node[q]
                    if v == nid:
                        continue
                    pair = (nid, v) if nid < v else (v, nid)
                    if pair in direct_node_pairs:
                        continue
                    direct_node_pairs.add(pair)
                    edges[next_eid] = [nid, v, [node_pos[nid], node_pos[v]]]
                    next_eid += 1
                    continue

                if (p, q) in visited_dir_steps:
                    continue
                visited_dir_steps.add((p, q))
                chain: list[tuple[int, int]] = [q]
                visited_chain_pix.add(q)
                prev, cur = p, q
                end_nid: int | None = None
                while True:
                    # cur 为 deg==2 链像素，找除 prev 外的唯一后继
                    nxt_cands = [x for x in nbrs[cur] if x != prev]
                    if not nxt_cands:
                        break
                    nxt = nxt_cands[0]
                    if nxt in pix_to_node:
                        end_nid = pix_to_node[nxt]
                        visited_dir_steps.add((nxt, cur))
                        break
                    if nxt == q:
                        # 异常环接回起点，直接终止
                        break
                    chain.append(nxt)
                    visited_chain_pix.add(nxt)
                    prev, cur = cur, nxt

                if end_nid is not None:
                    pts = [node_pos[nid]] + [_to_mm(cp) for cp in chain] + [node_pos[end_nid]]
                    edges[next_eid] = [nid, end_nid, pts]
                    next_eid += 1

    # 提取纯 deg==2 独立闭环（圆环、字母 O、封闭方框等）
    loop_pix = {p for p, nl in nbrs.items() if len(nl) == 2 and p not in visited_chain_pix}
    while loop_pix:
        start = next(iter(loop_pix))
        loop_pix.remove(start)
        ring: list[tuple[int, int]] = [start]
        prev = start
        cur = nbrs[start][0]
        while cur != start and cur in loop_pix:
            loop_pix.remove(cur)
            ring.append(cur)
            cands = [x for x in nbrs[cur] if x != prev]
            if not cands:
                break
            prev, cur = cur, cands[0]
        if len(ring) >= 3:
            pts = [_to_mm(p) for p in ring]
            pts.append(pts[0])
            pure_loops.append(pts)

    # 3. 迭代剪枝短毛刺（一端 deg==1，另一端 deg>=3，且长度 < prune_spur_mm）
    adj: dict[int, set[int]] = defaultdict(set)
    for eid, (u, v, _pts) in edges.items():
        adj[u].add(eid)
        adj[v].add(eid)

    def _node_deg(n: int) -> int:
        d = 0
        for eid in adj[n]:
            u, v, _ = edges[eid]
            d += 2 if u == v else 1
        return d

    def _collapse_deg2_node(n: int) -> None:
        """若剪枝后某交叉点退化为 deg==2 且连接两条不同边，则合并为单一连续边。"""
        inc = list(adj[n])
        if len(inc) != 2:
            return
        e1, e2 = inc[0], inc[1]
        u1, v1, p1 = edges[e1]
        u2, v2, p2 = edges[e2]
        if u1 == v1 or u2 == v2:
            return
        # 调整两条边方向使其在 n 处首尾相接：other1 -> n -> other2
        if v1 == n:
            other1, pts1 = u1, p1
        else:
            other1, pts1 = v1, list(reversed(p1))
        if u2 == n:
            other2, pts2 = v2, p2
        else:
            other2, pts2 = u2, list(reversed(p2))

        merged_pts = pts1 + pts2[1:]
        # 从邻接表移除旧边并写入合并边
        adj[u1].discard(e1)
        adj[v1].discard(e1)
        adj[u2].discard(e2)
        adj[v2].discard(e2)
        del edges[e1]
        del edges[e2]
        if other1 == other2:
            if len(merged_pts) >= 4:
                pure_loops.append(merged_pts)
        else:
            nonlocal next_eid
            neid = next_eid
            next_eid += 1
            edges[neid] = [other1, other2, merged_pts]
            adj[other1].add(neid)
            adj[other2].add(neid)

    spur_lim = max(0.0, float(prune_spur_mm))
    if spur_lim > 1e-4:
        while True:
            best_spur: tuple[float, int, int] | None = None  # (length, eid, junc_node)
            for eid, (u, v, pts) in edges.items():
                if u == v:
                    continue
                du, dv = _node_deg(u), _node_deg(v)
                junc = -1
                if du == 1 and dv >= 3:
                    junc = v
                elif dv == 1 and du >= 3:
                    junc = u
                if junc < 0:
                    continue
                length = _polyline_length(pts)
                if length < spur_lim:
                    if best_spur is None or length < best_spur[0]:
                        best_spur = (length, eid, junc)
            if best_spur is None:
                break
            _l, eid, junc = best_spur
            u, v, _ = edges.pop(eid)
            adj[u].discard(eid)
            adj[v].discard(eid)
            if _node_deg(junc) == 2:
                _collapse_deg2_node(junc)

    # 4. 交叉口切向穿通合并（cos < -0.75，即偏折角 < 41.4° 时贪心两两无缝穿通）
    #    stitch_partner[(node_id, edge_id)] = partner_edge_id
    stitch_partner: dict[tuple[int, int], int] = {}
    for nid, inc_set in adj.items():
        if _node_deg(nid) < 3:
            continue
        # 跳过自环边
        cands = [eid for eid in inc_set if edges[eid][0] != edges[eid][1]]
        if len(cands) < 2:
            continue
        tangents: dict[int, tuple[float, float]] = {}
        for eid in cands:
            u, v, pts = edges[eid]
            oriented = pts if u == nid else list(reversed(pts))
            tangents[eid] = _unit_tangent_from_start(oriented, probe_mm=1.0)

        pairs: list[tuple[float, int, int]] = []
        for i in range(len(cands)):
            for j in range(i + 1, len(cands)):
                ea, eb = cands[i], cands[j]
                ta, tb = tangents[ea], tangents[eb]
                dot = ta[0] * tb[0] + ta[1] * tb[1]
                if dot < -0.75:
                    pairs.append((dot, ea, eb))
        pairs.sort(key=lambda x: x[0])  # 最接近 -1.0（180° 直通）优先匹配
        used: set[int] = set()
        for _dot, ea, eb in pairs:
            if ea in used or eb in used:
                continue
            used.add(ea)
            used.add(eb)
            stitch_partner[(nid, ea)] = eb
            stitch_partner[(nid, eb)] = ea

    # 5. 按穿通配对追踪全部极大连续笔画
    results: list[tuple[list[tuple[float, float]], bool]] = [(pts, True) for pts in pure_loops]
    used_edges: set[int] = set()

    def _trace_from(start_eid: int, start_node: int) -> tuple[list[tuple[float, float]], bool]:
        pts_acc: list[tuple[float, float]] = []
        cur_eid = start_eid
        cur_entry = start_node
        closed = False
        while True:
            used_edges.add(cur_eid)
            u, v, epts = edges[cur_eid]
            seg = epts if u == cur_entry else list(reversed(epts))
            next_node = v if u == cur_entry else u
            if not pts_acc:
                pts_acc.extend(seg)
            else:
                pts_acc.extend(seg[1:])

            partner = stitch_partner.get((next_node, cur_eid))
            if partner is None:
                break
            if partner == start_eid and next_node == start_node:
                closed = True
                break
            if partner in used_edges:
                break
            cur_eid = partner
            cur_entry = next_node
        return pts_acc, closed

    # 先从所有非穿通端点（开笔画起终点）出发追踪
    for eid, (u, v, _pts) in edges.items():
        if eid in used_edges:
            continue
        if u == v:
            used_edges.add(eid)
            results.append((list(_pts), True))
            continue
        if (u, eid) not in stitch_partner:
            pts, is_closed = _trace_from(eid, u)
            if len(pts) >= 2:
                results.append((pts, is_closed))
        elif (v, eid) not in stitch_partner:
            pts, is_closed = _trace_from(eid, v)
            if len(pts) >= 2:
                results.append((pts, is_closed))

    # 再处理完全穿通闭合的环（所有节点均有穿通配对）
    for eid, (u, _v, _pts) in edges.items():
        if eid in used_edges:
            continue
        pts, is_closed = _trace_from(eid, u)
        if len(pts) >= 2:
            if not is_closed and len(pts) >= 4:
                if math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-3:
                    is_closed = True
            results.append((pts, is_closed))

    return results


# ---------------------------------------------------------------------------
# Step 2B：亚像素轮廓追踪（16 态 Marching Squares）
# ---------------------------------------------------------------------------

# 16 态 Marching Squares 边连接表（0=Top, 1=Right, 2=Bottom, 3=Left；前景位 TL=8, TR=4, BR=2, BL=1）
# 方向约定：使前景区位于有向线段右侧，确保闭环单向无歧义拼接
_MS_TABLE: dict[int, tuple[tuple[int, int], ...]] = {
    0: (),
    1: ((2, 3),),
    2: ((1, 2),),
    3: ((1, 3),),
    4: ((0, 1),),
    5: (),  # 鞍点，由中心值消歧
    6: ((0, 2),),
    7: ((0, 3),),
    8: ((3, 0),),
    9: ((2, 0),),
    10: (),  # 鞍点，由中心值消歧
    11: ((1, 0),),
    12: ((3, 1),),
    13: ((2, 1),),
    14: ((3, 2),),
    15: (),
}


def _marching_squares_contours(
    fg: np.ndarray,
    mm_per_px_x: float,
    mm_per_px_y: float,
    min_perim_mm: float = 0.5,
) -> list[tuple[list[tuple[float, float]], bool]]:
    """对前景掩膜做轻度 3×3 二项平滑后执行 16 态 Marching Squares 亚像素闭环轮廓追踪。"""
    src = np.asarray(fg, dtype=np.float32)
    h, w = src.shape
    if h < 2 or w < 2 or not (src > 0.5).any():
        return []

    # 四周补 2 像素 0 背景，确保贴边图形闭环且 3×3 平滑零边界伪影
    pad = np.zeros((h + 4, w + 4), dtype=np.float32)
    pad[2:-2, 2:-2] = src
    # 3×3 二项核平滑（消除 45°/90° 阶梯锯齿，保持半径/位置精确无偏）
    field = (
        4.0 * pad[1:-1, 1:-1]
        + 2.0 * (pad[:-2, 1:-1] + pad[2:, 1:-1] + pad[1:-1, :-2] + pad[1:-1, 2:])
        + (pad[:-2, :-2] + pad[:-2, 2:] + pad[2:, :-2] + pad[2:, 2:])
    ) * (1.0 / 16.0)
    # 保证外围一圈严格为 0.0
    field[0, :] = 0.0
    field[-1, :] = 0.0
    field[:, 0] = 0.0
    field[:, -1] = 0.0

    iso = 0.5
    tl = field[:-1, :-1]
    tr = field[:-1, 1:]
    br = field[1:, 1:]
    bl = field[1:, :-1]

    cases = (
        ((tl >= iso).astype(np.uint8) << 3)
        | ((tr >= iso).astype(np.uint8) << 2)
        | ((br >= iso).astype(np.uint8) << 1)
        | (bl >= iso).astype(np.uint8)
    )
    active_y, active_x = np.nonzero((cases > 0) & (cases < 15))
    if active_y.size == 0:
        return []

    def _interp(v0: float, v1: float) -> float:
        dv = v1 - v0
        if abs(dv) < 1e-7:
            return 0.5
        t = (iso - v0) / dv
        return 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)

    def _edge_key_and_pos(cy: int, cx: int, side: int) -> tuple[tuple[int, int, int], tuple[float, float]]:
        # side: 0=Top(H), 1=Right(V), 2=Bottom(H), 3=Left(V)
        # 注意 field[1, 1] 对应原图 (0, 0) 像素中心 (0.5*dx, 0.5*dy) -> 减 0.5 还原精确坐标
        if side == 0:
            t = _interp(float(field[cy, cx]), float(field[cy, cx + 1]))
            return (0, cy, cx), ((cx + t - 0.5) * mm_per_px_x, (cy - 0.5) * mm_per_px_y)
        if side == 1:
            t = _interp(float(field[cy, cx + 1]), float(field[cy + 1, cx + 1]))
            return (1, cy, cx + 1), ((cx + 0.5) * mm_per_px_x, (cy + t - 0.5) * mm_per_px_y)
        if side == 2:
            t = _interp(float(field[cy + 1, cx]), float(field[cy + 1, cx + 1]))
            return (0, cy + 1, cx), ((cx + t - 0.5) * mm_per_px_x, (cy + 0.5) * mm_per_px_y)
        t = _interp(float(field[cy, cx]), float(field[cy + 1, cx]))
        return (1, cy, cx), ((cx - 0.5) * mm_per_px_x, (cy + t - 0.5) * mm_per_px_y)

    next_map: dict[tuple[int, int, int], tuple[int, int, int]] = {}
    pos_map: dict[tuple[int, int, int], tuple[float, float]] = {}

    for cy, cx in zip(active_y.tolist(), active_x.tolist()):
        c = int(cases[cy, cx])
        if c == 5:
            center = 0.25 * (float(tl[cy, cx]) + float(tr[cy, cx]) + float(br[cy, cx]) + float(bl[cy, cx]))
            segs = ((0, 3), (2, 1)) if center >= iso else ((0, 1), (2, 3))
        elif c == 10:
            center = 0.25 * (float(tl[cy, cx]) + float(tr[cy, cx]) + float(br[cy, cx]) + float(bl[cy, cx]))
            segs = ((3, 2), (1, 0)) if center >= iso else ((3, 0), (1, 2))
        else:
            segs = _MS_TABLE[c]
        for s_from, s_to in segs:
            k0, p0 = _edge_key_and_pos(cy, cx, s_from)
            k1, p1 = _edge_key_and_pos(cy, cx, s_to)
            next_map[k0] = k1
            pos_map[k0] = p0
            pos_map[k1] = p1

    visited: set[tuple[int, int, int]] = set()
    contours: list[tuple[list[tuple[float, float]], bool]] = []
    for start_k in list(next_map.keys()):
        if start_k in visited:
            continue
        ring: list[tuple[float, float]] = []
        cur = start_k
        while cur not in visited and cur in next_map:
            visited.add(cur)
            ring.append(pos_map[cur])
            cur = next_map[cur]
        if len(ring) >= 3:
            if cur == start_k:
                ring.append(ring[0])
                if _polyline_length(ring) >= min_perim_mm:
                    contours.append((ring, True))
            elif _polyline_length(ring) >= min_perim_mm:
                contours.append((ring, False))

    return contours


# ---------------------------------------------------------------------------
# Step 3：迭代版 RDP 简化 + 保锐角 Chaikin 圆滑
# ---------------------------------------------------------------------------


def _rdp_open(pts: Sequence[tuple[float, float]], tol: float) -> list[tuple[float, float]]:
    """非递归迭代版 Ramer-Douglas-Peucker 折线抽稀（安全处理数万点长路径）。"""
    n = len(pts)
    if n <= 2 or tol <= 1e-6:
        return list(pts)
    tol2 = tol * tol
    keep = [False] * n
    keep[0] = True
    keep[-1] = True
    stack = [(0, n - 1)]

    while stack:
        i0, i1 = stack.pop()
        if i1 <= i0 + 1:
            continue
        ax, ay = pts[i0]
        bx, by = pts[i1]
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        max_d2 = -1.0
        far_i = -1
        for k in range(i0 + 1, i1):
            px, py = pts[k]
            if l2 < 1e-12:
                d2 = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / l2
                t = 0.0 if t < 0.0 else (1.0 if t > 1.0 else t)
                qx, qy = ax + t * dx, ay + t * dy
                d2 = (px - qx) ** 2 + (py - qy) ** 2
            if d2 > max_d2:
                max_d2 = d2
                far_i = k
        if far_i > i0 and max_d2 > tol2:
            keep[far_i] = True
            stack.append((i0, far_i))
            stack.append((far_i, i1))

    return [pts[i] for i in range(n) if keep[i]]


def rdp_simplify(pts: Sequence[tuple[float, float]], tol_mm: float, closed: bool = False) -> list[tuple[float, float]]:
    """对开折线或闭合多边形执行 RDP 简化（闭合环按最远顶点对半切分防首尾人工折角）。"""
    if len(pts) <= 2 or tol_mm <= 1e-6:
        return list(pts)
    if not closed:
        return _rdp_open(pts, tol_mm)

    ring = list(pts[:-1]) if (len(pts) >= 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-4) else list(pts)
    if len(ring) < 3:
        return list(pts)
    # 找到离 ring[0] 最远的点作为对分锚点
    x0, y0 = ring[0]
    far_idx = max(range(1, len(ring)), key=lambda i: (ring[i][0] - x0) ** 2 + (ring[i][1] - y0) ** 2)
    part1 = _rdp_open(ring[: far_idx + 1], tol_mm)
    part2 = _rdp_open(ring[far_idx:] + [ring[0]], tol_mm)
    combined = part1[:-1] + part2
    if len(combined) < 4:
        return ring + [ring[0]]
    return combined


def smooth_polyline_preserve_corners(
    pts: Sequence[tuple[float, float]],
    passes: int = 1,
    closed: bool = False,
    sharp_angle_deg: float = 115.0,
) -> list[tuple[float, float]]:
    """保锐角 Chaikin 轻度切角圆滑：夹角 < sharp_angle_deg（如 90° 直角）原位锁死，平滑圆弧更顺滑。"""
    n_pass = max(0, min(3, int(passes)))
    if n_pass == 0 or len(pts) < 3:
        return list(pts)

    cos_sharp = math.cos(math.radians(sharp_angle_deg))  # cos(115°) ≈ -0.423；相邻两向量点积越大（越折返）角越锐

    cur = list(pts)
    for _ in range(n_pass):
        if closed:
            ring = cur[:-1] if math.hypot(cur[0][0] - cur[-1][0], cur[0][1] - cur[-1][1]) < 1e-4 else cur
            m = len(ring)
            if m < 3:
                break
            nxt: list[tuple[float, float]] = []
            for i in range(m):
                p_prev = ring[(i - 1) % m]
                p_curr = ring[i]
                p_next = ring[(i + 1) % m]
                v1x, v1y = p_prev[0] - p_curr[0], p_prev[1] - p_curr[1]
                v2x, v2y = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
                l1 = math.hypot(v1x, v1y)
                l2 = math.hypot(v2x, v2y)
                if l1 < 1e-6 or l2 < 1e-6:
                    nxt.append(p_curr)
                    continue
                cos_ang = (v1x * v2x + v1y * v2y) / (l1 * l2)
                # cos_ang > cos_sharp 表示内角 < sharp_angle_deg（锐角或直角），锁定顶点不动
                if cos_ang > cos_sharp:
                    nxt.append(p_curr)
                else:
                    q1 = (0.75 * p_curr[0] + 0.25 * p_prev[0], 0.75 * p_curr[1] + 0.25 * p_prev[1])
                    q2 = (0.75 * p_curr[0] + 0.25 * p_next[0], 0.75 * p_curr[1] + 0.25 * p_next[1])
                    nxt.append(q1)
                    nxt.append(q2)
            cur = nxt + [nxt[0]] if nxt else cur
        else:
            m = len(cur)
            if m < 3:
                break
            nxt = [cur[0]]
            for i in range(1, m - 1):
                p_prev = cur[i - 1]
                p_curr = cur[i]
                p_next = cur[i + 1]
                v1x, v1y = p_prev[0] - p_curr[0], p_prev[1] - p_curr[1]
                v2x, v2y = p_next[0] - p_curr[0], p_next[1] - p_curr[1]
                l1 = math.hypot(v1x, v1y)
                l2 = math.hypot(v2x, v2y)
                if l1 < 1e-6 or l2 < 1e-6:
                    nxt.append(p_curr)
                    continue
                cos_ang = (v1x * v2x + v1y * v2y) / (l1 * l2)
                if cos_ang > cos_sharp:
                    nxt.append(p_curr)
                else:
                    q1 = (0.75 * p_curr[0] + 0.25 * p_prev[0], 0.75 * p_curr[1] + 0.25 * p_prev[1])
                    q2 = (0.75 * p_curr[0] + 0.25 * p_next[0], 0.75 * p_curr[1] + 0.25 * p_next[1])
                    nxt.append(q1)
                    nxt.append(q2)
            nxt.append(cur[-1])
            cur = nxt
    return cur


# ---------------------------------------------------------------------------
# 对外主入口
# ---------------------------------------------------------------------------


def vectorize_bitmap_with_stats(
    image_source: str | Path | Image.Image,
    width_mm: float,
    height_mm: float | None = None,
    cfg: VectorizeConfig | None = None,
    *,
    layer_id: str = "vectorized_lines",
    content_type: str = "vector_engrave",
    power_permille: int | None = None,
    speed_mm_s: float | None = None,
) -> tuple[list[VectorPath], dict]:
    """将位图矢量化为标准 `list[VectorPath]` 并返回详细诊断统计（供交互预览弹窗与单测使用）。"""
    t0 = time.perf_counter()
    c = cfg if cfg is not None else VectorizeConfig()
    img = image_source.convert("L") if isinstance(image_source, Image.Image) else Image.open(image_source).convert("L")
    src_w, src_h = img.size
    if src_w <= 0 or src_h <= 0:
        return [], {"path_count": 0, "segment_count": 0, "total_length_mm": 0.0, "est_seconds": 0.0, "elapsed_ms": 0.0}

    w_mm = max(1.0, float(width_mm))
    h_mm = (w_mm * src_h / src_w) if height_mm is None else max(1.0, float(height_mm))

    # 1. 按 max_trace_px 等比降采样，防止 4K 原图耗时过大同时维持亚 0.05 mm 精度
    max_px = max(64, int(c.max_trace_px))
    if max(src_w, src_h) > max_px:
        scale = max_px / float(max(src_w, src_h))
        work_w = max(8, int(round(src_w * scale)))
        work_h = max(8, int(round(src_h * scale)))
        work_img = img.resize((work_w, work_h), Image.Resampling.LANCZOS)
    else:
        work_w, work_h = src_w, src_h
        work_img = img

    if c.invert:
        work_img = Image.fromarray(255 - np.asarray(work_img, dtype=np.uint8), mode="L")

    denoise_r = max(0, min(3, int(c.denoise_radius)))
    if denoise_r > 0:
        work_img = work_img.filter(ImageFilter.MedianFilter(size=2 * denoise_r + 1))

    gray = np.asarray(work_img, dtype=np.uint8)
    mm_per_px_x = w_mm / float(work_w)
    mm_per_px_y = h_mm / float(work_h)

    t_mode = str(c.threshold_mode or "otsu").strip().lower()
    thresh_used: int | None = None
    if t_mode == "adaptive":
        fg = adaptive_threshold_mask(gray, block_px=c.adaptive_block_px, offset=c.adaptive_offset)
    elif t_mode == "manual":
        thresh_used = max(1, min(254, int(c.manual_threshold)))
        fg = gray < thresh_used
    else:
        thresh_used = otsu_threshold(gray)
        fg = gray <= thresh_used

    fg = remove_small_blobs(fg, min_blob_px=c.min_blob_px, connectivity=8)

    # 2. 中心线或轮廓追踪
    v_mode = str(c.mode or "centerline").strip().lower()
    if v_mode == "outline":
        raw_polys = _marching_squares_contours(fg, mm_per_px_x, mm_per_px_y, min_perim_mm=0.5)
    else:
        skel = zhang_suen_thin(fg)
        raw_polys = _extract_skeleton_polylines(skel, mm_per_px_x, mm_per_px_y, prune_spur_mm=c.prune_spur_mm)

    # 3. RDP 抽稀 + 保锐角圆滑 + 过滤微段 -> 输出标准 VectorPath（局部坐标 0..w_mm, 0..h_mm）
    tol = max(0.0, float(c.simplify_tol_mm))
    out_paths: list[VectorPath] = []
    total_segs = 0
    total_len = 0.0
    min_seg_filter = max(0.05, min(0.12, tol * 0.8 if tol > 0 else 0.06))

    for pts, is_closed in raw_polys:
        if len(pts) < 2:
            continue
        simp = rdp_simplify(pts, tol_mm=tol, closed=is_closed)
        if c.smooth_passes > 0 and len(simp) >= 3:
            simp = smooth_polyline_preserve_corners(simp, passes=c.smooth_passes, closed=is_closed)
        simp = filter_and_merge_points(simp, closed=is_closed, min_seg_mm=min_seg_filter, collinear_tol_mm=0.005)
        if len(simp) < 2:
            continue
        # 严格钳位到对象包围盒内
        clamped = [
            (round(max(0.0, min(w_mm, p[0])), 3), round(max(0.0, min(h_mm, p[1])), 3))
            for p in simp
        ]
        plen = _polyline_length(clamped)
        if plen < 0.15:
            continue
        out_paths.append(
            VectorPath(
                points=clamped,
                closed=is_closed,
                layer_id=layer_id,
                content_type=content_type,
                power_permille=power_permille,
                speed_mm_s=speed_mm_s,
                min_power_permille=0,
                is_raster=False,
                meta={"vectorize_mode": v_mode},
            )
        )
        total_segs += len(clamped) - 1
        total_len += plen

    eff_spd = float(speed_mm_s) if (speed_mm_s is not None and speed_mm_s > 0) else 35.0
    # 估算加工耗时（烧灼里程 + 每路径约 0.15 s 空移与拐角阻尼开销）
    est_s = (total_len / max(5.0, eff_spd)) + len(out_paths) * 0.15
    dt_ms = (time.perf_counter() - t0) * 1000.0

    stats = {
        "mode": v_mode,
        "threshold_mode": t_mode,
        "threshold_used": thresh_used,
        "work_size_px": (work_w, work_h),
        "path_count": len(out_paths),
        "segment_count": total_segs,
        "total_length_mm": round(total_len, 2),
        "est_seconds": round(est_s, 1),
        "elapsed_ms": round(dt_ms, 1),
    }
    return out_paths, stats


def vectorize_bitmap(
    image_source: str | Path | Image.Image,
    width_mm: float,
    height_mm: float | None = None,
    cfg: VectorizeConfig | None = None,
    *,
    layer_id: str = "vectorized_lines",
    content_type: str = "vector_engrave",
    power_permille: int | None = None,
    speed_mm_s: float | None = None,
) -> list[VectorPath]:
    """将位图提取为单线中心线或亚像素轮廓 `list[VectorPath]`。"""
    paths, _ = vectorize_bitmap_with_stats(
        image_source,
        width_mm=width_mm,
        height_mm=height_mm,
        cfg=cfg,
        layer_id=layer_id,
        content_type=content_type,
        power_permille=power_permille,
        speed_mm_s=speed_mm_s,
    )
    return paths
