"""Pass / send back in the ERP, on a SIMULATED ERP only: the mouse, the keyboard and the window are
replaced, so no test can reach the real one. The screen positions are checked on saved screenshots."""
import copy
import os
import sys
import types
from datetime import datetime, timedelta

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

from piauto import actions, control, execlog, worker
from piauto.erp import approve, capture as cap
from piauto.web import server

LIVE = {"run": {"erp_driver": "desktop"}, "erp": {}}
REMARK = "Please correct the Total PI Amount. ERP: USD 100.00, PI: USD 120.00."


# --- a simulated ERP -----------------------------------------------------------------------------
class FakeErp:
    def __init__(self):
        self.pis = {}                   # number -> {"amount", "status"}
        self.typed, self.focus, self.query = "", None, None
        self.window, self.task, self.remark, self.menu = False, 0, "", None
        self.moved = (76, 35)           # the approval window opens here, as on 27 Dec 2026
        self.saves, self.clicks, self.t = [], [], 1_800_000_000.0
        self.after_save = "ok"          # ok | ignored | message | stays
        self.message = self.stuck_task = self.window_never_opens = self.drop_keys = False
        self.filter = "Pl Submitted..."  # which list the register shows
        self.on_click = None
        self.trouble = ""               # what the ERP says about its session; nothing works meanwhile

    def rows(self):
        return [n for n, p in self.pis.items() if self.query is None or self.query in n]

    def click(self, x, y):
        at = lambda k: self.moved if self.window and k in approve.IN_WINDOW else (0, 0)
        name = next((k for k, (px, py) in approve.POINT.items()
                     if (px + 320 + at(k)[0], py + 60 + at(k)[1]) == (x, y)), "?")
        self.clicks.append(name)
        if self.on_click:
            self.on_click(name)
        assert not self.message, "clicked while the ERP was showing a message"
        if self.trouble:
            return
        if name == "open" and not self.window and not self.window_never_opens and self.rows():
            self.window, self.task, self.remark = True, 0, ""
        elif name == "task_arrow" and self.window:
            self.menu = self.task
        elif name == "cancel" and self.window:
            self.window = False
        elif name == "save" and self.window:
            pi = self.rows()[0]
            self.saves.append((pi, ("pass", "send_back")[self.task], self.remark))
            if self.after_save == "stays":
                return
            self.window = False
            if self.after_save == "message":
                self.message = True
            elif self.after_save == "ok":
                del self.pis[pi]
        self.focus = {"search": "search", "remark": "remark"}.get(name) if name in ("search", "remark") else None

    def press(self, key, _pause=True):
        assert not self.message, "a key was pressed while the ERP was showing a message"
        if key == "enter" and self.menu is not None:
            self.task, self.menu = (0 if self.stuck_task else self.menu), None
        elif key == "enter" and self.focus == "search":
            self.query = self.typed
        elif self.menu is not None and key in ("home", "down"):
            self.menu = 0 if key == "home" else 1
        elif key == "delete":
            if self.focus == "search":
                self.typed = ""
            elif self.focus == "remark":
                self.remark = ""

    def write(self, s, _pause=True):
        if self.focus == "search":
            self.typed += s
        elif self.focus == "remark" and not self.drop_keys:
            self.remark += s

    def read(self, ox, oy, box, psm=7):
        self.t += 0.2
        at = lambda k: self.moved if self.window and k in approve.IN_WINDOW else (0, 0)
        name = next((k for k, b in approve.BOX.items() if tuple(v + at(k)[i % 2] for i, v in enumerate(b)) == box), None)
        if name is None or self.trouble:
            return ""                   # looked where nothing is
        rows = self.rows()
        first = self.pis[rows[0]] if rows else {}
        if self.window and name in ("window", "submitted", "task", "remark", "save", "cancel"):
            return {"window": "| Win Approval", "submitted": "PI Submitted By Dated-24-DEC-26 by X>>",
                    "task": ("Pl Verified By Team ERP", "P| Send Back To Merchant")[self.task],
                    "remark": self.remark, "save": "<< Save", "cancel": "Cancel"}[name]
        if name == "filter":
            return self.filter
        return {"number": (rows[0] if rows else "").replace("PI/", "PV"), "records": str(len(rows)),
                "amount": f"{first['amount']:,.2f}" if first else "",
                "status": first.get("status", "")}.get(name, "")


