"""29 Dec 2026: an update was installed while the earlier program waited in a paused run. It went on and took the next
run. Also: the ERP window goes back to where the user had it."""
import os
import shutil
import subprocess
import sys
import time
import types

import pytest

from piauto import worker
from piauto.erp import capture as cap

ROOT = worker.ROOT
FOCUS = cap._focus_frame


def _until(test, seconds=40):
    end = time.time() + seconds
    while time.time() < end:
        got = test()
        if got:
            return got
        time.sleep(0.2)
    raise AssertionError("it did not happen in time")


@pytest.fixture
def folder(tmp_path):
    """A program folder of its own with a real worker in it."""
    shutil.copytree(os.path.join(ROOT, "piauto"), tmp_path / "piauto", ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "logs").mkdir()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "settings.yaml").write_text("run: {erp_driver: fixture}\nerp: {}\n", encoding="utf-8")
    ask = lambda code: subprocess.run([sys.executable, "-c", "from piauto import worker as w\n" + code], cwd=tmp_path, capture_output=True,
                                      text=True, timeout=60).stdout.strip()
    yield types.SimpleNamespace(at=tmp_path, ask=ask, state=lambda: ask("s = w.worker_status(); print(s['state'], s['pid'])").split())
    ask("w.end_waiting()")


def test_a_changed_program_takes_over_by_itself(folder):
    folder.ask("w.start()")
    first = _until(lambda: (lambda s: s if s[0] == "idle" else None)(folder.state()))
    f = folder.at / "piauto" / "actions.py"
    os.utime(f, (time.time() + 60, time.time() + 60))                    # an update
    new = _until(lambda: (lambda s: s if s[0] == "idle" and s[1] != first[1] else None)(folder.state()))
    assert folder.ask(f"print(w._pid_alive({first[1]}), w.worker_status()['code'] == w.code_stamp())") == "False True" and new[1] != first[1]


def test_the_setup_ends_a_waiting_worker_and_never_a_run(folder):
    folder.ask("w.start()")
    _until(lambda: folder.state()[0] == "idle")
    assert "Press Stop" in folder.ask("w._atomic_write(w.RUNNING, {'job_id': 'x'}); print(w.end_waiting()); import os; os.remove(w.RUNNING)")
    assert folder.state()[0] == "idle"
    assert folder.ask("print(repr(w.end_waiting()), w.worker_status()['state'], w.read_control())") == "'' stopped {'command': None}"
    assert folder.ask("print(repr(w.end_waiting()))") == "''"            # none there: nothing to do


@pytest.fixture
def window(monkeypatch):
    w = types.SimpleNamespace(rect=(100, 200, 1500, 1100))

    def move(h, x, y, width, height, paint):
        w.rect = (x, y, x + width, y + height)
    monkeypatch.setitem(sys.modules, "win32gui", types.SimpleNamespace(
        ShowWindow=lambda *a: None, GetWindowRect=lambda h: w.rect, MoveWindow=move, IsWindow=lambda h: True))
    monkeypatch.setitem(sys.modules, "win32con", types.SimpleNamespace(SW_RESTORE=9))
    monkeypatch.setattr(cap, "_bring_front", lambda h: True)
    monkeypatch.setattr(cap.time, "sleep", lambda s: None, raising=False)
    monkeypatch.setattr(cap, "_as_it_was", {})
    return w


def test_the_erp_window_is_given_back_after_a_run(window):
    assert FOCUS(7) == (320, 60, 1600, 980) and FOCUS(7) == (320, 60, 1600, 980)
    cap.give_back()
    assert window.rect == (100, 200, 1500, 1100)
    window.rect = (1, 2, 3, 4)
    cap.give_back()                                                      # only once
    assert window.rect == (1, 2, 3, 4)


def test_a_window_the_user_has_moved_since_is_left_alone(window):
    FOCUS(7)
    window.rect = (0, 0, 900, 700)
    cap.give_back()
    assert window.rect == (0, 0, 900, 700)
