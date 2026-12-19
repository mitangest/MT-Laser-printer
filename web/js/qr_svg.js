/**
 * 纯本地零外部依赖标准 QR Code (ISO/IEC 18004, Byte Mode, EC Level M, Version 1..6) SVG 矢量生成器。
 * 用于「一机一码」机身扫码直达下单（支持最长 106 字节 UTF-8 URL），竞赛断外网仍 100% 可用。
 */

// GF(256) 指数/对数表（本原多项式 x^8 + x^4 + x^3 + x^2 + 1 = 0x11D）
const GF_EXP = new Uint8Array(512);
const GF_LOG = new Uint8Array(256);
(() => {
  let x = 1;
  for (let i = 0; i < 255; i++) {
    GF_EXP[i] = x;
    GF_LOG[x] = i;
    x <<= 1;
    if (x & 0x100) x ^= 0x11d;
  }
  for (let i = 255; i < 512; i++) GF_EXP[i] = GF_EXP[i - 255];
})();

function gfMul(a, b) {
  if (a === 0 || b === 0) return 0;
  return GF_EXP[GF_LOG[a] + GF_LOG[b]];
}

function rsGeneratorPoly(ecLen) {
  let poly = [1];
  for (let i = 0; i < ecLen; i++) {
    const next = new Array(poly.length + 1).fill(0);
    const factor = GF_EXP[i];
    for (let j = 0; j < poly.length; j++) {
      next[j] ^= poly[j];
      next[j + 1] ^= gfMul(poly[j], factor);
    }
    poly = next;
  }
  return poly;
}

function rsComputeEc(dataBytes, ecLen) {
  const gen = rsGeneratorPoly(ecLen);
  const rem = new Uint8Array(ecLen);
  for (let i = 0; i < dataBytes.length; i++) {
    const factor = dataBytes[i] ^ rem[0];
    rem.copyWithin(0, 1);
    rem[ecLen - 1] = 0;
    if (factor !== 0) {
      for (let j = 0; j < ecLen; j++) {
        rem[j] ^= gfMul(gen[j + 1], factor);
      }
    }
  }
  return rem;
}

// ISO/IEC 18004 EC Level M 标准参数（Version 1..6）
const QR_VER_M = [
  null,
  { ver: 1, size: 21, dataCw: 16,  blocks: 1, ecPerBlock: 10, align: [] },
  { ver: 2, size: 25, dataCw: 28,  blocks: 1, ecPerBlock: 16, align: [6, 18] },
  { ver: 3, size: 29, dataCw: 44,  blocks: 1, ecPerBlock: 26, align: [6, 22] },
  { ver: 4, size: 33, dataCw: 64,  blocks: 2, ecPerBlock: 18, align: [6, 26] },
  { ver: 5, size: 37, dataCw: 86,  blocks: 2, ecPerBlock: 24, align: [6, 30] },
  { ver: 6, size: 41, dataCw: 108, blocks: 4, ecPerBlock: 16, align: [6, 34] },
];

function computeFormatBits(maskIdx) {
  // EC Level M = 0b00，后接 3 位掩码编号，使用 BCH(15,5) G(x)=0x537 与异或掩码 0x5412
  const data = (0 << 3) | (maskIdx & 7);
  let rem = data << 10;
  for (let i = 14; i >= 10; i--) {
    if ((rem >> i) & 1) rem ^= 0x537 << (i - 10);
  }
  return ((data << 10) | rem) ^ 0x5412;
}

function maskCond(maskIdx, r, c) {
  switch (maskIdx) {
    case 0: return ((r + c) % 2) === 0;
    case 1: return (r % 2) === 0;
    case 2: return (c % 3) === 0;
    case 3: return ((r + c) % 3) === 0;
    case 4: return ((Math.floor(r / 2) + Math.floor(c / 3)) % 2) === 0;
    case 5: return (((r * c) % 2) + ((r * c) % 3)) === 0;
    case 6: return ((((r * c) % 2) + ((r * c) % 3)) % 2) === 0;
    case 7: return ((((r + c) % 2) + ((r * c) % 3)) % 2) === 0;
    default: return false;
  }
}