@pytest.fixture
def erp(monkeypatch):
    e = FakeErp()
    e.pis = {"PI/ATA-1/2026": {"amount": 201.5, "status": "P| Submitted"},
             "CY261207": {"amount": 5115.0, "status": "P| Submitted"},
             "CY261208": {"amount": 5115.0, "status": "P| Submitted"}}

    def nap(s):
        control.check()
        e.t += s
    clock = types.SimpleNamespace(time=lambda: e.t, wall=lambda: e.t, sleep=nap)
    pag = types.ModuleType("pyautogui")
    pag.click, pag.press, pag.typewrite, pag.hotkey = e.click, e.press, e.write, lambda *a, **k: None
    pag.at = None
    pag.moveTo, pag.mouseDown = lambda x, y: setattr(pag, "at", (x, y)), lambda: None
    pag.mouseUp = lambda: pag.click(*pag.at)
    monkeypatch.setattr(approve, "HOLD", 0)
    pag.screenshot = lambda *a, **k: types.SimpleNamespace(save=lambda p: None)
    monkeypatch.setitem(sys.modules, "pyautogui", pag)
    monkeypatch.setattr(approve, "time", clock)
    monkeypatch.setattr(cap, "_find_forms_hwnd", lambda *a: 1)
    monkeypatch.setattr(cap, "_minimize_safari", lambda: None)
    monkeypatch.setattr(cap, "_focus_frame", lambda h: (320, 60, 1600, 980))
    monkeypatch.setattr(cap, "_screen", lambda ox, oy: "register")
    monkeypatch.setattr(cap, "_read_box", e.read)
    monkeypatch.setattr(cap, "session_trouble", lambda: e.trouble)
    monkeypatch.setattr(cap, "session_ready", lambda: e.trouble)
    monkeypatch.setattr(approve, "_shift", lambda ox, oy: e.moved if e.window else None)
    monkeypatch.setattr(approve, "_picture", lambda ox, oy: e.message)
    monkeypatch.setattr(approve, "_covered", lambda a, b: a != b)
    return e


def test_pass_selects_verified_and_writes_no_remark(erp):
    assert "No longer in the list" in approve.act("pass", "PI/ATA-1/2026", 201.5)
    assert erp.saves == [("PI/ATA-1/2026", "pass", "")]
    assert "remark" not in erp.clicks and erp.clicks.count("save") == 1


def test_send_back_selects_the_task_and_writes_the_remark(erp):
    approve.act("send_back", "CY261207", 5115.0, REMARK)
    assert erp.saves == [("CY261207", "send_back", REMARK)] and "CY261208" in erp.pis


@pytest.mark.parametrize("change, pi, amount, why", [
    ({}, "CY26120", 5115.0, "did not show exactly this one PI"),            # finds two PIs
    ({}, "CY261299", 5115.0, "did not show exactly this one PI"),           # not in the list
    ({}, "CY261207", 5114.0, "amount 5,115.00"),                            # changed since the check
    ({"status": "PI Verified"}, "CY261207", 5115.0, "not waiting for approval"),
])
def test_a_pi_that_is_not_exactly_the_checked_one_is_not_opened(erp, change, pi, amount, why):
    erp.pis["CY261207"].update(change)
    with pytest.raises(approve.Refused, match=why):
        approve.act("pass", pi, amount)
    assert erp.saves == [] and "open" not in erp.clicks


def test_a_wrong_task_or_a_lost_remark_is_cancelled_not_saved(erp):
    erp.stuck_task = True
    with pytest.raises(approve.Refused, match="could not be set"):
        approve.act("send_back", "CY261207", 5115.0, REMARK)
    erp.stuck_task, erp.drop_keys = False, True
    with pytest.raises(approve.Refused, match="remark"):
        approve.act("send_back", "CY261207", 5115.0, REMARK)
    assert erp.saves == [] and not erp.window and erp.clicks.count("cancel") == 2


def test_a_pass_never_has_a_remark_and_a_send_back_always_has_one(erp):
    for args in (("pass", "CY261207", 5115.0, "x"), ("send_back", "CY261207", 5115.0, ""), ("other", "CY261207", 5115.0)):
        with pytest.raises(approve.Refused):
            approve.act(*args)
    assert erp.clicks == []


@pytest.mark.parametrize("what", ["ignored", "message", "stays"])
def test_an_unclear_result_after_save_is_never_called_done(erp, what):
    erp.after_save = what
    with pytest.raises(approve.Unconfirmed):
        approve.act("pass", "CY261207", 5115.0)
    assert erp.clicks.count("save") == 1                         # never pressed a second time


@pytest.mark.parametrize("moved", [(0, 0), (76, 35), (-40, 12), (120, -20)])
def test_save_is_pressed_wherever_the_approval_window_opens(erp, moved):
    """27 Dec 2026: the window opened 76 to the right and 35 lower, was not seen, and nothing was saved."""
    erp.moved = moved
    approve.act("pass", "PI/ATA-1/2026", 201.5)
    approve.act("send_back", "CY261207", 5115.0, REMARK)
    assert erp.saves == [("PI/ATA-1/2026", "pass", ""), ("CY261207", "send_back", REMARK)]
    assert erp.clicks.count("save") == 2 and "?" not in erp.clicks


