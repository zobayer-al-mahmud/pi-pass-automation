"""Records that can be searched: every problem once, with its cause; no secret in them; nobody sees those of another account."""
import json
import os
import time

import pytest

from piauto import actions, diagnostics, execlog, faults, journal
from piauto.web import accounts, server, spaces
from test_server_workspaces import BAD, GOOD, _meta, _process, _run, office  # noqa: F401 - fixture
from test_workspaces import add, boss  # noqa: F401 - fixtures


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(journal, "HOME", str(tmp_path))
    monkeypatch.setattr(journal.write, "__kwdefaults__", {**journal.write.__kwdefaults__, "home": str(tmp_path)})
    monkeypatch.setattr(server.cs, "ROOT", str(tmp_path))
    monkeypatch.setattr(spaces, "ROOT", str(tmp_path / "workspaces"))
    return tmp_path


def _all(home, **k):
    b = diagnostics.Book(str(home / "logs" / "diagnostics.db"))
    b.refresh({"Zed": str(home)}, str(home))
    return b.search(limit=1000, **k)


def _text(home):
    return "".join(p.read_text(encoding="utf-8", errors="replace") for p in home.rglob("*") if p.is_file() and p.suffix != ".db")


# --- secrets ----------------------------------------------------------------------------------------------------
def test_no_secret_is_ever_written(home):
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----"
    journal.write("application", "ERROR", f"login password=geheim1 token: geheim2 Authorization: Bearer geheim3abcdef http://me:geheim4@erp/x {key}",
                  detail={"password": "geheim5", "new_password": "geheim6", "deep": [{"api_token": "geheim7"}], "Cookie": "geheim8", "enabled": True},
                  code="geheim9", browser="piauto_session=geheim10; x")
    try:
        password = "geheim11"
        raise ValueError(f"sign in with pw={password}")
    except ValueError as e:
        journal.exception(e, "Signing in")
    text = _text(home)
    assert "geheim" not in text and "b3BlbnNzaC1rZXk" not in text and '"enabled": true' in text and "http://me:***@erp/x" in text
    assert "geheim" not in json.dumps(_all(home))


def test_a_password_typed_as_the_username_is_not_kept(home, boss, add):
    add("Zed")
    c = server.app.test_client()
    c.post("/login", json={"username": "MyRealPassw0rd", "password": "x"})
    c.post("/login", json={"username": "zed", "password": "wrong-one"})
    assert c.post("/login", json={"username": "Zed", "password": "Zed-own"}).status_code == 200
    c.get("/logout")
    seen = [(e["user"], e["result"]) for e in _all(home, kind="authentication")["entries"] if e["result"] in ("in", "out", "failed")]
    assert {("(unknown name)", "failed"), ("Zed", "failed"), ("Zed", "in"), ("Zed", "out")} <= set(seen)
    text = _text(home)
    assert "MyRealPassw0rd" not in text and "wrong-one" not in text and "Zed-own" not in text and "first-pw" not in text


# --- every problem once ---------------------------------------------------------------------------------------------
def _failed_run(root):
    log = execlog.ExecutionLog(root=str(root / "logs" / "executions"))
    log.set_total(2)
    log.begin_pis([{"id": "pi1", "pi_number": "A-1"}, {"id": "pi2", "pi_number": "B/2"}])
    for n in (1, 2):
        if n == 2:
            log.info("retry", "Automatic retry: checking A-1 again from the beginning", pi="A-1")
        why = "The PI Register did not show this PI after the search"
        log.emit("ERROR", "stage", "ERP PI Located: failed - " + why, pi="A-1")
        log.warning("capture", why, pi="A-1")
        log.error("result", "PI verification incomplete — " + why, pi="A-1")
        log.emit("ERROR", "stage", "Final Result: failed - FAILED", pi="A-1")
    log.error("math", "PI: Sum of line amounts = Total: FAILED", pi="B/2")            # the charge explains it: no problem
    log.success("result", "PI verification completed: MATCH", pi="B/2")
    log.error("erp", "PI Verified By Team ERP: The approval window did not open", pi="B/2", detail={"result": "failed"})      # the action log has it
    return log


def test_one_problem_is_one_entry_and_a_second_try_another(home, monkeypatch):
    log = _failed_run(home)
    monkeypatch.setattr(actions, "LOG", str(home / "logs" / "actions.jsonl"))
    for result, say in (("saving", "Pressing Save"), ("failed", "The approval window did not open. It is tried once more after the other PIs")):
        actions.record({"id": "act-1", "action": "pass", "pi_number": "B/2", "exec_id": log.exec_id, "by": "Zed", "result": result, "message": say})
    got = _all(home, level="problems")
    assert sorted((e["pi"], e["attempt"], e["code"]) for e in got["entries"]) == [("A-1", 1, "PI_NOT_IN_REGISTER"), ("A-1", 2, "PI_NOT_IN_REGISTER"),
                                                                                   ("B/2", 1, "APPROVAL_WINDOW")]
    assert all(e["place"] and e["why"] and e["fix"] for e in got["entries"])
    assert [e["message"] for e in _all(home, pi="b-2")["entries"]] == ["Pass: The approval window did not open", "Checked: MATCH"]
    assert {s["code"]: s["n"] for s in got["summary"]} == {"PI_NOT_IN_REGISTER": 2, "APPROVAL_WINDOW": 1}


