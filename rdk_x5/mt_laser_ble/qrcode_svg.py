"""零依赖纯 Python QR Code 编码器（ISO/IEC 18004, Version 1~5, Level L, Byte Mode）与 SVG 生成。"""

from __future__ import annotations

from typing import List, Tuple

# Version 1~5, Error Correction Level L 参数表：(version, size, data_codewords, ec_codewords, align_pos)
_VERSION_SPECS: List[Tuple[int, int, int, int, Tuple[int, ...]]] = [
    (1, 21, 19, 7, ()),
    (2, 25, 34, 10, (6, 18)),
    (3, 29, 55, 15, (6, 22)),
    (4, 33, 80, 20, (6, 26)),
    (5, 37, 108, 26, (6, 30)),
]

# 预构建 GF(256) 指数表与对数表（本原多项式 x^8 + x^4 + x^3 + x^2 + 1 = 0x11D）
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256


def _init_gf_tables() -> None:
    x = 1
    for i in range(255):
        _GF_EXP[i] = x
        _GF_LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _GF_EXP[i] = _GF_EXP[i - 255]


_init_gf_tables()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> List[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_encode(data: List[int], ec_count: int) -> List[int]:
    gen = _rs_generator_poly(ec_count)
    rem = list(data) + [0] * ec_count
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data) :]


def _select_version(byte_len: int) -> Tuple[int, int, int, int, Tuple[int, ...]]:
    for spec in _VERSION_SPECS:
        _ver, _size, data_cw, _ec_cw, _align = spec
        # 4-bit mode + 8-bit char count => 可容纳 data_cw - 2 字节
        if byte_len <= data_cw - 2:
            return spec
    raise ValueError(f"二维码内容过长（{byte_len} B > 最大 106 B）")


