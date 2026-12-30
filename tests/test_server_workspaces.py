"""Workspaces on the server and one worker for all, as separate programs with real documents (real_pairs). Users only sign in.
What is simulated is the ERP screen (fake_erp.py)."""
import json
import os
import shutil
import subprocess
import sys
import time
import types

import pytest
import yaml

from piauto.erp import grid
from test_workspaces import ROOT, _folder, _get

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(HERE, "real_pairs")
with open(os.path.join(DOCS, "truth.json"), encoding="utf-8") as _f:
    TRUTH = json.load(_f)
GOOD, BAD, ALSO = "MT2304426", "211226-6520", "K2612233"


@pytest.fixture
def office(tmp_path):
    """The server with Zed and Amy, who have just been created, and a worker that is not switched on yet."""
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    o = types.SimpleNamespace(url=f"http://127.0.0.1:{port}", at=tmp_path, jar={}, programs={}, erp=tmp_path / "erp")
    for d in ("server", "worker"):
        (tmp_path / d).mkdir()
        _folder(tmp_path / d)
    o.erp.mkdir()
    (o.erp / "docs.json").write_text(json.dumps({pi: {k: os.path.join(DOCS, TRUTH[pi][k]) for k in ("erp", "pi")} for pi in (GOOD, BAD, ALSO)}))
    (o.erp / "user.txt").write_text("ZED")
    clean = {k: v for k, v in os.environ.items() if not k.startswith("PIAUTO")}

    def start(name, args, at, **env):
        out = open(tmp_path / f"{name}.txt", "ab")
        o.programs[name] = subprocess.Popen([sys.executable, *args], cwd=at, stdout=out, stderr=out, stdin=subprocess.DEVNULL, env={**clean, **env})

    def until(test, seconds=60):
        end = time.time() + seconds
        while time.time() < end:
            try:
                got = test()
                if got:
                    return got
            except (OSError, KeyError, IndexError, TypeError, ValueError):
                pass
            time.sleep(0.15)
        raise AssertionError("it did not happen in time:\n" + "\n".join(
            p.name + ":\n" + p.read_text(encoding="utf-8", errors="replace")[-1500:] for p in tmp_path.glob("*.txt")))

    def server(on=True, hub=True):
        if on:
            start("server", ["-m", "piauto.web", "--port", str(port)], tmp_path / "server", PIAUTO_PRODUCTION="1", **({"PIAUTO_HUB": "1"} if hub else {}))
            until(lambda: _get(o.url, "/healthz")[0] == 200)
        else:
            _end(o.programs.pop("server"))

    def worker(on=True):
        if on:
            start("worker", [os.path.join(HERE, "fake_erp.py"), "agent"], tmp_path / "worker", FAKE_ERP=str(o.erp), FAKE_PROGRAM=str(tmp_path / "worker"))
        else:
            _kill(o.programs.pop("worker"))
    o.server, o.worker, o.until = server, worker, until
    o.get = lambda who, path, body=None: _get(o.url, path, o.jar[who], body)
    o.saves = lambda: (o.erp / "saves.txt").read_text().split("\n")[:-1] if (o.erp / "saves.txt").exists() else []
    o.home = lambda who: tmp_path / "server" / "workspaces" / who.lower()
    try:
        server(hub=False)                                            # the accounts were made before the panel came to the server
        _, _, c = _get(o.url, "/login", body={"username": "admin", "password": "admin"})
        _, _, o.jar["admin"] = _get(o.url, "/api/account/password", c, {"new_password": "boss-own"})
        server(False)
        server()
        for who in ("Zed", "Amy"):
            assert o.get("admin", "/api/accounts", {"username": who, "password": "first-pw"})[0] == 200
            _, _, c = _get(o.url, "/login", body={"username": who, "password": "first-pw"})
            _, _, o.jar[who] = _get(o.url, "/api/account/password", c, {"new_password": who + "-own"})
            s = o.get(who, "/api/config/settings")[1]
            assert o.get(who, "/api/config/settings", {**s, "erp": {**s["erp"], "user": who.upper()}})[0] == 200
            rows = [grid.PIRecord(id=f"pi{i}", pi_number=pi, row_index=i).to_dict() for i, pi in enumerate((GOOD, BAD, ALSO))]
            (o.home(who) / "logs" / "pi_list.json").write_text(json.dumps(rows), encoding="utf-8")
        code = o.get("admin", "/api/accounts/worker", {})[1]["code"]
        done = subprocess.run([sys.executable, "-m", "piauto.agent", "--pair", code, "--server", o.url], cwd=tmp_path / "worker", env=clean,
                              capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        yield o
    finally:
        for p in o.programs.values():
            _kill(p)
        _sweep(tmp_path)


def _sweep(at):
    """On Windows the inner panels of a server that is ended go on alone (on Linux systemd ends them with it)."""
    if os.name == "nt":
        import win32api
        import win32com.client
        import win32con
        for x in win32com.client.GetObject("winmgmts:").ExecQuery("SELECT ProcessId, ParentProcessId, CommandLine FROM Win32_Process WHERE Name = 'python.exe'"):
            if "-m piauto.web --port" in (x.CommandLine or "") and x.ParentProcessId in _ended:
                try:
                    win32api.TerminateProcess(win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, x.ProcessId), 1)
                except win32api.error:
                    pass


