/**
 * MT-Laser AIoT 数字孪生运维大屏逻辑（纯原生 Canvas 2D 高分屏绘制，零外网 CDN 依赖）
 * ---------------------------------------------------------------------------
 * 1. 顶部 KPI 概览：在线机台、健康评分、累计激光工时/能耗、今日/7日订单、未确认告警；
 * 2. 左侧三组原生矢量图表：SHT4x 温湿度双轴曲线、CoreXY+Z 三轴电流波形、激光功率+近7日订单柱图；
 * 3. 右侧实时协同：MQTT 标准物模型报文监视流、边缘告警抓拍时间线、设备影子对比与规则在线下发。
 */
import { DeviceAPI } from './api.js?v=20261224g';
import { bindIiotHubModal } from './iiot_hub_modal.js?v=20261224c';

const cfg = window.APP_CONFIG;
const api = new DeviceAPI(cfg);
const $ = (id) => document.getElementById(id);

const dashState = {
  me: null,
  deviceId: '',
  window: '15m',
  tracePaused: false,
  overview: null,
  timeseries: null,
  events: [],
  trace: [],
  rulesDirty: false,
  pollTimer: null,
};

function escapeHtml(str) {
  return String(str ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}

function showToast(msg, type = 'info') {
  const box = $('toastContainer');
  if (!box) return;
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 2800);
}

/* ==================== 高分屏原生 Canvas 2D 绘图引擎 ==================== */

function setupHiDpiCanvas(canvas) {
  if (!canvas) return null;
  const rect = canvas.getBoundingClientRect();
  const w = Math.max(220, Math.floor(rect.width));
  const h = Math.max(100, Math.floor(rect.height));
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
  }
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  return { ctx, w, h };
}

function drawGridAndAxes(ctx, pad, plotW, plotH, {
  yMin, yMax, yUnit = '', yTicks = 4,
  rightMin = null, rightMax = null, rightUnit = '',
  xLabels = [],
}) {
  ctx.save();
  ctx.strokeStyle = 'rgba(148, 163, 184, 0.14)';
  ctx.fillStyle = '#9CA3AF';
  ctx.font = '10px "JetBrains Mono", Consolas, monospace';
  ctx.lineWidth = 1;

  for (let i = 0; i <= yTicks; i++) {
    const ratio = i / yTicks;
    const y = pad.top + plotH - ratio * plotH;
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(pad.left + plotW, y);
    ctx.stroke();

    const val = yMin + ratio * (yMax - yMin);
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    ctx.fillText(`${val.toFixed(0)}${yUnit}`, pad.left - 6, y);

    if (rightMin !== null && rightMax !== null) {
      const rval = rightMin + ratio * (rightMax - rightMin);
      ctx.textAlign = 'left';
      ctx.fillStyle = '#7DD3FC';
      ctx.fillText(`${rval.toFixed(0)}${rightUnit}`, pad.left + plotW + 6, y);
      ctx.fillStyle = '#9CA3AF';
    }
  }

  // X 轴时间刻度（首/中/尾或 4 等分）
  if (xLabels.length) {
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const count = Math.min(5, xLabels.length);
    for (let i = 0; i < count; i++) {
      const idx = count === 1 ? 0 : Math.round((i / (count - 1)) * (xLabels.length - 1));
      const x = count === 1 ? pad.left + plotW * 0.5 : pad.left + (idx / Math.max(1, xLabels.length - 1)) * plotW;
      ctx.fillText(xLabels[idx], x, pad.top + plotH + 5);
    }
  }
  ctx.restore();
}

function drawThresholdLine(ctx, pad, plotW, plotH, val, yMin, yMax, color, labelTxt) {
  if (val === null || val === undefined || val < yMin || val > yMax) return;
  const y = pad.top + plotH - ((val - yMin) / Math.max(1e-6, yMax - yMin)) * plotH;
  ctx.save();
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.1;
  ctx.setLineDash([5, 4]);
  ctx.beginPath();
  ctx.moveTo(pad.left, y);
  ctx.lineTo(pad.left + plotW, y);
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.fillStyle = color;
  ctx.font = '10px "JetBrains Mono", Consolas, monospace';
  ctx.textAlign = 'right';
  ctx.textBaseline = 'bottom';
  ctx.fillText(labelTxt, pad.left + plotW - 4, y - 2);
  ctx.restore();
}

function drawLineSeries(ctx, pad, plotW, plotH, values, yMin, yMax, color, { fillAlpha = 0 } = {}) {
  const n = values.length;
  if (!n) return;
  const coords = [];
  for (let i = 0; i < n; i++) {
    const v = values[i];
    if (v === null || v === undefined || Number.isNaN(Number(v))) {
      coords.push(null);
      continue;
    }
    const x = n === 1 ? pad.left + plotW * 0.5 : pad.left + (i / (n - 1)) * plotW;
    const cl = Math.max(yMin, Math.min(yMax, Number(v)));
    const y = pad.top + plotH - ((cl - yMin) / Math.max(1e-6, yMax - yMin)) * plotH;
    coords.push([x, y]);
  }

  ctx.save();
  if (fillAlpha > 0) {
    let seg = [];
    const flushFill = () => {
      if (seg.length < 2) { seg = []; return; }
      ctx.beginPath();
      ctx.moveTo(seg[0][0], pad.top + plotH);
      for (const [x, y] of seg) ctx.lineTo(x, y);
      ctx.lineTo(seg[seg.length - 1][0], pad.top + plotH);
      ctx.closePath();
      ctx.fillStyle = color;
      ctx.globalAlpha = fillAlpha;
      ctx.fill();
      ctx.globalAlpha = 1;
      seg = [];
    };
    for (const pt of coords) {
      if (pt) seg.push(pt);
      else flushFill();
    }
    flushFill();
  }

  ctx.strokeStyle = color;
  ctx.lineWidth = 2;
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  let started = false;
  ctx.beginPath();
  for (const pt of coords) {
    if (!pt) { started = false; continue; }
    if (!started) { ctx.moveTo(pt[0], pt[1]); started = true; }
    else ctx.lineTo(pt[0], pt[1]);
  }
  ctx.stroke();

  // 单点或末点圆点标记，确保样本少时也清晰可见
  const validPts = coords.filter(Boolean);
  if (validPts.length) {
    const last = validPts[validPts.length - 1];
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.arc(last[0], last[1], 3.2, 0, Math.PI * 2);
    ctx.fill();
  }
  ctx.restore();
}

