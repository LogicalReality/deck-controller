@echo off
setlocal
set "DC_RESET_SCRIPT=%~dp0reset-bt-profile.ps1"
if not exist "%DC_RESET_SCRIPT%" (
    echo [ERROR] Could not find "%DC_RESET_SCRIPT%".
    pause
    exit /b 1
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "& $env:DC_RESET_SCRIPT -Elevated"
if errorlevel 1 pause
