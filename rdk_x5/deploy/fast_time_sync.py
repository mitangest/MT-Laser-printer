#!/usr/bin/env python3
"""RDK X5 开机极速校时工具（零外部依赖，解决无 RTC 电池导致系统时钟卡在 2000-01-01 拖慢 TLS 建连问题）。

工作原理（并发竞速，最快 20~60 ms 完成校时）：
  1. 并发同时向「免 DNS 直连国内 NTP IPv4（腾讯云 119.28.183.184 / 阿里云 203.107.6.88）+
     高速域名 NTP + 配置服务器 /api/v1/health（含 HTTP Date 响应头）」发起探测，取首个合法结果即刻返回；
  2. 免 DNS 直连 IPv4 彻底规避开机初期 DNS 解析器阻塞 20s 的坑，同时兼容比赛现场纯局域网无外网环境
     （从队长本机应急服务器的 /api/v1/health 或 HTTP Date 头直接校时）；
  3. 仅在系统时钟异常（< 2025 年）或偏差 > 15s 时步进修正系统时钟，并唤醒 ntpd 接管后续微调。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import json
import os
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

NTP_EPOCH_DELTA = 2208988800  # 1900-01-01 到 1970-01-01 秒数
MIN_VALID_TS = 1735689600.0   # 2025-01-01 00:00:00 UTC
MAX_VALID_TS = 2208988800.0   # 2040-01-01 00:00:00 UTC

# 优先免 DNS 直连国内权威公共 NTP IPv4（0ms DNS 开销），辅以高速域名兜底
DEFAULT_NTP_HOSTS = (
    "119.28.183.184",   # 腾讯云公共 NTP
    "203.107.6.88",     # 阿里云公共 NTP
    "ntp.tencent.com",
    "ntp.aliyun.com",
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


def _query_single_sntp(host: str, timeout_s: float = 1.5) -> tuple[float | None, str]:
    pkt = b"\x1b" + b"\x00" * 47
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
        pass
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    return None, ""


def query_sntp_unix_time(hosts: tuple[str, ...] = DEFAULT_NTP_HOSTS, timeout_s: float = 1.5) -> tuple[float | None, str]:
    """并发向多个直连 IPv4/域名 NTP 节点竞速请求，最快 ~25 ms 返回首个准确 UTC 时间戳。"""
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(hosts)))
    futs = [pool.submit(_query_single_sntp, h, timeout_s) for h in hosts]
    try:
        for fut in concurrent.futures.as_completed(futs, timeout=timeout_s + 0.8):
            try:
                ts, src = fut.result()
                if ts is not None:
                    return ts, src
            except Exception:
                continue
    except concurrent.futures.TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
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


def _parse_http_date_header(date_hdr: str | None) -> float | None:
    if not date_hdr:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(str(date_hdr))
        ts_hdr = dt.timestamp()
        if MIN_VALID_TS <= ts_hdr <= MAX_VALID_TS:
            return ts_hdr
    except Exception:
        pass
    return None


def query_server_health_time(server_url: str, timeout_s: float = 2.0) -> tuple[float | None, str]:
    """从目标服务器（云端或本机应急服）的 /api/v1/health JSON 或 HTTP Date 头读取时间戳（纯局域网无外网亦可用）。"""
    base = str(server_url or "").strip().rstrip("/")
    if not base:
        return None, ""
    url = f"{base}/api/v1/health"
    # 系统时钟停在 2000-01-01 时证书时间校验必然失败，此处仅读取公开无敏感时间戳以引导时钟，绝不发送任何凭据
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
            ts_hdr = _parse_http_date_header(resp.headers.get("Date"))
            if ts_hdr is not None:
                return ts_hdr, f"http_date:{base}"
    except urllib.error.HTTPError as exc:
        # 即使目标端口（如专用直连 :8443 仅反代 WS）返回 404/403，其 HTTP Date 响应头仍携带精准服务器时钟
        ts_hdr = _parse_http_date_header(exc.headers.get("Date") if exc.headers else None)
        if ts_hdr is not None:
            return ts_hdr, f"http_date:{base}"
    except Exception:
        pass
    return None, ""


def resolve_best_time(server_url: str = "", timeout_s: float = 2.2) -> tuple[float | None, str]:
    """全渠道并发竞速（免 DNS NTP IP + 域名 NTP + 目标服务器 HTTP/Health），取最快合法时钟。"""
    srv = server_url or load_configured_server_url()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(DEFAULT_NTP_HOSTS) + 1)
    futs = [pool.submit(_query_single_sntp, h, 1.5) for h in DEFAULT_NTP_HOSTS]
    if srv:
        futs.append(pool.submit(query_server_health_time, srv, 2.0))
    try:
        for fut in concurrent.futures.as_completed(futs, timeout=timeout_s):
            try:
                ts, src = fut.result()
                if ts is not None:
                    return ts, src
            except Exception:
                continue
    except concurrent.futures.TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return None, ""


def apply_system_time(ts: float) -> bool:
    """将 Linux 系统时钟立即步进至目标 UTC 时间戳，并唤醒 ntpd 接管后续微调。"""
    sec = int(round(ts))
    res = subprocess.run(["date", "-u", "-s", f"@{sec}"], capture_output=True, text=True)
    if res.returncode != 0:
        return False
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
