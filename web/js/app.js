/**
 * MT Laser printer 远程网页控制台主应用逻辑（与 PC 桌面端 PcMainWindow 功能和 UI 同步）
 */
import { DeviceAPI } from './api.js?v=20261224c';
import { PROCESS_TAGS, WorkspaceCanvas2D, buildShapeLocalPaths } from './canvas.js?v=20261220b';
import { bindFaultDrillModal } from './fault_drill.js?v=20261224c';
import { bindIiotHubModal } from './iiot_hub_modal.js?v=20261224c';
import { bindSecurityDrillModal } from './security_drill.js?v=20261224c';
import { H264MsePlayer, isH264MseSupported } from './h264_player.js?v=20261220b';
import { bindImageConvertModal } from './image_convert.js?v=20261220b';
import { bindNameplateModal } from './nameplate.js?v=20261224c';
import { renderQrSvg } from './qr_svg.js?v=20261220e';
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

const appState = {
  me: null,
  status: null,
  activeView: 'canvas',
  activeTab: 'process',
  jogMode: 'step',
  stepMm: 5,
  manualRpm: 45,
  camMode: 'live',
  streamOn: false,
  selectedQueueId: null,
  orderFilter: 'all',
  orders: [],
  lastPendingCount: -1,
  previewOrderId: null,
  rejectOrderId: null,
  checkedObjectIds: new Set(),
  logs: [],
  iotEvents: [],
  lastUnackedEvents: -1,
  devices: [],
  lastDevicesFetchMs: 0,
  fotaReleases: [],
  fotaTasks: [],
  fotaPollTimer: null,
  pollTimer: null,
  holdTimer: null,
  syncingInputs: false,
};

let canvas = null;
let faultDrillCtrl = null;
let securityDrillCtrl = null;
let iiotHubCtrl = null;

/* ==================== 工具函数 ==================== */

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
  setTimeout(() => el.remove(), 2600);
}

function setStatusMsg(msg, level = 'INFO') {
  $('footerBar').textContent = msg;
  appendLog(level, msg);
}

function appendLog(level, msg) {
  const ts = new Date().toTimeString().slice(0, 8);
  appState.logs.push({ ts, level, msg });
  if (appState.logs.length > 80) appState.logs.shift();
  const box = $('systemLogList');
  if (!box) return;
  box.innerHTML = appState.logs.map((l) => (
    `<div class="log-item"><span class="log-ts">[${l.ts}]</span><span class="log-lv ${l.level}">[${l.level}]</span><span class="log-msg">${escapeHtml(l.msg)}</span></div>`
  )).join('');
  box.scrollTop = box.scrollHeight;
}

function getCurrentMaterialPreset() {
  const name = $('selMaterial').value || Object.keys(cfg.materialPresets)[0];
  return { name, preset: cfg.materialPresets[name] };
}

/* ==================== 弹窗管理 ==================== */

function openModal(id) { $(id)?.classList.remove('hidden'); }
function closeModal(id) {
  $(id)?.classList.add('hidden');
  if (id === 'fotaModal' && appState.fotaPollTimer) {
    clearInterval(appState.fotaPollTimer);
    appState.fotaPollTimer = null;
  }
}

function renderBridgeSummaryUI(b) {
  if (!b) return;
  const stEl = $('bridgeStatusBadge');
  const metaEl = $('bridgeMetaSummary');
  const mqttEl = $('mqttStatusBadge');
  const protoEl = $('bridgeProtocolSummary');
  if (stEl) {
    stEl.textContent = b.online ? '● RDK 实机主动在线' : '○ RDK 实机已离线';
    stEl.className = b.online ? 'text-green' : 'text-red';
  }
  if (metaEl) {
    metaEl.textContent = b.online
      ? `${b.device_id || 'RDK-X5'} (${b.lan_ip || '--'}) · 观看 ${b.camera_viewers || 0} 人`
      : '请确保 RDK 已启用 cloud_relay.json 主动连接';
  }
  if (mqttEl) {
    const mq = b.mqtt || {};
    if (mq.connected) {
      mqttEl.textContent = `● Broker 在线（${mq.online_count || 0} 台设备）`;
      mqttEl.className = 'text-green';
    } else if (mq.enabled) {
      mqttEl.textContent = `○ Broker 重连中${mq.last_error ? ` · ${mq.last_error}` : ''}`;
      mqttEl.className = 'text-amber';
    } else {
      mqttEl.textContent = '○ 未启用（仅 WSS 桥接）';
      mqttEl.className = '';
    }
  }
  if (protoEl) {
    const p = String(b.protocol || '').toLowerCase();
    protoEl.textContent = p === 'mqtt+wss'
      ? 'MQTT+WSS（控制/遥测走 MQTT，按需视频走 WSS）'
      : (p === 'mqtt' ? 'MQTT（物模型 + Shadow + LWT）' : (p === 'wss' ? 'WSS 反向桥接' : '已离线'));
  }
  if ($('cfgBridgeToken') && b.bridge_token) {
    $('cfgBridgeToken').value = b.bridge_token;
  }
}

async function openApiConfigModal() {
  const rt = api.getRuntimeConfig();
  $('cfgTransportMode').value = rt.transportMode;
  $('cfgPollMs').value = rt.pollIntervalMs;
  $('cfgApiBaseUrl').value = rt.apiBaseUrl;
  $('cfgWsUrl').value = rt.wsUrl;
  $('cfgCameraUrl').value = rt.cameraStreamUrl;
  $('cfgAuthToken').value = rt.authToken;
  $('cfgPairPin').value = '';
  try {
    const br = await api.getAdminBridge();
    if (br?.ok && br.bridge) renderBridgeSummaryUI(br.bridge);
  } catch {}
  if ($('cfgUpstreamBaseUrl')) {
    $('cfgUpstreamToken').value = '';
    try {
      const wh = await api.getAdminWebhook();
      if (wh?.ok && wh.webhook) renderWebhookConfigUI(wh.webhook);
    } catch {}
    try {
      const up = await api.getAdminUpstream();
      if (up?.ok && up.upstream) {
        $('cfgUpstreamBaseUrl').value = up.upstream.base_url || '';
        $('cfgUpstreamCameraUrl').value = up.upstream.camera_url || '';
        $('cfgUpstreamToken').placeholder = up.upstream.has_token ? '已保存服务端令牌（留空保持不变）' : '可选：输入上游 RDK Bearer Token';
      }
    } catch {}
  }
  openModal('apiConfigModal');
}

function renderWebhookConfigUI(w) {
  if (!w) return;
  $('cfgWebhookProvider').value = w.provider || 'wecom';
  $('cfgWebhookCooldown').value = Number(w.cooldown_s ?? 60);
  $('cfgWebhookEnabled').checked = Boolean(w.enabled);
  $('cfgWebhookOrder').checked = Boolean(w.notify_order ?? true);
  $('cfgWebhookAlarm').checked = Boolean(w.notify_alarm ?? true);
  $('cfgWebhookUrl').value = '';
  $('cfgWebhookUrl').placeholder = w.has_url
    ? `已保存（${w.url_masked || '已脱敏'}），留空保持不变`
    : '输入新的 https://... Webhook 地址';
  $('cfgWebhookMaskedHint').textContent = w.has_url
    ? `当前地址（脱敏）：${w.url_masked} · 状态：${w.enabled ? '已启用' : '未启用'}`
    : '当前尚未配置 Webhook 地址';
}

function renderIotEvents() {
  const box = $('iotEventsList');
  if (!box) return;
  const list = appState.iotEvents || [];
  if (!list.length) {
    box.innerHTML = '<div class="tree-empty">暂无设备告警或安全事件</div>';
    return;
  }
  box.innerHTML = list.map((ev) => {
    const sevLabel = ev.severity === 'critical' ? '严重' : (ev.severity === 'warn' ? '预警' : '通知');
    const sevCls = ev.severity === 'critical' ? 'err' : (ev.severity === 'warn' ? 'warn' : 'ok');
    const snapBtn = ev.has_snapshot
      ? `<button class="btn-ghost-sm" data-view-ev-snap="${ev.id}" data-ev-title="${escapeHtml(ev.title)}">查看抓拍</button>`
      : '';
    const ackBtn = ev.acked
      ? '<span class="badge-xs ok">已确认</span>'
      : `<button class="btn-secondary-sm" data-ack-ev="${ev.id}">确认告警</button>`;
    return `
      <div class="iot-event-item ${escapeHtml(ev.severity)} ${ev.acked ? 'acked' : ''}">
        <div class="iot-event-head">
          <span class="iot-event-title">[${sevLabel}] ${escapeHtml(ev.title)}</span>
          <span class="badge-xs ${sevCls}">${escapeHtml(ev.event_type)}</span>
        </div>
        <div class="iot-event-meta">${escapeHtml(ev.time_str || '')} · ${escapeHtml(ev.device_id || '云端')}</div>
        ${ev.detail ? `<div class="iot-event-detail">${escapeHtml(ev.detail)}</div>` : ''}
        <div class="iot-event-actions">${snapBtn}${ackBtn}</div>
      </div>
    `;
  }).join('');
}

async function refreshIotEvents() {
  try {
    const res = await api.listIotEvents({ limit: 40 });
    if (res?.ok) {
      appState.iotEvents = res.events || [];
      renderIotEvents();
      const b = $('badgeUnackedEvents');
      if (b && typeof res.unacked_count === 'number') {
        b.textContent = String(res.unacked_count);
        b.classList.toggle('zero', res.unacked_count === 0);
      }
    }
  } catch {}
}

function openDeviceInfoModal() {
  const st = appState.status;
  const rt = api.getRuntimeConfig();
  const m = st?.motion || {};
  const s = st?.settings || {};
  const reg = st?.calibration?.region || {};
  const eng = st?.rulesState?.energy || {};
  const rhTxt = (s.rhPct !== null && s.rhPct !== undefined) ? ` · 湿度 ${s.rhPct.toFixed(1)}%RH` : '';
  const items = [
    ['设备标识', st?.deviceId || cfg.machine.deviceId],
    ['通信协议', (st?.protocol || api.activeSource || 'auto').toUpperCase()],
    ['健康评分', `${Number(st?.healthScore ?? 100)} / 100`],
    ['后端端点', rt.apiBaseUrl || '同源 / 本地仿真'],
    ['链路模式', api.activeSource.toUpperCase()],
    ['实时坐标', `X ${(m.x ?? 0).toFixed(1)} · Y ${(m.y ?? 0).toFixed(1)} · Z ${(m.zMm ?? -53).toFixed(1)} mm`],
    ['回零状态', `XH=${m.xHomed ? 1 : 0} · YH=${m.yHomed ? 1 : 0} · ZH=${m.zHomed ? 1 : 0}`],
    ['舱内环境', `${s.tempC !== null && s.tempC !== undefined ? s.tempC.toFixed(1) : '--'} °C${rhTxt}`],
    ['三轴电流', `M1=${m.m1Ma ?? '--'} / M2=${m.m2Ma ?? '--'} / Z=${m.zMa ?? '--'} mA`],
    ['累计激光', `${Number(eng.total_laser_hours ?? 0).toFixed(2)} h · ${Number(eng.total_energy_wh ?? 0).toFixed(1)} Wh`],
    ['空台面基准', '-56.0 mm（固定物理基准）'],
    ['安全围栏', reg.enabled ? `已启用 (${reg.polygon?.length || 4} 顶点)` : '全幅面 280×180 mm'],
  ];
  $('deviceInfoGrid').innerHTML = items.map(([k, v]) => (
    `<div class="info-item"><span>${escapeHtml(k)}</span><strong>${escapeHtml(v)}</strong></div>`
  )).join('');
  openModal('deviceInfoModal');
}

/* ==================== 全局材料与 -56.0mm 焦面推算 ==================== */

