/**
 * 工业故障一键演练台共享模块（适配 /admin.html MES 调度台与 /dashboard.html SCADA 大屏 + 手机单手遥控）
 * -----------------------------------------------------------------------------------------
 * 1. 仅管理员 RBAC 可见可用（普通用户接口后端 403 严格拦截）；
 * 2. 一键注入 4 类典型工业互联网故障（CoreXY 电流失配 / SHT4x 断线 / 腔体过温急停 / 网关失联 LWT），
 *    实时联动 SCADA 波形跃变、PdM 维保工单、APS 避障与审计日志；
 * 3. 一键排除恢复正常（带 600 秒超时自动恢复兜底），100% 硬件零损伤。
 */

const $ = (id) => document.getElementById(id);

const FALLBACK_PRESETS = [
  {
    fault_type: 'xy_motor_mismatch',
    title: 'CoreXY 双轴相电流失配（M1 过载抖动 · 急停锁机）',
    short_label: 'XY 电流失配',
    badge: '机电 / 闭环',
    pdm_code: 'WO-PDM-XY',
    lock_motors: true,
    device_effect: '实机表现：硬件急停锁定电机与激光 + 蜂鸣器急促警报 + 64珠顶灯环红橙闪烁 + RDK屏红底告警条',
    playbook_hint: '现象：设备急停锁机且 M1 飙红破 650 mA → 排查：核对 M1/M2 PID（18000/10/18000）与同步带张力 → 恢复：排障解锁归绿。',
  },
  {
    fault_type: 'sht4x_disconnect',
    title: 'SHT4x 温湿度传感断线（I2C 无应答 · 急停锁机）',
    short_label: 'SHT4x 断线',
    badge: '感知 / 总线',
    pdm_code: 'WO-PDM-ENV',
    lock_motors: true,
    device_effect: '实机表现：硬件急停锁定电机与激光 + 蜂鸣器急促警报 + 64珠顶灯环琥珀橙闪烁 + RDK屏温湿度翻红',
    playbook_hint: '现象：设备急停锁机且温湿度变为 NA → 排查：检查 PB8/PB9 I2C 上拉与探头接插件 → 恢复：排障解锁回归。',
  },
  {
    fault_type: 'cavity_overtemp',
    title: '腔体严重过温 58.6°C（排烟 + 急停锁机）',
    short_label: '腔体过温急停',
    badge: '热安全 / 联锁',
    pdm_code: 'WO-PDM-ENV',
    lock_motors: true,
    device_effect: '实机表现：硬件急停锁定电机与激光 + 蜂鸣器急促警报 + 64珠灯环高亮全红 + 物理排烟风扇自动启动 + RDK屏红警横幅',
    playbook_hint: '现象：温度冲破 55°C 红线、设备急停锁机且排烟自动开启 → 排查：核查排烟风道与激光散热 → 恢复：降温解锁停风。',
  },
  {
    fault_type: 'edge_link_drop',
    title: '边缘网关失联隔离（MQTT LWT 离线）',
    short_label: '网关失联 LWT',
    badge: '工业网络 / 高可用',
    pdm_code: 'WO-NET-OFFLINE',
    lock_motors: false,
    device_effect: '实机表现：64珠顶灯环紫红呼吸 + RDK屏“云端离线/边缘自治”横幅（仅隔离云端，不锁本地电机、不响蜂鸣器）',
    playbook_hint: '现象：工位标灰离线且云端远控隔离（本地仍自治）→ 排查：核查有线/无线双网链路与 :8443 通道 → 恢复：重连上线。',
  },
];

