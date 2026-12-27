"""Live stage tracking (exact, never double counted) and the Overview figures built from runs."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto import dashboard, execlog, worker
from piauto.execlog import ExecutionLog

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAP = os.path.join(ROOT, "logs", "erp_capture")


def _log(tmp_path, *pis, **k):
    log = ExecutionLog(root=str(tmp_path / "ex"), exec_id=k.pop("exec_id", "exec-1"), **k)
    log.set_total(len(pis))
    log.begin_pis([{"id": f"pi{i}", "pi_number": p} for i, p in enumerate(pis)])
    return log


def _counts(log):
    return execlog.read_meta(log.exec_id, log.root)["counts"]["stages"]


def test_repeated_events_and_retries_never_double_count(tmp_path):
    log = _log(tmp_path, "A", "B")
    log.start_pi("pi0")
    for _ in range(3):
        log.stage("preview_opened", "done", "saved")
    assert _counts(log)["preview_opened"] == 1
    log.restart_stages()                                  # capture retried from scratch
    assert _counts(log)["preview_opened"] == 0
    log.stage("preview_opened", "done")
    assert _counts(log)["preview_opened"] == 1


def test_opened_is_not_read_and_read_is_not_checked(tmp_path):
    log = _log(tmp_path, "A")
    log.start_pi("pi0")
    log.stage("attachment_opened", "done")
    c = _counts(log)
    assert (c["attachment_opened"], c["attachment_read"], c["attachment_passed"]) == (1, 0, 0)
    log.stage("attachment_extracted", "done")
    c = _counts(log)
    assert (c["attachment_read"], c["attachment_passed"], c["cross_checked"]) == (1, 0, 0)


def test_failure_closes_the_open_stage_and_later_ones_are_not_reached(tmp_path):
    log = _log(tmp_path, "A", "B")
    log.start_pi("pi0")
    log.stage("preview_opening", "active")
    log.pi_done("A", execlog.PI_FAILED, "window did not open")
    a, b = execlog.read_meta(log.exec_id, log.root)["pis"]
    assert a["stages"]["preview_opening"]["state"] == "failed"
    assert a["stages"]["preview_opening"]["seconds"] is not None
    assert a["stages"]["crosscheck"]["state"] == "skipped" and a["stages"]["result"]["state"] == "failed"
    assert b["status"] == "pending"                       # still visible as waiting


def test_stopped_run_leaves_nothing_in_progress(tmp_path):
    log = _log(tmp_path, "A")
    log.start_pi("pi0")
    log.stage("preview_opening", "active")
    execlog.force_state(log.exec_id, "stopped", "Stopped by user", root=log.root)
    p = execlog.read_meta(log.exec_id, log.root)["pis"][0]
    assert p["status"] == "stopped" and p["stages"]["preview_opening"]["state"] == "failed"


def test_two_pis_with_the_same_number_keep_their_own_rows_and_reports(tmp_path):
    log = _log(tmp_path, "A", "A")
    for i in (0, 1):
        log.start_pi(f"pi{i}")
        log.pi_done("A", "matched" if i else "failed", "")
        log.write_pi_report("A", str(i))
    rows = execlog.read_meta(log.exec_id, log.root)["pis"]
    assert [r["status"] for r in rows] == ["failed", "matched"]
    assert rows[0]["report"] != rows[1]["report"]


@pytest.mark.skipif(not os.path.exists(os.path.join(CAP, "26JC6342 (2).pdf")), reason="no capture")
def test_real_documents_through_the_worker(tmp_path, monkeypatch):
    """Live path with only the ERP clicks replaced: real files, real parser, real matching."""
    from piauto.models import PIType
    calls = {"n": 0}

    def fake_capture(settings, cap_dir, item, log, cap=None, failures=None):
        calls["n"] += 1
        cb = worker._mk_cb(log, item["pi_number"])
        cb(step="located", state="done")
        cb(step="preview_opening", state="active")
        if calls["n"] == 1:
            cb(step="preview_opening", state="failed", message="slow")
            return None                                   # first attempt fails, retry succeeds
        for s in ("preview_opening", "preview_opened", "attachment_opening", "attachment_opened"):
            cb(step=s, state="done")
        return {"erp_pdf": os.path.join(CAP, "26JC6342.pdf"),
                "att_pdf": os.path.join(CAP, "26JC6342 (2).pdf")}

    monkeypatch.setattr(worker, "_capture_one", fake_capture)
    from piauto.match.engine import load_config
    log = _log(tmp_path, "26JC6342")
    r, _ = worker._process_pi_live({"id": "pi0", "pi_number": "26JC6342", "row": 0, "label": 1},
                                   {}, str(tmp_path), load_config(), log)
    assert r["result"] == "ERROR" and calls["n"] == 1                    # not tried again on the spot
    log.begin_retry(0)                                                    # as the run does after all the other PIs
    r, _ = worker._process_pi_live({"id": "pi0", "pi_number": "26JC6342", "row": 0, "label": 1},
                                   {}, str(tmp_path), load_config(), log)
    p = execlog.read_meta(log.exec_id, log.root)["pis"][0]
    assert len(p["history"]) == 1 and p["status"] == ("matched" if r["result"] == "PASS" else "mismatched")
    assert all(st["state"] == "done" for k, st in p["stages"].items() if k not in ("crosscheck", "result"))
    assert p["supplier"] and p["amount"] == 2482.5 and p["pi_date"]
    assert _counts(log)["cross_checked"] == 1


def _run(tmp_path, exec_id, rows, **k):
    log = _log(tmp_path, *[r[0] for r in rows], exec_id=exec_id, **k)
    for i, (pi, status, fields, amount) in enumerate(rows):
        log.start_pi(f"pi{i}")
        log.pi_facts(amount=amount, supplier="S", mismatch_fields=fields or ["_"][:0])
        log.pi_done(pi, status, "why")
    log.finish("done", report_html="<p>r</p>")


def test_dashboard_counts_each_pi_once_from_real_runs(tmp_path):
    _run(tmp_path, "exec-1", [("A/1", "mismatched", ["item_rate"], 10.0), ("B", "matched", [], 5.0)])
    _run(tmp_path, "exec-2", [("A/1", "matched", [], 10.0), ("B", "failed", [], None),
                              ("C", "mismatched", ["pi_date", "currency"], 7.5)])
    _run(tmp_path, "exec-3", [("Z", "matched", [], 999.0)], simulate=True)
    d = dashboard.build([{"id": "r1", "pi_number": "A/1"}, {"id": "r2", "pi_number": "D"}],
                        root=str(tmp_path / "ex"), jobs_done=str(tmp_path / "none"))
    s = d["summary"]
    assert (s["checked"], s["passed"], s["sent_back"]) == (3, 2, 1)   # A re-run, B keeps its verdict
    assert s["value"] == 22.5 and s["pass_rate"] == 66.7
    assert s["pending"] == 1 and d["pending_ids"] == ["r2"]
    m = {x["key"]: x["count"] for x in d["mismatches"]}
    assert m["pi_date"] == 1 and m["other"] == 1 and "item_rate" not in m
    assert [a["exec_id"] for a in d["activity"]] and all(a["exec_id"] != "exec-3" for a in d["activity"])


def test_dashboard_is_empty_without_runs(tmp_path):
    d = dashboard.build([], root=str(tmp_path / "ex"), jobs_done=str(tmp_path / "none"))
    assert d["summary"]["checked"] == 0 and d["summary"]["pass_rate"] is None
    assert d["recent"] == [] and d["activity"] == []
