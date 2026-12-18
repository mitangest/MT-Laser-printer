"""NetworkManager adapter. All operations must run outside the GUI thread.

nmcli reference: https://networkmanager.pages.freedesktop.org/NetworkManager/
NetworkManager/nmcli.html . Secrets travel through inherited pipes / stdin,
never argv/logs/application settings. Profiles can be saved persistently with
autoconnect enabled (default) or created as session-only.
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
    saved: bool = False
    saved_profile: str = ""


class NetworkManager:
    def __init__(self, runner=None):
        self.runner = runner or self._run

    @staticmethod
    def _run(args, secret=None, stdin_text=None):
        executable = shutil.which("nmcli")
        if not executable or os.name != "posix":
            raise WifiError("当前系统没有可用的 NetworkManager / nmcli")
        env = dict(os.environ, LC_ALL="C", LANG="C")
        command = [executable, "--colors", "no", "--wait", "20", *args]
        read_fd = None
        has_secret = (secret is not None) or (stdin_text is not None)
        try:
            if secret is not None:
                read_fd, write_fd = os.pipe()
                try:
                    os.write(write_fd, ("802-11-wireless-security.psk:" + secret + "\n").encode())
                finally:
                    os.close(write_fd)
                command += ["passwd-file", f"/proc/self/fd/{read_fd}"]
            result = subprocess.run(command, input=stdin_text, capture_output=True, text=True, env=env,
                                    timeout=25, pass_fds=(() if read_fd is None else (read_fd,)))
        except subprocess.TimeoutExpired:
            raise WifiError("Wi-Fi 操作超时，请检查网络状态后重试") from None
        finally:
            if read_fd is not None:
                os.close(read_fd)
        if result.returncode:
            # 含密码的操作绝不透出底层进程原始输出
            if has_secret:
                raise WifiError("连接失败：请检查密码、信号或 NetworkManager 操作权限")
            if "not authorized" in result.stderr.lower() or "permission" in result.stderr.lower():
                raise WifiError("无网络管理权限，请在 RDK 本地登录会话运行并检查 polkit")
            raise WifiError("NetworkManager 操作失败，请检查无线网卡与系统网络服务")
        return result.stdout

    def _call_runner(self, args, secret=None, stdin_text=None):
        if stdin_text is not None:
            return self.runner(args, secret=secret, stdin_text=stdin_text)
        if secret is not None:
            return self.runner(args, secret=secret)
        return self.runner(args)

    def saved_profiles_by_ssid(self):
        """查询系统 NetworkManager 中已持久保存的 Wi-Fi 配置映射 {ssid: [profile_names...]}。"""
        mapping = {}
        try:
            raw = self._call_runner(["-t", "-e", "yes", "-f", "NAME,TYPE", "connection", "show"])
        except WifiError:
            return mapping
        for line in raw.splitlines():
            row = split_escaped(line)
            if len(row) != 2 or row[1] != "802-11-wireless":
                continue
            con_name = row[0]
            if not con_name or con_name.startswith("mt-laser-session-"):
                continue
            try:
                info = self._call_runner(
                    ["-t", "-e", "yes", "-f", "802-11-wireless.ssid,802-11-wireless-security.psk-flags",
                     "connection", "show", "id", con_name]
                )
            except WifiError:
                continue
            ssid = ""
            psk_flags = "0"
            for iline in info.splitlines():
                parts = split_escaped(iline)
                if len(parts) >= 2:
                    if parts[0] == "802-11-wireless.ssid":
                        ssid = parts[1]
                    elif parts[0] == "802-11-wireless-security.psk-flags":
                        psk_flags = parts[1]
            # psk-flags=2 为临时不保存密码配置，不视为已保存网络
            if ssid and psk_flags != "2":
                mapping.setdefault(ssid, []).append(con_name)
        return mapping

    def interfaces(self):
        data = self._call_runner(["-t", "-e", "yes", "-f", "DEVICE,TYPE,STATE", "device", "status"])
        return [row[0] for line in data.splitlines()
                if len(row := split_escaped(line)) == 3 and row[1] == "wifi"]

    def scan(self, rescan=False):
        devices = self.interfaces()
        networks, status = [], []
        if not devices:
            raise WifiError("未检测到 Wi-Fi 网卡")
        saved_map = self.saved_profiles_by_ssid()
        for interface in devices:
            data = self._call_runner(["-t", "-e", "yes", "-f", "IN-USE,SSID,BSSID,SIGNAL,SECURITY",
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
                profiles = saved_map.get(row[1]) or []
                saved_name = profiles[0] if profiles else ""
                networks.append(Network(interface, row[2], row[1], signal, row[4], row[0] == "*",
                                        saved=bool(saved_name), saved_profile=saved_name))
            details = self._call_runner(["-t", "-e", "yes", "-f", "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS",
                                         "device", "show", interface])
            values = {}
            for line in details.splitlines():
                row = split_escaped(line)
                if len(row) >= 2:
                    values[row[0]] = row[1]
            status.append(dict(interface=interface, state=values.get("GENERAL.STATE", "--"),
                               connection=values.get("GENERAL.CONNECTION", "--"),
                               ip=next((v for k, v in values.items() if k.startswith("IP4.ADDRESS")), "--")))
        networks.sort(key=lambda n: (not n.active, not n.saved, -n.signal, n.ssid))
        return networks, status

    def connect(self, network, password="", save_password=True):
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

        # 已保存网络且未重新输入新密码：直接复用系统已存配置连接，并确保开启下次自动连接
        if network.saved and network.saved_profile and not password:
            if save_password:
                try:
                    self._call_runner(["connection", "modify", "id", network.saved_profile,
                                       "connection.autoconnect", "yes"])
                except WifiError:
                    pass
            self._call_runner(["connection", "up", "id", network.saved_profile, "ifname", network.interface])
            return

        if encrypted and not (8 <= len(password.encode()) <= 63 or re.fullmatch(r"[0-9A-Fa-f]{64}", password)):
            raise WifiError("请输入 8–63 字节密码或 64 位十六进制密钥")

        if not save_password:
            name = "mt-laser-session-" + uuid.uuid4().hex[:12]
            args = ["connection", "add", "save", "no", "type", "wifi", "ifname", network.interface,
                    "con-name", name, "ssid", network.ssid, "connection.autoconnect", "no"]
            if encrypted:
                key_mgmt = "sae" if "WPA3" in security and "WPA2" not in security else "wpa-psk"
                args += ["wifi-sec.key-mgmt", key_mgmt, "wifi-sec.psk-flags", "2"]
            self._call_runner(args)
            try:
                self._call_runner(["connection", "up", "id", name, "ifname", network.interface,
                                   "ap", network.bssid], secret=password if encrypted else None)
            except Exception:
                try:
                    self._call_runner(["connection", "delete", "id", name])
                except WifiError:
                    pass
                raise
            return

        # 持久保存模式：写入 NetworkManager 系统配置并开启下次自动连接，密码经 stdin 安全传入永不落 argv
        old_profiles = self.saved_profiles_by_ssid().get(network.ssid, [])
        temp_name = "mt-laser-save-" + uuid.uuid4().hex[:12]
        args = ["connection", "add", "save", "yes", "type", "wifi", "ifname", network.interface,
                "con-name", temp_name, "ssid", network.ssid, "connection.autoconnect", "yes"]
        if encrypted:
            key_mgmt = "sae" if "WPA3" in security and "WPA2" not in security else "wpa-psk"
            args += ["wifi-sec.key-mgmt", key_mgmt, "wifi-sec.psk-flags", "2"]
        self._call_runner(args)
        try:
            if encrypted:
                # nmcli 1.36+ 经交互编辑器 stdin 设 psk 并移除 psk-flags(2->0) 后持久存盘，密码绝不出现在命令行参数中
                edit_script = (
                    f"set 802-11-wireless-security.psk {password}\n"
                    "remove 802-11-wireless-security.psk-flags\n"
                    "save persistent\n"
                    "quit\n"
                )
                self._call_runner(["connection", "edit", "id", temp_name], stdin_text=edit_script)
            self._call_runner(["connection", "up", "id", temp_name, "ifname", network.interface,
                               "ap", network.bssid])
        except Exception:
            # 认证或连接失败时仅清理本次新建配置，保留历史配置不受损
            try:
                self._call_runner(["connection", "delete", "id", temp_name])
            except WifiError:
                pass
            raise

        # 连接成功后清理同 SSID 的陈旧重复配置，并将当前配置命名为规范的 SSID
        for old_name in old_profiles:
            if old_name != temp_name:
                try:
                    self._call_runner(["connection", "delete", "id", old_name])
                except WifiError:
                    pass
        try:
            self._call_runner(["connection", "modify", "id", temp_name, "connection.id", network.ssid])
        except WifiError:
            pass

    def forget(self, network):
        """删除系统 NetworkManager 中该 Wi-Fi 已保存的密码与自动连接配置。"""
        if not isinstance(network, Network) or not network.ssid:
            raise WifiError("网络标识无效")
        targets = []
        if network.saved_profile:
            targets.append(network.saved_profile)
        for name in self.saved_profiles_by_ssid().get(network.ssid, []):
            if name not in targets:
                targets.append(name)
        if not targets:
            raise WifiError("该网络当前没有已保存的配置")
        for con_name in targets:
            self._call_runner(["connection", "delete", "id", con_name])

    def disconnect(self, interface):
        if interface not in self.interfaces():
            raise WifiError("无线网卡不存在")
        self._call_runner(["device", "disconnect", interface])
