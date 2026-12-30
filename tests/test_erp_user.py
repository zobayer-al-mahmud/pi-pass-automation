"""A run belongs to one ERP user. It never goes on for another one, or while nobody can be verified, and nothing that was
finished is done again. The ERP is simulated (test_auto_actions); its user name is also read from real screenshots."""
import os

import pytest
from PIL import Image

from piauto import actions, execlog, worker
from piauto.erp import capture as cap
from test_auto_actions import ALSO, BAD, GOOD, LIVE, bot, erp, user  # noqa: F401 - fixtures

SCREENS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "screens")


@pytest.fixture
def who(bot, monkeypatch):
    """Who is signed in to the simulated ERP."""
    now = {"user": "ZERIN"}
    monkeypatch.setattr(cap, "erp_user", lambda: now["user"])
    monkeypatch.setattr(cap, "session_ready", lambda: bot.erp.trouble or cap.wrong_user())
    actions.set_enabled(True)
    return now


def events(bot):
    return [(e["detail"]["event"], e["detail"]["erp_user"]) for e in execlog.read_events(bot.exec_id, root=worker.EXEC_ROOT)
            if (e.get("detail") or {}).get("event")]


def test_after_a_lost_session_only_the_same_user_may_go_on(bot, who):
    tries = []

    def lose(name):
        if name == "open" and len(bot.erp.saves) == 1 and not tries:
            bot.erp.trouble, bot.erp.window = "The ERP session has ended (FRM-92102).", False
    bot.erp.on_click = lose

    def does():
        m = bot.meta()
        tries.append((m["state"], m["pause_kind"], m["erp_user"], len(bot.erp.saves)))
        bot.erp.trouble, bot.erp.query, bot.erp.window = "", None, False
        who["user"] = ["MAMIA", "", "ZERIN"][len(tries) - 1]                 # somebody else, unreadable, the right one
    bot.user.does = does
    m = bot.run(GOOD, BAD, ALSO)
    assert tries == [("paused", "erp_login", "ZERIN", 1)] * 3                # nothing was done meanwhile
    assert "signed in as MAMIA, but this run belongs to ZERIN" in bot.user.pauses[1] and "cannot be read" in bot.user.pauses[2]
    assert [s[:2] for s in bot.erp.saves] == [(GOOD, "pass"), (BAD, "send_back"), (ALSO, "pass")]      # each exactly once
    assert bot.opened == [GOOD, BAD, ALSO] and bot.status() == ["matched", "mismatched", "matched"]
    assert "pause_kind" not in m and "pause_note" not in m and cap._owner == ""
    assert events(bot) == [("session_verified", "ZERIN"), ("session_lost", "ZERIN"), ("resume_requested", "ZERIN"), ("resume_refused", "ZERIN"),
                           ("resume_requested", "ZERIN"), ("resume_refused", "ZERIN"), ("resume_requested", "ZERIN"),
                           ("session_verified", "ZERIN"), ("resumed", "ZERIN")]


def test_a_user_who_changes_unnoticed_is_found_before_save(bot, who):
    """No error, no expired session: somebody signed in with another name while the approval window was being filled in."""
    def change(name):
        if name == "open" and not bot.user.pauses:
            who["user"] = "MAMIA"
    bot.erp.on_click = change
    bot.user.does = lambda: who.update(user="ZERIN")
    bot.run(GOOD)
    assert "signed in as MAMIA" in bot.user.pauses[0]
    assert bot.erp.saves == [(GOOD, "pass", "")] and bot.erp.clicks.count("save") == 1


@pytest.mark.parametrize("now", ["MAMIA", ""])
def test_a_run_does_not_start_for_another_or_an_unknown_user(bot, who, monkeypatch, now):
    monkeypatch.setitem(LIVE["erp"], "user", "zerin")
    who["user"], stop = now, worker.send_control
    monkeypatch.setattr(worker, "send_control", lambda c: stop("stop" if c == "resume" else c))
    m = bot.run(GOOD, BAD)
    assert m["state"] == "stopped" and bot.opened == [] and bot.erp.clicks == [] and "ZERIN" in bot.user.pauses[0]


def test_what_is_done_later_in_a_run_needs_its_user_too(bot, who, monkeypatch):
    actions.set_enabled(False)
    bot.run(GOOD)
    who["user"], stop = "MAMIA", worker.send_control
    monkeypatch.setattr(worker, "send_control", lambda c: stop("stop" if c == "resume" else c))
    worker.enqueue_job("manual", by="admin", actions={"exec_id": bot.exec_id, "items": [
        {"id": "act-1-0", "index": 0, "pi_number": GOOD, "action": "pass", "remark": "", "manual": True}]})
    worker.process_one(settings=LIVE)
    assert "belongs to ZERIN" in bot.user.pauses[0] and bot.erp.saves == [] and bot.erp.clicks == []


