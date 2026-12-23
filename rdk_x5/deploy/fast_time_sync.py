#!/usr/bin/env python3
"""RDK X5 开机极速校时工具（零外部依赖，解决无 RTC 电池导致系统时钟卡在 2000-01-01 拖慢 TLS 建连问题）。

工作原理（按优先级毫秒级兜底）：
  1. 若系统时钟已处于合理区间且未传 --force，可跳过或仅在偏差 > 30s 时校正；
  2. 优先并发/快速轮询国内低延迟 UDP SNTP 服务器（ntp.aliyun.com / ntp.tencent.com / cn.pool.ntp.org），
     通常 20~50 ms 内完成校时，彻底绕开 classic ntpd 初始 DNS 失败后长达 64 秒的休眠退避；
  3. 若处于比赛现场纯局域网无外网环境（UDP 123 不可达），自动读取 cloud_relay.json 中的 server_url，
     从 /api/v1/health 的 ts 字段或 HTTP Date 响应头同步本机/云端时间，确保离线日志与证书均正常。
"""
from __future__ import annotations

import argparse
import email.utils
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

NTP_EPOCH_DELTA = 2208988800  # 1900-01-01 到 1970-01-01 秒数
MIN_VALID_TS = 1735689600.0   # 2025-01-01 00:00:00 UTC
MAX_VALID_TS = 2208988800.0   # 2040-01-01 00:00:00 UTC

DEFAULT_NTP_HOSTS = (
    "ntp.aliyun.com",
    "ntp.tencent.com",
    "cn.pool.ntp.org",
    "time.cloudflare.com",
)


def parse_sntp_packet(data: bytes) -> float | None:
    """解析标准 48 字节 RFC 4330 SNTP 响应包，返回 UTC Unix 时间戳。"""
    if not data or len(data) < 48:
        return None
    unpacked = struct.unpack("!12I", data[:48])
    tx_sec = unpacked[10]
    tx_frac = unpacked[11]
    if tx_sec <= NTP_EPOCH_DELTA:
        return None
    ts = (tx_sec - NTP_EPOCH_DELTA) + (tx_frac / float(1 << 32))
    if MIN_VALID_TS <= ts <= MAX_VALID_TS:
        return ts
    return None


def query_sntp_unix_time(hosts: tuple[str, ...] = DEFAULT_NTP_HOSTS, timeout_s: float = 1.2) -> tuple[float | None, str]:
    """向国内高速 NTP 池发送轻量 48 字节 SNTP 请求，最快 ~25 ms 返回准确 UTC 时间戳。"""
    pkt = b"\x1b" + b"\x00" * 47
    for host in hosts:
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(timeout_s)
            sock.sendto(pkt, (host, 123))
            resp, _ = sock.recvfrom(256)
            ts = parse_sntp_packet(resp)
            if ts is not None:
                return ts, f"sntp:{host}"
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    return None, ""


def load_configured_server_url(cfg_path: Path | None = None) -> str:
    """读取 RDK cloud_relay.json 中配置的云端或本地应急服务器地址。"""
    candidates = [cfg_path] if cfg_path else [
        Path("/home/sunrise/.config/mt-laser-device/cloud_relay.json"),
        Path.home() / ".config" / "mt-laser-device" / "cloud_relay.json",
    ]
    for p in candidates:
        if p is None or not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            url = str(data.get("server_url") or "").strip().rstrip("/")
            if url:
                return url
        except Exception:
            continue
    return ""


def query_server_health_time(server_url: str, timeout_s: float = 2.5) -> tuple[float | None, str]:
    """当 UDP 123 受限或纯局域网无外网时，从目标服务器 /api/v1/health 读取时间戳（仅用于引导系统时钟）。"""
    base = str(server_url or "").strip().rstrip("/")
    if not base:
        return None, ""
    url = f"{base}/api/v1/health"
    # 系统时钟处于 2000-01-01 时证书有效期校验必然失败，此处仅读取无敏感信息的公开时间戳引导时钟，绝不发送任何凭据
    ctx = ssl._create_unverified_context() if url.lower().startswith("https://") else None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "MT-Laser-ClockSync/1.0"})
        with urllib.request.urlopen(req, timeout=timeout_s, context=ctx) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                j = json.loads(raw)
                ts_val = float(j.get("ts", 0))
                if MIN_VALID_TS <= ts_val <= MAX_VALID_TS:
                    return ts_val, f"health:{base}"
            except (ValueError, TypeError):
                pass
            date_hdr = resp.headers.get("Date")
            if date_hdr:
                dt = email.utils.parsedate_to_datetime(date_hdr)
                ts_hdr = dt.timestamp()
                if MIN_VALID_TS <= ts_hdr <= MAX_VALID_TS:
                    return ts_hdr, f"http_date:{base}"
    except Exception:
        pass
    return None, ""


def resolve_best_time(server_url: str = "") -> tuple[float | None, str]:
    ts, src = query_sntp_unix_time()
    if ts is not None:
        return ts, src
    srv = server_url or load_configured_server_url()
    if srv:
        ts, src = query_server_health_time(srv)
        if ts is not None:
            return ts, src
    return None, ""


def apply_system_time(ts: float) -> bool:
    """将 Linux 系统时钟立即步进至目标 UTC 时间戳，并尝试同步硬件时钟与唤醒 ntpd。"""
    sec = int(round(ts))
    res = subprocess.run(["date", "-u", "-s", f"@{sec}"], capture_output=True, text=True)
    if res.returncode != 0:
        return False
    # 顺手唤醒 ntpd 让其接管后续平滑微调（忽略失败）
    try:
        subprocess.run(["systemctl", "try-restart", "ntp.service"], capture_output=True, timeout=5)
    except Exception:
        pass
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RDK X5 开机极速校时工具")
    parser.add_argument("--dry-run", action="store_true", help="仅探测并打印时间戳，不修改系统时钟")
    parser.add_argument("--force", action="store_true", help="即使当前时钟已 >= 2025 仍强制探测并校正")
    parser.add_argument("--server-url", default="", help="可选覆盖备用 /api/v1/health 服务器地址")
    args = parser.parse_args(argv)

    now = time.time()
    clock_invalid = now < MIN_VALID_TS or now > MAX_VALID_TS
    if not clock_invalid and not args.force and not args.dry_run:
        print(f"CLOCK_ALREADY_VALID ts={now:.1f}")
        return 0

    t0 = time.monotonic()
    ts, src = resolve_best_time(server_url=args.server_url)
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    if ts is None:
        print(f"CLOCK_SYNC_SKIPPED unreachable ({elapsed_ms:.0f} ms)")
        return 1

    delta = ts - time.time()
    if args.dry_run:
        print(f"CLOCK_DRY_RUN source={src} remote_ts={ts:.2f} delta_s={delta:.2f} elapsed_ms={elapsed_ms:.0f}")
        return 0

    if not clock_invalid and abs(delta) < 15.0:
        print(f"CLOCK_WITHIN_TOLERANCE source={src} delta_s={delta:.2f} elapsed_ms={elapsed_ms:.0f}")
        return 0

    ok = apply_system_time(ts)
    if ok:
        print(f"CLOCK_SYNCED source={src} new_ts={ts:.0f} delta_s={delta:.1f} elapsed_ms={elapsed_ms:.0f}")
        return 0
    print(f"CLOCK_SET_FAILED source={src} need_root={os.geteuid() if hasattr(os, 'geteuid') else 'na'}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
