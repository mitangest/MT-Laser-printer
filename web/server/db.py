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
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY(username) REFERENCES users(username) ON DELETE CASCADE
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
                """
            )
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

    def create_session(self, user: dict[str, Any], ttl_sec: int = SESSION_TTL_SEC) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            conn.execute(
                "INSERT INTO sessions(token, username, role, created_at, expires_at) VALUES(?, ?, ?, ?, ?)",
                (token, user["username"], user["role"], now, now + ttl_sec),
            )
            conn.commit()
        return token

    def get_session_user(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        now = time.time()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT s.token, s.expires_at, u.username, u.role, u.display_name, u.enabled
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
            return {
                "username": row["username"],
                "role": row["role"],
                "display_name": row["display_name"],
                "token": row["token"],
            }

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
    ) -> dict[str, Any]:
        oid = f"ORD-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2).upper()}"
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO orders(
                    order_id, username, title, material, thickness_mm, z_mode, notes,
                    status, review_note, reviewed_by, reviewed_at, job_id,
                    object_count, summary_text, preview_data_url, project_json,
                    attachment_name, attachment_path, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', '', '', NULL, '', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    oid,
                    username,
                    title.strip() or "未命名打印订单",
                    material.strip() or "3mm 椴木板",
                    float(thickness_mm),
                    z_mode or "manual_thickness",
                    notes.strip()[:500],
                    int(object_count),
                    summary_text.strip()[:300],
                    preview_data_url[:260_000],
                    project_json[:500_000],
                    attachment_name[:120],
                    attachment_path[:260],
                    now,
                    now,
                ),
            )
            conn.commit()
        return self.get_order(oid) or {}

    def _row_to_order(self, row: sqlite3.Row, include_project: bool = False) -> dict[str, Any]:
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
                SET status = ?, review_note = ?, reviewed_by = ?, reviewed_at = ?, job_id = ?, updated_at = ?
                WHERE order_id = ?
                """,
                (status, review_note[:400], next_rev_by, next_rev_at, next_job, now, order_id),
            )
            conn.commit()
        return self.get_order(order_id, include_project=False)

    def delete_order(self, order_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM orders WHERE order_id = ?", (order_id,))
            conn.commit()
            return cur.rowcount > 0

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