_ended = set()


def _end(p):
    _ended.add(p.pid)
    p.terminate()
    p.wait(20)


def _kill(p):
    _ended.add(p.pid)
    p.kill()
    p.wait(20)


def _process(o, who, *pis):
    s, r, _ = o.get(who, "/api/jobs", {"selected_pis": [f"pi{(GOOD, BAD, ALSO).index(p)}" for p in pis]})
    assert s == 200, r
    return r


def _run(o, who, state=("done", "stopped"), n=0):
    return o.until(lambda: next((x for x in [o.get(who, "/api/executions")[1][n]] if x["state"] in state), None), 90)


def _meta(o, who, ex):
    return o.get(who, "/api/executions/" + ex)[1]["meta"]


def test_users_only_sign_in_and_their_runs_wait_for_the_worker(office):
    o = office
    page = o.get("Zed", "/")[1].decode()                                    # no setup, no "connect your PC"
    assert "Setup.cmd" not in page and "Connect your automation PC" not in page and "PI Register" in page
    assert len(o.get("Zed", "/api/pis/list")[1]["records"]) == 3 and o.get("Zed", "/api/actions")[1]["enabled"] is False
    assert "offline" in _process(o, "Zed", GOOD, BAD)["detail"]
    d = o.get("Zed", "/api/worker/status")[1]
    assert len(d["queue"]) == 1 and d["dispatch"]["online"] is False and d["dispatch"]["place"] == 1 and "offline" in d["dispatch"]["why"]
    assert o.get("Zed", "/api/jobs", {"selected_pis": ["pi0"]})[0] == 409                              # not twice
    o.server(False)                                                         # the server is restarted: the queue is still there
    o.server()
    assert len(o.get("Zed", "/api/worker/status")[1]["queue"]) == 1
    o.worker()
    ex = _run(o, "Zed")["exec_id"]
    m = _meta(o, "Zed", ex)
    assert [(p["pi_number"], p["status"]) for p in m["pis"]] == [(GOOD, "matched"), (BAD, "mismatched")] and m["erp_user"] == "ZED"
    assert o.saves() == []                                                  # the switch is OFF
    # everything about it is on the server, also when the worker is off
    o.until(lambda: not o.get("Zed", "/api/worker/status")[1]["dispatch"]["busy"])
    o.worker(False)
    live = o.get("Zed", "/api/stream/" + ex)[1]
    assert b"event: end" in live and BAD.encode() in live
    assert GOOD.encode() in o.get("Zed", f"/api/executions/{ex}/pi/0/report")[1]
    docs = o.get("Zed", f"/api/documents?pi_number={GOOD}")[1]["documents"]
    assert sorted(x["side"] for x in docs) == ["attachment", "preview"]
    with open(os.path.join(DOCS, TRUTH[GOOD]["erp"]), "rb") as f:
        assert o.get("Zed", f"/api/executions/{ex}/pi/0/document/preview")[1] == f.read()            # byte for byte
    plan = o.get("Zed", f"/api/actions?exec_id={ex}")[1]["plan"]
    assert [(r["action"]) for r in plan] == ["pass", "send_back"] and "Item Description" in plan[1]["remark"]
    # nobody else has any of it
    assert o.get("Amy", "/api/executions")[1] == [] and o.get("Amy", "/api/executions/" + ex)[0] == 404


