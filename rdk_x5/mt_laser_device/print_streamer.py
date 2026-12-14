"""STM32 实时打印队列流式推流器与自动启动编排引擎。

职责：
  - 启动前二次校验 `.mtjob` SHA256、物理行程与已标定多边形围栏（绝不静默裁剪）。
  - 自动编排：按 `z_policy` 执行自动测高或 Z_GOTO 焦面就位 → 开排烟风扇 →
    按次启动延时摄影（严格默认关闭；摄像头不可用时告警但不阻断打印）→
    预填充 16 段并下发 `PRINT_START` → 3 段批推流维持队列水位 → `PRINT_FIN` →
    等待 `EVT,PRINT_DONE` → 延时排烟冷却 → 后台收尾延时摄影。
  - 处理队满退避、丢失 ACK 幂等重试、欠载暂停/手动恢复、暂停/恢复联动延时摄影及急停/故障中止。
"""
from __future__ import annotations

import copy
import threading
import time
from pathlib import Path
from typing import Callable

from .mt_job import (
    MtJobError,
    iter_mtjob_segments,
    read_mtjob_meta,
    validate_segments_against_region,
)
from .usb_link import Interrupted, LinkError, Rejected

PREFILL_TARGET = 16
LOW_WATERMARK_FREE = 6  # 队列剩余空位 >= 6 时继续下发 1..3 段批


