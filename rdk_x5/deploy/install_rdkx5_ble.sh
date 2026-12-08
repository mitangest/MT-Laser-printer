#!/usr/bin/env bash
# 亚博 / 地瓜机器人 RDK X5 (Ubuntu 22.04 ARM64) BLE 蓝牙上位机一键安装脚本
# 支持参数：
#   --autostart-ui           登录桌面自动拉起控制窗口
#   --kiosk                  触控屏全屏 Kiosk 模式
#   --rdk-bt-name <NAME>     可选：设置 RDK X5 本机蓝牙别名（配合 ESP32 BLE_RDK_HOST_NAME）
set -euo pipefail

APP_DIR="/opt/mt-laser-rdkx5-ble"
SERVICE_NAME="mt-laser-rdkx5-ble"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-sunrise}"
RUN_HOME="$(eval echo "~${RUN_USER}")"

AUTOSTART_UI=0
KIOSK_MODE=0
RDK_BT_NAME=""

while [ $# -gt 0 ]; do
    case "$1" in
        --autostart-ui) AUTOSTART_UI=1; shift ;;
        --kiosk)        KIOSK_MODE=1; shift ;;
        --rdk-bt-name)  RDK_BT_NAME="${2:-}"; shift 2 ;;
        *) echo "未知参数: $1（可选: --autostart-ui --kiosk --rdk-bt-name <NAME>）"; exit 1 ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "请使用 sudo 运行本脚本: sudo bash deploy/install_rdkx5_ble.sh [--autostart-ui] [--kiosk] [--rdk-bt-name NAME]"
    exit 1
fi

echo "=== MT-Laser-printer RDK X5 BLE 上位机一键安装 ==="
echo "源码目录: ${SRC_DIR}"
echo "安装目录: ${APP_DIR}"
echo "运行用户: ${RUN_USER} (${RUN_HOME})"

# 1. 确保 BlueZ 与蓝牙服务就绪，并将用户加入 bluetooth 组
echo "[1/5] 检查并启用 BlueZ 蓝牙服务..."
systemctl enable --now bluetooth || true
usermod -aG bluetooth "${RUN_USER}" || true
if [ -n "${RDK_BT_NAME}" ] && command -v bluetoothctl >/dev/null 2>&1; then
    bluetoothctl system-alias "${RDK_BT_NAME}" || true
    echo "已设置 RDK X5 本机蓝牙别名: ${RDK_BT_NAME}"
fi

# 2. 确保 bleak 已安装
if ! python3 -c "import bleak" 2>/dev/null; then
    echo "[2/5] 安装 bleak (BlueZ BLE 客户端)..."
    apt-get update -qq && apt-get install -y python3-bleak 2>/dev/null || pip3 install --break-system-packages bleak || pip3 install bleak
else
    echo "[2/5] 已检测到 bleak，跳过安装"
fi

# 3. 同步文件至 /opt/mt-laser-rdkx5-ble
echo "[3/5] 同步文件至 ${APP_DIR}..."
mkdir -p "${APP_DIR}/deploy"
cp -r "${SRC_DIR}/mt_laser_ble" "${SRC_DIR}/web" "${SRC_DIR}/run.py" "${SRC_DIR}/launch_desktop.py" "${SRC_DIR}/flash_stm32_ble.py" "${SRC_DIR}/requirements.txt" "${APP_DIR}/"
cp "${SRC_DIR}/deploy/start_desktop.sh" "${SRC_DIR}/deploy/MT-Laser-printer-BLE.desktop" "${APP_DIR}/deploy/"
chown -R "${RUN_USER}:bluetooth" "${APP_DIR}"
chmod +x "${APP_DIR}/run.py" "${APP_DIR}/launch_desktop.py" "${APP_DIR}/flash_stm32_ble.py" "${APP_DIR}/deploy/start_desktop.sh"