@pytest.mark.parametrize("scale", [1, 0.8])
def test_the_name_is_read_from_real_screens(scale):
    """Also behind an open approval window, and as a PC with 100% scaling shows it."""
    from piauto.extract import ocr
    if not ocr.available():
        pytest.skip("no text recognition")
    seen = {}
    x0, y0, x1, y1 = cap.USER_BOX
    for name in sorted(os.listdir(SCREENS)):
        im = Image.open(os.path.join(SCREENS, name)).convert("L")
        if im.size != (1280, 920):
            continue
        im = im.resize((round(1280 * scale), round(920 * scale)), Image.LANCZOS).crop([round(v * scale) for v in (x0, y0, x1, y1)])
        seen[name] = cap.user_in([im.resize(((x1 - x0) * n, (y1 - y0) * n), Image.LANCZOS) for n in (4, 3)])
    assert len(seen) == 7 and "ZOBAYER" in seen.values()
    assert set(seen.values()) <= {"ZOBAYER", ""}, seen                       # never a wrong one


def test_two_readings_that_differ_are_no_name(monkeypatch):
    import pytesseract
    for texts, name in ((["User: ZERIN", "User: ZERIN"], "ZERIN"), (["User: ZERIN", "User: ZER1N"], ""), (["Username : ZERIN SULTANA"] * 2, ""),
                        (["User: ZERIN X"] * 2, ""), (["", "User: ZERIN"], ""), (["User. ZERIN", '"User ZERIN'], "ZERIN")):
        said = iter(texts)
        monkeypatch.setattr(pytesseract, "image_to_string", lambda *a, **k: next(said))
        assert cap.user_in([Image.new("L", (20, 10), 90)] * 2) == name, texts


@pytest.mark.parametrize("verify", [True, False])
def test_a_command_that_cannot_be_read_never_ends_a_pause(tmp_path, monkeypatch, verify):
    """30 Dec 2026: Windows could not read the command file for a moment, and a run went on for the wrong ERP user."""
    from piauto import control
    log = execlog.ExecutionLog(root=str(tmp_path))
    said, state, verified = [], {"command": None}, []
    script = iter([None, "pause", None, None, "resume", None, None, "resume"])      # None: it could not be read

    def read():
        return {"command": state["command"]} if state["command"] != "unreadable" else {"command": None}

    def nap(_):
        said.append(log.meta["state"])
        step = next(script, "resume")
        state["command"] = "unreadable" if step is None else step

    def check():
        verified.append(log.meta["state"])
        return "" if len(verified) > 1 else "Signed in as somebody else."
    monkeypatch.setattr(control.Gate, "_watch", lambda self: None)
    with control.Gate(log, read, lambda: state.update(command=None), lambda: state.update(command="pause"), nap) as gate:
        control.hold("Sign in", verify=check if verify else None)
    assert set(said) == {"paused"} and log.meta["state"] == "running" and gate.pauses == 1
    assert len(said) == (8 if verify else 5) and len(verified) == (2 if verify else 0)


def test_a_resume_from_before_the_pause_is_verified_too(tmp_path, monkeypatch):
    from piauto import control
    log, state, verified = execlog.ExecutionLog(root=str(tmp_path)), {"command": None}, []
    monkeypatch.setattr(control.Gate, "_watch", lambda self: None)
    with control.Gate(log, lambda: dict(state), lambda: state.update(command=None), lambda: state.update(command="resume"), lambda _: None):
        control.hold("Sign in", verify=lambda: verified.append(1) or "")           # Resume overtakes the pause
    assert verified == [1] and log.meta["state"] == "running"


def test_a_file_that_is_being_replaced_is_read_after_all(tmp_path, monkeypatch):
    path, tries, real = tmp_path / "control.json", [], open
    path.write_text('{"command": "pause"}', encoding="utf-8")

    def refused(p, *a, **k):
        if str(p) == str(path) and len(tries) < 5:
            tries.append(p)
            raise PermissionError(13, "Permission denied")
        return real(p, *a, **k)
    monkeypatch.setattr("builtins.open", refused)
    monkeypatch.setattr(worker, "CONTROL", str(path))
    assert worker.read_control() == {"command": "pause"} and len(tries) == 5
    assert worker._read_json(str(tmp_path / "missing.json"), "none") == "none"
