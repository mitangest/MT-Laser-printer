"""零外部依赖的原生 Tkinter 桌面控制终端（通过本地 WebSocket 共享 BLE 网关连接）。"""

from __future__ import annotations

import base64
import json
import os
import queue
import socket
import struct
import threading
import time
from typing import Callable, Optional
from urllib.parse import urlsplit


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket 连接已关闭")
        buf.extend(chunk)
    return bytes(buf)


def _encode_client_ws_frame(opcode: int, payload: bytes) -> bytes:
    mask = os.urandom(4)
    masked = bytes(payload[i] ^ mask[i & 3] for i in range(len(payload)))
    hdr = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126)
        hdr.extend(struct.pack("!H", n))
    else:
        hdr.append(0x80 | 127)
        hdr.extend(struct.pack("!Q", n))
    return bytes(hdr) + mask + masked


class LocalWsClient:
    """线程安全的纯标准库 RFC 6455 WebSocket 客户端（支持自动断线重连）。"""

    def __init__(
        self,
        http_url: str,
        on_message: Callable[[dict], None],
        on_conn_change: Optional[Callable[[bool], None]] = None,
    ) -> None:
        parsed = urlsplit(http_url)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.on_message = on_message
        self.on_conn_change = on_conn_change

        self._stop_evt = threading.Event()
        self._send_lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._connected = False
        self._thread: Optional[threading.Thread] = None

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="tk_ble_ws", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        with self._send_lock:
            if self._sock is not None:
                try:
                    self._sock.sendall(_encode_client_ws_frame(0x8, b""))
                except Exception:
                    pass
                try:
                    self._sock.close()
                except Exception:
                    pass
                self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def send_op(self, payload: dict) -> bool:
        raw = _encode_client_ws_frame(
            0x1, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        with self._send_lock:
            if self._sock is None or not self._connected:
                return False
            try:
                self._sock.sendall(raw)
                return True
            except OSError:
                return False

    def _set_connected(self, val: bool) -> None:
        if self._connected != val:
            self._connected = val
            if self.on_conn_change:
                self.on_conn_change(val)

    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            sock: Optional[socket.socket] = None
            try:
                sock = socket.create_connection((self.host, self.port), timeout=3.0)
                sock.settimeout(None)
                key = base64.b64encode(os.urandom(16)).decode("ascii")
                req = (
                    f"GET /ws HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
                    f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req)

                hdr = bytearray()
                while not hdr.endswith(b"\r\n\r\n"):
                    b = sock.recv(1)
                    if not b:
                        raise ConnectionError("握手断开")
                    hdr.extend(b)
                    if len(hdr) > 8192:
                        raise ConnectionError("响应头过长")
                if b"101 " not in bytes(hdr.split(b"\r\n", 1)[0]):
                    raise ConnectionError("WebSocket 升级失败")

                with self._send_lock:
                    self._sock = sock
                self._set_connected(True)

                while not self._stop_evt.is_set():
                    h2 = _recv_exact(sock, 2)
                    opcode = h2[0] & 0x0F
                    masked = bool(h2[1] & 0x80)
                    plen = h2[1] & 0x7F
                    if plen == 126:
                        (plen,) = struct.unpack("!H", _recv_exact(sock, 2))
                    elif plen == 127:
                        (plen,) = struct.unpack("!Q", _recv_exact(sock, 8))
                    mask = _recv_exact(sock, 4) if masked else b""
                    data = _recv_exact(sock, plen) if plen > 0 else b""
                    if masked and data:
                        data = bytes(data[i] ^ mask[i & 3] for i in range(len(data)))
                    if opcode == 0x8:
                        break
                    if opcode == 0x9:
                        with self._send_lock:
                            if self._sock:
                                self._sock.sendall(_encode_client_ws_frame(0xA, data))
                        continue
                    if opcode == 0x1:
                        try:
                            msg = json.loads(data.decode("utf-8"))
                            if isinstance(msg, dict):
                                self.on_message(msg)
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                with self._send_lock:
                    if self._sock is not None:
                        try:
                            self._sock.close()
                        except Exception:
                            pass
                        self._sock = None
                self._set_connected(False)
                if not self._stop_evt.is_set():
                    self._stop_evt.wait(1.5)


def run_tk_console(
    http_url: str, width: int = 1120, height: int = 720, fullscreen: bool = False
) -> int:
    """启动原生 Tkinter 工业风桌面控制与 BLE 交互终端窗口。"""
    try:
        import tkinter as tk
        from tkinter import scrolledtext
    except ImportError as exc:
        raise RuntimeError(
            "系统未安装 python3-tk，请执行 sudo apt install -y python3-tk 或安装 chromium"
        ) from exc

    BG, PANEL, BTN, FG = "#0d1117", "#161b22", "#21262d", "#e6edf3"
    CYAN = "#39c5cf"

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        disp = os.environ.get("DISPLAY", "<未设置>")
        xauth = os.environ.get("XAUTHORITY", "<未设置>")
        raise RuntimeError(
            f"无法连接桌面显示服务 (DISPLAY={disp}, XAUTHORITY={xauth}): {exc}\n"
            f"提示：无屏环境可直接运行 `python3 run.py` 并在浏览器访问 http://<RDK_X5_IP>:8080。"
        ) from exc

    root.title("MT-Laser-printer RDK X5 BLE 桌面终端控制台")
    root.geometry(f"{width}x{height}")
    root.configure(bg=BG)
    if fullscreen:
        root.attributes("-fullscreen", True)

    msg_q: "queue.Queue[tuple[str, object]]" = queue.Queue()
    state = {"en": 0, "org": 0, "xh": 0, "yh": 0, "xy_after": None, "z_after": None, "xy_cmd": None, "z_dir": None}
    cmd_history: list[str] = []
    hist_idx = [-1]

    ws_cli = LocalWsClient(
        http_url=http_url,
        on_message=lambda m: msg_q.put(("msg", m)),
        on_conn_change=lambda c: msg_q.put(("conn", c)),
    )

    def send_op(obj: dict) -> None:
        if not ws_cli.send_op(obj):
            append_log("ERR", "本地 WebSocket 未连接")

    top = tk.Frame(root, bg=PANEL, padx=10, pady=8)
    top.pack(fill="x")
    tk.Label(top, text="MT-Laser-printer · RDK X5 BLE", bg=PANEL, fg=CYAN, font=("Consolas", 12, "bold")).pack(side="left", padx=(0, 12))

    def do_estop(_ev=None) -> None:
        stop_all_hold(False)
        send_op({"op": "ESTOP"})

    tk.Button(
        top, text="急停 ESTOP", bg="#c91d22", fg="#ffffff", activebackground="#ff4d4f",
        font=("Sans", 10, "bold"), padx=14, pady=5, command=do_estop, relief="flat"
    ).pack(side="left", padx=4)
    tk.Button(
        top, text="停止 STOP", bg="#4a3812", fg="#ffd57a", font=("Sans", 10, "bold"),
        padx=10, pady=5, command=lambda: (stop_all_hold(False), send_op({"op": "STOP"})), relief="flat"
    ).pack(side="left", padx=4)
    btn_en = tk.Button(
        top, text="电机: 松轴", bg="#2d2214", fg="#f2cc60", font=("Sans", 10, "bold"),
        padx=10, pady=5, command=lambda: send_op({"op": "EN", "mode": "0" if state["en"] else "1"}), relief="flat"
    )
    btn_en.pack(side="left", padx=4)

    lbl_ws = tk.Label(top, text="WS 断开", bg="#321215", fg="#ffa198", font=("Consolas", 10), padx=8, pady=3)
    lbl_ws.pack(side="right", padx=4)
    lbl_ble = tk.Label(top, text="BLE: 扫描中", bg="#291f0c", fg="#f2cc60", font=("Consolas", 10), padx=8, pady=3)
    lbl_ble.pack(side="right", padx=4)
    lbl_org = tk.Label(top, text="ORG:0", bg="#291f0c", fg="#f2cc60", font=("Consolas", 10), padx=8, pady=3)
    lbl_org.pack(side="right", padx=4)

    body = tk.Frame(root, bg=BG, padx=10, pady=10)
    body.pack(fill="both", expand=True)
    left = tk.Frame(body, bg=BG, width=420)
    left.pack(side="left", fill="y", padx=(0, 10))
    right = tk.Frame(body, bg=PANEL, padx=8, pady=8)
    right.pack(side="right", fill="both", expand=True)

    tel_card = tk.LabelFrame(left, text="实时状态 ($TEL)", bg=PANEL, fg=FG, padx=8, pady=6)
    tel_card.pack(fill="x", pady=(0, 8))
    lbl_pos = tk.Label(tel_card, text="X: 0.0 mm   Y: 0.0 mm   ZT: 0.0 圈 (IDLE)", bg=PANEL, fg=CYAN, font=("Consolas", 12, "bold"), anchor="w")
    lbl_pos.pack(fill="x")
    lbl_spd = tk.Label(tel_card, text="SPD: 0.0 mm/s   RPM: 0   STATE: IDLE", bg=PANEL, fg=FG, font=("Consolas", 10), anchor="w")
    lbl_spd.pack(fill="x", pady=(2, 0))

    jog_card = tk.LabelFrame(left, text="手动点动（松手 / 失焦立即停机）", bg=PANEL, fg=FG, padx=8, pady=8)
    jog_card.pack(fill="x", pady=(0, 8))
    xy_rpm = tk.IntVar(value=90)
    z_rpm = tk.IntVar(value=120)

    def start_xy_hold(direction: str) -> None:
        stop_xy_hold(False)
        state["xy_cmd"] = {"op": "HOLD", "dir": direction, "rpm": xy_rpm.get()}
        send_op(state["xy_cmd"])
        def tick() -> None:
            if state["xy_cmd"] is not None:
                state["xy_cmd"]["rpm"] = xy_rpm.get()
                send_op(state["xy_cmd"])
                state["xy_after"] = root.after(130, tick)
        state["xy_after"] = root.after(130, tick)

    def stop_xy_hold(send_stop: bool = True) -> None:
        if state["xy_after"] is not None:
            root.after_cancel(state["xy_after"])
            state["xy_after"] = None
        was = state["xy_cmd"] is not None
        state["xy_cmd"] = None
        if send_stop and was:
            send_op({"op": "HOLD", "dir": "STOP"})

    def start_z_hold(direction: str) -> None:
        stop_z_hold(False)
        state["z_dir"] = direction
        send_op({"op": "Z_HOLD", "dir": direction, "rpm": z_rpm.get()})
        def tick() -> None:
            if state["z_dir"] is not None:
                send_op({"op": "Z_HOLD", "dir": state["z_dir"], "rpm": z_rpm.get()})
                state["z_after"] = root.after(130, tick)
        state["z_after"] = root.after(130, tick)

    def stop_z_hold(send_stop: bool = True) -> None:
        if state["z_after"] is not None:
            root.after_cancel(state["z_after"])
            state["z_after"] = None
        was = state["z_dir"] is not None
        state["z_dir"] = None
        if send_stop and was:
            send_op({"op": "Z_HOLD", "dir": "STOP"})

    def stop_all_hold(send_stop: bool = True) -> None:
        stop_xy_hold(send_stop)
        stop_z_hold(send_stop)

    pad_row = tk.Frame(jog_card, bg=PANEL)
    pad_row.pack(fill="x")
    dpad = tk.Frame(pad_row, bg=PANEL)
    dpad.pack(side="left", padx=(0, 14))
    for idx, (label, d) in enumerate([("↖", "UL"), ("↑", "U"), ("↗", "UR"), ("←", "L"), ("停", None), ("→", "R"), ("↙", "DL"), ("↓", "D"), ("↘", "DR")]):
        r, c = divmod(idx, 3)
        b = tk.Button(dpad, text=label, width=4, height=2, bg=BTN, fg=FG, relief="flat", font=("Sans", 11, "bold"))
        b.grid(row=r, column=c, padx=2, pady=2)
        if d is None:
            b.configure(bg="#4a3812", fg="#ffd57a", command=lambda: (stop_xy_hold(False), send_op({"op": "HOLD", "dir": "STOP"})))
        else:
            b.bind("<ButtonPress-1>", lambda _e, dd=d: start_xy_hold(dd))
            b.bind("<ButtonRelease-1>", lambda _e: stop_xy_hold(True))

    zcol = tk.Frame(pad_row, bg=PANEL)
    zcol.pack(side="left", fill="both", expand=True)
    bz_up = tk.Button(zcol, text="▲ Z 上升 (按住)", bg="#1f4f9c", fg="#fff", relief="flat", pady=6)
    bz_up.pack(fill="x", pady=2)
    bz_up.bind("<ButtonPress-1>", lambda _e: start_z_hold("U"))
    bz_up.bind("<ButtonRelease-1>", lambda _e: stop_z_hold(True))
    bz_dn = tk.Button(zcol, text="▼ Z 下降 (按住)", bg="#1f4f9c", fg="#fff", relief="flat", pady=6)
    bz_dn.pack(fill="x", pady=2)
    bz_dn.bind("<ButtonPress-1>", lambda _e: start_z_hold("D"))
    bz_dn.bind("<ButtonRelease-1>", lambda _e: stop_z_hold(True))
    tk.Button(zcol, text="Z 轴清零 (Z_ZERO)", bg=BTN, fg=FG, relief="flat", pady=5, command=lambda: send_op({"op": "Z_ZERO"})).pack(fill="x", pady=2)

    srow = tk.Frame(jog_card, bg=PANEL)
    srow.pack(fill="x", pady=(6, 0))
    tk.Label(srow, text="XY RPM", bg=PANEL, fg=FG, font=("Consolas", 9)).pack(side="left")
    tk.Scale(srow, from_=8, to=220, orient="horizontal", variable=xy_rpm, bg=PANEL, fg=FG, highlightthickness=0, length=120).pack(side="left", padx=4)
    tk.Label(srow, text="Z RPM", bg=PANEL, fg=FG, font=("Consolas", 9)).pack(side="left")
    tk.Scale(srow, from_=8, to=300, orient="horizontal", variable=z_rpm, bg=PANEL, fg=FG, highlightthickness=0, length=110).pack(side="left", padx=4)

    org_card = tk.LabelFrame(left, text="软件原点标定与定点移动 (v2.1.0)", bg=PANEL, fg=FG, padx=8, pady=8)
    org_card.pack(fill="x", pady=(0, 8))
    r1 = tk.Frame(org_card, bg=PANEL)
    r1.pack(fill="x", pady=2)
    tk.Button(r1, text="设为 XY 原点", bg="#1f4f9c", fg="#fff", relief="flat", padx=8, pady=4, command=lambda: send_op({"op": "XY_ZERO"})).pack(side="left", padx=2)
    tk.Button(r1, text="设 X", bg=BTN, fg=FG, relief="flat", padx=6, pady=4, command=lambda: send_op({"op": "SET_ZERO", "mode": "X"})).pack(side="left", padx=2)
    tk.Button(r1, text="设 Y", bg=BTN, fg=FG, relief="flat", padx=6, pady=4, command=lambda: send_op({"op": "SET_ZERO", "mode": "Y"})).pack(side="left", padx=2)
    tk.Button(r1, text="全清零", bg=BTN, fg=FG, relief="flat", padx=6, pady=4, command=lambda: send_op({"op": "SET_ZERO", "mode": "ALL"})).pack(side="left", padx=2)
    tk.Button(r1, text="清除解锁", bg="#4a3812", fg="#ffd57a", relief="flat", padx=6, pady=4, command=lambda: send_op({"op": "SET_ZERO", "mode": "CLEAR"})).pack(side="left", padx=2)

    r2 = tk.Frame(org_card, bg=PANEL)
    r2.pack(fill="x", pady=(6, 2))
    tk.Label(r2, text="X:", bg=PANEL, fg=FG).pack(side="left")
    in_x = tk.Entry(r2, width=7, bg=BG, fg=FG, insertbackground=FG, font=("Consolas", 10))
    in_x.insert(0, "140.0")
    in_x.pack(side="left", padx=3)
    tk.Label(r2, text="Y:", bg=PANEL, fg=FG).pack(side="left")
    in_y = tk.Entry(r2, width=7, bg=BG, fg=FG, insertbackground=FG, font=("Consolas", 10))
    in_y.insert(0, "90.0")
    in_y.pack(side="left", padx=3)

    def do_goto() -> None:
        try:
            send_op({"op": "GOTO", "x": float(in_x.get()), "y": float(in_y.get()), "rpm": xy_rpm.get()})
        except ValueError:
            append_log("ERR", "请输入合法的 X/Y 坐标数值")

    tk.Button(r2, text="GOTO", bg="#1f4f9c", fg="#fff", relief="flat", padx=8, command=do_goto).pack(side="left", padx=3)
    tk.Button(r2, text="原点", bg=BTN, fg=FG, relief="flat", padx=6, command=lambda: send_op({"op": "GOTO_PRESET", "preset": "ZERO"})).pack(side="left", padx=2)
    tk.Button(r2, text="中心", bg=BTN, fg=FG, relief="flat", padx=6, command=lambda: send_op({"op": "GOTO_PRESET", "preset": "CENTER"})).pack(side="left", padx=2)

    tk.Label(right, text="ESP32 BLE 中继实时交互终端（回车下发 $CMD,<seq>,...*CS）", bg=PANEL, fg=FG, anchor="w", font=("Sans", 10, "bold")).pack(fill="x", pady=(0, 6))
    log_box = scrolledtext.ScrolledText(right, bg="#090c10", fg=FG, font=("Consolas", 10), insertbackground=FG, relief="flat", state="disabled", wrap="word")
    log_box.pack(fill="both", expand=True)
    log_box.tag_config("ACK", foreground="#7ee787")
    log_box.tag_config("EVT", foreground=CYAN)
    log_box.tag_config("OTA", foreground="#f2cc60")
    log_box.tag_config("ERR", foreground="#ffa198")
    log_box.tag_config("TX", foreground="#8b949e")

    def append_log(tag: str, text: str) -> None:
        ts = time.strftime("%H:%M:%S")
        log_box.configure(state="normal")
        log_box.insert("end", f"[{ts}] {text}\n", tag)
        if int(log_box.index("end-1c").split(".")[0]) > 400:
            log_box.delete("1.0", "50.0")
        log_box.see("end")
        log_box.configure(state="disabled")

    cmd_bar = tk.Frame(right, bg=PANEL, pady=6)
    cmd_bar.pack(fill="x")
    cmd_entry = tk.Entry(cmd_bar, bg=BG, fg=FG, insertbackground=FG, font=("Consolas", 11))
    cmd_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

    def send_raw(_ev=None) -> None:
        raw = cmd_entry.get().strip()
        if not raw:
            return
        cmd_history.append(raw)
        hist_idx[0] = len(cmd_history)
        append_log("TX", f">> {raw}")
        send_op({"op": "RAW", "cmd": raw})
        cmd_entry.delete(0, "end")

    def on_hist(delta: int) -> None:
        if not cmd_history:
            return
        hist_idx[0] = max(0, min(len(cmd_history) - 1, hist_idx[0] + delta))
        cmd_entry.delete(0, "end")
        cmd_entry.insert(0, cmd_history[hist_idx[0]])

    cmd_entry.bind("<Return>", send_raw)
    cmd_entry.bind("<Up>", lambda _e: on_hist(-1))
    cmd_entry.bind("<Down>", lambda _e: on_hist(1))
    tk.Button(cmd_bar, text="发送", bg="#1f4f9c", fg="#fff", relief="flat", padx=12, command=send_raw).pack(side="left", padx=2)
    tk.Button(cmd_bar, text="PING", bg=BTN, fg=FG, relief="flat", padx=8, command=lambda: send_op({"op": "PING"})).pack(side="left", padx=2)
    tk.Button(cmd_bar, text="INFO", bg=BTN, fg=FG, relief="flat", padx=8, command=lambda: send_op({"op": "INFO"})).pack(side="left", padx=2)
    tk.Button(cmd_bar, text="清空", bg=BTN, fg=FG, relief="flat", padx=8, command=lambda: (log_box.configure(state="normal"), log_box.delete("1.0", "end"), log_box.configure(state="disabled"))).pack(side="left", padx=2)

    root.bind("<FocusOut>", lambda _e: stop_all_hold(True))
    root.bind("<KeyPress>", lambda ev: do_estop() if (not isinstance(root.focus_get(), tk.Entry) and ev.keysym in ("space", "Escape")) else None)

    def poll_queue() -> None:
        while True:
            try:
                kind, payload = msg_q.get_nowait()
            except queue.Empty:
                break
            if kind == "conn":
                if payload:
                    lbl_ws.configure(text="WS 已连接", bg="#102618", fg="#7ee787")
                    append_log("ACK", f"已连接本地 BLE 后端 {http_url}")
                else:
                    lbl_ws.configure(text="WS 断开", bg="#321215", fg="#ffa198")
                    stop_all_hold(False)
            elif kind == "msg" and isinstance(payload, dict):
                mtype = payload.get("type")
                if mtype == "tel":
                    state["en"] = int(payload.get("en", 0))
                    state["org"] = int(payload.get("org", 0))
                    state["xh"] = int(payload.get("xh", 0))
                    state["yh"] = int(payload.get("yh", 0))
                    lbl_pos.configure(text=f"X: {payload.get('x', 0.0):.1f} mm   Y: {payload.get('y', 0.0):.1f} mm   ZT: {payload.get('zt', 0.0):.1f} 圈 ({payload.get('zs', 'IDLE')})")
                    lbl_spd.configure(text=f"SPD: {payload.get('spd', 0.0):.1f} mm/s   RPM: {payload.get('rpm', 0)}   STATE: {payload.get('state', 'IDLE')}")
                    btn_en.configure(text="电机: 锁轴 (EN=1)" if state["en"] else "电机: 松轴 (EN=0)", bg="#122d1e" if state["en"] else "#2d2214", fg="#7ee787" if state["en"] else "#f2cc60")
                    lbl_org.configure(text=f"ORG:{state['org']} XH:{state['xh']} YH:{state['yh']}", bg="#102618" if state["org"] else "#291f0c", fg="#7ee787" if state["org"] else "#f2cc60")
                elif mtype == "status":
                    host = payload.get("host", {})
                    stm = payload.get("stm32", {})
                    if host.get("ble_connected"):
                        lbl_ble.configure(text=f"BLE: {host.get('ble_name')} MTU={host.get('ble_mtu')} | {stm.get('status')}", bg="#102618", fg="#7ee787")
                    else:
                        lbl_ble.configure(text="BLE: 未连接", bg="#321215", fg="#ffa198")
                elif mtype == "ack":
                    append_log("ACK", f"ACK #{payload.get('seq')} {payload.get('cmd')} {payload.get('extra', '')}")
                elif mtype == "nak":
                    append_log("ERR", f"NAK #{payload.get('seq')} {payload.get('cmd')} [{payload.get('err')}] {payload.get('reason')}")
                elif mtype == "evt":
                    code = payload.get("code", "")
                    append_log("ERR" if code in ("SOFT_LIMIT", "ESTOP") else "EVT", f"EVT {code}: {payload.get('detail', '')}")
                elif mtype == "ota":
                    append_log("OTA", f"OTA [{payload.get('stage')}] {payload.get('msg')}")
                elif mtype == "error":
                    append_log("ERR", f"ERR [{payload.get('code')}]: {payload.get('msg')}")
        root.after(40, poll_queue)

    def on_close() -> None:
        stop_all_hold(True)
        ws_cli.stop()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    ws_cli.start()
    root.after(40, poll_queue)
    root.mainloop()
    return 0
