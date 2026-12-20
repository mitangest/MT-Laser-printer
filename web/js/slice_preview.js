/**
 * 网页端共享「切片后图像实时预览」弹窗控制器（管理员与普通用户共用，纯计算零硬件控制）。
 *
 * 调用后端 `/api/v1/slice/preview` 运行与真机完全同源的 PC/RDK 切片引擎，返回双视图高清预览：
 *   1. 雕刻烧灼效果图（浅椴木板仿真底色，高质量紧凑 JPEG，自动放大聚焦作品区域）
 *   2. 全幅刀路与围栏图（280×180 mm 完整工作台视角，核对绿色安全围栏与灰色空移路径）
 */

const DITHER_LABELS = {
  grayscale_256: '256 级真灰度',
  grayscale_16: '16 级灰度',
  blue_noise: 'FM 蓝噪声抖动',
  ostromoukhov: 'FM Ostromoukhov',
  floyd_steinberg: 'Floyd-Steinberg 误差扩散',
  atkinson: 'Atkinson 艺术抖动',
  jarvis: 'Jarvis-Judice-Ninke',
  stucki: 'Stucki 抖动',
  bayer: '有序抖动 (Bayer)',
  am_euclidean: 'AM 欧氏圆网点',
  am_halftone: '调幅粗网点 (AM)',
  threshold: '硬阈值二值',
};

function formatDurationText(sec) {
  const s = Math.max(0, Math.round(Number(sec || 0)));
  if (s < 60) return `约 ${s} 秒`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return rem ? `约 ${m} 分 ${rem} 秒` : `约 ${m} 分钟`;
}

function escapeHtml(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  }[c]));
}

/**
 * 仅对发往预览接口的临时位图副本执行轻量降采样（<= 640px JPEG），
 * 把数 MB 的原始图压缩到 ~40 KB 以大幅降低公网延迟并避免上传超时，绝不修改画布原图。
 */
function downscaleDataUrlForPreview(dataUrl, maxSide = 640) {
  return new Promise((resolve) => {
    const src = String(dataUrl || '');
    if (!src.startsWith('data:image/') || src.length <= 80000) {
      resolve(src);
      return;
    }
    const im = new Image();
    im.onload = () => {
      try {
        const nw = im.naturalWidth || im.width || 1;
        const nh = im.naturalHeight || im.height || 1;
        const scale = Math.min(1, maxSide / Math.max(nw, nh));
        const off = document.createElement('canvas');
        off.width = Math.max(1, Math.round(nw * scale));
        off.height = Math.max(1, Math.round(nh * scale));
        const ctx = off.getContext('2d');
        ctx.fillStyle = '#FFFFFF';
        ctx.fillRect(0, 0, off.width, off.height);
        ctx.drawImage(im, 0, 0, off.width, off.height);
        resolve(off.toDataURL('image/jpeg', 0.78));
      } catch {
        resolve(src);
      }
    };
    im.onerror = () => resolve(src);
    im.src = src;
  });
}

async function compactPayloadForPreview(payload) {
  const srcProj = (payload && typeof payload.project === 'object') ? payload.project : payload;
  const rawObjs = Array.isArray(srcProj?.objects) ? srcProj.objects : [];
  const compactObjs = [];
  for (const obj of rawObjs) {
    if (!obj || typeof obj !== 'object') continue;
    if (obj.kind === 'raster') {
      const imgUrl = obj.rasterDataUrl || obj.rasterThumbUrl || '';
      const liteUrl = imgUrl ? await downscaleDataUrlForPreview(imgUrl, 640) : '';
      const copy = { ...obj, rasterDataUrl: liteUrl };
      delete copy.rasterThumbUrl;
      compactObjs.push(copy);
    } else {
      compactObjs.push(obj);
    }
  }
  if (payload && typeof payload.project === 'object') {
    return { ...payload, project: { ...payload.project, objects: compactObjs } };
  }
  return { ...payload, objects: compactObjs };
}

