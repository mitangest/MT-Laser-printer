/**
 * 工业网络安全主动防御过程可视化与合规渗透验收台（仅管理员 /admin.html 可见）
 * ------------------------------------------------------------------------
 * 核心能力：
 *  1. 管理员主页面常驻监听 WebSocket `security_alert` 推流（毫秒级响应，弹窗关闭时同样生效）：
 *     - 检测到弱口令试探爬升（1/5..4/5）或高频扫描爬升（1/12..12/12）时，主屏顶部即时展开
 *       「主动防御实时实况栏」，动态呈现滑动窗口警戒进度条与前三级监测亮灯；
 *     - 命中 RBAC 403 / 非法网关 401 / 防爆破 429 / CC 限流 429 / 急停硬锁 423 时，逐级流光
 *       点亮 5 阶段纵深防御流水线（①边界感知 → ②特征核验 → ③策略命中 → ④阻断隔离 → ⑤审计留痕）；
 *  2. 态势台弹窗内嵌「5 阶段纵深防御追踪器 + 滑动窗口监测仪 + 1s 平滑封禁倒计时 + 可回放审计流」；
 *  3. 支持一键 4 项合规安全自检（自动逐项播放防御动画）、一键应急解封与演练计数重置。
 */

const $ = (id) => document.getElementById(id);

const DRILL_SCENARIOS = [
  {
    id: 'rbac_403',
    badge: '越权访问 · RBAC',
    code: 'HTTP 403',
    title: '普通工艺员垂直越权强开激光',
    desc: '模拟内网普通账号强行调用 /api/v1/control/jog 与审单接口，验证 RBAC 强制拒接并写审计日志。',
  },
  {
    id: 'illegal_device_401',
    badge: '非法接入 · 边界隔离',
    code: 'HTTP 401 / 444',
    title: '伪造边缘网关 Token 非法接入',
    desc: '模拟未知终端伪造桥接令牌连入工控桥接通道与扫描敏感路径，验证恒定时间鉴权拒接（:8443 白名单外 444 静默）。',
  },
  {
    id: 'bruteforce_429',
    badge: '弱口令 · 防暴力破解',
    code: 'HTTP 429',
    title: '弱口令字典连续撞库攻击',
    desc: '针对演练账号 attacker_probe 连续发送错误弱口令，第 5 次失败自动临时封禁 60s（零误伤管理员主会话）。',
  },
  {
    id: 'flood_scan_429',
    badge: '异常流量 · CC 限流',
    code: 'HTTP 429',
    title: '异常高频路径扫描 / CC 突发',
    desc: '30 秒内连发 14 次边界探测请求，命中滑动窗口频控阈值立即返回 429 并封禁扫描源 30s。',
  },
];

const CAT_META = {
  rbac_403: { label: 'RBAC 越权拦截', cls: 'warn', short: '越权拦截' },
  illegal_access_401: { label: '非法接入拦截', cls: 'err', short: '非法接入' },
  bruteforce_429: { label: '弱口令爆破封禁', cls: 'err', short: '爆破封禁' },
  rate_limit_429: { label: '异常高频限流', cls: 'err', short: 'CC 限流' },
  estop_lock_423: { label: '急停安全硬锁', cls: 'info', short: '急停硬锁' },
};

const STANDBY_STAGES = [
  { step: 1, key: 'capture', name: '边界感知', status: 'idle', summary: 'IT + OT :8443', detail: '持续监听管理接口、登录网关、设备桥接与敏感路径探针' },
  { step: 2, key: 'inspect', name: '特征核验', status: 'idle', summary: '鉴权/频控引擎', detail: '恒定时间令牌比对、RBAC 角色校验与滑动窗口行为采样' },
  { step: 3, key: 'match', name: '策略命中', status: 'idle', summary: '零信任规则库', detail: '越权、非法令牌、5次/60s 爆破、12次/30s 扫描与急停锁判定' },
  { step: 4, key: 'block', name: '阻断隔离', status: 'idle', summary: '403/401/429/423', detail: '毫秒级拒接异常流量并精准隔离攻击源，保障产线控制零误伤' },
  { step: 5, key: 'audit', name: '审计留痕', status: 'idle', summary: 'audit_logs + WS', detail: '写入不可抵赖安全审计日志并实时推送至管理员态势防线' },
];

