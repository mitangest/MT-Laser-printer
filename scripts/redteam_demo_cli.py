#!/usr/bin/env python3
"""工业互联网平台「上线前合规安全渗透测试」命令行验证工具（仅限自有授权靶机）。

用途：由安全测试工程师面向团队自有工业云平台或本地局域网服务器发送可控、无害的真实探测请求，
      逐项验证 401 非法设备拦截 / 403 RBAC 越权拦截 / 429 弱口令爆破与高频扫描限流。

安全约束（硬编码白名单）：
  - 仅允许指向 127.0.0.1 / localhost / 10.42.0.* / 192.168.* / mitangest.work，
    严禁用于任何第三方未授权地址。
  - 弱口令爆破仅使用专用演练账号 attacker_probe，绝不影响管理员正常登录会话。
  - 越权校验账号与口令优先从环境变量 IIOT_TEST_USER / IIOT_TEST_PASS 读取，不在脚本中硬编码明文弱口令。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


ALLOWED_HOSTS = ("127.0.0.1", "localhost", "mitangest.work")
ALLOWED_PREFIXES = ("10.42.0.", "192.168.")


def assert_authorized_target(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if host in ALLOWED_HOSTS or any(host.startswith(p) for p in ALLOWED_PREFIXES):
        return url
    raise SystemExit(f"[安全拒绝] 仅允许测试团队自有授权地址，已拦截未授权目标：{host}")


def http_req(
    method: str,
    url: str,
    *,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 6.0,
) -> tuple[int, str]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    hdrs = {"User-Agent": "IIoT-RedTeam-Drill/1.0"}
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")[:200]
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", errors="replace")[:200]
        return int(e.code), txt
    except Exception as e:
        return 0, str(e)


def run_illegal_device(base: str) -> None:
    print("\n=== [红队攻击 1] 伪造工业网关 Token 尝试非法接入工控桥接通道 ===")
    code, txt = http_req("GET", f"{base}/api/v1/bridge/ws?token=FAKE_ROGUE_TOKEN_999&device_id=rogue-rdk")
    print(f"  -> 目标: /api/v1/bridge/ws | 响应状态: HTTP {code} | 返回: {txt}")
    code2, txt2 = http_req("GET", f"{base}/.env")
    print(f"  -> 目标: /.env 敏感配置探测 | 响应状态: HTTP {code2} | 返回: {txt2}")


def run_bruteforce(base: str, account: str = "attacker_probe") -> None:
    print(f"\n=== [红队攻击 2] 弱口令字典连续撞库（演练专用账号 {account}，不锁管理员） ===")
    weak_pwds = ["123456", "admin123", "password", "888888", "qwerty", "root123"]
    for idx, pwd in enumerate(weak_pwds, 1):
        code, txt = http_req("POST", f"{base}/api/v1/auth/login", body={"username": account, "password": pwd})
        mark = "🔒 已触发 429 防爆破封禁！" if code == 429 else "拒绝 (401)"
        print(f"  -> 第 {idx} 次尝试 pwd={pwd:<9s} | HTTP {code} | {mark} | {txt}")
        time.sleep(0.25)
        if code == 429:
            break


def run_flood_scan(base: str, count: int = 15) -> None:
    print(f"\n=== [红队攻击 3] 异常高频扫描探测（连发 {count} 次触发 429 流量限流） ===")
    for idx in range(1, count + 1):
        code, txt = http_req("GET", f"{base}/api/v1/security/probe")
        if code == 429:
            print(f"  -> 第 {idx:02d} 次扫描 | HTTP {code} | 🛡️ 命中异常高频限流封禁！{txt}")
            break
        print(f"  -> 第 {idx:02d} 次扫描 | HTTP {code} | 拒绝访问")
        time.sleep(0.08)


def run_rbac_escalation(base: str, username: str, password: str) -> None:
    print(f"\n=== [安全验收 4] 普通工艺员账号 ({username or '未配置'}) 垂直越权访问控制与审批接口 ===")
    if not username or not password:
        print("  -> 跳过：请通过环境变量 IIOT_TEST_USER / IIOT_TEST_PASS 或 --user/--password 传入测试工艺员凭据")
        return
    code, txt = http_req("POST", f"{base}/api/v1/auth/login", body={"username": username, "password": password})
    if code != 200:
        print(f"  -> 普通账号登录失败 (HTTP {code})：{txt}")
        return
    tok = json.loads(txt).get("token", "")
    hdr = {"Authorization": f"Bearer {tok}"}
    c1, t1 = http_req("POST", f"{base}/api/v1/control/jog", body={"action": "laser", "permille": 500}, headers=hdr)
    print(f"  -> 越权请求激光控制 /api/v1/control/jog | HTTP {c1} | {t1}")
    c2, t2 = http_req("POST", f"{base}/api/v1/orders/ord-demo/approve", body={}, headers=hdr)
    print(f"  -> 越权审批生产工单 /api/v1/orders/.../approve | HTTP {c2} | {t2}")


def main() -> int:
    parser = argparse.ArgumentParser(description="工业互联网安全合规渗透验收工具（仅限自有授权地址）")
    parser.add_argument("--target", default="http://127.0.0.1:8085", help="自有目标地址（默认 http://127.0.0.1:8085）")
    parser.add_argument(
        "--mode",
        choices=["all", "illegal", "bruteforce", "flood", "rbac"],
        default="all",
        help="渗透验收项目",
    )
    parser.add_argument("--user", default=os.environ.get("IIOT_TEST_USER", ""), help="越权验收用的普通工艺员账号（默认读 IIOT_TEST_USER）")
    parser.add_argument("--password", default=os.environ.get("IIOT_TEST_PASS", ""), help="普通工艺员密码（默认读 IIOT_TEST_PASS）")
    args = parser.parse_args()

    base = assert_authorized_target(args.target)
    print(f"[授权靶机校验通过] 目标服务：{base}")
    if args.mode in ("all", "illegal"):
        run_illegal_device(base)
    if args.mode in ("all", "bruteforce"):
        run_bruteforce(base)
    if args.mode in ("all", "flood"):
        run_flood_scan(base)
    if args.mode in ("all", "rbac"):
        run_rbac_escalation(base, args.user, args.password)
    print("\n[安全渗透验收完成] 请在平台「🛡️ 安全态势」与审计日志核验全部拦截记录！")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
