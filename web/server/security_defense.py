"""工业互联网平台主动安全防线与红蓝攻防态势引擎。

提供四类工业互联网高频网络攻击的真实检测、拦截与可视化态势统计：
  1. 越权访问拦截（RBAC 403）：普通工艺员越权操控设备、审单、删单或偷看他人订单；
  2. 非法设备接入拦截（401 / 444）：伪造 RDK 桥接 Token 接入、匿名探测敏感路径；
  3. 弱口令暴力破解防护（429 临时封禁）：滑动窗口统计 (IP, username) 连续失败次数，达阈值自动封禁；
  4. 异常高频扫描/CC 流量限流（429 频控）：针对异常扫描探针与非法路径高频突发自动限流并留痕。

安全设计原则：
  - 封禁粒度精准隔离到 (IP, username) 或异常扫描源，绝不因演示爆破测试账号而误锁正常管理员主会话；
  - 支持管理员一键应急解封与合规红蓝自检（仅管理员 RBAC 可触发），不损伤物理设备、不触发电机/激光动作。
"""
from __future__ import annotations

from collections import deque
import time
from typing import Any


class SecurityDefenseManager:
    """工业互联网应用层主动防御管理器（纯内存滑动窗口 + 实时态势记录）。"""

    def __init__(
        self,
        *,
        login_window_s: float = 60.0,
        login_max_failures: int = 5,
        login_lock_s: float = 60.0,
        ip_login_flood_limit: int = 40,
        probe_window_s: float = 5.0,
        probe_max_requests: int = 12,
        probe_lock_s: float = 30.0,
        max_events: int = 60,
    ) -> None:
        self.login_window_s = float(login_window_s)
        self.login_max_failures = int(login_max_failures)
        self.login_lock_s = float(login_lock_s)
        self.ip_login_flood_limit = int(ip_login_flood_limit)
        self.probe_window_s = float(probe_window_s)
        self.probe_max_requests = int(probe_max_requests)
        self.probe_lock_s = float(probe_lock_s)

        # (ip, username_lower) -> list[timestamp]
        self._login_failures: dict[tuple[str, str], list[float]] = {}
        # ip -> list[timestamp]（极端单 IP 多账号撞库兜底）
        self._ip_login_failures: dict[str, list[float]] = {}
        # lock_key -> {"until": ts, "reason": str, "ip": str, "actor": str, "category": str, "created_at": ts}
        self._blocks: dict[str, dict[str, Any]] = {}
        # probe_key -> list[timestamp]
        self._probe_hits: dict[str, list[float]] = {}

        self._counters: dict[str, int] = {
            "rbac_403": 0,
            "illegal_access_401": 0,
            "bruteforce_429": 0,
            "rate_limit_429": 0,
            "estop_lock_423": 0,
        }
        self._event_seq: int = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=max(10, int(max_events)))

    @staticmethod
    def _mask_ip(ip: str) -> str:
        raw = str(ip or "unknown").strip()
        if not raw or raw in ("127.0.0.1", "::1", "localhost", "unknown") or raw.startswith(("10.", "192.168.", "172.")):
            return raw or "unknown"
        parts = raw.split(".")
        if len(parts) == 4:
            return f"{parts[0]}.{parts[1]}.*.*"
        return raw[:16]

    def _prune_expired_blocks(self, now: float | None = None) -> None:
        t = time.time() if now is None else float(now)
        expired = [k for k, v in self._blocks.items() if float(v.get("until") or 0.0) <= t]
        for k in expired:
            self._blocks.pop(k, None)

    def record_event(
        self,
        *,
        category: str,
        http_status: int,
        source_ip: str,
        actor: str,
        method: str,
        path: str,
        attack_label: str,
        defense_action: str,
        simulated_drill: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        """记录一条已拦截的安全事件并累加对应防线计数器。"""
        t = time.time() if now is None else float(now)
        if category in self._counters:
            self._counters[category] += 1
        self._event_seq += 1
        item = {
            "id": self._event_seq,
            "ts": round(t, 3),
            "category": str(category),
            "http_status": int(http_status),
            "source_ip": self._mask_ip(source_ip),
            "actor": str(actor or "anonymous")[:40],
            "method": str(method or "GET").upper()[:10],
            "path": str(path or "/")[:120],
            "attack_label": str(attack_label)[:80],
            "defense_action": str(defense_action)[:160],
            "blocked": True,
            "simulated_drill": bool(simulated_drill),
        }
        self._events.appendleft(item)
        return item

    # ==================== 1. 登录暴力破解 / 弱口令防护 ====================

    def check_login_allowed(self, ip: str, username: str, *, now: float | None = None) -> tuple[bool, int, str]:
        """校验本次登录是否已被防爆破引擎锁定。返回 (允许, 剩余秒数, 拦截提示)。"""
        t = time.time() if now is None else float(now)
        self._prune_expired_blocks(t)
        uname = str(username or "anonymous").strip().lower() or "anonymous"
        key_pair = f"login:{ip}:{uname}"
        key_ip = f"login_ip:{ip}"

        for k in (key_pair, key_ip):
            blk = self._blocks.get(k)
            if blk and float(blk["until"]) > t:
                rem = max(1, int(float(blk["until"]) - t + 0.99))
                return False, rem, f"检测到针对账号 {uname} 的连续弱口令爆破，已自动临时封禁（剩余 {rem} 秒）"
        return True, 0, ""

    def record_login_failure(
        self,
        ip: str,
        username: str,
        *,
        simulated_drill: bool = False,
        now: float | None = None,
    ) -> tuple[bool, int, int]:
        """记录一次登录失败。返回 (是否刚刚触发封禁, 当前窗口失败次数, 锁定秒数)。"""
        t = time.time() if now is None else float(now)
        self._prune_expired_blocks(t)
        uname = str(username or "anonymous").strip().lower() or "anonymous"

        pair = (ip, uname)
        hist = [ts for ts in self._login_failures.get(pair, []) if t - ts < self.login_window_s]
        hist.append(t)
        self._login_failures[pair] = hist

        ip_hist = [ts for ts in self._ip_login_failures.get(ip, []) if t - ts < self.login_window_s]
        ip_hist.append(t)
        self._ip_login_failures[ip] = ip_hist

        triggered = False
        lock_s = 0
        if len(hist) >= self.login_max_failures:
            triggered = True
            lock_s = int(self.login_lock_s)
            self._blocks[f"login:{ip}:{uname}"] = {
                "key": f"login:{ip}:{uname}",
                "ip": self._mask_ip(ip),
                "raw_ip": ip,
                "actor": uname,
                "category": "bruteforce_429",
                "reason": f"60s 内连续输错口令 {len(hist)} 次，触发防暴力破解锁定",
                "created_at": round(t, 3),
                "until": round(t + self.login_lock_s, 3),
                "simulated_drill": bool(simulated_drill),
            }
        elif len(ip_hist) >= self.ip_login_flood_limit:
            triggered = True
            lock_s = int(self.login_lock_s)
            self._blocks[f"login_ip:{ip}"] = {
                "key": f"login_ip:{ip}",
                "ip": self._mask_ip(ip),
                "raw_ip": ip,
                "actor": f"multi:{uname}",
                "category": "bruteforce_429",
                "reason": f"60s 内同源累计登录失败 {len(ip_hist)} 次，触发源 IP 封禁",
                "created_at": round(t, 3),
                "until": round(t + self.login_lock_s, 3),
                "simulated_drill": bool(simulated_drill),
            }

        return triggered, len(hist), lock_s

    def record_login_success(self, ip: str, username: str) -> None:
        uname = str(username or "").strip().lower()
        if uname:
            self._login_failures.pop((ip, uname), None)
            self._blocks.pop(f"login:{ip}:{uname}", None)

    # ==================== 2. 异常高频扫描 / CC 流量限流 ====================

    def check_probe_rate(
        self,
        ip: str,
        path: str,
        *,
        simulated_drill: bool = False,
        now: float | None = None,
    ) -> tuple[bool, int, int]:
        """校验异常探测或高频扫描流量是否超限。返回 (允许, 当前窗口计数, 剩余锁定秒数)。"""
        t = time.time() if now is None else float(now)
        self._prune_expired_blocks(t)
        block_key = f"probe:{ip}"
        blk = self._blocks.get(block_key)
        if blk and float(blk["until"]) > t:
            rem = max(1, int(float(blk["until"]) - t + 0.99))
            return False, self.probe_max_requests + 1, rem

        hits = [ts for ts in self._probe_hits.get(block_key, []) if t - ts < self.probe_window_s]
        hits.append(t)
        self._probe_hits[block_key] = hits

        if len(hits) > self.probe_max_requests:
            self._blocks[block_key] = {
                "key": block_key,
                "ip": self._mask_ip(ip),
                "raw_ip": ip,
                "actor": "scanner",
                "category": "rate_limit_429",
                "reason": f"{int(self.probe_window_s)}s 内异常高频探测 {len(hits)} 次（{path}），触发限流封禁",
                "created_at": round(t, 3),
                "until": round(t + self.probe_lock_s, 3),
                "simulated_drill": bool(simulated_drill),
            }
            return False, len(hits), int(self.probe_lock_s)
        return True, len(hits), 0

    # ==================== 3. 应急解封与实时态势快照 ====================

    def unblock(self, key: str | None = None) -> int:
        """解除单条或全部临时封禁（返回解除条数）。"""
        self._prune_expired_blocks()
        if key:
            k = str(key).strip()
            existed = self._blocks.pop(k, None)
            if existed:
                raw_ip = str(existed.get("raw_ip") or "")
                actor = str(existed.get("actor") or "")
                self._login_failures.pop((raw_ip, actor), None)
                self._ip_login_failures.pop(raw_ip, None)
                self._probe_hits.pop(f"probe:{raw_ip}", None)
                return 1
            return 0
        cnt = len(self._blocks)
        self._blocks.clear()
        self._login_failures.clear()
        self._ip_login_failures.clear()
        self._probe_hits.clear()
        return cnt

    def reset_drill_stats(self) -> None:
        """清空临时封禁与计数（仅管理员手动重置演练用）。"""
        self.unblock(None)
        for k in self._counters:
            self._counters[k] = 0
        self._events.clear()

    def snapshot(self, *, limit: int = 25, now: float | None = None) -> dict[str, Any]:
        t = time.time() if now is None else float(now)
        self._prune_expired_blocks(t)
        active_blocks = []
        for k, b in sorted(self._blocks.items(), key=lambda kv: float(kv[1].get("created_at") or 0.0), reverse=True):
            rem = max(0, int(float(b.get("until") or 0.0) - t + 0.99))
            active_blocks.append(
                {
                    "key": k,
                    "ip": b.get("ip", "unknown"),
                    "actor": b.get("actor", ""),
                    "category": b.get("category", ""),
                    "reason": b.get("reason", ""),
                    "remaining_s": rem,
                    "simulated_drill": bool(b.get("simulated_drill", False)),
                }
            )
        total_blocked = sum(self._counters.values())
        return {
            "policy": {
                "login_window_s": int(self.login_window_s),
                "login_max_failures": self.login_max_failures,
                "login_lock_s": int(self.login_lock_s),
                "probe_window_s": int(self.probe_window_s),
                "probe_max_requests": self.probe_max_requests,
                "probe_lock_s": int(self.probe_lock_s),
                "ot_port_policy": "OT :8443 白名单仅放行 4 设备端点，其余 444 静默丢弃",
            },
            "counters": dict(self._counters),
            "total_blocked": total_blocked,
            "active_blocks": active_blocks,
            "recent_events": list(self._events)[: max(1, min(60, int(limit)))],
            "server_ts": round(t, 3),
        }
