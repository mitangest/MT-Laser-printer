"""RDK X5 边缘端安全远程 FOTA 执行器（Cloud -> RDK -> STM32 双区 Bootloader）。

安全红线与四重前置互锁：
  1. 本地维护锁必须未开启（`not controller.is_local_maintenance_locked()`）；
  2. 不允许并发重入多个 FOTA 任务；
  3. 打印队列无活动/暂停任务（`active is None` 且 `streamer.status == 'idle'`）；
  4. 控制器处于 `ready` 或 `bootloader`、非忙态，且若在 `ready` 态必须 `STATE == IDLE`、
     `ZS == IDLE`、`LASER == 0`、`PR` 非运行态；
  5. 下载后强校验：字节数完全一致 + SHA256 完全一致 + STM32 App 向量表校验（`0x08010000`）+
     刷写前二次安全复检。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .protocol import APP_MAX, validate_image
from .usb_link import Rejected

FOTA_MIN_BYTES = 512


class FotaManager:
    """边缘端 FOTA 调度与安全校验器。"""

    def __init__(
        self,
        hub,
        *,
        server_url_getter: Callable[[], str] | None = None,
        bridge_token_getter: Callable[[], str] | None = None,
        event_emitter: Callable[[dict[str, Any]], None] | None = None,
        downloader: Callable[[str, str, int], bytes] | None = None,
        poll_interval_s: float = 0.15,
        flash_timeout_s: float = 180.0,
    ):
        self.hub = hub
        self._server_url_getter = server_url_getter or (lambda: "")
        self._bridge_token_getter = bridge_token_getter or (lambda: "")
        self._event_emitter = event_emitter
        self._downloader = downloader
        self.poll_interval_s = max(0.02, float(poll_interval_s))
        self.flash_timeout_s = max(5.0, float(flash_timeout_s))

        self._lock = threading.RLock()
        self._active_task: dict[str, Any] | None = None
        self._last_task: dict[str, Any] | None = None
        self._worker: threading.Thread | None = None

    def set_event_emitter(self, emitter: Callable[[dict[str, Any]], None] | None) -> None:
        with self._lock:
            self._event_emitter = emitter

    def safety_status(self) -> dict[str, Any]:
        """只读评估当前设备是否满足远程 FOTA 四重安全前置条件（供状态上报与前端展示）。"""
        try:
            self.check_preconditions(ignore_active_fota=False)
            return {"can_upgrade": True, "code": "ready", "reason": "IDLE 空闲可升级"}
        except PermissionError as exc:
            return {"can_upgrade": False, "code": "maintenance_lock", "reason": str(exc)}
        except Rejected as exc:
            msg = str(exc)
            code = "blocked"
            if "FOTA 任务" in msg:
                code = "fota_active"
            elif "打印" in msg:
                code = "printing"
            elif "激光" in msg:
                code = "laser_on"
            elif "Z 轴" in msg or "正忙" in msg:
                code = "busy"
            elif "告警锁机" in msg or "ESTOP" in msg:
                code = "fault_lock"
            elif "非空闲" in msg:
                code = "not_idle"
            elif "未就绪" in msg:
                code = "offline"
            return {"can_upgrade": False, "code": code, "reason": msg}

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            cur = dict(self._active_task) if self._active_task else None
            last = dict(self._last_task) if self._last_task else None
        safety = self.safety_status()
        return {
            "active": cur is not None,
            "task": cur or last,
            "can_upgrade": bool(safety["can_upgrade"]),
            "block_code": "" if safety["can_upgrade"] else str(safety["code"]),
            "block_reason": "" if safety["can_upgrade"] else str(safety["reason"]),
        }

    def check_preconditions(self, *, ignore_active_fota: bool = False) -> None:
        """执行四重安全前置检查，任意一条不满足即抛 PermissionError / Rejected。"""
        ctrl = getattr(self.hub, "controller", None)
        if ctrl is None:
            raise Rejected("设备控制器未初始化，无法执行远程 FOTA")

        # 1. 本地维护锁
        if hasattr(ctrl, "is_local_maintenance_locked") and ctrl.is_local_maintenance_locked():
            raise PermissionError("设备已开启本地维护锁定，拒绝远程 FOTA 升级")

        # 1.5 突发故障急停锁机态拦截（除纯链路失联外均硬锁）
        if hasattr(self.hub, "get_active_fault_drill"):
            drill = self.hub.get_active_fault_drill()
            if isinstance(drill, dict) and drill.get("active") and str(drill.get("preset") or "") != "link_drop":
                raise Rejected(f"设备处于安全告警锁机态（{drill.get('label') or drill.get('preset') or 'fault'}），禁止执行远程 FOTA")

        # 2. 防并发重入
        if not ignore_active_fota:
            with self._lock:
                if self._active_task is not None:
                    raise Rejected(f"已有正在执行的 FOTA 任务 ({self._active_task.get('task_id')})，请等待完成")

        # 3. 打印队列必须完全空闲
        jq = getattr(self.hub, "job_queue", None)
        if jq is not None:
            jsnap = jq.snapshot() or {}
            streamer = jsnap.get("streamer") if isinstance(jsnap.get("streamer"), dict) else {}
            st_str = str(streamer.get("status") or "idle").lower()
            if jsnap.get("active") is not None or st_str not in ("idle", "", "done", "completed", "aborted", "failed"):
                raise Rejected(f"设备当前存在活动打印任务（{st_str}），禁止执行远程 FOTA")

        # 4. 控制器连接态与 STM32 空闲安全态
        snap = ctrl.snapshot() or {}
        conn = str(snap.get("connection") or "").lower()
        if conn not in ("ready", "bootloader"):
            raise Rejected(f"STM32 未就绪（当前连接态：{conn or 'disconnected'}），无法执行远程 FOTA")
        if snap.get("busy"):
            raise Rejected("STM32 控制器正忙（可能正在回零或升级），请稍后再试")

        if conn == "ready":
            tel = snap.get("telemetry") if isinstance(snap.get("telemetry"), dict) else {}
            state = str(tel.get("STATE") or tel.get("ST") or "").upper()
            zs = str(tel.get("ZS") or "IDLE").upper()
            pr = str(tel.get("PR") or "IDLE").upper()
            try:
                laser_pm = int(float(tel.get("LASER") or 0))
            except (TypeError, ValueError):
                laser_pm = 0
            if state != "IDLE":
                raise Rejected(f"设备当前非空闲态（STATE={state or 'UNKNOWN'}），禁止远程 FOTA")
            if zs not in ("IDLE", ""):
                raise Rejected(f"Z 轴当前正在动作（ZS={zs}），禁止远程 FOTA")
            if laser_pm > 0:
                raise Rejected(f"激光当前处于开启状态（{laser_pm}‰），禁止远程 FOTA")
            if pr not in ("IDLE", "DONE", "ABORT", ""):
                raise Rejected(f"STM32 固件打印状态非空闲（PR={pr}），禁止远程 FOTA")

    def _resolve_download_url(self, payload: dict[str, Any]) -> str:
        url_path = str(payload.get("url_path") or "").strip()
        raw_url = str(payload.get("url") or "").strip()
        base = str(self._server_url_getter() or "").strip().rstrip("/")
        # 优先使用本机已配置的可信云端基址 + 标准桥接下载路径，避免内网回环地址错误并防令牌外泄
        if base and url_path.startswith("/api/v1/bridge/firmware/"):
            return f"{base}{url_path}"
        if raw_url.startswith("http://") or raw_url.startswith("https://"):
            return raw_url
        if base and url_path:
            if not url_path.startswith("/"):
                url_path = "/" + url_path
            return f"{base}{url_path}"
        if base and raw_url:
            if not raw_url.startswith("/"):
                raw_url = "/" + raw_url
            return f"{base}{raw_url}"
        raise ValueError("缺少合法的固件下载地址（url / server_url）")

    def _download_bytes(self, url: str, token: str, max_bytes: int) -> bytes:
        if self._downloader is not None:
            return bytes(self._downloader(url, token, max_bytes))
        headers = {"User-Agent": "MT-Laser-RDK-FOTA/1.0"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=25) as resp:
            if getattr(resp, "status", 200) != 200:
                raise RuntimeError(f"固件下载失败（HTTP {resp.status}）")
            buf = bytearray()
            while True:
                chunk = resp.read(32768)
                if not chunk:
                    break
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError(f"下载固件体积超过上限 {max_bytes} 字节，已中止")
            return bytes(buf)

    def _emit(
        self,
        *,
        event_type: str,
        task_id: str,
        version: str,
        status: str,
        progress: int,
        message: str,
        severity: str = "INFO",
        fw_version: str = "",
    ) -> None:
        with self._lock:
            if self._active_task is not None and self._active_task.get("task_id") == task_id:
                self._active_task.update(
                    {
                        "status": status,
                        "progress": int(progress),
                        "message": message,
                        "updated_at": round(time.time(), 3),
                    }
                )
            emitter = self._event_emitter
        if emitter is None:
            return
        pkt = {
            "event_type": event_type,
            "severity": severity,
            "title": (
                f"远程 FOTA 升级成功：{fw_version or version}"
                if event_type == "ota_complete"
                else (f"远程 FOTA 升级失败：{version}" if event_type == "ota_failed" else f"远程 FOTA 进度：{progress}%")
            ),
            "detail": message,
            "fields": {
                "task_id": task_id,
                "version": version,
                "fw_version": fw_version or version,
                "status": status,
                "progress": max(0, min(100, int(progress))),
                "message": message,
            },
        }
        try:
            emitter(pkt)
        except Exception:
            pass

    def start_upgrade(self, payload: dict[str, Any]) -> dict[str, Any]:
        """受理云端下发的 `ota_upgrade` 服务调用：同步执行四重安全校验并拉起后台升级线程。"""
        task_id = str(payload.get("task_id") or "").strip()
        version = str(payload.get("version") or "").strip()
        sha256 = str(payload.get("sha256") or "").strip().lower()
        try:
            expected_size = int(payload.get("size") or 0)
        except (TypeError, ValueError):
            expected_size = 0

        if not task_id or not version:
            raise ValueError("缺少 task_id 或 version 参数")
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
            raise ValueError("缺少合法的 64 位 SHA256 校验值")
        if not (FOTA_MIN_BYTES <= expected_size <= APP_MAX):
            raise ValueError(f"固件声明大小 {expected_size} B 超出安全范围 ({FOTA_MIN_BYTES}..{APP_MAX} B)")

        download_url = self._resolve_download_url(payload)
        self.check_preconditions(ignore_active_fota=False)

        task_state = {
            "task_id": task_id,
            "version": version,
            "sha256": sha256,
            "size": expected_size,
            "status": "downloading",
            "progress": 5,
            "message": "四重安全互锁检查通过，正在从云端安全下载固件…",
            "started_at": round(time.time(), 3),
            "updated_at": round(time.time(), 3),
        }
        with self._lock:
            self._active_task = dict(task_state)
            worker = threading.Thread(
                target=self._run_upgrade_worker,
                args=(task_id, version, download_url, sha256, expected_size),
                daemon=True,
                name=f"fota-{task_id[-6:]}",
            )
            self._worker = worker
            worker.start()

        return {
            "ok": True,
            "accepted": True,
            "task_id": task_id,
            "version": version,
            "status": "downloading",
            "message": task_state["message"],
        }

    def _run_upgrade_worker(
        self,
        task_id: str,
        version: str,
        download_url: str,
        expected_sha256: str,
        expected_size: int,
    ) -> None:
        tmp_path: Path | None = None
        final_status = "failed"
        final_msg = "未知异常"
        try:
            self._emit(
                event_type="ota_progress",
                task_id=task_id,
                version=version,
                status="downloading",
                progress=5,
                message="正在从云端拉取固件镜像…",
            )
            token = str(self._bridge_token_getter() or "").strip()
            raw = self._download_bytes(download_url, token, APP_MAX)

            self._emit(
                event_type="ota_progress",
                task_id=task_id,
                version=version,
                status="verifying",
                progress=15,
                message=f"固件下载完成（{len(raw)} B），正在核验 SHA256 与 STM32 向量表…",
            )
            if len(raw) != expected_size:
                raise ValueError(f"固件字节大小不匹配：期望 {expected_size} B，实际 {len(raw)} B")
            actual_sha = hashlib.sha256(raw).hexdigest().lower()
            if actual_sha != expected_sha256:
                raise ValueError(f"SHA256 完整性校验失败（文件可能被篡改或损坏），已拒绝刷写")
            validate_image(raw)

            # 写入临时文件并执行刷写前二次安全复检
            fd, name = tempfile.mkstemp(prefix="mt_fota_", suffix=".bin")
            os.close(fd)
            tmp_path = Path(name)
            tmp_path.write_bytes(raw)

            self.check_preconditions(ignore_active_fota=True)

            self._emit(
                event_type="ota_progress",
                task_id=task_id,
                version=version,
                status="flashing",
                progress=20,
                message="SHA256 与向量表校验通过，开始触发 Bootloader 双区刷写…",
            )

            ctrl = self.hub.controller
            if hasattr(ctrl, "pulse"):
                ctrl.pulse()
            accepted = bool(ctrl.request_upgrade(tmp_path))
            if not accepted:
                snap = ctrl.snapshot() or {}
                reason = str(snap.get("message") or "控制器拒绝进入升级流程（设备可能非空闲或处于离线预览态）")
                raise Rejected(reason)

            deadline = time.monotonic() + self.flash_timeout_s
            last_reported_p = 20
            last_reported_st = "flashing"
            last_reported_msg = ""

            while time.monotonic() < deadline:
                if hasattr(ctrl, "pulse"):
                    ctrl.pulse()
                snap = ctrl.snapshot() or {}
                raw_p = int(snap.get("progress") or 0)
                conn = str(snap.get("connection") or "").lower()
                busy = bool(snap.get("busy"))
                done = bool(snap.get("upgrade_done"))
                msg = str(snap.get("message") or "")

                if done and conn == "ready" and not busy:
                    info = snap.get("info") if isinstance(snap.get("info"), dict) else {}
                    actual_fw = str(info.get("FW") or "").strip() or version
                    final_status = "success"
                    final_msg = f"STM32 固件刷写并重启握手成功（当前运行版本：{actual_fw}）"
                    self._emit(
                        event_type="ota_complete",
                        task_id=task_id,
                        version=version,
                        status="success",
                        progress=100,
                        message=final_msg,
                        severity="INFO",
                        fw_version=actual_fw,
                    )
                    return

                if (not busy) and (not done):
                    raise RuntimeError(msg or f"STM32 Bootloader 刷写中断（连接态：{conn}）")

                mapped_p = min(98, 20 + int(round(max(0, min(100, raw_p)) * 0.78)))
                phase = "rebooting" if raw_p >= 96 else "flashing"
                if (
                    abs(mapped_p - last_reported_p) >= 5
                    or phase != last_reported_st
                    or (msg and msg != last_reported_msg and mapped_p > last_reported_p)
                ):
                    last_reported_p = mapped_p
                    last_reported_st = phase
                    last_reported_msg = msg
                    self._emit(
                        event_type="ota_progress",
                        task_id=task_id,
                        version=version,
                        status=phase,
                        progress=mapped_p,
                        message=msg or ("正在等待 STM32 重启并重新握手…" if phase == "rebooting" else f"正在写入 Flash（{raw_p}%）…"),
                    )
                time.sleep(self.poll_interval_s)

            raise TimeoutError(f"等待 STM32 刷写与重启握手超时（>{int(self.flash_timeout_s)}s）")
        except Exception as exc:
            final_status = "failed"
            final_msg = str(exc) or "远程 FOTA 执行失败"
            self._emit(
                event_type="ota_failed",
                task_id=task_id,
                version=version,
                status="failed",
                progress=int((self._active_task or {}).get("progress") or 0),
                message=final_msg,
                severity="WARN",
            )
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            with self._lock:
                if self._active_task is not None:
                    self._active_task["status"] = final_status
                    self._active_task["message"] = final_msg
                    self._active_task["finished_at"] = round(time.time(), 3)
                    if final_status == "success":
                        self._active_task["progress"] = 100
                    self._last_task = dict(self._active_task)
                    self._active_task = None
