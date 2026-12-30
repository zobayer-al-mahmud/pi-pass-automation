# Installs P.I Pass Automation for ONE account on the PC where that person uses the ERP, or updates it.
# Run it as the Windows user in whose session the ERP is open (over VNC: the one you see there).
# Every account has a folder of its own below %LOCALAPPDATA%\PI Pass Automation; an update leaves its data alone.
param([string]$Base = (Join-Path $env:LOCALAPPDATA 'PI Pass Automation'), [string]$User, [string]$Code, [switch]$NoStart)
$ErrorActionPreference = 'Stop'
$from = Join-Path $PSScriptRoot 'app'
try {
    if (-not (Test-Path (Join-Path $from 'python\python.exe'))) { throw 'Unpack the whole setup file first (right click, Extract All), then open Setup.cmd in the unpacked folder.' }
    $server = (Get-Content (Join-Path $PSScriptRoot 'server.txt') -Raw).Trim()
    "P.I Pass Automation setup for $env:COMPUTERNAME, Windows user $env:USERNAME"
    ''
    if (-not $User) { $User = Read-Host 'Your username in the panel' }
    $User = $User.Trim()
    if ($User -notmatch '^[A-Za-z0-9][A-Za-z0-9._@-]{1,39}$') { throw 'That is not a username of the panel.' }
    $to = Join-Path $Base $User.ToLowerInvariant()
    $python = Join-Path $to 'python\python.exe'
    $known = Test-Path (Join-Path $to 'config\station.yaml')
    if (-not $Code) { $Code = Read-Host ('The code from the panel' + $(if ($known) { ' (leave empty to only update the program)' })) }
    if (-not $Code -and -not $known) { throw 'A code is needed. Sign in to the panel and press Show code.' }

    if ((Test-Path (Join-Path $to 'logs\jobs\running.json')) -and -not $NoStart) { throw 'A run is going on or paused. Press Stop in the panel, then open Setup.cmd again.' }

    # one screen, one mouse, one ERP window: only one account can work on them
    $others = @(Get-ChildItem $Base -Directory -ErrorAction SilentlyContinue | Where-Object { $_.FullName -ne $to -and (Test-Path (Join-Path $_.FullName 'config\station.yaml')) })
    if ($others -and -not $NoStart) {
        "This PC works for the account(s) $($others.Name -join ', ') until now. Their data stays separate and is not shown to $User, but they are offline from now on."
        if ((Read-Host "Let this PC work for $User instead? (y/n)") -ne 'y') { throw 'Nothing was changed.' }
    }
    if (-not $NoStart) {                                                  # or Windows starts it again within a minute (autostart.ps1)
        $paused = Get-ScheduledTask -TaskName 'P.I Pass Automation' -TaskPath '\' -ErrorAction SilentlyContinue
        if ($paused) { $paused | Disable-ScheduledTask | Out-Null }
    }
    foreach ($d in @($others.FullName) + $to) {
        $p = if ($d) { Join-Path $d 'python\python.exe' }
        if ($p -and (Test-Path $p) -and -not $NoStart) { Push-Location $d; & $p -m piauto.service --stop; $code2 = $LASTEXITCODE; Pop-Location; if ($code2) { throw "The program in $d could not be stopped. Is a run going on?" } }
    }

    'Copying the program ...'
    New-Item -ItemType Directory -Force $to, (Join-Path $to 'config'), (Join-Path $to 'logs') | Out-Null
    foreach ($part in 'python', 'tesseract', 'piauto', 'deploy') {
        robocopy (Join-Path $from $part) (Join-Path $to $part) /MIR /R:3 /W:2 /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "The folder $part could not be copied (robocopy $LASTEXITCODE)." }
    }
    Copy-Item (Join-Path $from '*.py') $to -Force
    foreach ($f in Get-ChildItem (Join-Path $from 'defaults')) {          # a workspace keeps its own settings
        $mine = Join-Path $to "config\$($f.Name)"
        if (-not (Test-Path $mine)) { Copy-Item $f.FullName $mine }
    }
    Push-Location $to
    try {
        if (-not $NoStart) {                                              # the earlier version may still be waiting for work
            $left = & $python -c "from piauto import worker; print(worker.end_waiting())"
            if ("$left".Trim()) { throw "$left" }
        }
        if ($Code) {
            & $python -m piauto.station --pair $Code --account $User --server $server
            if ($LASTEXITCODE) { throw 'This PC was not connected.' }
        }
        ''
        & $python -c "from piauto import desktop; r = desktop.report(); print('Automation PC:', r['pc'], r.get('screen')); print(*(r['say'] or ['The ERP is open. Everything is ready.']), sep='\n')"
    } finally { Pop-Location }
    if (-not $NoStart) { & (Join-Path $to 'deploy\autostart.ps1') -Python $python }
    ''
    "DONE. Go back to the panel: $server"
} catch {
    ''; Write-Host "NOT FINISHED: $($_.Exception.Message)" -ForegroundColor Red
    if ($paused) { $paused | Enable-ScheduledTask | Out-Null }            # what ran before goes on
    exit 1
}
