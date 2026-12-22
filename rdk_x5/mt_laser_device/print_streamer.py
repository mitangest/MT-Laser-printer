"""STM32 双模（硬件光栅 ENG_* + 精准闭环矢量 PRINT_*）流式推流器与自动启动编排引擎。

职责：
  - 启动前二次校验 `.mtjob` SHA256、物理行程与已标定多边形围栏（同时覆盖光栅行与矢量段，绝不静默裁剪）。
  - 自动编排：按 `z_policy` 执行自动测高或 Z_GOTO 焦面就位 → 开排烟风扇 →
    按次启动延时摄影（严格默认关闭；摄像头不可用时告警但不阻断打印）→
    若包含原生光栅行则执行引擎 A（16 行滑动窗口 `ENG_BEGIN/ENG_ROW/ENG_CONT/ENG_FIN`）→
    若包含矢量轨迹段则执行引擎 B（64 段队列 `PRINT_BEGIN/PRINT_SEG/PRINT_START/PRINT_FIN`）→
    统一汇总进度 0%→100% → 延时排烟冷却 → 后台收尾延时摄影。
  - 处理队满退避、丢失 ACK 幂等重试、欠载暂停/手动恢复、暂停/恢复联动延时摄影及急停/故障中止。
"""
from __future__ import annotations

import copy
import threading
import time
from pathlib import Path
from typing import Callable

from .mt_job import (
    JobSegment,
    MtJobError,
    RASTER_AXIS_CROSS45,
    RASTER_AXIS_D45,
    RASTER_AXIS_D135,
    RASTER_AXIS_Y,
    RASTER_FMT_GRAY8,
    SEG_FLAG_Z_ONLY,
    WORK_Z_MIN_MM,
    iter_mtjob_raster_rows,
    iter_mtjob_segments,
    normalize_raster_scan_axis,
    raster_axis_label,
    raster_axis_unit_name,
    read_mtjob_meta,
    validate_job_content,
)
from .protocol import format_eng_row_packets
from .usb_link import Interrupted, LinkError, Rejected

