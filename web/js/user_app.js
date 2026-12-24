/**
 * MT Laser printer 普通用户端应用逻辑（只读状态与摄像头 + 2D 排版下单 + 我的订单）
 * 严格不包含任何设备硬件控制、急停或围栏编辑调用。
 */
import { DeviceAPI } from './api.js?v=20261224c';
import { PROCESS_TAGS, WorkspaceCanvas2D, buildShapeLocalPaths } from './canvas.js?v=20261220b';
import { H264MsePlayer, isH264MseSupported } from './h264_player.js?v=20261220b';
import { bindImageConvertModal } from './image_convert.js?v=20261220b';
import { bindNameplateModal } from './nameplate.js?v=20261224c';
import { bindSlicePreviewModal } from './slice_preview.js?v=20261223c';

const cfg = window.APP_CONFIG;
const api = new DeviceAPI(cfg);
const $ = (id) => document.getElementById(id);

const ORDER_STATUS_META = {
  pending:   { label: '待审核', cls: 'pending' },
  approved:  { label: '已入队', cls: 'approved' },
  printing:  { label: '打印中', cls: 'printing' },
  completed: { label: '已完成', cls: 'completed' },
  rejected:  { label: '已驳回', cls: 'rejected' },
  cancelled: { label: '已撤回', cls: 'cancelled' },
  aborted:   { label: '已中止', cls: 'aborted' },
};

const userState = {
  me: null,
  status: null,
  activeView: 'canvas',
  activeTab: 'order-compose',
  camMode: 'live',
  streamOn: false,
  orderFilter: 'all',
  orders: [],
  devices: [],
  qrLockedDeviceId: '',
  lastDevicesFetchMs: 0,
  checkedObjectIds: new Set(),
  pollTimer: null,
  syncingInputs: false,
};

let canvas = null;