class PrintStreamer:
    """单活动打印任务的后台流控执行器（零 Qt 依赖）。"""

    def __init__(
        self,
        controller,
        calibration=None,
        timelapse=None,
        camera=None,
        on_state_change: Callable[[dict], None] | None = None,
        clock=time.monotonic,
        sleep_fn=time.sleep,
    ):
        self.controller = controller
        self.calibration = calibration
        self.timelapse = timelapse
        self.camera = camera
        self.on_state_change = on_state_change
        self.clock = clock
        self.sleep_fn = sleep_fn

        self.lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._pause_req = False
        self._resume_req = False
        self._abort_req = False
        self._stm_job_seq = 0
        self._events_lock = threading.Lock()
        self._done_evt = threading.Event()
        self._fault_reason = ""
        self._underrun_seen = False
        self._paused_evt_seen = False

        self.state = {
            "status": "idle",  # idle/preparing/prefilling/running/pausing/paused/cooldown/completed/aborted/failed
            "job_uuid": "",
            "job_name": "",
            "stm_job_id": 0,
            "total_segments": 0,
            "submitted_segments": 0,
            "completed_segments": 0,
            "queue_free": 64,
            "progress_pct": 0.0,
            "started_at": 0.0,
            "elapsed_s": 0.0,
            "est_remaining_s": 0.0,
            "timelapse_enabled": False,
            "timelapse_interval_s": 5,
            "timelapse_warning": "",
            "fan_cooldown_remaining_s": 0,
            "message": "待机",
            "error": "",
        }

    def snapshot(self) -> dict:
        with self.lock:
            snap = copy.deepcopy(self.state)
            if snap["status"] in ("preparing", "prefilling", "running", "pausing", "paused", "cooldown") and snap["started_at"] > 0:
                snap["elapsed_s"] = round(max(0.0, self.clock() - snap["started_at"]), 1)
            return snap

    def is_active(self) -> bool:
        with self.lock:
            return self.state["status"] in ("preparing", "prefilling", "running", "pausing", "paused", "cooldown")

    def _set_state(self, **kwargs) -> None:
        with self.lock:
            self.state.update(kwargs)
            total = self.state["total_segments"]
            done = self.state["completed_segments"]
            if total > 0:
                self.state["progress_pct"] = round(min(100.0, 100.0 * done / total), 1)
            snap = copy.deepcopy(self.state)
        if self.on_state_change is not None:
            try:
                self.on_state_change(snap)
            except Exception:
                pass

    def start(
        self,
        mtjob_path: str | Path,
        job_uuid: str | None = None,
        z_policy_override: dict | None = None,
        timelapse_enabled: bool | None = None,
        timelapse_interval_s: int | None = None,
        skip_cooldown_for_test: bool = False,
    ) -> dict:
        """校验 `.mtjob` 与当前围栏后启动后台推流线程。"""
        with self.lock:
            if self.is_active():
                raise RuntimeError("已有打印任务正在执行")

        path = Path(mtjob_path)
        meta = read_mtjob_meta(path, verify_sha256=True)

        # 1. 启动前互锁检查
        c_snap = self.controller.snapshot()
        tel = c_snap.get("telemetry") or {}
        if c_snap.get("connection") != "ready":
            raise RuntimeError("STM32 USB 未连接就绪，无法启动打印")
        if c_snap.get("inhibited"):
            raise RuntimeError("设备处于操作锁状态，请先解除操作锁")
        if tel.get("XH") != "1" or tel.get("YH") != "1" or tel.get("ZH") != "1":
            raise RuntimeError("设备尚未完成 XYZ 一键回零校准，严禁出光打印")
        if tel.get("STATE") not in ("IDLE", None) or tel.get("ZS") not in ("IDLE", None):
            raise RuntimeError("设备当前正在运动，请等待空闲后再打印")

        # 2. 二次硬校验：所有轨迹段必须 100% 满足物理行程与当前有效多边形围栏
        region_poly = self.calibration.get_active_polygon() if self.calibration is not None else None
        segs_for_check = [seg for _, seg in iter_mtjob_segments(path)]
        val = validate_segments_against_region(segs_for_check, region_polygon=region_poly)
        if not val.ok:
            raise MtJobError(val.summary)

        # 3. 延时摄影严格按本次显式开关（默认关闭）
        tl_meta = meta.get("timelapse") or {}
        use_tl = bool(tl_meta.get("enabled", False)) if timelapse_enabled is None else bool(timelapse_enabled)
        use_tl_interval = int(tl_meta.get("interval_s", 5)) if timelapse_interval_s is None else int(timelapse_interval_s)

        z_policy = dict(meta.get("z_policy") or {})
        if isinstance(z_policy_override, dict):
            z_policy.update(z_policy_override)

        with self.lock:
            self._stm_job_seq += 1
            stm_job_id = self._stm_job_seq
            self._pause_req = False
            self._resume_req = False
            self._abort_req = False
            self._done_evt.clear()
            self._fault_reason = ""
            self._underrun_seen = False
            self._paused_evt_seen = False
            self.state.update(
                status="preparing",
                job_uuid=str(job_uuid or meta.get("job_uuid", "")),
                job_name=str(meta.get("name", path.stem)),
                stm_job_id=stm_job_id,
                total_segments=int(meta["total_segments"]),
                submitted_segments=0,
                completed_segments=0,
                queue_free=64,
                progress_pct=0.0,
                started_at=self.clock(),
                elapsed_s=0.0,
                est_remaining_s=float(meta.get("est_seconds", 0)),
                timelapse_enabled=use_tl,
                timelapse_interval_s=use_tl_interval,
                timelapse_warning="",
                fan_cooldown_remaining_s=0,
                message="正在准备打印（料高就位与安全复核）…",
                error="",
            )

        self._thread = threading.Thread(
            target=self._worker,
            args=(path, meta, stm_job_id, z_policy, use_tl, use_tl_interval, skip_cooldown_for_test),
            daemon=True,
            name="print-streamer",
        )
        self._thread.start()
        return self.snapshot()

    def pause(self) -> bool:
        with self.lock:
            if self.state["status"] not in ("running", "prefilling"):
                return False
            self._pause_req = True
            self._resume_req = False
            return True

    def resume(self) -> bool:
        with self.lock:
            if self.state["status"] not in ("paused", "pausing"):
                return False
            self._resume_req = True
            self._pause_req = False
            return True

    def abort(self, emergency: bool = False) -> bool:
        with self.lock:
            if not self.is_active():
                return False
            self._abort_req = True
        try:
            if emergency:
                self.controller.stop_motion(emergency=True)
            else:
                self.controller.print_abort()
        except Exception:
            try:
                self.controller.stop_motion(emergency=True)
            except Exception:
                pass
        return True

    def join(self, timeout: float = 10.0) -> None:
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    # ======================== 后台推流状态机 ========================

    def _on_device_event(self, code: str, detail: str, kv: dict) -> None:
        with self._events_lock:
            if code == "PRINT_DONE":
                self._done_evt.set()
            elif code == "PRINT_UNDERRUN":
                self._underrun_seen = True
                self._paused_evt_seen = True
            elif code == "PRINT_PAUSED":
                self._paused_evt_seen = True
            elif code in ("PRINT_FAULT", "OVER_TEMP", "HARD_LIMIT", "OVERCURRENT", "ESTOP", "LINK_TIMEOUT"):
                self._fault_reason = f"{code}:{detail}" if detail else code
                self._done_evt.set()

    def _prepare_z_height(self, z_policy: dict) -> None:
        if self.calibration is None:
            return
        mode = str(z_policy.get("mode", "manual_direct"))
        if mode == "auto_probe":
            self._set_state(message="正在执行自动多触测高与焦面就位…")
            self.calibration.run_auto_probe(
                self.controller,
                probe_x_mm=z_policy.get("probe_x_mm"),
                probe_y_mm=z_policy.get("probe_y_mm"),
                move_to_focus=True,
            )
            return
        if mode == "manual_thickness" and z_policy.get("thickness_mm") is not None:
            self.calibration.set_manual_thickness(float(z_policy["thickness_mm"]))
        h = self.calibration.get_height_state()
        target_z = z_policy.get("z_focus_mm")
        if target_z is None:
            target_z = h.get("z_focus_mm")
        if target_z is not None:
            self._set_state(message=f"正在移动 Z 轴至工作焦面 {float(target_z):.2f} mm…")
            self.controller.z_goto(float(target_z), rpm=45, sync=True)
            self.calibration.wait_motion_idle(self.controller, timeout=15.0)

    def _send_batch_with_retry(self, stm_job_id: int, seg1_id: int, batch: list) -> tuple[dict, int]:
        """向 STM32 提交 1..3 段批，自动处理队满退避与丢 ACK 幂等重试。"""
        retries_on_link = 0
        while True:
            if self._abort_req:
                raise Interrupted("打印已被用户中止")
            with self._events_lock:
                if self._fault_reason:
                    raise RuntimeError(self._fault_reason)
            try:
                ack, packed = self.controller.print_seg_batch(stm_job_id, seg1_id, batch)
                return ack, packed
            except Rejected as exc:
                msg = str(exc)
                if "QUEUE_FULL" in msg:
                    self.sleep_fn(0.03)
                    continue
                raise
            except LinkError:
                # 若上一帧在回 ACK 时丢失，STM32 16 段幂等表允许安全重发同一段
                retries_on_link += 1
                if retries_on_link > 2:
                    raise
                self.sleep_fn(0.05)

    def _sync_progress_from_tel(self) -> tuple[str, int, int]:
        tel = self.controller.snapshot().get("telemetry") or {}
        pr = str(tel.get("PR", "IDLE"))
        try:
            pc = int(tel.get("PC", self.state["completed_segments"]))
        except (TypeError, ValueError):
            pc = self.state["completed_segments"]
        try:
            pf = int(tel.get("PF", self.state["queue_free"]))
        except (TypeError, ValueError):
            pf = self.state["queue_free"]
        self._set_state(completed_segments=max(self.state["completed_segments"], pc), queue_free=pf)
        return pr, pc, pf

    def _stop_timelapse_safe(self, use_tl: bool) -> None:
        if not use_tl or self.timelapse is None:
            return
        try:
            # 停止抓帧并后台合成，避免阻塞状态切回
            threading.Thread(target=self.timelapse.stop, daemon=True, name="timelapse-finish").start()
        except Exception:
            pass

    def _worker(
        self,
        path: Path,
        meta: dict,
        stm_job_id: int,
        z_policy: dict,
        use_tl: bool,
        use_tl_interval: int,
        skip_cooldown_for_test: bool,
    ) -> None:
        tl_started = False
        fan_on = False
        job_uuid = self.state["job_uuid"]
        total_segments = int(meta["total_segments"])
        min_power = int(meta.get("min_power_permille", 0))
        cooldown_s = 0 if skip_cooldown_for_test else max(0, int(meta.get("fan_cooldown_s", 25)))

        self.controller.add_event_listener(self._on_device_event)
        try:
            # 1. 料高就位
            self._prepare_z_height(z_policy)
            if self._abort_req:
                raise Interrupted("打印在准备阶段被中止")

            # 2. 开启排烟风扇（40W 打印强制排烟）
            self.controller.set_fan_sync(True)
            fan_on = True

            # 3. 按次可选延时摄影（严格默认关闭；摄像头不可用时告警但不阻断打印）
            if use_tl:
                cam_ready = (self.camera is not None and self.camera.latest_full() is not None)
                if self.timelapse is not None and cam_ready:
                    tl_started = bool(self.timelapse.start(use_tl_interval, job_id=job_uuid))
                    if not tl_started:
                        self._set_state(timelapse_warning="延时摄影启动失败，已继续打印")
                else:
                    self._set_state(timelapse_warning="摄像头未就绪，已跳过本次延时摄影并继续打印")

            # 4. PRINT_BEGIN + 预填充 16 段
            self._set_state(status="prefilling", message="正在预填充 STM32 打印规划队列…")
            ack_begin = self.controller.print_begin(stm_job_id, total_segments, min_power=min_power)
            queue_free = int(ack_begin.get("FREE", 64))
            self._set_state(queue_free=queue_free)

            seg_iter = iter_mtjob_segments(path, start_index=1)
            pending_buf: list[tuple[int, object]] = []

            def fill_pending(want: int = 3):
                while len(pending_buf) < want:
                    try:
                        pending_buf.append(next(seg_iter))
                    except StopIteration:
                        break

            prefill_need = min(PREFILL_TARGET, total_segments)
            submitted = 0
            while submitted < prefill_need:
                fill_pending(3)
                if not pending_buf:
                    break
                seg1_id = pending_buf[0][0]
                batch = [item[1] for item in pending_buf[:3]]
                ack_seg, packed = self._send_batch_with_retry(stm_job_id, seg1_id, batch)
                del pending_buf[:packed]
                submitted = int(ack_seg.get("ACC", submitted + packed))
                queue_free = int(ack_seg.get("FREE", max(0, queue_free - packed)))
                self._set_state(submitted_segments=submitted, queue_free=queue_free)

            if self._abort_req:
                raise Interrupted("打印在预填充阶段被中止")

            # 5. PRINT_START 正式启动出光打印
            self.controller.print_start(stm_job_id)
            self._set_state(status="running", message="正在打印…")

            # 6. 稳态流式推流 + 暂停/恢复/欠载处理
            fin_sent = False
            last_stat_check = self.clock()

            while True:
                if self._abort_req:
                    raise Interrupted("打印已被用户中止")

                with self._events_lock:
                    fault = self._fault_reason
                    underrun = self._underrun_seen
                    self._underrun_seen = False

                if fault:
                    raise RuntimeError(fault)

                if underrun and self.state["status"] == "running":
                    if tl_started and self.timelapse is not None:
                        self.timelapse.pause()
                    self._set_state(status="paused", message="队列欠载已瞬时关光暂停，请确认后点击继续")

                # 处理暂停请求
                if self._pause_req and self.state["status"] == "running":
                    self._pause_req = False
                    self._set_state(status="pausing", message="正在关光并受控减速暂停…")
                    self.controller.print_pause(stm_job_id)
                    if tl_started and self.timelapse is not None:
                        self.timelapse.pause()
                    self._set_state(status="paused", message="打印已暂停（激光已关）")

                # 处理恢复请求
                if self._resume_req and self.state["status"] in ("paused", "pausing"):
                    self._resume_req = False
                    # 若因欠载暂停且还有剩余段，先补满一波再恢复
                    while submitted < total_segments and queue_free >= LOW_WATERMARK_FREE:
                        fill_pending(3)
                        if not pending_buf:
                            break
                        seg1_id = pending_buf[0][0]
                        batch = [item[1] for item in pending_buf[:3]]
                        ack_seg, packed = self._send_batch_with_retry(stm_job_id, seg1_id, batch)
                        del pending_buf[:packed]
                        submitted = int(ack_seg.get("ACC", submitted + packed))
                        queue_free = int(ack_seg.get("FREE", queue_free))
                        self._set_state(submitted_segments=submitted, queue_free=queue_free)
                    self.controller.print_resume(stm_job_id)
                    if tl_started and self.timelapse is not None:
                        self.timelapse.resume()
                    self._set_state(status="running", message="已恢复打印…")

                # 在运行或暂停补段期间按队列水位推流
                if submitted < total_segments and queue_free >= LOW_WATERMARK_FREE and self.state["status"] == "running":
                    fill_pending(3)
                    if pending_buf:
                        seg1_id = pending_buf[0][0]
                        batch = [item[1] for item in pending_buf[:3]]
                        ack_seg, packed = self._send_batch_with_retry(stm_job_id, seg1_id, batch)
                        del pending_buf[:packed]
                        submitted = int(ack_seg.get("ACC", submitted + packed))
                        queue_free = int(ack_seg.get("FREE", queue_free))
                        self._set_state(submitted_segments=submitted, queue_free=queue_free)
                        continue

                # 所有段已提交 -> 发送 PRINT_FIN
                if submitted >= total_segments and not fin_sent:
                    self.controller.print_fin(stm_job_id)
                    fin_sent = True

                # 同步遥测进度与检查完成
                pr, _, tel_free = self._sync_progress_from_tel()
                if tel_free > queue_free:
                    queue_free = tel_free

                if self._done_evt.is_set():
                    with self._events_lock:
                        if self._fault_reason:
                            raise RuntimeError(self._fault_reason)
                    break

                if fin_sent and pr == "DONE":
                    break

                # 定期兜底查询 PRINT_STAT（防异步 EVT 丢包）
                if self.clock() - last_stat_check >= 0.35:
                    last_stat_check = self.clock()
                    stat = self.controller.print_stat()
                    st_name = stat.get("ST", "")
                    if "DONE" in stat:
                        try:
                            self._set_state(completed_segments=int(stat["DONE"]))
                        except ValueError:
                            pass
                    if "FREE" in stat:
                        try:
                            queue_free = int(stat["FREE"])
                            self._set_state(queue_free=queue_free)
                        except ValueError:
                            pass
                    if st_name == "DONE":
                        break
                    if st_name == "FAULT":
                        raise RuntimeError(f"STM32 报告故障 FLT={stat.get('FLT', '?')}")
                    if st_name == "ABORT":
                        raise Interrupted("STM32 打印已中止")
                    if st_name == "PAUSED" and self.state["status"] == "running":
                        if tl_started and self.timelapse is not None:
                            self.timelapse.pause()
                        self._set_state(status="paused", message="设备已暂停打印")

                self.sleep_fn(0.015)

            # 7. 打印完成：结束延时摄影 + 延时排烟冷却
            self._set_state(completed_segments=total_segments, progress_pct=100.0)
            self._stop_timelapse_safe(tl_started)
            tl_started = False

            if cooldown_s > 0 and not self._abort_req:
                end_cool = self.clock() + cooldown_s
                while self.clock() < end_cool and not self._abort_req:
                    rem = max(0, int(round(end_cool - self.clock())))
                    self._set_state(
                        status="cooldown",
                        fan_cooldown_remaining_s=rem,
                        message=f"打印完成，延时排烟冷却中（剩余 {rem} s）…",
                    )
                    self.sleep_fn(0.25)

            if fan_on:
                try:
                    self.controller.set_fan_sync(False)
                except Exception:
                    pass
                fan_on = False

            self._set_state(
                status="completed",
                fan_cooldown_remaining_s=0,
                message="打印任务已完成",
                error="",
            )

        except Interrupted as exc:
            self._stop_timelapse_safe(tl_started)
            try:
                self.controller.print_abort()
            except Exception:
                pass
            if fan_on:
                try:
                    self.controller.set_fan_sync(False)
                except Exception:
                    pass
            self._set_state(status="aborted", message=str(exc) or "打印已中止", error="")
        except Exception as exc:
            self._stop_timelapse_safe(tl_started)
            try:
                self.controller.print_abort()
            except Exception:
                pass
            # 若因过温故障停机，保留排烟风扇常开散热
            if fan_on and "OVER_TEMP" not in str(exc):
                try:
                    self.controller.set_fan_sync(False)
                except Exception:
                    pass
            self._set_state(status="failed", message=f"打印失败：{exc}", error=str(exc))
        finally:
            self.controller.remove_event_listener(self._on_device_event)