function escapeHtml(str) {
  return String(str ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;');
}

export function bindFaultDrillModal({
  api,
  getDevices = () => [],
  getCurrentDeviceId = () => '',
  onChanged = async () => {},
  showToast = () => {},
}) {
  const modal = $('faultDrillModal');
  const openBtn = $('btnFaultDrill');
  const closeBtn = $('btnCloseFaultDrill');
  const footerCloseBtn = $('btnCloseFaultDrillFooter');
  const devSel = $('selFaultDrillDevice');
  const statusBanner = $('faultDrillStatusBanner');
  const presetGrid = $('faultDrillPresetGrid');
  const clearBtn = $('btnFaultDrillClear');
  const clearAllBtn = $('btnFaultDrillClearAll');
  const autoCloseChk = $('chkFaultDrillAutoClose');

  if (!modal || !openBtn || !presetGrid) {
    return { syncActiveDrills: () => {}, open: () => {} };
  }

  let presets = [...FALLBACK_PRESETS];
  let activeDrills = {};
  let busy = false;

  // 桌面投屏端默认点击注入后自动收起弹窗以露出大屏波形；手机端默认保持展开方便队长单手一键恢复
  if (autoCloseChk) {
    autoCloseChk.checked = window.innerWidth > 768;
  }

  function updateTriggerButton(drillsMap) {
    activeDrills = (drillsMap && typeof drillsMap === 'object') ? drillsMap : {};
    const keys = Object.keys(activeDrills);
    const hasActive = keys.length > 0;
    openBtn.classList.toggle('active', hasActive);
    if (hasActive) {
      const first = activeDrills[keys[0]];
      const label = keys.length === 1 ? (first?.short_label || '故障中') : `${keys.length} 台演练中`;
      openBtn.textContent = `⚡ ${label}·恢复`;
      openBtn.title = `当前有 ${keys.length} 个工位处于故障演练态，点击立即查看或一键恢复`;
    } else {
      openBtn.textContent = '⚡ 故障演练';
      openBtn.title = '一键触发/恢复工业互联网突发故障演练（硬件零损伤，支持电脑与手机同步遥控）';
    }
  }

  function renderDeviceOptions() {
    if (!devSel) return;
    const devs = getDevices() || [];
    const curDid = getCurrentDeviceId() || '';
    const prevVal = devSel.value;
    if (!devs.length) {
      const fallback = curDid || 'mt-laser-ubuntu';
      devSel.innerHTML = `<option value="${escapeHtml(fallback)}">${escapeHtml(fallback)}</option>`;
      return;
    }
    devSel.innerHTML = devs.map((d) => {
      const did = d.device_id;
      const isDrilled = Boolean(activeDrills[did]);
      const tag = d.simulated ? '演示' : '实机';
      const statusTxt = isDrilled
        ? `⚡演练:${activeDrills[did].short_label}`
        : (d.fleet_label || (d.online ? '正常' : '离线'));
      return `<option value="${escapeHtml(did)}">[${tag}] ${escapeHtml(did)} (${escapeHtml(statusTxt)})</option>`;
    }).join('');
    if (prevVal && devs.some((d) => d.device_id === prevVal)) {
      devSel.value = prevVal;
    } else if (curDid && devs.some((d) => d.device_id === curDid)) {
      devSel.value = curDid;
    } else {
      devSel.value = devs[0].device_id;
    }
  }

  function renderStatusAndPresets() {
    const targetDid = (devSel?.value || getCurrentDeviceId() || '').trim();
    const curDrill = activeDrills[targetDid] || null;
    const allKeys = Object.keys(activeDrills);

    if (statusBanner) {
      if (curDrill) {
        const rem = Number(curDrill.remaining_s ?? 0);
        const remTxt = rem > 0 ? ` · ${Math.floor(rem / 60)}分${String(rem % 60).padStart(2, '0')}秒后自动兜底恢复` : '';
        statusBanner.className = 'fault-drill-status active';
        statusBanner.innerHTML = `
          <div class="fault-drill-status-title">
            <span>🚨 演练故障已激活：${escapeHtml(curDrill.title)}</span>
            <span class="badge-xs err">${escapeHtml(curDrill.pdm_code || 'PDM')}</span>
          </div>
          <div class="fault-drill-status-meta">目标工位：<code>${escapeHtml(targetDid)}</code> · 触发人：${escapeHtml(curDrill.triggered_by || 'admin')}${escapeHtml(remTxt)}</div>
          <div class="fault-drill-status-hint">${escapeHtml(curDrill.playbook_hint || '请 3 位实操官按「现象—排查—定位—修复—验证」五步法处置，完成后点击下方绿色按钮恢复。')}</div>
        `;
      } else if (allKeys.length > 0) {
        const summary = allKeys.map((k) => `${k} (${activeDrills[k].short_label})`).join('、');
        statusBanner.className = 'fault-drill-status warn';
        statusBanner.innerHTML = `
          <div class="fault-drill-status-title"><span>⚠️ 其他工位存在演练故障：${escapeHtml(summary)}</span></div>
          <div class="fault-drill-status-meta">当前选中工位 <code>${escapeHtml(targetDid || '--')}</code> 正常；可切换下拉框或直接点击下方“恢复全部工位”。</div>
        `;
      } else {
        statusBanner.className = 'fault-drill-status idle';
        statusBanner.innerHTML = `
          <div class="fault-drill-status-title"><span>✅ 当前产线无演练故障 · 全工位处于正常实时采集态</span></div>
          <div class="fault-drill-status-meta">安全联锁：除网关失联外，触发后同步下发硬件急停（ESTOP）锁定电机与激光，并联动 64 珠灯环、排烟风扇与 RDK 触屏告警横幅；600 秒自动恢复兜底。</div>
        `;
      }
    }

    if (clearBtn) {
      clearBtn.disabled = busy || (!curDrill && allKeys.length === 0);
      clearBtn.textContent = curDrill
        ? `✅ 一键排除故障并恢复 [${targetDid}] 正常`
        : (allKeys.length ? `✅ 一键恢复全部 ${allKeys.length} 个演练工位` : '✅ 当前无需恢复（产线正常）');
    }
    if (clearAllBtn) {
      clearAllBtn.classList.toggle('hidden', allKeys.length <= 1);
      clearAllBtn.disabled = busy;
    }

    presetGrid.innerHTML = presets.map((p) => {
      const isThis = Boolean(curDrill && curDrill.fault_type === p.fault_type);
      return `
        <button type="button" class="fault-preset-card ${isThis ? 'active' : ''}" data-fault-type="${escapeHtml(p.fault_type)}" ${busy ? 'disabled' : ''}>
          <div class="fault-preset-top">
            <span class="fault-preset-badge">${escapeHtml(p.badge || '工业演练')}</span>
            <span class="fault-preset-code">${escapeHtml(p.pdm_code || '')}</span>
          </div>
          <div class="fault-preset-title">${escapeHtml(p.title)}</div>
          <div class="fault-preset-effect">${escapeHtml(p.device_effect || '')}</div>
          <div class="fault-preset-hint">${escapeHtml(p.playbook_hint || '')}</div>
          <div class="fault-preset-cta">${isThis ? '● 当前演练生效中（点击可重触发）' : '⚡ 一键触发此故障'}</div>
        </button>
      `;
    }).join('');
  }

  async function refreshFromServer() {
    try {
      const res = await api.getFaultDrills();
      if (res?.ok) {
        if (Array.isArray(res.presets) && res.presets.length) {
          presets = res.presets;
        }
        updateTriggerButton(res.active_drills || {});
      }
    } catch {}
    renderDeviceOptions();
    renderStatusAndPresets();
  }

  async function open() {
    modal.classList.remove('hidden');
    renderDeviceOptions();
    renderStatusAndPresets();
    await refreshFromServer();
  }

  function close() {
    modal.classList.add('hidden');
  }

  async function trigger(faultType) {
    if (busy) return;
    const targetDid = (devSel?.value || getCurrentDeviceId() || '').trim();
    busy = true;
    renderStatusAndPresets();
    try {
      const res = await api.triggerFaultDrill({ deviceId: targetDid, faultType, ttlS: 600 });
      if (res?.ok) {
        updateTriggerButton(res.active_drills || {});
        if (faultType === 'clear' || faultType === 'clear_all') {
          const syncNote = res.device_synced ? '（实机已解除急停锁并恢复灯环/风扇/触屏）' : '';
          showToast(`已一键恢复 ${faultType === 'clear_all' ? '全部工位' : targetDid} 至健康运行态${syncNote}`);
        } else {
          const lbl = res.drill?.short_label || faultType;
          const wo = res.drill?.pdm_code || 'PdM';
          const effects = Array.isArray(res.device_effects) && res.device_effects.length
            ? ` · 实机：${res.device_effects.join(' + ')}`
            : '';
          showToast(`⚡ 已注入故障 [${lbl}] -> ${targetDid}（${wo}${effects}）`, 'error');
          if (autoCloseChk?.checked) {
            close();
          }
        }
        renderDeviceOptions();
        renderStatusAndPresets();
        await onChanged();
      }
    } catch (err) {
      showToast(`故障演练操作失败：${err.serverMessage || err.message}`, 'error');
    } finally {
      busy = false;
      renderStatusAndPresets();
    }
  }

  openBtn.addEventListener('click', open);
  closeBtn?.addEventListener('click', close);
  footerCloseBtn?.addEventListener('click', close);
  modal.addEventListener('click', (ev) => { if (ev.target === modal) close(); });
  devSel?.addEventListener('change', () => renderStatusAndPresets());

  presetGrid.addEventListener('click', (ev) => {
    const card = ev.target.closest('[data-fault-type]');
    if (!card) return;
    trigger(card.dataset.faultType);
  });

  clearBtn?.addEventListener('click', () => {
    const targetDid = (devSel?.value || getCurrentDeviceId() || '').trim();
    const action = activeDrills[targetDid] ? 'clear' : 'clear_all';
    trigger(action);
  });

  clearAllBtn?.addEventListener('click', () => trigger('clear_all'));

  return {
    open,
    close,
    syncActiveDrills(drillsMap) {
      updateTriggerButton(drillsMap);
      if (!modal.classList.contains('hidden')) {
        renderDeviceOptions();
        renderStatusAndPresets();
      }
    },
  };
}
