/**
 * 纯原生浏览器低延迟 H.264 fMP4 (ISO BMFF) over WebSocket + MSE 播放器（零外网依赖）。
 *
 * 特性：
 * 1. 自动协商服务端下发的精确 codec 字符串（如 avc1.42C01F）；
 * 2. 串行 SourceBuffer 写入队列 + 实时低延迟追帧（>0.75s 瞬追 / 0.32~0.75s 1.15x 无感追平）；
 * 3. 自动滚动清理旧缓冲防止长挂内存溢出；
 * 4. 浏览器不支持 MSE、服务端返回 fallback 或连接失败时一键无缝降级至 MJPEG 流；
 * 5. 标签页切后台自动暂停断流省流量，切回前台自动秒连。
 */

function getMediaSourceCtor() {
  return window.MediaSource || window.ManagedMediaSource || null;
}

export function isH264MseSupported(codec = 'avc1.42C01F') {
  const MSE = getMediaSourceCtor();
  if (!MSE || typeof MSE.isTypeSupported !== 'function') return false;
  try {
    return MSE.isTypeSupported(`video/mp4; codecs="${codec}"`);
  } catch {
    return false;
  }
}

export class H264MsePlayer {
  constructor(videoEl, { onReady, onStats, onFallback, onError } = {}) {
    this.videoEl = videoEl;
    this.onReady = onReady || (() => {});
    this.onStats = onStats || (() => {});
    this.onFallback = onFallback || (() => {});
    this.onError = onError || (() => {});

    this._wanted = false;
    this._wsUrl = '';
    this._mode = 'live';
    this._ws = null;
    this._ms = null;
    this._sb = null;
    this._objUrl = '';
    this._codec = '';
    this._queue = [];
    this._awaitingInitBin = false;
    this._initBytes = null;
    this._initAppended = false;
    this._readyNotified = false;
    this._gotVideo = false;
    this._retries = 0;

    this._pingTimer = null;
    this._chaseTimer = null;
    this._reconnectTimer = null;
    this._firstFrameTimer = null;
    this._statBytes = 0;
    this._statFrags = 0;
    this._statAt = 0;

    this._onVisibility = () => {
      if (!this._wanted) return;
      if (document.visibilityState === 'hidden') {
        this._teardownTransport();
      } else if (!this._ws) {
        this._connect();
      }
    };
    document.addEventListener('visibilitychange', this._onVisibility);
  }

  start(wsUrl, mode = 'live') {
    this.stop();
    if (!isH264MseSupported()) {
      this.onFallback('浏览器不支持原生 H.264 MSE，自动切换兼容流');
      return false;
    }
    this._wanted = true;
    this._wsUrl = String(wsUrl || '');
    this._mode = mode === 'hd' ? 'hd' : 'live';
    this._retries = 0;
    this._gotVideo = false;
    if (document.visibilityState !== 'hidden') {
      this._connect();
    }
    return true;
  }

  stop() {
    this._wanted = false;
    this._teardownTransport();
    this._teardownMedia();
  }

  destroy() {
    this.stop();
    document.removeEventListener('visibilitychange', this._onVisibility);
  }

