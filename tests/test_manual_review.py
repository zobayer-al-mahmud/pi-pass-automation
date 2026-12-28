"""Manual Review as a decision of a person, beside Pass and Send Back. On the SIMULATED ERP."""
import pytest

from piauto import actions, worker
from test_actions import LIVE, REMARK, _pi, _todo, erp, run, user      # noqa: F401 - fixtures
from test_auto_actions import ALSO, BAD, GOOD, _client, bot            # noqa: F401

WHY = "The merchant has to confirm the freight"


def _review(run, *indexes, reason=WHY):
    return [{"index": i, "action": "manual_review", "remark": reason} for i in indexes]


def _send(run, items):
    return run.c.post("/api/actions/confirm", json={"exec_id": "exec-1", "items": items})


def _plan(run, i):
    return run.c.get("/api/actions?exec_id=exec-1").json["plan"][i]


def test_it_is_recorded_with_reason_and_name_and_nothing_is_done_in_the_erp(run):
    r = _send(run, _review(run, 0))
    assert r.status_code == 200 and (r.json["reviewed"], r.json["count"], r.json["job"]) == (1, 0, None)
    assert worker.list_queue() == [] and run.erp.clicks == []
    e = run.c.get("/api/actions").json["log"][0]
    assert (e["pi_number"], e["action"], e["task"], e["remark"], e["by"], e["result"]) == (
        "CY261207", "manual_review", "Manual Review", WHY, "admin", "done") and e["ts"]
    assert WHY in run.c.get("/api/actions/log.csv").data.decode("utf-8")
    p = _plan(run, 0)
    assert p["action"] is None and p["by_hand"] is False and p["can_review"] is False and p["review"]["remark"] == WHY
    assert "Set to Manual Review by admin" in p["reason"]


def test_all_three_actions_in_one_list(run):
    both = _todo(run)
    items = [both[0], both[1], *_review(run, 2)]                          # pass, send back, and the PI whose check failed
    r = _send(run, items)
    assert r.status_code == 200 and (r.json["count"], r.json["reviewed"]) == (2, 1)
    worker.process_one(settings=LIVE)
    assert run.erp.saves == [("CY261207", "pass", ""), ("CY261208", "send_back", REMARK)]
    log = {e["pi_number"]: (e["action"], e["result"]) for e in run.c.get("/api/actions").json["log"] if e["action"] != "switch"}
    assert log == {"CY261207": ("pass", "done"), "CY261208": ("send_back", "done"), "CY261209": ("manual_review", "done")}


def test_several_at_once(run):
    assert _send(run, _review(run, 0, 1, 2)).json["reviewed"] == 3
    assert all(_plan(run, i)["review"] for i in range(3)) and worker.list_queue() == []


def test_under_review_a_pi_is_neither_passed_nor_sent_back(run):
    items = _todo(run)
    _send(run, _review(run, 0, 1))
    assert _send(run, items[:1]).status_code == 409
    own = {"index": 1, "action": "send_back", "remark": "Please correct the amount", "by_hand": True}
    assert _send(run, [own]).status_code == 409 and worker.list_queue() == [] and run.erp.clicks == []


@pytest.mark.parametrize("bad", ["", "   ", "ab", "....!!", None, 7, "x" * 301])
def test_a_reason_is_required(run, bad):
    r = _send(run, _review(run, 0, reason=bad))
    assert r.status_code == 409 and not _plan(run, 0)["review"]


def test_all_or_nothing(run):
    both = _todo(run)
    for items in ([both[0], *_review(run, 1, reason="")], [both[0], *_review(run, 0)], [*_review(run, 0), both[0]], _review(run, 0, 0),
                  [*_review(run, 0), {**both[1], "remark": "another"}], _review(run, 9)):
        assert _send(run, items).status_code == 409
    assert worker.list_queue() == [] and not any(e["action"] == "manual_review" for e in actions.history())


def test_lifting_gives_the_recommendation_back(run):
    items = _todo(run)
    _send(run, _review(run, 0))
    lift = lambda i: run.c.post("/api/actions/review/lift", json={"exec_id": "exec-1", "index": i}).status_code
    assert lift(1) == 409 and lift(9) == 404 and lift("0") == 404
    assert lift(0) == 200 and lift(0) == 409
    p = _plan(run, 0)
    assert p["action"] == "pass" and not p["review"] and p["can_review"] is True
    assert [(e["result"], e["by"]) for e in actions.history()[:1]] == [("lifted", "admin")]
    assert _send(run, items[:1]).status_code == 200
    assert _send(run, _review(run, 0)).status_code == 409                 # confirmed and waiting: too late for a review


def test_a_pi_done_in_the_erp_cannot_be_set_to_review(run):
    _send(run, _todo(run)[:1])
    worker.process_one(settings=LIVE)
    assert _send(run, _review(run, 0)).status_code == 409 and _plan(run, 0)["can_review"] is False


def test_automatic_actions_leave_it_alone_also_after_a_new_check(bot):
    """Switch ON: a PI under Manual Review is checked again and still not touched."""
    bot.run(GOOD, BAD)
    c = _client()
    r = c.post("/api/actions/confirm", json={"exec_id": bot.exec_id, "items": [{"index": 0, "action": "manual_review", "remark": WHY}]})
    assert r.status_code == 200
    actions.set_enabled(True)
    import time
    time.sleep(1.1)
    bot.run(GOOD, BAD)
    assert bot.status() == ["matched", "mismatched"] and [s[0] for s in bot.erp.saves] == [BAD]
    assert (GOOD, "saving") not in bot.log()


def test_set_while_the_approval_window_is_open_nothing_is_saved(bot):
    actions.set_enabled(True)
    bot.erp.on_click = lambda n: n == "open" and actions.set_review(bot.meta(), 0, WHY, "admin")
    bot.run(GOOD)
    assert bot.erp.saves == [] and not bot.erp.window


def test_it_needs_a_login_and_works_without_the_live_erp(run, monkeypatch):
    from piauto.web import server
    out = server.app.test_client()
    assert out.post("/api/actions/confirm", json={}).status_code == 401 and out.post("/api/actions/review/lift", json={}).status_code == 401
    monkeypatch.setattr(server.cs, "get_settings", lambda: {"run": {"erp_driver": "fixture"}})
    assert _send(run, _todo(run)[:1]).status_code == 409 and _send(run, _review(run, 0)).status_code == 200


def test_the_page_offers_it(run):
    page = run.c.get("/").text
    assert 'value="manual_review"' in page and 'id="revAll"' in page and "liftReview" in page and "docLinks" in page
