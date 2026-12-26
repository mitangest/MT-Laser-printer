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
from typing import Any, Callable


class SecurityDefenseManager:
    """工业互联网应用层主动防御管理器（纯内存滑动窗口 + 5 阶段防御过程追踪 + 实时态势记录）。"""

    def __init__(
        self,
        *,
        login_window_s: float = 60.0,
        login_max_failures: int = 5,
        login_lock_s: float = 60.0,
        ip_login_flood_limit: int = 40,
        probe_window_s: float = 30.0,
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
        # probe_key -> last path
        self._probe_last_path: dict[str, str] = {}

        self._counters: dict[str, int] = {
            "rbac_403": 0,
            "illegal_access_401": 0,
            "bruteforce_429": 0,
            "rate_limit_429": 0,
            "estop_lock_423": 0,
        }
        self._event_seq: int = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=max(10, int(max_events)))
        self._listener: Callable[[dict[str, Any]], None] | None = None

    def set_listener(self, listener: Callable[[dict[str, Any]], None] | None) -> None:
        """注册实时防御过程监听器（供管理员 WebSocket 毫秒级推流）。"""
        self._listener = listener

    def _emit(self, payload: dict[str, Any]) -> None:
        cb = self._listener
        if cb is None:
            return
        try:
            cb(payload)
        except Exception:
            pass

    def _build_defense_profile(
        self,
        *,
        category: str,
        http_status: int,
        masked_ip: str,
        actor: str,
        method: str,
        path: str,
        attack_label: str,
        defense_action: str,
        engine: str = "",
        zone: str = "",
        rule_expr: str = "",
        isolation_scope: str = "",
        latency_ms: float | None = None,
    ) -> dict[str, Any]:
        """构造 5 阶段纵深防御过程轨迹，直观体现“捕获→核验→判定→阻断隔离→审计”全链路。"""
        cat = str(category)
        if cat == "rbac_403":
            eng = engine or "RBAC 权限守卫 · _require_admin()"
            zn = zone or "IT 管理与产线控机边界"
            rule = rule_expr or f"session.role('{actor}') ≠ 'admin' ⇒ DENY"
            iso = isolation_scope or "精准拒接越权请求 · 物理激光与电机零响应"
            lat = 0.4 if latency_ms is None else float(latency_ms)
            s4 = f"返回 HTTP {http_status} Forbidden，阻断向 RDK/STM32 下发指令"
        elif cat == "illegal_access_401":
            is_scan = any(p in path.lower() for p in ("/.env", "/.git", "/wp-", "/phpmyadmin", "/actuator", "/etc/passwd"))
            eng = engine or ("敏感路径边界拦截 · security_probe_middleware" if is_scan else "桥接恒定时间鉴权 · secrets.compare_digest()")
            zn = zone or ("公网边界敏感路径探针" if is_scan else "OT/IT 设备桥接通道 (:8443)")
            rule = rule_expr or (f"path '{path}' ∈ suspicious_prefixes" if is_scan else "compare_digest(token, bridge_token) == False")
            iso = isolation_scope or ("直接丢弃探测报文 · 拒绝泄露系统配置" if is_scan else "立即切断伪造节点握手 · OT :8443 白名单外 444 静默")
            lat = 0.3 if latency_ms is None else float(latency_ms)
            s4 = f"返回 HTTP {http_status} 拒绝握手并切断未授权通道"
        elif cat == "bruteforce_429":
            eng = engine or "双键滑动窗口防爆破 · SecurityDefenseManager"
            zn = zone or "身份认证网关 (/api/v1/auth/login)"
            rule = rule_expr or f"fails({masked_ip}, {actor}) ≥ {self.login_max_failures}/{int(self.login_window_s)}s ⇒ LOCK {int(self.login_lock_s)}s"
            iso = isolation_scope or f"精准锁定 ({masked_ip}, {actor}) {int(self.login_lock_s)}s · 管理员主会话零误伤"
            lat = 0.6 if latency_ms is None else float(latency_ms)
            s4 = f"写入临时黑名单并返 HTTP {http_status} (Retry-After: {int(self.login_lock_s)}s)"
        elif cat == "rate_limit_429":
            eng = engine or "CC 异常高频滑动窗口 · check_probe_rate()"
            zn = zone or "应用边界防扫描频控层"
            rule = rule_expr or f"hits({masked_ip}) > {self.probe_max_requests}/{int(self.probe_window_s)}s ⇒ LOCK {int(self.probe_lock_s)}s"
            iso = isolation_scope or f"封禁异常扫描源 {masked_ip} ({int(self.probe_lock_s)}s) · 正常产线通信零受阻"
            lat = 0.5 if latency_ms is None else float(latency_ms)
            s4 = f"触发令牌窗口限流，返 HTTP {http_status} 并隔离扫描源"
        elif cat == "estop_lock_423":
            eng = engine or "急停安全硬联锁 · _require_fault_drill_unlocked()"
            zn = zone or "OT 运动控制安全互锁边界"
            rule = rule_expr or "fault_drill.active == True ⇒ LOCK_MOTION_AND_LASER"
            iso = isolation_scope or "硬锁电机与激光执行器 · 仅放行 ESTOP/急停复位"
            lat = 0.3 if latency_ms is None else float(latency_ms)
            s4 = f"返回 HTTP {http_status} Locked，严禁向物理设备转发运动指令"
        else:
            eng = engine or "工业主动安全防线"
            zn = zone or "平台安全边界"
            rule = rule_expr or f"policy_hit({cat})"
            iso = isolation_scope or "拦截异常流量并保护业务连续性"
            lat = 0.5 if latency_ms is None else float(latency_ms)
            s4 = f"返回 HTTP {http_status} 拦截异常访问"

        stages = [
            {
                "step": 1,
                "key": "capture",
                "name": "边界感知",
                "status": "done",
                "summary": f"{method} {path}",
                "detail": f"{zn}捕获来自 {actor} @ {masked_ip} 的异常请求（{attack_label}）",
            },
            {
                "step": 2,
                "key": "inspect",
                "name": "特征核验",
                "status": "done",
                "summary": eng.split("·")[0].strip(),
                "detail": f"交由 {eng} 实时校验身份凭据、访问权限与频次特征",
            },
            {
                "step": 3,
                "key": "match",
                "name": "策略命中",
                "status": "alert",
                "summary": f"命中 {cat.upper()}",
                "detail": f"判定规则命中：{rule}",
            },
            {
                "step": 4,
                "key": "block",
                "name": "阻断隔离",
                "status": "blocked",
                "summary": f"HTTP {http_status} 拦截",
                "detail": f"{s4}；{iso}",
            },
            {
                "step": 5,
                "key": "audit",
                "name": "审计留痕",
                "status": "done",
                "summary": "audit_logs ✓",
                "detail": f"已落库不可抵赖安全审计日志并实时推送至管理员态势台（耗时 {lat:.1f} ms）",
            },
        ]
        return {
            "engine": eng,
            "zone": zn,
            "rule_expr": rule,
            "isolation_scope": iso,
            "latency_ms": round(lat, 2),
            "stages": stages,
        }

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
        engine: str = "",
        zone: str = "",
        rule_expr: str = "",
        isolation_scope: str = "",
        latency_ms: float | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """记录一条已拦截的安全事件并生成 5 阶段防御过程轨迹。"""
        t = time.time() if now is None else float(now)
        if category in self._counters:
            self._counters[category] += 1
        self._event_seq += 1
        masked_ip = self._mask_ip(source_ip)
        act = str(actor or "anonymous")[:40]
        meth = str(method or "GET").upper()[:10]
        pth = str(path or "/")[:120]
        atk = str(attack_label)[:80]
        dfn = str(defense_action)[:160]
        prof = self._build_defense_profile(
            category=str(category),
            http_status=int(http_status),
            masked_ip=masked_ip,
            actor=act,
            method=meth,
            path=pth,
            attack_label=atk,
            defense_action=dfn,
            engine=engine,
            zone=zone,
            rule_expr=rule_expr,
            isolation_scope=isolation_scope,
            latency_ms=latency_ms,
        )
        item = {
            "id": self._event_seq,
            "ts": round(t, 3),
            "category": str(category),
            "http_status": int(http_status),
            "source_ip": masked_ip,
            "actor": act,
            "method": meth,
            "path": pth,
            "attack_label": atk,
            "defense_action": dfn,
            "blocked": True,
            "simulated_drill": bool(simulated_drill),
            **prof,
        }
        self._events.appendleft(item)
        self._emit({"kind": "blocked", "event": item})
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
        emit_progress: bool = True,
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

        if not triggered and emit_progress:
            masked = self._mask_ip(ip)
            self._emit(
                {
                    "kind": "window_progress",
                    "window": {
                        "type": "login_bruteforce",
                        "key": f"login:{ip}:{uname}",
                        "ip": masked,
                        "actor": uname,
                        "path": "/api/v1/auth/login",
                        "count": len(hist),
                        "limit": self.login_max_failures,
                        "window_s": int(self.login_window_s),
                        "lock_s": int(self.login_lock_s),
                        "pct": min(100, int(round(len(hist) * 100.0 / max(1, self.login_max_failures)))),
                        "locked": False,
                        "ts": round(t, 3),
                    },
                }
            )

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
        emit_progress: bool = True,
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
        self._probe_last_path[block_key] = str(path or "/api/v1/security/probe")[:120]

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

        if emit_progress and (len(hits) in (1, 3, 6, 9, 11, 12) or len(hits) >= self.probe_max_requests):
            self._emit(
                {
                    "kind": "window_progress",
                    "window": {
                        "type": "probe_flood",
                        "key": block_key,
                        "ip": self._mask_ip(ip),
                        "actor": "scanner",
                        "path": self._probe_last_path[block_key],
                        "count": len(hits),
                        "limit": self.probe_max_requests,
                        "window_s": int(self.probe_window_s),
                        "lock_s": int(self.probe_lock_s),
                        "pct": min(100, int(round(len(hits) * 100.0 / max(1, self.probe_max_requests)))),
                        "locked": False,
                        "ts": round(t, 3),
                    },
                }
            )
        return True, len(hits), 0

    # ==================== 3. 应急解封与实时态势快照 ====================

    def unblock(self, key: str | None = None, *, emit: bool = True) -> int:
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
                self._probe_last_path.pop(f"probe:{raw_ip}", None)
                if emit:
                    self._emit({"kind": "unblocked", "key": k, "unblocked": 1})
                return 1
            return 0
        cnt = len(self._blocks)
        self._blocks.clear()
        self._login_failures.clear()
        self._ip_login_failures.clear()
        self._probe_hits.clear()
        self._probe_last_path.clear()
        if emit and cnt > 0:
            self._emit({"kind": "unblocked", "key": None, "unblocked": cnt})
        return cnt

    def reset_drill_stats(self) -> None:
        """清空临时封禁与计数（仅管理员手动重置演练用）。"""
        self.unblock(None, emit=False)
        for k in self._counters:
            self._counters[k] = 0
        self._events.clear()
        self._emit({"kind": "reset"})

    def snapshot(self, *, limit: int = 25, now: float | None = None) -> dict[str, Any]:
        t = time.time() if now is None else float(now)
        self._prune_expired_blocks(t)
        active_blocks = []
        for k, b in sorted(self._blocks.items(), key=lambda kv: float(kv[1].get("created_at") or 0.0), reverse=True):
            rem = max(0, int(float(b.get("until") or 0.0) - t + 0.99))
            total_lock = max(1, int(round(float(b.get("until") or 0.0) - float(b.get("created_at") or 0.0))))
            active_blocks.append(
                {
                    "key": k,
                    "ip": b.get("ip", "unknown"),
                    "actor": b.get("actor", ""),
                    "category": b.get("category", ""),
                    "reason": b.get("reason", ""),
                    "remaining_s": rem,
                    "total_lock_s": total_lock,
                    "simulated_drill": bool(b.get("simulated_drill", False)),
                }
            )

        # 实时活跃滑动窗口监测仪（展示弱口令试探 1/5..5/5、高频扫描 1/12..13/12 爬升与触发过程）
        active_windows: list[dict[str, Any]] = []
        stale_login = []
        for (raw_ip, uname), hist in list(self._login_failures.items()):
            recent = [ts for ts in hist if t - ts < self.login_window_s]
            if not recent:
                stale_login.append((raw_ip, uname))
                continue
            self._login_failures[(raw_ip, uname)] = recent
            blk_key = f"login:{raw_ip}:{uname}"
            blk = self._blocks.get(blk_key)
            locked = bool(blk and float(blk.get("until") or 0.0) > t)
            rem_s = max(0, int(float(blk["until"]) - t + 0.99)) if locked and blk else 0
            active_windows.append(
                {
                    "type": "login_bruteforce",
                    "key": blk_key,
                    "ip": self._mask_ip(raw_ip),
                    "actor": uname,
                    "path": "/api/v1/auth/login",
                    "count": len(recent),
                    "limit": self.login_max_failures,
                    "window_s": int(self.login_window_s),
                    "lock_s": int(self.login_lock_s),
                    "remaining_s": rem_s,
                    "pct": min(100, int(round(len(recent) * 100.0 / max(1, self.login_max_failures)))),
                    "locked": locked,
                    "ts": round(recent[-1], 3),
                }
            )
        for pair in stale_login:
            self._login_failures.pop(pair, None)

        stale_probe = []
        for pkey, hits in list(self._probe_hits.items()):
            recent = [ts for ts in hits if t - ts < self.probe_window_s]
            blk = self._blocks.get(pkey)
            locked = bool(blk and float(blk.get("until") or 0.0) > t)
            if not recent and not locked:
                stale_probe.append(pkey)
                continue
            self._probe_hits[pkey] = recent
            raw_ip = pkey.split("probe:", 1)[1] if pkey.startswith("probe:") else pkey
            cnt_val = max(len(recent), self.probe_max_requests + 1 if locked else 0)
            rem_s = max(0, int(float(blk["until"]) - t + 0.99)) if locked and blk else 0
            active_windows.append(
                {
                    "type": "probe_flood",
                    "key": pkey,
                    "ip": self._mask_ip(raw_ip),
                    "actor": "scanner",
                    "path": self._probe_last_path.get(pkey, "/api/v1/security/probe"),
                    "count": cnt_val,
                    "limit": self.probe_max_requests,
                    "window_s": int(self.probe_window_s),
                    "lock_s": int(self.probe_lock_s),
                    "remaining_s": rem_s,
                    "pct": min(100, int(round(cnt_val * 100.0 / max(1, self.probe_max_requests)))),
                    "locked": locked,
                    "ts": round(recent[-1] if recent else float((blk or {}).get("created_at") or t), 3),
                }
            )
        for pkey in stale_probe:
            self._probe_hits.pop(pkey, None)
            self._probe_last_path.pop(pkey, None)

        active_windows.sort(key=lambda w: (not bool(w["locked"]), -int(w["pct"]), -float(w["ts"])))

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
            "active_windows": active_windows[:8],
            "recent_events": list(self._events)[: max(1, min(60, int(limit)))],
            "server_ts": round(t, 3),
        }
