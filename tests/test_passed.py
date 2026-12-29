"""A PI that was passed in the ERP is finished: not selected, checked or acted on again. On the SIMULATED ERP."""
import json
import shutil
import subprocess
import re

import pytest

from piauto import actions, dashboard, execlog, filestore, worker
from piauto.erp import grid
from piauto.web import server
from test_actions import LIVE, _confirm, _pi, _todo, erp, run, user     # noqa: F401 - fixtures
from test_auto_actions import ALSO, BAD, GOOD, bot                       # noqa: F401


def _done(pi, action="pass", result="done", ts=None):
    e = {"id": f"act-{pi}-{action}-{result}", "pi_number": pi, "action": action, "result": result, "by": "admin", "job_id": "j"}
    actions.record(e)
    if ts:                                                               # long ago
        with open(actions.LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({**e, "ts": ts}) + "\n")


def _client():
    c = server.app.test_client()
    with c.session_transaction() as s:
        s["user"] = "admin"
    return c


@pytest.fixture
def lst(tmp_path, monkeypatch):
    """The PI Register list, as fetched or imported last."""
    monkeypatch.setattr(grid, "PI_LIST_CACHE", str(tmp_path / "pi_list.json"))
    monkeypatch.setattr(server.cs, "get_settings", lambda: LIVE)
    monkeypatch.setattr(server, "_kick_worker", lambda *a: "test")
    monkeypatch.setattr(server, "_refresh_worker", lambda: True)

    def write(*pis):
        grid.write_cache([grid.PIRecord(id=f"pi{n}", pi_number=pi, row_index=n - 1) for n, pi in enumerate(pis, 1)])
    write("A-1", "B-2", "C-3")
    return write


def _states(c):
    return {r["pi_number"]: (r["erp"] or {}).get("status") for r in c.get("/api/pis/list").json["records"]}


# --- what counts as passed ---------------------------------------------------------------------------
@pytest.mark.parametrize("action, result, status", [
    ("pass", "done", "PASSED"), ("pass", "unconfirmed", "CHECK"), ("pass", "failed", None), ("pass", "refused", None),
    ("pass", "stopped", None), ("send_back", "done", None), ("send_back", "unconfirmed", "CHECK"), ("manual_review", "done", None)])
def test_only_a_confirmed_pass_counts(lst, action, result, status):
    _done("A-1", action, result)
    assert _states(_client()) == {"A-1": status, "B-2": None, "C-3": None}
    assert (actions.norm("A-1") in actions.passed()) is (status == "PASSED")


def test_a_later_action_never_takes_it_back(lst):
    _done("A-1", ts="2026-01-02T03:04:05")
    for action, result in (("pass", "refused"), ("pass", "unconfirmed"), ("send_back", "failed"), ("manual_review", "done")):
        _done("A-1", action, result)
    e = next(r for r in _client().get("/api/pis/list").json["records"] if r["pi_number"] == "A-1")["erp"]
    assert e == {"status": "PASSED", "ts": "2026-01-02T03:04:05", "by": "admin"}
    assert actions.already(actions.passed()["A-1"]) == "Already passed in the ERP on 02 Jan 2026, 03:04"


# --- the list: refresh, fetch, import ------------------------------------------------------------------
def test_it_stays_passed_after_a_refresh_a_fetch_and_an_import(lst, monkeypatch, tmp_path):
    import io
    import openpyxl
    c = _client()
    _done("B-2")
    assert _states(c) == _states(c) == {"A-1": None, "B-2": "PASSED", "C-3": None}
    # fetched again: the ERP still lists it, at another place and written a little differently
    again = [grid.PIRecord(id="pi1", pi_number=" b-2 ", row_index=0), grid.PIRecord(id="pi2", pi_number="D-4", row_index=1)]
    monkeypatch.setattr(grid, "list_submitted_pis", lambda **k: again)
    r = c.post("/api/pis/fetch", json={"strategy": "export"}).json
    assert [(x["erp"] or {}).get("status") for x in r["records"]] == ["PASSED", None] and r["count"] == 2
    monkeypatch.setattr(server, "CAP_DIR", str(tmp_path / "cap"))
    wb, buf = openpyxl.Workbook(), io.BytesIO()
    for row in (["PI_ID", "PI_VALUE"], ["C-3", 1], ["B-2", 2]):
        wb.active.append(row)
    wb.save(buf)
    buf.seek(0)
    r = c.post("/api/pis/import", data={"file": (buf, "x.xlsx")}, content_type="multipart/form-data").json
    assert [(x["pi_number"], (x["erp"] or {}).get("status")) for x in r["records"]] == [("C-3", None), ("B-2", "PASSED")]
    assert "erp" not in grid.read_cached()[0]                             # the stored list is the ERP's own