def test_an_empty_window_that_was_left_open_is_cancelled_first(erp):
    erp.query, erp.window, erp.task = "CY261208", True, 1        # of another PI, nothing written in it
    approve.act("pass", "CY261207", 5115.0)
    assert erp.clicks[0] == "cancel" and erp.saves == [("CY261207", "pass", "")]


def test_nothing_is_clicked_when_the_erp_is_not_ready(erp, monkeypatch):
    erp.window, erp.remark = True, "somebody is writing this"
    with pytest.raises(approve.Halt, match="already open"):
        approve.act("pass", "CY261207", 5115.0)
    erp.window = False
    for screen in ("entry", "home", None, "unknown"):
        monkeypatch.setattr(cap, "_screen", lambda ox, oy, s=screen: s)
        with pytest.raises(approve.Halt):
            approve.act("pass", "CY261207", 5115.0)
    assert erp.clicks == []


# --- the decision --------------------------------------------------------------------------------
def _pi(number, status, **more):
    good = status == "matched"
    st = {k: {"state": "done"} for k, _ in execlog.STAGES}
    if not good:
        st["crosscheck"] = st["result"] = {"state": "mismatch"}
    return {"id": number, "pi_number": number, "status": status, "stages": st, "amount": 5115.0,
            "finished": datetime.now().isoformat(timespec="milliseconds"), "remark": "", "supplier": "S", "pi_date": "2026-12-20",
            "short_remark": "" if good else REMARK, "mismatch_fields": [] if good else ["total_amount"],
            "checks": [{"label": "Total PI Amount", "erp": "100", "pi": "100" if good else "120", "ok": good, "note": ""}],
            **more}


def _decide(p, **k):
    meta = {"exec_id": "e", "pis": [p]}
    from piauto.parse.normalize import normalize_pi_number as norm
    return actions.decide(meta, 0, latest={norm(p["pi_number"]): ("e", 0)}, **k)


def test_only_a_clean_match_is_passed_and_only_a_clean_mismatch_is_sent_back():
    assert _decide(_pi("CY261207", "matched"))["action"] == "pass"
    assert _decide(_pi("CY261207", "matched"))["remark"] == ""
    d = _decide(_pi("CY261207", "mismatched"))
    assert (d["action"], d["remark"]) == ("send_back", REMARK)


@pytest.mark.parametrize("status, change", [
    ("failed", {}), ("stopped", {}), ("pending", {}), ("processing", {}),
    ("matched", {"mismatch_fields": ["total_amount"]}),                       # contradicts itself
    ("matched", {"checks": [{"label": "x", "ok": False}]}), ("matched", {"checks": []}),
    ("matched", {"amount": None}), ("matched", {"finished": None}),
    ("matched", {"finished": (datetime.now() - timedelta(hours=25)).isoformat()}),
    ("mismatched", {"mismatch_fields": []}), ("mismatched", {"short_remark": ""}),
    ("mismatched", {"mismatch_fields": ["pi_number"]}), ("mismatched", {"scan": 80}),
    ("matched", {"scan": True}),                                              # read before the strict scan check
    ("mismatched", {"doubt": "Total Quantity: the PI's own lines add up to the ERP's 100"}),
    ("mismatched", {"unclear": ["poor scan"]}),
    ("mismatched", {"checks": [{"label": "x", "ok": True}]}),
])
def test_everything_else_is_left_for_a_person(status, change):
    d = _decide(_pi("CY261207", status, **change))
    assert d["action"] is None and d["reason"]


def test_a_scan_is_sent_back_only_when_its_difference_was_proven():
    assert _decide(_pi("CY261207", "mismatched", scan=True))["action"] is None
    assert _decide(_pi("CY261207", "mismatched", scan=True, scan_proven=True, scan_dir="scans/x"))["action"] == "send_back"
    d = _decide(_pi("CY261207", "review", scan=True))
    assert d["action"] is None and "Manual Review" in d["reason"]


def test_a_document_that_was_not_read_is_not_a_reason_to_act():
    for status in ("matched", "mismatched"):
        p = _pi("CY261207", status)
        p["stages"]["attachment_extracted"] = {"state": "failed"}
        assert _decide(p)["action"] is None


