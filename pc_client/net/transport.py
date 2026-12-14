"""PC 客户端传输层抽象基类（局域网 LanClient 与未来 M5 公网 CloudTransport 共享契约）。"""
from __future__ import annotations

import abc
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


class TransportError(RuntimeError):
    """通信或远端业务错误，可携带 HTTP 状态码与结构化 details（如越界明细）。"""

    def __init__(self, message: str, status_code: int = 0, details: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.details = details or {}


@dataclass(frozen=True)
class DiscoveredDevice:
    """局域网 mDNS 或云端发现的设备描述。"""

    device_id: str
    host: str
    port: int
    name: str = ""

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


class TransportBase(abc.ABC):
    """PC ↔ RDK X5 统一传输抽象接口（不改上层 UI 即可切换 LAN / CloudRelay）。"""

    @abc.abstractmethod
    def check_health(self) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def pair(self, pin: str, client_name: str = "MT-Laser PC") -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def get_status(self) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def upload_job(
        self,
        mtjob_path: str | Path,
        auto_start: bool = False,
        timelapse_enabled: bool = False,
        timelapse_interval_s: int = 5,
    ) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def job_action(self, job_id: str, action: str, **kwargs) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def delete_job(self, job_id: str) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def calibration_height(self, action: str, **kwargs) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def calibration_region(self, action: str, **kwargs) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def jog(self, action: str, **kwargs) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def camera_snapshot(self) -> bytes:
        raise NotImplementedError

    @abc.abstractmethod
    def set_camera_tier(self, tier: str) -> dict:
        raise NotImplementedError

    @abc.abstractmethod
    def download_timelapse(self, job_id: str, dest_path: str | Path) -> Path:
        raise NotImplementedError

    @abc.abstractmethod
    def start_ws(self, on_status: Callable[[dict], None], on_event: Callable[[dict], None] | None = None) -> None:
        raise NotImplementedError

    @abc.abstractmethod
    def stop_ws(self) -> None:
        raise NotImplementedError
