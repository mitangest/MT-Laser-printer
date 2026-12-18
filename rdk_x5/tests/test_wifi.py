import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device.wifi import NetworkManager, Network, WifiError, split_escaped


class FakeNmcli:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.saved_profiles = {
            "Lab:East": ("Lab:East", "0"),
        }

    def __call__(self, args, secret=None, stdin_text=None):
        self.calls.append((args, secret, stdin_text))
        if args[-2:] == ["device", "status"]:
            return "wlan0:wifi:connected\neth0:ethernet:connected\n"
        if args[-2:] == ["connection", "show"]:
            lines = []
            for con_name in self.saved_profiles:
                esc = con_name.replace(":", "\\:")
                lines.append(f"{esc}:802-11-wireless")
            return "\n".join(lines) + ("\n" if lines else "")
        if len(args) >= 4 and args[-4:-1] == ["connection", "show", "id"]:
            con_name = args[-1]
            if con_name in self.saved_profiles:
                ssid, psk_flags = self.saved_profiles[con_name]
                esc_ssid = ssid.replace(":", "\\:")
                return f"802-11-wireless.ssid:{esc_ssid}\n802-11-wireless-security.psk-flags:{psk_flags}\n"
            return ""
        if "wifi" in args and "list" in args:
            return "*:Lab\\:East:AA\\:BB\\:CC\\:DD\\:EE\\:FF:88:WPA2\n:Open:AA\\:BB\\:CC\\:DD\\:EE\\:00:40:--\n"
        if "show" in args:
            return "GENERAL.STATE:100 (connected)\nGENERAL.CONNECTION:Lab\\:East\nIP4.ADDRESS[1]:192.168.1.2/24\n"
        if args[:2] == ["connection", "up"] and self.fail:
            raise WifiError("authentication failed")
        return ""


class WifiTests(unittest.TestCase):
    def test_escaped_ssid_and_bssid(self):
        self.assertEqual(split_escaped(r"Lab\:East:C\\D"), ["Lab:East", "C\\D"])
        networks, status = NetworkManager(FakeNmcli()).scan(True)
        self.assertEqual(networks[0].ssid, "Lab:East")
        self.assertEqual(networks[0].bssid, "AA:BB:CC:DD:EE:FF")
        self.assertTrue(networks[0].saved)
        self.assertEqual(networks[0].saved_profile, "Lab:East")
        self.assertFalse(networks[1].saved)
        self.assertEqual(status[0]["ip"], "192.168.1.2/24")

    def test_secret_never_in_argv_and_only_own_profile_cleanup(self):
        # 1. 默认持久保存密码并开启下次自动连接，密码通过 stdin 传入永不落 argv，失败时自动回滚清理
        runner = FakeNmcli()
        runner.fail = True
        manager = NetworkManager(runner)
        network = Network("wlan0", "AA:BB:CC:DD:EE:FF", "Lab;echo hacked", 70, "WPA2", False)
        with self.assertRaises(WifiError):
            manager.connect(network, "secret123", save_password=True)
        for args, secret, stdin_text in runner.calls:
            self.assertNotIn("secret123", args)
        added = next(args for args, _, _ in runner.calls if args[:2] == ["connection", "add"])
        edited = next((args, stdin_t) for args, _, stdin_t in runner.calls if args[:2] == ["connection", "edit"])
        deleted = next(args for args, _, _ in runner.calls if args[:2] == ["connection", "delete"])
        self.assertEqual(deleted[-1], added[added.index("con-name") + 1])
        self.assertEqual(added[added.index("save") + 1], "yes")
        self.assertEqual(added[added.index("connection.autoconnect") + 1], "yes")
        self.assertIn("set 802-11-wireless-security.psk secret123\n", edited[1])
        self.assertIn("remove 802-11-wireless-security.psk-flags\n", edited[1])
        self.assertIn("save persistent\n", edited[1])
        self.assertIn("Lab;echo hacked", added)  # passed as one literal argument, never a shell.

        # 2. 连接成功后保留持久配置并重命名为规范 SSID，且支持已保存网络免密一键直连与忘记密码
        runner_ok = FakeNmcli()
        mgr_ok = NetworkManager(runner_ok)
        mgr_ok.connect(Network("wlan0", "AA:BB:CC:DD:EE:11", "HomeWiFi", 85, "WPA2", False), "My Pass@123!", save_password=True)
        for args, _, _ in runner_ok.calls:
            self.assertNotIn("My Pass@123!", args)
        renamed = [args for args, _, _ in runner_ok.calls if args[:2] == ["connection", "modify"] and "connection.id" in args]
        self.assertTrue(renamed and renamed[-1][-1] == "HomeWiFi")

        runner_saved = FakeNmcli()
        mgr_saved = NetworkManager(runner_saved)
        saved_net = Network("wlan0", "AA:BB:CC:DD:EE:FF", "Lab:East", 88, "WPA2", False, saved=True, saved_profile="Lab:East")
        mgr_saved.connect(saved_net, "", save_password=True)
        self.assertTrue(any(args[:4] == ["connection", "up", "id", "Lab:East"] for args, _, _ in runner_saved.calls))
        mgr_saved.forget(saved_net)
        self.assertTrue(any(args == ["connection", "delete", "id", "Lab:East"] for args, _, _ in runner_saved.calls))

        # 3. 显式不保存密码模式仍走临时会话配置 (save no / autoconnect no)
        runner_tmp = FakeNmcli()
        runner_tmp.fail = True
        with self.assertRaises(WifiError):
            NetworkManager(runner_tmp).connect(network, "secret123", save_password=False)
        added_tmp = next(args for args, _, _ in runner_tmp.calls if args[:2] == ["connection", "add"])
        self.assertEqual(added_tmp[added_tmp.index("save") + 1], "no")
        self.assertEqual(added_tmp[added_tmp.index("connection.autoconnect") + 1], "no")

    def test_validation_and_disconnect_scope(self):
        runner = FakeNmcli()
        manager = NetworkManager(runner)
        for security, password in [("WPA2 802.1X", "secret123"), ("WEP", "secret123"), ("WPA2", "short"), ("WPA2", "abc\n12345")]:
            with self.assertRaises(WifiError):
                manager.connect(Network("wlan0", "AA:BB:CC:DD:EE:FF", "Lab", 80, security, False), password)
        with self.assertRaises(WifiError):
            manager.disconnect("eth0")
        manager.disconnect("wlan0")
        self.assertEqual(runner.calls[-1][0], ["device", "disconnect", "wlan0"])


if __name__ == "__main__":
    unittest.main()
