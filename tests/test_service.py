"""piauto.service: what has to run is started again when it ends. Only harmless stand-in programs are started here."""
import sys
import threading
import time

import pytest

from piauto import service


@pytest.fixture
def place(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "LOGS", str(tmp_path))
    monkeypatch.setattr(service, "STOP", str(tmp_path / "service.stop"))
    monkeypatch.setattr(service, "CONFIG", str(tmp_path / "service.yaml"))
    monkeypatch.setattr(service, "MUTEX", "Local\\" + tmp_path.name + str(time.time()))     # the real one may be running here
    return tmp_path


def _wait(test, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        if test():
            return True
        time.sleep(0.1)
    return False


def test_the_connection_comes_from_the_settings_only(place):
    assert service.connection() == []
    (place / "service.yaml").write_text("server: bot@host-1\nserver_port: 9000\n", encoding="utf-8")
    c = service.connection()
    assert c[0] == "ssh" and c[-1] == "bot@host-1" and "127.0.0.1:9000:127.0.0.1:8750" in c
    assert "BatchMode=yes" in c and "StrictHostKeyChecking=yes" in c                 # never asks for or takes a password
    for bad in ("server: -oProxyCommand=calc\n", "server: 'a b'\n", "server: x\nserver_port: '1'\n", "server_port: 1\n"):
        (place / "service.yaml").write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            service.connection()


def test_what_ends_is_started_again_with_growing_pauses(place):
    c = service.Child("x", [sys.executable, "-c", "pass"])
    c.tend(0)
    first = c.p
    first.wait(20)
    c.tend(1)                                       # at once the first time
    assert c.p is not None and c.p is not first
    c.p.wait(20)
    c.tend(2)
    assert c.p is None and c.next == 7
    c.tend(6)
    assert c.p is None
    c.tend(7)
    assert c.p is not None
    c.end()


def test_a_program_that_cannot_be_started_does_not_end_the_service(place):
    c = service.Child("x", [str(place / "missing.exe")])
    c.tend(0)
    assert c.p is None and c.next == 5


def test_it_runs_once_restarts_a_silent_panel_and_stops_when_told(place, monkeypatch):
    kids = [service.Child("panel", [sys.executable, "-c", "import time; time.sleep(60)"])]
    monkeypatch.setattr(service, "_children", lambda: kids)
    monkeypatch.setattr(service, "answers", lambda port=0: False)
    monkeypatch.setattr(service, "CHECK_SECONDS", 0.2)
    monkeypatch.setattr(service, "FAILS", 2)
    codes, awake = [], []
    monkeypatch.setattr(service, "keep_awake", lambda on=True: awake.append(on) or True)
    t = threading.Thread(target=lambda: codes.append(service.run()))
    t.start()
    try:
        assert _wait(lambda: kids[0].p is not None)
        pid = kids[0].p.pid
        assert service.run() == 1                                      # a second one ends at once
        assert _wait(lambda: kids[0].p is not None and kids[0].p.pid != pid)
    finally:
        assert service.stop() == 0
        t.join(20)
    assert codes == [0] and kids[0].p.poll() is not None
    assert awake == [True, False]                                      # no sleep while it runs, and only then
    assert "does not answer" in (place / "service.log").read_text(encoding="utf-8")
    assert service.stop() == 0                                         # not running: nothing to do


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_windows_is_asked_to_stay_awake_and_released():
    import ctypes
    ask = ctypes.windll.kernel32.SetThreadExecutionState
    now = lambda: ask(ctypes.c_uint(0x80000000)) & 1                     # answers what was asked before
    assert service.keep_awake() and now() == 1
    assert service.keep_awake() and service.keep_awake(False) and now() == 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_one_windows_session_is_never_worked_by_two(place, monkeypatch):
    """Two folders of two accounts on one PC: there is one mouse and one ERP window."""
    held = service._screen_is_taken()
    assert held and service._screen_is_taken() is None
    monkeypatch.setattr(service, "_children", lambda: pytest.fail("it was started"))
    assert service.run() == 1 and "already running in this Windows session" in (place / "service.log").read_text(encoding="utf-8")
    del held
    again = service._screen_is_taken()
    assert again


def test_the_pc_of_an_admin_gets_a_secret_and_no_ssh(place, monkeypatch):
    (place / "station.yaml").write_text("server: http://central:8750\naccount: Zed\ntoken: t\nport: 8751\n", encoding="utf-8")
    monkeypatch.setattr(service.station, "CONFIG", str(place / "station.yaml"))
    (place / "service.yaml").write_text("server: bot@host-1\n", encoding="utf-8")
    panel, other = service._children()
    assert [panel.name, other.name] == ["panel", "station"] and panel.command[-1] == "8751" and "127.0.0.1" in panel.command
    assert len(panel.env["PIAUTO_STATION_SECRET"]) > 30 and panel.env["PIAUTO_STATION_SECRET"] == other.env["PIAUTO_STATION_SECRET"]
    assert service._children()[0].env["PIAUTO_STATION_SECRET"] != panel.env["PIAUTO_STATION_SECRET"]        # new at every start
    assert "t" not in " ".join(other.command).split()                    # the token is on no command line


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_a_killed_service_leaves_no_panel_behind_but_a_run_goes_on(place):
    """30 Dec 2026: the service was killed from outside. Leftovers would keep the port and an old program in use."""
    import subprocess
    import win32event
    sleeper = "import time; time.sleep(60)"
    panel = (f"import subprocess, sys, time; r = subprocess.Popen([sys.executable, '-c', {sleeper!r}]); "
             f"open('pids', 'w').write(str(r.pid)); time.sleep(60)")
    main = (f"import os, sys, time; sys.path.insert(0, {service.ROOT!r}); from piauto import service; service.LOGS = os.getcwd(); "
            f"service.ROOT = os.getcwd(); c = service.Child('panel', [sys.executable, '-c', {panel!r}]); c.job = service._bound(); "
            f"c.tend(0); print(c.p.pid, flush=True); time.sleep(60)")
    p = subprocess.Popen([sys.executable, "-c", main], cwd=place, stdout=subprocess.PIPE, text=True)
    import win32api
    import win32con
    child = win32api.OpenProcess(win32con.SYNCHRONIZE, False, int(p.stdout.readline()))
    pids = place / "pids"
    assert _wait(lambda: pids.exists() and pids.read_text())
    run = win32api.OpenProcess(win32con.SYNCHRONIZE | win32con.PROCESS_TERMINATE, False, int(pids.read_text()))
    try:
        p.kill()
        assert win32event.WaitForSingleObject(child, 10000) == win32event.WAIT_OBJECT_0
        assert win32event.WaitForSingleObject(run, 1000) == win32event.WAIT_TIMEOUT
    finally:
        win32api.TerminateProcess(run, 1)
        p.wait(10)
        p.stdout.close()
