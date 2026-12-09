"""NetworkManager adapter. All operations must run outside the GUI thread.

nmcli reference: https://networkmanager.pages.freedesktop.org/NetworkManager/
NetworkManager/nmcli.html . Secrets travel through an inherited pipe used as
passwd-file, never argv/logs/application settings. New profiles are session-only.
"""
from __future__ import annotations
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass


class WifiError(RuntimeError):
    pass


def split_escaped(line):
    result, current, escaped = [], [], False
    for char in line:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ":":
            result.append("".join(current))
            current = []
        else:
            current.append(char)
    if escaped:
        current.append("\\")
    result.append("".join(current))
    return result


@dataclass(frozen=True)
class Network:
    interface: str
    bssid: str
    ssid: str
    signal: int
    security: str
    active: bool


class NetworkManager:
    def __init__(self, runner=None):
        self.runner = runner or self._run

    @staticmethod
    def _run(args, secret=None):
        executable = shutil.which("nmcli")
        if not executable or os.name != "posix":
            raise WifiError("当前系统没有可用的 NetworkManager / nmcli")
        env = dict(os.environ, LC_ALL="C", LANG="C")
        command = [executable, "--colors", "no", "--wait", "20", *args]
        read_fd = None
        try:
            if secret is not None:
                read_fd, write_fd = os.pipe()
                try:
                    os.write(write_fd, ("802-11-wireless-security.psk:" + secret + "\n").encode())
                finally:
                    os.close(write_fd)
                command += ["passwd-file", f"/proc/self/fd/{read_fd}"]
            result = subprocess.run(command, capture_output=True, text=True, env=env,
                                    timeout=25, pass_fds=(() if read_fd is None else (read_fd,)))
        except subprocess.TimeoutExpired:
            raise WifiError("Wi-Fi 操作超时，请检查网络状态后重试") from None
        finally:
            if read_fd is not None:
                os.close(read_fd)
        if result.returncode:
            # Do not surface raw process output from a secret-bearing operation.
            if secret is not None:
                raise WifiError("连接失败：请检查密码、信号或 NetworkManager 操作权限")
            if "not authorized" in result.stderr.lower() or "permission" in result.stderr.lower():
                raise WifiError("无网络管理权限，请在 RDK 本地登录会话运行并检查 polkit")
            raise WifiError("NetworkManager 操作失败，请检查无线网卡与系统网络服务")
        return result.stdout

    def interfaces(self):
        data = self.runner(["-t", "-e", "yes", "-f", "DEVICE,TYPE,STATE", "device", "status"])
        return [row[0] for line in data.splitlines()
                if len(row := split_escaped(line)) == 3 and row[1] == "wifi"]

    def scan(self, rescan=False):
        devices = self.interfaces()
        networks, status = [], []
        if not devices:
            raise WifiError("未检测到 Wi-Fi 网卡")
        for interface in devices:
            data = self.runner(["-t", "-e", "yes", "-f", "IN-USE,SSID,BSSID,SIGNAL,SECURITY",
                                "device", "wifi", "list", "ifname", interface,
                                "--rescan", "yes" if rescan else "no"])
            for line in data.splitlines():
                row = split_escaped(line)
                if len(row) != 5 or not row[1] or not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", row[2]):
                    continue
                try:
                    signal = min(100, max(0, int(row[3])))
                except ValueError:
                    continue
                networks.append(Network(interface, row[2], row[1], signal, row[4], row[0] == "*"))
            details = self.runner(["-t", "-e", "yes", "-f", "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS",
                                   "device", "show", interface])
            values = {}
            for line in details.splitlines():
                row = split_escaped(line)
                if len(row) >= 2:
                    values[row[0]] = row[1]
            status.append(dict(interface=interface, state=values.get("GENERAL.STATE", "--"),
                               connection=values.get("GENERAL.CONNECTION", "--"),
                               ip=next((v for k, v in values.items() if k.startswith("IP4.ADDRESS")), "--")))
        networks.sort(key=lambda n: (not n.active, -n.signal, n.ssid))
        return networks, status

    def connect(self, network, password=""):
        if not isinstance(network, Network) or network.interface not in self.interfaces():
            raise WifiError("无线网卡已变化，请重新扫描")
        if not network.ssid or not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", network.bssid):
            raise WifiError("网络标识无效")
        if any(c in password for c in ("\n", "\r", "\0")):
            raise WifiError("密码包含非法字符")
        security = network.security.upper()
        if "802.1X" in security or "EAP" in security or "WEP" in security:
            raise WifiError("此网络需要企业认证或旧式 WEP，请使用系统网络设置")
        encrypted = security not in ("", "--")
        if encrypted and not any(w in security for w in ("WPA", "SAE")):
            raise WifiError("此网络认证方式尚不支持，请使用系统网络设置")
        if encrypted and not (8 <= len(password.encode()) <= 63 or re.fullmatch(r"[0-9A-Fa-f]{64}", password)):
            raise WifiError("请输入 8–63 字节密码或 64 位十六进制密钥")
        name = "mt-laser-session-" + uuid.uuid4().hex[:12]
        args = ["connection", "add", "save", "no", "type", "wifi", "ifname", network.interface,
                "con-name", name, "ssid", network.ssid, "connection.autoconnect", "no"]
        if encrypted:
            key_mgmt = "sae" if "WPA3" in security and "WPA2" not in security else "wpa-psk"
            args += ["wifi-sec.key-mgmt", key_mgmt, "wifi-sec.psk-flags", "2"]
        self.runner(args)
        try:
            self.runner(["connection", "up", "id", name, "ifname", network.interface,
                         "ap", network.bssid], secret=password if encrypted else None)
        except Exception:
            # Only remove the temporary profile created by this transaction.
            try:
                self.runner(["connection", "delete", "id", name])
            except WifiError:
                pass
            raise

    def disconnect(self, interface):
        if interface not in self.interfaces():
            raise WifiError("无线网卡不存在")
        self.runner(["device", "disconnect", interface])
