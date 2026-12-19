<#
.SYNOPSIS
    MT-Laser 临时局域网防火墙端口控制器（全部规则带 MT-Laser-LAN-Temp- 前缀，赛后一键彻底清除）
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('add', 'remove', 'status')]
    [string]$Action,

    [int]$WebPort = 8085,
    [int]$MqttPort = 1883
)

$ErrorActionPreference = 'Stop'
$prefix = 'MT-Laser-LAN-Temp-'
$ruleWeb = "${prefix}Web${WebPort}"
$ruleMqtt = "${prefix}Mqtt${MqttPort}"

function Test-IsAdmin {
    return ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator
    )
}

if ($Action -eq 'status') {
    $rules = Get-NetFirewallRule -DisplayName "${prefix}*" -ErrorAction SilentlyContinue
    if ($rules) {
        $rules | Select-Object DisplayName, Enabled, Direction, Action | Format-Table -AutoSize
    } else {
        Write-Output "无 MT-Laser 临时防火墙规则。"
    }
    exit 0
}

if ($Action -eq 'add') {
    $hasWeb = Get-NetFirewallRule -DisplayName $ruleWeb -ErrorAction SilentlyContinue
    $hasMqtt = Get-NetFirewallRule -DisplayName $ruleMqtt -ErrorAction SilentlyContinue
    if ($hasWeb -and $hasMqtt) {
        Write-Output "[FIREWALL OK] 临时端口 $WebPort / $MqttPort 已放行。"
        exit 0
    }
    if (-not (Test-IsAdmin)) {
        Write-Output "[FIREWALL] 请求一次 UAC 管理员确认以临时放行局域网端口 $WebPort 与 $MqttPort..."
        $p = Start-Process powershell -Verb RunAs -Wait -PassThru -ArgumentList @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath,
            '-Action', 'add', '-WebPort', $WebPort, '-MqttPort', $MqttPort
        )
        exit $p.ExitCode
    }
    if (-not $hasWeb) {
        New-NetFirewallRule -DisplayName $ruleWeb -Direction Inbound -Protocol TCP -LocalPort $WebPort -Action Allow -Profile Any | Out-Null
    }
    if (-not $hasMqtt) {
        New-NetFirewallRule -DisplayName $ruleMqtt -Direction Inbound -Protocol TCP -LocalPort $MqttPort -Action Allow -Profile Any | Out-Null
    }
    Write-Output "[FIREWALL ADDED] 已添加临时规则：$ruleWeb, $ruleMqtt"
    exit 0
}

if ($Action -eq 'remove') {
    $rules = Get-NetFirewallRule -DisplayName "${prefix}*" -ErrorAction SilentlyContinue
    if (-not $rules) {
        Write-Output "[FIREWALL CLEAN] 无需清理，当前无临时防火墙规则。"
        exit 0
    }
    if (-not (Test-IsAdmin)) {
        Write-Output "[FIREWALL] 请求一次 UAC 管理员确认以彻底移除临时防火墙规则..."
        $p = Start-Process powershell -Verb RunAs -Wait -PassThru -ArgumentList @(
            '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $PSCommandPath,
            '-Action', 'remove', '-WebPort', $WebPort, '-MqttPort', $MqttPort
        )
        exit $p.ExitCode
    }
    Get-NetFirewallRule -DisplayName "${prefix}*" -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    Write-Output "[FIREWALL REMOVED] 已彻底删除所有 ${prefix}* 临时规则。"
    exit 0
}