function escapeHtml(str) {
  return String(str ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}

function formatDurationHM(sec) {
  if (!sec || sec <= 0) return '耗时 --h --m';
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = Math.floor(sec % 60);
  if (h > 0) return `耗时 ${h}h ${m}m`;
  return `耗时 ${m}m ${s}s`;
}

function formatTimeShort(tsSec) {
  if (!tsSec) return '--';
  const d = new Date(tsSec * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getMonth() + 1}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function showToast(msg, type = 'info') {
  const box = $('toastContainer');
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 2800);
}

function setStatusMsg(msg) {
  $('footerBar').textContent = msg;
}

function openModal(id) { $(id)?.classList.remove('hidden'); }
function closeModal(id) {
  $(id)?.classList.add('hidden');
  if (id === 'timelapsePlayerModal') {
    const v = $('timelapseVideoEl');
    if (v) {
      v.pause();
      v.removeAttribute('src');
      v.load();
    }
  }
}

function getCurrentMaterialPreset() {
  const name = $('selMaterial').value || Object.keys(cfg.materialPresets)[0];
  return { name, preset: cfg.materialPresets[name] };
}

/* ==================== 材质与焦面预览 ==================== */

function initMaterialSelector() {
  const sel = $('selMaterial');
  sel.innerHTML = Object.keys(cfg.materialPresets)
    .map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`)
    .join('');
  onMaterialChanged(false);
}

function refreshZFocusPreview() {
  const mode = $('selZMode').value;
  const th = Number($('inpThickness').value || 0);
  const lbl = $('lblZFocusPreview');
  if (mode === 'manual_thickness') {
    const zFocus = Math.max(-56.0, Math.min(0.0, -56.0 + th));
    lbl.textContent = `推算焦面：空台面 -56.0 + 板厚 ${th.toFixed(1)} = Z ${zFocus.toFixed(2)} mm（审核通过后自动就位）`;
  } else {
    const zCur = userState.status?.motion?.zMm ?? -53.0;
    lbl.textContent = `沿用当前焦面：Z ${zCur.toFixed(2)} mm（审核时由管理员确认高度）`;
  }
}

function onMaterialChanged(resetObjects = true) {
  const { preset } = getCurrentMaterialPreset();
  if (!preset) return;
  $('inpThickness').value = preset.thicknessMm.toFixed(1);
  $('lblMatRef').textContent = `建议基准：光栅 ${preset.raster_engrave.power}‰·${preset.raster_engrave.speed}mm/s | 线雕 ${preset.vector_engrave.power}‰·${preset.vector_engrave.speed}mm/s | 切割 ${preset.through_cut.power}‰·${preset.through_cut.speed}mm/s·${preset.through_cut.passes}遍`;
  refreshZFocusPreview();

  if (resetObjects && canvas) {
    for (const obj of canvas.objects) {
      if (obj.kind === 'raster' && !obj.rasterParams.customLocked) {
        obj.rasterParams.power = preset.raster_engrave.power;
        obj.rasterParams.speed = preset.raster_engrave.speed;
      } else if (obj.kind === 'vector' && !obj.customLocked) {
        const d = preset[obj.processType] || preset.vector_engrave;
        obj.power = d.power; obj.minPower = d.minPower; obj.speed = d.speed; obj.passes = d.passes; obj.zStep = d.zStep;
      }
    }
    syncSelectedInspector();
    canvas.render();
  }
}

/* ==================== 对象树与属性面板 ==================== */

function formatObjectSummary(obj) {
  if (obj.kind === 'raster') {
    const axMap = { x: 'X扫', y: 'Y扫', d45: '45°', d135: '135°', cross45: '交叉45°' };
    return `[位图] ${obj.name} · ${obj.rasterParams.power}‰·${obj.rasterParams.speed}mm/s·${axMap[obj.rasterParams.scanAxis] || 'X'} (${obj.w.toFixed(0)}×${obj.h.toFixed(0)})`;
  }
  const tag = PROCESS_TAGS[obj.processType] || '线雕';
  const passTxt = obj.passes > 1 ? `·${obj.passes}遍` : '';
  return `[${tag}] ${obj.name} · ${obj.power}‰·${obj.speed}mm/s${passTxt} (${obj.w.toFixed(0)}×${obj.h.toFixed(0)})`;
}

function syncObjectTree() {
  const box = $('objectTree');
  const objs = canvas ? canvas.objects : [];
  $('lblObjCount').textContent = `${objs.length} 对象`;
  if (!objs.length) {
    box.innerHTML = '<div class="tree-empty">画布暂无对象，可导入位图 / SVG 或在左侧绘图</div>';
    userState.checkedObjectIds.clear();
    updateObjActionButtons();
    return;
  }

  const validIds = new Set(objs.map((o) => o.id));
  for (const id of [...userState.checkedObjectIds]) {
    if (!validIds.has(id)) userState.checkedObjectIds.delete(id);
  }

  const seenGroups = new Set();
  const rows = [];
  for (const obj of objs) {
    if (obj.groupId) {
      if (seenGroups.has(obj.groupId)) continue;
      seenGroups.add(obj.groupId);
      const members = canvas.getGroupMembers(obj.groupId);
      const gSel = canvas.selectedGroupId === obj.groupId;
      rows.push(`
        <div class="tree-node ${gSel ? 'selected' : ''}" data-group-id="${escapeHtml(obj.groupId)}">
          <span class="tree-node-text">[组合 · ${members.length}层] ${escapeHtml(obj.groupName || '对象组合')}</span>
        </div>
      `);
      for (const m of members) {
        const mSel = canvas.selectedId === m.id && !canvas.selectedGroupId;
        const chk = userState.checkedObjectIds.has(m.id) ? 'checked' : '';
        rows.push(`
          <div class="tree-node child ${mSel ? 'selected' : ''}" data-obj-id="${escapeHtml(m.id)}">
            <input type="checkbox" class="tree-chk" data-chk-id="${escapeHtml(m.id)}" ${chk} />
            <span class="tree-node-text">${escapeHtml(formatObjectSummary(m))}</span>
          </div>
        `);
      }
    } else {
      const sel = canvas.selectedId === obj.id && !canvas.selectedGroupId;
      const chk = userState.checkedObjectIds.has(obj.id) ? 'checked' : '';
      rows.push(`
        <div class="tree-node ${sel ? 'selected' : ''}" data-obj-id="${escapeHtml(obj.id)}">
          <input type="checkbox" class="tree-chk" data-chk-id="${escapeHtml(obj.id)}" ${chk} />
          <span class="tree-node-text">${escapeHtml(formatObjectSummary(obj))}</span>
        </div>
      `);
    }
  }
  box.innerHTML = rows.join('');
  updateObjActionButtons();
}

function updateObjActionButtons() {
  const hasSel = Boolean(canvas && (canvas.selectedId || canvas.selectedGroupId));
  const selObj = canvas?.selectedObject();
  $('btnObjGroup').disabled = userState.checkedObjectIds.size < 2;
  $('btnObjUngroup').disabled = !(canvas?.selectedGroupId || selObj?.groupId);
  $('btnObjDup').disabled = !hasSel;
  $('btnObjDel').disabled = !hasSel;
  $('btnObjUp').disabled = !hasSel;
  $('btnObjDown').disabled = !hasSel;
  const isRaster = selObj?.kind === 'raster';
  $('btnVectorize').disabled = !isRaster;
  $('btnCrossHatch').disabled = !isRaster;
  $('btnHybridComic').disabled = !isRaster;
}

function syncTransformBar() {
  if (!canvas) return;
  const b = canvas.getSelectionBounds();
  const sel = canvas.selectedObject();
  userState.syncingInputs = true;
  if (b) {
    $('inpObjX').value = Number(b.x0 ?? 0).toFixed(1);
    $('inpObjY').value = Number(b.y0 ?? 0).toFixed(1);
    $('inpObjW').value = Number(b.w ?? 0).toFixed(1);
    $('inpObjH').value = Number(b.h ?? 0).toFixed(1);
    $('inpObjScale').value = sel && sel.baseW > 0 ? (sel.w / sel.baseW).toFixed(2) : '1.00';
    $('inpObjRot').value = sel ? Math.round(sel.rotation || 0) : 0;
  }
  userState.syncingInputs = false;
}

function setParamPage(pageId) {
  document.querySelectorAll('.obj-param-page').forEach((el) => el.classList.toggle('active', el.id === pageId));
}

function syncSelectedInspector() {
  syncObjectTree();
  syncTransformBar();
  if (!canvas) return;
  userState.syncingInputs = true;

  if (canvas.selectedGroupId) {
    const members = canvas.getGroupMembers(canvas.selectedGroupId);
    const gname = members[0]?.groupName || '对象组合';
    $('lblObjParamTitle').textContent = `组合整体概览：${gname}（共 ${members.length} 层）`;
    $('inpGroupName').value = gname;
    $('groupMembersList').innerHTML = members.map((m) => (
      `<button class="member-jump-btn" data-jump-obj="${escapeHtml(m.id)}">调整子层 → ${escapeHtml(formatObjectSummary(m))}</button>`
    )).join('');
    setParamPage('objPageGroup');
    userState.syncingInputs = false;
    return;
  }

  const obj = canvas.selectedObject();
  if (!obj) {
    $('lblObjParamTitle').textContent = '对象工艺参数（分对象独立设置）';
    setParamPage('objPageEmpty');
    userState.syncingInputs = false;
    return;
  }

  if (obj.kind === 'raster') {
    const p = obj.rasterParams;
    $('lblObjParamTitle').textContent = `位图参数：${obj.name}`;
    $('rasGroupBar').classList.toggle('hidden', !obj.groupId);
    if (obj.groupId) $('rasGroupBarText').textContent = `所属组合：${obj.groupName || '对象组合'}`;
    $('inpRasPower').value = p.power;
    $('inpRasSpeed').value = p.speed;
    $('selRasMode').value = p.mode;
    $('inpRasGamma').value = p.gamma.toFixed(2);
    $('inpRasDotGain').value = p.dotGain;
    $('inpRasSharpen').value = p.sharpen.toFixed(1);
    $('chkPreserveNativeRes').checked = p.preserveNativeRes;
    $('chkIslandMode').checked = p.islandMode;
    $('inpLineInterval').value = p.lineInterval.toFixed(2);
    $('inpOverscan').value = p.overscan.toFixed(1);
    $('inpBacklash').value = p.backlash.toFixed(2);
    $('selScanAxis').value = p.scanAxis;
    $('selScanDir').value = p.bidirectional ? 'bi' : 'uni';
    $('inpCropL').value = Math.round((obj.cropBox?.[0] ?? 0) * 100);
    $('inpCropT').value = Math.round((obj.cropBox?.[1] ?? 0) * 100);
    $('inpCropR').value = Math.round((obj.cropBox?.[2] ?? 1) * 100);
    $('inpCropB').value = Math.round((obj.cropBox?.[3] ?? 1) * 100);
    $('lblResInfo').textContent = `原图：${obj.srcW}×${obj.srcH} px · 打印尺寸 ${obj.w.toFixed(1)}×${obj.h.toFixed(1)} mm`;
    setParamPage('objPageRaster');
  } else {
    $('lblObjParamTitle').textContent = `矢量工艺参数：${obj.name}`;
    $('vecGroupBar').classList.toggle('hidden', !obj.groupId);
    if (obj.groupId) $('vecGroupBarText').textContent = `所属组合：${obj.groupName || '对象组合'}`;
    document.querySelectorAll('#vecProcBtns .proc-btn').forEach((b) => b.classList.toggle('active', b.dataset.proc === obj.processType));
    $('inpVecPower').value = obj.power;
    $('inpVecMinPower').value = obj.minPower;
    $('inpVecSpeed').value = Number(obj.speed).toFixed(1);
    $('inpVecPasses').value = obj.passes;
    $('inpVecZStep').value = Number(obj.zStep).toFixed(1);
    $('chkVecCustomLock').checked = Boolean(obj.customLocked);
    $('inpVecRadius').value = Number(obj.cornerRadius || 0).toFixed(1);
    const tag = PROCESS_TAGS[obj.processType] || '线条雕刻';
    $('lblVecSummary').textContent = `生效参数：${tag} · ${obj.power}‰ · ${Number(obj.speed).toFixed(1)}mm/s · ${obj.passes}遍`;
    setParamPage('objPageVector');
  }
  userState.syncingInputs = false;
}

/* ==================== 实时只读设备状态渲染 ==================== */

function formatDeviceOptionLabel(d) {
  const fStatus = d.fleet_status || (d.online ? 'normal' : 'offline');
  const dot = fStatus === 'maintenance' ? '▲' : (d.online ? '●' : '○');
  const label = d.fleet_label || (fStatus === 'maintenance' ? '异常待维修' : (d.online ? '正常' : '离线'));
  return `${dot} ${d.device_id} [${label}]`;
}

function getSelectedDeviceMeta() {
  const did = api.selectedDeviceId || $('selDeviceId')?.value || '';
  return (userState.devices || []).find((d) => d.device_id === did) || null;
}

function getOrderBlockInfo() {
  // 启用 APS-Lite 智能排产时，由云端制造资源池自动寻优并规避故障/离线工位，不因当前查看工位离线而阻塞制单
  if ($('chkAutoDispatch')?.checked) {
    if (userState.apsRecommend && userState.apsRecommend.ok === false) {
      return { blocked: true, kind: 'offline', reason: userState.apsRecommend.reason || '当前无可用健康工位' };
    }
    return { blocked: false, kind: 'normal', reason: '' };
  }
  const dev = getSelectedDeviceMeta();
  const st = userState.status;
  if (dev && dev.orderable === false) {
    return {
      blocked: true,
      kind: dev.fleet_status || (dev.online ? 'maintenance' : 'offline'),
      reason: dev.order_block_reason || (dev.fleet_status === 'maintenance' ? '该机台异常待维修，暂停接单' : '该机台已离线，暂无法接单'),
    };
  }
  if (st && st.orderable === false) {
    return {
      blocked: true,
      kind: st.fleetStatus || 'offline',
      reason: st.orderBlockReason || '当前机台不可接单，请切换其他正常机台',
    };
  }
  return { blocked: false, kind: 'normal', reason: '' };
}

function syncSubmitOrderGuard() {
  const btn = $('btnSubmitOrder');
  const banner = $('userDeviceBlockBanner');
  const textEl = $('userDeviceBlockText');
  const okCanvas = Boolean(canvas && canvas.lastValidation?.ok);
  const block = getOrderBlockInfo();
  if (banner && textEl) {
    if (block.blocked) {
      banner.className = `device-block-banner ${block.kind === 'maintenance' ? 'maintenance' : 'offline'}`;
      textEl.textContent = block.reason;
    } else {
      banner.className = 'device-block-banner hidden';
    }
  }
  if (btn) {
    if (block.blocked) {
      btn.disabled = true;
      btn.textContent = block.kind === 'maintenance' ? '当前机台异常待维修，暂停下单' : '当前机台已离线，暂停下单';
    } else {
      btn.disabled = !okCanvas;
      btn.textContent = $('chkAutoDispatch')?.checked
        ? '下发生产工单（APS-Lite 自动寻优）'
        : '下发生产工单（等待调度审批）';
    }
  }
}

function renderDeviceSelector(devices, defaultId = '') {
  const sel = $('selDeviceId');
  if (!sel) return;
  if (!Array.isArray(devices) || !devices.length) {
    const fallbackId = userState.status?.deviceId || cfg.machine.deviceId;
    sel.innerHTML = `<option value="">${escapeHtml(fallbackId)}</option>`;
    return;
  }
  let target = userState.qrLockedDeviceId || api.selectedDeviceId;
  if (!target || !devices.some((d) => d.device_id === target)) {
    if (userState.qrLockedDeviceId) {
      target = userState.qrLockedDeviceId;
      api.setSelectedDeviceId(target);
      sel.innerHTML = `<option value="${escapeHtml(target)}">◎ ${escapeHtml(target)} [扫码目标]</option>` + devices.map((d) => (
        `<option value="${escapeHtml(d.device_id)}">${escapeHtml(formatDeviceOptionLabel(d))}</option>`
      )).join('');
      sel.value = target;
      return;
    }
    target = defaultId && devices.some((d) => d.device_id === defaultId) ? defaultId : devices[0].device_id;
    api.setSelectedDeviceId(target);
  }
  sel.innerHTML = devices.map((d) => (
    `<option value="${escapeHtml(d.device_id)}">${escapeHtml(formatDeviceOptionLabel(d))}</option>`
  )).join('');
  sel.value = target;
  syncSubmitOrderGuard();
}

async function refreshDevices() {
  userState.lastDevicesFetchMs = Date.now();
  try {
    const res = await api.listDevices();
    if (res?.ok) {
      userState.devices = res.devices || [];
      renderDeviceSelector(userState.devices, res.default_device_id || '');
    }
  } catch {}
}

function renderConnectionBadge(status) {
  const dot = $('connDot');
  const badge = $('topSourceBadge');
  const temp = status?.settings?.tempC;
  const tempTxt = (temp !== null && temp !== undefined) ? ` · T=${temp.toFixed(1)}°C` : '';
  const proto = String(status?.protocol || '').toLowerCase();
  dot.className = 'status-dot';
  badge.className = 'device-tab-badge';
  if (status?.source === 'rdk_offline' || status?.connection === 'offline' || proto === 'offline') {
    dot.classList.add('offline');
    badge.classList.add('error');
    badge.textContent = '机台已离线';
  } else if (status?.source === 'rdk_bridge') {
    dot.classList.add('online');
    badge.classList.add('online');
    const tag = proto === 'mqtt+wss' ? 'MQTT+WSS 在线' : (proto === 'mqtt' ? 'MQTT 在线' : (proto === 'wss' ? 'WSS 在线' : 'RDK 实机在线'));
    badge.textContent = `${tag}${tempTxt}`;
  } else if (status?.source === 'rdk_upstream') {
    dot.classList.add('online');
    badge.classList.add('online');
    badge.textContent = `实机在线${tempTxt}`;
  } else if (status?.source === 'demo_fleet') {
    if (status.fleetStatus === 'maintenance') {
      dot.classList.add('offline');
      badge.classList.add('error');
      badge.textContent = `异常待维修${tempTxt}`;
    } else if (status.fleetStatus === 'offline') {
      dot.classList.add('offline');
      badge.classList.add('error');
      badge.textContent = '机台已离线';
    } else {
      dot.classList.add('online');
      badge.classList.add('online');
      const tag = proto === 'mqtt+wss' ? 'MQTT+WSS 在线' : 'MQTT 在线';
      badge.textContent = `${tag}${tempTxt}`;
    }
  } else if (status?.source === 'cloud_sim') {
    dot.classList.add('mock');
    badge.classList.add('warn');
    badge.textContent = `云端仿真${tempTxt}`;
  } else if (api.activeSource === 'ws' || api.activeSource === 'rest') {
    dot.classList.add('online');
    badge.classList.add('online');
    badge.textContent = `云端在线${tempTxt}`;
  } else {
    dot.classList.add('offline');
    badge.classList.add('error');
    badge.textContent = '重连中';
  }
}

function renderStatus(st) {
  if (!st) return;
  const prevSource = userState.status?.source;
  const prevConn = userState.status?.connection;
  userState.status = st;
  const m = st.motion;
  const s = st.settings;
  const j = st.job;
  const reg = st.calibration?.region || {};

  // 一旦在线/离线状态发生跳变，立即同步刷新机台下拉列表与下单状态
  if (prevSource && (prevSource !== st.source || prevConn !== st.connection)) {
    refreshDevices();
    if ((st.source === 'rdk_offline' || st.connection === 'offline') && userState.streamOn) {
      reloadCameraStream();
    }
  }

  if (!userState.devices.length) {
    const sel = $('selDeviceId');
    if (sel && sel.options.length <= 1) {
      sel.innerHTML = `<option value="">${escapeHtml(st.deviceId || cfg.machine.deviceId)}</option>`;
    }
  }
  renderConnectionBadge(st);
  syncSubmitOrderGuard();

  const xStr = m.x.toFixed(1);
  const yStr = m.y.toFixed(1);
  const zStr = m.zMm.toFixed(1);
  const tempStr = (s.tempC !== null && s.tempC !== undefined) ? s.tempC.toFixed(1) : '--';
  const hasRh = (s.rhPct !== null && s.rhPct !== undefined);
  const envDisplay = hasRh ? `${tempStr}°C · ${Math.round(s.rhPct)}%RH` : `${tempStr} °C`;
  const healthScore = Number(st.healthScore ?? 100);

  $('stripX').textContent = xStr;
  $('stripY').textContent = yStr;
  $('stripZ').textContent = zStr;
  const stEl = $('stripState');
  stEl.textContent = m.state;
  stEl.className = m.state === 'ESTOP' ? 'text-red' : (m.state === 'IDLE' ? 'text-green' : 'text-amber');

  $('hudXyz').textContent = `X ${xStr} | Y ${yStr} | Z ${zStr} mm`;
  $('hudPwrTemp').textContent = `激光 ${s.laserPower}% | ${envDisplay}`;

  $('valLaserPower').textContent = `${s.laserPower} %`;
  $('valDeviceStateTxt').textContent = m.state;
  const bAim = $('badgeUserAim');
  bAim.textContent = s.laserWeakLight ? '5%弱光开' : '弱光关';
  bAim.className = `badge-xs ${s.laserWeakLight ? 'warn' : ''}`;

  $('valLaserTemp').textContent = envDisplay;
  $('valCardZ').textContent = `Z ${zStr}mm`;
  const hb = $('valHealthBadge');
  hb.textContent = `SHT4x · 健康 ${healthScore}`;
  hb.className = `subcard-muted ${healthScore < 70 ? 'text-red' : (healthScore < 90 ? 'text-amber' : '')}`;

  const humBanner = $('humidityWarnBanner');
  const humWarn = Boolean(st.rulesState?.humidity_warn) || (hasRh && s.rhPct >= 70.0);
  if (humWarn && hasRh) {
    humBanner.textContent = `⚠ 当前湿度偏高 (${s.rhPct.toFixed(1)}%RH)，料板可能受潮，建议适当微调雕刻功率/速度`;
    humBanner.classList.remove('hidden');
  } else {
    humBanner.classList.add('hidden');
  }

  const bFan = $('badgeUserFan');
  bFan.textContent = s.fanOn ? '运行中' : '待机';
  bFan.className = `badge-xs ${s.fanOn ? 'ok' : ''}`;
  $('valFanText').textContent = s.fanOn ? '排烟风扇运行中' : '排烟待机关闭';

  const bOrg = $('badgeOrigin');
  bOrg.textContent = m.originValid ? '已回零' : '未回零';
  bOrg.className = `badge-xs ${m.originValid ? 'ok' : 'warn'}`;
  for (const [id, ok, tag] of [['chipXH', m.xHomed, 'XH'], ['chipYH', m.yHomed, 'YH'], ['chipZH', m.zHomed, 'ZH']]) {
    const el = $(id);
    el.textContent = ok ? `${tag}✓` : tag;
    el.className = `safety-chip ${ok ? 'ok' : ''}`;
  }

  if (reg.enabled && reg.polygon && reg.polygon.length >= 3) {
    const xs = reg.polygon.map((p) => p[0]);
    const ys = reg.polygon.map((p) => p[1]);
    $('badgeFence').textContent = '已启用';
    $('badgeFence').className = 'badge-xs ok';
    $('valCardFence').textContent = `${(Math.max(...xs) - Math.min(...xs)).toFixed(0)} × ${(Math.max(...ys) - Math.min(...ys)).toFixed(0)} mm`;
    canvas.setRegionPolygon(reg.polygon);
  } else {
    $('badgeFence').textContent = '全幅面';
    $('badgeFence').className = 'badge-xs';
    $('valCardFence').textContent = '280 × 180 mm';
    canvas.setRegionPolygon(null);
  }

  $('jobFilename').textContent = j.active ? j.filename : '当前无活动打印任务';
  $('jobElapsed').textContent = formatDurationHM(j.elapsedSec);
  $('jobProgressFill').style.width = `${j.active ? j.progress : 0}%`;
  $('jobProgressPct').textContent = `${j.active ? j.progress : 0}%`;
  $('jobRemaining').textContent = j.active && j.remainingSec > 0 ? `${Math.ceil(j.remainingSec / 60)}min` : '--min';
  $('jobLayers').textContent = `待打 ${st.queue.queued.length} · 历史 ${st.queue.history.length}`;
  $('jobEta').textContent = j.active ? (j.message || '加工中') : '等待管理员审核放行任务';

  const jState = $('jobStateText');
  if (m.state === 'ESTOP') { jState.textContent = '急停锁存'; jState.className = 'job-state-text text-red'; }
  else if (j.active && j.state === 'PAUSED') { jState.textContent = '已暂停'; jState.className = 'job-state-text text-amber'; }
  else if (j.active) { jState.textContent = '加工中'; jState.className = 'job-state-text text-green'; }
  else { jState.textContent = '空闲'; jState.className = 'job-state-text text-green'; }

  refreshZFocusPreview();
  canvas.updateTelemetry(m, s.laserPower);
}

/* ==================== 摄像头（只读） ==================== */

function switchViewport(view) {
  userState.activeView = view;
  $('btnViewCanvas').classList.toggle('active', view === 'canvas');
  $('btnViewCamera').classList.toggle('active', view === 'camera');
  $('paneViewCanvas').classList.toggle('active', view === 'canvas');
  $('paneViewCamera').classList.toggle('active', view === 'camera');
  $('viewportTitle').textContent = view === 'canvas' ? '2D 排版下单画布' : '实时摄像头（只读观看）';
  document.querySelectorAll('[data-canvas-only="1"]').forEach((el) => el.classList.toggle('hidden', view !== 'canvas'));
  if (view === 'canvas') canvas.resize();
}

let userH264Player = null;

function startUserMjpegFallback() {
  const img = $('cameraStreamImg');
  const video = $('cameraStreamVideo');
  const ph = $('cameraPlaceholder');
  const line = $('cameraStatusLine');
  if (video) video.classList.add('hidden');
  const url = api.buildCameraStreamUrl(userState.camMode);
  ph.classList.remove('hidden');
  img.classList.add('hidden');
  $('cameraStatusText').textContent = '正在连接机舱实时视频流…';
  line.textContent = `连接中：${userState.camMode === 'hd' ? '高清 2fps' : '流畅 10fps'}`;
  img.onload = () => {
    ph.classList.add('hidden');
    img.classList.remove('hidden');
    line.textContent = `实况监控中 (${userState.camMode === 'hd' ? '高清 2fps' : '流畅 10fps'})`;
  };
  img.onerror = () => {
    img.classList.add('hidden');
    ph.classList.remove('hidden');
    $('cameraStatusText').textContent = '上游实机摄像头暂未在线';
    $('cameraSubText').textContent = '当前尚未接入实机 RDK X5 摄像头视频流，待管理员上线接入后即可实时观看';
    line.textContent = '摄像头暂未接入或离线';
  };
  img.src = url;
}

function reloadCameraStream() {
  const img = $('cameraStreamImg');
  const video = $('cameraStreamVideo');
  const ph = $('cameraPlaceholder');
  const line = $('cameraStatusLine');
  if (userH264Player) userH264Player.stop();
  img.onload = null;
  img.onerror = null;
  img.removeAttribute('src');
  img.classList.add('hidden');
  if (video) video.classList.add('hidden');

  if (!userState.streamOn) {
    ph.classList.remove('hidden');
    $('cameraStatusText').textContent = '摄像头实况流已暂停';
    $('cameraSubText').textContent = '点击左上「开启实况流」实时查看加工台面画面（普通用户仅支持只读观看）';
    line.textContent = '摄像头流未启动 · 只读实时监控通道';
    return;
  }
  if (userState.status?.source === 'rdk_offline' || userState.status?.connection === 'offline') {
    ph.classList.remove('hidden');
    $('cameraStatusText').textContent = '当前真实机台已离线';
    $('cameraSubText').textContent = '设备已断开连接，上线后可重新开启实况监控';
    line.textContent = '设备已离线，视频流暂不可用';
    return;
  }

  if (video && window.location.protocol !== 'file:' && isH264MseSupported()) {
    if (!userH264Player) {
      userH264Player = new H264MsePlayer(video, {
        onReady: ({ mode }) => {
          ph.classList.add('hidden');
          img.classList.add('hidden');
          video.classList.remove('hidden');
          line.textContent = `H.264 低延迟监控中 (${mode === 'hd' ? '高清' : '流畅'})`;
        },
        onStats: ({ mode, kbps, fps, lagMs }) => {
          if (!userState.streamOn) return;
          line.textContent = `H.264 监控 (${mode === 'hd' ? '高清' : '流畅'}) · ${fps}fps · ${kbps} kbps · 缓冲 ${lagMs}ms`;
        },
        onFallback: () => {
          if (!userState.streamOn) return;
          startUserMjpegFallback();
        },
        onError: (msg) => {
          video.classList.add('hidden');
          ph.classList.remove('hidden');
          $('cameraStatusText').textContent = msg || '摄像头暂不可用';
          $('cameraSubText').textContent = '请切换至在线真实机台观看实况监控画面';
          line.textContent = msg || '摄像头暂不可用';
        },
      });
    }
    ph.classList.remove('hidden');
    $('cameraStatusText').textContent = '正在建立 H.264 低延迟监控流…';
    line.textContent = `连接 H.264 (${userState.camMode === 'hd' ? '高清' : '流畅'})…`;
    userH264Player.start(api.buildCameraWsUrl(userState.camMode), userState.camMode);
    return;
  }

  startUserMjpegFallback();
}

/* ==================== 导入文件 ==================== */

function handleImportRasterFiles(files) {
  const { preset } = getCurrentMaterialPreset();
  for (const file of files || []) {
    const url = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      canvas.addRasterImage(img, file.name.replace(/\.[^.]+$/, ''), 60, preset);
      setStatusMsg(`已导入位图：${file.name}`);
      URL.revokeObjectURL(url);
    };
    img.onerror = () => { showToast(`无法读取位图：${file.name}`, 'error'); URL.revokeObjectURL(url); };
    img.src = url;
  }
}

async function handleImportSvgFiles(files) {
  const { preset } = getCurrentMaterialPreset();
  for (const file of files || []) {
    const text = await file.text();
    const doc = new DOMParser().parseFromString(text, 'image/svg+xml');
    const paths = [];
    doc.querySelectorAll('rect,circle,ellipse,line,polygon,polyline').forEach((el) => {
      const tag = el.tagName.toLowerCase();
      if (tag === 'rect') {
        const x = Number(el.getAttribute('x') || 0), y = Number(el.getAttribute('y') || 0);
        const w = Number(el.getAttribute('width') || 0), h = Number(el.getAttribute('height') || 0);
        if (w > 0 && h > 0) paths.push({ closed: true, points: [[x, y], [x + w, y], [x + w, y + h], [x, y + h], [x, y]] });
      } else if (tag === 'circle' || tag === 'ellipse') {
        const cx = Number(el.getAttribute('cx') || 0), cy = Number(el.getAttribute('cy') || 0);
        const rx = Number(el.getAttribute(tag === 'circle' ? 'r' : 'rx') || 0);
        const ry = Number(el.getAttribute(tag === 'circle' ? 'r' : 'ry') || 0);
        if (rx > 0 && ry > 0) {
          const pts = [];
          for (let i = 0; i <= 36; i++) { const a = (i / 36) * Math.PI * 2; pts.push([cx + rx * Math.cos(a), cy + ry * Math.sin(a)]); }
          paths.push({ closed: true, points: pts });
        }
      } else if (tag === 'line') {
        paths.push({ closed: false, points: [[Number(el.getAttribute('x1') || 0), Number(el.getAttribute('y1') || 0)], [Number(el.getAttribute('x2') || 0), Number(el.getAttribute('y2') || 0)]] });
      } else if (tag === 'polygon' || tag === 'polyline') {
        const nums = (el.getAttribute('points') || '').trim().split(/[\s,]+/).map(Number);
        const pts = [];
        for (let i = 0; i + 1 < nums.length; i += 2) pts.push([nums[i], nums[i + 1]]);
        if (pts.length >= 2) {
          if (tag === 'polygon') pts.push([...pts[0]]);
          paths.push({ closed: tag === 'polygon', points: pts });
        }
      }
    });
    if (!paths.length) { showToast(`SVG 未解析出基础图元：${file.name}`, 'warn'); continue; }
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const p of paths) for (const [x, y] of p.points) { minX = Math.min(minX, x); minY = Math.min(minY, y); maxX = Math.max(maxX, x); maxY = Math.max(maxY, y); }
    const sw = Math.max(1, maxX - minX), sh = Math.max(1, maxY - minY);
    const scale = 60 / Math.max(sw, sh);
    const normPaths = paths.map((p) => ({ closed: p.closed, points: p.points.map(([x, y]) => [(x - minX) * scale, (y - minY) * scale]) }));
    canvas.addVectorObject({ name: file.name.replace(/\.svg$/i, ''), shapeKind: 'custom', w: sw * scale, h: sh * scale, paths: normPaths, matDefaults: preset });
    setStatusMsg(`已导入 SVG 矢量：${file.name}`);
  }
}

async function handleImportGcodeFile(file) {
  const { preset } = getCurrentMaterialPreset();
  const text = await file.text();
  const paths = [];
  let cur = [], cx = 0, cy = 0;
  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.split(';')[0].trim().toUpperCase();
    if (!line) continue;
    const xm = line.match(/X(-?\d+(?:\.\d+)?)/), ym = line.match(/Y(-?\d+(?:\.\d+)?)/);
    const nx = xm ? Number(xm[1]) : cx, ny = ym ? Number(ym[1]) : cy;
    if (line.startsWith('G0')) {
      if (cur.length >= 2) paths.push({ closed: false, points: cur });
      cur = [[nx, ny]];
    } else if (line.startsWith('G1')) {
      if (!cur.length) cur.push([cx, cy]);
      cur.push([nx, ny]);
    }
    cx = nx; cy = ny;
  }
  if (cur.length >= 2) paths.push({ closed: false, points: cur });
  if (!paths.length) { showToast('G-code 中未检测到有效 G1 加工轨迹', 'warn'); return; }
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const p of paths) for (const [x, y] of p.points) { minX = Math.min(minX, x); minY = Math.min(minY, y); maxX = Math.max(maxX, x); maxY = Math.max(maxY, y); }
  const w = Math.max(2, maxX - minX), h = Math.max(2, maxY - minY);
  const norm = paths.map((p) => ({ closed: false, points: p.points.map(([x, y]) => [x - minX, y - minY]) }));
  canvas.addVectorObject({ name: file.name.replace(/\.[^.]+$/, ''), shapeKind: 'custom', w, h, paths: norm, matDefaults: preset });
  setStatusMsg(`已导入 G-code 轨迹：${file.name}`);
}

/* ==================== 订单构建、提交与「我的订单」 ==================== */

function buildUserOrderPayload() {
  const mat = $('selMaterial').value;
  const th = Number($('inpThickness').value || 3.0);
  const zMode = $('selZMode').value;
  const defaultTitle = canvas.objects[0]?.name || '激光雕刻订单';
  const title = $('inpOrderTitle').value.trim() || defaultTitle;
  const notes = $('inpOrderNotes').value.trim();
  const objects = canvas.exportProjectObjects();
  const rasCnt = canvas.objects.filter((o) => o.kind === 'raster').length;
  const vecCnt = canvas.objects.filter((o) => o.kind === 'vector').length;
  const summaryParts = [];
  if (rasCnt) summaryParts.push(`位图×${rasCnt}`);
  if (vecCnt) summaryParts.push(`矢量×${vecCnt}`);

  const wantTl = Boolean($('chkUserTimelapse')?.checked);
  const autoDispatch = Boolean($('chkAutoDispatch')?.checked);
  const pendingNp = userState.pendingNameplate || null;
  return {
    device_id: autoDispatch ? '' : (api.selectedDeviceId || $('selDeviceId')?.value || ''),
    title,
    material: mat,
    thickness_mm: th,
    z_mode: zMode,
    notes,
    dispatch_mode: autoDispatch ? 'auto' : 'manual',
    product_sn: pendingNp?.product_sn || '',
    batch_no: pendingNp?.batch_no || '',
    object_count: objects.length,
    summary_text: `${summaryParts.join(' + ') || `${objects.length}个对象`} · ${mat} (${th.toFixed(1)}mm)${wantTl ? ' · 含延时追溯' : ''}`,
    preview_data_url: canvas.exportPreviewDataUrl(640),
    project: {
      name: `${title}.mtjob`,
      material: mat,
      product_sn: pendingNp?.product_sn || '',
      batch_no: pendingNp?.batch_no || '',
      timelapse_enabled: wantTl,
      timelapse_interval_s: 5,
      z_policy: { mode: zMode, thickness_mm: th, z_bed_mm: -56.0 },
      summary: {
        rasterCount: rasCnt * 160,
        vectorCount: canvas.objects.filter((o) => o.kind === 'vector').reduce((acc, o) => acc + (o.paths?.length || 1) * 16, 0),
      },
      objects,
    },
  };
}

function exportProjectJson() {
  const payload = buildUserOrderPayload();
  const blob = new Blob([JSON.stringify(payload.project, null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `${payload.title.replace(/[\\/:*?"<>|]/g, '_')}_mtlaser.json`;
  a.click();
  URL.revokeObjectURL(a.href);
  showToast('已导出本地排版工程 JSON');
}

async function exportSliceMtjob() {
  const btn = $('btnExportMtjob');
  const payload = buildUserOrderPayload();
  if (!payload.project?.objects?.length) {
    showToast('当前画布为空，请先添加图形或图片后再导出切片', 'warn');
    return;
  }
  const previewDid = payload.device_id || userState.apsRecommend?.recommended_device_id || api.selectedDeviceId || '';
  const origTxt = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    btn.textContent = '切片打包中…';
  }
  try {
    const { blob, filename, segments, rasterRows } = await api.exportSliceMtjobBlob({
      device_id: previewDid,
      name: payload.title,
      material: payload.material,
      thickness_mm: payload.thickness_mm,
      z_mode: payload.z_mode,
      region_polygon: canvas.regionPolygon,
      project: payload.project,
    });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    a.click();
    URL.revokeObjectURL(a.href);
    showToast(`已导出切片文件：${filename}（${rasterRows} 行光栅 / ${segments} 段矢量）`);
  } catch (err) {
    showToast(`导出切片失败：${err?.message || err}`, 'error');
  } finally {
    if (btn) {
      btn.textContent = origTxt || '导出切片 (.mtjob)';
      btn.disabled = !(canvas && canvas.objects.length > 0 && !$('btnExportProject').disabled);
    }
  }
}

async function submitPrintOrder() {
  const block = getOrderBlockInfo();
  if (block.blocked) {
    showToast(block.reason, 'error');
    return;
  }
  if (!canvas.objects.length) {
    showToast('请先在画布添加至少一个图形或位图', 'warn');
    return;
  }
  if (!canvas.lastValidation.ok) {
    showToast('当前排版存在越界对象，请调整至绿色安全围栏内', 'error');
    return;
  }
  const btn = $('btnSubmitOrder');
  btn.disabled = true;
  btn.textContent = '正在提交订单…';
  try {
    const payload = buildUserOrderPayload();
    const res = await api.createOrder(payload);
    if (res?.ok && res.order) {
      const dispTxt = res.order.dispatch_mode === 'auto' ? ` · ${res.order.dispatch_note || 'APS-Lite 智能派单'}` : '';
      showToast(`生产工单 ${res.order.order_id} 已提交（标识 ${res.order.product_handle}）${dispTxt}`);
      setStatusMsg(`工单已提交：${res.order.order_id}（${res.order.product_handle}），等待产线调度审批`);
      userState.pendingNameplate = null;
      $('inpOrderTitle').value = '';
      $('inpOrderNotes').value = '';
      await refreshMyOrders();
      switchUserTab('my-orders');
    } else {
      showToast(res?.error || '提交订单失败', 'error');
    }
  } catch (err) {
    showToast(`提交订单失败：${err.serverMessage || err.message}`, 'error');
  } finally {
    syncSubmitOrderGuard();
  }
}

function renderMyOrders() {
  const box = $('myOrdersList');
  const list = userState.orders || [];
  const pendCnt = list.filter((o) => o.status === 'pending').length;
  const badge = $('badgeMyOrdersPending');
  badge.textContent = String(pendCnt);
  badge.classList.toggle('zero', pendCnt === 0);

  if (!list.length) {
    box.innerHTML = '<div class="tree-empty">当前筛选条件下暂无订单</div>';
    return;
  }

  box.innerHTML = list.map((o) => {
    const st = ORDER_STATUS_META[o.status] || { label: o.status, cls: '' };
    const thumb = o.preview_data_url
      ? `<img class="order-thumb" src="${o.preview_data_url}" alt="预览" data-preview-order="${escapeHtml(o.order_id)}" />`
      : '<div class="order-thumb-empty">无预览图</div>';
    const reviewHtml = o.review_note
      ? `<div class="order-review-line ${o.status === 'rejected' ? 'rejected' : 'approved'}">审核意见（${escapeHtml(o.reviewed_by || '系统')}）：${escapeHtml(o.review_note)}</div>`
      : '';
    const notesHtml = o.notes ? `<div class="order-note-line">备注：${escapeHtml(o.notes)}</div>` : '';
    const tlBtnHtml = o.has_timelapse
      ? `<button class="btn-primary-sm" data-watch-timelapse="${escapeHtml(o.order_id)}">观看延时 MP4</button>`
      : '';
    const passBtnHtml = o.passport_url
      ? `<a class="btn-secondary-sm" href="${escapeHtml(o.passport_url)}" target="_blank" rel="noopener">数字护照</a>`
      : '';
    const snLineHtml = o.product_handle
      ? `<div class="iiot-sn-line">标识：${escapeHtml(o.product_handle)}${o.batch_no ? ` · ${escapeHtml(o.batch_no)}` : ''}${o.device_id ? ` · 工位 ${escapeHtml(o.device_id)}` : ''}</div>`
      : '';
    const dispLineHtml = o.dispatch_note
      ? `<div class="order-note-line">排产：${escapeHtml(o.dispatch_note)}</div>`
      : '';
    const actionsHtml = o.status === 'pending'
      ? `<div class="order-actions">
           ${passBtnHtml}
           <button class="btn-ghost-sm" data-preview-order="${escapeHtml(o.order_id)}">查看详情</button>
           <button class="btn-danger-sm" data-cancel-order="${escapeHtml(o.order_id)}">撤回工单</button>
         </div>`
      : `<div class="order-actions">
           ${passBtnHtml}
           ${tlBtnHtml}
           <button class="btn-ghost-sm" data-preview-order="${escapeHtml(o.order_id)}">查看详情</button>
         </div>`;

    return `
      <div class="order-card ${o.status}">
        <div class="order-card-top">
          ${thumb}
          <div class="order-meta">
            <div class="order-title-row">
              <span class="order-title" title="${escapeHtml(o.title)}">${escapeHtml(o.title)}</span>
              <span class="order-status-pill ${st.cls}">${st.label}</span>
            </div>
            <div class="order-sub">${escapeHtml(o.order_id)} · ${formatTimeShort(o.created_at)}</div>
            ${snLineHtml}
            <div class="order-sub">${escapeHtml(o.summary_text || `${o.material} (${o.thickness_mm}mm)`)}</div>
          </div>
        </div>
        ${dispLineHtml}
        ${notesHtml}
        ${reviewHtml}
        ${actionsHtml}
      </div>
    `;
  }).join('');
}

async function refreshMyOrders() {
  try {
    const res = await api.listOrders(userState.orderFilter);
    if (res?.ok) {
      userState.orders = res.orders || [];
      renderMyOrders();
    }
  } catch (err) {
    if (err?.status === 401) return;
  }
}

function openOrderTimelapse(orderId) {
  const o = userState.orders.find((x) => x.order_id === orderId);
  if (!o || !o.has_timelapse) {
    showToast('该订单暂未上传延时摄影视频', 'warn');
    return;
  }
  const url = o.timelapse_url || `/api/v1/orders/${encodeURIComponent(orderId)}/timelapse`;
  $('timelapsePlayerTitle').textContent = `作品加工延时摄影 — ${o.title}`;
  $('timelapsePlayerMeta').textContent = `订单号 ${o.order_id} · ${o.material} (${Number(o.thickness_mm || 0).toFixed(1)} mm) · 云端画廊自动回传`;
  $('btnDownloadOrderTl').href = `${url}?download=1`;
  const v = $('timelapseVideoEl');
  v.src = url;
  openModal('timelapsePlayerModal');
  v.play?.().catch(() => {});
}

function openOrderPreview(orderId) {
  const o = userState.orders.find((x) => x.order_id === orderId);
  if (!o) return;
  const st = ORDER_STATUS_META[o.status] || { label: o.status };
  $('orderPreviewTitle').textContent = `订单详情 — ${o.title}`;
  const img = $('orderPreviewImg');
  if (o.preview_data_url) {
    img.src = o.preview_data_url;
    img.classList.remove('hidden');
  } else {
    img.classList.add('hidden');
  }
  const meta = [
    ['订单编号', o.order_id],
    ['当前状态', st.label],
    ['料板材质', `${o.material} (${Number(o.thickness_mm).toFixed(1)} mm)`],
    ['对象摘要', o.summary_text || `${o.object_count} 个对象`],
    ['提交时间', formatTimeShort(o.created_at)],
    ['审核反馈', o.review_note || '等待管理员审核'],
  ];
  $('orderPreviewMeta').innerHTML = meta.map(([k, v]) => `<div class="info-item"><span>${escapeHtml(k)}</span><strong>${escapeHtml(v)}</strong></div>`).join('');
  openModal('orderPreviewModal');
}

function openDeviceInfoModal() {
  const st = userState.status;
  const m = st?.motion || {};
  const s = st?.settings || {};
  const reg = st?.calibration?.region || {};
  const rhTxt = (s.rhPct !== null && s.rhPct !== undefined) ? ` · 湿度 ${s.rhPct.toFixed(1)}%RH` : '';
  const items = [
    ['当前账号', `${userState.me?.display_name || userState.me?.username || '--'} (${userState.me?.role === 'admin' ? '管理员' : '普通用户'})`],
    ['设备标识', st?.deviceId || cfg.machine.deviceId],
    ['通信协议', (st?.protocol || api.activeSource || 'auto').toUpperCase()],
    ['健康评分', `${Number(st?.healthScore ?? 100)} / 100`],
    ['运行状态', m.state || 'IDLE'],
    ['实时坐标', `X ${(m.x ?? 0).toFixed(1)} · Y ${(m.y ?? 0).toFixed(1)} · Z ${(m.zMm ?? -53).toFixed(1)} mm`],
    ['回零状态', `XH=${m.xHomed ? 1 : 0} · YH=${m.yHomed ? 1 : 0} · ZH=${m.zHomed ? 1 : 0}`],
    ['舱内环境', `${s.tempC !== null && s.tempC !== undefined ? s.tempC.toFixed(1) : '--'} °C${rhTxt}`],
    ['空台面基准', '-56.0 mm（固定物理基准）'],
    ['安全围栏', reg.enabled ? `已启用 (${reg.polygon?.length || 4} 顶点)` : '全幅面 280×180 mm'],
  ];
  $('deviceInfoGrid').innerHTML = items.map(([k, v]) => `<div class="info-item"><span>${escapeHtml(k)}</span><strong>${escapeHtml(v)}</strong></div>`).join('');
  openModal('deviceInfoModal');
}

function switchUserTab(tab) {
  userState.activeTab = tab;
  document.querySelectorAll('#userTabNav .tab-btn').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  document.querySelectorAll('.tab-body .tab-pane').forEach((p) => p.classList.toggle('active', p.id === `pane-${tab}`));
  if (tab === 'my-orders') refreshMyOrders();
}

/* ==================== 轮询与事件绑定 ==================== */

let userPollInFlight = false;
let lastUserWsAt = 0;

async function refreshStatusOnce(forceHttp = false) {
  if (!forceHttp && api.ws && api.ws.readyState === WebSocket.OPEN && (Date.now() - lastUserWsAt) < 4000) {
    if (Date.now() - userState.lastDevicesFetchMs >= 8000) {
      refreshDevices();
    }
    return;
  }
  if (userPollInFlight) return;
  userPollInFlight = true;
  try {
    const st = await api.getDeviceStatus();
    renderStatus(st);
  } catch {
    renderConnectionBadge(userState.status);
  } finally {
    userPollInFlight = false;
  }
  if (Date.now() - userState.lastDevicesFetchMs >= 8000) {
    refreshDevices();
  }
}

function bindEvents() {
  document.addEventListener('click', (ev) => {
    if (!ev.target.closest('#presetMenuWrap')) $('presetDropdown').classList.add('hidden');
    if (!ev.target.closest('#quickShapeWrap')) $('quickShapeDropdown').classList.add('hidden');
  });

  $('selDeviceId').addEventListener('change', async () => {
    const nextId = $('selDeviceId').value;
    api.setSelectedDeviceId(nextId);
    syncSubmitOrderGuard();
    await refreshStatusOnce();
    if (userState.streamOn) reloadCameraStream();
    showToast(`已切换查看机台：${nextId || cfg.machine.deviceId}`);
  });

  $('btnSwitchAvailDevice').addEventListener('click', async () => {
    const avail = (userState.devices || []).find((d) => d.orderable && d.online);
    if (!avail) {
      showToast('当前暂无可用的在线正常机台', 'warn');
      return;
    }
    userState.qrLockedDeviceId = '';
    const qb = $('qrBindBadge');
    if (qb) qb.classList.add('hidden');
    api.setSelectedDeviceId(avail.device_id);
    const sel = $('selDeviceId');
    if (sel) sel.value = avail.device_id;
    syncSubmitOrderGuard();
    await refreshStatusOnce();
    showToast(`已切换至可用机台：${avail.name || avail.device_id}`);
  });

  $('btnHomeRefresh').addEventListener('click', async () => {
    await Promise.all([refreshDevices(), refreshStatusOnce(), refreshMyOrders()]);
    showToast('已刷新设备列表、状态与我的订单');
  });

  $('btnLogout').addEventListener('click', async () => {
    try { await api.logout(); } catch {}
    window.location.replace('/');
  });

  $('btnOpenDeviceInfo').addEventListener('click', openDeviceInfoModal);

  // 导入
  $('btnImportRaster').addEventListener('click', () => $('inpImportRaster').click());
  $('inpImportRaster').addEventListener('change', (ev) => { handleImportRasterFiles(ev.target.files); ev.target.value = ''; });
  $('inpImportSvg').addEventListener('change', (ev) => { handleImportSvgFiles(ev.target.files); ev.target.value = ''; });
  $('inpImportGcode').addEventListener('change', (ev) => { if (ev.target.files?.[0]) handleImportGcodeFile(ev.target.files[0]); ev.target.value = ''; });
  $('inpImportMtjob')?.addEventListener('change', (ev) => {
    const file = ev.target.files?.[0];
    if (file) openUserMtjobImportFlow(file);
    ev.target.value = '';
  });
  $('inpImportProject')?.addEventListener('change', async (ev) => {
    const file = ev.target.files?.[0];
    if (file) await handleUserImportProjectJson(file);
    ev.target.value = '';
  });
  $('btnPresetMenu').addEventListener('click', (ev) => { ev.stopPropagation(); $('presetDropdown').classList.toggle('hidden'); });
  $('actImportSvg').addEventListener('click', () => { $('presetDropdown').classList.add('hidden'); $('inpImportSvg').click(); });
  $('actImportGcode').addEventListener('click', () => { $('presetDropdown').classList.add('hidden'); $('inpImportGcode').click(); });
  $('actImportMtjob')?.addEventListener('click', () => { $('presetDropdown').classList.add('hidden'); $('inpImportMtjob')?.click(); });
  $('actImportProject')?.addEventListener('click', () => { $('presetDropdown').classList.add('hidden'); $('inpImportProject')?.click(); });

  // 视图切换与缩放
  $('btnViewCanvas').addEventListener('click', () => switchViewport('canvas'));
  $('btnViewCamera').addEventListener('click', () => switchViewport('camera'));
  $('btnSwitchToCanvasQuick').addEventListener('click', () => switchViewport('canvas'));
  $('btnToggleHud').addEventListener('click', () => {
    const on = !$('viewportHud').classList.contains('hidden');
    $('viewportHud').classList.toggle('hidden', on);
    $('btnToggleHud').classList.toggle('active', !on);
  });
  $('btnZoomIn').addEventListener('click', () => canvas.zoomBy(1.2));
  $('btnZoomOut').addEventListener('click', () => canvas.zoomBy(1 / 1.2));
  $('btnFitBed').addEventListener('click', () => canvas.fitBed());
  $('btnFullscreenViewport').addEventListener('click', () => {
    const card = document.querySelector('.card-viewport');
    if (!document.fullscreenElement) card.requestFullscreen?.();
    else document.exitFullscreen?.();
  });

  // 只读摄像头控制
  $('btnToggleStream').addEventListener('click', () => {
    userState.streamOn = !userState.streamOn;
    $('btnToggleStream').textContent = userState.streamOn ? '停止实况流' : '开启实况流';
    reloadCameraStream();
  });
  $('btnCamLive').addEventListener('click', () => {
    userState.camMode = 'live';
    $('btnCamLive').classList.add('active');
    $('btnCamHd').classList.remove('active');
    if (userState.streamOn) reloadCameraStream();
  });
  $('btnCamHd').addEventListener('click', () => {
    userState.camMode = 'hd';
    $('btnCamHd').classList.add('active');
    $('btnCamLive').classList.remove('active');
    if (userState.streamOn) reloadCameraStream();
  });
  $('btnReloadCamera').addEventListener('click', () => {
    userState.streamOn = true;
    $('btnToggleStream').textContent = '停止实况流';
    reloadCameraStream();
  });
  $('btnCaptureUnderlay').addEventListener('click', () => {
    const img = new Image();
    img.crossOrigin = 'anonymous';
    img.onload = () => {
      canvas.setUnderlayImage(img);
      switchViewport('canvas');
      showToast('已抓拍当前摄像头画面作为本地排版底图');
    };
    img.onerror = () => showToast('上游摄像头暂未在线，无法抓拍底图', 'warn');
    img.src = api.buildCameraSnapshotUrl();
  });

  // 几何变换与绘图工具条
  const applyTransform = () => {
    if (userState.syncingInputs) return;
    canvas.setSelectedGeometry({
      x: Number($('inpObjX').value),
      y: Number($('inpObjY').value),
      w: Number($('inpObjW').value),
      h: Number($('inpObjH').value),
      rotation: Number($('inpObjRot').value),
    });
  };
  for (const id of ['inpObjX', 'inpObjY', 'inpObjW', 'inpObjH', 'inpObjRot']) {
    $(id).addEventListener('change', applyTransform);
  }
  $('inpObjScale').addEventListener('change', () => {
    if (userState.syncingInputs) return;
    const sel = canvas.selectedObject();
    if (!sel) return;
    const k = Math.max(0.1, Number($('inpObjScale').value) || 1);
    canvas.setSelectedGeometry({ w: sel.baseW * k, h: sel.baseH * k });
  });

  document.querySelectorAll('#drawToolBar .draw-btn[data-tool]').forEach((b) => {
    b.addEventListener('click', () => canvas.setToolMode(b.dataset.tool));
  });
  $('btnUndo').addEventListener('click', () => canvas.undo());
  $('btnRedo').addEventListener('click', () => canvas.redo());

  $('btnQuickShape').addEventListener('click', (ev) => { ev.stopPropagation(); $('quickShapeDropdown').classList.toggle('hidden'); });
  document.querySelectorAll('#quickShapeDropdown [data-insert-shape]').forEach((b) => {
    b.addEventListener('click', () => {
      $('quickShapeDropdown').classList.add('hidden');
      const kind = b.dataset.insertShape;
      const w = Number(b.dataset.w), h = Number(b.dataset.h);
      const r = kind === 'round_rect' ? Number($('inpDrawRadius').value || 4) : 0;
      canvas.addVectorObject({
        name: `${b.textContent.split(' ')[0]}_${canvas.objects.length + 1}`,
        shapeKind: kind, w, h, cornerRadius: r,
        paths: buildShapeLocalPaths(kind, w, h, { cornerRadius: r, sides: Number($('inpDrawSides').value || 6) }),
        processType: $('selDrawProc').value,
        matDefaults: getCurrentMaterialPreset().preset,
      });
    });
  });

  $('selDrawProc').addEventListener('change', () => { canvas.drawProc = $('selDrawProc').value; });
  $('inpFhSmooth').addEventListener('change', () => { canvas.fhSmooth = Number($('inpFhSmooth').value || 2); });
  $('inpFhClose').addEventListener('change', () => { canvas.fhAutoCloseMm = Number($('inpFhClose').value || 3); });
  $('inpDrawRadius').addEventListener('change', () => { canvas.drawCornerRadius = Number($('inpDrawRadius').value || 4); });
  $('inpDrawSides').addEventListener('change', () => { canvas.drawPolySides = Number($('inpDrawSides').value || 6); });
  $('btnPolyFinishOpen').addEventListener('click', () => canvas.finishPolyline(false));
  $('btnPolyFinishClose').addEventListener('click', () => canvas.finishPolyline(true));
  $('btnPolyCancel').addEventListener('click', () => canvas.cancelDraft());

  // 图像加工快捷操作
  $('btnCropMode').addEventListener('click', () => {
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'raster') { showToast('请先选中一张位图再进入裁剪模式', 'warn'); return; }
    canvas.cropMode = !canvas.cropMode;
    $('btnCropMode').classList.toggle('active', canvas.cropMode);
    canvas.render();
  });
  $('btnResetCrop').addEventListener('click', () => {
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'raster') return;
    sel.cropBox = [0, 0, 1, 1];
    canvas.notifyChanged();
  });
  const imgConv = bindImageConvertModal({
    api,
    getCanvas: () => canvas,
    getMaterialPreset: getCurrentMaterialPreset,
    openModal,
    closeModal,
    showToast,
    setStatusMsg,
  });
  $('btnVectorize').addEventListener('click', () => imgConv.openConvert('vectorize'));
  $('btnCrossHatch').addEventListener('click', () => imgConv.openConvert('cross_hatch'));
  $('btnHybridComic').addEventListener('click', () => imgConv.openConvert('hybrid_comic'));

  // Tab 切换
  document.querySelectorAll('#userTabNav .tab-btn').forEach((b) => {
    b.addEventListener('click', () => switchUserTab(b.dataset.tab));
  });

  // 材质与对象树
  $('selMaterial').addEventListener('change', () => onMaterialChanged(true));
  $('btnApplyMatAll').addEventListener('click', () => {
    onMaterialChanged(true);
    showToast(`已将全部对象套用「${$('selMaterial').value}」建议参数`);
  });
  $('selZMode').addEventListener('change', refreshZFocusPreview);
  $('inpThickness').addEventListener('change', refreshZFocusPreview);

  $('objectTree').addEventListener('click', (ev) => {
    const chk = ev.target.closest('.tree-chk');
    if (chk) {
      const id = chk.dataset.chkId;
      if (chk.checked) userState.checkedObjectIds.add(id);
      else userState.checkedObjectIds.delete(id);
      updateObjActionButtons();
      return;
    }
    const gRow = ev.target.closest('[data-group-id]');
    if (gRow) { canvas.selectGroup(gRow.dataset.groupId); return; }
    const oRow = ev.target.closest('[data-obj-id]');
    if (oRow) canvas.selectObject(oRow.dataset.objId);
  });

  $('btnObjGroup').addEventListener('click', () => {
    if (userState.checkedObjectIds.size < 2) return;
    canvas.groupObjects([...userState.checkedObjectIds]);
    userState.checkedObjectIds.clear();
  });
  $('btnObjUngroup').addEventListener('click', () => canvas.ungroupActive());
  $('btnObjDup').addEventListener('click', () => canvas.duplicateSelected());
  $('btnObjDel').addEventListener('click', () => canvas.removeSelected());
  $('btnObjUp').addEventListener('click', () => canvas.moveSelectedOrder(-1));
  $('btnObjDown').addEventListener('click', () => canvas.moveSelectedOrder(1));
  $('btnObjClear').addEventListener('click', () => canvas.clearAll());

  $('btnGroupRename').addEventListener('click', () => {
    if (canvas.selectedGroupId) canvas.renameGroup(canvas.selectedGroupId, $('inpGroupName').value);
  });
  $('btnGroupUngroupInline').addEventListener('click', () => canvas.ungroupActive());
  $('groupMembersList').addEventListener('click', (ev) => {
    const b = ev.target.closest('[data-jump-obj]');
    if (b) canvas.selectObject(b.dataset.jumpObj);
  });
  $('btnGroupResetMat').addEventListener('click', () => {
    if (!canvas.selectedGroupId) return;
    const { preset } = getCurrentMaterialPreset();
    for (const m of canvas.getGroupMembers(canvas.selectedGroupId)) {
      if (m.kind === 'raster') { m.rasterParams.power = preset.raster_engrave.power; m.rasterParams.speed = preset.raster_engrave.speed; }
      else if (m.kind === 'vector') { const d = preset[m.processType] || preset.vector_engrave; Object.assign(m, d); }
    }
    canvas.notifyChanged();
  });
  $('btnRasBackGroup').addEventListener('click', () => { const o = canvas.selectedObject(); if (o?.groupId) canvas.selectGroup(o.groupId); });
  $('btnVecBackGroup').addEventListener('click', () => { const o = canvas.selectedObject(); if (o?.groupId) canvas.selectGroup(o.groupId); });

  // 位图参数
  const bindRas = () => {
    if (userState.syncingInputs) return;
    const o = canvas.selectedObject();
    if (!o || o.kind !== 'raster') return;
    const p = o.rasterParams;
    p.power = Number($('inpRasPower').value || 0);
    p.speed = Number($('inpRasSpeed').value || 30);
    p.mode = $('selRasMode').value;
    p.gamma = Number($('inpRasGamma').value || 1);
    p.dotGain = Number($('inpRasDotGain').value || 0);
    p.sharpen = Number($('inpRasSharpen').value || 0);
    p.preserveNativeRes = $('chkPreserveNativeRes').checked;
    p.islandMode = $('chkIslandMode').checked;
    p.lineInterval = Number($('inpLineInterval').value || 0.15);
    p.overscan = Number($('inpOverscan').value || 6);
    p.backlash = Number($('inpBacklash').value || 0);
    p.scanAxis = $('selScanAxis').value;
    p.bidirectional = $('selScanDir').value === 'bi';
    p.customLocked = true;
    o.cropBox = [
      Math.max(0, Math.min(0.95, Number($('inpCropL').value) / 100)),
      Math.max(0, Math.min(0.95, Number($('inpCropT').value) / 100)),
      Math.max(0.05, Math.min(1, Number($('inpCropR').value) / 100)),
      Math.max(0.05, Math.min(1, Number($('inpCropB').value) / 100)),
    ];
    canvas.notifyChanged();
  };
  for (const id of ['inpRasPower', 'inpRasSpeed', 'selRasMode', 'inpRasGamma', 'inpRasDotGain', 'inpRasSharpen', 'chkPreserveNativeRes', 'chkIslandMode', 'inpLineInterval', 'inpOverscan', 'inpBacklash', 'selScanAxis', 'selScanDir', 'inpCropL', 'inpCropT', 'inpCropR', 'inpCropB']) {
    $(id).addEventListener('change', bindRas);
  }
  $('btnRasResetMat').addEventListener('click', () => {
    const o = canvas.selectedObject();
    if (!o || o.kind !== 'raster') return;
    const { preset } = getCurrentMaterialPreset();
    o.rasterParams.power = preset.raster_engrave.power;
    o.rasterParams.speed = preset.raster_engrave.speed;
    o.rasterParams.customLocked = false;
    canvas.notifyChanged();
  });

  // 矢量参数
  document.querySelectorAll('#vecProcBtns .proc-btn').forEach((b) => {
    b.addEventListener('click', () => {
      const o = canvas.selectedObject();
      if (!o || o.kind !== 'vector') return;
      o.processType = b.dataset.proc;
      if (!o.customLocked) {
        const d = getCurrentMaterialPreset().preset[o.processType];
        if (d) { o.power = d.power; o.minPower = d.minPower; o.speed = d.speed; o.passes = d.passes; o.zStep = d.zStep; }
      }
      canvas.notifyChanged();
    });
  });
  const bindVec = () => {
    if (userState.syncingInputs) return;
    const o = canvas.selectedObject();
    if (!o || o.kind !== 'vector') return;
    o.power = Number($('inpVecPower').value || 0);
    o.minPower = Number($('inpVecMinPower').value || 0);
    o.speed = Number($('inpVecSpeed').value || 10);
    o.passes = Math.max(1, Number($('inpVecPasses').value || 1));
    o.zStep = Number($('inpVecZStep').value || 0);
    o.customLocked = $('chkVecCustomLock').checked;
    const nr = Number($('inpVecRadius').value || 0);
    if (o.shapeKind === 'round_rect' && nr !== o.cornerRadius) {
      o.cornerRadius = nr;
      o.paths = buildShapeLocalPaths('round_rect', o.w, o.h, { cornerRadius: nr });
    }
    canvas.notifyChanged();
  };
  for (const id of ['inpVecPower', 'inpVecMinPower', 'inpVecSpeed', 'inpVecPasses', 'inpVecZStep', 'chkVecCustomLock', 'inpVecRadius']) {
    $(id).addEventListener('change', bindVec);
  }
  $('btnVecResetMat').addEventListener('click', () => {
    const o = canvas.selectedObject();
    if (!o || o.kind !== 'vector') return;
    const d = getCurrentMaterialPreset().preset[o.processType];
    if (d) { o.power = d.power; o.minPower = d.minPower; o.speed = d.speed; o.passes = d.passes; o.zStep = d.zStep; o.customLocked = false; }
    canvas.notifyChanged();
  });
  $('btnVecClose').addEventListener('click', () => {
    const o = canvas.selectedObject();
    if (!o || o.kind !== 'vector') return;
    o.paths.forEach((p) => { p.closed = true; if (p.points.length >= 2) p.points.push([...p.points[0]]); });
    canvas.notifyChanged();
  });
  $('btnVecOpen').addEventListener('click', () => {
    const o = canvas.selectedObject();
    if (!o || o.kind !== 'vector') return;
    o.paths.forEach((p) => { p.closed = false; });
    canvas.notifyChanged();
  });
  $('btnVecSplit').addEventListener('click', () => {
    const o = canvas.selectedObject();
    if (!o || o.kind !== 'vector' || o.paths.length <= 1) { showToast('当前矢量对象仅包含单条笔画，无需拆分', 'warn'); return; }
    const { preset } = getCurrentMaterialPreset();
    o.paths.forEach((p, idx) => {
      canvas.addVectorObject({ name: `${o.name}_笔画${idx + 1}`, shapeKind: 'custom', x: o.x, y: o.y, w: o.w, h: o.h, paths: [p], processType: o.processType, matDefaults: preset });
    });
    showToast(`已拆分为 ${o.paths.length} 个独立笔画对象`);
  });

  const slicePreviewCtrl = bindSlicePreviewModal({
    api,
    openModal,
    closeModal,
    showToast,
    setStatusMsg,
  });

  async function arrayBufferToBase64(buf) {
    const bytes = new Uint8Array(buf);
    const chunkSize = 0x8000;
    let bin = '';
    for (let i = 0; i < bytes.length; i += chunkSize) {
      bin += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
    }
    return btoa(bin);
  }

  async function handleUserImportProjectJson(file) {
    try {
      const text = await file.text();
      const raw = JSON.parse(text);
      const proj = (raw && typeof raw.project === 'object') ? raw.project : raw;
      const items = Array.isArray(proj?.objects) ? proj.objects : [];
      if (!items.length) {
        showToast('工程文件不包含任何画布对象', 'warn');
        return;
      }
      if (proj.material && $('selMaterial')) {
        const opts = Array.from($('selMaterial').options).map((o) => o.value);
        if (opts.includes(proj.material)) $('selMaterial').value = proj.material;
      }
      if (proj.z_policy?.thickness_mm !== undefined && $('inpThickness')) {
        $('inpThickness').value = String(proj.z_policy.thickness_mm);
      }
      if (proj.name && $('inpOrderTitle') && !$('inpOrderTitle').value.trim()) {
        $('inpOrderTitle').value = String(proj.name).replace(/\.mtjob$/i, '');
      }
      await canvas.loadProjectObjects(items, getCurrentMaterialPreset().preset);
      switchViewport('canvas');
      canvas.fitBed();
      showToast(`已导入可调排版工程：${proj.name || file.name}（共 ${items.length} 层，可逐层自由调节参数）`);
      setStatusMsg(`已加载工程 ${proj.name || file.name}（${items.length} 个独立图层对象）`);
    } catch (err) {
      showToast(`导入工程 JSON 失败：${err?.message || err}`, 'error');
    }
  }

  function openUserMtjobImportFlow(file) {
    const autoDispatch = Boolean($('chkAutoDispatch')?.checked);
    const previewDid = autoDispatch
      ? (userState.apsRecommend?.recommended_device_id || api.selectedDeviceId || '')
      : (api.selectedDeviceId || $('selDeviceId')?.value || '');
    slicePreviewCtrl.openForMtjobFile(file, {
      role: 'user',
      deviceId: previewDid,
      onUserSubmit: async (mtjobFile, inspected, { title, notes, overrides }) => {
        const block = getOrderBlockInfo();
        if (block.blocked) {
          throw new Error(block.reason);
        }
        const buf = await mtjobFile.arrayBuffer();
        const mtjobB64 = await arrayBufferToBase64(buf);
        const meta = inspected?.meta || {};
        const wantTl = Boolean($('chkUserTimelapse')?.checked);
        const res = await api.createOrder({
          device_id: autoDispatch ? '' : (api.selectedDeviceId || $('selDeviceId')?.value || ''),
          dispatch_mode: autoDispatch ? 'auto' : 'manual',
          title,
          notes,
          material: meta.material || $('selMaterial')?.value || '3mm 椴木板',
          thickness_mm: Number(overrides?.thickness_mm ?? meta.thickness_mm ?? $('inpThickness')?.value ?? 3.0),
          z_mode: meta.z_mode || $('selZMode')?.value || 'manual_thickness',
          timelapse_enabled: wantTl,
          timelapse_interval_s: 5,
          preview_data_url: inspected?.burn_preview_data_url || '',
          mtjob_b64: mtjobB64,
          mtjob_filename: mtjobFile.name || `${title}.mtjob`,
          mtjob_overrides: overrides || null,
        });
        if (!res?.ok || !res.order) {
          throw new Error(res?.error || '提交切片打印订单失败');
        }
        const dispTxt = res.order.dispatch_mode === 'auto' ? ` · ${res.order.dispatch_note || 'APS-Lite 智能派单'}` : '';
        showToast(`切片工单 ${res.order.order_id} 已提交（标识 ${res.order.product_handle}）${dispTxt}`);
        setStatusMsg(`切片工单已提交：${res.order.order_id}，等待管理员审批直发`);
        await refreshMyOrders();
        switchUserTab('my-orders');
      },
    });
  }

  bindNameplateModal({
    api,
    canvas,
    getMaterialDefaults: () => getCurrentMaterialPreset().preset,
    showToast,
    onInsertMeta: (meta) => {
      userState.pendingNameplate = meta;
      if ($('inpOrderTitle') && !$('inpOrderTitle').value.trim()) {
        $('inpOrderTitle').value = meta.title || `工业铭牌_${meta.product_sn}`;
      }
      setStatusMsg(`已绑定产品标识 ${meta.product_handle}（批次 ${meta.batch_no}）`);
    },
  });

  async function refreshApsRecommendation(silent = false) {
    const hintEl = $('apsRecommendText');
    try {
      const rec = await api.getDispatchRecommend({ preferReal: true });
      userState.apsRecommend = rec;
      if (hintEl) {
        hintEl.textContent = rec?.ok
          ? rec.reason
          : (rec?.reason || '暂无可用健康工位');
      }
      syncSubmitOrderGuard();
      if (!silent && rec?.ok) showToast(rec.reason);
    } catch (err) {
      if (hintEl) hintEl.textContent = `寻优查询暂不可用：${err.serverMessage || err.message}`;
    }
  }
  $('chkAutoDispatch')?.addEventListener('change', () => {
    if ($('chkAutoDispatch').checked) {
      refreshApsRecommendation(false);
    } else {
      syncSubmitOrderGuard();
    }
  });
  $('btnRefreshDispatch')?.addEventListener('click', () => refreshApsRecommendation(false));
  refreshApsRecommendation(true);

  // 下单、切片预览 & 导出
  $('btnExportProject').addEventListener('click', exportProjectJson);
  $('btnExportMtjob')?.addEventListener('click', exportSliceMtjob);
  $('btnSlicePreview').addEventListener('click', () => {
    const payload = buildUserOrderPayload();
    const previewDid = payload.device_id || userState.apsRecommend?.recommended_device_id || api.selectedDeviceId || '';
    slicePreviewCtrl.openForProject(
      {
        device_id: previewDid,
        name: payload.title,
        material: payload.material,
        thickness_mm: payload.thickness_mm,
        z_mode: payload.z_mode,
        region_polygon: canvas.regionPolygon,
        project: payload.project,
      },
      `切片后图像预览 — ${payload.title}`
    );
  });
  $('btnSubmitOrder').addEventListener('click', submitPrintOrder);

  // 我的订单筛选与操作
  document.querySelectorAll('#userOrderFilterBar .filter-pill').forEach((p) => {
    p.addEventListener('click', () => {
      userState.orderFilter = p.dataset.orderStatus;
      document.querySelectorAll('#userOrderFilterBar .filter-pill').forEach((x) => x.classList.toggle('active', x === p));
      refreshMyOrders();
    });
  });
  $('btnRefreshMyOrders').addEventListener('click', refreshMyOrders);
  $('myOrdersList').addEventListener('click', async (ev) => {
    const tlBtn = ev.target.closest('[data-watch-timelapse]');
    if (tlBtn) { openOrderTimelapse(tlBtn.dataset.watchTimelapse); return; }
    const prevBtn = ev.target.closest('[data-preview-order]');
    if (prevBtn) { openOrderPreview(prevBtn.dataset.previewOrder); return; }
    const cancelBtn = ev.target.closest('[data-cancel-order]');
    if (cancelBtn) {
      const oid = cancelBtn.dataset.cancelOrder;
      try {
        await api.cancelOrder(oid);
        showToast(`已撤回订单 ${oid}`);
        await refreshMyOrders();
      } catch (err) {
        showToast(`撤回失败：${err.serverMessage || err.message}`, 'error');
      }
    }
  });

  // 弹窗关闭
  document.querySelectorAll('[data-close-modal]').forEach((b) => b.addEventListener('click', () => closeModal(b.dataset.closeModal)));
  document.querySelectorAll('.modal-backdrop').forEach((bg) => bg.addEventListener('click', (ev) => { if (ev.target === bg) closeModal(bg.id); }));
}

async function bootstrap() {
  try {
    const me = await api.getMe();
    if (!me?.ok || !me.user) {
      window.location.replace('/');
      return;
    }
    userState.me = me.user;
    $('userIdentityPill').textContent = `${me.user.role === 'admin' ? '管理员预览' : '用户'} · ${me.user.display_name || me.user.username}`;
    if (me.user.role === 'admin') {
      $('linkBackAdmin').classList.remove('hidden');
    }
  } catch (err) {
    if (err?.status === 401) {
      window.location.replace('/');
      return;
    }
  }

  initMaterialSelector();

  canvas = new WorkspaceCanvas2D($('bedCanvas'), cfg.machine, {
    getMatDefaults: () => getCurrentMaterialPreset().preset,
    onObjectsChanged: () => syncSelectedInspector(),
    onSelectionChanged: () => syncSelectedInspector(),
    onTransformChanged: () => syncTransformBar(),
    onHistoryChanged: (canUndo, canRedo) => {
      $('btnUndo').disabled = !canUndo;
      $('btnRedo').disabled = !canRedo;
    },
    onToolChanged: (mode) => {
      document.querySelectorAll('#drawToolBar .draw-btn[data-tool]').forEach((b) => b.classList.toggle('active', b.dataset.tool === mode));
      $('ctxFreehand').classList.toggle('hidden', mode !== 'freehand');
      $('ctxRoundRect').classList.toggle('hidden', mode !== 'round_rect');
      $('ctxPolyReg').classList.toggle('hidden', mode !== 'polygon_reg');
      $('ctxPolyline').classList.toggle('hidden', mode !== 'polyline');
    },
    onValidationChanged: (ok, res) => {
      const n = canvas ? canvas.objects.length : 0;
      const banner = $('oobBanner');
      banner.textContent = ok ? `√ ${res.summary}` : (n ? `× ${res.summary}（越界路径已标红，提交订单已锁定）` : res.summary);
      banner.className = `oob-banner ${ok ? 'ok' : (n ? 'err' : '')}`;
      $('btnExportProject').disabled = !ok;
      if ($('btnExportMtjob')) $('btnExportMtjob').disabled = !ok;
      $('btnSlicePreview').disabled = n === 0;
      syncSubmitOrderGuard();
      $('valCardSlice').textContent = n ? `${n} 对象 · ${ok ? '可下单' : '越界拦截'}` : '0 对象 · 空台面';
    },
  });

  // 识别「一机一码」URL 参数 ?device_id=... 并自动锁定对应机台
  const qrDid = new URLSearchParams(window.location.search).get('device_id')?.trim() || '';
  if (qrDid) {
    userState.qrLockedDeviceId = qrDid;
    api.setSelectedDeviceId(qrDid);
    const qb = $('qrBindBadge');
    if (qb) {
      qb.textContent = `扫码锁定 · ${qrDid}`;
      qb.classList.remove('hidden');
    }
    showToast(`已通过机身二维码自动绑定机台：${qrDid}`);
  }

  bindEvents();
  api.onTelemetryPush((norm) => {
    lastUserWsAt = Date.now();
    renderStatus(norm);
  });
  await refreshDevices();
  api.connectWebSocket();
  await Promise.all([refreshStatusOnce(true), refreshMyOrders()]);

  userState.pollTimer = setInterval(async () => {
    await refreshStatusOnce(false);
    if (userState.activeTab === 'my-orders') await refreshMyOrders();
  }, 2500);
}

bootstrap();
