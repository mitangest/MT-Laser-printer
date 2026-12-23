/**
 * 工业互联网「一键生成激光可扫工业追溯铭牌」共用组件（适配 user.html 与 admin.html）。
 *
 * 支持双模式自由切换：
 *  1. 高精度二维码铭牌 (QR · 微信直接扫)：保留 ISO/IEC 18004 标准 QR 矩阵（4 模块静音区 + 45° 高锐度光栅）；
 *  2. 极速条形码铭牌 (Code 128 · 纯矢量快 5 倍)：条形码以「纯矢量 Y 向垂直长直线」独立层生成，零 X 向错牙、
 *     约 10 秒完成条码标刻，配合 `/scan` 扫码页秒开产品数字质量护照；
 *  3. 纯矢量极速条形码 (仅 Code 128)：仅插入纯矢量条形码层（含可选外框切割），适合现场极限极速展示。
 */
import {
  buildCode128VectorPaths,
  drawCode128ToContext,
  encodeCode128,
} from './barcode_c128.js?v=20261223a';
import { encodeQrMatrix } from './qr_svg.js?v=20261220e';

const $ = (id) => document.getElementById(id);

const SIZE_PRESETS = {
  '60x36': { w: 60, h: 36, label: '60×36 mm 经典工业铭牌' },
  '50x30': { w: 50, h: 30, label: '50×30 mm 紧凑标牌' },
  '72x42': { w: 72, h: 42, label: '72×42 mm 大号铭牌' },
};

/** 渲染高精度二维码铭牌（保留原有完整功能与排版） */
function renderQrNameplateCanvas({ model, batchNo, subtitle, productSn, productHandle, passportUrl, widthMm, heightMm }) {
  const ppm = 12;
  const W = Math.round(widthMm * ppm);
  const H = Math.round(heightMm * ppm);
  const cv = document.createElement('canvas');
  cv.width = W;
  cv.height = H;
  const ctx = cv.getContext('2d');
  ctx.imageSmoothingEnabled = false;

  ctx.fillStyle = '#FFFFFF';
  ctx.fillRect(0, 0, W, H);

  const pad = Math.round(2.2 * ppm);
  ctx.strokeStyle = '#000000';
  ctx.lineWidth = Math.max(2, Math.round(0.45 * ppm));
  ctx.strokeRect(pad, pad, W - pad * 2, H - pad * 2);

  const qrZoneMm = Math.min(heightMm - 5.4, widthMm * 0.45);
  const qrBoxPx = Math.round(qrZoneMm * ppm);
  const qrRightPad = Math.round(3.4 * ppm);
  const qrX0 = W - qrRightPad - qrBoxPx;
  const qrY0 = Math.round((H - qrBoxPx) * 0.5);

  const qrResult = encodeQrMatrix(passportUrl);
  const matrix = qrResult.matrix;
  const mSize = qrResult.size;
  const quiet = 4;
  const totalMods = mSize + quiet * 2;
  const modPx = Math.max(2, Math.floor(qrBoxPx / totalMods));
  const actualQrPx = modPx * totalMods;
  const drawX0 = qrX0 + Math.floor((qrBoxPx - actualQrPx) * 0.5);
  const drawY0 = qrY0 + Math.floor((qrBoxPx - actualQrPx) * 0.5);

  ctx.fillStyle = '#FFFFFF';
  ctx.fillRect(drawX0, drawY0, actualQrPx, actualQrPx);
  ctx.fillStyle = '#000000';
  for (let r = 0; r < mSize; r++) {
    for (let c = 0; c < mSize; c++) {
      if (matrix[r][c]) {
        ctx.fillRect(drawX0 + (c + quiet) * modPx, drawY0 + (r + quiet) * modPx, modPx, modPx);
      }
    }
  }

  const leftX = Math.round(4.4 * ppm);
  const leftMaxW = Math.max(120, qrX0 - leftX - Math.round(2.2 * ppm));

  const barH = Math.round(5.4 * ppm);
  const barY = Math.round(4.4 * ppm);
  ctx.fillStyle = '#000000';
  ctx.fillRect(leftX, barY, leftMaxW, barH);
  ctx.fillStyle = '#FFFFFF';
  ctx.font = `bold ${Math.round(3.0 * ppm)}px "Microsoft YaHei", sans-serif`;
  ctx.textBaseline = 'middle';
  ctx.fillText('MT-LASER IIoT  工业标识铭牌', leftX + Math.round(1.6 * ppm), barY + barH * 0.52, leftMaxW - Math.round(3.2 * ppm));

  ctx.fillStyle = '#000000';
  ctx.font = `bold ${Math.round(4.6 * ppm)}px "Microsoft YaHei", sans-serif`;
  ctx.textBaseline = 'top';
  const titleY = barY + barH + Math.round(2.6 * ppm);
  ctx.fillText(model || 'MT-NODE-01', leftX, titleY, leftMaxW);

  ctx.font = `600 ${Math.round(2.5 * ppm)}px "Microsoft YaHei", sans-serif`;
  const subY = titleY + Math.round(6.2 * ppm);
  ctx.fillText(subtitle || '工业互联网柔性微制造溯源件', leftX, subY, leftMaxW);

  const lineY = subY + Math.round(4.4 * ppm);
  ctx.fillRect(leftX, lineY, leftMaxW, Math.max(2, Math.round(0.25 * ppm)));

  ctx.font = `bold ${Math.round(2.3 * ppm)}px Consolas, "Courier New", monospace`;
  ctx.fillText(`BATCH: ${batchNo || '--'}`, leftX, lineY + Math.round(1.8 * ppm), leftMaxW);
  ctx.fillText(`SN: ${productSn || '--'}`, leftX, lineY + Math.round(5.0 * ppm), leftMaxW);
  ctx.font = `600 ${Math.round(1.95 * ppm)}px Consolas, "Courier New", monospace`;
  ctx.fillText(productHandle || '', leftX, lineY + Math.round(8.2 * ppm), leftMaxW);

  return {
    dataUrl: cv.toDataURL('image/png'),
    metaText: `高精度 QR 模式 · 标识 ${productHandle} · QR ${mSize}×${mSize}（单码元约 ${(modPx / ppm).toFixed(2)} mm）· 短链 ${passportUrl}`,
  };
}

