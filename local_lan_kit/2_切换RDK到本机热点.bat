@echo off
chcp 65001 >nul
setlocal
set "KIT_DIR=%~dp0"
set "RUNTIME_DIR=D:\MT-Laser-Local-Runtime"

echo ====================================================================
echo   将 RDK X5 一键切换至连接本机热点全栈（自动备份原始公网配置）
echo ====================================================================
echo 请确保 RDK X5 已接入笔记本热点（默认 SSID 见 D:\MT-Laser-Local-Runtime\config\local_secrets.json）
echo.
set /p RDK_IP=若已知 RDK 的 IP 可直接输入（直接按回车将自动扫描探测）: 
if "%RDK_IP%"=="" (
    python "%KIT_DIR%rdk_switch_mode.py" lan --runtime-dir "%RUNTIME_DIR%"
) else (
    python "%KIT_DIR%rdk_switch_mode.py" lan --runtime-dir "%RUNTIME_DIR%" --rdk-ip "%RDK_IP%"
)
echo.
pause
