"""One-click full pipeline: open Safari -> auto-login -> open PI Register -> capture -> cross-check.

    python autorun.py                 # full live chain (triggered by the panel button / a human)
    python autorun.py --simulate      # prove the chain end-to-end WITHOUT driving the live ERP
    python autorun.py --skip-login     # ERP already open & logged in: navigate + capture + check
    python autorun.py --skip-nav       # PI Register already open (keep your own filter): capture + check
    python autorun.py --open-only      # just open Safari to the ERP (no login/capture/check)
    python autorun.py --max-pis 5      # cap how many register rows to capture

Progress is streamed to logs/autorun_status.json so the superadmin panel can show live progress.
Every stage is best-effort and recorded; a failure in one stage stops the chain and is reported,
leaving partial progress (and any captured pairs) intact.

The password is NEVER handled here: the desktop driver reads it from Windows Credential Manager.
A human triggers this run (this script or the panel's "Full auto run" button); nothing prints it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
STATUS = os.path.join(HERE, "logs", "autorun_status.json")
CAP_DIR = os.path.join(HERE, "logs", "erp_capture")
REPORT = os.path.join(HERE, "logs", "report.html")
RUNLOG = os.path.join(HERE, "logs", "run.jsonl")
SHOTS = os.path.join(HERE, "logs", "autorun_shots")

DEFAULT_URL = "http://ERP-HOST:8888/forms/frmservlet?config=ananta"

# Ordered pipeline stages (the UI renders one row per stage from this list).
STAGES = ["open", "login", "navigate", "capture", "check"]


def _settings() -> dict:
    try:
        with open(os.path.join(HERE, "config", "settings.yaml"), encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return {}


class Status:
    """Live status written to logs/autorun_status.json after every change (atomic replace)."""

    def __init__(self, path=STATUS, stages=STAGES, mode="live"):
        self.path = path
        self.mode = mode
        self.data = {
            "run_id": time.strftime("%Y%m%d-%H%M%S"),
            "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            "mode": mode,
            "state": "running",      # running | done | error
            "current": None,
            "message": "",
            "captured": 0,
            "stages": [{"key": s, "state": "pending", "message": ""} for s in stages],
            "stats": None,
            "finished": None,
        }
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._flush()

    def _flush(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2)
        os.replace(tmp, self.path)

    def _stage(self, key):
        for s in self.data["stages"]:
            if s["key"] == key:
                return s
        return None

    def start(self, key, message=""):
        self.data["current"] = key
        self.data["message"] = message
        st = self._stage(key)
        if st:
            st["state"] = "running"
            st["message"] = message
        self._flush()
        print(f"[{key}] {message}", flush=True)

    def ok(self, key, message=""):
        st = self._stage(key)
        if st:
            st["state"] = "done"
            st["message"] = message
        self.data["message"] = message
        self._flush()
        print(f"[{key}] OK {message}", flush=True)

    def fail(self, key, message=""):
        st = self._stage(key)
        if st:
            st["state"] = "error"
            st["message"] = message
        self.data["state"] = "error"
        self.data["message"] = message
        self.data["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self._flush()
        print(f"[{key}] FAIL {message}", flush=True)

    def note(self, key, message, captured=None):
        st = self._stage(key)
        if st:
            st["message"] = message
        if captured is not None:
            self.data["captured"] = captured
        self.data["message"] = message
        self._flush()
        print(f"[{key}] .. {message}", flush=True)

    def finish(self, stats=None):
        self.data["state"] = "done"
        self.data["current"] = None
        self.data["stats"] = stats
        self.data["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self._flush()
        print("[done]", flush=True)


def _simulate(st: Status, max_pis: int):
    """Prove the chain wiring end-to-end against the already-captured fixture pairs (no live ERP)."""
    from piauto.livecheck import list_pairs, run_live_check, stats_from_results
    from piauto.match.engine import load_config

    st.start("open", "SIMULATE: pretend-opening Safari to the ERP")
    time.sleep(0.4)
    st.ok("open", "SIMULATE: Safari 'opened'")

    st.start("login", "SIMULATE: pretend auto-login")
    time.sleep(0.4)
    st.ok("login", "SIMULATE: 'logged in'")

    st.start("navigate", "SIMULATE: pretend-opening the PI Register + Submitted By filter")
    time.sleep(0.3)
    st.ok("navigate", "SIMULATE: 'PI Register' open, filter applied")

    st.start("capture", "SIMULATE: using already-captured pairs in logs/erp_capture/")
    pairs = list_pairs(CAP_DIR)
    n = min(len(pairs), max_pis)
    for i in range(n):
        time.sleep(0.2)
        st.note("capture", f"SIMULATE: captured PI {i + 1}/{n}", captured=i + 1)
    st.ok("capture", f"SIMULATE: {n} pair(s) ready")

    st.start("check", "Cross-checking captured pairs with the real engine")
    results = run_live_check(CAP_DIR, REPORT, RUNLOG, cfg=load_config())
    stats = stats_from_results(results)
    st.ok("check", f"{stats['pass']}/{stats['total']} passed")
    st.finish(stats)
    return 0


def run(simulate=False, skip_login=False, open_only=False, max_pis=10, skip_nav=False,
        skip_open=False):
    s = _settings()
    erp = s.get("erp", {}) or {}
    url = erp.get("url") or DEFAULT_URL
    win_title = erp.get("window_title", r"Pridesys Synergy ERP.*")
    st = Status(mode="simulate" if simulate else "live")

    if simulate:
        return _simulate(st, max_pis)

    try:
        # 1) open Safari to the ERP ------------------------------------------------
        from erp_autostart import open_browser, wait_for_forms
        if skip_open:
            st.ok("open", "Skipped (ERP/Safari already open)")
        else:
            st.start("open", f"Opening ERP in Safari: {url}")
            used = open_browser(url, erp.get("browser_path", ""))
            st.ok("open", f"Opened via {used}")
        if open_only:
            st.finish(None)
            return 0

        # 2) auto-login ------------------------------------------------------------
        if skip_login:
            st.ok("login", "Skipped (ERP already logged in)")
            hwnd = wait_for_forms(win_title, 15.0)
        else:
            st.start("login", "Waiting for the Forms window, then logging in")
            hwnd = wait_for_forms(win_title, 40.0)
            if not hwnd:
                st.fail("login", "Forms window did not appear — is the Java applet allowed & desktop unlocked?")
                return 2
            from piauto.erp.desktop_driver import DesktopERPDriver
            drv = DesktopERPDriver(window_title=win_title,
                                   company=erp.get("company", "Ananta Companies"), settings=s)
            drv.login()   # reads user+password from Credential Manager; never printed here
            st.ok("login", "Logged in")
            time.sleep(3.0)   # let the Home screen settle before navigating

        # 3) navigate to the PI Register + apply the Submitted By filter -----------
        # This is what makes the register the active screen for capture. Without it the chain
        # lands on Home and capture finds nothing. skip_nav assumes YOU already opened the
        # register (e.g. with a custom date/filter) — then we go straight to capture.
        if skip_nav:
            st.ok("navigate", "Skipped (PI Register assumed already open)")
        else:
            st.start("navigate", "Opening PI Register and applying the Submitted By filter")
            from piauto.erp.capture import open_submitted_register

            def _navcb(stage=None, ok=None, message="", **_):
                st.note("navigate", message or "")

            nav = open_submitted_register(settings=s, status_cb=_navcb,
                                          shots_dir=SHOTS, window_title=win_title)
            if not nav.get("ok"):
                st.fail("navigate", nav.get("message") or "Could not open the PI Register.")
                return 2
            st.ok("navigate", nav.get("message") or "PI Register opened, filter applied")
            time.sleep(1.5)

        # 4) capture submitted PIs (read-only) ------------------------------------
        st.start("capture", "Capturing submitted PIs from the PI Register (read-only)")
        from piauto.erp.capture import capture_submitted

        def _cb(stage=None, ok=None, captured=None, message="", **_):
            st.note("capture", message or "", captured=captured)

        pairs = capture_submitted(CAP_DIR, max_pis=max_pis, settings=s,
                                  status_cb=_cb, shots_dir=SHOTS, window_title=win_title)
        if not pairs:
            st.fail("capture", "No PI pairs captured — check logs/autorun_shots/ for where it stopped.")
            return 3
        st.ok("capture", f"Captured {len(pairs)} pair(s)")

        # 5) cross-check -----------------------------------------------------------
        st.start("check", "Cross-checking captured pairs with the real engine")
        from piauto.livecheck import run_live_check, stats_from_results
        from piauto.match.engine import load_config
        results = run_live_check(CAP_DIR, REPORT, RUNLOG, cfg=load_config())
        stats = stats_from_results(results)
        st.ok("check", f"{stats['pass']}/{stats['total']} passed")
        st.finish(stats)
        return 0
    except Exception as e:
        cur = st.data.get("current") or "open"
        st.fail(cur, f"{type(e).__name__}: {e}")
        traceback.print_exc()
        return 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="autorun")
    ap.add_argument("--simulate", action="store_true",
                    help="prove the chain end-to-end without driving the live ERP")
    ap.add_argument("--skip-login", action="store_true",
                    help="ERP already open & logged in: capture + check only")
    ap.add_argument("--open-only", action="store_true", help="only open Safari to the ERP")
    ap.add_argument("--skip-open", action="store_true",
                    help="ERP/Safari already open: skip the open-Safari stage")
    ap.add_argument("--skip-nav", action="store_true",
                    help="assume the PI Register is already open (skip navigation+filter)")
    ap.add_argument("--max-pis", type=int, default=10, help="max register rows to capture")
    args = ap.parse_args(argv)
    return run(simulate=args.simulate, skip_login=args.skip_login,
               open_only=args.open_only, max_pis=args.max_pis, skip_nav=args.skip_nav,
               skip_open=args.skip_open)


if __name__ == "__main__":
    sys.exit(main())
