"""Pause and Stop in the middle of a PI. The ERP screen is SIMULATED (capture_sim.py); the worker,
the command file, the run record and the process ending are the real ones."""
import os
import subprocess
import sys
import threading
import time
import types

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]
import capture_sim
from piauto import control, execlog, winlaunch, worker
from piauto.erp import capture as cap
from test_worker import isolated  # noqa: F401 - fixture

R = os.path.join(HERE, "real_pairs")
PREVIEW, ATT = os.path.join(R, "CY261211 (3).pdf"), os.path.join(R, "CY261211 (2).doc")
FULL = ["pi_filter_box", "open_row", "attachment_btn", "docstore_download", "java_save_name", "java_save_ok",
        "action_menu", "action_exit", "preview_btn", "action_menu", "action_exit"]


class Log:
    """Just enough of a run record."""
    gate = None

    def __init__(self):
        self.meta, self.states, self.notes = {}, [], []

    def set_state(self, s):
        self.states.append(s)

    def info(self, stage, m, **k):
        self.notes.append(m)
    warning = info


class User:
    """Presses buttons in the panel: the command goes through the same reader the worker uses."""

    def __init__(self):
        self.cmd, self.log, self.during, self.waits = None, Log(), None, 0

    def gate(self):
        return control.Gate(self.log, lambda: {"command": self.cmd}, lambda: setattr(self, "cmd", None),
                            lambda: setattr(self, "cmd", "pause"), sleep=self.wait)

    def wait(self, _):                                   # the paused worker passes the time here
        self.waits += 1
        if self.waits % 3 == 0:
            if self.during:
                self.during()
            self.cmd = "resume"


def actions(tmp_path):
    st = {}
    capture_sim.run(PREVIEW, ATT, tmp_path / "full", st=st)
    return st["actions"]


def distinct(clicks):
    return [c for i, c in enumerate(clicks) if not i or c != clicks[i - 1]]


def test_pause_at_any_point_freezes_the_screen_and_resume_finishes_the_pi(tmp_path):
    total = actions(tmp_path)
    for n in sorted({*range(1, total + 1, 9), total}):
        user, st, frozen = User(), {}, []

        def on_action(s):
            if s["actions"] == n:
                user.cmd = "pause"                       # pressed while this very click or key happens
        user.during = lambda: frozen.append(st["actions"])
        with user.gate():
            pairs, _, clicks, _ = capture_sim.run(PREVIEW, ATT, tmp_path / f"p{n}", st=st, on_action=on_action)
        assert user.log.states[:2] == ["paused", "running"], n
        assert frozen and set(frozen) == {n}, n          # not one more click or key after the press
        assert distinct(clicks) == FULL, (n, clicks)     # a half-typed field is typed again
        assert pairs[0]["att_pdf"].endswith("CY261211.doc") and st["screen"] == "register", n


def test_stop_at_any_point_ends_at_once_and_leaves_no_empty_file(tmp_path):
    total = actions(tmp_path)
    for n in range(1, total, 9):
        user, st, d = User(), {}, tmp_path / f"s{n}"
        with user.gate(), pytest.raises(control.Stopped):
            capture_sim.run(PREVIEW, ATT, d, st=st,
                            on_action=lambda s: setattr(user, "cmd", "stop") if s["actions"] == n else None)
        assert st["actions"] == n
        assert not [f for f in os.listdir(d) if f.endswith(".pdf") and not os.path.getsize(d / f)]


def test_resume_on_another_screen_never_clicks_there(tmp_path):
    """The user closed the PI Register during the pause: nothing is clicked until it is open again."""
    user, st, seen = User(), {}, []

    def during():
        seen.append((st["screen"], st["actions"]))
        st["screen"] = "home" if len(seen) == 1 else "register"
    user.during = during

    def on_action(s):
        if s["clicks"] and s["clicks"][-1] == "open_row" and not seen:
            user.cmd = "pause"
    with user.gate():
        with pytest.raises(control.Restart):             # the worker catches this and starts the PI again
            capture_sim.run(PREVIEW, ATT, tmp_path / "a", st=st, on_action=on_action)
        st["screen"], before = "home", st["actions"]
        pairs, _, clicks, _ = capture_sim.run(PREVIEW, ATT, tmp_path / "b", st=st)
    assert seen[1][0] == "home" and any("Open the PI Register" in m for m in user.log.notes)
    assert distinct(clicks) == FULL and pairs


