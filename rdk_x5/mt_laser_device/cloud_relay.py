"""RDK X5 主动反向云端桥接客户端（CloudRelayAdapter）。

无需公网 IP 或路由器端口映射，由 RDK X5 主动向云端控制台建立持久化 WSS 长连接：
  1. 实时主动上报设备遥测、标定围栏、打印队列与摄像头状态（默认 2 Hz，事件即时推送）；
  2. 按需零闲置带宽视频中继：仅当云端有用户打开「实时摄像头」时才推送 JPEG 视频帧；
  3. 双向安全 RPC：接收云端管理员发来的操控、围栏标定、.mtjob 任务上传与 Web 审核订单编译入队请求，
     并继续受 RDK 本地维护锁与物理围栏校验保护。
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote
import urllib.request

from aiohttp import ClientSession, ClientTimeout, WSMsgType

from .calibration import CalibrationError
from .h264_streamer import H264StreamEncoder, pack_h264_frag_frame, pack_h264_init_frame
from .job_queue import JobValidationError
from .lan_api import DeviceHubService, TransportAdapter, get_local_ipv4
from .mt_job import (
    FEED_MAX_UM_S,
    FEED_MIN_UM_S,
    JobSegment,
    MtJobError,
    RASTER_FMT_GRAY8,
    RasterRow,
    SEG_FLAG_DYNAMIC_PWM,
    SEG_FLAG_Z_ONLY,
    WORK_X_MAX_MM,
    WORK_X_MIN_MM,
    WORK_Y_MAX_MM,
    WORK_Y_MIN_MM,
    WORK_Z_MIN_MM,
    normalize_raster_scan_axis,
    write_mtjob,
)
from .usb_link import LinkError, Rejected

DEFAULT_CLOUD_CONFIG_PATH = Path.home() / ".config" / "mt-laser-device" / "cloud_relay.json"


def load_cloud_relay_config(path: str | Path | None = None) -> dict[str, Any]:
    """加载 RDK 主动桥接与 MQTT 配置，不存在时返回默认关闭配置。"""
    target = Path(path) if path else DEFAULT_CLOUD_CONFIG_PATH
    cfg: dict[str, Any] = {
        "enabled": False,
        "server_url": "",
        "bridge_token": "",
        "status_interval_s": 0.5,
        "live_fps": 8.0,
        "hd_fps": 2.0,
        "jpeg_quality": 68,
        "mqtt": {
            "enabled": False,
            "url": "",
            "username": "",
            "password": "",
            "device_id": "",
            "keepalive_s": 30,
            "property_interval_s": 1.0,
        },
    }
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            cfg["enabled"] = bool(raw.get("enabled", False))
            cfg["server_url"] = str(raw.get("server_url") or "").strip().rstrip("/")
            cfg["bridge_token"] = str(raw.get("bridge_token") or "").strip()
            cfg["status_interval_s"] = max(0.2, min(5.0, float(raw.get("status_interval_s", 0.5))))
            cfg["live_fps"] = max(1.0, min(15.0, float(raw.get("live_fps", 8.0))))
            cfg["hd_fps"] = max(0.5, min(5.0, float(raw.get("hd_fps", 2.0))))
            cfg["jpeg_quality"] = max(35, min(92, int(raw.get("jpeg_quality", 68))))
            raw_mqtt = raw.get("mqtt")
            if isinstance(raw_mqtt, dict):
                cfg["mqtt"]["enabled"] = bool(raw_mqtt.get("enabled", False))
                cfg["mqtt"]["url"] = str(raw_mqtt.get("url") or "").strip()
                cfg["mqtt"]["username"] = str(raw_mqtt.get("username") or "").strip()
                cfg["mqtt"]["password"] = str(raw_mqtt.get("password") or "")
                cfg["mqtt"]["device_id"] = str(raw_mqtt.get("device_id") or "").strip()
                cfg["mqtt"]["keepalive_s"] = max(3, min(120, int(raw_mqtt.get("keepalive_s", 30))))
                cfg["mqtt"]["property_interval_s"] = max(0.2, min(10.0, float(raw_mqtt.get("property_interval_s", 1.0))))
    except (OSError, ValueError, TypeError):
        pass

    env_url = os.environ.get("MT_CLOUD_URL", "").strip().rstrip("/")
    env_tok = os.environ.get("MT_CLOUD_TOKEN", "").strip()
    if env_url:
        cfg["server_url"] = env_url
        cfg["enabled"] = True
    if env_tok:
        cfg["bridge_token"] = env_tok

    env_mqtt_url = os.environ.get("MT_MQTT_URL", "").strip()
    env_mqtt_user = os.environ.get("MT_MQTT_USER", "").strip()
    env_mqtt_pass = os.environ.get("MT_MQTT_PASS", "")
    env_mqtt_did = os.environ.get("MT_MQTT_DEVICE_ID", "").strip()
    if env_mqtt_url:
        cfg["mqtt"]["url"] = env_mqtt_url
        cfg["mqtt"]["enabled"] = True
    if env_mqtt_user:
        cfg["mqtt"]["username"] = env_mqtt_user
    if env_mqtt_pass:
        cfg["mqtt"]["password"] = env_mqtt_pass
    if env_mqtt_did:
        cfg["mqtt"]["device_id"] = env_mqtt_did
    return cfg


def save_cloud_relay_config(cfg: dict[str, Any], path: str | Path | None = None) -> bool:
    """持久化保存 RDK 主动桥接配置（权限 0600 保护令牌）。"""
    target = Path(path) if path else DEFAULT_CLOUD_CONFIG_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
        if os.name != "nt":
            os.chmod(target, 0o600)
        return True
    except OSError:
        return False


def upload_timelapse_to_cloud(
    server_url: str,
    bridge_token: str,
    target_id: str,
    mp4_path: str | Path,
    *,
    timeout_s: float = 45.0,
) -> dict[str, Any]:
    """将 RDK 合成的延时摄影 MP4 主动回传至云端画廊（限 25 MB，带桥接令牌鉴权与重试）。"""
    base = str(server_url or "").strip().rstrip("/")
    tok = str(bridge_token or "").strip()
    tid = str(target_id or "").strip()
    path = Path(mp4_path)
    if not base or not tok or not tid:
        return {"ok": False, "error": "缺少云端地址、桥接令牌或目标订单/作业 ID"}
    if not path.is_file():
        return {"ok": False, "error": "延时摄影 MP4 文件不存在"}
    raw = path.read_bytes()
    if len(raw) > 25 * 1024 * 1024:
        return {"ok": False, "error": "延时摄影 MP4 超过 25 MB 上限"}
    url = f"{base}/api/v1/bridge/media/timelapse/{quote(tid, safe='')}"
    last_err = ""
    for _ in range(2):
        try:
            req = urllib.request.Request(
                url,
                data=raw,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "video/mp4",
                    "User-Agent": "MT-Laser-RDK-Timelapse/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                txt = resp.read().decode("utf-8", errors="replace")
                try:
                    data = json.loads(txt)
                except ValueError:
                    data = {"ok": resp.status in (200, 201)}
                return data
        except Exception as exc:
            last_err = str(exc)
            time.sleep(1.0)
    return {"ok": False, "error": last_err or "延时摄影上传失败"}


def derive_bridge_ws_url(server_url: str) -> str:
    """将云端 HTTP(S) 基址转换为桥接 WS(S) 地址。"""
    u = str(server_url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.startswith("wss://") or u.startswith("ws://"):
        return u if u.endswith("/api/v1/bridge/ws") else f"{u}/api/v1/bridge/ws"
    if u.startswith("https://"):
        return "wss://" + u[len("https://"):] + "/api/v1/bridge/ws"
    if u.startswith("http://"):
        return "ws://" + u[len("http://"):] + "/api/v1/bridge/ws"
    return f"wss://{u}/api/v1/bridge/ws"


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


def compile_web_project_to_mtjob(
    project: dict[str, Any],
    *,
    name: str = "web_order",
    material: str = "3mm 椴木板",
    thickness_mm: float = 3.0,
    z_mode: str = "manual_thickness",
    region_polygon: list[list[float]] | None = None,
    timelapse_enabled: bool = False,
    timelapse_interval_s: int = 5,
) -> bytes:
    """将网页端 2D 排版工程 JSON 编译打包为标准 `.mtjob` ZIP 字节流。"""
    objects = project.get("objects") if isinstance(project, dict) else None
    if not isinstance(objects, list) or not objects:
        raise MtJobError("网页工程中不包含可打印的画布对象")

    segments: list[JobSegment] = []
    raster_rows: list[RasterRow] = []
    raster_cfg: dict[str, Any] | None = None
    z_focus_mm = _clamp(WORK_Z_MIN_MM + float(thickness_mm), WORK_Z_MIN_MM, 0.0)
    cur_x_um = 0
    cur_y_um = 0
    cur_z_um = 0

    for obj in objects:
        if not isinstance(obj, dict):
            continue
        kind = str(obj.get("kind") or "vector")
        ox = float(obj.get("x", 20.0))
        oy = float(obj.get("y", 20.0))
        ow = max(1.0, float(obj.get("w", 40.0)))
        oh = max(1.0, float(obj.get("h", 30.0)))
        rot_deg = float(obj.get("rotation", 0.0))
        rad = math.radians(rot_deg)
        cos_r, sin_r = math.cos(rad), math.sin(rad)
        cx, cy = ox + ow * 0.5, oy + oh * 0.5

        def _to_world(lx: float, ly: float) -> tuple[float, float]:
            wx, wy = ox + lx, oy + ly
            if abs(rot_deg) > 1e-4:
                dx, dy = wx - cx, wy - cy
                wx = cx + dx * cos_r - dy * sin_r
                wy = cy + dx * sin_r + dy * cos_r
            return (
                _clamp(wx, WORK_X_MIN_MM, WORK_X_MAX_MM),
                _clamp(wy, WORK_Y_MIN_MM, WORK_Y_MAX_MM),
            )

        if kind == "raster" and obj.get("rasterThumbUrl"):
            data_url = str(obj.get("rasterThumbUrl") or "")
            if "," in data_url and data_url.startswith("data:image/"):
                try:
                    from PIL import Image

                    raw_img = base64.b64decode(data_url.split(",", 1)[1])
                    im = Image.open(io.BytesIO(raw_img)).convert("L")
                    rp = obj.get("rasterParams") or {}
                    line_iv = _clamp(float(rp.get("lineInterval", 0.15)), 0.08, 0.5)
                    pw_mm = max(0.08, line_iv)
                    px_w = max(8, min(1200, int(round(ow / pw_mm))))
                    px_h = max(8, min(1200, int(round(oh / line_iv))))
                    im = im.resize((px_w, px_h))
                    raw_px = im.tobytes()
                    pw_um = int(round(pw_mm * 1000.0))
                    bidir = bool(rp.get("bidirectional", False))
                    for r_idx in range(px_h):
                        row_slice = raw_px[r_idx * px_w:(r_idx + 1) * px_w]
                        # 暗色烧蚀强（0->255，255->0）
                        inv = bytes(255 - b for b in row_slice)
                        if not any(inv):
                            continue
                        first = next(i for i, v in enumerate(inv) if v > 0)
                        last = len(inv) - 1 - next(i for i, v in enumerate(reversed(inv)) if v > 0)
                        trimmed = inv[first:last + 1]
                        direction = 1 if (bidir and (r_idx % 2 == 1)) else 0
                        if direction == 1:
                            trimmed = trimmed[::-1]
                        y_mm = _clamp(oy + r_idx * line_iv, WORK_Y_MIN_MM, WORK_Y_MAX_MM)
                        x0_mm = _clamp(ox + first * pw_mm, WORK_X_MIN_MM, WORK_X_MAX_MM)
                        raster_rows.append(
                            RasterRow(
                                y_um=int(round(y_mm * 1000.0)),
                                x0_um=int(round(x0_mm * 1000.0)),
                                pw_um=pw_um,
                                npix=len(trimmed),
                                direction=direction,
                                fmt=RASTER_FMT_GRAY8,
                                pixels=trimmed,
                            )
                        )
                    if raster_rows and raster_cfg is None:
                        spd_mm_s = _clamp(float(rp.get("speed", 30.0)), 5.0, 140.0)
                        rpm = int(_clamp(round(spd_mm_s * 60.0 / 40.0), 15, 300))
                        raster_cfg = {
                            "rpm": rpm,
                            "max_permille": int(_clamp(float(rp.get("power", 550)), 10, 1000)),
                            "overscan_mm": float(_clamp(float(rp.get("overscan", 6.0)), 1.0, 15.0)),
                            "backlash_mm": float(_clamp(float(rp.get("backlash", 0.0)), 0.0, 3.0)),
                            "sweep_mode": 1 if bidir else 0,
                            "scan_axis": normalize_raster_scan_axis(rp.get("scanAxis", "x")),
                        }
                except Exception:
                    pass
            continue

        # 矢量 / 预设对象编译为 JobSegment 序列
        paths = obj.get("paths") or []
        if not paths:
            paths = [{"closed": True, "points": [[0.0, 0.0], [ow, 0.0], [ow, oh], [0.0, oh], [0.0, 0.0]]}]
        power = int(_clamp(float(obj.get("power", 550)), 0, 1000))
        min_pwr = int(_clamp(float(obj.get("minPower", 0)), 0, power))
        speed_um_s = int(_clamp(round(float(obj.get("speed", 35.0)) * 1000.0), FEED_MIN_UM_S, FEED_MAX_UM_S))
        passes = max(1, min(50, int(obj.get("passes", 1))))
        z_step_mm = _clamp(float(obj.get("zStep", 0.0)), 0.0, 10.0)

        for p_idx in range(passes):
            z_cur_mm = _clamp(z_focus_mm - p_idx * z_step_mm, WORK_Z_MIN_MM, 0.0)
            z_cur_um = int(round(z_cur_mm * 1000.0))
            if z_cur_um != cur_z_um:
                segments.append(
                    JobSegment(
                        x_um=cur_x_um,
                        y_um=cur_y_um,
                        z_um=z_cur_um,
                        feed_um_s=8000,
                        laser_permille=0,
                        min_power_permille=0,
                        fan_flag=1,
                        pass_idx=p_idx,
                        flags=SEG_FLAG_Z_ONLY,
                    )
                )
                cur_z_um = z_cur_um
            for path in paths:
                pts = path.get("points") if isinstance(path, dict) else path
                if not isinstance(pts, list) or len(pts) < 2:
                    continue
                sx, sy = _to_world(float(pts[0][0]), float(pts[0][1]))
                sx_um, sy_um = int(round(sx * 1000.0)), int(round(sy * 1000.0))
                if sx_um != cur_x_um or sy_um != cur_y_um:
                    segments.append(
                        JobSegment(
                            x_um=sx_um,
                            y_um=sy_um,
                            z_um=cur_z_um,
                            feed_um_s=60000,
                            laser_permille=0,
                            min_power_permille=0,
                            fan_flag=1,
                            pass_idx=p_idx,
                            flags=0,
                        )
                    )
                    cur_x_um, cur_y_um = sx_um, sy_um
                for pt in pts[1:]:
                    ex, ey = _to_world(float(pt[0]), float(pt[1]))
                    ex_um, ey_um = int(round(ex * 1000.0)), int(round(ey * 1000.0))
                    if ex_um == cur_x_um and ey_um == cur_y_um:
                        continue
                    segments.append(
                        JobSegment(
                            x_um=ex_um,
                            y_um=ey_um,
                            z_um=cur_z_um,
                            feed_um_s=speed_um_s,
                            laser_permille=power,
                            min_power_permille=min_pwr,
                            fan_flag=1,
                            pass_idx=p_idx,
                            flags=SEG_FLAG_DYNAMIC_PWM,
                        )
                    )
                    cur_x_um, cur_y_um = ex_um, ey_um

    if not segments and not raster_rows:
        raise MtJobError("网页工程未生成有效雕刻/切割路径")

    clean_name = str(name or "web_order").strip()
    if not clean_name.endswith(".mtjob"):
        clean_name = f"{clean_name}.mtjob"

    meta = {
        "name": clean_name,
        "material": {"name": str(material or "3mm 椴木板"), "thickness_mm": float(thickness_mm)},
        "z_policy": {
            "mode": str(z_mode or "manual_thickness"),
            "thickness_mm": float(thickness_mm),
            "z_bed_mm": WORK_Z_MIN_MM,
            "z_focus_mm": z_focus_mm,
        },
        "timelapse": {"enabled": bool(timelapse_enabled), "interval_s": int(timelapse_interval_s)},
    }
    with tempfile.TemporaryDirectory() as td:
        out_path = Path(td) / "order.mtjob"
        write_mtjob(
            out_path,
            meta=meta,
            segments=segments,
            region_polygon=region_polygon,
            raster_rows=raster_rows or None,
            raster_cfg=raster_cfg,
        )
        return out_path.read_bytes()


def execute_hub_rpc(hub: DeviceHubService, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    """执行标准设备 RPC 方法（供 WSS 桥接与 MQTT Service 调用共享）。"""
    if method == "jog":
        return hub.handle_jog(payload)
    if method == "cal_height":
        return hub.handle_calibration_height(payload)
    if method == "cal_region_put":
        hub._require_remote_allowed()
        return hub.calibration.commit_region(
            points=payload.get("points"),
            kind=payload.get("kind", "polygon"),
            inset_mm=payload.get("inset_mm", 0.0),
            preset_name=str(payload.get("preset_name", "")),
        )
    if method == "cal_region_post":
        return hub.handle_calibration_region(payload)
    if method == "job_action":
        jid = str(payload.get("job_id") or "")
        action = str(payload.get("action") or "").lower()
        if action == "start":
            return hub.job_queue.start_job(
                jid,
                z_policy_override=payload.get("z_policy"),
                timelapse_enabled=payload.get("timelapse_enabled"),
                timelapse_interval_s=payload.get("timelapse_interval_s"),
                remote=True,
            )
        if action == "pause":
            return {"ok": hub.job_queue.pause_active()}
        if action == "resume":
            return {"ok": hub.job_queue.resume_active()}
        if action in ("abort", "stop"):
            return {"ok": hub.job_queue.abort_active(emergency=bool(payload.get("emergency", False)))}
        if action == "requeue":
            return hub.job_queue.requeue(jid)
        raise ValueError(f"不支持的任务操作：{action}")
    if method == "job_upload_b64":
        raw = base64.b64decode(str(payload.get("data_b64") or ""))
        if not raw:
            raise ValueError("空的 .mtjob 文件内容")
        entry = hub.job_queue.enqueue(
            raw,
            auto_start=bool(payload.get("auto_start", False)),
            source="cloud",
            validate_region=True,
            timelapse_enabled=payload.get("timelapse_enabled"),
            timelapse_interval_s=payload.get("timelapse_interval_s"),
            order_id=str(payload.get("order_id") or ""),
        )
        return entry
    if method == "job_submit_project":
        reg_snap = hub.calibration.snapshot().get("region") or {}
        reg_poly = reg_snap.get("polygon") if reg_snap.get("enabled") else None
        mtjob_bytes = compile_web_project_to_mtjob(
            payload.get("project") or {},
            name=str(payload.get("name") or "web_order"),
            material=str(payload.get("material") or "3mm 椴木板"),
            thickness_mm=float(payload.get("thickness_mm", 3.0)),
            z_mode=str(payload.get("z_mode") or "manual_thickness"),
            region_polygon=reg_poly,
            timelapse_enabled=bool(payload.get("timelapse_enabled", False)),
            timelapse_interval_s=int(payload.get("timelapse_interval_s", 5)),
        )
        entry = hub.job_queue.enqueue(
            mtjob_bytes,
            auto_start=bool(payload.get("auto_start", False)),
            source="cloud",
            validate_region=True,
            timelapse_enabled=payload.get("timelapse_enabled"),
            timelapse_interval_s=payload.get("timelapse_interval_s"),
        )
        return entry
    if method == "camera_snapshot":
        if hub.camera is None:
            raise ValueError("摄像头未挂载")
        res = hub.get_hd_jpeg()
        if res is None:
            res = hub.encode_live_jpeg(quality=85)
        if res is None:
            raise ValueError("摄像头画面未就绪")
        return {"ok": True, "jpeg_b64": base64.b64encode(res[0]).decode("ascii")}
    if method == "raw_cmd":
        cmd = str(payload.get("command") or "").strip().upper()
        if cmd == "ESTOP":
            return hub.handle_jog({"action": "estop"})
        if cmd == "STOP":
            return hub.handle_jog({"action": "stop"})
        hub._require_remote_allowed()
        if cmd not in ("LASER=0", "AIM=OFF", "FAN=0", "FAN=1") and not cmd.startswith("RGB="):
            hub._require_fault_drill_unlocked(f"透传指令 {cmd}")
        if hasattr(hub.controller, "send_command"):
            hub.controller.send_command(cmd)
            return {"ok": True, "command": cmd}
        raise ValueError(f"暂不支持透传指令：{cmd}")
    if method == "ota_upgrade":
        if getattr(hub, "fota_manager", None) is None:
            raise ValueError("当前设备未启用远程 FOTA 执行器")
        return hub.fota_manager.start_upgrade(payload)
    if method == "vision_test_frame":
        if getattr(hub, "edge_vision", None) is None:
            raise ValueError("当前设备未挂载端侧视觉安全演练模块")
        # 实时火灾检测已关闭，仅保留零风险安全演练（严禁演练触发真机物理急停）
        return hub.edge_vision.inject_demo_scenario(
            scenario=str(payload.get("scenario") or "flame_drill"),
            drill_only=True,
            image_b64=payload.get("image_b64"),
        )
    if method == "vision_config":
        if getattr(hub, "edge_vision", None) is None:
            raise ValueError("当前设备未挂载端侧视觉安全哨兵")
        cfg = hub.edge_vision.update_config(payload, persist=True)
        return {"ok": True, "vision_config": cfg}
    if method == "fault_drill":
        return hub.apply_fault_drill(payload)
    raise ValueError(f"未知的云端桥接 RPC 方法：{method}")


def execute_hub_rpc_envelope(hub: DeviceHubService, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    """执行 RPC 并统一封装 HTTP 语义状态码与错误信息。"""
    try:
        data = execute_hub_rpc(hub, method, payload)
        return {"ok": True, "data": data}
    except PermissionError as exc:
        return {"ok": False, "error": str(exc), "_status": 423}
    except (JobValidationError, CalibrationError, MtJobError) as exc:
        return {"ok": False, "error": str(exc), "_status": 422}
    except (Rejected, LinkError) as exc:
        return {"ok": False, "error": str(exc), "_status": 409}
    except (ValueError, KeyError) as exc:
        return {"ok": False, "error": str(exc), "_status": 400}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "_status": 500}


class CloudRelayAdapter(TransportAdapter):
    """RDK X5 主动出站云端桥接适配器（独立后台 asyncio 线程，断线自动退避重连）。"""

    def __init__(
        self,
        hub: DeviceHubService,
        *,
        server_url: str,
        bridge_token: str,
        status_interval_s: float = 0.5,
        live_fps: float = 8.0,
        hd_fps: float = 2.0,
        jpeg_quality: int = 68,
        video_only: bool = False,
        receive_timeout_s: float = 20.0,
    ):
        self.hub = hub
        self.server_url = str(server_url or "").strip().rstrip("/")
        self.ws_url = derive_bridge_ws_url(self.server_url)
        self.bridge_token = str(bridge_token or "").strip()
        self.status_interval_s = max(0.2, float(status_interval_s))
        self.live_fps = max(1.0, float(live_fps))
        self.hd_fps = max(0.5, float(hd_fps))
        self.jpeg_quality = max(35, min(92, int(jpeg_quality)))
        self.video_only = bool(video_only)
        self.receive_timeout_s = max(5.0, min(60.0, float(receive_timeout_s)))

        self._lock = threading.RLock()
        self._connected = False
        self._last_error = ""
        self._tx_status = 0
        self._tx_frames = 0
        self._tx_h264_frags = 0
        self._rx_rpcs = 0
        self._camera_demand = False
        self._want_h264 = False
        self._want_mjpeg = False
        self._camera_mode = "live"
        self._cam_auto_woken = False
        self._h264_encoder = H264StreamEncoder(
            hub,
            live_fps=8,
            hd_fps=4,
            live_bitrate_kbps=280,
            hd_bitrate_kbps=550,
        )

        self._stopping = False
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._active_ws = None
        self._stop_event: asyncio.Event | None = None
        self._retry_wake: asyncio.Event | None = None
        self._status_wake: asyncio.Event | None = None
        self._cam_wake: asyncio.Event | None = None
        self._h264_queue: asyncio.Queue | None = None
        self._ws_send_lock: asyncio.Lock | None = None
        self._last_rx_mono: float = 0.0

    async def _safe_send_json(self, ws, obj: dict[str, Any]) -> None:
        lock = self._ws_send_lock
        if lock is not None:
            async with lock:
                await ws.send_json(obj)
        else:
            await ws.send_json(obj)

    async def _safe_send_bytes(self, ws, data: bytes) -> None:
        lock = self._ws_send_lock
        if lock is not None:
            async with lock:
                await ws.send_bytes(data)
        else:
            await ws.send_bytes(data)

    def publish_event(self, event: dict[str, Any]) -> bool:
        """经 WSS 桥接上报设备事件（供无 MQTT 仅 WSS 场景下上报 FOTA 进度与告警）。"""
        loop = self._loop
        ws = self._active_ws
        if loop is None or not loop.is_running() or ws is None or ws.closed:
            return False
        try:
            asyncio.run_coroutine_threadsafe(self._safe_send_json(ws, {"type": "event", "data": event}), loop)
            return True
        except Exception:
            return False

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": bool(self.ws_url and self.bridge_token),
                "connected": self._connected,
                "server_url": self.server_url,
                "last_error": self._last_error,
                "tx_status": self._tx_status,
                "tx_frames": self._tx_frames,
                "tx_h264_frags": self._tx_h264_frags,
                "rx_rpcs": self._rx_rpcs,
                "camera_demand": self._camera_demand,
                "want_h264": self._want_h264,
                "want_mjpeg": self._want_mjpeg,
                "h264": self._h264_encoder.snapshot(),
                "video_only": self.video_only,
            }

    def start(self) -> None:
        if not self.ws_url or not self.bridge_token:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._run_thread, daemon=True, name="cloud-relay")
        self._thread.start()
        if self.hub.controller is not None:
            try:
                self.hub.controller.add_event_listener(self._on_device_event)
            except Exception:
                pass

    def stop(self) -> None:
        self._stopping = True
        try:
            self._h264_encoder.stop()
        except Exception:
            pass
        if self.hub.controller is not None:
            try:
                self.hub.controller.remove_event_listener(self._on_device_event)
            except Exception:
                pass
        loop = self._loop
        if loop is not None and loop.is_running():
            if self._stop_event is not None:
                loop.call_soon_threadsafe(self._stop_event.set)
            if self._retry_wake is not None:
                loop.call_soon_threadsafe(self._retry_wake.set)
            if self._status_wake is not None:
                loop.call_soon_threadsafe(self._status_wake.set)
            if self._cam_wake is not None:
                loop.call_soon_threadsafe(self._cam_wake.set)
        if self._thread is not None:
            self._thread.join(timeout=4.0)
            self._thread = None

    def _on_device_event(self, _code: str, _detail: str, _kv: dict) -> None:
        loop = self._loop
        if loop is not None and loop.is_running() and self._status_wake is not None:
            loop.call_soon_threadsafe(self._status_wake.set)

    def trigger_reconnect(self) -> None:
        """时钟跳变或网卡刚就绪时立即打断退避休眠并重连云端。"""
        with self._lock:
            if self._connected or self._stopping:
                return
        loop = self._loop
        ev = self._retry_wake
        if loop is not None and loop.is_running() and ev is not None:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def _notify_hub_link_changed(self) -> None:
        if self._stopping:
            return
        fn = getattr(self.hub, "notify_cloud_link_changed", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._main_loop())
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
        finally:
            with self._lock:
                self._connected = False
            self._notify_hub_link_changed()
            try:
                loop.close()
            except Exception:
                pass

    async def _main_loop(self) -> None:
        self._stop_event = asyncio.Event()
        self._retry_wake = asyncio.Event()
        self._status_wake = asyncio.Event()
        self._cam_wake = asyncio.Event()
        backoff = 1.0
        # 显式限定建连超时 5s，避免开机 DHCP 刚就绪阶段陷入数十秒静默阻塞
        conn_timeout = ClientTimeout(total=None, connect=5.0, sock_connect=5.0)

        while not self._stopping:
            self._retry_wake.clear()
            try:
                async with ClientSession(timeout=conn_timeout) as session:
                    await self._run_session(session)
                backoff = 1.0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                with self._lock:
                    self._connected = False
                    self._last_error = str(exc)[:200]
                self._notify_hub_link_changed()
            if self._stopping:
                break
            stop_wait = asyncio.create_task(self._stop_event.wait())
            wake_wait = asyncio.create_task(self._retry_wake.wait())
            try:
                done, pending = await asyncio.wait(
                    (stop_wait, wake_wait),
                    timeout=backoff,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if stop_wait in done:
                    break
                if wake_wait in done:
                    # 收到外部时钟跳变/网卡就绪唤醒信号，重置退避立刻重试
                    backoff = 1.0
                else:
                    backoff = min(5.0, backoff * 1.5)
            except asyncio.CancelledError:
                stop_wait.cancel()
                wake_wait.cancel()
                break

    async def _run_session(self, session: ClientSession) -> None:
        headers = {"Authorization": f"Bearer {self.bridge_token}"}
        did = self.hub.pairing.device_id
        sep = "&" if "?" in self.ws_url else "?"
        connect_url = f"{self.ws_url}{sep}device_id={quote(did)}"
        # 经 Cloudflare Tunnel 代理时关闭脆弱的 RFC6455 控制帧 heartbeat（避免 38s 假断联），
        # 改由应用层 8s JSON ping/pong + 35s 收包超时与独立发送锁保活。
        async with session.ws_connect(
            connect_url,
            headers=headers,
            heartbeat=None,
            max_msg_size=25 * 1024 * 1024,
        ) as ws:
            # 启用底层 TCP Keepalive + TCP_NODELAY，降低无线网络微抖动导致的半开假死
            try:
                resp_conn = getattr(getattr(ws, "_response", None), "connection", None)
                tr = getattr(resp_conn, "transport", None)
                raw_sock = tr.get_extra_info("socket") if tr is not None else None
                if raw_sock is not None:
                    raw_sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                    raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    for opt_name, val in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 4), ("TCP_KEEPCNT", 3)):
                        opt = getattr(socket, opt_name, None)
                        if opt is not None:
                            raw_sock.setsockopt(socket.IPPROTO_TCP, opt, val)
            except Exception:
                pass
            self._ws_send_lock = asyncio.Lock()
            self._last_rx_mono = time.monotonic()
            with self._lock:
                self._connected = True
                self._last_error = ""
                self._camera_demand = False
                self._want_h264 = False
                self._want_mjpeg = False
                self._active_ws = ws
                # 浅队列（4 帧）防止公网隧道下积压数十帧旧画面，确保 live<->hd 秒级切流
                self._h264_queue = asyncio.Queue(maxsize=4)
            self._notify_hub_link_changed()

            await self._safe_send_json(
                ws,
                {
                    "type": "hello",
                    "device_id": did,
                    "lan_ip": get_local_ipv4(),
                    "lan_port": self.hub._lan_port,
                    "video_only": self.video_only,
                    "capabilities": {"h264_fmp4": True},
                },
            )
            # 立即推送首帧设备状态
            await self._safe_send_json(ws, {"type": "status", "data": self.hub.status_payload()})
            with self._lock:
                self._tx_status += 1

            status_task = asyncio.create_task(self._status_loop(ws))
            camera_task = asyncio.create_task(self._camera_loop(ws))
            h264_task = asyncio.create_task(self._h264_send_loop(ws))
            stop_watch = asyncio.create_task(self._watch_stop(ws))
            try:
                while not self._stopping and not ws.closed:
                    try:
                        msg = await asyncio.wait_for(ws.receive(), timeout=self.receive_timeout_s)
                    except asyncio.TimeoutError:
                        with self._lock:
                            self._last_error = f"云端 WSS {int(self.receive_timeout_s)}s 无响应，判定链路断开并重连"
                        break
                    self._last_rx_mono = time.monotonic()
                    if msg.type == WSMsgType.TEXT:
                        try:
                            pkt = json.loads(msg.data)
                        except ValueError:
                            continue
                        ptype = pkt.get("type")
                        if ptype == "welcome":
                            self._apply_camera_demand(
                                bool(pkt.get("camera_demand", False)),
                                str(pkt.get("camera_mode", "live")),
                                want_h264=pkt.get("want_h264"),
                                want_mjpeg=pkt.get("want_mjpeg"),
                            )
                        elif ptype == "camera_demand":
                            self._apply_camera_demand(
                                bool(pkt.get("active", False)),
                                str(pkt.get("mode", "live")),
                                want_h264=pkt.get("want_h264"),
                                want_mjpeg=pkt.get("want_mjpeg"),
                            )
                        elif ptype == "rpc":
                            asyncio.create_task(self._handle_rpc(ws, pkt))
                    elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                        break
            finally:
                self._h264_encoder.stop()
                for t in (status_task, camera_task, h264_task, stop_watch):
                    t.cancel()
                await asyncio.gather(status_task, camera_task, h264_task, stop_watch, return_exceptions=True)
                self._restore_camera_if_woken()
                with self._lock:
                    self._connected = False
                    self._camera_demand = False
                    self._want_h264 = False
                    self._want_mjpeg = False
                    self._h264_queue = None
                    if self._active_ws is ws:
                        self._active_ws = None
                self._notify_hub_link_changed()

    def _wake_camera_if_off(self, mode: str) -> None:
        cam = self.hub.camera
        if cam is None or not hasattr(cam, "set_tier"):
            return
        try:
            snap = cam.snapshot()
            if snap.get("tier") == "T0" or snap.get("status") == "off":
                target_tier = "T2" if mode == "hd" else "T1"
                if cam.set_tier(target_tier):
                    with self._lock:
                        self._cam_auto_woken = True
        except Exception:
            pass

    def _restore_camera_if_woken(self) -> None:
        with self._lock:
            woken = self._cam_auto_woken
            self._cam_auto_woken = False
        if not woken:
            return
        cam = self.hub.camera
        if cam is None or not hasattr(cam, "set_tier"):
            return
        try:
            sleeping = bool(self.hub.controller and self.hub.controller.snapshot().get("sleeping"))
            if sleeping:
                cam.set_tier("T0")
        except Exception:
            pass

    def _apply_camera_demand(
        self,
        active: bool,
        mode: str,
        *,
        want_h264: Any = None,
        want_mjpeg: Any = None,
    ) -> None:
        m = "hd" if str(mode).lower() == "hd" else "live"
        if want_h264 is None and want_mjpeg is None:
            w_h264 = False
            w_mjpeg = bool(active)
        else:
            w_h264 = bool(active and want_h264)
            w_mjpeg = bool(active and want_mjpeg)

        prev_mode = self._camera_mode
        with self._lock:
            self._camera_demand = bool(active)
            self._want_h264 = w_h264
            self._want_mjpeg = w_mjpeg
            self._camera_mode = m

        # 切换模式或停流时立即排空发送队列中残留的旧模式分片
        if (not w_h264) or (prev_mode != m):
            q = self._h264_queue
            if q is not None:
                while not q.empty():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        break

        if active:
            self._wake_camera_if_off(m)
            if w_h264:
                if not self._h264_encoder.start(m, self._on_h264_chunk):
                    # ffmpeg 不可用时自动降级为 MJPEG，确保云端画面永不中断
                    with self._lock:
                        self._want_h264 = False
                        self._want_mjpeg = True
            else:
                self._h264_encoder.stop()
        else:
            self._h264_encoder.stop()
            self._restore_camera_if_woken()
        if self._cam_wake is not None:
            self._cam_wake.set()

    def _on_h264_chunk(self, kind: str, mode: str, payload: bytes, meta: Any) -> None:
        loop = self._loop
        q = self._h264_queue
        if loop is None or not loop.is_running() or q is None:
            return
        if kind == "init":
            pkt = pack_h264_init_frame(mode, str(meta or "avc1.42C01F"), payload)
            priority = True
        else:
            is_kf = bool(meta)
            pkt = pack_h264_frag_frame(mode, is_kf, payload)
            priority = is_kf

        def _enqueue() -> None:
            if q.full():
                if not priority:
                    return
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(pkt)
            except asyncio.QueueFull:
                pass

        try:
            loop.call_soon_threadsafe(_enqueue)
        except RuntimeError:
            pass

    async def _h264_send_loop(self, ws) -> None:
        q = self._h264_queue
        if q is None:
            return
        while not self._stopping and not ws.closed:
            pkt = await q.get()
            if self._stopping or ws.closed:
                break
            # 发送前再次校验帧模式，彻底拦截已切流/停流后的过期旧模式分片
            with self._lock:
                cur_want = self._want_h264 and self._camera_demand
                cur_mode_b = 1 if self._camera_mode == "hd" else 0
            if (not cur_want) or (len(pkt) >= 2 and pkt[1] != cur_mode_b):
                continue
            try:
                await self._safe_send_bytes(ws, pkt)
                with self._lock:
                    self._tx_h264_frags += 1
            except Exception:
                await asyncio.sleep(0.1)

    async def _watch_stop(self, ws) -> None:
        assert self._stop_event is not None
        await self._stop_event.wait()
        try:
            await ws.close()
        except Exception:
            pass

    async def _status_loop(self, ws) -> None:
        assert self._status_wake is not None
        last_ping_mono = time.monotonic()
        while not self._stopping and not ws.closed:
            self._status_wake.clear()
            # video_only 模式下每 3s 发轻量 JSON ping，确保云端与 RDK 均可在 ~10s 内快速感知真断网
            timeout = 3.0 if self.video_only else self.status_interval_s
            try:
                await asyncio.wait_for(self._status_wake.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            if self._stopping or ws.closed:
                break
            if self.video_only:
                # MQTT 承担高频物模型上报时，WSS 仅发送轻量保活帧以维持按需视频通道在线并双向测活
                await self._safe_send_json(ws, {"type": "ping", "ts": time.time()})
                last_ping_mono = time.monotonic()
                continue
            payload = self.hub.status_payload()
            await self._safe_send_json(ws, {"type": "status", "data": payload})
            with self._lock:
                self._tx_status += 1
            # 非 video_only 模式亦每 4s 捎带一次轻量 ping 换取云端 pong，保证静默断网 <= 10s 秒级检出
            now_m = time.monotonic()
            if (now_m - last_ping_mono) >= 4.0:
                await self._safe_send_json(ws, {"type": "ping", "ts": time.time()})
                last_ping_mono = now_m

    async def _camera_loop(self, ws) -> None:
        assert self._cam_wake is not None
        loop = asyncio.get_running_loop()
        last_stamp = -1.0
        while not self._stopping and not ws.closed:
            with self._lock:
                active = self._camera_demand and self._want_mjpeg
                mode = self._camera_mode
            if not active:
                self._cam_wake.clear()
                await self._cam_wake.wait()
                last_stamp = -1.0
                continue

            try:
                if mode == "hd":
                    res = self.hub.get_hd_jpeg()
                    if res is None:
                        res = await loop.run_in_executor(None, lambda: self.hub.encode_live_jpeg(quality=82))
                    interval = 1.0 / self.hd_fps
                    prefix = b"\x01"
                else:
                    res = await loop.run_in_executor(None, lambda: self.hub.encode_live_jpeg(quality=self.jpeg_quality))
                    interval = 1.0 / self.live_fps
                    prefix = b"\x00"

                if res is not None:
                    jpeg, stamp = res
                    if stamp != last_stamp and jpeg:
                        last_stamp = stamp
                        await self._safe_send_bytes(ws, prefix + jpeg)
                        with self._lock:
                            self._tx_frames += 1
            except Exception:
                interval = 0.5
            await asyncio.sleep(interval)

    async def _handle_rpc(self, ws, pkt: dict[str, Any]) -> None:
        req_id = str(pkt.get("id") or "")
        method = str(pkt.get("method") or "")
        payload = pkt.get("payload") if isinstance(pkt.get("payload"), dict) else {}
        with self._lock:
            self._rx_rpcs += 1

        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(None, lambda: execute_hub_rpc_envelope(self.hub, method, payload))
        resp = {"type": "rpc_resp", "id": req_id, **res}

        try:
            await self._safe_send_json(ws, resp)
            if self._status_wake is not None:
                self._status_wake.set()
        except Exception:
            pass

    def _execute_rpc_sync(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        return execute_hub_rpc(self.hub, method, payload)