function drawEmptyNotice(ctx, w, h, text) {
  ctx.save();
  ctx.fillStyle = '#6B7280';
  ctx.font = '12px "Microsoft YaHei UI", sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(text, w / 2, h / 2);
  ctx.restore();
}

function getEffectivePoints() {
  const pts = Array.isArray(dashState.timeseries?.points) ? [...dashState.timeseries.points] : [];
  // 若时序库刚启动暂无历史点，自动补入当前实时状态作为首点，避免图表空白
  const st = dashState.overview?.status;
  if (!pts.length && st?.device?.telemetry) {
    const tel = st.device.telemetry;
    const toNum = (v) => {
      if (v === null || v === undefined) return null;
      const s = String(v).trim().toUpperCase();
      if (!s || s === 'NA' || s === 'NAN') return null;
      const n = Number(s);
      return Number.isFinite(n) ? n : null;
    };
    const lRaw = toNum(tel.LASER) ?? 0;
    pts.push({
      ts: Date.now() / 1000,
      time_str: new Date().toTimeString().slice(0, 8),
      temp_c: toNum(tel.TEMP),
      rh_pct: toNum(tel.RH ?? st.rules_state?.rh_pct),
      m1_ma: toNum(tel.M1C),
      m2_ma: toNum(tel.M2C),
      z_ma: toNum(tel.ZC),
      laser_pct: lRaw > 100 ? Math.round(lRaw / 10) : Math.round(lRaw),
    });
  }
  return pts;
}

function renderEnvChart() {
  const res = setupHiDpiCanvas($('chartEnv'));
  if (!res) return;
  const { ctx, w, h } = res;
  const pts = getEffectivePoints();
  const thr = dashState.timeseries?.thresholds || { temp_fan_on_c: 42, temp_estop_c: 55, rh_warn_pct: 70 };
  $('lblFanThr').textContent = `${Number(thr.temp_fan_on_c).toFixed(0)}°C`;
  $('lblEstopThr').textContent = `${Number(thr.temp_estop_c).toFixed(0)}°C`;

  const pad = { left: 42, right: 42, top: 12, bottom: 22 };
  const plotW = Math.max(40, w - pad.left - pad.right);
  const plotH = Math.max(40, h - pad.top - pad.bottom);

  const temps = pts.map((p) => p.temp_c);
  const rhs = pts.map((p) => p.rh_pct);
  const validT = temps.filter((v) => v !== null && v !== undefined);
  const maxT = Math.max(60, Number(thr.temp_estop_c || 55) + 5, ...(validT.length ? validT : [30]));
  const minT = Math.min(0, ...(validT.length ? validT : [10]));

  drawGridAndAxes(ctx, pad, plotW, plotH, {
    yMin: Math.floor(minT / 5) * 5,
    yMax: Math.ceil(maxT / 5) * 5,
    yUnit: '°',
    yTicks: 4,
    rightMin: 0,
    rightMax: 100,
    rightUnit: '%',
    xLabels: pts.map((p) => p.time_str || ''),
  });

  const yMin = Math.floor(minT / 5) * 5;
  const yMax = Math.ceil(maxT / 5) * 5;
  drawThresholdLine(ctx, pad, plotW, plotH, Number(thr.temp_fan_on_c), yMin, yMax, '#F59E0B', `排烟 ${thr.temp_fan_on_c}°C`);
  drawThresholdLine(ctx, pad, plotW, plotH, Number(thr.temp_estop_c), yMin, yMax, '#EF4444', `急停 ${thr.temp_estop_c}°C`);

  if (!pts.length) {
    drawEmptyNotice(ctx, w, h, '等待 SHT4x 温湿度采样数据…');
    return;
  }
  drawLineSeries(ctx, pad, plotW, plotH, temps, yMin, yMax, '#22C55E', { fillAlpha: 0.12 });
  drawLineSeries(ctx, pad, plotW, plotH, rhs, 0, 100, '#38BDF8', { fillAlpha: 0.08 });
}

function renderCurrentsChart() {
  const res = setupHiDpiCanvas($('chartCurrents'));
  if (!res) return;
  const { ctx, w, h } = res;
  const pts = getEffectivePoints();
  const thr = dashState.timeseries?.thresholds || { motor_warn_ma: 650 };
  const warnMa = Number(thr.motor_warn_ma || 650);
  $('lblMotorThr').textContent = `${Math.round(warnMa)} mA`;

  const pad = { left: 46, right: 16, top: 12, bottom: 22 };
  const plotW = Math.max(40, w - pad.left - pad.right);
  const plotH = Math.max(40, h - pad.top - pad.bottom);

  const m1 = pts.map((p) => p.m1_ma);
  const m2 = pts.map((p) => p.m2_ma);
  const zm = pts.map((p) => p.z_ma);
  const allVals = [...m1, ...m2, ...zm].filter((v) => v !== null && v !== undefined);
  const yMax = Math.ceil(Math.max(800, warnMa + 150, ...(allVals.length ? allVals : [500])) / 100) * 100;

  drawGridAndAxes(ctx, pad, plotW, plotH, {
    yMin: 0,
    yMax,
    yUnit: '',
    yTicks: 4,
    xLabels: pts.map((p) => p.time_str || ''),
  });
  drawThresholdLine(ctx, pad, plotW, plotH, warnMa, 0, yMax, '#EF4444', `高负载 ${Math.round(warnMa)} mA`);

  if (!pts.length) {
    drawEmptyNotice(ctx, w, h, '等待 Emm42 三轴闭环相电流采样…');
    return;
  }
  drawLineSeries(ctx, pad, plotW, plotH, m1, 0, yMax, '#22C55E');
  drawLineSeries(ctx, pad, plotW, plotH, m2, 0, yMax, '#38BDF8');
  drawLineSeries(ctx, pad, plotW, plotH, zm, 0, yMax, '#A78BFA');
}

