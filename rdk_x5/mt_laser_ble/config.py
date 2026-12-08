"""RDK X5 BLE 上位机配置管理与宿主机系统信息采集（对接 ESP32 NimBLE 网关）。"""

from __future__ import annotations

import json
import os
import platform
import socket
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Optional

# ==================== ESP32 BLE 网关默认配置与 GATT UUID ====================

DEFAULT_BLE_DEVICE_NAME = "CoreXY_ESP32_B"
DEFAULT_BLE_ADDRESS = ""  # 留空按名称/NUS UUID 自动扫描；可填 MAC 直连加速重连
DEFAULT_RDK_BT_NAME = ""  # RDK X5 本机蓝牙别名（留空由您按需填写，可与 ESP32 BLE_RDK_HOST_NAME 对应）

DEFAULT_HTTP_HOST = "0.0.0.0"
DEFAULT_HTTP_PORT = 8080
DEFAULT_MDNS_HOST = "mt-laser.local"
DEFAULT_JOG_WATCHDOG_MS = 300
DEFAULT_OTA_UART_BAUD = 460800

# NUS 主透传服务 UUID
BLE_UUID_NUS_SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
BLE_UUID_NUS_RX_CHR = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # RDK -> ESP32 -> STM32
BLE_UUID_NUS_TX_CHR = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # STM32 -> ESP32 -> RDK

# STM32 远程 OTA 专用服务 UUID
BLE_UUID_OTA_SERVICE = "6e400101-b5a3-f393-e0a9-e50e24dcca9e"
BLE_UUID_OTA_CTRL_CHR = "6e400102-b5a3-f393-e0a9-e50e24dcca9e"
BLE_UUID_OTA_DATA_CHR = "6e400103-b5a3-f393-e0a9-e50e24dcca9e"


@dataclass
class AppConfig:
    ble_device_name: str = DEFAULT_BLE_DEVICE_NAME
    ble_address: str = DEFAULT_BLE_ADDRESS
    rdk_bt_name: str = DEFAULT_RDK_BT_NAME
    ota_uart_baud: int = DEFAULT_OTA_UART_BAUD
    http_host: str = DEFAULT_HTTP_HOST
    http_port: int = DEFAULT_HTTP_PORT
    mdns_host: str = DEFAULT_MDNS_HOST
    jog_watchdog_ms: int = DEFAULT_JOG_WATCHDOG_MS

    @classmethod
    def load(cls, path: Path) -> "AppConfig":
        cfg = cls()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for key in (
                        "ble_device_name",
                        "ble_address",
                        "rdk_bt_name",
                        "ota_uart_baud",
                        "http_host",
                        "http_port",
                        "mdns_host",
                        "jog_watchdog_ms",
                    ):
                        if key in data:
                            setattr(cfg, key, data[key])
            except Exception:
                pass
        return cfg

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def get_primary_ip() -> str:
    """获取 RDK X5 当前主要局域网 IPv4 地址。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"


def get_all_lan_ipv4() -> list[str]:
    """收集本机所有可用局域网 IPv4 地址（主 IP 排在首位，自动去重）。"""
    ips: list[str] = []
    primary = get_primary_ip()
    if primary and not primary.startswith("127."):
        ips.append(primary)

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass

    # Linux 宿主机补充读取 /proc/net/fib_trie（零外部命令依赖，兼容 RDK X5 多网卡场景）
    fib_path = Path("/proc/net/fib_trie")
    if fib_path.is_file():
        try:
            lines = fib_path.read_text(encoding="utf-8", errors="ignore").splitlines()
            for idx, line in enumerate(lines):
                if "/32 host LOCAL" in line and idx > 0:
                    prev = lines[idx - 1].strip()
                    parts = prev.split()
                    if parts:
                        cand = parts[-1]
                        if (
                            cand.count(".") == 3
                            and not cand.startswith("127.")
                            and not cand.startswith("169.254.")
                            and cand not in ips
                        ):
                            ips.append(cand)
        except OSError:
            pass

    if not ips:
        ips.append(primary or "127.0.0.1")
    return ips


def read_board_model() -> str:
    """读取 Linux 设备树主板型号（RDK X5 返回 D-Robotics RDK X5 等）。"""
    for p in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model"):
        try:
            raw = Path(p).read_bytes().replace(b"\x00", b"").decode("utf-8", errors="ignore").strip()
            if raw:
                return raw
        except OSError:
            continue
    return f"{platform.system()} ({platform.machine()})"


def read_cpu_temp_c() -> Optional[float]:
    for p in (
        "/sys/class/thermal/thermal_zone0/temp",
        "/sys/class/thermal/thermal_zone1/temp",
    ):
        try:
            val = int(Path(p).read_text(encoding="utf-8").strip())
            return round(val / 1000.0, 1) if val > 200 else float(val)
        except (OSError, ValueError):
            continue
    return None


def read_memory_mb() -> tuple[int, int]:
    total_kb = avail_kb = 0
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = int(line.split()[1])
    except (OSError, ValueError):
        pass
    return total_kb // 1024, avail_kb // 1024


def get_host_system_info(start_monotonic: float) -> Dict[str, Any]:
    mem_total_mb, mem_avail_mb = read_memory_mb()
    lan_ips = get_all_lan_ipv4()
    return {
        "board": read_board_model(),
        "hostname": socket.gethostname(),
        "ip": lan_ips[0] if lan_ips else get_primary_ip(),
        "lan_ips": lan_ips,
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "uptime_s": int(max(0.0, time.monotonic() - start_monotonic)),
        "cpu_temp_c": read_cpu_temp_c(),
        "mem_total_mb": mem_total_mb,
        "mem_free_mb": mem_avail_mb,
        "pid": os.getpid(),
    }
