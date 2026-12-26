/**
 * MT Laser printer 远程网页双协议客户端（RDK X5 局域网 API v1 + 通用 REST/WS + 离线高保真仿真）
 * ---------------------------------------------------------------------------
 * 统一将 RDK 实机返回的 `{ device, calibration, queue }` 或通用 Web 格式规整为一致的内部状态结构：
 * - 物理空台板基准固定为 Z = -56.0 mm（与 STM32 / RDK / PC 端严格一致）
 * - 支持 6 位 PIN 配对并自动持久化 Bearer Token 到 localStorage
 * - 支持 `/api/v1/control/jog`、`/api/v1/calibration/height`、`/api/v1/calibration/region`、`/api/v1/jobs`
 * - 无后端或离线时自动平滑降级为高保真本地仿真状态机
 */

const STORAGE_KEY = 'mt_laser_web_console_cfg_v2';
const KICKED_NOTICE_KEY = 'mt_session_kicked_notice';
const DEFAULT_KICKED_MSG = '检测到您的账号存在不同设备或异常 IP 同时在线风险，系统已强制将该账号踢下线，请联系管理员！';

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

export function calcNmeaXor(body) {
  let cs = 0;
  for (let i = 0; i < body.length; i++) cs ^= body.charCodeAt(i) & 0xff;
  return cs.toString(16).toUpperCase().padStart(2, '0');
}

export function buildCommandFrame(cmdText) {
  const clean = String(cmdText || '').trim().toUpperCase();
  const body = clean.startsWith('CMD,') ? clean : `CMD,${clean}`;
  return `$${body}*${calcNmeaXor(body)}`;
}

function parseOptNumber(v) {
  if (v === null || v === undefined) return null;
  const s = String(v).trim().toUpperCase();
  if (!s || s === 'NA' || s === 'NAN' || s === 'NONE' || s === '--') return null;
  const n = Number(s);
  return Number.isFinite(n) ? n : null;
}

/** 将 RDK X5 `/api/v1/device/status` 或通用后端返回结构规整为统一快照 */
function normalizeStatusPayload(raw, machineCfg) {
  if (!raw || typeof raw !== 'object') return null;

  // RDK X5 原生格式：{ device: { connection, telemetry }, calibration: { height, region }, queue: { streamer, queued, history } }
  if (raw.device && typeof raw.device === 'object') {
    const dev = raw.device || {};
    const tel = dev.telemetry || {};
    const cal = raw.calibration || {};
    const h = cal.height || {};
    const reg = cal.region || {};
    const jq = raw.queue || {};
    const strm = jq.streamer || {};
    const rulesState = (raw.rules_state && typeof raw.rules_state === 'object') ? raw.rules_state : {};
    const rulesConfig = (raw.rules_config && typeof raw.rules_config === 'object') ? raw.rules_config : {};

    const laserRaw = Number(tel.LASER ?? 0) || 0;
    // STM32 遥测 LASER 始终为千分比 0..1000，统一除以 10 显示真实百分比（如 90‰ -> 9.0%，不再误显 90%）
    const laserPct = Number(Math.max(0, Math.min(100, laserRaw / 10)).toFixed(1));
    const zMm = Number(tel.ZM ?? tel.Z ?? -53.0);
    const state = String(tel.STATE ?? tel.ST ?? 'IDLE').toUpperCase();
    const strmStatus = String(strm.status || 'idle');
    const jobActive = ['preparing', 'prefilling', 'running', 'pausing', 'paused', 'cooldown'].includes(strmStatus);

    return {
      backendKind: 'rdk',
      source: String(raw.source || 'rdk'),
      protocol: String(raw.protocol || ''),
      role: String(raw.role || ''),
      pendingOrders: Number(raw.pending_orders ?? 0),
      unackedEvents: Number(raw.unacked_events ?? 0),
      bridgeOnline: Boolean(raw.bridge_online),
      cameraConfigured: Boolean(raw.camera_configured),
      connection: String(dev.connection || 'ready'),
      deviceId: String(raw.device_id || dev.device_id || machineCfg.deviceId),
      deviceName: String(raw.device_name || raw.device_id || dev.device_id || machineCfg.deviceId),
      simulated: Boolean(raw.simulated),
      fleetStatus: String(raw.fleet_status || (String(dev.connection || 'ready') === 'offline' ? 'offline' : 'normal')),
      fleetLabel: String(raw.fleet_label || ''),
      orderable: raw.orderable === undefined ? true : Boolean(raw.orderable),
      orderBlockReason: String(raw.order_block_reason || ''),
      faultSummary: String(raw.fault_summary || ''),
      healthScore: Number(raw.health_score ?? rulesState.health_score ?? 100),
      rulesState,
      rulesConfig,
      motion: {
        x: Number(tel.X ?? 0),
        y: Number(tel.Y ?? 0),
        zMm: Number.isFinite(zMm) ? zMm : -53.0,
        speed: Number(tel.SPD ?? 0),
        state,
        xHomed: String(tel.XH ?? '0') === '1',
        yHomed: String(tel.YH ?? '0') === '1',
        zHomed: String(tel.ZH ?? '0') === '1',
        originValid: String(tel.ORG ?? '') === '1' || (String(tel.XH ?? '0') === '1' && String(tel.YH ?? '0') === '1' && String(tel.ZH ?? '0') === '1'),
        limitX: String(tel.XL ?? tel.LX ?? '0') === '1',
        limitY: String(tel.YL ?? tel.LY ?? '0') === '1',
        m1Ma: parseOptNumber(tel.M1C),
        m2Ma: parseOptNumber(tel.M2C),
        zMa: parseOptNumber(tel.ZC),
        rawFrame: String(tel.RAW || `$CXY,X=${tel.X ?? 0},Y=${tel.Y ?? 0},ZM=${zMm.toFixed(1)},ST=${state}*00`),
      },
      settings: {
        laserPower: laserPct,
        laserWeakLight: String(tel.AIM ?? '0') === '1',
        tempC: parseOptNumber(tel.TEMP),
        rhPct: parseOptNumber(tel.RH ?? rulesState.rh_pct),
        fanOn: String(tel.FAN ?? '0') === '1',
      },
      calibration: {
        height: {
          mode: h.mode || 'manual_thickness',
          z_bed_mm: -56.0,
          focal_offset_mm: Number(h.focal_offset_mm ?? 0.0),
          z_focus_mm: h.z_focus_mm !== undefined && h.z_focus_mm !== null ? Number(h.z_focus_mm) : null,
        },
        region: {
          enabled: Boolean(reg.enabled && Array.isArray(reg.polygon) && reg.polygon.length >= 3),
          polygon: Array.isArray(reg.polygon) ? reg.polygon : null,
        },
      },
      job: {
        active: jobActive,
        jobId: jq.active?.job_id || strm.job_id || 'active',
        state: strmStatus === 'paused' || strmStatus === 'pausing' ? 'PAUSED' : (jobActive ? 'RUNNING' : 'IDLE'),
        filename: strm.job_name || '',
        message: strm.message || strmStatus,
        progress: Math.round(Number(strm.progress_pct ?? 0)),
        elapsedSec: Number(strm.elapsed_s ?? 0),
        remainingSec: Number(strm.remaining_s ?? 0),
      },
      queue: {
        queued: Array.isArray(jq.queued) ? jq.queued : [],
        history: Array.isArray(jq.history) ? jq.history : [],
      },
      raw,
    };
  }

  // 通用 Web 格式兼容
  const m = raw.motion || {};
  const s = raw.settings || {};
  const j = raw.job || {};
  return {
    backendKind: 'generic',
    connection: 'ready',
    deviceId: raw.deviceId || machineCfg.deviceId,
    motion: {
      x: Number(m.x ?? 140),
      y: Number(m.y ?? 90),
      zMm: Number(m.zMm ?? -53.0),
      speed: Number(m.speed ?? 0),
      state: String(m.state || 'IDLE').toUpperCase(),
      xHomed: Boolean(m.xHomed ?? true),
      yHomed: Boolean(m.yHomed ?? true),
      zHomed: Boolean(m.zHomed ?? true),
      originValid: Boolean(m.originValid ?? true),
      limitX: Boolean(m.limitX),
      limitY: Boolean(m.limitY),
      rawFrame: m.rawFrame || '',
    },
    settings: {
      laserPower: Number(s.laserPower ?? 0),
      laserWeakLight: Boolean(s.laserWeakLight),
      tempC: Number(s.tempC ?? s.laserTemp ?? 23.4),
      rhPct: parseOptNumber(s.rhPct ?? 48.5),
      fanOn: Boolean(s.fanOn),
    },
    healthScore: Number(raw.healthScore ?? 100),
    rulesState: raw.rulesState || {},
    rulesConfig: raw.rulesConfig || {},
    unackedEvents: Number(raw.unackedEvents ?? 0),
    calibration: raw.calibration || {
      height: { mode: 'manual_thickness', z_bed_mm: -56.0, focal_offset_mm: 0.0, z_focus_mm: -53.0 },
      region: { enabled: true, polygon: [[15, 15], [245, 15], [245, 165], [15, 165]] },
    },
    job: {
      active: Boolean(j.active),
      jobId: j.jobId || 'active',
      state: j.state || 'IDLE',
      filename: j.filename || '',
      message: j.message || (j.active ? '加工中' : '等待队列任务'),
      progress: Number(j.progress ?? 0),
      elapsedSec: Number(j.elapsedSec ?? 0),
      remainingSec: Number(j.remainingSec ?? 0),
    },
    queue: raw.queue || { queued: [], history: [] },
    raw,
  };
}

