"""Automatic pass / send back after each check, the lost ERP session and the one retry at the end. Real documents,
real reader, engine, rules, worker, record and API; the ERP screen, its session and the captures are SIMULATED."""
import json
import os
import sys

from dataclasses import replace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

from piauto import actions, control, execlog, livecheck, worker
from piauto.erp import approve, capture as cap, grid
from piauto.web import server
from test_actions import LIVE, erp, user  # noqa: F401 - fixtures

DOCS = os.path.join(HERE, "real_pairs")
with open(os.path.join(DOCS, "truth.json"), encoding="utf-8") as _f:
    TRUTH = json.load(_f)
GOOD, BAD, ALSO = "MT2304426", "211226-6520", "K2612233"           # PASS, MISMATCH (price tag / hang tag), PASS


class Bot:
    def __init__(self, erp, tmp_path):
        self.erp, self.tmp, self.opened, self.broken, self.before = erp, tmp_path, [], {}, None

    def run(self, *pis):
        self.job = worker.enqueue_job("manual", selected_pis=list(pis), skip_login=True, by="admin")
        self.exec_id = worker.process_one(settings=LIVE)
        return self.meta()

    def meta(self):
        return execlog.read_meta((worker.read_running() or {}).get("exec_id") or self.exec_id, worker.EXEC_ROOT)

    def status(self):
        return [p["status"] for p in self.meta()["pis"]]

    def log(self):
        """Every event of every action, as recorded: (PI, result)."""
        if not os.path.exists(actions.LOG):
            return []
        with open(actions.LOG, encoding="utf-8") as f:
            return [(e["pi_number"], e["result"]) for e in map(json.loads, f) if e["action"] != "switch"]


@pytest.fixture
def bot(tmp_path, monkeypatch, erp, user):
    jobs = tmp_path / "jobs"
    for name, sub in (("JOBS_DIR", ""), ("QUEUE_DIR", "queue"), ("DONE_DIR", "done"), ("RUNNING", "running.json"),
                      ("CONTROL", "control.json"), ("WORKER", "worker.json")):
        monkeypatch.setattr(worker, name, str(jobs / sub) if sub else str(jobs))
    root = str(tmp_path / "ex")
    for name, val in (("EXEC_ROOT", root), ("CAP_DIR", str(tmp_path / "cap")), ("REPORT", str(tmp_path / "report.html")),
                      ("RUNLOG", str(tmp_path / "run.jsonl"))):
        monkeypatch.setattr(worker, name, val)
    monkeypatch.setattr(server, "CAP_DIR", str(tmp_path / "cap"))
    monkeypatch.setattr(execlog, "EXEC_ROOT", root)
    monkeypatch.setattr(execlog, "INDEX", os.path.join(root, "index.jsonl"))
    real = execlog.read_meta
    monkeypatch.setattr(execlog, "read_meta", lambda e, r=root: real(e, r))
    monkeypatch.setattr(server.cs, "get_settings", lambda: LIVE)
    monkeypatch.setattr(server, "_kick_worker", lambda *a: "test")
    monkeypatch.setattr(server, "_refresh_worker", lambda: True)
    monkeypatch.setattr(grid, "records_from_cache",
                        lambda: [grid.PIRecord(id=k, pi_number=k, row_index=i) for i, k in enumerate(TRUTH)])
    b = Bot(erp, tmp_path)
    b.user = user
    os.makedirs(tmp_path / "cap")
    import shutil
    from piauto.parse.pi_parser import parse_pi_file
    erp.pis = {k: {"amount": parse_pi_file(os.path.join(DOCS, TRUTH[k]["erp"]), source="erp").total_amount, "status": "P| Submitted"}
               for k in (GOOD, BAD, ALSO)}

    def capture(settings, cap_dir, item, log, cap=None, failures=None):
        pi = item["pi_number"]
        b.opened.append(pi)
        if b.before:
            b.before(pi)
        cb = worker._mk_cb(log, pi, failures)
        cb(step="located", state="done")
        cb(step="preview_opening", state="active")
        if b.broken.get(pi, 0) > 0:
            b.broken[pi] -= 1
            cb(step="preview_opening", state="failed", message="The Preview window did not open in time")
            cb(stage="capture", ok=False, message="The Preview window did not open in time")
            return None
        out = {}
        for side, key in (("preview", "erp"), ("attachment", "pi")):
            src = os.path.join(DOCS, TRUTH[pi][key])
            out[key] = os.path.join(cap_dir, f"{pi}-{side}{os.path.splitext(src)[1]}")
            shutil.copy(src, out[key])
            cb(step=f"{side}_opening", state="done")
            cb(step=f"{side}_opened", state="done", message=f"Saved as {os.path.basename(out[key])}")
        return {"erp_pdf": out["erp"], "att_pdf": out["pi"]}
    monkeypatch.setattr(worker, "_capture_one", capture)
    return b