  _connect() {
    this._teardownTransport();
    this._teardownMedia();
    if (!this._wanted || !this._wsUrl) return;

    this._readyNotified = false;
    this._statBytes = 0;
    this._statFrags = 0;
    this._statAt = performance.now();

    let ws;
    try {
      ws = new WebSocket(this._wsUrl);
    } catch {
      this.onFallback('WebSocket 初始化失败');
      return;
    }
    ws.binaryType = 'arraybuffer';
    this._ws = ws;

    ws.onopen = () => {
      this._pingTimer = setInterval(() => {
        if (this._ws && this._ws.readyState === WebSocket.OPEN) {
          try { this._ws.send('ping'); } catch {}
        }
      }, 10000);
      // 首帧看门狗：若 7 秒内未收到 H.264 画面，自动重连或降级 MJPEG，避免死等预览失败
      if (this._firstFrameTimer) clearTimeout(this._firstFrameTimer);
      this._firstFrameTimer = setTimeout(() => {
        if (this._ws !== ws || !this._wanted || this._readyNotified) return;
        if (this._retries >= 1) {
          this._wanted = false;
          this._teardownTransport();
          this._teardownMedia();
          this.onFallback('H.264 首帧超时，自动切换兼容实况流');
        } else {
          this._retries += 1;
          this._connect();
        }
      }, 7000);
    };

    ws.onmessage = (ev) => {
      if (this._ws !== ws) return;
      if (typeof ev.data === 'string') {
        if (ev.data === 'pong') return;
        let msg;
        try { msg = JSON.parse(ev.data); } catch { return; }
        if (msg.type === 'init') {
          this._awaitingInitBin = true;
          this._initBytes = null;
          this._initAppended = false;
          this._initMediaSource(String(msg.codec || 'avc1.42C01F'));
        } else if (msg.type === 'fallback') {
          this._wanted = false;
          this._teardownTransport();
          this._teardownMedia();
          this.onFallback(msg.error || msg.reason || 'mjpeg');
        } else if (msg.type === 'error') {
          this._wanted = false;
          this._teardownTransport();
          this._teardownMedia();
          this.onError(msg.error || '视频流不可用');
        }
        return;
      }

      if (ev.data instanceof ArrayBuffer) {
        const bytes = new Uint8Array(ev.data);
        if (!bytes.byteLength) return;
        if (this._awaitingInitBin) {
          this._awaitingInitBin = false;
          this._initBytes = bytes;
          this._flushQueue();
          return;
        }
        this._statBytes += bytes.byteLength;
        this._statFrags += 1;
        this._gotVideo = true;
        this._retries = 0;
        this._enqueueBuffer(bytes);
      }
    };

    ws.onerror = () => {};

    ws.onclose = () => {
      if (this._ws !== ws) return;
      this._teardownTransport();
      if (!this._wanted || document.visibilityState === 'hidden') return;
      if (!this._gotVideo && this._retries >= 2) {
        this._wanted = false;
        this._teardownMedia();
        this.onFallback('H.264 通道连接超时，自动回落兼容流');
        return;
      }
      this._retries += 1;
      const delay = Math.min(4000, 800 * Math.pow(1.8, Math.min(this._retries, 4)));
      this._reconnectTimer = setTimeout(() => {
        if (this._wanted && document.visibilityState !== 'hidden') {
          this._connect();
        }
      }, delay);
    };
  }

  _initMediaSource(codec) {
    const mime = `video/mp4; codecs="${codec}"`;
    const MSE = getMediaSourceCtor();
    if (!MSE || !MSE.isTypeSupported(mime)) {
      this._wanted = false;
      this._teardownTransport();
      this._teardownMedia();
      this.onFallback(`不支持编码格式 ${codec}`);
      return;
    }

    this._teardownMedia();
    this._codec = codec;
    this._queue = [];

    const ms = new MSE();
    this._ms = ms;
    const objUrl = URL.createObjectURL(ms);
    this._objUrl = objUrl;

    ms.addEventListener('sourceopen', () => {
      if (this._ms !== ms) return;
      try {
        const sb = ms.addSourceBuffer(mime);
        sb.mode = 'segments';
        this._sb = sb;
        sb.addEventListener('updateend', () => this._flushQueue());
        sb.addEventListener('error', () => {
          // 解码异常时静默重建连接自愈
          if (this._wanted) this._connect();
        });
        this._flushQueue();
      } catch {
        this._wanted = false;
        this.onFallback('创建 MSE SourceBuffer 失败');
      }
    });

    this.videoEl.muted = true;
    this.videoEl.playsInline = true;
    this.videoEl.src = objUrl;
    this.videoEl.play().catch(() => {});

    this._chaseTimer = setInterval(() => this._maintainLowLatency(), 500);
  }

  _enqueueBuffer(bytes) {
    // 队列保护：极端卡顿时仅保留最新分片防止内存堆积
    if (this._queue.length > 36) {
      this._queue.splice(0, this._queue.length - 8);
    }
    this._queue.push(bytes);
    this._flushQueue();
  }