/** 内置高保真离线仿真状态机 */
function createMockBackend(machineCfg) {
  const state = {
    deviceId: machineCfg.deviceId,
    motion: {
      x: 140.0, y: 90.0, zMm: -53.0, speed: 0,
      state: 'IDLE', xHomed: true, yHomed: true, zHomed: true,
      originValid: true, limitX: false, limitY: false, rawFrame: '',
    },
    settings: {
      laserPower: 0, laserWeakLight: false, tempC: 23.4, fanOn: false,
    },
    calibration: {
      height: { mode: 'manual_thickness', z_bed_mm: -56.0, focal_offset_mm: 0.0, z_focus_mm: -53.0 },
      region: { enabled: true, polygon: [[15, 15], [245, 15], [245, 165], [15, 165]] },
    },
    job: { active: false, jobId: '', state: 'IDLE', filename: '', message: '等待队列任务', progress: 0, elapsedSec: 0, remainingSec: 0, mode: 'NONE' },
    queued: [
      { job_id: 'q1', name: '木质杯垫_45度256级.mtjob', status: 'queued', total_raster_rows: 320, total_segments: 128 },
    ],
    history: [
      { job_id: 'h1', name: '40W测试网格.mtjob', status: 'completed', total_raster_rows: 210, total_segments: 96 },
      { job_id: 'h2', name: '精密资产铭牌_矢量标刻.mtjob', status: 'completed', total_raster_rows: 440, total_segments: 312 },
    ],
    motors: [
      { id: 'M1', role: 'CoreXY A', uart: 'USART1', online: true, microsteps: 16, mode: 'FOC 闭环' },
      { id: 'M2', role: 'CoreXY B', uart: 'USART3', online: true, microsteps: 16, mode: 'FOC 闭环' },
      { id: 'M3', role: 'Z 轴丝杆', uart: 'USART6', online: true, microsteps: 16, mode: 'FOC 闭环' },
    ],
  };

  let activeGoto = null;
  let activeJobTimer = null;
  let activeDemo = null;
  let lastTs = Date.now();

  function step() {
    const now = Date.now();
    const dt = clamp((now - lastTs) / 1000, 0.01, 0.25);
    lastTs = now;
    const m = state.motion;

    // 温度缓慢拟真
    const targetTemp = state.settings.laserPower > 5 ? 25.0 + state.settings.laserPower * 0.14 : 23.4;
    state.settings.tempC = Number((state.settings.tempC + (targetTemp - state.settings.tempC) * dt * 0.4).toFixed(1));

    if (activeGoto) {
      const dx = activeGoto.tx - m.x;
      const dy = activeGoto.ty - m.y;
      const dist = Math.hypot(dx, dy);
      const v = (activeGoto.rpm * machineCfg.beltMmPerRev) / 60;
      const stepMm = v * dt;
      if (dist <= stepMm || dist < 0.1) {
        m.x = activeGoto.tx; m.y = activeGoto.ty;
        const cb = activeGoto.onDone;
        activeGoto = null;
        m.state = 'IDLE';
        m.speed = 0;
        if (cb) cb();
      } else {
        m.x = Number((m.x + (dx / dist) * stepMm).toFixed(1));
        m.y = Number((m.y + (dy / dist) * stepMm).toFixed(1));
        m.speed = Number(v.toFixed(1));
        m.state = activeGoto.stateName || 'GOTO';
      }
    } else if (activeDemo) {
      activeDemo.t += dt;
      const th = (activeDemo.t / 4.5) * Math.PI * 2;
      m.x = Number(clamp(140 + 42 * Math.cos(th), 10, machineCfg.maxX - 10).toFixed(1));
      m.y = Number(clamp(90 + 34 * Math.sin(th * (activeDemo.shapeId === 5 ? 2 : 1)), 10, machineCfg.maxY - 10).toFixed(1));
      m.state = 'DEMO';
      m.speed = 38.0;
      state.settings.laserPower = 25;
      state.job.elapsedSec = Math.floor((now - activeDemo.startTs) / 1000);
      state.job.progress = Math.round(((activeDemo.t % 12) / 12) * 100);
    } else if (activeJobTimer && state.job.state === 'RUNNING') {
      activeJobTimer.t += dt;
      const ratio = clamp(activeJobTimer.t / activeJobTimer.totalSec, 0, 1);
      m.x = Number(clamp(140 + 55 * Math.cos(activeJobTimer.t * 1.5), 20, 240).toFixed(1));
      m.y = Number(clamp(90 + 38 * Math.sin(activeJobTimer.t * 1.1), 20, 160).toFixed(1));
      m.state = 'RUN';
      m.speed = 40.0;
      state.settings.laserPower = 42;
      state.job.elapsedSec = Math.floor(activeJobTimer.t);
      state.job.remainingSec = Math.max(0, Math.ceil(activeJobTimer.totalSec - activeJobTimer.t));
      state.job.progress = Math.round(ratio * 100);
      state.job.message = `正在雕刻 ${state.job.progress}%`;
      if (ratio >= 1) {
        state.history.unshift({
          job_id: state.job.jobId || `h_${Date.now()}`,
          name: state.job.filename,
          status: 'completed',
          total_raster_rows: 280,
          total_segments: 120,
        });
        activeJobTimer = null;
        state.job = { active: false, jobId: '', state: 'IDLE', filename: '', message: '等待队列任务', progress: 0, elapsedSec: 0, remainingSec: 0, mode: 'NONE' };
        state.settings.laserPower = 0;
        m.state = 'IDLE';
        m.speed = 0;
      }
    } else if (m.state !== 'ESTOP') {
      m.speed = 0;
      if (!state.settings.laserWeakLight) state.settings.laserPower = 0;
    }

    m.limitX = m.x <= 0.05;
    m.limitY = m.y <= 0.05;
    const body = `CXY,X=${m.x.toFixed(1)},Y=${m.y.toFixed(1)},ZM=${m.zMm.toFixed(1)},ST=${m.state},FAN=${state.settings.fanOn ? 1 : 0},AIM=${state.settings.laserWeakLight ? 1 : 0}`;
    m.rawFrame = `$${body}*${calcNmeaXor(body)}`;
  }

  function startJobById(jobId) {
    const idx = state.queued.findIndex((j) => j.job_id === jobId);
    const item = idx >= 0 ? state.queued.splice(idx, 1)[0] : state.history.find((j) => j.job_id === jobId);
    if (!item) return { ok: false, message: '未找到指定任务' };
    activeDemo = null;
    activeGoto = null;
    activeJobTimer = { t: 0, totalSec: 28 };
    state.job = {
      active: true,
      jobId: item.job_id,
      state: 'RUNNING',
      filename: item.name,
      message: '正在预热与推流雕刻',
      progress: 1,
      elapsedSec: 0,
      remainingSec: 28,
      mode: 'FILE',
    };
    state.motion.state = 'RUN';
    return { ok: true };
  }

  return {
    getStatus() {
      step();
      return normalizeStatusPayload({
        deviceId: state.deviceId,
        motion: { ...state.motion },
        settings: { ...state.settings },
        calibration: structuredClone(state.calibration),
        job: { ...state.job },
        queue: { queued: structuredClone(state.queued), history: structuredClone(state.history) },
      }, machineCfg);
    },
    getMotors() { return structuredClone(state.motors); },
    jog(action, params = {}) {
      const m = state.motion;
      if (action === 'estop') {
        activeGoto = null; activeDemo = null; activeJobTimer = null;
        m.state = 'ESTOP'; m.speed = 0;
        state.settings.laserPower = 0; state.settings.laserWeakLight = false;
        state.job = { active: false, jobId: '', state: 'IDLE', filename: '', message: '急停锁存', progress: 0, elapsedSec: 0, remainingSec: 0, mode: 'NONE' };
        return { ok: true };
      }
      if (action === 'unlock') {
        if (m.state === 'ESTOP') m.state = 'IDLE';
        return { ok: true };
      }
      if (action === 'stop' || action === 'release') {
        activeGoto = null; activeDemo = null;
        if (m.state !== 'ESTOP') m.state = 'IDLE';
        return { ok: true };
      }
      if (action === 'hold' || action === 'renew') {
        if (m.state === 'ESTOP') return { ok: false, error: '急停锁存中' };
        const axis = String(params.axis || 'XY').toUpperCase();
        const dir = String(params.direction || '').toUpperCase();
        const rpm = Number(params.rpm || 45);
        if (axis === 'Z') {
          const dz = (dir === 'D' ? -1 : 1) * Math.max(0.4, (rpm / 60) * 12 * 0.22);
          m.zMm = Number(clamp(m.zMm + dz, -56.0, 0.0).toFixed(2));
        } else if (dir) {
          const dx = (dir.includes('L') ? -1 : (dir.includes('R') ? 1 : 0));
          const dy = (dir.includes('U') ? -1 : (dir.includes('D') ? 1 : 0));
          const dist = Math.max(1.0, (rpm / 60) * 40 * 0.22);
          m.x = Number(clamp(m.x + dx * dist, 0, machineCfg.maxX).toFixed(1));
          m.y = Number(clamp(m.y + dy * dist, 0, machineCfg.maxY).toFixed(1));
        }
        m.state = 'HOLD';
        return { ok: true, active: true };
      }
      if (action === 'step') {
        const tx = clamp(m.x + Number(params.dx || 0), 0, machineCfg.maxX);
        const ty = clamp(m.y + Number(params.dy || 0), 0, machineCfg.maxY);
        activeGoto = { tx, ty, rpm: Number(params.rpm || 45), stateName: 'GOTO' };
        return { ok: true };
      }
      if (action === 'goto') {
        const tx = clamp(Number(params.x ?? m.x), 0, machineCfg.maxX);
        const ty = clamp(Number(params.y ?? m.y), 0, machineCfg.maxY);
        activeGoto = { tx, ty, rpm: Number(params.rpm || 45), stateName: 'GOTO' };
        return { ok: true };
      }
      if (action === 'z_step') {
        m.zMm = Number(clamp(m.zMm + Number(params.dz_mm || 0), -56.0, 0.0).toFixed(2));
        return { ok: true };
      }
      if (action === 'z_goto') {
        m.zMm = Number(clamp(Number(params.z_mm ?? m.zMm), -56.0, 0.0).toFixed(2));
        return { ok: true };
      }
      if (action === 'home_all' || action === 'home_xy' || action === 'home_z') {
        if (action === 'home_z') {
          m.zMm = -1.0; m.zHomed = true;
          m.originValid = m.xHomed && m.yHomed && m.zHomed;
          return { ok: true };
        }
        activeGoto = {
          tx: 0, ty: 0, rpm: 60, stateName: 'HOMING',
          onDone: () => {
            m.xHomed = true; m.yHomed = true;
            if (action === 'home_all') { m.zMm = -1.0; m.zHomed = true; }
            m.originValid = m.xHomed && m.yHomed && m.zHomed;
          },
        };
        return { ok: true };
      }
      if (action === 'fan') {
        state.settings.fanOn = Boolean(params.enabled);
        return { ok: true };
      }
      if (action === 'laser') {
        const pm = clamp(Number(params.permille || 0), 0, 100);
        state.settings.laserWeakLight = pm > 0;
        state.settings.laserPower = Math.round(pm / 10);
        return { ok: true };
      }
      return { ok: true };
    },
    calHeight(action, params = {}) {
      if (action === 'set_bed') {
        state.calibration.height.z_bed_mm = -56.0;
        state.calibration.height.focal_offset_mm = 0.0;
      } else if (action === 'latch_current') {
        state.calibration.height.z_focus_mm = state.motion.zMm;
      } else if (action === 'set_thickness') {
        const th = clamp(Number(params.thickness_mm ?? 3.0), 0, 56.0);
        state.calibration.height.z_focus_mm = Number(clamp(-56.0 + th, -56.0, 0.0).toFixed(2));
      }
      return { ok: true, height: structuredClone(state.calibration.height) };
    },
    setRegion(points) {
      if (!points || points.length < 3) {
        state.calibration.region = { enabled: false, polygon: null };
      } else {
        state.calibration.region = { enabled: true, polygon: points.map((p) => [Number(p[0]), Number(p[1])]) };
      }
      return { ok: true, region: structuredClone(state.calibration.region) };
    },
    uploadJob(name, meta, autoStart) {
      const id = `job_${Date.now().toString(36)}`;
      const entry = {
        job_id: id,
        name: name || 'web_job.mtjob',
        status: 'queued',
        total_raster_rows: meta?.rasterCount || 0,
        total_segments: meta?.vectorCount || 0,
      };
      state.queued.unshift(entry);
      if (autoStart) startJobById(id);
      return { ok: true, job_id: id, name: entry.name, auto_started: Boolean(autoStart) };
    },
    jobAction(jobId, action) {
      if (action === 'start') return startJobById(jobId);
      if (action === 'requeue') {
        const h = state.history.find((x) => x.job_id === jobId);
        if (!h) return { ok: false };
        state.queued.unshift({ ...h, job_id: `q_${Date.now().toString(36)}`, status: 'queued' });
        return { ok: true };
      }
      if (action === 'pause' && state.job.active) {
        state.job.state = 'PAUSED'; state.motion.state = 'PAUSED'; state.settings.laserPower = 0;
        return { ok: true };
      }
      if (action === 'resume' && state.job.active) {
        state.job.state = 'RUNNING'; state.motion.state = 'RUN';
        return { ok: true };
      }
      if (action === 'abort' || action === 'stop') {
        if (state.job.active && state.job.mode === 'FILE') {
          state.history.unshift({ job_id: state.job.jobId || `h_${Date.now()}`, name: state.job.filename, status: 'aborted', total_raster_rows: 0, total_segments: 0 });
        }
        activeJobTimer = null; activeDemo = null;
        state.job = { active: false, jobId: '', state: 'IDLE', filename: '', message: '等待队列任务', progress: 0, elapsedSec: 0, remainingSec: 0, mode: 'NONE' };
        state.settings.laserPower = 0;
        if (state.motion.state !== 'ESTOP') state.motion.state = 'IDLE';
        return { ok: true };
      }
      return { ok: true };
    },
    sendRaw(cmd) {
      const c = String(cmd || '').trim().toUpperCase();
      if (c === 'ESTOP') return this.jog('estop');
      if (c === 'STOP') return this.jog('stop');
      if (c.startsWith('HOME=')) return this.jog('home_xy');
      if (c.startsWith('GOTO=')) {
        const [x, y, rpm] = c.slice(5).split(',').map(Number);
        return this.jog('goto', { x, y, rpm });
      }
      if (c.startsWith('DEMO=START')) {
        const shapeId = Number(c.split(',')[1] || 0);
        const shape = machineCfg.demoShapes[shapeId] || machineCfg.demoShapes[0];
        activeJobTimer = null; activeGoto = null;
        activeDemo = { shapeId, t: 0, startTs: Date.now() };
        state.job = { active: true, jobId: 'demo', state: 'RUNNING', filename: `[演示] ${shape.name}`, message: '内置图形演示中', progress: 0, elapsedSec: 0, remainingSec: 0, mode: 'DEMO' };
        return { ok: true, frame: buildCommandFrame(c) };
      }
      if (c.startsWith('DEMO=STOP')) {
        activeDemo = null;
        return this.jobAction('demo', 'stop');
      }
      return { ok: true, frame: buildCommandFrame(c) };
    },
  };
}

