/**
 * 工业互联网产品数字质量护照独立只读页面脚本（免登录脱敏展示）。
 */
import { renderCode128Svg } from './barcode_c128.js?v=20261223a';
import { renderQrSvg } from './qr_svg.js?v=20261220e';

const $ = (id) => document.getElementById(id);

function escapeHtml(s) {
  return String(s ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function fmtTs(ts) {
  if (!ts) return '尚未归档';
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return '--';
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function resolveSnFromLocation() {
  const path = window.location.pathname || '';
  const m = path.match(/^\/p\/([^/?#]+)/i);
  if (m && m[1]) return decodeURIComponent(m[1]).trim();
  const qs = new URLSearchParams(window.location.search);
  return (qs.get('sn') || qs.get('id') || '').trim();
}

const STATUS_CN = {
  pending: '待排产审核',
  approved: '已排产待加工',
  printing: '产线加工中',
  completed: '已完工归档',
  rejected: '已驳回',
  cancelled: '已取消',
};

let _pollTimer = null;

function renderPassport(data) {
  const pass = data.passport || {};
  const qc = pass.qc_snapshot || {};
  $('passErrorCard').classList.add('hidden');
  $('passBody').classList.remove('hidden');

  const stamp = $('passStamp');
  stamp.textContent = qc.verdict_label || STATUS_CN[pass.status] || pass.status;
  stamp.className = 'stamp';
  if (qc.verdict === 'PASS') {
    // 默认绿色合格印章
  } else if (qc.verdict === 'ATTENTION') {
    stamp.classList.add('warn');
  } else if (qc.verdict === 'VOID') {
    stamp.classList.add('err');
  } else {
    stamp.classList.add('progress');
  }

  $('passProductHandle').textContent = pass.product_handle || '--';
  $('passProductTitle').textContent = pass.title || '工业激光标刻工件';
  $('passSummaryText').textContent = pass.summary_text || '工业物联网柔性微制造工单存证';
  $('passBatchNo').textContent = pass.batch_no || '--';
  $('passDeviceHandle').textContent = pass.device_handle || '--';
  $('passOrderStatus').textContent = `${pass.order_id || '--'} · ${STATUS_CN[pass.status] || pass.status || '--'}`;
  const matStr = String(pass.material || '--').trim();
  const thVal = Number(pass.thickness_mm || 0);
  $('passMaterial').textContent = (matStr.toLowerCase().includes('mm') || thVal <= 0)
    ? matStr
    : `${matStr} (${thVal.toFixed(1)} mm)`;
  $('passDuration').textContent = qc.duration_s > 0 ? `${Number(qc.duration_s).toFixed(1)} s` : (pass.status === 'printing' ? '实时计时中…' : '--');
  $('passEnergy').textContent = qc.est_energy_wh > 0 ? `${Number(qc.est_energy_wh).toFixed(3)} Wh` : '--';
  $('passDispatch').textContent = pass.dispatch_mode === 'auto'
    ? (pass.dispatch_note || 'APS-Lite 智能寻优排产')
    : '指定工位排产';
  $('passFinishedAt').textContent = fmtTs(pass.finished_at || (pass.status === 'completed' ? pass.updated_at : null));
  $('passSampleMeta').textContent = `实测时序采样 ${Number(qc.sample_count || 0)} 点`;

  // 本地零依赖生成当前护照页二维码与极速 Code 128 条形码（双模共存）
  const snKey = String(pass.product_sn || pass.order_id || '').trim();
  const qrUrl = `${window.location.origin}/p/${encodeURIComponent(snKey)}`;
  try {
    $('passQrBox').innerHTML = renderQrSvg(qrUrl, { margin: 2, fg: '#000000', bg: '#FFFFFF', title: '产品数字质量护照二维码' });
  } catch {
    $('passQrBox').innerHTML = '';
  }
  const bcBox = $('passBarcodeBox');
  if (bcBox) {
    try {
      bcBox.innerHTML = snKey
        ? renderCode128Svg(snKey, { barHeight: 42, quietModules: 8, showText: true, label: `CODE128 · ${snKey}` })
        : '';
    } catch {
      bcBox.innerHTML = '';
    }
  }

  const traceEl = $('passSupplyTrace');
  if (traceEl) {
    const traces = Array.isArray(pass.supply_chain_trace) ? pass.supply_chain_trace : [];
    traceEl.innerHTML = traces.length
      ? traces.map((t) => `
        <div class="trace-step ${escapeHtml(t.status || 'done')}">
          <div class="trace-head">${escapeHtml(t.step)}</div>
          <div class="trace-org">${escapeHtml(t.org)}</div>
          <div class="trace-detail">${escapeHtml(t.detail)}</div>
        </div>
      `).join('')
      : '<div class="empty-msg">等待供应链追溯节点归档…</div>';
  }

  const checks = Array.isArray(qc.checks) ? qc.checks : [];
  $('passChecksList').innerHTML = checks.length
    ? checks.map((c) => `
      <div class="check-row">
        <div>
          <div class="check-name">${escapeHtml(c.name)}</div>
          <div class="check-val">实测：${escapeHtml(c.value)} ｜ 标准：${escapeHtml(c.limit)}</div>
        </div>
        <span class="${c.ok ? 'tag-ok' : 'tag-warn'}">${c.ok ? '✔ 合格' : '⚠ 需关注'}</span>
      </div>
    `).join('')
    : '<div class="empty-msg">等待加工工况采样数据…</div>';

  if (pass.preview_data_url && pass.preview_data_url.startsWith('data:image/')) {
    $('passPreviewImg').src = pass.preview_data_url;
    $('passPreviewImg').classList.remove('hidden');
    $('passNoPreview').classList.add('hidden');
  } else {
    $('passPreviewImg').classList.add('hidden');
    $('passNoPreview').classList.remove('hidden');
  }

  const videoEl = $('passVideo');
  if (pass.has_timelapse && pass.timelapse_url) {
    if (videoEl.getAttribute('data-loaded-src') !== pass.timelapse_url) {
      videoEl.src = pass.timelapse_url;
      videoEl.setAttribute('data-loaded-src', pass.timelapse_url);
    }
    videoEl.classList.remove('hidden');
    $('passNoVideo').classList.add('hidden');
  } else {
    videoEl.classList.add('hidden');
    $('passNoVideo').classList.remove('hidden');
    $('passNoVideo').textContent = pass.status === 'printing'
      ? '正在录制单件加工延时视频，完工归位后自动合成展示…'
      : '本工单未启用延时视频或尚在合成中';
  }

  // 若工单仍在进行中，自动每 4 秒刷新直至完工归档
  if (_pollTimer) {
    clearTimeout(_pollTimer);
    _pollTimer = null;
  }
  if (pass.status === 'pending' || pass.status === 'approved' || pass.status === 'printing') {
    _pollTimer = setTimeout(() => loadPassport(), 4000);
  }
}

async function loadPassport() {
  const sn = resolveSnFromLocation();
  if (!sn) {
    $('passStamp').textContent = '无效标识';
    $('passStamp').className = 'stamp err';
    $('passErrorCard').classList.remove('hidden');
    $('passErrorText').textContent = '链接缺少有效的工业产品序列号（例如 /p/261220A3F9）';
    return;
  }
  try {
    const resp = await fetch(`/api/v1/public/passport/${encodeURIComponent(sn)}`, { cache: 'no-store' });
    const data = await resp.json();
    if (!resp.ok || !data.ok) {
      $('passStamp').textContent = '未找到标识';
      $('passStamp').className = 'stamp err';
      $('passBody').classList.add('hidden');
      $('passErrorCard').classList.remove('hidden');
      $('passErrorText').textContent = data.error || '未找到对应的工业产品数字质量护照记录';
      return;
    }
    renderPassport(data);
  } catch (err) {
    $('passStamp').textContent = '网络异常';
    $('passStamp').className = 'stamp warn';
    $('passErrorCard').classList.remove('hidden');
    $('passErrorText').textContent = `加载数字质量护照失败：${err.message || err}`;
  }
}

loadPassport();