function initMaterialSelector() {
  const sel = $('selMaterial');
  sel.innerHTML = Object.keys(cfg.materialPresets)
    .map((name) => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`)
    .join('');
  onMaterialChanged(false);
}

function refreshZFocusPreview() {
  const mode = $('selZMode').value;
  const h = appState.status?.calibration?.height || { z_bed_mm: -56.0, focal_offset_mm: 0.0, z_focus_mm: null };
  const zBed = -56.0; // 物理空台板基准固定 -56.0 mm
  const offset = Number(h.focal_offset_mm || 0);
  if (mode === 'manual_thickness') {
    const th = Number($('inpThickness').value || 0);
    const targetZ = Math.max(-56.0, Math.min(0.0, zBed + th + offset));
    const offTxt = Math.abs(offset) >= 0.01 ? ` + 偏置 ${offset > 0 ? '+' : ''}${offset.toFixed(1)}` : '';
    $('lblZFocusPreview').textContent = `推算焦面：空台面 ${zBed.toFixed(1)} + 板厚 ${th.toFixed(1)}${offTxt} = Z ${targetZ.toFixed(2)} mm（打印前自动就位）`;
  } else if (h.z_focus_mm !== null && h.z_focus_mm !== undefined) {
    $('lblZFocusPreview').textContent = `沿用手动焦面：Z ${Number(h.z_focus_mm).toFixed(2)} mm（打印前自动就位）`;
  } else {
    $('lblZFocusPreview').textContent = '沿用手动焦面：未锁存（打印前保持当前 Z 位置）';
  }
}

function onMaterialChanged(updateUnboundObjects = true) {
  const { name, preset } = getCurrentMaterialPreset();
  if (!preset) return;
  $('inpThickness').value = preset.thicknessMm.toFixed(1);
  refreshZFocusPreview();
  const r = preset.raster_engrave, v = preset.vector_engrave, c = preset.through_cut;
  $('lblMatRef').textContent =
    `建议参考（${name}，无功率上限截断）：光栅 ${r.power}‰·${r.speed}mm/s | 线雕 ${v.power}‰·${v.speed}mm/s | 切割 ${c.power}‰·${c.speed}mm/s·${c.passes}遍`;

  if (updateUnboundObjects && canvas) {
    for (const o of canvas.objects) {
      if (o.kind === 'vector' && !o.customLocked) {
        const d = preset[o.processType] || preset.vector_engrave;
        o.power = d.power; o.speed = d.speed; o.minPower = d.minPower; o.passes = d.passes; o.zStep = d.zStep;
      } else if (o.kind === 'raster' && !o.rasterParams.customLocked) {
        o.rasterParams.power = preset.raster_engrave.power;
        o.rasterParams.speed = preset.raster_engrave.speed;
      }
    }
    syncObjectTree();
    syncSelectedInspector();
  }
}

/* ==================== 对象组合树 & 分对象参数面板同步 ==================== */

function formatObjectSummary(o) {
  if (o.kind === 'raster') {
    const rp = o.rasterParams;
    return `[光栅] ${o.name} · ${rp.power}‰·${rp.speed}mm/s (${o.w.toFixed(0)}×${o.h.toFixed(0)})`;
  }
  if (o.kind === 'preset') {
    const pp = o.presetParams;
    return `[标尺] ${o.name} · ${pp.power}‰·${pp.scanAxis.toUpperCase()}`;
  }
  const tag = PROCESS_TAGS[o.processType] || '矢量';
  return `[${tag}] ${o.name} · ${o.power}‰·${o.speed}mm/s${o.passes > 1 ? `·${o.passes}遍` : ''} (${o.w.toFixed(0)}×${o.h.toFixed(0)})`;
}

function syncObjectTree() {
  const tree = $('objectTree');
  const objs = canvas.objects;
  $('lblObjCount').textContent = `${objs.length} 对象`;
  if (!objs.length) {
    tree.innerHTML = '<div class="tree-empty">画布暂无对象，可导入位图 / SVG 或在左侧绘图</div>';
    updateObjActionButtons();
    return;
  }

  const renderedGroups = new Set();
  const rows = [];
  for (const o of objs) {
    if (o.groupId) {
      if (renderedGroups.has(o.groupId)) continue;
      renderedGroups.add(o.groupId);
      const members = canvas.getGroupMembers(o.groupId);
      const gSelected = canvas.selectedGroupId === o.groupId;
      rows.push(
        `<div class="tree-node ${gSelected ? 'selected' : ''}" data-select-group="${escapeHtml(o.groupId)}">
          <span class="tree-node-text">[组合 · ${members.length}层] ${escapeHtml(o.groupName || '组合')}</span>
        </div>`
      );
      for (const m of members) {
        const mSel = !canvas.selectedGroupId && canvas.selectedId === m.id;
        rows.push(
          `<div class="tree-node child ${mSel ? 'selected' : ''}" data-select-obj="${escapeHtml(m.id)}">
            <input type="checkbox" data-chk-obj="${escapeHtml(m.id)}" ${appState.checkedObjectIds.has(m.id) ? 'checked' : ''} />
            <span class="tree-node-text">${escapeHtml(formatObjectSummary(m))}</span>
          </div>`
        );
      }
    } else {
      const sel = !canvas.selectedGroupId && canvas.selectedId === o.id;
      rows.push(
        `<div class="tree-node ${sel ? 'selected' : ''}" data-select-obj="${escapeHtml(o.id)}">
          <input type="checkbox" data-chk-obj="${escapeHtml(o.id)}" ${appState.checkedObjectIds.has(o.id) ? 'checked' : ''} />
          <span class="tree-node-text">${escapeHtml(formatObjectSummary(o))}</span>
        </div>`
      );
    }
  }
  tree.innerHTML = rows.join('');
  updateObjActionButtons();
}

function updateObjActionButtons() {
  const hasSel = Boolean(canvas.selectedId || canvas.selectedGroupId);
  const inGroup = Boolean(canvas.selectedGroupId || canvas.selectedObject()?.groupId);
  const canGroup = appState.checkedObjectIds.size >= 2 || (!inGroup && canvas.objects.length >= 2);
  $('btnObjGroup').disabled = !canGroup;
  $('btnObjUngroup').disabled = !inGroup;
  $('btnObjDup').disabled = !hasSel;
  $('btnObjDel').disabled = !hasSel;
  $('btnObjUp').disabled = !hasSel;
  $('btnObjDown').disabled = !hasSel;
}

function syncTransformBar() {
  const b = canvas.getSelectionBounds();
  const sel = canvas.selectedObject();
  appState.syncingInputs = true;
  if (b) {
    $('inpObjX').value = b.x0.toFixed(1);
    $('inpObjY').value = b.y0.toFixed(1);
    $('inpObjW').value = b.w.toFixed(1);
    $('inpObjH').value = b.h.toFixed(1);
    $('inpObjScale').value = sel ? (sel.w / Math.max(1, sel.baseW)).toFixed(2) : '1.00';
    $('inpObjRot').value = sel ? Math.round(sel.rotation || 0) : 0;
  }
  const isRaster = Boolean(!canvas.selectedGroupId && sel && sel.kind === 'raster');
  $('btnVectorize').disabled = !isRaster;
  $('btnCrossHatch').disabled = !isRaster;
  $('btnHybridComic').disabled = !isRaster;
  $('btnCropMode').classList.toggle('active', Boolean(canvas.cropMode));
  appState.syncingInputs = false;
}

function setParamPage(pageId, title) {
  $('lblObjParamTitle').textContent = title;
  document.querySelectorAll('.obj-param-page').forEach((p) => p.classList.toggle('active', p.id === pageId));
}

function syncSelectedInspector() {
  syncTransformBar();
  syncObjectTree();

  if (canvas.selectedGroupId) {
    const members = canvas.getGroupMembers(canvas.selectedGroupId);
    if (members.length >= 2) {
      const gname = members[0].groupName || '组合';
      setParamPage('objPageGroup', `组合整体：${gname}（${members.length} 层 · 拖动联动）`);
      $('inpGroupName').value = gname;
      $('groupMembersList').innerHTML = members.map((m) => (
        `<div class="group-member-row">
          <span>${escapeHtml(formatObjectSummary(m))}</span>
          <button class="btn-ghost-sm" data-focus-member="${escapeHtml(m.id)}">调参 →</button>
        </div>`
      )).join('');
      return;
    }
  }

  const sel = canvas.selectedObject();
  if (!sel) {
    setParamPage('objPageEmpty', '对象打印参数（分对象独立设置）');
    return;
  }

  appState.syncingInputs = true;
  if (sel.kind === 'raster') {
    setParamPage('objPageRaster', `位图对象参数：${sel.name}`);
    const rp = sel.rasterParams;
    $('rasGroupBar').classList.toggle('hidden', !sel.groupId);
    if (sel.groupId) $('rasGroupBarText').textContent = `所属组合：${sel.groupName || '组合'}`;
    $('inpRasPower').value = rp.power;
    $('inpRasSpeed').value = rp.speed;
    $('selRasMode').value = rp.mode;
    $('inpRasGamma').value = rp.gamma.toFixed(2);
    $('inpRasDotGain').value = rp.dotGain;
    $('inpRasSharpen').value = rp.sharpen.toFixed(1);
    $('chkPreserveNativeRes').checked = rp.preserveNativeRes;
    $('chkIslandMode').checked = rp.islandMode;
    $('inpLineInterval').value = rp.lineInterval.toFixed(2);
    $('inpOverscan').value = rp.overscan.toFixed(1);
    $('inpBacklash').value = rp.backlash.toFixed(2);
    $('selScanAxis').value = rp.scanAxis;
    $('selScanDir').value = rp.bidirectional ? 'bi' : 'uni';
    $('rasGhostHint').classList.toggle('hidden', !(rp.bidirectional && rp.backlash <= 0.001));
    const [cl, ct, cr, cb] = sel.cropBox;
    $('inpCropL').value = Math.round(cl * 100);
    $('inpCropT').value = Math.round(ct * 100);
    $('inpCropR').value = Math.round(cr * 100);
    $('inpCropB').value = Math.round(cb * 100);
    const dpi = sel.srcW > 0 ? Math.round((sel.srcW * (cr - cl)) / (sel.w / 25.4)) : 0;
    $('lblResInfo').textContent = `原图：${sel.srcW}×${sel.srcH} px · 有效输出约 ${dpi} DPI`;
  } else if (sel.kind === 'vector') {
    setParamPage('objPageVector', `矢量工艺参数：${sel.name}`);
    $('vecGroupBar').classList.toggle('hidden', !sel.groupId);
    if (sel.groupId) $('vecGroupBarText').textContent = `所属组合：${sel.groupName || '组合'}`;
    document.querySelectorAll('#vecProcBtns .proc-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.proc === sel.processType);
    });
    $('inpVecPower').value = sel.power;
    $('inpVecMinPower').value = sel.minPower;
    $('inpVecSpeed').value = sel.speed.toFixed(1);
    $('inpVecPasses').value = sel.passes;
    $('inpVecZStep').value = sel.zStep.toFixed(1);
    $('chkVecCustomLock').checked = sel.customLocked;
    $('inpVecRadius').value = (sel.cornerRadius || 0).toFixed(1);
    $('lblVecSummary').textContent =
      `生效参数（${sel.customLocked ? '自定义锁定' : '跟随料板建议'}）：${PROCESS_TAGS[sel.processType] || '矢量'} · ${sel.power}‰ · ${sel.speed}mm/s · ${sel.passes}遍`;
  } else if (sel.kind === 'preset') {
    setParamPage('objPagePreset', `双向对齐标尺参数：${sel.name}`);
    const pp = sel.presetParams;
    $('inpPresetPower').value = pp.power;
    $('inpPresetSpeed').value = pp.speed;
    $('inpPresetOverscan').value = pp.overscan;
    $('selPresetAxis').value = pp.scanAxis;
  }
  appState.syncingInputs = false;
}

/* ==================== 状态渲染（顶栏 / HUD / 左下任务 / 右上 2×3 / 队列 / 诊断） ==================== */

function formatDeviceOptionLabel(d) {
  const fStatus = d.fleet_status || (d.online ? 'normal' : 'offline');
  const dot = fStatus === 'maintenance' ? '▲' : (d.online ? '●' : '○');
  const label = d.fleet_label || (fStatus === 'maintenance' ? '异常待维修' : (d.online ? '正常' : '离线'));
  return `${dot} ${d.device_id} [${label}]`;
}

function renderDeviceSelector(devices, defaultId = '') {
  const sel = $('selDeviceId');
  if (!sel) return;
  if (!Array.isArray(devices) || !devices.length) {
    const fallbackId = appState.status?.deviceId || cfg.machine.deviceId;
    sel.innerHTML = `<option value="">${escapeHtml(fallbackId)}</option>`;
    return;
  }
  let target = api.selectedDeviceId;
  if (!target || !devices.some((d) => d.device_id === target)) {
    target = defaultId && devices.some((d) => d.device_id === defaultId) ? defaultId : devices[0].device_id;
    api.setSelectedDeviceId(target);
  }
  sel.innerHTML = devices.map((d) => (
    `<option value="${escapeHtml(d.device_id)}">${escapeHtml(formatDeviceOptionLabel(d))}</option>`
  )).join('');
  sel.value = target;
}

async function refreshDevices() {
  appState.lastDevicesFetchMs = Date.now();
  try {
    const res = await api.listDevices();
    if (res?.ok) {
      appState.devices = res.devices || [];
      appState.demoFleetEnabled = Boolean(res.demo_fleet_enabled);
      const demoBtn = $('btnAdminDemoFleet');
      if (demoBtn) {
        demoBtn.textContent = appState.demoFleetEnabled ? '产线集群仿真：开 (4台)' : '产线集群仿真：关';
        demoBtn.classList.toggle('demo-on', appState.demoFleetEnabled);
      }
      const opsBtn = $('btnOpsMenu');
      if (opsBtn) {
        opsBtn.classList.toggle('demo-on', appState.demoFleetEnabled);
      }
      renderDeviceSelector(appState.devices, res.default_device_id || '');
      faultDrillCtrl?.syncActiveDrills(res.active_fault_drills || {});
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
    badge.textContent = '已离线';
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
      badge.textContent = '已离线';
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
  } else if (api.activeSource === 'ws') {
    dot.classList.add('online');
    badge.classList.add('online');
    badge.textContent = `WS 实时${tempTxt}`;
  } else if (api.activeSource === 'rest') {
    dot.classList.add('online');
    badge.classList.add('online');
    badge.textContent = `已连接${tempTxt}`;
  } else if (api.activeSource === 'mock') {
    dot.classList.add('mock');
    badge.classList.add('warn');
    badge.textContent = `仿真模式${tempTxt}`;
  } else {
    dot.classList.add('offline');
    badge.classList.add('error');
    badge.textContent = '未连接';
  }
}

function renderStatus(st) {
  if (!st) return;
  const prevSource = appState.status?.source;
  const prevConn = appState.status?.connection;
  appState.status = st;
  const m = st.motion;
  const s = st.settings;
  const j = st.job;
  const reg = st.calibration?.region || {};

  // 一旦在线/离线状态发生跳变，立即同步刷新顶部机台下拉列表，无需等待 5 秒轮询间隔
  if (prevSource && (prevSource !== st.source || prevConn !== st.connection)) {
    refreshDevices();
    if ((st.source === 'rdk_offline' || st.connection === 'offline') && appState.streamOn) {
      reloadCameraStream();
    }
  }

  if (!appState.devices.length) {
    const sel = $('selDeviceId');
    if (sel && sel.options.length <= 1) {
      sel.innerHTML = `<option value="">${escapeHtml(st.deviceId || cfg.machine.deviceId)}</option>`;
    }
  }
  renderConnectionBadge(st);

  const xStr = m.x.toFixed(1);
  const yStr = m.y.toFixed(1);
  const zStr = m.zMm.toFixed(1);
  const tempStr = (s.tempC !== null && s.tempC !== undefined) ? s.tempC.toFixed(1) : '--';
  const hasRh = (s.rhPct !== null && s.rhPct !== undefined);
  const rhStr = hasRh ? `${Math.round(s.rhPct)}%RH` : '';
  const envDisplay = hasRh ? `${tempStr}°C · ${rhStr}` : `${tempStr} °C`;
  const healthScore = Number(st.healthScore ?? 100);

  // 顶栏遥测条 + 画布 HUD
  $('stripX').textContent = xStr;
  $('stripY').textContent = yStr;
  $('stripZ').textContent = zStr;
  const stEl = $('stripState');
  stEl.textContent = m.state;
  stEl.className = m.state === 'ESTOP' ? 'text-red' : (m.state === 'IDLE' ? 'text-green' : 'text-amber');

  $('hudXyz').textContent = `X ${xStr} | Y ${yStr} | Z ${zStr} mm`;
  $('hudPwrTemp').textContent = `激光 ${s.laserPower}% | ${envDisplay}`;

  // 右上 2×3 实时子卡片
  $('valLaserPower').textContent = `${s.laserPower} %`;
  $('chkWeakLight').checked = s.laserWeakLight;
  $('valWeakLightTxt').textContent = s.laserWeakLight ? '5%弱光 开' : '5%弱光 关';

  $('valLaserTemp').textContent = envDisplay;
  $('valCardZ').textContent = `Z ${zStr}mm`;
  const hb = $('valHealthBadge');
  hb.textContent = `SHT4x · 健康 ${healthScore}`;
  hb.className = `subcard-muted ${healthScore < 70 ? 'text-red' : (healthScore < 90 ? 'text-amber' : '')}`;

  const humBanner = $('humidityWarnBanner');
  const humWarn = Boolean(st.rulesState?.humidity_warn) || (hasRh && s.rhPct >= 70.0);
  if (humWarn && hasRh) {
    humBanner.textContent = `⚠ 当前舱内湿度偏高 (${s.rhPct.toFixed(1)}%RH)，木板/纸板易受潮，建议适当提高功率或微调雕刻速度`;
    humBanner.classList.remove('hidden');
  } else {
    humBanner.classList.add('hidden');
  }

  $('chkFan').checked = s.fanOn;
  $('valFanText').textContent = s.fanOn ? '排烟运行中' : '排烟待机关闭';

  const bOrg = $('badgeOrigin');
  bOrg.textContent = m.originValid ? '已回零' : '未回零';
  bOrg.className = `badge-xs ${m.originValid ? 'ok' : 'warn'}`;
  for (const [id, ok, tag] of [['chipXH', m.xHomed, 'XH'], ['chipYH', m.yHomed, 'YH'], ['chipZH', m.zHomed, 'ZH']]) {
    const el = $(id);
    el.textContent = ok ? `${tag}✓` : tag;
    el.className = `safety-chip ${ok ? 'ok' : ''}`;
  }

  // 安全围栏卡片与 XYZ 页同步
  if (reg.enabled && reg.polygon && reg.polygon.length >= 3) {
    const xs = reg.polygon.map((p) => p[0]);
    const ys = reg.polygon.map((p) => p[1]);
    const w = Math.max(...xs) - Math.min(...xs);
    const h = Math.max(...ys) - Math.min(...ys);
    $('badgeFence').textContent = '已启用';
    $('badgeFence').className = 'badge-xs ok';
    $('valCardFence').textContent = `${w.toFixed(0)} × ${h.toFixed(0)} mm`;
    if (!canvas.fenceEditMode) {
      syncRegionSpinners(reg.polygon);
      canvas.setRegionPolygon(reg.polygon);
    }
  } else {
    $('badgeFence').textContent = '全幅面';
    $('badgeFence').className = 'badge-xs';
    $('valCardFence').textContent = '280 × 180 mm';
    if (!canvas.fenceEditMode) canvas.setRegionPolygon(null);
  }

  // 左下「当前打印」卡片
  $('jobFilename').textContent = j.active ? j.filename : '当前无活动打印任务';
  $('jobElapsed').textContent = formatDurationHM(j.elapsedSec);
  $('jobProgressFill').style.width = `${j.active ? j.progress : 0}%`;
  $('jobProgressPct').textContent = `${j.active ? j.progress : 0}%`;
  $('jobRemaining').textContent = j.active && j.remainingSec > 0 ? `${Math.ceil(j.remainingSec / 60)}min` : '--min';
  $('jobLayers').textContent = `待打 ${st.queue.queued.length} · 历史 ${st.queue.history.length}`;
  $('jobEta').textContent = j.active ? (j.message || '加工中') : '等待队列任务';

  const jState = $('jobStateText');
  if (m.state === 'ESTOP') { jState.textContent = '急停锁存'; jState.className = 'job-state-text text-red'; }
  else if (j.active && j.state === 'PAUSED') { jState.textContent = '已暂停'; jState.className = 'job-state-text text-amber'; }
  else if (j.active) { jState.textContent = '加工中'; jState.className = 'job-state-text text-green'; }
  else { jState.textContent = '空闲'; jState.className = 'job-state-text text-green'; }

  // Tab 2 XYZ 摘要
  $('xyzPosSummary').textContent = `坐标：X ${xStr}  Y ${yStr}  Z ${zStr} mm`;
  $('xyzFlagsSummary').textContent = `连接:${api.activeSource} · 回零 X:${m.xHomed ? 1 : 0} Y:${m.yHomed ? 1 : 0} Z:${m.zHomed ? 1 : 0} · 风扇:${s.fanOn ? '开' : '关'} · 弱光:${s.laserWeakLight ? '开' : '关'} · 温度:${tempStr}°C`;
  $('btnXyzFan').textContent = `排烟风扇：${s.fanOn ? '开' : '关'}`;
  $('btnXyzFan').classList.toggle('active', s.fanOn);
  $('btnXyzAim').textContent = `5% 弱光：${s.laserWeakLight ? '开' : '关'}`;
  $('btnXyzAim').classList.toggle('active', s.laserWeakLight);
  $('btnCamAim').textContent = s.laserWeakLight ? '5% 瞄准关' : '5% 瞄准开';
  $('btnCamAim').classList.toggle('active', s.laserWeakLight);

  // Tab 3 队列与历史
  renderQueueList(st.queue);

  // 若远程 FOTA 弹窗正处于打开态，随每一次实时状态推送即时刷新安全联锁与按钮禁用态
  if (!$('fotaModal')?.classList.contains('hidden')) {
    updateFotaSafetyBanner();
  }

  // Tab 4 硬件诊断摘要与实时三轴电流
  $('diagConnVal').textContent = `${st.connection} (${m.state}) · 健康 ${healthScore}`;
  $('diagEndpointVal').textContent = st.source === 'rdk_bridge'
    ? 'RDK 主动出站桥接 (实机在线)'
    : (st.source === 'rdk_upstream' ? '云端桥接 RDK 实机' : (api.getRuntimeConfig().apiBaseUrl || '云端服务 / 仿真兜底'));
  $('diagCoordVal').textContent = `X ${xStr} / Y ${yStr} / Z ${zStr} mm`;
  if (m.rawFrame) $('rawTelemetryLine').textContent = m.rawFrame;
  renderMotorsLive(m, st.rulesState?.motors || {});

  // 端侧 AI 视觉安全演练状态刷新（实时火灾检测已关闭，仅保留演练）
  const vs = st.raw?.vision_state || {};
  const vBadge = $('visionStateBadge');
  if (vBadge) {
    if (st.connection === 'offline' || st.source === 'rdk_offline') {
      vBadge.textContent = '设备离线';
      vBadge.className = 'badge-xs';
    } else {
      vBadge.textContent = vs.bpu_model_ready ? '仅演练 (BPU)' : '仅演练模式';
      vBadge.className = 'badge-xs ok';
    }
    const bpuTag = vs.bpu_runtime_available ? ' (BPU 运行时就绪)' : '';
    $('visionBackendVal').textContent = `${vs.ai_backend || 'multi_feature_cv'} · ${Number(vs.infer_ms || 0).toFixed(1)} ms${bpuTag}`;
    $('visionStatsVal').textContent = `演练 ${vs.frames_processed || 0} 帧 · 明火演练 ${vs.fire_trigger_count || 0} / 浓烟演练 ${vs.smoke_trigger_count || 0}（实时检测已关闭）`;
  }

  if (typeof st.unackedEvents === 'number') {
    const bEv = $('badgeUnackedEvents');
    if (bEv) {
      bEv.textContent = String(st.unackedEvents);
      bEv.classList.toggle('zero', st.unackedEvents === 0);
    }
    if (st.unackedEvents !== appState.lastUnackedEvents) {
      appState.lastUnackedEvents = st.unackedEvents;
      refreshIotEvents();
    }
  }

  // 同步待审核订单角标
  if (typeof st.pendingOrders === 'number') {
    const bPend = $('badgePendingOrders');
    if (bPend) {
      bPend.textContent = String(st.pendingOrders);
      bPend.classList.toggle('zero', st.pendingOrders === 0);
    }
    if (st.pendingOrders !== appState.lastPendingCount) {
      appState.lastPendingCount = st.pendingOrders;
      refreshAdminOrders();
    }
  }

  refreshZFocusPreview();
  canvas.updateTelemetry(m, s.laserPower);
}

function renderQueueList(queue) {
  const list = $('queueList');
  const rows = [];
  for (const j of queue.queued || []) rows.push({ group: '待打', ...j });
  for (const j of queue.history || []) rows.push({ group: '历史', ...j });
  if (!rows.length) {
    list.innerHTML = '<div class="tree-empty">暂无待打或历史任务</div>';
    return;
  }
  if (!appState.selectedQueueId || !rows.some((r) => r.job_id === appState.selectedQueueId)) {
    appState.selectedQueueId = rows[0].job_id;
  }
  list.innerHTML = rows.map((j) => {
    const r = Number(j.total_raster_rows || 0), v = Number(j.total_segments || 0);
    const cnt = r && v ? `${r}行+${v}段` : (r ? `光栅${r}行` : `${v}段`);
    return `<div class="queue-item ${j.job_id === appState.selectedQueueId ? 'selected' : ''}" data-job-id="${escapeHtml(j.job_id)}">
      <span class="queue-item-name">[${j.group}/${escapeHtml(j.status)}] ${escapeHtml(j.name)}</span>
      <span class="badge-xs ${j.status === 'completed' ? 'ok' : ''}">${cnt}</span>
    </div>`;
  }).join('');
}

function renderMotorsLive(motion, rulesMotors = {}) {
  const specs = [
    { id: 'M1', role: 'CoreXY A', uart: 'USART1', ma: motion?.m1Ma, stat: rulesMotors?.M1 },
    { id: 'M2', role: 'CoreXY B', uart: 'USART3', ma: motion?.m2Ma, stat: rulesMotors?.M2 },
    { id: 'Z',  role: 'Z 轴丝杆', uart: 'USART6', ma: motion?.zMa,  stat: rulesMotors?.Z },
  ];
  $('diagMotorsGrid').innerHTML = specs.map((mt) => {
    const curTxt = (mt.ma !== null && mt.ma !== undefined) ? `${mt.ma} mA` : '-- mA';
    const peakTxt = mt.stat?.peak_ma ? `峰值 ${mt.stat.peak_ma} mA` : 'FOC 闭环';
    const warn = Boolean(mt.stat?.warn);
    return `<div class="diag-motor-card">
      <div class="diag-motor-head"><span>${mt.id} · ${mt.role}</span><span class="badge-xs ${warn ? 'warn' : 'ok'}">${warn ? '高负载' : '在线'}</span></div>
      <div class="diag-motor-meta">${mt.uart} · 电流 ${curTxt}</div>
      <div class="diag-motor-meta">${peakTxt}</div>
    </div>`;
  }).join('');
}

function renderMotorsAndDemo() {
  renderMotorsLive(null, {});

  $('demoShapesGrid').innerHTML = cfg.machine.demoShapes.map((s) => (
    `<button class="shape-btn" data-shape-id="${s.id}" title="${escapeHtml(s.desc)}">${s.id + 1}. ${escapeHtml(s.name)}</button>`
  )).join('');
}

/* ==================== 围栏数值同步 ==================== */

function syncRegionSpinners(poly) {
  if (!poly || poly.length < 3) return;
  const xs = poly.map((p) => p[0]);
  const ys = poly.map((p) => p[1]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
  $('inpRegX0').value = x0.toFixed(1);
  $('inpRegX1').value = x1.toFixed(1);
  $('inpRegY0').value = y0.toFixed(1);
  $('inpRegY1').value = y1.toFixed(1);
  $('lblRegSummary').textContent = `当前围栏：X[${x0.toFixed(1)}..${x1.toFixed(1)}] × Y[${y0.toFixed(1)}..${y1.toFixed(1)}] mm（${(x1 - x0).toFixed(1)}×${(y1 - y0).toFixed(1)} mm）`;
}

function getRegionPointsFromSpinners() {
  const x0 = Math.min(Number($('inpRegX0').value) || 0, Number($('inpRegX1').value) || 280);
  const x1 = Math.max(Number($('inpRegX0').value) || 0, Number($('inpRegX1').value) || 280);
  const y0 = Math.min(Number($('inpRegY0').value) || 0, Number($('inpRegY1').value) || 180);
  const y1 = Math.max(Number($('inpRegY0').value) || 0, Number($('inpRegY1').value) || 180);
  return [[x0, y0], [Math.max(x0 + 5, x1), y0], [Math.max(x0 + 5, x1), Math.max(y0 + 5, y1)], [x0, Math.max(y0 + 5, y1)]];
}

function setFenceEditMode(enabled) {
  canvas.setFenceEditMode(enabled);
  $('btnQuickFenceEdit').classList.toggle('active', enabled);
  $('btnFenceEditPanel').classList.toggle('active', enabled);
  $('btnFenceEditPanel').textContent = enabled ? '退出围栏拖拽编辑' : '在画布上拖拽调节围栏';
  if (enabled) {
    switchViewport('canvas');
    setStatusMsg('已进入打印板围栏编辑模式：直接拖动绿色角点，完成后点击「保存打印板范围到设备」');
  }
}

/* ==================== 视口切换 & 摄像头流 ==================== */

function switchViewport(view) {
  appState.activeView = view;
  const isCanvas = view === 'canvas';
  $('btnViewCanvas').classList.toggle('active', isCanvas);
  $('btnViewCamera').classList.toggle('active', !isCanvas);
  $('paneViewCanvas').classList.toggle('active', isCanvas);
  $('paneViewCamera').classList.toggle('active', !isCanvas);
  $('viewportTitle').textContent = isCanvas ? '2D 排版工作台' : '实时摄像头监控';
  document.querySelectorAll('[data-canvas-only="1"]').forEach((el) => el.classList.toggle('hidden', !isCanvas));
  if (isCanvas) requestAnimationFrame(() => canvas.resize());
}

let adminH264Player = null;

function startAdminMjpegFallback() {
  const img = $('cameraStreamImg');
  const video = $('cameraStreamVideo');
  const ph = $('cameraPlaceholder');
  if (video) video.classList.add('hidden');
  const fullUrl = api.buildCameraStreamUrl(appState.camMode);
  img.onload = () => {
    ph.classList.add('hidden');
    img.classList.remove('hidden');
    $('cameraStatusLine').textContent = `MJPEG 兼容流已连接 (${appState.camMode === 'hd' ? '高清 2fps' : '流畅 10fps'})`;
  };
  img.onerror = () => {
    img.classList.add('hidden');
    ph.classList.remove('hidden');
    $('cameraStatusText').textContent = '无法连接摄像头流';
    $('cameraStatusLine').textContent = `连接失败：${fullUrl}`;
  };
  img.src = fullUrl;
}

function reloadCameraStream() {
  const img = $('cameraStreamImg');
  const video = $('cameraStreamVideo');
  const ph = $('cameraPlaceholder');
  const rt = api.getRuntimeConfig();
  if (adminH264Player) adminH264Player.stop();
  img.onload = null;
  img.onerror = null;
  img.removeAttribute('src');
  img.classList.add('hidden');
  if (video) video.classList.add('hidden');

  if (!appState.streamOn || rt.transportMode === 'mock' || (window.location.protocol === 'file:' && !rt.apiBaseUrl)) {
    ph.classList.remove('hidden');
    $('cameraStatusText').textContent = appState.streamOn ? '仿真模式下无实机视频流' : '摄像头实况流已暂停';
    $('cameraStatusLine').textContent = appState.streamOn ? '当前处于仿真模式，配置 RDK 地址后可接入真实视频流' : '摄像头流未启动 · 点击「开启实况流」观看实时画面';
    return;
  }
  if (appState.status?.source === 'rdk_offline' || appState.status?.connection === 'offline') {
    ph.classList.remove('hidden');
    $('cameraStatusText').textContent = '当前真实机台已离线';
    $('cameraStatusLine').textContent = '设备已离线，待设备重新上线后可恢复实况流';
    return;
  }

  const useCustomCamUrl = Boolean(rt.cameraStreamUrl && rt.cameraStreamUrl !== '/api/v1/camera/stream');
  if (video && !useCustomCamUrl && window.location.protocol !== 'file:' && isH264MseSupported()) {
    if (!adminH264Player) {
      adminH264Player = new H264MsePlayer(video, {
        onReady: ({ mode }) => {
          ph.classList.add('hidden');
          img.classList.add('hidden');
          video.classList.remove('hidden');
          $('cameraStatusLine').textContent = `H.264 低延迟直播中 (${mode === 'hd' ? '高清' : '流畅'})`;
        },
        onStats: ({ mode, kbps, fps, lagMs }) => {
          if (!appState.streamOn) return;
          $('cameraStatusLine').textContent = `H.264 直播 (${mode === 'hd' ? '高清' : '流畅'}) · ${fps}fps · ${kbps} kbps · 缓冲 ${lagMs}ms`;
        },
        onFallback: () => {
          if (!appState.streamOn) return;
          startAdminMjpegFallback();
        },
        onError: (msg) => {
          video.classList.add('hidden');
          ph.classList.remove('hidden');
          $('cameraStatusText').textContent = msg || '摄像头暂不可用';
          $('cameraStatusLine').textContent = msg || '无法连接摄像头流';
        },
      });
    }
    ph.classList.remove('hidden');
    $('cameraStatusText').textContent = '正在建立 H.264 低延迟视频流…';
    $('cameraStatusLine').textContent = `连接 H.264 (${appState.camMode === 'hd' ? '高清' : '流畅'})…`;
    adminH264Player.start(api.buildCameraWsUrl(appState.camMode), appState.camMode);
    return;
  }

  startAdminMjpegFallback();
}

/* ==================== 导入本地文件（位图 / SVG / G-code） ==================== */

function handleImportRasterFiles(files) {
  const { preset } = getCurrentMaterialPreset();
  Array.from(files).forEach((file) => {
    const reader = new FileReader();
    reader.onload = () => {
      const img = new Image();
      img.onload = () => {
        canvas.addRasterImage(img, file.name, 65, preset);
        setStatusMsg(`已导入位图：${file.name}（${img.naturalWidth}×${img.naturalHeight} px）`);
      };
      img.src = String(reader.result);
    };
    reader.readAsDataURL(file);
  });
}

function handleImportSvgFiles(files) {
  const { preset } = getCurrentMaterialPreset();
  Array.from(files).forEach((file) => {
    const reader = new FileReader();
    reader.onload = () => {
      const doc = new DOMParser().parseFromString(String(reader.result), 'image/svg+xml');
      const paths = [];
      doc.querySelectorAll('rect').forEach((el) => {
        const x = Number(el.getAttribute('x') || 0), y = Number(el.getAttribute('y') || 0);
        const w = Number(el.getAttribute('width') || 40), h = Number(el.getAttribute('height') || 40);
        paths.push({ closed: true, points: [[x, y], [x + w, y], [x + w, y + h], [x, y + h], [x, y]] });
      });
      doc.querySelectorAll('circle').forEach((el) => {
        const cx = Number(el.getAttribute('cx') || 20), cy = Number(el.getAttribute('cy') || 20), r = Number(el.getAttribute('r') || 15);
        const pts = [];
        for (let i = 0; i <= 36; i++) { const a = (i / 36) * Math.PI * 2; pts.push([cx + r * Math.cos(a), cy + r * Math.sin(a)]); }
        paths.push({ closed: true, points: pts });
      });
      doc.querySelectorAll('polyline, polygon').forEach((el) => {
        const nums = String(el.getAttribute('points') || '').trim().split(/[\s,]+/).map(Number).filter((n) => !Number.isNaN(n));
        const pts = [];
        for (let i = 0; i + 1 < nums.length; i += 2) pts.push([nums[i], nums[i + 1]]);
        if (pts.length >= 2) {
          const closed = el.tagName.toLowerCase() === 'polygon';
          if (closed) pts.push(pts[0]);
          paths.push({ closed, points: pts });
        }
      });
      if (!paths.length) {
        paths.push(...buildShapeLocalPaths('rect', 50, 40));
      }
      const allPts = paths.flatMap((p) => p.points);
      const minX = Math.min(...allPts.map((p) => p[0])), maxX = Math.max(...allPts.map((p) => p[0]));
      const minY = Math.min(...allPts.map((p) => p[1])), maxY = Math.max(...allPts.map((p) => p[1]));
      const rw = Math.max(1, maxX - minX), rh = Math.max(1, maxY - minY);
      const scale = Math.min(80 / rw, 60 / rh, 1);
      const normPaths = paths.map((p) => ({ closed: p.closed, points: p.points.map(([x, y]) => [(x - minX) * scale, (y - minY) * scale]) }));
      canvas.addVectorObject({ name: file.name, shapeKind: 'svg', w: rw * scale, h: rh * scale, paths: normPaths, matDefaults: preset });
      setStatusMsg(`已导入 SVG 矢量：${file.name}（${normPaths.length} 条路径）`);
    };
    reader.readAsText(file);
  });
}

function handleImportGcodeFile(file) {
  const { preset } = getCurrentMaterialPreset();
  const reader = new FileReader();
  reader.onload = () => {
    const lines = String(reader.result).split(/\r?\n/);
    const paths = [];
    let cur = null, lx = 0, ly = 0;
    for (const raw of lines) {
      const l = raw.replace(/;.*$/, '').trim().toUpperCase();
      if (!l) continue;
      const mx = l.match(/X(-?\d+(\.\d+)?)/), my = l.match(/Y(-?\d+(\.\d+)?)/);
      const nx = mx ? Number(mx[1]) : lx, ny = my ? Number(my[1]) : ly;
      if (l.startsWith('G1')) {
        if (!cur) { cur = { closed: false, points: [[lx, ly]] }; paths.push(cur); }
        cur.points.push([nx, ny]);
      } else if (l.startsWith('G0')) {
        cur = null;
      }
      lx = nx; ly = ny;
    }
    if (!paths.length) {
      showToast('未在 G-code 中解析到有效 G1 切削段', 'warn');
      return;
    }
    const allPts = paths.flatMap((p) => p.points);
    const minX = Math.min(...allPts.map((p) => p[0])), maxX = Math.max(...allPts.map((p) => p[0]));
    const minY = Math.min(...allPts.map((p) => p[1])), maxY = Math.max(...allPts.map((p) => p[1]));
    const w = Math.max(1, maxX - minX), h = Math.max(1, maxY - minY);
    const normPaths = paths.map((p) => ({ closed: false, points: p.points.map(([x, y]) => [x - minX, y - minY]) }));
    canvas.addVectorObject({ name: file.name, shapeKind: 'gcode', w, h, paths: normPaths, matDefaults: preset });
    setStatusMsg(`已导入 G-code：${file.name}（${normPaths.length} 段轨迹）`);
  };
  reader.readAsText(file);
}

/* ==================== 导出工程 / 下发至 RDK ==================== */

function buildProjectPayload() {
  return {
    name: `${canvas.objects[0]?.name || 'web_job'}.mtjob`,
    material: $('selMaterial').value,
    z_policy: {
      mode: $('selZMode').value,
      thickness_mm: Number($('inpThickness').value || 3.0),
      z_bed_mm: -56.0,
    },
    timelapse_enabled: $('chkTimelapse').checked,
    timelapse_interval_s: Number($('selTimelapseInterval').value || 5),
    region_polygon: canvas.regionPolygon,
    summary: {
      rasterCount: canvas.objects.filter((o) => o.kind === 'raster').length * 160,
      vectorCount: canvas.objects.filter((o) => o.kind === 'vector').reduce((acc, o) => acc + (o.paths?.length || 1) * 16, 0),
    },
    objects: canvas.exportProjectObjects(),
  };
}

/* ==================== 管理员订单审核与用户概览 ==================== */

function renderAdminOrders() {
  const box = $('adminOrdersList');
  if (!box) return;
  const list = appState.orders || [];
  if (!list.length) {
    box.innerHTML = '<div class="tree-empty">当前筛选条件下暂无用户打印订单</div>';
    return;
  }

  box.innerHTML = list.map((o) => {
    const st = ORDER_STATUS_META[o.status] || { label: o.status, cls: '' };
    const thumb = o.preview_data_url
      ? `<img class="order-thumb" src="${o.preview_data_url}" alt="预览" data-admin-preview="${escapeHtml(o.order_id)}" />`
      : '<div class="order-thumb-empty">无预览图</div>';
    const notesHtml = o.notes ? `<div class="order-note-line">用户备注：${escapeHtml(o.notes)}</div>` : '';
    const reviewHtml = o.review_note
      ? `<div class="order-review-line ${o.status === 'rejected' ? 'rejected' : 'approved'}">审核记录（${escapeHtml(o.reviewed_by || '管理员')}）：${escapeHtml(o.review_note)}</div>`
      : '';
    const canApprove = o.status === 'pending' || o.status === 'rejected';
    const canReject = o.status === 'pending';
    const snLineHtml = o.product_handle
      ? `<div class="iiot-sn-line">标识：${escapeHtml(o.product_handle)}${o.batch_no ? ` · ${escapeHtml(o.batch_no)}` : ''}${o.device_id ? ` · 工位 ${escapeHtml(o.device_id)}` : ''}</div>`
      : '';
    const dispLineHtml = o.dispatch_note
      ? `<div class="order-note-line">排产调度：${escapeHtml(o.dispatch_note)}</div>`
      : '';
    const passBtnHtml = o.passport_url
      ? `<a class="btn-ghost-sm" href="${escapeHtml(o.passport_url)}" target="_blank" rel="noopener">数字护照</a>`
      : '';
    const availDevs = (appState.devices || []).filter((d) => d.online && d.orderable !== false);
    const dispatchSelHtml = (canApprove && availDevs.length > 1)
      ? `<select class="order-dispatch-select" data-admin-dispatch-sel="${escapeHtml(o.order_id)}" title="审批时可选改派目标健康工位">${availDevs.map((d) => `<option value="${escapeHtml(d.device_id)}" ${d.device_id === o.device_id ? 'selected' : ''}>派至: ${escapeHtml(d.device_id)}</option>`).join('')}</select>`
      : '';
    return `
      <div class="order-card ${o.status}">
        <div class="order-card-top">
          ${thumb}
          <div class="order-meta">
            <div class="order-title-row">
              <span class="order-title" title="${escapeHtml(o.title)}">${escapeHtml(o.title)}</span>
              <span class="order-status-pill ${st.cls}">${st.label}</span>
            </div>
            <div class="order-sub">工艺员：<strong>${escapeHtml(o.username)}</strong> · ${escapeHtml(o.order_id)} · ${formatTimeShort(o.created_at)}</div>
            ${snLineHtml}
            <div class="order-sub">${escapeHtml(o.summary_text || `${o.material} (${o.thickness_mm}mm)`)}</div>
          </div>
        </div>
        ${dispLineHtml}
        ${notesHtml}
        ${reviewHtml}
        <div class="order-actions">
          ${dispatchSelHtml}
          ${passBtnHtml}
          <button class="btn-ghost-sm" data-admin-load="${escapeHtml(o.order_id)}">载入画布复查</button>
          ${canApprove ? `<button class="btn-secondary-sm" data-admin-queue="${escapeHtml(o.order_id)}">仅批准入队</button>` : ''}
          ${canApprove ? `<button class="btn-primary-sm" data-admin-approve="${escapeHtml(o.order_id)}">批准并开始加工</button>` : ''}
          ${canReject ? `<button class="btn-danger-sm" data-admin-reject="${escapeHtml(o.order_id)}">驳回</button>` : ''}
          <button class="btn-ghost-sm" data-admin-delete="${escapeHtml(o.order_id)}" title="删除此条工单记录">删除</button>
        </div>
      </div>
    `;
  }).join('');
}

async function refreshAdminOrders() {
  if (!$('adminOrdersList')) return;
  try {
    const res = await api.listOrders(appState.orderFilter);
    if (res?.ok) {
      appState.orders = res.orders || [];
      const cnt = Number(res.pending_count ?? 0);
      appState.lastPendingCount = cnt;
      const bPend = $('badgePendingOrders');
      if (bPend) {
        bPend.textContent = String(cnt);
        bPend.classList.toggle('zero', cnt === 0);
      }
      renderAdminOrders();
    }
  } catch {}
}

async function refreshAdminUsers() {
  const bar = $('adminUsersBar');
  if (!bar) return;
  try {
    const res = await api.getAdminUsers();
    if (res?.ok && Array.isArray(res.users)) {
      const chips = res.users.map((u) => (
        `<span class="user-chip-mini ${u.role === 'admin' ? 'admin' : ''}">${u.role === 'admin' ? '管' : '用'}:${escapeHtml(u.username)}</span>`
      )).join('');
      bar.innerHTML = `<span>已注册账号 (${res.users.length})：</span>${chips}`;
    }
  } catch {
    bar.innerHTML = '<span>账号概览：仅云端服务端在线时可用</span>';
  }
}

async function refreshServerLogs() {
  try {
    const res = await api.getServerLogs();
    if (res?.ok && Array.isArray(res.logs) && res.logs.length) {
      const box = $('systemLogList');
      if (!box) return;
      box.innerHTML = res.logs.map((l) => (
        `<div class="log-item"><span class="log-ts">[${escapeHtml(l.ts)}]</span><span class="log-lv ${escapeHtml(l.level)}">[${escapeHtml(l.level)}]</span><span class="log-msg">${escapeHtml(l.msg)}</span></div>`
      )).join('');
      box.scrollTop = box.scrollHeight;
    }
  } catch {}
}

async function loadOrderIntoCanvas(orderId) {
  try {
    const res = await api.getOrder(orderId);
    if (!res?.ok || !res.order) { showToast('未找到订单工程数据', 'warn'); return; }
    const o = res.order;
    const proj = o.project || {};
    if (o.material && cfg.materialPresets[o.material]) {
      $('selMaterial').value = o.material;
      onMaterialChanged(false);
    }
    if (o.thickness_mm !== undefined) {
      $('inpThickness').value = Number(o.thickness_mm).toFixed(1);
      refreshZFocusPreview();
    }
    await canvas.loadProjectObjects(proj.objects || [], getCurrentMaterialPreset().preset);
    switchViewport('canvas');
    showToast(`已将用户 ${o.username} 的订单「${o.title}」载入 2D 画布复查`);
    setStatusMsg(`已载入订单 ${o.order_id} 排版到画布复查`);
  } catch (err) {
    showToast(`载入失败：${err.serverMessage || err.message}`, 'error');
  }
}

function openOrderPreview(orderId) {
  const o = appState.orders.find((x) => x.order_id === orderId);
  if (!o) return;
  appState.previewOrderId = orderId;
  const st = ORDER_STATUS_META[o.status] || { label: o.status };
  $('orderPreviewTitle').textContent = `审核预览 — ${o.title}（${o.username}）`;
  const img = $('orderPreviewImg');
  if (o.preview_data_url) {
    img.src = o.preview_data_url;
    img.classList.remove('hidden');
  } else {
    img.classList.add('hidden');
  }
  const meta = [
    ['订单编号', o.order_id],
    ['下单用户', o.username],
    ['当前状态', st.label],
    ['料板材质', `${o.material} (${Number(o.thickness_mm).toFixed(1)} mm)`],
    ['对象摘要', o.summary_text || `${o.object_count} 个对象`],
    ['用户备注', o.notes || '无'],
  ];
  $('orderPreviewMeta').innerHTML = meta.map(([k, v]) => `<div class="info-item"><span>${escapeHtml(k)}</span><strong>${escapeHtml(v)}</strong></div>`).join('');
  openModal('orderPreviewModal');
}

function openRejectModal(orderId) {
  const o = appState.orders.find((x) => x.order_id === orderId);
  if (!o) return;
  appState.rejectOrderId = orderId;
  $('rejectOrderTarget').textContent = `正在驳回用户「${o.username}」的订单：${o.title} (${o.order_id})`;
  $('inpRejectReason').value = '';
  openModal('rejectOrderModal');
  setTimeout(() => $('inpRejectReason').focus(), 40);
}

function exportProjectJson() {
  const payload = buildProjectPayload();
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `${payload.name.replace(/\.mtjob$/, '')}_mtlaser.json`;
  a.click();
  URL.revokeObjectURL(a.href);
  setStatusMsg(`已导出本地排版工程：${a.download}`);
  showToast('已导出本地排版工程 JSON');
}

async function exportSliceMtjob() {
  const btn = $('btnExportMtjob');
  const payload = buildProjectPayload();
  if (!payload.objects || !payload.objects.length) {
    showToast('当前画布为空，请先添加图形或图片后再导出切片', 'warn');
    return;
  }
  const origTxt = btn ? btn.textContent : '';
  if (btn) {
    btn.disabled = true;
    btn.textContent = '切片打包中…';
  }
  setStatusMsg('正在运行同源切片引擎编译 .mtjob 切片文件…');
  try {
    const { blob, filename, segments, rasterRows } = await api.exportSliceMtjobBlob(payload);
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    a.click();
    URL.revokeObjectURL(a.href);
    const brief = `${rasterRows} 行光栅 / ${segments} 段矢量`;
    setStatusMsg(`已导出切片文件：${filename}（${brief}）`);
    showToast(`已导出切片文件：${filename}`);
  } catch (err) {
    const msg = err?.message || '导出切片失败';
    setStatusMsg(`导出切片失败：${msg}`);
    showToast(`导出切片失败：${msg}`, 'error');
  } finally {
    if (btn) {
      btn.textContent = origTxt || '导出切片 (.mtjob)';
      btn.disabled = !(canvas && canvas.objects.length > 0 && !$('btnExportProject').disabled);
    }
  }
}

function formatSliceMetaBrief(sm) {
  if (!sm) return '';
  const axMap = { x: 'X横扫', y: 'Y纵扫', d45: '45°斜扫', d135: '135°斜扫', cross45: '45°+135°双遍' };
  const parts = [];
  if (sm.total_raster_rows) parts.push(`光栅 ${sm.total_raster_rows}行(${axMap[sm.scan_axis] || sm.scan_axis || 'X'})`);
  if (sm.total_segments) parts.push(`矢量 ${sm.total_segments}段`);
  return parts.length ? ` [${parts.join(' + ')}]` : '';
}

async function sendWorkspaceToRdk(autoStart) {
  if (!canvas.lastValidation.ok) {
    showToast('存在越界对象，请先调整至绿色安全围栏内', 'error');
    return;
  }
  const payload = buildProjectPayload();
  try {
    const res = await api.submitWorkspaceProject(payload, { autoStart });
    const brief = formatSliceMetaBrief(res?.slice_meta);
    if (autoStart && res?.auto_started === false) {
      const rsn = res?.auto_reason === 'busy_queued'
        ? '当前正在打印，已排入队列并将自动顺延启动'
        : `未立即启动：${res?.auto_reason || '请检查操作锁或队列状态'}`;
      showToast(`已切片入队 (${res.name || payload.name}) · ${rsn}${brief}`, 'warn');
      setStatusMsg(`已入队未立即启动：${rsn}${brief}`);
    } else {
      showToast((autoStart ? `已切片并启动打印：${res.name || payload.name}` : `已切片入队：${res.name || payload.name}`) + brief);
      setStatusMsg((autoStart ? `已下发并自动启动：${res.name || payload.name}` : `已加入队列：${res.name || payload.name}`) + brief);
    }
    await refreshStatusOnce(true);
  } catch (err) {
    showToast(`下发失败：${err.serverMessage || err.message}`, 'error');
    setStatusMsg(`下发失败：${err.serverMessage || err.message}`, 'ERROR');
  }
}

/* ==================== 云端固件仓库与远程 FOTA 安全升级 (M4) ==================== */

const FOTA_STATUS_META = {
  pending:     { label: '已下发', cls: 'warn' },
  downloading: { label: '下载中', cls: 'warn' },
  verifying:   { label: 'SHA256 校验', cls: 'warn' },
  flashing:    { label: 'Bootloader 刷写中', cls: 'warn' },
  rebooting:   { label: '重启握手中', cls: 'warn' },
  success:     { label: '升级成功', cls: 'ok' },
  failed:      { label: '升级失败', cls: 'err' },
  rejected:    { label: '安全拦截', cls: 'err' },
};

function evaluateFotaSafety(st) {
  const s = st || {};
  const raw = s.raw || {};
  const dev = raw.device || {};
  const tel = dev.telemetry || {};
  const jq = raw.queue || {};
  const strm = jq.streamer || {};
  const fota = raw.fota || {};
  const drill = raw.fault_drill || {};
  const serverSafety = raw.fota_safety;

  const did = api.selectedDeviceId || s.deviceId || raw.device_id || cfg.machine.deviceId;
  const src = String(s.source || raw.source || '').toLowerCase();
  const conn = String(s.connection || dev.connection || '').toLowerCase();
  const isDemo = Boolean(s.simulated || raw.simulated || src === 'cloud_sim');
  const online = !isDemo && ['rdk_bridge', 'rdk_upstream', 'rdk'].includes(src) && conn !== 'offline' && conn !== 'disconnected';
  const fw = dev.info?.FW || dev.info?.VER || raw.fw_version || dev.fw_version || '未知';
  const proto = s.protocol || raw.protocol || (online ? 'online' : 'sim');

  if (isDemo) {
    return { did, fw, online: false, proto, canUpgrade: false, cls: 'text-amber', text: `FW ${fw} · 模拟工位不支持真实 FOTA`, shortBtn: '不支持' };
  }
  if (!online) {
    return { did, fw, online: false, proto, canUpgrade: false, cls: 'text-red', text: `FW ${fw} · 设备离线（不可下发）`, shortBtn: '设备离线' };
  }
  if (conn && conn !== 'ready' && conn !== 'bootloader') {
    return { did, fw, online: true, proto, canUpgrade: false, cls: 'text-amber', text: `FW ${fw} · STM32 未就绪（${conn}）`, shortBtn: '未就绪' };
  }

  const locked = Boolean(raw.lan?.local_maintenance_lock || dev.local_maintenance_lock);
  if (locked) {
    return { did, fw, online: true, proto, canUpgrade: false, cls: 'text-amber', text: `FW ${fw} · 本地维护锁已开启（拒绝升级）`, shortBtn: '维护锁定' };
  }
  if (drill.active && String(drill.preset || '') !== 'link_drop') {
    const lbl = drill.label || drill.preset || '故障锁机';
    return { did, fw, online: true, proto, canUpgrade: false, cls: 'text-red', text: `FW ${fw} · ${lbl}（安全拦截）`, shortBtn: '告警锁定' };
  }
  if (fota.active) {
    return { did, fw, online: true, proto, canUpgrade: false, cls: 'text-amber', text: `FW ${fw} · 远程 FOTA 升级进行中（防重入）`, shortBtn: '升级中' };
  }

  const strmSt = String(strm.status || 'idle').toLowerCase();
  const activeStrm = ['preparing', 'prefilling', 'running', 'pausing', 'paused', 'cooldown'].includes(strmSt);
  const pr = String(tel.PR || 'IDLE').toUpperCase();
  const prBusy = !['IDLE', 'DONE', 'ABORT', ''].includes(pr);
  if (s.job?.active || Boolean(jq.active) || activeStrm || prBusy) {
    const phase = (strmSt === 'paused' || strmSt === 'pausing' || s.job?.state === 'PAUSED' || pr === 'PAUSED')
      ? '打印已暂停'
      : (strmSt === 'cooldown' ? '打印冷却收尾中' : '打印加工中');
    return { did, fw, online: true, proto, canUpgrade: false, cls: 'text-amber', text: `FW ${fw} · ${phase}（禁止远程升级）`, shortBtn: '打印中禁用' };
  }

  const laserRaw = Number(tel.LASER ?? 0) || 0;
  if (laserRaw > 0 || Number(s.settings?.laserPower || 0) > 0) {
    return { did, fw, online: true, proto, canUpgrade: false, cls: 'text-red', text: `FW ${fw} · 激光开启态（禁止远程升级）`, shortBtn: '出光禁用' };
  }

  const zs = String(tel.ZS || 'IDLE').toUpperCase();
  if (!['IDLE', ''].includes(zs) || Boolean(dev.busy)) {
    return { did, fw, online: true, proto, canUpgrade: false, cls: 'text-amber', text: `FW ${fw} · 控制器忙碌/Z 轴动作中（禁止升级）`, shortBtn: '忙碌禁用' };
  }

  const curState = String(s.motion?.state || tel.STATE || tel.ST || 'IDLE').toUpperCase();
  if (conn !== 'bootloader' && curState !== 'IDLE') {
    const isErr = curState === 'ESTOP' || curState === 'FAULT';
    return { did, fw, online: true, proto, canUpgrade: false, cls: isErr ? 'text-red' : 'text-amber', text: `FW ${fw} · 当前 ${curState} 非空闲（安全拦截）`, shortBtn: '非空闲禁用' };
  }

  if (serverSafety && serverSafety.can_upgrade === false) {
    return { did, fw, online: true, proto, canUpgrade: false, cls: 'text-amber', text: `FW ${fw} · ${serverSafety.reason || '非空闲禁止升级'}`, shortBtn: '安全锁定' };
  }
  if (fota.can_upgrade === false) {
    return { did, fw, online: true, proto, canUpgrade: false, cls: 'text-amber', text: `FW ${fw} · ${fota.block_reason || '边缘安全拦截'}`, shortBtn: '安全锁定' };
  }

  return { did, fw, online: true, proto, canUpgrade: true, cls: 'text-green', text: `FW ${fw} · IDLE 空闲可升级`, shortBtn: '发起远程 FOTA' };
}

function syncFotaActionButtons(safety) {
  const s = safety || evaluateFotaSafety(appState.status);
  const box = $('fotaReleaseList');
  if (!box) return;
  box.querySelectorAll('[data-fota-start]').forEach((btn) => {
    btn.disabled = !s.canUpgrade;
    btn.textContent = s.canUpgrade ? '发起远程 FOTA' : s.shortBtn;
    btn.title = s.canUpgrade ? '设备当前空闲，满足四重安全前置条件，可发起远程 FOTA' : s.text;
  });
}

function updateFotaSafetyBanner() {
  const safety = evaluateFotaSafety(appState.status);
  $('fotaTargetDevice').textContent = `${safety.did} (${safety.online ? String(safety.proto).toUpperCase() : '未在线'})`;
  const badge = $('fotaSafetyBadge');
  badge.textContent = safety.text;
  badge.className = safety.cls;
  syncFotaActionButtons(safety);
  return safety;
}

function renderFotaReleases(releases) {
  const list = Array.isArray(releases) ? releases : [];
  appState.fotaReleases = list;
  const box = $('fotaReleaseList');
  if (!list.length) {
    box.innerHTML = '<div class="tree-empty">暂无已上传的 STM32 固件版本，请先上传 stm32.bin</div>';
    return;
  }
  const safety = evaluateFotaSafety(appState.status);
  box.innerHTML = list.map((r) => `
    <div class="fota-row">
      <div class="fota-row-head">
        <div>
          <span class="fota-ver">${escapeHtml(r.version)}</span>
          <span class="fota-meta"> · ${escapeHtml(r.filename)} · ${(Number(r.size_bytes || 0) / 1024).toFixed(1)} KB</span>
        </div>
        <div class="fota-actions">
          <button class="btn-primary-sm" data-fota-start="${r.id}" data-fota-ver="${escapeHtml(r.version)}" ${safety.canUpgrade ? '' : 'disabled'} title="${escapeHtml(safety.text)}">${escapeHtml(safety.canUpgrade ? '发起远程 FOTA' : safety.shortBtn)}</button>
          <button class="btn-ghost-sm" data-fota-del="${r.id}" data-fota-ver="${escapeHtml(r.version)}">删除</button>
        </div>
      </div>
      <div class="fota-meta">SHA-256: ${escapeHtml(String(r.sha256 || '').slice(0, 24))}… · 上传人 ${escapeHtml(r.uploaded_by || '-')} · ${escapeHtml(r.created_str || '')}</div>
      ${r.notes ? `<div class="fota-notes">${escapeHtml(r.notes)}</div>` : ''}
    </div>
  `).join('');
}

function renderFotaTasks(tasks) {
  const list = Array.isArray(tasks) ? tasks : [];
  appState.fotaTasks = list;
  const box = $('fotaTaskList');
  if (!list.length) {
    box.innerHTML = '<div class="tree-empty">暂无远程 FOTA 升级记录</div>';
    return;
  }
  box.innerHTML = list.map((t) => {
    const meta = FOTA_STATUS_META[t.status] || { label: t.status, cls: '' };
    const pct = Math.max(0, Math.min(100, Number(t.progress || 0)));
    const isErr = t.status === 'failed' || t.status === 'rejected';
    const verFlow = t.new_fw_version
      ? `${t.prev_fw_version || '?'} → ${t.new_fw_version}`
      : `${t.prev_fw_version || '?'} → ${t.version}`;
    return `
      <div class="fota-row">
        <div class="fota-row-head">
          <span class="fota-ver">${escapeHtml(t.device_id)} · ${escapeHtml(verFlow)}</span>
          <span class="badge-xs ${meta.cls}">${escapeHtml(meta.label)} (${pct}%)</span>
        </div>
        <div class="fota-prog-bar"><div class="fota-prog-fill ${isErr ? 'err' : ''}" style="width:${pct}%"></div></div>
        <div class="fota-meta">${escapeHtml(t.task_id)} · ${escapeHtml(t.updated_str || t.created_str || '')} · ${escapeHtml(t.message || '')}</div>
      </div>
    `;
  }).join('');
}

async function refreshFotaPanel() {
  updateFotaSafetyBanner();
  try {
    const [relRes, taskRes] = await Promise.all([
      api.listFirmwareReleases(),
      api.listOtaTasks({ limit: 30 }),
    ]);
    if (relRes?.ok) renderFotaReleases(relRes.releases);
    if (taskRes?.ok) renderFotaTasks(taskRes.tasks);
  } catch (err) {
    showToast(`刷新 FOTA 信息失败：${err.serverMessage || err.message}`, 'error');
  }
}

async function openFotaModal() {
  openModal('fotaModal');
  await refreshFotaPanel();
  if (appState.fotaPollTimer) clearInterval(appState.fotaPollTimer);
  appState.fotaPollTimer = setInterval(() => {
    if (!$('fotaModal')?.classList.contains('hidden')) {
      refreshFotaPanel();
    }
  }, 1500);
}

/* ==================== 一机一码扫码下单二维码弹窗 (M6) ==================== */

let currentQrSvgText = '';
let currentQrTargetUrl = '';

function openDeviceQrModal() {
  const did = api.selectedDeviceId || appState.status?.deviceId || cfg.machine.deviceId;
  const origin = (window.location.origin && window.location.origin.startsWith('http'))
    ? window.location.origin
    : 'https://mitangest.work';
  const url = `${origin}/user.html?device_id=${encodeURIComponent(did)}`;
  currentQrTargetUrl = url;
  $('qrDeviceLabel').textContent = `共享云制造终端：${did}`;
  $('qrTargetUrl').textContent = url;
  try {
    currentQrSvgText = renderQrSvg(url, { size: 236, margin: 4, title: `工位资产码 ${did}` });
    $('qrSvgContainer').innerHTML = currentQrSvgText;
  } catch (err) {
    currentQrSvgText = '';
    $('qrSvgContainer').textContent = `二维码生成失败：${err.message}`;
  }
  openModal('deviceQrModal');
}

/* ==================== 轮询与事件绑定 ==================== */

let statusPollInFlight = false;
let lastWsStatusAt = 0;

async function refreshStatusOnce(forceHttp = false) {
  // WebSocket 实时推流健康时跳过定时 HTTP 兜底轮询，大幅降低公网 RTT 排队与服务器负载
  if (!forceHttp && api.ws && api.ws.readyState === WebSocket.OPEN && (Date.now() - lastWsStatusAt) < 4000) {
    if (Date.now() - appState.lastDevicesFetchMs >= 8000) {
      refreshDevices();
    }
    return;
  }
  if (statusPollInFlight) return;
  statusPollInFlight = true;
  try {
    const st = await api.getDeviceStatus();
    renderStatus(st);
  } catch {
    renderConnectionBadge(appState.status);
  } finally {
    statusPollInFlight = false;
  }
  if (Date.now() - appState.lastDevicesFetchMs >= 8000) {
    refreshDevices();
  }
}

function restartPolling() {
  if (appState.pollTimer) clearInterval(appState.pollTimer);
  const ms = Math.max(1200, api.getRuntimeConfig().pollIntervalMs || 2500);
  appState.pollTimer = setInterval(() => refreshStatusOnce(false), ms);
}

function bindEvents() {
  // 点击空白关闭所有下拉菜单
  document.addEventListener('click', (ev) => {
    if (!ev.target.closest('#presetMenuWrap')) $('presetDropdown')?.classList.add('hidden');
    if (!ev.target.closest('#quickShapeWrap')) $('quickShapeDropdown')?.classList.add('hidden');
    if (!ev.target.closest('#opsMenuWrap')) {
      $('opsDropdown')?.classList.add('hidden');
      $('btnOpsMenu')?.setAttribute('aria-expanded', 'false');
    }
  });

  // 顶栏按钮与多设备切换
  $('selDeviceId').addEventListener('change', async () => {
    const nextId = $('selDeviceId').value;
    api.setSelectedDeviceId(nextId);
    await refreshStatusOnce();
    if (appState.streamOn) reloadCameraStream();
    showToast(`已切换至机台：${nextId || cfg.machine.deviceId}`);
    setStatusMsg(`当前控制机台已切换为 ${nextId || cfg.machine.deviceId}`);
  });

  $('btnHomeRefresh').addEventListener('click', async () => {
    await Promise.all([refreshDevices(), refreshStatusOnce(), refreshAdminOrders(), refreshServerLogs()]);
    showToast('设备列表、状态与待审订单已刷新');
  });

  $('btnLogout')?.addEventListener('click', async () => {
    try { await api.logout(); } catch {}
    window.location.replace('/');
  });

  $('btnImportRaster').addEventListener('click', () => $('inpImportRaster').click());
  $('inpImportRaster').addEventListener('change', (ev) => { handleImportRasterFiles(ev.target.files); ev.target.value = ''; });
  $('inpImportSvg').addEventListener('change', (ev) => { handleImportSvgFiles(ev.target.files); ev.target.value = ''; });
  $('inpImportGcode').addEventListener('change', (ev) => { if (ev.target.files?.[0]) handleImportGcodeFile(ev.target.files[0]); ev.target.value = ''; });
  $('inpImportMtjob')?.addEventListener('change', (ev) => {
    const file = ev.target.files?.[0];
    if (file) openMtjobImportFlow(file);
    ev.target.value = '';
  });
  $('inpImportProject')?.addEventListener('change', async (ev) => {
    const file = ev.target.files?.[0];
    if (file) await handleImportProjectJsonFile(file);
    ev.target.value = '';
  });

  $('btnPresetMenu').addEventListener('click', (ev) => { ev.stopPropagation(); $('presetDropdown').classList.toggle('hidden'); });
  $('actImportSvg').addEventListener('click', () => { $('presetDropdown').classList.add('hidden'); $('inpImportSvg').click(); });
  $('actImportGcode').addEventListener('click', () => { $('presetDropdown').classList.add('hidden'); $('inpImportGcode').click(); });
  $('actImportMtjob')?.addEventListener('click', () => { $('presetDropdown').classList.add('hidden'); $('inpImportMtjob')?.click(); });
  $('actImportProject')?.addEventListener('click', () => { $('presetDropdown').classList.add('hidden'); $('inpImportProject')?.click(); });
  $('actLoadTestGrid').addEventListener('click', () => {
    $('presetDropdown').classList.add('hidden');
    canvas.addTestGrid(getCurrentMaterialPreset().preset);
    setStatusMsg('已加载 40W 功率-速度测试网格');
  });
  $('actLoadBidirCalib').addEventListener('click', () => {
    $('presetDropdown').classList.add('hidden');
    canvas.addPresetCalibration('x');
    setStatusMsg('已加载双向游标对齐标尺 (RLAG 校准)');
  });

  $('btnGlobalEstop').addEventListener('click', async () => {
    await api.jog('estop');
    showToast('已触发全局急停 (ESTOP) 并关闭激光！', 'error');
    setStatusMsg('已触发全局急停 E-STOP！', 'ERROR');
    await refreshStatusOnce();
  });
  const closeOpsMenu = () => {
    $('opsDropdown')?.classList.add('hidden');
    $('btnOpsMenu')?.setAttribute('aria-expanded', 'false');
  };
  $('btnOpsMenu')?.addEventListener('click', (ev) => {
    ev.stopPropagation();
    const dd = $('opsDropdown');
    if (!dd) return;
    const willOpen = dd.classList.contains('hidden');
    $('presetDropdown')?.classList.add('hidden');
    dd.classList.toggle('hidden', !willOpen);
    $('btnOpsMenu')?.setAttribute('aria-expanded', willOpen ? 'true' : 'false');
  });
  $('btnOpenApiConfig').addEventListener('click', () => { closeOpsMenu(); openApiConfigModal(); });
  $('btnAdminDemoFleet').addEventListener('click', async () => {
    closeOpsMenu();
    const next = !appState.demoFleetEnabled;
    try {
      await api.setDemoFleet(next);
      showToast(next ? '已开启 4 台模拟机台（2 正常 / 1 异常待维修 / 1 离线）' : '已关闭演示模拟集群');
      if (!next && String(api.selectedDeviceId || '').startsWith('mt-laser-lab-')) {
        api.setSelectedDeviceId('');
      }
      await refreshDevices();
      await refreshStatusOnce();
    } catch (err) {
      showToast(`切换演示集群失败：${err.serverMessage || err.message}`, 'error');
    }
  });
  $('btnOpenQrModal').addEventListener('click', () => { closeOpsMenu(); openDeviceQrModal(); });
  $('btnOpenFotaModal').addEventListener('click', () => { closeOpsMenu(); openFotaModal(); });
  $('btnDiagOpenFota').addEventListener('click', openFotaModal);
  $('btnConfigCameraQuick').addEventListener('click', openApiConfigModal);
  $('btnOpenDeviceInfo').addEventListener('click', () => { closeOpsMenu(); openDeviceInfoModal(); });

  $('btnCopyQrUrl').addEventListener('click', async () => {
    if (!currentQrTargetUrl) return;
    try {
      await navigator.clipboard.writeText(currentQrTargetUrl);
      showToast('已复制机台扫码直达链接');
    } catch {
      showToast('复制失败，请手动选中链接复制', 'warn');
    }
  });
  $('btnDownloadQrSvg').addEventListener('click', () => {
    if (!currentQrSvgText) return;
    const did = api.selectedDeviceId || appState.status?.deviceId || 'mt-laser';
    const blob = new Blob([currentQrSvgText], { type: 'image/svg+xml;charset=utf-8' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `mt-laser-qr-${did}.svg`;
    a.click();
    URL.revokeObjectURL(a.href);
    showToast(`已下载机身二维码贴纸：mt-laser-qr-${did}.svg`);
  });

  // 固件 FOTA 弹窗交互
  $('btnRefreshFota').addEventListener('click', async () => {
    await refreshFotaPanel();
    showToast('已刷新固件仓库与 FOTA 升级进度');
  });
  $('btnUploadFirmware').addEventListener('click', async () => {
    const version = $('inpFotaVersion').value.trim();
    const notes = $('inpFotaNotes').value.trim();
    const file = $('inpFotaFile').files?.[0];
    if (!version) { showToast('请先填写固件版本号（例如 v3.0.1）', 'warn'); return; }
    if (!file) { showToast('请先选择 STM32 App .bin 固件文件', 'warn'); return; }
    try {
      const res = await api.uploadFirmwareRelease({ version, notes, file });
      if (res?.ok) {
        $('inpFotaVersion').value = '';
        $('inpFotaNotes').value = '';
        $('inpFotaFile').value = '';
        showToast(`固件 ${version} 已校验入库（SHA256: ${String(res.release?.sha256 || '').slice(0, 12)}…）`);
        await refreshFotaPanel();
      }
    } catch (err) {
      showToast(`上传失败：${err.serverMessage || err.message}`, 'error');
    }
  });
  $('fotaReleaseList').addEventListener('click', async (ev) => {
    const startBtn = ev.target.closest('[data-fota-start]');
    if (startBtn) {
      const safety = updateFotaSafetyBanner();
      if (!safety.canUpgrade) {
        showToast(`安全联锁拦截：${safety.text}`, 'warn');
        return;
      }
      const fwId = Number(startBtn.dataset.fotaStart);
      const ver = startBtn.dataset.fotaVer || `#${fwId}`;
      const did = safety.did || '';
      if (!window.confirm(`确认向机台「${did || '当前在线设备'}」下发远程 FOTA 升级至 ${ver}？\n升级期间设备会重启进入 Bootloader 并中断控制约 15 秒。`)) {
        return;
      }
      try {
        const res = await api.startRemoteOta({ deviceId: did, firmwareId: fwId });
        showToast(res?.task?.message || `已向 ${did} 下发 FOTA 升级任务`);
        await refreshFotaPanel();
      } catch (err) {
        showToast(`FOTA 被拒绝：${err.serverMessage || err.message}`, 'error');
        await refreshFotaPanel();
      }
      return;
    }
    const delBtn = ev.target.closest('[data-fota-del]');
    if (delBtn) {
      const fwId = Number(delBtn.dataset.fotaDel);
      const ver = delBtn.dataset.fotaVer || `#${fwId}`;
      if (!window.confirm(`确认从云端仓库删除固件版本 ${ver}？`)) return;
      try {
        await api.deleteFirmwareRelease(fwId);
        showToast(`已删除固件版本 ${ver}`);
        await refreshFotaPanel();
      } catch (err) {
        showToast(`删除失败：${err.serverMessage || err.message}`, 'error');
      }
    }
  });

  // 视口头部控件
  $('btnViewCanvas').addEventListener('click', () => switchViewport('canvas'));
  $('btnViewCamera').addEventListener('click', () => switchViewport('camera'));
  $('btnSwitchToCanvasQuick').addEventListener('click', () => switchViewport('canvas'));
  $('btnToggleHud').addEventListener('click', (ev) => {
    const active = ev.currentTarget.classList.toggle('active');
    $('viewportHud').classList.toggle('hidden', !active);
  });
  $('btnQuickFenceEdit').addEventListener('click', () => setFenceEditMode(!canvas.fenceEditMode));
  $('btnZoomOut').addEventListener('click', () => canvas.zoomBy(1 / 1.25));
  $('btnZoomIn').addEventListener('click', () => canvas.zoomBy(1.25));
  $('btnFitBed').addEventListener('click', () => canvas.fitBed());
  $('btnFullscreenViewport').addEventListener('click', () => {
    const el = document.querySelector('.card-viewport');
    if (document.fullscreenElement) document.exitFullscreen();
    else el.requestFullscreen?.();
  });

  // 变换栏联动
  $('inpObjX').addEventListener('change', () => !appState.syncingInputs && canvas.setSelectedGeometry({ x: Number($('inpObjX').value) }));
  $('inpObjY').addEventListener('change', () => !appState.syncingInputs && canvas.setSelectedGeometry({ y: Number($('inpObjY').value) }));
  $('inpObjW').addEventListener('change', () => !appState.syncingInputs && canvas.setSelectedGeometry({ w: Number($('inpObjW').value) }));
  $('inpObjH').addEventListener('change', () => !appState.syncingInputs && canvas.setSelectedGeometry({ h: Number($('inpObjH').value) }));
  $('chkLockAspect').addEventListener('change', (ev) => { canvas.lockAspect = ev.target.checked; });
  $('inpObjScale').addEventListener('change', () => !appState.syncingInputs && canvas.setSelectedGeometry({ scale: Number($('inpObjScale').value) }));
  $('inpObjRot').addEventListener('change', () => !appState.syncingInputs && canvas.setSelectedGeometry({ rotation: Number($('inpObjRot').value) }));

  // 绘图工具条
  $('drawToolBar').addEventListener('click', (ev) => {
    const btn = ev.target.closest('.draw-btn[data-tool]');
    if (!btn) return;
    canvas.setToolMode(btn.dataset.tool);
  });
  $('btnUndo').addEventListener('click', () => canvas.undo());
  $('btnRedo').addEventListener('click', () => canvas.redo());
  $('btnQuickShape').addEventListener('click', (ev) => { ev.stopPropagation(); $('quickShapeDropdown').classList.toggle('hidden'); });
  $('quickShapeDropdown').addEventListener('click', (ev) => {
    const item = ev.target.closest('[data-insert-shape]');
    if (!item) return;
    $('quickShapeDropdown').classList.add('hidden');
    const kind = item.dataset.insertShape;
    const w = Number(item.dataset.w), h = Number(item.dataset.h);
    canvas.addVectorObject({
      name: item.textContent.split(' ')[0],
      shapeKind: kind, w, h,
      cornerRadius: kind === 'round_rect' ? canvas.drawCornerRadius : 0,
      matDefaults: getCurrentMaterialPreset().preset,
    });
  });

  // 图像快捷操作 & 绘图上下文
  $('btnCropMode').addEventListener('click', () => {
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'raster') { showToast('请先选中一张位图对象', 'warn'); return; }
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

  $('selDrawProc').addEventListener('change', (ev) => { canvas.drawProc = ev.target.value; });
  $('inpFhSmooth').addEventListener('change', (ev) => { canvas.freehandSmooth = Number(ev.target.value); });
  $('inpFhClose').addEventListener('change', (ev) => { canvas.freehandAutoClose = Number(ev.target.value); });
  $('inpDrawRadius').addEventListener('change', (ev) => { canvas.drawCornerRadius = Number(ev.target.value); });
  $('inpDrawSides').addEventListener('change', (ev) => { canvas.drawPolySides = Number(ev.target.value); });
  $('btnPolyFinishOpen').addEventListener('click', () => canvas.finishPolyline(false));
  $('btnPolyFinishClose').addEventListener('click', () => canvas.finishPolyline(true));
  $('btnPolyCancel').addEventListener('click', () => canvas.cancelDraft());

  // 键盘快捷键（Esc 回选择、Ctrl+Z 撤销、Ctrl+Y 重做、Delete 删除）
  window.addEventListener('keydown', (ev) => {
    if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName)) return;
    if (ev.key === 'Escape') { canvas.cancelDraft(); canvas.setToolMode('select'); }
    else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'z') { ev.preventDefault(); canvas.undo(); }
    else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 'y') { ev.preventDefault(); canvas.redo(); }
    else if (ev.key === 'Delete') { canvas.removeSelected(); }
  });

  // 摄像头视图控制
  $('btnToggleStream').addEventListener('click', () => {
    appState.streamOn = !appState.streamOn;
    $('btnToggleStream').textContent = appState.streamOn ? '停止实况流' : '开启实况流';
    reloadCameraStream();
  });
  $('btnCamLive').addEventListener('click', () => {
    appState.camMode = 'live';
    $('btnCamLive').classList.add('active'); $('btnCamHd').classList.remove('active');
    if (appState.streamOn) reloadCameraStream();
  });
  $('btnCamHd').addEventListener('click', () => {
    appState.camMode = 'hd';
    $('btnCamHd').classList.add('active'); $('btnCamLive').classList.remove('active');
    if (appState.streamOn) reloadCameraStream();
  });
  $('btnReloadCamera').addEventListener('click', () => { appState.streamOn = true; $('btnToggleStream').textContent = '停止实况流'; reloadCameraStream(); });
  $('btnCaptureUnderlay').addEventListener('click', () => {
    const img = $('cameraStreamImg');
    if (!img.classList.contains('hidden') && img.naturalWidth > 0) {
      canvas.setUnderlayImage(img);
      switchViewport('canvas');
      showToast('已将当前实况画面铺设为画布底图');
    } else {
      showToast('请先开启并连接实况摄像头流再抓拍底图', 'warn');
    }
  });
  $('btnCamAim').addEventListener('click', async () => {
    const want = !appState.status?.settings?.laserWeakLight;
    await api.jog('laser', { permille: want ? 50 : 0 });
    await refreshStatusOnce();
  });

  // 左下任务控制
  $('btnJobPause').addEventListener('click', async () => { await api.jobAction(appState.status?.job?.jobId || 'active', 'pause'); await refreshStatusOnce(); });
  $('btnJobResume').addEventListener('click', async () => { await api.jobAction(appState.status?.job?.jobId || 'active', 'resume'); await refreshStatusOnce(); });
  $('btnJobStop').addEventListener('click', async () => { await api.jobAction(appState.status?.job?.jobId || 'active', 'abort'); await refreshStatusOnce(); });

  // 右上快捷设置卡片
  $('btnQuickHomeAll').addEventListener('click', async () => { await api.jog('home_all'); showToast('已启动 XYZ 一键回零'); await refreshStatusOnce(); });
  $('btnQuickUnlock').addEventListener('click', async () => { await api.jog('unlock'); showToast('已发送解除急停指令'); await refreshStatusOnce(); });
  $('chkWeakLight').addEventListener('change', async (ev) => {
    await api.jog('laser', { permille: ev.target.checked ? 50 : 0 });
    showToast(ev.target.checked ? '5% 安全弱光定位已开启' : '弱光定位已关闭');
    await refreshStatusOnce();
  });
  $('chkFan').addEventListener('change', async (ev) => {
    await api.jog('fan', { enabled: ev.target.checked });
    showToast(ev.target.checked ? '排烟风扇已开启' : '排烟风扇已关闭');
    await refreshStatusOnce();
  });

  // 右下多标签切换
  $('mainTabNav').addEventListener('click', (ev) => {
    const btn = ev.target.closest('.tab-btn');
    if (!btn) return;
    appState.activeTab = btn.dataset.tab;
    document.querySelectorAll('#mainTabNav .tab-btn').forEach((b) => b.classList.toggle('active', b === btn));
    document.querySelectorAll('.tab-pane').forEach((p) => p.classList.toggle('active', p.id === `pane-${btn.dataset.tab}`));
    if (btn.dataset.tab === 'orders') {
      refreshAdminOrders();
      refreshAdminUsers();
    } else if (btn.dataset.tab === 'diag') {
      refreshServerLogs();
    }
  });

  // Tab 2：用户订单审核事件
  document.querySelectorAll('#adminOrderFilterBar .filter-pill').forEach((p) => {
    p.addEventListener('click', () => {
      appState.orderFilter = p.dataset.orderStatus;
      document.querySelectorAll('#adminOrderFilterBar .filter-pill').forEach((x) => x.classList.toggle('active', x === p));
      refreshAdminOrders();
    });
  });
  $('btnRefreshAdminOrders')?.addEventListener('click', () => {
    refreshAdminOrders();
    refreshAdminUsers();
  });
  $('adminOrdersList')?.addEventListener('click', async (ev) => {
    const prev = ev.target.closest('[data-admin-preview]');
    if (prev) { openOrderPreview(prev.dataset.adminPreview); return; }

    const load = ev.target.closest('[data-admin-load]');
    if (load) { await loadOrderIntoCanvas(load.dataset.adminLoad); return; }

    const approve = ev.target.closest('[data-admin-approve]');
    if (approve) {
      if (approve.disabled) return;
      const oid = approve.dataset.adminApprove;
      const origTxt = approve.textContent;
      approve.disabled = true;
      approve.textContent = '切片派发中…';
      try {
        const cardEl = approve.closest('.order-card');
        const selDid = cardEl?.querySelector('[data-admin-dispatch-sel]')?.value || '';
        const res = await api.approveOrder(oid, { autoStart: true, reviewNote: '调度审批通过并启动加工', deviceId: selDid });
        const brief = formatSliceMetaBrief(res?.job?.slice_meta);
        if (res?.job?.auto_started) {
          showToast(`已批准并开始打印 (${oid})${brief}`);
        } else {
          const rawReason = String(res?.job?.auto_reason || '').trim();
          const hint = rawReason === 'busy_queued'
            ? '当前正在加工，已排入队列，上一单完成后将自动顺延启动'
            : (rawReason ? `暂未自动启动：${rawReason}` : '已入队待打，请核对设备操作锁或点击队列启动');
          showToast(`订单已批准入队 (${oid}) · ${hint}${brief}`, rawReason === 'busy_queued' ? 'info' : 'warn');
        }
        await Promise.all([refreshAdminOrders(), refreshStatusOnce(true)]);
      } catch (err) {
        showToast(`批准失败：${err.serverMessage || err.message}`, 'error');
      } finally {
        approve.disabled = false;
        approve.textContent = origTxt;
      }
      return;
    }

    const queueOnly = ev.target.closest('[data-admin-queue]');
    if (queueOnly) {
      if (queueOnly.disabled) return;
      const oid = queueOnly.dataset.adminQueue;
      const origTxt = queueOnly.textContent;
      queueOnly.disabled = true;
      queueOnly.textContent = '切片入队中…';
      try {
        const cardEl = queueOnly.closest('.order-card');
        const selDid = cardEl?.querySelector('[data-admin-dispatch-sel]')?.value || '';
        const res = await api.approveOrder(oid, { autoStart: false, reviewNote: '调度审批通过（已入队待加工）', deviceId: selDid });
        const brief = formatSliceMetaBrief(res?.job?.slice_meta);
        showToast(`已批准入队 (${oid})${brief}`);
        await Promise.all([refreshAdminOrders(), refreshStatusOnce(true)]);
      } catch (err) {
        showToast(`入队失败：${err.serverMessage || err.message}`, 'error');
      } finally {
        queueOnly.disabled = false;
        queueOnly.textContent = origTxt;
      }
      return;
    }

    const reject = ev.target.closest('[data-admin-reject]');
    if (reject) { openRejectModal(reject.dataset.adminReject); return; }

    const del = ev.target.closest('[data-admin-delete]');
    if (del) {
      const oid = del.dataset.adminDelete;
      try {
        await api.deleteOrder(oid);
        showToast(`已删除订单记录 ${oid}`);
        await refreshAdminOrders();
      } catch (err) {
        showToast(`删除失败：${err.serverMessage || err.message}`, 'error');
      }
    }
  });

  const slicePreviewCtrl = bindSlicePreviewModal({
    api,
    openModal,
    closeModal,
    showToast,
    setStatusMsg,
  });

  async function handleImportProjectJsonFile(file) {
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
      await canvas.loadProjectObjects(items, getCurrentMaterialPreset().preset);
      switchViewport('canvas');
      canvas.fitBed();
      showToast(`已导入可调排版工程：${proj.name || file.name}（共 ${items.length} 层，可逐层自由调节参数）`);
      setStatusMsg(`已加载工程 ${proj.name || file.name}（${items.length} 个独立图层对象）`);
    } catch (err) {
      showToast(`导入工程 JSON 失败：${err?.message || err}`, 'error');
    }
  }

  function openMtjobImportFlow(file) {
    slicePreviewCtrl.openForMtjobFile(file, {
      role: 'admin',
      deviceId: api.selectedDeviceId || appState.status?.deviceId || '',
      onAdminSubmit: async (mtjobFile, inspected, { autoStart, overrides }) => {
        const res = await api.uploadMtjobBinary(mtjobFile, {
          autoStart,
          timelapseEnabled: Boolean($('chkTimelapse')?.checked),
          timelapseIntervalS: Number($('selTimelapseInterval')?.value || 5),
          overrides,
        });
        if (res && res.ok === false) {
          throw new Error(res.error || '下发切片包失败');
        }
        const jobName = res?.name || inspected?.meta?.name || mtjobFile.name;
        if (autoStart) {
          if (res?.auto_started === false && res?.auto_reason) {
            showToast(`已入队未立即启动：${res.auto_reason}`, 'warn');
            setStatusMsg(`切片已加入队列：${jobName}（${res.auto_reason}）`, 'WARN');
          } else {
            showToast(`已导入并启动打印：${jobName}`);
            setStatusMsg(`已下发切片包并启动打印：${jobName}`);
          }
        } else {
          showToast(`已导入切片至待打队列：${jobName}`);
          setStatusMsg(`切片已加入待打队列：${jobName}`);
        }
        await refreshStatusOnce(true);
      },
    });
  }

  bindNameplateModal({
    api,
    canvas,
    getMaterialDefaults: () => getCurrentMaterialPreset().preset,
    showToast,
    onInsertMeta: (meta) => {
      setStatusMsg(`已插入工业追溯铭牌 ${meta.product_handle}（批次 ${meta.batch_no}）`);
    },
  });

  faultDrillCtrl = bindFaultDrillModal({
    api,
    getDevices: () => appState.devices || [],
    getCurrentDeviceId: () => api.selectedDeviceId || appState.status?.deviceId || '',
    onChanged: async () => {
      await Promise.all([refreshDevices(), refreshStatusOnce(true), refreshIotEvents(), refreshServerLogs()]);
    },
    showToast,
  });

  securityDrillCtrl = bindSecurityDrillModal({
    api,
    onChanged: async () => {
      await Promise.all([refreshServerLogs(), refreshIotEvents()]);
    },
    showToast,
  });

  iiotHubCtrl = bindIiotHubModal({
    api,
    onChanged: async () => {
      await Promise.all([refreshServerLogs(), refreshDevices()]);
    },
    showToast,
  });

  $('btnPreviewOrderSlice')?.addEventListener('click', async () => {
    if (!appState.previewOrderId) return;
    try {
      const res = await api.getOrder(appState.previewOrderId);
      if (!res?.ok || !res.order?.project) {
        showToast('未找到订单工程数据，无法切片预览', 'warn');
        return;
      }
      const o = res.order;
      closeModal('orderPreviewModal');
      await slicePreviewCtrl.openForProject(
        {
          name: o.title || o.order_id,
          material: o.material,
          thickness_mm: o.thickness_mm,
          z_mode: o.z_mode,
          region_polygon: canvas.regionPolygon,
          project: o.project,
        },
        `订单切片预览 — ${o.title}（${o.username}）`
      );
    } catch (err) {
      showToast(`读取订单工程失败：${err.serverMessage || err.message}`, 'error');
    }
  });

  $('btnPreviewLoadCanvas')?.addEventListener('click', async () => {
    if (!appState.previewOrderId) return;
    closeModal('orderPreviewModal');
    await loadOrderIntoCanvas(appState.previewOrderId);
  });

  document.querySelectorAll('#rejectPresetBtns [data-reject-text]').forEach((b) => {
    b.addEventListener('click', () => { $('inpRejectReason').value = b.dataset.rejectText; });
  });

  $('btnConfirmRejectOrder')?.addEventListener('click', async () => {
    if (!appState.rejectOrderId) return;
    const reason = $('inpRejectReason').value.trim() || '参数或排版不符合安全要求，请调整后重新提交';
    try {
      await api.rejectOrder(appState.rejectOrderId, reason);
      closeModal('rejectOrderModal');
      showToast(`已驳回订单 ${appState.rejectOrderId}`, 'warn');
      await refreshAdminOrders();
    } catch (err) {
      showToast(`驳回失败：${err.serverMessage || err.message}`, 'error');
    }
  });

  $('btnToggleBridgeTok')?.addEventListener('click', () => {
    const inp = $('cfgBridgeToken');
    const show = inp.type === 'password';
    inp.type = show ? 'text' : 'password';
    $('btnToggleBridgeTok').textContent = show ? '隐藏' : '显示';
  });

  $('btnCopyBridgeTok')?.addEventListener('click', async () => {
    const val = $('cfgBridgeToken')?.value || '';
    if (!val) return;
    try {
      await navigator.clipboard.writeText(val);
      showToast('已复制 RDK 主动桥接令牌');
    } catch { showToast('复制失败，请手动选中复制', 'warn'); }
  });

  $('btnRotateBridgeTok')?.addEventListener('click', async () => {
    try {
      const res = await api.rotateAdminBridgeToken();
      if (res?.ok && res.bridge) {
        renderBridgeSummaryUI(res.bridge);
        showToast('已重置桥接令牌，请同步更新 RDK 的 cloud_relay.json', 'warn');
      }
    } catch (err) {
      showToast(`重置失败：${err.serverMessage || err.message}`, 'error');
    }
  });

  $('btnSaveWebhookCfg')?.addEventListener('click', async () => {
    const payload = {
      enabled: $('cfgWebhookEnabled').checked,
      provider: $('cfgWebhookProvider').value,
      cooldown_s: Math.max(5, Number($('cfgWebhookCooldown').value) || 60),
      notify_order: $('cfgWebhookOrder').checked,
      notify_alarm: $('cfgWebhookAlarm').checked,
    };
    const urlVal = $('cfgWebhookUrl').value.trim();
    if (urlVal) payload.url = urlVal;
    try {
      const res = await api.saveAdminWebhook(payload);
      if (res?.ok && res.webhook) renderWebhookConfigUI(res.webhook);
      showToast('Webhook 告警通知配置已保存');
    } catch (err) {
      showToast(`保存 Webhook 失败：${err.serverMessage || err.message}`, 'error');
    }
  });

  $('btnTestWebhook')?.addEventListener('click', async () => {
    try {
      const res = await api.testAdminWebhook();
      if (res?.ok) showToast('测试通知已发送，请检查群机器人消息');
      else showToast(`测试推送未送达：${res?.result?.skipped || res?.result?.error || '请检查 Webhook 地址'}`, 'warn');
    } catch (err) {
      showToast(`测试通知失败：${err.serverMessage || err.message}`, 'error');
    }
  });

  $('btnRefreshEvents')?.addEventListener('click', async () => {
    await refreshIotEvents();
    showToast('告警事件列表已刷新');
  });

  $('iotEventsList')?.addEventListener('click', async (ev) => {
    const ackBtn = ev.target.closest('[data-ack-ev]');
    if (ackBtn) {
      const id = ackBtn.dataset.ackEv;
      try {
        await api.ackIotEvent(id);
        showToast(`已确认告警 #${id}`);
        await refreshIotEvents();
      } catch (err) {
        showToast(`确认失败：${err.serverMessage || err.message}`, 'error');
      }
      return;
    }
    const snapBtn = ev.target.closest('[data-view-ev-snap]');
    if (snapBtn) {
      const id = snapBtn.dataset.viewEvSnap;
      $('orderPreviewTitle').textContent = `告警现场抓拍 — ${snapBtn.dataset.evTitle || `#${id}`}`;
      $('orderPreviewImg').src = `/api/v1/iot/events/${encodeURIComponent(id)}/snapshot?t=${Date.now()}`;
      $('orderPreviewImg').classList.remove('hidden');
      $('orderPreviewMeta').innerHTML = `<div class="info-item"><span>事件编号</span><strong>#${escapeHtml(id)}</strong></div>`;
      openModal('orderPreviewModal');
    }
  });

  $('btnSaveUpstreamCfg')?.addEventListener('click', async () => {
    const baseUrl = $('cfgUpstreamBaseUrl').value.trim();
    const cameraUrl = $('cfgUpstreamCameraUrl').value.trim();
    const tokenVal = $('cfgUpstreamToken').value.trim();
    try {
      const payload = { baseUrl, cameraUrl };
      if (tokenVal) payload.token = tokenVal;
      await api.saveAdminUpstream(payload);
      showToast(baseUrl ? `已保存云端上游桥接：${baseUrl}` : '已切换为云端内置仿真状态机');
      await refreshStatusOnce();
    } catch (err) {
      showToast(`保存上游桥接失败：${err.serverMessage || err.message}`, 'error');
    }
  });

  // Tab 1 全局参数
  $('selMaterial').addEventListener('change', () => onMaterialChanged(true));
  $('btnApplyMatAll').addEventListener('click', () => {
    const { preset } = getCurrentMaterialPreset();
    for (const o of canvas.objects) {
      if (o.kind === 'vector') {
        const d = preset[o.processType] || preset.vector_engrave;
        o.power = d.power; o.speed = d.speed; o.minPower = d.minPower; o.passes = d.passes; o.zStep = d.zStep; o.customLocked = false;
      } else if (o.kind === 'raster') {
        o.rasterParams.power = preset.raster_engrave.power;
        o.rasterParams.speed = preset.raster_engrave.speed;
        o.rasterParams.customLocked = false;
      }
    }
    syncSelectedInspector();
    showToast('已将全部对象参数重置为当前料板建议值');
  });
  $('selZMode').addEventListener('change', refreshZFocusPreview);
  $('inpThickness').addEventListener('change', async () => {
    refreshZFocusPreview();
    await api.calibrationHeight('set_thickness', { thickness_mm: Number($('inpThickness').value || 3.0) });
  });

  // 对象组合树交互
  $('objectTree').addEventListener('click', (ev) => {
    const chk = ev.target.closest('input[data-chk-obj]');
    if (chk) {
      const id = chk.dataset.chkObj;
      if (chk.checked) appState.checkedObjectIds.add(id); else appState.checkedObjectIds.delete(id);
      updateObjActionButtons();
      return;
    }
    const gNode = ev.target.closest('[data-select-group]');
    if (gNode) { canvas.selectGroup(gNode.dataset.selectGroup); return; }
    const oNode = ev.target.closest('[data-select-obj]');
    if (oNode) { canvas.selectObject(oNode.dataset.selectObj); }
  });

  $('btnObjGroup').addEventListener('click', () => {
    const ids = appState.checkedObjectIds.size >= 2
      ? Array.from(appState.checkedObjectIds)
      : canvas.objects.filter((o) => !o.groupId).map((o) => o.id);
    if (ids.length < 2) { showToast('请勾选至少 2 个对象进行组合', 'warn'); return; }
    canvas.groupObjects(ids);
    appState.checkedObjectIds.clear();
    showToast(`已组合 ${ids.length} 个对象，拖动缩放同步对齐`);
  });
  $('btnObjUngroup').addEventListener('click', () => { if (canvas.ungroupActive()) showToast('已解散当前组合'); });
  $('btnObjDup').addEventListener('click', () => canvas.duplicateSelected());
  $('btnObjDel').addEventListener('click', () => canvas.removeSelected());
  $('btnObjUp').addEventListener('click', () => canvas.moveSelectedOrder(-1));
  $('btnObjDown').addEventListener('click', () => canvas.moveSelectedOrder(1));
  $('btnObjClear').addEventListener('click', () => canvas.clearAll());

  // 组合页交互
  $('btnGroupRename').addEventListener('click', () => {
    if (canvas.selectedGroupId) canvas.renameGroup(canvas.selectedGroupId, $('inpGroupName').value);
  });
  $('btnGroupUngroupInline').addEventListener('click', () => canvas.ungroupActive());
  $('groupMembersList').addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-focus-member]');
    if (btn) canvas.selectObject(btn.dataset.focusMember);
  });
  $('btnGroupResetMat').addEventListener('click', () => {
    if (!canvas.selectedGroupId) return;
    const { preset } = getCurrentMaterialPreset();
    for (const o of canvas.getGroupMembers(canvas.selectedGroupId)) {
      if (o.kind === 'vector') {
        const d = preset[o.processType] || preset.vector_engrave;
        o.power = d.power; o.speed = d.speed; o.passes = d.passes; o.customLocked = false;
      } else if (o.kind === 'raster') {
        o.rasterParams.power = preset.raster_engrave.power; o.rasterParams.speed = preset.raster_engrave.speed;
      }
    }
    syncSelectedInspector();
    showToast('已整组套用当前料板推荐参数');
  });
  $('btnRasBackGroup').addEventListener('click', () => { const s = canvas.selectedObject(); if (s?.groupId) canvas.selectGroup(s.groupId); });
  $('btnVecBackGroup').addEventListener('click', () => { const s = canvas.selectedObject(); if (s?.groupId) canvas.selectGroup(s.groupId); });

  // 位图对象参数绑定
  const bindRasterParam = (id, fn) => $(id).addEventListener('change', () => {
    if (appState.syncingInputs) return;
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'raster') return;
    fn(sel, sel.rasterParams);
    syncSelectedInspector();
    canvas.render();
  });
  bindRasterParam('inpRasPower', (_, rp) => { rp.power = Math.max(0, Math.min(1000, Number($('inpRasPower').value) || 0)); rp.customLocked = true; });
  bindRasterParam('inpRasSpeed', (_, rp) => { rp.speed = Math.max(5, Math.min(140, Number($('inpRasSpeed').value) || 30)); rp.customLocked = true; });
  bindRasterParam('selRasMode', (_, rp) => { rp.mode = $('selRasMode').value; });
  bindRasterParam('inpRasGamma', (_, rp) => { rp.gamma = Number($('inpRasGamma').value) || 1.0; });
  bindRasterParam('inpRasDotGain', (_, rp) => { rp.dotGain = Number($('inpRasDotGain').value) || 0; });
  bindRasterParam('inpRasSharpen', (_, rp) => { rp.sharpen = Number($('inpRasSharpen').value) || 0; });
  bindRasterParam('chkPreserveNativeRes', (_, rp) => { rp.preserveNativeRes = $('chkPreserveNativeRes').checked; });
  bindRasterParam('chkIslandMode', (_, rp) => { rp.islandMode = $('chkIslandMode').checked; });
  bindRasterParam('inpLineInterval', (_, rp) => { rp.lineInterval = Number($('inpLineInterval').value) || 0.15; });
  bindRasterParam('inpOverscan', (_, rp) => { rp.overscan = Number($('inpOverscan').value) || 6.0; });
  bindRasterParam('inpBacklash', (_, rp) => { rp.backlash = Number($('inpBacklash').value) || 0.0; });
  bindRasterParam('selScanAxis', (_, rp) => { rp.scanAxis = $('selScanAxis').value; });
  bindRasterParam('selScanDir', (_, rp) => { rp.bidirectional = $('selScanDir').value === 'bi'; });
  ['inpCropL', 'inpCropT', 'inpCropR', 'inpCropB'].forEach((id) => bindRasterParam(id, (sel) => {
    const l = Math.min(90, Math.max(0, Number($('inpCropL').value) || 0)) / 100;
    const t = Math.min(90, Math.max(0, Number($('inpCropT').value) || 0)) / 100;
    const r = Math.min(100, Math.max(l * 100 + 5, Number($('inpCropR').value) || 100)) / 100;
    const b = Math.min(100, Math.max(t * 100 + 5, Number($('inpCropB').value) || 100)) / 100;
    sel.cropBox = [l, t, r, b];
  }));
  $('btnRasResetMat').addEventListener('click', () => {
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'raster') return;
    const d = getCurrentMaterialPreset().preset.raster_engrave;
    sel.rasterParams.power = d.power; sel.rasterParams.speed = d.speed; sel.rasterParams.customLocked = false;
    syncSelectedInspector();
  });

  // 矢量对象参数绑定
  $('vecProcBtns').addEventListener('click', (ev) => {
    const btn = ev.target.closest('.proc-btn');
    const sel = canvas.selectedObject();
    if (!btn || !sel || sel.kind !== 'vector') return;
    sel.processType = btn.dataset.proc;
    if (!sel.customLocked) {
      const d = getCurrentMaterialPreset().preset[sel.processType];
      if (d) { sel.power = d.power; sel.speed = d.speed; sel.minPower = d.minPower; sel.passes = d.passes; sel.zStep = d.zStep; }
    }
    syncSelectedInspector();
    canvas.render();
  });
  const bindVecParam = (id, fn) => $(id).addEventListener('change', () => {
    if (appState.syncingInputs) return;
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'vector') return;
    fn(sel);
    syncSelectedInspector();
    canvas.render();
  });
  bindVecParam('inpVecPower', (o) => { o.power = Math.max(0, Math.min(1000, Number($('inpVecPower').value) || 0)); o.customLocked = true; });
  bindVecParam('inpVecMinPower', (o) => { o.minPower = Math.max(0, Math.min(1000, Number($('inpVecMinPower').value) || 0)); o.customLocked = true; });
  bindVecParam('inpVecSpeed', (o) => { o.speed = Math.max(0.5, Math.min(140, Number($('inpVecSpeed').value) || 30)); o.customLocked = true; });
  bindVecParam('inpVecPasses', (o) => { o.passes = Math.max(1, Math.min(50, Math.round(Number($('inpVecPasses').value) || 1))); o.customLocked = true; });
  bindVecParam('inpVecZStep', (o) => { o.zStep = Math.max(0, Math.min(10, Number($('inpVecZStep').value) || 0)); o.customLocked = true; });
  bindVecParam('chkVecCustomLock', (o) => { o.customLocked = $('chkVecCustomLock').checked; });
  bindVecParam('inpVecRadius', (o) => {
    o.cornerRadius = Math.max(0, Math.min(50, Number($('inpVecRadius').value) || 0));
    if (['rect', 'round_rect'].includes(o.shapeKind)) {
      o.shapeKind = o.cornerRadius > 0 ? 'round_rect' : 'rect';
      o.paths = buildShapeLocalPaths(o.shapeKind, o.w, o.h, { cornerRadius: o.cornerRadius });
    }
  });
  $('btnVecResetMat').addEventListener('click', () => {
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'vector') return;
    const d = getCurrentMaterialPreset().preset[sel.processType] || getCurrentMaterialPreset().preset.vector_engrave;
    sel.power = d.power; sel.speed = d.speed; sel.minPower = d.minPower; sel.passes = d.passes; sel.zStep = d.zStep; sel.customLocked = false;
    syncSelectedInspector();
  });
  $('btnVecClose').addEventListener('click', () => {
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'vector' || !sel.paths) return;
    sel.paths.forEach((p) => { if (!p.closed && p.points.length >= 3) { p.points.push(p.points[0]); p.closed = true; } });
    canvas.render();
  });
  $('btnVecOpen').addEventListener('click', () => {
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'vector' || !sel.paths) return;
    sel.paths.forEach((p) => { if (p.closed && p.points.length > 2) { p.points.pop(); p.closed = false; } });
    canvas.render();
  });
  $('btnVecSplit').addEventListener('click', () => {
    const sel = canvas.selectedObject();
    if (!sel || sel.kind !== 'vector' || !sel.paths || sel.paths.length < 2) { showToast('当前对象仅包含单条笔画', 'warn'); return; }
    const { preset } = getCurrentMaterialPreset();
    const parts = sel.paths;
    canvas.removeSelected();
    parts.forEach((p, idx) => {
      canvas.addVectorObject({ name: `${sel.name}_${idx + 1}`, x: sel.x, y: sel.y, w: sel.w, h: sel.h, paths: [p], processType: sel.processType, matDefaults: preset });
    });
  });

  // 标尺对象参数绑定
  ['inpPresetPower', 'inpPresetSpeed', 'inpPresetOverscan', 'selPresetAxis'].forEach((id) => {
    $(id).addEventListener('change', () => {
      const sel = canvas.selectedObject();
      if (!sel || sel.kind !== 'preset') return;
      sel.presetParams.power = Number($('inpPresetPower').value) || 300;
      sel.presetParams.speed = Number($('inpPresetSpeed').value) || 40;
      sel.presetParams.overscan = Number($('inpPresetOverscan').value) || 6;
      sel.presetParams.scanAxis = $('selPresetAxis').value;
      sel.name = `双向对齐标尺_${sel.presetParams.scanAxis.toUpperCase()}`;
      syncSelectedInspector();
      canvas.render();
    });
  });

  // 底部常驻导出、切片预览与下发
  $('chkTimelapse').addEventListener('change', (ev) => { $('selTimelapseInterval').disabled = !ev.target.checked; });
  $('btnExportProject').addEventListener('click', exportProjectJson);
  $('btnExportMtjob')?.addEventListener('click', exportSliceMtjob);
  $('btnSlicePreview').addEventListener('click', () => {
    const payload = buildProjectPayload();
    slicePreviewCtrl.openForProject(payload, `切片后图像预览 — ${payload.name.replace(/\.mtjob$/i, '')}`);
  });
  $('btnSendQueueOnly').addEventListener('click', () => sendWorkspaceToRdk(false));
  $('btnSendAutoPrint').addEventListener('click', () => sendWorkspaceToRdk(true));

  // Tab 2：XYZ 与围栏（同时支持定距点动与按住连移，含公网 0.9s 租约续约与松手防粘键保护）
  const REMOTE_HOLD_LEASE_S = 0.9;
  const REMOTE_HOLD_RENEW_MS = 220;
  let jogHoldSeq = 0;
  let activeJogHold = null;

  function syncJogModeUi() {
    const isHold = appState.jogMode === 'hold';
    $('btnJogModeStep').classList.toggle('active', !isHold);
    $('btnJogModeHold').classList.toggle('active', isHold);
    $('stepPills')?.classList.toggle('disabled-mode', isHold);
  }

  function stopJogHold(reason = 'release', { sendRelease = true } = {}) {
    const cur = activeJogHold;
    if (!cur) return;
    activeJogHold = null;
    if (cur.renewTimer) clearInterval(cur.renewTimer);
    cur.btn?.classList.remove('holding');
    try {
      if (cur.pointerId !== null && cur.btn?.hasPointerCapture?.(cur.pointerId)) {
        cur.btn.releasePointerCapture(cur.pointerId);
      }
    } catch {}
    if (sendRelease) {
      api.jog('release').catch(() => {});
      setTimeout(() => { refreshStatusOnce(false).catch(() => {}); }, 120);
    }
    if (reason === 'mode_switch') {
      setStatusMsg('已切换点动模式并平稳停机');
    }
  }

  function startJogHold(btn, { axis, direction, rpm, pointerId = null }) {
    // 若已有旧连移会话先彻底清理，避免双键粘连
    if (activeJogHold) {
      stopJogHold('restart', { sendRelease: true });
    }
    const seq = ++jogHoldSeq;
    const state = {
      seq,
      btn,
      axis,
      direction,
      rpm,
      pointerId,
      renewTimer: null,
      renewInFlight: false,
      tickCount: 0,
    };
    activeJogHold = state;
    btn.classList.add('holding');
    try {
      if (pointerId !== null && btn.setPointerCapture) {
        btn.setPointerCapture(pointerId);
      }
    } catch {}

    // 立即下发 hold；若返回时用户已松手则强制补发 release，彻底杜绝网络乱序粘键
    api.jog('hold', { axis, direction, rpm, lease_s: REMOTE_HOLD_LEASE_S })
      .then((res) => {
        if (activeJogHold?.seq !== seq) {
          api.jog('release').catch(() => {});
          return;
        }
        if (res && res.ok === false) {
          stopJogHold('rejected', { sendRelease: false });
          if (res.error) showToast(res.error, 'warn');
          refreshStatusOnce(false).catch(() => {});
        }
      })
      .catch((err) => {
        if (activeJogHold?.seq === seq) {
          stopJogHold('error', { sendRelease: false });
          showToast(`按住连移启动失败：${err.serverMessage || err.message || '设备未就绪'}`, 'warn');
        }
      });

    state.renewTimer = setInterval(() => {
      if (activeJogHold?.seq !== seq) {
        clearInterval(state.renewTimer);
        return;
      }
      if (state.renewInFlight) return;
      state.renewInFlight = true;
      state.tickCount += 1;
      api.jog('renew', { axis, direction, rpm, lease_s: REMOTE_HOLD_LEASE_S })
        .then((res) => {
          if (activeJogHold?.seq === seq && res && res.active === false) {
            // 远端因限位或租约已主动停机，前端同步复位高亮
            stopJogHold('remote_stopped', { sendRelease: false });
            refreshStatusOnce(false).catch(() => {});
          }
        })
        .catch(() => {})
        .finally(() => {
          state.renewInFlight = false;
          if (activeJogHold?.seq === seq && state.tickCount % 2 === 0) {
            refreshStatusOnce(false).catch(() => {});
          }
        });
    }, REMOTE_HOLD_RENEW_MS);
  }

  function bindJogPadButton(btn, { axis, direction, getRpm, onStepClick }) {
    if (!btn) return;
    btn.addEventListener('contextmenu', (ev) => {
      if (appState.jogMode === 'hold') ev.preventDefault();
    });
    btn.addEventListener('pointerdown', (ev) => {
      if (appState.jogMode !== 'hold') return;
      if (ev.button !== undefined && ev.button !== 0) return;
      ev.preventDefault();
      startJogHold(btn, { axis, direction, rpm: getRpm(), pointerId: ev.pointerId ?? null });
    });
    const endHandler = () => {
      if (activeJogHold?.btn === btn) {
        stopJogHold('pointer_end', { sendRelease: true });
      }
    };
    btn.addEventListener('pointerup', endHandler);
    btn.addEventListener('pointercancel', endHandler);
    btn.addEventListener('lostpointercapture', endHandler);
    btn.addEventListener('click', async () => {
      if (appState.jogMode === 'hold') return;
      await onStepClick();
    });
  }

  window.addEventListener('blur', () => stopJogHold('window_blur', { sendRelease: true }));
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stopJogHold('tab_hidden', { sendRelease: true });
  });

  $('btnJogModeStep').addEventListener('click', () => {
    stopJogHold('mode_switch', { sendRelease: true });
    appState.jogMode = 'step';
    syncJogModeUi();
  });
  $('btnJogModeHold').addEventListener('click', () => {
    stopJogHold('mode_switch', { sendRelease: true });
    appState.jogMode = 'hold';
    syncJogModeUi();
  });
  syncJogModeUi();

  $('stepPills').addEventListener('click', (ev) => {
    const p = ev.target.closest('.step-pill');
    if (!p) return;
    appState.stepMm = Number(p.dataset.step);
    document.querySelectorAll('#stepPills .step-pill').forEach((x) => x.classList.toggle('active', x === p));
  });
  $('inpManualRpm').addEventListener('change', (ev) => { appState.manualRpm = Number(ev.target.value) || 45; });
  $('btnPadStop').addEventListener('click', async () => {
    stopJogHold('pad_stop', { sendRelease: false });
    await api.jog('stop');
    showToast('已发送平稳停止');
    await refreshStatusOnce();
  });

  document.querySelectorAll('#xyJogGrid .jog-btn[data-dir]').forEach((btn) => {
    const dir = String(btn.dataset.dir || '').toUpperCase();
    const dx = Number(btn.dataset.dx), dy = Number(btn.dataset.dy);
    bindJogPadButton(btn, {
      axis: 'XY',
      direction: dir,
      getRpm: () => Math.max(10, Math.min(180, Number($('inpManualRpm').value) || appState.manualRpm || 45)),
      onStepClick: async () => {
        await api.jog('step', { dx: dx * appState.stepMm, dy: dy * appState.stepMm, rpm: appState.manualRpm });
        await refreshStatusOnce();
      },
    });
  });
  bindJogPadButton($('btnZUp'), {
    axis: 'Z',
    direction: 'U',
    getRpm: () => 35,
    onStepClick: async () => {
      await api.jog('z_step', { dz_mm: Math.min(appState.stepMm, 10), rpm: 35 });
      await refreshStatusOnce();
    },
  });
  bindJogPadButton($('btnZDown'), {
    axis: 'Z',
    direction: 'D',
    getRpm: () => 35,
    onStepClick: async () => {
      await api.jog('z_step', { dz_mm: -Math.min(appState.stepMm, 10), rpm: 35 });
      await refreshStatusOnce();
    },
  });
  $('btnSendGotoXy').addEventListener('click', async () => {
    await api.jog('goto', { x: Number($('inpGotoX').value), y: Number($('inpGotoY').value), rpm: appState.manualRpm });
    await refreshStatusOnce();
  });
  $('btnSendGotoZ').addEventListener('click', async () => {
    await api.jog('z_goto', { z_mm: Number($('inpGotoZ').value), rpm: 35 });
    await refreshStatusOnce();
  });

  document.querySelectorAll('[data-jog-action]').forEach((b) => {
    b.addEventListener('click', async () => {
      const act = b.dataset.jogAction;
      await api.jog(act, act === 'home_xy' ? { axes: 'XY' } : {});
      showToast(`已发送指令：${b.textContent}`);
      await refreshStatusOnce();
    });
  });
  $('btnXyzFan').addEventListener('click', async () => {
    await api.jog('fan', { enabled: !appState.status?.settings?.fanOn });
    await refreshStatusOnce();
  });
  $('btnXyzAim').addEventListener('click', async () => {
    await api.jog('laser', { permille: appState.status?.settings?.laserWeakLight ? 0 : 50 });
    await refreshStatusOnce();
  });

  // 摄像头/XYZ 共用标定快捷键
  document.querySelectorAll('[data-cal-height]').forEach((b) => {
    b.addEventListener('click', async () => {
      await api.calibrationHeight(b.dataset.calHeight);
      showToast(b.dataset.calHeight === 'set_bed' ? '已重置空台面基准为 -56.0 mm' : '已锁存当前 Z 为焦面');
      await refreshStatusOnce();
    });
  });
  document.querySelectorAll('[data-cal-region]').forEach((b) => {
    b.addEventListener('click', async () => {
      await api.calibrationRegion(b.dataset.calRegion, { inset_mm: Number($('inpRegInset').value || 0) });
      showToast(`围栏操作已执行：${b.textContent}`);
      await refreshStatusOnce();
    });
  });
  document.querySelectorAll('[data-quick-step]').forEach((b) => {
    b.addEventListener('click', async () => {
      const [dx, dy] = b.dataset.quickStep.split(',').map(Number);
      await api.jog('step', { dx, dy, rpm: 45 });
      await refreshStatusOnce();
    });
  });

  // 安全围栏面板交互
  $('btnFenceEditPanel').addEventListener('click', () => setFenceEditMode(!canvas.fenceEditMode));
  $('btnFenceFullBed').addEventListener('click', () => {
    const pts = [[0, 0], [280, 0], [280, 180], [0, 180]];
    syncRegionSpinners(pts);
    canvas.setRegionPolygon(pts);
  });
  ['inpRegX0', 'inpRegX1', 'inpRegY0', 'inpRegY1'].forEach((id) => {
    $(id).addEventListener('change', () => {
      const pts = getRegionPointsFromSpinners();
      canvas.setRegionPolygon(pts);
      syncRegionSpinners(pts);
    });
  });
  $('btnReadRegion').addEventListener('click', async () => {
    const poly = await api.readRegionFromDevice();
    canvas.setRegionPolygon(poly);
    if (poly) syncRegionSpinners(poly);
    showToast('已从设备读取安全围栏');
  });
  $('btnSaveRegion').addEventListener('click', async () => {
    const pts = getRegionPointsFromSpinners();
    await api.saveRegionPolygon(pts, 'rect', Number($('inpRegInset').value || 0));
    setFenceEditMode(false);
    showToast('打印板围栏已同步保存至设备');
    await refreshStatusOnce();
  });
  $('btnClearRegion').addEventListener('click', async () => {
    await api.calibrationRegion('clear_region');
    setFenceEditMode(false);
    canvas.setRegionPolygon(null);
    showToast('已清除安全围栏（恢复 280×180 mm 全幅面）');
    await refreshStatusOnce();
  });

  // Tab 3：队列与历史
  $('queueList').addEventListener('click', (ev) => {
    const it = ev.target.closest('.queue-item');
    if (!it) return;
    appState.selectedQueueId = it.dataset.jobId;
    document.querySelectorAll('#queueList .queue-item').forEach((x) => x.classList.toggle('selected', x === it));
  });
  $('btnTriggerJobUpload').addEventListener('click', () => $('inpJobUpload').click());
  $('inpJobUpload').addEventListener('change', (ev) => {
    const file = ev.target.files?.[0];
    if (file) openMtjobImportFlow(file);
    ev.target.value = '';
  });
  $('btnRefreshQueue').addEventListener('click', refreshStatusOnce);
  $('btnStartSelectedJob').addEventListener('click', async () => {
    if (!appState.selectedQueueId) return;
    await api.jobAction(appState.selectedQueueId, 'start');
    showToast('已启动选中任务');
    await refreshStatusOnce();
  });
  $('btnRequeueJob').addEventListener('click', async () => {
    if (!appState.selectedQueueId) return;
    await api.jobAction(appState.selectedQueueId, 'requeue');
    showToast('已重新加入待打队列');
    await refreshStatusOnce();
  });
  $('btnDownloadTl').addEventListener('click', () => {
    if (!appState.selectedQueueId) return;
    const url = api.resolveUrl(`${cfg.endpoints.timelapseMedia}/${encodeURIComponent(appState.selectedQueueId)}`);
    window.open(url, '_blank');
  });
  $('demoShapesGrid').addEventListener('click', async (ev) => {
    const b = ev.target.closest('.shape-btn');
    if (!b) return;
    await api.sendRawCommand(`DEMO=START,${b.dataset.shapeId}`);
    switchViewport('canvas');
    showToast(`已启动演示轨迹：${b.textContent}`);
    await refreshStatusOnce();
  });
  $('btnStopDemo').addEventListener('click', async () => { await api.sendRawCommand('DEMO=STOP'); await refreshStatusOnce(); });

  // Tab 5：端侧 AI 视觉安全演练（严格默认 drillOnly=true，零物理风险）
  const runVisionDrill = async (scenario, label) => {
    const out = $('visionDemoResult');
    out.textContent = `正在向 RDK X5 端侧视觉哨兵注入「${label}」测试帧序列…`;
    try {
      const res = await api.triggerVisionTestFrame({ scenario, drillOnly: true });
      const r = res?.result || {};
      const boxTxt = Array.isArray(r.bbox) ? ` · 检测框 [${r.bbox.map((x) => Number(x).toFixed(2)).join(', ')}]` : '';
      out.textContent =
        `[演练完成] ${r.summary || label} · 后端 ${r.ai_backend || 'multi_feature_cv'} (${Number(r.infer_ms || 0).toFixed(1)} ms) · ` +
        `明火分 ${(Number(r.fire_score || 0) * 100).toFixed(0)}% · 浓烟分 ${(Number(r.smoke_score || 0) * 100).toFixed(0)}%${boxTxt}`;
      showToast(r.summary || `${label}完成`);
      setTimeout(() => refreshIotEvents(), 450);
    } catch (err) {
      out.textContent = `演练失败：${err.serverMessage || err.message}`;
      showToast(`视觉演练失败：${err.serverMessage || err.message}`, 'error');
    }
  };
  $('btnVisionDemoFlame').addEventListener('click', () => runVisionDrill('flame_drill', '明火识别演练'));
  $('btnVisionDemoBlue').addEventListener('click', () => runVisionDrill('blue_laser_safe', '450nm 蓝光抗误报验证'));
  $('btnVisionDemoSmoke').addEventListener('click', () => runVisionDrill('smoke_drill', '浓烟雾化预警演练'));

  // Tab 5：日志与终端
  $('btnClearLogs').addEventListener('click', async () => {
    await refreshServerLogs();
    showToast('已刷新服务端审计日志');
  });
  const sendConsole = async () => {
    const raw = $('inpRawCmd').value.trim();
    if (!raw) return;
    const res = await api.sendRawCommand(raw);
    setStatusMsg(`已发送指令：${res?.frame || raw}`);
    $('inpRawCmd').value = '';
    await refreshStatusOnce();
  };
  $('btnSendRawCmd').addEventListener('click', sendConsole);
  $('inpRawCmd').addEventListener('keydown', (ev) => { if (ev.key === 'Enter') sendConsole(); });

  // 弹窗操作
  document.querySelectorAll('[data-close-modal]').forEach((b) => b.addEventListener('click', () => closeModal(b.dataset.closeModal)));
  document.querySelectorAll('.modal-backdrop').forEach((bg) => bg.addEventListener('click', (ev) => { if (ev.target === bg) closeModal(bg.id); }));

  $('btnPairPin').addEventListener('click', async () => {
    const base = $('cfgApiBaseUrl').value.trim();
    const pin = $('cfgPairPin').value.trim();
    if (!pin) { showToast('请输入 RDK 屏幕上显示的 6 位 PIN 码', 'warn'); return; }
    api.saveRuntimeConfig({ apiBaseUrl: base, transportMode: 'rdk' });
    try {
      const res = await api.pairWithPin(pin);
      $('cfgAuthToken').value = res.token || '';
      $('cfgTransportMode').value = 'rdk';
      showToast('RDK 6 位 PIN 配对成功，Token 已持久化保存');
      await refreshStatusOnce();
    } catch (err) {
      showToast(`配对失败：${err.message}`, 'error');
    }
  });

  $('btnSaveApiCfg').addEventListener('click', async () => {
    api.saveRuntimeConfig({
      transportMode: $('cfgTransportMode').value,
      pollIntervalMs: Math.max(250, Number($('cfgPollMs').value) || 800),
      apiBaseUrl: $('cfgApiBaseUrl').value.trim(),
      wsUrl: $('cfgWsUrl').value.trim(),
      cameraStreamUrl: $('cfgCameraUrl').value.trim(),
      authToken: $('cfgAuthToken').value.trim(),
    });
    closeModal('apiConfigModal');
    reloadCameraStream();
    restartPolling();
    await refreshStatusOnce();
    showToast('接口配置已保存并重新连接');
  });

  $('btnResetApiCfg').addEventListener('click', () => {
    $('cfgTransportMode').value = cfg.transportMode;
    $('cfgPollMs').value = cfg.pollIntervalMs;
    $('cfgApiBaseUrl').value = cfg.apiBaseUrl;
    $('cfgWsUrl').value = cfg.wsUrl;
    $('cfgCameraUrl').value = cfg.cameraStreamUrl;
    $('cfgAuthToken').value = '';
  });

  $('btnCopyDeviceJson').addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(appState.status || {}, null, 2));
      showToast('已复制设备状态 JSON 到剪贴板');
    } catch { showToast('复制失败，请检查剪贴板权限', 'warn'); }
  });
}

