"""Automatic Pass / Send Back ON and OFF (28 Dec 2026): OFF ends everything the bot does by itself; what a person
confirms is still done. On the SIMULATED ERP of test_actions / test_auto_actions."""
import json
import os

import pytest

from piauto import actions, execlog, worker
from test_actions import LIVE, REMARK, _confirm, _pi, _results, erp, run, user      # noqa: F401 - fixtures
from test_auto_actions import ALSO, BAD, GOOD, _client, bot                         # noqa: F401


# --- ON ---------------------------------------------------------------------------------------------------
def test_on_passes_and_sends_back_and_leaves_the_rest(bot, monkeypatch):
    actions.set_enabled(True)
    done = execlog.ExecutionLog.pi_done

    def pi_done(self, *a, **k):
        done(self, *a, **k)
        if self._last["pi_number"] == ALSO:
            self._last["status"] = "review"
            self._flush_meta()
    monkeypatch.setattr(execlog.ExecutionLog, "pi_done", pi_done)
    m = bot.run(GOOD, BAD, ALSO)
    assert [(s[0], s[1]) for s in bot.erp.saves] == [(GOOD, "pass"), (BAD, "send_back")]
    assert bot.erp.saves[1][2] == m["pis"][1]["short_remark"] and "erp_action" not in m["pis"][2]
    assert all(e["auto"] and e["by"] == "admin" for e in actions.history() if e["action"] != "switch")


# --- OFF: nothing by itself -----------------------------------------------------------------------------------
@pytest.mark.parametrize("content", [None, "", "enabled: false", "enabled: 'true'", "enabled: 1", "enabled: [", "- x", "\x00\xff"])
def test_missing_or_broken_settings_mean_off(bot, content):
    if content is not None:
        with open(actions.CONFIG, "w", encoding="latin-1") as f:
            f.write(content)
    assert not actions.enabled()
    bot.run(GOOD, BAD)
    assert bot.status() == ["matched", "mismatched"] and bot.erp.clicks == [] and bot.log() == []


def test_off_no_background_way_leads_to_an_action(bot, monkeypatch):
    """A run, its automatic second check, a check retried by hand, and a rerun: all of them only check."""
    monkeypatch.setattr(actions, "record", lambda e: pytest.fail("an action was recorded"))
    bot.broken = {GOOD: 1}
    bot.run(GOOD, BAD)
    assert bot.status() == ["matched", "mismatched"] and bot.opened == [GOOD, BAD, GOOD]
    bot.broken = {ALSO: 2}
    bot.run(ALSO)
    assert bot.status() == ["failed"]
    c = _client()
    assert c.post("/api/pis/retry", json={"exec_id": bot.exec_id, "index": 0}).status_code == 200
    worker.process_one(settings=LIVE)
    assert bot.status() == ["matched"] and bot.erp.clicks == []


def test_off_the_recommendation_is_shown(run):
    d = run.c.get("/api/actions?exec_id=exec-1").json
    assert d["enabled"] is False
    assert [(r["action"], r["remark"]) for r in d["plan"][:2]] == [("pass", ""), ("send_back", REMARK)] and d["plan"][2]["action"] is None


# --- OFF: by a person -----------------------------------------------------------------------------------------------
def test_off_confirmed_pis_are_done_once_and_the_switch_stays_off(run):
    from test_actions import _todo
    items = _todo(run)
    r = _confirm(run, items)
    assert r.status_code == 200 and r.json["count"] == 2 and run.erp.clicks == []
    assert _confirm(run, items).status_code == 409                                              # a second click
    worker.process_one(settings=LIVE)
    assert run.erp.saves == [("CY261207", "pass", ""), ("CY261208", "send_back", REMARK)] and not actions.enabled()
    log = [e for e in actions.history() if e["action"] != "switch"]
    assert all(e["manual"] and e["by"] == "admin" and not e.get("auto") for e in log)
    assert _confirm(run, items).status_code == 409 and len(run.erp.saves) == 2                         # never twice


def test_off_a_failed_manual_action_is_not_tried_again_by_itself(run):
    run.erp.window_never_opens = True
    assert _confirm(run).status_code == 200
    worker.process_one(settings=LIVE)
    assert set(_results(run).values()) == {"failed"} and run.erp.clicks.count("open") == 2
    run.erp.window_never_opens = False
    assert run.c.post("/api/actions/retry", json={"exec_id": "exec-1", "index": 0}).status_code == 200      # the user's button
    worker.process_one(settings=LIVE)
    assert run.erp.saves == [("CY261207", "pass", "")]


def test_off_manual_review_can_not_be_passed_by_any_request(run):
    meta = execlog.read_meta("exec-1", run.root)
    meta["pis"][0]["status"] = "review"
    with open(os.path.join(run.root, "exec-1", "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)
    r = run.c.post("/api/actions/confirm", json={"exec_id": "exec-1", "items": [{"index": 0, "action": "pass", "remark": ""}]})
    assert r.status_code == 409 and worker.list_queue() == []


def test_switching_on_and_off_again_during_a_manual_list_does_not_mix_them_up(run):
    """Confirmed while OFF. Somebody switches ON and OFF meanwhile: the list is still what the person wanted."""
    assert _confirm(run).status_code == 200
    actions.set_enabled(True)
    actions.set_enabled(False)
    worker.process_one(settings=LIVE)
    assert len(run.erp.saves) == 2


def test_an_automatic_item_is_never_done_while_off(run):
    """Whatever a job file says: an item marked automatic needs the switch."""
    items = [{"id": "x", "index": 0, "pi_number": "CY261207", "status": "matched", "action": "pass", "task": "t", "remark": "", "by": "",
              "by_hand": False, "auto": True}]
    worker.enqueue_job("manual", selected_pis=[], actions={"exec_id": "exec-1", "items": items, "switch_on": False})
    worker.process_one(settings=LIVE)
    assert run.erp.clicks == []


# --- the setting ----------------------------------------------------------------------------------------------------------
def test_the_setting_is_kept_for_everybody_and_every_change_is_recorded(run):
    from piauto.web import server
    assert run.c.post("/api/actions/switch", json={"enabled": True}).json == {"enabled": True}
    other = server.app.test_client()
    with other.session_transaction() as s:
        s["user"] = "admin"
    assert other.get("/api/actions").json["enabled"] is True and other.get("/api/status").json["auto_actions"] is True
    assert other.post("/api/actions/switch", json={"enabled": False}).status_code == 200
    assert run.c.get("/api/actions").json["enabled"] is False
    seen = [(e["result"], e["by"]) for e in actions.history() if e["action"] == "switch"]
    assert sorted(seen) == [("off", "admin"), ("on", "admin")]
    assert server.app.test_client().post("/api/actions/switch", json={"enabled": True}).status_code == 401
    page = run.c.get("/").text
    assert 'id="autoState"' in page and 'id="actState"' in page
