#!/usr/bin/env python3
"""Start the native USB device panel (no HTTP server or BLE)."""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="explicit STM32 App USB port")
    parser.add_argument("--serial-number", help="bind to this MCU USB serial number")
    parser.add_argument("--windowed", action="store_true", help="1024x600 development window")
    parser.add_argument("--show-cursor", action="store_true", help="keep mouse cursor visible on touchscreen")
    parser.add_argument("--no-auto-home", action="store_true", help="disable automatic XYZ homing on first USB connect")
    parser.add_argument("--preview", action="store_true", help="offline UI fixture; no hardware operations")
    parser.add_argument("--screenshots", type=Path, help="with --preview: export all pages, then exit")
    parser.add_argument("--camera", help="camera device node, e.g. /dev/video0")
    parser.add_argument("--no-camera", action="store_true", help="do not use the camera")
    parser.add_argument("--camera-tier", choices=("T1", "T2", "T3"), help="camera capture tier")
    parser.add_argument("--sleep-minutes", type=int, help="idle minutes before the panel sleeps (0 disables)")
    parser.add_argument("--lan-port", type=int, default=8090, help="LAN API port (0 disables)")
    parser.add_argument("--cloud-url", help="cloud console URL for outbound RDK bridge (e.g. https://mitangest.work)")
    parser.add_argument("--cloud-token", help="cloud bridge bearer token")
    parser.add_argument("--no-cloud", action="store_true", help="disable outbound cloud bridge relay")
    args = parser.parse_args(argv)
    if args.screenshots and not args.preview:
        parser.error("--screenshots requires --preview")
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtGui import QFont, QFontDatabase
    from PySide6.QtWidgets import QApplication
    from mt_laser_device.ui import MainWindow
    from mt_laser_device.controller import DeviceController
    from mt_laser_device.instance import InstanceLock
    from mt_laser_device.shutdown import SignalShutdown
    from mt_laser_device.preview import PreviewController, PreviewCamera, PreviewNetworkManager
    from mt_laser_device import settings as device_settings
    app = QApplication(sys.argv[:1])
    available_fonts = QFontDatabase.families()
    families = ("Microsoft YaHei UI", "Noto Sans CJK SC", "Noto Sans SC") if os.name == "nt" else ("Noto Sans CJK SC", "Noto Sans SC")
    for family in families:
        if family in available_fonts:
            app.setFont(QFont(family, 10))
            break
    app.setApplicationName("MT Laser Device")
    is_windowed = args.windowed or bool(args.screenshots)
    hide_cursor = (not is_windowed) and (not args.preview) and (not args.show_cursor)
    unclutter_proc = None
    if hide_cursor:
        # 实机触摸屏全应用级隐藏鼠标指针（覆盖主窗口、按钮、弹窗与软键盘），X11 同步启用 unclutter 双保险
        app.setOverrideCursor(Qt.BlankCursor)
        if sys.platform.startswith("linux") and os.environ.get("DISPLAY") and shutil.which("unclutter"):
            try:
                unclutter_proc = subprocess.Popen(
                    ["unclutter", "-idle", "0", "-root"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                unclutter_proc = None
    values = device_settings.load()
    if args.sleep_minutes is not None:
        values["sleep_minutes"] = args.sleep_minutes
    if args.camera_tier:
        values["camera_tier"] = args.camera_tier
    camera = None
    gallery = None
    if args.preview:
        camera = PreviewCamera()
    elif not args.no_camera:
        from mt_laser_device.camera import CameraController
        from mt_laser_device.gallery import Gallery
        gallery = Gallery()
        camera = CameraController(device=args.camera, tier=values["camera_tier"],
                                  gallery=gallery)
        camera.start()
    lock = None
    if not args.preview:
        lock = InstanceLock()
        lock.__enter__()
    boot_marker = None
    if not args.preview and not args.no_auto_home:
        rt_dir = os.environ.get("XDG_RUNTIME_DIR")
        if rt_dir:
            boot_marker = Path(rt_dir) / "mt-laser-boot-homed.flag"
    controller = PreviewController() if args.preview else DeviceController(
        args.serial_number,
        args.port,
        auto_home_on_first_connect=not args.no_auto_home,
        boot_home_marker_path=boot_marker,
    )
    lan_server = None
    cloud_relay = None
    mqtt_relay = None
    edge_rules = None
    edge_vision = None
    hub = None
    if not args.preview and args.lan_port > 0:
        from mt_laser_device.calibration import CalibrationManager
        from mt_laser_device.cloud_relay import CloudRelayAdapter, load_cloud_relay_config, upload_timelapse_to_cloud
        from mt_laser_device.edge_rules import EdgeRulesEngine
        from mt_laser_device.edge_vision import EdgeVisionSentinel
        from mt_laser_device.fota_manager import FotaManager
        from mt_laser_device.job_queue import JobQueueManager
        from mt_laser_device.lan_api import DeviceHubService, LanApiServer
        from mt_laser_device.mqtt_bridge import MqttRelayAdapter
        from mt_laser_device.print_streamer import PrintStreamer
        from mt_laser_device.timelapse import TimelapseController

        calibration = CalibrationManager()
        timelapse = TimelapseController(camera, gallery=gallery) if camera is not None else None
        streamer = PrintStreamer(controller, calibration=calibration, timelapse=timelapse, camera=camera)
        job_queue = JobQueueManager(streamer, calibration=calibration, controller=controller)
        hub = DeviceHubService(controller, calibration, job_queue, camera=camera,
                               timelapse=timelapse, gallery=gallery)
        try:
            edge_rules = EdgeRulesEngine(controller, job_queue=job_queue)
            hub.set_edge_rules(edge_rules)
            edge_rules.start()
        except Exception as exc:
            print(f"边缘自治规则引擎启动告警（不影响本地运行）：{exc}", file=sys.stderr)
            edge_rules = None
        try:
            edge_vision = EdgeVisionSentinel(camera, controller=controller, job_queue=job_queue)
            hub.set_edge_vision(edge_vision)
            edge_vision.start()
        except Exception as exc:
            print(f"端侧视觉安全哨兵启动告警（不影响本地运行）：{exc}", file=sys.stderr)
            edge_vision = None
        try:
            lan_server = LanApiServer(hub, port=args.lan_port, enable_mdns=True)
            lan_server.start()
        except Exception as exc:
            print(f"局域网服务启动告警（不影响本地触控面板）：{exc}", file=sys.stderr)
            lan_server = None
        if not args.no_cloud:
            try:
                cloud_cfg = load_cloud_relay_config()
                if args.cloud_url:
                    cloud_cfg["server_url"] = args.cloud_url.strip().rstrip("/")
                    cloud_cfg["enabled"] = True
                if args.cloud_token:
                    cloud_cfg["bridge_token"] = args.cloud_token.strip()

                mqtt_cfg = cloud_cfg.get("mqtt") if isinstance(cloud_cfg.get("mqtt"), dict) else {}
                if mqtt_cfg.get("enabled") and mqtt_cfg.get("url"):
                    try:
                        mqtt_relay = MqttRelayAdapter(
                            hub,
                            url=mqtt_cfg["url"],
                            username=mqtt_cfg.get("username", ""),
                            password=mqtt_cfg.get("password", ""),
                            device_id=mqtt_cfg.get("device_id") or None,
                            keepalive_s=mqtt_cfg.get("keepalive_s", 18),
                            property_interval_s=mqtt_cfg.get("property_interval_s", 0.5),
                        )
                        hub.set_mqtt_relay(mqtt_relay)
                        if edge_rules is not None:
                            edge_rules.add_event_listener(mqtt_relay.publish_rule_event)
                        if edge_vision is not None:
                            edge_vision.add_event_listener(mqtt_relay.publish_rule_event)
                        mqtt_relay.start()
                    except Exception as exc:
                        print(f"MQTT 物联客户端启动告警（自动回退 WSS）：{exc}", file=sys.stderr)
                        mqtt_relay = None

                if cloud_cfg.get("enabled") and cloud_cfg.get("server_url") and cloud_cfg.get("bridge_token"):
                    cloud_relay = CloudRelayAdapter(
                        hub,
                        server_url=cloud_cfg["server_url"],
                        bridge_token=cloud_cfg["bridge_token"],
                        status_interval_s=cloud_cfg.get("status_interval_s", 0.5),
                        live_fps=cloud_cfg.get("live_fps", 8.0),
                        hd_fps=cloud_cfg.get("hd_fps", 2.0),
                        jpeg_quality=cloud_cfg.get("jpeg_quality", 68),
                        video_only=mqtt_relay is not None,
                        receive_timeout_s=cloud_cfg.get("receive_timeout_s", 20.0),
                    )
                    hub.set_cloud_relay(cloud_relay)
                    cloud_relay.start()
                    if edge_vision is not None and mqtt_relay is None:
                        edge_vision.add_event_listener(cloud_relay.publish_event)

                if mqtt_relay is not None or cloud_relay is not None:
                    hub.start_cloud_link_monitor(interval_s=1.0)

                def _emit_fota_event(ev: dict) -> None:
                    if mqtt_relay is not None:
                        mqtt_relay.publish_ota_event(ev)
                    elif cloud_relay is not None:
                        cloud_relay.publish_event(ev)

                fota_manager = FotaManager(
                    hub,
                    server_url_getter=lambda: str(cloud_cfg.get("server_url") or ""),
                    bridge_token_getter=lambda: str(cloud_cfg.get("bridge_token") or ""),
                    event_emitter=_emit_fota_event,
                )
                hub.set_fota_manager(fota_manager)

                if timelapse is not None and cloud_cfg.get("server_url") and cloud_cfg.get("bridge_token"):
                    def _upload_tl_cb(job_id: str, order_id: str, mp4_path: Path) -> None:
                        target_id = str(order_id or job_id or "").strip()
                        if target_id:
                            upload_timelapse_to_cloud(
                                str(cloud_cfg.get("server_url") or ""),
                                str(cloud_cfg.get("bridge_token") or ""),
                                target_id,
                                mp4_path,
                            )

                    timelapse.set_on_video_ready(_upload_tl_cb)
            except Exception as exc:
                print(f"云端主动桥接启动告警（不影响本地运行）：{exc}", file=sys.stderr)
                cloud_relay = None
    window = MainWindow(controller, PreviewNetworkManager() if args.preview else None,
                        preview=args.preview, windowed=is_windowed,
                        camera=camera, sleep_minutes=values["sleep_minutes"],
                        rgb_sleep_off=values.get("rgb_sleep_off", True),
                        saved_thresholds=values.get("thresholds"),
                        hub=hub, lan_server=lan_server, hide_cursor=hide_cursor)
    if is_windowed:
        window.show()
    else:
        # 仅调用一次 showFullScreen，避免后续 show() 在 XFCE/xfwm4 下退出全屏导致顶栏与底栏遮挡
        window.showFullScreen()
    shutdown = SignalShutdown(app, window)
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
        names = ["print", "control", "device", "settings"]
        def capture(index=0):
            window.change_page(index)
            def save():
                window.grab().toImage().scaled(1024, 600, Qt.IgnoreAspectRatio, Qt.SmoothTransformation).save(str(args.screenshots / (names[index] + ".png")))
                if index + 1 < len(names):
                    capture(index + 1)
                else:
                    window.close()
                    app.quit()
            QTimer.singleShot(500, save)
        QTimer.singleShot(200, capture)
    try:
        return app.exec()
    finally:
        shutdown.restore()
        if edge_rules is not None:
            edge_rules.stop()
        if edge_vision is not None:
            edge_vision.stop()
        if hub is not None:
            hub.stop_cloud_link_monitor()
        if mqtt_relay is not None:
            mqtt_relay.stop()
        if cloud_relay is not None:
            cloud_relay.stop()
        if lan_server is not None:
            lan_server.stop()
        controller.close()
        if camera is not None:
            camera.close()
        if unclutter_proc is not None:
            try:
                unclutter_proc.terminate()
                unclutter_proc.wait(timeout=1.5)
            except Exception:
                pass
        if lock:
            lock.__exit__()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"设备面板启动失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
