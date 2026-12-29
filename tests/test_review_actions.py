"""Code review of 28 Dec 2026, the ERP actions and the queue, on the SIMULATED ERP of test_actions / test_auto_actions."""
import os
import time

import pytest

from piauto import actions, execlog, worker
from piauto.erp import approve, grid
from piauto.web import server
from test_actions import LIVE, _pi, erp, run, user                      # noqa: F401 - fixtures
from test_auto_actions import ALSO, BAD, GOOD, _client, bot             # noqa: F401


def _list(monkeypatch, *numbers):
    monkeypatch.setattr(grid, "records_from_cache", lambda: [grid.PIRecord(id=f"pi{i + 1}", pi_number=n, row_index=i)
                                                             for i, n in enumerate(numbers)])


# --- 1. the PI that was selected, whatever the list has become ------------------------------------------
def test_a_waiting_run_checks_the_pis_that_were_selected(bot, monkeypatch):
    actions.set_enabled(True)
    worker.enqueue_job("manual", selected_pis=["pi1"], pi_numbers={"pi1": GOOD}, skip_login=True)
    _list(monkeypatch, ALSO, BAD, GOOD)                                  # imported anew: pi1 is another PI now
    bot.exec_id = worker.process_one(settings=LIVE)
    assert bot.opened == [GOOD] and [s[0] for s in bot.erp.saves] == [GOOD]
    _list(monkeypatch, BAD, GOOD)                                        # not in the list at all: still never another one
    worker.enqueue_job("manual", selected_pis=["pi1"], pi_numbers={"pi1": ALSO}, skip_login=True)
    worker.process_one(settings=LIVE)
    assert bot.opened == [GOOD, ALSO] and [s[0] for s in bot.erp.saves] == [GOOD, ALSO]


def test_a_rerun_checks_the_pis_of_that_run(bot, monkeypatch):
    _list(monkeypatch, GOOD, BAD)
    worker.enqueue_job("manual", selected_pis=["pi1"], pi_numbers={"pi1": GOOD}, skip_login=True)
    first = worker.process_one(settings=LIVE)
    _list(monkeypatch, BAD, ALSO, GOOD)
    c = _client()
    assert c.post("/api/jobs/control", json={"command": "rerun", "exec_id": first}).status_code == 200
    assert c.post("/api/jobs/control", json={"command": "rerun", "exec_id": first}).status_code == 409      # not twice
    monkeypatch.setattr(execlog, "new_exec_id", lambda *a: "exec-second", raising=False)
    time.sleep(1.1)
    worker.process_one(settings=LIVE)
    assert bot.opened == [GOOD, GOOD]


def test_a_selected_pi_that_is_gone_is_shown_as_failed(bot, monkeypatch):
    _list(monkeypatch)
    m = bot.run("pi1", "pi2")
    assert m["counts"]["total"] == 2 and bot.status() == ["failed", "failed"]
    assert "no longer in the PI Register list" in m["pis"][0]["remark"]


def test_the_page_says_which_pis_it_means(run, monkeypatch):
    monkeypatch.setattr(grid, "read_cached", lambda: [{"id": "pi1", "pi_number": "NEW-1"}, {"id": "pi2", "pi_number": "NEW-2"}])
    r = run.c.post("/api/jobs", json={"selected_pis": ["pi1", "pi2"], "pi_numbers": {"pi1": "SEEN-1", "x": "Y"}})
    assert r.json["job"]["pi_numbers"] == {"pi1": "SEEN-1", "pi2": "NEW-2"}


# --- 2. OFF means OFF ------------------------------------------------------------------------------------
def test_switching_off_while_the_approval_window_is_open_saves_nothing(bot):
    actions.set_enabled(True)
    bot.erp.on_click = lambda n: n == "open" and actions.set_enabled(False)
    bot.run(GOOD)
    assert bot.erp.saves == [] and not bot.erp.window and "save" not in bot.erp.clicks
    assert "switched OFF" in actions.history()[0]["message"]


def test_switching_off_during_a_pause_or_the_login_saves_nothing(bot, monkeypatch):
    actions.set_enabled(True)
    bot.erp.trouble = "The ERP window is closed."

    def does():
        actions.set_enabled(False)
        bot.erp.trouble = ""
    bot.user.does = does
    bot.run(GOOD)
    assert bot.erp.saves == [] and not actions.enabled()


