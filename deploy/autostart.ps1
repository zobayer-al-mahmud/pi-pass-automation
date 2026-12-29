# Starts P.I Pass Automation (piauto.service) at every Windows sign-in of this user, and now.
#   powershell -ExecutionPolicy Bypass -File deploy\autostart.ps1            add it and start it
#   powershell -ExecutionPolicy Bypass -File deploy\autostart.ps1 -Remove    stop it and take it away
# A shortcut in the Startup folder, not a Windows service: the ERP needs the desktop of a signed-in user.
# -Python: the python.exe to use, on a PC where it is not installed for Windows (deploy/station).
param([switch]$Remove, [string]$Python)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$link = Join-Path ([Environment]::GetFolderPath('Startup')) 'P.I Pass Automation.lnk'
if (-not $Python) { $Python = (Get-Command python).Source }
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "pythonw.exe was not found beside $python" }

Set-Location $root
& $python -m piauto.service --stop
if ($Remove) {
    if (Test-Path $link) { Remove-Item $link }
    "Stopped and removed. The panel does not start by itself any more."
    return
}
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
$s.TargetPath = $pythonw
$s.Arguments = '-m piauto.service'
$s.WorkingDirectory = $root
$s.Description = 'Keeps the P.I Pass Automation panel and its connection to the LAN server running'
$s.Save()
Invoke-Item $link
Start-Sleep -Seconds 8
"Starts at sign-in: $link"
Get-Content (Join-Path $root 'logs\service.log') -Tail 4
