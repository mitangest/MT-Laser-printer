<#
.SYNOPSIS
    MT-Laser 赛场无线移动热点控制器（纯 Windows 原生 WinRT API，支持无外网离线建局域网，退出自动还原原热点配置）
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File hotspot_ctrl.ps1 -Action start -RuntimeDir "D:\MT-Laser-Local-Runtime"
    powershell -ExecutionPolicy Bypass -File hotspot_ctrl.ps1 -Action stop  -RuntimeDir "D:\MT-Laser-Local-Runtime"
    powershell -ExecutionPolicy Bypass -File hotspot_ctrl.ps1 -Action status
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('start', 'stop', 'status')]
    [string]$Action,

    [string]$RuntimeDir = 'D:\MT-Laser-Local-Runtime',
    [string]$Ssid = '',
    [string]$Passphrase = '',
    [ValidateSet('Auto', '2.4GHz', '5GHz')]
    [string]$Band = 'Auto'
)

$ErrorActionPreference = 'Stop'

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType=WindowsRuntime]
$null = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime]
$null = [Windows.Networking.NetworkOperators.TetheringWiFiBand, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
$asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
})[0]

function Await-WinRtOp($WinRtOp, [Type]$ResultType) {
    $task = $asTaskGeneric.MakeGenericMethod($ResultType).Invoke($null, @($WinRtOp))
    $task.Wait() | Out-Null
    return $task.Result
}

function Await-WinRtAction($WinRtAct) {
    $task = $asTaskAction.Invoke($null, @($WinRtAct))
    $task.Wait() | Out-Null
}

function Get-TetheringManager {
    $prof = [Windows.Networking.Connectivity.NetworkInformation]::GetInternetConnectionProfile()
    if ($null -ne $prof) {
        $cap = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::GetTetheringCapabilityFromConnectionProfile($prof)
        if ($cap -eq 'Enabled') {
            return [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($prof)
        }
    }
    # 完全断外网兜底：优先选取 WSL 虚拟网卡或任意具备热点能力的本地连接配置，离线也能点亮移动热点
    $all = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles()
    foreach ($p in $all) {
        $cap = [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::GetTetheringCapabilityFromConnectionProfile($p)
        if ($cap -eq 'Enabled') {
            return [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager]::CreateFromConnectionProfile($p)
        }
    }
    throw "未找到可用于开启移动热点的网卡配置，请检查无线网卡已启用。"
}

function Resolve-HotspotCreds {
    $secPath = Join-Path $RuntimeDir 'config\local_secrets.json'
    $outSsid = if ($Ssid) { $Ssid } else { 'MT-Laser-LAN' }
    $outPass = if ($Passphrase) { $Passphrase } else { 'mtlaser2026' }
    if ((Test-Path $secPath) -and (-not $Ssid -or -not $Passphrase)) {
        try {
            $sec = Get-Content $secPath -Raw -Encoding UTF8 | ConvertFrom-Json
            if (-not $Ssid -and $sec.hotspot_ssid) { $outSsid = [string]$sec.hotspot_ssid }
            if (-not $Passphrase -and $sec.hotspot_pass) { $outPass = [string]$sec.hotspot_pass }
        } catch {}
    }
    return @{ Ssid = $outSsid; Pass = $outPass }
}

$cfgDir = Join-Path $RuntimeDir 'config'
$backupPath = Join-Path $cfgDir 'hotspot_backup.json'
$tm = Get-TetheringManager

if ($Action -eq 'status') {
    $cfg = $tm.GetCurrentAccessPointConfiguration()
    $hpIp = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '192.168.137.*' } | Select-Object -First 1 -ExpandProperty IPAddress)
    Write-Output ("State=" + $tm.TetheringOperationalState)
    Write-Output ("SSID=" + $cfg.Ssid)
    Write-Output ("Band=" + $cfg.Band)
    Write-Output ("Clients=" + $tm.ClientCount + "/" + $tm.MaxClientCount)
    Write-Output ("HotspotIP=" + $(if ($hpIp) { $hpIp } else { 'none' }))
    exit 0
}