def test_switching_off_during_a_pause_before_the_action_saves_nothing(bot, monkeypatch):
    actions.set_enabled(True)
    real = actions.recheck
    monkeypatch.setattr(actions, "recheck", lambda *a: worker.send_control("pause") or real(*a))
    bot.user.does = lambda: actions.set_enabled(False)
    bot.run(GOOD)
    assert bot.user.pauses and bot.erp.saves == [] and "open" not in bot.erp.clicks


# --- 3. / 5. what became of a Save ----------------------------------------------------------------------------
def _lose_the_session_at_save(bot, taken):
    def lose(name):
        if name == "save" and not bot.user.pauses:
            bot.erp.trouble, bot.erp.window = "The ERP session has ended (FRM-92102).", False
            if taken:
                bot.erp.saves.append((GOOD, "pass", ""))
                del bot.erp.pis[GOOD]
    bot.erp.on_click = lose


def test_a_pi_missing_from_another_list_is_not_called_done(bot):
    actions.set_enabled(True)
    _lose_the_session_at_save(bot, taken=False)

    def does():                                                          # the register opens on "PI Created By"
        bot.erp.trouble, bot.erp.query, bot.erp.filter = "", None, "Pl Created By"
        bot.erp.pis.pop(GOOD, None)
    bot.user.does = does
    bot.run(GOOD)
    assert bot.erp.saves == [] and "done" not in [r for _, r in bot.log()]
    assert bot.log()[-1][1] == "unconfirmed" and "PI Submitted By" in actions.history()[0]["message"]


def test_stop_while_asking_what_became_of_a_save_keeps_the_question_open(bot):
    actions.set_enabled(True)
    _lose_the_session_at_save(bot, taken=True)
    lost = bot.erp.on_click

    def click(name):
        lost(name)
        if name == "search" and bot.user.pauses:
            worker.send_control("stop")
    bot.erp.on_click = click
    bot.user.does = lambda: setattr(bot.erp, "trouble", "")
    bot.run(GOOD)
    assert bot.log()[-1] == (GOOD, "unconfirmed")


def test_a_refused_retry_does_not_hide_an_unconfirmed_save(bot, monkeypatch):
    actions.set_enabled(True)
    bot.erp.after_save = "stays"
    n, real = [], actions.recheck
    monkeypatch.setattr(actions, "recheck", lambda *a: n.append(1) or (real(*a) if len(n) == 1 else actions.NOT_FOUND))
    bot.run(GOOD)
    b = actions.batch(actions.history(), bot.exec_id)
    assert (b["check"], b["not_done"]) == (1, 0) and "Check this PI in the ERP" in actions.history()[0]["message"]


def test_a_lost_key_in_the_search_after_save_is_not_success(erp):
    """The ERP ignored the Save and the number was typed wrongly in the search: an empty list, but nothing was done."""
    erp.after_save = "ignored"
    real, n = erp.write, []

    def write(s, _pause=True):
        n.append(s)
        real(s[:-1] + "#" if n.count("CY261207") == 2 and s == "CY261207" else s)
    import sys
    sys.modules["pyautogui"].typewrite = write
    with pytest.raises(approve.Unconfirmed):
        approve.act("pass", "CY261207", 5115.0)


# --- 4. the figures of the remark --------------------------------------------------------------------------------
WANT = "Please correct the Total PI Amount. ERP: USD 1,250.00, PI: USD 1,520.00."


@pytest.mark.parametrize("shown,good", [
    (WANT, True), (WANT.replace("PI", "Pl"), True), (WANT.replace("1,250.00", "l,25O.OO").replace("l,", "1,"), True),
    (WANT + "]", True), (WANT[:60], True), (WANT.replace("1,520.00", "1,20.00"), False), (WANT.replace("1,520.00", "1,250.00"), False),
    (WANT.replace("1,520.00", "1,5520.00"), False), (WANT.replace("1,250.00", "1,260.00"), False), ("", False)])
def test_a_wrong_figure_in_the_remark_is_seen(shown, good):
    assert approve.same_figures(WANT, shown) is good


