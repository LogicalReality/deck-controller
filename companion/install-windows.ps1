#Requires -Version 5.1
<#
.SYNOPSIS
    Installs the Windows Cemu Wii U GamePad companion for Deck Controller.
.DESCRIPTION
    Creates a local Python virtual environment (.venv), installs Windows capture/OpenCV
    dependencies, configures Windows Firewall rules (TCP 17893 & UDP 17894), optionally
    saves your Steam Deck IPv4, and creates a Start Menu shortcut.
    Does NOT touch the windows/ folder or DeckControllerCoverSync.
.PARAMETER DeckIP
    Optional Steam Deck IPv4 address or hostname (leave blank for automatic LAN discovery).
.PARAMETER Port
    Local H.264 HTTP stream port (default: 17893).
.PARAMETER TouchPort
    Local UDP touch listener port (default: 17894).
.PARAMETER DesktopShortcut
    Also create a Desktop shortcut in addition to the Start Menu shortcut.
#>
param(
    [string]$DeckIP = "",
    [int]$Port = 17893,
    [int]$TouchPort = 17894,
    [switch]$DesktopShortcut
)

$ErrorActionPreference = "Stop"

$CompanionDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $CompanionDir
$VenvDir = Join-Path $RepoRoot ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$ReqFile = Join-Path $CompanionDir "requirements-windows.txt"
$ScriptFile = Join-Path $CompanionDir "cemu_gamepad.py"

Write-Host ""
Write-Host "=== Deck Controller - Cemu Wii U GamePad Installer (Windows) ===" -ForegroundColor Cyan
Write-Host ""

# 1. Locate Python 3.10+
$pyExe = $null
$pyArgsPrefix = @()
if (Get-Command py -ErrorAction SilentlyContinue) {
    $verCheck = & py -3 -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
    if ($LASTEXITCODE -eq 0 -and $verCheck) {
        $pyExe = "py"
        $pyArgsPrefix = @("-3")
    }
}
if (-not $pyExe -and (Get-Command python -ErrorAction SilentlyContinue)) {
    $verCheck = & python -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
    if ($LASTEXITCODE -eq 0 -and $verCheck) {
        $pyExe = "python"
        $pyArgsPrefix = @()
    }
}
if (-not $pyExe) {
    Write-Error "Python 3.10+ was not found in PATH. Install Python from python.org or run 'winget install Python.Python.3.12', then re-run this installer."
    exit 1
}

$pyOk = & $pyExe @pyArgsPrefix -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Error "Python 3.10 or newer is required (detected $verCheck). Install Python 3.12 with 'winget install Python.Python.3.12'."
    exit 1
}
Write-Host "[OK] Found Python $verCheck" -ForegroundColor Green

# 2. Create virtual environment & install dependencies
if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host "[*] Creating virtual environment in $VenvDir..." -ForegroundColor Cyan
    & $pyExe @pyArgsPrefix -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to create Python virtual environment."
        exit 1
    }
} else {
    Write-Host "[OK] Using existing virtual environment: $VenvDir" -ForegroundColor Green
}

Write-Host "[*] Installing Windows dependencies (windows-capture, opencv-python-headless, numpy, av, sounddevice)..." -ForegroundColor Cyan
& $VenvPython -m pip install --upgrade pip --quiet
& $VenvPython -m pip install -r $ReqFile
if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to install Python dependencies from $ReqFile."
    exit 1
}
Write-Host "[OK] Python dependencies installed." -ForegroundColor Green

# 3. Save optional Steam Deck IP
if ($DeckIP.Trim()) {
    $cfgDir = Join-Path $env:APPDATA "DeckController"
    New-Item -ItemType Directory -Force -Path $cfgDir | Out-Null
    $cfgFile = Join-Path $cfgDir "companion.json"
    @{ deck_ip = $DeckIP.Trim() } | ConvertTo-Json | Set-Content -Encoding UTF8 -LiteralPath $cfgFile
    Write-Host "[OK] Saved Steam Deck IP: $($DeckIP.Trim())" -ForegroundColor Green
} else {
    Write-Host "[OK] Automatic LAN discovery enabled (will find Steam Deck on :17892)." -ForegroundColor Cyan
}

# 4. Configure Windows Firewall rules (TCP $Port & UDP $TouchPort)
$streamRuleName = "Deck Controller Cemu Stream (TCP $Port)"
$touchRuleName = "Deck Controller Cemu Touch (UDP $TouchPort)"