PREFILL_TARGET = 16
LOW_WATERMARK_FREE = 6  # 矢量 64 段队列剩余空位 >= 6 时继续下发 1..3 段批
RASTER_LOW_WATERMARK_FREE = 3  # 光栅 16 行队列剩余空位 >= 3 时继续下发下一整行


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
        self._home_done_evt = threading.Event()
        self._home_fail_reason = ""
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

    def _next_stm_job_id(self) -> int:
        with self.lock:
            self._stm_job_seq += 1
            return self._stm_job_seq

    def start(
        self,
        mtjob_path: str | Path,
        job_uuid: str | None = None,
        order_id: str | None = None,
        z_policy_override: dict | None = None,
        timelapse_enabled: bool | None = None,
        timelapse_interval_s: int | None = None,
        skip_cooldown_for_test: bool = False,
        skip_revalidation: bool = False,
    ) -> dict:
        """校验 `.mtjob` 与当前围栏后启动后台推流线程。"""
        with self.lock:
            if self.is_active():
                raise RuntimeError("已有打印任务正在执行")

        path = Path(mtjob_path)
        meta = read_mtjob_meta(path, verify_sha256=True)
        total_raster_rows = int(meta.get("total_raster_rows", 0) or 0)
        total_vector_segs = int(meta.get("total_segments", 0) or 0)

        # 1. 启动前互锁与固件能力检查
        c_snap = self.controller.snapshot()
        tel = c_snap.get("telemetry") or {}
        info = c_snap.get("info") or {}
        if c_snap.get("connection") != "ready":
            raise RuntimeError("STM32 USB 未连接就绪，无法启动打印")
        if c_snap.get("inhibited"):
            raise RuntimeError("设备处于操作锁状态，请先解除操作锁")
        can_auto_home = info.get("LIM") == "1" and info.get("Z_CUR") == "1"
        if not can_auto_home and (tel.get("XH") != "1" or tel.get("YH") != "1" or tel.get("ZH") != "1"):
            raise RuntimeError("设备尚未完成 XYZ 一键回零校准，严禁出光打印")
        if tel.get("STATE") not in ("IDLE", None) or tel.get("ZS") not in ("IDLE", None):
            raise RuntimeError("设备当前正在运动，请等待空闲后再打印")
        if total_raster_rows > 0 and info.get("RASTER") != "1":
            raise RuntimeError("当前 STM32 固件不支持硬件光栅扫描（RASTER=1），请先升级至最新固件")
        raster_cfg = dict(meta.get("raster_cfg") or {})
        scan_axis = normalize_raster_scan_axis(raster_cfg.get("scan_axis", 0)) if total_raster_rows > 0 else 0
        if total_raster_rows > 0 and scan_axis == RASTER_AXIS_Y and info.get("RY") != "1":
            raise RuntimeError("当前 STM32 固件不支持 Y 轴纵向光栅扫描（RY=1），请先升级至最新固件")
        if (
            total_raster_rows > 0
            and scan_axis in (RASTER_AXIS_D45, RASTER_AXIS_D135, RASTER_AXIS_CROSS45)
            and info.get("R45") != "1"
        ):
            raise RuntimeError("当前 STM32 固件不支持 45°/135° 单电机斜向光栅扫描（R45=1），请先升级至最新固件")

        # 2. 二次硬校验：所有光栅行/列与矢量段必须 100% 满足物理行程与当前有效多边形围栏
        if not skip_revalidation:
            region_poly = self.calibration.get_active_polygon() if self.calibration is not None else None
            segs_for_check = [seg for _, seg in iter_mtjob_segments(path)]
            rows_for_check = [row for _, row in iter_mtjob_raster_rows(path)]
            val = validate_job_content(
                segs_for_check, rows_for_check, region_polygon=region_poly, raster_cfg=raster_cfg
            )
            if not val.ok:
                raise MtJobError(val.summary)

        # 3. 延时摄影严格按本次显式开关（默认关闭）
        tl_meta = meta.get("timelapse") or {}
        use_tl = bool(tl_meta.get("enabled", False)) if timelapse_enabled is None else bool(timelapse_enabled)
        use_tl_interval = int(tl_meta.get("interval_s", 5)) if timelapse_interval_s is None else int(timelapse_interval_s)

        z_policy = dict(meta.get("z_policy") or {})
        if isinstance(z_policy_override, dict):
            z_policy.update(z_policy_override)

        stm_job_id = self._next_stm_job_id()
        with self.lock:
            self._pause_req = False
            self._resume_req = False
            self._abort_req = False
            self._done_evt.clear()
            self._home_done_evt.clear()
            self._home_fail_reason = ""
            self._fault_reason = ""
            self._underrun_seen = False
            self._paused_evt_seen = False
            self.state.update(
                status="preparing",
                job_uuid=str(job_uuid or meta.get("job_uuid", "")),
                order_id=str(order_id or meta.get("order_id", "")),
                job_name=str(meta.get("name", path.stem)),
                stm_job_id=stm_job_id,
                total_segments=total_raster_rows + total_vector_segs,
                submitted_segments=0,
                completed_segments=0,
                queue_free=16 if total_raster_rows > 0 else 64,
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
                ev_job = kv.get("JOB")
                cur_job = self.state.get("stm_job_id")
                if ev_job is not None and cur_job:
                    try:
                        if int(ev_job) != int(cur_job):
                            return
                    except (TypeError, ValueError):
                        pass
                self._done_evt.set()
            elif code == "PRINT_UNDERRUN":
                self._underrun_seen = True
                self._paused_evt_seen = True
            elif code == "PRINT_PAUSED":
                self._paused_evt_seen = True
            elif code == "Z_GOTO_FAIL":
                self._z_goto_fail_reason = detail or "Z_GOTO_FAIL"
            elif code == "HOME_DONE":
                self._home_done_evt.set()
            elif code in ("HOME_FAIL", "HOME_ABORT", "Z_HOME_FAIL", "Z_HOME_ABORT"):
                self._home_fail_reason = f"{code}:{detail}" if detail else code
                self._home_done_evt.set()
            elif code in ("PRINT_FAULT", "OVER_TEMP", "HARD_LIMIT", "OVERCURRENT", "ESTOP", "LINK_TIMEOUT"):
                self._fault_reason = f"{code}:{detail}" if detail else code
                self._done_evt.set()
                self._home_done_evt.set()

    def _execute_home_all(
        self,
        *,
        phase_label: str,
        status_str: str,
        strict_fail: bool = True,
    ) -> bool:
        """执行一次 XYZ 一键回零校准并闭环等待停稳到位。"""
        snap0 = self.controller.snapshot()
        info = snap0.get("info") or {}
        if info.get("LIM") != "1" or info.get("Z_CUR") != "1":
            return True
        if not (hasattr(self.controller, "home_all_sync") or hasattr(self.controller, "home_all")):
            return True
        if self._abort_req:
            raise Interrupted(f"{phase_label}自动回零被中止")

        with self._events_lock:
            self._home_done_evt.clear()
            self._home_fail_reason = ""
        self._set_state(status=status_str, message=f"正在执行{phase_label}自动回零 (XYZ)…")
        before_ts = snap0.get("telemetry_at")

        if hasattr(self.controller, "home_all_sync"):
            self.controller.home_all_sync()
        else:
            if not self.controller.home_all():
                if strict_fail:
                    raise RuntimeError(f"无法发起{phase_label}自动回零校准")
                return False

        deadline = self.clock() + 90.0
        saw_motion = False
        while self.clock() < deadline:
            if self._abort_req:
                raise Interrupted(f"{phase_label}自动回零被中止")
            with self._events_lock:
                if self._fault_reason:
                    raise RuntimeError(self._fault_reason)
                if self._home_fail_reason:
                    if strict_fail:
                        raise RuntimeError(f"{phase_label}自动回零失败：{self._home_fail_reason}")
                    return False
                evt_done = self._home_done_evt.is_set()
            c_snap = self.controller.snapshot()
            if c_snap.get("connection") != "ready":
                if strict_fail:
                    raise RuntimeError(f"{phase_label}自动回零期间设备断开连接")
                return False
            tel = c_snap.get("telemetry") or {}
            st = tel.get("STATE", "IDLE")
            zs = tel.get("ZS", "IDLE")
            if st != "IDLE" or zs != "IDLE":
                saw_motion = True
            tel_at = c_snap.get("telemetry_at")
            fresh_after = (
                before_ts is None
                or not isinstance(tel_at, (int, float))
                or tel_at > before_ts
            )
            homed_ok = tel.get("XH") == "1" and tel.get("YH") == "1" and tel.get("ZH") == "1"
            if evt_done and st == "IDLE" and zs == "IDLE":
                if not homed_ok:
                    if strict_fail:
                        raise RuntimeError(f"{phase_label}自动回零完成但原点标志未置位，已禁止出光")
                    return False
                return True
            if saw_motion and fresh_after and st == "IDLE" and zs == "IDLE":
                if not homed_ok:
                    if strict_fail:
                        raise RuntimeError(f"{phase_label}自动回零异常退出（未建立 XYZ 原点），已禁止出光")
                    return False
                return True
            # 兼容同步立即完成但不发异步事件的测试桩
            if (not isinstance(tel_at, (int, float))) and st == "IDLE" and zs == "IDLE" and homed_ok:
                return True
            self.sleep_fn(0.03)
        if strict_fail:
            raise RuntimeError(f"{phase_label}自动回零校准超时（90 s），已中止打印")
        return False

    def _home_all_before_job(self) -> None:
        """每个打印任务开始前自动执行一次 XYZ 一键回零校准，确保工作原点与防撞限位精准有效。"""
        self._execute_home_all(phase_label="打印前", status_str="preparing", strict_fail=True)

    def _home_all_after_job(self) -> bool:
        """每个打印任务正常完成后自动执行一次 XYZ 回零归位，并将 Z 轴停靠至 -1.0 mm 防过流待机位。"""
        ok = self._execute_home_all(phase_label="打印完成后", status_str="cooldown", strict_fail=False)
        if ok and not self._abort_req:
            try:
                tel = (self.controller.snapshot() or {}).get("telemetry") or {}
                cur_zm = None
                if "ZM" in tel or "ZT" in tel:
                    cur_zm = float(tel["ZM"]) if "ZM" in tel else float(tel["ZT"]) * 12.0
                if cur_zm is None or cur_zm > -0.85:
                    self._set_state(status="cooldown", message="打印完成回零后，Z 轴正在停靠至 -1.0 mm 防过流待机位…")
                    self._move_z_and_verify(-1.0)
            except Exception:
                pass
        return ok

    def _move_z_and_verify(self, z_cmd: float) -> None:
        """下发 Z_GOTO 并通过新鲜遥测 ZM 闭环核验到达目标焦面，若首帧未到位则自动重试一次。"""
        last_zm = None
        for attempt in range(2):
            if self._abort_req:
                raise Interrupted("打印在料高就位阶段被中止")
            with self._events_lock:
                self._z_goto_fail_reason = ""
            suffix = "（自动重试）" if attempt > 0 else ""
            self._set_state(message=f"正在移动 Z 轴至工作焦面 {z_cmd:.2f} mm{suffix}…")
            before_ts = self.controller.snapshot().get("telemetry_at")
            self.controller.z_goto(z_cmd, rpm=45, sync=True)
            after_ts = self.controller.snapshot().get("telemetry_at")
            wait_after = (
                max(before_ts, after_ts)
                if isinstance(before_ts, (int, float)) and isinstance(after_ts, (int, float))
                else after_ts
            )
            self.calibration.wait_motion_idle(self.controller, timeout=20.0, after_telemetry_at=wait_after)
            with self._events_lock:
                z_fail = getattr(self, "_z_goto_fail_reason", "")
            tel = self.controller.snapshot().get("telemetry") or {}
            last_zm = None
            if "ZM" in tel or "ZT" in tel:
                try:
                    last_zm = float(tel["ZM"]) if "ZM" in tel else float(tel["ZT"]) * 12.0
                except (TypeError, ValueError):
                    last_zm = None
            reached = (not z_fail) and (last_zm is None or abs(last_zm - z_cmd) <= 0.35)
            if reached:
                return
            if attempt == 0:
                self.sleep_fn(0.15)
                continue
            detail_msg = f"当前实测 {last_zm:.2f} mm" if last_zm is not None else "实测坐标未知"
            if z_fail:
                detail_msg += f"，原因 {z_fail}"
            raise RuntimeError(f"Z 轴未能到达目标焦面 {z_cmd:.2f} mm（{detail_msg}），已中止打印以防失焦")

    def _prepare_z_height(self, z_policy: dict) -> int:
        """按定料高策略移动 Z 轴至焦面，等待新鲜遥测闭环核验停稳，并返回精确焦面坐标 (µm)。"""
        mode = str(z_policy.get("mode", "manual_direct"))
        if mode == "auto_probe":
            # 自动接触测高已取消：历史作业兼容回退至按板厚推算或沿用手动焦面
            mode = "manual_thickness" if z_policy.get("thickness_mm") is not None else "manual_direct"
        if self.calibration is not None:
            if mode == "manual_thickness":
                if z_policy.get("thickness_mm") is not None:
                    h = self.calibration.set_manual_thickness(float(z_policy["thickness_mm"]))
                else:
                    h = self.calibration.get_height_state()
                target_z = h.get("z_focus_mm")
            else:
                h = self.calibration.get_height_state()
                target_z = z_policy.get("z_focus_mm")
                if target_z is None:
                    target_z = h.get("z_focus_mm")
            if target_z is not None:
                z_cmd = round(max(WORK_Z_MIN_MM, min(0.0, float(target_z))), 2)
                self._move_z_and_verify(z_cmd)
                return int(round(z_cmd * 1000.0))

        tel = self.controller.snapshot().get("telemetry") or {}
        try:
            cur_z = max(WORK_Z_MIN_MM, min(0.0, float(tel.get("ZM", 0.0))))
        except (TypeError, ValueError):
            cur_z = 0.0
        z_cmd = round(cur_z, 2)
        if abs(z_cmd) > 0.001 and self.calibration is not None:
            self._move_z_and_verify(z_cmd)
        return int(round(z_cmd * 1000.0))

    @staticmethod
    def _build_mapped_segments(
        path: Path,
        cur_x_um: int,
        cur_y_um: int,
        base_z_um: int,
    ) -> list[JobSegment]:
        """将 .mtjob 相对焦面 Z 坐标映射到实机焦面 base_z_um，过滤零长段并拆分任何 3D 联动段。"""
        raw_segs = [seg for _, seg in iter_mtjob_segments(path, start_index=1)]
        if not raw_segs:
            return []

        z_offset_um = int(base_z_um) if (raw_segs[0].z_um == 0 and int(base_z_um) < 0) else 0
        min_z_um = int(round(WORK_Z_MIN_MM * 1000.0))

        mapped: list[JobSegment] = []
        prev_x, prev_y, prev_z = int(cur_x_um), int(cur_y_um), int(base_z_um)
        for seg in raw_segs:
            mz = max(min_z_um, min(0, int(seg.z_um) + z_offset_um))
            dx = seg.x_um - prev_x
            dy = seg.y_um - prev_y
            dz = mz - prev_z
            if dx == 0 and dy == 0 and dz == 0:
                continue
            if dz != 0 and (dx != 0 or dy != 0 or seg.laser_permille > 0):
                mapped.append(
                    JobSegment(
                        x_um=prev_x,
                        y_um=prev_y,
                        z_um=mz,
                        feed_um_s=6000,
                        laser_permille=0,
                        min_power_permille=0,
                        fan_flag=seg.fan_flag,
                        pass_idx=seg.pass_idx,
                        flags=SEG_FLAG_Z_ONLY,
                    )
                )
                prev_z = mz
                if dx != 0 or dy != 0:
                    mapped.append(
                        JobSegment(
                            x_um=seg.x_um,
                            y_um=seg.y_um,
                            z_um=mz,
                            feed_um_s=seg.feed_um_s,
                            laser_permille=seg.laser_permille,
                            min_power_permille=seg.min_power_permille,
                            fan_flag=seg.fan_flag,
                            pass_idx=seg.pass_idx,
                            flags=seg.flags,
                        )
                    )
            else:
                mapped.append(
                    JobSegment(
                        x_um=seg.x_um,
                        y_um=seg.y_um,
                        z_um=mz,
                        feed_um_s=seg.feed_um_s,
                        laser_permille=seg.laser_permille,
                        min_power_permille=seg.min_power_permille,
                        fan_flag=seg.fan_flag,
                        pass_idx=seg.pass_idx,
                        flags=seg.flags,
                    )
                )
            prev_x, prev_y, prev_z = seg.x_um, seg.y_um, mz
        return mapped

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
                retries_on_link += 1
                if retries_on_link > 2:
                    raise
                self.sleep_fn(0.05)

    def _send_eng_packet_with_retry(self, cmd: str) -> dict:
        """向 STM32 提交一条 ENG_ROW / ENG_CONT 帧，自动处理队满退避与丢 ACK 幂等重试。"""
        retries_on_link = 0
        while True:
            if self._abort_req:
                raise Interrupted("打印已被用户中止")
            with self._events_lock:
                if self._fault_reason:
                    raise RuntimeError(self._fault_reason)
            try:
                return self.controller.eng_row_packet(cmd)
            except Rejected as exc:
                if "QUEUE_FULL" in str(exc):
                    self.sleep_fn(0.025)
                    continue
                raise
            except LinkError:
                retries_on_link += 1
                if retries_on_link > 2:
                    raise
                self.sleep_fn(0.05)

    def _sync_progress_from_tel(
        self,
        progress_offset: int = 0,
        expected_job_id: int | None = None,
    ) -> tuple[str, int, int]:
        snap = self.controller.snapshot()
        tel = snap.get("telemetry") or {}
        if expected_job_id is not None and "PJ" in tel:
            try:
                if int(tel["PJ"]) != int(expected_job_id):
                    return "STALE", max(0, self.state["completed_segments"] - progress_offset), self.state["queue_free"]
            except (TypeError, ValueError):
                pass
        pr = str(tel.get("PR", "IDLE"))
        try:
            pc = int(tel.get("PC", 0))
        except (TypeError, ValueError):
            pc = max(0, self.state["completed_segments"] - progress_offset)
        try:
            pf = int(tel.get("PF", self.state["queue_free"]))
        except (TypeError, ValueError):
            pf = self.state["queue_free"]
        self._set_state(
            completed_segments=max(self.state["completed_segments"], progress_offset + pc),
            queue_free=pf,
        )
        return pr, pc, pf

    def _stop_timelapse_safe(self, use_tl: bool) -> None:
        if not use_tl or self.timelapse is None:
            return
        try:
            threading.Thread(target=self.timelapse.stop, daemon=True, name="timelapse-finish").start()
        except Exception:
            pass

    def _stream_single_raster_pass(
        self,
        rows: list,
        stm_job_id: int,
        rpm: int,
        max_pm: int,
        overscan_um: int,
        backlash_um: int,
        sweep_mode: int,
        scan_axis: int,
        axis_tag: str,
        unit_name: str,
        tl_started: bool,
        progress_offset: int,
    ) -> int:
        """执行单遍 STM32 硬件光栅会话（ENG_BEGIN -> 16 行滑动窗口 -> ENG_FIN -> PRINT_DONE）。"""
        total_rows = len(rows)
        if total_rows == 0:
            return 0

        self._done_evt.clear()
        self._set_state(
            stm_job_id=stm_job_id,
            status="prefilling",
            message=f"正在启动硬件光栅扫描（{axis_tag}，共 {total_rows} {unit_name}，{rpm} RPM）…",
        )

        ack_begin = None
        for attempt in range(5):
            try:
                ack_begin = self.controller.eng_begin(
                    stm_job_id, total_rows, rpm, max_pm, overscan_um, backlash_um, sweep_mode, scan_axis=scan_axis
                )
                break
            except Rejected as exc:
                if "INTERLOCK" in str(exc) and attempt < 4:
                    t_chk = self.controller.snapshot().get("telemetry") or {}
                    if t_chk.get("XH") == "1" and t_chk.get("YH") == "1" and t_chk.get("ZH") == "1":
                        self.sleep_fn(0.12)
                        continue
                raise
        assert ack_begin is not None
        stm32_has_g8 = (self.controller.snapshot().get("info") or {}).get("G8") == "1"
        queue_free = int(ack_begin.get("FREE", 16))
        self._set_state(status="running", queue_free=queue_free, message=f"正在硬件光栅雕刻（{axis_tag} 0/{total_rows} {unit_name}）…")

        submitted = 0
        fin_sent = False
        last_stat_check = self.clock()

        while True:
            if self._abort_req:
                raise Interrupted("打印已被用户中止")
            with self._events_lock:
                fault = self._fault_reason
            if fault:
                raise RuntimeError(fault)

            if self._pause_req and self.state["status"] == "running":
                self._pause_req = False
                self._set_state(status="pausing", message="正在关光并暂停光栅扫描…")
                self.controller.print_pause(stm_job_id)
                if tl_started and self.timelapse is not None:
                    self.timelapse.pause()
                self._set_state(status="paused", message="光栅雕刻已暂停（激光已关）")

            if self._resume_req and self.state["status"] in ("paused", "pausing"):
                self._resume_req = False
                self.controller.print_resume(stm_job_id)
                if tl_started and self.timelapse is not None:
                    self.timelapse.resume()
                self._set_state(status="running", message="已恢复硬件光栅雕刻…")

            if submitted < total_rows and queue_free >= RASTER_LOW_WATERMARK_FREE and self.state["status"] == "running":
                row_id = submitted + 1
                send_row = rows[submitted]
                if send_row.fmt == RASTER_FMT_GRAY8 and not stm32_has_g8:
                    send_row = send_row.to_gray4()
                packets = format_eng_row_packets(stm_job_id, row_id, send_row)
                ack_row = {}
                for pkt in packets:
                    ack_row = self._send_eng_packet_with_retry(pkt)
                submitted = int(ack_row.get("ACC", row_id))
                queue_free = int(ack_row.get("FREE", max(0, queue_free - 1)))
                self._set_state(
                    submitted_segments=progress_offset + submitted,
                    queue_free=queue_free,
                    message=f"正在硬件光栅雕刻（{axis_tag} {self.state['completed_segments'] - progress_offset}/{total_rows} {unit_name}）…",
                )
                continue

            if submitted >= total_rows and not fin_sent:
                self.controller.eng_fin(stm_job_id)
                fin_sent = True

            pr, _, tel_free = self._sync_progress_from_tel(
                progress_offset=progress_offset, expected_job_id=stm_job_id
            )
            if tel_free > queue_free:
                queue_free = tel_free

            if self._done_evt.is_set():
                with self._events_lock:
                    if self._fault_reason:
                        raise RuntimeError(self._fault_reason)
                break

            if fin_sent and pr == "DONE":
                break

            if self.clock() - last_stat_check >= 0.35:
                last_stat_check = self.clock()
                stat = self.controller.print_stat()
                st_name = stat.get("ST", "")
                stat_job_ok = True
                if "JOB" in stat:
                    try:
                        stat_job_ok = int(stat["JOB"]) == int(stm_job_id)
                    except (TypeError, ValueError):
                        stat_job_ok = True
                if stat_job_ok and "DONE" in stat:
                    try:
                        self._set_state(
                            completed_segments=max(self.state["completed_segments"], progress_offset + int(stat["DONE"]))
                        )
                    except ValueError:
                        pass
                if stat_job_ok and "FREE" in stat:
                    try:
                        queue_free = int(stat["FREE"])
                        self._set_state(queue_free=queue_free)
                    except ValueError:
                        pass
                if stat_job_ok and st_name == "DONE":
                    break
                if st_name == "FAULT":
                    raise RuntimeError(f"STM32 报告故障 FLT={stat.get('FLT', '?')}")
                if st_name == "ABORT":
                    raise Interrupted("STM32 打印已中止")
                if st_name == "PAUSED" and self.state["status"] == "running":
                    if tl_started and self.timelapse is not None:
                        self.timelapse.pause()
                    self._set_state(status="paused", message="设备已暂停光栅雕刻")

            self.sleep_fn(0.015)

        self._set_state(completed_segments=progress_offset + total_rows)
        return total_rows

    def _run_raster_phase(
        self,
        path: Path,
        meta: dict,
        stm_job_id: int,
        tl_started: bool,
        progress_offset: int,
    ) -> int:
        """执行硬件光栅扫描阶段（支持单遍 X/Y/45°/135° 及 45°+135° 双遍交叉自动连续推流）。"""
        rows = [row for _, row in iter_mtjob_raster_rows(path)]
        total_rows = len(rows)
        if total_rows == 0:
            return 0

        rcfg = dict(meta.get("raster_cfg") or {})
        rpm = max(15, min(220, int(rcfg.get("rpm", 90))))
        max_pm = max(1, min(1000, int(rcfg.get("max_permille", 300))))
        overscan_um = max(1000, min(15000, int(round(float(rcfg.get("overscan_mm", 4.0)) * 1000.0))))
        backlash_um = max(0, min(3000, int(round(float(rcfg.get("backlash_mm", 0.0)) * 1000.0))))
        sweep_mode = 1 if int(rcfg.get("sweep_mode", 0)) == 1 else 0
        scan_axis = normalize_raster_scan_axis(rcfg.get("scan_axis", 0))

        if scan_axis == RASTER_AXIS_CROSS45:
            p1 = max(0, min(total_rows, int(rcfg.get("pass1_rows", 0) or 0)))
            passes = [
                (RASTER_AXIS_D45, rows[:p1], "45°斜扫(1/2)"),
                (RASTER_AXIS_D135, rows[p1:], "135°斜扫(2/2)"),
            ]
            done_total = 0
            cur_job_id = stm_job_id
            started_any = False
            for p_axis, p_rows, p_tag in passes:
                if not p_rows:
                    continue
                if started_any:
                    cur_job_id = self._next_stm_job_id()
                started_any = True
                done_total += self._stream_single_raster_pass(
                    rows=p_rows,
                    stm_job_id=cur_job_id,
                    rpm=rpm,
                    max_pm=max_pm,
                    overscan_um=overscan_um,
                    backlash_um=backlash_um,
                    sweep_mode=sweep_mode,
                    scan_axis=p_axis,
                    axis_tag=p_tag,
                    unit_name="行",
                    tl_started=tl_started,
                    progress_offset=progress_offset + done_total,
                )
            return done_total

        axis_tag = raster_axis_label(scan_axis)
        unit_name = raster_axis_unit_name(scan_axis)
        return self._stream_single_raster_pass(
            rows=rows,
            stm_job_id=stm_job_id,
            rpm=rpm,
            max_pm=max_pm,
            overscan_um=overscan_um,
            backlash_um=backlash_um,
            sweep_mode=sweep_mode,
            scan_axis=scan_axis,
            axis_tag=axis_tag,
            unit_name=unit_name,
            tl_started=tl_started,
            progress_offset=progress_offset,
        )

    def _run_vector_phase(
        self,
        path: Path,
        meta: dict,
        stm_job_id: int,
        base_z_um: int,
        tl_started: bool,
        progress_offset: int,
    ) -> int:
        """执行精准闭环矢量打印阶段（PRINT_BEGIN -> 预填充 16 段 -> PRINT_START -> 3 段批推流 -> PRINT_FIN）。"""
        tel_now = self.controller.snapshot().get("telemetry") or {}
        try:
            cur_x_um = int(round(float(tel_now.get("X", 0.0)) * 1000.0))
            cur_y_um = int(round(float(tel_now.get("Y", 0.0)) * 1000.0))
        except (TypeError, ValueError):
            cur_x_um, cur_y_um = 0, 0

        mapped_segs = self._build_mapped_segments(path, cur_x_um, cur_y_um, base_z_um)
        if not mapped_segs:
            return 0
        total_vec = len(mapped_segs)
        first_nonzero_min = next(
            (int(s.min_power_permille) for s in mapped_segs if s.laser_permille > 0 and s.min_power_permille > 0),
            None,
        )
        meta_min = int(meta.get("min_power_permille", 0) or 0)
        # 初始全局底限：优先采用首条出光段的图层底限（若非零）或包头 min_power_permille
        first_burn_seg = next((s for s in mapped_segs if s.laser_permille > 0), None)
        if first_burn_seg is not None and int(first_burn_seg.min_power_permille) >= 0:
            init_min_power = int(first_burn_seg.min_power_permille) if first_nonzero_min is not None else meta_min
        else:
            init_min_power = meta_min
        info_map = self.controller.snapshot().get("info") or {}
        try:
            pver_num = int(info_map.get("PVER", 0) or 0)
        except (TypeError, ValueError):
            pver_num = 0
        stm32_has_pmin = (
            (pver_num >= 3 or info_map.get("PMIN") == "1")
            and hasattr(self.controller, "print_set_min_power")
        )

        self._done_evt.clear()
        self._set_state(
            stm_job_id=stm_job_id,
            total_segments=progress_offset + total_vec,
            status="prefilling",
            message="正在预填充 STM32 矢量打印规划队列…",
        )

        ack_begin = None
        for attempt in range(5):
            try:
                ack_begin = self.controller.print_begin(stm_job_id, total_vec, min_power=init_min_power)
                break
            except Rejected as exc:
                if "INTERLOCK" in str(exc) and attempt < 4:
                    t_chk = self.controller.snapshot().get("telemetry") or {}
                    if t_chk.get("XH") == "1" and t_chk.get("YH") == "1" and t_chk.get("ZH") == "1":
                        self.sleep_fn(0.12)
                        continue
                raise
        assert ack_begin is not None
        queue_free = int(ack_begin.get("FREE", 64))
        self._set_state(queue_free=queue_free)

        seg_iter = iter(enumerate(mapped_segs, start=1))
        pending_buf: list[tuple[int, object]] = []
        active_min_power = init_min_power

        def fill_pending(want: int = 3):
            while len(pending_buf) < want:
                try:
                    pending_buf.append(next(seg_iter))
                except StopIteration:
                    break

        def send_next_batch() -> tuple[dict, int]:
            """按图层 min_power_permille 边界切分 1..3 段批；若新固件支持 PMIN=1 且图层底限变化则先切换。"""
            nonlocal active_min_power
            fill_pending(3)
            if not pending_buf:
                return {}, 0
            seg1_id = pending_buf[0][0]
            batch_items = [pending_buf[0][1]]
            target_min: int | None = None
            first_seg = batch_items[0]
            if getattr(first_seg, "laser_permille", 0) > 0:
                target_min = int(getattr(first_seg, "min_power_permille", 0))

            for _sid, cand in pending_buf[1:3]:
                if getattr(cand, "laser_permille", 0) > 0:
                    cand_min = int(getattr(cand, "min_power_permille", 0))
                    if target_min is None:
                        target_min = cand_min
                    elif stm32_has_pmin and cand_min != target_min:
                        break
                batch_items.append(cand)

            if stm32_has_pmin and target_min is not None and target_min != active_min_power:
                self.controller.print_set_min_power(stm_job_id, target_min)
                active_min_power = target_min

            ack_seg, packed = self._send_batch_with_retry(stm_job_id, seg1_id, batch_items)
            del pending_buf[:packed]
            return ack_seg, packed

        prefill_need = min(PREFILL_TARGET, total_vec)
        submitted = 0
        while submitted < prefill_need:
            ack_seg, packed = send_next_batch()
            if packed == 0:
                break
            submitted = int(ack_seg.get("ACC", submitted + packed))
            queue_free = int(ack_seg.get("FREE", max(0, queue_free - packed)))
            self._set_state(submitted_segments=progress_offset + submitted, queue_free=queue_free)

        if self._abort_req:
            raise Interrupted("打印在预填充阶段被中止")

        self.controller.print_start(stm_job_id)
        self._set_state(status="running", message="正在打印…")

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

            if self._pause_req and self.state["status"] == "running":
                self._pause_req = False
                self._set_state(status="pausing", message="正在关光并受控减速暂停…")
                self.controller.print_pause(stm_job_id)
                if tl_started and self.timelapse is not None:
                    self.timelapse.pause()
                self._set_state(status="paused", message="打印已暂停（激光已关）")

            if self._resume_req and self.state["status"] in ("paused", "pausing"):
                self._resume_req = False
                while submitted < total_vec and queue_free >= LOW_WATERMARK_FREE:
                    ack_seg, packed = send_next_batch()
                    if packed == 0:
                        break
                    submitted = int(ack_seg.get("ACC", submitted + packed))
                    queue_free = int(ack_seg.get("FREE", queue_free))
                    self._set_state(submitted_segments=progress_offset + submitted, queue_free=queue_free)
                self.controller.print_resume(stm_job_id)
                if tl_started and self.timelapse is not None:
                    self.timelapse.resume()
                self._set_state(status="running", message="已恢复打印…")

            if submitted < total_vec and queue_free >= LOW_WATERMARK_FREE and self.state["status"] == "running":
                ack_seg, packed = send_next_batch()
                if packed > 0:
                    submitted = int(ack_seg.get("ACC", submitted + packed))
                    queue_free = int(ack_seg.get("FREE", queue_free))
                    self._set_state(submitted_segments=progress_offset + submitted, queue_free=queue_free)
                    continue

            if submitted >= total_vec and not fin_sent:
                self.controller.print_fin(stm_job_id)
                fin_sent = True

            pr, _, tel_free = self._sync_progress_from_tel(progress_offset=progress_offset)
            if tel_free > queue_free:
                queue_free = tel_free

            if self._done_evt.is_set():
                with self._events_lock:
                    if self._fault_reason:
                        raise RuntimeError(self._fault_reason)
                break

            if fin_sent and pr == "DONE":
                break

            if self.clock() - last_stat_check >= 0.35:
                last_stat_check = self.clock()
                stat = self.controller.print_stat()
                st_name = stat.get("ST", "")
                if "DONE" in stat:
                    try:
                        self._set_state(
                            completed_segments=max(self.state["completed_segments"], progress_offset + int(stat["DONE"]))
                        )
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

        self._set_state(completed_segments=progress_offset + total_vec)
        return total_vec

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
        job_session_started = False
        job_uuid = self.state["job_uuid"]
        total_raster_rows = int(meta.get("total_raster_rows", 0) or 0)
        total_vector_segs = int(meta.get("total_segments", 0) or 0)
        cooldown_s = 0 if skip_cooldown_for_test else max(0, int(meta.get("fan_cooldown_s", 25)))

        self.controller.add_event_listener(self._on_device_event)
        try:
            # 0. 开启整任务打印会话：响唯一 1 声 0.5 s 开始提示音，且 WS2812 灯光全程锁定为作业状态
            if hasattr(self.controller, "job_session_start"):
                self.controller.job_session_start()
                job_session_started = True

            # 1. 每个打印任务开始前自动执行一次 XYZ 一键回零校准
            self._home_all_before_job()
            if self._abort_req:
                raise Interrupted("打印在自动回零阶段被中止")

            # 2. 料高就位并获取精确焦面 Z (µm)
            base_z_um = self._prepare_z_height(z_policy)
            if self._abort_req:
                raise Interrupted("打印在准备阶段被中止")

            # 3. 开启排烟风扇（40W 打印强制排烟）
            self.controller.set_fan_sync(True)
            fan_on = True

            # 4. 按次可选延时摄影（严格默认关闭；摄像头不可用时告警但不阻断打印）
            if use_tl:
                cam_ready = (self.camera is not None and self.camera.latest_full() is not None)
                if self.timelapse is not None and cam_ready:
                    tl_order_id = str(self.state.get("order_id") or "")
                    try:
                        tl_started = bool(self.timelapse.start(use_tl_interval, job_id=job_uuid, order_id=tl_order_id))
                    except TypeError:
                        tl_started = bool(self.timelapse.start(use_tl_interval, job_id=job_uuid))
                    if not tl_started:
                        self._set_state(timelapse_warning="延时摄影启动失败，已继续打印")
                else:
                    self._set_state(timelapse_warning="摄像头未就绪，已跳过本次延时摄影并继续打印")

            done_units = 0
            # 5. 阶段 A：若包含硬件光栅行，先执行原生光栅扫描引擎 (ENG_*)
            if total_raster_rows > 0:
                done_units += self._run_raster_phase(
                    path, meta, stm_job_id, tl_started=tl_started, progress_offset=0
                )

            # 6. 阶段 B：若包含矢量段，继续执行精准闭环矢量引擎 (PRINT_*)
            if total_vector_segs > 0:
                vec_job_id = self._next_stm_job_id() if total_raster_rows > 0 else stm_job_id
                done_units += self._run_vector_phase(
                    path,
                    meta,
                    vec_job_id,
                    base_z_um=base_z_um,
                    tl_started=tl_started,
                    progress_offset=done_units,
                )

            if done_units == 0:
                raise RuntimeError("作业不包含任何有效可执行光栅行或矢量段")

            # 7. 打印完成：自动回零归位 (XYZ) -> 结束延时摄影 -> 延时排烟冷却 -> 关闭风扇
            self._set_state(total_segments=done_units, completed_segments=done_units, progress_pct=100.0)
            post_homed = True
            if not self._abort_req:
                post_homed = self._home_all_after_job()
            self._stop_timelapse_safe(tl_started)
            tl_started = False

            if cooldown_s > 0 and not self._abort_req:
                end_cool = self.clock() + cooldown_s
                while self.clock() < end_cool and not self._abort_req:
                    rem = max(0, int(round(end_cool - self.clock())))
                    self._set_state(
                        status="cooldown",
                        fan_cooldown_remaining_s=rem,
                        message=f"打印完成并已回零，延时排烟冷却中（剩余 {rem} s）…",
                    )
                    self.sleep_fn(0.25)

            if fan_on:
                try:
                    self.controller.set_fan_sync(False)
                except Exception:
                    pass
                fan_on = False

            # 8. 结束整任务会话：发出唯一 1 声 0.5 s 完成提示音，并退出作业状态灯效
            if job_session_started and hasattr(self.controller, "job_session_end"):
                try:
                    self.controller.job_session_end()
                except Exception:
                    pass
                job_session_started = False

            self._set_state(
                status="completed",
                fan_cooldown_remaining_s=0,
                message="打印任务已完成并自动回零" if post_homed else "打印任务已完成（自动回零未确认，请手动检查）",
                error="",
            )

        except Interrupted as exc:
            self._stop_timelapse_safe(tl_started)
            try:
                self.controller.print_abort()
            except Exception:
                pass
            if job_session_started and hasattr(self.controller, "job_session_abort"):
                try:
                    self.controller.job_session_abort()
                except Exception:
                    pass
                job_session_started = False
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
            if job_session_started and hasattr(self.controller, "job_session_abort"):
                try:
                    self.controller.job_session_abort()
                except Exception:
                    pass
                job_session_started = False
            if fan_on and "OVER_TEMP" not in str(exc):
                try:
                    self.controller.set_fan_sync(False)
                except Exception:
                    pass
            self._set_state(status="failed", message=f"打印失败：{exc}", error=str(exc))
        finally:
            self.controller.remove_event_listener(self._on_device_event)