# --- every way to start a check ------------------------------------------------------------------------
def test_process_selected_leaves_it_out_or_refuses(lst):
    c = _client()
    _done("B-2")
    r = c.post("/api/jobs", json={"selected_pis": ["pi2"], "pi_numbers": {"pi2": "B-2"}})
    assert r.status_code == 409 and "Already passed in the ERP" in r.json["error"] and worker.list_queue() == []
    assert c.post("/api/jobs", json={"selected_pis": ["pi2"]}).status_code == 409          # the page did not say which PI
    r = c.post("/api/jobs", json={"selected_pis": ["pi1", "pi2", "pi3"]})
    assert r.status_code == 200 and r.json["already_passed"] == ["B-2"] and "1 already passed" in r.json["detail"]
    job, = worker.list_queue()
    assert job["selected_pis"] == ["pi1", "pi3"] and job["pi_numbers"] == {"pi1": "A-1", "pi3": "C-3"}


def test_the_number_decides_not_the_place_in_the_list(lst):
    c = _client()
    _done("B-2")
    lst("B-2", "A-1")                                                     # imported anew: pi2 is another PI now
    assert c.post("/api/jobs", json={"selected_pis": ["pi2"], "pi_numbers": {"pi2": "B-2"}}).status_code == 409
    assert c.post("/api/jobs", json={"selected_pis": ["pi2"], "pi_numbers": {"pi2": "A-1"}}).status_code == 200


def test_all_means_all_that_are_not_passed(lst):
    c = _client()
    _done("A-1")
    assert c.post("/api/jobs", json={}).status_code == 200
    assert list(worker.list_queue()[0]["pi_numbers"].values()) == ["B-2", "C-3"]
    worker.drop_batch(None)
    for pi in ("B-2", "C-3"):
        _done(pi)
    r = c.post("/api/jobs", json={"selected_pis": "all"})
    assert r.status_code == 409 and "All 3 PIs were already passed" in r.json["error"]


def test_retry_rerun_and_every_erp_action_are_refused(run):
    items = _todo(run)
    for pi in ("CY261207", "CY261209"):                                   # matched, and one whose check failed
        _done(pi)
    r = run.c.post("/api/pis/retry", json={"exec_id": "exec-1", "index": 2})
    assert r.status_code == 409 and "Already passed in the ERP" in r.json["error"]
    own = {"index": 0, "action": "send_back", "remark": "Please correct the amount", "by_hand": True}
    review = {"index": 0, "action": "manual_review", "remark": "Look at the freight"}
    for item in (items[0], own, review, {**review, "index": 2}):
        r = _confirm(run, [item])
        assert r.status_code == 409 and "Already passed in the ERP" in r.json["error"]
    assert run.c.post("/api/actions/retry", json={"exec_id": "exec-1", "index": 0}).status_code == 409
    p = run.c.get("/api/actions?exec_id=exec-1").json["plan"]
    assert p[0]["erp"]["status"] == "PASSED" and not (p[0]["action"] or p[0]["by_hand"] or p[0]["can_review"] or p[0]["retry"])
    assert p[1]["erp"] is None and p[1]["action"] == "send_back"          # the others are as before
    r = run.c.post("/api/jobs/control", json={"command": "rerun", "exec_id": "exec-1"})
    assert r.status_code == 200 and sorted(r.json["already_passed"]) == ["CY261207", "CY261209"]
    assert list(worker.list_queue()[-1]["pi_numbers"].values()) == ["CY261208"]
    _done("CY261208")
    assert run.c.post("/api/jobs/control", json={"command": "rerun", "exec_id": "exec-1"}).status_code == 409
    assert run.erp.clicks == []


# --- the worker, whatever is in the queue ----------------------------------------------------------------
def test_the_whole_way_and_then_never_again(bot):
    actions.set_enabled(True)
    bot.run(GOOD, BAD)
    first, opened = bot.exec_id, list(bot.opened)
    assert bot.erp.saves[0] == (GOOD, "pass", "") and bot.erp.saves[1][:2] == (BAD, "send_back")
    bot.erp.pis[GOOD] = {**bot.erp.pis[ALSO], "status": "P| Submitted"}    # the ERP lists it as submitted once more
    m = bot.run(GOOD, ALSO)                                                # queued without the panel
    assert [p["pi_number"] for p in m["pis"]] == [ALSO] and m["counts"]["total"] == 1 and m["state"] == "done"
    assert bot.opened == opened + [ALSO] and [s[0] for s in bot.erp.saves] == [GOOD, BAD, ALSO]
    assert any(e["pi"] == GOOD and "Already passed in the ERP" in e["message"] for e in execlog.read_events(bot.exec_id, root=worker.EXEC_ROOT))
    assert bot.run(GOOD)["pis"] == [] and bot.meta()["state"] == "done"    # nothing left to do is not an error
    # a sent back PI is checked again after the correction
    bot.run(BAD)
    assert bot.opened[-1] == BAD
    # history, report and documents of the passed PI are all still there
    old = execlog.read_meta(first, worker.EXEC_ROOT)["pis"][0]
    assert old["status"] == "matched" and old["report"] and old["erp_action"]["result"] == "done"
    assert {d["side"] for d in filestore.find(pi_number=GOOD)} == {"preview", "attachment"}


