"""MT-Laser 云端控制台 SQLite 数据层（用户认证、会话、订单审核、上游设备配置与审计日志）。"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import iiot_analytics

PBKDF2_ITERATIONS = 180_000
SESSION_TTL_SEC = 7 * 24 * 3600


def hash_password(password: str, salt_hex: str | None = None) -> str:
    """使用 PBKDF2-HMAC-SHA256 与随机盐哈希密码，绝不明文落盘。"""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """恒定时间校验口令哈希。"""
    try:
        algo, iters_s, salt_hex, dk_hex = stored.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iters = int(iters_s)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), iters)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


class WebDatabase:
    """线程安全 SQLite 仓储，管理用户、会话、打印审核订单与系统日志。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    @contextlib.contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    username TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin', 'user')),
                    display_name TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    role TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    login_ip TEXT NOT NULL DEFAULT '',
                    login_ipv4 TEXT NOT NULL DEFAULT '',
                    login_ipv6 TEXT NOT NULL DEFAULT '',
                    client_id TEXT NOT NULL DEFAULT '',
                    ua_sig TEXT NOT NULL DEFAULT '',
                    device_label TEXT NOT NULL DEFAULT '',
                    last_seen REAL NOT NULL DEFAULT 0,
                    FOREIGN KEY(username) REFERENCES users(username) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    title TEXT NOT NULL,
                    material TEXT NOT NULL,
                    thickness_mm REAL NOT NULL DEFAULT 3.0,
                    z_mode TEXT NOT NULL DEFAULT 'manual_thickness',
                    notes TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    review_note TEXT NOT NULL DEFAULT '',
                    reviewed_by TEXT NOT NULL DEFAULT '',
                    reviewed_at REAL,
                    job_id TEXT NOT NULL DEFAULT '',
                    object_count INTEGER NOT NULL DEFAULT 0,
                    summary_text TEXT NOT NULL DEFAULT '',
                    preview_data_url TEXT NOT NULL DEFAULT '',
                    project_json TEXT NOT NULL DEFAULT '{}',
                    attachment_name TEXT NOT NULL DEFAULT '',
                    attachment_path TEXT NOT NULL DEFAULT '',
                    device_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY(username) REFERENCES users(username) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS devices (
                    device_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT 'MT-Laser-STM32F407',
                    fw_version TEXT NOT NULL DEFAULT '',
                    lan_ip TEXT NOT NULL DEFAULT '',
                    protocol TEXT NOT NULL DEFAULT 'mqtt',
                    online INTEGER NOT NULL DEFAULT 0,
                    last_seen REAL NOT NULL DEFAULT 0,
                    shadow_desired_json TEXT NOT NULL DEFAULT '{}',
                    shadow_reported_json TEXT NOT NULL DEFAULT '{}',
                    desired_version INTEGER NOT NULL DEFAULT 0,
                    reported_version INTEGER NOT NULL DEFAULT 0,
                    total_laser_sec REAL NOT NULL DEFAULT 0,
                    total_jobs INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kv_config (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    level TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    message TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS device_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL DEFAULT '',
                    ts REAL NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'info' CHECK(severity IN ('info', 'warn', 'critical')),
                    event_type TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    snapshot_path TEXT NOT NULL DEFAULT '',
                    acked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_device_events_dev_ts ON device_events(device_id, ts DESC);

                CREATE TABLE IF NOT EXISTS telemetry_series (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    temp_c REAL,
                    rh_pct REAL,
                    m1_ma REAL,
                    m2_ma REAL,
                    z_ma REAL,
                    laser_pct REAL NOT NULL DEFAULT 0,
                    fan_on INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'IDLE'
                );
                CREATE INDEX IF NOT EXISTS idx_telemetry_series_dev_ts ON telemetry_series(device_id, ts DESC);

                CREATE TABLE IF NOT EXISTS firmware_releases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version TEXT NOT NULL UNIQUE,
                    filename TEXT NOT NULL,
                    stored_name TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    notes TEXT NOT NULL DEFAULT '',
                    uploaded_by TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ota_tasks (
                    task_id TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL,
                    firmware_id INTEGER,
                    version TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    progress INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    prev_fw_version TEXT NOT NULL DEFAULT '',
                    new_fw_version TEXT NOT NULL DEFAULT '',
                    initiated_by TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    finished_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_ota_tasks_dev_ts ON ota_tasks(device_id, created_at DESC);
                """
            )
            # 兼容既有数据库，平滑补齐 orders 扩展字段（工业标识、批次、加工时段、质检快照与排产记录）
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            if "device_id" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN device_id TEXT NOT NULL DEFAULT ''")
            if "timelapse_path" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN timelapse_path TEXT NOT NULL DEFAULT ''")
            if "product_sn" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN product_sn TEXT NOT NULL DEFAULT ''")
            if "batch_no" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN batch_no TEXT NOT NULL DEFAULT ''")
            if "started_at" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN started_at REAL")
            if "finished_at" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN finished_at REAL")
            if "qc_snapshot_json" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN qc_snapshot_json TEXT NOT NULL DEFAULT '{}'")
            if "dispatch_mode" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN dispatch_mode TEXT NOT NULL DEFAULT 'manual'")
            if "dispatch_note" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN dispatch_note TEXT NOT NULL DEFAULT ''")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_product_sn ON orders(product_sn)")
            # 兼容既有数据库，平滑补齐 sessions 扩展字段（双栈 IPv4/IPv6、浏览器终端标识、设备特征签名与最近活跃时间）
            s_cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "login_ip" not in s_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN login_ip TEXT NOT NULL DEFAULT ''")
            if "login_ipv4" not in s_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN login_ipv4 TEXT NOT NULL DEFAULT ''")
            if "login_ipv6" not in s_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN login_ipv6 TEXT NOT NULL DEFAULT ''")
            if "client_id" not in s_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN client_id TEXT NOT NULL DEFAULT ''")
            if "ua_sig" not in s_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN ua_sig TEXT NOT NULL DEFAULT ''")
            if "device_label" not in s_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN device_label TEXT NOT NULL DEFAULT ''")
            if "last_seen" not in s_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN last_seen REAL NOT NULL DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_username ON sessions(username)")
            conn.commit()

    # ==================== 用户与会话 ====================

    def upsert_user(self, username: str, password: str, role: str, display_name: str | None = None) -> None:
        uname = username.strip()
        if not uname or role not in ("admin", "user"):
            raise ValueError("无效的用户名或角色")
        dname = (display_name or uname).strip()
        pw_hash = hash_password(password)
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO users(username, password_hash, role, display_name, enabled, created_at)
                VALUES(?, ?, ?, ?, 1, ?)
                ON CONFLICT(username) DO UPDATE SET
                    password_hash=excluded.password_hash,
                    role=excluded.role,
                    display_name=excluded.display_name,
                    enabled=1
                """,
                (uname, pw_hash, role, dname, now),
            )
            conn.commit()

    def authenticate(self, username: str, password: str) -> dict[str, Any] | None:
        uname = str(username or "").strip()
        if not uname or not password:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT username, password_hash, role, display_name, enabled FROM users WHERE username = ?",
                (uname,),
            ).fetchone()
        if not row or not row["enabled"]:
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        return {
            "username": row["username"],
            "role": row["role"],
            "display_name": row["display_name"],
        }

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT username, role, display_name, enabled, created_at FROM users ORDER BY role ASC, username ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def create_session(
        self,
        user: dict[str, Any],
        ttl_sec: int = SESSION_TTL_SEC,
        login_ip: str = "",
        *,
        login_ipv4: str = "",
        login_ipv6: str = "",
        client_id: str = "",
        ua_sig: str = "",
        device_label: str = "",
    ) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        ip = str(login_ip or "").strip()
        v4 = str(login_ipv4 or "").strip()
        v6 = str(login_ipv6 or "").strip()
        cid = str(client_id or "").strip()
        usig = str(ua_sig or "").strip()
        dlbl = str(device_label or "").strip()[:64]
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            conn.execute(
                """
                INSERT INTO sessions(
                    token, username, role, created_at, expires_at,
                    login_ip, login_ipv4, login_ipv6, client_id, ua_sig, device_label, last_seen
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (token, user["username"], user["role"], now, now + ttl_sec, ip, v4, v6, cid, usig, dlbl, now),
            )
            conn.commit()
        return token

    def get_session_user(self, token: str | None, *, touch: bool = True) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT s.token, s.created_at, s.expires_at,
                       s.login_ip, s.login_ipv4, s.login_ipv6, s.client_id, s.ua_sig, s.device_label, s.last_seen,
                       u.username, u.role, u.display_name, u.enabled
                FROM sessions s
                JOIN users u ON u.username = s.username
                WHERE s.token = ?
                """,
                (token,),
            ).fetchone()
            if not row:
                return None
            if row["expires_at"] < now or not row["enabled"]:
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
                conn.commit()
                return None
            last_seen = float(row["last_seen"] or 0.0) or float(row["created_at"] or 0.0)
            if touch and (now - last_seen) >= 15.0:
                conn.execute("UPDATE sessions SET last_seen = ? WHERE token = ?", (now, token))
                conn.commit()
                last_seen = now
            return {
                "username": row["username"],
                "role": row["role"],
                "display_name": row["display_name"],
                "token": row["token"],
                "login_ip": str(row["login_ip"] or "").strip(),
                "login_ipv4": str(row["login_ipv4"] or "").strip(),
                "login_ipv6": str(row["login_ipv6"] or "").strip(),
                "client_id": str(row["client_id"] or "").strip(),
                "ua_sig": str(row["ua_sig"] or "").strip(),
                "device_label": str(row["device_label"] or "").strip(),
                "last_seen": last_seen,
            }

    def bind_session_ip(
        self,
        token: str | None,
        *,
        ipv4: str = "",
        ipv6: str = "",
        client_id: str = "",
        ua_sig: str = "",
        device_label: str = "",
        replace_ip: bool = False,
    ) -> None:
        """为同设备会话补绑或刷新最新 IP（支持双栈伴生绑定及 5G CGNAT/切网 IP 漂移续绑）。"""
        if not token:
            return
        now = time.time()
        v4 = str(ipv4 or "").strip()
        v6 = str(ipv6 or "").strip()
        cid = str(client_id or "").strip()
        usig = str(ua_sig or "").strip()
        dlbl = str(device_label or "").strip()[:64]
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT login_ip, login_ipv4, login_ipv6, client_id, ua_sig, device_label FROM sessions WHERE token = ?",
                (token,),
            ).fetchone()
            if not row:
                return
            cur_v4 = str(row["login_ipv4"] or "").strip()
            cur_v6 = str(row["login_ipv6"] or "").strip()
            new_v4 = (v4 or cur_v4) if replace_ip else (cur_v4 or v4)
            new_v6 = (v6 or cur_v6) if replace_ip else (cur_v6 or v6)
            new_cid = str(row["client_id"] or "").strip() or cid
            new_usig = str(row["ua_sig"] or "").strip() or usig
            new_dlbl = str(row["device_label"] or "").strip() or dlbl
            if replace_ip and (v4 or v6):
                new_ip = v4 or v6
            else:
                new_ip = str(row["login_ip"] or "").strip() or v4 or v6
            conn.execute(
                """
                UPDATE sessions
                SET login_ip = ?, login_ipv4 = ?, login_ipv6 = ?, client_id = ?, ua_sig = ?, device_label = ?, last_seen = ?
                WHERE token = ?
                """,
                (new_ip, new_v4, new_v6, new_cid, new_usig, new_dlbl, now, token),
            )
            conn.commit()

    def touch_session(
        self,
        token: str | None,
        *,
        login_ip: str = "",
        login_ipv4: str = "",
        login_ipv6: str = "",
        client_id: str = "",
        ua_sig: str = "",
        device_label: str = "",
        min_interval_s: float = 15.0,
    ) -> None:
        """节流刷新会话活跃时间戳，并在老会话缺失 IP/设备信息时平滑回填。"""
        if not token:
            return
        now = time.time()
        ip = str(login_ip or "").strip()
        v4 = str(login_ipv4 or "").strip()
        v6 = str(login_ipv6 or "").strip()
        cid = str(client_id or "").strip()
        usig = str(ua_sig or "").strip()
        dlbl = str(device_label or "").strip()[:64]
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT login_ip, login_ipv4, login_ipv6, client_id, ua_sig, device_label, last_seen, created_at FROM sessions WHERE token = ?",
                (token,),
            ).fetchone()
            if not row:
                return
            cur_ip = str(row["login_ip"] or "").strip()
            cur_v4 = str(row["login_ipv4"] or "").strip()
            cur_v6 = str(row["login_ipv6"] or "").strip()
            cur_cid = str(row["client_id"] or "").strip()
            cur_usig = str(row["ua_sig"] or "").strip()
            cur_dlbl = str(row["device_label"] or "").strip()
            last_seen = float(row["last_seen"] or 0.0) or float(row["created_at"] or 0.0)
            need_meta = (
                (bool(ip) and not cur_ip)
                or (bool(v4) and not cur_v4)
                or (bool(v6) and not cur_v6)
                or (bool(cid) and not cur_cid)
                or (bool(usig) and not cur_usig)
                or (bool(dlbl) and not cur_dlbl)
            )
            need_ts = (now - last_seen) >= float(min_interval_s)
            if need_meta:
                conn.execute(
                    """
                    UPDATE sessions
                    SET login_ip = ?, login_ipv4 = ?, login_ipv6 = ?, client_id = ?, ua_sig = ?, device_label = ?, last_seen = ?
                    WHERE token = ?
                    """,
                    (
                        cur_ip or ip,
                        cur_v4 or v4,
                        cur_v6 or v6,
                        cur_cid or cid,
                        cur_usig or usig,
                        cur_dlbl or dlbl,
                        now if need_ts else last_seen,
                        token,
                    ),
                )
                conn.commit()
            elif need_ts:
                conn.execute("UPDATE sessions SET last_seen = ? WHERE token = ?", (now, token))
                conn.commit()

    def list_active_sessions(self, username: str, *, active_within_s: float | None = None) -> list[dict[str, Any]]:
        """列出指定账号未过期（且在活跃窗口内）的在线会话列表。"""
        uname = str(username or "").strip()
        if not uname:
            return []
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            if active_within_s is not None:
                cutoff = now - max(0.0, float(active_within_s))
                rows = conn.execute(
                    """
                    SELECT token, username, role, created_at, expires_at,
                           login_ip, login_ipv4, login_ipv6, client_id, ua_sig, device_label,
                           CASE WHEN last_seen > 0 THEN last_seen ELSE created_at END AS eff_last_seen
                    FROM sessions
                    WHERE username = ? AND expires_at >= ?
                      AND (CASE WHEN last_seen > 0 THEN last_seen ELSE created_at END) >= ?
                    ORDER BY eff_last_seen DESC
                    """,
                    (uname, now, cutoff),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT token, username, role, created_at, expires_at,
                           login_ip, login_ipv4, login_ipv6, client_id, ua_sig, device_label,
                           CASE WHEN last_seen > 0 THEN last_seen ELSE created_at END AS eff_last_seen
                    FROM sessions
                    WHERE username = ? AND expires_at >= ?
                    ORDER BY eff_last_seen DESC
                    """,
                    (uname, now),
                ).fetchall()
            conn.commit()
        return [
            {
                "token": r["token"],
                "username": r["username"],
                "role": r["role"],
                "created_at": float(r["created_at"] or 0.0),
                "expires_at": float(r["expires_at"] or 0.0),
                "login_ip": str(r["login_ip"] or "").strip(),
                "login_ipv4": str(r["login_ipv4"] or "").strip(),
                "login_ipv6": str(r["login_ipv6"] or "").strip(),
                "client_id": str(r["client_id"] or "").strip(),
                "ua_sig": str(r["ua_sig"] or "").strip(),
                "device_label": str(r["device_label"] or "").strip(),
                "last_seen": float(r["eff_last_seen"] or 0.0),
            }
            for r in rows
        ]

    def delete_user_sessions(self, username: str) -> list[str]:
        """吊销指定账号全部在线会话并返回被撤销的 token 列表。"""
        uname = str(username or "").strip()
        if not uname:
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT token FROM sessions WHERE username = ?", (uname,)).fetchall()
            tokens = [str(r["token"]) for r in rows if r["token"]]
            if tokens:
                conn.execute("DELETE FROM sessions WHERE username = ?", (uname,))
                conn.commit()
        return tokens

    def prune_stale_user_sessions(self, username: str, *, active_within_s: float) -> int:
        """清理指定账号已过期或超过活跃窗口的陈旧会话。"""
        uname = str(username or "").strip()
        if not uname:
            return 0
        now = time.time()
        cutoff = now - max(0.0, float(active_within_s))
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM sessions
                WHERE username = ?
                  AND (expires_at < ? OR (CASE WHEN last_seen > 0 THEN last_seen ELSE created_at END) < ?)
                """,
                (uname, now, cutoff),
            )
            conn.commit()
            return int(cur.rowcount or 0)

    def delete_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            conn.commit()

    # ==================== 订单与审核 ====================

    def create_order(
        self,
        *,
        username: str,
        title: str,
        material: str,
        thickness_mm: float,
        z_mode: str,
        notes: str,
        object_count: int,
        summary_text: str,
        preview_data_url: str,
        project_json: str,
        attachment_name: str = "",
        attachment_path: str = "",
        device_id: str = "",
        product_sn: str = "",
        batch_no: str = "",
        dispatch_mode: str = "manual",
        dispatch_note: str = "",
    ) -> dict[str, Any]:
        oid = f"ORD-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2).upper()}"
        now = time.time()
        clean_sn = iiot_analytics.normalize_product_sn(product_sn) or iiot_analytics.generate_product_sn(now)
        clean_batch = str(batch_no or "").strip()[:48] or iiot_analytics.generate_batch_no(now)
        clean_dmode = "auto" if str(dispatch_mode or "").strip().lower() == "auto" else "manual"
        clean_dnote = str(dispatch_note or "").strip()[:260]
        with self._lock, self._connect() as conn:
            # 保障短序列号全局唯一，如极罕见碰撞则重新生成
            for _ in range(5):
                exists = conn.execute("SELECT 1 FROM orders WHERE product_sn = ?", (clean_sn,)).fetchone()
                if not exists:
                    break
                clean_sn = iiot_analytics.generate_product_sn(now)
            conn.execute(
                """
                INSERT INTO orders(
                    order_id, username, title, material, thickness_mm, z_mode, notes,
                    status, review_note, reviewed_by, reviewed_at, job_id,
                    object_count, summary_text, preview_data_url, project_json,
                    attachment_name, attachment_path, device_id,
                    product_sn, batch_no, started_at, finished_at, qc_snapshot_json,
                    dispatch_mode, dispatch_note, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', '', '', NULL, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, '{}', ?, ?, ?, ?)
                """,
                (
                    oid,
                    username,
                    title.strip() or "未命名生产工单",
                    material.strip() or "3mm 椴木板",
                    float(thickness_mm),
                    z_mode or "manual_thickness",
                    notes.strip()[:500],
                    int(object_count),
                    summary_text.strip()[:300],
                    preview_data_url[:400_000],
                    project_json,
                    attachment_name[:120],
                    attachment_path[:260],
                    str(device_id or "").strip()[:64],
                    clean_sn,
                    clean_batch,
                    clean_dmode,
                    clean_dnote,
                    now,
                    now,
                ),
            )
            conn.commit()
        return self.get_order(oid) or {}

    def _row_to_order(self, row: sqlite3.Row, include_project: bool = False) -> dict[str, Any]:
        keys = set(row.keys())
        tl_path = row["timelapse_path"] if "timelapse_path" in keys else ""
        did = row["device_id"] if "device_id" in keys else ""
        psn = (row["product_sn"] if "product_sn" in keys else "") or ""
        batch_no = (row["batch_no"] if "batch_no" in keys else "") or ""
        qc_raw = (row["qc_snapshot_json"] if "qc_snapshot_json" in keys else "{}") or "{}"
        try:
            qc_snap = json.loads(qc_raw) if isinstance(qc_raw, str) else {}
            if not isinstance(qc_snap, dict):
                qc_snap = {}
        except ValueError:
            qc_snap = {}
        pass_key = psn or row["order_id"]
        d = {
            "order_id": row["order_id"],
            "username": row["username"],
            "title": row["title"],
            "material": row["material"],
            "thickness_mm": row["thickness_mm"],
            "z_mode": row["z_mode"],
            "notes": row["notes"],
            "status": row["status"],
            "review_note": row["review_note"],
            "reviewed_by": row["reviewed_by"],
            "reviewed_at": row["reviewed_at"],
            "job_id": row["job_id"],
            "object_count": row["object_count"],
            "summary_text": row["summary_text"],
            "preview_data_url": row["preview_data_url"],
            "attachment_name": row["attachment_name"],
            "device_id": did,
            "device_handle": iiot_analytics.format_device_handle(did) if did else "",
            "product_sn": psn,
            "product_handle": iiot_analytics.format_product_handle(psn or row["order_id"]),
            "passport_url": f"/p/{pass_key}",
            "batch_no": batch_no,
            "started_at": row["started_at"] if "started_at" in keys else None,
            "finished_at": row["finished_at"] if "finished_at" in keys else None,
            "qc_snapshot": qc_snap,
            "dispatch_mode": (row["dispatch_mode"] if "dispatch_mode" in keys else "manual") or "manual",
            "dispatch_note": (row["dispatch_note"] if "dispatch_note" in keys else "") or "",
            "timelapse_path": tl_path,
            "has_timelapse": bool(tl_path),
            "timelapse_url": f"/api/v1/orders/{row['order_id']}/timelapse" if tl_path else "",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if include_project:
            try:
                d["project"] = json.loads(row["project_json"] or "{}")
            except ValueError:
                d["project"] = {}
        return d

    def get_order(self, order_id: str, include_project: bool = True) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return self._row_to_order(row, include_project=include_project) if row else None

    def get_order_by_sn(self, sn_or_order_id: str, include_project: bool = False) -> dict[str, Any] | None:
        """按产品短序列号 product_sn、标准工业标识 88.100.MT/PROD-<sn> 或 order_id 检索工单。"""
        raw = str(sn_or_order_id or "").strip()
        if not raw:
            return None
        clean_sn = iiot_analytics.normalize_product_sn(raw)
        with self._lock, self._connect() as conn:
            row = None
            if clean_sn:
                row = conn.execute(
                    "SELECT * FROM orders WHERE product_sn = ? ORDER BY created_at DESC LIMIT 1",
                    (clean_sn,),
                ).fetchone()
            if row is None:
                row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (raw,)).fetchone()
        return self._row_to_order(row, include_project=include_project) if row else None

    def query_telemetry_window(self, device_id: str, start_ts: float, end_ts: float, *, limit: int = 360) -> list[dict[str, Any]]:
        did = str(device_id or "").strip()
        if not did or end_ts < start_ts:
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT ts, temp_c, rh_pct, m1_ma, m2_ma, z_ma, laser_pct, fan_on, state
                FROM telemetry_series
                WHERE device_id = ? AND ts >= ? AND ts <= ?
                ORDER BY ts ASC LIMIT ?
                """,
                (did, float(start_ts), float(end_ts), int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def query_events_window(self, device_id: str, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
        did = str(device_id or "").strip()
        if not did or end_ts < start_ts:
            return []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, ts, severity, event_type, title, detail
                FROM device_events
                WHERE device_id = ? AND ts >= ? AND ts <= ?
                ORDER BY ts ASC LIMIT 60
                """,
                (did, float(start_ts), float(end_ts)),
            ).fetchall()
        return [dict(r) for r in rows]

    def finalize_order_qc_snapshot(self, order_id: str, *, thresholds: dict[str, float] | None = None) -> dict[str, Any] | None:
        """为工单固化基于真实加工时间窗遥测样本的数字质量快照。"""
        order = self.get_order(order_id, include_project=False)
        if not order:
            return None
        did = str(order.get("device_id") or "").strip()
        end_ts = float(order.get("finished_at") or order.get("updated_at") or time.time())
        start_ts = float(order.get("started_at") or order.get("reviewed_at") or (end_ts - 120.0))
        if start_ts > end_ts:
            start_ts = max(0.0, end_ts - 120.0)
        pts = self.query_telemetry_window(did, start_ts - 5.0, end_ts + 5.0) if did else []
        evs = self.query_events_window(did, start_ts - 5.0, end_ts + 5.0) if did else []
        qc = iiot_analytics.build_qc_snapshot(order, pts, thresholds=thresholds, events_in_window=evs)
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE orders SET qc_snapshot_json = ?, finished_at = COALESCE(finished_at, ?) WHERE order_id = ?",
                (json.dumps(qc, ensure_ascii=False), end_ts if order.get("status") == "completed" else None, order_id),
            )
            conn.commit()
        return qc

    def update_order_device(self, order_id: str, device_id: str, *, dispatch_note: str = "") -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self._connect() as conn:
            if dispatch_note:
                conn.execute(
                    "UPDATE orders SET device_id = ?, dispatch_note = ?, updated_at = ? WHERE order_id = ?",
                    (str(device_id or "").strip()[:64], str(dispatch_note)[:260], now, order_id),
                )
            else:
                conn.execute(
                    "UPDATE orders SET device_id = ?, updated_at = ? WHERE order_id = ?",
                    (str(device_id or "").strip()[:64], now, order_id),
                )
            conn.commit()
        return self.get_order(order_id, include_project=False)

    def query_order_status_counts(self, device_id: str | None = None) -> dict[str, int]:
        did = str(device_id or "").strip()
        with self._lock, self._connect() as conn:
            if did:
                rows = conn.execute("SELECT status, COUNT(1) AS cnt FROM orders WHERE device_id = ? GROUP BY status", (did,)).fetchall()
            else:
                rows = conn.execute("SELECT status, COUNT(1) AS cnt FROM orders GROUP BY status").fetchall()
        counts = {"total": 0, "pending": 0, "approved": 0, "printing": 0, "completed": 0, "rejected": 0, "cancelled": 0, "aborted": 0}
        for r in rows:
            st = str(r["status"] or "")
            c = int(r["cnt"] or 0)
            counts["total"] += c
            if st in counts:
                counts[st] = c
        return counts

    def get_order_by_job_id(self, job_id: str, include_project: bool = False) -> dict[str, Any] | None:
        jid = str(job_id or "").strip()
        if not jid:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM orders WHERE job_id = ? ORDER BY created_at DESC LIMIT 1",
                (jid,),
            ).fetchone()
        return self._row_to_order(row, include_project=include_project) if row else None

    def update_order_timelapse(self, order_id: str, timelapse_filename: str, *, mark_completed_if_printing: bool = True) -> dict[str, Any] | None:
        oid = str(order_id or "").strip()
        if not oid:
            return None
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute("SELECT status FROM orders WHERE order_id = ?", (oid,)).fetchone()
            if not cur:
                return None
            next_status = "completed" if (mark_completed_if_printing and cur["status"] in ("printing", "approved")) else cur["status"]
            conn.execute(
                "UPDATE orders SET timelapse_path = ?, status = ?, finished_at = CASE WHEN ? = 'completed' THEN COALESCE(finished_at, ?) ELSE finished_at END, updated_at = ? WHERE order_id = ?",
                (str(timelapse_filename or "").strip()[:260], next_status, next_status, now, now, oid),
            )
            conn.commit()
        if next_status == "completed":
            self.finalize_order_qc_snapshot(oid)
        return self.get_order(oid, include_project=False)

    def sync_completed_job_orders(self, finished_job_ids: list[str]) -> int:
        """当设备上报历史队列中存在已完成 job_id 时，自动将对应 printing/approved 订单置为 completed 并固化质检快照。"""
        clean = [str(j).strip() for j in (finished_job_ids or []) if str(j).strip()]
        if not clean:
            return 0
        now = time.time()
        completed_oids: list[str] = []
        with self._lock, self._connect() as conn:
            for jid in clean:
                rows = conn.execute(
                    "SELECT order_id FROM orders WHERE job_id = ? AND status IN ('printing', 'approved')",
                    (jid,),
                ).fetchall()
                for r in rows:
                    completed_oids.append(str(r["order_id"]))
                if rows:
                    conn.execute(
                        "UPDATE orders SET status = 'completed', finished_at = COALESCE(finished_at, ?), updated_at = ? WHERE job_id = ? AND status IN ('printing', 'approved')",
                        (now, now, jid),
                    )
            if completed_oids:
                conn.commit()
        for oid in completed_oids:
            self.finalize_order_qc_snapshot(oid)
        return len(completed_oids)

    def sync_running_job_order(self, active_job_id: str, active_order_id: str = "") -> int:
        """当设备队列自动顺延拉起某任务打印时，将关联 approved 订单自动升级为 printing 并记录开工时间。"""
        jid = str(active_job_id or "").strip()
        oid = str(active_order_id or "").strip()
        if not jid and not oid:
            return 0
        now = time.time()
        updated = 0
        with self._lock, self._connect() as conn:
            if jid:
                cur = conn.execute(
                    "UPDATE orders SET status = 'printing', started_at = COALESCE(started_at, ?), updated_at = ? WHERE job_id = ? AND status = 'approved'",
                    (now, now, jid),
                )
                updated += int(cur.rowcount or 0)
            if oid and not updated:
                cur = conn.execute(
                    "UPDATE orders SET status = 'printing', started_at = COALESCE(started_at, ?), job_id = CASE WHEN job_id = '' THEN ? ELSE job_id END, updated_at = ? WHERE order_id = ? AND status = 'approved'",
                    (now, jid, now, oid),
                )
                updated += int(cur.rowcount or 0)
            if updated:
                conn.commit()
        return updated

    def list_orders(self, *, username: str | None = None, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if username:
            clauses.append("username = ?")
            params.append(username)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM orders{where} ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_order(r, include_project=False) for r in rows]

    def count_pending_orders(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(1) AS cnt FROM orders WHERE status = 'pending'").fetchone()
        return int(row["cnt"]) if row else 0

    def update_order_status(
        self,
        order_id: str,
        *,
        status: str,
        reviewed_by: str = "",
        review_note: str = "",
        job_id: str | None = None,
    ) -> dict[str, Any] | None:
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not cur:
                return None
            next_job = cur["job_id"] if job_id is None else job_id
            next_rev_by = reviewed_by or cur["reviewed_by"]
            next_rev_at = now if reviewed_by else cur["reviewed_at"]
            conn.execute(
                """
                UPDATE orders
                SET status = ?, review_note = ?, reviewed_by = ?, reviewed_at = ?, job_id = ?,
                    started_at = CASE WHEN ? = 'printing' THEN COALESCE(started_at, ?) ELSE started_at END,
                    finished_at = CASE WHEN ? = 'completed' THEN COALESCE(finished_at, ?) ELSE finished_at END,
                    updated_at = ?
                WHERE order_id = ?
                """,
                (status, review_note[:400], next_rev_by, next_rev_at, next_job, status, now, status, now, now, order_id),
            )
            conn.commit()
        if status == "completed":
            self.finalize_order_qc_snapshot(order_id)
        return self.get_order(order_id, include_project=False)

    def delete_order(self, order_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM orders WHERE order_id = ?", (order_id,))
            conn.commit()
            return cur.rowcount > 0

    # ==================== 多设备集群注册表与设备影子 (M1) ====================

    @staticmethod
    def _deep_merge_dict(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        out = json.loads(json.dumps(base)) if isinstance(base, dict) else {}
        for k, v in (patch or {}).items():
            if isinstance(v, dict) and isinstance(out.get(k), dict):
                out[k] = WebDatabase._deep_merge_dict(out[k], v)
            else:
                out[k] = v
        return out

    @staticmethod
    def _compute_shadow_delta(desired: dict[str, Any], reported: dict[str, Any]) -> dict[str, Any]:
        delta: dict[str, Any] = {}
        for k, dv in (desired or {}).items():
            rv = (reported or {}).get(k)
            if isinstance(dv, dict) and isinstance(rv, dict):
                sub = WebDatabase._compute_shadow_delta(dv, rv)
                if sub:
                    delta[k] = sub
            elif dv != rv:
                delta[k] = dv
        return delta

    def upsert_device(
        self,
        device_id: str,
        *,
        name: str | None = None,
        model: str | None = None,
        fw_version: str | None = None,
        lan_ip: str | None = None,
        protocol: str | None = None,
        online: bool | None = None,
        last_seen: float | None = None,
    ) -> dict[str, Any]:
        did = str(device_id or "").strip()
        if not did:
            raise ValueError("device_id 不能为空")
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute("SELECT * FROM devices WHERE device_id = ?", (did,)).fetchone()
            if cur is None:
                conn.execute(
                    """
                    INSERT INTO devices(
                        device_id, name, model, fw_version, lan_ip, protocol, online, last_seen, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        did,
                        (name or did)[:64],
                        (model or "MT-Laser-STM32F407")[:64],
                        (fw_version or "")[:48],
                        (lan_ip or "")[:64],
                        (protocol or "mqtt")[:24],
                        1 if online else 0,
                        float(last_seen if last_seen is not None else now),
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE devices
                    SET name = ?, model = ?, fw_version = ?, lan_ip = ?, protocol = ?, online = ?, last_seen = ?
                    WHERE device_id = ?
                    """,
                    (
                        (name if name is not None else cur["name"])[:64],
                        (model if model is not None else cur["model"])[:64],
                        (fw_version if fw_version is not None else cur["fw_version"])[:48],
                        (lan_ip if lan_ip is not None else cur["lan_ip"])[:64],
                        (protocol if protocol is not None else cur["protocol"])[:24],
                        (1 if online else 0) if online is not None else cur["online"],
                        float(last_seen if last_seen is not None else cur["last_seen"]),
                        did,
                    ),
                )
            conn.commit()
        return self.get_device(did) or {}

    def mark_device_offline(self, device_id: str, last_seen: float | None = None) -> None:
        did = str(device_id or "").strip()
        if not did:
            return
        now = float(last_seen if last_seen is not None else time.time())
        with self._lock, self._connect() as conn:
            cur = conn.execute("SELECT 1 FROM devices WHERE device_id = ?", (did,)).fetchone()
            if cur is None:
                conn.execute(
                    "INSERT INTO devices(device_id, name, online, last_seen, created_at) VALUES(?, ?, 0, ?, ?)",
                    (did, did, now, now),
                )
            else:
                conn.execute("UPDATE devices SET online = 0, last_seen = ? WHERE device_id = ?", (now, did))
            conn.commit()

    def _row_to_device(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "device_id": row["device_id"],
            "name": row["name"] or row["device_id"],
            "model": row["model"],
            "fw_version": row["fw_version"],
            "lan_ip": row["lan_ip"],
            "protocol": row["protocol"],
            "online": bool(row["online"]),
            "last_seen": row["last_seen"],
            "desired_version": row["desired_version"],
            "reported_version": row["reported_version"],
            "total_laser_sec": row["total_laser_sec"],
            "total_jobs": row["total_jobs"],
            "created_at": row["created_at"],
        }

    def get_device(self, device_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM devices WHERE device_id = ?", (device_id,)).fetchone()
        return self._row_to_device(row) if row else None

    def list_devices(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM devices ORDER BY online DESC, last_seen DESC, device_id ASC").fetchall()
        return [self._row_to_device(r) for r in rows]

    def get_device_shadow(self, device_id: str) -> dict[str, Any]:
        did = str(device_id or "").strip()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT device_id, online, shadow_desired_json, shadow_reported_json, desired_version, reported_version, last_seen FROM devices WHERE device_id = ?",
                (did,),
            ).fetchone()
        if not row:
            return {
                "device_id": did,
                "online": False,
                "desired": {},
                "reported": {},
                "delta": {},
                "desired_version": 0,
                "reported_version": 0,
                "last_seen": 0.0,
            }
        try:
            desired = json.loads(row["shadow_desired_json"] or "{}")
        except ValueError:
            desired = {}
        try:
            reported = json.loads(row["shadow_reported_json"] or "{}")
        except ValueError:
            reported = {}
        return {
            "device_id": row["device_id"],
            "online": bool(row["online"]),
            "desired": desired,
            "reported": reported,
            "delta": self._compute_shadow_delta(desired, reported),
            "desired_version": int(row["desired_version"] or 0),
            "reported_version": int(row["reported_version"] or 0),
            "last_seen": float(row["last_seen"] or 0.0),
        }

    def set_device_shadow_desired(self, device_id: str, patch: dict[str, Any], *, merge: bool = True) -> dict[str, Any]:
        did = str(device_id or "").strip()
        if not did:
            raise ValueError("device_id 不能为空")
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "SELECT shadow_desired_json, desired_version FROM devices WHERE device_id = ?",
                (did,),
            ).fetchone()
            if cur is None:
                merged = dict(patch or {})
                next_ver = 1
                conn.execute(
                    """
                    INSERT INTO devices(device_id, name, shadow_desired_json, desired_version, last_seen, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (did, did, json.dumps(merged, ensure_ascii=False), next_ver, now, now),
                )
            else:
                try:
                    existing = json.loads(cur["shadow_desired_json"] or "{}")
                except ValueError:
                    existing = {}
                merged = self._deep_merge_dict(existing, patch) if merge else dict(patch or {})
                next_ver = int(cur["desired_version"] or 0) + 1
                conn.execute(
                    "UPDATE devices SET shadow_desired_json = ?, desired_version = ? WHERE device_id = ?",
                    (json.dumps(merged, ensure_ascii=False), next_ver, did),
                )
            conn.commit()
        return self.get_device_shadow(did)

    def set_device_shadow_reported(
        self,
        device_id: str,
        reported: dict[str, Any],
        *,
        reported_version: int | None = None,
    ) -> dict[str, Any]:
        did = str(device_id or "").strip()
        if not did:
            raise ValueError("device_id 不能为空")
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute("SELECT reported_version FROM devices WHERE device_id = ?", (did,)).fetchone()
            if cur is None:
                ver = reported_version if reported_version is not None else 1
                conn.execute(
                    """
                    INSERT INTO devices(device_id, name, shadow_reported_json, reported_version, online, last_seen, created_at)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    """,
                    (did, did, json.dumps(reported, ensure_ascii=False), ver, now, now),
                )
            else:
                ver = reported_version if reported_version is not None else int(cur["reported_version"] or 0) + 1
                conn.execute(
                    "UPDATE devices SET shadow_reported_json = ?, reported_version = ?, last_seen = ? WHERE device_id = ?",
                    (json.dumps(reported, ensure_ascii=False), ver, now, did),
                )
            conn.commit()
        return self.get_device_shadow(did)

    # ==================== 设备告警与物模型事件 (M2) ====================

    def create_device_event(
        self,
        *,
        device_id: str,
        severity: str,
        event_type: str,
        title: str,
        detail: str = "",
        snapshot_path: str = "",
        ts: float | None = None,
    ) -> dict[str, Any]:
        sev = str(severity or "info").lower().strip()
        if sev not in ("info", "warn", "critical"):
            sev = "warn" if sev in ("warning",) else ("critical" if sev in ("error", "fatal") else "info")
        now = float(ts if ts is not None else time.time())
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO device_events(device_id, ts, severity, event_type, title, detail, snapshot_path, acked)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    str(device_id or "").strip()[:64],
                    now,
                    sev,
                    str(event_type or "event").strip()[:64],
                    str(title or event_type or "设备事件").strip()[:160],
                    str(detail or "").strip()[:600],
                    str(snapshot_path or "").strip()[:260],
                ),
            )
            ev_id = int(cur.lastrowid)
            conn.execute(
                "DELETE FROM device_events WHERE id NOT IN (SELECT id FROM device_events ORDER BY id DESC LIMIT 500)"
            )
            conn.commit()
        return self.get_device_event(ev_id) or {}

    def _row_to_event(self, row: sqlite3.Row) -> dict[str, Any]:
        snap = str(row["snapshot_path"] or "")
        return {
            "id": int(row["id"]),
            "device_id": row["device_id"],
            "ts": float(row["ts"]),
            "time_str": time.strftime("%m-%d %H:%M:%S", time.localtime(row["ts"])),
            "severity": row["severity"],
            "event_type": row["event_type"],
            "title": row["title"],
            "detail": row["detail"],
            "snapshot_path": snap,
            "has_snapshot": bool(snap),
            "snapshot_url": f"/api/v1/iot/events/{int(row['id'])}/snapshot" if snap else "",
            "acked": bool(row["acked"]),
        }

    def update_device_event_snapshot(self, event_id: int, snapshot_path: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE device_events SET snapshot_path = ? WHERE id = ?",
                (str(snapshot_path or "")[:260], int(event_id)),
            )
            conn.commit()

    def get_device_event(self, event_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM device_events WHERE id = ?", (int(event_id),)).fetchone()
        return self._row_to_event(row) if row else None

    def list_device_events(
        self,
        *,
        device_id: str | None = None,
        severity: str | None = None,
        unacked_only: bool = False,
        limit: int = 60,
    ) -> list[dict[str, Any]]:
        clauses = []
        params: list[Any] = []
        if device_id:
            clauses.append("device_id = ?")
            params.append(device_id.strip())
        if severity and severity != "all":
            clauses.append("severity = ?")
            params.append(severity.lower().strip())
        if unacked_only:
            clauses.append("acked = 0")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM device_events{where} ORDER BY ts DESC, id DESC LIMIT ?"
        params.append(max(1, min(200, int(limit))))
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_event(r) for r in rows]

    def ack_device_event(self, event_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            cur = conn.execute("UPDATE device_events SET acked = 1 WHERE id = ?", (int(event_id),))
            conn.commit()
            if cur.rowcount == 0:
                return None
        return self.get_device_event(event_id)

    def count_unacked_events(self, device_id: str | None = None) -> int:
        with self._lock, self._connect() as conn:
            if device_id:
                row = conn.execute(
                    "SELECT COUNT(1) AS cnt FROM device_events WHERE acked = 0 AND severity IN ('warn', 'critical') AND device_id = ?",
                    (device_id.strip(),),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(1) AS cnt FROM device_events WHERE acked = 0 AND severity IN ('warn', 'critical')"
                ).fetchone()
        return int(row["cnt"]) if row else 0

    # ==================== 时序遥测存储与统计聚合 (M3) ====================

    def update_device_energy(self, device_id: str, total_laser_sec: float) -> None:
        did = str(device_id or "").strip()
        if not did:
            return
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE devices SET total_laser_sec = MAX(total_laser_sec, ?) WHERE device_id = ?",
                (max(0.0, float(total_laser_sec)), did),
            )
            conn.commit()

    def insert_telemetry_point(
        self,
        *,
        device_id: str,
        temp_c: float | None = None,
        rh_pct: float | None = None,
        m1_ma: float | None = None,
        m2_ma: float | None = None,
        z_ma: float | None = None,
        laser_pct: float = 0.0,
        fan_on: bool = False,
        state: str = "IDLE",
        ts: float | None = None,
    ) -> int:
        did = str(device_id or "").strip()
        if not did:
            return 0
        now = float(ts if ts is not None else time.time())
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO telemetry_series(device_id, ts, temp_c, rh_pct, m1_ma, m2_ma, z_ma, laser_pct, fan_on, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    did[:64],
                    now,
                    None if temp_c is None else round(float(temp_c), 2),
                    None if rh_pct is None else round(float(rh_pct), 2),
                    None if m1_ma is None else round(float(m1_ma), 1),
                    None if m2_ma is None else round(float(m2_ma), 1),
                    None if z_ma is None else round(float(z_ma), 1),
                    round(max(0.0, min(100.0, float(laser_pct))), 1),
                    1 if fan_on else 0,
                    str(state or "IDLE").upper()[:24],
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def prune_telemetry_series(self, retention_days: float = 7.0, *, now_ts: float | None = None) -> int:
        now = float(now_ts if now_ts is not None else time.time())
        cutoff = now - max(0.01, float(retention_days)) * 86400.0
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM telemetry_series WHERE ts < ?", (cutoff,))
            conn.commit()
            return int(cur.rowcount)

    def query_timeseries(
        self,
        device_id: str,
        since_ts: float,
        *,
        max_points: int = 180,
    ) -> list[dict[str, Any]]:
        did = str(device_id or "").strip()
        cap = max(10, min(600, int(max_points or 180)))
        with self._lock, self._connect() as conn:
            if did:
                rows = conn.execute(
                    """
                    SELECT ts, temp_c, rh_pct, m1_ma, m2_ma, z_ma, laser_pct, fan_on, state
                    FROM telemetry_series
                    WHERE device_id = ? AND ts >= ?
                    ORDER BY ts ASC
                    """,
                    (did, float(since_ts)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT ts, temp_c, rh_pct, m1_ma, m2_ma, z_ma, laser_pct, fan_on, state
                    FROM telemetry_series
                    WHERE ts >= ?
                    ORDER BY ts ASC
                    """,
                    (float(since_ts),),
                ).fetchall()

        if not rows:
            return []

        def _row_dict(r: sqlite3.Row) -> dict[str, Any]:
            return {
                "ts": round(float(r["ts"]), 2),
                "time_str": time.strftime("%H:%M:%S", time.localtime(r["ts"])),
                "temp_c": r["temp_c"],
                "rh_pct": r["rh_pct"],
                "m1_ma": r["m1_ma"],
                "m2_ma": r["m2_ma"],
                "z_ma": r["z_ma"],
                "laser_pct": float(r["laser_pct"] or 0.0),
                "fan_on": bool(r["fan_on"]),
                "state": r["state"],
            }

        n = len(rows)
        if n <= cap:
            return [_row_dict(r) for r in rows]

        # 按等宽索引分桶降采样，温度/湿度取均值，电机电流与激光取峰值避免抹平尖峰
        out: list[dict[str, Any]] = []
        step = n / float(cap)
        for i in range(cap):
            lo = int(i * step)
            hi = int((i + 1) * step)
            if hi <= lo:
                hi = min(n, lo + 1)
            chunk = rows[lo:hi]
            if not chunk:
                continue

            def _avg(key: str) -> float | None:
                vals = [float(x[key]) for x in chunk if x[key] is not None]
                return round(sum(vals) / len(vals), 2) if vals else None

            def _max(key: str) -> float | None:
                vals = [float(x[key]) for x in chunk if x[key] is not None]
                return round(max(vals), 1) if vals else None

            ts_mid = sum(float(x["ts"]) for x in chunk) / len(chunk)
            out.append(
                {
                    "ts": round(ts_mid, 2),
                    "time_str": time.strftime("%H:%M:%S", time.localtime(ts_mid)),
                    "temp_c": _avg("temp_c"),
                    "rh_pct": _avg("rh_pct"),
                    "m1_ma": _max("m1_ma"),
                    "m2_ma": _max("m2_ma"),
                    "z_ma": _max("z_ma"),
                    "laser_pct": round(max(float(x["laser_pct"] or 0.0) for x in chunk), 1),
                    "fan_on": any(bool(x["fan_on"]) for x in chunk),
                    "state": chunk[-1]["state"],
                }
            )
        return out

    def query_iot_summary(self, device_id: str | None = None, *, now_ts: float | None = None) -> dict[str, Any]:
        now = float(now_ts if now_ts is not None else time.time())
        lt = time.localtime(now)
        day_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        week_start = day_start - 6 * 86400.0
        since_24h = now - 86400.0
        did = str(device_id or "").strip()

        with self._lock, self._connect() as conn:
            # 1. 今日与近 7 天订单统计
            ord_clause = " WHERE device_id = ?" if did else ""
            ord_params: list[Any] = [did] if did else []
            all_orders = conn.execute(
                f"SELECT status, created_at FROM orders{ord_clause}",
                ord_params,
            ).fetchall()

            today_total = 0
            today_completed = 0
            week_total = 0
            week_completed = 0
            week_finished = 0
            # 近 7 天每日统计（日期字符串 -> {date, total, completed}）
            day_buckets: dict[str, dict[str, Any]] = {}
            day_keys: list[str] = []
            for d_off in range(6, -1, -1):
                ds = time.strftime("%m-%d", time.localtime(day_start - d_off * 86400.0))
                day_keys.append(ds)
                day_buckets[ds] = {"date": ds, "total": 0, "completed": 0, "approved": 0}

            for r in all_orders:
                cts = float(r["created_at"] or 0.0)
                st = str(r["status"] or "")
                if cts >= day_start:
                    today_total += 1
                    if st == "completed":
                        today_completed += 1
                if cts >= week_start:
                    week_total += 1
                    if st == "completed":
                        week_completed += 1
                    if st in ("completed", "approved", "printing", "rejected", "aborted"):
                        week_finished += 1
                    dk = time.strftime("%m-%d", time.localtime(cts))
                    if dk in day_buckets:
                        day_buckets[dk]["total"] += 1
                        if st == "completed":
                            day_buckets[dk]["completed"] += 1
                        if st in ("approved", "printing", "completed"):
                            day_buckets[dk]["approved"] += 1

            completion_rate = round((week_completed / week_total) * 100.0, 1) if week_total > 0 else 100.0

            # 2. 告警事件统计（近 24 小时与未确认数）
            ev_clause = " AND device_id = ?" if did else ""
            ev_params: list[Any] = [since_24h] + ([did] if did else [])
            ev_24h = conn.execute(
                f"SELECT COUNT(1) AS cnt FROM device_events WHERE ts >= ? AND severity IN ('warn', 'critical'){ev_clause}",
                ev_params,
            ).fetchone()
            alarm_24h = int(ev_24h["cnt"]) if ev_24h else 0
            unacked = self.count_unacked_events(device_id=did or None)

            # 3. 累计激光工时与时序覆盖估算在线率（基于 24h 活跃分钟桶）
            if did:
                dev_row = conn.execute("SELECT total_laser_sec, online FROM devices WHERE device_id = ?", (did,)).fetchone()
                total_laser_sec = float(dev_row["total_laser_sec"]) if dev_row else 0.0
                ts_rows = conn.execute(
                    "SELECT ts FROM telemetry_series WHERE device_id = ? AND ts >= ? ORDER BY ts ASC",
                    (did, since_24h),
                ).fetchall()
            else:
                dev_row = conn.execute("SELECT SUM(total_laser_sec) AS s FROM devices").fetchone()
                total_laser_sec = float(dev_row["s"] or 0.0) if dev_row else 0.0
                ts_rows = conn.execute(
                    "SELECT ts FROM telemetry_series WHERE ts >= ? ORDER BY ts ASC",
                    (since_24h,),
                ).fetchall()

            if ts_rows:
                first_ts = float(ts_rows[0]["ts"])
                span_min = max(1.0, (now - first_ts) / 60.0)
                active_mins = len({int(float(r["ts"]) // 60) for r in ts_rows})
                online_rate_24h = round(min(100.0, (active_mins / span_min) * 100.0), 1)
            else:
                online_rate_24h = 0.0

        return {
            "device_id": did,
            "today_orders": today_total,
            "today_completed": today_completed,
            "week_orders": week_total,
            "week_completed": week_completed,
            "completion_rate_pct": completion_rate,
            "daily_orders": [day_buckets[k] for k in day_keys],
            "alarm_24h": alarm_24h,
            "unacked_events": unacked,
            "total_laser_sec": round(total_laser_sec, 1),
            "total_laser_hours": round(total_laser_sec / 3600.0, 3),
            "total_energy_wh": round((total_laser_sec / 3600.0) * 40.0, 2),
            "online_rate_24h_pct": online_rate_24h,
            "series_points_24h": len(ts_rows),
        }

    # ==================== 云端固件仓库与远程 FOTA 任务 (M4) ====================

    def update_device_fw_version(self, device_id: str, fw_version: str) -> None:
        did = str(device_id or "").strip()
        fw = str(fw_version or "").strip()[:48]
        if not did or not fw:
            return
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute("SELECT 1 FROM devices WHERE device_id = ?", (did,)).fetchone()
            if cur is None:
                conn.execute(
                    "INSERT INTO devices(device_id, name, fw_version, online, last_seen, created_at) VALUES(?, ?, ?, 1, ?, ?)",
                    (did, did, fw, now, now),
                )
            else:
                conn.execute("UPDATE devices SET fw_version = ?, last_seen = ? WHERE device_id = ?", (fw, now, did))
            conn.commit()

    @staticmethod
    def _row_to_firmware(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "version": row["version"],
            "filename": row["filename"],
            "stored_name": row["stored_name"],
            "size_bytes": int(row["size_bytes"]),
            "sha256": row["sha256"],
            "notes": row["notes"],
            "uploaded_by": row["uploaded_by"],
            "created_at": float(row["created_at"]),
            "created_str": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["created_at"])),
        }

    def create_firmware_release(
        self,
        *,
        version: str,
        filename: str,
        stored_name: str,
        size_bytes: int,
        sha256: str,
        notes: str = "",
        uploaded_by: str = "",
    ) -> dict[str, Any]:
        ver = str(version or "").strip()[:48]
        if not ver:
            raise ValueError("固件版本号不能为空")
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO firmware_releases(version, filename, stored_name, size_bytes, sha256, notes, uploaded_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ver,
                    str(filename or "stm32.bin").strip()[:120],
                    str(stored_name or "").strip()[:160],
                    int(size_bytes),
                    str(sha256 or "").lower()[:64],
                    str(notes or "").strip()[:500],
                    str(uploaded_by or "").strip()[:48],
                    now,
                ),
            )
            fw_id = int(cur.lastrowid)
            conn.commit()
        return self.get_firmware_release(fw_id) or {}

    def get_firmware_release(self, fw_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM firmware_releases WHERE id = ?", (int(fw_id),)).fetchone()
        return self._row_to_firmware(row) if row else None

    def get_firmware_release_by_version(self, version: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM firmware_releases WHERE version = ?", (str(version or "").strip(),)).fetchone()
        return self._row_to_firmware(row) if row else None

    def list_firmware_releases(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM firmware_releases ORDER BY created_at DESC, id DESC").fetchall()
        return [self._row_to_firmware(r) for r in rows]

    def delete_firmware_release(self, fw_id: int) -> dict[str, Any] | None:
        existing = self.get_firmware_release(fw_id)
        if not existing:
            return None
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM firmware_releases WHERE id = ?", (int(fw_id),))
            conn.commit()
        return existing

    @staticmethod
    def _row_to_ota_task(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "device_id": row["device_id"],
            "firmware_id": row["firmware_id"],
            "version": row["version"],
            "sha256": row["sha256"],
            "size_bytes": int(row["size_bytes"]),
            "status": row["status"],
            "progress": int(row["progress"] or 0),
            "message": row["message"],
            "prev_fw_version": row["prev_fw_version"],
            "new_fw_version": row["new_fw_version"],
            "initiated_by": row["initiated_by"],
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
            "created_str": time.strftime("%m-%d %H:%M:%S", time.localtime(row["created_at"])),
            "updated_str": time.strftime("%H:%M:%S", time.localtime(row["updated_at"])),
        }

    def has_active_ota_task(self, device_id: str, *, stale_sec: float = 300.0) -> bool:
        did = str(device_id or "").strip()
        cutoff = time.time() - max(30.0, float(stale_sec))
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM ota_tasks
                WHERE device_id = ?
                  AND status IN ('pending', 'downloading', 'verifying', 'flashing', 'rebooting')
                  AND updated_at >= ?
                LIMIT 1
                """,
                (did, cutoff),
            ).fetchone()
        return row is not None

    def has_active_ota_for_firmware(self, fw_id: int, *, stale_sec: float = 300.0) -> bool:
        cutoff = time.time() - max(30.0, float(stale_sec))
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM ota_tasks
                WHERE firmware_id = ?
                  AND status IN ('pending', 'downloading', 'verifying', 'flashing', 'rebooting')
                  AND updated_at >= ?
                LIMIT 1
                """,
                (int(fw_id), cutoff),
            ).fetchone()
        return row is not None

    def create_ota_task(
        self,
        *,
        device_id: str,
        firmware_id: int | None,
        version: str,
        sha256: str,
        size_bytes: int,
        prev_fw_version: str = "",
        initiated_by: str = "",
        message: str = "已创建远程 FOTA 任务，正在下发指令…",
    ) -> dict[str, Any]:
        now = time.time()
        tid = f"OTA-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}-{secrets.token_hex(3).upper()}"
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ota_tasks(
                    task_id, device_id, firmware_id, version, sha256, size_bytes,
                    status, progress, message, prev_fw_version, new_fw_version,
                    initiated_by, created_at, updated_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, '', ?, ?, ?, NULL)
                """,
                (
                    tid,
                    str(device_id or "").strip()[:64],
                    int(firmware_id) if firmware_id is not None else None,
                    str(version or "").strip()[:48],
                    str(sha256 or "").lower()[:64],
                    int(size_bytes),
                    str(message or "")[:400],
                    str(prev_fw_version or "").strip()[:48],
                    str(initiated_by or "").strip()[:48],
                    now,
                    now,
                ),
            )
            conn.commit()
        return self.get_ota_task(tid) or {}

    def get_ota_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM ota_tasks WHERE task_id = ?", (str(task_id or "").strip(),)).fetchone()
        return self._row_to_ota_task(row) if row else None

    def list_ota_tasks(self, *, device_id: str | None = None, limit: int = 40) -> list[dict[str, Any]]:
        did = str(device_id or "").strip()
        cap = max(1, min(100, int(limit or 40)))
        with self._lock, self._connect() as conn:
            if did:
                rows = conn.execute(
                    "SELECT * FROM ota_tasks WHERE device_id = ? ORDER BY created_at DESC LIMIT ?",
                    (did, cap),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM ota_tasks ORDER BY created_at DESC LIMIT ?",
                    (cap,),
                ).fetchall()
        return [self._row_to_ota_task(r) for r in rows]

    def update_ota_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        progress: int | None = None,
        message: str | None = None,
        new_fw_version: str | None = None,
        finished: bool = False,
    ) -> dict[str, Any] | None:
        tid = str(task_id or "").strip()
        if not tid:
            return None
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute("SELECT * FROM ota_tasks WHERE task_id = ?", (tid,)).fetchone()
            if not cur:
                return None
            next_status = str(status or cur["status"]).strip().lower()[:24]
            next_prog = int(cur["progress"] or 0) if progress is None else max(0, min(100, int(progress)))
            next_msg = cur["message"] if message is None else str(message)[:400]
            next_new_fw = cur["new_fw_version"] if new_fw_version is None else str(new_fw_version).strip()[:48]
            next_fin = now if (finished or next_status in ("success", "failed", "rejected")) else cur["finished_at"]
            conn.execute(
                """
                UPDATE ota_tasks
                SET status = ?, progress = ?, message = ?, new_fw_version = ?, updated_at = ?, finished_at = ?
                WHERE task_id = ?
                """,
                (next_status, next_prog, next_msg, next_new_fw, now, next_fin, tid),
            )
            conn.commit()
        return self.get_ota_task(tid)

    # ==================== KV 配置与审计日志 ====================

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value_json FROM kv_config WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value_json"])
        except ValueError:
            return default

    def set_kv(self, key: str, value: Any) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_config(key, value_json, updated_at) VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), time.time()),
            )
            conn.commit()

    def append_log(self, level: str, actor: str, message: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_logs(ts, level, actor, message) VALUES(?, ?, ?, ?)",
                (time.time(), level.upper()[:8], actor[:40], message[:400]),
            )
            conn.execute(
                "DELETE FROM audit_logs WHERE id NOT IN (SELECT id FROM audit_logs ORDER BY id DESC LIMIT 200)"
            )
            conn.commit()

    def list_logs(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, level, actor, message FROM audit_logs ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        out = []
        for r in reversed(rows):
            out.append(
                {
                    "ts": time.strftime("%H:%M:%S", time.localtime(r["ts"])),
                    "level": r["level"],
                    "actor": r["actor"],
                    "msg": f"[{r['actor']}] {r['message']}" if r["actor"] else r["message"],
                }
            )
        return out

    def get_storage_stats(self) -> dict[str, Any]:
        """返回 SQLite 主库、WAL/SHM 体积与核心业务表真实行数（供云端运维监控台展示）。"""
        def _fsize(p: Path) -> int:
            try:
                return int(p.stat().st_size) if p.is_file() else 0
            except OSError:
                return 0

        db_b = _fsize(self.db_path)
        wal_b = _fsize(Path(f"{self.db_path}-wal"))
        shm_b = _fsize(Path(f"{self.db_path}-shm"))
        tables: dict[str, int] = {}
        with self._lock, self._connect() as conn:
            for tbl in ("users", "orders", "devices", "device_events", "telemetry_series", "audit_logs", "firmware_releases"):
                try:
                    row = conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()
                    tables[tbl] = int(row["c"]) if row else 0
                except sqlite3.Error:
                    tables[tbl] = 0
        tot = db_b + wal_b + shm_b
        return {
            "db_kb": round(db_b / 1024.0, 1),
            "wal_kb": round(wal_b / 1024.0, 1),
            "shm_kb": round(shm_b / 1024.0, 1),
            "total_mb": round(tot / (1024.0 * 1024.0), 2),
            "tables": tables,
        }

    def wal_checkpoint(self) -> dict[str, Any]:
        """执行 SQLite WAL 截断落盘整理（零停机安全归档 WAL 日志）。"""
        wal_path = Path(f"{self.db_path}-wal")
        before_b = int(wal_path.stat().st_size) if wal_path.is_file() else 0
        with self._lock, self._connect() as conn:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            busy = int(row[0]) if row else 0
            log_frames = int(row[1]) if row else 0
            ckpt_frames = int(row[2]) if row else 0
        after_b = int(wal_path.stat().st_size) if wal_path.is_file() else 0
        return {
            "busy": busy,
            "log_frames": log_frames,
            "checkpointed_frames": ckpt_frames,
            "wal_before_bytes": before_b,
            "wal_after_bytes": after_b,
        }

    def quick_check(self) -> tuple[bool, str]:
        """执行 SQLite PRAGMA quick_check 完整性校验。"""
        try:
            with self._lock, self._connect() as conn:
                row = conn.execute("PRAGMA quick_check").fetchone()
                val = str(row[0]) if row else "unknown"
                return (val.lower() == "ok"), val
        except sqlite3.Error as exc:
            return False, str(exc)