function renderLaserAndOrdersChart() {
  const res = setupHiDpiCanvas($('chartLaserOrders'));
  if (!res) return;
  const { ctx, w, h } = res;
  const pts = getEffectivePoints();
  const daily = dashState.overview?.summary?.daily_orders || [];

  // 左半区：激光输出功率波形 (%)；右半区：近 7 天订单柱状图
  const splitX = Math.floor(w * 0.54);
  const padL = { left: 38, right: 12, top: 12, bottom: 22 };
  const plotWL = Math.max(40, splitX - padL.left - padL.right);
  const plotHL = Math.max(40, h - padL.top - padL.bottom);

  drawGridAndAxes(ctx, padL, plotWL, plotHL, {
    yMin: 0,
    yMax: 100,
    yUnit: '%',
    yTicks: 4,
    xLabels: pts.map((p) => p.time_str || ''),
  });
  if (pts.length) {
    drawLineSeries(ctx, padL, plotWL, plotHL, pts.map((p) => p.laser_pct ?? 0), 0, 100, '#F59E0B', { fillAlpha: 0.20 });
  }

  // 分割虚线
  ctx.save();
  ctx.strokeStyle = 'rgba(148, 163, 184, 0.22)';
  ctx.setLineDash([3, 3]);
  ctx.beginPath();
  ctx.moveTo(splitX, 8);
  ctx.lineTo(splitX, h - 8);
  ctx.stroke();
  ctx.restore();

  // 右半区柱状图
  const padR = { left: splitX + 34, right: 12, top: 12, bottom: 22 };
  const plotWR = Math.max(40, w - padR.left - padR.right);
  const plotHR = Math.max(40, h - padR.top - padR.bottom);
  const maxOrd = Math.max(4, ...daily.map((d) => Number(d.total || 0)));

  drawGridAndAxes(ctx, padR, plotWR, plotHR, {
    yMin: 0,
    yMax: maxOrd,
    yUnit: '',
    yTicks: 4,
    xLabels: [],
  });

  if (!daily.length) {
    drawEmptyNotice(ctx, plotWR, h, '暂无近 7 日订单');
    return;
  }

  ctx.save();
  const slotW = plotWR / daily.length;
  const barW = Math.max(6, Math.min(14, slotW * 0.30));
  ctx.font = '10px "JetBrains Mono", Consolas, monospace';
  daily.forEach((d, idx) => {
    const cx = padR.left + slotW * (idx + 0.5);
    const totH = (Number(d.total || 0) / maxOrd) * plotHR;
    const doneH = (Number(d.completed || 0) / maxOrd) * plotHR;
    const baseY = padR.top + plotHR;

    ctx.fillStyle = '#60A5FA';
    ctx.fillRect(cx - barW - 1, baseY - totH, barW, totH);
    ctx.fillStyle = '#22C55E';
    ctx.fillRect(cx + 1, baseY - doneH, barW, doneH);

    ctx.fillStyle = '#9CA3AF';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    ctx.fillText(d.date, cx, baseY + 5);
  });
  ctx.restore();
}

function renderAllCharts() {
  renderEnvChart();
  renderCurrentsChart();
  renderLaserAndOrdersChart();
}

/* ==================== 面板数据渲染 ==================== */