def test_passed_while_its_retry_was_waiting(bot):
    bot.broken[GOOD] = 9
    bot.run(GOOD)
    assert bot.status() == ["failed"]
    before, n = bot.meta(), len(bot.opened)
    c = _client()
    r = c.post("/api/pis/retry", json={"exec_id": bot.exec_id, "index": 0})
    assert r.status_code == 200
    _done(GOOD)                                                           # meanwhile
    worker.process_one(settings=LIVE)
    after = bot.meta()
    assert len(bot.opened) == n and after["pis"] == before["pis"] and after["state"] == before["state"]
    assert worker.list_queue() == [] and not worker.read_running()


def test_an_unconfirmed_pass_becomes_passed_when_the_register_confirms_it(run):
    bot_erp = run.erp
    actions.record({"id": "x", "pi_number": "CY261207", "action": "pass", "result": "unconfirmed", "exec_id": "exec-1", "index": 0,
                    "remark": "", "job_id": "old"})
    assert run.c.get("/api/actions?exec_id=exec-1").json["plan"][0]["erp"]["status"] == "CHECK"
    del bot_erp.pis["CY261207"]                                           # it had arrived: no longer in the submitted list
    assert run.c.post("/api/actions/retry", json={"exec_id": "exec-1", "index": 0}).status_code == 200
    worker.process_one(settings=LIVE)
    assert bot_erp.saves == [] and run.c.get("/api/actions?exec_id=exec-1").json["plan"][0]["erp"]["status"] == "PASSED"


# --- the history --------------------------------------------------------------------------------------------
def test_the_overview_and_the_records_show_it(run):
    reg = [{"id": f"pi{i}", "pi_number": n} for i, n in enumerate(("CY261207", "CY261209", "NEW-1", "NEW-2"), 1)]
    past = [{"pi_number": n, "action": "pass", "result": "done", "ts": "2026-12-29T09:39:30", "by": "admin"} for n in ("CY261209", "NEW-2")]
    plain, d = dashboard.build(reg), dashboard.build(reg, erp=actions.erp_states(past))
    row = lambda d, n: next(r for r in d["records"] if r["pi_number"] == n)
    assert row(d, "CY261209")["erp"]["status"] == "PASSED" and row(d, "CY261207")["erp"] is None
    assert row(plain, "CY261209")["retryable"] is True and row(d, "CY261209")["retryable"] is False
    assert plain["pending_ids"] == ["pi2", "pi3", "pi4"] and d["pending_ids"] == ["pi3"] and d["summary"]["pending"] == 1
    assert len(d["records"]) == len(plain["records"]) and d["summary"]["checked"] == plain["summary"]["checked"]


def test_the_page_never_selects_it(run):
    """The list's own code of the page, run without a browser."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    page = run.c.get("/").text
    js = page[page.index("let PIS={"):page.index("async function loadPis()")] + "\n" + "\n".join(
        re.search(r"^" + re.escape(start) + r".*?^}", page, re.S | re.M).group(0) for start in ("function piFiltered(){",)) + "\n" + "\n".join(
        l for l in page.splitlines() if l.startswith(("const isPassed=", "function togglePi(", "function selectAllPis(", "function showPassed(")))
    js = ('const box={value:""}, $=()=>box, renderPis=()=>{};\n' + js + '''
PIS.records=[{id:"a",pi_number:"A",erp:null},{id:"b",pi_number:"B",erp:{status:"PASSED"}},{id:"c",pi_number:"C",erp:{status:"CHECK"}}];
const out=[]; const sel=()=>[...PIS.selected].join(""), ids=()=>piFiltered().map(r=>r.id).join("");
out.push(ids()); selectAllPis(true); out.push(sel()); togglePi("b",true); out.push(sel()); togglePi("a",false); out.push(sel());
showPassed(true); out.push(ids()); selectAllPis(true); out.push(sel()); showPassed(false); box.value="b"; out.push(ids()); selectAllPis(true); out.push(sel());
console.log(JSON.stringify(out));''')
    got = subprocess.run([node, "-"], input=js, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert json.loads(got.stdout or "[]") == ["ac", "ac", "ac", "c", "b", "c", "b", "c"], got.stderr
