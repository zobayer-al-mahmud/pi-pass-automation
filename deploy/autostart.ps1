# Starts P.I Pass Automation (piauto.service) at every Windows sign-in of this user, and now.
#   powershell -ExecutionPolicy Bypass -File deploy\autostart.ps1            add it and start it
#   powershell -ExecutionPolicy Bypass -File deploy\autostart.ps1 -Remove    stop it and take it away
# A scheduled task of this user, not a Windows service: the ERP needs the desktop of a signed-in user. Windows looks
# every minute whether it runs and starts it again, whatever ended it. Because Windows starts it and not the program this
# script is run from, it does not end with that program either (30 Dec 2026: an update of that program closed the panel).
# Where the task is not allowed, a shortcut in the Startup folder does it as before, at sign-in only.
# -Python: the python.exe to use, on a PC where it is not installed for Windows (deploy/station).
param([switch]$Remove, [string]$Python)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$task = 'P.I Pass Automation'                    # deploy/station/setup.ps1 knows this name too
$link = Join-Path ([Environment]::GetFolderPath('Startup')) 'P.I Pass Automation.lnk'
if (-not $Python) { $Python = (Get-Command python).Source }
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "pythonw.exe was not found beside $python" }

Set-Location $root
$known = Get-ScheduledTask -TaskName $task -TaskPath '\' -ErrorAction SilentlyContinue
if ($known) { $known | Disable-ScheduledTask | Out-Null }          # or it would be started again while it is stopped
& $python -m piauto.service --stop
if ($Remove) {
    if ($known) { Unregister-ScheduledTask -TaskName $task -TaskPath '\' -Confirm:$false }
    if (Test-Path $link) { Remove-Item $link }
    "Stopped and removed. The panel does not start by itself any more."
    return
}
try {
    $what = New-ScheduledTaskAction -Execute $pythonw -Argument '-m piauto.service' -WorkingDirectory $root
    $when = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval (New-TimeSpan -Minutes 1)
    # on battery too, without an end, at the normal priority (5; a task has a lower one otherwise), never twice
    $how = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -Priority 5
    $who = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $task -Action $what -Trigger $when -Settings $how -Principal $who -Force `
        -Description 'Keeps the P.I Pass Automation panel and its connection to the LAN server running' | Out-Null
    Start-ScheduledTask -TaskName $task
    if (Test-Path $link) { Remove-Item $link }
    $says = "Windows keeps it running: scheduled task '$task', looked at every minute"
} catch {
    "The scheduled task is not possible on this PC ($($_.Exception.Message)). It starts at sign-in only."
    $s = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
    $s.TargetPath = $pythonw
    $s.Arguments = '-m piauto.service'
    $s.WorkingDirectory = $root
    $s.Description = 'Keeps the P.I Pass Automation panel and its connection to the LAN server running'
    $s.Save()
    Invoke-Item $link
    $says = "Starts at sign-in: $link"
}
Start-Sleep -Seconds 8
$says
Get-Content (Join-Path $root 'logs\service.log') -Tail 4