function renderOverviewUI(ov) {
  if (!ov) return;
  dashState.overview = ov;

  // 多设备选择器
  const sel = $('dashSelDevice');
  const devices = ov.devices || [];
  if (devices.length) {
    const target = dashState.deviceId && devices.some((d) => d.device_id === dashState.deviceId)
      ? dashState.deviceId
      : (ov.device_id || devices[0].device_id);
    dashState.deviceId = target;
    api.setSelectedDeviceId(target);
    sel.innerHTML = devices.map((d) => {
      const fStatus = d.fleet_status || (d.online ? 'normal' : 'offline');
      const dot = fStatus === 'maintenance' ? '▲' : (d.online ? '●' : '○');
      const label = d.fleet_label || (fStatus === 'maintenance' ? '异常待维修' : (d.online ? '正常' : '离线'));
      const txt = `${dot} ${d.device_id} [${label}]`;
      return `<option value="${escapeHtml(d.device_id)}">${escapeHtml(txt)}</option>`;
    }).join('');
    sel.value = target;
  } else {
    sel.innerHTML = `<option value="">${escapeHtml(ov.device_id || cfg.machine.deviceId)}</option>`;
  }

  // 集群仿真一键开关按钮状态
  const demoOn = Boolean(ov.demo_fleet_enabled);
  const demoBtn = $('btnToggleDemoFleet');
  if (demoBtn) {
    demoBtn.textContent = demoOn ? '产线集群仿真：开 (4台)' : '产线集群仿真：关';
    demoBtn.classList.toggle('on', demoOn);
  }
  const handleEl = $('dashDeviceHandle');
  if (handleEl) {
    handleEl.textContent = ov.device_handle || `88.100.MT/DEV-${dashState.deviceId || 'unknown'}`;
  }

  // 渲染多机台集群状态墙
  renderFleetWall(devices, dashState.deviceId, ov.fleet_counts || null);

  const st = ov.status || {};
  const tel = st.device?.telemetry || {};
  const rstate = st.rules_state || {};
  const sum = ov.summary || {};
  const mq = ov.mqtt || {};
  const proto = String(st.protocol || '').toLowerCase();

  // 顶栏协议胶囊
  const dot = $('dashConnDot');
  const pBadge = $('dashProtoBadge');
  dot.className = 'status-dot';
  pBadge.className = 'device-tab-badge';
  if (st.source === 'rdk_offline' || st.fleet_status === 'offline' || proto === 'offline') {
    dot.classList.add('offline');
    pBadge.classList.add('error');
    pBadge.textContent = '已离线';
  } else if (st.source === 'rdk_bridge') {
    dot.classList.add('online');
    pBadge.classList.add('online');
    pBadge.textContent = proto === 'mqtt+wss' ? 'MQTT+WSS 在线' : (proto === 'mqtt' ? 'MQTT 在线' : 'WSS 在线');
  } else if (st.source === 'demo_fleet') {
    if (st.fleet_status === 'maintenance') {
      dot.classList.add('offline');
      pBadge.classList.add('error');
      pBadge.textContent = '异常待维修';
    } else if (st.fleet_status === 'offline') {
      dot.classList.add('offline');
      pBadge.classList.add('error');
      pBadge.textContent = '已离线';
    } else {
      dot.classList.add('online');
      pBadge.classList.add('online');
      pBadge.textContent = proto === 'mqtt+wss' ? 'MQTT+WSS 在线' : 'MQTT 在线';
    }
  } else {
    dot.classList.add('mock');
    pBadge.classList.add('warn');
    pBadge.textContent = '云端仿真';
  }

  // KPI 1: 在线机台与 MQTT Broker
  const fc = ov.fleet_counts || {
    normal: ov.online_devices ?? 0,
    maintenance: 0,
    offline: Math.max(0, (ov.total_devices ?? 0) - (ov.online_devices ?? 0)),
  };
  $('kpiOnlineDevices').textContent = `${ov.online_devices ?? 0} / ${ov.total_devices ?? 0}`;
  const bBadge = $('kpiBrokerBadge');
  bBadge.textContent = mq.connected ? 'Broker 在线' : (mq.enabled ? '重连中' : '未启用');
  bBadge.className = `badge-xs ${mq.connected ? 'ok' : 'warn'}`;
  $('kpiOnlineSub').textContent = `正常 ${fc.normal} · 待维修 ${fc.maintenance} · 离线 ${fc.offline} · 在线率 ${Number(sum.online_rate_24h_pct ?? 0).toFixed(0)}%`;

  // KPI OEE: 产线综合效率（时间开动率 × 性能开动率 × 质量合格率）
  const oee = ov.oee || {};
  const oeePct = Number(oee.oee_pct ?? 0);
  const oeeValEl = $('kpiOeeVal');
  oeeValEl.textContent = `${oeePct.toFixed(1)}%`;
  oeeValEl.className = `kpi-value ${oeePct >= 80 ? 'text-cyan' : (oeePct >= 60 ? 'text-amber' : 'text-red')}`;
  const oeeBadge = $('kpiOeeGrade');
  oeeBadge.textContent = oee.grade || '运行中';
  oeeBadge.className = `badge-xs ${oeePct >= 80 ? 'ok' : (oeePct >= 60 ? 'warn' : 'err')}`;
  $('kpiOeeSub').textContent = `A ${Number(oee.availability_pct ?? 0).toFixed(0)}% × P ${Number(oee.performance_pct ?? 0).toFixed(0)}% × Q ${Number(oee.quality_pct ?? 0).toFixed(0)}% · 均耗 ${Number(oee.avg_energy_wh_per_job ?? 0).toFixed(2)} Wh`;

  // 渲染预测性维护 (PdM) 诊断面板
  renderPdmPanel(ov.pdm || null);

  // KPI 2: 健康度评分
  const score = Number(ov.health_score ?? 100);
  const stCode = String(tel.STATE || tel.ST || 'IDLE').toUpperCase();
  const scEl = $('kpiHealthScore');
  scEl.textContent = `${score} / 100`;
  scEl.className = `kpi-value ${score < 70 ? 'text-red' : (score < 90 ? 'text-amber' : 'text-green')}`;
  const stBadge = $('kpiStateBadge');
  stBadge.textContent = stCode;
  stBadge.className = `badge-xs ${stCode === 'ESTOP' ? 'err' : (stCode === 'IDLE' ? 'ok' : 'warn')}`;
  const warnParts = [];
  if (rstate.sensor_fault) warnParts.push('温湿度传感器故障');
  if (rstate.temp_estop_active) warnParts.push('严重过温');
  else if (rstate.temp_warn_active) warnParts.push('温度偏高');
  if (rstate.humidity_warn) warnParts.push('湿度偏高');
  const motorAxes = rstate.motor_warn_axes || [];
  if (motorAxes.includes('M1') && motorAxes.includes('M2')) {
    warnParts.push(`XY轴电机故障(${motorAxes.join(',')})`);
  } else if (motorAxes.length) {
    warnParts.push(`电机过载(${motorAxes.join(',')})`);
  }
  $('kpiHealthSub').textContent = warnParts.length ? `异常项：${warnParts.join(' · ')}` : '温湿度与闭环伺服均处于健康基线';

  // KPI 3: 激光工时与耗电
  const laserRaw = Number(tel.LASER ?? 0) || 0;
  // STM32 遥测 LASER 始终为千分比 0..1000，统一除以 10 显示真实百分比
  const laserPct = Number(Math.max(0, Math.min(100, laserRaw / 10)).toFixed(1));
  $('kpiLaserNowBadge').textContent = `激光 ${laserPct}%`;
  $('kpiLaserHours').textContent = `${Number(sum.total_laser_hours ?? 0).toFixed(2)} h`;
  const fanOn = String(tel.FAN ?? '0') === '1';
  $('kpiEnergySub').textContent = `估算耗电 ${Number(sum.total_energy_wh ?? 0).toFixed(1)} Wh · 排烟${fanOn ? '运行中' : '待机'}`;

  // KPI 4: 订单统计
  $('kpiTodayOrders').textContent = `${sum.today_orders ?? 0} / ${sum.week_orders ?? 0}`;
  $('kpiOrderRateBadge').textContent = `完成率 ${Number(sum.completion_rate_pct ?? 100).toFixed(0)}%`;
  $('kpiOrdersSub').textContent = `今日完成 ${sum.today_completed ?? 0} 单 · 7日完成 ${sum.week_completed ?? 0} 单`;

  // KPI 5: 未确认告警
  const unacked = Number(sum.unacked_events ?? 0);
  const alVal = $('kpiUnackedAlarms');
  alVal.textContent = String(unacked);
  alVal.className = `kpi-value ${unacked > 0 ? 'text-amber' : 'text-green'}`;
  const alBadge = $('kpiAlarmBadge');
  alBadge.textContent = unacked > 0 ? `${unacked} 条待处理` : '安全';
  alBadge.className = `badge-xs ${unacked > 0 ? 'warn' : 'ok'}`;
  $('kpiAlarmSub').textContent = `近 24 小时触发 ${sum.alarm_24h ?? 0} 次预警/告警`;

  // 图表实时值角标
  const tVal = tel.TEMP !== undefined && tel.TEMP !== 'NA' ? `${Number(tel.TEMP).toFixed(1)}°C` : '--°C';
  const rhSrc = tel.RH !== undefined && tel.RH !== 'NA' ? tel.RH : rstate.rh_pct;
  const rhVal = rhSrc !== null && rhSrc !== undefined && rhSrc !== 'NA' ? `${Number(rhSrc).toFixed(0)}%RH` : '--%RH';
  $('curTempVal').textContent = tVal;
  $('curRhVal').textContent = rhVal;
  $('curM1Val').textContent = tel.M1C && tel.M1C !== 'NA' ? `${tel.M1C}mA` : '--';
  $('curM2Val').textContent = tel.M2C && tel.M2C !== 'NA' ? `${tel.M2C}mA` : '--';
  $('curZVal').textContent = tel.ZC && tel.ZC !== 'NA' ? `${tel.ZC}mA` : '--';

  // 渲染设备影子对比与规则输入框（用户未编辑时同步最新设备值）
  renderShadowPanel(ov.shadow || {}, st.rules_config || {});
  renderValueAndModbusStrip(ov.value_metrics || null, ov.modbus_node || null, ov.orchestrated_rules_count || 0);
}