def test_older_double_and_finished_pis_are_not_acted_on_again():
    p = _pi("CY261207", "matched")
    meta = {"exec_id": "e", "pis": [p, copy.deepcopy(p)]}
    assert actions.decide(meta, 0, latest={"CY261207": ("e", 0)})["action"] is None
    assert actions.decide({"exec_id": "e", "pis": [p]}, 0, latest={"CY261207": ("newer", 0)})["action"] is None
    for result, allowed in (("done", None), ("unconfirmed", None), ("saving", None), ("refused", "pass"), ("stopped", "pass")):
        past = [{"action": "pass", "pi_number": "CY261207", "result": result,
                 "ts": (datetime.now() + timedelta(seconds=5)).isoformat()}]
        assert _decide(p, past=past)["action"] == allowed, result


# --- switch, confirmation, worker and record ------------------------------------------------------
@pytest.fixture
def run(tmp_path, monkeypatch, erp):
    jobs = tmp_path / "jobs"
    for name, sub in (("JOBS_DIR", ""), ("QUEUE_DIR", "queue"), ("DONE_DIR", "done"), ("RUNNING", "running.json"),
                      ("CONTROL", "control.json"), ("WORKER", "worker.json")):
        monkeypatch.setattr(worker, name, str(jobs / sub) if sub else str(jobs))
    root = str(tmp_path / "ex")
    monkeypatch.setattr(worker, "EXEC_ROOT", root)
    monkeypatch.setattr(execlog, "EXEC_ROOT", root)
    monkeypatch.setattr(execlog, "INDEX", os.path.join(root, "index.jsonl"))
    real_read = execlog.read_meta
    monkeypatch.setattr(execlog, "read_meta", lambda e, r=root: real_read(e, r))
    monkeypatch.setattr(actions, "CONFIG", str(tmp_path / "actions.yaml"))
    monkeypatch.setattr(actions, "LOG", str(tmp_path / "actions.jsonl"))
    monkeypatch.setattr(server.cs, "get_settings", lambda: LIVE)
    again = {}                                                           # PI number -> why the second look says no
    monkeypatch.setattr(actions, "recheck", lambda p, d, cap_dir: again.get(p["pi_number"], ""))
    monkeypatch.setattr(server, "_kick_worker", lambda *a: "test")
    monkeypatch.setattr(server, "_refresh_worker", lambda: True)
    log = execlog.ExecutionLog("exec-1", root=root)
    log.meta["pis"] = [_pi("CY261207", "matched"), _pi("CY261208", "mismatched"), _pi("CY261209", "failed")]
    log.finish(state="done", message="1 matched")
    c = server.app.test_client()
    with c.session_transaction() as s:
        s["user"] = "admin"
    return types.SimpleNamespace(c=c, erp=erp, root=root, again=again)


def _todo(run):
    return [{k: r[k] for k in ("index", "action", "remark")}
            for r in run.c.get("/api/actions?exec_id=exec-1").json["plan"] if r["action"]]


def _confirm(run, items=None):
    return run.c.post("/api/actions/confirm", json={"exec_id": "exec-1", "items": _todo(run) if items is None else items})


def _results(run):
    return {e["pi_number"]: e["result"] for e in reversed(run.c.get("/api/actions").json["log"])
            if e["action"] != "switch"}


def test_the_switch_is_off_by_default_and_never_on_by_mistake(run):
    assert run.c.get("/api/actions").json["enabled"] is False and run.c.get("/api/status").json["auto_actions"] is False
    assert worker.list_queue() == [] and run.erp.clicks == []
    for bad in ("true", 1, None):
        assert run.c.post("/api/actions/switch", json={"enabled": bad}).status_code == 400
    with open(actions.CONFIG, "w") as f:
        f.write("enabled: 'yes please'")
    assert not actions.enabled()


def test_confirmed_pis_are_done_and_every_action_is_recorded(run):
    run.c.post("/api/actions/switch", json={"enabled": True})
    assert worker.list_queue() == [] and run.erp.clicks == []            # ON alone does nothing
    assert _confirm(run).json["count"] == 2 and run.erp.clicks == []
    worker.process_one(settings=LIVE)
    assert run.erp.saves == [("CY261207", "pass", ""), ("CY261208", "send_back", REMARK)]
    log = run.c.get("/api/actions").json["log"]
    e = next(x for x in log if x["pi_number"] == "CY261208")
    assert (e["status"], e["task"], e["remark"], e["result"], e["by"]) == (
        "mismatched", "PI Send Back To Merchant", REMARK, "done", "admin") and e["ts"]
    assert log[-1]["message"].endswith("ON")
    meta = execlog.read_meta("exec-1")
    assert meta["state"] == "done" and meta["message"] == "1 matched" and "acting" not in meta
    assert meta["pis"][0]["erp_action"]["result"] == "done"
    csv = run.c.get("/api/actions/log.csv").data.decode("utf-8-sig")
    assert "PI number" in csv and REMARK in csv
    assert _todo(run) == [] and _confirm(run, [{"index": 0, "action": "pass", "remark": ""}]).status_code == 409