  _flushQueue() {
    const sb = this._sb;
    const ms = this._ms;
    if (!sb || !ms || ms.readyState !== 'open' || sb.updating) return;
    if (!this._initAppended) {
      if (!this._initBytes) return;
      try {
        sb.appendBuffer(this._initBytes);
        this._initAppended = true;
      } catch {
        if (this._wanted) this._connect();
      }
      return;
    }
    if (!this._queue.length) return;
    const next = this._queue.shift();
    try {
      sb.appendBuffer(next);
      if (!this._readyNotified && this._statFrags >= 1) {
        this._readyNotified = true;
        if (this._firstFrameTimer) { clearTimeout(this._firstFrameTimer); this._firstFrameTimer = null; }
        this.onReady({ codec: this._codec, mode: this._mode });
        this.videoEl.play().catch(() => {});
      }
    } catch (err) {
      if (err && err.name === 'QuotaExceededError') {
        this._trimBuffer(true);
        this._queue.unshift(next);
      } else if (this._wanted) {
        this._connect();
      }
    }
  }

  _trimBuffer(aggressive = false) {
    const sb = this._sb;
    const v = this.videoEl;
    if (!sb || sb.updating || !v.buffered.length) return;
    const start = v.buffered.start(0);
    const keepSec = aggressive ? 2.0 : 5.0;
    const removeEnd = v.currentTime - keepSec;
    if (removeEnd > start + 1.0) {
      try {
        sb.remove(start, removeEnd);
      } catch {}
    }
  }

  _maintainLowLatency() {
    const v = this.videoEl;
    let lagMs = 0;
    if (v.buffered.length > 0) {
      const end = v.buffered.end(v.buffered.length - 1);
      const start = v.buffered.start(0);
      const lag = end - v.currentTime;
      lagMs = Math.max(0, Math.round(lag * 1000));
      if (lag > 0.55) {
        v.currentTime = Math.max(start, end - 0.08);
        v.playbackRate = 1.0;
      } else if (lag > 0.22) {
        v.playbackRate = 1.15;
      } else if (v.playbackRate !== 1.0) {
        v.playbackRate = 1.0;
      }
      if (v.currentTime - start > 12.0) {
        this._trimBuffer(false);
      }
      if (v.paused && this._wanted) {
        v.play().catch(() => {});
      }
    }

    const now = performance.now();
    const dt = (now - this._statAt) / 1000;
    if (dt >= 1.5 && this._readyNotified) {
      const kbps = Math.round((this._statBytes * 8) / (dt * 1000));
      const fps = Math.round((this._statFrags / dt) * 10) / 10;
      this._statBytes = 0;
      this._statFrags = 0;
      this._statAt = now;
      this.onStats({ codec: this._codec, mode: this._mode, kbps, fps, lagMs });
    }
  }

  _teardownTransport() {
    if (this._pingTimer) { clearInterval(this._pingTimer); this._pingTimer = null; }
    if (this._reconnectTimer) { clearTimeout(this._reconnectTimer); this._reconnectTimer = null; }
    if (this._firstFrameTimer) { clearTimeout(this._firstFrameTimer); this._firstFrameTimer = null; }
    if (this._ws) {
      const ws = this._ws;
      this._ws = null;
      try { ws.onclose = null; ws.onmessage = null; ws.close(); } catch {}
    }
  }

  _teardownMedia() {
    if (this._chaseTimer) { clearInterval(this._chaseTimer); this._chaseTimer = null; }
    this._queue = [];
    this._initAppended = false;
    this._sb = null;
    this._ms = null;
    if (this.videoEl) {
      try { this.videoEl.pause(); } catch {}
      this.videoEl.removeAttribute('src');
      try { this.videoEl.load(); } catch {}
    }
    if (this._objUrl) {
      try { URL.revokeObjectURL(this._objUrl); } catch {}
      this._objUrl = '';
    }
  }
}
