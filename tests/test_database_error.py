"""30 Dec 2026: the ERP lost its database. Every search ended with FRM-40505 and an empty list. 16 PIs were called "not found",
and one was called passed after Save, because an empty list looked like a PI that had left it. Simulated ERP; the message line
is also read from real pictures."""
import os

import pytest
from PIL import Image

import capture_sim
from piauto import actions, execlog, worker
from piauto.erp import approve, capture as cap
from test_actions import REMARK
from test_auto_actions import ALSO, BAD, GOOD, bot, erp, user  # noqa: F401 - fixtures
from test_capture_sim import ATT, PREVIEW

HERE = os.path.dirname(os.path.abspath(__file__))
ERROR = "FRM-40505: ORACLE error: unable to perform query."
PI, OLD = "CY261211", "CY261210"


# --- the message line -------------------------------------------------------------------------------------
@pytest.mark.parametrize("name, wrong", [("error_1", True), ("error_2", True), ("empty_1", False), ("empty_2", False)])
def test_the_line_is_read_from_real_pictures(name, wrong):
    import pytesseract
    from piauto.extract import ocr
    if not ocr.available():
        pytest.skip("no text recognition")
    im = Image.open(os.path.join(HERE, "status_lines", name + ".png"))
    text = pytesseract.image_to_string(im.resize((im.width * 4, im.height * 4), Image.LANCZOS), config="--psm 7")
    assert ("FRM-40505" in cap.database_error(text)) is wrong and bool(cap.lost_session(text)) is wrong, text


def test_only_errors_of_the_database_count():
    for text in (ERROR, "FRM-40508: ORACLE error: unable to INSERT record.", "FRM-40509: ORACLE error: unable to UPDATE record."):
        assert "lost its database" in cap.lost_session(text)
    for text in ("FRM-40350: Query caused no records to be retrieved.", "FRM-40400: Transaction complete: 1 records applied and saved.",
                 "Record: 1/1 <OSC>", "PI-040505/2026", "4050512", ""):
        assert cap.lost_session(text) == "", text


# --- searching --------------------------------------------------------------------------------------------
def _search(tmp_path, answers, **st):
    st = {"answers": answers, **st}
    pairs, seconds, clicks, steps = capture_sim.run(PREVIEW, ATT, tmp_path, pi=PI, previous=OLD, st=st)
    return pairs, seconds, clicks, " ".join(st.get("messages") or [])


def test_an_error_of_the_database_is_not_a_missing_pi(tmp_path):
    pairs, seconds, clicks, said = _search(tmp_path, [(2, "", "0", ERROR)])
    assert pairs == [] and clicks == ["pi_filter_box"] and seconds < 15
    assert "lost its database" in said and "FRM-40505" in said and "does not contain" not in said


def test_a_pi_that_is_not_in_the_list_is_said_to_be_that(tmp_path):
    pairs, seconds, clicks, said = _search(tmp_path, [(2, "", "0", "")])
    assert pairs == [] and "open_row" not in clicks and "does not contain this PI (0 records)" in said and seconds < 30


@pytest.mark.parametrize("after", [30, 55, 100])
def test_a_slow_answer_is_waited_for(tmp_path, after):
    pairs, _, clicks, _ = _search(tmp_path, [(1, OLD, "0", ""), (after, PI, "1", "")])
    assert pairs and pairs[0]["att_pdf"] and clicks.count("open_row") == 1


@pytest.mark.parametrize("read", ["CY261209", "CY26I209", "CY2612O9"])
def test_a_late_answer_to_the_search_before_is_not_opened(tmp_path, read):
    """MT2304442 was typed, R226326 arrived. Also when the number is read a little differently each time."""
    st = {"answers": [(3, read, "1", ""), (40, PI, "1", "")], "asked_before": "CY261209"}
    opened = []
    capture_sim.run(PREVIEW, ATT, tmp_path, pi=PI, previous=OLD, st=st,
                    on_action=lambda s: opened.append(s["selected"]) if s["clicks"][-1:] == ["pi_filter_box"] and s["screen"] == "register" else None)
    assert st["opened"] == PI


def test_a_row_is_not_opened_while_the_list_is_still_empty(tmp_path):
    st = {"answers": [(1, PI, "0", ""), (25, PI, "1", "")]}
    _, seconds, _, _ = capture_sim.run(PREVIEW, ATT, tmp_path, pi=PI, previous=OLD, st=st)
    assert st["opened"] == PI and seconds > 25


