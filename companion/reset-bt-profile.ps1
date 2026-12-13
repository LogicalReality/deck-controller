# Deck Controller - Windows Bluetooth Profile Reset Helper
# Clears stale Windows Bluetooth PnP / HID cache (fixes Code 10 / 0xC0000018)
# when switching controller profiles on the same Steam Deck Bluetooth MAC.
#
# Note: Do NOT toggle Windows Bluetooth OFF/ON after cleaning - Windows 11 has
# a known xinputhid kernel bug where cycling Bluetooth without a full Restart
# leaves Bluetooth XINPUT stuck in Code 10 (0xC0000018). Use a real Windows
# Restart (Start -> Restart, or pass -Reboot) if Code 10 ever appears.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\companion\reset-bt-profile.ps1
#   powershell -ExecutionPolicy Bypass -File .\companion\reset-bt-profile.ps1 -Mac 2C:3B:70:EF:74:7E -Reboot -Force

param(
    [string]$Mac = "",
    [switch]$Reboot,
    [switch]$Force,
    [switch]$Elevated
)

$ErrorActionPreference = "Continue"

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Pause-IfElevated {
    if ($Elevated -and -not $Force) {
        Write-Host ""
        Read-Host "Press Enter to close this window" | Out-Null
    }
}

if (-not (Test-IsAdmin)) {
    Write-Host "[Deck Controller] Requesting Administrator privileges (UAC)..." -ForegroundColor Cyan
    $escapedPath = $PSCommandPath.Replace("'", "''")
    $cmd = "& '$escapedPath' -Elevated"
    if ($Mac) {
        $escapedMac = $Mac.Replace("'", "''")
        $cmd += " -Mac '$escapedMac'"
    }
    if ($Reboot) { $cmd += " -Reboot" }
    if ($Force) { $cmd += " -Force" }
    $argList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $cmd)
    try {
        Start-Process -FilePath "powershell.exe" -ArgumentList $argList -Verb RunAs
    } catch {
        Write-Host "[ERROR] Administrator privileges are required to remove stale Bluetooth PnP nodes." -ForegroundColor Red
        exit 1
    }
    exit 0
}

