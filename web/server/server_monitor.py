"""工业云平台服务器实时监控与安全运维引擎（纯 Python 标准库，跨 Linux / Windows）。

职责：
  1. 采集真实宿主机与进程资源指标（绝不使用随机数造假）：
     - Linux 云服务器：直接读取 /proc/stat、/proc/meminfo、/proc/loadavg、/proc/net/dev、
       /proc/uptime、/proc/self/status、/proc/self/fd、shutil.disk_usage 与 systemd 服务状态；
     - Windows 本地应急服：调用 kernel32 GetSystemTimes / GlobalMemoryStatusEx / GetTickCount64
       与 psapi GetProcessMemoryInfo，保证本地应急方案（local_lan_kit）同样具备真实监控能力；
  2. 后台 2s 轻量采样任务实时追踪 asyncio 事件循环延迟 (ms) 并维护 120 点环形趋势缓冲；
  3. 聚合平台运行时状态（WebSocket / RDK 桥接 / MQTT / Modbus / SQLite 存储 / 安全防线 / 容灾态）；
  4. 提供 5 项零停机、零硬件风险的管理员一键运维动作（全面体检 / SQLite WAL 落盘整理 /
     清理过期临时缓存与旧遥测 / Python 内存回收 / 清理僵尸连接），全部写入 audit_logs 留痕。
"""
from __future__ import annotations

import asyncio
from collections import deque
import ctypes
import gc
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import threading
import time
from typing import Any, Callable


def _fmt_duration(seconds: float) -> str:
    s = max(0, int(seconds))
    days, rem = divmod(s, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}天 {hours:02d}:{mins:02d}:{secs:02d}"
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def _dir_usage(path: Path) -> dict[str, Any]:
    total_bytes = 0
    file_count = 0
    if not path.exists():
        return {"bytes": 0, "mb": 0.0, "files": 0}
    try:
        for root, _dirs, files in os.walk(path):
            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    st = os.stat(fpath)
                    total_bytes += int(st.st_size)
                    file_count += 1
                except OSError:
                    continue
    except OSError:
        pass
    return {
        "bytes": total_bytes,
        "mb": round(total_bytes / (1024 * 1024), 2),
        "files": file_count,
    }


def _safe_node_label() -> str:
    """返回脱敏安全节点标识（绝不暴露公网 IP 或敏感宿主信息）。"""
    env_label = os.environ.get("MT_NODE_LABEL", "").strip()
    if env_label:
        return env_label[:48]
    if sys.platform.startswith("linux"):
        return "cloud-iiot-node-01"
    return "local-lan-edge-hub"


