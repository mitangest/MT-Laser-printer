#!/usr/bin/env bash
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${APP_DIR}/.venv/bin/python"
if [ ! -x "$PYTHON" ]; then PYTHON=python3; fi

WAIT_DESKTOP=0
PASS_ARGS=()
for arg in "$@"; do
    if [ "$arg" = "--wait-desktop" ]; then
        WAIT_DESKTOP=1
    else
        PASS_ARGS+=("$arg")
    fi
done

if [ "$WAIT_DESKTOP" -eq 1 ]; then
    LOG_FILE="${HOME}/.cache/mt-laser-autostart.log"
    mkdir -p "${HOME}/.cache"
    exec >>"$LOG_FILE" 2>&1
    echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] autostart begin (DISPLAY=${DISPLAY:-<unset>}) ==="
    # 开机自启时等待本地桌面会话与窗口管理器（如 xfwm4）就绪，避免全屏窗口被后起的桌面面板遮挡
    for _ in $(seq 1 30); do
        if [ -S /tmp/.X11-unix/X0 ] && pgrep -u "$(id -u)" -x "xfwm4|xfce4-panel|gnome-shell|lxqt-session|weston|sway" >/dev/null 2>&1; then
            break
        fi
        sleep 0.3
    done
    sleep 0.4
    # 最多重试 5 次启动托管服务，平滑度过刚登录时 systemd --user 总线或 Xauthority 初始化窗口
    for attempt in 1 2 3 4 5; do
        if "$PYTHON" "$APP_DIR/device.py" start "${PASS_ARGS[@]}"; then
            echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] autostart succeeded on attempt ${attempt} ==="
            exit 0
        fi
        echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] autostart attempt ${attempt} failed, retrying... ==="
        sleep 2
    done
    echo "=== [$(date '+%Y-%m-%d %H:%M:%S')] autostart exhausted retries ==="
    exit 1
fi

exec "$PYTHON" "$APP_DIR/device.py" start "${PASS_ARGS[@]}"
