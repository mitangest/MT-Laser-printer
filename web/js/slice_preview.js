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
  closeModal,
  showToast,
  setStatusMsg,
}) {
  const $ = (id) => document.getElementById(id);
  // 角色专属可选控件（管理员与普通用户页按权限隔离渲染，避免跨页共享 DOM ID）
  const optEl = (id) => document.getElementById(id);

  let activeTab = 'burn'; // 'burn' | 'toolpath'
  let zoomMode = 'fit';   // 'fit' | '100' | '150' | '200'
  let lastData = null;
  let lastArgs = null;    // { kind: 'project'|'mtjob', ... }
  let activeMtjobCtx = null; // { file, role, deviceId, onAdminSubmit, onUserSubmit, busy }
  let reqSeq = 0;

  function formatBytes(n) {
    const b = Number(n || 0);
    if (b < 1024) return `${b} B`;
    if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} KB`;
    return `${(b / (1024 * 1024)).toFixed(2)} MB`;
  }

  function setMtjobUiMode(mode, { valid = false, busy = false, defaultTitle = '' } = {}) {
    const tuningPanel = optEl('sliceMtjobTuningPanel');
    const userBox = optEl('sliceMtjobUserForm');
    const adminOps = optEl('sliceMtjobAdminOps');
    const userOps = optEl('sliceMtjobUserOps');
    if (tuningPanel) tuningPanel.classList.toggle('hidden', mode === 'none');
    if (userBox) userBox.classList.toggle('hidden', mode !== 'user');
    if (adminOps) adminOps.classList.toggle('hidden', mode !== 'admin');
    if (userOps) userOps.classList.toggle('hidden', mode !== 'user');

    const titleInp = optEl('inpMtjobOrderTitle');
    const notesInp = optEl('inpMtjobOrderNotes');
    if (mode === 'user' && defaultTitle && titleInp) {
      titleInp.value = defaultTitle;
      if (notesInp) notesInp.value = '';
    }

    const canSubmit = Boolean(valid && !busy);
    const btnApply = optEl('btnMtjobApplyParams');
    const btnDlJob = optEl('btnMtjobDownloadTuned');
    const btnQueue = optEl('btnMtjobQueueOnly');
    const btnPrint = optEl('btnMtjobAutoPrint');
    const btnOrder = optEl('btnMtjobSubmitOrder');
    if (btnApply) btnApply.disabled = busy;
    if (btnDlJob) btnDlJob.disabled = busy || !lastData;
    if (btnQueue) {
      btnQueue.disabled = !canSubmit;
      btnQueue.textContent = busy ? '正在上传…' : '仅加入队列';
    }
    if (btnPrint) {
      btnPrint.disabled = !canSubmit;
      btnPrint.textContent = busy ? '正在下发…' : '导入并直接打印';
    }
    if (btnOrder) {
      btnOrder.disabled = !canSubmit;
      btnOrder.textContent = busy ? '正在提交工单…' : '提交切片打印订单';
    }
  }

  function fillTuningPanel(ep) {
    if (!ep) return;
    const rowEng = optEl('mtjobRowEngrave');
    const rowRas = optEl('mtjobRowRaster');
    const rowCut = optEl('mtjobRowCut');
    if (rowEng) rowEng.classList.toggle('hidden', !ep.has_engrave);
    if (rowRas) rowRas.classList.toggle('hidden', !ep.has_raster);
    if (rowCut) rowCut.classList.toggle('hidden', !ep.has_cut);

    const setVal = (id, v) => { const el = optEl(id); if (el && v !== undefined && v !== null) el.value = String(v); };
    setVal('inpMtjobEngPower', ep.engrave_power);
    setVal('inpMtjobEngSpeed', ep.engrave_speed);
    setVal('inpMtjobEngMinPower', ep.engrave_min_power);
    setVal('inpMtjobRasPower', ep.raster_power);
    setVal('inpMtjobRasSpeed', ep.raster_speed);
    setVal('inpMtjobCutPower', ep.cut_power);
    setVal('inpMtjobCutSpeed', ep.cut_speed);
    setVal('inpMtjobCutMinPower', ep.cut_min_power);
    setVal('inpMtjobCutPasses', ep.cut_passes);
    setVal('inpMtjobCutZStep', ep.cut_z_step);
    const chkHoles = optEl('chkMtjobHolesFirst');
    if (chkHoles) chkHoles.checked = ep.cut_holes_first !== false;
    setVal('inpMtjobThickness', ep.thickness_mm);
    setVal('inpMtjobOffX', ep.offset_x_mm ?? 0);
    setVal('inpMtjobOffY', ep.offset_y_mm ?? 0);
  }

  function collectTuningOverrides() {
    const ep = lastData?.editable_params || {};
    const num = (id, fallback) => {
      const el = optEl(id);
      if (!el || el.value === '') return fallback;
      const v = Number(el.value);
      return Number.isFinite(v) ? v : fallback;
    };
    const ov = {
      thickness_mm: num('inpMtjobThickness', ep.thickness_mm ?? 3.0),
      offset_x_mm: num('inpMtjobOffX', 0),
      offset_y_mm: num('inpMtjobOffY', 0),
    };
    if (ep.has_engrave) {
      ov.engrave_power = Math.round(num('inpMtjobEngPower', ep.engrave_power ?? 700));
      ov.engrave_speed = num('inpMtjobEngSpeed', ep.engrave_speed ?? 60);
      ov.engrave_min_power = Math.round(num('inpMtjobEngMinPower', ep.engrave_min_power ?? 0));
    }
    if (ep.has_raster) {
      ov.raster_power = Math.round(num('inpMtjobRasPower', ep.raster_power ?? 500));
      ov.raster_speed = num('inpMtjobRasSpeed', ep.raster_speed ?? 40);
    }
    if (ep.has_cut) {
      ov.cut_power = Math.round(num('inpMtjobCutPower', ep.cut_power ?? 850));
      ov.cut_speed = num('inpMtjobCutSpeed', ep.cut_speed ?? 10);
      ov.cut_min_power = Math.round(num('inpMtjobCutMinPower', ep.cut_min_power ?? 0));
      ov.cut_passes = Math.round(num('inpMtjobCutPasses', ep.cut_passes ?? 1));
      ov.cut_z_step = num('inpMtjobCutZStep', ep.cut_z_step ?? 0);
      const chkHoles = optEl('chkMtjobHolesFirst');
      ov.cut_holes_first = chkHoles ? Boolean(chkHoles.checked) : true;
    }
    return ov;
  }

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
        ['加网 / 工艺', meta.total_raster_rows
          ? `${ditherTxt} (${Number(meta.line_interval_mm || 0).toFixed(2)} mm)`
          : (meta.process_summary || '矢量轮廓/切割')],
        ['加工包围盒', dimTxt],
        ['预估耗时', formatDurationText(meta.est_seconds)],
        ['料板材质', `${meta.material || '--'} (${Number(meta.thickness_mm || 3).toFixed(1)} mm)`],
      ];
      if (meta.source === 'imported_mtjob') {
        rows.push(['包体校验', `SHA-256 通过 · ${formatBytes(meta.file_size_bytes)}`]);
        rows.push(['遍数 / Z步进', `${meta.passes || 1} 遍 · ${Number(meta.max_z_step_mm || 0).toFixed(2)} mm`]);
      }
      grid.innerHTML = rows
        .map(([k, v]) => `<div class="info-item"><span>${escapeHtml(k)}</span><strong>${escapeHtml(v)}</strong></div>`)
        .join('');
    }
  }

  async function openForProject(payload, titleLabel = '切片后图像预览') {
    const proj = payload?.project || payload || {};
    const objects = proj?.objects || [];
    const isMtjobPkg = proj?.kind === 'mtjob_package' && Boolean(proj?.mtjob_stored_file);
    if (!isMtjobPkg && (!Array.isArray(objects) || !objects.length)) {
      showToast('当前画布为空，请先导入图片或绘制图形后再预览切片', 'warn');
      return;
    }

    activeMtjobCtx = null;
    setMtjobUiMode('none');
    lastArgs = { kind: 'project', payload, titleLabel };
    reqSeq += 1;
    const mySeq = reqSeq;
    lastData = null;
    activeTab = 'burn';
    zoomMode = 'fit';

    $('slicePreviewTitle').textContent = titleLabel;
    $('slicePreviewImg').classList.add('hidden');
    $('slicePreviewImg').removeAttribute('src');
    $('slicePreviewLoading').textContent = isMtjobPkg
      ? '正在解析该订单关联的 .mtjob 切片包并生成预览…'
      : '正在压缩素材并运行同源切片引擎生成预览…';
    $('slicePreviewLoading').classList.remove('hidden');
    $('slicePreviewBanner').classList.add('hidden');
    $('slicePreviewMeta').innerHTML = '';
    $('btnSliceDownloadPng').disabled = true;
    const btnDlMtjob = optEl('btnSliceDownloadMtjob');
    if (btnDlMtjob) btnDlMtjob.disabled = true;
    $('btnSliceRetry').classList.add('hidden');
    renderActiveImage();
    openModal('slicePreviewModal');

    try {
      const compactPayload = isMtjobPkg ? payload : await compactPayloadForPreview(payload);
      if (mySeq !== reqSeq) return;
      const res = await api.previewSliceProject(compactPayload);
      if (mySeq !== reqSeq) return;
      if (!res?.ok) {
        throw new Error(res?.error || '切片预览生成失败');
      }
      lastData = res;
      $('slicePreviewLoading').classList.add('hidden');
      $('btnSliceDownloadPng').disabled = false;
      if (btnDlMtjob) btnDlMtjob.disabled = false;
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

  async function runMtjobInspect({ overrides = null, isRefresh = false } = {}) {
    if (!activeMtjobCtx) return;
    const { file, role, deviceId } = activeMtjobCtx;
    reqSeq += 1;
    const mySeq = reqSeq;
    activeMtjobCtx.busy = true;
    setMtjobUiMode(role, { valid: false, busy: true });

    $('slicePreviewLoading').textContent = isRefresh
      ? '正在按新参数重打包 .mtjob、校验安全围栏并刷新烧灼预览…'
      : '正在执行 .mtjob SHA-256 完整性与当前机台安全围栏校验…';
    $('slicePreviewLoading').classList.remove('hidden');
    if (!isRefresh) {
      $('slicePreviewImg').classList.add('hidden');
      $('slicePreviewImg').removeAttribute('src');
      $('slicePreviewBanner').classList.add('hidden');
      $('slicePreviewMeta').innerHTML = '';
      $('btnSliceDownloadPng').disabled = true;
      const btnDlMtjob = optEl('btnSliceDownloadMtjob');
      if (btnDlMtjob) btnDlMtjob.disabled = true;
    }
    $('btnSliceRetry').classList.add('hidden');

    try {
      const res = await api.inspectMtjobFile(file, { deviceId, overrides });
      if (mySeq !== reqSeq) return;
      if (!res?.ok) {
        throw new Error(res?.error || '切片文件校验失败');
      }
      lastData = res;
      activeMtjobCtx.appliedOverrides = overrides;
      activeMtjobCtx.busy = false;
      $('slicePreviewLoading').classList.add('hidden');
      $('btnSliceDownloadPng').disabled = false;
      const btnDlMtjob = optEl('btnSliceDownloadMtjob');
      if (btnDlMtjob) btnDlMtjob.disabled = false;
      $('btnSliceRetry').classList.add('hidden');
      renderMeta(res.meta);
      if (res.editable_params) fillTuningPanel(res.editable_params);
      renderActiveImage();
      const validOk = Boolean(res.meta?.validation_ok);
      setMtjobUiMode(role, { valid: validOk, busy: false });
      const brief = `${res.meta?.total_raster_rows || 0} 行光栅 / ${res.meta?.total_segments || 0} 段矢量 · ${formatDurationText(res.meta?.est_seconds)}`;
      setStatusMsg?.(`${isRefresh ? '参数已更新' : '已解析切片包'} ${file.name}：${brief}`);
      if (isRefresh) showToast(`参数已应用并刷新预览（${formatDurationText(res.meta?.est_seconds)}）`);
    } catch (err) {
      if (mySeq !== reqSeq) return;
      activeMtjobCtx.busy = false;
      const rawMsg = err?.serverMessage || err?.message || '解析切片文件失败';
      const msg = err?.name === 'AbortError' ? '网络响应超时，请点击「重新生成」重试' : rawMsg;
      $('slicePreviewLoading').textContent = `切片文件校验失败：${msg}`;
      $('btnSliceRetry').classList.remove('hidden');
      setMtjobUiMode(role, { valid: false, busy: false });
      showToast(`导入切片失败：${msg}`, 'error');
    }
  }

  async function openForMtjobFile(file, {
    role = 'admin',
    deviceId = '',
    onAdminSubmit = null,
    onUserSubmit = null,
  } = {}) {
    if (!file) return;
    if (!String(file.name || '').toLowerCase().endsWith('.mtjob')) {
      showToast('请选择有效的 .mtjob 切片包文件', 'warn');
      return;
    }

    const baseTitle = String(file.name || 'imported').replace(/\.mtjob$/i, '');
    activeMtjobCtx = { file, role, deviceId, onAdminSubmit, onUserSubmit, busy: false, appliedOverrides: null };
    setMtjobUiMode(role, { valid: false, busy: false, defaultTitle: baseTitle });
    lastArgs = { kind: 'mtjob', file, opts: { role, deviceId, onAdminSubmit, onUserSubmit } };
    lastData = null;
    activeTab = 'burn';
    zoomMode = 'fit';

    $('slicePreviewTitle').textContent = `导入切片文件（可调参） — ${file.name}`;
    renderActiveImage();
    openModal('slicePreviewModal');
    await runMtjobInspect({ overrides: null, isRefresh: false });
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
    if (!lastArgs) return;
    if (lastArgs.kind === 'mtjob') {
      openForMtjobFile(lastArgs.file, lastArgs.opts);
    } else {
      openForProject(lastArgs.payload, lastArgs.titleLabel);
    }
  });

  optEl('btnMtjobApplyParams')?.addEventListener('click', () => {
    if (!activeMtjobCtx || activeMtjobCtx.busy) return;
    runMtjobInspect({ overrides: collectTuningOverrides(), isRefresh: true });
  });

  optEl('btnMtjobDownloadTuned')?.addEventListener('click', async () => {
    if (!activeMtjobCtx || activeMtjobCtx.busy) return;
    try {
      const overrides = collectTuningOverrides();
      const blob = await api.repackMtjobBlob(activeMtjobCtx.file, { overrides });
      const base = String(activeMtjobCtx.file.name || 'slice').replace(/\.mtjob$/i, '');
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `${base}_tuned.mtjob`;
      a.click();
      URL.revokeObjectURL(a.href);
      showToast(`已下载调参后的切片包：${base}_tuned.mtjob`);
    } catch (err) {
      showToast(`下载失败：${err?.message || err}`, 'error');
    }
  });

  async function runAdminMtjobAction(autoStart) {
    if (!activeMtjobCtx || activeMtjobCtx.busy || !lastData?.meta?.validation_ok) return;
    activeMtjobCtx.busy = true;
    setMtjobUiMode('admin', { valid: true, busy: true });
    try {
      const overrides = collectTuningOverrides();
      await activeMtjobCtx.onAdminSubmit?.(activeMtjobCtx.file, lastData, { autoStart, overrides });
      closeModal?.('slicePreviewModal');
    } catch (err) {
      showToast(`下发切片失败：${err?.serverMessage || err?.message || err}`, 'error');
    } finally {
      if (activeMtjobCtx) {
        activeMtjobCtx.busy = false;
        setMtjobUiMode('admin', { valid: Boolean(lastData?.meta?.validation_ok), busy: false });
      }
    }
  }

  optEl('btnMtjobQueueOnly')?.addEventListener('click', () => runAdminMtjobAction(false));
  optEl('btnMtjobAutoPrint')?.addEventListener('click', () => runAdminMtjobAction(true));
  optEl('btnMtjobSubmitOrder')?.addEventListener('click', async () => {
    if (!activeMtjobCtx || activeMtjobCtx.busy || !lastData?.meta?.validation_ok) return;
    activeMtjobCtx.busy = true;
    setMtjobUiMode('user', { valid: true, busy: true });
    try {
      const title = (optEl('inpMtjobOrderTitle')?.value || '').trim() || String(activeMtjobCtx.file.name || '切片打印订单').replace(/\.mtjob$/i, '');
      const notes = (optEl('inpMtjobOrderNotes')?.value || '').trim();
      const overrides = collectTuningOverrides();
      await activeMtjobCtx.onUserSubmit?.(activeMtjobCtx.file, lastData, { title, notes, overrides });
      closeModal?.('slicePreviewModal');
    } catch (err) {
      showToast(`提交切片订单失败：${err?.serverMessage || err?.message || err}`, 'error');
    } finally {
      if (activeMtjobCtx) {
        activeMtjobCtx.busy = false;
        setMtjobUiMode('user', { valid: Boolean(lastData?.meta?.validation_ok), busy: false });
      }
    }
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

  optEl('btnSliceDownloadMtjob')?.addEventListener('click', async () => {
    const btn = optEl('btnSliceDownloadMtjob');
    if (!lastArgs || !btn || btn.disabled) return;
    const origTxt = btn.textContent;
    btn.disabled = true;
    btn.textContent = '切片打包中…';
    try {
      if (lastArgs.kind === 'mtjob' && activeMtjobCtx) {
        const overrides = collectTuningOverrides();
        const blob = await api.repackMtjobBlob(activeMtjobCtx.file, { overrides });
        const base = String(activeMtjobCtx.file.name || 'slice').replace(/\.mtjob$/i, '');
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = `${base}_tuned.mtjob`;
        a.click();
        URL.revokeObjectURL(a.href);
        showToast(`已导出切片文件：${base}_tuned.mtjob`);
      } else {
        const { blob, filename, segments, rasterRows } = await api.exportSliceMtjobBlob(lastArgs.payload);
        const a = document.createElement('a');
        a.href = URL.createObjectURL(blob);
        a.download = filename;
        a.click();
        URL.revokeObjectURL(a.href);
        const brief = `${rasterRows} 行光栅 / ${segments} 段矢量`;
        setStatusMsg?.(`已导出切片文件：${filename}（${brief}）`);
        showToast(`已导出切片文件：${filename}`);
      }
    } catch (err) {
      showToast(`导出切片文件失败：${err?.message || err}`, 'error');
    } finally {
      btn.textContent = origTxt;
      btn.disabled = !lastData;
    }
  });

  return { openForProject, openForMtjobFile };
}