try {
Write-Host ""
Write-Host "=== Deck Controller - Windows Bluetooth Profile Reset ===" -ForegroundColor Cyan
Write-Host "Removes stale Bluetooth HID / XInput PnP nodes AND cached Windows"
Write-Host "BTHPORT VID/PID/SDP registry data for your Steam Deck without"
Write-Host "touching USB controllers or other Bluetooth accessories."
Write-Host ""

# Known emulated VID/PID pairs exposed by deck-controller profiles
$knownVidPids = @(
    "045E:0B05",  # Steam Deck (Xbox Elite 2)
    "054C:0DF2",  # Steam Deck (DualSense Edge)
    "054C:0CE6",  # Steam Deck (DualSense)
    "28DE:1303",  # Steam Deck (Steam Controller)
    "057E:2009"   # Pro Controller (Switch)
)

$bthDevicesRoot = "HKLM:\SYSTEM\CurrentControlSet\Services\BTHPORT\Parameters\Devices"
$hidBthDevicesRoot = "HKLM:\SYSTEM\CurrentControlSet\Services\HidBth\Parameters\Devices"

function Format-Mac([string]$hex12) {
    $clean = ($hex12 -replace "[^0-9A-Fa-f]", "").ToUpper()
    if ($clean.Length -ne 12) { return $clean }
    return ($clean -replace "(.{2})(?=.)", '$1:')
}

function Decode-BtRegName($rawBytes) {
    if (-not $rawBytes) { return "" }
    try {
        $bytes = [byte[]]$rawBytes
        return ([System.Text.Encoding]::UTF8.GetString($bytes)).TrimEnd([char]0).Trim()
    } catch {
        return ""
    }
}

$allPnp = @(Get-PnpDevice -ErrorAction SilentlyContinue)
$targetMacHex = ""

if ($Mac) {
    $norm = ($Mac -replace "[^0-9A-Fa-f]", "").ToUpper()
    if ($norm.Length -ne 12) {
        Write-Host "[ERROR] Invalid MAC address '$Mac'. Expected 12 hex digits (e.g. 2C:3B:70:EF:74:7E)." -ForegroundColor Red
        Pause-IfElevated
        exit 1
    }
    $targetMacHex = $norm
    Write-Host ("Target MAC (from -Mac): {0}" -f (Format-Mac $targetMacHex)) -ForegroundColor Yellow
} else {
    # Auto-detect candidate Bluetooth MACs from BOTH BTHENUM PnP devices AND BTHPORT\Parameters\Devices registry
    $candidates = @{}

    foreach ($dev in $allPnp) {
        $iid = [string]$dev.InstanceId
        $name = [string]$dev.FriendlyName
        if ($iid -notmatch "^BTHENUM\\") { continue }

        $matched = $false
        if ($name -match "Steam Deck Controller|Steam Deck \(") {
            $matched = $true
        } else {
            foreach ($vp in $knownVidPids) {
                $parts = $vp.Split(":")
                $vid = $parts[0]
                $pidHex = $parts[1]
                if ($iid -match ("VID&[0-9A-F]*" + $vid + "_PID&" + $pidHex)) {
                    $matched = $true
                    break
                }
            }
        }
        if (-not $matched) { continue }

        $macMatch = $null
        if ($iid -match "DEV_([0-9A-Fa-f]{12})") {
            $macMatch = $Matches[1].ToUpper()
        } elseif ($iid -match "BLUETOOTHDEVICE_([0-9A-Fa-f]{12})") {
            $macMatch = $Matches[1].ToUpper()
        } elseif ($iid -match "&([0-9A-Fa-f]{12})(?:_C[0-9A-Fa-f]+)?$") {
            $macMatch = $Matches[1].ToUpper()
        }
        if (-not $macMatch) { continue }

        if (-not $candidates.ContainsKey($macMatch)) {
            $candidates[$macMatch] = New-Object System.Collections.ArrayList
        }
        if ($name -and (-not $candidates[$macMatch].Contains($name))) {
            [void]$candidates[$macMatch].Add($name)
        }
    }

    if (Test-Path $bthDevicesRoot) {
        foreach ($sub in @(Get-ChildItem -Path $bthDevicesRoot -ErrorAction SilentlyContinue)) {
            $leaf = [string]$sub.PSChildName
            if ($leaf -notmatch "^[0-9A-Fa-f]{12}$") { continue }
            $macHex = $leaf.ToUpper()
            $props = Get-ItemProperty -Path $sub.PSPath -ErrorAction SilentlyContinue
            if (-not $props) { continue }

            $regName = Decode-BtRegName $props.Name
            $vpStr = ""
            if ($null -ne $props.VID -and $null -ne $props.PID) {
                $vpStr = ("{0:X4}:{1:X4}" -f [int]$props.VID, [int]$props.PID)
            }

            $matched = $false
            if ($regName -match "Steam Deck Controller|Steam Deck \(") {
                $matched = $true
            } elseif ($vpStr -and ($knownVidPids -contains $vpStr)) {
                $matched = $true
            }
            if (-not $matched) { continue }

            if (-not $candidates.ContainsKey($macHex)) {
                $candidates[$macHex] = New-Object System.Collections.ArrayList
            }
            $label = if ($regName) { $regName } else { "BTHPORT cache ($vpStr)" }
            if ($vpStr -and $regName) { $label = "$regName [cached $vpStr]" }
            if (-not $candidates[$macHex].Contains($label)) {
                [void]$candidates[$macHex].Add($label)
            }
        }
    }

    $macList = @($candidates.Keys | Sort-Object)
    if ($macList.Count -eq 0) {
        Write-Host "[OK] No stale Steam Deck / emulated Bluetooth controller entries were found in Windows PnP or BTHPORT cache." -ForegroundColor Green
        Write-Host "If you hit Code 10 in Windows, do NOT toggle Bluetooth off/on - do a real Windows Restart (Start -> Restart)."
        Pause-IfElevated
        exit 0
    } elseif ($macList.Count -eq 1) {
        $targetMacHex = $macList[0]
        $labels = ($candidates[$targetMacHex] | Select-Object -First 3) -join ", "
        Write-Host ("Detected Steam Deck Bluetooth device: {0} ({1})" -f (Format-Mac $targetMacHex), $labels) -ForegroundColor Yellow
        if (-not $Force) {
            $ans = Read-Host "Remove Windows Bluetooth PnP nodes and BTHPORT VID/PID cache for this MAC? [Y/n]"
            if ($ans -and ($ans.Trim().ToLower() -notin @("y", "yes", "s", "si"))) {
                Write-Host "Cancelled."
                Pause-IfElevated
                exit 0
            }
        }
    } else {
        Write-Host "Multiple Bluetooth controller MACs were found (for example, a real DualSense + Steam Deck):" -ForegroundColor Yellow
        for ($i = 0; $i -lt $macList.Count; $i++) {
            $m = $macList[$i]
            $labels = ($candidates[$m] | Select-Object -First 3) -join ", "
            Write-Host ("  [{0}] {1}  ({2})" -f ($i + 1), (Format-Mac $m), $labels)
        }
        if ($Force) {
            Write-Host "[ERROR] Multiple candidate MACs found with -Force. Re-run with -Mac <ADDRESS>." -ForegroundColor Red
            Pause-IfElevated
            exit 1
        }
        $pick = Read-Host ("Select device number to clean (1-{0}), or press Enter to cancel" -f $macList.Count)
        $idx = 0
        if (-not [int]::TryParse($pick, [ref]$idx) -or $idx -lt 1 -or $idx -gt $macList.Count) {
            Write-Host "Cancelled."
            Pause-IfElevated
            exit 0
        }
        $targetMacHex = $macList[$idx - 1]
    }
}

$targetMacLower = $targetMacHex.ToLower()

# Collect all BTHENUM nodes belonging to the target MAC + identify which VID/PIDs were bound to it
$btNodes = @()
$boundVidPids = @{}

foreach ($dev in $allPnp) {
    $iid = [string]$dev.InstanceId
    if ($iid -match ("^BTHENUM\\.*" + $targetMacHex)) {
        $btNodes += $dev
        if ($iid -match "VID&[0-9A-F]*([0-9A-F]{4})_PID&([0-9A-F]{4})") {
            $vpKey = ($Matches[1] + ":" + $Matches[2]).ToUpper()
            $boundVidPids[$vpKey] = $true
        }
    }
}

# Also inspect cached VID/PID in BTHPORT\Parameters\Devices\<mac> so orphaned HID\{00001124} nodes are found
$bthRegKey = Join-Path $bthDevicesRoot $targetMacLower
if (Test-Path $bthRegKey) {
    $regProps = Get-ItemProperty -Path $bthRegKey -ErrorAction SilentlyContinue
    if ($regProps -and $null -ne $regProps.VID -and $null -ne $regProps.PID) {
        $vpKey = ("{0:X4}:{1:X4}" -f [int]$regProps.VID, [int]$regProps.PID)
        $boundVidPids[$vpKey] = $true
    }
}

# Collect ONLY Bluetooth HID ({00001124-...}) child nodes matching VID/PIDs bound to this MAC
# Never touches USB\* or HID\VID_... USB controllers!
$hidNodes = @()
if ($boundVidPids.Count -gt 0) {
    foreach ($dev in $allPnp) {
        $iid = [string]$dev.InstanceId
        if ($iid -notmatch "^HID\\\{00001124-0000-1000-8000-00805F9B34FB\}") { continue }
        foreach ($vp in $boundVidPids.Keys) {
            $parts = $vp.Split(":")
            if ($iid -match ("VID_" + $parts[0] + "&PID_" + $parts[1])) {
                $hidNodes += $dev
                break
            }
        }
    }
}

# Step 1: Remove PnP nodes FIRST (otherwise live PnP nodes immediately rewrite BTHPORT registry keys)
$toRemove = @($hidNodes) + @($btNodes)
if ($toRemove.Count -eq 0) {
    Write-Host ("No active PnP nodes found for MAC {0}." -f (Format-Mac $targetMacHex)) -ForegroundColor Yellow
} else {
    Write-Host ("Removing {0} Bluetooth/HID PnP node(s) for {1}..." -f $toRemove.Count, (Format-Mac $targetMacHex)) -ForegroundColor Cyan
    foreach ($dev in $toRemove) {
        $label = if ($dev.FriendlyName) { $dev.FriendlyName } else { "(unnamed)" }
        Write-Host ("  - [{0}] {1}" -f $dev.Status, $label)
        $out = & pnputil /remove-device $dev.InstanceId 2>&1
        if ($LASTEXITCODE -ne 0) {
            Write-Host ("    [WARN] pnputil returned {0}: {1}" -f $LASTEXITCODE, ($out -join " ")) -ForegroundColor DarkYellow
        }
    }
}

# Step 2: Wipe cached VID/PID/SDP/Services registry key for this MAC in BTHPORT (and HidBth if present)
$regCleaned = $false
foreach ($rk in @($bthRegKey, (Join-Path $hidBthDevicesRoot $targetMacLower))) {
    if (Test-Path $rk) {
        Write-Host ("Removing cached Bluetooth registry key: {0}" -f $rk) -ForegroundColor Cyan
        try {
            Remove-Item -Path $rk -Recurse -Force -ErrorAction Stop
            Write-Host "[OK] Registry cache cleared." -ForegroundColor Green
            $regCleaned = $true
        } catch {
            Write-Host ("[WARN] Direct registry delete failed ({0}); retrying with reg.exe..." -f $_.Exception.Message) -ForegroundColor DarkYellow
            $winPath = $rk -replace "^HKLM:\\", "HKLM\"
            $regOut = & reg.exe delete $winPath /f 2>&1
            if ($LASTEXITCODE -eq 0) {
                Write-Host "[OK] Registry cache cleared via reg.exe." -ForegroundColor Green
                $regCleaned = $true
            } else {
                Write-Host ("[WARN] Could not delete {0}: {1}" -f $winPath, ($regOut -join " ")) -ForegroundColor DarkYellow
            }
        }
    }
}

& pnputil /scan-devices | Out-Null

Write-Host ""
Write-Host "=== Done! Next steps ===" -ForegroundColor Green
Write-Host "IMPORTANT (Windows 11): Do NOT toggle Bluetooth OFF/ON in Windows Settings." -ForegroundColor Yellow
Write-Host "Toggling Bluetooth triggers a Windows 11 xinputhid bug (Code 10 / 0xC0000018)."
Write-Host ""
if ($regCleaned) {
    Write-Host "1. Restart Windows NOW (Start -> Restart) so bthport drops its in-memory VID/PID/SDP cache." -ForegroundColor Yellow
} else {
    Write-Host "1. If Windows previously showed Code 10 or wrong VID/PID, do a full Windows Restart (Start -> Restart)."
}
Write-Host "2. On Steam Deck: choose your profile and start Pairing (or tap 'Re-pair on this PC')."
Write-Host "3. In Windows -> Settings -> Bluetooth & devices: add the controller fresh."
Write-Host ""

$doReboot = $Reboot.IsPresent
if (-not $doReboot -and -not $Force) {
    $ans = Read-Host "Restart Windows now to cleanly reset bthport/xinputhid? [y/N]"
    if ($ans -and ($ans.Trim().ToLower() -in @("y", "yes", "s", "si"))) {
        $doReboot = $true
    }
}

if ($doReboot) {
    Write-Host "Restarting Windows in 5 seconds (Ctrl+C to cancel)..." -ForegroundColor Cyan
    Start-Sleep -Seconds 5
    Restart-Computer -Force
    exit 0
}

Pause-IfElevated
} catch {
    Write-Host ""
    Write-Host ("[ERROR] Unexpected error: {0}" -f $_.Exception.Message) -ForegroundColor Red
    Pause-IfElevated
    exit 1
}
