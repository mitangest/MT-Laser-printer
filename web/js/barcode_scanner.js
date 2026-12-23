/**
 * 工业互联网极速条形码 / 二维码双引擎扫描溯源控制器（独立页 scan.html 专用）。
 *
 * 三重全场景兜底，确保公网 HTTPS 与比赛现场无外网纯局域网均 100% 稳定可用：
 *  1. 实时摄像头连续扫码（优先原生 BarcodeDetector + 并行纯本地 JS Code 128 抗木纹解码）；
 *  2. 手机原相机拍照 / 相册图片解码（<input capture="environment"> 在纯 HTTP 局域网亦可直调相机）；
 *  3. USB 工业扫码枪（HID 键盘模拟回车）与手动短码输入直达 `/p/{sn}` 产品数字质量护照。
 */
import { decodeCode128FromImageData, renderCode128Svg } from './barcode_c128.js?v=20261223a';

const $ = (id) => document.getElementById(id);

const HISTORY_KEY = 'mt_laser_scan_history_v1';

/**
 * 将扫码得到的原始文本（纯短码 / IIoT Handle / 完整护照链接）统一解析为规范产品序列号 sn。
 */
export function parseScannedPayloadToSn(rawText) {
  const raw = String(rawText ?? '').trim();
  if (!raw) return null;

  // 1. 完整 URL：如 https://mitangest.work/p/1 或 /p/261220A3F9?foo=bar
  const urlMatch = raw.match(/\/p\/([^/?#\s]+)/i);
  if (urlMatch && urlMatch[1]) {
    try {
      return { sn: decodeURIComponent(urlMatch[1]).trim(), sourceType: 'url', raw };
    } catch {
      return { sn: urlMatch[1].trim(), sourceType: 'url', raw };
    }
  }

  // 2. 工业互联网标识 Handle：如 88.100.MT/PROD-2601 或 88.100.MT/PROD-261220A1B2
  const handleMatch = raw.match(/88\.100\.MT\/PROD-([A-Za-z0-9_-]+)/i);
  if (handleMatch && handleMatch[1]) {
    return { sn: handleMatch[1].trim(), sourceType: 'handle', raw };
  }

  // 3. 纯短码 / 工单号：如 2601、MT2601、ORD-xxxx
  const clean = raw.replace(/^SN[:：\s-]*/i, '').trim();
  if (/^[A-Za-z0-9_-]{1,48}$/.test(clean)) {
    return { sn: clean, sourceType: 'code', raw };
  }

  return { sn: clean.slice(0, 64), sourceType: 'raw', raw };
}

function playBeep() {
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    const ctx = new Ctx();
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.type = 'sine';
    osc.frequency.setValueAtTime(1480, ctx.currentTime);
    osc.frequency.setValueAtTime(1960, ctx.currentTime + 0.06);
    gain.gain.setValueAtTime(0.12, ctx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.16);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.17);
  } catch {}
}

function loadHistory() {
  try {
    const arr = JSON.parse(sessionStorage.getItem(HISTORY_KEY) || '[]');
    return Array.isArray(arr) ? arr : [];
  } catch {
    return [];
  }
}

function saveHistory(item) {
  try {
    const cur = loadHistory().filter((x) => x.sn !== item.sn);
    cur.unshift(item);
    sessionStorage.setItem(HISTORY_KEY, JSON.stringify(cur.slice(0, 8)));
  } catch {}
}

export function initBarcodeScannerPage() {
  const videoEl = $('scanVideo');
  const stageEl = $('scanStage');
  const overlayHint = $('scanOverlayHint');
  const btnStartCam = $('btnStartCam');
  const btnStopCam = $('btnStopCam');
  const btnToggleTorch = $('btnToggleTorch');
  const btnPickPhoto = $('btnPickPhoto');
  const inpPhotoFile = $('inpScanPhotoFile');
  const inpManual = $('inpManualCode');
  const btnManualGo = $('btnManualGo');
  const chkAutoJump = $('chkAutoJump');
  const resultCard = $('scanResultCard');
  const resultRaw = $('resRawCode');
  const resultFormat = $('resFormatBadge');
  const resultSn = $('resParsedSn');
  const resultTitle = $('resPassportTitle');
  const resultStatus = $('resPassportStatus');
  const resultBarcodeSvg = $('resBarcodeSvg');
  const btnOpenPassport = $('btnOpenPassport');
  const historyList = $('scanHistoryList');
  const engineStatus = $('scanEngineBadge');
  const httpWarnBox = $('scanHttpWarn');

  let stream = null;
  let rafTimer = null;
  let running = false;
  let torchOn = false;
  let lastHitKey = '';
  let lastHitTs = 0;
  let jumpTimer = null;

  const workCanvas = document.createElement('canvas');
  const workCtx = workCanvas.getContext('2d', { willReadFrequently: true });

  // 探测原生 BarcodeDetector（Chromium/Android/Edge 硬件加速支持 Code 128 + QR）
  let nativeDetector = null;
  const initNativeDetector = async () => {
    if (typeof window.BarcodeDetector !== 'function') {
      engineStatus.textContent = '解码引擎：纯本地 JS Code 128 抗木纹引擎（零外部依赖）';
      return;
    }
    try {
      const supported = await window.BarcodeDetector.getSupportedFormats();
      const wanted = ['code_128', 'qr_code', 'code_39', 'ean_13'].filter((f) => supported.includes(f));
      if (wanted.length > 0) {
        nativeDetector = new window.BarcodeDetector({ formats: wanted });
        engineStatus.textContent = `双引擎就绪：原生硬件解码 (${wanted.join('/')}) + 本地 JS 抗木纹 Code 128`;
        return;
      }
    } catch {}
    engineStatus.textContent = '解码引擎：纯本地 JS Code 128 抗木纹引擎（零外部依赖）';
  };
  initNativeDetector();

  const renderHistory = () => {
    const items = loadHistory();
    if (!items.length) {
      historyList.innerHTML = '<div class="empty-hint">暂无扫码记录，支持直接扫描 v8 极速条形码吊牌（2601）或 v7 二维码吊牌</div>';
      return;
    }
    historyList.innerHTML = items.map((it) => `
      <a class="hist-row" href="/p/${encodeURIComponent(it.sn)}">
        <div>
          <div class="hist-sn">${it.sn} <span class="hist-fmt">${it.format}</span></div>
          <div class="hist-sub">${it.title || '产品数字质量护照'} · ${it.time}</div>
        </div>
        <span class="hist-go">查看护照 →</span>
      </a>
    `).join('');
  };
  renderHistory();

  async function handleDecodeSuccess(rawValue, formatLabel) {
    const parsed = parseScannedPayloadToSn(rawValue);
    if (!parsed || !parsed.sn) return;

    const now = Date.now();
    const hitKey = `${parsed.sn}|${formatLabel}`;
    if (hitKey === lastHitKey && now - lastHitTs < 2400) return;
    lastHitKey = hitKey;
    lastHitTs = now;

    playBeep();
    if (navigator.vibrate) {
      try { navigator.vibrate(75); } catch {}
    }

    const passportUrl = `/p/${encodeURIComponent(parsed.sn)}`;
    resultCard.classList.remove('hidden');
    resultRaw.textContent = parsed.raw;
    resultFormat.textContent = formatLabel;
    resultSn.textContent = `88.100.MT/PROD-${parsed.sn}`;
    resultTitle.textContent = '正在实时核验工业互联网数字质量护照…';
    resultStatus.textContent = '查询中';
    resultStatus.className = 'pill info';
    btnOpenPassport.href = passportUrl;

    try {
      resultBarcodeSvg.innerHTML = renderCode128Svg(parsed.sn, { barHeight: 38, quietModules: 8, showText: true });
    } catch {
      resultBarcodeSvg.innerHTML = '';
    }

    let resolvedTitle = '工业激光标刻溯源件';
    let passportOk = false;
    try {
      const resp = await fetch(`/api/v1/public/passport/${encodeURIComponent(parsed.sn)}`, { cache: 'no-store' });
      const data = await resp.json();
      if (resp.ok && data?.ok && data.passport) {
        passportOk = true;
        const p = data.passport;
        resolvedTitle = p.title || resolvedTitle;
        resultSn.textContent = p.product_handle || `88.100.MT/PROD-${parsed.sn}`;
        resultTitle.textContent = `${resolvedTitle} · 工单 ${p.order_id || '--'} · 批次 ${p.batch_no || '--'}`;
        resultStatus.textContent = p.qc_snapshot?.verdict_label || p.status || '已核验';
        resultStatus.className = 'pill ok';
      } else {
        resultTitle.textContent = data?.error || `未查询到短码 ${parsed.sn} 对应的产品记录`;
        resultStatus.textContent = '未匹配';
        resultStatus.className = 'pill warn';
      }
    } catch (err) {
      resultTitle.textContent = `核验请求失败：${err.message || err}`;
      resultStatus.textContent = '网络异常';
      resultStatus.className = 'pill warn';
    }

    const nowStr = new Date().toLocaleTimeString('zh-CN', { hour12: false });
    saveHistory({ sn: parsed.sn, format: formatLabel, title: resolvedTitle, time: nowStr });
    renderHistory();

    if (jumpTimer) {
      clearTimeout(jumpTimer);
      jumpTimer = null;
    }
    if (passportOk && chkAutoJump?.checked) {
      stopCamera();
      resultTitle.textContent += '（即将自动打开数字质量护照…）';
      jumpTimer = setTimeout(() => {
        window.location.href = passportUrl;
      }, 650);
    }
  }

  async function decodeCanvasSource(source, { fullImage = false } = {}) {
    const sw = source.videoWidth || source.naturalWidth || source.width || 0;
    const sh = source.videoHeight || source.naturalHeight || source.height || 0;
    if (sw < 64 || sh < 32) return null;

    // 1. 优先尝试浏览器原生 BarcodeDetector（同时支持 Code 128 与 QR）
    if (nativeDetector) {
      try {
        const hits = await nativeDetector.detect(source);
        if (hits && hits.length > 0 && hits[0].rawValue) {
          const fmt = String(hits[0].format || 'barcode').toUpperCase();
          return { text: hits[0].rawValue, format: `${fmt} · 原生引擎` };
        }
      } catch {}
    }

    // 2. 纯本地 JS 抗木纹 Code 128 解码器（对中心条码带先裁切提速，照片模式则全图+90°旋转兜底）
    const maxW = fullImage ? 1280 : 960;
    const scale = sw > maxW ? (maxW / sw) : 1.0;
    if (!fullImage) {
      // 摄像头实时帧：重点扫描取景窗中段（宽 92% × 高 56%），吞吐快且精准聚焦条码
      const cw = Math.round(sw * 0.92);
      const ch = Math.round(sh * 0.56);
      const cx = Math.round((sw - cw) * 0.5);
      const cy = Math.round((sh - ch) * 0.5);
      workCanvas.width = Math.max(120, Math.round(cw * scale));
      workCanvas.height = Math.max(60, Math.round(ch * scale));
      workCtx.drawImage(source, cx, cy, cw, ch, 0, 0, workCanvas.width, workCanvas.height);
      const imgData = workCtx.getImageData(0, 0, workCanvas.width, workCanvas.height);
      const hit = decodeCode128FromImageData(imgData, { minVotes: 2, tryTilt: true, tryVertical: false, scanRows: 25 });
      if (hit) return { text: hit.text, format: 'CODE_128 · 抗木纹引擎' };
      return null;
    }

    // 照片/相册静态图：全图高密扫描（支持微倾 + 竖拍 90°）
    workCanvas.width = Math.max(120, Math.round(sw * scale));
    workCanvas.height = Math.max(60, Math.round(sh * scale));
    workCtx.drawImage(source, 0, 0, workCanvas.width, workCanvas.height);
    const imgData = workCtx.getImageData(0, 0, workCanvas.width, workCanvas.height);
    const hit = decodeCode128FromImageData(imgData, { minVotes: 1, tryTilt: true, tryVertical: true, scanRows: 45 });
    if (hit) return { text: hit.text, format: 'CODE_128 · 本地精解' };
    return null;
  }

  async function scanLoopTick() {
    if (!running) return;
    try {
      if (videoEl.readyState >= 2) {
        const hit = await decodeCanvasSource(videoEl, { fullImage: false });
        if (hit) {
          await handleDecodeSuccess(hit.text, hit.format);
        }
      }
    } catch {}
    if (running) {
      rafTimer = setTimeout(scanLoopTick, 120);
    }
  }

  async function startCamera() {
    if (running) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      httpWarnBox.classList.remove('hidden');
      overlayHint.textContent = '当前为非 HTTPS 局域网环境，请点下方「拍照识条码」或直接输入短码';
      return;
    }
    try {
      overlayHint.textContent = '正在启动高清后置摄像头…';
      stream = await navigator.mediaDevices.getUserMedia({
        video: {
          facingMode: { ideal: 'environment' },
          width: { ideal: 1280 },
          height: { ideal: 720 },
        },
        audio: false,
      });
      videoEl.srcObject = stream;
      await videoEl.play();
      running = true;
      stageEl.classList.add('active');
      btnStartCam.classList.add('hidden');
      btnStopCam.classList.remove('hidden');
      overlayHint.textContent = '请将吊牌条形码或二维码横置对准取景框红线';

      // 检测手电筒补光能力
      const track = stream.getVideoTracks()[0];
      const caps = track?.getCapabilities ? track.getCapabilities() : {};
      if (caps && caps.torch) {
        btnToggleTorch.classList.remove('hidden');
      } else {
        btnToggleTorch.classList.add('hidden');
      }
      scanLoopTick();
    } catch (err) {
      httpWarnBox.classList.remove('hidden');
      overlayHint.textContent = `摄像头启动失败（${err.message || err}），可使用下方「拍照/选图识条码」`;
    }
  }

  function stopCamera() {
    running = false;
    if (rafTimer) {
      clearTimeout(rafTimer);
      rafTimer = null;
    }
    if (stream) {
      for (const t of stream.getTracks()) t.stop();
      stream = null;
    }
    videoEl.srcObject = null;
    stageEl.classList.remove('active');
    btnStartCam.classList.remove('hidden');
    btnStopCam.classList.add('hidden');
    btnToggleTorch.classList.add('hidden');
    torchOn = false;
    overlayHint.textContent = '点击「开启实时摄像头」扫条形码 / 二维码，或使用下方拍照识别';
  }

  btnStartCam?.addEventListener('click', startCamera);
  btnStopCam?.addEventListener('click', stopCamera);
  btnToggleTorch?.addEventListener('click', async () => {
    if (!stream) return;
    const track = stream.getVideoTracks()[0];
    if (!track?.applyConstraints) return;
    torchOn = !torchOn;
    try {
      await track.applyConstraints({ advanced: [{ torch: torchOn }] });
      btnToggleTorch.textContent = torchOn ? '关闭补光灯' : '开启补光灯';
    } catch {
      torchOn = false;
    }
  });

  btnPickPhoto?.addEventListener('click', () => inpPhotoFile?.click());
  inpPhotoFile?.addEventListener('change', () => {
    const file = inpPhotoFile.files?.[0];
    inpPhotoFile.value = '';
    if (!file) return;
    overlayHint.textContent = '正在对照片进行抗木纹多角度 Code 128 解码…';
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = async () => {
      try {
        const hit = await decodeCanvasSource(img, { fullImage: true });
        if (hit) {
          overlayHint.textContent = `照片识别成功：${hit.text}`;
          await handleDecodeSuccess(hit.text, `${hit.format} · 照片`);
        } else {
          overlayHint.textContent = '未能从照片中识别出有效 Code 128 条形码，请尽量拉近拍清晰并保留左右空白静区';
        }
      } finally {
        URL.revokeObjectURL(url);
      }
    };
    img.onerror = () => {
      URL.revokeObjectURL(url);
      overlayHint.textContent = '图片读取失败，请重试';
    };
    img.src = url;
  });

  const submitManual = async () => {
    const val = (inpManual?.value || '').trim();
    if (!val) return;
    await handleDecodeSuccess(val, '扫码枪 / 手动录入');
  };
  btnManualGo?.addEventListener('click', submitManual);
  inpManual?.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      submitManual();
    }
  });

  // 快捷示例按钮（演示极速条码 2601 与最新护照 1）
  document.querySelectorAll('[data-demo-code]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const code = btn.getAttribute('data-demo-code') || '';
      if (inpManual) inpManual.value = code;
      handleDecodeSuccess(code, '快捷演练码');
    });
  });

  // 页面在 HTTPS / localhost 下自动提示可直开摄像头；非安全源主动提示拍照模式
  if (!window.isSecureContext) {
    httpWarnBox.classList.remove('hidden');
  }

  window.addEventListener('pagehide', stopCamera);
}