$fwCmd = @"
`$ErrorActionPreference = 'Stop'
Get-NetFirewallRule -DisplayName 'Deck Controller Cemu*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule
New-NetFirewallRule -DisplayName '$streamRuleName' -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow | Out-Null
New-NetFirewallRule -DisplayName '$touchRuleName' -Direction Inbound -Protocol UDP -LocalPort $TouchPort -Action Allow | Out-Null
"@

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)

$hasStreamRule = $null -ne (Get-NetFirewallRule -DisplayName $streamRuleName -ErrorAction SilentlyContinue)
$hasTouchRule = $null -ne (Get-NetFirewallRule -DisplayName $touchRuleName -ErrorAction SilentlyContinue)

if ($hasStreamRule -and $hasTouchRule) {
    Write-Host "[OK] Windows Firewall rules already configured (TCP $Port, UDP $TouchPort)." -ForegroundColor Green
} elseif ($isAdmin) {
    Invoke-Expression $fwCmd
    Write-Host "[OK] Windows Firewall rules configured (TCP $Port, UDP $TouchPort)." -ForegroundColor Green
} else {
    Write-Host "[*] Requesting Administrator permission to open Windows Firewall ports TCP $Port and UDP $TouchPort..." -ForegroundColor Yellow
    try {
        $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($fwCmd))
        $proc = Start-Process powershell.exe -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", $encoded) -Verb RunAs -Wait -PassThru
        if ($proc.ExitCode -eq 0) {
            Write-Host "[OK] Windows Firewall rules configured (TCP $Port, UDP $TouchPort)." -ForegroundColor Green
        } else {
            Write-Host "[!] Firewall configuration exited with code $($proc.ExitCode). You can add rules manually as Administrator." -ForegroundColor Yellow
        }
    } catch {
        Write-Host "[!] UAC prompt canceled. If the Steam Deck cannot connect, run as Administrator:" -ForegroundColor Yellow
        Write-Host "    New-NetFirewallRule -DisplayName '$streamRuleName' -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow" -ForegroundColor DarkYellow
        Write-Host "    New-NetFirewallRule -DisplayName '$touchRuleName' -Direction Inbound -Protocol UDP -LocalPort $TouchPort -Action Allow" -ForegroundColor DarkYellow
    }
}

# 5. Create Start Menu shortcut (and optional Desktop shortcut)
$extraArgs = ""
if ($Port -ne 17893) { $extraArgs += " --port $Port" }
if ($TouchPort -ne 17894) { $extraArgs += " --touch-port $TouchPort" }
$shortcutArgs = "`"$ScriptFile`"$extraArgs"
$shortcutName = "Cemu Wii U GamePad (Deck Controller).lnk"

try {
    $shell = New-Object -ComObject WScript.Shell
    $startMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
    $startMenuLnk = Join-Path $startMenuDir $shortcutName
    $sc = $shell.CreateShortcut($startMenuLnk)
    $sc.TargetPath = $VenvPython
    $sc.Arguments = $shortcutArgs
    $sc.WorkingDirectory = $RepoRoot
    $sc.Description = "Stream Cemu Wii U GamePad window to Steam Deck with touch & DSU gyro"
    $sc.Save()
    Write-Host "[OK] Created Start Menu shortcut: Cemu Wii U GamePad (Deck Controller)" -ForegroundColor Green

    if ($DesktopShortcut) {
        $desktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) $shortcutName
        $dsc = $shell.CreateShortcut($desktopLnk)
        $dsc.TargetPath = $VenvPython
        $dsc.Arguments = $shortcutArgs
        $dsc.WorkingDirectory = $RepoRoot
        $dsc.Description = "Stream Cemu Wii U GamePad window to Steam Deck with touch & DSU gyro"
        $dsc.Save()
        Write-Host "[OK] Created Desktop shortcut." -ForegroundColor Green
    }
} catch {
    Write-Host "[!] Could not create Windows shortcut: $_" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "Installation complete!" -ForegroundColor Green
Write-Host "  Run from Start Menu : Cemu Wii U GamePad (Deck Controller)" -ForegroundColor White
Write-Host "  Or from PowerShell  : .\.venv\Scripts\python.exe .\companion\cemu_gamepad.py" -ForegroundColor White
Write-Host "  To uninstall        : powershell -ExecutionPolicy Bypass -File .\companion\uninstall-windows.ps1" -ForegroundColor DarkGray
Write-Host ""