def test_reading_again_doubles_nothing_and_misses_nothing(home):
    journal.write("worker", "ERROR", "The worker went offline")
    path = next((home / "logs" / "journal").glob("worker-*.jsonl"))
    assert _all(home)["total"] == 1
    line = json.dumps({"id": "abcdefabcdef", "ts": "2026-12-30T10:00:00", "kind": "worker", "level": "INFO", "message": "The worker is online and ready"})
    with open(path, "a", encoding="utf-8") as f:
        f.write(line[:40])                                                 # caught while it is being written
    assert _all(home)["total"] == 1
    with open(path, "a", encoding="utf-8") as f:
        f.write(line[40:] + "\n" + line + "\n")                             # and the same line twice, as after a lost answer
    assert _all(home)["total"] == 2 and _all(home)["total"] == 2
    os.remove(home / "logs" / "diagnostics.db")                             # it is only an index
    assert _all(home)["total"] == 2
    assert _all(home, level="ERROR")["entries"][0]["code"] == "WORKER_OFFLINE"


def test_the_command_and_the_panel_share_one_index(home, monkeypatch, capsys):
    """The folder of an account is in small letters, its name is not: still one entry each."""
    ws = home / "workspaces" / "zed"
    _failed_run(ws)
    (home / "config").mkdir()
    (home / "config" / "admin.yaml").write_text("accounts: [{username: Zed, password_hash: geheim}]\n", encoding="utf-8")
    monkeypatch.setattr(diagnostics, "HOME", str(home))
    monkeypatch.setattr(diagnostics, "PROGRAM", str(home))
    capsys.readouterr()                                                     # what the run printed
    assert diagnostics.main(["--problems", "--json"]) == 0
    out = capsys.readouterr().out
    first = [json.loads(line) for line in out.splitlines()]
    assert len(first) == 2 and {e["account"] for e in first} == {"Zed"} and "geheim" not in out
    b = diagnostics.Book(str(home / "logs" / "diagnostics.db"))
    for name in ("Zed", "zed", "ZED"):
        with open(next(ws.rglob("events.jsonl")), "a", encoding="utf-8") as f:
            f.write("\n")                                                  # the file changed, so it is read again
        b.refresh({name: str(ws)}, str(home))
        assert b.search(level="problems")["total"] == 2
    diagnostics.main(["--pi", "A-1"])
    assert capsys.readouterr().out.count("PI_NOT_IN_REGISTER") == 3          # the summary and the two tries


def test_filters_by_day_user_kind_and_words(home):
    for day, user, kind, say in ((28, "Zed", "activity", "Imported a PI list"), (29, "Amy", "activity", "Changed the settings"), (30, "Zed", "application", "100% broken_x")):
        journal.write(kind, "INFO", say, user=user, ts=f"2026-12-{day}T12:00:00")
    n = lambda **k: [e["message"] for e in _all(home, **k)["entries"]]
    assert n(since="2026-12-29") == ["100% broken_x", "Changed the settings"] and n(until="2026-12-29", since="2026-12-29") == ["Changed the settings"]
    assert n(user="zed", kind="activity") == ["Imported a PI list"] and n(q="settings amy") == ["Changed the settings"]
    assert n(q="100%") == ["100% broken_x"] and n(q="broken_x") == ["100% broken_x"] and n(q="brokenAx") == [] and n(q="' OR 1=1 --") == []


@pytest.mark.parametrize("say, code", [
    ("FRM-40505: ORACLE error: unable to perform query", "ERP_DATABASE_ERROR"),
    ("The ERP has lost its database connection and cannot search or save (FRM-40505). Sign out of the ERP.", "ERP_DATABASE_ERROR"), ("The ERP session has ended (FRM-92102).", "ERP_LOGIN_LOST"),
    ("The ERP is signed in as MAMIA, but this run belongs to ZERIN. Sign out there", "ERP_WRONG_USER"), ("The approval window stayed open after Save", "SAVE_NOT_CONFIRMED"),
    ("The approval window did not open", "APPROVAL_WINDOW"), ("The ERP window is closed. Sign in to the ERP", "ERP_CLOSED"),
    ("The ERP window is not open on W, the PC on which this automation works.", "ERP_CLOSED"), ("PI Entry did not open", "PI_ENTRY_NOT_OPENED"),
    ("The ERP is not on the PI Register. Open the PI Register", "ERP_WRONG_SCREEN"), ("Paused by user", "PAUSED"), ("something nobody has seen", "OTHER")])
