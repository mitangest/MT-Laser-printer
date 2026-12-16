"""RDK X5 局域网客户端实现（mDNS 自动发现 + 6 位 PIN 配对 + HTTP + 10 Hz WS + 异步 MJPEG 实时流）。"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

import aiohttp

from .transport import DiscoveredDevice, TransportBase, TransportError

DEFAULT_CLIENT_CFG_PATH = Path.home() / ".config" / "mt-laser-pc" / "client.json"
MDNS_SERVICE_TYPE = "_mtlaser._tcp.local."


def discover_lan_devices(timeout_s: float = 1.8) -> list[DiscoveredDevice]:
    """通过 mDNS `_mtlaser._tcp.local.` 发现局域网内全部 RDK X5 设备。"""
    found: dict[str, DiscoveredDevice] = {}
    try:
        from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

        class _Listener(ServiceListener):
            def add_service(self, zc: Zeroconf, type_: str, name: str) -> None:
                info = zc.get_service_info(type_, name, timeout=800)
                if info is None or not info.addresses:
                    return
                ip = socket.inet_ntoa(info.addresses[0])
                props = {
                    (k.decode("utf-8", "ignore") if isinstance(k, bytes) else str(k)): (
                        v.decode("utf-8", "ignore") if isinstance(v, bytes) else str(v)
                    )
                    for k, v in (info.properties or {}).items()
                }
                dev_id = props.get("device_id") or name.split(".")[0]
                found[f"{ip}:{info.port}"] = DiscoveredDevice(
                    device_id=dev_id,
                    host=ip,
                    port=int(info.port),
                    name=name,
                )

            def update_service(self, zc: Zeroconf, type_: str, name: str) -> None:
                self.add_service(zc, type_, name)

            def remove_service(self, zc: Zeroconf, type_: str, name: str) -> None:
                pass

        zc = Zeroconf()
        try:
            ServiceBrowser(zc, MDNS_SERVICE_TYPE, _Listener())
            time.sleep(max(0.2, float(timeout_s)))
        finally:
            zc.close()
    except Exception:
        return []
    return list(found.values())


class MjpegStreamWorker:
    """后台异步 MJPEG 拉流器：解析 multipart/x-mixed-replace 帧并在断线时指数退避重连。"""

    def __init__(
        self,
        url_provider: Callable[[str], str],
        headers_provider: Callable[[], dict[str, str]],
        on_frame: Callable[[bytes], None],
        on_status: Callable[[str], None] | None = None,
        mode: str = "live",
    ):
        self._url_provider = url_provider
        self._headers_provider = headers_provider
        self._on_frame = on_frame
        self._on_status = on_status
        self._mode = mode if mode in ("live", "hd") else "live"
        self._stop_evt = threading.Event()
        self._restart_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._active_resp = None
        self.reconnect_count = 0

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode in ("live", "hd") and mode != self._mode:
            self._mode = mode
            self._restart_evt.set()
            self._abort_active_resp()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._restart_evt.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="pc-mjpeg-stream")
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._restart_evt.set()
        self._abort_active_resp()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _abort_active_resp(self) -> None:
        resp = self._active_resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def _emit_status(self, text: str) -> None:
        if self._on_status is not None:
            try:
                self._on_status(text)
            except Exception:
                pass

    def _run(self) -> None:
        backoff = 0.4
        while not self._stop_evt.is_set():
            self._restart_evt.clear()
            url = self._url_provider(self._mode)
            headers = self._headers_provider()
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                self._emit_status(f"正在连接摄像头流（{'流畅 10fps' if self._mode == 'live' else '高清 2fps'}）…")
                with urllib.request.urlopen(req, timeout=2.5) as resp:
                    self._active_resp = resp
                    if resp.status != 200:
                        raise TransportError(f"HTTP {resp.status}", status_code=resp.status)
                    backoff = 0.4
                    self._emit_status("实时画面已连接" + (" · 流畅" if self._mode == "live" else " · 高清"))
                    buf = bytearray()
                    while not self._stop_evt.is_set() and not self._restart_evt.is_set():
                        chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        # 提取所有完整 JPEG 帧（FF D8 .. FF D9）
                        while True:
                            s = buf.find(b"\xff\xd8")
                            if s < 0:
                                if len(buf) > 4096:
                                    del buf[:-2]
                                break
                            e = buf.find(b"\xff\xd9", s + 2)
                            if e < 0:
                                if s > 0:
                                    del buf[:s]
                                break
                            jpeg = bytes(buf[s : e + 2])
                            del buf[: e + 2]
                            try:
                                self._on_frame(jpeg)
                            except Exception:
                                pass
            except urllib.error.HTTPError as exc:
                if exc.code == 503:
                    self._emit_status("摄像头未开启（503），等待恢复…")
                elif exc.code == 429:
                    self._emit_status("并发视频流已达 2 路上限（429），稍后重试…")
                elif exc.code == 401:
                    self._emit_status("未配对或令牌失效（401）")
                else:
                    self._emit_status(f"视频流 HTTP {exc.code}，重连中…")
            except Exception as exc:
                if not self._stop_evt.is_set() and not self._restart_evt.is_set():
                    self._emit_status(f"视频流中断，正在重连… ({exc})")
            finally:
                self._active_resp = None

            if self._stop_evt.is_set():
                break
            if not self._restart_evt.is_set():
                self.reconnect_count += 1
                self._stop_evt.wait(backoff)
                backoff = min(4.0, backoff * 1.6)


class LanClient(TransportBase):
    """RDK X5 局域网 REST + WebSocket + MJPEG 客户端。"""

    def __init__(
        self,
        host: str = "10.42.0.101",
        port: int = 8090,
        token: str = "",
        config_path: str | Path | None = None,
    ):
        self.host = str(host)
        self.port = int(port)
        self.token = str(token or "")
        self.device_id = ""
        self.config_path = Path(config_path) if config_path else DEFAULT_CLIENT_CFG_PATH
        self._ws_stop = threading.Event()
        self._ws_thread: threading.Thread | None = None
        self._load_saved()

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _load_saved(self) -> None:
        if self.token:
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            key = f"{self.host}:{self.port}"
            tokens = data.get("tokens") or {}
            if key in tokens:
                self.token = str(tokens[key])

    def save_config(self) -> None:
        try:
            try:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except (OSError, ValueError):
                data = {}
            data["last_host"] = self.host
            data["last_port"] = self.port
            tokens = dict(data.get("tokens") or {})
            if self.token:
                tokens[f"{self.host}:{self.port}"] = self.token
            data["tokens"] = tokens
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.config_path)
        except OSError:
            pass

    def set_endpoint(self, host: str, port: int, token: str = "") -> None:
        self.host = str(host).strip()
        self.port = int(port)
        self.token = str(token or "")
        if not self.token:
            self._load_saved()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = dict(extra or {})
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _request_raw(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        content_type: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, bytes]:
        headers = self._headers()
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(self.base_url + path, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            msg = f"HTTP {exc.code}"
            details = {}
            try:
                parsed = json.loads(raw.decode("utf-8", "ignore"))
                if isinstance(parsed, dict):
                    msg = str(parsed.get("error") or msg)
                    details = parsed.get("details") or {}
            except ValueError:
                pass
            raise TransportError(msg, status_code=exc.code, details=details) from exc
        except Exception as exc:
            raise TransportError(f"无法连接设备 {self.base_url}：{exc}") from exc

    def _request_json(self, method: str, path: str, payload: dict | None = None, timeout: float = 10.0) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        ctype = "application/json" if payload is not None else None
        _, raw = self._request_raw(method, path, body=body, content_type=ctype, timeout=timeout)
        return json.loads(raw.decode("utf-8")) if raw else {}

    # ======================== REST API 实现 ========================

    def check_health(self) -> dict:
        data = self._request_json("GET", "/api/v1/health", timeout=3.0)
        if data.get("device_id"):
            self.device_id = str(data["device_id"])
        return data

    def pair(self, pin: str, client_name: str = "MT-Laser PC") -> dict:
        res = self._request_json("POST", "/api/v1/pair", {"pin": str(pin).strip(), "client_name": client_name})
        self.token = str(res.get("token", ""))
        self.device_id = str(res.get("device_id", self.device_id))
        self.save_config()
        return res

    def get_status(self) -> dict:
        return self._request_json("GET", "/api/v1/device/status", timeout=5.0)

    def upload_job(
        self,
        mtjob_path: str | Path,
        auto_start: bool = False,
        timelapse_enabled: bool = False,
        timelapse_interval_s: int = 5,
    ) -> dict:
        raw = Path(mtjob_path).read_bytes()
        q = urllib.parse.urlencode({
            "auto_start": "true" if auto_start else "false",
            "timelapse_enabled": "true" if timelapse_enabled else "false",
            "timelapse_interval_s": str(int(timelapse_interval_s)),
        })
        _, resp_bytes = self._request_raw(
            "POST",
            f"/api/v1/jobs?{q}",
            body=raw,
            content_type="application/octet-stream",
            timeout=60.0,
        )
        return json.loads(resp_bytes.decode("utf-8"))

    def job_action(self, job_id: str, action: str, **kwargs) -> dict:
        body = {"action": action}
        body.update(kwargs)
        return self._request_json("POST", f"/api/v1/jobs/{job_id}/action", body, timeout=15.0)

    def delete_job(self, job_id: str) -> dict:
        return self._request_json("DELETE", f"/api/v1/jobs/{job_id}")

    def calibration_height(self, action: str, **kwargs) -> dict:
        body = {"action": action}
        body.update(kwargs)
        return self._request_json("POST", "/api/v1/calibration/height", body, timeout=50.0)

    def get_region(self) -> dict:
        return self._request_json("GET", "/api/v1/calibration/region", timeout=5.0)

    def set_region_polygon(
        self,
        points: list[list[float]],
        kind: str = "polygon",
        inset_mm: float = 0.0,
        preset_name: str = "",
    ) -> dict:
        return self._request_json(
            "PUT",
            "/api/v1/calibration/region",
            {
                "points": points,
                "kind": str(kind or "polygon"),
                "inset_mm": float(inset_mm),
                "preset_name": str(preset_name or ""),
            },
            timeout=10.0,
        )

    def calibration_region(self, action: str, **kwargs) -> dict:
        body = {"action": action}
        body.update(kwargs)
        return self._request_json("POST", "/api/v1/calibration/region", body, timeout=30.0)

    def jog(self, action: str, **kwargs) -> dict:
        body = {"action": action}
        body.update(kwargs)
        return self._request_json("POST", "/api/v1/control/jog", body, timeout=10.0)

    def camera_snapshot(self) -> bytes:
        _, raw = self._request_raw("GET", "/api/v1/camera/snapshot", timeout=6.0)
        return raw

    def set_camera_tier(self, tier: str) -> dict:
        return self._request_json("POST", "/api/v1/camera/tier", {"tier": tier}, timeout=8.0)

    def download_timelapse(self, job_id: str, dest_path: str | Path) -> Path:
        _, raw = self._request_raw("GET", f"/api/v1/media/timelapse/{job_id}", timeout=60.0)
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        return target

    def create_mjpeg_worker(
        self,
        on_frame: Callable[[bytes], None],
        on_status: Callable[[str], None] | None = None,
        mode: str = "live",
    ) -> MjpegStreamWorker:
        return MjpegStreamWorker(
            url_provider=lambda m: f"{self.base_url}/api/v1/camera/stream?mode={m}",
            headers_provider=self._headers,
            on_frame=on_frame,
            on_status=on_status,
            mode=mode,
        )

    # ======================== 10 Hz WebSocket 实时订阅 ========================

    def start_ws(self, on_status: Callable[[dict], None], on_event: Callable[[dict], None] | None = None) -> None:
        self.stop_ws()
        self._ws_stop.clear()
        self._ws_thread = threading.Thread(
            target=self._ws_loop_thread,
            args=(on_status, on_event),
            daemon=True,
            name="pc-ws-client",
        )
        self._ws_thread.start()

    def stop_ws(self) -> None:
        self._ws_stop.set()
        if self._ws_thread is not None:
            self._ws_thread.join(timeout=3.0)
            self._ws_thread = None

    def _ws_loop_thread(self, on_status, on_event) -> None:
        async def _runner():
            while not self._ws_stop.is_set():
                if not self.token:
                    await asyncio.sleep(0.5)
                    continue
                ws_url = f"ws://{self.host}:{self.port}/api/v1/ws"
                try:
                    ws_timeout = (
                        aiohttp.ClientWSTimeout(ws_close=5.0)
                        if hasattr(aiohttp, "ClientWSTimeout")
                        else 5.0
                    )
                    async with aiohttp.ClientSession() as sess:
                        async with sess.ws_connect(ws_url, headers=self._headers(), heartbeat=15.0, timeout=ws_timeout) as ws:
                            async for msg in ws:
                                if self._ws_stop.is_set():
                                    break
                                if msg.type == aiohttp.WSMsgType.TEXT:
                                    try:
                                        payload = json.loads(msg.data)
                                    except ValueError:
                                        continue
                                    kind = payload.get("type")
                                    if kind == "status" and on_status is not None:
                                        on_status(payload.get("data") or {})
                                    elif kind == "event" and on_event is not None:
                                        on_event(payload)
                                elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    break
                except Exception:
                    pass
                if not self._ws_stop.is_set():
                    await asyncio.sleep(1.0)

        try:
            asyncio.run(_runner())
        except Exception:
            pass
