#!/usr/bin/env bash
# MT-Laser-printer 亚博 RDK X5 局域网 Web 控制台一键部署脚本
# 功能：
#   1. 同步最新后端与增强版局域网 Web 页面到 /opt/mt-laser-rdkx5-ble（不动桌面端快捷方式/客户端）
#   2. 配置 Avahi mDNS 服务声明，使同局域网设备可通过主机名 .local 与 IPv4 直接访问
#   3. 若启用了 ufw 防火墙，自动放行 TCP 监听端口（默认 8080）
#   4. 重启 mt-laser-rdkx5-ble.service 并输出全部可访问的局域网 URL
set -euo pipefail

APP_DIR="/opt/mt-laser-rdkx5-ble"
SERVICE_NAME="mt-laser-rdkx5-ble"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="${SUDO_USER:-sunrise}"
HTTP_PORT="8080"
SET_MDNS_ALIAS=0

while [ $# -gt 0 ]; do
    case "$1" in
        --port)           HTTP_PORT="${2:-8080}"; shift 2 ;;
        --set-hostname)   SET_MDNS_ALIAS=1; shift ;;
        *) echo "用法: sudo bash deploy/setup_lan_web.sh [--port 8080] [--set-hostname]"; exit 1 ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "请使用 sudo 运行: sudo bash deploy/setup_lan_web.sh [--port 8080] [--set-hostname]"
    exit 1
fi

echo "=== MT-Laser-printer RDK X5 局域网 Web 控制台一键部署 ==="
echo "源码目录: ${SRC_DIR}"
echo "安装目录: ${APP_DIR}"
echo "监听端口: 0.0.0.0:${HTTP_PORT}"

# 1. 确保 BlueZ 与 bleak 就绪
echo "[1/5] 检查 BlueZ 与 Python bleak..."
systemctl enable --now bluetooth || true
usermod -aG bluetooth "${RUN_USER}" || true
if ! python3 -c "import bleak" 2>/dev/null; then
    apt-get update -qq && apt-get install -y python3-bleak 2>/dev/null || pip3 install --break-system-packages bleak || pip3 install bleak
fi

# 2. 同步最新后端与 Web 静态资源
echo "[2/5] 同步最新 Web 控制台与后端模块至 ${APP_DIR}..."
mkdir -p "${APP_DIR}/deploy"
cp -r "${SRC_DIR}/mt_laser_ble" "${SRC_DIR}/web" "${SRC_DIR}/run.py" "${SRC_DIR}/launch_desktop.py" "${SRC_DIR}/flash_stm32_ble.py" "${SRC_DIR}/requirements.txt" "${APP_DIR}/"
cp "${SRC_DIR}/deploy/start_desktop.sh" "${SRC_DIR}/deploy/MT-Laser-printer-BLE.desktop" "${APP_DIR}/deploy/"
chown -R "${RUN_USER}:bluetooth" "${APP_DIR}"
chmod +x "${APP_DIR}/run.py" "${APP_DIR}/launch_desktop.py" "${APP_DIR}/flash_stm32_ble.py" "${APP_DIR}/deploy/start_desktop.sh"

# 3. 配置 Avahi mDNS 局域网服务发现
echo "[3/5] 配置 Avahi mDNS 局域网服务广播..."
if ! command -v avahi-daemon >/dev/null 2>&1; then
    apt-get update -qq && apt-get install -y avahi-daemon avahi-utils 2>/dev/null || true
fi
if [ "${SET_MDNS_ALIAS}" -eq 1 ] && command -v hostnamectl >/dev/null 2>&1; then
    hostnamectl set-hostname mt-laser || true
    echo "已将主机名设置为 mt-laser（局域网 mDNS: http://mt-laser.local:${HTTP_PORT}）"
fi
if [ -d /etc/avahi/services ]; then
    cat > /etc/avahi/services/mt-laser-web.service <<EOF
<?xml version="1.0" standalone='no'?>
<!DOCTYPE service-group SYSTEM "avahi-service.dtd">
<service-group>
  <name replace-wildcards="yes">MT-Laser-printer Web Console on %h</name>
  <service>
    <type>_http._tcp</type>
    <port>${HTTP_PORT}</port>
    <txt-record>path=/</txt-record>
    <txt-record>app=mt-laser-rdkx5-ble</txt-record>
  </service>
</service-group>
EOF
    systemctl enable --now avahi-daemon 2>/dev/null || true
    systemctl reload-or-restart avahi-daemon 2>/dev/null || true
fi

# 4. 如启用 ufw 防火墙则自动放行端口
echo "[4/5] 检查防火墙放行端口 ${HTTP_PORT}/tcp..."
if command -v ufw >/dev/null 2>&1; then
    if ufw status 2>/dev/null | grep -qi "Status: active"; then
        ufw allow "${HTTP_PORT}/tcp" comment "MT-Laser-printer LAN Web" || true
        echo "已放行 ufw 端口 ${HTTP_PORT}/tcp"
    fi
fi

# 5. 安装/刷新 systemd 服务并立即重启生效
echo "[5/5] 刷新并启动 ${SERVICE_NAME}.service..."
sed "s/^User=.*/User=${RUN_USER}/" "${SRC_DIR}/deploy/mt-laser-rdkx5-ble.service" > "/etc/systemd/system/${SERVICE_NAME}.service"
if [ "${HTTP_PORT}" != "8080" ]; then
    sed -i "s/--http-port 8080/--http-port ${HTTP_PORT}/" "/etc/systemd/system/${SERVICE_NAME}.service"
fi
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service"
systemctl restart "${SERVICE_NAME}.service"

sleep 1
echo ""
echo "=== 局域网 Web 控制台部署完成 ==="
systemctl --no-pager --full status "${SERVICE_NAME}.service" | head -n 14 || true
echo ""
echo "同局域网电脑/手机可通过以下地址访问（网页内也提供手机离线扫码二维码）："
for ip in $(hostname -I 2>/dev/null); do
    case "${ip}" in
        *:*) continue ;;
        127.*) continue ;;
        *) echo "  - http://${ip}:${HTTP_PORT}" ;;
    esac
done
HOST_SHORT="$(hostname -s 2>/dev/null || echo mt-laser)"
echo "  - http://${HOST_SHORT}.local:${HTTP_PORT}  (mDNS)"
echo ""
echo "提示：RDK X5 本地桌面上位机保持原样，可随时与局域网浏览器并行连接。"