def test_a_list_that_is_not_what_the_server_decided_is_refused_as_a_whole(run):
    actions.set_enabled(True)
    ok = {"index": 0, "action": "pass", "remark": ""}
    for bad in ({"index": 0, "action": "send_back", "remark": REMARK},   # send back a matched PI
                {"index": 1, "action": "pass", "remark": ""},            # pass a mismatched PI
                {"index": 1, "action": "send_back", "remark": "other"}, {"index": 2, "action": "pass", "remark": ""},
                {"index": 9, "action": "pass", "remark": ""}, ok):
        assert _confirm(run, [ok, bad]).status_code == 409
    assert _confirm(run, []).status_code == 400
    assert worker.list_queue() == [] and _results(run) == {}


def test_a_result_that_changes_after_the_confirmation_is_not_acted_on(run):
    actions.set_enabled(True)
    _confirm(run)
    log = execlog.ExecutionLog.reopen("exec-1", run.root)
    log.meta["pis"][0].update(_pi("CY261207", "mismatched"))
    log._flush_meta()
    worker.process_one(settings=LIVE)
    assert run.erp.saves == [("CY261208", "send_back", REMARK)]
    assert _results(run) == {"CY261207": "refused", "CY261208": "done"}


@pytest.fixture
def user(monkeypatch):
    """Somebody at the panel: whenever the run has paused by itself, ``user.does()`` happens and Resume is pressed."""
    u = types.SimpleNamespace(does=lambda: None, pauses=[])

    def gate(log, *a, **k):
        def passing(_):
            if (worker.read_control() or {}).get("command") == "pause":
                u.pauses.append(log.meta.get("pause_note") or "")
                assert len(u.pauses) < 20, "the run never went on"
                u.does()
                worker.send_control("resume")
        return control.Gate(log, worker.read_control, worker.clear_control, lambda: worker.send_control("pause"), passing)
    monkeypatch.setattr(worker, "_gate", gate)
    return u


def test_switching_off_stops_and_a_message_after_save_waits_for_the_user(run, user):
    actions.set_enabled(True)
    _confirm(run)
    actions.set_enabled(False)
    worker.process_one(settings=LIVE)
    assert run.erp.clicks == [] and set(_results(run).values()) == {"stopped"}
    actions.set_enabled(True)
    run.erp.after_save = "message"
    def answer():                                                        # the ERP refused the save
        run.erp.message, run.erp.after_save = False, "ok"
    user.does = answer
    assert _confirm(run).status_code == 200                              # nothing had been done
    worker.process_one(settings=LIVE)
    assert len(user.pauses) == 1 and "message after Save" in user.pauses[0]
    # the other PI went on, then the first one was looked up, still waiting there, and passed
    assert run.erp.saves == [("CY261207", "pass", ""), ("CY261208", "send_back", REMARK), ("CY261207", "pass", "")]
    assert _results(run) == {"CY261207": "done", "CY261208": "done"}


@pytest.mark.parametrize("at, result, saves", [("open", "stopped", 0), ("save", "unconfirmed", 1)])
def test_stop_before_and_after_save(run, at, result, saves):
    actions.set_enabled(True)
    _confirm(run)
    run.erp.on_click = lambda name: name == at and worker.send_control("stop")
    worker.process_one(settings=LIVE)
    assert len(run.erp.saves) == saves
    assert _results(run) == {"CY261207": result, "CY261208": "stopped"}


# --- the bulk action: select, summary, confirm --------------------------------------------------------
def _summary(run, *indexes):
    return run.c.post("/api/actions/summary", json={"exec_id": "exec-1", "indexes": list(indexes)})


def test_the_summary_counts_and_changes_nothing(run):
    actions.set_enabled(True)
    s = _summary(run, 0, 1, 2).json
    assert (s["pass"], s["send_back"], s["left_out"]) == (1, 1, 1)
    assert [r["pi_number"] for r in s["rows"] if not r["action"]] == ["CY261209"]       # its check failed
    assert worker.list_queue() == [] and run.erp.clicks == [] and _results(run) == {}
    for bad in ([], "all", [True], ["0"]):
        assert run.c.post("/api/actions/summary", json={"exec_id": "exec-1", "indexes": bad}).status_code == 400
    assert run.c.post("/api/actions/summary", json={"exec_id": "../x", "indexes": [0]}).status_code == 404


