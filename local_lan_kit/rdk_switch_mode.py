"""RDK X5「公网云端 ↔ 赛场本地热点」一键双模切换工具。

特性：
  - 首次切换至本地局域网模式前，自动将 RDK 原本的 `~/.config/mt-laser-device/cloud_relay.json`
    原样备份至 `~/.config/mt-laser-device/cloud_relay.cloud_backup.json`（永不覆盖原始公网备份）；
  - `lan` 模式：自动读取队长电脑隔离目录（D:\\MT-Laser-Local-Runtime\\config\\local_secrets.json）
    中的桥接令牌与 MQTT 凭据，通过 SSH 一键切换 RDK 指向 `http://<热点IP>:8085` 与 `mqtt://<热点IP>:1883`
    （可选同时用 nmcli 让 RDK 连入笔记本热点），并安全重启 `mt-laser-device.service`；
  - `cloud` 模式：一键从备份文件 100% 还原公网配置并重启服务；
  - 也支持在 RDK 本机离线直接运行（加 `--local` 参数）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_RUNTIME_DIR = Path(r"D:\MT-Laser-Local-Runtime")
RDK_CFG_REL = ".config/mt-laser-device/cloud_relay.json"
RDK_BAK_REL = ".config/mt-laser-device/cloud_relay.cloud_backup.json"


def _discover_rdk_candidates() -> list[str]:
    """从 Windows ARP 缓存中自动探测有线直连（10.42.0.*）与无线热点（192.168.137.*）及常规局域网设备 IP。"""
    ips: list[str] = []
    # 优先保留历史有线/局域网固定 IP，确保有线以太网直连时最快命中
    if "10.42.0.101" not in ips:
        ips.append("10.42.0.101")
    if os.name == "nt":
        try:
            raw = subprocess.check_output(["arp", "-a"], timeout=4, stderr=subprocess.DEVNULL)
            out = raw.decode("gbk", errors="ignore")
            for pattern in (r"(10\.42\.0\.\d{1,3})", r"(192\.168\.137\.\d{1,3})"):
                for m in re.finditer(pattern, out):
                    ip = m.group(1)
                    if ip.endswith((".1", ".255")) or ip in ips:
                        continue
                    ips.append(ip)
        except Exception:
            pass
    return ips


def _build_lan_cfg(
    orig: dict[str, Any],
    *,
    hub_host: str,
    web_port: int,
    mqtt_port: int,
    bridge_token: str,
    mqtt_user: str,
    mqtt_pass: str,
) -> dict[str, Any]:
    out = json.loads(json.dumps(orig)) if isinstance(orig, dict) else {}
    out["enabled"] = True
    out["server_url"] = f"http://{hub_host}:{web_port}"
    out["bridge_token"] = bridge_token
    out.setdefault("status_interval_s", 0.5)
    out.setdefault("live_fps", 8.0)
    out.setdefault("hd_fps", 2.0)
    out.setdefault("jpeg_quality", 68)
    mq = out.setdefault("mqtt", {})
    mq["enabled"] = True
    mq["url"] = f"mqtt://{hub_host}:{mqtt_port}"
    mq["username"] = mqtt_user
    mq["password"] = mqtt_pass
    mq["device_id"] = str(mq.get("device_id") or "mt-laser-ubuntu")
    # 局域网毫秒直连，10s 保活 + 0.5s 上报既稳又极速
    mq["keepalive_s"] = 10
    mq["property_interval_s"] = 0.5
    return out


def _apply_locally(args: argparse.Namespace) -> int:
    home = Path.home()
    cfg_path = home / RDK_CFG_REL
    bak_path = home / RDK_BAK_REL

    if args.mode == "cloud":
        if not bak_path.is_file():
            print(f"[ERROR] 未找到原始公网备份：{bak_path}")
            return 1
        raw = bak_path.read_text(encoding="utf-8")
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(raw, encoding="utf-8")
        os.replace(tmp, cfg_path)
        if os.name != "nt":
            os.chmod(cfg_path, 0o600)
        print(f"[OK] 已还原原始公网配置：{cfg_path}")
    else:
        orig = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
        if cfg_path.is_file() and not bak_path.is_file():
            bak_path.write_text(cfg_path.read_text(encoding="utf-8"), encoding="utf-8")
            if os.name != "nt":
                os.chmod(bak_path, 0o600)
            print(f"[OK] 已首次备份公网原配置至：{bak_path}")
        new_cfg = _build_lan_cfg(
            orig,
            hub_host=args.hub_host,
            web_port=args.web_port,
            mqtt_port=args.mqtt_port,
            bridge_token=args.bridge_token,
            mqtt_user=args.mqtt_user,
            mqtt_pass=args.mqtt_pass,
        )
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(new_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, cfg_path)
        if os.name != "nt":
            os.chmod(cfg_path, 0o600)
        print(f"[OK] 已切换为赛场本地热点模式 -> http://{args.hub_host}:{args.web_port} & mqtt://{args.hub_host}:{args.mqtt_port}")

    if not args.no_restart and os.name != "nt":
        env = dict(os.environ)
        uid = os.getuid()
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
        rc = subprocess.call(["systemctl", "--user", "restart", "mt-laser-device.service"], env=env)
        if rc != 0:
            subprocess.call(["/home/sunrise/rdkx5/.venv/bin/python", "/home/sunrise/rdkx5/device.py", "start"], env=env)
        print("[OK] 已重新加载 mt-laser-device.service")
    return 0


def _apply_via_ssh(args: argparse.Namespace) -> int:
    try:
        import paramiko
    except ImportError:
        print("[ERROR] 缺少 paramiko 库，请先 pip install paramiko 或拷贝脚本到 RDK 加 --local 运行。")
        return 1

    runtime_dir = Path(args.runtime_dir)
    sec_path = runtime_dir / "config" / "local_secrets.json"
    state_path = runtime_dir / "runtime_state.json"

    hub_host = args.hub_host
    bridge_token = args.bridge_token
    mqtt_user = args.mqtt_user
    mqtt_pass = args.mqtt_pass
    wifi_ssid = args.wifi_ssid
    wifi_pass = args.wifi_pass

    if args.mode == "lan":
        if sec_path.is_file():
            sec = json.loads(sec_path.read_text(encoding="utf-8"))
            bridge_token = bridge_token or str(sec.get("bridge_token") or "")
            mqtt_user = mqtt_user or str(sec.get("mqtt_device_user") or "mt-laser-ubuntu")
            mqtt_pass = mqtt_pass or str(sec.get("mqtt_device_pass") or "")
            wifi_ssid = wifi_ssid or str(sec.get("hotspot_ssid") or "")
            wifi_pass = wifi_pass or str(sec.get("hotspot_pass") or "")
        if not hub_host and state_path.is_file():
            st = json.loads(state_path.read_text(encoding="utf-8"))
            hub_host = str(st.get("primary_ip") or "")
        hub_host = hub_host or "192.168.137.1"
        if not bridge_token or not mqtt_pass:
            print(f"[ERROR] 未找到本地凭据文件：{sec_path}，请先运行「1_启动本地应急局域网.bat」。")
            return 1

    rdk_user = args.rdk_user or os.environ.get("MT_RDK_USER", "")
    rdk_pass = args.rdk_pass or os.environ.get("MT_RDK_PASS", "")
    if sec_path.is_file():
        sec_all = json.loads(sec_path.read_text(encoding="utf-8"))
        rdk_user = rdk_user or str(sec_all.get("rdk_ssh_user") or "")
        rdk_pass = rdk_pass or str(sec_all.get("rdk_ssh_pass") or "")
    if not rdk_user:
        rdk_user = input("请输入 RDK SSH 用户名: ").strip()
    if not rdk_pass:
        import getpass
        rdk_pass = getpass.getpass("请输入 RDK SSH 密码: ")

    targets = [args.rdk_ip] if args.rdk_ip else _discover_rdk_candidates()
    client = None
    connected_ip = ""
    for ip in targets:
        try:
            c = paramiko.SSHClient()
            c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            c.connect(ip, port=args.rdk_port, username=rdk_user, password=rdk_pass, timeout=5)
            client = c
            connected_ip = ip
            break
        except Exception as exc:
            print(f"[INFO] 尝试连接 RDK ({ip}) 未通：{exc}")

    if client is None:
        print("[ERROR] 未能通过 SSH 连上 RDK X5。请确认：")
        print("  1. RDK X5 已开机并连入了笔记本热点（或同一局域网）；")
        print("  2. 可指定准确 IP：python local_lan_kit/rdk_switch_mode.py lan --rdk-ip <RDK实际IP>")
        return 1

    print(f"[SSH OK] 已连接 RDK X5 ({connected_ip})")
    try:
        # 有线/无线双网自适应路由：若未显式指定 --hub-host 且未要求强制切入热点 Wi-Fi，
        # 自动采用当前 SSH 套接字的本端源 IP（保证 RDK 经有线网直连时直接回连本机有线口 IP，
        # 而无线手机终端继续通过本机无线热点访问同一 0.0.0.0:8085 服务，实现双网无缝融合！）
        if args.mode == "lan" and not args.hub_host and not args.join_hotspot:
            try:
                sock_local_ip = client.get_transport().sock.getsockname()[0]
                if sock_local_ip and not sock_local_ip.startswith(("127.", "0.")):
                    hub_host = sock_local_ip
                    print(f"[NET] 自动匹配与 RDK 同网段的本机直连 IP：{hub_host}（支持有线直连 + 无线终端双网并行）")
            except Exception:
                pass

        # 同步脚本本身到 RDK，便于今后无 SSH 时也能在 RDK 本地一键切换
        sftp = client.open_sftp()
        remote_script = "/home/sunrise/rdkx5/deploy/rdk_switch_mode.py"
        sftp.put(str(Path(__file__).resolve()), remote_script)
        sftp.close()

        # 如显式要求顺便为 RDK 配置热点 Wi-Fi（如先经原局域网连上 RDK，再让它切去连笔记本热点）
        if args.mode == "lan" and args.join_hotspot and wifi_ssid and wifi_pass:
            cmd_wifi = (
                f"nmcli dev wifi connect '{wifi_ssid}' password '{wifi_pass}' "
                f"|| nmcli con up '{wifi_ssid}' || true"
            )
            print(f"[WIFI] 通知 RDK 接入笔记本热点：{wifi_ssid} ...")
            client.exec_command(cmd_wifi)

        if args.mode == "lan":
            payload_cmd = (
                f"/home/sunrise/rdkx5/.venv/bin/python {remote_script} --local lan "
                f"--hub-host '{hub_host}' --web-port {args.web_port} --mqtt-port {args.mqtt_port} "
                f"--bridge-token '{bridge_token}' --mqtt-user '{mqtt_user}' --mqtt-pass '{mqtt_pass}'"
            )
        else:
            payload_cmd = f"/home/sunrise/rdkx5/.venv/bin/python {remote_script} --local cloud"

        _, out, err = client.exec_command(payload_cmd, timeout=25)
        rc = out.channel.recv_exit_status()
        o_txt = out.read().decode("utf-8", errors="replace").strip()
        e_txt = err.read().decode("utf-8", errors="replace").strip()
        if o_txt:
            print(o_txt)
        if e_txt:
            print(e_txt)
        return rc
    finally:
        client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RDK X5 公网云端 ↔ 赛场本地热点一键双模切换工具")
    parser.add_argument("mode", choices=("lan", "cloud"), help="lan=切换连接笔记本本地热点全栈；cloud=恢复连接公网云端")
    parser.add_argument("--local", action="store_true", help="在 RDK 本机直接运行（不走 SSH）")
    parser.add_argument("--runtime-dir", default=str(DEFAULT_RUNTIME_DIR), help="笔记本隔离运行目录")
    parser.add_argument("--hub-host", default="", help="本地全栈服务器 IP（默认自动读取 192.168.137.1）")
    parser.add_argument("--web-port", type=int, default=8085)
    parser.add_argument("--mqtt-port", type=int, default=1883)
    parser.add_argument("--bridge-token", default="")
    parser.add_argument("--mqtt-user", default="")
    parser.add_argument("--mqtt-pass", default="")
    parser.add_argument("--rdk-ip", default="", help="指定 RDK IP（留空则自动探测 192.168.137.* 与历史局域网 IP）")
    parser.add_argument("--rdk-port", type=int, default=22)
    parser.add_argument("--rdk-user", default="", help="RDK SSH 用户名（留空自动读隔离配置或交互输入）")
    parser.add_argument("--rdk-pass", default="", help="RDK SSH 密码（留空自动读隔离配置或交互输入）")
    parser.add_argument("--join-hotspot", action="store_true", help="同时下发 nmcli 让 RDK 连入笔记本热点")
    parser.add_argument("--wifi-ssid", default="")
    parser.add_argument("--wifi-pass", default="")
    parser.add_argument("--no-restart", action="store_true", help="仅修改配置不重启服务")
    args = parser.parse_args(argv)
    if args.local:
        return _apply_locally(args)
    return _apply_via_ssh(args)


if __name__ == "__main__":
    raise SystemExit(main())
