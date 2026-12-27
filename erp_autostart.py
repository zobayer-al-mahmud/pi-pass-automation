"""Auto-start the ERP: open it in Safari, then log in unattended.

    python erp_autostart.py              # open Safari to the ERP, then auto-login (from the vault)
    python erp_autostart.py --open-only  # ONLY open Safari to the ERP (no login)

The password is read from Windows Credential Manager by the driver — it is never passed on the
command line, printed, or stored in the repo. A human triggers this (this script, or the panel's
"Open & auto-login" button); nothing here exposes the password.

Requires the Windows session to be logged-in and UNLOCKED (GUI automation drives the applet).
Store the password once with:  python -m piauto.erp.setup_credentials
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_URL = "http://ERP-HOST:8888/forms/frmservlet?config=ananta"
_SAFARI_PATHS = [r"C:\Program Files\Safari\Safari.exe",
                 r"C:\Program Files (x86)\Safari\Safari.exe"]


def _settings() -> dict:
    try:
        with open(os.path.join(HERE, "config", "settings.yaml"), encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


def _find_browser(explicit: str = "") -> str:
    if explicit and os.path.exists(explicit):
        return explicit
    for p in _SAFARI_PATHS:
        if os.path.exists(p):
            return p
    return ""


def open_browser(url: str, browser_path: str = "") -> str:
    """Open the ERP URL in Safari (the Forms applet needs it); fall back to the default browser."""
    bp = _find_browser(browser_path)
    if bp:
        subprocess.Popen([bp, url])
        return bp
    os.startfile(url)   # noqa: S606 - user-triggered, opens their own ERP URL
    return "default browser"


def wait_for_forms(window_title: str, timeout: float = 40.0):
    """Wait until the Java Forms frame (class SunAwtFrame) appears; return its hwnd or None."""
    import win32gui
    pat = re.compile(window_title)
    deadline = time.time() + timeout
    while time.time() < deadline:
        found = []

        def _enum(h, acc):
            if win32gui.IsWindowVisible(h):
                try:
                    if (win32gui.GetClassName(h) == "SunAwtFrame"
                            and pat.search(win32gui.GetWindowText(h) or "")):
                        acc.append(h)
                except Exception:
                    pass
            return True

        win32gui.EnumWindows(_enum, found)
        if found:
            return found[0]
        time.sleep(1.0)
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="erp_autostart")
    ap.add_argument("--open-only", action="store_true",
                    help="open Safari to the ERP but do NOT log in")
    ap.add_argument("--wait", type=float, default=40.0,
                    help="seconds to wait for the Forms window before logging in")
    args = ap.parse_args(argv)

    s = _settings()
    erp = s.get("erp", {}) or {}
    url = erp.get("url") or DEFAULT_URL
    win_title = erp.get("window_title", r"Pridesys Synergy ERP.*")

    used = open_browser(url, erp.get("browser_path", ""))
    print(f"Opened ERP ({url}) via {used}.", flush=True)
    if args.open_only:
        print("open-only: login step skipped.", flush=True)
        return 0

    print("Waiting for the ERP Forms window (Java applet)…", flush=True)
    hwnd = wait_for_forms(win_title, args.wait)
    if not hwnd:
        print("Forms window did not appear in time — is the Java applet allowed to run, "
              "and the desktop unlocked?", flush=True)
        return 2

    # Log in unattended. The driver reads user + password from Windows Credential Manager;
    # the password is never printed or passed here.
    from piauto.erp.desktop_driver import DesktopERPDriver
    drv = DesktopERPDriver(window_title=win_title,
                           company=erp.get("company", "Ananta Companies"), settings=s)
    try:
        drv.login()
    except Exception as e:
        print(f"Auto-login failed: {type(e).__name__}: {e}", flush=True)
        return 3
    print("Auto-login sequence completed.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