# --- 1. the action follows each check --------------------------------------------------------------
def test_each_pi_is_acted_on_right_after_its_own_check(bot):
    actions.set_enabled(True)
    acted_when = []
    bot.before = lambda pi: acted_when.append((pi, len(bot.erp.saves)))
    m = bot.run(GOOD, BAD, ALSO)
    assert bot.status() == ["matched", "mismatched", "matched"]
    assert acted_when == [(GOOD, 0), (BAD, 1), (ALSO, 2)]               # done before the next PI is opened
    remark = m["pis"][1]["short_remark"]
    assert bot.erp.saves == [(GOOD, "pass", ""), (BAD, "send_back", remark), (ALSO, "pass", "")]
    assert remark.startswith("Please correct the Item Description. ERP: PRICE TAG ") and "HANGTAG" in remark
    assert [p["erp_action"]["result"] for p in m["pis"]] == ["done"] * 3
    e = actions.history()[0]
    assert e["auto"] is True and e["by"] == "admin" and "acting" not in m
    assert "Check result, automatic" in actions.to_csv([e])


def test_while_the_switch_is_off_nothing_is_touched(bot):
    bot.run(GOOD, BAD)
    assert bot.erp.clicks == [] and bot.log() == []


def test_switching_off_during_the_run_stops_the_actions_but_not_the_checks(bot):
    actions.set_enabled(True)
    bot.before = lambda pi: pi == BAD and actions.set_enabled(False)
    bot.run(GOOD, BAD, ALSO)
    assert bot.status() == ["matched", "mismatched", "matched"] and bot.erp.saves == [(GOOD, "pass", "")]


@pytest.mark.parametrize("change", [{"status": "review"}, {"scan": True, "scan_proven": False}, {"doubt": "The lines add up"},
                                    {"mismatch_fields": ["pi_number"]}, {"short_remark": "", "no_remark": "Not certain"}])
def test_uncertain_results_are_never_acted_on(bot, monkeypatch, change):
    actions.set_enabled(True)
    done = execlog.ExecutionLog.pi_done

    def pi_done(self, *a, **k):
        done(self, *a, **k)
        self._last.update(change)
        self._flush_meta()
    monkeypatch.setattr(execlog.ExecutionLog, "pi_done", pi_done)
    bot.run(BAD)
    assert bot.erp.saves == [] and bot.erp.clicks == [] and bot.log() == []


@pytest.mark.parametrize("misread", [0.0, 20.0, None])
def test_a_misread_amount_is_left_to_the_user_with_the_reason(bot, monkeypatch, misread):
    """What happened to 26JC6382 with its quantity, here with the total amount: 600.00 read as 0."""
    real = livecheck.parse_pi_file

    def parse(path, source="attachment", **k):
        d = real(path, source=source, **k)
        return d if source == "erp" else replace(d, total_amount=misread, lines=[])
    monkeypatch.setattr(livecheck, "parse_pi_file", parse)
    actions.set_enabled(True)
    bot.run(GOOD)
    assert bot.status() == ["review"] and bot.log() == [] and bot.erp.clicks == []
    said = [e["message"] for e in execlog.read_events(bot.exec_id, root=worker.EXEC_ROOT) if e["stage"] == "erp"]
    assert any("Not passed or sent back automatically: Manual Review Required" in m and "Total PI Amount" in m for m in said)


