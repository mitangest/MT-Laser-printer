/**
 * 工业互联网「一键生成激光可扫工业追溯铭牌」共用组件（适配 user.html 与 admin.html）。
 *
 * 特性：
 *  1. 调用后端 `/api/v1/iiot/reserve_sn` 预签发唯一短序列号 sn 与工业标识 `88.100.MT/PROD-<sn>`；
 *  2. 复用本地零依赖 ISO/IEC 18004 QR 矩阵编码器 `encodeQrMatrix()`，按整数像素对齐绘制纯黑白高对比二维码
 *     （带 ≥4 模块纯白静音区，适配 QR Version 2/3，24×24mm 单码元 ~0.9mm，木板/氧化铝标牌稳定秒扫）；
 *  3. 支持自动组合「光栅雕刻层 (d45/threshold 高锐度) + 外框切割矢量层」，并回调绑定当前工单的 `product_sn` 与 `batch_no`。
 */
import { encodeQrMatrix } from './qr_svg.js?v=20261220e';

const $ = (id) => document.getElementById(id);

const SIZE_PRESETS = {
  '60x36': { w: 60, h: 36, label: '60×36 mm 经典工业铭牌' },
  '50x30': { w: 50, h: 30, label: '50×30 mm 紧凑标牌' },
  '72x42': { w: 72, h: 42, label: '72×42 mm 大号铭牌' },
};

