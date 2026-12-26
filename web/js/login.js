/**
 * MT Laser printer 统一登录入口脚本
 */
import { DeviceAPI } from './api.js?v=20261224g';

const cfg = window.APP_CONFIG;
const api = new DeviceAPI(cfg);
const $ = (id) => document.getElementById(id);
const KICKED_NOTICE_KEY = 'mt_session_kicked_notice';
const DEFAULT_KICKED_MSG = '检测到您的账号存在不同设备或异常 IP 同时在线风险，系统已强制将该账号踢下线，请联系管理员！';

function getSafeNextPath() {
  const raw = new URLSearchParams(window.location.search).get('next') || '';
  // 严格仅允许站内相对路径（禁止 // 或外站 URL 防开放重定向）
  if (raw.startsWith('/') && !raw.startsWith('//') && !raw.includes('://')) {
    return raw;
  }
  return '';
}

function showError(msg) {
  const el = $('loginError');
  if (!msg) {
    el.textContent = '';
    el.classList.add('hidden');
    return;
  }
  el.textContent = msg;
  el.classList.remove('hidden');
}

function consumeKickedNotice() {
  let stored = '';
  try {
    stored = sessionStorage.getItem(KICKED_NOTICE_KEY) || '';
    if (stored) sessionStorage.removeItem(KICKED_NOTICE_KEY);
  } catch {}
  const params = new URLSearchParams(window.location.search);
  const hasKickedParam = params.get('kicked') === '1';
  if (stored || hasKickedParam) {
    showError(`⚠️ ${stored || DEFAULT_KICKED_MSG}`);
  }
  if (hasKickedParam) {
    params.delete('kicked');
    const q = params.toString();
    const cleanUrl = `${window.location.pathname}${q ? `?${q}` : ''}`;
    try { window.history.replaceState(null, '', cleanUrl); } catch {}
  }
}

async function checkExistingSession() {
  try {
    const me = await api.getMe();
    if (me?.ok && me?.user) {
      const nxt = getSafeNextPath();
      window.location.replace(nxt || (me.user.role === 'admin' ? '/admin.html' : '/user.html'));
      return true;
    }
  } catch (err) {
    if (err?.code === 'CONCURRENT_IP_KICK') {
      showError(`⚠️ ${err.serverMessage || DEFAULT_KICKED_MSG}`);
    }
    // 未登录保持在登录页
  }
  return false;
}

async function checkServiceHealth() {
  const lbl = $('loginServiceStatus');
  try {
    const resp = await fetch('/api/v1/health', { credentials: 'same-origin' });
    if (resp.ok) {
      lbl.textContent = '● 云端服务在线 · HTTPS 安全会话';
      lbl.className = 'text-green';
      return;
    }
  } catch {}
  lbl.textContent = '● 离线静态预览模式（请启动云端后端服务）';
  lbl.className = 'text-amber';
}

function bindEvents() {
  const pwd = $('inpPassword');
  const eye = $('btnTogglePwd');
  eye.addEventListener('click', () => {
    const show = pwd.type === 'password';
    pwd.type = show ? 'text' : 'password';
    eye.textContent = show ? '隐藏' : '显示';
  });

  $('loginForm').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    showError('');
    const username = $('inpUsername').value.trim();
    const password = $('inpPassword').value;
    if (!username || !password) {
      showError('请输入完整的账号和密码');
      return;
    }
    const btn = $('btnLoginSubmit');
    btn.disabled = true;
    btn.textContent = '正在验证身份…';
    try {
      const res = await api.login(username, password);
      if (res?.ok) {
        const nxt = getSafeNextPath();
        const fallback = res.redirect || (res.user?.role === 'admin' ? '/admin.html' : '/user.html');
        window.location.replace(nxt || fallback);
        return;
      }
      showError(res?.error || '登录失败，请重试');
    } catch (err) {
      const msg = err?.serverMessage || err?.message || '无法连接到认证服务器';
      showError(err?.code === 'CONCURRENT_IP_KICK' ? `⚠️ ${msg}` : msg);
    } finally {
      btn.disabled = false;
      btn.textContent = '安全登录';
    }
  });
}

(async function init() {
  bindEvents();
  consumeKickedNotice();
  checkServiceHealth();
  await checkExistingSession();
})();