# --- 2. the ERP session ----------------------------------------------------------------------------
@pytest.mark.parametrize("trouble", ["The ERP is logged out and asks for the user name and password.",
                                     "The ERP session has ended (FRM-92102).", "The ERP window is closed."])
def test_a_lost_session_pauses_everything_and_goes_on_after_the_login(bot, monkeypatch, trouble):
    """Lost while the second PI is being acted on. The first login attempt is not enough."""
    actions.set_enabled(True)
    seen, tries = [], []

    def lose(name):
        if name == "open" and len(bot.erp.saves) == 1 and not seen:
            seen.append(name)
            bot.erp.trouble, bot.erp.window = trouble, False
    bot.erp.on_click = lose

    def does():
        tries.append((bot.meta()["state"], bot.status(), len(bot.opened)))
        if len(tries) == 2:                                               # now really signed in
            bot.erp.trouble, bot.erp.query, bot.erp.window = "", None, False
    bot.user.does = does
    bot.run(GOOD, BAD, ALSO)
    assert [t[0] for t in tries] == ["paused", "paused"]                  # Resume without a login changes nothing
    assert tries[0][1] == ["matched", "mismatched", "pending"] and tries[1][2] == 2      # results and queue kept, nothing opened
    assert bot.user.pauses[0].startswith(trouble) and "Sign in" in bot.user.pauses[0]
    assert [s[:2] for s in bot.erp.saves] == [(GOOD, "pass"), (BAD, "send_back"), (ALSO, "pass")]
    assert bot.status() == ["matched", "mismatched", "matched"] and bot.opened == [GOOD, BAD, ALSO]
    assert "pause_note" not in bot.meta()


def test_a_session_lost_after_save_is_looked_up_and_not_saved_twice(bot):
    actions.set_enabled(True)

    def lose(name):
        if name == "save" and not bot.user.pauses:
            bot.erp.after_save, bot.erp.trouble = "ok", "The ERP session has ended (FRM-92102)."
            bot.erp.window = False
            bot.erp.saves.append((GOOD, "pass", ""))                      # the ERP did take it
            del bot.erp.pis[GOOD]
    bot.erp.on_click = lose
    bot.user.does = lambda: setattr(bot.erp, "trouble", "")
    bot.run(GOOD)
    assert bot.erp.saves == [(GOOD, "pass", "")] and bot.erp.clicks.count("save") == 1
    assert bot.log() == [(GOOD, "saving"), (GOOD, "done")]


def test_a_capture_cut_off_by_a_logout_is_started_again_and_not_called_failed(bot):
    """The capture code waits for the login itself and then asks for a fresh start of the same PI."""
    def before(pi):
        if pi == BAD and bot.opened.count(BAD) == 1:
            assert cap.wait_for_login("The ERP session has ended (FRM-92102).")
            raise control.Restart()
    bot.before = before
    m = bot.run(GOOD, BAD, ALSO)
    assert bot.opened == [GOOD, BAD, BAD, ALSO] and len(bot.user.pauses) == 1
    assert bot.status() == ["matched", "mismatched", "matched"] and not any(p.get("history") for p in m["pis"])


def test_stop_works_while_waiting_for_the_login(bot, monkeypatch):
    actions.set_enabled(True)
    bot.before = lambda pi: setattr(bot.erp, "trouble", "The ERP window is closed.")
    real = worker.send_control
    monkeypatch.setattr(worker, "send_control", lambda c: real("stop" if c == "resume" else c))
    m = bot.run(GOOD, BAD)
    assert m["state"] == "stopped" and bot.status() == ["matched", "pending"] and bot.erp.saves == []


