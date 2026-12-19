import argparse
import os
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1]))
from mt_laser_device import remote


class RemoteTests(unittest.TestCase):
    def test_local_x11_and_ssh_forward_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / ".Xauthority").write_bytes(b"test")
            validator = lambda values: remote.validate_display(values, home, home, lambda path: True)
            self.assertIsNone(validator({"DISPLAY": "localhost:10.0"}))
            self.assertIsNone(validator({"DISPLAY": "192.168.1.2:0"}))
            result = validator({"DISPLAY": ":0"})
            self.assertEqual(result["QT_QPA_PLATFORM"], "xcb")
            self.assertEqual(result["XAUTHORITY"], str((home / ".Xauthority").resolve()))

    def test_xfce_autostart_display_zero_dot_zero_deduplicated(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            auth = home / ".Xauthority"
            auth.write_bytes(b"test")
            validator = lambda values, rt, hm: remote.validate_display(values, rt, hm, lambda path: True)
            # Xfce autostart 向子进程传入 DISPLAY=:0.0，而 xfce4-session/xfwm4 环境变量为 DISPLAY=:0
            candidates = [
                {"DISPLAY": ":0.0", "XAUTHORITY": str(auth)},
                {"DISPLAY": ":0", "XAUTHORITY": str(auth)},
                {"DISPLAY": ":0", "XAUTHORITY": str(auth)},
            ]
            selected = remote.select_display(candidates, home, home, validator=validator)
            self.assertEqual(selected, {"DISPLAY": ":0", "XAUTHORITY": str(auth.resolve()), "QT_QPA_PLATFORM": "xcb"})
            # 显式指定 :0.0 时也能正确匹配到归一化后的 :0
            selected_explicit = remote.select_display(candidates, home, home, display=":0.0", validator=validator)
            self.assertEqual(selected_explicit["DISPLAY"], ":0")

    def test_wayland_socket_required_and_no_traversal(self):
        runtime = Path("/run/user/1000")
        self.assertIsNone(remote.validate_display({"WAYLAND_DISPLAY": "../other"}, runtime, runtime, lambda p: True))
        self.assertIsNone(remote.validate_display({"WAYLAND_DISPLAY": "wayland-0"}, runtime, runtime, lambda p: False))
        self.assertEqual(remote.validate_display({"WAYLAND_DISPLAY": "wayland-0"}, runtime, runtime, lambda p: True),
                         {"WAYLAND_DISPLAY": "wayland-0", "QT_QPA_PLATFORM": "wayland"})

    def test_multiple_desktops_require_selection(self):
        validator = lambda values, *_: {"DISPLAY": values["DISPLAY"]} if values.get("DISPLAY") else None
        candidates = [{"DISPLAY": ":0"}, {"DISPLAY": ":0"}, {"DISPLAY": ":1"}]
        with self.assertRaisesRegex(RuntimeError, "多个"):
            remote.select_display(candidates, Path("/run"), Path("/home"), validator=validator)
        self.assertEqual(remote.select_display(candidates, Path("/run"), Path("/home"), display=":1", validator=validator), {"DISPLAY": ":1"})
        with self.assertRaisesRegex(RuntimeError, "未找到"):
            remote.select_display([], Path("/run"), Path("/home"), validator=validator)

    def test_service_argv_has_safe_shutdown_and_exact_paths(self):
        options = argparse.Namespace(windowed=False, preview=False, serial_number="MCU 123", port=None)
        command = remote.build_start_command(PurePosixPath("/home/sunrise/laser project"), PurePosixPath("/usr/bin/python3"),
                                            {"DISPLAY": ":0", "XAUTHORITY": "/home/sunrise/.Xauthority"},
                                            PurePosixPath("/run/user/1000"), options)
        self.assertIn("--property=Restart=no", command)
        self.assertIn("--property=SendSIGKILL=no", command)
        self.assertIn("--property=KillSignal=SIGTERM", command)
        self.assertIn("/home/sunrise/laser project/run.py", command)
        self.assertEqual(command[-2:], ["--serial-number", "MCU 123"])
        self.assertNotIn("nohup", command)

    def test_only_current_user_desktop_process_environment_is_read(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            for pid, executable, display in [("10", "/usr/bin/xfce4-session", ":0"), ("11", "/usr/bin/sshd", "localhost:10.0")]:
                folder = proc / pid
                folder.mkdir()
                (folder / "cmdline").write_bytes(executable.encode() + b"\0")
                (folder / "environ").write_bytes(f"DISPLAY={display}\0SECRET=not-returned\0".encode())
            uid = (proc / "10").stat().st_uid
            self.assertEqual(remote.desktop_environments(proc, uid), [{"DISPLAY": ":0"}])
            self.assertEqual(remote.desktop_environments(proc, uid + 1), [])

    @patch.object(remote, "run")
    @patch.object(remote, "service_state")
    def test_stop_does_not_claim_success_when_pid_survives(self, state, run):
        state.return_value = {"ActiveState": "deactivating", "MainPID": "123"}
        run.return_value.returncode = 0
        with self.assertRaisesRegex(RuntimeError, "未正常退出"):
            remote.stop({})
        self.assertEqual(run.call_args.args[0], ["systemctl", "--user", "stop", remote.UNIT])

    @patch.object(remote, "run")
    @patch.object(remote, "service_state")
    def test_stop_idle_is_idempotent(self, state, run):
        state.return_value = {"ActiveState": "inactive", "MainPID": "0"}
        remote.stop({})
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