def test_a_pass_is_done_once_for_the_right_user_and_is_known_on_the_server(office):
    o = office
    o.worker()
    _process(o, "Zed", GOOD, BAD)
    ex = _run(o, "Zed")["exec_id"]
    o.until(lambda: not o.get("Zed", "/api/worker/status")[1]["dispatch"]["busy"])
    r = o.get("Zed", f"/api/actions?exec_id={ex}")[1]["plan"][0]
    item = {"exec_id": ex, "items": [{"index": 0, "action": "pass", "remark": r["remark"]}]}
    assert o.get("Zed", "/api/actions/confirm", item)[0] == 200
    log = o.until(lambda: [e for e in o.get("Zed", "/api/actions")[1]["log"] if e["result"] == "done"])
    assert o.saves() == [f"ZED pass {GOOD}"] and log[0]["by"] == "Zed"
    assert next(x for x in o.get("Zed", "/api/pis/list")[1]["records"] if x["pi_number"] == GOOD)["erp"]["status"] == "PASSED"
    assert o.get("Zed", "/api/jobs", {"selected_pis": ["pi0"]})[0] == 409                              # finished for good
    o.until(lambda: not o.get("Zed", "/api/worker/status")[1]["dispatch"]["busy"])
    # with the worker off a Pass or Send Back is refused, not kept for later
    o.worker(False)
    o.until(lambda: not o.get("Zed", "/api/worker/status")[1]["dispatch"]["online"], 70)
    r = o.get("Zed", f"/api/actions?exec_id={ex}")[1]["plan"][1]
    s, said, _ = o.get("Zed", "/api/actions/confirm", {"exec_id": ex, "items": [{"index": 1, "action": "send_back", "remark": r["remark"]}]})
    assert s == 409 and "offline" in said["error"] and len(o.saves()) == 1


def test_one_queue_for_all_and_nobody_works_as_somebody_else(office):
    o = office
    (o.erp / "slow.txt").write_text("1.5")
    assert o.get("Zed", "/api/actions/switch", {"enabled": True})[1] == {"enabled": True}
    _process(o, "Amy", ALSO)                                                # she is first, but ZED is signed in to the ERP
    o.worker()
    o.until(lambda: "signed in as ZED" in o.get("Amy", "/api/worker/status")[1]["dispatch"]["why"])
    _process(o, "Zed", GOOD)
    _run(o, "Zed", ("running",))
    d = o.get("Amy", "/api/worker/status")[1]["dispatch"]
    assert d["busy"] == "other" and "Zed" not in json.dumps(d).replace("signed in as ZED", "")          # not who it is
    _run(o, "Zed")
    assert o.saves() == [f"ZED pass {GOOD}"] and o.get("Amy", "/api/executions")[1] == []
    (o.erp / "user.txt").write_text("AMY")                                  # she signs in: hers starts by itself
    ex = _run(o, "Amy")["exec_id"]
    assert _meta(o, "Amy", ex)["erp_user"] == "AMY" and len(o.saves()) == 1            # her switch is OFF
    assert [e["by"] for e in o.get("Zed", "/api/actions")[1]["log"] if e["action"] == "pass"] == ["Zed"] and o.get("Amy", "/api/actions")[1]["log"] == []