def test_what_counts_as_a_lost_session():
    for text in ("Log On\nUser Name :\nPassword :\nOK Cancel", "FRM-92102: A network error has occurred.", "FRM-92050",
                 "ORA-02396: exceeded maximum idle time, please connect again", "Your session has expired",
                 "Connection to the server was lost"):
        assert cap.lost_session(text), text
    for text in ("", "GR_1317 : PI Register Company Name : Ananta Companies User: ZOBAYER PI Submitted",
                 "Win Approval Select Task PI Send Back To Merchant Remarks/Message << Save Cancel", "FRM-40350: Query caused no records",
                 "Document Storage Total File(s) : 1"):
        assert not cap.lost_session(text), text


# --- 3. one more check at the end ------------------------------------------------------------------
def test_a_failed_capture_gets_one_retry_after_all_the_others(bot):
    actions.set_enabled(True)
    bot.broken = {GOOD: 1}
    m = bot.run(GOOD, BAD, ALSO)
    assert bot.opened == [GOOD, BAD, ALSO, GOOD]
    assert bot.status() == ["matched", "mismatched", "matched"]
    assert [h["status"] for h in m["pis"][0]["history"]] == ["failed"]
    assert m["counts"]["processed"] == 3 and m["counts"]["failed"] == 0 and m["counts"]["matched"] == 2
    assert [s[0] for s in bot.erp.saves] == [BAD, ALSO, GOOD]             # and is passed after its retry
    with open(worker.REPORT, encoding="utf-8") as f:
        page = f.read()
    assert page.count(GOOD) and "checked again" in page and "did not open in time" not in page


def test_it_is_only_one_retry_and_the_user_can_retry_later(bot):
    bot.broken = {GOOD: 2}
    m = bot.run(GOOD, ALSO)
    assert bot.opened == [GOOD, ALSO, GOOD] and bot.status() == ["failed", "matched"]
    assert m["counts"]["failed"] == 1 and m["counts"]["remaining"] == 0
    c = _client()
    assert c.post("/api/pis/retry", json={"exec_id": bot.exec_id, "index": 0}).status_code == 200
    actions.set_enabled(True)
    worker.process_one(settings=LIVE)
    assert bot.status() == ["matched", "matched"] and bot.erp.saves == [(GOOD, "pass", "")]


# --- 4. one more action at the end -----------------------------------------------------------------
def _client():
    c = server.app.test_client()
    with c.session_transaction() as s:
        s["user"] = "admin"
    return c


def test_a_failed_action_gets_one_retry_after_all_the_others(bot):
    actions.set_enabled(True)
    bot.erp.window_never_opens = True
    bot.before = lambda pi: pi == ALSO and setattr(bot.erp, "window_never_opens", False)
    bot.run(GOOD, BAD, ALSO)
    assert [s[0] for s in bot.erp.saves] == [ALSO, GOOD, BAD]
    assert [r for r in bot.log() if r[1] != "saving"] == [(GOOD, "failed"), (BAD, "failed"), (ALSO, "done"), (GOOD, "done"), (BAD, "done")]
    b = actions.batch(actions.history(), bot.exec_id)
    assert (b["total"], b["done"], b["not_done"]) == (3, 3, 0)


def test_only_one_automatic_retry_and_then_a_button(bot):
    actions.set_enabled(True)
    bot.erp.window_never_opens = True
    bot.run(GOOD)
    assert bot.log() == [(GOOD, "failed"), (GOOD, "failed")] and bot.erp.saves == []
    c, ask = _client(), {"exec_id": bot.exec_id, "index": 0}
    row = c.get("/api/actions?exec_id=" + bot.exec_id).json["plan"][0]
    assert row["retry"] is True                                           # by hand, also while OFF: see test_switch.py
    bot.erp.window_never_opens = False
    assert c.post("/api/actions/retry", json=ask).status_code == 200
    assert c.post("/api/actions/retry", json=ask).status_code == 409      # already waiting
    worker.process_one(settings=LIVE)
    assert bot.erp.saves == [(GOOD, "pass", "")] and actions.history()[0]["result"] == "done"
    assert c.post("/api/actions/retry", json=ask).status_code == 409      # nothing left to retry
    for bad in ({"exec_id": bot.exec_id, "index": 7}, {"exec_id": "../x", "index": 0}, {"exec_id": bot.exec_id, "index": True}):
        assert c.post("/api/actions/retry", json=bad).status_code == 404


