@echo off
rem Connects this PC to P.I Pass Automation. No administrator rights are needed.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup.ps1"
echo.
pause