function renderValueAndModbusStrip(vm, mb, ruleCnt) {
  const cEl = $('valCostSummary');
  const eEl = $('valEffSummary');
  const kEl = $('valCarbonSummary');
  const mEl = $('valModbusSummary');
  if (cEl && vm?.cost_reduction) {
    cEl.textContent = vm.cost_reduction.summary || '--';
  }
  if (eEl && vm?.efficiency_gain) {
    const rTxt = ruleCnt > 0 ? ` · ${ruleCnt} 条编排规则生效` : '';
    eEl.textContent = `${vm.efficiency_gain.summary || '--'}${rTxt}`;
  }
  if (kEl && vm?.carbon_reduction) {
    kEl.textContent = vm.carbon_reduction.summary || '--';
  }
  if (mEl) {
    if (mb && mb.online && mb.normalized_properties) {
      const p = mb.normalized_properties;
      mEl.textContent = `Reg 40001~40006 归一：${p.bus_voltage_v ?? '--'}V · ${p.active_power_w ?? '--'}W · 负压 ${p.exhaust_pressure_pa ?? '--'}Pa (${mb.rtt_ms ?? '--'}ms)`;
    } else {
      mEl.textContent = 'Modbus TCP 保持寄存器就绪中…';
    }
  }
}

function renderPdmPanel(pdm) {
  const badge = $('pdmOverallBadge');
  const subEl = $('pdmSubsystems');
  const woEl = $('pdmWorkOrders');
  if (!badge || !subEl || !woEl) return;
  if (!pdm) {
    badge.textContent = '等待采样';
    badge.className = 'badge-xs';
    subEl.innerHTML = '<div class="tree-empty">正在聚合闭环相电流与温湿度基线…</div>';
    woEl.innerHTML = '';
    return;
  }
  const lv = String(pdm.overall_level || 'healthy');
  badge.textContent = `${pdm.overall_label || '正常'} · ${pdm.overall_score ?? 100} 分`;
  badge.className = `badge-xs ${lv === 'healthy' ? 'ok' : (lv === 'watch' ? 'warn' : 'err')}`;

  const pmEl = $('pdmModelStrip');
  const pm = pdm.predictive_model || null;
  if (pmEl && pm) {
    pmEl.innerHTML =
      `<strong>RUL 预测模型：</strong>${escapeHtml(pm.rul_label || '--')}` +
      ` ｜ <span>斜率 ${escapeHtml(pm.drift_slope_ma_per_hr)} mA/h · Z-Score ${escapeHtml(pm.z_score_anomaly)} · 样本 ${escapeHtml(pm.sample_count)} 点</span>` +
      ` ｜ <span class="pdm-base-note">标定基线：${escapeHtml(pm.baseline_calibration || '')}</span>`;
  }

  const subs = Array.isArray(pdm.subsystems) ? pdm.subsystems : [];
  subEl.innerHTML = subs.map((s) => `
    <div class="pdm-sub-card ${escapeHtml(s.level || 'healthy')}">
      <div class="pdm-sub-top">
        <span>${escapeHtml(s.name)}</span>
        <span class="badge-xs ${s.level === 'healthy' ? 'ok' : (s.level === 'watch' ? 'warn' : 'err')}">${Number(s.score ?? 0)}分</span>
      </div>
      <div class="pdm-sub-metric">${escapeHtml(s.metric || '--')}</div>
      <div class="pdm-sub-detail">${escapeHtml(s.detail || '')}</div>
    </div>
  `).join('');

  const wos = Array.isArray(pdm.work_orders) ? pdm.work_orders : [];
  woEl.innerHTML = wos.map((w) => `
    <div class="pdm-wo-row ${escapeHtml(w.priority || 'low')}">
      <div class="pdm-wo-title"><span class="pdm-wo-code">[${escapeHtml(w.code || 'WO')}]</span>${escapeHtml(w.title || '维保建议')}</div>
      <div class="pdm-sub-detail">${escapeHtml(w.action || '')}</div>
    </div>
  `).join('');
}

