#!/usr/bin/env python3
"""USB diagnostics without Qt, BLE or a web server."""
import argparse
import time
from pathlib import Path
from mt_laser_device.instance import InstanceLock
from mt_laser_device.usb_link import UsbLink, BootLink, discover, open_device
from mt_laser_device.protocol import VID, APP_PID, BOOT_PID, validate_image


def wait_device(pid, serial_number, timeout=15):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            return discover(pid=pid, serial_number=serial_number)
        except FileNotFoundError:
            time.sleep(0.1)
    raise TimeoutError("USB 设备未重新枚举")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial-number")
    parser.add_argument("--port")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list")
    cmd = sub.add_parser("command")
    cmd.add_argument("command")
    cmd.add_argument("--watch", type=float, default=0)
    monitor = sub.add_parser("monitor")
    monitor.add_argument("--seconds", type=float, default=60)
    flash = sub.add_parser("flash")
    flash.add_argument("image", type=Path)
    flash.add_argument("--boot", action="store_true")
    args = parser.parse_args()
    if args.action == "list":
        from serial.tools import list_ports
        for p in list_ports.comports():
            if p.vid == VID and p.pid in (APP_PID, BOOT_PID):
                print(f"{p.device}  {p.vid:04X}:{p.pid:04X}  SN={p.serial_number}")
        return
    with InstanceLock():
        if args.action == "flash":
            image = args.image.read_bytes()
            validate_image(image)
            device = discover(pid=BOOT_PID if args.boot else APP_PID,
                              serial_number=args.serial_number, port=args.port)
            if not device.serial:
                raise RuntimeError("设备没有 USB 序列号，不能识别升级目标")
            if not args.boot:
                link = UsbLink(open_device(device))
                try:
                    link.handshake()
                    link.request("OTA_ENTER")
                finally:
                    link.close()
            boot_device = wait_device(BOOT_PID, device.serial)
            with open_device(boot_device) as port:
                BootLink(port).flash(image, lambda percent, message: print(percent, message))
            app = wait_device(APP_PID, device.serial)
            link = UsbLink(open_device(app))
            try:
                print(link.handshake())
                print("升级完成，App 已重新连接")
            finally:
                link.close()
            return
        device = discover(serial_number=args.serial_number, port=args.port)
        link = UsbLink(open_device(device), lambda frame: print(",".join(frame)))
        try:
            link.handshake()
            if args.action == "command":
                link.request(args.command)
            deadline = time.monotonic() + (args.watch if args.action == "command" else args.seconds)
            heartbeat = time.monotonic()
            while time.monotonic() < deadline:
                if time.monotonic() >= heartbeat:
                    link.request("PING")
                    heartbeat = time.monotonic() + 0.25
                link.poll()
        finally:
            try:
                link.request("ESTOP", timeout=0.12, retries=0)
            finally:
                link.close()


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        raise SystemExit(str(exc) or "已退出")
