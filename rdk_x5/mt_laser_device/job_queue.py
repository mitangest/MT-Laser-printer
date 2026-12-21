"""RDK X5 持久化多任务打印作业队列管理器。

职责：
  - 持久化存储至 `~/.local/share/mt-laser-device/jobs/`（原子 `queue.json` 索引 + 任务目录）。
  - 入队即校验 `.mtjob` SHA256、物理行程与已标定多边形围栏，越界严格拒收并返回精确越界明细。
  - 自动启动策略：上传 `auto_start=true` 且设备空闲、安全互锁全绿、未开启本地维护锁时，
    由 RDK 自动执行料高就位、开排烟并启动出光打印；若已有作业运行则排队入队。
  - 支持排队排序、删除、历史复打与作业预览图读取。
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .mt_job import (
    MtJobError,
    iter_mtjob_raster_rows,
    iter_mtjob_segments,
    read_mtjob_meta,
    read_mtjob_preview,
    validate_job_content,
)

DEFAULT_JOBS_ROOT = Path.home() / ".local" / "share" / "mt-laser-device" / "jobs"
MAX_HISTORY_JOBS = 100


def _iso_now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class JobValidationError(ValueError):
    """作业校验或越界拦截异常，附带结构化 details 供 PC 标红或前端弹窗展示。"""

    def __init__(self, message: str, details: dict | None = None):
        super().__init__(message)
        self.details = details or {}


class JobQueueManager:
    """线程安全持久化作业队列。"""

    def __init__(
        self,
        streamer,
        calibration=None,
        controller=None,
        root: str | Path | None = None,
        on_change: Callable[[dict], None] | None = None,
    ):
        self.streamer = streamer
        self.calibration = calibration
        self.controller = controller
        self.root = Path(root) if root else DEFAULT_JOBS_ROOT
        self.index_path = self.root / "queue.json"
        self.on_change = on_change
        self.lock = threading.RLock()
        self.jobs: list[dict] = []
        self._last_progress_save = 0.0
        self.load()
        if self.streamer is not None:
            prev_cb = self.streamer.on_state_change

            def _chained(snap: dict):
                self._on_streamer_update(snap)
                if prev_cb is not None:
                    prev_cb(snap)

            self.streamer.on_state_change = _chained

    # ======================== 持久化 ========================

    def load(self) -> None:
        with self.lock:
            try:
                raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = []
            if not isinstance(raw, list):
                raw = []
            cleaned = []
            for item in raw:
                if not isinstance(item, dict) or not item.get("job_id"):
                    continue
                # 进程重启后遗留的 running/paused 归档为 aborted，绝不自动恢复未完成出光
                if item.get("status") in ("running", "paused", "preparing", "prefilling", "pausing", "cooldown"):
                    item["status"] = "aborted"
                    item["message"] = "设备重启，上次未完成任务已安全终止"
                cleaned.append(item)
            self.jobs = cleaned

    def save(self) -> bool:
        with self.lock:
            payload = copy.deepcopy(self.jobs)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.index_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.index_path)
            return True
        except OSError:
            return False

    def _notify(self) -> None:
        if self.on_change is not None:
            try:
                self.on_change(self.snapshot())
            except Exception:
                pass

    def _on_streamer_update(self, s_snap: dict) -> None:
        job_id = s_snap.get("job_uuid", "")
        if not job_id:
            return
        status = s_snap.get("status", "")
        mapped = {
            "preparing": "running",
            "prefilling": "running",
            "running": "running",
            "pausing": "paused",
            "paused": "paused",
            "cooldown": "running",
            "completed": "completed",
            "aborted": "aborted",
            "failed": "failed",
        }.get(status)
        if not mapped:
            return
        changed = False
        status_changed = False
        with self.lock:
            for item in self.jobs:
                if item["job_id"] == job_id:
                    if (
                        item.get("status") != mapped
                        or item.get("progress_pct") != s_snap.get("progress_pct")
                        or item.get("message") != s_snap.get("message")
                    ):
                        status_changed = (item.get("status") != mapped) or (mapped in ("completed", "aborted", "failed"))
                        item["status"] = mapped
                        item["progress_pct"] = s_snap.get("progress_pct", 0.0)
                        item["completed_segments"] = s_snap.get("completed_segments", 0)
                        item["message"] = s_snap.get("message", "")
                        item["error"] = s_snap.get("error", "")
                        if mapped in ("completed", "aborted", "failed") and not item.get("finished_at"):
                            item["finished_at"] = _iso_now()
                        changed = True
                    break
        if changed:
            now_t = time.monotonic()
            if status_changed or (now_t - self._last_progress_save) >= 2.0:
                self._last_progress_save = now_t
                self.save()
            self._notify()
        # 仅当活动任务正常 completed 时自动顺延拉起队列中下一条已批准自动打印的任务（异常/中止绝不续打）
        if status_changed and mapped == "completed":
            self._schedule_next_queued()

    def _schedule_next_queued(self) -> None:
        """在上一单正常完成后，延迟片刻待流控线程完全退出与硬件回归 IDLE，自动拉起下一条待打任务。"""
        with self.lock:
            has_next = any(j.get("status") == "queued" and j.get("auto_start") for j in self.jobs)
        if not has_next:
            return

        def _runner() -> None:
            # 最多等待 4 秒让上一任务线程彻底收尾并回到 IDLE
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if self.streamer is None or not self.streamer.is_active():
                    break
                time.sleep(0.12)
            time.sleep(0.35)
            with self.lock:
                nxt = next((copy.deepcopy(j) for j in self.jobs if j.get("status") == "queued" and j.get("auto_start")), None)
            if nxt is None:
                return
            jid = nxt["job_id"]
            is_remote = nxt.get("source") != "local"
            if self.controller is not None and getattr(self.controller, "is_fault_drill_locked", lambda: False)():
                self._set_job_message(jid, "等待排障恢复：设备处于故障急停锁定状态")
                return
            if is_remote and self.controller is not None and self.controller.is_local_maintenance_locked():
                self._set_job_message(jid, "等待手动启动：设备处于本地维护锁")
                return
            if self.controller is not None and hasattr(self.controller, "wake_for_authorized_print"):
                self.controller.wake_for_authorized_print()
            try:
                tl = nxt.get("timelapse") or {}
                self.start_job(
                    jid,
                    timelapse_enabled=bool(tl.get("enabled", False)),
                    timelapse_interval_s=int(tl.get("interval_s", 5)),
                    remote=is_remote,
                    skip_revalidation=False,
                )
            except Exception as exc:
                self._set_job_message(jid, f"自动顺延启动受阻：{exc}")

        threading.Thread(target=_runner, daemon=True, name="job-queue-next").start()

    def _set_job_message(self, job_id: str, msg: str) -> None:
        with self.lock:
            item = self._find(job_id)
            if item is not None:
                item["message"] = str(msg)
        self.save()
        self._notify()

    def _try_start_enqueued(
        self,
        job_id: str,
        *,
        is_remote: bool,
        tl_en: bool,
        tl_iv: int,
        skip_revalidation: bool,
    ) -> tuple[bool, str]:
        """尝试立即启动刚入队的自动打印任务（支持自动唤醒单纯屏幕休眠 + 短等待消除瞬时运动竞态）。"""
        if self.controller is not None and getattr(self.controller, "is_fault_drill_locked", lambda: False)():
            reason = getattr(self.controller, "fault_drill_lock_reason", lambda: "")() or "故障急停锁定"
            return False, f"故障急停锁定中（{reason}），已禁止自动启动打印"
        if is_remote and self.controller is not None and self.controller.is_local_maintenance_locked():
            return False, "设备已开启本地维护锁定，暂不允许远端自动启动打印"
        if self.streamer is not None and self.streamer.is_active():
            return False, "busy_queued"

        # 若设备仅因空闲超时自动休眠锁定（非急停/断连硬安全锁），管理员已显式批准则自动唤醒解锁
        if self.controller is not None and hasattr(self.controller, "wake_for_authorized_print"):
            c_snap0 = self.controller.snapshot() or {}
            if c_snap0.get("inhibited"):
                self.controller.wake_for_authorized_print()

        # 短等待最多 1.5s，避免上一动作刚结束、遥测尚停留在运动帧的瞬时误判
        if self.controller is not None:
            wait_end = time.monotonic() + 1.5
            while time.monotonic() < wait_end:
                tel = (self.controller.snapshot() or {}).get("telemetry") or {}
                if tel.get("STATE") in ("IDLE", None) and tel.get("ZS") in ("IDLE", None):
                    break
                time.sleep(0.1)

        try:
            self.start_job(
                job_id,
                timelapse_enabled=tl_en,
                timelapse_interval_s=tl_iv,
                remote=is_remote,
                skip_revalidation=skip_revalidation,
            )
            return True, ""
        except Exception as exc:
            reason = str(exc)
            self._set_job_message(job_id, f"已入队，暂未自动启动：{reason}")
            return False, reason

    # ======================== 核心操作 ========================

    def enqueue(
        self,
        mtjob_data: bytes | str | Path,
        auto_start: bool = False,
        source: str = "lan",
        validate_region: bool = True,
        timelapse_enabled: bool | None = None,
        timelapse_interval_s: int | None = None,
        order_id: str = "",
    ) -> dict:
        """接收并校验 `.mtjob` 入队；满足条件且 `auto_start=True` 时自动启动打印（支持按 order_id 幂等防重）。"""
        clean_oid = str(order_id or "").strip()
        if clean_oid:
            with self.lock:
                existing = next(
                    (copy.deepcopy(j) for j in self.jobs if str(j.get("order_id") or "") == clean_oid and j.get("status") in ("running", "paused", "queued")),
                    None,
                )
            if existing is not None:
                auto_started = existing.get("status") == "running"
                auto_reason = ""
                if auto_start and existing.get("status") == "queued":
                    with self.lock:
                        raw_item = self._find(existing["job_id"])
                        if raw_item is not None:
                            raw_item["auto_start"] = True
                    tl = existing.get("timelapse") or {}
                    auto_started, auto_reason = self._try_start_enqueued(
                        existing["job_id"],
                        is_remote=(source != "local"),
                        tl_en=bool(tl.get("enabled", False)) if timelapse_enabled is None else bool(timelapse_enabled),
                        tl_iv=int(tl.get("interval_s", 5)) if timelapse_interval_s is None else int(timelapse_interval_s),
                        skip_revalidation=False,
                    )
                    existing = copy.deepcopy(self.get_job(existing["job_id"]) or existing)
                existing["auto_started"] = auto_started
                existing["auto_reason"] = auto_reason
                return existing

        self.root.mkdir(parents=True, exist_ok=True)
        temp_id = str(uuid.uuid4())
        tmp_dir = self.root / f".tmp_{temp_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_file = tmp_dir / "job.mtjob"

        try:
            if isinstance(mtjob_data, (bytes, bytearray)):
                tmp_file.write_bytes(bytes(mtjob_data))
            else:
                shutil.copy2(Path(mtjob_data), tmp_file)

            try:
                meta = read_mtjob_meta(tmp_file, verify_sha256=True)
            except MtJobError as exc:
                raise JobValidationError(str(exc)) from exc

            region_poly = (
                self.calibration.get_active_polygon()
                if (validate_region and self.calibration is not None)
                else None
            )
            segs = [seg for _, seg in iter_mtjob_segments(tmp_file)]
            rows = [row for _, row in iter_mtjob_raster_rows(tmp_file)]
            val = validate_job_content(segs, rows, region_polygon=region_poly, raster_cfg=meta.get("raster_cfg"))
            if not val.ok:
                raise JobValidationError(val.summary, details=val.to_dict())

            job_id = str(uuid.uuid4())
            job_dir = self.root / job_id
            os.replace(tmp_dir, job_dir)
            tmp_dir = None

            preview = read_mtjob_preview(job_dir / "job.mtjob")
            if preview:
                (job_dir / "preview.png").write_bytes(preview)

            tl_meta = dict(meta.get("timelapse") or {})
            tl_en = bool(tl_meta.get("enabled", False)) if timelapse_enabled is None else bool(timelapse_enabled)
            tl_iv = int(tl_meta.get("interval_s", 5)) if timelapse_interval_s is None else int(timelapse_interval_s)

            entry = {
                "job_id": job_id,
                "order_id": str(order_id or meta.get("order_id", "")),
                "name": str(meta.get("name", "未命名任务")),
                "status": "queued",
                "auto_start": bool(auto_start),
                "source": str(source),
                "created_at": _iso_now(),
                "finished_at": "",
                "file_path": str(job_dir / "job.mtjob"),
                "preview_path": str(job_dir / "preview.png") if preview else "",
                "material": meta.get("material") or {},
                "bounds_mm": meta.get("bounds_mm") or {},
                "region_hash": str(meta.get("region_hash", "")),
                "z_policy": meta.get("z_policy") or {},
                "timelapse": {"enabled": tl_en, "interval_s": tl_iv},
                "fan_cooldown_s": int(meta.get("fan_cooldown_s", 25)),
                "min_power_permille": int(meta.get("min_power_permille", 40)),
                "passes": int(meta.get("passes", 1)),
                "total_segments": int(meta["total_segments"]),
                "total_raster_rows": int(meta.get("total_raster_rows", 0)),
                "completed_segments": 0,
                "progress_pct": 0.0,
                "est_seconds": int(meta.get("est_seconds", 0)),
                "message": "已入队，等待打印",
                "error": "",
            }
            with self.lock:
                self.jobs.append(entry)
                # 清理最旧历史条目
                hist = [j for j in self.jobs if j["status"] in ("completed", "aborted", "failed")]
                if len(hist) > MAX_HISTORY_JOBS:
                    remove_ids = {j["job_id"] for j in hist[:-MAX_HISTORY_JOBS]}
                    for j in list(self.jobs):
                        if j["job_id"] in remove_ids:
                            self.jobs.remove(j)
                            shutil.rmtree(Path(j["file_path"]).parent, ignore_errors=True)
            self.save()
            self._notify()

            auto_started = False
            auto_reason = ""
            if auto_start:
                auto_started, auto_reason = self._try_start_enqueued(
                    job_id,
                    is_remote=(source != "local"),
                    tl_en=tl_en,
                    tl_iv=tl_iv,
                    skip_revalidation=validate_region,
                )

            result = copy.deepcopy(self.get_job(job_id) or entry)
            result["auto_started"] = auto_started
            result["auto_reason"] = auto_reason
            return result
        finally:
            if tmp_dir is not None and tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)

    def start_job(
        self,
        job_id: str,
        z_policy_override: dict | None = None,
        timelapse_enabled: bool | None = None,
        timelapse_interval_s: int | None = None,
        remote: bool = False,
        skip_cooldown_for_test: bool = False,
        skip_revalidation: bool = False,
    ) -> dict:
        if self.controller is not None and getattr(self.controller, "is_fault_drill_locked", lambda: False)():
            reason = getattr(self.controller, "fault_drill_lock_reason", lambda: "")() or "故障演练"
            raise PermissionError(f"故障急停锁定中（{reason}），已锁定电机与激光，请先在管理员端排除故障")
        if remote and self.controller is not None and self.controller.is_local_maintenance_locked():
            raise PermissionError("设备已开启本地维护锁定，暂不允许远端启动打印")
        with self.lock:
            item = self._find(job_id)
            if item is None:
                raise KeyError(f"未找到作业：{job_id}")
            if item["status"] not in ("queued",):
                raise RuntimeError(f"作业当前状态为 {item['status']}，请先复打加入队列后再启动")
            file_path = Path(item["file_path"])
            tl_cfg = item.get("timelapse") or {}
            use_tl = bool(tl_cfg.get("enabled", False)) if timelapse_enabled is None else bool(timelapse_enabled)
            use_iv = int(tl_cfg.get("interval_s", 5)) if timelapse_interval_s is None else int(timelapse_interval_s)
            item["timelapse"] = {"enabled": use_tl, "interval_s": use_iv}
            if isinstance(z_policy_override, dict):
                merged_z = dict(item.get("z_policy") or {})
                merged_z.update(z_policy_override)
                item["z_policy"] = merged_z
        self.save()
        if self.streamer is None:
            raise RuntimeError("未挂载打印流控器")
        try:
            self.streamer.start(
                file_path,
                job_uuid=job_id,
                order_id=str(item.get("order_id") or ""),
                z_policy_override=z_policy_override,
                timelapse_enabled=use_tl,
                timelapse_interval_s=use_iv,
                skip_cooldown_for_test=skip_cooldown_for_test,
                skip_revalidation=skip_revalidation,
            )
        except MtJobError as exc:
            raise JobValidationError(str(exc)) from exc
        with self.lock:
            item = self._find(job_id)
            if item is not None:
                item["status"] = "running"
                item["message"] = "正在启动打印…"
                out = copy.deepcopy(item)
            else:
                out = {}
        self.save()
        self._notify()
        return out

    def pause_active(self) -> bool:
        return bool(self.streamer and self.streamer.pause())

    def resume_active(self) -> bool:
        if self.controller is not None and getattr(self.controller, "is_fault_drill_locked", lambda: False)():
            return False
        return bool(self.streamer and self.streamer.resume())

    def abort_active(self, emergency: bool = False) -> bool:
        return bool(self.streamer and self.streamer.abort(emergency=emergency))

    def reorder(self, job_id: str, new_index: int) -> list[dict]:
        with self.lock:
            queued = [j for j in self.jobs if j["status"] == "queued"]
            others = [j for j in self.jobs if j["status"] != "queued"]
            idx = next((i for i, j in enumerate(queued) if j["job_id"] == job_id), -1)
            if idx < 0:
                raise KeyError("仅排队中的作业支持调整顺序")
            item = queued.pop(idx)
            target_idx = max(0, min(len(queued), int(new_index)))
            queued.insert(target_idx, item)
            self.jobs = others + queued
        self.save()
        self._notify()
        return self.list_jobs()

    def delete(self, job_id: str) -> bool:
        with self.lock:
            item = self._find(job_id)
            if item is None:
                return False
            if item["status"] in ("running", "paused"):
                raise RuntimeError("请先终止当前正在执行的作业，再执行删除")
            self.jobs.remove(item)
            job_dir = Path(item["file_path"]).parent
        shutil.rmtree(job_dir, ignore_errors=True)
        self.save()
        self._notify()
        return True

    def requeue(self, job_id: str) -> dict:
        with self.lock:
            item = self._find(job_id)
            if item is None:
                raise KeyError(f"未找到作业：{job_id}")
            src_path = Path(item["file_path"])
            tl = item.get("timelapse") or {}
        if not src_path.is_file():
            raise FileNotFoundError("历史任务 .mtjob 文件已丢失")
        return self.enqueue(
            src_path,
            auto_start=False,
            source="requeue",
            validate_region=True,
            timelapse_enabled=bool(tl.get("enabled", False)),
            timelapse_interval_s=int(tl.get("interval_s", 5)),
        )

    def _find(self, job_id: str) -> dict | None:
        for item in self.jobs:
            if item["job_id"] == job_id:
                return item
        return None

    def get_job(self, job_id: str) -> dict | None:
        with self.lock:
            item = self._find(job_id)
            return copy.deepcopy(item) if item is not None else None

    def get_preview_bytes(self, job_id: str) -> bytes | None:
        job = self.get_job(job_id)
        if not job:
            return None
        p = Path(job.get("preview_path", ""))
        if p.is_file():
            return p.read_bytes()
        return read_mtjob_preview(job["file_path"])

    def list_jobs(self) -> list[dict]:
        with self.lock:
            return copy.deepcopy(self.jobs)

    def snapshot(self) -> dict:
        with self.lock:
            queued = [copy.deepcopy(j) for j in self.jobs if j["status"] == "queued"]
            active = [copy.deepcopy(j) for j in self.jobs if j["status"] in ("running", "paused")]
            history = [copy.deepcopy(j) for j in self.jobs if j["status"] in ("completed", "aborted", "failed")]
        return {
            "active": active[0] if active else None,
            "streamer": self.streamer.snapshot() if self.streamer is not None else {},
            "queued": queued,
            "history": list(reversed(history[-30:])),
            "total_queued": len(queued),
        }