function renderFleetWall(devices, activeId, fleetCounts) {
  const grid = $('dashFleetGrid');
  if (!grid) return;
  const list = Array.isArray(devices) ? devices : [];
  const fc = fleetCounts || {
    normal: list.filter((d) => (d.fleet_status || (d.online ? 'normal' : 'offline')) === 'normal').length,
    maintenance: list.filter((d) => d.fleet_status === 'maintenance').length,
    offline: list.filter((d) => (d.fleet_status || (d.online ? 'normal' : 'offline')) === 'offline').length,
  };
  $('fleetCountNormal').textContent = `正常 ${fc.normal}`;
  $('fleetCountMaint').textContent = `异常待维修 ${fc.maintenance}`;
  $('fleetCountOffline').textContent = `离线 ${fc.offline}`;

  if (!list.length) {
    grid.innerHTML = '<div class="tree-empty">暂无已接入机台，可点击右上角「产线集群仿真」开启 4 台跨厂仿真工位</div>';
    return;
  }

  grid.innerHTML = list.map((d) => {
    const fStatus = d.fleet_status || (d.online ? 'normal' : 'offline');
    const badgeCls = fStatus === 'maintenance' ? 'err' : (fStatus === 'normal' ? 'ok' : '');
    const label = d.fleet_label || (fStatus === 'maintenance' ? '异常待维修' : (fStatus === 'normal' ? '正常' : '离线'));
    const tempTxt = (d.temp_c !== null && d.temp_c !== undefined) ? `${Number(d.temp_c).toFixed(1)}°C` : '--°C';
    const rhTxt = (d.rh_pct !== null && d.rh_pct !== undefined) ? `${Math.round(Number(d.rh_pct))}%RH` : '--';
    const score = Number(d.health_score ?? (d.online ? 100 : 0));
    const scoreCls = fStatus === 'offline' ? '' : (score < 70 ? 'text-red' : (score < 90 ? 'text-amber' : 'text-green'));
    const hasEnv = (d.temp_c !== null && d.temp_c !== undefined) || (d.rh_pct !== null && d.rh_pct !== undefined);
    const envTxt = hasEnv
      ? `${tempTxt} · ${rhTxt}`
      : (fStatus === 'maintenance' ? '温湿度传感异常' : '--°C · --');
    const subTxt = d.fault_summary
      ? `<div class="fleet-card-fault" title="${escapeHtml(d.fault_summary)}">${escapeHtml(d.fault_summary)}</div>`
      : `<div class="fleet-card-id"><span>${escapeHtml(d.location || '共享制造工位')}</span><span>${escapeHtml(d.state || (d.online ? 'IDLE' : 'OFFLINE'))}</span></div>`;
    const tenantTag = d.tenant_name
      ? `<span class="fleet-tenant-tag ${d.tenant_id === 'tenant-plant-b' ? 'plant-b' : 'plant-a'}">${escapeHtml(d.tenant_name)}</span>`
      : '';
    return `
      <button type="button" class="fleet-card ${escapeHtml(fStatus)} ${d.device_id === activeId ? 'active' : ''}" data-fleet-did="${escapeHtml(d.device_id)}">
        <div class="fleet-card-top">
          <span class="fleet-card-name" title="${escapeHtml(d.name || d.device_id)}">${tenantTag}${escapeHtml(d.name || d.device_id)}</span>
          <span class="badge-xs ${badgeCls}">${escapeHtml(label)}</span>
        </div>
        <div class="fleet-card-id">
          <span>${escapeHtml(d.device_id)}</span>
          <span>${escapeHtml(d.state || (d.online ? 'IDLE' : 'OFFLINE'))}</span>
        </div>
        <div class="fleet-card-metrics">
          <span>${envTxt}</span>
          <span class="${scoreCls}">健康 ${fStatus === 'offline' ? '--' : `${score}`}</span>
        </div>
        ${subTxt}
      </button>
    `;
  }).join('');
}