def test_known_problems_are_explained_and_unknown_ones_are_not_guessed(say, code):
    x = faults.explain(say)
    assert x["code"] == code and code in diagnostics.CODES and bool(x["fix"]) == (code != "OTHER")


# --- who sees what ------------------------------------------------------------------------------------------------------
def test_an_error_gives_a_reference_and_its_trace_only_to_the_super_admin(home, boss, add, monkeypatch):
    zed = add("Zed")
    add("Amy")
    server.app.config["PROPAGATE_EXCEPTIONS"] = False
    monkeypatch.setitem(server.app.view_functions, "api_accounts_ask", lambda: 1 / 0)
    r = zed.post("/api/accounts/request", json={"username": "x"})
    assert r.status_code == 500 and r.json["ref"] in r.json["error"] and "ZeroDivision" not in r.json["error"]
    journal.write("application", "ERROR", "Something of Amy", user="Amy")
    monkeypatch.setattr(server, "_here", lambda n: True)
    mine = zed.get("/api/diagnostics?account=Amy&level=ERROR").json
    assert [e["id"] for e in mine["entries"]] == [r.json["ref"]] and mine["accounts"] == ["Zed"] and mine["boss"] is False
    assert "Amy" not in json.dumps(mine) and "trace" not in mine["entries"][0]
    assert zed.get("/api/diagnostics?q=division").json["total"] == 1 and zed.get("/api/diagnostics?q=Traceback").json["total"] == 0
    all_ = boss.get("/api/diagnostics?level=ERROR").json
    mine_too = next(e for e in all_["entries"] if e["id"] == r.json["ref"])
    assert "ZeroDivisionError" in mine_too["trace"] and len(all_["entries"]) == 2 and mine_too["code"] == "PROGRAM_ERROR"
    assert server.app.test_client().get("/api/diagnostics").status_code == 401


def test_a_refused_change_is_on_record_with_who_and_why(home, boss, add):
    zed = add("Zed")
    assert zed.post("/api/accounts/delete", json={"username": "admin", "password": "geheim"}).status_code == 403
    e = next(e for e in _all(home, kind="activity")["entries"] if "refused" in e["message"])
    assert e["user"] == "Zed" and "Only the Super Admin" in e["message"] and e["detail"]["username"] == "admin" and "geheim" not in _text(home)


def test_records_of_the_automation_pc_arrive_once(home):
    line = json.dumps({"id": "0123456789ab", "ts": "2026-12-30T10:00:00.000", "kind": "worker", "level": "WARNING", "message": "The server cannot be reached", "x_token": "geheim"})
    spaces.keep_records([line, line, "no json", json.dumps({"id": "../../x", "ts": "2026-12-30", "kind": "worker"}), json.dumps({"id": "0123456789ac", "ts": "2026-12-30", "kind": "../evil"})])
    spaces.keep_records(None)
    assert _all(home, kind="worker")["total"] == 1 and "geheim" not in _text(home) and _all(home)["entries"][0]["code"] == "SERVER_UNREACHABLE"


def test_a_crash_on_the_worker_can_be_read_on_the_server(office):
    o = office
    (o.erp / "crash.txt").write_text(BAD)
    o.worker()
    _process(o, "Zed", GOOD, BAD)
    ex = _run(o, "Zed")["exec_id"]
    assert [p["status"] for p in _meta(o, "Zed", ex)["pis"]] == ["matched", "failed"]
    o.until(lambda: not o.get("Zed", "/api/worker/status")[1]["dispatch"]["busy"])
    seen = o.get("admin", f"/api/diagnostics?pi={BAD}&kind=application")[1]["entries"]
    assert len(seen) == 2 and "no window handle" in seen[0]["message"] and "fake_erp.py" in seen[0]["trace"] and seen[0]["account"] == "Zed"      # two tries
    assert "hunter2" not in json.dumps(seen)
    for folder in (o.home("Zed"), o.at / "worker" / "accounts" / "zed"):                    # nor in the log and the reports of the run
        assert [p.name for p in folder.rglob("*") if p.is_file() and b"hunter2" in p.read_bytes()] == []
    amy = o.get("Amy", "/api/diagnostics?account=Zed")[1]["entries"]
    assert amy and {e["account"] for e in amy} <= {"Amy", ""} and BAD not in json.dumps(amy)          # her own sign-ins only
    mine = o.get("Zed", "/api/diagnostics?level=problems")[1]
    assert mine["total"] and all("trace" not in e for e in mine["entries"])
    assert {"Run started: 2 PI(s) selected for processing"} <= {e["message"] for e in o.get("Zed", "/api/diagnostics?run=" + ex)[1]["entries"]}
    o.until(lambda: any(e["message"] == "The worker is online and ready" for e in o.get("admin", "/api/diagnostics?kind=worker")[1]["entries"]), 30)
    o.worker(False)
    o.until(lambda: any(e["code"] == "WORKER_OFFLINE" for e in o.get("Zed", "/api/diagnostics?kind=worker&level=ERROR")[1]["entries"]), 70)
