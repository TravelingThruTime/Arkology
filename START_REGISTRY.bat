@echo off
title Ark Citizen Registry Server
color 0A
echo.
echo  ============================================
echo   ARK CITIZEN REGISTRY SERVER  (port 5000)
echo  ============================================
echo.
echo  Press Ctrl+C to stop.
echo.
cd /d "%~dp0"
netsh advfirewall firewall add rule name="Arkology LAN 5000" dir=in action=allow protocol=TCP localport=5000 remoteip=localsubnet profile=any >nul 2>&1
if errorlevel 1 echo [WARN] Could not open Windows Firewall port 5000. Run this file as Administrator.
set ARK_PUBLIC_ORIGIN=https://arkology.org
set ARK_ALLOW_INSECURE_LOCAL=1
set ARK_BIND_HOST=0.0.0.0
python start_hardened.py
echo.
echo  Server stopped.
pause