function renderShadowPanel(shadow, rulesCfg = {}) {
  const dVer = Number(shadow.desired_version ?? 0);
  const rVer = Number(shadow.reported_version ?? 0);
  const delta = shadow.delta || {};
  const hasDelta = Object.keys(delta).length > 0;

  $('shadowVersionText').textContent = `Desired v${dVer} · Reported v${rVer}`;
  $('shadowDeltaText').textContent = hasDelta ? `待同步键: ${Object.keys(delta).join(', ')}` : 'delta: 无差异';
  const syncBadge = $('shadowSyncBadge');
  syncBadge.textContent = hasDelta ? '待同步' : '已同步';
  syncBadge.className = `badge-xs ${hasDelta ? 'warn' : 'ok'}`;

  const reportedRules = shadow.reported?.rules || rulesCfg || {};
  if (!dashState.rulesDirty) {
    if (reportedRules.temp_fan_on_c !== undefined) $('inpRuleFanC').value = Number(reportedRules.temp_fan_on_c).toFixed(1);
    if (reportedRules.temp_estop_c !== undefined) $('inpRuleEstopC').value = Number(reportedRules.temp_estop_c).toFixed(1);
    if (reportedRules.rh_warn_pct !== undefined) $('inpRuleRhPct').value = Number(reportedRules.rh_warn_pct).toFixed(0);
    if (reportedRules.motor_warn_ma !== undefined) $('inpRuleMotorMa').value = Math.round(Number(reportedRules.motor_warn_ma));
  }

  $('shadowJsonBox').textContent = JSON.stringify(
    {
      desired_rules: shadow.desired?.rules || {},
      reported_rules: reportedRules,
      delta,
    },
    null,
    2
  );
}

function renderMqttTrace(trace) {
  if (dashState.tracePaused) return;
  const list = Array.isArray(trace) ? trace : [];
  dashState.trace = list;
  $('mqttTraceCount').textContent = `${list.length} 条`;
  const box = $('mqttTraceList');
  if (!list.length) {
    box.innerHTML = '<div class="tree-empty">暂无 MQTT 报文记录（设备经 MQTT 上线后实时滚动）</div>';
    return;
  }
  const rows = [...list].reverse().slice(0, 60);
  box.innerHTML = rows.map((m) => (
    `<div class="mqtt-trace-row">
      <div class="mqtt-trace-top">
        <span class="mqtt-dir-pill ${m.dir === 'tx' ? 'tx' : 'rx'}">${m.dir === 'tx' ? 'TX' : 'RX'}</span>
        <span class="mqtt-topic" title="${escapeHtml(m.topic)}">${escapeHtml(m.topic)}</span>
        <span class="mqtt-meta">Q${m.qos}${m.retain ? '·R' : ''} · ${m.bytes}B · ${escapeHtml(m.time_str || '')}</span>
      </div>
      <div class="mqtt-payload" title="${escapeHtml(m.summary || '')}">${escapeHtml(m.summary || '')}</div>
    </div>`
  )).join('');
}

