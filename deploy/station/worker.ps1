# Makes this PC the automation worker of the central panel, or updates it. Run it as the Windows user in whose session the
# ERP is open. The workspaces that were on this PC until now are copied to the server first; their folders stay as they are.
param([string]$Base = (Join-Path $env:LOCALAPPDATA 'PI Pass Automation'), [string]$Code, [switch]$NoStart)
$ErrorActionPreference = 'Stop'
$from = Join-Path $PSScriptRoot 'app'
$task = 'P.I Pass Automation'
try {
    if (-not (Test-Path (Join-Path $from 'python\python.exe'))) { throw 'Unpack the whole setup file first (right click, Extract All), then open Worker-Setup.cmd in the unpacked folder.' }
    $server = (Get-Content (Join-Path $PSScriptRoot 'server.txt') -Raw).Trim()
    "Automation worker setup for $env:COMPUTERNAME, Windows user $env:USERNAME"
    ''
    $to = Join-Path $Base '_worker'
    $python = Join-Path $to 'python\python.exe'
    $known = Test-Path (Join-Path $to 'config\worker.yaml')
    if (-not $Code) { $Code = Read-Host ('The code from the panel (Accounts, Connect a PC)' + $(if ($known) { ' (leave empty to only update the program)' })) }
    if (-not $Code -and -not $known) { throw 'A code is needed. The Super Admin gets it in the panel under Accounts, Connect a PC.' }
    $old = @(Get-ChildItem $Base -Directory -ErrorAction SilentlyContinue | Where-Object { $_.Name -ne '_worker' -and (Test-Path (Join-Path $_.FullName 'config\station.yaml')) })
    foreach ($d in $old.FullName) { if (Test-Path (Join-Path $d 'logs\jobs\running.json')) { throw "A run is going on or paused in $d. Press Stop in the panel first." } }
    if (Test-Path (Join-Path $to 'logs\agent.json')) { throw 'A run is going on. Press Stop in the panel, wait half a minute, then open this setup again.' }

    if (-not $NoStart) {                                                  # or Windows starts it again within a minute (autostart.ps1)
        $paused = Get-ScheduledTask -TaskName $task -TaskPath '\' -ErrorAction SilentlyContinue
        if ($paused) { $paused | Disable-ScheduledTask | Out-Null }
        foreach ($d in @($old.FullName) + $to) {
            $p = if ($d) { Join-Path $d 'python\python.exe' }
            if ($p -and (Test-Path $p)) { Push-Location $d; & $p -m piauto.service --stop; $bad = $LASTEXITCODE; Pop-Location; if ($bad) { throw "The program in $d could not be stopped." } }
        }
    }

    'Copying the program ...'
    New-Item -ItemType Directory -Force $to, (Join-Path $to 'config'), (Join-Path $to 'logs') | Out-Null
    foreach ($part in 'python', 'tesseract', 'piauto', 'deploy') {
        robocopy (Join-Path $from $part) (Join-Path $to $part) /MIR /R:3 /W:2 /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "The folder $part could not be copied (robocopy $LASTEXITCODE)." }
    }
    Copy-Item (Join-Path $from '*.py') $to -Force
    Push-Location $to
    try {
        if ($Code) {
            & $python -m piauto.agent --pair $Code --server $server
            if ($LASTEXITCODE) { throw 'This PC was not connected.' }
        }
        foreach ($d in $old) {
            "Moving the workspace $($d.Name) to the server ..."
            & $python -m piauto.move_in --account $d.Name --home $d.FullName
            if ($LASTEXITCODE) { throw "The workspace $($d.Name) was not moved. Nothing of it was changed or lost." }
            Rename-Item (Join-Path $d.FullName 'config\station.yaml') 'station.yaml.moved'
        }
        ''
        & $python -c "from piauto import desktop; r = desktop.report(); print('Automation PC:', r['pc'], r.get('screen')); print(*(r['say'] or ['The ERP is open. Everything is ready.']), sep='\n')"
    } finally { Pop-Location }
    if (-not $NoStart) { & (Join-Path $to 'deploy\autostart.ps1') -Python $python }
    ''
    "DONE. Users now only sign in: $server"
} catch {
    ''; Write-Host "NOT FINISHED: $($_.Exception.Message)" -ForegroundColor Red
    if ($paused) { $paused | Enable-ScheduledTask | Out-Null }            # what ran before goes on
    exit 1
}
