#Requires -Version 5.1
<#
.SYNOPSIS
    Cleanly removes the Windows Cemu Wii U GamePad companion environment, shortcuts, config, and firewall rules.
    Does NOT touch the windows/ folder, DeckControllerCoverSync, or the Steam Deck installation.
#>
$ErrorActionPreference = "SilentlyContinue"

$CompanionDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $CompanionDir

Write-Host "[Deck Controller] Cleaning up Cemu GamePad Windows companion..." -ForegroundColor Cyan

# 1. Stop any running cemu_gamepad.py processes
$procs = Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
    Where-Object { $_.CommandLine -like "*cemu_gamepad.py*" }
foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force
    Write-Host "  - Stopped cemu_gamepad.py (PID $($p.ProcessId))" -ForegroundColor DarkGray
}

# 2. Remove Windows Firewall rules (elevates via UAC if needed)
$rules = Get-NetFirewallRule -DisplayName "Deck Controller Cemu*"
if ($rules) {
    $isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator
    )
    if ($isAdmin) {
        $rules | Remove-NetFirewallRule
        Write-Host "  - Removed Windows Firewall rules (Deck Controller Cemu*)" -ForegroundColor Green
    } else {
        Write-Host "  [*] Requesting Administrator permission to remove Windows Firewall rules..." -ForegroundColor Yellow
        $rmCmd = "Get-NetFirewallRule -DisplayName 'Deck Controller Cemu*' -ErrorAction SilentlyContinue | Remove-NetFirewallRule"
        try {
            $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($rmCmd))
            $proc = Start-Process powershell.exe -ArgumentList @("-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", $encoded) -Verb RunAs -Wait -PassThru
            if ($proc.ExitCode -eq 0) {
                Write-Host "  - Removed Windows Firewall rules (Deck Controller Cemu*)" -ForegroundColor Green
            } else {
                Write-Host "  [!] Could not remove firewall rules automatically (exit $($proc.ExitCode))." -ForegroundColor Yellow
            }
        } catch {
            Write-Host "  [!] UAC canceled: firewall rules left in place. Remove manually as Admin with:" -ForegroundColor Yellow
            Write-Host "      Remove-NetFirewallRule -DisplayName 'Deck Controller Cemu*'" -ForegroundColor DarkYellow
        }
    }
} else {
    Write-Host "  - No Windows Firewall rules found to remove" -ForegroundColor DarkGray
}

# 3. Remove Start Menu & Desktop shortcuts
$shortcutName = "Cemu Wii U GamePad (Deck Controller).lnk"
foreach ($lnkPath in @(
    (Join-Path (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs") $shortcutName),
    (Join-Path ([Environment]::GetFolderPath("Desktop")) $shortcutName)
)) {
    if ($lnkPath -and (Test-Path -LiteralPath $lnkPath)) {
        Remove-Item -LiteralPath $lnkPath -Force
        Write-Host "  - Removed shortcut: $lnkPath" -ForegroundColor Green
    }
}

# 4. Remove virtual environments (.venv in repo root or companion/)
foreach ($venvPath in @(
    (Join-Path $RepoRoot ".venv"),
    (Join-Path $CompanionDir ".venv")
)) {
    if (Test-Path -LiteralPath $venvPath) {
        Remove-Item -LiteralPath $venvPath -Recurse -Force
        Write-Host "  - Removed virtual environment: $venvPath" -ForegroundColor Green
    }
}

# 5. Remove saved companion configuration (%APPDATA%\DeckController\companion.json)
if ($env:APPDATA) {
    $cfgDir = Join-Path $env:APPDATA "DeckController"
    $cfgFile = Join-Path $cfgDir "companion.json"
    if (Test-Path -LiteralPath $cfgFile) {
        Remove-Item -LiteralPath $cfgFile -Force
        Write-Host "  - Removed saved config: $cfgFile" -ForegroundColor Green
    }
    if ((Test-Path -LiteralPath $cfgDir) -and -not (Get-ChildItem -LiteralPath $cfgDir -Force)) {
        Remove-Item -LiteralPath $cfgDir -Force
    }
}

# 6. Clean Python __pycache__ directories inside companion/
Get-ChildItem -LiteralPath $CompanionDir -Directory -Recurse -Filter "__pycache__" | ForEach-Object {
    Remove-Item -LiteralPath $_.FullName -Recurse -Force
}

Write-Host "[OK] Cemu GamePad Windows companion cleaned up." -ForegroundColor Green
