"""MT-Laser 云端远程控制与订单审核服务端（aiohttp + SQLite + 严格 RBAC）。

职责：
  1. 统一登录认证（PBKDF2-SHA256 口令哈希 + HttpOnly 会话 Cookie + Bearer Token）。
  2. 严格权限隔离：
     - 普通用户 (role='user')：仅可查看设备状态与实时摄像头、在 2D 画布排版并提交打印订单、查看/撤回本人订单；
       调用任意硬件操控、围栏修改、指令下发或订单审核接口一律后端拦截返回 HTTP 403。
     - 管理员 (role='admin')：拥有设备全部控制权、上游 RDK 桥接配置与用户订单审核（批准打印/入队/驳回）。
  3. 实时设备桥接与内置高保真状态机：
     - 管理员可在后台配置上游 RDK X5 端点（URL + Token），启用后自动转发实机状态、控制指令与 MJPEG 摄像头流；
     - 未连接实机时由云端仿真状态机驱动，保障公网演示、订单审核入队与打印进度追踪闭环稳定运行。
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db import WebDatabase
import web_slicer

SESSION_COOKIE_NAME = "mt_laser_session"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


class CloudVirtualDevice:
    """云端内置设备状态机（未配置实机 RDK 上游时提供与 RDK 完全一致的数据结构与任务仿真）。"""

    def __init__(self, db: WebDatabase):
        self.db = db
        self.device_id = "MT_LP_F407VG_01"
        self.x = 140.0
        self.y = 90.0
        self.z_mm = -53.0
        self.speed = 0.0
        self.state = "IDLE"
        self.xh = True
        self.yh = True
        self.zh = True
        self.fan_on = False
        self.aim_on = False
        self.laser_pm = 0
        self.temp_c = 23.4

        saved_reg = db.get_kv("region_polygon")
        if saved_reg is None:
            self.region_polygon: list[list[float]] | None = [[15.0, 15.0], [245.0, 15.0], [245.0, 165.0], [15.0, 165.0]]
        else:
            self.region_polygon = saved_reg or None

        self.height_state: dict[str, Any] = {
            "mode": "manual_thickness",
            "z_bed_mm": -56.0,
            "focal_offset_mm": 0.0,
            "z_focus_mm": -53.0,
        }

        self.queued: list[dict[str, Any]] = []
        self.history: list[dict[str, Any]] = [
            {
                "job_id": "hist_init_grid",
                "name": "40W测试网格.mtjob",
                "status": "completed",
                "total_raster_rows": 210,
                "total_segments": 96,
            }
        ]
        self.active_job: dict[str, Any] | None = None
        self._active_order_id: str = ""
        self._job_started_at: float = 0.0
        self._job_duration_s: float = 30.0
        self._job_elapsed_s: float = 0.0
        self._job_paused: bool = False
        self._last_tick: float = time.monotonic()

    def _tick(self) -> None:
        now = time.monotonic()
        dt = _clamp(now - self._last_tick, 0.0, 1.0)
        self._last_tick = now

        if self.active_job and not self._job_paused and self.state != "ESTOP":
            self._job_elapsed_s += dt
            ratio = _clamp(self._job_elapsed_s / max(1.0, self._job_duration_s), 0.0, 1.0)
            self.x = round(_clamp(140.0 + 52.0 * math.cos(self._job_elapsed_s * 1.4), 18.0, 240.0), 1)
            self.y = round(_clamp(90.0 + 36.0 * math.sin(self._job_elapsed_s * 1.1), 18.0, 160.0), 1)
            self.speed = 40.0
            self.state = "RUN"
            self.laser_pm = 420
            self.temp_c = round(_clamp(self.temp_c + (28.5 - self.temp_c) * dt * 0.25, 22.0, 42.0), 1)
            self.active_job["progress_pct"] = round(ratio * 100.0, 1)
            self.active_job["elapsed_s"] = int(self._job_elapsed_s)
            self.active_job["remaining_s"] = max(0, int(self._job_duration_s - self._job_elapsed_s))
            self.active_job["message"] = f"正在激光雕刻 ({int(round(ratio * 100))}%)"

            if ratio >= 1.0:
                finished = {
                    "job_id": self.active_job["job_id"],
                    "name": self.active_job["job_name"],
                    "status": "completed",
                    "total_raster_rows": self.active_job.get("total_raster_rows", 0),
                    "total_segments": self.active_job.get("total_segments", 0),
                }
                self.history.insert(0, finished)
                self.history = self.history[:40]
                if self._active_order_id:
                    self.db.update_order_status(self._active_order_id, status="completed")
                self.db.append_log("INFO", "device", f"打印任务完成：{finished['name']}")
                self.active_job = None
                self._active_order_id = ""
                self.state = "IDLE"
                self.speed = 0.0
                self.laser_pm = 50 if self.aim_on else 0
        else:
            self.temp_c = round(_clamp(self.temp_c + (23.4 - self.temp_c) * dt * 0.2, 20.0, 45.0), 1)
            if not self.active_job and self.state not in ("ESTOP",):
                self.speed = 0.0
                self.laser_pm = 50 if self.aim_on else 0

    def snapshot(self) -> dict[str, Any]:
        self._tick()
        if self.active_job:
            streamer = {
                "status": "paused" if self._job_paused else "running",
                "job_id": self.active_job["job_id"],
                "job_name": self.active_job["job_name"],
                "message": "已暂停" if self._job_paused else self.active_job.get("message", "加工中"),
                "progress_pct": self.active_job.get("progress_pct", 0.0),
                "elapsed_s": self.active_job.get("elapsed_s", 0),
                "remaining_s": self.active_job.get("remaining_s", 0),
            }
        else:
            streamer = {"status": "idle", "job_id": "", "job_name": "", "message": "等待队列任务", "progress_pct": 0.0}

        return {
            "device_id": self.device_id,
            "source": "cloud_sim",
            "device": {
                "connection": "ready",
                "device_id": self.device_id,
                "telemetry": {
                    "X": f"{self.x:.1f}",
                    "Y": f"{self.y:.1f}",
                    "ZM": f"{self.z_mm:.2f}",
                    "SPD": f"{self.speed:.1f}",
                    "TEMP": f"{self.temp_c:.1f}",
                    "LASER": str(self.laser_pm),
                    "FAN": "1" if self.fan_on else "0",
                    "AIM": "1" if self.aim_on else "0",
                    "XH": "1" if self.xh else "0",
                    "YH": "1" if self.yh else "0",
                    "ZH": "1" if self.zh else "0",
                    "LX": "1" if self.x <= 0.05 else "0",
                    "LY": "1" if self.y <= 0.05 else "0",
                    "ST": self.state,
                },
            },
            "calibration": {
                "height": dict(self.height_state),
                "region": {
                    "enabled": bool(self.region_polygon and len(self.region_polygon) >= 3),
                    "polygon": self.region_polygon,
                },
            },
            "queue": {
                "active": {"job_id": self.active_job["job_id"]} if self.active_job else None,
                "streamer": streamer,
                "queued": list(self.queued),
                "history": list(self.history),
            },
        }

    def enqueue_job(
        self,
        *,
        name: str,
        raster_rows: int = 0,
        vector_segs: int = 0,
        auto_start: bool = False,
        order_id: str = "",
    ) -> dict[str, Any]:
        jid = f"job_{secrets.token_hex(4)}"
        item = {
            "job_id": jid,
            "name": name,
            "status": "queued",
            "total_raster_rows": int(raster_rows),
            "total_segments": int(vector_segs),
            "order_id": order_id,
        }
        self.queued.insert(0, item)
        started = False
        if auto_start and self.active_job is None and self.state != "ESTOP":
            started = self.start_job(jid)
        return {"ok": True, "job_id": jid, "name": name, "auto_started": started}

    def start_job(self, job_id: str) -> bool:
        if self.state == "ESTOP":
            return False
        idx = next((i for i, j in enumerate(self.queued) if j["job_id"] == job_id), -1)
        if idx >= 0:
            item = self.queued.pop(idx)
        else:
            item = next((j for j in self.history if j["job_id"] == job_id), None)
            if not item:
                return False
        self.active_job = {
            "job_id": item["job_id"],
            "job_name": item["name"],
            "progress_pct": 1.0,
            "elapsed_s": 0,
            "remaining_s": 28,
            "message": "正在激光雕刻 (1%)",
            "total_raster_rows": item.get("total_raster_rows", 0),
            "total_segments": item.get("total_segments", 0),
        }
        self._active_order_id = str(item.get("order_id") or "")
        if self._active_order_id:
            self.db.update_order_status(self._active_order_id, status="printing", job_id=item["job_id"])
        self._job_elapsed_s = 0.0
        self._job_duration_s = 28.0
        self._job_paused = False
        self.state = "RUN"
        return True

    def job_action(self, job_id: str, action: str) -> dict[str, Any]:
        if action == "start":
            ok = self.start_job(job_id)
            return {"ok": ok}
        if action == "requeue":
            item = next((j for j in self.history if j["job_id"] == job_id), None)
            if not item:
                return {"ok": False, "error": "任务不存在"}
            new_j = dict(item)
            new_j["job_id"] = f"job_{secrets.token_hex(4)}"
            new_j["status"] = "queued"
            self.queued.insert(0, new_j)
            return {"ok": True, "job_id": new_j["job_id"]}
        if action == "pause" and self.active_job:
            self._job_paused = True
            self.state = "PAUSED"
            self.laser_pm = 0
            return {"ok": True}
        if action == "resume" and self.active_job:
            self._job_paused = False
            self.state = "RUN"
            return {"ok": True}
        if action in ("abort", "stop") and self.active_job:
            aborted = {
                "job_id": self.active_job["job_id"],
                "name": self.active_job["job_name"],
                "status": "aborted",
                "total_raster_rows": self.active_job.get("total_raster_rows", 0),
                "total_segments": self.active_job.get("total_segments", 0),
            }
            self.history.insert(0, aborted)
            if self._active_order_id:
                self.db.update_order_status(self._active_order_id, status="aborted")
            self.active_job = None
            self._active_order_id = ""
            self._job_paused = False
            self.laser_pm = 0
            if self.state != "ESTOP":
                self.state = "IDLE"
            return {"ok": True}
        return {"ok": True}

    def jog(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "estop":
            self.state = "ESTOP"
            self.laser_pm = 0
            self.aim_on = False
            self.speed = 0.0
            if self.active_job:
                self.job_action(self.active_job["job_id"], "abort")
            return {"ok": True}
        if action == "unlock":
            if self.state == "ESTOP":
                self.state = "IDLE"
            return {"ok": True}
        if action == "stop":
            self.speed = 0.0
            if self.state != "ESTOP":
                self.state = "IDLE"
            return {"ok": True}
        if self.state == "ESTOP":
            return {"ok": False, "error": "设备处于急停锁存状态，请先解锁"}
        if action == "step":
            self.x = round(_clamp(self.x + float(payload.get("dx", 0.0)), 0.0, 280.0), 1)
            self.y = round(_clamp(self.y + float(payload.get("dy", 0.0)), 0.0, 180.0), 1)
            return {"ok": True}
        if action == "goto":
            self.x = round(_clamp(float(payload.get("x", self.x)), 0.0, 280.0), 1)
            self.y = round(_clamp(float(payload.get("y", self.y)), 0.0, 180.0), 1)
            return {"ok": True}
        if action == "z_step":
            self.z_mm = round(_clamp(self.z_mm + float(payload.get("dz_mm", 0.0)), -56.0, 0.0), 2)
            return {"ok": True}
        if action == "z_goto":
            self.z_mm = round(_clamp(float(payload.get("z_mm", self.z_mm)), -56.0, 0.0), 2)
            return {"ok": True}
        if action in ("home_all", "home_xy", "home_z"):
            if action in ("home_all", "home_xy"):
                self.x = 0.0
                self.y = 0.0
                self.xh = True
                self.yh = True
            if action in ("home_all", "home_z"):
                self.z_mm = 0.0
                self.zh = True
            return {"ok": True}
        if action == "fan":
            self.fan_on = bool(payload.get("enabled", False))
            return {"ok": True}
        if action == "laser":
            pm = int(_clamp(float(payload.get("permille", 0)), 0, 100))
            self.aim_on = pm > 0
            self.laser_pm = pm
            return {"ok": True}
        return {"ok": True}

    def cal_height(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        if action == "set_bed":
            self.height_state["z_bed_mm"] = -56.0
            self.height_state["focal_offset_mm"] = 0.0
        elif action == "latch_current":
            self.height_state["z_focus_mm"] = self.z_mm
        elif action == "set_thickness":
            th = _clamp(float(payload.get("thickness_mm", 3.0)), 0.0, 56.0)
            self.height_state["z_focus_mm"] = round(_clamp(-56.0 + th, -56.0, 0.0), 2)
        return {"ok": True, "height": dict(self.height_state)}

    def set_region(self, points: list[list[float]] | None) -> dict[str, Any]:
        if not points or len(points) < 3:
            self.region_polygon = None
        else:
            self.region_polygon = [[round(_clamp(p[0], 0.0, 280.0), 1), round(_clamp(p[1], 0.0, 180.0), 1)] for p in points]
        self.db.set_kv("region_polygon", self.region_polygon or [])
        return {"ok": True, "enabled": bool(self.region_polygon), "polygon": self.region_polygon}


class CloudWebServer:
    """MT-Laser 云端 Web 应用：RBAC 认证、用户下单、管理员审核与设备全权管控。"""

    def __init__(self, *, web_root: Path, db_path: Path, uploads_dir: Path):
        self.web_root = Path(web_root)
        self.uploads_dir = Path(uploads_dir)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.db = WebDatabase(db_path)
        self.vdev = CloudVirtualDevice(self.db)
        self._login_attempts: dict[str, list[float]] = {}
        self._ws_clients: set[tuple[web.WebSocketResponse, dict[str, Any]]] = set()
        self._http_client: ClientSession | None = None

        # RDK X5 主动反向接入桥接状态（出站 WSS 遥测 + 双向 RPC + 按需 MJPEG 帧推送）
        self._bridge_ws: web.WebSocketResponse | None = None
        self._bridge_meta: dict[str, Any] = {}
        self._bridge_status: dict[str, Any] | None = None
        self._bridge_last_seen: float = 0.0
        self._bridge_rpcs: dict[str, asyncio.Future] = {}
        self._camera_viewers: dict[str, str] = {}
        self._camera_frames: dict[str, tuple[bytes, int, float]] = {}
        self._camera_seq: int = 0
        self._camera_event: asyncio.Event | None = None
        self._camera_idle_task: asyncio.Task | None = None
        self._ensure_bridge_token()

    def _ensure_bridge_token(self) -> str:
        tok = self.db.get_kv("bridge_token")
        if not isinstance(tok, str) or len(tok) < 16:
            tok = secrets.token_urlsafe(32)
            self.db.set_kv("bridge_token", tok)
        return tok

    def _get_bridge_token(self) -> str:
        return self._ensure_bridge_token()

    def _bridge_is_online(self) -> bool:
        return (
            self._bridge_ws is not None
            and not self._bridge_ws.closed
            and (time.monotonic() - self._bridge_last_seen) < 15.0
        )

    def _bridge_summary(self) -> dict[str, Any]:
        online = self._bridge_is_online()
        ago = round(max(0.0, time.monotonic() - self._bridge_last_seen), 1) if self._bridge_last_seen else None
        return {
            "online": online,
            "device_id": self._bridge_meta.get("device_id", ""),
            "lan_ip": self._bridge_meta.get("lan_ip", ""),
            "lan_port": self._bridge_meta.get("lan_port", 8090),
            "connected_at": self._bridge_meta.get("connected_at"),
            "last_seen_ago_s": ago,
            "camera_viewers": len(self._camera_viewers),
        }

    async def _send_camera_demand(self) -> None:
        ws = self._bridge_ws
        if ws is None or ws.closed:
            return
        active = len(self._camera_viewers) > 0
        mode = "hd" if any(m == "hd" for m in self._camera_viewers.values()) else "live"
        try:
            await ws.send_json({"type": "camera_demand", "active": active, "mode": mode})
        except Exception:
            pass

    async def _schedule_camera_demand_update(self) -> None:
        if self._camera_idle_task is not None and not self._camera_idle_task.done():
            self._camera_idle_task.cancel()
            self._camera_idle_task = None
        if len(self._camera_viewers) > 0:
            await self._send_camera_demand()
        else:
            async def _delayed_off():
                await asyncio.sleep(3.0)
                if len(self._camera_viewers) == 0:
                    await self._send_camera_demand()
            self._camera_idle_task = asyncio.create_task(_delayed_off())

    async def _bridge_rpc(self, method: str, payload: dict[str, Any], timeout_s: float = 15.0) -> dict[str, Any] | None:
        ws = self._bridge_ws
        if not self._bridge_is_online() or ws is None:
            return None
        req_id = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._bridge_rpcs[req_id] = fut
        try:
            await ws.send_json({"type": "rpc", "id": req_id, "method": method, "payload": payload})
            res = await asyncio.wait_for(fut, timeout=timeout_s)
            return res if isinstance(res, dict) else {"ok": True, "data": res}
        except asyncio.TimeoutError:
            return {"ok": False, "error": f"RDK 桥接指令超时 ({method})", "_status": 504}
        except Exception as exc:
            return {"ok": False, "error": f"RDK 桥接通信异常：{exc}", "_status": 502}
        finally:
            self._bridge_rpcs.pop(req_id, None)

    def _get_upstream_cfg(self) -> dict[str, str]:
        saved = self.db.get_kv("upstream_rdk") or {}
        return {
            "base_url": str(saved.get("base_url") or "").strip().rstrip("/"),
            "token": str(saved.get("token") or "").strip(),
            "camera_url": str(saved.get("camera_url") or "").strip(),
        }

    async def _upstream_json(self, method: str, path: str, payload: dict | None = None, timeout_s: float = 4.0) -> dict | None:
        up = self._get_upstream_cfg()
        if not up["base_url"] or self._http_client is None:
            return None
        headers = {}
        if up["token"]:
            headers["Authorization"] = f"Bearer {up['token']}"
        try:
            async with self._http_client.request(
                method,
                up["base_url"] + path,
                json=payload,
                headers=headers,
                timeout=ClientTimeout(total=timeout_s),
            ) as resp:
                if resp.status >= 400:
                    return None
                return await resp.json()
        except Exception:
            return None

    def _extract_token(self, request: web.Request) -> str | None:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        tok = request.cookies.get(SESSION_COOKIE_NAME)
        if tok:
            return tok.strip()
        qtok = request.query.get("token")
        return qtok.strip() if qtok else None

    def _current_user(self, request: web.Request) -> dict[str, Any] | None:
        return self.db.get_session_user(self._extract_token(request))

    def _require_user(self, request: web.Request) -> dict[str, Any]:
        user = self._current_user(request)
        if not user:
            raise web.HTTPUnauthorized(
                text=json.dumps({"ok": False, "error": "请先登录账号"}, ensure_ascii=False),
                content_type="application/json",
            )
        return user

    def _require_admin(self, request: web.Request) -> dict[str, Any]:
        user = self._require_user(request)
        if user["role"] != "admin":
            self.db.append_log("WARN", user["username"], f"越权拦截：{request.method} {request.path}")
            raise web.HTTPForbidden(
                text=json.dumps({"ok": False, "error": "权限不足：普通用户无权执行设备控制或审核操作"}, ensure_ascii=False),
                content_type="application/json",
            )
        return user

    def _sanitize_status_for_user(self, st: dict[str, Any], user: dict[str, Any]) -> dict[str, Any]:
        out = json.loads(json.dumps(st))
        up = self._get_upstream_cfg()
        bridge_on = self._bridge_is_online()
        out["pending_orders"] = self.db.count_pending_orders() if user["role"] == "admin" else 0
        out["role"] = user["role"]
        out["bridge_online"] = bridge_on
        out["camera_configured"] = bridge_on or bool(up["camera_url"] or up["base_url"])
        return out

    # ==================== 页面路由（带服务端角色门禁） ====================

    async def handle_root(self, request: web.Request) -> web.StreamResponse:
        user = self._current_user(request)
        if user:
            raise web.HTTPFound("/admin.html" if user["role"] == "admin" else "/user.html")
        return web.FileResponse(self.web_root / "index.html")

    async def handle_admin_page(self, request: web.Request) -> web.StreamResponse:
        user = self._current_user(request)
        if not user:
            raise web.HTTPFound("/")
        if user["role"] != "admin":
            raise web.HTTPFound("/user.html")
        return web.FileResponse(self.web_root / "admin.html")

    async def handle_user_page(self, request: web.Request) -> web.StreamResponse:
        user = self._current_user(request)
        if not user:
            raise web.HTTPFound("/")
        return web.FileResponse(self.web_root / "user.html")

    # ==================== 认证接口 ====================

    async def handle_health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "service": "mt-laser-web", "ts": int(time.time())})

    async def handle_login(self, request: web.Request) -> web.Response:
        ip = request.headers.get("CF-Connecting-IP") or request.remote or "unknown"
        now = time.time()
        hist = [t for t in self._login_attempts.get(ip, []) if now - t < 60.0]
        if len(hist) >= 20:
            return web.json_response({"ok": False, "error": "登录尝试过于频繁，请 1 分钟后再试"}, status=429)

        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "请求格式错误"}, status=400)

        username = str(data.get("username") or "").strip()
        password = str(data.get("password") or "")
        user = self.db.authenticate(username, password)
        if not user:
            hist.append(now)
            self._login_attempts[ip] = hist
            self.db.append_log("WARN", username or "anonymous", f"登录失败（来自 {ip}）")
            return web.json_response({"ok": False, "error": "账号或密码错误"}, status=401)

        token = self.db.create_session(user)
        self.db.append_log("INFO", user["username"], f"登录成功（角色：{user['role']}）")
        resp = web.json_response(
            {
                "ok": True,
                "token": token,
                "user": user,
                "redirect": "/admin.html" if user["role"] == "admin" else "/user.html",
            }
        )
        is_https = (request.headers.get("X-Forwarded-Proto", "").lower() == "https") or request.secure
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=7 * 24 * 3600,
            httponly=True,
            samesite="Lax",
            secure=is_https,
            path="/",
        )
        return resp

    async def handle_logout(self, request: web.Request) -> web.Response:
        tok = self._extract_token(request)
        user = self.db.get_session_user(tok)
        if user:
            self.db.append_log("INFO", user["username"], "主动退出登录")
        self.db.delete_session(tok)
        resp = web.json_response({"ok": True})
        resp.del_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    async def handle_me(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        return web.json_response(
            {
                "ok": True,
                "user": {
                    "username": user["username"],
                    "role": user["role"],
                    "display_name": user["display_name"],
                },
                "pending_orders": self.db.count_pending_orders() if user["role"] == "admin" else 0,
            }
        )

    # ==================== 设备状态与摄像头（所有登录用户只读可见） ====================

    async def _fetch_live_status(self) -> dict[str, Any]:
        if self._bridge_is_online() and isinstance(self._bridge_status, dict):
            snap = json.loads(json.dumps(self._bridge_status))
            snap["source"] = "rdk_bridge"
            if self._bridge_meta.get("device_id"):
                snap.setdefault("device_id", self._bridge_meta["device_id"])
            return snap
        up = await self._upstream_json("GET", "/api/v1/device/status", timeout_s=2.5)
        if isinstance(up, dict) and "device" in up:
            up["source"] = "rdk_upstream"
            return up
        return self.vdev.snapshot()

    async def handle_device_status(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        st = await self._fetch_live_status()
        return web.json_response(self._sanitize_status_for_user(st, user))

    async def handle_ws(self, request: web.Request) -> web.StreamResponse:
        user = self._require_user(request)
        ws = web.WebSocketResponse(heartbeat=25.0)
        await ws.prepare(request)
        entry = (ws, user)
        self._ws_clients.add(entry)
        try:
            st = await self._fetch_live_status()
            await ws.send_json({"type": "status", "data": self._sanitize_status_for_user(st, user)})
            async for msg in ws:
                if msg.type == WSMsgType.TEXT and msg.data == "ping":
                    await ws.send_str("pong")
        finally:
            self._ws_clients.discard(entry)
        return ws

    async def handle_camera_stream(self, request: web.Request) -> web.StreamResponse:
        self._require_user(request)
        mode = request.query.get("mode", "live").lower()
        if mode not in ("live", "hd"):
            mode = "live"

        # 优先使用 RDK 主动桥接实时推送的按需视频流
        if self._bridge_is_online():
            viewer_id = secrets.token_hex(6)
            self._camera_viewers[viewer_id] = mode
            await self._schedule_camera_demand_update()
            resp = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "multipart/x-mixed-replace; boundary=frame",
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "X-Accel-Buffering": "no",
                },
            )
            await resp.prepare(request)
            last_seq = -1
            try:
                while self._bridge_is_online():
                    frame_info = self._camera_frames.get(mode) or self._camera_frames.get("live")
                    if frame_info is not None:
                        jpeg, seq, _ts = frame_info
                        if seq != last_seq and jpeg:
                            last_seq = seq
                            chunk = (
                                b"--frame\r\n"
                                b"Content-Type: image/jpeg\r\n"
                                + f"Content-Length: {len(jpeg)}\r\n\r\n".encode("ascii")
                                + jpeg
                                + b"\r\n"
                            )
                            await resp.write(chunk)
                    ev = self._camera_event
                    if ev is not None:
                        ev.clear()
                        try:
                            await asyncio.wait_for(ev.wait(), timeout=1.0)
                        except asyncio.TimeoutError:
                            pass
                    else:
                        await asyncio.sleep(0.15)
            except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
                pass
            finally:
                self._camera_viewers.pop(viewer_id, None)
                await self._schedule_camera_demand_update()
            return resp

        up = self._get_upstream_cfg()
        target = up["camera_url"] or (f"{up['base_url']}/api/v1/camera/stream" if up["base_url"] else "")
        if not target or self._http_client is None:
            return web.json_response({"ok": False, "error": "上游实机摄像头未接入"}, status=503)

        sep = "&" if "?" in target else "?"
        url = f"{target}{sep}mode={mode}"
        headers = {"Authorization": f"Bearer {up['token']}"} if up["token"] else {}
        try:
            async with self._http_client.get(url, headers=headers, timeout=ClientTimeout(total=None, sock_connect=4.0)) as upstream:
                if upstream.status != 200:
                    return web.json_response({"ok": False, "error": f"摄像头流不可用 ({upstream.status})"}, status=503)
                resp = web.StreamResponse(
                    status=200,
                    headers={
                        "Content-Type": upstream.headers.get("Content-Type", "multipart/x-mixed-replace; boundary=frame"),
                        "Cache-Control": "no-cache, no-store",
                        "X-Accel-Buffering": "no",
                    },
                )
                await resp.prepare(request)
                async for chunk in upstream.content.iter_chunked(8192):
                    await resp.write(chunk)
                return resp
        except Exception:
            return web.json_response({"ok": False, "error": "摄像头视频流连接中断"}, status=503)

    async def handle_camera_snapshot(self, request: web.Request) -> web.StreamResponse:
        self._require_user(request)
        if self._bridge_is_online():
            now = time.monotonic()
            for key in ("hd", "live"):
                fi = self._camera_frames.get(key)
                if fi is not None and (now - fi[2]) < 2.0 and fi[0]:
                    return web.Response(body=fi[0], content_type="image/jpeg")
            res = await self._bridge_rpc("camera_snapshot", {}, timeout_s=6.0)
            payload = (res.get("data") if isinstance(res, dict) and isinstance(res.get("data"), dict) else res) or {}
            if isinstance(res, dict) and res.get("ok") and payload.get("jpeg_b64"):
                try:
                    raw = base64.b64decode(payload["jpeg_b64"])
                    return web.Response(body=raw, content_type="image/jpeg")
                except Exception:
                    pass
            return web.json_response({"ok": False, "error": (res or {}).get("error") or "实机摄像头画面未就绪"}, status=503)

        up = self._get_upstream_cfg()
        if not up["base_url"] or self._http_client is None:
            return web.json_response({"ok": False, "error": "上游实机摄像头未接入"}, status=503)
        headers = {"Authorization": f"Bearer {up['token']}"} if up["token"] else {}
        try:
            async with self._http_client.get(
                up["base_url"] + "/api/v1/camera/snapshot",
                headers=headers,
                timeout=ClientTimeout(total=5.0),
            ) as upstream:
                if upstream.status != 200:
                    return web.json_response({"ok": False, "error": "抓拍失败"}, status=503)
                raw = await upstream.read()
                return web.Response(body=raw, content_type="image/jpeg")
        except Exception:
            return web.json_response({"ok": False, "error": "抓拍超时"}, status=503)

    # ==================== RDK X5 主动反向桥接 WSS 通道 ====================

    async def handle_bridge_ws(self, request: web.Request) -> web.StreamResponse:
        tok = None
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
        if not tok:
            tok = request.query.get("token", "").strip()
        expected = self._get_bridge_token()
        if not tok or not secrets.compare_digest(tok, expected):
            return web.json_response({"ok": False, "error": "设备桥接令牌无效"}, status=401)

        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=MAX_UPLOAD_BYTES)
        await ws.prepare(request)

        # 若已有旧连接，先平滑关闭再接管
        old_ws = self._bridge_ws
        self._bridge_ws = ws
        self._bridge_last_seen = time.monotonic()
        self._bridge_meta = {
            "device_id": request.query.get("device_id", "rdk-x5"),
            "lan_ip": request.headers.get("CF-Connecting-IP") or request.remote or "",
            "lan_port": 8090,
            "connected_at": time.time(),
        }
        if old_ws is not None and not old_ws.closed and old_ws is not ws:
            try:
                await old_ws.close()
            except Exception:
                pass
        self.db.append_log("INFO", "rdk-bridge", f"RDK 实机已主动接入云端 ({self._bridge_meta['device_id']})")
        await self._send_camera_demand()

        try:
            async for msg in ws:
                self._bridge_last_seen = time.monotonic()
                if msg.type == WSMsgType.TEXT:
                    try:
                        pkt = json.loads(msg.data)
                    except ValueError:
                        continue
                    ptype = pkt.get("type")
                    if ptype == "hello":
                        self._bridge_meta.update(
                            {
                                "device_id": str(pkt.get("device_id") or self._bridge_meta.get("device_id") or "rdk-x5"),
                                "lan_ip": str(pkt.get("lan_ip") or self._bridge_meta.get("lan_ip") or ""),
                                "lan_port": int(pkt.get("lan_port") or 8090),
                            }
                        )
                        await ws.send_json(
                            {
                                "type": "welcome",
                                "ok": True,
                                "camera_demand": len(self._camera_viewers) > 0,
                                "camera_mode": "hd" if any(m == "hd" for m in self._camera_viewers.values()) else "live",
                            }
                        )
                    elif ptype == "status" and isinstance(pkt.get("data"), dict):
                        self._bridge_status = pkt["data"]
                    elif ptype == "rpc_resp":
                        rid = str(pkt.get("id") or "")
                        fut = self._bridge_rpcs.get(rid)
                        if fut is not None and not fut.done():
                            fut.set_result(pkt)
                    elif ptype == "ping":
                        await ws.send_json({"type": "pong", "ts": time.time()})
                elif msg.type == WSMsgType.BINARY and len(msg.data) > 1:
                    mode_byte = msg.data[0]
                    mode = "hd" if mode_byte == 1 else "live"
                    jpeg = bytes(msg.data[1:])
                    self._camera_seq += 1
                    self._camera_frames[mode] = (jpeg, self._camera_seq, time.monotonic())
                    if self._camera_event is not None:
                        self._camera_event.set()
        finally:
            if self._bridge_ws is ws:
                self._bridge_ws = None
                self._bridge_status = None
                for rid, fut in list(self._bridge_rpcs.items()):
                    if not fut.done():
                        fut.set_result({"ok": False, "error": "RDK 桥接连接已断开", "_status": 503})
                self.db.append_log("WARN", "rdk-bridge", "RDK 实机桥接连接已断开")
        return ws

    # ==================== 打印订单与管理员审核 ====================

    async def handle_orders_list(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        status_filter = request.query.get("status", "all")
        if user["role"] == "admin":
            orders = self.db.list_orders(status=status_filter)
            pending_cnt = self.db.count_pending_orders()
        else:
            orders = self.db.list_orders(username=user["username"], status=status_filter)
            pending_cnt = sum(1 for o in orders if o.get("status") == "pending")
        return web.json_response({"ok": True, "orders": orders, "pending_count": pending_cnt})

    async def handle_order_detail(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        oid = request.match_info["order_id"]
        order = self.db.get_order(oid, include_project=True)
        if not order:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        if user["role"] != "admin" and order["username"] != user["username"]:
            return web.json_response({"ok": False, "error": "无权查看他人订单"}, status=403)
        return web.json_response({"ok": True, "order": order})

    async def handle_order_create(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "订单数据必须是合法 JSON"}, status=400)

        title = str(body.get("title") or body.get("name") or "未命名打印订单").strip()
        material = str(body.get("material") or "3mm 椴木板").strip()
        thickness = _clamp(float(body.get("thickness_mm", 3.0)), 0.0, 56.0)
        z_mode = str(body.get("z_mode") or "manual_thickness")
        notes = str(body.get("notes") or "")
        preview_url = str(body.get("preview_data_url") or "")
        if preview_url and not preview_url.startswith("data:image/"):
            preview_url = ""
        project = body.get("project") if isinstance(body.get("project"), dict) else {}
        objects = project.get("objects") if isinstance(project.get("objects"), list) else []
        obj_cnt = int(body.get("object_count") or len(objects))
        summary = str(body.get("summary_text") or f"{obj_cnt} 个对象 · {material} ({thickness:.1f}mm)")

        if obj_cnt <= 0 and not body.get("attachment_name"):
            return web.json_response({"ok": False, "error": "请先在画布排版或添加至少一个对象再下单"}, status=400)

        order = self.db.create_order(
            username=user["username"],
            title=title,
            material=material,
            thickness_mm=thickness,
            z_mode=z_mode,
            notes=notes,
            object_count=obj_cnt,
            summary_text=summary,
            preview_data_url=preview_url,
            project_json=json.dumps(project, ensure_ascii=False),
            attachment_name=str(body.get("attachment_name") or ""),
        )
        self.db.append_log("INFO", user["username"], f"提交打印订单 {order['order_id']}：{order['title']}（待管理员审核）")
        return web.json_response({"ok": True, "order": order}, status=201)

    async def handle_order_cancel(self, request: web.Request) -> web.Response:
        user = self._require_user(request)
        oid = request.match_info["order_id"]
        order = self.db.get_order(oid, include_project=False)
        if not order:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        if user["role"] != "admin" and order["username"] != user["username"]:
            return web.json_response({"ok": False, "error": "无权撤回他人订单"}, status=403)
        if order["status"] != "pending":
            return web.json_response({"ok": False, "error": "仅待审核状态的订单允许撤回"}, status=409)
        updated = self.db.update_order_status(oid, status="cancelled", review_note="用户已撤回")
        self.db.append_log("INFO", user["username"], f"撤回订单 {oid}")
        return web.json_response({"ok": True, "order": updated})

    async def handle_order_approve(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        oid = request.match_info["order_id"]
        order = self.db.get_order(oid, include_project=True)
        if not order:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        if order["status"] not in ("pending", "rejected"):
            return web.json_response({"ok": False, "error": f"当前状态 ({order['status']}) 不可重复批准"}, status=409)
        try:
            body = await request.json()
        except Exception:
            body = {}
        auto_start = bool(body.get("auto_start", True))
        review_note = str(body.get("review_note") or "审核通过").strip()

        proj = order.get("project") or {}
        summary = proj.get("summary") or {}
        job_name = f"[{order['username']}] {order['title']}"
        if self._bridge_is_online():
            loop = asyncio.get_running_loop()
            reg_snap = (self._bridge_status or {}).get("calibration", {}).get("region") or {}
            reg_poly = reg_snap.get("polygon") if reg_snap.get("enabled") else None
            try:
                mtjob_bytes, full_meta = await loop.run_in_executor(
                    None,
                    lambda: web_slicer.slice_web_project_to_mtjob(
                        proj,
                        name=job_name,
                        material=order["material"],
                        thickness_mm=float(order["thickness_mm"]),
                        z_mode=str(order["z_mode"]),
                        region_polygon=reg_poly,
                        timelapse_enabled=bool(proj.get("timelapse_enabled", False)),
                        timelapse_interval_s=int(proj.get("timelapse_interval_s", 5)),
                    ),
                )
            except Exception as exc:
                return web.json_response({"ok": False, "error": f"云端切片校验失败：{exc}"}, status=422)

            rpc_res = await self._bridge_rpc(
                "job_upload_b64",
                {
                    "data_b64": base64.b64encode(mtjob_bytes).decode("ascii"),
                    "auto_start": auto_start,
                    "timelapse_enabled": bool(proj.get("timelapse_enabled", False)),
                    "timelapse_interval_s": int(proj.get("timelapse_interval_s", 5)),
                },
                timeout_s=30.0,
            )
            if not rpc_res or not rpc_res.get("ok"):
                return web.json_response(
                    {"ok": False, "error": (rpc_res or {}).get("error") or "RDK 实机入队失败"},
                    status=int((rpc_res or {}).get("_status", 422)),
                )
            job_res = rpc_res.get("data") or {"ok": True, "job_id": "", "auto_started": auto_start}
            job_res.setdefault("auto_started", auto_start)
            job_res["slice_meta"] = {
                "total_raster_rows": full_meta.get("total_raster_rows", 0),
                "total_segments": full_meta.get("total_segments", 0),
                "scan_axis": (full_meta.get("raster_cfg") or {}).get("scan_axis", ""),
            }
        else:
            up_res = await self._upstream_json(
                "POST",
                "/api/v1/jobs",
                {**proj, "name": job_name, "auto_start": auto_start},
                timeout_s=5.0,
            )
            if up_res is not None and up_res.get("ok"):
                job_res = up_res
            else:
                job_res = self.vdev.enqueue_job(
                    name=job_name,
                    raster_rows=int(summary.get("rasterCount", 0) or 0),
                    vector_segs=int(summary.get("vectorCount", 0) or 0),
                    auto_start=auto_start,
                    order_id=oid,
                )
        new_status = "printing" if job_res.get("auto_started") else "approved"
        updated = self.db.update_order_status(
            oid,
            status=new_status,
            reviewed_by=admin["username"],
            review_note=review_note,
            job_id=job_res.get("job_id", ""),
        )
        self.db.append_log(
            "INFO",
            admin["username"],
            f"审核通过订单 {oid}（用户 {order['username']}）-> {'已开始打印' if job_res.get('auto_started') else '已入队'}",
        )
        return web.json_response({"ok": True, "order": updated, "job": job_res})

    async def handle_order_reject(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        oid = request.match_info["order_id"]
        order = self.db.get_order(oid, include_project=False)
        if not order:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        if order["status"] != "pending":
            return web.json_response({"ok": False, "error": "仅待审核订单可驳回"}, status=409)
        try:
            body = await request.json()
        except Exception:
            body = {}
        reason = str(body.get("review_note") or "参数或排版不符合安全要求，请调整后重新提交").strip()
        updated = self.db.update_order_status(
            oid,
            status="rejected",
            reviewed_by=admin["username"],
            review_note=reason,
        )
        self.db.append_log("WARN", admin["username"], f"驳回订单 {oid}（用户 {order['username']}）：{reason}")
        return web.json_response({"ok": True, "order": updated})

    async def handle_order_delete(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        oid = request.match_info["order_id"]
        ok = self.db.delete_order(oid)
        if not ok:
            return web.json_response({"ok": False, "error": "订单不存在"}, status=404)
        self.db.append_log("INFO", admin["username"], f"删除订单记录 {oid}")
        return web.json_response({"ok": True, "order_id": oid})

    # ==================== 管理员专属设备控制与配置接口（普通用户一律 403） ====================

    async def _dispatch_admin_rpc(self, method: str, payload: dict[str, Any], up_method: str, up_path: str, fallback_fn):
        if self._bridge_is_online():
            rpc_res = await self._bridge_rpc(method, payload)
            if rpc_res is None:
                return web.json_response({"ok": False, "error": "RDK 桥接已断开"}, status=503)
            if not rpc_res.get("ok"):
                return web.json_response({"ok": False, "error": rpc_res.get("error", "RDK 执行失败")}, status=int(rpc_res.get("_status", 400)))
            return web.json_response(rpc_res.get("data") or {"ok": True})
        up = await self._upstream_json(up_method, up_path, payload)
        res = up if up is not None else fallback_fn()
        return web.json_response(res)

    async def handle_jog(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        action = str(body.get("action") or "")
        lv = "ERROR" if action == "estop" else "INFO"
        self.db.append_log(lv, admin["username"], f"设备控制：{action}")
        return await self._dispatch_admin_rpc("jog", body, "POST", "/api/v1/control/jog", lambda: self.vdev.jog(action, body))

    async def handle_cal_height(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        action = str(body.get("action") or "")
        self.db.append_log("INFO", admin["username"], f"定料高标定：{action}")
        return await self._dispatch_admin_rpc("cal_height", body, "POST", "/api/v1/calibration/height", lambda: self.vdev.cal_height(action, body))

    async def handle_cal_region_get(self, request: web.Request) -> web.Response:
        self._require_user(request)
        if self._bridge_is_online() and isinstance(self._bridge_status, dict):
            cal = self._bridge_status.get("calibration") or {}
            return web.json_response({"ok": True, "region": cal.get("region") or {"enabled": False, "polygon": None}})
        up = await self._upstream_json("GET", "/api/v1/calibration/region")
        if up is not None:
            return web.json_response(up)
        return web.json_response(
            {"ok": True, "region": {"enabled": bool(self.vdev.region_polygon), "polygon": self.vdev.region_polygon}}
        )

    async def handle_cal_region_put(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        self.db.append_log("INFO", admin["username"], "更新打印板安全围栏范围")
        return await self._dispatch_admin_rpc(
            "cal_region_put", body, "PUT", "/api/v1/calibration/region", lambda: self.vdev.set_region(body.get("points"))
        )

    async def handle_cal_region_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        action = str(body.get("action") or "")
        self.db.append_log("INFO", admin["username"], f"围栏操作：{action}")
        return await self._dispatch_admin_rpc(
            "cal_region_post",
            body,
            "POST",
            "/api/v1/calibration/region",
            lambda: self.vdev.set_region(None) if action == "clear_region" else {"ok": True},
        )

    async def handle_jobs_post(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        auto_start = request.query.get("auto_start", "false").lower() == "true"
        tl_en = request.query.get("timelapse_enabled", "false").lower() == "true"
        tl_iv = int(request.query.get("timelapse_interval_s", "5") or 5)
        ctype = request.content_type or ""
        if "json" in ctype:
            body = await request.json()
            auto_start = bool(body.get("auto_start", auto_start))
            if self._bridge_is_online():
                loop = asyncio.get_running_loop()
                reg_snap = (self._bridge_status or {}).get("calibration", {}).get("region") or {}
                reg_poly = reg_snap.get("polygon") if reg_snap.get("enabled") else None
                z_pol = body.get("z_policy") or {}
                try:
                    mtjob_bytes, full_meta = await loop.run_in_executor(
                        None,
                        lambda: web_slicer.slice_web_project_to_mtjob(
                            body,
                            name=str(body.get("name") or "admin_job"),
                            material=str(body.get("material") or "3mm 椴木板"),
                            thickness_mm=float(z_pol.get("thickness_mm", 3.0)),
                            z_mode=str(z_pol.get("mode", "manual_thickness")),
                            region_polygon=reg_poly,
                            timelapse_enabled=bool(body.get("timelapse_enabled", tl_en)),
                            timelapse_interval_s=int(body.get("timelapse_interval_s", tl_iv)),
                        ),
                    )
                except Exception as exc:
                    return web.json_response({"ok": False, "error": f"云端切片校验失败：{exc}"}, status=422)

                rpc_res = await self._bridge_rpc(
                    "job_upload_b64",
                    {
                        "data_b64": base64.b64encode(mtjob_bytes).decode("ascii"),
                        "auto_start": auto_start,
                        "timelapse_enabled": bool(body.get("timelapse_enabled", tl_en)),
                        "timelapse_interval_s": int(body.get("timelapse_interval_s", tl_iv)),
                    },
                    timeout_s=30.0,
                )
                if not rpc_res or not rpc_res.get("ok"):
                    return web.json_response({"ok": False, "error": (rpc_res or {}).get("error") or "RDK 提交任务失败"}, status=int((rpc_res or {}).get("_status", 422)))
                res = rpc_res.get("data") or {"ok": True}
                res["slice_meta"] = {
                    "total_raster_rows": full_meta.get("total_raster_rows", 0),
                    "total_segments": full_meta.get("total_segments", 0),
                    "scan_axis": (full_meta.get("raster_cfg") or {}).get("scan_axis", ""),
                }
            else:
                summary = body.get("summary") or {}
                res = self.vdev.enqueue_job(
                    name=str(body.get("name") or "admin_job.mtjob"),
                    raster_rows=int(summary.get("rasterCount", 0) or 0),
                    vector_segs=int(summary.get("vectorCount", 0) or 0),
                    auto_start=auto_start,
                )
        else:
            raw = await request.read()
            if self._bridge_is_online():
                rpc_res = await self._bridge_rpc(
                    "job_upload_b64",
                    {
                        "data_b64": base64.b64encode(raw).decode("ascii"),
                        "auto_start": auto_start,
                        "timelapse_enabled": tl_en,
                        "timelapse_interval_s": tl_iv,
                    },
                    timeout_s=25.0,
                )
                if not rpc_res or not rpc_res.get("ok"):
                    return web.json_response({"ok": False, "error": (rpc_res or {}).get("error") or "RDK 接收 .mtjob 失败"}, status=int((rpc_res or {}).get("_status", 422)))
                res = rpc_res.get("data") or {"ok": True}
            else:
                fname = f"upload_{int(time.time())}.mtjob"
                (self.uploads_dir / fname).write_bytes(raw)
                res = self.vdev.enqueue_job(name=fname, raster_rows=120, vector_segs=48, auto_start=auto_start)
        self.db.append_log("INFO", admin["username"], f"管理员直接提交任务：{res.get('name', 'job')} (auto_start={auto_start})")
        return web.json_response(res)

    async def handle_job_action(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        jid = request.match_info["job_id"]
        body = await request.json()
        action = str(body.get("action") or "")
        self.db.append_log("INFO", admin["username"], f"任务控制 {jid}：{action}")
        return await self._dispatch_admin_rpc(
            "job_action",
            {"job_id": jid, **body},
            "POST",
            f"/api/v1/jobs/{jid}/action",
            lambda: self.vdev.job_action(jid, action),
        )

    async def handle_raw_command(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        cmd = str(body.get("command") or "").strip().upper()
        self.db.append_log("INFO", admin["username"], f"透传指令：{cmd}")
        if self._bridge_is_online():
            rpc_res = await self._bridge_rpc("raw_cmd", {"command": cmd})
            if not rpc_res or not rpc_res.get("ok"):
                return web.json_response({"ok": False, "error": (rpc_res or {}).get("error") or "指令发送失败"}, status=int((rpc_res or {}).get("_status", 400)))
            return web.json_response(rpc_res.get("data") or {"ok": True, "command": cmd})
        if cmd == "ESTOP":
            res = self.vdev.jog("estop", {})
        elif cmd == "STOP":
            res = self.vdev.jog("stop", {})
        elif cmd.startswith("HOME="):
            res = self.vdev.jog("home_xy", {})
        elif cmd.startswith("GOTO="):
            parts = cmd[5:].split(",")
            res = self.vdev.jog("goto", {"x": float(parts[0]), "y": float(parts[1])}) if len(parts) >= 2 else {"ok": False}
        else:
            res = {"ok": True, "command": cmd}
        return web.json_response(res)

    async def handle_logs_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        return web.json_response({"ok": True, "logs": self.db.list_logs(80)})

    async def handle_admin_users(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        return web.json_response({"ok": True, "users": self.db.list_users()})

    async def handle_admin_upstream_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        up = self._get_upstream_cfg()
        return web.json_response(
            {
                "ok": True,
                "upstream": {
                    "base_url": up["base_url"],
                    "camera_url": up["camera_url"],
                    "has_token": bool(up["token"]),
                },
            }
        )

    async def handle_admin_upstream_put(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        body = await request.json()
        cur = self._get_upstream_cfg()
        next_cfg = {
            "base_url": str(body.get("base_url", cur["base_url"]) or "").strip().rstrip("/"),
            "camera_url": str(body.get("camera_url", cur["camera_url"]) or "").strip(),
            "token": str(body["token"]).strip() if "token" in body and body["token"] is not None else cur["token"],
        }
        self.db.set_kv("upstream_rdk", next_cfg)
        self.db.append_log("INFO", admin["username"], f"更新上游 RDK 桥接地址：{next_cfg['base_url'] or '本地云端仿真'}")
        return web.json_response({"ok": True})

    # ==================== 网页端图像转换 API（登录用户与管理员共用，零硬件控制） ====================

    async def handle_image_vectorize(self, request: web.Request) -> web.Response:
        self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        img_url = str(body.get("image_data_url") or "")
        if not img_url:
            return web.json_response({"ok": False, "error": "缺少待转换图片数据"}, status=400)
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                None,
                lambda: web_slicer.convert_image_vectorize(
                    image_data_url=img_url,
                    width_mm=float(body.get("width_mm", 60.0)),
                    height_mm=float(body.get("height_mm", 60.0)),
                    crop_box=body.get("crop_box"),
                    mode=str(body.get("mode", "centerline")),
                    threshold_mode=str(body.get("threshold_mode", "otsu")),
                    manual_threshold=int(body.get("manual_threshold", 160)),
                    denoise_radius=int(body.get("denoise_radius", 1)),
                    simplify_tol_mm=float(body.get("simplify_tol_mm", 0.10)),
                    prune_spur_mm=float(body.get("prune_spur_mm", 0.6)),
                    invert=bool(body.get("invert", False)),
                ),
            )
            return web.json_response(res)
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"位图转线雕失败：{exc}"}, status=400)

    async def handle_image_cross_hatch(self, request: web.Request) -> web.Response:
        self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        img_url = str(body.get("image_data_url") or "")
        if not img_url:
            return web.json_response({"ok": False, "error": "缺少待转换图片数据"}, status=400)
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                None,
                lambda: web_slicer.convert_image_cross_hatch(
                    image_data_url=img_url,
                    width_mm=float(body.get("width_mm", 60.0)),
                    height_mm=float(body.get("height_mm", 60.0)),
                    crop_box=body.get("crop_box"),
                    base_spacing_mm=float(body.get("base_spacing_mm", 0.30)),
                    levels=int(body.get("levels", 4)),
                    invert=bool(body.get("invert", False)),
                    angles_mode=str(body.get("angles_mode", "cross45")),
                ),
            )
            return web.json_response(res)
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"45°排线转换失败：{exc}"}, status=400)

    async def handle_image_hybrid_comic(self, request: web.Request) -> web.Response:
        self._require_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "无效的 JSON 请求"}, status=400)
        img_url = str(body.get("image_data_url") or "")
        if not img_url:
            return web.json_response({"ok": False, "error": "缺少待转换图片数据"}, status=400)
        loop = asyncio.get_running_loop()
        try:
            res = await loop.run_in_executor(
                None,
                lambda: web_slicer.convert_image_hybrid_comic(
                    image_data_url=img_url,
                    width_mm=float(body.get("width_mm", 60.0)),
                    height_mm=float(body.get("height_mm", 60.0)),
                    crop_box=body.get("crop_box"),
                    outline_threshold=int(body.get("outline_threshold", 95)),
                    outline_mode=str(body.get("outline_mode", "centerline")),
                    fill_mode=str(body.get("fill_mode", "raster")),
                    outline_fade_factor=float(body.get("outline_fade_factor", 0.85)),
                    hatch_spacing_mm=float(body.get("hatch_spacing_mm", 0.30)),
                    hatch_levels=int(body.get("hatch_levels", 4)),
                ),
            )
            return web.json_response(res)
        except Exception as exc:
            return web.json_response({"ok": False, "error": f"先勾后涂转换失败：{exc}"}, status=400)

    async def handle_admin_bridge_get(self, request: web.Request) -> web.Response:
        self._require_admin(request)
        info = self._bridge_summary()
        info["bridge_token"] = self._get_bridge_token()
        return web.json_response({"ok": True, "bridge": info})

    async def handle_admin_bridge_rotate(self, request: web.Request) -> web.Response:
        admin = self._require_admin(request)
        new_tok = secrets.token_urlsafe(32)
        self.db.set_kv("bridge_token", new_tok)
        if self._bridge_ws is not None and not self._bridge_ws.closed:
            try:
                await self._bridge_ws.close()
            except Exception:
                pass
        self.db.append_log("WARN", admin["username"], "已重置 RDK 主动桥接令牌")
        info = self._bridge_summary()
        info["bridge_token"] = new_tok
        return web.json_response({"ok": True, "bridge": info})

    # ==================== 应用生命周期与路由装配 ====================

    async def _on_startup(self, _app: web.Application) -> None:
        self._camera_event = asyncio.Event()
        self._http_client = ClientSession()
        self._broadcast_task = asyncio.create_task(self._ws_broadcast_loop())

    async def _on_cleanup(self, _app: web.Application) -> None:
        if hasattr(self, "_broadcast_task"):
            self._broadcast_task.cancel()
        if self._camera_idle_task is not None:
            self._camera_idle_task.cancel()
        if self._bridge_ws is not None and not self._bridge_ws.closed:
            await self._bridge_ws.close()
        for ws, _u in list(self._ws_clients):
            await ws.close()
        if self._http_client is not None:
            await self._http_client.close()

    async def _ws_broadcast_loop(self) -> None:
        while True:
            await asyncio.sleep(0.5 if self._bridge_is_online() else 1.0)
            if not self._ws_clients:
                continue
            try:
                st = await self._fetch_live_status()
                for ws, user in list(self._ws_clients):
                    if ws.closed:
                        self._ws_clients.discard((ws, user))
                        continue
                    try:
                        await ws.send_json({"type": "status", "data": self._sanitize_status_for_user(st, user)})
                    except Exception:
                        self._ws_clients.discard((ws, user))
            except Exception:
                pass

    def build_app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_UPLOAD_BYTES)
        app.on_startup.append(self._on_startup)
        app.on_cleanup.append(self._on_cleanup)

        # 页面入口与服务端角色守卫
        app.router.add_get("/", self.handle_root)
        app.router.add_get("/index.html", self.handle_root)
        app.router.add_get("/admin.html", self.handle_admin_page)
        app.router.add_get("/user.html", self.handle_user_page)

        # 认证与健康检查
        app.router.add_get("/api/v1/health", self.handle_health)
        app.router.add_post("/api/v1/auth/login", self.handle_login)
        app.router.add_post("/api/v1/auth/logout", self.handle_logout)
        app.router.add_get("/api/v1/auth/me", self.handle_me)

        # 只读遥测与摄像头（已登录用户共用）
        app.router.add_get("/api/v1/device/status", self.handle_device_status)
        app.router.add_get("/api/v1/ws", self.handle_ws)
        app.router.add_get("/api/v1/camera/stream", self.handle_camera_stream)
        app.router.add_get("/api/v1/camera/snapshot", self.handle_camera_snapshot)
        app.router.add_get("/api/v1/calibration/region", self.handle_cal_region_get)

        # 订单下单与管理员审核
        app.router.add_get("/api/v1/orders", self.handle_orders_list)
        app.router.add_post("/api/v1/orders", self.handle_order_create)
        app.router.add_get("/api/v1/orders/{order_id}", self.handle_order_detail)
        app.router.add_post("/api/v1/orders/{order_id}/cancel", self.handle_order_cancel)
        app.router.add_post("/api/v1/orders/{order_id}/approve", self.handle_order_approve)
        app.router.add_post("/api/v1/orders/{order_id}/reject", self.handle_order_reject)
        app.router.add_delete("/api/v1/orders/{order_id}", self.handle_order_delete)

        # 网页端实时图片转换（转线雕 / 45°排线 / 先勾后涂）
        app.router.add_post("/api/v1/image/vectorize", self.handle_image_vectorize)
        app.router.add_post("/api/v1/image/cross_hatch", self.handle_image_cross_hatch)
        app.router.add_post("/api/v1/image/hybrid_comic", self.handle_image_hybrid_comic)

        # RDK X5 主动反向接入桥接 WSS
        app.router.add_get("/api/v1/bridge/ws", self.handle_bridge_ws)

        # 管理员专属设备控制与后台管理接口
        app.router.add_post("/api/v1/control/jog", self.handle_jog)
        app.router.add_post("/api/v1/calibration/height", self.handle_cal_height)
        app.router.add_put("/api/v1/calibration/region", self.handle_cal_region_put)
        app.router.add_post("/api/v1/calibration/region", self.handle_cal_region_post)
        app.router.add_post("/api/v1/jobs", self.handle_jobs_post)
        app.router.add_post("/api/v1/jobs/{job_id}/action", self.handle_job_action)
        app.router.add_post("/api/v1/command", self.handle_raw_command)
        app.router.add_get("/api/v1/logs", self.handle_logs_get)
        app.router.add_get("/api/v1/admin/users", self.handle_admin_users)
        app.router.add_get("/api/v1/admin/upstream", self.handle_admin_upstream_get)
        app.router.add_put("/api/v1/admin/upstream", self.handle_admin_upstream_put)
        app.router.add_get("/api/v1/admin/bridge", self.handle_admin_bridge_get)
        app.router.add_post("/api/v1/admin/bridge/rotate", self.handle_admin_bridge_rotate)

        # 静态资源（仅放行 css 与 js，绝不暴露 server/ 或 tests/）
        app.router.add_static("/css", self.web_root / "css", show_index=False)
        app.router.add_static("/js", self.web_root / "js", show_index=False)
        return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MT-Laser 云端远程控制与订单审核服务端")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8085)
    parser.add_argument("--web-root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--db", default="/var/lib/mt-laser-web/mt_laser.db")
    parser.add_argument("--uploads", default="/var/lib/mt-laser-web/uploads")
    args = parser.parse_args(argv)

    srv = CloudWebServer(
        web_root=Path(args.web_root),
        db_path=Path(args.db),
        uploads_dir=Path(args.uploads),
    )
    web.run_app(srv.build_app(), host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