def test_an_unconfirmed_save_is_checked_in_the_register_first(bot):
    """27 Dec 2026, MT2304418: the ERP had taken the pass, only its answer had not been read."""
    actions.set_enabled(True)
    bot.erp.after_save = "ok"
    real_read = bot.erp.read
    blind = {"on": False}

    def read(ox, oy, box, psm=7):
        return "" if blind["on"] and not bot.erp.window else real_read(ox, oy, box, psm)
    cap._read_box = read
    bot.erp.on_click = lambda name: name == "save" and blind.__setitem__("on", True)
    bot.before = lambda pi: blind.__setitem__("on", False)
    bot.run(GOOD, ALSO)
    # GOOD: unconfirmed, then found gone. ALSO is saved last and blinded again, so its own retry cannot see either.
    assert bot.log()[:2] == [(GOOD, "saving"), (GOOD, "unconfirmed")]
    assert [s[0] for s in bot.erp.saves] == [GOOD, ALSO] and bot.erp.clicks.count("save") == 2
    blind["on"], bot.erp.on_click = False, None
    c = _client()
    for i in (0, 1):
        assert c.post("/api/actions/retry", json={"exec_id": bot.exec_id, "index": i}).status_code == 200, i
        worker.process_one(settings=LIVE)
    assert [p["erp_action"]["result"] for p in bot.meta()["pis"]] == ["done", "done"]
    assert bot.erp.clicks.count("save") == 2                              # Save was never pressed a second time


def test_an_unconfirmed_save_that_did_not_arrive_is_done_again(bot):
    actions.set_enabled(True)
    bot.erp.after_save = "ignored"
    bot.before = lambda pi: pi == ALSO and setattr(bot.erp, "after_save", "ok")
    bot.run(GOOD, ALSO)
    assert [r for r in bot.log() if r[1] != "saving"] == [(GOOD, "unconfirmed"), (ALSO, "done"), (GOOD, "done")]


def test_an_empty_register_proves_nothing(erp):
    erp.pis = {}
    with pytest.raises(approve.Unconfirmed, match="no PI at all"):
        approve.act("pass", GOOD, 600.0, saved_before=True)


def test_the_erp_window_may_be_moved_meanwhile(erp, monkeypatch):
    """The window was dragged between the click on Save and the look at the result."""
    at = [320, 60]
    monkeypatch.setattr(cap, "_where", lambda h: tuple(at))
    click, read = erp.click, erp.read
    monkeypatch.setattr(sys.modules["pyautogui"], "click", lambda x, y: click(x - at[0] + 320, y - at[1] + 60))
    monkeypatch.setattr(cap, "_read_box", lambda ox, oy, box, psm=7: read(320, 60, box, psm) if [ox, oy] == at else "")
    erp.on_click = lambda name: name == "save" and at.__setitem__(slice(None), [400, 75])
    assert "No longer" in approve.act("pass", "CY261207", 5115.0) and "?" not in erp.clicks


def test_an_empty_list_is_recognised_although_the_old_number_stays():
    """The two real screens after Save: both lists are empty, one still shows the PI number under "Display"."""
    from piauto.extract import ocr
    if not ocr.available():
        pytest.skip("text recognition not installed")
    import pytesseract
    from PIL import Image
    for shot, number in (("after_save.png", ""), ("after_save_number_stays.png", "MT2304418")):
        im = Image.open(os.path.join(HERE, "screens", shot)).convert("L")

        def read(name):
            c = im.crop(approve.BOX[name])
            return pytesseract.image_to_string(c.resize((c.width * 4, c.height * 4), Image.LANCZOS), config="--psm 7").strip()
        assert read("records") == "0" and read("number") == number
        assert approve._amount(read("amount")) is None and approve._written(read("status")) == ""


