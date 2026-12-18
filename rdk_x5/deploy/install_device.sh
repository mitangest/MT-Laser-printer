#!/usr/bin/env bash
# Run as the desktop user on the RDK X5, not as root.
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ "$(id -u)" -eq 0 ]; then
    echo "请以 RDK 桌面用户运行；系统依赖与 udev 安装见 README。" >&2
    exit 1
fi
AUTOSTART=0
if [ "${1:-}" = "--autostart" ]; then AUTOSTART=1; shift; fi
if [ "$#" -ne 0 ]; then echo "用法: $0 [--autostart]" >&2; exit 1; fi
command -v python3 >/dev/null
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/python" -m pip install -r "$APP_DIR/requirements.txt"
"$APP_DIR/.venv/bin/python" -c 'from PySide6.QtWidgets import QApplication; import serial; print("Qt/pyserial 导入通过")'
if ! command -v nmcli >/dev/null; then
    echo "未检测到 nmcli，Wi-Fi 页将显示不可用；请安装并启用 NetworkManager。"
fi
if ! command -v ffmpeg >/dev/null; then
    echo "未检测到 ffmpeg，摄像头预览、延时摄影与抓拍不可用。请安装: sudo apt install ffmpeg"
fi
export MT_LASER_INSTALL_PATH="$APP_DIR"
export MT_LASER_AUTOSTART="$AUTOSTART"
"$APP_DIR/.venv/bin/python" - <<'PY'
import os
from pathlib import Path
root = Path(os.environ['MT_LASER_INSTALL_PATH'])
# Escape desktop Exec strings; never use a shell to build/launch the command.
def quote(value):
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('`', '\\`').replace('$', '\\$').replace('%', '%%') + '"'
desktop = '\n'.join([
    '[Desktop Entry]', 'Type=Application', 'Version=1.0', 'Name=MT Laser 设备控制',
    'Comment=USB 触控设备面板',
    'Exec=/bin/bash ' + quote(root/'deploy'/'start_desktop.sh') + ' --wait-desktop',
    'Icon=applications-engineering', 'Terminal=false', 'Categories=Utility;',
    'StartupNotify=false', 'X-GNOME-Autostart-enabled=true', 'Hidden=false', '',
])
targets = [Path.home()/'.local/share/applications/mt-laser-device.desktop']
if os.environ['MT_LASER_AUTOSTART'] == '1':
    targets.append(Path.home()/'.config/autostart/mt-laser-device.desktop')
for target in targets:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(desktop, encoding='utf-8')
    print('已写入', target)
PY
echo "安装完成。执行: bash \"$APP_DIR/deploy/start_desktop.sh\""
echo "自动启动依赖桌面登录会话，不使用系统级无屏 Web 服务。"