function buildCodewords(utf8Bytes, spec) {
  const bits = [];
  const pushBits = (val, n) => {
    for (let i = n - 1; i >= 0; i--) bits.push((val >> i) & 1);
  };
  // Byte Mode (0100) + 8-bit 字节长度（Version 1..6 均为 8-bit）
  pushBits(0b0100, 4);
  pushBits(utf8Bytes.length, 8);
  for (const b of utf8Bytes) pushBits(b, 8);

  const maxBits = spec.dataCw * 8;
  // Terminator（至多 4 个 0）+ 对齐字节边界
  const term = Math.min(4, maxBits - bits.length);
  for (let i = 0; i < term; i++) bits.push(0);
  while (bits.length % 8 !== 0) bits.push(0);

  const dataCw = [];
  for (let i = 0; i < bits.length; i += 8) {
    let byteVal = 0;
    for (let j = 0; j < 8; j++) byteVal = (byteVal << 1) | bits[i + j];
    dataCw.push(byteVal);
  }
  // 标准交替补齐码字 0xEC / 0x11
  let padToggle = 0;
  while (dataCw.length < spec.dataCw) {
    dataCw.push(padToggle === 0 ? 0xec : 0x11);
    padToggle ^= 1;
  }

  // 分块计算 Reed-Solomon 纠错码字并按标准交织
  const blkLen = spec.dataCw / spec.blocks;
  const dataBlocks = [];
  const ecBlocks = [];
  for (let b = 0; b < spec.blocks; b++) {
    const slice = dataCw.slice(b * blkLen, (b + 1) * blkLen);
    dataBlocks.push(slice);
    ecBlocks.push(rsComputeEc(slice, spec.ecPerBlock));
  }

  const finalCw = [];
  for (let i = 0; i < blkLen; i++) {
    for (let b = 0; b < spec.blocks; b++) finalCw.push(dataBlocks[b][i]);
  }
  for (let i = 0; i < spec.ecPerBlock; i++) {
    for (let b = 0; b < spec.blocks; b++) finalCw.push(ecBlocks[b][i]);
  }
  return finalCw;
}

function buildBaseGrid(spec) {
  const n = spec.size;
  const grid = Array.from({ length: n }, () => new Uint8Array(n));
  const isFunc = Array.from({ length: n }, () => new Uint8Array(n));

  const setFunc = (r, c, dark) => {
    if (r < 0 || r >= n || c < 0 || c >= n) return;
    grid[r][c] = dark ? 1 : 0;
    isFunc[r][c] = 1;
  };

  // 三个 7x7 位置探测图形 + 1 格白色分隔符
  const drawFinder = (r0, c0) => {
    for (let dr = -1; dr <= 7; dr++) {
      for (let dc = -1; dc <= 7; dc++) {
        const r = r0 + dr, c = c0 + dc;
        if (r < 0 || r >= n || c < 0 || c >= n) continue;
        const inOuter = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6;
        const onBorder = dr === 0 || dr === 6 || dc === 0 || dc === 6;
        const inCore = dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4;
        setFunc(r, c, inOuter && (onBorder || inCore));
      }
    }
  };
  drawFinder(0, 0);
  drawFinder(0, n - 7);
  drawFinder(n - 7, 0);

  // 定时图形 (Timing Patterns)
  for (let i = 8; i < n - 8; i++) {
    setFunc(6, i, (i % 2) === 0);
    setFunc(i, 6, (i % 2) === 0);
  }

  // 对齐图形 (Alignment Patterns, Version >= 2)
  for (const ar of spec.align) {
    for (const ac of spec.align) {
      if (isFunc[ar][ac]) continue;
      for (let dr = -2; dr <= 2; dr++) {
        for (let dc = -2; dc <= 2; dc++) {
          const dist = Math.max(Math.abs(dr), Math.abs(dc));
          setFunc(ar + dr, ac + dc, dist !== 1);
        }
      }
    }
  }

  // 预留格式信息区 + 固定暗模块 (4*V + 9, 8)
  for (let i = 0; i <= 8; i++) {
    if (!isFunc[8][i]) setFunc(8, i, false);
    if (!isFunc[i][8]) setFunc(i, 8, false);
  }
  for (let i = n - 8; i < n; i++) {
    if (!isFunc[8][i]) setFunc(8, i, false);
    if (!isFunc[i][8]) setFunc(i, 8, false);
  }
  setFunc(n - 8, 8, true);

  return { grid, isFunc };
}

function writeFormatInfo(grid, maskIdx) {
  const n = grid.length;
  const bits = computeFormatBits(maskIdx);
  // 拷贝 1：左上 Finder 周边（bit 0 在左上 (8,0)，bit 14 在 (0,8)）
  const coordsA = [
    [8, 0], [8, 1], [8, 2], [8, 3], [8, 4], [8, 5], [8, 7], [8, 8],
    [7, 8], [5, 8], [4, 8], [3, 8], [2, 8], [1, 8], [0, 8],
  ];
  // 拷贝 2：左下竖排 (bit 0..6) + 右上横排 (bit 7..14)
  const coordsB = [
    [n - 1, 8], [n - 2, 8], [n - 3, 8], [n - 4, 8], [n - 5, 8], [n - 6, 8], [n - 7, 8],
    [8, n - 8], [8, n - 7], [8, n - 6], [8, n - 5], [8, n - 4], [8, n - 3], [8, n - 2], [8, n - 1],
  ];
  for (let i = 0; i < 15; i++) {
    const bit = (bits >> (14 - i)) & 1;
    grid[coordsA[i][0]][coordsA[i][1]] = bit;
    grid[coordsB[i][0]][coordsB[i][1]] = bit;
  }
}