/* ==================== 启动初始化 ==================== */

async function bootstrap() {
  try {
    const me = await api.getMe();
    if (me?.ok && me.user) {
      if (me.user.role !== 'admin') {
        window.location.replace('/user.html');
        return;
      }
      appState.me = me.user;
      if ($('adminIdentityPill')) {
        $('adminIdentityPill').textContent = `管理员 · ${me.user.display_name || me.user.username}`;
      }
    }
  } catch (err) {
    if (err?.status === 401) {
      window.location.replace('/');
      return;
    }
  }

  initMaterialSelector();
  renderMotorsAndDemo();

  canvas = new WorkspaceCanvas2D($('bedCanvas'), cfg.machine, {
    getMatDefaults: () => getCurrentMaterialPreset().preset,
    onObjectsChanged: () => syncSelectedInspector(),
    onSelectionChanged: () => syncSelectedInspector(),
    onTransformChanged: () => syncTransformBar(),
    onRegionEdited: (poly) => syncRegionSpinners(poly),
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
      banner.textContent = ok ? `√ ${res.summary}` : (n ? `× ${res.summary}（越界路径已加粗标红，下发按钮已锁定）` : res.summary);
      banner.className = `oob-banner ${ok ? 'ok' : (n ? 'err' : '')}`;
      $('btnExportProject').disabled = !ok;
      if ($('btnExportMtjob')) $('btnExportMtjob').disabled = !ok;
      $('btnSlicePreview').disabled = n === 0;
      $('btnSendQueueOnly').disabled = !ok;
      $('btnSendAutoPrint').disabled = !ok;
      $('valCardSlice').textContent = n ? `${n} 对象 · ${ok ? '校验通过' : '越界拦截'}` : '0 对象 · 空台面';
    },
  });

  bindEvents();
  appendLog('INFO', '精密激光柔性微制造工业互联网平台控制台已就绪');

  api.onTelemetryPush((norm) => {
    lastWsStatusAt = Date.now();
    renderStatus(norm);
  });
  await refreshDevices();
  api.connectWebSocket();
  await Promise.all([refreshStatusOnce(true), refreshAdminOrders(), refreshAdminUsers(), refreshServerLogs(), refreshIotEvents()]);
  restartPolling();
}

bootstrap();
