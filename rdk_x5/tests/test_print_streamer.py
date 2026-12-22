"""PrintStreamer 流控推流器、JobQueueManager 自动启动与延时摄影联动测试。"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import calibration, job_queue, mt_job, print_streamer, timelapse
from mt_laser_device.usb_link import LinkError, Rejected


class FakeCamera:
    def __init__(self, ready: bool = True):
        self.ready = ready
        self.counter = 0

    def snapshot(self):
        return {"status": "running" if self.ready else "off", "tier": "T2" if self.ready else "T0"}

    def latest_full(self):
        if not self.ready:
            return None
        self.counter += 1
        return (b"\xff\xd8fakejpeg\xff\xd9", float(self.counter))


class FakePrintController:
    """模拟 STM32 64 段队列（支持模拟队满、丢 ACK 幂等、欠载暂停、暂停/恢复与急停中止）。"""

    def __init__(self, queue_cap: int = 18, inject_queue_full: int = 0, inject_drop_ack: int = 0,
                 inject_underrun_at: int = 0):
        self.lock = threading.RLock()
        self.listeners = []
        self.local_lock = False
        self.queue_cap = queue_cap
        self.inject_queue_full = inject_queue_full
        self.inject_drop_ack = inject_drop_ack
        self.inject_underrun_at = inject_underrun_at
        self.underrun_fired = False

        self.pr_state = "IDLE"
        self.job_id = 0
        self.total = 0
        self.accepted = 0
        self.completed = 0
        self.queued = []
        self.input_closed = False
        self.fan_history = []
        self.z_goto_history = []
        self.aim_history = []
        self.home_history = []
        self.step_history = []
        self.goto_history = []
        self.inhibited = False
        self.zm_mm = -20.0
        self.support_ry = True
        self.support_g8 = True
        self.support_r45 = True
        self.last_eng_scan_axis = None
        self.eng_sessions = []
        self._stop_sim = threading.Event()
        self._sim_thread = threading.Thread(target=self._sim_loop, daemon=True)
        self._sim_thread.start()

    def close(self):
        self._stop_sim.set()
        self._sim_thread.join(timeout=2)

    def add_event_listener(self, cb):
        with self.lock:
            self.listeners.append(cb)

    def remove_event_listener(self, cb):
        with self.lock:
            if cb in self.listeners:
                self.listeners.remove(cb)

    def _emit(self, code, detail="", kv=None):
        with self.lock:
            cbs = list(self.listeners)
        for cb in cbs:
            cb(code, detail, kv or {})

    def is_local_maintenance_locked(self):
        return self.local_lock

    def snapshot(self):
        with self.lock:
            free = max(0, self.queue_cap - len(self.queued))
            return {
                "connection": "ready",
                "inhibited": self.inhibited,
                "local_maintenance_lock": self.local_lock,
                "info": {
                    "PRINT": "1", "PQUEUE": str(self.queue_cap), "AIM": "1", "FAN": "1",
                    "Z_CUR": "1", "RASTER": "1", "RQUEUE": "16",
                    **({"RY": "1"} if self.support_ry else {}),
                    **({"G8": "1"} if self.support_g8 else {}),
                    **({"R45": "1"} if self.support_r45 else {}),
                },
                "telemetry": {
                    "X": "10.0", "Y": "10.0", "ZT": f"{self.zm_mm / 12.0:.3f}", "ZM": f"{self.zm_mm:.2f}",
                    "ORG": "1", "XH": "1", "YH": "1", "ZH": "1",
                    "STATE": "IDLE" if self.pr_state in ("IDLE", "DONE", "ABORT", "FAULT") else "PRINT",
                    "ZS": "IDLE",
                    "PR": self.pr_state,
                    "PJ": str(self.job_id),
                    "PA": str(self.accepted),
                    "PC": str(self.completed),
                    "PF": str(free),
                },
            }

    def set_fan_sync(self, enabled: bool):
        self.fan_history.append(bool(enabled))
        return {"EN": "1" if enabled else "0"}

    def z_goto(self, z_mm: float, rpm: int = 40, sync: bool = True):
        with self.lock:
            self.zm_mm = round(float(z_mm), 2)
        self.z_goto_history.append((round(z_mm, 2), rpm))
        return {"Z": f"{z_mm:.2f}", "RPM": str(rpm)}

    def aim(self, enabled: bool, permille: int = 50, sync: bool = True):
        pwr = int(permille if enabled else 0)
        self.aim_history.append((bool(enabled), pwr))
        return {"EN": "1" if enabled else "0", "PWR": str(pwr)}

    def unlock_controls(self):
        self.inhibited = False
        return True

    def home_all(self):
        self.home_history.append(("ALL",))
        return True

    def home_xy(self, axes: str = "XY"):
        self.home_history.append(("XY", str(axes)))
        return True

    def home_z(self):
        self.home_history.append(("Z",))
        return True

    def step(self, dx: float, dy: float, rpm: int = 45):
        self.step_history.append((float(dx), float(dy), int(rpm)))
        return True

    def goto_sync(self, x: float, y: float, rpm: int = 60):
        self.goto_history.append((float(x), float(y), int(rpm)))
        return {"X": f"{x:.2f}", "Y": f"{y:.2f}"}

    def print_begin(self, job_id: int, total_segments: int, min_power: int = 0):
        with self.lock:
            self.job_id = job_id
            self.total = total_segments
            self.accepted = 0
            self.completed = 0
            self.queued.clear()
            self.input_closed = False
            self.pr_state = "BUF"
            return {"JOB": str(job_id), "CAP": str(self.queue_cap), "FREE": str(self.queue_cap), "ST": "BUF"}

    def print_seg_batch(self, job_id: int, seg1_id: int, segments):
        with self.lock:
            if self.inject_queue_full > 0:
                self.inject_queue_full -= 1
                raise Rejected("NAK,1,PRINT_SEG,4,QUEUE_FULL")
            batch = list(segments[:3])
            new_ids = [seg1_id + i for i in range(len(batch)) if seg1_id + i > self.accepted]
            if len(self.queued) + len(new_ids) > self.queue_cap:
                raise Rejected("NAK,1,PRINT_SEG,4,QUEUE_FULL")
            for sid in new_ids:
                self.queued.append(sid)
                self.accepted = sid
            free = self.queue_cap - len(self.queued)
            if self.inject_drop_ack > 0:
                # 模拟写入成功但回 ACK 丢失 -> 推流器应幂等重发同一批而不丢段
                self.inject_drop_ack -= 1
                raise LinkError("simulated lost ACK")
            return ({"JOB": str(job_id), "ACC": str(self.accepted), "FREE": str(free)}, len(batch))

    def print_start(self, job_id: int):
        with self.lock:
            self.pr_state = "RUN"
            return {"JOB": str(job_id), "ST": "RUN"}

    def print_pause(self, job_id: int):
        with self.lock:
            self.pr_state = "PAUSED"
        self._emit("PRINT_PAUSED", f"JOB={job_id},SEG={self.completed}")
        return {"JOB": str(job_id), "ST": "PAUSED"}

    def print_resume(self, job_id: int):
        with self.lock:
            self.pr_state = "RUN"
            return {"JOB": str(job_id), "ST": "RUN"}

    def print_fin(self, job_id: int):
        with self.lock:
            self.input_closed = True
            return {"JOB": str(job_id), "CLOSED": "1"}

    def print_abort(self):
        with self.lock:
            self.queued.clear()
            self.pr_state = "ABORT"
            return {"ST": "ABORTED"}

    def stop_motion(self, emergency=False):
        self.print_abort()
        if emergency:
            self.inhibited = True
            self._emit("ESTOP", "REMOTE")

    def print_stat(self):
        with self.lock:
            return {
                "ST": self.pr_state,
                "JOB": str(self.job_id),
                "ACC": str(self.accepted),
                "DONE": str(self.completed),
                "FREE": str(max(0, self.queue_cap - len(self.queued))),
                "CLOSED": "1" if self.input_closed else "0",
                "FLT": "0",
            }

    def eng_begin(self, job_id: int, total_rows: int, rpm: int, max_permille: int,
                  overscan_um: int, backlash_um: int = 0, sweep_mode: int = 0, scan_axis: int = 0):
        with self.lock:
            self.job_id = job_id
            self.total = total_rows
            self.accepted = 0
            self.completed = 0
            self.queued.clear()
            self.input_closed = False
            self.pr_state = "RUN"
            self.last_eng_scan_axis = int(scan_axis)
            self.eng_sessions.append({
                "job_id": int(job_id),
                "total_rows": int(total_rows),
                "rpm": int(rpm),
                "max_permille": int(max_permille),
                "scan_axis": int(scan_axis),
            })
            self.eng_packets = []
            return {"JOB": str(job_id), "CAP": "16", "FREE": "16", "ST": "BUF"}

    def eng_row_packet(self, cmd: str):
        with self.lock:
            self.eng_packets.append(cmd)
            parts = cmd.split("=", 1)[1].split(",")
            row_id = int(parts[1])
            if cmd.startswith("ENG_ROW="):
                # 简化仿真：每当整行完结即入队（测多包时仅末包计一次）
                npix = int(parts[5])
                fmt = parts[7]
                hex_part = parts[8]
                rx_px = (len(hex_part) * 4) if fmt == "B" else (len(hex_part) // 2 if fmt == "8" else len(hex_part))
                self._cur_row_npix = npix
                self._cur_row_fmt = fmt
                done_row = rx_px >= npix
            else:
                off = int(parts[2])
                hex_part = parts[3]
                add_px = (len(hex_part) * 4) if self._cur_row_fmt == "B" else (len(hex_part) // 2 if self._cur_row_fmt == "8" else len(hex_part))
                rx_px = off + add_px
                done_row = rx_px >= self._cur_row_npix
            if done_row and row_id > self.accepted:
                if len(self.queued) >= 16:
                    raise Rejected("NAK,1,ENG_ROW,4,QUEUE_FULL")
                self.queued.append(row_id)
                self.accepted = row_id
            free = max(0, 16 - len(self.queued))
            return {"JOB": str(self.job_id), "ROW": str(row_id), "DONE_ROW": "1" if done_row else "0",
                    "ACC": str(self.accepted), "FREE": str(free)}

    def eng_fin(self, job_id: int):
        with self.lock:
            self.input_closed = True
            return {"JOB": str(job_id), "CLOSED": "1"}

    def _sim_loop(self):
        while not self._stop_sim.is_set():
            emit_ev = None
            with self.lock:
                if self.pr_state == "RUN":
                    if self.inject_underrun_at > 0 and not self.underrun_fired and self.completed >= self.inject_underrun_at:
                        self.underrun_fired = True
                        self.pr_state = "PAUSED"
                        emit_ev = ("PRINT_UNDERRUN", f"JOB={self.job_id},SEG={self.completed}")
                    elif self.queued:
                        self.completed = self.queued.pop(0)
                    elif self.input_closed and self.completed >= self.total:
                        self.pr_state = "DONE"
                        emit_ev = ("PRINT_DONE", f"JOB={self.job_id},DONE={self.completed}")
            if emit_ev:
                self._emit(emit_ev[0], emit_ev[1])
            time.sleep(0.008)


def make_job_file(path: Path, count: int = 24, timelapse_enabled: bool = False) -> Path:
    segs = [mt_job.JobSegment(10000, 20000, 0, 50000, 0, 0, 1, 0)]
    for i in range(2, count + 1):
        segs.append(mt_job.JobSegment(10000 + (i - 1) * 2000, 20000, 0, 40000, 500, 80, 1, 0))
    mt_job.write_mtjob(
        path,
        {
            "name": "test_job",
            "fan_cooldown_s": 0,
            "timelapse": {"enabled": timelapse_enabled, "interval_s": 5},
        },
        segs,
    )
    return path


class PrintStreamerTests(unittest.TestCase):
    def test_queue_full_lost_ack_idempotency_and_default_timelapse_off(self):
        ctrl = FakePrintController(queue_cap=18, inject_queue_full=2, inject_drop_ack=1)
        cam = FakeCamera(ready=True)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tl = timelapse.TimelapseController(cam, root=Path(tmp) / "tl", binary="no-ffmpeg")
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.set_manual_direct(-22.5)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal, timelapse=tl, camera=cam)
                pkg = make_job_file(Path(tmp) / "a.mtjob", count=25, timelapse_enabled=False)

                strm.start(pkg, skip_cooldown_for_test=True)
                strm.join(timeout=8.0)
                snap = strm.snapshot()
                self.assertEqual(snap["status"], "completed")
                self.assertEqual(snap["completed_segments"], 25)
                self.assertFalse(snap["timelapse_enabled"])
                # 默认关闭：延时摄影未拍摄任何帧
                self.assertEqual(tl.snapshot()["frames"], 0)
                # Z 轴按标定焦面自动就位，风扇先开后关
                self.assertIn((-22.5, 45), ctrl.z_goto_history)
                self.assertEqual(ctrl.fan_history[0], True)
                self.assertEqual(ctrl.fan_history[-1], False)
        finally:
            ctrl.close()

    def test_underrun_pause_resume_and_timelapse_sync(self):
        ctrl = FakePrintController(queue_cap=64, inject_underrun_at=8)
        cam = FakeCamera(ready=True)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tl = timelapse.TimelapseController(cam, root=Path(tmp) / "tl", binary="no-ffmpeg")
                strm = print_streamer.PrintStreamer(ctrl, timelapse=tl, camera=cam)
                pkg = make_job_file(Path(tmp) / "b.mtjob", count=20, timelapse_enabled=True)
                strm.start(pkg, timelapse_enabled=True, timelapse_interval_s=5, skip_cooldown_for_test=True)

                # 等待触发欠载暂停，确认延时摄影同步进入 paused
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and strm.snapshot()["status"] != "paused":
                    time.sleep(0.02)
                self.assertEqual(strm.snapshot()["status"], "paused")
                self.assertTrue(tl.snapshot()["paused"])

                # 手动恢复后继续跑完
                self.assertTrue(strm.resume())
                strm.join(timeout=8.0)
                self.assertEqual(strm.snapshot()["status"], "completed")
                self.assertGreaterEqual(tl.snapshot()["frames"], 1)
        finally:
            ctrl.close()

    def test_job_queue_auto_start_and_emergency_abort(self):
        ctrl = FakePrintController(queue_cap=64)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.commit_region(points=[[5, 5], [200, 150]], kind="rect", inset_mm=0.0)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal)
                jq = job_queue.JobQueueManager(strm, calibration=cal, controller=ctrl, root=Path(tmp) / "jobs")

                # 1. 合法任务 auto_start=True 立即自动启动并完成
                pkg = make_job_file(Path(tmp) / "auto.mtjob", count=18)
                entry = jq.enqueue(pkg, auto_start=True, source="lan")
                self.assertTrue(entry["auto_started"])
                strm.join(timeout=8.0)
                self.assertEqual(jq.get_job(entry["job_id"])["status"], "completed")

                # 2. 越界任务严禁入队
                bad_segs = [
                    mt_job.JobSegment(10000, 10000, 0, 50000, 0),
                    mt_job.JobSegment(250000, 10000, 0, 20000, 500),  # X=250 > 200 围栏
                ]
                bad_pkg = Path(tmp) / "oob.mtjob"
                mt_job.write_mtjob(bad_pkg, {"name": "oob"}, bad_segs)
                with self.assertRaises(job_queue.JobValidationError) as ctx:
                    jq.enqueue(bad_pkg, auto_start=True, source="lan")
                self.assertGreater(ctx.exception.details["max_oob_mm"], 40.0)

                # 3. 急停中止任务
                pkg2 = make_job_file(Path(tmp) / "abort.mtjob", count=60)
                e2 = jq.enqueue(pkg2, auto_start=True, source="lan")
                time.sleep(0.05)
                jq.abort_active(emergency=True)
                strm.join(timeout=5.0)
                self.assertIn(strm.snapshot()["status"], ("aborted", "failed"))
        finally:
            ctrl.close()


    def test_focus_z_mapping_prevents_3d_unsupported_seg_and_dedups_zero_len(self):
        """复现实机 Z=-48.6 mm 焦面下发相对 Z=0 的 .mtjob：验证焦面映射、零长跳过、多遍下沉与新鲜遥测等待。"""
        class StrictStm32Controller(FakePrintController):
            def __init__(self):
                super().__init__(queue_cap=64)
                self.cur_x_um = 50179
                self.cur_y_um = 40500
                self.cur_z_um = 0
                self.planned_x = 0
                self.planned_y = 0
                self.planned_z = 0
                self.tel_at = 100.0
                self.z_moving = False
                self.submitted_segs = []

            def snapshot(self):
                s = super().snapshot()
                with self.lock:
                    s["telemetry"]["X"] = f"{self.cur_x_um / 1000.0:.3f}"
                    s["telemetry"]["Y"] = f"{self.cur_y_um / 1000.0:.3f}"
                    s["telemetry"]["ZM"] = f"{self.cur_z_um / 1000.0:.1f}"
                    s["telemetry"]["ZS"] = "GOTO" if self.z_moving else "IDLE"
                    s["telemetry_at"] = self.tel_at
                return s

            def z_goto(self, z_mm: float, rpm: int = 40, sync: bool = True):
                res = super().z_goto(z_mm, rpm=rpm, sync=sync)
                # 模拟真实异步过程：刚 ACK 时旧遥测仍是 IDLE，60ms 后先变 GOTO，再 60ms 后到位回 IDLE
                def _finish():
                    time.sleep(0.04)
                    with self.lock:
                        self.z_moving = True
                        self.tel_at += 0.05
                    time.sleep(0.06)
                    with self.lock:
                        self.cur_z_um = int(round(z_mm * 1000.0))
                        self.z_moving = False
                        self.tel_at += 0.06
                threading.Thread(target=_finish, daemon=True).start()
                return res

            def print_begin(self, job_id: int, total_segments: int, min_power: int = 0):
                with self.lock:
                    if self.z_moving:
                        raise Rejected("NAK,58,PRINT_BEGIN,5,INTERLOCK")
                    self.planned_x = self.cur_x_um
                    self.planned_y = self.cur_y_um
                    self.planned_z = self.cur_z_um
                return super().print_begin(job_id, total_segments, min_power=min_power)

            def print_seg_batch(self, job_id: int, seg1_id: int, segments):
                with self.lock:
                    for seg in segments[:3]:
                        dx = seg.x_um - self.planned_x
                        dy = seg.y_um - self.planned_y
                        dz = seg.z_um - self.planned_z
                        if dx == 0 and dy == 0 and dz == 0:
                            raise Rejected("NAK,58,PRINT_SEG,3,UNSUPPORTED_SEG")
                        if dz != 0 and (seg.laser_permille > 0 or dx != 0 or dy != 0):
                            raise Rejected("NAK,58,PRINT_SEG,3,UNSUPPORTED_SEG")
                        if seg.z_um < -56000 or seg.z_um > 0:
                            raise Rejected("NAK,58,PRINT_SEG,3,BAD_PRINT_ARG")
                        self.planned_x, self.planned_y, self.planned_z = seg.x_um, seg.y_um, seg.z_um
                        self.submitted_segs.append(seg)
                return super().print_seg_batch(job_id, seg1_id, segments)

        ctrl = StrictStm32Controller()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.set_manual_direct(-48.6)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal)
                # 首段终点恰好等于当前机头位置 (50.179, 40.5, z=0)，且包含第 2 遍 Z=-1.5mm 下沉
                segs = [
                    mt_job.JobSegment(50179, 40500, 0, 80000, 0, 0, 1, 0),      # 相对当前点零长 -> 应自动过滤
                    mt_job.JobSegment(70179, 40500, 0, 30000, 300, 60, 1, 0),   # Pass 0 -> 应映射到 Z=-48600
                    mt_job.JobSegment(70179, 40500, -1500, 6000, 0, 0, 1, 1, mt_job.SEG_FLAG_Z_ONLY),  # Pass 1 -> Z=-50100
                    mt_job.JobSegment(50179, 40500, -1500, 30000, 300, 60, 1, 1),
                ]
                pkg = Path(tmp) / "focus_map.mtjob"
                mt_job.write_mtjob(pkg, {"name": "focus_map", "fan_cooldown_s": 0}, segs)

                strm.start(pkg, skip_cooldown_for_test=True)
                strm.join(timeout=8.0)
                snap = strm.snapshot()
                self.assertEqual(snap["status"], "completed", snap.get("error"))
                self.assertEqual(len(ctrl.submitted_segs), 3)
                self.assertEqual(ctrl.submitted_segs[0].z_um, -48600)
                self.assertEqual(ctrl.submitted_segs[1].z_um, -50100)
                self.assertEqual(ctrl.submitted_segs[1].laser_permille, 0)
                self.assertEqual(ctrl.submitted_segs[2].z_um, -50100)
        finally:
            ctrl.close()

    def test_hybrid_raster_plus_vector_streaming_and_oob_rejection(self):
        """验证纯光栅 + 矢量混合 .mtjob 顺序无缝推流（ENG_* -> PRINT_*）与围栏越界拦截。"""
        ctrl = FakePrintController(queue_cap=64)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.commit_region(points=[[5, 5], [150, 120]], kind="rect", inset_mm=0.0)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal)
                jq = job_queue.JobQueueManager(strm, calibration=cal, controller=ctrl, root=Path(tmp) / "jobs")

                # 6 行 200 像素灰度（每行拆分为 ENG_ROW + ENG_CONT） + 4 段矢量外框切割
                rows = [
                    mt_job.RasterRow.from_levels(20000 + i * 200, 20000, 150, [(j % 16) for j in range(200)], direction=i & 1)
                    for i in range(6)
                ]
                segs = [
                    mt_job.JobSegment(20000, 20000, 0, 50000, 0, 0, 1, 0),
                    mt_job.JobSegment(50000, 20000, 0, 25000, 600, 80, 1, 0),
                    mt_job.JobSegment(50000, 22000, 0, 25000, 600, 80, 1, 0),
                    mt_job.JobSegment(20000, 22000, 0, 25000, 600, 80, 1, 0),
                ]
                hybrid_pkg = Path(tmp) / "hybrid.mtjob"
                mt_job.write_mtjob(
                    hybrid_pkg,
                    {"name": "photo_and_cut", "fan_cooldown_s": 0},
                    segments=segs,
                    raster_rows=rows,
                    raster_cfg={"rpm": 90, "max_permille": 300, "overscan_mm": 4.0, "backlash_mm": 0.2},
                )
                entry = jq.enqueue(hybrid_pkg, auto_start=True, source="lan")
                self.assertTrue(entry["auto_started"])
                self.assertEqual(entry["total_raster_rows"], 6)
                self.assertEqual(entry["total_segments"], 4)
                strm.join(timeout=8.0)
                snap = strm.snapshot()
                self.assertEqual(snap["status"], "completed", snap.get("error"))
                self.assertEqual(snap["progress_pct"], 100.0)
                self.assertGreaterEqual(len(ctrl.eng_packets), 12)  # 6 行 * >=2 包

                # 越界光栅行必须被队列拒绝
                oob_row = mt_job.RasterRow.from_levels(20000, 140000, 200, [15] * 100, direction=0)  # x=140..160 > 150
                oob_pkg = Path(tmp) / "oob_raster.mtjob"
                mt_job.write_mtjob(oob_pkg, {"name": "oob_r"}, segments=(), raster_rows=[oob_row])
                with self.assertRaises(job_queue.JobValidationError) as ctx:
                    jq.enqueue(oob_pkg, auto_start=False, source="lan")
                self.assertGreater(ctx.exception.details["max_oob_mm"], 9.0)
        finally:
            ctrl.close()

    def test_y_axis_raster_streaming_and_old_firmware_guard(self):
        """验证 Y 轴纵向光栅推流透传 scan_axis=1，且旧固件缺少 RY=1 能力位时硬拦截。"""
        ctrl = FakePrintController(queue_cap=64)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.commit_region(points=[[5, 5], [150, 120]], kind="rect", inset_mm=0.0)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal)
                jq = job_queue.JobQueueManager(strm, calibration=cal, controller=ctrl, root=Path(tmp) / "jobs")

                cols = [
                    mt_job.RasterRow.from_levels(20000, 30000 + i * 200, 200, [12] * 50, direction=0)
                    for i in range(4)
                ]
                y_pkg = Path(tmp) / "y_only.mtjob"
                mt_job.write_mtjob(
                    y_pkg,
                    {"name": "y_scan_job", "fan_cooldown_s": 0},
                    segments=(),
                    raster_rows=cols,
                    raster_cfg={"rpm": 75, "max_permille": 300, "overscan_mm": 6.0, "backlash_mm": 0.0, "scan_axis": "y"},
                )
                entry = jq.enqueue(y_pkg, auto_start=True, source="lan")
                self.assertTrue(entry["auto_started"])
                strm.join(timeout=8.0)
                snap = strm.snapshot()
                self.assertEqual(snap["status"], "completed", snap.get("error"))
                self.assertEqual(ctrl.last_eng_scan_axis, 1)

                # 旧固件未宣告 RY=1 时必须直接拒绝启动 Y 轴任务
                ctrl.support_ry = False
                with self.assertRaises(RuntimeError) as ctx:
                    strm.start(y_pkg, skip_cooldown_for_test=True)
                self.assertIn("RY=1", str(ctx.exception))
        finally:
            ctrl.close()

    def test_gray8_streaming_and_old_firmware_auto_downgrade(self):
        """验证 256 级 8-bit 灰度推流：新固件 (G8=1) 透传 fmt='8'，旧固件 (无 G8) 自动降级为 fmt='G'。"""
        ctrl = FakePrintController(queue_cap=64)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.commit_region(points=[[5, 5], [150, 120]], kind="rect", inset_mm=0.0)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal)

                rows = [
                    mt_job.RasterRow.from_levels(
                        20000 + i * 200,
                        20000,
                        100,
                        [(j * 2) % 256 for j in range(120)],
                        direction=i & 1,
                        fmt=mt_job.RASTER_FMT_GRAY8,
                    )
                    for i in range(4)
                ]
                pkg = Path(tmp) / "gray8_stream.mtjob"
                mt_job.write_mtjob(
                    pkg,
                    {"name": "gray8_stream", "fan_cooldown_s": 0},
                    segments=(),
                    raster_rows=rows,
                    raster_cfg={"rpm": 80, "max_permille": 300, "overscan_mm": 6.0, "gray_bits": 8},
                )

                # 1. 新固件宣告 G8=1：直接下发 8-bit '8' 格式包
                ctrl.support_g8 = True
                strm.start(pkg, skip_cooldown_for_test=True)
                strm.join(timeout=8.0)
                self.assertEqual(strm.snapshot()["status"], "completed")
                row_pkts = [p for p in ctrl.eng_packets if p.startswith("ENG_ROW=")]
                self.assertEqual(len(row_pkts), 4)
                self.assertTrue(all(p.split("=", 1)[1].split(",")[7] == "8" for p in row_pkts))

                # 2. 旧固件未宣告 G8=1：自动无缝降级为 4-bit 'G' 格式完成推流
                ctrl.support_g8 = False
                strm.start(pkg, skip_cooldown_for_test=True)
                strm.join(timeout=8.0)
                self.assertEqual(strm.snapshot()["status"], "completed")
                row_pkts_old = [p for p in ctrl.eng_packets if p.startswith("ENG_ROW=")]
                self.assertEqual(len(row_pkts_old), 4)
                self.assertTrue(all(p.split("=", 1)[1].split(",")[7] == "G" for p in row_pkts_old))
        finally:
            ctrl.close()

    def test_consecutive_thickness_updates_move_z_and_verify_arrival(self):
        """回归验证：连续多次修改板厚均真实驱动 Z 到位、自动重试未到位与持续失步安全报错。"""

        class FlakyZController(FakePrintController):
            def __init__(self):
                super().__init__(queue_cap=64)
                self.zm_mm = 0.0
                self.drop_z_moves = 0
                self.z_calls: list[float] = []

            def snapshot(self):
                s = super().snapshot()
                s["telemetry"]["ZM"] = f"{self.zm_mm:.2f}"
                s["telemetry"]["ZT"] = f"{self.zm_mm / 12.0:.3f}"
                return s

            def z_goto(self, z_mm: float, rpm: int = 40, sync: bool = True):
                self.z_calls.append(round(float(z_mm), 2))
                if self.drop_z_moves > 0:
                    self.drop_z_moves -= 1
                    # 模拟首帧 Z_GOTO 静默未到位（ZM 仍停留在旧位置）
                    return {"Z": f"{z_mm:.2f}", "RPM": str(rpm)}
                self.zm_mm = round(float(z_mm), 2)
                return super().z_goto(z_mm, rpm=rpm, sync=sync)

        ctrl = FlakyZController()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.set_bed_reference(-56.0)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal, sleep_fn=lambda _: None)
                segs = [mt_job.JobSegment(30000, 30000, 0, 30000, 400, 0, 1, 0)]

                # 第 1 次打印：板厚 4.0 mm -> Z = -52.00 mm
                p1 = Path(tmp) / "t4.mtjob"
                mt_job.write_mtjob(p1, {"name": "t4", "fan_cooldown_s": 0, "z_policy": {"mode": "manual_thickness", "thickness_mm": 4.0}}, segs)
                strm.start(p1, skip_cooldown_for_test=True)
                strm.join(timeout=6.0)
                self.assertEqual(strm.snapshot()["status"], "completed", strm.snapshot().get("error"))
                self.assertAlmostEqual(ctrl.zm_mm, -52.0, places=2)

                # 第 2 次打印：修改板厚为 0.0 mm（且带入陈旧 z_focus_mm=-52.0），必须按新板厚推算并移动到 -56.00 mm
                p2 = Path(tmp) / "t0.mtjob"
                mt_job.write_mtjob(
                    p2,
                    {"name": "t0", "fan_cooldown_s": 0, "z_policy": {"mode": "manual_thickness", "thickness_mm": 0.0, "z_focus_mm": -52.0}},
                    segs,
                )
                strm.start(p2, skip_cooldown_for_test=True)
                strm.join(timeout=6.0)
                self.assertEqual(strm.snapshot()["status"], "completed", strm.snapshot().get("error"))
                self.assertAlmostEqual(ctrl.zm_mm, -56.0, places=2)

                # 第 3 次打印：历史 auto_probe 模式自动兼容回退为按板厚 2.5 mm 推算 (-53.50 mm)，并模拟首次未到位自动重试成功
                ctrl.drop_z_moves = 1
                calls_before = len(ctrl.z_calls)
                p3 = Path(tmp) / "legacy_auto.mtjob"
                mt_job.write_mtjob(p3, {"name": "legacy_auto", "fan_cooldown_s": 0, "z_policy": {"mode": "auto_probe", "thickness_mm": 2.5}}, segs)
                strm.start(p3, skip_cooldown_for_test=True)
                strm.join(timeout=6.0)
                self.assertEqual(strm.snapshot()["status"], "completed", strm.snapshot().get("error"))
                self.assertAlmostEqual(ctrl.zm_mm, -53.5, places=2)
                self.assertEqual(ctrl.z_calls[calls_before:], [-53.5, -53.5])

                # 第 4 次打印：连续 2 次均未到位必须报错中止，绝不带着错误焦面继续出光
                ctrl.drop_z_moves = 2
                p4 = Path(tmp) / "fail_z.mtjob"
                mt_job.write_mtjob(p4, {"name": "fail_z", "fan_cooldown_s": 0, "z_policy": {"mode": "manual_thickness", "thickness_mm": 6.0}}, segs)
                strm.start(p4, skip_cooldown_for_test=True)
                strm.join(timeout=6.0)
                snap4 = strm.snapshot()
                self.assertEqual(snap4["status"], "failed")
                self.assertIn("Z 轴未能到达目标焦面", snap4["error"])
        finally:
            ctrl.close()

    def test_d45_d135_and_cross45_dual_pass_streaming_and_r45_guard(self):
        """验证 45°/135° 单遍与 45°+135° 双遍交叉自动两段连续推流，以及旧固件缺少 R45=1 时的硬拦截。"""
        ctrl = FakePrintController(queue_cap=64)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.commit_region(points=[[5, 5], [150, 120]], kind="rect", inset_mm=0.0)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal, sleep_fn=lambda _: None)

                p1_rows = [
                    mt_job.RasterRow.from_levels(20000 + i * 500, 20000, 500, [50 + j * 5 for j in range(20)], direction=i & 1, fmt=mt_job.RASTER_FMT_GRAY8)
                    for i in range(3)
                ]
                p2_rows = [
                    mt_job.RasterRow.from_levels(40000 + i * 500, 20000, 500, [60 + j * 5 for j in range(20)], direction=i & 1, fmt=mt_job.RASTER_FMT_GRAY8)
                    for i in range(2)
                ]
                cross_pkg = Path(tmp) / "cross45.mtjob"
                mt_job.write_mtjob(
                    cross_pkg,
                    {"name": "cross45_job", "fan_cooldown_s": 0},
                    segments=(),
                    raster_rows=p1_rows + p2_rows,
                    raster_cfg={
                        "rpm": 60,
                        "max_permille": 180,
                        "full_power_permille": 360,
                        "overscan_mm": 4.0,
                        "scan_axis": "cross45",
                        "pass1_rows": len(p1_rows),
                    },
                )

                # 1. 新固件宣告 R45=1：必须顺序发起两段 STM32 光栅会话（先 D45=2 共 3 行，再 D135=3 共 2 行）
                strm.start(cross_pkg, skip_cooldown_for_test=True)
                strm.join(timeout=8.0)
                snap = strm.snapshot()
                self.assertEqual(snap["status"], "completed", snap.get("error"))
                self.assertEqual(snap["completed_segments"], 5)
                self.assertEqual(len(ctrl.eng_sessions), 2)
                self.assertEqual(ctrl.eng_sessions[0]["scan_axis"], mt_job.RASTER_AXIS_D45)
                self.assertEqual(ctrl.eng_sessions[0]["total_rows"], 3)
                self.assertEqual(ctrl.eng_sessions[0]["max_permille"], 180)
                self.assertEqual(ctrl.eng_sessions[1]["scan_axis"], mt_job.RASTER_AXIS_D135)
                self.assertEqual(ctrl.eng_sessions[1]["total_rows"], 2)
                self.assertEqual(ctrl.eng_sessions[1]["max_permille"], 180)
                self.assertNotEqual(ctrl.eng_sessions[0]["job_id"], ctrl.eng_sessions[1]["job_id"])

                # 2. 旧固件未宣告 R45=1 时必须拒绝启动
                ctrl.support_r45 = False
                with self.assertRaises(RuntimeError) as ctx:
                    strm.start(cross_pkg, skip_cooldown_for_test=True)
                self.assertIn("R45=1", str(ctx.exception))
        finally:
            ctrl.close()

    def test_job_session_single_start_end_and_pre_job_auto_homing(self):
        """验证整任务会话（JOB=START/END 各 1 次）与每任务开始前自动回零校准（含失败拦截）。"""

        class JobLifecycleController(FakePrintController):
            def __init__(self, fail_home: bool = False):
                super().__init__(queue_cap=64)
                self.fail_home = fail_home
                self.homed = False
                self.homing = False
                self.tel_at = 1.0
                self.timeline: list[str] = []

            def snapshot(self):
                s = super().snapshot()
                with self.lock:
                    s["info"].update({"LIM": "1", "Z_CUR": "1", "JOB": "1"})
                    s["telemetry"]["XH"] = "1" if self.homed else "0"
                    s["telemetry"]["YH"] = "1" if self.homed else "0"
                    s["telemetry"]["ZH"] = "1" if self.homed else "0"
                    if self.homing:
                        s["telemetry"]["STATE"] = "HOMING"
                        s["telemetry"]["ZS"] = "HOME"
                    s["telemetry_at"] = self.tel_at
                return s

            def job_session_start(self):
                self.timeline.append("JOB_START")
                return {"ST": "START"}

            def job_session_end(self):
                self.timeline.append("JOB_END")
                return {"ST": "END"}

            def job_session_abort(self):
                self.timeline.append("JOB_ABORT")
                return {"ST": "ABORT"}

            def home_all_sync(self):
                self.timeline.append("HOME_XYZ")
                with self.lock:
                    self.homing = True
                    self.tel_at += 0.05

                def _finish():
                    time.sleep(0.03)
                    with self.lock:
                        self.homing = False
                        if not self.fail_home:
                            self.homed = True
                        self.tel_at += 0.05
                    if self.fail_home:
                        self._emit("HOME_FAIL", "X_NOT_FOUND")
                    else:
                        self._emit("HOME_DONE", "XYZ")

                threading.Thread(target=_finish, daemon=True).start()
                return {"AXES": "XYZ"}

            def z_goto(self, z_mm: float, rpm: int = 40, sync: bool = True):
                self.timeline.append(f"Z_GOTO:{z_mm:.1f}")
                res = super().z_goto(z_mm, rpm=rpm, sync=sync)

                def _tick_tel():
                    time.sleep(0.02)
                    with self.lock:
                        self.tel_at += 0.05

                threading.Thread(target=_tick_tel, daemon=True).start()
                return res

            def eng_begin(self, *args, **kwargs):
                self.timeline.append("ENG_BEGIN")
                return super().eng_begin(*args, **kwargs)

            def print_start(self, job_id: int):
                self.timeline.append("PRINT_START")
                return super().print_start(job_id)

        # 1. 混合多对象任务（双遍 cross45 光栅 + 矢量外框）：尚未回零也允许启动并先自动回零，全程 JOB_START/END 各 1 次
        ctrl = JobLifecycleController(fail_home=False)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.set_manual_direct(-40.0)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal, sleep_fn=lambda _: time.sleep(0.005))
                p1 = [mt_job.RasterRow.from_levels(20000 + i * 500, 20000, 500, [80] * 10, direction=0, fmt=mt_job.RASTER_FMT_GRAY8) for i in range(2)]
                p2 = [mt_job.RasterRow.from_levels(30000 + i * 500, 20000, 500, [80] * 10, direction=0, fmt=mt_job.RASTER_FMT_GRAY8) for i in range(2)]
                segs = [
                    mt_job.JobSegment(20000, 20000, 0, 40000, 0, 0, 1, 0),
                    mt_job.JobSegment(40000, 20000, 0, 20000, 500, 80, 1, 0),
                ]
                pkg = Path(tmp) / "mixed.mtjob"
                mt_job.write_mtjob(
                    pkg,
                    {"name": "mixed_job", "fan_cooldown_s": 0},
                    segments=segs,
                    raster_rows=p1 + p2,
                    raster_cfg={"rpm": 60, "max_permille": 200, "overscan_mm": 4.0, "scan_axis": "cross45", "pass1_rows": 2},
                )
                strm.start(pkg, skip_cooldown_for_test=True)
                strm.join(timeout=8.0)
                self.assertEqual(strm.snapshot()["status"], "completed", strm.snapshot().get("error"))
                self.assertEqual(ctrl.timeline.count("JOB_START"), 1)
                self.assertEqual(ctrl.timeline.count("HOME_XYZ"), 2)
                self.assertEqual(ctrl.timeline.count("ENG_BEGIN"), 2)
                self.assertEqual(ctrl.timeline.count("PRINT_START"), 1)
                self.assertEqual(ctrl.timeline.count("JOB_END"), 1)
                self.assertEqual(ctrl.timeline[0], "JOB_START")
                self.assertEqual(ctrl.timeline[1], "HOME_XYZ")
                self.assertEqual(ctrl.timeline[-2], "HOME_XYZ")
                self.assertEqual(ctrl.timeline[-1], "JOB_END")
        finally:
            ctrl.close()

        # 2. 任务前自动回零失败：立即中止、发 JOB_ABORT 且绝不发起任何出光打印
        ctrl_fail = JobLifecycleController(fail_home=True)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                strm = print_streamer.PrintStreamer(ctrl_fail, sleep_fn=lambda _: time.sleep(0.005))
                pkg = make_job_file(Path(tmp) / "fail_home.mtjob", count=4)
                strm.start(pkg, skip_cooldown_for_test=True)
                strm.join(timeout=8.0)
                snap = strm.snapshot()
                self.assertEqual(snap["status"], "failed")
                self.assertIn("HOME_FAIL", snap["error"])
                self.assertIn("JOB_ABORT", ctrl_fail.timeline)
                self.assertNotIn("PRINT_START", ctrl_fail.timeline)
                self.assertNotIn("ENG_BEGIN", ctrl_fail.timeline)
        finally:
            ctrl_fail.close()

        # 3. 任务打印中途被中止：仅执行打印前 1 次回零，绝不触发打印后自动回零
        ctrl_abort = JobLifecycleController(fail_home=False)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                strm = print_streamer.PrintStreamer(ctrl_abort, sleep_fn=lambda _: time.sleep(0.005))
                pkg = make_job_file(Path(tmp) / "mid_abort.mtjob", count=90)
                strm.start(pkg, skip_cooldown_for_test=True)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and "PRINT_START" not in ctrl_abort.timeline:
                    time.sleep(0.01)
                self.assertIn("PRINT_START", ctrl_abort.timeline)
                strm.abort(emergency=False)
                strm.join(timeout=8.0)
                self.assertEqual(strm.snapshot()["status"], "aborted")
                self.assertEqual(ctrl_abort.timeline.count("HOME_XYZ"), 1)
                self.assertIn("JOB_ABORT", ctrl_abort.timeline)
                self.assertNotIn("JOB_END", ctrl_abort.timeline)
        finally:
            ctrl_abort.close()

    def test_queue_auto_wake_sleep_idempotent_order_and_auto_chain_next(self):
        """验证休眠自动唤醒启动、按 order_id 幂等防重、正常完成后自动顺延下一单，以及中止绝不续打。"""
        class SleepAwareController(FakePrintController):
            def __init__(self):
                super().__init__(queue_cap=64)
                self.sleeping = True
                self.inhibited = True
                self.sleep_only = True
                self.wake_calls = 0

            def snapshot(self):
                s = super().snapshot()
                s["sleeping"] = self.sleeping
                s["inhibited"] = self.inhibited
                return s

            def wake_for_authorized_print(self):
                self.wake_calls += 1
                if not self.sleep_only:
                    return False
                self.sleeping = False
                self.inhibited = False
                self.sleep_only = False
                return True

        ctrl = SleepAwareController()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.commit_region(points=[[5, 5], [200, 150]], kind="rect", inset_mm=0.0)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal)
                jq = job_queue.JobQueueManager(strm, calibration=cal, controller=ctrl, root=Path(tmp) / "jobs")

                # 1. 休眠锁状态下入队 auto_start=True：自动唤醒解锁并直接启动
                pkg1 = make_job_file(Path(tmp) / "ord1.mtjob", count=25)
                e1 = jq.enqueue(pkg1, auto_start=True, source="cloud_relay", order_id="ORD-AUTO-1")
                self.assertTrue(e1["auto_started"])
                self.assertEqual(ctrl.wake_calls, 1)
                self.assertFalse(ctrl.inhibited)

                # 2. 同 order_id 重复入队必须幂等返回同一 job_id，不创建重复任务
                e1_dup = jq.enqueue(pkg1, auto_start=True, source="cloud_relay", order_id="ORD-AUTO-1")
                self.assertEqual(e1_dup["job_id"], e1["job_id"])
                self.assertEqual(len(jq.list_jobs()), 1)

                # 3. 第一单打印中入队第二单：返回 busy_queued，待第一单完成后自动顺延跑至 completed
                pkg2 = make_job_file(Path(tmp) / "ord2.mtjob", count=10)
                e2 = jq.enqueue(pkg2, auto_start=True, source="cloud_relay", order_id="ORD-AUTO-2")
                self.assertFalse(e2["auto_started"])
                self.assertEqual(e2["auto_reason"], "busy_queued")

                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    j1 = jq.get_job(e1["job_id"])
                    j2 = jq.get_job(e2["job_id"])
                    if j1 and j1["status"] == "completed" and j2 and j2["status"] == "completed":
                        break
                    time.sleep(0.05)
                self.assertEqual(jq.get_job(e1["job_id"])["status"], "completed")
                self.assertEqual(jq.get_job(e2["job_id"])["status"], "completed")

                # 4. 急停/中止任务后，排队的下一单绝不自动续打
                pkg3 = make_job_file(Path(tmp) / "ord3.mtjob", count=70)
                pkg4 = make_job_file(Path(tmp) / "ord4.mtjob", count=10)
                e3 = jq.enqueue(pkg3, auto_start=True, source="cloud_relay", order_id="ORD-AUTO-3")
                self.assertTrue(e3["auto_started"])
                e4 = jq.enqueue(pkg4, auto_start=True, source="cloud_relay", order_id="ORD-AUTO-4")
                self.assertFalse(e4["auto_started"])
                time.sleep(0.05)
                jq.abort_active(emergency=False)
                strm.join(timeout=5.0)
                time.sleep(0.6)
                self.assertIn(jq.get_job(e3["job_id"])["status"], ("aborted", "failed"))
                self.assertEqual(jq.get_job(e4["job_id"])["status"], "queued")
        finally:
            ctrl.close()

    def test_vector_per_layer_min_power_switching_when_pmin_supported(self):
        """验证新固件宣告 PMIN=1 时，混合图层按边界拆批并在雕刻(260‰)->切割(0‰)切换点精准下发 PRINT_MIN_PWR，空移不触发无效切换。"""

        class PminController(FakePrintController):
            def __init__(self):
                super().__init__(queue_cap=64)
                self.min_power_events: list[tuple[str, int]] = []
                self.batch_min_powers: list[list[int]] = []

            def snapshot(self):
                s = super().snapshot()
                s["info"]["PMIN"] = "1"
                return s

            def print_begin(self, job_id: int, total_segments: int, min_power: int = 0):
                self.min_power_events.append(("BEGIN", int(min_power)))
                return super().print_begin(job_id, total_segments, min_power=min_power)

            def print_set_min_power(self, job_id: int, min_power: int):
                self.min_power_events.append(("SET", int(min_power)))
                return {"JOB": str(job_id), "MIN": str(min_power)}

            def print_seg_batch(self, job_id: int, seg1_id: int, segments):
                self.batch_min_powers.append(
                    [int(s.min_power_permille) for s in segments if int(s.laser_permille) > 0]
                )
                return super().print_seg_batch(job_id, seg1_id, segments)

        ctrl = PminController()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cal = calibration.CalibrationManager(path=Path(tmp) / "cal.json")
                cal.commit_region(points=[[5, 5], [200, 150]], kind="rect", inset_mm=0.0)
                strm = print_streamer.PrintStreamer(ctrl, calibration=cal)

                segs = [
                    mt_job.JobSegment(20000, 20000, 0, 55000, 0, 0, 1, 0),      # 空移
                    mt_job.JobSegment(40000, 20000, 0, 80000, 750, 260, 1, 0),  # 雕刻层 1 (底限 260)
                    mt_job.JobSegment(40000, 30000, 0, 80000, 750, 260, 1, 0),  # 雕刻层 2 (底限 260)
                    mt_job.JobSegment(20000, 40000, 0, 55000, 0, 0, 1, 0),      # 空移（不应触发 SET 0）
                    mt_job.JobSegment(50000, 40000, 0, 10000, 850, 0, 1, 0),    # 切割层 1 (底限 0)
                    mt_job.JobSegment(50000, 50000, 0, 10000, 850, 0, 1, 0),    # 切割层 2 (底限 0)
                ]
                pkg = Path(tmp) / "pmin_mixed.mtjob"
                mt_job.write_mtjob(pkg, {"name": "pmin_mixed", "fan_cooldown_s": 0, "min_power_permille": 0}, segments=segs)
                strm.start(pkg, skip_cooldown_for_test=True)
                strm.join(timeout=8.0)
                snap = strm.snapshot()
                self.assertEqual(snap["status"], "completed", snap.get("error"))
                # BEGIN 初始为首条出光段底限 260，仅在进入切割层时切一次 SET 0，绝不被空移来回抖动
                self.assertEqual(ctrl.min_power_events, [("BEGIN", 260), ("SET", 0)])
                # 同一批次内不允许混杂不同出光底限
                for mins in ctrl.batch_min_powers:
                    if mins:
                        self.assertEqual(len(set(mins)), 1)
        finally:
            ctrl.close()


if __name__ == "__main__":
    unittest.main()
