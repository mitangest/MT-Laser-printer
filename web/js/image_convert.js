/**
 * 网页端共享位图智能转换弹窗控制器（转线雕 / 45°排线 / 先勾后涂）
 * 直接调用云端复用 pc_client/slicer 的真实图像处理算法，管理员与普通用户共用。
 */

const MODE_TITLES = {
  vectorize: '位图转矢量线雕（中心线 / 轮廓追踪）',
  cross_hatch: '45° 单电机艺术素描排线',
  hybrid_comic: '先勾后涂（深黑主墨线 + 淡化上色层）',
};

export function bindImageConvertModal({
  api,
  getCanvas,
  getMaterialPreset,
  openModal,
  closeModal,
  showToast,
  setStatusMsg,
}) {
  const $ = (id) => document.getElementById(id);
  let activeMode = 'vectorize';
  let activeObjId = null;

  function openConvert(mode) {
    const canvas = getCanvas();
    const sel = canvas?.selectedObject();
    if (!sel || sel.kind !== 'raster') {
      showToast('请先在画布中选中一张位图', 'warn');
      return;
    }
    activeMode = mode;
    activeObjId = sel.id;
    $('imgConvertTitle').textContent = MODE_TITLES[mode] || '位图智能转换';
    $('imgConvertTarget').textContent = `目标位图：${sel.name}（打印尺寸 ${sel.w.toFixed(1)} × ${sel.h.toFixed(1)} mm）`;
    $('convSecVectorize').classList.toggle('hidden', mode !== 'vectorize');
    $('convSecHatch').classList.toggle('hidden', mode !== 'cross_hatch');
    $('convSecHybrid').classList.toggle('hidden', mode !== 'hybrid_comic');
    const hint = $('convStatusHint');
    hint.textContent = '';
    hint.classList.add('hidden');
    openModal('imgConvertModal');
  }

  function removeObjectById(canvas, id) {
    const idx = canvas.objects.findIndex((o) => o.id === id);
    if (idx >= 0) {
      canvas.objects.splice(idx, 1);
      if (canvas.selectedId === id) canvas.selectedId = null;
      canvas._cleanupSingletons?.();
    }
  }

  function loadImageFromUrl(url) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error('无法解码转换后的底图'));
      img.src = url;
    });
  }

  $('btnRunImgConvert')?.addEventListener('click', async () => {
    const canvas = getCanvas();
    const sel = canvas?.getObject(activeObjId) || canvas?.selectedObject();
    if (!sel || sel.kind !== 'raster') {
      showToast('目标位图已不存在，请重新选择', 'warn');
      closeModal('imgConvertModal');
      return;
    }
    const imgDataUrl = canvas.getRasterDataUrl(sel, 1200, true);
    if (!imgDataUrl) {
      showToast('无法读取位图像素数据', 'error');
      return;
    }

    const btn = $('btnRunImgConvert');
    const hint = $('convStatusHint');
    btn.disabled = true;
    btn.textContent = '正在转换…';
    hint.textContent = '正在调用高精度图像处理引擎，请稍候…';
    hint.classList.remove('hidden');

    const baseName = sel.name.replace(/\.[^.]+$/, '');
    const replaceOrig = Boolean($('convReplaceOrig')?.checked);
    const { preset } = getMaterialPreset();
    const ox = sel.x, oy = sel.y, ow = sel.w, oh = sel.h, rot = sel.rotation || 0;

    try {
      if (activeMode === 'vectorize') {
        const res = await api.convertVectorize({
          image_data_url: imgDataUrl,
          width_mm: ow,
          height_mm: oh,
          mode: $('convVecMode').value,
          threshold_mode: $('convVecThreshMode').value,
          manual_threshold: Number($('convVecManualThresh').value || 160),
          simplify_tol_mm: Number($('convVecSimplify').value || 0.10),
          invert: $('convVecInvert').checked,
        });
        const paths = res?.paths || [];
        if (!paths.length) {
          hint.textContent = '未提取到有效矢量线条：可尝试切换「双边闭合轮廓」或调整为「局部自适应 / 手动阈值 95」后重试';
          showToast('未提取到有效矢量线条，请调整模式或阈值重试', 'warn');
          return;
        }
        const vec = canvas.addVectorObject({
          name: `${baseName}_线雕`,
          shapeKind: 'custom',
          x: ox,
          y: oy,
          w: ow,
          h: oh,
          paths,
          processType: 'vector_engrave',
          matDefaults: preset,
        });
        vec.rotation = rot;
        if (replaceOrig) removeObjectById(canvas, sel.id);
        canvas.selectObject(vec.id);
        canvas.notifyChanged();
        const st = res.stats || {};
        const msg = `转线雕完成：${paths.length} 条路径，总长 ${Number(st.total_length_mm || 0).toFixed(0)} mm (${Number(st.elapsed_ms || 0).toFixed(0)} ms)`;
        showToast(msg);
        setStatusMsg?.(msg);
        closeModal('imgConvertModal');
      } else if (activeMode === 'cross_hatch') {
        const res = await api.convertCrossHatch({
          image_data_url: imgDataUrl,
          width_mm: ow,
          height_mm: oh,
          base_spacing_mm: Number($('convHatchSpacing').value || 0.30),
          levels: Number($('convHatchLevels').value || 4),
          angles_mode: $('convHatchAngles').value,
          invert: $('convHatchInvert').checked,
        });
        const paths = res?.paths || [];
        if (!paths.length) {
          hint.textContent = '未生成有效排线（画面可能过浅），请尝试调小线距、增加档位或勾选反色';
          showToast('未生成有效排线（图像可能过浅），请尝试调大层次或反色', 'warn');
          return;
        }
        const vec = canvas.addVectorObject({
          name: `${baseName}_45°排线`,
          shapeKind: 'custom',
          x: ox,
          y: oy,
          w: ow,
          h: oh,
          paths,
          processType: 'vector_engrave',
          matDefaults: preset,
        });
        vec.rotation = rot;
        vec.power = Math.max(50, Math.round((preset?.vector_engrave?.power || 500) * 0.7));
        if (replaceOrig) removeObjectById(canvas, sel.id);
        canvas.selectObject(vec.id);
        canvas.notifyChanged();
        const st = res.stats || {};
        const msg = `45° 艺术排线完成：${paths.length} 条排线，总长 ${Number(st.total_length_mm || 0).toFixed(0)} mm (${Number(st.elapsed_ms || 0).toFixed(0)} ms)`;
        showToast(msg);
        setStatusMsg?.(msg);
        closeModal('imgConvertModal');
      } else if (activeMode === 'hybrid_comic') {
        const fillMode = $('convHybFillMode').value;
        const res = await api.convertHybridComic({
          image_data_url: imgDataUrl,
          width_mm: ow,
          height_mm: oh,
          outline_threshold: Number($('convHybThresh').value || 95),
          outline_mode: $('convHybOutlineMode').value,
          fill_mode: fillMode,
          outline_fade_factor: Number($('convHybFade').value || 85) / 100.0,
        });
        const newIds = [];
        if (fillMode === 'raster' && res?.fill_image_data_url) {
          const fadedImg = await loadImageFromUrl(res.fill_image_data_url);
          const rasObj = canvas.addRasterImage(fadedImg, `${baseName}_上色底图`, ow, preset);
          rasObj.x = ox;
          rasObj.y = oy;
          rasObj.w = ow;
          rasObj.h = oh;
          rasObj.baseW = ow;
          rasObj.baseH = oh;
          rasObj.rotation = rot;
          rasObj.cropBox = [0, 0, 1, 1];
          rasObj.rasterParams.scanAxis = 'd45';
          rasObj.rasterParams.mode = 'grayscale_256';
          newIds.push(rasObj.id);
        } else if (res?.fill_paths?.length) {
          const fillVec = canvas.addVectorObject({
            name: `${baseName}_45°上色排线`,
            shapeKind: 'custom',
            x: ox,
            y: oy,
            w: ow,
            h: oh,
            paths: res.fill_paths,
            processType: 'vector_engrave',
            matDefaults: preset,
          });
          fillVec.rotation = rot;
          fillVec.power = Math.max(50, Math.round((preset?.vector_engrave?.power || 500) * 0.65));
          newIds.push(fillVec.id);
        }

        const outPaths = res?.outline_paths || [];
        if (outPaths.length) {
          const outlineVec = canvas.addVectorObject({
            name: `${baseName}_主墨线`,
            shapeKind: 'custom',
            x: ox,
            y: oy,
            w: ow,
            h: oh,
            paths: outPaths,
            processType: 'vector_engrave',
            matDefaults: preset,
          });
          outlineVec.rotation = rot;
          newIds.push(outlineVec.id);
        }

        if (!newIds.length) {
          hint.textContent = '未提取到有效图层，请调高主墨线阈值（如 140）后重试';
          showToast('先勾后涂未提取到有效图层，请调高主墨线阈值后重试', 'warn');
          return;
        }
        if (replaceOrig) removeObjectById(canvas, sel.id);
        if (newIds.length >= 2) {
          canvas.groupObjects(newIds, `${baseName}_先勾后涂`);
        } else {
          canvas.selectObject(newIds[0]);
        }
        canvas.notifyChanged();
        const msg = `先勾后涂完成：主墨线 ${outPaths.length} 条 + ${fillMode === 'raster' ? '45°斜扫淡化底图' : `${(res.fill_paths || []).length} 条上色排线`}`;
        showToast(msg);
        setStatusMsg?.(msg);
        closeModal('imgConvertModal');
      }
    } catch (err) {
      const emsg = err?.serverMessage || err?.message || '转换失败';
      hint.textContent = `转换失败：${emsg}`;
      showToast(`图片转换失败：${emsg}`, 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = '立即转换';
    }
  });

  return { openConvert };
}
