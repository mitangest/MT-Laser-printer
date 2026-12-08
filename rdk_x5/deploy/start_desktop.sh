#!/usr/bin/env bash
# RDK X5 BLE 桌面控制窗口启动脚本
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export DISPLAY="${DISPLAY:-:0}"

if [ "${1:-}" = "--autostart-delay" ]; then
    shift
    sleep 3
fi

exec /usr/bin/python3 "${APP_DIR}/launch_desktop.py" "$@"
