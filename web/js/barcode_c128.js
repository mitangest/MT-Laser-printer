/**
 * 工业互联网零外部依赖 ISO/IEC 15417 Code 128 一维条形码编解码与矢量雕刻路径引擎。
 *
 * 能力清单：
 *  1. `encodeCode128(text)`：动态规划最优混编 Code 128B / Code 128C（偶位纯数字自动压缩为
 *     11 模块/2位极短条码，如 `2601` 仅 57 模块 / 16 根黑条）+ Modulo 103 严格校验和；
 *  2. `renderCode128Svg(text, opts)` / `renderCode128Canvas(canvas, text, opts)`：无损清晰渲染；
 *  3. `buildCode128VectorPaths(text, opts)`：专为 40W 蓝光激光设计的「光斑热扩预缩 + 纯矢量 Y 向
 *     交替竖线」走刀生成器（零 X 向双向回差，整条条码约 10 秒完成）；
 *  4. `decodeCode128FromImageData(imageData, opts)`：纯本地 JS 抗木纹/抗光斑扩散/抗倾斜解码器
 *     （采用 ISO/IEC 15417 边到边距离匹配 + 局部滑窗自适应二值化 + 正反 180° + Modulo 103 强校验，
 *     无外网 CDN、兼容所有手机/桌面浏览器）。
 */

/** ISO/IEC 15417 标准 107 项 Code 128 码表（0..105 为 6 游程 11 模块，106 为 7 游程 13 模块 Stop） */
export const CODE128_PATTERNS = [
  '212222', '222122', '222221', '121223', '121322', '131222', '122213', '122312', '132212', '221213', // 0..9
  '221312', '231212', '112232', '122132', '122231', '113222', '123122', '123221', '223211', '221132', // 10..19
  '221231', '213212', '223112', '312131', '311222', '321122', '321221', '312212', '322112', '322211', // 20..29
  '212123', '212321', '232121', '111323', '131123', '131321', '112313', '132113', '132311', '211313', // 30..39
  '231113', '231311', '112133', '112331', '132131', '113123', '113321', '133121', '313121', '211331', // 40..49
  '231131', '213113', '213311', '213131', '311123', '311321', '331121', '312113', '312311', '332111', // 50..59
  '314111', '221411', '431111', '111224', '111422', '121124', '121421', '141122', '141221', '112214', // 60..69
  '112412', '122114', '122411', '142112', '142211', '241211', '221114', '413111', '241112', '134111', // 70..79
  '111242', '121142', '121241', '114212', '124112', '124211', '411212', '421112', '421211', '212141', // 80..89
  '214121', '412121', '111143', '111341', '131141', '114113', '114311', '411113', '411311', '113141', // 90..99
  '114131', '311141', '411131', '211412', '211214', '211232', '2331112',                               // 100..106
];

const CODE_C_SWITCH = 99;
const CODE_B_SWITCH = 100;
const CODE_A_SWITCH = 101;
const START_A = 103;
const START_B = 104;
const START_C = 105;
const STOP_CODE = 106;

// 预计算码表数值矩阵与边到边（Edge-to-Edge）不变量特征，加速解码并抗激光光斑扩散
const PATTERN_WIDTHS = CODE128_PATTERNS.map((p) => Array.from(p, (ch) => ch.charCodeAt(0) - 48));
const PATTERN_EDGES = PATTERN_WIDTHS.slice(0, 106).map((w) => [
  w[0] + w[1],
  w[1] + w[2],
  w[2] + w[3],
  w[3] + w[4],
]);
const STOP_WIDTHS = PATTERN_WIDTHS[STOP_CODE];
const STOP_EDGES = [
  STOP_WIDTHS[0] + STOP_WIDTHS[1],
  STOP_WIDTHS[1] + STOP_WIDTHS[2],
  STOP_WIDTHS[2] + STOP_WIDTHS[3],
  STOP_WIDTHS[3] + STOP_WIDTHS[4],
  STOP_WIDTHS[4] + STOP_WIDTHS[5],
];