export class DeviceAPI {
  constructor(baseConfig) {
    this.baseConfig = baseConfig;
    this.runtime = this.loadPersistedConfig();
    this.mock = createMockBackend(baseConfig.machine);
    this.activeSource = this.runtime.transportMode === 'mock' ? 'mock' : 'probing';
    this.backendKind = this.runtime.transportMode === 'rdk' ? 'rdk' : 'auto';
    this.ws = null;
    this.wsHandlers = new Set();
    this.securityAlertHandlers = new Set();
    this.wsReconnectTimer = null;
    this.selectedDeviceId = '';
    this._sessionKicked = false;
  }

  setSelectedDeviceId(deviceId) {
    const next = String(deviceId || '').trim();
    if (next === this.selectedDeviceId) return;
    this.selectedDeviceId = next;
    if (['rdk', 'ws', 'auto'].includes(this.runtime.transportMode) && this.ws) {
      this.connectWebSocket();
    }
  }

  _appendDeviceQuery(path, explicitDeviceId = null) {
    const did = String(explicitDeviceId ?? this.selectedDeviceId ?? '').trim();
    if (!did) return path;
    const sep = path.includes('?') ? '&' : '?';
    return `${path}${sep}device_id=${encodeURIComponent(did)}`;
  }

  buildCameraStreamUrl(mode = 'live') {
    const base = this.runtime.cameraStreamUrl || this.baseConfig.cameraStreamUrl || '/api/v1/camera/stream';
    const fullBase = base.startsWith('http') ? base : this.resolveUrl(base);
    const sep = fullBase.includes('?') ? '&' : '?';
    const params = [`mode=${encodeURIComponent(mode)}`];
    if (this.selectedDeviceId) params.push(`device_id=${encodeURIComponent(this.selectedDeviceId)}`);
    if (this.runtime.authToken) params.push(`token=${encodeURIComponent(this.runtime.authToken)}`);
    params.push(`_t=${Date.now()}`);
    return `${fullBase}${sep}${params.join('&')}`;
  }