function renderNameplateCanvas({ model, batchNo, subtitle, productSn, productHandle, passportUrl, widthMm, heightMm }) {
  // 高分 12 px/mm（60×36mm -> 720×432px），保证文字和 QR 像素边缘绝对锐利
  const ppm = 12;
  const W = Math.round(widthMm * ppm);
  const H = Math.round(heightMm * ppm);
  const cv = document.createElement('canvas');
  cv.width = W;
  cv.height = H;
  const ctx = cv.getContext('2d');
  ctx.imageSmoothingEnabled = false;

  // 纯白底（未烧灼区）
  ctx.fillStyle = '#FFFFFF';
  ctx.fillRect(0, 0, W, H);

  // 工业双线外边框（留出 2mm 内缩边距便于外框切割下料）
  const pad = Math.round(2.2 * ppm);
  ctx.strokeStyle = '#000000';
  ctx.lineWidth = Math.max(2, Math.round(0.45 * ppm));
  ctx.strokeRect(pad, pad, W - pad * 2, H - pad * 2);

  // 右侧：高对比纯黑实心 QR 码（严格保留 ISO/IEC 18004 标准 4 模块纯白静音区，木板雕刻一扫即开）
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

  // 左侧工业铭牌信息排版区
  const leftX = Math.round(4.4 * ppm);
  const leftMaxW = Math.max(120, qrX0 - leftX - Math.round(2.2 * ppm));

  // 顶部实心工业黑标条
  const barH = Math.round(5.4 * ppm);
  const barY = Math.round(4.4 * ppm);
  ctx.fillStyle = '#000000';
  ctx.fillRect(leftX, barY, leftMaxW, barH);
  ctx.fillStyle = '#FFFFFF';
  ctx.font = `bold ${Math.round(3.0 * ppm)}px "Microsoft YaHei", sans-serif`;
  ctx.textBaseline = 'middle';
  ctx.fillText('MT-LASER IIoT  工业标识铭牌', leftX + Math.round(1.6 * ppm), barY + barH * 0.52, leftMaxW - Math.round(3.2 * ppm));

  // 产品型号主标题
  ctx.fillStyle = '#000000';
  ctx.font = `bold ${Math.round(4.6 * ppm)}px "Microsoft YaHei", sans-serif`;
  ctx.textBaseline = 'top';
  const titleY = barY + barH + Math.round(2.6 * ppm);
  ctx.fillText(model || 'MT-NODE-01', leftX, titleY, leftMaxW);

  // 副标说明
  ctx.font = `600 ${Math.round(2.5 * ppm)}px "Microsoft YaHei", sans-serif`;
  const subY = titleY + Math.round(6.2 * ppm);
  ctx.fillText(subtitle || '工业互联网柔性微制造溯源件', leftX, subY, leftMaxW);

  // 分割细线
  const lineY = subY + Math.round(4.4 * ppm);
  ctx.fillRect(leftX, lineY, leftMaxW, Math.max(2, Math.round(0.25 * ppm)));

  // 批次号与唯一工业标识码（等宽字体清晰易读）
  ctx.font = `bold ${Math.round(2.3 * ppm)}px Consolas, "Courier New", monospace`;
  ctx.fillText(`BATCH: ${batchNo || '--'}`, leftX, lineY + Math.round(1.8 * ppm), leftMaxW);
  ctx.fillText(`SN: ${productSn || '--'}`, leftX, lineY + Math.round(5.0 * ppm), leftMaxW);
  ctx.font = `600 ${Math.round(1.95 * ppm)}px Consolas, "Courier New", monospace`;
  ctx.fillText(productHandle || '', leftX, lineY + Math.round(8.2 * ppm), leftMaxW);

  return {
    dataUrl: cv.toDataURL('image/png'),
    qrModules: mSize,
    moduleMm: Number((modPx / ppm).toFixed(2)),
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
  };

  function getSize() {
    const key = $('selNameplateSize')?.value || '60x36';
    return SIZE_PRESETS[key] || SIZE_PRESETS['60x36'];
  }

  function buildPassportUrl() {
    const p = state.passportPath || `/p/${state.productSn || 'DEMO0001'}`;
    return `${window.location.origin}${p}`;
  }

  function refreshPreview() {
    const sz = getSize();
    const model = ($('inpNameplateModel')?.value || '').trim() || 'MT-NODE-01';
    const batchNo = ($('inpNameplateBatch')?.value || '').trim() || state.batchNo || 'BATCH-20261220-01';
    const subtitle = ($('inpNameplateSub')?.value || '').trim() || '工业互联网柔性微制造溯源件';
    const url = buildPassportUrl();
    try {
      const rendered = renderNameplateCanvas({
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
      $('imgNameplatePreview').src = rendered.dataUrl;
      $('lblNameplateMeta').textContent = `标识 ${state.productHandle} · QR ${rendered.qrModules}×${rendered.qrModules}（单码元约 ${rendered.moduleMm} mm）· 短链 ${url}`;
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
    // 离线降级本地签发，确保任何环境均可立即预览
    const fallbackSn = `LOC${Date.now().toString(36).toUpperCase().slice(-6)}`;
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

  for (const id of ['inpNameplateModel', 'inpNameplateBatch', 'inpNameplateSub', 'selNameplateSize']) {
    $(id)?.addEventListener('input', () => {
      if (id === 'inpNameplateBatch') $(id).dataset.userEdited = '1';
      refreshPreview();
    });
    $(id)?.addEventListener('change', refreshPreview);
  }

  $('btnInsertNameplate')?.addEventListener('click', () => {
    if (!state.lastDataUrl) {
      refreshPreview();
    }
    const sz = getSize();
    const model = ($('inpNameplateModel')?.value || '').trim() || 'MT-NODE-01';
    const batchNo = ($('inpNameplateBatch')?.value || '').trim() || state.batchNo;
    const withCut = Boolean($('chkNameplateCutBorder')?.checked);
    const matDef = typeof getMaterialDefaults === 'function' ? getMaterialDefaults() : null;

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
        // 激光雕刻二维码优先高锐度二值模式 + 45° 斜扫（无灰边、无双轴波浪，手机极速识读）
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
      if (typeof onInsertMeta === 'function') {
        onInsertMeta({
          product_sn: state.productSn,
          product_handle: state.productHandle,
          batch_no: batchNo,
          title: `工业铭牌_${model}`,
          passport_url: buildPassportUrl(),
        });
      }
      closeModal();
      showToast(`已插入工业追溯铭牌（${state.productHandle}），可直接点「切片预览」检验二维码清晰度`);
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