def test_a_pi_that_a_second_look_doubts_is_left_out_and_the_rest_goes_on(run):
    actions.set_enabled(True)
    items = _todo(run)
    run.again["CY261207"] = "A second look at the saved documents gives MISMATCH"
    s = _summary(run, 0, 1).json
    assert (s["pass"], s["send_back"], s["left_out"]) == (0, 1, 1)
    _confirm(run, items)                                                  # even when it was confirmed before
    worker.process_one(settings=LIVE)
    assert run.erp.saves == [("CY261208", "send_back", REMARK)]
    assert _results(run) == {"CY261207": "refused", "CY261208": "done"}


def test_only_the_selected_pi_is_touched_and_its_result_is_kept(run):
    actions.set_enabled(True)
    plain = lambda: [{k: v for k, v in p.items() if k != "erp_action"} for p in execlog.read_meta("exec-1")["pis"]]
    before, counts = plain(), execlog.read_meta("exec-1")["counts"]
    _confirm(run, [i for i in _todo(run) if i["index"] == 1])
    b = run.c.get("/api/actions?exec_id=exec-1").json["batch"]
    assert (b["total"], b["waiting"], b["done"]) == (1, 1, 0)
    worker.process_one(settings=LIVE)
    assert run.erp.saves == [("CY261208", "send_back", REMARK)] and "CY261207" in run.erp.pis
    meta = execlog.read_meta("exec-1")
    assert plain() == before and meta["counts"] == counts                 # validation results untouched
    view = run.c.get("/api/actions?exec_id=exec-1").json
    b = view["batch"]
    assert (b["total"], b["waiting"], b["done"], b["sent_back"], b["passed"]) == (1, 0, 1, 1, 0)
    assert [r["action"] for r in view["plan"]] == ["pass", None, None]    # no second time


def test_one_pi_after_the_other_in_the_order_of_the_run(run):
    actions.set_enabled(True)
    _confirm(run, list(reversed(_todo(run))))
    worker.process_one(settings=LIVE)
    seen = []
    with open(actions.LOG, encoding="utf-8") as f:
        for line in f:
            e = __import__("json").loads(line)
            if e["action"] != "switch" and e["result"] != "confirmed":
                seen.append((e["pi_number"], e["result"]))
    assert seen == [("CY261207", "saving"), ("CY261207", "done"), ("CY261208", "saving"), ("CY261208", "done")]


REAL = os.path.join(HERE, "real_pairs")


# --- a send back chosen by the user -----------------------------------------------------------------
def _own(index, remark="Wrong shade on the PI, please correct", **more):
    return {"index": index, "action": "send_back", "remark": remark, "by_hand": True, **more}


def test_the_user_can_send_back_a_matched_pi_with_an_own_remark(run, monkeypatch):
    monkeypatch.setattr(actions, "recheck", lambda *a: pytest.fail("a decision of the user is not a verdict to repeat"))
    actions.set_enabled(True)
    before = copy.deepcopy(execlog.read_meta("exec-1", run.root)["pis"][0])
    first = _todo(run)[0]
    assert first["action"] == "pass"                                      # what the check itself says stays a pass
    assert _confirm(run, [_own(0, "  Wrong shade \u2013 please\n correct ")]).json["count"] == 1
    worker.process_one(settings=LIVE)
    assert run.erp.saves == [(before["pi_number"], "send_back", "Wrong shade - please correct")]
    e = next(x for x in actions.history() if x["action"] == "send_back")
    assert (e["result"], e["by_hand"], e["status"], e["by"]) == ("done", True, "matched", "admin")
    assert ",Person," in actions.to_csv([e]) and ",Check result," in actions.to_csv([{**e, "by_hand": False}])
    after = execlog.read_meta("exec-1", run.root)["pis"][0]
    assert after.pop("erp_action")["by_hand"] is True and after == before  # the result of the check is kept


@pytest.mark.parametrize("item, why", [
    (_own(0, ""), "Write a remark"), (_own(0, " .. -- "), "Write a remark"), (_own(0, None), "Write a remark"),
    (_own(0, "x" * 301), "longer than"), (_own(0, "\u09ad\u09c1\u09b2 please correct"), "cannot be typed"),
    (_own(99), ""), (_own(0, action="pass"), "changed"), (_own(1, action="pass"), "changed"),
    (_own(0, by_hand="yes"), "changed"), (_own(0, by_hand=False), "changed")])
def test_a_send_back_by_hand_needs_a_remark_and_there_is_no_pass_by_hand(run, item, why):
    actions.set_enabled(True)
    r = _confirm(run, [item])
    assert r.status_code == 409 and why in r.json["error"]
    assert worker.list_queue() == [] and run.erp.clicks == []