  buildCameraWsUrl(mode = 'live') {
    const path = this.baseConfig.endpoints?.cameraWs || '/api/v1/ws/camera';
    const httpBase = this.resolveUrl(path);
    let wsBase;
    if (httpBase.startsWith('https://')) wsBase = 'wss://' + httpBase.slice('https://'.length);
    else if (httpBase.startsWith('http://')) wsBase = 'ws://' + httpBase.slice('http://'.length);
    else {
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      wsBase = `${proto}//${window.location.host}${httpBase.startsWith('/') ? '' : '/'}${httpBase}`;
    }
    const sep = wsBase.includes('?') ? '&' : '?';
    const params = [`mode=${encodeURIComponent(mode)}`];
    if (this.selectedDeviceId) params.push(`device_id=${encodeURIComponent(this.selectedDeviceId)}`);
    if (this.runtime.authToken) params.push(`token=${encodeURIComponent(this.runtime.authToken)}`);
    return `${wsBase}${sep}${params.join('&')}`;
  }

  buildCameraSnapshotUrl() {
    const base = this.baseConfig.cameraSnapshotUrl || '/api/v1/camera/snapshot';
    const fullBase = base.startsWith('http') ? base : this.resolveUrl(base);
    const sep = fullBase.includes('?') ? '&' : '?';
    const params = [];
    if (this.selectedDeviceId) params.push(`device_id=${encodeURIComponent(this.selectedDeviceId)}`);
    if (this.runtime.authToken) params.push(`token=${encodeURIComponent(this.runtime.authToken)}`);
    params.push(`t=${Date.now()}`);
    return `${fullBase}${sep}${params.join('&')}`;
  }