# 4. 安装并启动 systemd 后台服务 + Avahi mDNS 局域网发现
echo "[4/5] 安装并启动 ${SERVICE_NAME}.service..."
sed "s/^User=.*/User=${RUN_USER}/" "${SRC_DIR}/deploy/mt-laser-rdkx5-ble.service" > "/etc/systemd/system/${SERVICE_NAME}.service"
if [ -n "${RDK_BT_NAME}" ]; then
    sed -i "s|^ExecStart=.*|ExecStart=/usr/bin/python3 ${APP_DIR}/run.py --device CoreXY_ESP32_B --rdk-bt-name ${RDK_BT_NAME} --host 0.0.0.0 --http-port 8080|" "/etc/systemd/system/${SERVICE_NAME}.service"
fi
if [ -d /etc/avahi/services ]; then
    cat > /etc/avahi/services/mt-laser-web.service <<'EOF'
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">MT-Laser-printer Web Console on %h</name>
  <service>
    <type>_http._tcp</type>
    <port>8080</port>
    <txt-record>path=/</txt-record>
  </service>
</service-group>
EOF
    systemctl reload-or-restart avahi-daemon 2>/dev/null || true
fi
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qi "Status: active"; then
    ufw allow 8080/tcp comment "MT-Laser-printer LAN Web" || true
fi
systemctl daemon-reload
systemctl enable --now "${SERVICE_NAME}.service"

# 5. 安装桌面快捷方式与可选登录自启
echo "[5/5] 配置 RDK X5 桌面快捷方式..."
EXTRA_FLAGS=""
[ "${KIOSK_MODE}" -eq 1 ] && EXTRA_FLAGS=" --kiosk"
DESKTOP_FILE="${APP_DIR}/deploy/MT-Laser-printer-BLE.desktop"
sed -i "s|^Exec=.*|Exec=${APP_DIR}/deploy/start_desktop.sh${EXTRA_FLAGS}|" "${DESKTOP_FILE}"

APP_MENU_DIR="${RUN_HOME}/.local/share/applications"
mkdir -p "${APP_MENU_DIR}"
cp "${DESKTOP_FILE}" "${APP_MENU_DIR}/MT-Laser-printer-BLE.desktop"
chmod +x "${APP_MENU_DIR}/MT-Laser-printer-BLE.desktop"
chown -R "${RUN_USER}:${RUN_USER}" "${APP_MENU_DIR}"

for ddir in "${RUN_HOME}/Desktop" "${RUN_HOME}/桌面"; do
    if [ -d "${ddir}" ]; then
        cp "${DESKTOP_FILE}" "${ddir}/MT-Laser-printer-BLE.desktop"
        chmod +x "${ddir}/MT-Laser-printer-BLE.desktop"
        chown "${RUN_USER}:${RUN_USER}" "${ddir}/MT-Laser-printer-BLE.desktop"
        su - "${RUN_USER}" -c "gio set '${ddir}/MT-Laser-printer-BLE.desktop' metadata::trusted true" 2>/dev/null || true
        echo "已生成桌面快捷方式: ${ddir}/MT-Laser-printer-BLE.desktop"
    fi
done

if [ "${AUTOSTART_UI}" -eq 1 ]; then
    AUTO_DIR="${RUN_HOME}/.config/autostart"
    mkdir -p "${AUTO_DIR}"
    sed "s|^Exec=.*|Exec=${APP_DIR}/deploy/start_desktop.sh --autostart-delay${EXTRA_FLAGS}|" \
        "${SRC_DIR}/deploy/MT-Laser-printer-BLE.desktop" > "${AUTO_DIR}/MT-Laser-printer-BLE.desktop"
    chmod +x "${AUTO_DIR}/MT-Laser-printer-BLE.desktop"
    chown -R "${RUN_USER}:${RUN_USER}" "${AUTO_DIR}"
    echo "已开启开机进桌面自弹控制窗口: ${AUTO_DIR}/MT-Laser-printer-BLE.desktop"
fi

echo ""
echo "=== 安装完成 ==="
systemctl --no-pager --full status "${SERVICE_NAME}.service" || true
echo "局域网访问: http://$(hostname -I | awk '{print $1}'):8080"
echo "本地桌面窗口: 双击桌面「MT-Laser-printer BLE 控制台」图标，或执行 python3 ${APP_DIR}/launch_desktop.py"
echo "命令行 BLE 刷机: python3 ${APP_DIR}/flash_stm32_ble.py MT-Laser-printer.bin（需先临时停止后台服务）"