def test_pause_switch_and_stop_reach_a_run_on_the_worker(office):
    o = office
    (o.erp / "slow.txt").write_text("3")
    o.get("Zed", "/api/actions/switch", {"enabled": True})
    o.worker()
    _process(o, "Zed", GOOD, BAD, ALSO)
    ex = _run(o, "Zed", ("running",))["exec_id"]
    o.until(lambda: _meta(o, "Zed", ex)["pis"][0]["status"] == "processing")
    assert o.get("Zed", "/api/jobs/control", {"command": "pause"})[0] == 200
    o.until(lambda: _meta(o, "Zed", ex)["state"] == "paused", 10)
    o.get("Zed", "/api/actions/switch", {"enabled": False})                 # while it is paused
    time.sleep(4)
    assert _meta(o, "Zed", ex)["state"] == "paused" and o.saves() == []
    assert o.get("Zed", "/api/jobs/control", {"command": "resume"})[0] == 200
    o.until(lambda: _meta(o, "Zed", ex)["pis"][0]["status"] == "matched", 30)
    assert o.saves() == []                                                  # OFF counts at once
    r = o.get("Zed", "/api/jobs/control", {"command": "stop"})[1]
    assert r["state"] == "stopped"
    m = _meta(o, "Zed", ex)
    assert m["state"] == "stopped" and "pending" in [p["status"] for p in m["pis"]] and o.saves() == []


