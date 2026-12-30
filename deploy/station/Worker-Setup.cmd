@echo off
rem The ONE automation PC that does the ERP work of all users. Users themselves need no setup.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0worker.ps1" %*
echo.
pause