def test_a_decision_by_hand_does_not_lift_the_safety_checks(run):
    assert not actions.enabled()                                          # a person's decision does not need the switch
    assert _confirm(run, [_own(0), _own(0)]).status_code == 409           # twice in one list
    assert _confirm(run, [_own(0)]).status_code == 200
    assert _confirm(run, [_own(0)]).status_code == 409                    # already confirmed
    worker.process_one(settings=LIVE)
    assert _confirm(run, [_own(0)]).status_code == 409 and len(run.erp.saves) == 1   # already done
    now = datetime.now()
    p = _pi("A1", "matched")
    meta = {"exec_id": "e", "pis": [p]}
    known = {"latest": {actions.norm("A1"): ("e", 0)}, "past": [], "now": now}
    act = lambda change, **k: actions.by_hand({**meta, **k, "pis": [{**p, **change}]}, 0, "Please correct it", **known)["action"]
    assert act({}) == act({"status": "review"}) == act({"status": "mismatched"}) == act({"doubt": "x"}) == "send_back"
    assert act({"status": "failed"}) is act({"amount": None}) is act({}, simulate=True) is None
    assert act({"finished": (now - timedelta(hours=25)).isoformat()}) is None


def test_the_same_remark_is_shown_offered_and_sent(run):
    """Per-PI Status and Copy remark show ``fix``; the summary fills it in; the worker types it."""
    actions.set_enabled(True)
    plan = run.c.get("/api/actions?exec_id=exec-1").json["plan"]
    rows = _summary(run, 0, 1).json["rows"]
    assert plan[1]["fix"] == plan[1]["remark"] == rows[1]["fix"] == rows[1]["remark"] == REMARK
    assert _confirm(run, _todo(run)[1:]).status_code == 200
    worker.process_one(settings=LIVE)
    assert run.erp.saves == [("CY261208", "send_back", REMARK)]


def test_there_is_no_ready_made_remark_without_a_certain_difference(run):
    rows = _summary(run, 0, 1, 2).json["rows"]
    assert rows[0]["fix"] == "" and "nothing to correct" in rows[0]["no_fix"]   # PASS
    assert rows[2]["fix"] == "" and rows[2]["no_fix"]                          # its check failed
    none = lambda **more: actions.fix(_pi("A1", more.pop("status", "mismatched"), **more), "")
    text, why = none(status="review")
    assert text == "" and "Manual Review" in why
    for more in ({"doubt": "Total Quantity: the PI's own lines add up to the ERP's 100"}, {"scan": True},
                 {"unclear": ["x"]}, {"mismatch_fields": ["attachment"], "checks": []},
                 {"checks": [{"label": "Total PI Amount", "erp": "100", "pi": "(blank)", "ok": False, "note": ""}]},
                 {"checks": [{"label": "Total PI Amount", "erp": "100", "pi": "120", "ok": False, "unclear": True, "note": ""}]}):
        text, why = none(**more)
        assert text == "" and why and "check this PI again and submit" not in why
    assert none(scan=True, scan_proven=True) == (REMARK, "")


def test_an_attachment_of_another_pi_is_not_a_list_of_mistakes():
    wrong = [{"label": k, "erp": e, "pi": p, "ok": False, "note": ""} for k, e, p in (
        ("PI Number", "A1", "B7"), ("PI Date", "2026-12-01", "2026-12-09"), ("Total PI Amount", "10.0", "55.0"))]
    assert "another PI" in actions.fix(_pi("A1", "mismatched", checks=wrong), "")[1]
    assert actions.fix(_pi("A1", "mismatched", checks=wrong[:1]), "")[0] == "Please correct the PI Number. ERP: A1, PI: B7."


def test_a_stored_remark_that_no_longer_holds_is_shown_nowhere():
    old = _documents("K2612233", "mismatched", "K2612233.pdf", "K2612233.xls", mismatch_fields=["discount_charge"],
                     short_remark="Please correct: Discount/charge ERP 0 vs PI 336.",
                     checks=[{"label": "Discount / Charge", "erp": "0.0", "pi": "336.0", "ok": False, "note": ""}])
    text, why = actions.fix(old, REAL)
    assert text == "" and "gives PASS" in why
    d = actions.settle(old, {"action": "send_back", "remark": old["short_remark"], "reason": ""}, REAL)
    assert d["action"] is None and d["remark"] == ""


def _documents(number, status, erp_pdf, pi_pdf, **more):
    p = _pi(number, status, **more)
    p["stages"]["preview_opened"]["message"], p["stages"]["attachment_opened"]["message"] = (
        f"Saved as {erp_pdf}", f"Saved as {pi_pdf}")
    return p


TAG = ("Please correct the Item Description. ERP: PRICE TAG IDTMXP-HT202, 42X8"
       "5 MM, PI: IDTMXP-HT202 RFID HANGTAG 42X85 MM 35-27-1314.")