def test_leaving_the_register_open_after_each_pi(tmp_path):
    """The exit that closed the PI Register (and failed the next 8 PIs) is no longer clicked."""
    st = {}                                              # as seen live: back on the register too early
    capture_sim.run(PREVIEW, ATT, tmp_path, st=st,
                    on_action=lambda s: s.__setitem__("screen", "register") if len(s["clicks"]) == 8 else None)
    assert st["screen"] == "register"
    st = {"screen": "docstore"}                          # the previous PI got stuck one screen deeper
    pairs, *_ = capture_sim.run(PREVIEW, ATT, tmp_path / "b", st=st)
    assert pairs and st["screen"] == "register"


# --- the real worker loop -----------------------------------------------------
def until(cond, limit=5.0):
    t = time.time()
    while not cond():
        assert time.time() - t < limit, "timed out"
        time.sleep(0.005)
    return time.time() - t


def start_job(isolated, monkeypatch, body):
    """Run a real job in a thread; ``body()`` stands in for capturing one PI."""
    from piauto.erp import grid
    monkeypatch.setattr(grid, "records_from_cache", lambda: [
        grid.PIRecord(id=f"pi{i}", pi_number=f"P-{i}", row_index=i) for i in (1, 2)])
    monkeypatch.setattr(worker, "_capture_one", lambda *a, **k: body())
    worker.enqueue_job("manual", selected_pis="all", skip_login=True)
    t = threading.Thread(target=worker.process_one, daemon=True, kwargs={"settings": {
        "run": {"erp_driver": "desktop"}, "erp": {}}})
    t.start()
    return t


def meta():
    run = worker.read_running()
    try:
        return execlog.read_meta(run["exec_id"], worker.EXEC_ROOT)
    except (OSError, ValueError, TypeError, KeyError):
        return {"state": None, "pis": []}


def test_worker_pauses_and_stops_within_a_fraction_of_a_second(isolated, monkeypatch):
    ticks = []

    def body():
        for _ in range(100000):
            control.clock.sleep(0.02)
            ticks.append(1)
    t = start_job(isolated, monkeypatch, body)
    until(lambda: len(ticks) > 5)
    exec_id = worker.read_running()["exec_id"]
    worker.send_control("pause")
    assert until(lambda: meta()["state"] == "paused") < 0.6
    time.sleep(0.15)
    n = len(ticks)
    time.sleep(0.3)
    assert len(ticks) == n                               # really standing still
    worker.send_control("resume")
    assert until(lambda: len(ticks) > n) < 0.6
    worker.send_control("stop")
    assert until(lambda: not t.is_alive()) < 1.0
    m = execlog.read_meta(exec_id, worker.EXEC_ROOT)
    assert m["state"] == "stopped" and m["counts"]["processed"] == 0
    assert (m["pis"][0]["status"], m["pis"][0]["remark"]) == ("stopped", "Stopped by user")
    assert execlog.retryable(m["pis"][0]) and m["pis"][1]["status"] == "pending"


def test_pause_is_shown_even_while_a_document_is_being_read(isolated, monkeypatch):
    go = threading.Event()
    t = start_job(isolated, monkeypatch, lambda: go.wait(5) and None)
    until(lambda: any(p["status"] == "processing" for p in meta()["pis"]))
    worker.send_control("pause")
    assert until(lambda: meta()["state"] == "paused") < 0.6
    worker.send_control("stop")
    go.set()
    until(lambda: not t.is_alive())


def test_stop_ends_a_worker_that_cannot_answer(isolated, monkeypatch):
    from piauto.web import server
    log = execlog.ExecutionLog("exec-stuck", root=worker.EXEC_ROOT)
    log.begin_pis([{"id": "pi1", "pi_number": "P-1"}])
    log.start_pi("pi1")
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    worker._atomic_write(worker.RUNNING, {"job_id": "j", "exec_id": "exec-stuck"})
    monkeypatch.setattr(worker.os, "getpid", lambda: p.pid)
    worker._beat("busy", current_job="j")
    monkeypatch.setattr(worker.os, "getpid", lambda: -1)
    launched = []
    monkeypatch.setattr(server, "_launch_worker", lambda: launched.append(1))
    monkeypatch.setattr(server, "kill_matching", lambda s: pytest.fail("must end exactly its own worker"))
    read, force = execlog.read_meta, execlog.force_state
    monkeypatch.setattr(execlog, "read_meta", lambda e, root=None: read(e, worker.EXEC_ROOT))
    monkeypatch.setattr(execlog, "force_state", lambda e, s, m, root=None: force(e, s, m, worker.EXEC_ROOT))
    t = time.time()
    res = server._stop_run(worker.read_running())
    assert time.time() - t < 2 and res == {"state": "stopped", "terminated": 1}
    assert p.wait(5) is not None and launched and worker.read_running() is None
    assert read("exec-stuck", worker.EXEC_ROOT)["pis"][0]["status"] == "stopped"


