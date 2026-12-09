import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device.wifi import NetworkManager, Network, WifiError, split_escaped


class FakeNmcli:
    def __init__(self):
        self.calls = []
        self.fail = False

    def __call__(self, args, secret=None):
        self.calls.append((args, secret))
        if args[-2:] == ["device", "status"]:
            return "wlan0:wifi:connected\neth0:ethernet:connected\n"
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
        self.assertEqual(status[0]["ip"], "192.168.1.2/24")

    def test_secret_never_in_argv_and_only_own_profile_cleanup(self):
        runner = FakeNmcli()
        runner.fail = True
        manager = NetworkManager(runner)
        network = Network("wlan0", "AA:BB:CC:DD:EE:FF", "Lab;echo hacked", 70, "WPA2", False)
        with self.assertRaises(WifiError):
            manager.connect(network, "secret123")
        for args, secret in runner.calls:
            self.assertNotIn("secret123", args)
        added = next(args for args, _ in runner.calls if args[:2] == ["connection", "add"])
        deleted = next(args for args, _ in runner.calls if args[:2] == ["connection", "delete"])
        self.assertEqual(deleted[-1], added[added.index("con-name") + 1])
        self.assertEqual(added[added.index("save") + 1], "no")
        self.assertIn("Lab;echo hacked", added)  # passed as one literal argument, never a shell.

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