# --- 6. / 7. after a crash ------------------------------------------------------------------------------------------
def _dead_run(run):
    log = execlog.ExecutionLog.reopen("exec-1", run.root)
    log.meta["acting"] = {"pi_number": "CY261207"}
    log.set_state("running")
    worker._ensure_dirs()
    worker._atomic_write(worker.RUNNING, {"job_id": "job-dead", "exec_id": "exec-1", "selected_pis": [], "state": "running"})
    actions.record({"id": "a1", "index": 0, "pi_number": "CY261207", "action": "pass", "remark": "", "job_id": "job-dead",
                    "exec_id": "exec-1", "result": "saving", "message": "Pressing Save"})


@pytest.fixture
def folders(run, monkeypatch):                                           # noqa: F811
    monkeypatch.setattr(worker, "EXEC_ROOT", run.root)
    return run


def test_a_crashed_run_can_be_followed_up(folders, monkeypatch):
    actions.set_enabled(True)
    _dead_run(folders)
    r = folders.c.post("/api/actions/retry", json={"exec_id": "exec-1", "index": 0})
    assert r.status_code == 200, r.json
    m = execlog.read_meta("exec-1", folders.root)
    assert m["state"] == "stopped" and "acting" not in m and not worker.read_running()
    assert next(e for e in actions.history(worker.active_job_ids()) if e["id"] == "a1")["result"] == "unconfirmed"


def test_the_next_job_closes_a_crashed_one(folders, monkeypatch):
    _dead_run(folders)
    monkeypatch.setattr(worker, "execute_job", lambda j, settings=None: "x")
    worker.enqueue_job("manual", selected_pis=["pi9"])
    worker.process_one(settings=LIVE)
    assert execlog.read_meta("exec-1", folders.root)["state"] == "stopped" and not worker.read_running()


def test_old_waiting_jobs_are_not_run_later_by_surprise(folders, monkeypatch):
    from datetime import datetime, timedelta
    old = worker.enqueue_job("manual", selected_pis=["pi1"], title="left over")
    old["enqueued"] = (datetime.now() - timedelta(hours=5)).isoformat()
    worker._atomic_write(os.path.join(worker.QUEUE_DIR, old["job_id"] + ".json"), old)
    r = folders.c.post("/api/jobs", json={"selected_pis": ["pi1"]})
    assert r.status_code == 200 and [j["job_id"] for j in worker.list_queue()] == [r.json["job"]["job_id"]]
    assert next(j for j in worker.list_done() if j["job_id"] == old["job_id"])["state"] == "interrupted"


def test_nothing_is_cleared_while_a_worker_lives_or_a_job_is_fresh(folders):
    worker.enqueue_job("manual", selected_pis=["pi1"])
    assert worker.clear_interrupted() == 0 and len(worker.list_queue()) == 1        # just queued: a worker is on its way
    worker._beat("busy")
    _dead_run(folders)
    assert worker.clear_interrupted(older_than=0) == 0 and worker.read_running() and len(worker.list_queue()) == 1


# --- 8. a newer check that failed ----------------------------------------------------------------------------------------
def test_an_older_result_is_not_used_after_a_newer_check_failed(run):
    log = execlog.ExecutionLog("exec-2", root=run.root)
    log.meta["pis"] = [_pi("CY261207", "failed")]
    log.finish(state="done")
    row = actions.plan("exec-1", cap_dir="x", root=run.root)[0]
    assert row["action"] is None and "newer check" in row["reason"]


# --- the address of a run ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["%5C%5Cevil-pc%5Cshare", "..", "C:%5Ctemp", "..%5C..%5Cconfig", ".hidden"])
def test_a_run_id_never_leads_to_another_place(run, bad):
    for rest in ("", "/report", "/events", "/logs.txt", "/logs.csv", "/logs.html", "/pi/0/report"):
        assert run.c.get(f"/api/executions/{bad}{rest}").status_code == 404
    assert run.c.get(f"/api/stream/{bad}").status_code == 404
    assert run.c.post("/api/jobs/control", json={"command": "rerun", "exec_id": "\\\\evil-pc\\share"}).status_code == 404


def test_odd_numbers_and_patterns_are_answered_plainly(run, monkeypatch):
    assert run.c.get("/api/executions?limit=x").status_code == 400 and run.c.get("/api/executions/exec-1?since=x").status_code == 400
    monkeypatch.setattr(server.cs, "write_yaml", lambda *a, **k: pytest.fail("saved"))
    r = run.c.post("/api/config/suppliers", json={"profiles": [{"match": "(", "name": "X"}]})
    assert r.status_code == 400 and "not valid" in r.json["error"]