function isDigitChar(ch) {
  const c = ch.charCodeAt(0);
  return c >= 48 && c <= 57;
}

/**
 * 动态规划求解 Code 128B / 128C 最短符号序列（保证偶位数字走 Code C 极短编码）。
 * @param {string} rawText 待编码 ASCII 字符串（码值 32..126）
 */
export function encodeCode128(rawText) {
  const text = String(rawText ?? '').trim();
  if (!text) {
    throw new Error('Code 128 编码内容不能为空');
  }
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i);
    if (code < 32 || code > 126) {
      throw new Error(`Code 128 仅支持可打印 ASCII 字符，非法字符: "${text[i]}"`);
    }
  }

  const n = text.length;
  // 状态 0 = 当前处于 Code B；状态 1 = 当前处于 Code C
  const INF = 1e9;
  const dp = Array.from({ length: n + 1 }, () => [INF, INF]);
  const prev = Array.from({ length: n + 1 }, () => [null, null]);

  // 初始选择 Start B 或 Start C（花费 1 个符号）
  dp[0][0] = 1;
  prev[0][0] = { fromPos: -1, fromMode: -1, emit: [START_B] };
  dp[0][1] = 1;
  prev[0][1] = { fromPos: -1, fromMode: -1, emit: [START_C] };

  for (let i = 0; i < n; i++) {
    // 1. 允许在同位置切换 B <-> C（花费 1 个切换符）
    if (dp[i][0] + 1 < dp[i][1]) {
      dp[i][1] = dp[i][0] + 1;
      prev[i][1] = { fromPos: i, fromMode: 0, emit: [CODE_C_SWITCH] };
    }
    if (dp[i][1] + 1 < dp[i][0]) {
      dp[i][0] = dp[i][1] + 1;
      prev[i][0] = { fromPos: i, fromMode: 1, emit: [CODE_B_SWITCH] };
    }

    // 2. 在 Code B 下消费 1 个字符
    if (dp[i][0] < INF) {
      const symB = text.charCodeAt(i) - 32;
      if (dp[i][0] + 1 < dp[i + 1][0]) {
        dp[i + 1][0] = dp[i][0] + 1;
        prev[i + 1][0] = { fromPos: i, fromMode: 0, emit: [symB] };
      }
    }

    // 3. 在 Code C 下消费连续 2 位数字
    if (dp[i][1] < INF && i + 1 < n && isDigitChar(text[i]) && isDigitChar(text[i + 1])) {
      const symC = (text.charCodeAt(i) - 48) * 10 + (text.charCodeAt(i + 1) - 48);
      if (dp[i][1] + 1 < dp[i + 2][1]) {
        dp[i + 2][1] = dp[i][1] + 1;
        prev[i + 2][1] = { fromPos: i, fromMode: 1, emit: [symC] };
      }
    }
  }

  // 回溯最短符号序列（相同长度优先 Code C，黑条更少）
  let mode = dp[n][1] <= dp[n][0] ? 1 : 0;
  let pos = n;
  const chunks = [];
  while (pos >= 0 && mode >= 0) {
    const step = prev[pos][mode];
    if (!step) break;
    chunks.push(step.emit);
    pos = step.fromPos;
    mode = step.fromMode;
  }
  chunks.reverse();
  const codes = [];
  for (const ch of chunks) {
    for (const sym of ch) codes.push(sym);
  }

  // 计算 Modulo 103 校验和
  let checksum = codes[0];
  for (let i = 1; i < codes.length; i++) {
    checksum = (checksum + codes[i] * i) % 103;
  }
  codes.push(checksum, STOP_CODE);

  // 展开为模块位数组与黑条区间列表
  const bits = [];
  const bars = [];
  let cursor = 0;
  for (const code of codes) {
    const widths = PATTERN_WIDTHS[code];
    for (let k = 0; k < widths.length; k++) {
      const w = widths[k];
      const isBar = (k % 2) === 0;
      if (isBar) {
        bars.push({ x: cursor, w });
      }
      for (let m = 0; m < w; m++) {
        bits.push(isBar ? 1 : 0);
      }
      cursor += w;
    }
  }

  const startMode = codes[0] === START_C ? 'C' : (codes[0] === START_B ? 'B' : 'A');
  return {
    text,
    codes,
    checksum,
    mode: startMode,
    modules: new Uint8Array(bits),
    bars,
    barCount: bars.length,
    totalModules: cursor,
  };
}