if ($Action -eq 'start') {
    New-Item -ItemType Directory -Force -Path $cfgDir | Out-Null
    $curCfg = $tm.GetCurrentAccessPointConfiguration()
    # 首次启动时备份电脑原有热点配置，赛后 stop 时原样恢复
    if (-not (Test-Path $backupPath)) {
        $bak = @{
            ssid = [string]$curCfg.Ssid
            passphrase = [string]$curCfg.Passphrase
            band = [string]$curCfg.Band
            was_on = ($tm.TetheringOperationalState -eq 'On')
        }
        $bak | ConvertTo-Json | Set-Content -Path $backupPath -Encoding UTF8
    }

    $creds = Resolve-HotspotCreds
    if ($tm.TetheringOperationalState -eq 'On' -and ($curCfg.Ssid -ne $creds.Ssid -or $curCfg.Passphrase -ne $creds.Pass)) {
        $null = Await-WinRtOp ($tm.StopTetheringAsync()) ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult])
        Start-Sleep -Milliseconds 800
    }

    $newCfg = $tm.GetCurrentAccessPointConfiguration()
    $newCfg.Ssid = $creds.Ssid
    $newCfg.Passphrase = $creds.Pass
    $bandEnum = switch ($Band) {
        '2.4GHz' { [Windows.Networking.NetworkOperators.TetheringWiFiBand]::TwoPointFourGigahertz }
        '5GHz'   { [Windows.Networking.NetworkOperators.TetheringWiFiBand]::FiveGigahertz }
        default  { [Windows.Networking.NetworkOperators.TetheringWiFiBand]::Auto }
    }
    try {
        $newCfg.Band = $bandEnum
    } catch {}
    Await-WinRtAction ($tm.ConfigureAccessPointAsync($newCfg))

    if ($tm.TetheringOperationalState -ne 'On') {
        $res = Await-WinRtOp ($tm.StartTetheringAsync()) ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult])
        if ($res.Status -ne 'Success') {
            throw ("启动移动热点失败：" + $res.Status + " / " + $res.AdditionalErrorMessage)
        }
    }

    # 等待移动热点接口分配出 192.168.137.1
    $hpIp = ''
    for ($i = 0; $i -lt 15; $i++) {
        $hpIp = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '192.168.137.*' } | Select-Object -First 1 -ExpandProperty IPAddress)
        if ($hpIp) { break }
        Start-Sleep -Milliseconds 400
    }
    Write-Output ("[HOTSPOT OK] SSID=" + $creds.Ssid + " | Pass=" + $creds.Pass + " | IP=" + $(if ($hpIp) { $hpIp } else { '192.168.137.1' }))
    exit 0
}

if ($Action -eq 'stop') {
    if ($tm.TetheringOperationalState -eq 'On') {
        $res = Await-WinRtOp ($tm.StopTetheringAsync()) ([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult])
        Write-Output ("[HOTSPOT STOPPED] Status=" + $res.Status)
    } else {
        Write-Output "[HOTSPOT] 原本即为关闭状态"
    }

    if (Test-Path $backupPath) {
        try {
            $bak = Get-Content $backupPath -Raw -Encoding UTF8 | ConvertFrom-Json
            $restoreCfg = $tm.GetCurrentAccessPointConfiguration()
            if ($bak.ssid) { $restoreCfg.Ssid = [string]$bak.ssid }
            if ($bak.passphrase) { $restoreCfg.Passphrase = [string]$bak.passphrase }
            if ($bak.band) {
                try { $restoreCfg.Band = [Windows.Networking.NetworkOperators.TetheringWiFiBand]::($bak.band) } catch {}
            }
            Await-WinRtAction ($tm.ConfigureAccessPointAsync($restoreCfg))
            Remove-Item $backupPath -Force -ErrorAction SilentlyContinue
            Write-Output ("[HOTSPOT RESTORED] 已恢复电脑原有热点名称：" + $bak.ssid)
        } catch {
            Write-Output ("[WARN] 还原原热点配置失败：" + $_.Exception.Message)
        }
    }
    exit 0
}
