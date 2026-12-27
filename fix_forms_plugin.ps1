# ---------------------------------------------------------------------------
# Fix: Pridesys ERP Forms applet shows "Missing Plug-in" in Safari.
#
# The ERP page asks the browser for the Java plug-in that advertises
#   application/x-java-applet;jpi-version=1.6.0_12
# but the installed Java 1.6.0_30 plug-in (npjp2.dll) advertises
#   application/x-java-applet;jpi-version=1.6.0_30
# Safari reads this MIME string from the DLL and matches it EXACTLY, so it
# finds no plug-in for the page -> "Missing Plug-in".
#
# This rewrites that one version LABEL in the plug-in (both strings are the
# same length) so Safari matches the ERP page and loads the plug-in. The
# actual Java that runs is still 1.6.0_30 - only the advertised label changes.
#
# Safe + reversible: the original DLL is backed up to npjp2.dll.orig first.
# Undo any time:  powershell -ExecutionPolicy Bypass -File fix_forms_plugin.ps1 -Undo
#
# Run normally (double-click or from a terminal) - it self-elevates (one UAC prompt).
# ---------------------------------------------------------------------------
param([switch]$Undo)
$ErrorActionPreference = 'Stop'

# self-elevate to Administrator (writing under Program Files needs it)
$pr = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $pr.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    $a = @('-NoProfile','-ExecutionPolicy','Bypass','-File',"`"$PSCommandPath`"")
    if ($Undo) { $a += '-Undo' }
    Start-Process powershell -Verb RunAs -ArgumentList $a
    return
}

$dll = 'C:\Program Files (x86)\Java\jre6\bin\new_plugin\npjp2.dll'
$bak = "$dll.orig"

# the plug-in file must not be loaded while we replace it
Get-Process Safari,WebKit2WebProcess,jp2launcher -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1

if ($Undo) {
    if (Test-Path $bak) { Copy-Item $bak $dll -Force; Write-Host "Restored the original plug-in." -ForegroundColor Green }
    else { Write-Host "No backup (npjp2.dll.orig) found - nothing to undo." -ForegroundColor Yellow }
    Read-Host "`nDone. Press Enter to close"; return
}

if (-not (Test-Path $bak)) { Copy-Item $dll $bak -Force; Write-Host "Backed up original -> $bak" }

$bytes  = [IO.File]::ReadAllBytes($dll)
$find   = [Text.Encoding]::Unicode.GetBytes('jpi-version=1.6.0_30')
$repl   = [Text.Encoding]::Unicode.GetBytes('jpi-version=1.6.0_12')

function Find-Bytes($hay, $needle, $start) {
    for ($i = $start; $i -le $hay.Length - $needle.Length; $i++) {
        $ok = $true
        for ($j = 0; $j -lt $needle.Length; $j++) { if ($hay[$i+$j] -ne $needle[$j]) { $ok = $false; break } }
        if ($ok) { return $i }
    }
    return -1
}

$count = 0; $pos = 0
while (($pos = Find-Bytes $bytes $find $pos) -ge 0) {
    [Array]::Copy($repl, 0, $bytes, $pos, $repl.Length)
    $pos += $repl.Length; $count++
}

if ($count -gt 0) {
    [IO.File]::WriteAllBytes($dll, $bytes)
    Write-Host "Patched $count occurrence(s) of the version label." -ForegroundColor Green
    Write-Host "Now fully quit and reopen Safari, then load the ERP."
} else {
    Write-Host "Target string 'jpi-version=1.6.0_30' not found - no change made." -ForegroundColor Yellow
}
Read-Host "`nDone. Press Enter to close"
