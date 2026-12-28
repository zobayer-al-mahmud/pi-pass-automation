"""Retry Check: one failed PI is checked again from the start, and nothing earlier is lost.
Real documents, real reader, engine, worker and API; only the ERP clicks are replaced."""
import hashlib
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto import dashboard, execlog, worker
from piauto.web import server

DOCS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "real_pairs")
LIVE = {"run": {"erp_driver": "desktop"}, "erp": {}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    for name, sub in (("JOBS_DIR", ""), ("QUEUE_DIR", "queue"), ("DONE_DIR", "done"), ("RUNNING", "running.json"),
                      ("CONTROL", "control.json"), ("WORKER", "worker.json")):
        monkeypatch.setattr(worker, name, str(jobs / sub) if sub else str(jobs))
    root = str(tmp_path / "ex")
    for name, val in (("EXEC_ROOT", root), ("CAP_DIR", str(tmp_path / "cap")),
                      ("REPORT", str(tmp_path / "report.html")), ("RUNLOG", str(tmp_path / "run.jsonl"))):
        monkeypatch.setattr(worker, name, val)
    monkeypatch.setattr(execlog, "EXEC_ROOT", root)
    monkeypatch.setattr(execlog, "INDEX", os.path.join(root, "index.jsonl"))
    real_read, real_events = execlog.read_meta, execlog.read_events
    monkeypatch.setattr(execlog, "read_meta", lambda e, r=root: real_read(e, r))
    monkeypatch.setattr(execlog, "read_events", lambda e, since_seq=0, limit=None, root=root: real_events(e, since_seq, limit, root))
    from piauto.erp import grid
    monkeypatch.setattr(grid, "records_from_cache", lambda: [
        grid.PIRecord(id="pi1", pi_number="2260519815", row_index=0),
        grid.PIRecord(id="pi2", pi_number="2260519813", row_index=1)])
    # what the ERP "delivers" for each PI; None = the Preview does not open
    erp = {"2260519815": ("2260519815.pdf", "2260519815 (2).pdf"), "2260519813": None, "opened": []}

    def capture(settings, cap_dir, item, log, cap=None, failures=None):
        erp["opened"].append(item["pi_number"])
        cb = worker._mk_cb(log, item["pi_number"], failures)
        cb(step="preview_opening", state="active")
        got = erp[item["pi_number"]]
        if not got:
            cb(step="preview_opening", state="failed", message="no window")
            cb(stage="capture", ok=False, message="Preview URL not found")
            return None
        for s in ("preview_opening", "preview_opened", "attachment_opening", "attachment_opened"):
            cb(step=s, state="done")
        return {"erp_pdf": os.path.join(DOCS, got[0]), "att_pdf": os.path.join(DOCS, got[1])}
    monkeypatch.setattr(worker, "_capture_one", capture)
    job = worker.enqueue_job("manual", selected_pis=["pi1", "pi2"], skip_login=True)
    os.remove(os.path.join(worker.QUEUE_DIR, job["job_id"] + ".json"))
    exec_id = worker.execute_job(job, settings=LIVE)
    erp["opened"].clear()
    return {"erp": erp, "exec": exec_id, "root": root, "tmp": tmp_path}


def _retry(env, index=1):
    job = worker.enqueue_job("manual", selected_pis=["x"], skip_login=True, retry_of={"exec_id": env["exec"], "index": index, "pi_number": "2260519813"})
    worker.process_one(settings=LIVE)
    return job


def _meta(env):
    with open(os.path.join(env["root"], env["exec"], "meta.json"), encoding="utf-8") as f:
        return json.load(f)


def test_retry_checks_only_that_pi_and_updates_the_run(env):
    m = _meta(env)
    assert [p["status"] for p in m["pis"]] == ["matched", "failed"]
    assert "Preview URL not found" in m["pis"][1]["remark"]           # the exact reason
    other = json.dumps(m["pis"][0], sort_keys=True)
    env["erp"]["2260519813"] = ("2260519813.pdf", "2260519813 (2).pdf")
    _retry(env)
    n = _meta(env)
    assert env["erp"]["opened"] == ["2260519813"]                     # only this PI was opened
    assert json.dumps(n["pis"][0], sort_keys=True) == other           # the other one is untouched
    p = n["pis"][1]
    assert p["status"] == "matched" and p["stages"]["crosscheck"]["state"] == "done"
    assert p["history"][0]["status"] == "failed" and "Preview URL" in p["history"][0]["remark"]
    assert p["report"] != p["history"][0]["report"]                   # both reports are kept
    c = n["counts"]
    assert (c["total"], c["processed"], c["matched"], c["failed"], c["remaining"]) == (2, 2, 2, 0, 0)
    assert c["stages"]["cross_checked"] == 2
    assert n["state"] == "done" and n["finished"] == m["finished"]
    ev = execlog.read_events(env["exec"])
    assert [e["seq"] for e in ev] == list(range(1, len(ev) + 1))      # the log continues, no gaps
    d = dashboard.build([], root=env["root"], jobs_done=str(env["tmp"] / "none"))
    assert d["summary"]["checked"] == 2 and d["summary"]["passed"] == 2


def test_failed_retry_shows_its_reason_and_keeps_every_attempt(env):
    _retry(env)
    _retry(env)
    p = _meta(env)["pis"][1]
    assert p["status"] == "failed" and "Preview URL not found" in p["remark"]
    assert [h["status"] for h in p["history"]] == ["failed"] * 3               # original, automatic retry, first retry by hand
    c = _meta(env)["counts"]
    assert (c["processed"], c["failed"]) == (2, 1)


def test_wrong_document_on_retry_is_never_accepted(env):
    env["erp"]["2260519813"] = ("2260519815.pdf", "2260519815 (2).pdf")   # the ERP opens another PI
    _retry(env)
    p = _meta(env)["pis"][1]
    assert p["status"] == "failed" and "2260519815" in p["remark"]


def test_original_documents_are_not_changed(env):
    def digest():
        return {f: hashlib.md5(open(os.path.join(DOCS, f), "rb").read()).hexdigest() for f in os.listdir(DOCS)}
    before = digest()
    env["erp"]["2260519813"] = ("2260519813.pdf", "2260519813 (2).pdf")
    _retry(env)
    assert digest() == before


@pytest.fixture
def client(env, monkeypatch):
    monkeypatch.setattr(server, "_kick_worker", lambda *a: "test")
    monkeypatch.setattr(server.cs, "get_settings", lambda: LIVE)
    c = server.app.test_client()
    with c.session_transaction() as s:
        s["user"] = "admin"
    return c


def test_api_refuses_duplicates_and_pis_without_a_failure(env, client):
    def post(i):
        return client.post("/api/pis/retry", json={"exec_id": env["exec"], "index": i})
    assert post(0).status_code == 409                     # it passed: nothing to retry
    assert post(1).status_code == 200
    assert post(1).status_code == 409                     # already queued
    assert len(worker.list_queue()) == 1
    assert post(99).status_code == 404
    assert client.post("/api/pis/retry", json={"exec_id": "../x", "index": 0}).status_code == 404


def test_simultaneous_clicks_queue_one_retry(env, client):
    import threading
    codes = []

    def click():
        c = server.app.test_client()
        with c.session_transaction() as s:
            s["user"] = "admin"
        codes.append(c.post("/api/pis/retry", json={"exec_id": env["exec"], "index": 1}).status_code)
    ts = [threading.Thread(target=click) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(codes) == [200] + [409] * 5 and len(worker.list_queue()) == 1


def test_retry_needs_login(env):
    assert server.app.test_client().post("/api/pis/retry", json={}).status_code == 401


def test_genuine_mismatch_is_not_a_failed_check():
    ok = {k: {"state": "done"} for k, _ in execlog.STAGES}
    assert not execlog.retryable({"status": "mismatched", "stages": ok})
    assert not execlog.retryable({"status": "matched", "stages": ok})
    assert execlog.retryable({"status": "mismatched", "stages": {**ok, "attachment_validated": {"state": "failed"}}})
    assert execlog.retryable({"status": "stopped"})


def test_second_click_while_running_says_so(env, client):
    worker._beat("busy")                                  # a worker that lives
    worker._atomic_write(worker.RUNNING, {"job_id": "j", "exec_id": env["exec"],
                                          "retry_of": {"exec_id": env["exec"], "index": 1, "pi_number": "2260519813"}})
    r = client.post("/api/pis/retry", json={"exec_id": env["exec"], "index": 1})
    assert r.status_code == 409 and "already being checked" in r.get_json()["error"]


def test_retry_searches_the_real_pi_number_not_a_file_name(monkeypatch):
    from piauto.erp import grid
    monkeypatch.setattr(grid, "records_from_cache", lambda: [
        grid.PIRecord(id="pi9", pi_number="PI#VN-NOV-26", row_index=8),
        grid.PIRecord(id="pi4", pi_number="26/12651J", row_index=3)])
    def target(n):
        t = worker._retry_target({"id": "pi30", "pi_number": n}, {})
        return t["pi_number"], t["row"]
    assert target("PI#VN-NOV-26.pdf") == ("PI#VN-NOV-26", 8)
    assert target("26-12651J (2).pdf") == ("26/12651J", 3)
    assert target("NOT-LISTED-1") == ("NOT-LISTED-1", 0)          # still searched by its number


def _second_failure(env):
    """Make PI 1 a failed check too, so there are two to select."""
    path = os.path.join(env["root"], env["exec"], "meta.json")
    m = _meta(env)
    m["pis"][0].update(status="failed", remark="cut off")
    m["counts"].update(matched=0, failed=2)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(m, f)


def test_selected_failed_pis_are_retried_one_after_the_other(env, client):
    _second_failure(env)
    env["erp"]["2260519813"] = ("2260519813.pdf", "2260519813 (2).pdf")
    items = [{"exec_id": env["exec"], "index": i} for i in (0, 1, 1, 99)]
    r = client.post("/api/pis/retry", json={"items": items}).get_json()
    assert len(r["jobs"]) == 2 and len(r["skipped"]) == 2          # no duplicates, no unknown PI
    while worker.process_one(settings=LIVE):
        pass
    assert env["erp"]["opened"] == ["2260519815", "2260519813"]
    m = _meta(env)
    assert all(p["status"] in ("matched", "mismatched") and len(p["history"]) in (1, 2) for p in m["pis"])
    assert m["counts"]["failed"] == 0 and m["counts"]["processed"] == 2
    assert client.post("/api/pis/retry", json={"items": []}).status_code == 400
    assert client.post("/api/pis/retry", json={"items": [items[0]]}).status_code == 409   # no longer failed


def test_stop_ends_the_whole_selection_but_not_other_jobs(env, client):
    _second_failure(env)
    other = worker.enqueue_job("manual", selected_pis=["pi9"])
    jobs = client.post("/api/pis/retry", json={"items": [
        {"exec_id": env["exec"], "index": i} for i in (0, 1)]}).get_json()["jobs"]
    assert worker.drop_batch(jobs[0]["batch"]) == 2 and worker.drop_batch(None) == 0
    assert [j["job_id"] for j in worker.list_queue()] == [other["job_id"]]


def _cards(path):
    import re
    s = open(path, encoding="utf-8").read()
    n = re.findall(r'<div class="n"[^>]*>(\d+)</div>', s)
    return [int(x) for x in n], s


def test_retry_updates_the_run_report(env):
    run, latest = os.path.join(env["root"], env["exec"], "report.html"), str(env["tmp"] / "report.html")
    assert _cards(run)[0] == [1, 0, 0, 1, 2]
    env["erp"]["2260519813"] = ("2260519813.pdf", "2260519813 (2).pdf")
    _retry(env)
    c = _meta(env)["counts"]
    cards, html = _cards(run)
    assert cards == [c["matched"], c["mismatched"], c["review"], c["failed"], c["total"]] == [2, 0, 0, 0, 2]
    assert html.count('class="pi"') == 2 and "1 PI(s) checked again" in html
    assert _cards(latest)[1] == html


def test_retry_of_an_older_run_leaves_the_latest_report_alone(env):
    latest = env["tmp"] / "report.html"
    latest.write_text("another run", encoding="utf-8")
    env["erp"]["2260519813"] = ("2260519813.pdf", "2260519813 (2).pdf")
    _retry(env)
    assert latest.read_text(encoding="utf-8") == "another run"
    assert _cards(os.path.join(env["root"], env["exec"], "report.html"))[0] == [2, 0, 0, 0, 2]


def test_the_panel_shows_the_report_that_changed_last(env, client, monkeypatch):
    monkeypatch.setattr(server, "REPORT", str(env["tmp"] / "report.html"))
    newer = os.path.join(env["root"], "exec-29990101-000000")          # a later run than the retried one
    os.makedirs(newer)
    with open(os.path.join(newer, "report.html"), "w", encoding="utf-8") as f:
        f.write("later run")
    now = os.path.getmtime(os.path.join(env["root"], env["exec"], "report.html"))
    os.utime(os.path.join(newer, "report.html"), (now + 1, now + 1))
    assert client.get("/api/report").data == b"later run"
    before = client.get("/api/report/info").get_json()
    os.utime(os.path.join(newer, "report.html"), (now - 1, now - 1))
    env["erp"]["2260519813"] = ("2260519813.pdf", "2260519813 (2).pdf")
    _retry(env)
    after = client.get("/api/report/info").get_json()
    assert after["exec_id"] == env["exec"] and after["changed"] != before["changed"] and after["started"]
    assert b"checked again" in client.get("/api/report").data


def test_the_previous_pis_document_is_never_used_for_this_pi(tmp_path):
    """Seen live on 23 Dec 2026: a slow ERP saved the previous PI's document under this PI's name."""
    from types import SimpleNamespace
    import shutil
    here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "real_pairs", "LB202612B052.xlsx")
    for n in ("LB202612B052.xlsx", "PI00984516.xlsx"):
        shutil.copy(here, tmp_path / n)
    log = SimpleNamespace(meta={"pis": [{"pi_number": "LB202612B052", "stages": {
        "attachment_opened": {"message": "Saved as LB202612B052.xlsx"}}}]})
    pair = {"att_pdf": str(tmp_path / "PI00984516.xlsx")}
    assert worker._other_pis_document(log, pair, "PI00984516") == "LB202612B052"
    assert worker._other_pis_document(log, pair, "LB202612B052") == ""        # its own document
    (tmp_path / "PI00984516.xlsx").write_bytes(b"something else")
    assert worker._other_pis_document(log, pair, "PI00984516") == ""
