"""Manage the local-screen panel through a systemd user service, including SSH.

No SSH credentials/network listener: run this module on the RDK as its desktop
user. Display credentials come only from that user's local desktop processes.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

UNIT = "mt-laser-device.service"
DESKTOP_PROCESSES = {
    "xfce4-session", "xfce4-panel", "xfwm4", "gnome-shell", "gnome-session-binary",
    "lxsession", "lxqt-session", "mate-session", "plasmashell", "weston", "sway",
}
DISPLAY_KEYS = ("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE")


def run(args, env, check=True):
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=45)
    if check and result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip() or "系统命令执行失败")
    return result


def user_environment():
    if not sys.platform.startswith("linux"):
        raise RuntimeError("SSH 启停命令需在 RDK Linux 上运行；本机预览请使用 run.py --preview")
    uid = os.getuid()
    if uid == 0:
        raise RuntimeError("请用 RDK 已登录桌面的同一用户 SSH 登录，不要 sudo 启动面板")
    runtime = Path(f"/run/user/{uid}")
    if not runtime.is_dir() or runtime.stat().st_uid != uid:
        raise RuntimeError("用户运行目录不存在，请先登录 RDK 本地桌面")
    bus = runtime / "bus"
    if not bus.exists() or not stat.S_ISSOCK(bus.stat().st_mode):
        raise RuntimeError("systemd 用户会话总线不可用，请检查本地桌面登录和 systemd --user")
    env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime),
               DBUS_SESSION_BUS_ADDRESS=f"unix:path={bus}", LC_ALL="C.UTF-8")
    for tool in ("systemctl", "systemd-run", "journalctl"):
        if not shutil.which(tool):
            raise RuntimeError(f"缺少系统工具 {tool}")
    run(["systemctl", "--user", "show-environment"], env)
    return env, runtime


def desktop_environments(proc=Path("/proc"), uid=None):
    uid = os.getuid() if uid is None else uid
    candidates = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            command = (entry / "cmdline").read_bytes().split(b"\0", 1)[0].decode()
            if Path(command).name not in DESKTOP_PROCESSES:
                continue
            values = dict(item.decode().split("=", 1) for item in
                          (entry / "environ").read_bytes().split(b"\0") if b"=" in item)
            candidates.append({key: values[key] for key in DISPLAY_KEYS if values.get(key)})
        except (OSError, ValueError, UnicodeError):
            continue
    return candidates


def normalize_x11_display(display: str) -> str:
    """将 X11 本地显示号归一化（如 :0.0 -> :0），避免 Xfce autostart 注入 :0.0 与桌面进程 :0 冲突。"""
    match = re.fullmatch(r":(\d+)(?:\.(\d+))?", str(display or "").strip())
    if not match:
        return ""
    disp_num, screen_num = match[1], match[2]
    if screen_num is None or screen_num == "0":
        return f":{disp_num}"
    return f":{disp_num}.{screen_num}"


def validate_display(values, runtime, home, socket_exists=None):
    """Accept Unix-local displays only; never use ssh -X localhost:10.0."""
    socket_exists = socket_exists or (lambda path: path.exists() and stat.S_ISSOCK(path.stat().st_mode))
    wayland = values.get("WAYLAND_DISPLAY", "")
    if wayland and re.fullmatch(r"wayland-[\w.-]+", wayland) and socket_exists(runtime / wayland):
        return {"WAYLAND_DISPLAY": wayland, "QT_QPA_PLATFORM": "wayland"}
    display = values.get("DISPLAY", "")
    match = re.fullmatch(r":(\d+)(?:\.(\d+))?", display)
    if not match or not socket_exists(Path("/tmp/.X11-unix") / ("X" + match[1])):
        return None
    norm_display = normalize_x11_display(display)
    authority = Path(values.get("XAUTHORITY", str(home / ".Xauthority")))
    if not authority.is_absolute() or not authority.is_file() or not os.access(authority, os.R_OK):
        return None
    try:
        auth_resolved = str(authority.resolve())
    except OSError:
        auth_resolved = str(authority)
    return {"DISPLAY": norm_display, "XAUTHORITY": auth_resolved, "QT_QPA_PLATFORM": "xcb"}


def select_display(candidates, runtime, home, display=None, xauthority=None, wayland=None,
                   validator=validate_display):
    if xauthority and not display:
        raise RuntimeError("--xauthority 必须与 --display 一起指定")
    if display and wayland:
        raise RuntimeError("--display 与 --wayland 不能同时指定")
    want_display = normalize_x11_display(display) if display else ""
    explicit = {"DISPLAY": want_display or (display or ""), "WAYLAND_DISPLAY": wayland or ""}
    if xauthority:
        explicit["XAUTHORITY"] = xauthority
    options = []
    for candidate in candidates:
        candidate = dict(candidate)
        if display:
            cand_disp = candidate.get("DISPLAY", "")
            cand_norm = normalize_x11_display(cand_disp) or cand_disp
            if cand_norm != (want_display or display):
                continue
            candidate.pop("WAYLAND_DISPLAY", None)
            if xauthority:
                candidate["XAUTHORITY"] = xauthority
        if wayland and candidate.get("WAYLAND_DISPLAY") != wayland:
            continue
        valid = validator(candidate, runtime, home)
        if valid and valid not in options:
            options.append(valid)
    if not options and (display or wayland):
        valid = validator(explicit, runtime, home)
        if valid:
            options.append(valid)
    if len(options) > 1:
        raise RuntimeError("检测到多个本地桌面，请指定 --display :0 或 --wayland wayland-0")
    if not options:
        raise RuntimeError("未找到可用的本地桌面。请先登录RDK触摸屏桌面，或指定 --display 和 --xauthority；不要使用 ssh -X 的显示地址")
    return options[0]


def service_state(env):
    result = run(["systemctl", "--user", "show", UNIT, "--property=ActiveState,SubState,MainPID,LoadState"], env, check=False)
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def build_start_command(root, python, display_env, runtime, options):
    # env -u also removes a stale display from the systemd user manager.
    command = ["systemd-run", "--user", "--unit=" + UNIT, "--collect",
               "--property=Type=exec", "--property=Restart=no",
               "--property=KillSignal=SIGTERM", "--property=KillMode=mixed",
               "--property=TimeoutStopSec=35s", "--property=SendSIGKILL=no",
               "--working-directory=" + str(root), "--", "/usr/bin/env",
               "-u", "DISPLAY", "-u", "XAUTHORITY", "-u", "WAYLAND_DISPLAY",
               "-u", "QT_QPA_PLATFORM",
               f"XDG_RUNTIME_DIR={runtime}", f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
               "PYTHONUNBUFFERED=1"]
    command += [f"{key}={value}" for key, value in display_env.items()]
    command += [str(python), str(root / "run.py")]
    if options.windowed:
        command.append("--windowed")
    if getattr(options, "show_cursor", False):
        command.append("--show-cursor")
    if getattr(options, "no_auto_home", False):
        command.append("--no-auto-home")
    if options.preview:
        command.append("--preview")
    if options.serial_number:
        command += ["--serial-number", options.serial_number]
    if options.port:
        command += ["--port", options.port]
    return command


def stop(env):
    state = service_state(env)
    if state.get("ActiveState") in (None, "inactive", "failed") and state.get("MainPID", "0") == "0":
        print("设备面板未运行（托管服务）")
        return
    print("正在关闭面板：请求停机、释放 USB，等待后台任务退出…", flush=True)
    result = run(["systemctl", "--user", "stop", UNIT], env, check=False)
    state = service_state(env)
    if result.returncode or state.get("MainPID", "0") != "0" or state.get("ActiveState") in ("active", "activating", "deactivating"):
        raise RuntimeError("面板未正常退出，未执行强制 kill；请用 logs 查看日志并检查设备状态")
    print("设备面板已关闭")


def main(argv=None):
    parser = argparse.ArgumentParser(description="SSH 管理 RDK 本地屏幕面板")
    parser.add_argument("action", choices=("start", "stop", "restart", "status", "logs"))
    parser.add_argument("--display", help="本地X11显示，例如 :0")
    parser.add_argument("--xauthority", help="桌面用户的X11认证文件绝对路径")
    parser.add_argument("--wayland", help="本地Wayland socket，例如 wayland-0")
    parser.add_argument("--serial-number")
    parser.add_argument("--port")
    parser.add_argument("--windowed", action="store_true")
    parser.add_argument("--show-cursor", action="store_true", help="调试时显示鼠标指针")
    parser.add_argument("--no-auto-home", action="store_true", help="禁用首次上电连接后的自动回零校准")
    parser.add_argument("--preview", action="store_true")
    parser.add_argument("--follow", action="store_true", help="logs时持续跟踪")
    args = parser.parse_args(argv)
    env, runtime = user_environment()
    if args.action == "status":
        state = service_state(env)
        print("状态: {ActiveState} / {SubState}，PID={MainPID}".format_map(
            {"ActiveState": "inactive", "SubState": "dead", "MainPID": "0", **state}))
        return 0 if state.get("ActiveState") == "active" else 3
    if args.action == "logs":
        command = ["journalctl", "--user", "-u", UNIT, "-n", "100", "--no-pager"]
        if args.follow:
            command.append("-f")
        return subprocess.call(command, env=env)
    if args.action in ("stop", "restart"):
        stop(env)
        if args.action == "stop":
            return 0
    state = service_state(env)
    if state.get("ActiveState") in ("active", "activating"):
        print("面板已经运行；如需更改参数，请使用 restart")
        return 0
    if state.get("MainPID", "0") != "0" or state.get("ActiveState") == "deactivating":
        raise RuntimeError("旧进程仍在退出，暂不能启动新面板")
    candidates = desktop_environments()
    # A local desktop launch is also valid; SSH DISPLAY is deliberately ignored.
    if not env.get("SSH_CONNECTION") and not env.get("SSH_TTY"):
        candidates.insert(0, {k: env[k] for k in DISPLAY_KEYS if env.get(k)})
    display = select_display(candidates, runtime, Path.home(), args.display, args.xauthority, args.wayland)
    root = Path(__file__).resolve().parents[1]
    python = root / ".venv/bin/python"
    if not python.is_file():
        python = Path(sys.executable)
    run(build_start_command(root, python, display, runtime, args), env)
    # Detect immediate Qt/dependency/instance-lock failures instead of printing false success.
    for _ in range(12):
        time.sleep(0.25)
        if service_state(env).get("ActiveState") not in ("active", "activating"):
            raise RuntimeError("面板启动后退出；运行 device.sh logs 查看Qt/依赖/单实例错误")
    print("已在 RDK 本地屏幕后台启动；退出 SSH 不会关闭面板")
    return 0
