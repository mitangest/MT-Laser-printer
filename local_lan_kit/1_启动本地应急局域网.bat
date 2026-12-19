@echo off
chcp 65001 >nul
setlocal
set "KIT_DIR=%~dp0"
set "RUNTIME_DIR=D:\MT-Laser-Local-Runtime"

echo ====================================================================
echo   MT-Laser 赛场纯局域网应急全栈 — 一键启动
echo   隔离运行目录：%RUNTIME_DIR%
echo ====================================================================
echo.

echo [1/3] 正在通过本机无线网卡开启移动热点（支持无外网，退出时自动还原原配置）...
powershell -NoProfile -ExecutionPolicy Bypass -File "%KIT_DIR%hotspot_ctrl.ps1" -Action start -RuntimeDir "%RUNTIME_DIR%"
if errorlevel 1 (
    echo [提示] 热点自动开启失败（可在 Windows 设置 - 网络和 Internet - 移动热点 中手动打开），继续启动本地服务...
)
echo.

echo [2/3] 正在检查临时防火墙放行（TCP 8085 Web/H.264 与 1883 MQTT）...
powershell -NoProfile -ExecutionPolicy Bypass -File "%KIT_DIR%firewall_ctrl.ps1" -Action add -WebPort 8085 -MqttPort 1883
echo.

echo [3/3] 正在启动本地全栈服务器（内置 MQTT Broker + 完整云端 Web 平台）...
start "" /b powershell -NoProfile -WindowStyle Hidden -Command "$p='%RUNTIME_DIR%\runtime_state.json'; $u='http://127.0.0.1:8085/admin.html'; for($i=0;$i -lt 20;$i++){ Start-Sleep -Milliseconds 400; if(Test-Path $p){ try{ $j=Get-Content $p -Raw -Encoding UTF8 | ConvertFrom-Json; if($j.admin_url){ $u=$j.admin_url; break } }catch{} } }; Start-Process $u"
python "%KIT_DIR%run_local_hub.py" --runtime-dir "%RUNTIME_DIR%" --host 0.0.0.0 --port 8085 --mqtt-port 1883

echo.
echo 服务已退出。如需关闭热点与清理防火墙规则，请双击运行「4_停止并一键清理恢复电脑.bat」。
pause
