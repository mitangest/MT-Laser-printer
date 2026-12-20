@echo off
chcp 65001 >nul
setlocal
set "KIT_DIR=%~dp0"
set "RUNTIME_DIR=D:\MT-Laser-Local-Runtime"

echo ====================================================================
echo   将 RDK X5 一键切换至连接本机局域网全栈（支持有线以太网直连 + 无线热点双网）
echo ====================================================================
echo 请确保 RDK X5 已通过有线以太网直连本机（10.42.0.*）或接入本机热点（192.168.137.*）
echo 脚本将自动探测 RDK 地址并下发同网段本机源 IP，同时自动备份原始公网配置。
echo.
set /p RDK_IP=若已知 RDK 的 IP 可直接输入（直接按回车将自动扫描探测）: 
if "%RDK_IP%"=="" (
    python "%KIT_DIR%rdk_switch_mode.py" lan --runtime-dir "%RUNTIME_DIR%"
) else (
    python "%KIT_DIR%rdk_switch_mode.py" lan --runtime-dir "%RUNTIME_DIR%" --rdk-ip "%RDK_IP%"
)
echo.
pause