# --- Pass and Send Back -------------------------------------------------------------------------------------
@pytest.fixture
def broken(erp, monkeypatch):  # noqa: F811
    """The simulated register with a database that can be lost."""
    erp.line, rows, read = "", erp.rows, erp.read
    monkeypatch.setattr(erp, "rows", lambda: [] if erp.line else rows())
    monkeypatch.setattr(cap, "_read_box", lambda ox, oy, box, psm=7: erp.line if box == cap.STATUS_BOX else read(ox, oy, box, psm))
    return erp


@pytest.mark.parametrize("taken", [True, False])
@pytest.mark.parametrize("args", [("pass", "CY261207", 5115.0), ("send_back", "CY261207", 5115.0, REMARK)])
def test_an_empty_list_with_an_error_never_confirms_a_save(broken, args, taken):
    def lose(name):
        if name == "save":
            broken.after_save = "ok" if taken else "closed"
        if name == "search" and "save" in broken.clicks:                    # the search that looks for the result
            broken.line = ERROR
    broken.on_click = lose
    with pytest.raises(approve.Unconfirmed, match="could not search any more.*FRM-40505"):
        approve.act(*args)
    assert broken.clicks.count("save") == 1


def test_an_error_while_the_proof_is_looked_for_counts_too(broken):
    def lose(name):
        if name == "search" and broken.clicks.count("save") == 1 and broken.clicks[broken.clicks.index("save"):].count("search") == 3:
            broken.line = ERROR
    broken.on_click = lose
    with pytest.raises(approve.Unconfirmed):
        approve.act("pass", "CY261207", 5115.0)


def test_a_list_that_is_empty_only_while_the_search_runs_is_no_proof(broken, monkeypatch):
    """The Save was lost: the PI is still waiting, and the ERP needs 6 seconds for a search."""
    rows, state = broken.rows, {"until": 0.0}

    def slow(name):
        if name == "save":
            broken.after_save = "closed"
        if name == "search" and "save" in broken.clicks:
            state["until"] = broken.t + 6.0
    broken.on_click = slow
    monkeypatch.setattr(broken, "rows", lambda: [] if broken.t < state["until"] else rows())
    with pytest.raises(approve.Unconfirmed, match="still shows the PI as before"):
        approve.act("pass", "CY261207", 5115.0)


# --- the whole run ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("taken", [True, False])
def test_the_run_pauses_asks_for_the_login_and_repeats_no_save(bot, broken, monkeypatch, taken):
    actions.set_enabled(True)
    monkeypatch.setattr(cap, "session_trouble", lambda: cap.no_database(0, 0))
    monkeypatch.setattr(cap, "session_ready", lambda: cap.no_database(0, 0) or cap.wrong_user())
    states = []

    def lose(name):
        if name == "save":
            broken.after_save = "ok" if taken or states else "closed"
        if name == "search" and "save" in broken.clicks and not states:
            broken.line = ERROR
    broken.on_click = lose

    def signs_in():
        m = bot.meta()
        states.append((m["state"], m["pause_kind"], m["pause_note"], [p["status"] for p in m["pis"]]))
        if len(states) == 2:                                               # the first Resume came without a new login
            broken.line, broken.query = "", None
    bot.user.does = signs_in
    bot.run(GOOD, BAD, ALSO)
    assert [s[:2] for s in states] == [("paused", "erp_login")] * 2 and "FRM-40505" in states[0][2] and "Sign in" in states[0][2]
    assert states[0][3] == ["matched", "pending", "pending"]
    assert bot.opened == [GOOD, BAD, ALSO] and bot.status() == ["matched", "mismatched", "matched"]
    assert broken.clicks.count("save") == (3 if taken else 4)              # again only when the ERP shows the PI still waiting
    assert [r for p, r in bot.log() if p == GOOD][-1] == "done" and GOOD not in broken.pis
    ev = [(e["detail"] or {}).get("event") for e in execlog.read_events(bot.exec_id, root=worker.EXEC_ROOT) if (e.get("detail") or {}).get("event")]
    assert ev == ["session_verified", "session_lost", "resume_requested", "resume_refused", "resume_requested", "session_verified", "resumed"]