function evaluatePenalty(grid) {
  const n = grid.length;
  let score = 0;
  // 规则 1：同色连续行/列
  for (let r = 0; r < n; r++) {
    let run = 1;
    for (let c = 1; c < n; c++) {
      if (grid[r][c] === grid[r][c - 1]) {
        run++;
        if (run === 5) score += 3;
        else if (run > 5) score += 1;
      } else run = 1;
    }
  }
  for (let c = 0; c < n; c++) {
    let run = 1;
    for (let r = 1; r < n; r++) {
      if (grid[r][c] === grid[r - 1][c]) {
        run++;
        if (run === 5) score += 3;
        else if (run > 5) score += 1;
      } else run = 1;
    }
  }
  // 规则 2：2x2 同色块
  for (let r = 0; r < n - 1; r++) {
    for (let c = 0; c < n - 1; c++) {
      const v = grid[r][c];
      if (v === grid[r][c + 1] && v === grid[r + 1][c] && v === grid[r + 1][c + 1]) score += 3;
    }
  }
  // 规则 4：暗模块比例平衡
  let dark = 0;
  for (let r = 0; r < n; r++) for (let c = 0; c < n; c++) dark += grid[r][c];
  const pct = (dark * 100) / (n * n);
  score += Math.floor(Math.abs(pct - 50) / 5) * 10;
  return score;
}

/**
 * 将字符串编码为标准 QR Code 布尔矩阵（自动选择最小合适版本 1..6）。
 * @param {string} text
 * @returns {{ version: number, size: number, mask: number, matrix: Uint8Array[] }}
 */
export function encodeQrMatrix(text) {
  const utf8 = new TextEncoder().encode(String(text || ''));
  let spec = null;
  for (let v = 1; v <= 6; v++) {
    if (utf8.length <= QR_VER_M[v].dataCw - 2) {
      spec = QR_VER_M[v];
      break;
    }
  }
  if (!spec) {
    throw new Error(`二维码内容过长（${utf8.length} B > 106 B）`);
  }

  const codewords = buildCodewords(utf8, spec);
  const { grid: baseGrid, isFunc } = buildBaseGrid(spec);
  const n = spec.size;

  // 按标准之字形从右下向上下交替填充码字位
  let bitIdx = 0;
  const totalBits = codewords.length * 8;
  let upward = true;
  for (let right = n - 1; right >= 1; right -= 2) {
    if (right === 6) right = 5;
    for (let step = 0; step < n; step++) {
      const r = upward ? (n - 1 - step) : step;
      for (let dc = 0; dc < 2; dc++) {
        const c = right - dc;
        if (isFunc[r][c]) continue;
        let bit = 0;
        if (bitIdx < totalBits) {
          bit = (codewords[bitIdx >> 3] >> (7 - (bitIdx & 7))) & 1;
          bitIdx++;
        }
        baseGrid[r][c] = bit;
      }
    }
    upward = !upward;
  }

  // 选择惩罚分最低的最优掩码 (0..7)
  let bestMask = 0;
  let bestScore = Infinity;
  let bestGrid = null;
  for (let m = 0; m < 8; m++) {
    const cand = baseGrid.map((row) => new Uint8Array(row));
    for (let r = 0; r < n; r++) {
      for (let c = 0; c < n; c++) {
        if (!isFunc[r][c] && maskCond(m, r, c)) cand[r][c] ^= 1;
      }
    }
    writeFormatInfo(cand, m);
    const sc = evaluatePenalty(cand);
    if (sc < bestScore) {
      bestScore = sc;
      bestMask = m;
      bestGrid = cand;
    }
  }

  return { version: spec.ver, size: n, mask: bestMask, matrix: bestGrid };
}

/**
 * 将字符串渲染为可缩放矢量 QR SVG 字符串（带标准 4 模块白色静区）。
 */
export function renderQrSvg(text, { size = 240, margin = 4, fg = '#0F172A', bg = '#FFFFFF', title = '' } = {}) {
  const { size: n, matrix } = encodeQrMatrix(text);
  const full = n + margin * 2;
  const paths = [];
  for (let r = 0; r < n; r++) {
    for (let c = 0; c < n; c++) {
      if (matrix[r][c]) {
        paths.push(`M${c + margin},${r + margin}h1v1h-1z`);
      }
    }
  }
  const safeTitle = String(title || '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${full} ${full}" width="${size}" height="${size}" shape-rendering="crispEdges" role="img" aria-label="${safeTitle || '机台扫码下单二维码'}">` +
    (safeTitle ? `<title>${safeTitle}</title>` : '') +
    `<rect width="${full}" height="${full}" fill="${bg}"/>` +
    `<path d="${paths.join('')}" fill="${fg}"/>` +
    `</svg>`
  );
}