/**
 * 渲染无损工业 Code 128 SVG 字符串（零外部依赖，适配护照页与高清打印）。
 */
export function renderCode128Svg(text, opts = {}) {
  const enc = encodeCode128(text);
  const quiet = Math.max(0, Number(opts.quietModules ?? 10));
  const barHeight = Math.max(12, Number(opts.barHeight ?? 46));
  const showText = opts.showText !== false;
  const fg = opts.fg || '#000000';
  const bg = opts.bg || '#FFFFFF';
  const totalW = enc.totalModules + quiet * 2;
  const textH = showText ? 12 : 0;
  const padY = 4;
  const totalH = padY * 2 + barHeight + textH;

  const rects = enc.bars
    .map((b) => `<rect x="${b.x + quiet}" y="${padY}" width="${b.w}" height="${barHeight}"/>`)
    .join('');

  const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const labelSvg = showText
    ? `<text x="${(totalW / 2).toFixed(2)}" y="${padY + barHeight + 9.5}" text-anchor="middle" font-family="Consolas, 'Courier New', monospace" font-size="8.2" font-weight="700" fill="${fg}">${esc(opts.label || enc.text)}</text>`
    : '';

  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${totalW} ${totalH}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="${esc(opts.title || `Code 128 条形码 ${enc.text}`)}">`
    + `<rect width="${totalW}" height="${totalH}" fill="${bg}"/>`
    + `<g fill="${fg}">${rects}</g>`
    + labelSvg
    + '</svg>';
}

/**
 * 在指定 Canvas 区域绘制像素严格对齐的高对比 Code 128 条形码。
 */
export function drawCode128ToContext(ctx, text, rect, opts = {}) {
  const enc = encodeCode128(text);
  const quiet = Math.max(0, Number(opts.quietModules ?? 10));
  const totalMods = enc.totalModules + quiet * 2;
  const { x, y, w, h } = rect;
  const bg = opts.bg || '#FFFFFF';
  const fg = opts.fg || '#000000';

  ctx.save();
  ctx.fillStyle = bg;
  ctx.fillRect(x, y, w, h);

  // 尽量整数像素对齐模块宽，消除亚像素模糊
  const rawModPx = w / totalMods;
  const modPx = rawModPx >= 2 ? Math.floor(rawModPx) : rawModPx;
  const drawW = modPx * totalMods;
  const x0 = x + Math.floor((w - drawW) * 0.5);

  ctx.fillStyle = fg;
  for (const bar of enc.bars) {
    const bx = Math.round(x0 + (quiet + bar.x) * modPx);
    const bx2 = Math.round(x0 + (quiet + bar.x + bar.w) * modPx);
    ctx.fillRect(bx, y, Math.max(1, bx2 - bx), h);
  }
  ctx.restore();

  return {
    ...enc,
    drawW,
    modPx,
  };
}

/**
 * 生成适配 40W 蓝光激光的「光斑热扩预缩 + 纯矢量 Y 向交替竖线」极速雕刻路径。
 *
 * 物理原理：
 *  - 所有线条均为严格 Y 向垂直直线（零 X 向双向回差，杜绝任何错牙锯齿）；
 *  - 每根宽 `barW` 的黑条先扣除 `kerfMm + guardMm` 得到光斑中心有效排布跨度，
 *    再按 `lineStepMm < kerfMm` 中心对称铺设竖线，确保单条内部 100% 实黑无白缝、
 *    实雕外缘与标准 1:1 模块宽误差 <= 0.03 mm；
 *  - 竖线方向自动下/上交替，相邻线仅 X 方向微移 ~0.18 mm（触发 STM32 v3.1.0 15 ms 微空移）。
 */
export function buildCode128VectorPaths(text, opts = {}) {
  const enc = encodeCode128(text);
  const x0 = Number(opts.x ?? 0);
  const y0 = Number(opts.y ?? 0);
  const barAreaW = Number(opts.w ?? 34.2);
  const barH = Number(opts.h ?? 7.0);
  const kerfMm = Number(opts.kerfMm ?? 0.24);
  const guardMm = Number(opts.guardMm ?? 0.02);
  const lineStepMm = Number(opts.lineStepMm ?? 0.215);
  const topTrimMm = Number(opts.topTrimMm ?? 0.0);

  const modMm = barAreaW / enc.totalModules;
  const yTop = Number((y0 + topTrimMm).toFixed(3));
  const yBot = Number((y0 + barH - topTrimMm).toFixed(3));
  const paths = [];
  let strokeIdx = 0;

  for (const bar of enc.bars) {
    const bx0 = x0 + bar.x * modMm;
    const bw = bar.w * modMm;
    const cx = bx0 + bw * 0.5;
    // 有效烧灼外缘宽度 = bw - guardMm；对应光斑中心跨度 = targetW - kerfMm
    const targetW = Math.max(kerfMm, bw - guardMm);
    const span = Math.max(0, targetW - kerfMm);

    let xs;
    if (span <= 0.04) {
      xs = [cx];
    } else {
      const nLines = Math.max(2, Math.ceil(span / Math.max(0.08, lineStepMm)) + 1);
      xs = [];
      for (let i = 0; i < nLines; i++) {
        const t = i / (nLines - 1);
        xs.push(cx - span * 0.5 + t * span);
      }
    }

    for (const lx of xs) {
      const rx = Number(lx.toFixed(3));
      const pA = (strokeIdx % 2 === 0) ? [rx, yTop] : [rx, yBot];
      const pB = (strokeIdx % 2 === 0) ? [rx, yBot] : [rx, yTop];
      paths.push({ closed: false, points: [pA, pB] });
      strokeIdx += 1;
    }
  }

  return {
    ...enc,
    modMm: Number(modMm.toFixed(4)),
    lineCount: paths.length,
    paths,
  };
}

// ============================================================================
// 纯本地 JS Code 128 图像解码器（抗木纹、抗光斑热扩、抗微倾、零外网依赖）
// ============================================================================

/**
 * 匹配 6 游程 Code 128 符号（结合边到边不变量距离与直接宽度距离，抗激光焦痕外扩）。
 */
function matchSymbol6(runs, startIdx) {
  const r0 = runs[startIdx];
  const r1 = runs[startIdx + 1];
  const r2 = runs[startIdx + 2];
  const r3 = runs[startIdx + 3];
  const r4 = runs[startIdx + 4];
  const r5 = runs[startIdx + 5];
  const total = r0 + r1 + r2 + r3 + r4 + r5;
  if (total < 6) return null;

  const invU = 11.0 / total;
  const w0 = r0 * invU;
  const w1 = r1 * invU;
  const w2 = r2 * invU;
  const w3 = r3 * invU;
  const w4 = r4 * invU;
  const w5 = r5 * invU;

  // 边到边特征（同向边缘间距，对全局黑条加宽/变窄 100% 免疫！）
  const e0 = w0 + w1;
  const e1 = w1 + w2;
  const e2 = w2 + w3;
  const e3 = w3 + w4;

  let bestCode = -1;
  let bestScore = 1e9;

  for (let code = 0; code < 106; code++) {
    const pe = PATTERN_EDGES[code];
    const de0 = Math.abs(e0 - pe[0]);
    if (de0 > 0.78) continue;
    const de1 = Math.abs(e1 - pe[1]);
    if (de1 > 0.78) continue;
    const de2 = Math.abs(e2 - pe[2]);
    if (de2 > 0.78) continue;
    const de3 = Math.abs(e3 - pe[3]);
    if (de3 > 0.78) continue;

    const pw = PATTERN_WIDTHS[code];
    const dwMax = Math.max(
      Math.abs(w0 - pw[0]),
      Math.abs(w1 - pw[1]),
      Math.abs(w2 - pw[2]),
      Math.abs(w3 - pw[3]),
      Math.abs(w4 - pw[4]),
      Math.abs(w5 - pw[5]),
    );
    if (dwMax > 0.82) continue;

    const edgeErr = de0 + de1 + de2 + de3;
    const widthErr = Math.abs(w0 - pw[0]) + Math.abs(w1 - pw[1]) + Math.abs(w2 - pw[2])
      + Math.abs(w3 - pw[3]) + Math.abs(w4 - pw[4]) + Math.abs(w5 - pw[5]);
    // 边到边权重更高（抗光斑外扩），直接宽度作为精细区分项
    const score = edgeErr * 1.45 + widthErr * 0.45;
    if (score < bestScore) {
      bestScore = score;
      bestCode = code;
    }
  }

  if (bestCode < 0 || bestScore > 2.35) return null;
  return { code: bestCode, score: bestScore, unit: total / 11.0 };
}

/**
 * 检验 7 游程 Stop 终止符（2331112，共 13 模块）。
 */
function matchStop7(runs, startIdx) {
  if (startIdx + 6 >= runs.length) return null;
  const r0 = runs[startIdx];
  const r1 = runs[startIdx + 1];
  const r2 = runs[startIdx + 2];
  const r3 = runs[startIdx + 3];
  const r4 = runs[startIdx + 4];
  const r5 = runs[startIdx + 5];
  const r6 = runs[startIdx + 6];
  const total = r0 + r1 + r2 + r3 + r4 + r5 + r6;
  if (total < 7) return null;

  const invU = 13.0 / total;
  const w = [r0 * invU, r1 * invU, r2 * invU, r3 * invU, r4 * invU, r5 * invU, r6 * invU];
  let edgeErr = 0;
  for (let k = 0; k < 5; k++) {
    const de = Math.abs((w[k] + w[k + 1]) - STOP_EDGES[k]);
    if (de > 0.85) return null;
    edgeErr += de;
  }
  let widthErr = 0;
  for (let k = 0; k < 7; k++) {
    const dw = Math.abs(w[k] - STOP_WIDTHS[k]);
    if (dw > 0.88) return null;
    widthErr += dw;
  }
  const score = edgeErr * 1.45 + widthErr * 0.45;
  if (score > 2.95) return null;
  return { score, unit: total / 13.0 };
}

/**
 * 将已通过 Modulo 103 校验的符号列表翻译为 ASCII 字符串（支持 A / B / C 及互相切换）。
 */
function symbolsToText(codes) {
  if (codes.length < 3) return null;
  const start = codes[0];
  let mode = start === START_A ? 'A' : (start === START_B ? 'B' : (start === START_C ? 'C' : ''));
  if (!mode) return null;

  // 最后一位是校验和，前 0..len-2 为起始 + 数据
  const dataLen = codes.length - 1;
  let sum = start;
  for (let i = 1; i < dataLen; i++) {
    sum = (sum + codes[i] * i) % 103;
  }
  if (sum !== codes[dataLen]) return null;

  let out = '';
  let shiftOnce = false;
  for (let i = 1; i < dataLen; i++) {
    const sym = codes[i];
    if (sym === START_A || sym === START_B || sym === START_C) return null;
    if (mode === 'C') {
      if (sym < 100) {
        out += sym < 10 ? `0${sym}` : `${sym}`;
      } else if (sym === CODE_B_SWITCH) {
        mode = 'B';
      } else if (sym === CODE_A_SWITCH) {
        mode = 'A';
      } else if (sym === 102) {
        // FNC1 忽略
      } else {
        return null;
      }
      continue;
    }

    const curMode = shiftOnce ? (mode === 'A' ? 'B' : 'A') : mode;
    shiftOnce = false;

    if (sym === CODE_C_SWITCH) {
      mode = 'C';
    } else if (sym === CODE_B_SWITCH && curMode === 'A') {
      mode = 'B';
    } else if (sym === CODE_A_SWITCH && curMode === 'B') {
      mode = 'A';
    } else if (sym === 98) {
      shiftOnce = true;
    } else if (sym >= 95 && sym <= 102) {
      // 控制/功能码（FNC1..4），忽略
    } else if (curMode === 'B') {
      out += String.fromCharCode(sym + 32);
    } else {
      // Code A: 0..63 -> ASCII 32..95, 64..95 -> 0..31
      out += String.fromCharCode(sym < 64 ? sym + 32 : sym - 64);
    }
  }

  const trimmed = out.trim();
  if (!trimmed) return null;
  // 拒绝含不可打印控制字符的异常串
  for (let i = 0; i < trimmed.length; i++) {
    const c = trimmed.charCodeAt(i);
    if (c < 32 || c > 126) return null;
  }
  return trimmed;
}

/**
 * 对单条游程数组（runs[idx] 为黑条起点的序列）尝试正向解析 Code 128。
 */
function decodeFromRuns(runs, firstIsBlack) {
  const n = runs.length;
  if (n < 20) return null; // 至少 Start(6) + 1字符(6) + Check(6) + Stop(7) = 25 游程
  let best = null;

  for (let i = firstIsBlack ? 0 : 1; i + 24 < n; i += 2) {
    const mStart = matchSymbol6(runs, i);
    if (!mStart) continue;
    if (mStart.code !== START_A && mStart.code !== START_B && mStart.code !== START_C) continue;

    // 静区检查：起始黑条前的白区应 >= 2.2 个模块宽（放宽以容忍近距构图，但拦截随机纹理）
    const prevWhite = i > 0 ? runs[i - 1] : 9999;
    if (prevWhite < mStart.unit * 2.1) continue;

    const codes = [mStart.code];
    let totalScore = mStart.score;
    let avgUnit = mStart.unit;
    let cursor = i + 6;
    let foundStop = false;

    while (cursor + 6 < n && codes.length <= 48) {
      // 先判断是否为 Stop（7 游程）
      if (codes.length >= 3) {
        const mStop = matchStop7(runs, cursor);
        if (mStop && Math.abs(mStop.unit - avgUnit) <= avgUnit * 0.42) {
          // 尾部静区检查
          const afterWhite = (cursor + 7 < n) ? runs[cursor + 7] : 9999;
          if (afterWhite >= avgUnit * 2.0) {
            const text = symbolsToText(codes);
            if (text) {
              const avgScore = (totalScore + mStop.score) / (codes.length + 1);
              if (!best || avgScore < best.score) {
                best = { text, score: avgScore, codes: codes.slice(), unit: avgUnit };
              }
              foundStop = true;
              break;
            }
          }
        }
      }

      if (cursor + 5 >= n) break;
      const mSym = matchSymbol6(runs, cursor);
      if (!mSym) break;
      // 单字符模块宽度与均值偏差不得超过 42%（防透视失真误匹配）
      if (Math.abs(mSym.unit - avgUnit) > avgUnit * 0.42) break;

      codes.push(mSym.code);
      totalScore += mSym.score;
      avgUnit = (avgUnit * (codes.length - 1) + mSym.unit) / codes.length;
      cursor += 6;
    }

    if (foundStop && best && best.score < 0.75) {
      return best;
    }
  }

  return best;
}

/**
 * 1D 灰度采样行 -> 多种自适应二值化策略提取游程并正反向解码（支持 0° 与 180° 倒置）。
 */
function decode1DLine(lum) {
  const L = lum.length;
  if (L < 80) return null;

  // 计算前导和用于 O(1) 局部滑窗均值
  const pref = new Float64Array(L + 1);
  let gMin = 255;
  let gMax = 0;
  for (let i = 0; i < L; i++) {
    const v = lum[i];
    pref[i + 1] = pref[i] + v;
    if (v < gMin) gMin = v;
    if (v > gMax) gMax = v;
  }
  if (gMax - gMin < 24) return null; // 低对比度纯色行直接跳过

  const winHalf = Math.max(16, Math.min(80, Math.round(L * 0.065)));
  // 3 组快速阈值策略：局部自适应(抗阴影木纹)、较敏感局部自适应(抗浅焦痕)、全局中值(高清图极速命中)
  const modes = [
    { kind: 'local', bias: 7 },
    { kind: 'local', bias: 16 },
    { kind: 'global', thresh: (gMin + gMax) * 0.5 },
  ];

  const runs = [];
  for (const mode of modes) {
    runs.length = 0;
    let curBlack = false;
    let runLen = 0;
    let firstIsBlack = false;

    for (let i = 0; i < L; i++) {
      let isBlack;
      if (mode.kind === 'global') {
        isBlack = lum[i] < mode.thresh;
      } else {
        const a = i > winHalf ? i - winHalf : 0;
        const b = i + winHalf + 1 < L ? i + winHalf + 1 : L;
        const mean = (pref[b] - pref[a]) / (b - a);
        isBlack = lum[i] < mean - mode.bias;
      }

      if (i === 0) {
        curBlack = isBlack;
        firstIsBlack = isBlack;
        runLen = 1;
      } else if (isBlack === curBlack) {
        runLen += 1;
      } else {
        runs.push(runLen);
        curBlack = isBlack;
        runLen = 1;
      }
    }
    if (runLen > 0) runs.push(runLen);
    if (runs.length < 25) continue;

    // 1. 正向解码
    const fwd = decodeFromRuns(runs, firstIsBlack);
    if (fwd) return fwd;

    // 2. 反向解码（支持吊牌倒置 180°）
    const revRuns = runs.slice().reverse();
    const revFirstBlack = (runs.length % 2 === 1) ? firstIsBlack : !firstIsBlack;
    const rev = decodeFromRuns(revRuns, revFirstBlack);
    if (rev) return rev;
  }

  return null;
}

/**
 * 沿任意角度与中心偏移提取 3 像素带宽平均灰度采样行（有效抑制木纹颗粒与传感器噪点）。
 */
function sampleScanline(gray, width, height, x0, y0, x1, y1) {
  const dx = x1 - x0;
  const dy = y1 - y0;
  const steps = Math.max(1, Math.round(Math.hypot(dx, dy)));
  const out = new Float32Array(steps);
  const ux = dx / steps;
  const uy = dy / steps;
  // 法线方向取 3 行均值滤波
  const nx = -uy;
  const ny = ux;

  for (let i = 0; i < steps; i++) {
    const cx = x0 + ux * i;
    const cy = y0 + uy * i;
    let acc = 0;
    let cnt = 0;
    for (let k = -1; k <= 1; k++) {
      const sx = Math.round(cx + nx * k);
      const sy = Math.round(cy + ny * k);
      if (sx >= 0 && sx < width && sy >= 0 && sy < height) {
        acc += gray[sy * width + sx];
        cnt += 1;
      }
    }
    out[i] = cnt > 0 ? acc / cnt : 255;
  }
  return out;
}

/**
 * 从 RGBA ImageData（来自摄像头帧或上传照片 Canvas）解码 Code 128 条形码。
 * @param {{ data: Uint8ClampedArray|Uint8Array, width: number, height: number }} imageData
 * @param {{ minVotes?: number, tryTilt?: boolean, tryVertical?: boolean, scanRows?: number }} [opts]
 * @returns {{ text: string, format: 'code_128', confidence: number, votes: number } | null}
 */
export function decodeCode128FromImageData(imageData, opts = {}) {
  if (!imageData || !imageData.data || imageData.width < 80 || imageData.height < 16) {
    return null;
  }
  const { data, width, height } = imageData;
  const minVotes = Math.max(1, Number(opts.minVotes ?? 2));
  const tryTilt = opts.tryTilt !== false;
  const tryVertical = Boolean(opts.tryVertical);
  const scanRows = Math.max(11, Number(opts.scanRows ?? 29));

  // 转单通道亮度图
  const gray = new Uint8Array(width * height);
  for (let p = 0, q = 0; p < gray.length; p++, q += 4) {
    gray[p] = (data[q] * 77 + data[q + 1] * 150 + data[q + 2] * 29) >> 8;
  }

  const votes = new Map();
  const recordHit = (hit) => {
    if (!hit) return null;
    const prev = votes.get(hit.text) || { count: 0, bestScore: 999 };
    prev.count += 1;
    if (hit.score < prev.bestScore) prev.bestScore = hit.score;
    votes.set(hit.text, prev);
    if (prev.count >= minVotes) {
      return {
        text: hit.text,
        format: 'code_128',
        confidence: Number(Math.max(0.5, 1.0 - prev.bestScore * 0.25).toFixed(3)),
        votes: prev.count,
      };
    }
    return null;
  };

  // 1. 水平密集多行扫描（从中间向外扩展，最快命中取景框中央的条码）
  const yOrder = [];
  const halfIdx = Math.floor(scanRows / 2);
  for (let step = 0; step < scanRows; step++) {
    const offset = step % 2 === 0 ? Math.floor(step / 2) : -Math.ceil(step / 2);
    const idx = halfIdx + offset;
    if (idx >= 0 && idx < scanRows) {
      const frac = 0.08 + (0.84 * idx) / Math.max(1, scanRows - 1);
      yOrder.push(Math.max(1, Math.min(height - 2, Math.round(height * frac))));
    }
  }

  for (const y of yOrder) {
    const line = sampleScanline(gray, width, height, 0, y, width - 1, y);
    const hit = decode1DLine(line);
    const ok = recordHit(hit);
    if (ok) return ok;
  }

  // 2. 抗倾斜扫描（±3.5° / ±7.5°），适配手持手机微歪拍木牌
  if (tryTilt) {
    const tilts = [-0.06, 0.06, -0.13, 0.13];
    const yFracs = [0.50, 0.36, 0.64, 0.24, 0.76];
    for (const slope of tilts) {
      const dyHalf = width * 0.5 * slope;
      for (const yf of yFracs) {
        const cy = height * yf;
        const line = sampleScanline(gray, width, height, 0, cy - dyHalf, width - 1, cy + dyHalf);
        const hit = decode1DLine(line);
        const ok = recordHit(hit);
        if (ok) return ok;
      }
    }
  }

  // 3. 可选 90° 竖拍条码扫描（相册传图或竖拿吊牌时自动兜底）
  if (tryVertical && height >= 80) {
    const cols = 19;
    for (let i = 0; i < cols; i++) {
      const x = Math.round(width * (0.10 + (0.80 * i) / (cols - 1)));
      const line = sampleScanline(gray, width, height, x, 0, x, height - 1);
      const hit = decode1DLine(line);
      const ok = recordHit(hit);
      if (ok) return ok;
    }
  }

  // 若仅有单条极高置信度命中（严格通过 Modulo 103 校验 + Stop 终止符），仍予以放行
  let fallback = null;
  for (const [text, info] of votes.entries()) {
    if (info.bestScore <= 1.15 && (!fallback || info.bestScore < fallback.bestScore)) {
      fallback = {
        text,
        format: 'code_128',
        confidence: Number(Math.max(0.5, 1.0 - info.bestScore * 0.25).toFixed(3)),
        votes: info.count,
      };
    }
  }
  return fallback;
}
