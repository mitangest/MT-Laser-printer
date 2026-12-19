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
                """
            )
            # 兼容既有数据库，平滑补齐 orders.device_id 字段
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            if "device_id" not in cols:
                conn.execute("ALTER TABLE orders ADD COLUMN device_id TEXT NOT NULL DEFAULT ''")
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
        device_id: str = "",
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
                    attachment_name, attachment_path, device_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', '', '', NULL, '', ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    preview_data_url[:400_000],
                    project_json,
                    attachment_name[:120],
                    attachment_path[:260],
                    str(device_id or "").strip()[:64],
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
            "device_id": row["device_id"] if "device_id" in row.keys() else "",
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
