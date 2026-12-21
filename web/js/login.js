/**
 * MT Laser printer 统一登录入口脚本
 */
import { DeviceAPI } from './api.js?v=20261221c';

const cfg = window.APP_CONFIG;
const api = new DeviceAPI(cfg);
const $ = (id) => document.getElementById(id);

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

async function checkExistingSession() {
  try {
    const me = await api.getMe();
    if (me?.ok && me?.user) {
      const nxt = getSafeNextPath();
      window.location.replace(nxt || (me.user.role === 'admin' ? '/admin.html' : '/user.html'));
      return true;
    }
  } catch {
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
      showError(err?.serverMessage || err?.message || '无法连接到认证服务器');
    } finally {
      btn.disabled = false;
      btn.textContent = '安全登录';
    }
  });
}

(async function init() {
  bindEvents();
  checkServiceHealth();
  await checkExistingSession();
})();
