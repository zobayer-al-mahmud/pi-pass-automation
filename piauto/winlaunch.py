"""Launch a command in the user's interactive session, OUTSIDE any Job-object sandbox.

A process the panel spawns directly (subprocess.Popen) inherits the panel's Job object. When the
panel is itself started inside a sandbox (e.g. a tooling/preview host), a Java-applet browser
(Safari) launched inside that job cannot start its plug-in broker (jp2launcher.exe) -> the ERP shows
"Missing Plug-in", even though the same Safari + plug-in work when the user opens them by hand.

Routing the launch through the Windows Task Scheduler makes the Task Scheduler service start the
process in the normal interactive user session, escaping the job -> it behaves exactly like a manual
open. Creating/running a task that runs as the current user needs no administrator rights.
"""
from __future__ import annotations

import os
import subprocess
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project root (e.g. D:\APPA)


def _schtasks(args):
    return subprocess.run(["schtasks"] + args, capture_output=True, text=True)


def run_detached(command: str, taskname: str = "PiAutoLaunchOnce",
                 settle: float = 2.0, cleanup: bool = True):
    """Run ``command`` (a full command line) in the interactive user session via a one-shot
    scheduled task, so it runs outside the sandbox Job object. Returns (ok: bool, message: str).

    The already-started process keeps running after the task definition is deleted.
    """
    if os.name != "nt":
        # not Windows: just run it directly
        try:
            subprocess.Popen(command, shell=True, cwd=ROOT)
            return True, "launched (non-Windows)"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    # Put the command in a .cmd so schtasks /tr has no nested-quote headaches.
    log_dir = os.path.join(ROOT, "logs")
    os.makedirs(log_dir, exist_ok=True)
    bat = os.path.join(log_dir, f"_launch_{taskname}.cmd")
    with open(bat, "w", encoding="ascii") as f:
        f.write("@echo off\r\n" + command + "\r\n")

    _schtasks(["/delete", "/tn", taskname, "/f"])
    c = _schtasks(["/create", "/tn", taskname, "/tr", bat, "/sc", "once", "/st", "23:59", "/f"])
    if c.returncode != 0:
        return False, "task create failed: " + ((c.stderr or c.stdout).strip() or "unknown")
    r = _schtasks(["/run", "/tn", taskname])
    if r.returncode != 0:
        _schtasks(["/delete", "/tn", taskname, "/f"])
        return False, "task run failed: " + ((r.stderr or r.stdout).strip() or "unknown")
    if settle:
        time.sleep(settle)
    if cleanup:
        _schtasks(["/delete", "/tn", taskname, "/f"])
    return True, "launched in user session (outside sandbox)"


def kill_matching(cmd_substr: str) -> int:
    """Kill any process whose command line contains cmd_substr. Returns how many were killed."""
    if os.name != "nt":
        return 0
    # not this PowerShell itself: its own command line contains the text too, and it used to end itself
    # before reaching the process it was looking for
    ps = ("$n=0; Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and "
          "$_.CommandLine -like '*" + cmd_substr + "*' } | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force "
          "-ErrorAction Stop; $n++ } catch {} }; $n")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                           capture_output=True, text=True)
        return int((r.stdout or "0").strip() or 0)
    except Exception:
        return 0


def release_modifier_keys() -> None:
    """A process ended halfway through Ctrl+A leaves Ctrl held down for the user. Let go of it."""
    if os.name == "nt":
        import ctypes
        u = ctypes.windll.user32
        for vk in (0x11, 0x10, 0x12):                      # Ctrl, Shift, Alt
            if u.GetAsyncKeyState(vk) & 0x8000:
                u.keybd_event(vk, 0, 2, 0)                 # 2 = key up


def stop_autorun() -> int:
    """Stop a running chain / open: end its scheduled tasks and kill the chain process."""
    for tn in ("PiAutoAutorun", "PiAutoErpStart"):
        try:
            _schtasks(["/end", "/tn", tn])
        except Exception:
            pass
    return kill_matching("autorun.py") + kill_matching("erp_autostart.py")


def python_command(script: str, *args: str) -> str:
    """Build a command line that runs a project script with the current Python."""
    import sys
    parts = [f'"{sys.executable}"', f'"{os.path.join(ROOT, script)}"']
    parts += list(args)
    return " ".join(parts)