def test_stop_without_a_run_changes_nothing(isolated, monkeypatch):
    from piauto.web import server
    monkeypatch.setattr(server, "_stop_run", lambda *_: pytest.fail("nothing to stop"))
    c = server.app.test_client()
    with c.session_transaction() as s:
        s["user"] = "admin"
    assert c.post("/api/jobs/control", json={"command": "stop"}).status_code == 409


@pytest.mark.skipif(os.name != "nt", reason="Windows")
def test_kill_matching_reaches_the_process_it_looks_for():
    mark = f"zz_mark_{os.getpid()}"
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", mark])
    try:
        assert winlaunch.kill_matching(mark) == 1
        assert p.wait(5) is not None
    finally:
        p.kill()


# --- reading the screen title (cropped from real ERP screenshots) ----------------
@pytest.mark.parametrize("name,want", [("register", "register"), ("entry", "entry"), ("home", "home"),
                                       ("none", None)])
def test_real_screen_titles_are_recognised(monkeypatch, name, want):
    from PIL import Image
    from piauto.extract import ocr
    if not ocr.available():
        pytest.skip("Tesseract is not installed")
    canvas = Image.new("RGB", (1920, 1080), "white")
    canvas.paste(Image.open(os.path.join(HERE, "erp_titles", name + ".png")), (346, 96))
    pag = types.ModuleType("pyautogui")
    pag.screenshot = lambda: canvas
    monkeypatch.setitem(sys.modules, "pyautogui", pag)
    monkeypatch.setattr(cap, "TITLE_BOX", (26, 36, 240, 58))
    assert cap._screen(320, 60) == want


def test_an_outdated_worker_is_replaced_only_while_idle(isolated, monkeypatch):
    from piauto.web import server
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        def beat(state, code):
            worker._atomic_write(worker.WORKER, {"state": state, "pid": p.pid, "code": code,
                                                 "last_beat": worker.datetime.now().isoformat()})
        beat("busy", 1)
        assert not server._refresh_worker()
        beat("idle", worker.code_stamp())
        assert not server._refresh_worker()
        beat("idle", 1)
        job = worker.enqueue_job("manual")
        assert not server._refresh_worker() and p.poll() is None      # it may be about to take this job
        os.remove(os.path.join(worker.QUEUE_DIR, job["job_id"] + ".json"))
        assert server._refresh_worker() and p.wait(5) is not None
        assert worker.worker_status()["state"] == "stopped"
    finally:
        p.kill()


@pytest.mark.parametrize("at", ["open_row", "attachment_btn", "docstore_download"])
def test_a_logout_in_the_middle_of_a_capture_waits_for_the_login_and_starts_the_pi_again(tmp_path, at):
    """27 Dec 2026: the ERP asks for the password again. The run pauses within seconds, clicks nothing meanwhile,
    does not go on while nobody has signed in, and then takes the same PI from the start."""
    st, user, seen = {}, User(), {}

    def logged_out(s):
        if s["clicks"] and s["clicks"][-1] == at and not seen:
            seen["t"] = s["t"]
            s["trouble"] = "The ERP is logged out and asks for the user name and password."

    def signs_in_the_second_time():
        seen.setdefault("clicks", len(st["clicks"]))
        assert len(st["clicks"]) == seen["clicks"], "clicked while logged out"
        seen["tries"] = seen.get("tries", 0) + 1
        if seen["tries"] == 2:
            st.update(trouble="", screen="register", dialog=False)
    user.during = signs_in_the_second_time
    with user.gate(), pytest.raises(control.Restart):
        capture_sim.run(PREVIEW, ATT, tmp_path, st=st, on_action=logged_out)
    assert seen["tries"] == 2 and user.log.states[-1] == "running" and "paused" in user.log.states
    assert any(n.startswith("Not resumed: The ERP is logged out") for n in user.log.notes)
    assert st["t"] - seen["t"] < 60 and not list(tmp_path.glob("*.pdf"))
