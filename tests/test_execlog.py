import os
import sys
import json
import shutil

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto import execlog
from piauto import livecheck

FIX_ATT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tests", "demo_data", "attachments", "2400116918.PDF")


def test_emit_appends_real_events_and_counts(tmp_path):
    root = str(tmp_path / "executions")
    log = execlog.ExecutionLog("exec-test-1", mode="manual", submitted_by="zobayer", root=root)
    log.set_total(2)
    log.pi_processing("PI-A")
    log.success("parse", "ERP Preview parsed: PI PI-A", pi="PI-A")
    log.pi_done("PI-A", execlog.PI_MATCHED, "")
    log.pi_processing("PI-B")
    log.warning("compare", "Supplier Name mismatch detected", pi="PI-B")
    log.pi_done("PI-B", execlog.PI_MISMATCHED, "Supplier Name mismatch")

    evs = execlog.read_events("exec-test-1", root=root)
    assert [e["seq"] for e in evs] == [1, 2]  # only emit() rows carry seq; status changes don't
    assert evs[0]["level"] == "SUCCESS" and evs[0]["pi"] == "PI-A"
    assert evs[1]["level"] == "WARNING" and "mismatch" in evs[1]["message"].lower()

    meta = execlog.read_meta("exec-test-1", root=root)
    c = meta["counts"]
    assert c["total"] == 2 and c["processed"] == 2 and c["remaining"] == 0
    assert c["matched"] == 1 and c["mismatched"] == 1 and c["failed"] == 0
    assert c["processing"] is None
    assert {p["pi_number"]: p["status"] for p in meta["pis"]} == {
        "PI-A": execlog.PI_MATCHED, "PI-B": execlog.PI_MISMATCHED}


def test_duplicate_pi_number_keeps_two_rows(tmp_path):
    """Two captures that resolve to the SAME PI number must NOT collapse into one row, and neither
    may be left stuck 'processing' (serial re-labelling targets the in-flight row, not a finished one
    with the same number). Guards accurate live progress when a capture is mislabelled."""
    root = str(tmp_path / "executions")
    log = execlog.ExecutionLog("exec-dup", root=root)
    log.set_total(2)
    log.pi_processing("fileA.pdf")
    log.pi_done("PI-SAME", execlog.PI_MATCHED, "")
    log.pi_processing("fileB.pdf")
    log.pi_done("PI-SAME", execlog.PI_MATCHED, "")
    meta = execlog.read_meta("exec-dup", root=root)
    c = meta["counts"]
    assert c["processed"] == 2 and c["matched"] == 2 and c["processing"] is None
    assert len(meta["pis"]) == 2                               # two rows, not collapsed into one
    assert all(p["status"] == execlog.PI_MATCHED for p in meta["pis"])   # none stuck 'processing'


def test_write_pi_report_links_distinct_rows_for_same_pi_number(tmp_path):
    """Two PIs that resolve to the same PI number each keep their OWN individual report — the second
    must not overwrite the first's link (spec: never mix documents between PIs)."""
    root = str(tmp_path / "executions")
    log = execlog.ExecutionLog("exec-rep", root=root)
    log.set_total(2)
    log.pi_processing("fileA.pdf"); log.pi_done("X", execlog.PI_MATCHED, "")
    log.write_pi_report("X", "<html>A</html>")
    log.pi_processing("fileB.pdf"); log.pi_done("X", execlog.PI_MATCHED, "")
    log.write_pi_report("X", "<html>B</html>")
    meta = execlog.read_meta("exec-rep", root=root)
    reports = [p.get("report") for p in meta["pis"]]
    assert len(meta["pis"]) == 2
    assert all(reports) and len(set(reports)) == 2          # two rows, two distinct report links
    import pathlib
    contents = sorted(pathlib.Path(root, "exec-rep", r).read_text(encoding="utf-8") for r in reports)
    assert contents == ["<html>A</html>", "<html>B</html>"]


def test_tail_since_seq(tmp_path):
    root = str(tmp_path / "executions")
    log = execlog.ExecutionLog("exec-tail", root=root)
    for i in range(5):
        log.info("stage", f"event {i}")
    tail = execlog.read_events("exec-tail", since_seq=3, root=root)
    assert [e["seq"] for e in tail] == [4, 5]


def test_history_and_permanence_across_reload(tmp_path):
    root = str(tmp_path / "executions")
    log = execlog.ExecutionLog("exec-hist", mode="manual", root=root)
    log.info("system", "started")
    log.finish(state="done", report_html="<html>done</html>")

    # Simulate an app restart: nothing kept in memory, read purely from disk.
    rows = execlog.list_executions(root=root)
    assert any(r["exec_id"] == "exec-hist" and r["state"] == "done" for r in rows)
    meta = execlog.read_meta("exec-hist", root=root)
    assert meta["state"] == "done" and meta["finished"]
    assert os.path.exists(os.path.join(root, "exec-hist", "report.html"))
    # Events survive completion.
    assert execlog.read_events("exec-hist", root=root)[0]["message"] == "started"


def test_run_live_check_emits_real_events(tmp_path):
    cap = tmp_path / "cap"
    cap.mkdir()
    shutil.copy(FIX_ATT, cap / "pi1_erp.pdf")   # ERP side only -> missing document path
    root = str(tmp_path / "executions")
    log = execlog.ExecutionLog("exec-live", root=root)

    results = livecheck.run_live_check(
        cap_dir=str(cap), report_path=str(tmp_path / "report.html"),
        runlog_path=str(tmp_path / "run.jsonl"), log=log)

    assert len(results) == 1 and results[0]["result"] == "SEND_BACK"
    evs = execlog.read_events("exec-live", root=root)
    # The events reflect ACTUAL backend work, not simulated progress.
    assert any(e["stage"] == "result" and "MISMATCH" in e["message"] for e in evs)
    meta = execlog.read_meta("exec-live", root=root)
    assert meta["counts"]["total"] == 1 and meta["counts"]["mismatched"] == 1