def _build_codewords(payload: bytes, data_cw: int, ec_cw: int) -> List[int]:
    bits: List[int] = []

    def push_bits(val: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Byte mode = 0100，Version 1..9 长度字段 8 bits
    push_bits(0b0100, 4)
    push_bits(len(payload), 8)
    for b in payload:
        push_bits(b, 8)

    cap_bits = data_cw * 8
    # Terminator (至多 4 个 0)
    term_len = min(4, cap_bits - len(bits))
    push_bits(0, term_len)
    # 字节对齐补 0
    while len(bits) % 8 != 0:
        bits.append(0)

    data_bytes = [0] * (len(bits) // 8)
    for i in range(len(data_bytes)):
        v = 0
        for b in bits[i * 8 : (i + 1) * 8]:
            v = (v << 1) | b
        data_bytes[i] = v

    # 交替填充 0xEC / 0x11 直到满足数据码字数
    pad_idx = 0
    while len(data_bytes) < data_cw:
        data_bytes.append(0xEC if (pad_idx % 2 == 0) else 0x11)
        pad_idx += 1

    ec_bytes = _rs_encode(data_bytes, ec_cw)
    return data_bytes + ec_bytes


def _format_bits_level_l(mask_id: int) -> int:
    """计算 EC Level L (01) + 3-bit mask 的 15-bit BCH 格式信息。"""
    data = (0b01 << 3) | (mask_id & 0x07)
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    return ((data << 10) | rem) ^ 0x5412


def _mask_cond(mask_id: int, r: int, c: int) -> bool:
    if mask_id == 0:
        return (r + c) % 2 == 0
    if mask_id == 1:
        return r % 2 == 0
    if mask_id == 2:
        return c % 3 == 0
    if mask_id == 3:
        return (r + c) % 3 == 0
    if mask_id == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask_id == 5:
        return ((r * c) % 2) + ((r * c) % 3) == 0
    if mask_id == 6:
        return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
    return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0


def _penalty_score(mat: List[List[int]]) -> int:
    size = len(mat)
    penalty = 0

    # Rule 1: 连续同色 >= 5
    for r in range(size):
        run_color = mat[r][0]
        run_len = 1
        for c in range(1, size):
            if mat[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = mat[r][c]
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

    for c in range(size):
        run_color = mat[0][c]
        run_len = 1
        for r in range(1, size):
            if mat[r][c] == run_color:
                run_len += 1
            else:
                if run_len >= 5:
                    penalty += 3 + (run_len - 5)
                run_color = mat[r][c]
                run_len = 1
        if run_len >= 5:
            penalty += 3 + (run_len - 5)

    # Rule 2: 2x2 同色块
    for r in range(size - 1):
        for c in range(size - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                penalty += 3

    # Rule 3: 类似定位符图案 10111010000 或 00001011101
    pat_a = (1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0)
    pat_b = (0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1)
    for r in range(size):
        row = mat[r]
        for c in range(size - 10):
            seg = tuple(row[c : c + 11])
            if seg == pat_a or seg == pat_b:
                penalty += 40
    for c in range(size):
        col = [mat[r][c] for r in range(size)]
        for r in range(size - 10):
            seg = tuple(col[r : r + 11])
            if seg == pat_a or seg == pat_b:
                penalty += 40

    # Rule 4: 黑白比例偏移 50%
    dark = sum(sum(row) for row in mat)
    total = size * size
    diff_5 = abs(dark * 100 - total * 50) // (total * 5)
    penalty += diff_5 * 10
    return penalty


def _place_format_info(mat: List[List[int]], fmt_bits: int) -> None:
    size = len(mat)

    def bit(i: int) -> int:
        return (fmt_bits >> i) & 1

    # 副本 A（左上寻像图形周围）
    coords_a = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    for idx, (r, c) in enumerate(coords_a):
        mat[r][c] = bit(14 - idx)

    # 副本 B（左下 + 右上）
    coords_b = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
        (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
        (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    for idx, (r, c) in enumerate(coords_b):
        mat[r][c] = bit(14 - idx)


def encode_qr_matrix(text: str) -> List[List[int]]:
    """将任意短文本（如局域网 URL）编码为 0/1 二维二维码矩阵。"""
    payload = text.encode("utf-8")
    version, size, data_cw, ec_cw, align_pos = _select_version(len(payload))
    codewords = _build_codewords(payload, data_cw, ec_cw)

    mat = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            func[r][c] = True

    # 1. 三个 7x7 Finder patterns + 1px 白色分隔边框
    def draw_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    set_func(r, c, 0)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    set_func(r, c, 1)
                else:
                    set_func(r, c, 0)

    draw_finder(0, 0)
    draw_finder(0, size - 7)
    draw_finder(size - 7, 0)

    # 2. Alignment patterns（Version >= 2）
    for ar in align_pos:
        for ac in align_pos:
            if func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                    set_func(ar + dr, ac + dc, val)

    # 3. Timing patterns
    for i in range(8, size - 8):
        if not func[6][i]:
            set_func(6, i, 1 if (i % 2 == 0) else 0)
        if not func[i][6]:
            set_func(i, 6, 1 if (i % 2 == 0) else 0)

    # 4. 固定 Dark Module 与 Format Info 占位
    set_func(4 * version + 9, 8, 1)
    for c in range(9):
        if not func[8][c]:
            set_func(8, c, 0)
    for r in range(9):
        if not func[r][8]:
            set_func(r, 8, 0)
    for r in range(size - 7, size):
        set_func(r, 8, 0)
    for c in range(size - 8, size):
        set_func(8, c, 0)

    # 5. Zig-zag 填充数据与 RS 纠错位流
    bit_stream: List[int] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bit_stream.append((cw >> shift) & 1)

    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1  # 跳过垂直 Timing 列
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    mat[r][c] = bit_stream[bit_idx] if bit_idx < len(bit_stream) else 0
                    bit_idx += 1
        upward = not upward
        col -= 2

    # 6. 评估 8 种掩码，择优应用并写入 15-bit 格式信息
    best_mat = mat
    best_score = 10**9
    for mask_id in range(8):
        cand = [row[:] for row in mat]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and _mask_cond(mask_id, r, c):
                    cand[r][c] ^= 1
        _place_format_info(cand, _format_bits_level_l(mask_id))
        score = _penalty_score(cand)
        if score < best_score:
            best_score = score
            best_mat = cand

    return best_mat


def render_qr_svg(text: str, quiet_zone: int = 4, dark: str = "#0b1220", light: str = "#ffffff") -> str:
    """将文本渲染为紧凑、高对比度的标准 SVG 二维码字符串（纯本地离线可用）。"""
    mat = encode_qr_matrix(text)
    size = len(mat)
    total = size + quiet_zone * 2

    path_parts: List[str] = []
    for r in range(size):
        row = mat[r]
        c = 0
        while c < size:
            if row[c]:
                start_c = c
                while c < size and row[c]:
                    c += 1
                run = c - start_c
                x = start_c + quiet_zone
                y = r + quiet_zone
                path_parts.append(f"M{x},{y}h{run}v1h-{run}z")
            else:
                c += 1

    d_attr = "".join(path_parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges" role="img" aria-label="LAN QR Code">'
        f'<rect width="{total}" height="{total}" fill="{light}"/>'
        f'<path d="{d_attr}" fill="{dark}"/>'
        f"</svg>"
    )