export function bindSlicePreviewModal({
  api,
  openModal,
  showToast,
  setStatusMsg,
}) {
  const $ = (id) => document.getElementById(id);

  let activeTab = 'burn'; // 'burn' | 'toolpath'
  let zoomMode = 'fit';   // 'fit' | '100' | '150' | '200'
  let lastData = null;
  let lastArgs = null;    // { payload, titleLabel }
  let reqSeq = 0;

  function applyZoom() {
    const img = $('slicePreviewImg');
    const stage = $('slicePreviewStage');
    if (!img || !stage) return;
    img.classList.remove('zoom-fit', 'zoom-100', 'zoom-150', 'zoom-200');
    img.classList.add(`zoom-${zoomMode}`);
    stage.classList.toggle('is-zoomed', zoomMode !== 'fit');
    $('btnSliceZoomFit').classList.toggle('active', zoomMode === 'fit');
    $('btnSliceZoom100').classList.toggle('active', zoomMode === '100');
    $('btnSliceZoom150').classList.toggle('active', zoomMode === '150');
    $('btnSliceZoom200').classList.toggle('active', zoomMode === '200');
  }

  function renderActiveImage() {
    const img = $('slicePreviewImg');
    if (!img) return;
    $('btnSliceTabBurn').classList.toggle('active', activeTab === 'burn');
    $('btnSliceTabToolpath').classList.toggle('active', activeTab === 'toolpath');
    if (!lastData) return;
    const url = activeTab === 'toolpath'
      ? lastData.toolpath_preview_data_url
      : lastData.burn_preview_data_url;
    if (url) {
      img.src = url;
      img.classList.remove('hidden');
    }
    applyZoom();
  }

  function renderMeta(meta) {
    const banner = $('slicePreviewBanner');
    const grid = $('slicePreviewMeta');
    if (!meta) return;
    if (banner) {
      banner.className = `slice-preview-banner ${meta.validation_ok ? 'ok' : 'err'}`;
      banner.textContent = meta.validation_ok
        ? `√ ${meta.validation_summary || '安全围栏与物理行程校验通过'}（切片耗时 ${Number(meta.elapsed_ms || 0).toFixed(0)} ms）`
        : `× ${meta.validation_summary || '存在越界轨迹，请返回画布调整后再打印'}`;
      banner.classList.remove('hidden');
    }
    if (grid) {
      const b = meta.bounds || {};
      const dimTxt = (b.width_mm > 0 || b.height_mm > 0)
        ? `${Number(b.width_mm || 0).toFixed(1)} × ${Number(b.height_mm || 0).toFixed(1)} mm`
        : '--';
      const ditherTxt = meta.dither_mode ? (DITHER_LABELS[meta.dither_mode] || meta.dither_mode) : '纯矢量模式';
      const rows = [
        ['扫描轴向', meta.scan_axis_label || '纯矢量路径'],
        ['光栅 / 矢量', `${meta.total_raster_rows || 0} 行 / ${meta.total_segments || 0} 段`],
        ['加网 / 线距', meta.total_raster_rows ? `${ditherTxt} (${Number(meta.line_interval_mm || 0).toFixed(2)} mm)` : '矢量轮廓/切割'],
        ['加工包围盒', dimTxt],
        ['预估耗时', formatDurationText(meta.est_seconds)],
        ['料板材质', `${meta.material || '--'} (${Number(meta.thickness_mm || 3).toFixed(1)} mm)`],
      ];
      grid.innerHTML = rows
        .map(([k, v]) => `<div class="info-item"><span>${escapeHtml(k)}</span><strong>${escapeHtml(v)}</strong></div>`)
        .join('');
    }
  }

  async function openForProject(payload, titleLabel = '切片后图像预览') {
    const objects = payload?.project?.objects || payload?.objects || [];
    if (!Array.isArray(objects) || !objects.length) {
      showToast('当前画布为空，请先导入图片或绘制图形后再预览切片', 'warn');
      return;
    }

    lastArgs = { payload, titleLabel };
    reqSeq += 1;
    const mySeq = reqSeq;
    lastData = null;
    activeTab = 'burn';
    zoomMode = 'fit';

    $('slicePreviewTitle').textContent = titleLabel;
    $('slicePreviewImg').classList.add('hidden');
    $('slicePreviewImg').removeAttribute('src');
    $('slicePreviewLoading').textContent = '正在压缩素材并运行同源切片引擎生成预览…';
    $('slicePreviewLoading').classList.remove('hidden');
    $('slicePreviewBanner').classList.add('hidden');
    $('slicePreviewMeta').innerHTML = '';
    $('btnSliceDownloadPng').disabled = true;
    $('btnSliceRetry').classList.add('hidden');
    renderActiveImage();
    openModal('slicePreviewModal');

    try {
      const compactPayload = await compactPayloadForPreview(payload);
      if (mySeq !== reqSeq) return;
      const res = await api.previewSliceProject(compactPayload);
      if (mySeq !== reqSeq) return;
      if (!res?.ok) {
        throw new Error(res?.error || '切片预览生成失败');
      }
      lastData = res;
      $('slicePreviewLoading').classList.add('hidden');
      $('btnSliceDownloadPng').disabled = false;
      $('btnSliceRetry').classList.add('hidden');
      renderMeta(res.meta);
      renderActiveImage();
      const brief = `${res.meta?.total_raster_rows || 0} 行光栅 / ${res.meta?.total_segments || 0} 段矢量 · ${formatDurationText(res.meta?.est_seconds)}`;
      setStatusMsg?.(`切片预览已生成：${brief}`);
    } catch (err) {
      if (mySeq !== reqSeq) return;
      const rawMsg = err?.serverMessage || err?.message || '切片预览失败';
      const msg = err?.name === 'AbortError' ? '网络响应超时，请点击「重新生成」重试' : rawMsg;
      $('slicePreviewLoading').textContent = `切片预览失败：${msg}`;
      $('btnSliceRetry').classList.remove('hidden');
      showToast(`切片预览失败：${msg}`, 'error');
    }
  }

  $('btnSliceTabBurn').addEventListener('click', () => {
    activeTab = 'burn';
    renderActiveImage();
  });
  $('btnSliceTabToolpath').addEventListener('click', () => {
    activeTab = 'toolpath';
    renderActiveImage();
  });
  $('btnSliceZoomFit').addEventListener('click', () => { zoomMode = 'fit'; applyZoom(); });
  $('btnSliceZoom100').addEventListener('click', () => { zoomMode = '100'; applyZoom(); });
  $('btnSliceZoom150').addEventListener('click', () => { zoomMode = '150'; applyZoom(); });
  $('btnSliceZoom200').addEventListener('click', () => { zoomMode = '200'; applyZoom(); });
  $('btnSliceRetry').addEventListener('click', () => {
    if (lastArgs) openForProject(lastArgs.payload, lastArgs.titleLabel);
  });
  $('btnSliceDownloadPng').addEventListener('click', () => {
    if (!lastData) return;
    const url = activeTab === 'toolpath'
      ? lastData.toolpath_preview_data_url
      : lastData.burn_preview_data_url;
    if (!url) return;
    const baseName = String(lastData.meta?.name || 'slice_preview')
      .replace(/\.mtjob$/i, '')
      .replace(/[\\/:*?"<>|]/g, '_');
    const suffix = activeTab === 'toolpath' ? 'toolpath' : 'burn';
    const ext = url.startsWith('data:image/jpeg') ? 'jpg' : 'png';
    const a = document.createElement('a');
    a.href = url;
    a.download = `${baseName}_${suffix}_preview.${ext}`;
    a.click();
    showToast(`已下载切片预览图 (${ext.toUpperCase()})`);
  });

  return { openForProject };
}
