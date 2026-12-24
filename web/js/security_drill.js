/**
 * 工业网络安全主动防御与红蓝攻防演练台（仅管理员 /admin.html 可见）
 * ------------------------------------------------------------------
 * 1. 实时轮询后端 GET /api/v1/security/status（1.5s 刷新），当 3/4 号红队黑客从各自终端/手机
 *    发起真实越权、非法网关接入、弱口令撞库或异常高频扫描时，大屏 1.5s 内自动跳数并滚出拦截详情；
 * 2. 同时支持管理员一键发起 4 项合规红蓝攻防自检（全部真实命中后端防御引擎并写入 audit_logs）；
 * 3. 支持一键应急解封临时黑名单与重置演练计数，零硬件风险。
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
    desc: '5 秒内连发 14 次边界探测请求，命中滑动窗口频控阈值立即返回 429 并封禁扫描源 30s。',
  },
];

const CAT_META = {
  rbac_403: { label: 'RBAC 越权拦截', cls: 'warn' },
  illegal_access_401: { label: '非法接入拦截', cls: 'err' },
  bruteforce_429: { label: '弱口令爆破封禁', cls: 'err' },
  rate_limit_429: { label: '异常高频限流', cls: 'err' },
  estop_lock_423: { label: '急停安全硬锁', cls: 'info' },
};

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

  if (!modal || !kpiGrid || !scenarioGrid) {
    return { open: () => {}, close: () => {}, refresh: async () => {} };
  }

  let busy = false;
  let pollTimer = null;
  let lastSnapshot = null;

  function renderSnapshot(sec) {
    if (!sec) return;
    lastSnapshot = sec;
    const c = sec.counters || {};
    const blocks = Array.isArray(sec.active_blocks) ? sec.active_blocks : [];
    const events = Array.isArray(sec.recent_events) ? sec.recent_events : [];
    const pol = sec.policy || {};

    if (policyText) {
      policyText.textContent =
        `实时防御策略：登录失败 ≥ ${pol.login_max_failures || 5} 次/${pol.login_window_s || 60}s 自动封禁 ${pol.login_lock_s || 60}s` +
        ` · 高频探测 > ${pol.probe_max_requests || 12} 次/${pol.probe_window_s || 5}s 触发 429 封禁 ${pol.probe_lock_s || 30}s` +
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
      openBtn.classList.toggle('has-alerts', blocks.length > 0 || total > 0);
      openBtn.textContent = blocks.length > 0
        ? `🛡️ 已拦截 ${total}·封禁 ${blocks.length}`
        : (total > 0 ? `🛡️ 安全防线 (${total})` : '🛡️ 安全态势');
    }

    if (blockList) {
      if (!blocks.length) {
        blockList.innerHTML = '<div class="sec-empty">✅ 当前无活跃临时封禁项（支持外部授权安全测试终端实时发包或点击上方自检按钮）</div>';
      } else {
        blockList.innerHTML = blocks.map((b) => `
          <div class="sec-block-row">
            <div class="sec-block-info">
              <span class="badge-xs err">封禁中 · 剩 ${b.remaining_s}s</span>
              <strong>${escapeHtml(b.actor || 'source')}</strong>
              <code>${escapeHtml(b.ip)}</code>
              <span class="sec-block-reason">${escapeHtml(b.reason)}</span>
            </div>
            <button type="button" class="btn-ghost-sm" data-unblock-key="${escapeHtml(b.key)}" ${busy ? 'disabled' : ''}>解封</button>
          </div>
        `).join('');
      }
    }

    if (eventFeed) {
      if (!events.length) {
        eventFeed.innerHTML = '<div class="sec-empty">暂无拦截事件。可在授权测试终端发起合规安全验收，或点击「一键全链安全合规自检」实时验证。</div>';
      } else {
        eventFeed.innerHTML = events.map((ev) => {
          const meta = CAT_META[ev.category] || { label: ev.category, cls: 'warn' };
          return `
            <div class="sec-event-row">
              <div class="sec-event-top">
                <span class="sec-event-time">${escapeHtml(fmtClock(ev.ts))}</span>
                <span class="badge-xs ${meta.cls}">${escapeHtml(meta.label)}</span>
                <span class="sec-http-pill">HTTP ${escapeHtml(ev.http_status)}</span>
                <span class="sec-event-actor">${escapeHtml(ev.actor)} @ ${escapeHtml(ev.source_ip)}</span>
                <code class="sec-event-path">${escapeHtml(ev.method)} ${escapeHtml(ev.path)}</code>
              </div>
              <div class="sec-event-detail">
                <span class="sec-red-tag">🔴 攻击：${escapeHtml(ev.attack_label)}</span>
                <span class="sec-green-tag">🟢 拦截：${escapeHtml(ev.defense_action)}</span>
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
  }

  function stopPoll() {
    if (pollTimer) {
      window.clearInterval(pollTimer);
      pollTimer = null;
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

  async function runScenario(scenario) {
    if (busy) return;
    busy = true;
    renderScenarios();
    if (runAllBtn) runAllBtn.disabled = true;
    try {
      const res = await api.runSecurityDrill(scenario);
      if (res?.ok) {
        if (res.security) renderSnapshot(res.security);
        const cnt = Array.isArray(res.results) ? res.results.length : 1;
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
    try {
      const res = await api.unblockSecurity({ key, resetStats });
      if (res?.ok) {
        if (res.security) renderSnapshot(res.security);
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

  openBtn?.addEventListener('click', open);
  menuOpenBtn?.addEventListener('click', () => {
    $('opsDropdown')?.classList.add('hidden');
    open();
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

  return { open, close, refresh };
}
