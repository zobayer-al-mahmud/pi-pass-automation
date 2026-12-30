"""No test may ever reach the real ERP, the real switch or the real record of actions."""
import os
import sys
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

# Real supplier documents and ERP screenshots are confidential and not part of the repository. Without them the
# tests that read them are left out; everything else runs.
if not os.path.exists(os.path.join(HERE, "real_pairs", "truth.json")):
    collect_ignore = []
    for _f in sorted(os.listdir(HERE)):
        if _f.startswith("test_") and _f.endswith(".py"):
            with open(os.path.join(HERE, _f), encoding="utf-8") as _h:
                _text = _h.read()
                if any(w in _text for w in ("real_pairs", "real_formats", "poor_scans", "test_actions import", "register.json",
                                                "\"screens\"", "demo_data", "FixtureERPDriver")):
                    collect_ignore.append(_f)


def _refuse(name):
    def stop(*a, **k):
        raise AssertionError(f"a test tried to use the real mouse, keyboard or screen: {name}")
    return stop


@pytest.fixture(autouse=True)
def no_real_erp(monkeypatch, tmp_path_factory):
    from piauto import actions, desktop
    monkeypatch.setattr(desktop, "scaling", lambda: desktop.MEASURED)       # whatever screen the tests run on
    from piauto.erp import approve, capture
    from piauto.web import accounts
    d = tmp_path_factory.mktemp("switch")
    monkeypatch.setattr(actions, "CONFIG", str(d / "actions.yaml"))      # missing = OFF
    monkeypatch.setattr(actions, "LOG", str(d / "actions.jsonl"))
    monkeypatch.setattr(accounts, "ADMIN", str(d / "admin.yaml"))        # missing = a new one with admin / admin
    monkeypatch.setattr(accounts, "LOG", str(d / "accounts.jsonl"))
    from piauto import filestore, worker
    monkeypatch.setattr(filestore, "DB", str(d / "storage" / "documents.db"))
    for name, sub in (("JOBS_DIR", ""), ("QUEUE_DIR", "queue"), ("DONE_DIR", "done"), ("RUNNING", "running.json"),
                      ("CONTROL", "control.json"), ("WORKER", "worker.json")):
        monkeypatch.setattr(worker, name, os.path.join(str(d), "jobs", sub) if sub else os.path.join(str(d), "jobs"))
    pag = types.ModuleType("pyautogui")
    for name in ("click", "doubleClick", "press", "hotkey", "typewrite", "write", "moveTo", "screenshot"):
        setattr(pag, name, _refuse(name))
    monkeypatch.setitem(sys.modules, "pyautogui", pag)                   # a simulated ERP brings its own
    monkeypatch.setattr(capture, "_find_forms_hwnd", lambda *a: None)
    monkeypatch.setattr(capture, "session_trouble", lambda: "")
    monkeypatch.setattr(capture, "session_ready", lambda: "")
    monkeypatch.setattr(capture, "erp_user", lambda: "TESTER")
    monkeypatch.setattr(capture, "_owner", "")
    monkeypatch.setattr(capture, "_where", lambda hwnd: (320, 60))
    yield
