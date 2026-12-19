@echo off
chcp 65001 >nul
setlocal
set "KIT_DIR=%~dp0"
set "RUNTIME_DIR=D:\MT-Laser-Local-Runtime"

echo ====================================================================
echo   MT-Laser 赛后一键停止、恢复电脑网络与彻底清理
echo ====================================================================
echo.

echo [1/4] 正在停止本地全栈服务进程...
powershell -NoProfile -Command "$stopped=@(); $p='%RUNTIME_DIR%\runtime_state.json'; if (Test-Path $p) { try { $j=Get-Content $p -Raw -Encoding UTF8 | ConvertFrom-Json; if ($j.pid) { Stop-Process -Id $j.pid -Force -ErrorAction SilentlyContinue; $stopped += $j.pid } } catch {}; Remove-Item $p -Force -ErrorAction SilentlyContinue }; Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -like '*run_local_hub.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $stopped += $_.ProcessId }; if ($stopped.Count -gt 0) { Start-Sleep -Milliseconds 400; Write-Output ('已停止本地服务 PID=' + (($stopped | Select-Object -Unique) -join ',')) } else { Write-Output '当前无运行中的本地全栈服务。' }"
echo.

echo [2/4] 正在关闭移动热点并还原电脑原有热点配置...
powershell -NoProfile -ExecutionPolicy Bypass -File "%KIT_DIR%hotspot_ctrl.ps1" -Action stop -RuntimeDir "%RUNTIME_DIR%"
echo.

echo [3/4] 正在删除所有 MT-Laser-LAN-Temp-* 临时防火墙规则...
powershell -NoProfile -ExecutionPolicy Bypass -File "%KIT_DIR%firewall_ctrl.ps1" -Action remove
echo.

echo [4/4] 隔离运行数据目录位于：%RUNTIME_DIR%
set /p CLEAN_DATA=是否彻底删除整个隔离运行数据目录（包含本地测试库/日志/密钥）？输入 Y 删除，直接回车保留以便下次复用: 
if /I "%CLEAN_DATA%"=="Y" (
    if exist "%RUNTIME_DIR%" (
        rmdir /s /q "%RUNTIME_DIR%"
        echo [已清理] 隔离目录 %RUNTIME_DIR% 已彻底删除，电脑已 100%% 恢复赛前原状！
    )
) else (
    echo [已保留] 隔离目录 %RUNTIME_DIR% 已保留（随时手动删除该目录即可零残留清空）。
)
echo.
pause