function renderAlertsList(events) {
  const list = Array.isArray(events) ? events : [];
  dashState.events = list;
  const box = $('dashAlertsList');
  if (!list.length) {
    box.innerHTML = '<div class="tree-empty">暂无设备告警或边缘安全事件</div>';
    return;
  }
  box.innerHTML = list.map((ev) => {
    const sevLabel = ev.severity === 'critical' ? '严重' : (ev.severity === 'warn' ? '预警' : '通知');
    const sevCls = ev.severity === 'critical' ? 'err' : (ev.severity === 'warn' ? 'warn' : 'ok');
    const snapBtn = ev.has_snapshot
      ? `<button class="btn-ghost-sm" data-dash-snap="${ev.id}" data-dash-title="${escapeHtml(ev.title)}">查看抓拍</button>`
      : '';
    const ackBtn = ev.acked
      ? '<span class="badge-xs ok">已确认</span>'
      : `<button class="btn-secondary-sm" data-dash-ack="${ev.id}">确认告警</button>`;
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

/* ==================== 数据拉取与事件绑定 ==================== */

async function refreshDashboardAll() {
  const did = dashState.deviceId || '';
  const [ovRes, tsRes, trRes, evRes] = await Promise.allSettled([
    api.getIotOverview(did),
    api.getIotTimeseries({ deviceId: did, window: dashState.window, maxPoints: 180 }),
    api.getIotMqttTrace(60),
    api.listIotEvents({ deviceId: did, limit: 40 }),
  ]);

  if (ovRes.status === 'fulfilled' && ovRes.value?.ok) {
    renderOverviewUI(ovRes.value);
  }
  if (tsRes.status === 'fulfilled' && tsRes.value?.ok) {
    dashState.timeseries = tsRes.value;
  }
  if (trRes.status === 'fulfilled' && trRes.value?.ok) {
    renderMqttTrace(trRes.value.trace);
  }
  if (evRes.status === 'fulfilled' && evRes.value?.ok) {
    renderAlertsList(evRes.value.events);
  }
  renderAllCharts();
}

function bindEvents() {
  $('dashSelDevice').addEventListener('change', async () => {
    dashState.deviceId = $('dashSelDevice').value;
    dashState.rulesDirty = false;
    api.setSelectedDeviceId(dashState.deviceId);
    await refreshDashboardAll();
    showToast(`已切换大屏监控机台：${dashState.deviceId}`);
  });

  document.querySelectorAll('#dashWindowBar [data-window]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      dashState.window = btn.dataset.window;
      document.querySelectorAll('#dashWindowBar [data-window]').forEach((b) => b.classList.toggle('active', b === btn));
      await refreshDashboardAll();
    });
  });

  $('btnDashRefresh').addEventListener('click', async () => {
    await refreshDashboardAll();
    showToast('已刷新大屏全量遥测与曲线');
  });

  $('btnToggleDemoFleet').addEventListener('click', async () => {
    const cur = Boolean(dashState.overview?.demo_fleet_enabled);
    const next = !cur;
    try {
      await api.setDemoFleet(next);
      showToast(next ? '已开启 4 台模拟机台（2 正常 / 1 异常待维修 / 1 离线）' : '已关闭演示模拟集群，恢复仅显示真实机台');
      if (!next && String(dashState.deviceId || '').startsWith('mt-laser-lab-')) {
        dashState.deviceId = '';
        api.setSelectedDeviceId('');
      }
      await refreshDashboardAll();
    } catch (err) {
      showToast(`切换演示集群失败：${err.serverMessage || err.message}`, 'error');
    }
  });

  $('dashFleetGrid').addEventListener('click', async (ev) => {
    const card = ev.target.closest('[data-fleet-did]');
    if (!card) return;
    const nextId = card.dataset.fleetDid;
    if (!nextId || nextId === dashState.deviceId) return;
    dashState.deviceId = nextId;
    dashState.rulesDirty = false;
    api.setSelectedDeviceId(nextId);
    await refreshDashboardAll();
    showToast(`已切换大屏监控机台：${nextId}`);
  });

  $('btnDashLogout').addEventListener('click', async () => {
    try { await api.logout(); } catch {}
    window.location.replace('/');
  });

  $('btnExportCsv').addEventListener('click', () => {
    const rtype = $('selExportType')?.value || 'orders';
    const did = dashState.deviceId || '';
    const qs = new URLSearchParams({ type: rtype });
    if (did && rtype !== 'orders') qs.set('device_id', did);
    window.open(`/api/v1/iot/export/report?${qs.toString()}`, '_blank');
    showToast(`已触发导出工业台账 CSV（${rtype}）`);
  });

  $('btnToggleTracePause').addEventListener('click', () => {
    dashState.tracePaused = !dashState.tracePaused;
    $('btnToggleTracePause').textContent = dashState.tracePaused ? '恢复滚动' : '暂停滚动';
    if (!dashState.tracePaused) refreshDashboardAll();
  });

  $('btnDashRefreshEvents').addEventListener('click', async () => {
    const res = await api.listIotEvents({ deviceId: dashState.deviceId, limit: 40 });
    if (res?.ok) renderAlertsList(res.events);
    showToast('已刷新告警事件时间线');
  });

  $('dashAlertsList').addEventListener('click', async (ev) => {
    const ackBtn = ev.target.closest('[data-dash-ack]');
    if (ackBtn) {
      const id = ackBtn.dataset.dashAck;
      try {
        await api.ackIotEvent(id);
        showToast(`已确认告警 #${id}`);
        await refreshDashboardAll();
      } catch (err) {
        showToast(`确认失败：${err.serverMessage || err.message}`, 'error');
      }
      return;
    }
    const snapBtn = ev.target.closest('[data-dash-snap]');
    if (snapBtn) {
      const id = snapBtn.dataset.dashSnap;
      $('dashSnapTitle').textContent = `告警现场抓拍 — ${snapBtn.dataset.dashTitle || `#${id}`}`;
      $('dashSnapImg').src = `/api/v1/iot/events/${encodeURIComponent(id)}/snapshot?t=${Date.now()}`;
      $('dashSnapMeta').textContent = `事件编号 #${id} · 来自云端存证快照`;
      $('dashSnapModal').classList.remove('hidden');
    }
  });

  for (const id of ['inpRuleFanC', 'inpRuleEstopC', 'inpRuleRhPct', 'inpRuleMotorMa']) {
    $(id).addEventListener('input', () => { dashState.rulesDirty = true; });
  }

  $('btnLoadShadowRules').addEventListener('click', async () => {
    dashState.rulesDirty = false;
    await refreshDashboardAll();
    showToast('已从设备影子同步最新生效阈值');
  });

  $('btnPushShadowRules').addEventListener('click', async () => {
    const did = dashState.deviceId || dashState.overview?.device_id;
    if (!did) {
      showToast('当前无目标设备可下发影子配置', 'warn');
      return;
    }
    const rules = {
      temp_fan_on_c: Number($('inpRuleFanC').value || 42.0),
      temp_estop_c: Number($('inpRuleEstopC').value || 55.0),
      rh_warn_pct: Number($('inpRuleRhPct').value || 70.0),
      motor_warn_ma: Math.round(Number($('inpRuleMotorMa').value || 650)),
    };
    try {
      await api.updateDeviceShadowDesired(did, { rules });
      dashState.rulesDirty = false;
      showToast(`已通过 MQTT Shadow 下发规则到 ${did}`);
      setTimeout(() => refreshDashboardAll(), 450);
    } catch (err) {
      showToast(`下发失败：${err.serverMessage || err.message}`, 'error');
    }
  });

  const closeSnap = () => $('dashSnapModal').classList.add('hidden');
  $('btnCloseSnapModal').addEventListener('click', closeSnap);
  $('btnCloseSnapFooter').addEventListener('click', closeSnap);
  $('dashSnapModal').addEventListener('click', (ev) => { if (ev.target === $('dashSnapModal')) closeSnap(); });

  window.addEventListener('resize', () => renderAllCharts());
}

async function bootstrap() {
  try {
    const me = await api.getMe();
    if (!me?.ok || !me.user) {
      window.location.replace('/');
      return;
    }
    if (me.user.role !== 'admin') {
      window.location.replace('/user.html');
      return;
    }
    dashState.me = me.user;
    $('dashAdminPill').textContent = `管理员 · ${me.user.display_name || me.user.username}`;
  } catch (err) {
    if (err?.status === 401) {
      window.location.replace('/');
      return;
    }
  }

  bindEvents();
  bindIiotHubModal({
    api,
    openBtnId: 'btnDashIiotHub',
    onChanged: async () => {
      await refreshDashboardAll();
    },
    showToast,
  });
  await refreshDashboardAll();
  dashState.pollTimer = setInterval(refreshDashboardAll, 2000);
}

bootstrap();