def test_the_second_look_reads_the_saved_documents():
    look = lambda p, action, remark="": actions.recheck(p, {"action": action, "remark": remark}, REAL)
    ok = _documents("26JC6525", "matched", "26JC6525.pdf", "26JC6525 (2).pdf")
    assert look(ok, "pass") == ""
    # the stored MISMATCH of 27 Dec 2026: "Total 1 6,405" had been read as 6,405
    assert "gives PASS" in look(ok, "send_back", "Please correct: Total qty ERP 16405 vs PI 6405.")
    tag = _documents("211226-6520", "mismatched", "211226-6520.pdf", "211226-6520 (2).pdf")
    assert look(tag, "send_back", TAG) == "" and actions.fix(tag, REAL) == (TAG, "")
    assert "another remark" in look(tag, "send_back", "Please correct: Supplier mismatch.")
    assert "gives MISMATCH" in look(tag, "pass")
    other = _documents("CY261207", "matched", "26JC6525.pdf", "26JC6525 (2).pdf")
    assert "another PI" in look(other, "pass")
    assert "not found" in look(_documents("X-1", "matched", "gone.pdf", "gone (2).pdf"), "pass")
    assert "not found" in look(_documents("X-1", "matched", "../test_actions.py", "26JC6525.pdf"), "pass")


def test_a_worker_that_was_killed_is_not_reported_as_waiting(run):
    base = {"action": "pass", "pi_number": "A", "job_id": "gone"}
    actions.record({**base, "id": "1", "result": "saving"})
    actions.record({**base, "id": "2", "result": "confirmed"})
    actions.record({**base, "id": "3", "result": "done"})
    actions.record({**base, "id": "3", "result": "confirmed"})           # the panel wrote its line late
    assert {e["id"]: e["result"] for e in actions.history()} == {"1": "unconfirmed", "2": "stopped", "3": "done"}


def test_the_new_pages_need_a_login():
    c = server.app.test_client()
    assert c.post("/api/actions/switch", json={"enabled": True}).status_code == 401
    assert c.post("/api/actions/confirm", json={}).status_code == 401


# --- the positions, on the user's own screenshots --------------------------------------------------
def test_the_approval_window_is_read_from_the_screenshots():
    from piauto.extract import ocr
    if not ocr.available():
        pytest.skip("text recognition not installed")
    import pytesseract
    from PIL import Image

    def read(shot, name, psm=7):                                         # as capture._read_box does
        im = Image.open(os.path.join(HERE, "screens", shot))
        dx, dy = (approve.find_window(im) or (0, 0)) if name in approve.IN_WINDOW else (0, 0)
        im = im.convert("L").crop(tuple(v + (dx, dy)[i % 2] for i, v in enumerate(approve.BOX[name])))
        return pytesseract.image_to_string(im.resize((im.width * 4, im.height * 4), Image.LANCZOS),
                                           config=f"--psm {psm}").strip()
    where = {s: approve.find_window(Image.open(os.path.join(HERE, "screens", s + ".png"))) for s in (
        "approval_pass", "approval_send_back", "approval_with_remark", "approval_moved", "approval_moved_send_back",
        "register_one_pi")}
    assert where == {"approval_pass": (0, 0), "approval_send_back": (0, 0), "approval_with_remark": (0, 0),
                     "approval_moved": (76, 35), "approval_moved_send_back": (71, 30), "register_one_pi": None}
    for shot, task in (("approval_pass.png", "pass"), ("approval_send_back.png", "send_back"),
                       ("approval_moved.png", "pass"), ("approval_moved_send_back.png", "send_back")):
        assert "Win Approval" in read(shot, "window") and "Submitted" in read(shot, "submitted")
        assert approve.fold(read(shot, "task")) == approve.fold(actions.TASKS[task])
        assert "Save" in read(shot, "save") and "Cancel" in read(shot, "cancel")
    one = "register_one_pi.png"
    assert read(one, "window") == "" or "Approval" not in read(one, "window")
    assert approve.fold(read(one, "number")) == approve.fold("A&E-BD-S0726680") and read(one, "records") == "1"
    assert approve._amount(read(one, "amount")) == 5690.20 and "Submitted" in read(one, "status")
    want = ("Please correct: Total Quantity (ERP 3160, PI 3180); Total PI Amount (ERP 1,420.50, PI 1,430.00); "
            "Item Description (ERP PRICE TAG, PI RFID HANGTAG).")
    assert approve.same_text(want, read("approval_with_remark.png", "remark", 6))
    assert not approve.same_text(want, read("approval_send_back.png", "remark", 6))