  loadPersistedConfig() {
    let saved = {};
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (raw) saved = JSON.parse(raw);
    } catch { saved = {}; }
    return {
      transportMode: saved.transportMode || this.baseConfig.transportMode,
      apiBaseUrl: saved.apiBaseUrl !== undefined ? saved.apiBaseUrl : this.baseConfig.apiBaseUrl,
      wsUrl: saved.wsUrl !== undefined ? saved.wsUrl : this.baseConfig.wsUrl,
      cameraStreamUrl: saved.cameraStreamUrl !== undefined ? saved.cameraStreamUrl : this.baseConfig.cameraStreamUrl,
      authToken: saved.authToken || '',
      pollIntervalMs: Number(saved.pollIntervalMs) || this.baseConfig.pollIntervalMs,
    };
  }

  saveRuntimeConfig(next) {
    this.runtime = { ...this.runtime, ...next };
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(this.runtime)); } catch {}
    this.disconnectWebSocket();
    this.activeSource = this.runtime.transportMode === 'mock' ? 'mock' : 'probing';
    if (['rdk', 'ws', 'auto'].includes(this.runtime.transportMode)) {
      this.connectWebSocket();
    }
  }

  getRuntimeConfig() { return { ...this.runtime }; }

  resolveUrl(path) {
    const base = (this.runtime.apiBaseUrl || '').replace(/\/+$/, '');
    return `${base}${path}`;
  }

  resolveWsUrl() {
    if (this.runtime.wsUrl) return this.runtime.wsUrl;
    const isV1 = ['rdk', 'auto'].includes(this.runtime.transportMode) || this.backendKind === 'rdk';
    const wsPath = isV1 ? '/api/v1/ws' : '/ws/telemetry';
    const params = [];
    if (this.runtime.authToken && isV1) params.push(`token=${encodeURIComponent(this.runtime.authToken)}`);
    if (this.selectedDeviceId && isV1) params.push(`device_id=${encodeURIComponent(this.selectedDeviceId)}`);
    const q = params.length ? `?${params.join('&')}` : '';
    if (this.runtime.apiBaseUrl) {
      return this.runtime.apiBaseUrl.replace(/^http/, 'ws').replace(/\/+$/, '') + wsPath + q;
    }
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    return `${proto}//${window.location.host}${wsPath}${q}`;
  }

  async request(method, path, body = null, rawContentType = null, { redirectOn401 = true, timeoutMs = null } = {}) {
    if (this.runtime.transportMode === 'mock') throw new Error('MOCK_MODE');
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs || this.baseConfig.requestTimeoutMs);
    const headers = {};
    if (rawContentType) headers['Content-Type'] = rawContentType;
    else if (body !== null && !(body instanceof FormData)) headers['Content-Type'] = 'application/json';
    if (this.runtime.authToken) headers['Authorization'] = `Bearer ${this.runtime.authToken}`;

    try {
      const resp = await fetch(this.resolveUrl(path), {
        method,
        headers,
        credentials: 'same-origin',
        body: body === null ? null : (rawContentType || body instanceof FormData ? body : JSON.stringify(body)),
        signal: controller.signal,
      });
      const text = await resp.text();
      let data = null;
      try { data = text ? JSON.parse(text) : {}; } catch { data = { raw: text }; }
      if (!resp.ok) {
        const msg = data?.error || data?.message || `HTTP_${resp.status}`;
        const err = new Error(msg);
        err.status = resp.status;
        err.code = data?.code || '';
        err.kicked = Boolean(data?.kicked);
        err.serverMessage = msg;
        if ((resp.status === 503 || resp.status === 504) && data?.outage === true) {
          this._redirectToCloudOutagePage();
        }
        if (resp.status === 401 && data?.code === 'CONCURRENT_IP_KICK') {
          if (!this._isLoginPage()) {
            this._handleSessionKicked(msg, { redirect: Boolean(redirectOn401) });
          }
        } else if (resp.status === 401 && redirectOn401 && !this._isLoginPage()) {
          window.location.replace('/');
        }
        throw err;
      }
      this.activeSource = this.ws && this.ws.readyState === WebSocket.OPEN ? 'ws' : 'rest';
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  async withFallback(apiCall, mockCall) {
    if (this.runtime.transportMode === 'mock') {
      this.activeSource = 'mock';
      return mockCall();
    }
    try {
      return await apiCall();
    } catch (err) {
      if (err && typeof err.status === 'number') {
        throw err;
      }
      // 仅在纯本地 file:// 静态预览时允许自动降级前端本地仿真；已部署的云端/RDK 网页遇网络异常一律展示离线态，绝不偷切仿真
      const isLocalFilePreview = (typeof window !== 'undefined' && window.location?.protocol === 'file:' && !this.runtime.apiBaseUrl);
      if (this.runtime.transportMode === 'auto' && isLocalFilePreview) {
        this.activeSource = 'mock';
        return mockCall();
      }
      this.activeSource = 'offline';
      throw err;
    }
  }

  /* ==================== 账户认证与订单审核接口 ==================== */

  getMe() {
    return this.request('GET', this.baseConfig.endpoints.authMe || '/api/v1/auth/me', null, null, { redirectOn401: false });
  }

  login(username, password) {
    return this.request('POST', this.baseConfig.endpoints.authLogin || '/api/v1/auth/login', { username, password }, null, { redirectOn401: false });
  }

  logout() {
    return this.request('POST', this.baseConfig.endpoints.authLogout || '/api/v1/auth/logout', {}, null, { redirectOn401: false });
  }

  listOrders(status = 'all') {
    const q = new URLSearchParams({ status });
    return this.request('GET', `${this.baseConfig.endpoints.orders || '/api/v1/orders'}?${q.toString()}`);
  }

  getOrder(orderId) {
    return this.request('GET', `${this.baseConfig.endpoints.orders || '/api/v1/orders'}/${encodeURIComponent(orderId)}`);
  }

  createOrder(payload) {
    const body = (this.selectedDeviceId && !payload.device_id)
      ? { ...payload, device_id: this.selectedDeviceId }
      : payload;
    return this.request('POST', this.baseConfig.endpoints.orders || '/api/v1/orders', body, null, { timeoutMs: 35000 });
  }

  cancelOrder(orderId) {
    return this.request('POST', `${this.baseConfig.endpoints.orders || '/api/v1/orders'}/${encodeURIComponent(orderId)}/cancel`, {});
  }

  approveOrder(orderId, { autoStart = true, reviewNote = '', deviceId = '' } = {}) {
    const body = {
      auto_start: autoStart,
      review_note: reviewNote,
    };
    if (deviceId) body.device_id = deviceId;
    return this.request('POST', `${this.baseConfig.endpoints.orders || '/api/v1/orders'}/${encodeURIComponent(orderId)}/approve`, body, null, { timeoutMs: 35000 });
  }

  reserveProductSn() {
    return this.request('POST', '/api/v1/iiot/reserve_sn', {}, null, { timeoutMs: 10000 });
  }

  getDispatchRecommend({ preferReal = true } = {}) {
    return this.request('GET', '/api/v1/iiot/dispatch/recommend', null, { prefer_real: preferReal ? '1' : '0' }, { timeoutMs: 10000 });
  }

  convertVectorize(payload) {
    return this.request('POST', '/api/v1/image/vectorize', payload, null, { timeoutMs: 35000 });
  }

  convertCrossHatch(payload) {
    return this.request('POST', '/api/v1/image/cross_hatch', payload, null, { timeoutMs: 35000 });
  }

  convertHybridComic(payload) {
    return this.request('POST', '/api/v1/image/hybrid_comic', payload, null, { timeoutMs: 35000 });
  }

  async previewSliceProject(payload) {
    const base = this.baseConfig.endpoints.slicePreview || '/api/v1/slice/preview';
    const body = { ...payload };
    if (!body.device_id && this.selectedDeviceId) body.device_id = this.selectedDeviceId;
    try {
      return await this.request('POST', base, body, null, { timeoutMs: 60000 });
    } catch (err) {
      // 公网代理偶发抖动时自动无感重试 1 次（4xx 参数/权限错误不重试）
      if (err && err.status && err.status >= 400 && err.status < 500) throw err;
      return await this.request('POST', base, body, null, { timeoutMs: 60000 });
    }
  }

  async inspectMtjobFile(file, { deviceId = '', overrides = null } = {}) {
    const base = this.baseConfig.endpoints.sliceInspectMtjob || '/api/v1/slice/inspect_mtjob';
    const buf = await file.arrayBuffer();
    const q = new URLSearchParams({
      filename: file.name || 'imported.mtjob',
    });
    const did = deviceId || this.selectedDeviceId || '';
    if (did) q.set('device_id', did);
    if (overrides && typeof overrides === 'object' && Object.keys(overrides).length) {
      q.set('overrides', JSON.stringify(overrides));
    }
    return this.request('POST', `${base}?${q.toString()}`, buf, 'application/octet-stream', { timeoutMs: 45000 });
  }

  async repackMtjobBlob(file, { overrides = null } = {}) {
    const base = this.baseConfig.endpoints.sliceRepackMtjob || '/api/v1/slice/repack_mtjob';
    const buf = await file.arrayBuffer();
    const q = new URLSearchParams({ filename: file.name || 'tuned.mtjob' });
    if (overrides && typeof overrides === 'object' && Object.keys(overrides).length) {
      q.set('overrides', JSON.stringify(overrides));
    }
    const headers = { 'Content-Type': 'application/octet-stream' };
    if (this.runtime.authToken) headers.Authorization = `Bearer ${this.runtime.authToken}`;
    const resp = await fetch(this.resolveUrl(`${base}?${q.toString()}`), {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: buf,
    });
    if (!resp.ok) {
      let msg = `重打包失败 (${resp.status})`;
      try {
        const j = await resp.json();
        if ((resp.status === 503 || resp.status === 504) && j?.outage === true) this._redirectToCloudOutagePage();
        if (j?.error) msg = j.error;
      } catch {}
      throw new Error(msg);
    }
    return resp.blob();
  }

  async exportSliceMtjobBlob(payload) {
    const base = this.baseConfig.endpoints.sliceExportMtjob || '/api/v1/slice/export_mtjob';
    const body = { ...payload };
    if (!body.device_id && this.selectedDeviceId) body.device_id = this.selectedDeviceId;
    const headers = { 'Content-Type': 'application/json' };
    if (this.runtime.authToken) headers.Authorization = `Bearer ${this.runtime.authToken}`;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 90000);
    try {
      const resp = await fetch(this.resolveUrl(base), {
        method: 'POST',
        credentials: 'same-origin',
        headers,
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      if (!resp.ok) {
        let msg = `导出切片失败 (${resp.status})`;
        try {
          const j = await resp.json();
          if ((resp.status === 503 || resp.status === 504) && j?.outage === true) this._redirectToCloudOutagePage();
          if (j?.error) msg = j.error;
        } catch {}
        throw new Error(msg);
      }
      const disp = resp.headers.get('Content-Disposition') || '';
      const mUtf8 = disp.match(/filename\*=UTF-8''([^;]+)/i);
      const mPlain = disp.match(/filename="?([^";]+)"?/i);
      const rawFallback = String(body.name || body.project?.name || 'web_job').replace(/\.mtjob$/i, '') + '.mtjob';
      let filename = rawFallback;
      if (mUtf8 && mUtf8[1]) {
        try { filename = decodeURIComponent(mUtf8[1]); } catch { filename = mUtf8[1]; }
      } else if (mPlain && mPlain[1]) {
        filename = mPlain[1];
      }
      const blob = await resp.blob();
      return {
        blob,
        filename,
        segments: Number(resp.headers.get('X-Mtjob-Segments') || 0),
        rasterRows: Number(resp.headers.get('X-Mtjob-Raster-Rows') || 0),
      };
    } finally {
      clearTimeout(timer);
    }
  }

  rejectOrder(orderId, reviewNote = '') {
    return this.request('POST', `${this.baseConfig.endpoints.orders || '/api/v1/orders'}/${encodeURIComponent(orderId)}/reject`, {
      review_note: reviewNote,
    });
  }

  deleteOrder(orderId) {
    return this.request('DELETE', `${this.baseConfig.endpoints.orders || '/api/v1/orders'}/${encodeURIComponent(orderId)}`);
  }

  getServerLogs() {
    return this.request('GET', this.baseConfig.endpoints.logs || '/api/v1/logs');
  }

  getAdminUsers() {
    return this.request('GET', this.baseConfig.endpoints.adminUsers || '/api/v1/admin/users');
  }

  getAdminUpstream() {
    return this.request('GET', this.baseConfig.endpoints.adminUpstream || '/api/v1/admin/upstream');
  }

  saveAdminUpstream({ baseUrl, cameraUrl, token }) {
    const body = { base_url: baseUrl ?? '', camera_url: cameraUrl ?? '' };
    if (token !== undefined) body.token = token;
    return this.request('PUT', this.baseConfig.endpoints.adminUpstream || '/api/v1/admin/upstream', body);
  }

  getAdminBridge() {
    return this.request('GET', this.baseConfig.endpoints.adminBridge || '/api/v1/admin/bridge');
  }

  rotateAdminBridgeToken() {
    return this.request('POST', this.baseConfig.endpoints.adminBridgeRotate || '/api/v1/admin/bridge/rotate', {});
  }

  listDevices() {
    return this.request('GET', this.baseConfig.endpoints.devices || '/api/v1/devices');
  }

  getDemoFleet() {
    return this.request('GET', '/api/v1/admin/demo_fleet');
  }

  setDemoFleet(enabled) {
    return this.request('PUT', '/api/v1/admin/demo_fleet', { enabled: Boolean(enabled) });
  }

  getDeviceShadow(deviceId) {
    const did = encodeURIComponent(String(deviceId || this.selectedDeviceId || '').trim());
    return this.request('GET', `${this.baseConfig.endpoints.devices || '/api/v1/devices'}/${did}/shadow`);
  }

  updateDeviceShadowDesired(deviceId, desired, { merge = true } = {}) {
    const did = encodeURIComponent(String(deviceId || this.selectedDeviceId || '').trim());
    return this.request('PUT', `${this.baseConfig.endpoints.devices || '/api/v1/devices'}/${did}/shadow/desired`, { desired, merge });
  }

  getAdminMqttTrace(limit = 60) {
    const base = this.baseConfig.endpoints.adminMqttTrace || '/api/v1/admin/mqtt/trace';
    return this.request('GET', `${base}?limit=${encodeURIComponent(limit)}`);
  }

  listIotEvents({ deviceId = '', severity = 'all', unackedOnly = false, limit = 40 } = {}) {
    const q = new URLSearchParams({ severity, limit: String(limit) });
    const did = deviceId || this.selectedDeviceId;
    if (did) q.set('device_id', did);
    if (unackedOnly) q.set('unacked_only', 'true');
    return this.request('GET', `${this.baseConfig.endpoints.iotEvents || '/api/v1/iot/events'}?${q.toString()}`);
  }

  ackIotEvent(eventId) {
    const base = this.baseConfig.endpoints.iotEvents || '/api/v1/iot/events';
    return this.request('POST', `${base}/${encodeURIComponent(eventId)}/ack`, {});
  }

  getAdminWebhook() {
    return this.request('GET', this.baseConfig.endpoints.adminWebhook || '/api/v1/admin/webhook');
  }

  saveAdminWebhook(payload) {
    return this.request('PUT', this.baseConfig.endpoints.adminWebhook || '/api/v1/admin/webhook', payload);
  }

  testAdminWebhook() {
    return this.request('POST', `${this.baseConfig.endpoints.adminWebhook || '/api/v1/admin/webhook'}/test`, {});
  }

  getIotOverview(deviceId = '') {
    const base = this.baseConfig.endpoints.iotOverview || '/api/v1/iot/overview';
    return this.request('GET', this._appendDeviceQuery(base, deviceId || null));
  }

  getIotTimeseries({ deviceId = '', window = '15m', maxPoints = 180 } = {}) {
    const base = this.baseConfig.endpoints.iotTimeseries || '/api/v1/iot/timeseries';
    const q = new URLSearchParams({ window, max_points: String(maxPoints) });
    const did = deviceId || this.selectedDeviceId;
    if (did) q.set('device_id', did);
    return this.request('GET', `${base}?${q.toString()}`);
  }

  getIotMqttTrace(limit = 60) {
    const base = this.baseConfig.endpoints.iotMqttTrace || '/api/v1/iot/mqtt_trace';
    return this.request('GET', `${base}?limit=${encodeURIComponent(limit)}`);
  }

  getFaultDrills() {
    return this.request('GET', '/api/v1/iot/fault_drill');
  }

  triggerFaultDrill({ deviceId = '', faultType = 'clear', ttlS = 600 } = {}) {
    return this.request('POST', '/api/v1/iot/fault_drill', {
      device_id: deviceId || this.selectedDeviceId || '',
      fault_type: faultType,
      ttl_s: ttlS,
    });
  }

  /* ==================== 工业网络安全主动防御与红蓝攻防演练 ==================== */

  getSecurityStatus(limit = 30) {
    return this.request('GET', `/api/v1/security/status?limit=${encodeURIComponent(limit)}`);
  }

  runSecurityDrill(scenario = 'all') {
    return this.request('POST', '/api/v1/security/drill', { scenario });
  }

  unblockSecurity({ key = '', resetStats = false } = {}) {
    return this.request('POST', '/api/v1/security/unblock', {
      key,
      reset_stats: Boolean(resetStats),
    });
  }

  /* ==================== 标准物模型 TSL / Modbus TCP 异构接入 / 低代码编排 ==================== */

  getIiotThingModels() {
    return this.request('GET', '/api/v1/iiot/thing_models');
  }

  pollModbusNode({ host = '', port = '', unitId = 1 } = {}) {
    return this.request('POST', '/api/v1/iiot/modbus/poll', { host, port, unit_id: unitId });
  }

  getIiotRules() {
    return this.request('GET', '/api/v1/iiot/rules');
  }

  saveIiotRule(payload) {
    return this.request('POST', '/api/v1/iiot/rules', payload);
  }

  toggleIiotRule(ruleId, enabled) {
    return this.request('POST', `/api/v1/iiot/rules/${encodeURIComponent(ruleId)}/toggle`, { enabled: Boolean(enabled) });
  }

  deleteIiotRule(ruleId) {
    return this.request('DELETE', `/api/v1/iiot/rules/${encodeURIComponent(ruleId)}`);
  }

  evaluateIiotRules() {
    return this.request('POST', '/api/v1/iiot/rules/evaluate', {});
  }

  getDispatchRecommend() {
    return this.request('GET', '/api/v1/iiot/dispatch/recommend');
  }

  /* ==================== 云端固件仓库与远程 FOTA (M4) ==================== */

  listFirmwareReleases() {
    return this.request('GET', this.baseConfig.endpoints.adminFirmware || '/api/v1/admin/firmware');
  }

  uploadFirmwareRelease({ version, notes = '', file }) {
    const fd = new FormData();
    fd.append('version', String(version || '').trim());
    fd.append('notes', String(notes || '').trim());
    fd.append('file', file);
    return this.request('POST', this.baseConfig.endpoints.adminFirmware || '/api/v1/admin/firmware', fd, null, { timeoutMs: 30000 });
  }

  deleteFirmwareRelease(fwId) {
    const base = this.baseConfig.endpoints.adminFirmware || '/api/v1/admin/firmware';
    return this.request('DELETE', `${base}/${encodeURIComponent(fwId)}`);
  }

  startRemoteOta({ deviceId = '', firmwareId }) {
    return this.request(
      'POST',
      this.baseConfig.endpoints.adminOtaStart || '/api/v1/admin/ota/start',
      { device_id: deviceId || this.selectedDeviceId || '', firmware_id: Number(firmwareId) },
      null,
      { timeoutMs: 25000 }
    );
  }

  listOtaTasks({ deviceId = '', limit = 40 } = {}) {
    const base = this.baseConfig.endpoints.adminOtaTasks || '/api/v1/admin/ota/tasks';
    const q = new URLSearchParams({ limit: String(limit) });
    if (deviceId) q.set('device_id', deviceId);
    return this.request('GET', `${base}?${q.toString()}`);
  }

  /* ==================== 端侧视觉 AI 安全哨兵与安全演练 (M5) ==================== */

  getAdminVisionStatus(deviceId = '') {
    const base = this.baseConfig.endpoints.adminVisionStatus || '/api/v1/admin/vision/status';
    return this.request('GET', this._appendDeviceQuery(base, deviceId || null));
  }

  saveAdminVisionConfig(patch, deviceId = '') {
    const base = this.baseConfig.endpoints.adminVisionConfig || '/api/v1/admin/vision/config';
    return this.request('PUT', base, { ...patch, device_id: deviceId || this.selectedDeviceId || '' });
  }

  triggerVisionTestFrame({ scenario = 'flame_drill', drillOnly = true, deviceId = '', imageB64 = '' } = {}) {
    const base = this.baseConfig.endpoints.adminVisionTestFrame || '/api/v1/admin/vision/test_frame';
    const body = {
      device_id: deviceId || this.selectedDeviceId || '',
      scenario,
      drill_only: Boolean(drillOnly),
    };
    if (imageB64) body.image_b64 = imageB64;
    return this.request('POST', base, body, null, { timeoutMs: 20000 });
  }

  async pairWithPin(pin) {
    const res = await this.request('POST', this.baseConfig.endpoints.pair, {
      pin: String(pin || '').trim(),
      client_name: 'IIoT Web Console',
    });
    if (res && res.token) {
      this.backendKind = 'rdk';
      this.saveRuntimeConfig({ authToken: String(res.token), transportMode: 'rdk' });
    }
    return res;
  }

  onTelemetryPush(fn) {
    this.wsHandlers.add(fn);
    return () => this.wsHandlers.delete(fn);
  }

  onSecurityAlert(fn) {
    this.securityAlertHandlers.add(fn);
    return () => this.securityAlertHandlers.delete(fn);
  }

  _isLoginPage() {
    if (typeof window === 'undefined') return false;
    const p = String(window.location.pathname || '/');
    return p === '/' || p.endsWith('/index.html');
  }

  _handleSessionKicked(message, { redirect = true } = {}) {
    const finalMsg = String(message || DEFAULT_KICKED_MSG).trim() || DEFAULT_KICKED_MSG;
    this._sessionKicked = true;
    this.disconnectWebSocket();
    if (typeof window === 'undefined') return;
    try {
      sessionStorage.setItem(KICKED_NOTICE_KEY, finalMsg);
    } catch {}
    if (redirect && !this._isLoginPage()) {
      window.location.replace('/?kicked=1');
    }
  }

  _redirectToCloudOutagePage() {
    if (typeof window === 'undefined') return;
    const p = String(window.location.pathname || '/');
    if (p.startsWith('/ops/outage') || p === '/outage.html') return;
    const from = `${p}${window.location.search || ''}`;
    window.location.replace(`/outage.html?from=${encodeURIComponent(from)}`);
  }

  connectWebSocket() {
    if (this._sessionKicked) return;
    if (['mock', 'rest'].includes(this.runtime.transportMode)) return;
    if (window.location.protocol === 'file:' && !this.runtime.wsUrl && !this.runtime.apiBaseUrl) return;
    this.disconnectWebSocket();
    try {
      const ws = new WebSocket(this.resolveWsUrl());
      this.ws = ws;
      ws.onopen = () => { this.activeSource = 'ws'; };
      ws.onmessage = (ev) => {
        try {
          const msg = JSON.parse(String(ev.data || ''));
          if (msg?.type === 'session_kicked') {
            this._handleSessionKicked(msg.message, { redirect: true });
            return;
          }
          if (msg?.type === 'cloud_outage' && msg.active) {
            this._redirectToCloudOutagePage();
            return;
          }
          if (msg?.type === 'security_alert') {
            this.securityAlertHandlers.forEach((h) => {
              try { h(msg); } catch {}
            });
            return;
          }
          const payload = msg?.type === 'status' ? msg.data : msg;
          const norm = normalizeStatusPayload(payload, this.baseConfig.machine);
          if (norm) this.wsHandlers.forEach((h) => h(norm));
        } catch {}
      };
      ws.onclose = (ev) => {
        if (this._sessionKicked || ev?.code === 4001) {
          if (!this._sessionKicked) this._handleSessionKicked(DEFAULT_KICKED_MSG, { redirect: true });
          return;
        }
        if (['rdk', 'ws'].includes(this.runtime.transportMode)) {
          this.activeSource = 'offline';
          this.wsReconnectTimer = setTimeout(() => this.connectWebSocket(), 3000);
        }
      };
      ws.onerror = () => ws.close();
    } catch {}
  }

  disconnectWebSocket() {
    if (this.wsReconnectTimer) { clearTimeout(this.wsReconnectTimer); this.wsReconnectTimer = null; }
    if (this.ws) { try { this.ws.onclose = null; this.ws.close(); } catch {} this.ws = null; }
  }

  async getDeviceStatus() {
    return this.withFallback(async () => {
      const raw = await this.request('GET', this._appendDeviceQuery(this.baseConfig.endpoints.deviceStatus));
      const norm = normalizeStatusPayload(raw, this.baseConfig.machine);
      if (norm?.backendKind === 'rdk') this.backendKind = 'rdk';
      return norm;
    }, () => this.mock.getStatus());
  }

  getMotorsSnapshot() {
    return this.mock.getMotors();
  }

  jog(action, params = {}) {
    const body = this.selectedDeviceId && !params.device_id
      ? { action, ...params, device_id: this.selectedDeviceId }
      : { action, ...params };
    return this.withFallback(
      () => this.request('POST', this._appendDeviceQuery(this.baseConfig.endpoints.jog), body),
      () => this.mock.jog(action, params)
    );
  }

  calibrationHeight(action, params = {}) {
    const body = this.selectedDeviceId && !params.device_id
      ? { action, ...params, device_id: this.selectedDeviceId }
      : { action, ...params };
    return this.withFallback(
      () => this.request('POST', this._appendDeviceQuery(this.baseConfig.endpoints.calHeight), body),
      () => this.mock.calHeight(action, params)
    );
  }

  calibrationRegion(action, params = {}) {
    const body = this.selectedDeviceId && !params.device_id
      ? { action, ...params, device_id: this.selectedDeviceId }
      : { action, ...params };
    return this.withFallback(
      () => this.request('POST', this._appendDeviceQuery(this.baseConfig.endpoints.calRegion), body),
      () => {
        if (action === 'clear_region') return this.mock.setRegion(null);
        return { ok: true };
      }
    );
  }

  saveRegionPolygon(points, kind = 'rect', insetMm = 0) {
    const body = this.selectedDeviceId
      ? { points, kind, inset_mm: insetMm, device_id: this.selectedDeviceId }
      : { points, kind, inset_mm: insetMm };
    return this.withFallback(
      () => this.request('PUT', this._appendDeviceQuery(this.baseConfig.endpoints.calRegion), body),
      () => this.mock.setRegion(points)
    );
  }

  async readRegionFromDevice() {
    return this.withFallback(
      async () => {
        const res = await this.request('GET', this._appendDeviceQuery(this.baseConfig.endpoints.calRegion));
        const reg = res?.region || {};
        return reg.enabled ? reg.polygon : null;
      },
      () => this.mock.getStatus().calibration.region.polygon
    );
  }

  jobAction(jobId, action, extra = {}) {
    const body = this.selectedDeviceId && !extra.device_id
      ? { action, ...extra, device_id: this.selectedDeviceId }
      : { action, ...extra };
    return this.withFallback(
      () => this.request('POST', this._appendDeviceQuery(`${this.baseConfig.endpoints.jobs}/${encodeURIComponent(jobId)}/action`), body),
      () => this.mock.jobAction(jobId, action)
    );
  }

  async uploadMtjobBinary(file, { autoStart = false, timelapseEnabled = false, timelapseIntervalS = 5, overrides = null } = {}) {
    return this.withFallback(async () => {
      const buf = await file.arrayBuffer();
      const q = new URLSearchParams({
        filename: file.name || 'upload.mtjob',
        auto_start: autoStart ? 'true' : 'false',
        timelapse_enabled: timelapseEnabled ? 'true' : 'false',
        timelapse_interval_s: String(timelapseIntervalS),
      });
      if (this.selectedDeviceId) q.set('device_id', this.selectedDeviceId);
      if (overrides && typeof overrides === 'object' && Object.keys(overrides).length) {
        q.set('overrides', JSON.stringify(overrides));
      }
      return this.request('POST', `${this.baseConfig.endpoints.jobs}?${q.toString()}`, buf, 'application/octet-stream', { timeoutMs: 35000 });
    }, () => this.mock.uploadJob(file.name, { rasterCount: 120, vectorCount: 48 }, autoStart));
  }

  submitWorkspaceProject(projectPayload, { autoStart = false } = {}) {
    const body = this.selectedDeviceId && !projectPayload.device_id
      ? { ...projectPayload, auto_start: autoStart, device_id: this.selectedDeviceId }
      : { ...projectPayload, auto_start: autoStart };
    return this.withFallback(
      () => this.request('POST', this._appendDeviceQuery(this.baseConfig.endpoints.jobs), body, null, { timeoutMs: 35000 }),
      () => this.mock.uploadJob(projectPayload.name, projectPayload.summary, autoStart)
    );
  }

  sendRawCommand(cmd) {
    const body = this.selectedDeviceId
      ? { command: cmd, frame: buildCommandFrame(cmd), device_id: this.selectedDeviceId }
      : { command: cmd, frame: buildCommandFrame(cmd) };
    return this.withFallback(
      () => this.request('POST', this._appendDeviceQuery(this.baseConfig.endpoints.command), body),
      () => this.mock.sendRaw(cmd)
    );
  }
}