class ServerMonitorService:
    """工业云平台服务器实时监控与运维服务（线程安全、零外部依赖）。"""

    def __init__(
        self,
        *,
        db: Any,
        uploads_dir: Path,
        firmware_dir: Path,
        runtime_provider: Callable[[], dict[str, Any]] | None = None,
        sample_interval_s: float = 2.0,
        history_size: int = 120,
    ) -> None:
        self.db = db
        self.uploads_dir = Path(uploads_dir)
        self.firmware_dir = Path(firmware_dir)
        self._runtime_provider = runtime_provider
        self.sample_interval_s = max(1.0, min(10.0, float(sample_interval_s)))
        self._started_at_wall: float = time.time()
        self._started_at_mono: float = time.monotonic()

        self._lock = threading.RLock()
        self._history: deque[dict[str, Any]] = deque(maxlen=max(30, int(history_size)))
        self._prev_cpu: tuple[int, int] | None = None  # (idle, total)
        self._prev_net: tuple[float, int, int] | None = None  # (mono, rx_bytes, tx_bytes)
        self._last_loop_lag_ms: float = 0.0
        self._systemd_cache_mono: float = 0.0
        self._systemd_cache: list[dict[str, Any]] = []
        self._last_health_report: dict[str, Any] | None = None
        self._last_action_result: dict[str, Any] | None = None

        # 初始化首次 CPU/网络基线采样，避免首帧全为 0
        self._read_cpu_sample()
        self._read_net_sample()

    # ==================== 跨平台真实 OS 指标采集 ====================

    def _read_cpu_sample(self) -> float:
        if sys.platform.startswith("linux"):
            try:
                with open("/proc/stat", "r", encoding="utf-8") as f:
                    first = f.readline().strip()
                parts = first.split()
                if len(parts) >= 5 and parts[0] == "cpu":
                    vals = [int(x) for x in parts[1:9]]
                    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                    total = sum(vals)
                    prev = self._prev_cpu
                    self._prev_cpu = (idle, total)
                    if prev is not None and total > prev[1]:
                        d_idle = max(0, idle - prev[0])
                        d_tot = max(1, total - prev[1])
                        return round(max(0.0, min(100.0, (1.0 - d_idle / d_tot) * 100.0)), 1)
            except OSError:
                pass
            return 0.0

        if os.name == "nt":
            try:
                class _FILETIME(ctypes.Structure):
                    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

                idle_ft, kern_ft, user_ft = _FILETIME(), _FILETIME(), _FILETIME()
                ok = ctypes.windll.kernel32.GetSystemTimes(
                    ctypes.byref(idle_ft), ctypes.byref(kern_ft), ctypes.byref(user_ft)
                )
                if ok:
                    idle = (idle_ft.dwHighDateTime << 32) | idle_ft.dwLowDateTime
                    kern = (kern_ft.dwHighDateTime << 32) | kern_ft.dwLowDateTime
                    user = (user_ft.dwHighDateTime << 32) | user_ft.dwLowDateTime
                    total = kern + user
                    prev = self._prev_cpu
                    self._prev_cpu = (idle, total)
                    if prev is not None and total > prev[1]:
                        d_idle = max(0, idle - prev[0])
                        d_tot = max(1, total - prev[1])
                        return round(max(0.0, min(100.0, (1.0 - d_idle / d_tot) * 100.0)), 1)
            except Exception:
                pass
        return 0.0

    def _read_loadavg(self) -> list[float] | None:
        if hasattr(os, "getloadavg"):
            try:
                l1, l5, l15 = os.getloadavg()
                return [round(l1, 2), round(l5, 2), round(l15, 2)]
            except OSError:
                pass
        return None

    def _read_memory(self) -> dict[str, Any]:
        if sys.platform.startswith("linux"):
            info: dict[str, int] = {}
            try:
                with open("/proc/meminfo", "r", encoding="utf-8") as f:
                    for line in f:
                        if ":" not in line:
                            continue
                        k, rest = line.split(":", 1)
                        tok = rest.strip().split()
                        if tok and tok[0].isdigit():
                            info[k.strip()] = int(tok[0])  # KiB
                total_kb = info.get("MemTotal", 0)
                avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
                used_kb = max(0, total_kb - avail_kb)
                swap_tot_kb = info.get("SwapTotal", 0)
                swap_free_kb = info.get("SwapFree", 0)
                swap_used_kb = max(0, swap_tot_kb - swap_free_kb)
                return {
                    "total_mb": round(total_kb / 1024.0, 1),
                    "used_mb": round(used_kb / 1024.0, 1),
                    "avail_mb": round(avail_kb / 1024.0, 1),
                    "used_pct": round((used_kb / total_kb) * 100.0, 1) if total_kb > 0 else 0.0,
                    "swap_total_mb": round(swap_tot_kb / 1024.0, 1),
                    "swap_used_mb": round(swap_used_kb / 1024.0, 1),
                }
            except OSError:
                pass

        if os.name == "nt":
            try:
                class _MEMORYSTATUSEX(ctypes.Structure):
                    _fields_ = [
                        ("dwLength", ctypes.c_ulong),
                        ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                    ]

                st = _MEMORYSTATUSEX()
                st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
                    tot = st.ullTotalPhys
                    avail = st.ullAvailPhys
                    used = max(0, tot - avail)
                    return {
                        "total_mb": round(tot / (1024 * 1024), 1),
                        "used_mb": round(used / (1024 * 1024), 1),
                        "avail_mb": round(avail / (1024 * 1024), 1),
                        "used_pct": round((used / tot) * 100.0, 1) if tot > 0 else float(st.dwMemoryLoad),
                        "swap_total_mb": 0.0,
                        "swap_used_mb": 0.0,
                    }
            except Exception:
                pass
        return {"total_mb": 0.0, "used_mb": 0.0, "avail_mb": 0.0, "used_pct": 0.0, "swap_total_mb": 0.0, "swap_used_mb": 0.0}

    def _read_disk(self) -> dict[str, Any]:
        target = self.db.db_path.parent if getattr(self.db, "db_path", None) else Path(".")
        try:
            du = shutil.disk_usage(str(target))
            return {
                "total_gb": round(du.total / (1024**3), 2),
                "used_gb": round(du.used / (1024**3), 2),
                "free_gb": round(du.free / (1024**3), 2),
                "used_pct": round((du.used / du.total) * 100.0, 1) if du.total > 0 else 0.0,
            }
        except OSError:
            return {"total_gb": 0.0, "used_gb": 0.0, "free_gb": 0.0, "used_pct": 0.0}

    def _read_net_sample(self) -> dict[str, Any]:
        now_m = time.monotonic()
        if sys.platform.startswith("linux"):
            rx_total = 0
            tx_total = 0
            try:
                with open("/proc/net/dev", "r", encoding="utf-8") as f:
                    for line in f.readlines()[2:]:
                        if ":" not in line:
                            continue
                        iface, rest = line.split(":", 1)
                        if iface.strip() == "lo":
                            continue
                        cols = rest.split()
                        if len(cols) >= 9:
                            rx_total += int(cols[0])
                            tx_total += int(cols[8])
                prev = self._prev_net
                self._prev_net = (now_m, rx_total, tx_total)
                rx_kbps = 0.0
                tx_kbps = 0.0
                if prev is not None and now_m > prev[0]:
                    dt = max(0.1, now_m - prev[0])
                    rx_kbps = round(max(0, rx_total - prev[1]) / 1024.0 / dt, 1)
                    tx_kbps = round(max(0, tx_total - prev[2]) / 1024.0 / dt, 1)
                return {
                    "supported": True,
                    "rx_kbps": rx_kbps,
                    "tx_kbps": tx_kbps,
                    "rx_total_mb": round(rx_total / (1024 * 1024), 1),
                    "tx_total_mb": round(tx_total / (1024 * 1024), 1),
                }
            except OSError:
                pass
        return {"supported": False, "rx_kbps": 0.0, "tx_kbps": 0.0, "rx_total_mb": 0.0, "tx_total_mb": 0.0}

    def _read_host_uptime_s(self) -> float:
        if sys.platform.startswith("linux"):
            try:
                with open("/proc/uptime", "r", encoding="utf-8") as f:
                    tok = f.readline().strip().split()[0]
                return float(tok)
            except Exception:
                pass
        if os.name == "nt":
            try:
                ms = ctypes.windll.kernel32.GetTickCount64()
                return float(ms) / 1000.0
            except Exception:
                pass
        return max(0.0, time.monotonic() - self._started_at_mono)

    def _read_process_info(self) -> dict[str, Any]:
        rss_mb = 0.0
        open_fds: int | None = None
        if sys.platform.startswith("linux"):
            try:
                with open("/proc/self/status", "r", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            parts = line.split()
                            if len(parts) >= 2 and parts[1].isdigit():
                                rss_mb = round(int(parts[1]) / 1024.0, 1)
                            break
            except OSError:
                pass
            try:
                open_fds = len(os.listdir("/proc/self/fd"))
            except OSError:
                open_fds = None
        elif os.name == "nt":
            try:
                class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                    _fields_ = [
                        ("cb", ctypes.c_ulong),
                        ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t),
                    ]

                pmc = _PROCESS_MEMORY_COUNTERS()
                pmc.cb = ctypes.sizeof(pmc)
                hproc = ctypes.windll.kernel32.GetCurrentProcess()
                if ctypes.windll.psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
                    rss_mb = round(pmc.WorkingSetSize / (1024 * 1024), 1)
            except Exception:
                pass

        proc_up = max(0.0, time.monotonic() - self._started_at_mono)
        return {
            "pid": os.getpid(),
            "rss_mb": rss_mb,
            "threads": threading.active_count(),
            "open_fds": open_fds,
            "uptime_s": round(proc_up, 1),
            "uptime_text": _fmt_duration(proc_up),
            "python_version": platform.python_version(),
            "loop_lag_ms": round(self._last_loop_lag_ms, 2),
        }

    def _read_systemd_services(self) -> list[dict[str, Any]]:
        if not sys.platform.startswith("linux"):
            return [
                {"name": "mt-laser-web", "status": "active", "mode": "本地进程托管运行"},
            ]
        now_m = time.monotonic()
        if now_m - self._systemd_cache_mono < 10.0 and self._systemd_cache:
            return list(self._systemd_cache)
        out: list[dict[str, Any]] = []
        for svc in ("mt-laser-web.service", "nginx.service"):
            state = "unknown"
            try:
                r = subprocess.run(
                    ["systemctl", "is-active", svc],
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                )
                state = (r.stdout or "").strip() or ("active" if r.returncode == 0 else "inactive")
            except Exception:
                state = "n/a"
            out.append({"name": svc, "status": state, "mode": "systemd 托管自启"})
        self._systemd_cache = out
        self._systemd_cache_mono = now_m
        return list(out)

    # ==================== 后台周期采样循环 ====================

    def sample_once(self, *, loop_lag_ms: float | None = None) -> dict[str, Any]:
        with self._lock:
            if loop_lag_ms is not None:
                self._last_loop_lag_ms = max(0.0, float(loop_lag_ms))
            cpu_pct = self._read_cpu_sample()
            mem = self._read_memory()
            net = self._read_net_sample()
            rt = self._runtime_provider() if callable(self._runtime_provider) else {}
            pt = {
                "ts": round(time.time(), 1),
                "clock": time.strftime("%H:%M:%S", time.localtime()),
                "cpu_pct": cpu_pct,
                "mem_pct": mem["used_pct"],
                "net_rx_kbps": net["rx_kbps"],
                "net_tx_kbps": net["tx_kbps"],
                "loop_lag_ms": round(self._last_loop_lag_ms, 2),
                "ws_total": int(rt.get("ws_total", 0)),
            }
            self._history.append(pt)
            return pt

    async def run_sampler_loop(self) -> None:
        """后台 2s 轻量采样任务，真实测量 asyncio 事件循环延迟并积累趋势曲线。"""
        while True:
            t0 = time.monotonic()
            await asyncio.sleep(self.sample_interval_s)
            lag_ms = max(0.0, (time.monotonic() - t0 - self.sample_interval_s) * 1000.0)
            try:
                self.sample_once(loop_lag_ms=lag_ms)
            except Exception:
                pass

    # ==================== 全景指标快照 ====================

    def snapshot(self, *, include_logs: int = 40) -> dict[str, Any]:
        with self._lock:
            # 若距上次采样超过 1.5s，则即时刷新一条，确保手动点击刷新立即看到最新变化
            now = time.time()
            if not self._history or (now - float(self._history[-1].get("ts") or 0.0)) >= 1.5:
                self.sample_once()
            latest = dict(self._history[-1]) if self._history else {}
            cpu_pct = float(latest.get("cpu_pct", 0.0))
            mem = self._read_memory()
            disk = self._read_disk()
            proc = self._read_process_info()
            host_up = self._read_host_uptime_s()
            loadavg = self._read_loadavg()
            services = self._read_systemd_services()
            rt = self._runtime_provider() if callable(self._runtime_provider) else {}
            db_stats = self.db.get_storage_stats() if hasattr(self.db, "get_storage_stats") else {}
            uploads_stat = _dir_usage(self.uploads_dir)
            firmware_stat = _dir_usage(self.firmware_dir)
            logs = self.db.list_logs(limit=max(10, min(120, int(include_logs)))) if hasattr(self.db, "list_logs") else []
            history = list(self._history)

            # 综合服务器健康等级判定
            alerts: list[str] = []
            if cpu_pct >= 85.0:
                alerts.append(f"CPU 负载偏高 ({cpu_pct}%)")
            if mem["used_pct"] >= 88.0:
                alerts.append(f"物理内存占用偏高 ({mem['used_pct']}%)")
            if disk["used_pct"] >= 88.0:
                alerts.append(f"磁盘空间告警 ({disk['used_pct']}%)")
            if proc["loop_lag_ms"] >= 150.0:
                alerts.append(f"事件循环抖动 ({proc['loop_lag_ms']} ms)")
            if rt.get("outage_active"):
                alerts.append("当前处于 503 云端容灾演练态")
            if int(rt.get("security_active_blocks") or 0) > 0:
                alerts.append(f"主动安全防线存在 {rt['security_active_blocks']} 条活跃封禁")

            overall_status = "ok"
            if rt.get("outage_active") or disk["used_pct"] >= 92.0 or mem["used_pct"] >= 92.0:
                overall_status = "critical"
            elif alerts:
                overall_status = "warn"

            return {
                "node": {
                    "label": _safe_node_label(),
                    "os": f"{platform.system()} {platform.release()}",
                    "arch": platform.machine(),
                    "cpu_cores": os.cpu_count() or 1,
                    "host_uptime_s": round(host_up, 1),
                    "host_uptime_text": _fmt_duration(host_up),
                    "server_clock": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
                },
                "overall_status": overall_status,
                "alerts": alerts,
                "cpu": {
                    "used_pct": cpu_pct,
                    "cores": os.cpu_count() or 1,
                    "loadavg": loadavg,
                },
                "memory": mem,
                "disk": disk,
                "network": {
                    "rx_kbps": float(latest.get("net_rx_kbps", 0.0)),
                    "tx_kbps": float(latest.get("net_tx_kbps", 0.0)),
                },
                "process": proc,
                "services": services,
                "runtime": rt,
                "storage": {
                    "sqlite": db_stats,
                    "uploads": uploads_stat,
                    "firmware": firmware_stat,
                },
                "history": history,
                "recent_logs": list(reversed(logs)),
                "last_health_report": self._last_health_report,
                "last_action_result": self._last_action_result,
                "ts": round(now, 3),
            }

    # ==================== 管理员一键安全运维动作 ====================

    def run_maintenance(
        self,
        action: str,
        *,
        actor: str = "admin",
        reap_ws_fn: Callable[[], int] | None = None,
    ) -> dict[str, Any]:
        """执行零停机、零硬件风险的服务器运维动作，全部写入审计日志。"""
        act = str(action or "").strip().lower()
        t0 = time.monotonic()

        if act == "health_check":
            snap = self.snapshot(include_logs=20)
            db_ok, db_msg = self.db.quick_check() if hasattr(self.db, "quick_check") else (True, "ok")
            rt = snap["runtime"]
            checks = [
                {
                    "name": "SQLite 主库完整性 (PRAGMA quick_check)",
                    "level": "ok" if db_ok else "fail",
                    "detail": f"校验通过 ({db_msg}) · 主库+WAL 共 {snap['storage']['sqlite'].get('total_mb', 0)} MB"
                    if db_ok
                    else f"异常：{db_msg}",
                },
                {
                    "name": "CPU 与事件循环响应",
                    "level": "ok" if (snap["cpu"]["used_pct"] < 80 and snap["process"]["loop_lag_ms"] < 120) else "warn",
                    "detail": f"CPU {snap['cpu']['used_pct']}% ({snap['cpu']['cores']} 核) · 事件循环延迟 {snap['process']['loop_lag_ms']} ms",
                },
                {
                    "name": "物理内存与进程驻留集 (RSS)",
                    "level": "ok" if snap["memory"]["used_pct"] < 85 else "warn",
                    "detail": f"系统内存 {snap['memory']['used_mb']}/{snap['memory']['total_mb']} MB ({snap['memory']['used_pct']}%) · Web 进程 RSS {snap['process']['rss_mb']} MB",
                },
                {
                    "name": "磁盘剩余空间与归档容量",
                    "level": "ok" if snap["disk"]["used_pct"] < 85 else "warn",
                    "detail": f"根分区剩余 {snap['disk']['free_gb']} GB (已用 {snap['disk']['used_pct']}%) · 上传归档 {snap['storage']['uploads']['mb']} MB",
                },
                {
                    "name": "工业边缘接入链路 (WSS / MQTT / Modbus)",
                    "level": "ok" if (rt.get("bridge_online_count", 0) > 0 or rt.get("mqtt_online_count", 0) > 0) else "warn",
                    "detail": f"RDK 桥接在线 {rt.get('bridge_online_count', 0)} 台 · MQTT 在线 {rt.get('mqtt_online_count', 0)} 台 · Modbus {'在线' if rt.get('modbus_online') else '待采集'} ({rt.get('modbus_rtt_ms', 0)} ms)",
                },
                {
                    "name": "主动安全防线与容灾状态",
                    "level": "warn" if rt.get("outage_active") else "ok",
                    "detail": (
                        "当前处于 503 容灾演练态"
                        if rt.get("outage_active")
                        else f"服务对外正常 · 累计拦截 {rt.get('security_total_blocked', 0)} 次 · 活跃封禁 {rt.get('security_active_blocks', 0)} 条"
                    ),
                },
            ]
            score = 100
            for c in checks:
                if c["level"] == "fail":
                    score -= 30
                elif c["level"] == "warn":
                    score -= 8
            score = max(0, score)
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            report = {
                "action": "health_check",
                "title": "云端服务器全面健康体检完成",
                "score": score,
                "checks": checks,
                "elapsed_ms": elapsed_ms,
                "ts": round(time.time(), 3),
                "clock": time.strftime("%H:%M:%S", time.localtime()),
                "summary": f"全面体检得分 {score}/100（共 {len(checks)} 项，耗时 {elapsed_ms} ms）",
            }
            with self._lock:
                self._last_health_report = report
                self._last_action_result = report
            self.db.append_log("INFO", actor, f"云端运维体检：{report['summary']}")
            return report

        if act == "db_checkpoint":
            res = self.db.wal_checkpoint() if hasattr(self.db, "wal_checkpoint") else {}
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            before_kb = round(int(res.get("wal_before_bytes", 0)) / 1024.0, 1)
            after_kb = round(int(res.get("wal_after_bytes", 0)) / 1024.0, 1)
            summary = f"SQLite WAL 落盘整理完成（WAL {before_kb} KB → {after_kb} KB，已归档 {res.get('checkpointed_frames', 0)} 页，耗时 {elapsed_ms} ms）"
            out = {
                "action": "db_checkpoint",
                "title": "SQLite WAL 落盘整理完成",
                "summary": summary,
                "detail": res,
                "elapsed_ms": elapsed_ms,
                "clock": time.strftime("%H:%M:%S", time.localtime()),
            }
            with self._lock:
                self._last_action_result = out
            self.db.append_log("INFO", actor, f"云端运维：{summary}")
            return out

        if act == "cleanup_temp":
            removed_files = 0
            freed_bytes = 0
            cutoff = time.time() - 300.0  # 仅清理 5 分钟前的残留 .tmp / .part 临时文件，绝不碰活动订单与成品 MP4
            for base_dir in (self.uploads_dir, self.firmware_dir):
                if not base_dir.exists():
                    continue
                for root, _dirs, files in os.walk(base_dir):
                    for fname in files:
                        if not fname.endswith((".tmp", ".part")):
                            continue
                        fpath = Path(root) / fname
                        try:
                            st = fpath.stat()
                            if st.st_mtime < cutoff:
                                sz = int(st.st_size)
                                fpath.unlink(missing_ok=True)
                                removed_files += 1
                                freed_bytes += sz
                        except OSError:
                            continue
            pruned_rows = 0
            if hasattr(self.db, "prune_telemetry_series"):
                try:
                    pruned_rows = int(self.db.prune_telemetry_series(keep_hours=168) or 0)
                except Exception:
                    pruned_rows = 0
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            freed_kb = round(freed_bytes / 1024.0, 1)
            summary = f"临时缓存清理完成（清理残留临时文件 {removed_files} 个释放 {freed_kb} KB，归档超 7 天遥测 {pruned_rows} 条，耗时 {elapsed_ms} ms）"
            out = {
                "action": "cleanup_temp",
                "title": "临时缓存与超期遥测清理完成",
                "summary": summary,
                "removed_files": removed_files,
                "freed_kb": freed_kb,
                "pruned_telemetry_rows": pruned_rows,
                "elapsed_ms": elapsed_ms,
                "clock": time.strftime("%H:%M:%S", time.localtime()),
            }
            with self._lock:
                self._last_action_result = out
            self.db.append_log("INFO", actor, f"云端运维：{summary}")
            return out

        if act == "gc_collect":
            before_rss = self._read_process_info()["rss_mb"]
            collected = gc.collect()
            after_rss = self._read_process_info()["rss_mb"]
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            summary = f"Python 内存回收完成（回收对象 {collected} 个，进程 RSS {before_rss} MB → {after_rss} MB，耗时 {elapsed_ms} ms）"
            out = {
                "action": "gc_collect",
                "title": "Python 进程内存缓存回收完成",
                "summary": summary,
                "collected_objects": collected,
                "rss_before_mb": before_rss,
                "rss_after_mb": after_rss,
                "elapsed_ms": elapsed_ms,
                "clock": time.strftime("%H:%M:%S", time.localtime()),
            }
            with self._lock:
                self._last_action_result = out
            self.db.append_log("INFO", actor, f"云端运维：{summary}")
            return out

        if act == "prune_stale_ws":
            cleaned = int(reap_ws_fn() or 0) if callable(reap_ws_fn) else 0
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            summary = f"僵尸连接巡检清理完成（清理已断开/超时会话 {cleaned} 个，耗时 {elapsed_ms} ms）"
            out = {
                "action": "prune_stale_ws",
                "title": "僵尸连接与超时会话清理完成",
                "summary": summary,
                "cleaned_connections": cleaned,
                "elapsed_ms": elapsed_ms,
                "clock": time.strftime("%H:%M:%S", time.localtime()),
            }
            with self._lock:
                self._last_action_result = out
            self.db.append_log("INFO", actor, f"云端运维：{summary}")
            return out

        raise ValueError(f"不支持的服务器运维动作：{act}")
