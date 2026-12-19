"""MT-Laser 赛场纯局域网应急全栈服务启动器（隔离运行目录，零系统污染）。

单进程内同时运行：
  1. 内置 MQTT v3.1.1 Broker（0.0.0.0:1883，支持账号密码、LWT 遗嘱、Retain、Keepalive 超时）；
  2. 完整云端 Web 平台（0.0.0.0:8085，含管理员后台、用户扫码下单、数字孪生大屏、按需 H.264 直播、
     云端 256 级/45° 切片、端侧视觉安全哨兵、FOTA 固件仓库、延时摄影画廊与多机台演示集群）。

所有数据库、上传文件、固件仓库、日志与本地密钥严格隔离于 `--runtime-dir`（默认 D:\\MT-Laser-Local-Runtime），
赛后删除该目录即可 100% 恢复电脑清洁状态。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from aiohttp import web

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = REPO_ROOT / "web"
SERVER_DIR = WEB_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from app import CloudWebServer, validate_stm32_app_image  # noqa: E402
from embedded_mqtt import EmbeddedMqttBroker  # noqa: E402

DEFAULT_RUNTIME_DIR = Path(r"D:\MT-Laser-Local-Runtime")


def detect_lan_ipv4_candidates() -> list[tuple[str, str]]:
    """探测本机可用于局域网接入的 IPv4 地址（优先 Windows 移动热点 192.168.137.1，自动过滤代理/WSL 虚拟网口）。"""
    candidates: list[tuple[str, str]] = []
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                [
                    "powershell", "-NoProfile", "-Command",
                    "Get-NetIPAddress -AddressFamily IPv4 | "
                    "Select-Object InterfaceAlias,IPAddress | ConvertTo-Json -Compress",
                ],
                text=True,
                timeout=6,
                stderr=subprocess.DEVNULL,
            ).strip()
            if out:
                raw = json.loads(out)
                rows = raw if isinstance(raw, list) else [raw]
                for row in rows:
                    ip = str(row.get("IPAddress") or "").strip()
                    alias = str(row.get("InterfaceAlias") or "").strip()
                    if not ip or ip.startswith(("127.", "169.254.", "198.18.", "198.19.")):
                        continue
                    al_low = alias.lower()
                    if any(skip in al_low for skip in ("wsl", "hyper-v", "mihomo", "clash", "wintun", "vethernet", "loopback")):
                        continue
                    candidates.append((alias, ip))
        except Exception:
            pass

    if not candidates:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith(("127.", "198.18.")):
                candidates.append(("default", ip))
        except Exception:
            pass

    # 排序：移动热点 192.168.137.1 最优先，其次无线网卡，其次其他局域网 IP
    def _rank(item: tuple[str, str]) -> tuple[int, str]:
        alias, ip = item
        if ip == "192.168.137.1":
            return (0, ip)
        if ip.startswith("192.168.137."):
            return (1, ip)
        if any(k in alias.lower() for k in ("本地连接*", "wi-fi", "wlan", "wireless")):
            return (2, ip)
        return (3, ip)

    candidates.sort(key=_rank)
    return candidates


def ensure_local_secrets(runtime_dir: Path) -> dict[str, Any]:
    """在隔离运行目录创建或加载本地局域网专属密钥/凭据（绝不写入仓库目录）。"""
    cfg_dir = runtime_dir / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    sec_path = cfg_dir / "local_secrets.json"
    if sec_path.is_file():
        try:
            data = json.loads(sec_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("bridge_token") and data.get("mqtt_device_pass"):
                return data
        except (OSError, ValueError):
            pass

    data = {
        "hotspot_ssid": "MT-Laser-LAN",
        "hotspot_pass": "mtlaser2026",
        "bridge_token": secrets.token_urlsafe(24),
        "mqtt_cloud_user": "mt_cloud",
        "mqtt_cloud_pass": secrets.token_hex(12),
        "mqtt_device_user": "mt-laser-ubuntu",
        "mqtt_device_pass": secrets.token_hex(12),
    }
    sec_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def sync_accounts_if_present(srv: CloudWebServer, runtime_dir: Path) -> int:
    """若隔离目录存在 accounts_seed.json 则同步至本地 SQLite；若库仍空则提示。"""
    seed_path = runtime_dir / "config" / "accounts_seed.json"
    if seed_path.is_file():
        try:
            items = json.loads(seed_path.read_text(encoding="utf-8"))
            if isinstance(items, list):
                for item in items:
                    srv.db.upsert_user(
                        username=str(item["username"]),
                        password=str(item["password"]),
                        role=str(item["role"]),
                        display_name=str(item.get("display_name") or item["username"]),
                    )
        except Exception as exc:
            print(f"[WARN] 导入 accounts_seed.json 失败：{exc}")
    return len(srv.db.list_users())


def ensure_demo_fleet_default(srv: CloudWebServer, *, mode: str = "auto") -> bool:
    """确保本地方案默认同步开启 4 台虚拟演示设备（2 台正常空闲 / 1 台异常待维修 / 1 台离线）。

    - mode="auto"（默认）：首次初始化隔离库时自动开启；若管理员后续在页面手动开关，则尊重已保存状态；
    - mode="on"：强制开启；
    - mode="off"：强制关闭。
    """
    if mode == "on":
        return srv.demo_fleet.set_enabled(True)
    if mode == "off":
        return srv.demo_fleet.set_enabled(False)
    cur = srv.db.get_kv("demo_fleet_enabled", None)
    if cur is None:
        return srv.demo_fleet.set_enabled(True)
    return srv.demo_fleet.is_enabled()


def seed_local_firmware_if_needed(srv: CloudWebServer) -> str | None:
    """若本地 FOTA 仓库为空且本机存在已编译 stm32.bin，则自动校验并预入库，断网也能完整演示 FOTA。"""
    existing = srv.db.list_firmware_releases()
    if existing:
        return str(existing[0].get("version") or "")
    for cand in (
        REPO_ROOT / "stm32" / "build" / "Release" / "stm32.bin",
        REPO_ROOT / "stm32" / "build" / "Debug" / "stm32.bin",
    ):
        if not cand.is_file():
            continue
        raw = cand.read_bytes()
        try:
            validate_stm32_app_image(raw)
        except ValueError:
            continue
        digest = hashlib.sha256(raw).hexdigest()
        stored_name = f"fw_local_{digest[:12]}.bin"
        (srv.firmware_dir / stored_name).write_bytes(raw)
        ver = f"local-{time.strftime('%Y%m%d')}-{digest[:6]}"
        try:
            srv.db.create_firmware_release(
                version=ver,
                filename=cand.name,
                stored_name=stored_name,
                size_bytes=len(raw),
                sha256=digest,
                notes="赛场离线应急包自动入库（已通过 ARM 向量表与 SHA-256 校验）",
                uploaded_by="local-init",
            )
            return ver
        except Exception:
            return None
    return None


async def run_all(args: argparse.Namespace) -> None:
    runtime_dir = Path(args.runtime_dir).resolve()
    data_dir = runtime_dir / "data"
    uploads_dir = runtime_dir / "uploads"
    firmware_dir = runtime_dir / "firmware"
    logs_dir = runtime_dir / "logs"
    for d in (data_dir, uploads_dir, firmware_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    sec = ensure_local_secrets(runtime_dir)
    db_path = data_dir / "mt_laser_local.db"

    # 1. 启动内置 MQTT v3.1.1 Broker（监听 0.0.0.0:1883）
    broker = EmbeddedMqttBroker(
        host=args.host,
        port=args.mqtt_port,
        credentials={
            sec["mqtt_cloud_user"]: sec["mqtt_cloud_pass"],
            sec["mqtt_device_user"]: sec["mqtt_device_pass"],
        },
        allow_anonymous=False,
    )
    actual_mqtt_port = await broker.start()

    # 2. 启动完整 CloudWebServer（复用主仓库 100% 全部功能）
    srv = CloudWebServer(
        web_root=WEB_ROOT,
        db_path=db_path,
        uploads_dir=uploads_dir,
        firmware_dir=firmware_dir,
        mqtt_enabled=True,
        mqtt_host="127.0.0.1",
        mqtt_port=actual_mqtt_port,
        mqtt_username=sec["mqtt_cloud_user"],
        mqtt_password=sec["mqtt_cloud_pass"],
    )
    # 锁定隔离目录内 bridge_token，方便 RDK 切换脚本零手工抄写自动读取
    srv.db.set_kv("bridge_token", sec["bridge_token"])
    user_cnt = sync_accounts_if_present(srv, runtime_dir)
    demo_enabled = ensure_demo_fleet_default(srv, mode=getattr(args, "demo_fleet", "auto"))
    fw_ver = seed_local_firmware_if_needed(srv)

    app = srv.build_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=args.host, port=args.port)
    await site.start()

    cands = detect_lan_ipv4_candidates()
    primary_ip = cands[0][1] if cands else "127.0.0.1"
    state_info = {
        "pid": os.getpid(),
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "runtime_dir": str(runtime_dir),
        "primary_ip": primary_ip,
        "all_ips": [{"interface": a, "ip": ip} for a, ip in cands],
        "web_port": args.port,
        "mqtt_port": actual_mqtt_port,
        "admin_url": f"http://{primary_ip}:{args.port}/admin.html",
        "dashboard_url": f"http://{primary_ip}:{args.port}/dashboard.html",
        "user_url": f"http://{primary_ip}:{args.port}/user.html?device_id=mt-laser-ubuntu",
        "mqtt_url": f"mqtt://{primary_ip}:{actual_mqtt_port}",
        "users_count": user_cnt,
        "demo_fleet_enabled": demo_enabled,
        "firmware_seeded": fw_ver or "",
    }
    state_path = runtime_dir / "runtime_state.json"
    state_path.write_text(json.dumps(state_info, ensure_ascii=False, indent=2), encoding="utf-8")

    print("=" * 72, flush=True)
    print("  MT-Laser 赛场纯局域网应急全栈服务已启动（零外网依赖 · 全功能镜像）", flush=True)
    print("=" * 72, flush=True)
    print(f"  隔离数据目录 : {runtime_dir}", flush=True)
    print(f"  局域网主 IP  : {primary_ip}  (检测到接口: {', '.join(f'{a}={ip}' for a, ip in cands) or '127.0.0.1'})", flush=True)
    print(f"  管理员后台   : {state_info['admin_url']}", flush=True)
    print(f"  数字孪生大屏 : {state_info['dashboard_url']}", flush=True)
    print(f"  手机扫码端   : {state_info['user_url']}", flush=True)
    print(f"  本地 MQTT    : {state_info['mqtt_url']}  (内置 MQTT v3.1.1 Broker 运行中)", flush=True)
    print(f"  已载入账户数 : {user_cnt} 个   |   FOTA 预置固件: {fw_ver or '未检测到 stm32.bin'}", flush=True)
    demo_desc = "已开启（4 台：2 正常空闲 / 1 温湿度+XY故障待维修 / 1 离线）" if demo_enabled else "已关闭（可在后台随时一键开启）"
    print(f"  虚拟演示集群 : {demo_desc}", flush=True)
    print("-" * 72, flush=True)
    print("  提示：请用上面的局域网 IP 网址打开管理员后台，生成的二维码手机连热点即可直接扫码！", flush=True)
    print("  按 Ctrl+C 或运行「4_停止并一键清理恢复电脑.bat」即可安全退出。", flush=True)
    print("=" * 72, flush=True)

    stop_evt = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop(*_sig_args: Any) -> None:
        loop.call_soon_threadsafe(stop_evt.set)

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig_val = getattr(signal, sig_name, None)
        if sig_val is None:
            continue
        try:
            loop.add_signal_handler(sig_val, stop_evt.set)
        except (NotImplementedError, ValueError, OSError):
            try:
                signal.signal(sig_val, _request_stop)
            except (ValueError, OSError):
                pass

    try:
        while not stop_evt.is_set():
            await asyncio.sleep(0.5)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        print("\n正在优雅停止本地全栈服务与 MQTT Broker...", flush=True)
        await runner.cleanup()
        await broker.stop()
        try:
            if state_path.is_file():
                state_path.unlink()
        except OSError:
            pass
        print("已完全停止，零进程残留。", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MT-Laser 本地应急局域网全栈服务（内置 MQTT + Web 平台）")
    parser.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR), help="隔离运行时数据目录（默认 D:\\MT-Laser-Local-Runtime）")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8085)
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument(
        "--demo-fleet",
        choices=("auto", "on", "off"),
        default="auto",
        help="4 台虚拟演示设备默认开关（auto=新库默认开启并保留管理员手动切换；on/off=强制开启/关闭）",
    )
    args = parser.parse_args(argv)
    try:
        asyncio.run(run_all(args))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