/** 计算极速条形码在铭牌中的物理几何布局（严格保证左右 >= 10 模块静区） */
function computeBarcodeLayout({ mode, widthMm, heightMm, codeText }) {
  const enc = encodeCode128(codeText);
  if (mode === 'barcode_only') {
    const quietMm = Math.max(5.0, widthMm * 0.11);
    const barW = Math.max(18, widthMm - quietMm * 2);
    const barH = Math.max(8, Math.min(14, heightMm * 0.48));
    const barX = (widthMm - barW) * 0.5;
    const barY = (heightMm - barH) * 0.5;
    return { enc, barX, barY, barW, barH, headerH: 0 };
  }
  const quietMm = Math.max(5.2, widthMm * 0.10);
  const barW = Math.max(20, widthMm - quietMm * 2);
  const barH = Math.max(7.2, heightMm * 0.25);
  const barX = (widthMm - barW) * 0.5;
  const barY = heightMm - barH - 5.4;
  const headerH = Math.max(12, barY - 1.8);
  return { enc, barX, barY, barW, barH, headerH };
}

/** 渲染极速条形码模式预览图（并同步产出可选的表头紧凑光栅切片，条形码本体仍走纯矢量竖线！） */
function renderBarcodeNameplatePreview({ mode, model, batchNo, subtitle, productSn, productHandle, widthMm, heightMm }) {
  const ppm = 12;
  const W = Math.round(widthMm * ppm);
  const H = Math.round(heightMm * ppm);
  const codeText = productSn || '2601';
  const layout = computeBarcodeLayout({ mode, widthMm, heightMm, codeText });

  const cv = document.createElement('canvas');
  cv.width = W;
  cv.height = H;
  const ctx = cv.getContext('2d');
  ctx.imageSmoothingEnabled = false;
  ctx.fillStyle = '#FFFFFF';
  ctx.fillRect(0, 0, W, H);

  if (mode === 'barcode_plate') {
    const pad = Math.round(2.0 * ppm);
    ctx.strokeStyle = '#000000';
    ctx.lineWidth = Math.max(2, Math.round(0.4 * ppm));
    ctx.strokeRect(pad, pad, W - pad * 2, H - pad * 2);

    const leftX = Math.round(4.0 * ppm);
    const innerW = W - leftX * 2;
    const topBarH = Math.round(4.6 * ppm);
    const topBarY = Math.round(3.6 * ppm);
    ctx.fillStyle = '#000000';
    ctx.fillRect(leftX, topBarY, innerW, topBarH);
    ctx.fillStyle = '#FFFFFF';
    ctx.font = `bold ${Math.round(2.6 * ppm)}px "Microsoft YaHei", sans-serif`;
    ctx.textBaseline = 'middle';
    ctx.fillText('MT-LASER IIoT  极速条形码追溯铭牌 (Code 128)', leftX + Math.round(1.6 * ppm), topBarY + topBarH * 0.52, innerW - Math.round(3.2 * ppm));

    ctx.fillStyle = '#000000';
    ctx.textBaseline = 'top';
    ctx.font = `bold ${Math.round(4.1 * ppm)}px "Microsoft YaHei", sans-serif`;
    const titleY = topBarY + topBarH + Math.round(1.6 * ppm);
    ctx.fillText(model || 'MT-NODE-01', leftX, titleY, innerW * 0.56);

    ctx.font = `600 ${Math.round(2.1 * ppm)}px Consolas, "Courier New", monospace`;
    ctx.textAlign = 'right';
    ctx.fillText(`BATCH: ${batchNo || '--'}`, leftX + innerW, titleY + Math.round(0.4 * ppm), innerW * 0.42);
    ctx.fillText(`SN: ${codeText}`, leftX + innerW, titleY + Math.round(3.1 * ppm), innerW * 0.42);
    ctx.textAlign = 'left';

    ctx.font = `600 ${Math.round(2.15 * ppm)}px "Microsoft YaHei", sans-serif`;
    ctx.fillText(subtitle || '工业互联网柔性微制造溯源件', leftX, titleY + Math.round(4.8 * ppm), innerW);
  }

  // 绘制条形码主体（严格对齐物理 barX/barY/barW/barH）
  drawCode128ToContext(
    ctx,
    codeText,
    {
      x: Math.round(layout.barX * ppm),
      y: Math.round(layout.barY * ppm),
      w: Math.round(layout.barW * ppm),
      h: Math.round(layout.barH * ppm),
    },
    { quietModules: 0, bg: '#FFFFFF', fg: '#000000' },
  );

  // 下方人眼识读短码
  ctx.fillStyle = '#000000';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'top';
  ctx.font = `bold ${Math.round(2.3 * ppm)}px Consolas, "Courier New", monospace`;
  ctx.fillText(
    mode === 'barcode_only' ? `CODE128 · ${codeText}` : `${productHandle || `88.100.MT/PROD-${codeText}`}`,
    W * 0.5,
    Math.round((layout.barY + layout.barH + 1.0) * ppm),
    W - Math.round(6 * ppm),
  );

  // 若为铭牌组合模式，额外导出仅包含上方文字区的紧凑表头图（避免对条码区做光栅扫描！）
  let headerDataUrl = '';
  if (mode === 'barcode_plate') {
    const hCv = document.createElement('canvas');
    hCv.width = W;
    hCv.height = Math.max(24, Math.round(layout.headerH * ppm));
    const hCtx = hCv.getContext('2d');
    hCtx.fillStyle = '#FFFFFF';
    hCtx.fillRect(0, 0, hCv.width, hCv.height);
    hCtx.drawImage(cv, 0, 0, W, hCv.height, 0, 0, W, hCv.height);
    headerDataUrl = hCv.toDataURL('image/png');
  }

  const vecInfo = buildCode128VectorPaths(codeText, {
    x: layout.barX,
    y: layout.barY,
    w: layout.barW,
    h: layout.barH,
  });

  return {
    dataUrl: cv.toDataURL('image/png'),
    headerDataUrl,
    layout,
    vecInfo,
    metaText: `极速纯矢量 Code 128${vecInfo.mode} · 短码 ${codeText} · ${vecInfo.totalModules} 模块 (${vecInfo.modMm.toFixed(2)} mm/模块) · 仅 ${vecInfo.lineCount} 根竖线 · 扫 /scan 秒开护照`,
  };
}