# --- 5. Auto-Pilot is gone -------------------------------------------------------------------------
def test_no_auto_pilot_is_left():
    root = os.path.dirname(HERE)
    for name in ("run_bot.py", "install_scheduler.ps1", "install_worker.ps1", os.path.join("config", "schedule.yaml")):
        assert not os.path.exists(os.path.join(root, name)), name
    for folder, _, files in os.walk(os.path.join(root, "piauto")):
        for f in files:
            if f.endswith((".py", ".html")):
                with open(os.path.join(folder, f), encoding="utf-8") as fh:
                    text = fh.read().lower()
                assert "autopilot" not in text and "auto-pilot" not in text and "due_cycles" not in text, f
    c = _client()
    assert c.get("/api/config/schedule").status_code == 404 and c.post("/api/worker/start").status_code == 404
    page = c.get("/").data.decode("utf-8")
    assert "Execution history" in page and 'id="onDlg"' in page


# --- clicks that only move the focus -----------------------------------------------------------------
@pytest.fixture
def lost(bot, monkeypatch):
    """The ERP as seen on 28 and 30 Dec: the first press of a button now and then only gives it the focus frame."""
    lose, pag, real = [], sys.modules["pyautogui"], sys.modules["pyautogui"].click

    def click(x, y):
        dx, dy = bot.erp.moved
        name = next((k for k in ("save", "cancel") if (approve.POINT[k][0] + 320 + dx, approve.POINT[k][1] + 60 + dy) == (x, y)), "")
        if name in lose and bot.erp.window:
            lose.remove(name)
            bot.erp.clicks.append(name + " (lost)")
            return
        real(x, y)
    monkeypatch.setattr(pag, "click", click)
    actions.set_enabled(True)
    return lose


def test_a_lost_save_is_noticed_and_done_once_without_stopping_the_run(bot, lost):
    lost += ["save", "cancel"]                                            # the Cancel after it is lost too
    m = bot.run(GOOD, ALSO)
    assert bot.user.pauses == []                                          # nobody has to press Cancel in the ERP
    assert bot.erp.saves == [(ALSO, "pass", ""), (GOOD, "pass", "")]      # the other PI first, then this one again: once each
    assert [r for r in bot.log() if r[1] != "saving"] == [(GOOD, "unconfirmed"), (ALSO, "done"), (GOOD, "done")]
    assert [p["erp_action"]["result"] for p in m["pis"]] == ["done", "done"] and not bot.erp.window


def test_a_cancel_is_only_repeated_while_the_window_is_open(bot, lost):
    lost += ["save", "cancel", "cancel", "cancel"]
    bot.run(GOOD)
    assert bot.user.pauses == [] and bot.erp.clicks.count("cancel") == 1 and bot.erp.saves == [(GOOD, "pass", "")]


def test_a_window_that_cannot_be_closed_still_waits_for_a_person(bot, lost):
    lost += ["save"] + ["cancel"] * 4

    def closes():
        lost.clear()
        bot.erp.window = False
    bot.user.does = closes
    bot.run(GOOD)
    assert len(bot.user.pauses) == 1 and "Close it with Cancel" in bot.user.pauses[0] and bot.erp.saves == [(GOOD, "pass", "")]


def test_a_stop_never_leaves_a_button_held_down(monkeypatch):
    held = []
    mouse = __import__("types").SimpleNamespace(moveTo=lambda x, y: None, mouseDown=lambda: held.append("down"), mouseUp=lambda: held.append("up"))
    monkeypatch.setattr(approve.real_time, "sleep", lambda s: held and (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        approve.press(mouse, 1, 1)
    assert held == ["down", "up"]
