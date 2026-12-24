/**
 * 工业互联网通用底座弹窗：标准物模型 TSL + 异构 Modbus TCP 实连 + 低代码场景规则编排 + 三主体跨域协同
 * 仅管理员 /admin.html 可见，零外部 CDN 原生实现。
 */

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}

export function bindIiotHubModal({
  api,
  openBtnId = 'btnMenuIiotHub',
  onChanged = async () => {},
  showToast = () => {},
}) {
  const modal = $('iiotHubModal');
  const openBtn = $(openBtnId) || $('btnMenuIiotHub') || $('btnDashIiotHub');
  const closeBtn = $('btnCloseIiotHub');
  const footerCloseBtn = $('btnCloseIiotHubFooter');
  const tabsBar = $('iiotHubTabs');
  const paneModels = $('iiotPaneModels');
  const paneRules = $('iiotPaneRules');
  const paneCross = $('iiotPaneCross');

  if (!modal || !tabsBar) {
    return { open: () => {}, close: () => {} };
  }

  let activeTab = 'models';
  let busy = false;

  function switchTab(tab) {
    activeTab = tab;
    tabsBar.querySelectorAll('[data-hub-tab]').forEach((b) => {
      b.classList.toggle('active', b.dataset.hubTab === tab);
    });
    paneModels?.classList.toggle('hidden', tab !== 'models');
    paneRules?.classList.toggle('hidden', tab !== 'rules');
    paneCross?.classList.toggle('hidden', tab !== 'cross');
  }

  function renderModbusBox(mb) {
    const box = $('iiotModbusLiveBox');
    if (!box) return;
    if (!mb || !mb.online) {
      box.innerHTML = `<div class="sec-empty">Modbus TCP 适配器未就绪：${escapeHtml(mb?.error || '等待首次轮询')}</div>`;
      return;
    }
    const regs = Array.isArray(mb.registers) ? mb.registers : [];
    const modeTag = mb.source_mode === 'external_modbus_tcp' ? '外部真实 PLC' : '内置功率联动验证从站（可切外部 PLC IP）';
    box.innerHTML = `
      <div class="hub-mb-head">
        <span class="badge-xs ok">Modbus TCP 在线 · ${escapeHtml(mb.rtt_ms)} ms</span>
        <code>${escapeHtml(mb.endpoint)}</code>
        <span class="hint-muted">${escapeHtml(modeTag)} · 轮询 #${escapeHtml(mb.poll_count || 1)} · 归一 ${escapeHtml(mb.model_id)}</span>
      </div>
      <div class="hub-mb-frames">
        <div><strong>TX (FC 0x03 请求帧):</strong> <code>${escapeHtml(mb.tx_hex || '--')}</code></div>
        <div><strong>RX (保持寄存器响应):</strong> <code>${escapeHtml(mb.rx_hex || '--')}</code></div>
      </div>
      <div class="hub-reg-grid">
        ${regs.map((r) => `
          <div class="hub-reg-card">
            <div class="hub-reg-top"><span>Reg ${escapeHtml(r.register)}</span><code>${escapeHtml(r.key)}</code></div>
            <div class="hub-reg-val">${escapeHtml(r.value)} <small>${escapeHtml(r.unit)}</small></div>
            <div class="hub-reg-name">${escapeHtml(r.name)} (raw=${escapeHtml(r.raw_u16)})</div>
          </div>
        `).join('')}
      </div>
    `;
  }

  function renderThingModels(data) {
    const srcEl = $('iiotHeteroGrid');
    const tslEl = $('iiotTslList');
    const sources = Array.isArray(data?.heterogeneous_sources) ? data.heterogeneous_sources : [];
    const models = Array.isArray(data?.thing_models) ? data.thing_models : [];
    if (srcEl) {
      srcEl.innerHTML = sources.map((s) => `
        <div class="hub-source-card">
          <div class="hub-source-tag">${escapeHtml(s.source_type)}</div>
          <div class="hub-source-dev">${escapeHtml(s.device)}</div>
          <div class="hub-source-proto">${escapeHtml(s.protocol)}</div>
          <div class="hub-source-model">归一化物模型：<code>${escapeHtml(s.model_id)}</code></div>
        </div>
      `).join('');
    }
    if (tslEl) {
      tslEl.innerHTML = models.map((m) => `
        <div class="hub-tsl-card">
          <div class="hub-tsl-head">
            <strong>${escapeHtml(m.name)}</strong>
            <code>${escapeHtml(m.model_id)}</code>
          </div>
          <div class="hub-tsl-sub">${escapeHtml(m.category)} ｜ 南向：${escapeHtml(m.southbound_protocol)}</div>
          <div class="hub-tsl-chips">
            <span>属性 (${(m.properties || []).length})：${(m.properties || []).map((p) => `<code>${escapeHtml(p.id)}</code>`).join(' ')}</span>
            <span>事件 (${(m.events || []).length})：${(m.events || []).map((e) => `<code>${escapeHtml(e.id)}</code>`).join(' ')}</span>
            <span>服务 (${(m.services || []).length})：${(m.services || []).map((s) => `<code>${escapeHtml(s.id)}</code>`).join(' ')}</span>
          </div>
        </div>
      `).join('');
    }
    renderModbusBox(data?.modbus_node);
  }

  function renderTenantsAndCross(tenants, dispatchRes = null) {
    const tGrid = $('iiotTenantGrid');
    if (tGrid && Array.isArray(tenants)) {
      tGrid.innerHTML = tenants.map((t) => `
        <div class="hub-tenant-card">
          <div class="hub-tsl-head">
            <strong>${escapeHtml(t.name)}</strong>
            <span class="badge-xs ok">${escapeHtml(t.entity_role)}</span>
          </div>
          <div class="hub-tsl-sub">边界网络：${escapeHtml(t.network_zone)}</div>
          <div class="hub-tsl-chips">${(t.capabilities || []).map((c) => `<span class="badge-xs">${escapeHtml(c)}</span>`).join(' ')}</div>
        </div>
      `).join('');
    }
    const dBox = $('iiotCrossDispatchBox');
    if (dBox && dispatchRes) {
      const cands = Array.isArray(dispatchRes.candidates) ? dispatchRes.candidates : [];
      dBox.innerHTML = `
        <div class="hub-eval-summary ${dispatchRes.cross_plant_reroute ? 'warn' : 'ok'}">
          ${escapeHtml(dispatchRes.reason || '排产评估完成')}
        </div>
        <div class="hub-eval-list">
          ${cands.map((c) => `
            <div class="hub-eval-row">
              <span class="badge-xs ${c.eligible ? 'ok' : 'err'}">${c.eligible ? `候选 · ${c.score}分` : '淘汰'}</span>
              <strong>${escapeHtml(c.tenant_name || 'A厂·主基地')}</strong>
              <code>${escapeHtml(c.device_id)}</code>
              <span>${escapeHtml(c.reason)}</span>
            </div>
          `).join('')}
        </div>
      `;
    }
  }

  function renderRules(data) {
    const rules = Array.isArray(data?.rules) ? data.rules : [];
    const listEl = $('iiotRuleList');
    if (!listEl) return;
    if (!rules.length) {
      listEl.innerHTML = '<div class="sec-empty">暂无低代码编排规则，可在上方组合条件与动作一键发布。</div>';
      return;
    }
    listEl.innerHTML = rules.map((r) => `
      <div class="hub-rule-row ${r.enabled ? '' : 'disabled'}">
        <div class="hub-rule-main">
          <div class="hub-rule-top">
            <span class="badge-xs ${r.enabled ? 'ok' : ''}">${r.enabled ? '生效中' : '已停用'}</span>
            <strong>${escapeHtml(r.name)}</strong>
            <span class="badge-xs info">${escapeHtml(r.scope_label || r.scope_tenant)}</span>
          </div>
          <div class="hub-rule-dsl">
            <strong>WHEN</strong> <code>${escapeHtml(r.metric)} ${escapeHtml(r.operator)} ${escapeHtml(r.threshold)}${escapeHtml(r.unit || '')}</code>
            <strong>THEN</strong> ${escapeHtml((r.action_labels || []).join(' + '))}
          </div>
        </div>
        <div class="hub-rule-ops">
          <button type="button" class="btn-ghost-sm" data-rule-toggle="${escapeHtml(r.rule_id)}" data-next-en="${r.enabled ? '0' : '1'}">${r.enabled ? '停用' : '启用'}</button>
          ${r.builtin ? '' : `<button type="button" class="btn-ghost-sm danger-hover" data-rule-del="${escapeHtml(r.rule_id)}">删除</button>`}
        </div>
      </div>
    `).join('');
  }

  async function refreshAll() {
    try {
      const [tmRes, rulesRes, dispRes] = await Promise.all([
        api.getIiotThingModels(),
        api.getIiotRules(),
        api.getDispatchRecommend(),
      ]);
      if (tmRes?.ok) {
        renderThingModels(tmRes);
        renderTenantsAndCross(tmRes.tenants || [], dispRes?.ok ? dispRes : null);
      }
      if (rulesRes?.ok) {
        renderRules(rulesRes);
      }
    } catch (err) {
      showToast(`加载工业互联网通用底座数据失败：${err.serverMessage || err.message}`, 'error');
    }
  }

  async function open(defaultTab = 'models') {
    modal.classList.remove('hidden');
    switchTab(defaultTab);
    await refreshAll();
  }

  function close() {
    modal.classList.add('hidden');
  }

  openBtn?.addEventListener('click', () => {
    $('opsDropdown')?.classList.add('hidden');
    open('models');
  });
  closeBtn?.addEventListener('click', close);
  footerCloseBtn?.addEventListener('click', close);
  modal.addEventListener('click', (ev) => { if (ev.target === modal) close(); });

  tabsBar.addEventListener('click', (ev) => {
    const btn = ev.target.closest('[data-hub-tab]');
    if (!btn) return;
    switchTab(btn.dataset.hubTab);
  });

  $('btnHubPollModbus')?.addEventListener('click', async () => {
    if (busy) return;
    busy = true;
    try {
      const host = ($('inpModbusHost')?.value || '').trim();
      const port = ($('inpModbusPort')?.value || '').trim();
      const res = await api.pollModbusNode({ host, port });
      if (res?.ok) {
        renderModbusBox(res.modbus_node);
        showToast(`Modbus TCP FC=0x03 采集成功 (${res.modbus_node?.rtt_ms} ms)`);
        await onChanged();
      }
    } catch (err) {
      showToast(`Modbus TCP 采集失败：${err.serverMessage || err.message}`, 'error');
    } finally {
      busy = false;
    }
  });

  $('btnHubPublishRule')?.addEventListener('click', async () => {
    if (busy) return;
    const name = ($('inpRuleName')?.value || '').trim();
    const metric = $('selRuleMetric')?.value || 'temp_c';
    const operator = $('selRuleOp')?.value || '>=';
    const threshold = Number($('inpRuleThreshold')?.value);
    const scope_tenant = $('selRuleScope')?.value || 'all_tenants';
    const actions = Array.from(modal.querySelectorAll('input[name="hubRuleAct"]:checked')).map((el) => el.value);
    if (!name) {
      showToast('请输入编排规则名称', 'warn');
      return;
    }
    if (!actions.length) {
      showToast('请至少勾选一项编排动作', 'warn');
      return;
    }
    busy = true;
    try {
      const res = await api.saveIiotRule({ name, metric, operator, threshold, scope_tenant, actions });
      if (res?.ok) {
        renderRules(res);
        const synced = (res.shadow_synced_devices || []).length;
        showToast(`🧩 低代码规则「${name}」已发布${synced ? `并同步下发边缘影子 (${res.shadow_synced_devices.join(',')})` : ''}`, 'ok');
        await onChanged();
      }
    } catch (err) {
      showToast(`发布编排规则失败：${err.serverMessage || err.message}`, 'error');
    } finally {
      busy = false;
    }
  });

  $('btnHubEvalRules')?.addEventListener('click', async () => {
    if (busy) return;
    busy = true;
    try {
      const res = await api.evaluateIiotRules();
      const box = $('iiotRuleEvalBox');
      if (res?.ok && box) {
        const ev = res.evaluation || {};
        const hits = Array.isArray(ev.hits) ? ev.hits : [];
        box.innerHTML = `
          <div class="hub-eval-summary ${hits.length ? 'warn' : 'ok'}">
            已跨租户评估 ${ev.enabled_rules || 0} 条启用规则 × ${ev.evaluated_pairs || 0} 个异构工位点位 → 命中 ${hits.length} 条编排动作
          </div>
          ${hits.length ? `<div class="hub-eval-list">${hits.map((h) => `
            <div class="hub-eval-row">
              <span class="badge-xs warn">${escapeHtml(h.tenant_name)}</span>
              <strong>${escapeHtml(h.device_id)}</strong>
              <code>${escapeHtml(h.metric)}=${escapeHtml(h.actual)}${escapeHtml(h.unit)}</code>
              <span>触发「${escapeHtml(h.rule_name)}」→ ${escapeHtml((h.actions || []).join(' + '))}</span>
            </div>
          `).join('')}</div>` : ''}
        `;
        showToast(`低代码规则跨厂试跑完成：命中 ${hits.length} 条`, hits.length ? 'warn' : 'ok');
      }
    } catch (err) {
      showToast(`规则试跑失败：${err.serverMessage || err.message}`, 'error');
    } finally {
      busy = false;
    }
  });

  $('iiotRuleList')?.addEventListener('click', async (ev) => {
    const tBtn = ev.target.closest('[data-rule-toggle]');
    if (tBtn) {
      const res = await api.toggleIiotRule(tBtn.dataset.ruleToggle, tBtn.dataset.nextEn === '1');
      if (res?.ok) renderRules(res);
      return;
    }
    const dBtn = ev.target.closest('[data-rule-del]');
    if (dBtn) {
      const res = await api.deleteIiotRule(dBtn.dataset.ruleDel);
      if (res?.ok) {
        renderRules(res);
        showToast('已删除自定义编排规则');
      }
    }
  });

  $('btnHubEvalCrossPlant')?.addEventListener('click', async () => {
    try {
      const [tmRes, dispRes] = await Promise.all([api.getIiotThingModels(), api.getDispatchRecommend()]);
      if (dispRes?.ok) {
        renderTenantsAndCross(tmRes?.tenants || [], dispRes);
        showToast(dispRes.cross_plant_reroute ? '已触发跨厂区协同调拨推荐 (A厂→B厂)' : '已刷新跨厂区排产评分');
      }
    } catch (err) {
      showToast(`跨厂排产评估失败：${err.serverMessage || err.message}`, 'error');
    }
  });

  return { open, close, refreshAll };
}