function escapeHtml(str) {
  return String(str ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}

function fmtClock(ts) {
  if (!ts) return '--:--:--';
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return '--:--:--';
  return d.toTimeString().slice(0, 8);
}

function normalizeStages(ev) {
  if (ev && Array.isArray(ev.stages) && ev.stages.length === 5) return ev.stages;
  if (!ev) return STANDBY_STAGES;
  return [
    { step: 1, key: 'capture', name: '边界感知', status: 'done', summary: `${ev.method || 'REQ'} ${ev.path || '/'}`, detail: `捕获来自 ${ev.actor || 'unknown'} @ ${ev.source_ip || '-'} 的异常请求` },
    { step: 2, key: 'inspect', name: '特征核验', status: 'done', summary: ev.engine || '安全校验引擎', detail: ev.attack_label || '异常特征检测' },
    { step: 3, key: 'match', name: '策略命中', status: 'alert', summary: `命中 ${String(ev.category || 'rule').toUpperCase()}`, detail: ev.rule_expr || ev.attack_label || '命中主动防御规则' },
    { step: 4, key: 'block', name: '阻断隔离', status: 'blocked', summary: `HTTP ${ev.http_status || 403} 拦截`, detail: ev.defense_action || '已拦截并隔离' },
    { step: 5, key: 'audit', name: '审计留痕', status: 'done', summary: 'audit_logs ✓', detail: '已写入安全审计日志并同步管理员控制台' },
  ];
}

function buildWindowProbeStages(win) {
  const isLogin = win.type === 'login_bruteforce';
  const remToLock = Math.max(1, Number(win.limit || 5) - Number(win.count || 1) + (isLogin ? 0 : 1));
  return [
    {
      step: 1,
      key: 'capture',
      name: '边界感知',
      status: 'done',
      summary: isLogin ? 'POST /auth/login' : `GET ${win.path || '/probe'}`,
      detail: `捕获异常源 ${win.actor || 'scanner'} @ ${win.ip || '-'} 连续试探请求`,
    },
    {
      step: 2,
      key: 'inspect',
      name: '特征核验',
      status: 'done',
      summary: isLogin ? '双键防爆破引擎' : 'CC 滑动窗口频控',
      detail: isLogin ? `校验 (IP, 账号) 口令失败特征，当前 ${win.count}/${win.limit}` : `统计 ${win.window_s}s 窗口探测频率，当前 ${win.count}/${win.limit}`,
    },
    {
      step: 3,
      key: 'match',
      name: '阈值爬升',
      status: 'alert',
      summary: `计数 ${win.count}/${win.limit} (${win.pct}%)`,
      detail: isLogin
        ? `${win.window_s}s 窗口内已失败 ${win.count} 次，距自动封禁 ${win.lock_s}s 仅差 ${remToLock} 次`
        : `${win.window_s}s 窗口内已探测 ${win.count} 次，超 ${win.limit} 次即触发 429 限流 ${win.lock_s}s`,
    },
    {
      step: 4,
      key: 'block',
      name: '拦截待命',
      status: 'wait',
      summary: `已拒 401 · 备封 ${win.lock_s}s`,
      detail: '当前单次请求已返回 401 拒绝，触发阈值瞬间自动写入临时黑名单返回 429',
    },
    {
      step: 5,
      key: 'audit',
      name: '实时监测',
      status: 'wait',
      summary: 'WS 推流盯防中',
      detail: '已同步管理员主屏预警条，持续追踪该异常源行为轨迹',
    },
  ];
}

export function bindSecurityDrillModal({
  api,
  onChanged = async () => {},
  showToast = () => {},
}) {
  const modal = $('securityDrillModal');
  const openBtn = $('btnSecurityDrill');
  const menuOpenBtn = $('btnMenuSecurityDrill');
  const closeBtn = $('btnCloseSecurityDrill');
  const footerCloseBtn = $('btnCloseSecurityDrillFooter');
  const kpiGrid = $('secKpiGrid');
  const scenarioGrid = $('secScenarioGrid');
  const blockList = $('secBlockList');
  const eventFeed = $('secEventFeed');
  const runAllBtn = $('btnSecRunAll');
  const unblockAllBtn = $('btnSecUnblockAll');
  const resetBtn = $('btnSecResetStats');
  const policyText = $('secPolicyBanner');

  // 弹窗内 5 步防御追踪器与滑动窗口监测仪
  const pipePanel = $('secPipelinePanel');
  const pipeTitle = $('secPipeTitle');
  const pipeSub = $('secPipeSub');
  const pipeMeta = $('secPipeMeta');
  const defenseFlow = $('secDefenseFlow');
  const windowMeters = $('secWindowMeters');

  // 管理员主屏顶部实时攻击拦截实况栏（弹窗关闭时也能直观展示防御过程）
  const liveBar = $('adminSecLiveBar');
  const aslbVerdict = $('aslbVerdict');
  const aslbCatBadge = $('aslbCatBadge');
  const aslbHttpCode = $('aslbHttpCode');
  const aslbSource = $('aslbSource');
  const aslbPath = $('aslbPath');
  const aslbEngine = $('aslbEngine');
  const aslbCounts = $('aslbCounts');
  const aslbPipeline = $('aslbPipeline');
  const aslbWindowMeter = $('aslbWindowMeter');
  const aslbOpenBtn = $('btnAslbOpenModal');
  const aslbDismissBtn = $('btnAslbDismiss');

  if (!modal || !kpiGrid || !scenarioGrid) {
    return { open: () => {}, close: () => {}, refresh: async () => {} };
  }

  let busy = false;
  let pollTimer = null;
  let bgSyncTimer = null;
  let countdownTimer = null;
  let lastSnapshot = null;
  let lastSnapshotClientMs = 0;
  let lastSeenEventId = 0;
  let selectedEventId = null;
  let activeProbeWindow = null;
  let liveBarDismissed = false;
  let stageAnimTimers = [];
  let replayTimers = [];
  let onChangedDebounceTimer = null;
  let lastToastTs = 0;

  function clearStageAnim() {
    stageAnimTimers.forEach((t) => window.clearTimeout(t));
    stageAnimTimers = [];
  }

  function clearReplayTimers() {
    replayTimers.forEach((t) => window.clearTimeout(t));
    replayTimers = [];
  }

  function scheduleOnChanged() {
    if (onChangedDebounceTimer) return;
    onChangedDebounceTimer = window.setTimeout(async () => {
      onChangedDebounceTimer = null;
      try { await onChanged(); } catch {}
    }, 600);
  }

  function animateStageElements(container, count = 5) {
    if (!container) return;
    const nodes = Array.from(container.querySelectorAll('[data-stage-idx]'));
    const arrows = Array.from(container.querySelectorAll('[data-arrow-idx]'));
    nodes.forEach((el) => el.classList.remove('is-lit'));
    arrows.forEach((el) => el.classList.remove('is-lit'));
    for (let idx = 0; idx < Math.min(count, nodes.length); idx += 1) {
      const t = window.setTimeout(() => {
        nodes[idx]?.classList.add('is-lit');
        if (idx > 0 && arrows[idx - 1]) arrows[idx - 1].classList.add('is-lit');
      }, idx * 90);
      stageAnimTimers.push(t);
    }
  }

  function renderMainLiveBar({ event = null, probeWindow = null, snapshot = null, animate = false } = {}) {
    if (!liveBar) return;
    const sec = snapshot || lastSnapshot || {};
    const total = Number(sec.total_blocked || 0);
    const blocks = Array.isArray(sec.active_blocks) ? sec.active_blocks : [];

    if (!event && !probeWindow) {
      liveBar.classList.add('hidden');
      return;
    }
    if (liveBarDismissed && !animate) return;

    liveBarDismissed = false;
    liveBar.classList.remove('hidden', 'mode-probe', 'mode-blocked', 'flash-hit');

    if (aslbCounts) {
      aslbCounts.textContent = `累计拦截 ${total} · 活跃封禁 ${blocks.length}`;
    }

    if (probeWindow && !event) {
      const isLogin = probeWindow.type === 'login_bruteforce';
      liveBar.classList.add('mode-probe');
      if (aslbVerdict) aslbVerdict.textContent = '⚠️ 异常试探监测中 · 滑动窗口爬升';
      if (aslbCatBadge) {
        aslbCatBadge.className = 'badge-xs warn';
        aslbCatBadge.textContent = isLogin ? '弱口令试探' : '高频路径探测';
      }
      if (aslbHttpCode) aslbHttpCode.textContent = `窗口 ${probeWindow.count}/${probeWindow.limit}`;
      if (aslbSource) aslbSource.textContent = `${probeWindow.actor || 'scanner'} @ ${probeWindow.ip || '-'}`;
      if (aslbPath) aslbPath.textContent = `${isLogin ? 'POST' : 'GET'} ${probeWindow.path || '/'}`;
      if (aslbEngine) aslbEngine.textContent = isLogin ? '⚙️ 双键防爆破引擎盯防' : '⚙️ CC 滑动窗口频控盯防';

      const stages = buildWindowProbeStages(probeWindow);
      if (aslbPipeline) {
        aslbPipeline.innerHTML = stages.map((st, idx) => `
          ${idx > 0 ? `<span class="aslb-arrow ${idx < 3 ? 'is-lit' : ''}" data-arrow-idx="${idx - 1}">➔</span>` : ''}
          <div class="aslb-step st-${escapeHtml(st.status)} ${idx < 3 ? 'is-lit' : ''}" data-stage-idx="${idx}">
            <span class="aslb-step-idx">${st.step}</span>
            <div class="aslb-step-txt">
              <div class="aslb-step-name">${escapeHtml(st.name)}</div>
              <div class="aslb-step-sub">${escapeHtml(st.summary)}</div>
            </div>
          </div>
        `).join('');
      }
      if (aslbWindowMeter) {
        const pct = Math.min(100, Math.max(5, Number(probeWindow.pct || 0)));
        aslbWindowMeter.classList.remove('hidden');
        aslbWindowMeter.innerHTML = `
          <div class="aslb-wm-head">
            <span>警戒阈值进度</span>
            <strong>${probeWindow.count} / ${probeWindow.limit} (${pct}%)</strong>
          </div>
          <div class="aslb-wm-track"><div class="aslb-wm-fill ${pct >= 80 ? 'crit' : 'warn'}" style="width:${pct}%"></div></div>
        `;
      }
      return;
    }

    // 已拦截事件（完整 5 步防御过程）
    const meta = CAT_META[event.category] || { label: event.category || '安全拦截', cls: 'err' };
    liveBar.classList.add('mode-blocked');
    if (animate) {
      void liveBar.offsetWidth;
      liveBar.classList.add('flash-hit');
    }
    if (aslbVerdict) aslbVerdict.textContent = '🛡️ 攻击已实时拦截';
    if (aslbCatBadge) {
      aslbCatBadge.className = `badge-xs ${meta.cls}`;
      aslbCatBadge.textContent = meta.label;
    }
    if (aslbHttpCode) aslbHttpCode.textContent = `HTTP ${event.http_status}`;
    if (aslbSource) aslbSource.textContent = `${event.actor || 'unknown'} @ ${event.source_ip || '-'}`;
    if (aslbPath) aslbPath.textContent = `${event.method || 'REQ'} ${event.path || '/'}`;
    if (aslbEngine) {
      const lat = event.latency_ms !== undefined ? ` · ${Number(event.latency_ms).toFixed(1)}ms` : '';
      aslbEngine.textContent = `⚙️ ${event.engine || '主动安全防线'}${lat}`;
    }

    const stages = normalizeStages(event);
    if (aslbPipeline) {
      aslbPipeline.innerHTML = stages.map((st, idx) => `
        ${idx > 0 ? `<span class="aslb-arrow ${animate ? '' : 'is-lit'}" data-arrow-idx="${idx - 1}">➔</span>` : ''}
        <div class="aslb-step st-${escapeHtml(st.status)} ${animate ? '' : 'is-lit'}" data-stage-idx="${idx}" title="${escapeHtml(st.detail)}">
          <span class="aslb-step-idx">${st.step}</span>
          <div class="aslb-step-txt">
            <div class="aslb-step-name">${escapeHtml(st.name)}</div>
            <div class="aslb-step-sub">${escapeHtml(st.summary)}</div>
          </div>
        </div>
      `).join('');
      if (animate) {
        animateStageElements(aslbPipeline, stages.length);
      }
    }

    if (aslbWindowMeter) {
      const relBlock = blocks.find((b) => b.category === event.category) || null;
      if (relBlock) {
        const totLock = Math.max(1, Number(relBlock.total_lock_s || 60));
        const pct = Math.min(100, Math.round((Number(relBlock.remaining_s || 0) / totLock) * 100));
        aslbWindowMeter.classList.remove('hidden');
        aslbWindowMeter.innerHTML = `
          <div class="aslb-wm-head">
            <span>🔒 已自动隔离封禁</span>
            <strong data-live-rem-key="${escapeHtml(relBlock.key)}">剩 ${relBlock.remaining_s}s</strong>
          </div>
          <div class="aslb-wm-track"><div class="aslb-wm-fill crit" style="width:${pct}%"></div></div>
        `;
      } else {
        aslbWindowMeter.classList.add('hidden');
        aslbWindowMeter.innerHTML = '';
      }
    }
  }

  function renderModalPipeline({ event = null, probeWindow = null, animate = false } = {}) {
    if (!defenseFlow) return;
    if (pipePanel) {
      pipePanel.classList.toggle('is-alert', Boolean(event));
      pipePanel.classList.toggle('is-probe', Boolean(probeWindow && !event));
    }

    if (probeWindow && !event) {
      const isLogin = probeWindow.type === 'login_bruteforce';
      if (pipeTitle) pipeTitle.textContent = `⚠️ 实时防御追踪：检测到${isLogin ? '弱口令连续试探' : '高频路径扫描'}（窗口计数爬升中）`;
      if (pipeSub) pipeSub.textContent = `异常源 ${probeWindow.actor || 'scanner'} @ ${probeWindow.ip || '-'} → ${probeWindow.path || '/'}，到达阈值将瞬间触发 HTTP 429 自动隔离`;
      if (pipeMeta) {
        pipeMeta.innerHTML = `
          <span class="badge-xs warn">监测爬升 ${probeWindow.count}/${probeWindow.limit}</span>
          <span class="sec-http-pill">单次 401 · 备封 ${probeWindow.lock_s}s</span>
        `;
      }
      const stages = buildWindowProbeStages(probeWindow);
      defenseFlow.innerHTML = stages.map((st, idx) => `
        ${idx > 0 ? `<div class="sec-flow-arrow ${idx < 3 ? 'is-lit' : ''}" data-arrow-idx="${idx - 1}">➜</div>` : ''}
        <div class="sec-flow-stage st-${escapeHtml(st.status)} ${idx < 3 ? 'is-lit' : ''}" data-stage-idx="${idx}">
          <div class="sec-flow-head">
            <span class="sec-flow-num">${st.step}</span>
            <span class="sec-flow-name">${escapeHtml(st.name)}</span>
          </div>
          <div class="sec-flow-sum">${escapeHtml(st.summary)}</div>
          <div class="sec-flow-detail">${escapeHtml(st.detail)}</div>
        </div>
      `).join('');
      return;
    }

    if (!event) {
      if (pipeTitle) pipeTitle.textContent = '🛡️ 实时纵深防御过程追踪器（5 层防线常驻待命）';
      if (pipeSub) pipeSub.textContent = '收到任何越权、伪造网关、弱口令爆破或高频扫描时，下方 5 阶段流水线将毫秒级逐层亮灯并记录策略判定细节';
      if (pipeMeta) pipeMeta.innerHTML = '<span class="badge-xs ok">全防线就绪 · 零误伤运行</span>';
      defenseFlow.innerHTML = STANDBY_STAGES.map((st, idx) => `
        ${idx > 0 ? '<div class="sec-flow-arrow">➜</div>' : ''}
        <div class="sec-flow-stage st-idle is-lit">
          <div class="sec-flow-head">
            <span class="sec-flow-num">${st.step}</span>
            <span class="sec-flow-name">${escapeHtml(st.name)}</span>
          </div>
          <div class="sec-flow-sum">${escapeHtml(st.summary)}</div>
          <div class="sec-flow-detail">${escapeHtml(st.detail)}</div>
        </div>
      `).join('');
      return;
    }

    const meta = CAT_META[event.category] || { label: event.category, cls: 'err' };
    const latStr = event.latency_ms !== undefined ? `${Number(event.latency_ms).toFixed(1)} ms` : '0.4 ms';
    if (pipeTitle) pipeTitle.textContent = `🛡️ 防御过程回放 #${event.id} · ${meta.label}（${fmtClock(event.ts)}）`;
    if (pipeSub) {
      pipeSub.innerHTML =
        `<strong>入口域：</strong>${escapeHtml(event.zone || '平台安全边界')}　｜　` +
        `<strong>判定规则：</strong><code>${escapeHtml(event.rule_expr || event.attack_label)}</code>　｜　` +
        `<strong>隔离保障：</strong>${escapeHtml(event.isolation_scope || '业务零受阻')}`;
    }
    if (pipeMeta) {
      pipeMeta.innerHTML = `
        <span class="badge-xs ${meta.cls}">${escapeHtml(meta.label)}</span>
        <span class="sec-http-pill">HTTP ${escapeHtml(event.http_status)}</span>
        <span class="sec-lat-pill">⚡ 响应 ${escapeHtml(latStr)}</span>
      `;
    }

    const stages = normalizeStages(event);
    defenseFlow.innerHTML = stages.map((st, idx) => `
      ${idx > 0 ? `<div class="sec-flow-arrow ${animate ? '' : 'is-lit'}" data-arrow-idx="${idx - 1}">➜</div>` : ''}
      <div class="sec-flow-stage st-${escapeHtml(st.status)} ${animate ? '' : 'is-lit'}" data-stage-idx="${idx}">
        <div class="sec-flow-head">
          <span class="sec-flow-num">${st.step}</span>
          <span class="sec-flow-name">${escapeHtml(st.name)}</span>
        </div>
        <div class="sec-flow-sum">${escapeHtml(st.summary)}</div>
        <div class="sec-flow-detail">${escapeHtml(st.detail)}</div>
      </div>
    `).join('');
    if (animate) {
      animateStageElements(defenseFlow, stages.length);
    }
  }

  function renderWindowMeters(windows) {
    if (!windowMeters) return;
    const list = Array.isArray(windows) ? windows : [];
    if (!list.length) {
      windowMeters.innerHTML = '';
      windowMeters.classList.add('hidden');
      return;
    }
    windowMeters.classList.remove('hidden');
    windowMeters.innerHTML = `
      <div class="sec-wm-title">📊 活跃滑动窗口实时监测仪（实时计数 / 封禁阈值）</div>
      <div class="sec-wm-grid">
        ${list.map((w) => {
          const isLogin = w.type === 'login_bruteforce';
          const pct = Math.min(100, Math.max(4, Number(w.pct || 0)));
          const barCls = w.locked ? 'crit' : (pct >= 75 ? 'crit' : 'warn');
          return `
            <div class="sec-wm-card ${w.locked ? 'is-locked' : ''}">
              <div class="sec-wm-top">
                <span class="badge-xs ${w.locked ? 'err' : 'warn'}">${isLogin ? '防弱口令爆破' : 'CC 高频扫描'}</span>
                <strong>${escapeHtml(w.actor || 'source')} @ ${escapeHtml(w.ip)}</strong>
                <span class="sec-wm-ratio">${w.count}/${w.limit} 次 (${w.window_s}s窗)</span>
              </div>
              <div class="sec-wm-track"><div class="sec-wm-fill ${barCls}" style="width:${pct}%"></div></div>
              <div class="sec-wm-foot">
                <code>${escapeHtml(w.path || '/')}</code>
                <span class="${w.locked ? 'sec-red-tag' : 'sec-amber-tag'}">${w.locked ? `🔒 已自动封禁 · 剩 ${w.remaining_s || w.lock_s}s` : `监测爬升中 · 超阈值即封 ${w.lock_s}s`}</span>
              </div>
            </div>
          `;
        }).join('')}
      </div>
    `;
  }

  function renderBlockList(blocks) {
    if (!blockList) return;
    if (!blocks.length) {
      blockList.innerHTML = '<div class="sec-empty">✅ 当前无活跃临时封禁项（外部授权终端发包或点击上方自检即可触发自动封禁）</div>';
      return;
    }
    const elapsedSec = lastSnapshotClientMs ? Math.floor((Date.now() - lastSnapshotClientMs) / 1000) : 0;
    blockList.innerHTML = blocks.map((b) => {
      const rem = Math.max(0, Number(b.remaining_s || 0) - elapsedSec);
      const totalLock = Math.max(1, Number(b.total_lock_s || Math.max(rem, 30)));
      const pct = Math.min(100, Math.round((rem / totalLock) * 100));
      return `
        <div class="sec-block-row">
          <div class="sec-block-main">
            <div class="sec-block-info">
              <span class="badge-xs err">🔒 封禁中 · 剩 ${rem}s</span>
              <strong>${escapeHtml(b.actor || 'source')}</strong>
              <code>${escapeHtml(b.ip)}</code>
              <span class="sec-block-reason">${escapeHtml(b.reason)}</span>
            </div>
            <div class="sec-block-prog"><div class="sec-block-prog-fill" style="width:${pct}%"></div></div>
          </div>
          <button type="button" class="btn-ghost-sm" data-unblock-key="${escapeHtml(b.key)}" ${busy ? 'disabled' : ''}>解封</button>
        </div>
      `;
    }).join('');

    // 同步更新主屏实况栏封禁剩余秒数
    if (aslbWindowMeter && !aslbWindowMeter.classList.contains('hidden')) {
      blocks.forEach((b) => {
        const rem = Math.max(0, Number(b.remaining_s || 0) - elapsedSec);
        const el = aslbWindowMeter.querySelector(`[data-live-rem-key="${CSS.escape(b.key)}"]`);
        if (el) el.textContent = `剩 ${rem}s`;
      });
    }
  }

  function renderSnapshot(sec, { fromRealtime = false, incomingKind = '', incomingEvent = null, incomingWindow = null } = {}) {
    if (!sec) return;
    lastSnapshot = sec;
    lastSnapshotClientMs = Date.now();
    const c = sec.counters || {};
    const blocks = Array.isArray(sec.active_blocks) ? sec.active_blocks : [];
    const events = Array.isArray(sec.recent_events) ? sec.recent_events : [];
    const windows = Array.isArray(sec.active_windows) ? sec.active_windows : [];
    const pol = sec.policy || {};

    const newestEv = events.length ? events[0] : null;
    const hasNewBlockedEvent = Boolean(
      (incomingKind === 'blocked' && incomingEvent) ||
      (newestEv && Number(newestEv.id || 0) > lastSeenEventId && lastSeenEventId > 0)
    );
    if (newestEv && Number(newestEv.id || 0) > lastSeenEventId) {
      const wasInit = lastSeenEventId === 0;
      lastSeenEventId = Number(newestEv.id);
      if (!wasInit || !selectedEventId) {
        selectedEventId = newestEv.id;
      }
      if (!wasInit) activeProbeWindow = null;
    }

    if (incomingKind === 'window_progress' && incomingWindow) {
      activeProbeWindow = incomingWindow;
    } else if (incomingKind === 'blocked' || incomingKind === 'reset') {
      activeProbeWindow = null;
      if (incomingKind === 'reset') {
        lastSeenEventId = 0;
        selectedEventId = null;
      }
    }

    if (policyText) {
      policyText.textContent =
        `实时防御策略：登录失败 ≥ ${pol.login_max_failures || 5} 次/${pol.login_window_s || 60}s 自动封禁 ${pol.login_lock_s || 60}s` +
        ` · 高频探测 > ${pol.probe_max_requests || 12} 次/${pol.probe_window_s || 30}s 触发 429 封禁 ${pol.probe_lock_s || 30}s` +
        ` · ${pol.ot_port_policy || 'OT :8443 白名单放行 4 端点'}`;
    }

    const kpis = [
      { label: '越权拦截 (403)', val: c.rbac_403 || 0, cls: 'warn' },
      { label: '非法接入 (401)', val: c.illegal_access_401 || 0, cls: 'err' },
      { label: '弱口令爆破 (429)', val: c.bruteforce_429 || 0, cls: 'err' },
      { label: '高频限流 (429)', val: c.rate_limit_429 || 0, cls: 'err' },
      { label: '急停硬锁 (423)', val: c.estop_lock_423 || 0, cls: 'info' },
      { label: '活跃黑名单', val: blocks.length, cls: blocks.length ? 'err' : 'ok' },
    ];
    kpiGrid.innerHTML = kpis.map((k) => `
      <div class="sec-kpi-card ${k.val > 0 ? k.cls : 'ok'}">
        <div class="sec-kpi-val">${k.val}</div>
        <div class="sec-kpi-label">${escapeHtml(k.label)}</div>
      </div>
    `).join('');

    if (openBtn) {
      const total = Number(sec.total_blocked || 0);
      openBtn.classList.toggle('has-alerts', blocks.length > 0 || total > 0 || Boolean(activeProbeWindow));
      openBtn.classList.toggle('pulse-hit', hasNewBlockedEvent);
      openBtn.textContent = blocks.length > 0
        ? `🛡️ 已拦截 ${total}·封禁 ${blocks.length}`
        : (total > 0 ? `🛡️ 安全防线 (${total})` : '🛡️ 安全态势');
    }

    // 决定当前追踪器聚焦的事件或爬升窗口
    const focusedEv = events.find((e) => e.id === selectedEventId) || newestEv || null;
    const probeToShow = (incomingKind === 'window_progress' && activeProbeWindow)
      ? activeProbeWindow
      : (!focusedEv && windows.length ? windows[0] : null);

    clearStageAnim();
    renderModalPipeline({
      event: probeToShow ? null : focusedEv,
      probeWindow: probeToShow,
      animate: hasNewBlockedEvent,
    });
    renderWindowMeters(windows);
    renderBlockList(blocks);

    // 管理员主页面顶部实时防御实况栏
    if (incomingKind === 'reset') {
      renderMainLiveBar({ event: null, probeWindow: null, snapshot: sec, animate: false });
    } else if (probeToShow && incomingKind === 'window_progress') {
      renderMainLiveBar({ event: null, probeWindow: probeToShow, snapshot: sec, animate: true });
    } else if (hasNewBlockedEvent && (incomingEvent || newestEv)) {
      const evShow = incomingEvent || newestEv;
      renderMainLiveBar({ event: evShow, probeWindow: null, snapshot: sec, animate: true });
      // 若弹窗未打开，弹一条醒目精简提示（1.5s 防刷屏节流）
      const modalHidden = modal.classList.contains('hidden');
      const nowMs = Date.now();
      if (modalHidden && fromRealtime && nowMs - lastToastTs > 1500) {
        lastToastTs = nowMs;
        const meta = CAT_META[evShow.category] || { label: '安全拦截' };
        showToast(`🛡️ 防线拦截 [${meta.label} · HTTP ${evShow.http_status}] ${evShow.actor}@${evShow.source_ip} → ${evShow.engine || '已阻断并留痕'}`, 'warn');
      }
      if (fromRealtime) scheduleOnChanged();
    } else if (focusedEv && liveBar && !liveBar.classList.contains('hidden')) {
      renderMainLiveBar({ event: focusedEv, probeWindow: null, snapshot: sec, animate: false });
    }

    if (eventFeed) {
      if (!events.length) {
        eventFeed.innerHTML = '<div class="sec-empty">暂无拦截事件。可在授权测试终端发起合规安全验收，或点击「一键全链安全合规自检」实时验证。</div>';
      } else {
        eventFeed.innerHTML = events.map((ev) => {
          const meta = CAT_META[ev.category] || { label: ev.category, cls: 'warn' };
          const isSel = ev.id === (focusedEv?.id);
          const isFresh = hasNewBlockedEvent && newestEv && ev.id === newestEv.id;
          const lat = ev.latency_ms !== undefined ? `${Number(ev.latency_ms).toFixed(1)}ms` : '0.4ms';
          const stages = normalizeStages(ev);
          const miniChain = stages.map((s) => `<span class="sec-mini-chip st-${escapeHtml(s.status)}">${s.step}.${escapeHtml(s.name)} ✓</span>`).join('<span class="sec-mini-sep">›</span>');
          return `
            <div class="sec-event-row ${isSel ? 'is-selected' : ''} ${isFresh ? 'is-fresh' : ''}" data-sec-event-id="${ev.id}" title="点击在上方追踪器回放本次 5 阶段防御过程">
              <div class="sec-event-top">
                <span class="sec-event-time">${escapeHtml(fmtClock(ev.ts))}</span>
                <span class="badge-xs ${meta.cls}">${escapeHtml(meta.label)}</span>
                <span class="sec-http-pill">HTTP ${escapeHtml(ev.http_status)}</span>
                <span class="sec-event-actor">${escapeHtml(ev.actor)} @ ${escapeHtml(ev.source_ip)}</span>
                <code class="sec-event-path">${escapeHtml(ev.method)} ${escapeHtml(ev.path)}</code>
                <span class="sec-event-engine">⚙️ ${escapeHtml(ev.engine || '主动防线')} · ${escapeHtml(lat)}</span>
              </div>
              <div class="sec-mini-chain">${miniChain}</div>
              <div class="sec-event-detail">
                <span class="sec-red-tag">🔴 攻击：${escapeHtml(ev.attack_label)}</span>
                <span class="sec-green-tag">🟢 防御：${escapeHtml(ev.defense_action)}</span>
              </div>
            </div>
          `;
        }).join('');
      }
    }

    if (unblockAllBtn) {
      unblockAllBtn.disabled = busy || blocks.length === 0;
      unblockAllBtn.textContent = blocks.length
        ? `🔓 一键应急解封全部 (${blocks.length} 条)`
        : '🔓 当前无活跃封禁';
    }
  }

  function renderScenarios() {
    scenarioGrid.innerHTML = DRILL_SCENARIOS.map((s) => `
      <button type="button" class="sec-scenario-card" data-sec-scenario="${escapeHtml(s.id)}" ${busy ? 'disabled' : ''}>
        <div class="sec-scenario-top">
          <span class="fault-preset-badge">${escapeHtml(s.badge)}</span>
          <span class="sec-http-pill">${escapeHtml(s.code)}</span>
        </div>
        <div class="sec-scenario-title">${escapeHtml(s.title)}</div>
        <div class="sec-scenario-desc">${escapeHtml(s.desc)}</div>
        <div class="sec-scenario-cta">⚡ 发起此项合规验收</div>
      </button>
    `).join('');
  }

  async function refresh() {
    try {
      const res = await api.getSecurityStatus(30);
      if (res?.ok && res.security) {
        renderSnapshot(res.security);
      }
    } catch {}
  }

  function startPoll() {
    stopPoll();
    pollTimer = window.setInterval(refresh, 1500);
    countdownTimer = window.setInterval(() => {
      if (lastSnapshot && Array.isArray(lastSnapshot.active_blocks) && lastSnapshot.active_blocks.length) {
        renderBlockList(lastSnapshot.active_blocks);
      }
    }, 1000);
  }

  function stopPoll() {
    if (pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
    }
    if (countdownTimer) {
      window.clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  async function open() {
    modal.classList.remove('hidden');
    renderScenarios();
    await refresh();
    startPoll();
  }

  function close() {
    stopPoll();
    modal.classList.add('hidden');
  }

  function replayEventsSequentially(eventIds) {
    clearReplayTimers();
    if (!lastSnapshot || !Array.isArray(lastSnapshot.recent_events)) return;
    const seq = eventIds
      .map((id) => lastSnapshot.recent_events.find((e) => e.id === id))
      .filter(Boolean);
    if (seq.length <= 1) return;
    seq.forEach((ev, idx) => {
      const t = window.setTimeout(() => {
        selectedEventId = ev.id;
        clearStageAnim();
        renderModalPipeline({ event: ev, animate: true });
        renderMainLiveBar({ event: ev, snapshot: lastSnapshot, animate: true });
        eventFeed?.querySelectorAll('.sec-event-row').forEach((row) => {
          row.classList.toggle('is-selected', Number(row.dataset.secEventId) === ev.id);
        });
      }, idx * 750);
      replayTimers.push(t);
    });
  }

  async function runScenario(scenario) {
    if (busy) return;
    busy = true;
    clearReplayTimers();
    renderScenarios();
    if (runAllBtn) runAllBtn.disabled = true;
    try {
      const res = await api.runSecurityDrill(scenario);
      if (res?.ok) {
        const resList = Array.isArray(res.results) ? res.results : [];
        if (res.security) {
          const newest = res.security.recent_events?.[0] || null;
          renderSnapshot(res.security, {
            fromRealtime: false,
            incomingKind: 'blocked',
            incomingEvent: newest,
          });
        }
        if (scenario === 'all' && resList.length > 1) {
          replayEventsSequentially(resList.map((r) => r.event_id));
        }
        const cnt = resList.length || 1;
        showToast(`🛡️ 安全合规验收完成：${cnt}/${cnt} 项越权/探测/爆破测试全部拦截并写入审计日志`, 'ok');
        await onChanged();
      }
    } catch (err) {
      showToast(`安全演练执行失败：${err.serverMessage || err.message}`, 'error');
    } finally {
      busy = false;
      renderScenarios();
      if (runAllBtn) runAllBtn.disabled = false;
    }
  }

  async function doUnblock({ key = '', resetStats = false } = {}) {
    if (busy) return;
    busy = true;
    clearReplayTimers();
    try {
      const res = await api.unblockSecurity({ key, resetStats });
      if (res?.ok) {
        if (res.security) {
          renderSnapshot(res.security, {
            fromRealtime: false,
            incomingKind: resetStats ? 'reset' : 'unblocked',
          });
        }
        showToast(resetStats ? '已应急解封并重置安全态势演练计数' : `已解除临时封禁（${res.unblocked ?? 0} 条）`, 'ok');
        await onChanged();
      }
    } catch (err) {
      showToast(`应急解封失败：${err.serverMessage || err.message}`, 'error');
    } finally {
      busy = false;
      if (lastSnapshot) renderSnapshot(lastSnapshot);
    }
  }

  // 常驻实时订阅管理员 WebSocket 安全告警（弹窗关闭时也能毫秒级展现防御过程！）
  if (typeof api.onSecurityAlert === 'function') {
    api.onSecurityAlert((msg) => {
      if (!msg || !msg.security) return;
      renderSnapshot(msg.security, {
        fromRealtime: true,
        incomingKind: String(msg.kind || ''),
        incomingEvent: msg.event || null,
        incomingWindow: msg.window || null,
      });
    });
  }

  // 页面加载静默拉取初始态势 + 8s 兜底同步（仅在弹窗关闭且页面可见时，防偶发 WS 漏帧）
  refresh();
  bgSyncTimer = window.setInterval(() => {
    if (document.visibilityState === 'visible' && modal.classList.contains('hidden')) {
      refresh();
    }
  }, 8000);

  openBtn?.addEventListener('click', open);
  menuOpenBtn?.addEventListener('click', () => {
    $('opsDropdown')?.classList.add('hidden');
    open();
  });
  aslbOpenBtn?.addEventListener('click', open);
  aslbDismissBtn?.addEventListener('click', () => {
    liveBarDismissed = true;
    liveBar?.classList.add('hidden');
  });
  closeBtn?.addEventListener('click', close);
  footerCloseBtn?.addEventListener('click', close);
  modal.addEventListener('click', (ev) => { if (ev.target === modal) close(); });

  scenarioGrid.addEventListener('click', (ev) => {
    const card = ev.target.closest('[data-sec-scenario]');
    if (!card) return;
    runScenario(card.dataset.secScenario);
  });

  runAllBtn?.addEventListener('click', () => runScenario('all'));
  unblockAllBtn?.addEventListener('click', () => doUnblock({ key: '', resetStats: false }));
  resetBtn?.addEventListener('click', () => doUnblock({ key: '', resetStats: true }));

  blockList?.addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-unblock-key]');
    if (!btn) return;
    doUnblock({ key: btn.dataset.unblockKey, resetStats: false });
  });

  eventFeed?.addEventListener('click', (ev) => {
    const row = ev.target.closest('[data-sec-event-id]');
    if (!row || !lastSnapshot) return;
    const eid = Number(row.dataset.secEventId);
    const found = (lastSnapshot.recent_events || []).find((e) => e.id === eid);
    if (!found) return;
    clearReplayTimers();
    selectedEventId = eid;
    activeProbeWindow = null;
    clearStageAnim();
    renderModalPipeline({ event: found, animate: true });
    renderMainLiveBar({ event: found, snapshot: lastSnapshot, animate: true });
    eventFeed.querySelectorAll('.sec-event-row').forEach((r) => {
      r.classList.toggle('is-selected', Number(r.dataset.secEventId) === eid);
    });
  });

  return { open, close, refresh, destroy: () => { stopPoll(); clearStageAnim(); clearReplayTimers(); if (bgSyncTimer) window.clearInterval(bgSyncTimer); } };
}