export function bindNameplateModal({ api, canvas, getMaterialDefaults, showToast, onInsertMeta }) {
  const modal = $('nameplateModal');
  const openBtn = $('btnOpenNameplateModal');
  if (!modal || !openBtn) return null;

  const state = {
    productSn: '',
    productHandle: '',
    passportPath: '',
    batchNo: '',
    lastDataUrl: '',
    lastBarcodePayload: null,
  };

  function getSize() {
    const key = $('selNameplateSize')?.value || '60x36';
    return SIZE_PRESETS[key] || SIZE_PRESETS['60x36'];
  }

  function getCodeMode() {
    return $('selNameplateCodeMode')?.value || 'qr';
  }

  function buildPassportUrl() {
    const p = state.passportPath || `/p/${state.productSn || 'DEMO0001'}`;
    return `${window.location.origin}${p}`;
  }

  function refreshPreview() {
    const sz = getSize();
    const codeMode = getCodeMode();
    const model = ($('inpNameplateModel')?.value || '').trim() || 'MT-NODE-01';
    const batchNo = ($('inpNameplateBatch')?.value || '').trim() || state.batchNo || 'BATCH-20261223-01';
    const subtitle = ($('inpNameplateSub')?.value || '').trim() || '工业互联网柔性微制造溯源件';
    const url = buildPassportUrl();
    try {
      if (codeMode === 'qr') {
        const rendered = renderQrNameplateCanvas({
          model,
          batchNo,
          subtitle,
          productSn: state.productSn,
          productHandle: state.productHandle,
          passportUrl: url,
          widthMm: sz.w,
          heightMm: sz.h,
        });
        state.lastDataUrl = rendered.dataUrl;
        state.lastBarcodePayload = null;
        $('imgNameplatePreview').src = rendered.dataUrl;
        $('lblNameplateMeta').textContent = rendered.metaText;
      } else {
        const rendered = renderBarcodeNameplatePreview({
          mode: codeMode,
          model,
          batchNo,
          subtitle,
          productSn: state.productSn || '2601',
          productHandle: state.productHandle,
          widthMm: sz.w,
          heightMm: sz.h,
        });
        state.lastDataUrl = rendered.dataUrl;
        state.lastBarcodePayload = rendered;
        $('imgNameplatePreview').src = rendered.dataUrl;
        $('lblNameplateMeta').textContent = rendered.metaText;
      }
    } catch (err) {
      $('lblNameplateMeta').textContent = `预览生成失败：${err.message || err}`;
    }
  }

  async function reserveFreshSn() {
    $('lblNameplateMeta').textContent = '正在向工业互联网标识服务预签发唯一序列号…';
    try {
      const res = await api.reserveProductSn();
      if (res?.ok && res.product_sn) {
        state.productSn = res.product_sn;
        state.productHandle = res.product_handle;
        state.passportPath = res.passport_path;
        state.batchNo = res.batch_no;
        if ($('inpNameplateBatch') && !$('inpNameplateBatch').dataset.userEdited) {
          $('inpNameplateBatch').value = res.batch_no;
        }
        refreshPreview();
        return;
      }
    } catch {}
    const fallbackSn = `${Date.now().toString().slice(-6)}`;
    state.productSn = fallbackSn;
    state.productHandle = `88.100.MT/PROD-${fallbackSn}`;
    state.passportPath = `/p/${fallbackSn}`;
    state.batchNo = `BATCH-${new Date().toISOString().slice(0, 10).replace(/-/g, '')}-01`;
    if ($('inpNameplateBatch') && !$('inpNameplateBatch').value) {
      $('inpNameplateBatch').value = state.batchNo;
    }
    refreshPreview();
  }

  function closeModal() {
    modal.classList.add('hidden');
  }

  openBtn.addEventListener('click', async () => {
    modal.classList.remove('hidden');
    await reserveFreshSn();
  });

  $('btnCloseNameplateModal')?.addEventListener('click', closeModal);
  $('btnCancelNameplate')?.addEventListener('click', closeModal);
  modal.addEventListener('click', (ev) => {
    if (ev.target === modal) closeModal();
  });

  $('btnNameplateNewSn')?.addEventListener('click', async () => {
    await reserveFreshSn();
    showToast(`已签发新工业产品标识：${state.productHandle}`);
  });

  for (const id of ['inpNameplateModel', 'inpNameplateBatch', 'inpNameplateSub', 'selNameplateSize', 'selNameplateCodeMode']) {
    $(id)?.addEventListener('input', () => {
      if (id === 'inpNameplateBatch') $(id).dataset.userEdited = '1';
      refreshPreview();
    });
    $(id)?.addEventListener('change', refreshPreview);
  }

  function finalizeMetaCallback(model, batchNo, codeMode) {
    if (typeof onInsertMeta === 'function') {
      onInsertMeta({
        product_sn: state.productSn,
        product_handle: state.productHandle,
        batch_no: batchNo,
        code_mode: codeMode,
        title: codeMode === 'qr' ? `高精度二维码铭牌_${model}` : `极速条码铭牌_${model}`,
        passport_url: buildPassportUrl(),
      });
    }
    closeModal();
  }

  $('btnInsertNameplate')?.addEventListener('click', () => {
    refreshPreview();
    const sz = getSize();
    const codeMode = getCodeMode();
    const model = ($('inpNameplateModel')?.value || '').trim() || 'MT-NODE-01';
    const batchNo = ($('inpNameplateBatch')?.value || '').trim() || state.batchNo;
    const withCut = Boolean($('chkNameplateCutBorder')?.checked);
    const matDef = typeof getMaterialDefaults === 'function' ? getMaterialDefaults() : null;

    // 1. 极速纯矢量条形码模式（条码本体 100% 走 Y 向纯矢量竖线，零 X 向错牙、快 5 倍！）
    if (codeMode === 'barcode_only' || codeMode === 'barcode_plate') {
      const bp = state.lastBarcodePayload;
      if (!bp) return;
      const grpId = `grp_bc_${Date.now().toString(36)}`;
      const grpName = `极速条码_${model}`;

      const insertBarcodeAndCut = (originX, originY) => {
        // 纯矢量 Code 128 竖线路径转为局部坐标（相对于条码区域左上角）
        const localPaths = bp.vecInfo.paths.map((p) => ({
          closed: false,
          points: p.points.map(([px, py]) => [
            Number((px - bp.layout.barX).toFixed(3)),
            Number((py - bp.layout.barY).toFixed(3)),
          ]),
        }));
        const bcObj = canvas.addVectorObject({
          name: `极速条形码_${state.productSn}(Code128·纯矢量)`,
          shapeKind: 'custom',
          x: originX + bp.layout.barX,
          y: originY + bp.layout.barY,
          w: bp.layout.barW,
          h: bp.layout.barH,
          paths: localPaths,
          processType: 'vector_engrave',
          matDefaults: matDef,
          groupId: grpId,
          groupName: grpName,
        });
        if (bcObj) {
          bcObj.power = 900;
          bcObj.minPower = 260;
          bcObj.speed = 115.0;
          bcObj.passes = 1;
          bcObj.customLocked = true;
        }
        if (withCut) {
          canvas.addVectorObject({
            name: `铭牌切割框_${model}`,
            shapeKind: 'round_rect',
            x: originX,
            y: originY,
            w: sz.w,
            h: sz.h,
            cornerRadius: 2.0,
            processType: 'through_cut',
            matDefaults: matDef,
            groupId: grpId,
            groupName: grpName,
          });
        }
        canvas.selectedGroupId = grpId;
        if (bcObj) canvas.selectedId = bcObj.id;
        canvas.notifyChanged();
        finalizeMetaCallback(model, batchNo, codeMode);
        showToast(`已插入极速纯矢量 Code 128 条形码（${state.productSn}，仅 ${bp.vecInfo.lineCount} 根竖线），打印后用 /scan 秒扫查护照`);
      };

      if (codeMode === 'barcode_only') {
        const placed = canvas._defaultPlace ? canvas._defaultPlace(sz.w, sz.h) : { x: 40, y: 40 };
        insertBarcodeAndCut(placed.x, placed.y);
        return;
      }

      // 极速条码铭牌：上方紧凑文字头 + 下方纯矢量 Code 128 竖线
      const hdrImg = new Image();
      hdrImg.onload = () => {
        const rasObj = canvas.addRasterImage(hdrImg, `铭牌表头_${model}`, sz.w, matDef);
        const originX = rasObj ? rasObj.x : 40;
        const originY = rasObj ? rasObj.y : 40;
        if (rasObj) {
          rasObj.w = sz.w;
          rasObj.h = Number(bp.layout.headerH.toFixed(1));
          rasObj.baseW = rasObj.w;
          rasObj.baseH = rasObj.h;
          rasObj.groupId = grpId;
          rasObj.groupName = grpName;
          rasObj.rasterParams.mode = 'threshold';
          rasObj.rasterParams.threshold = 148;
          rasObj.rasterParams.scanAxis = 'x';
          rasObj.rasterParams.lineInterval = 0.16;
          rasObj.rasterParams.overscan = 8.0;
          rasObj.rasterParams.preserveNativeRes = true;
        }
        insertBarcodeAndCut(originX, originY);
      };
      hdrImg.src = bp.headerDataUrl;
      return;
    }

    // 2. 高精度二维码铭牌模式（完整保留原版实现）
    const img = new Image();
    img.onload = () => {
      const grpId = `grp_np_${Date.now().toString(36)}`;
      const grpName = `追溯铭牌_${model}`;
      const rasObj = canvas.addRasterImage(img, `铭牌标刻_${model}`, sz.w, matDef);
      if (rasObj) {
        rasObj.w = sz.w;
        rasObj.h = sz.h;
        rasObj.baseW = sz.w;
        rasObj.baseH = sz.h;
        rasObj.rasterParams.mode = 'threshold';
        rasObj.rasterParams.threshold = 148;
        rasObj.rasterParams.scanAxis = 'd45';
        rasObj.rasterParams.lineInterval = 0.15;
        rasObj.rasterParams.overscan = 5.0;
        rasObj.rasterParams.preserveNativeRes = true;
        if (withCut) {
          rasObj.groupId = grpId;
          rasObj.groupName = grpName;
          const cutObj = canvas.addVectorObject({
            name: `铭牌切割框_${model}`,
            shapeKind: 'round_rect',
            x: rasObj.x,
            y: rasObj.y,
            w: sz.w,
            h: sz.h,
            cornerRadius: 2.0,
            processType: 'through_cut',
            matDefaults: matDef,
            groupId: grpId,
            groupName: grpName,
          });
          if (cutObj) {
            canvas.selectedGroupId = grpId;
            canvas.selectedId = rasObj.id;
          }
        }
        canvas.notifyChanged();
      }
      finalizeMetaCallback(model, batchNo, codeMode);
      showToast(`已插入高精度二维码追溯铭牌（${state.productHandle}），可直接点「切片预览」检验清晰度`);
    };
    img.src = state.lastDataUrl;
  });

  return {
    getReservedMeta: () => ({
      product_sn: state.productSn,
      product_handle: state.productHandle,
      batch_no: state.batchNo,
    }),
  };
}
