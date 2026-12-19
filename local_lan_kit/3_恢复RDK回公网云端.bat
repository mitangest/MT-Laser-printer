@echo off
chcp 65001 >nul
setlocal
set "KIT_DIR=%~dp0"
set "RUNTIME_DIR=D:\MT-Laser-Local-Runtime"

echo ====================================================================
echo   将 RDK X5 一键还原回公网云端模式（从 cloud_relay.cloud_backup.json 恢复）
echo ====================================================================
echo.
set /p RDK_IP=若已知 RDK 的 IP 可直接输入（直接按回车将自动扫描探测）: 
if "%RDK_IP%"=="" (
    python "%KIT_DIR%rdk_switch_mode.py" cloud --runtime-dir "%RUNTIME_DIR%"
) else (
    python "%KIT_DIR%rdk_switch_mode.py" cloud --runtime-dir "%RUNTIME_DIR%" --rdk-ip "%RDK_IP%"
)
echo.
pause