def test_programs_that_end_in_the_middle_lose_and_repeat_nothing(office):
    o = office
    (o.erp / "slow.txt").write_text("4")
    (o.erp / "pause_after.txt").write_text("3")
    o.get("Zed", "/api/actions/switch", {"enabled": True})
    o.worker()
    _process(o, "Zed", GOOD, ALSO)
    ex = _run(o, "Zed", ("running",))["exec_id"]
    o.until(lambda: _meta(o, "Zed", ex)["pis"][0]["status"] == "processing")
    (o.erp / "slow.txt").write_text("25")                                    # the next PI: long enough to lose the server in it
    o.worker(False)                                                         # the agent is killed; the run itself goes on
    time.sleep(1.5)
    o.worker()
    o.until(lambda: _meta(o, "Zed", ex)["pis"][0]["status"] == "matched", 40)
    o.server(False)                                                         # now the server is gone for longer
    local = o.at / "worker" / "accounts" / "zed" / "logs" / "executions" / ex / "meta.json"
    o.until(lambda: json.loads(local.read_text(encoding="utf-8"))["state"] == "paused", 20)         # nobody could stop it: it waits
    saved = len(o.saves())
    time.sleep(3)
    assert len(o.saves()) == saved
    (o.erp / "slow.txt").write_text("1")
    o.server()
    _run(o, "Zed", ("done",))
    m = _meta(o, "Zed", ex)
    assert [p["status"] for p in m["pis"]] == ["matched", "matched"] and sorted(o.saves()) == sorted([f"ZED pass {GOOD}", f"ZED pass {ALSO}"])
    o.until(lambda: not o.get("Zed", "/api/worker/status")[1]["dispatch"]["busy"])
    ev = [e["seq"] for e in o.get("Zed", f"/api/executions/{ex}/events")[1]["events"]]
    assert ev == list(range(1, len(ev) + 1))                                # every event once, none missing
    lines = (o.home("Zed") / "logs" / "actions.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == len(set(lines)) and sum('"done"' in x for x in lines) == 2


def test_only_the_worker_gets_the_files_of_the_job_it_has(office):
    o = office
    token = yaml.safe_load((o.at / "worker" / "config" / "worker.yaml").read_text(encoding="utf-8"))["token"]
    auth = {"Authorization": "Bearer " + token}
    assert _get(o.url, "/worker/next", body={})[0] == 401 and _get(o.url, "/worker/sync", body={}, Authorization="Bearer x")[0] == 401
    assert _get(o.url, "/worker/file?account=Zed&name=config/settings.yaml", **auth)[0] == 410                    # it has no job
    _process(o, "Zed", GOOD)
    from datetime import datetime
    clock = lambda: datetime.now().isoformat(timespec="seconds")
    about = {"pc": "W", "version": "old", "erp_user": "ZED", "report": {}}
    began = time.time()
    assert _get(o.url, "/worker/next", body=about, **auth)[1] == {} and time.time() - began > 10                     # one that cannot update itself
    about["clock"] = clock()
    from piauto import station
    older = _get(o.url, "/worker/next", body=about, **auth)[1]
    assert list(older) == ["update"] and _get(o.url, "/worker/program", **auth)[0] == 200                         # an older program gets no job
    assert _get(o.url, "/worker/program")[0] == 401
    about["clock"] = clock()
    (o.at / "server" / "workspaces" / "hold").write_text("")                                                          # an update is waiting for its turn
    assert _get(o.url, "/worker/next", body={**about, "version": station.version(str(o.at / "server"))}, **auth)[1] == {}
    assert "being updated" in o.get("Zed", "/api/worker/status")[1]["dispatch"]["why"]
    (o.at / "server" / "workspaces" / "hold").unlink()
    got = _get(o.url, "/worker/next", body={**about, "version": station.version(str(o.at / "server"))}, **auth)[1]
    assert got["account"] == "Zed" and "config/settings.yaml" in got["manifest"]
    assert _get(o.url, "/worker/file?account=Zed&name=config/settings.yaml", **auth)[0] == 200
    for bad in ("account=Amy&name=config/settings.yaml", "account=Zed&name=../../config/admin.yaml", "account=Zed&name=config/../../../config/admin.yaml",
                "account=Zed&name=config/admin.yaml", "account=Zed&name=C:/Windows/win.ini", "account=Zed&name=logs/panel.log"):
        assert _get(o.url, "/worker/file?" + bad, **auth)[0] in (404, 410), bad
    job = {"job_id": got["job"]["job_id"], "files": [{"name": "config/actions.yaml", "time": 1, "data": ""}]}
    assert _get(o.url, "/worker/sync", body=job, **auth)[0] in (400, 410)                                          # it cannot switch anything ON
    assert o.get("Amy", "/api/accounts/worker", {})[0] == 403 and o.get("Zed", "/ws/begin", {})[0] == 404


def test_a_workspace_moves_to_the_server_complete_and_only_once(tmp_path, monkeypatch):
    """What was on a PC, with a switch that is ON. A piece that is missing or damaged is noticed; nothing is overwritten."""
    import base64
    import hashlib
    from piauto import move_in, sync
    old, home = tmp_path / "pc", tmp_path / "server" / "zed"
    for name, text in {"config/settings.yaml": "run: {}\n", "config/actions.yaml": "enabled: true\n", "config/station.yaml": "token: SECRET\n",
                       "logs/actions.jsonl": '{"id": "a", "result": "done"}\n', "logs/service.log": "x", "logs/pi_list.json": "[]",
                       "logs/executions/exec-1/meta.json": "{}", "logs/executions/exec-1/reports/1.html": "r", "logs/jobs/done/j.json": "{}"}.items():
        (old / name).parent.mkdir(parents=True, exist_ok=True)
        (old / name).write_text(text, encoding="utf-8", newline="\n")
    big = os.urandom(9_000_000)                                              # more than one piece
    (old / "logs" / "erp_capture").mkdir()
    (old / "logs" / "erp_capture" / "PI.pdf").write_bytes(big)
    os.utime(old / "logs" / "erp_capture" / "PI.pdf", (1_700_000_000, 1_700_000_000))
    row = dict(pi_key="K", pi_number="K", side="preview", name="PI.pdf", exec_id="exec-1", pi_index=0, attempt=1, stored="2026-12-30",
               sha256=hashlib.sha256(b"doc").hexdigest(), content=base64.b64encode(b"doc").decode())
    from piauto import filestore
    monkeypatch.setattr(filestore, "DB", str(old / "storage" / "documents.db"))
    sync._store(str(old), row)
    before = {p: p.read_bytes() for p in old.rglob("*") if p.is_file()}
    lose = lambda m: None if m["step"] == "file" and m["name"].endswith("1.html") else move_in.receive(str(home), m)
    with pytest.raises(LookupError):
        move_in.send(str(old), "zed", lose)
    assert not home.exists()                                                 # half a workspace is none
    n = move_in.send(str(old), "zed", lambda m: move_in.receive(str(home), m))
    assert n == 9 and (home / "logs" / "erp_capture" / "PI.pdf").read_bytes() == big
    assert os.path.getmtime(home / "logs" / "erp_capture" / "PI.pdf") == 1_700_000_000
    assert not (home / "config" / "station.yaml").exists() and "SECRET" not in "".join(p.read_text(errors="replace") for p in home.rglob("*.yaml"))
    assert yaml.safe_load((home / "config" / "actions.yaml").read_text())["enabled"] is False
    lines = (home / "logs" / "actions.jsonl").read_text().splitlines()
    assert lines[0] == '{"id": "a", "result": "done"}' and json.loads(lines[1])["result"] == "off" and len(lines) == 2
    monkeypatch.setattr(filestore, "DB", str(home / "storage" / "documents.db"))
    assert filestore.read("exec-1", 0, "preview") == ("PI.pdf", b"doc")
    assert {p: p.read_bytes() for p in old.rglob("*") if p.is_file()} == before     # the PC's folder is as it was
    with pytest.raises(LookupError):
        move_in.send(str(old), "zed", lambda m: move_in.receive(str(home), m))
    (old / "logs" / "jobs" / "running.json").write_text("{}")
    with pytest.raises(SystemExit):
        move_in.send(str(old), "zed", lambda m: pytest.fail("sent during a run"))


@pytest.mark.parametrize("name", ["../x", "config/../../x", "config/admin.yaml", "logs/executions/../../config/settings.yaml", "logs/executions/a/..", "C:/x",
                                  "logs/executions/a\\..\\b/c", "/etc/passwd", "logs/erp_capture/", "logs/erp_capture/x.", None, 5])
def test_no_name_leads_out_of_a_workspace(tmp_path, name):
    from piauto import move_in, sync
    for allowed in (sync.UP, sync.DOWN, sync.LINES, move_in.MOVED):
        with pytest.raises(ValueError):
            sync.place(str(tmp_path), name, allowed)


def test_a_wrong_clock_on_the_worker_is_said_and_no_job_is_given(monkeypatch):
    """30 Dec 2026: it was 14 hours off, and the documents of 23 checks counted as missing."""
    from datetime import datetime, timedelta
    from piauto.web import spaces
    monkeypatch.setattr(spaces, "_worker", {"seen": 0.0})
    monkeypatch.setattr(spaces, "erp_user", lambda name: "ZED")
    for off, wrong in ((0, False), (100, False), (-100, False), (14 * 3600, True), (-14 * 3600, True), (400, True)):
        spaces.heard({"pc": "W", "version": spaces.VERSION, "erp_user": "ZED", "report": {},
                      "clock": (datetime.now() + timedelta(seconds=off)).isoformat(timespec="seconds")})
        assert bool(spaces._clock_wrong()) == wrong and ("clock" in spaces._blocked("Zed")) == wrong, off
    spaces.heard({"pc": "W"})                                               # during a run the last look counts
    assert spaces._clock_wrong()


@pytest.fixture
def old_worker(tmp_path, monkeypatch):
    """An agent in a folder of its own, and what the server would send it."""
    import hashlib
    import hmac
    from piauto import agent, station
    from piauto.web import spaces
    here = tmp_path / "w"
    shutil.copytree(os.path.join(ROOT, "piauto"), here / "piauto", ignore=shutil.ignore_patterns("__pycache__"))
    (here / "piauto" / "old.py").write_text("OLD = 1\n")
    monkeypatch.setattr(agent, "PROGRAM", str(here))
    a = agent.Agent({"server": "http://x", "token": "secret"})
    data = spaces._program()
    sign = lambda d, token="secret": hmac.new(hashlib.sha256(token.encode()).hexdigest().encode(), d, "sha256").hexdigest()
    return types.SimpleNamespace(a=a, here=here, data=data, sign=sign, version=station.version(ROOT), now=lambda: station.version(str(here)))


def test_the_worker_takes_over_the_program_of_the_server(old_worker, monkeypatch):
    w = old_worker
    before = w.now()
    monkeypatch.setattr(w.a, "ask", lambda *a, **k: w.data)
    assert w.a.update({"version": w.version, "signature": w.sign(w.data)}) is True
    assert not (w.here / "logs" / "service.stop").exists()                  # the supervisor is the same and stays
    assert w.now() == w.version != before and not (w.here / "piauto" / "old.py").exists() and (w.here / "piauto.before" / "old.py").exists()


def test_a_new_supervisor_is_started_too(old_worker, monkeypatch):
    w = old_worker
    p = w.here / "piauto" / "service.py"
    p.write_text(p.read_text(encoding="utf-8") + "\n# before\n", encoding="utf-8")
    monkeypatch.setattr(w.a, "ask", lambda *a, **k: w.data)
    assert w.a.update({"version": w.version, "signature": w.sign(w.data)}) and (w.here / "logs" / "service.stop").exists()


def test_a_program_that_is_not_the_servers_is_never_used(old_worker, monkeypatch):
    import io
    import zipfile
    w, before = old_worker, old_worker.now()

    def packed(change):
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(w.data)) as a, zipfile.ZipFile(out, "w") as b:
            for n in a.namelist():
                b.writestr(n, change(n, a.read(n)))
            if change("extra", None):
                b.writestr(*change("extra", None))
        return out.getvalue()
    broken = packed(lambda n, d: b"this is no python(" if n == "piauto/worker.py" else d)
    outside = packed(lambda n, d: ("../evil.py", b"") if n == "extra" else d)
    for data, signature, version in ((w.data, w.sign(w.data, "other"), w.version), (w.data + b"x", w.sign(w.data), w.version),
                                     (broken, w.sign(broken), w.version), (outside, w.sign(outside), w.version), (w.data, w.sign(w.data), "another")):
        monkeypatch.setattr(w.a, "ask", lambda *a, _d=data, **k: _d)
        with pytest.raises((ValueError, OSError)):
            w.a.update({"version": version, "signature": signature})
        assert w.now() == before and not (w.here.parent / "evil.py").exists()
    # complete and signed, but it cannot be loaded on this PC
    from piauto import station
    new = w.here.parent / "n"
    with zipfile.ZipFile(io.BytesIO(broken)) as z:
        z.extractall(new)
    monkeypatch.setattr(w.a, "ask", lambda *a, **k: broken)
    with pytest.raises(ValueError, match="cannot be loaded"):
        w.a.update({"version": station.version(str(new)), "signature": w.sign(broken)})
    assert w.now() == before


def test_an_older_worker_updates_itself_and_then_does_what_waits(office):
    o = office
    p = o.at / "worker" / "piauto" / "report.py"
    p.write_text(p.read_text(encoding="utf-8") + "\n# an older version\n", encoding="utf-8")
    _process(o, "Zed", GOOD)
    o.worker()
    o.until(lambda: o.programs["worker"].poll() == 0, 60)                     # it ends by itself; piauto.service starts it again
    assert "an older version" not in p.read_text(encoding="utf-8") and o.get("Zed", "/api/executions")[1] == []
    o.worker()
    assert _run(o, "Zed")["state"] == "done"
