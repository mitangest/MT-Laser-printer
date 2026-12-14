<#
.SYNOPSIS
    使用 PyInstaller 将 MT-Laser Studio PC 客户端打包为 Windows 单文件可执行程序。
.DESCRIPTION
    自动将仓库内共享的 rdk_x5/mt_laser_device/mt_job.py 协议与多边形围栏校验库纳入打包路径，
    产物输出至 pc_client\dist\MT-Laser-Studio.exe。
#>
param(
    [switch]$OneDir,
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"

$PcDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $PcDir
$RdkDir = Join-Path $RepoRoot "rdk_x5"
$EntryScript = Join-Path $PcDir "main.py"
$DistDir = Join-Path $PcDir "dist"
$BuildDir = Join-Path $PcDir "build"

Write-Host "[MT-Laser Studio] 仓库根目录: $RepoRoot" -ForegroundColor Cyan
Write-Host "[MT-Laser Studio] 检查 PyInstaller..." -ForegroundColor Cyan

& $PythonExe -m PyInstaller --version | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "未检测到 PyInstaller，请先执行: $PythonExe -m pip install pyinstaller"
}

$ModeArg = if ($OneDir) { "--onedir" } else { "--onefile" }

$ArgsList = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    $ModeArg,
    "--windowed",
    "--name", "MT-Laser-Studio",
    "--distpath", $DistDir,
    "--workpath", $BuildDir,
    "--specpath", $BuildDir,
    "--paths", $RepoRoot,
    "--paths", $RdkDir,
    "--hidden-import", "mt_laser_device.mt_job",
    "--hidden-import", "zeroconf",
    "--hidden-import", "zeroconf._utils.ipaddress",
    "--hidden-import", "aiohttp",
    $EntryScript
)

Write-Host "[MT-Laser Studio] 开始构建 Windows 可执行程序..." -ForegroundColor Green
& $PythonExe @ArgsList
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller 构建失败，退出码 $LASTEXITCODE"
}

Write-Host "[MT-Laser Studio] 构建完成，输出目录: $DistDir" -ForegroundColor Green
