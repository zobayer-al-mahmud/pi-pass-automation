import os
import sys
import shutil
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto import worker, execlog

FIX_ATT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tests", "demo_data", "attachments", "2400116918.PDF")
FIX_ATT2 = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "tests", "demo_data", "attachments", "maheen_PI-027935.pdf")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Point every worker filesystem path at a throwaway tmp dir so tests never touch real logs."""
    jobs = tmp_path / "jobs"
    monkeypatch.setattr(worker, "JOBS_DIR", str(jobs))
    monkeypatch.setattr(worker, "QUEUE_DIR", str(jobs / "queue"))
    monkeypatch.setattr(worker, "DONE_DIR", str(jobs / "done"))
    monkeypatch.setattr(worker, "RUNNING", str(jobs / "running.json"))
    monkeypatch.setattr(worker, "CONTROL", str(jobs / "control.json"))
    monkeypatch.setattr(worker, "WORKER", str(jobs / "worker.json"))
    monkeypatch.setattr(worker, "EXEC_ROOT", str(tmp_path / "executions"))
    monkeypatch.setattr(worker, "CAP_DIR", str(tmp_path / "cap"))
    monkeypatch.setattr(worker, "REPORT", str(tmp_path / "report.html"))
    monkeypatch.setattr(worker, "RUNLOG", str(tmp_path / "run.jsonl"))
    # Isolate SETTINGS too: tests must never read the real config (which has erp_driver=desktop) and
    # so must never attempt to drive the live ERP. Fixture mode keeps execute_job offline.
    import piauto.web.config_store as cs
    monkeypatch.setattr(cs, "get_settings",
                        lambda: {"run": {"erp_driver": "fixture", "dry_run": True}, "erp": {}})
    worker._ensure_dirs()
    return tmp_path


# --- queue -------------------------------------------------------------------
def test_enqueue_and_list(isolated):
    worker.enqueue_job("manual", selected_pis=["pi1"], title="first")
    worker.enqueue_job("manual", selected_pis="all", title="second")
    q = worker.list_queue()
    assert len(q) == 2
    assert q[0]["title"] == "first" and q[1]["title"] == "second"   # FIFO by enqueue time


def test_execute_job_runs_and_persists(isolated):
    cap = isolated / "cap"
    cap.mkdir(exist_ok=True)
    shutil.copy(FIX_ATT, cap / "pi1_erp.pdf")       # ERP only -> missing-document -> mismatched
    job = worker.enqueue_job("manual", selected_pis="all", title="e2e")
    exec_id = worker.process_one()

    assert exec_id
    meta = execlog.read_meta(exec_id, root=worker.EXEC_ROOT)
    assert meta["state"] == "done"
    assert meta["counts"]["total"] == 1 and meta["counts"]["mismatched"] == 1
    # consolidated report written (global + permanent per-execution copy)
    assert os.path.exists(worker.REPORT)
    assert os.path.exists(os.path.join(worker.EXEC_ROOT, exec_id, "report.html"))
    # each processed PI ALSO gets its own individual verification report, linked from meta
    assert meta["pis"] and meta["pis"][0].get("report")
    assert os.path.exists(os.path.join(worker.EXEC_ROOT, exec_id, meta["pis"][0]["report"]))
    # job archived to done/, queue drained, running cleared
    assert worker.list_queue() == []
    assert worker.read_running() is None
    assert any(j["job_id"] == job["job_id"] for j in worker.list_done())


def test_selection_dedup(isolated):
    cap = isolated / "cap"
    cap.mkdir(exist_ok=True)
    shutil.copy(FIX_ATT, cap / "pi1_erp.pdf")
    worker.enqueue_job("manual", selected_pis=["pi1", "pi1"], title="dup")   # duplicate id
    exec_id = worker.process_one()
    meta = execlog.read_meta(exec_id, root=worker.EXEC_ROOT)
    assert meta["counts"]["total"] == 1     # processed once despite the duplicate selection


# --- per-PI sequential processing (user spec) --------------------------------
def test_process_pi_live_capture_failure_is_recorded(isolated, monkeypatch):
    """A PI whose Preview never lands is recorded as failed WITH its own report — it neither aborts
    the batch nor falls back to a stale pair (spec: never proceed without completing the current PI;
    never mix documents between PIs)."""
    log = execlog.ExecutionLog("exec-capfail", root=worker.EXEC_ROOT)
    log.set_total(1)
    monkeypatch.setattr(worker, "_capture_one", lambda *a, **k: None)   # Preview did not land
    item = {"id": "pi1", "pi_number": "PI-029552/2026", "row": 0, "label": 1}
    r, rec = worker._process_pi_live(item, {"erp": {}}, str(isolated / "cap"), None, log)
    assert r["result"] == "ERROR" and rec.get("capture_failed")
    meta = execlog.read_meta("exec-capfail", root=worker.EXEC_ROOT)
    assert meta["counts"]["failed"] == 1 and meta["counts"]["processed"] == 1
    # the failed PI STILL gets an individual report recording its missing/failed status
    assert meta["pis"][0].get("report")
    assert os.path.exists(os.path.join(worker.EXEC_ROOT, "exec-capfail", meta["pis"][0]["report"]))


def test_execute_job_writes_a_report_per_pi(isolated):
    """Two captured pairs -> two individual PI reports, each saved + linked, plus the consolidated one."""
    cap = isolated / "cap"
    cap.mkdir(exist_ok=True)
    shutil.copy(FIX_ATT, cap / "pi1_erp.pdf")
    shutil.copy(FIX_ATT2, cap / "pi2_erp.pdf")       # a DIFFERENT PI (distinct PI number)
    worker.enqueue_job("manual", selected_pis="all", title="per-pi")
    exec_id = worker.process_one()
    meta = execlog.read_meta(exec_id, root=worker.EXEC_ROOT)
    assert meta["counts"]["total"] == 2
    reports = [p.get("report") for p in meta["pis"]]
    assert len(reports) == 2 and all(reports)                       # one report per PI
    assert len(set(reports)) == 2                                   # never shared between PIs
    for rel in reports:
        assert os.path.exists(os.path.join(worker.EXEC_ROOT, exec_id, rel))


def test_per_pi_check_crash_does_not_abort_batch(isolated, monkeypatch):
    """One PI whose verification RAISES must not abort the run: it is recorded as failed and the
    remaining PIs are still processed and reported (spec: one PI's failure never aborts the rest)."""
    cap = isolated / "cap"
    cap.mkdir(exist_ok=True)
    shutil.copy(FIX_ATT, cap / "pi1_erp.pdf")
    shutil.copy(FIX_ATT2, cap / "pi2_erp.pdf")
    import piauto.livecheck as lc
    real = lc.check_pair

    def flaky(erp_pdf, att_pdf=None, cfg=None, log=None, run_id=None):
        if "pi1_erp" in erp_pdf.replace("\\", "/"):
            raise RuntimeError("boom verifying PI 1")
        return real(erp_pdf, att_pdf, cfg, log, run_id)
    monkeypatch.setattr(lc, "check_pair", flaky)

    worker.enqueue_job("manual", selected_pis="all", title="crash")
    exec_id = worker.process_one()
    meta = execlog.read_meta(exec_id, root=worker.EXEC_ROOT)
    assert meta["state"] == "done"                             # NOT aborted to 'error'
    assert meta["counts"]["total"] == 2 and meta["counts"]["processed"] == 2
    assert meta["counts"]["failed"] >= 1                       # the crashed PI recorded as failed
    assert os.path.exists(os.path.join(worker.EXEC_ROOT, exec_id, "report.html"))
    assert all(p.get("report") for p in meta["pis"])           # every PI still got its own report


def test_errored_run_still_writes_consolidated_report(isolated, monkeypatch):
    """If the run errors before the loop (e.g. the PI list can't be read), the consolidated report +
    per-execution report.html are still written, so the history link is never dead."""
    def boom(*a, **k):
        raise RuntimeError("grid boom")
    monkeypatch.setattr(worker, "available_pis", boom)
    worker.enqueue_job("manual", selected_pis="all", title="err")
    exec_id = worker.process_one()
    meta = execlog.read_meta(exec_id, root=worker.EXEC_ROOT)
    assert meta["state"] == "error"
    assert os.path.exists(worker.REPORT)
    assert os.path.exists(os.path.join(worker.EXEC_ROOT, exec_id, "report.html"))


def test_a_job_is_never_out_of_sight_when_it_starts(monkeypatch, tmp_path):
    """The panel asks every moment: a job that is neither queued nor running looked as if it had been cut off."""
    for n, sub in (("JOBS_DIR", ""), ("QUEUE_DIR", "queue"), ("DONE_DIR", "done"), ("RUNNING", "running.json"),
                   ("CONTROL", "control.json"), ("WORKER", "worker.json")):
        monkeypatch.setattr(worker, n, os.path.join(str(tmp_path), sub) if sub else str(tmp_path))
    job, seen = worker.enqueue_job("manual"), []
    real = os.remove
    monkeypatch.setattr(os, "remove", lambda p: (real(p), seen.append(job["job_id"] in worker.active_job_ids()))[0]
                        if "queue" in str(p) else real(p))

    def broken(j, settings=None):
        seen.append(job["job_id"] in worker.active_job_ids())
        raise ValueError("before the run could start")
    monkeypatch.setattr(worker, "execute_job", broken)
    with pytest.raises(ValueError):
        worker.process_one(settings={})
    assert seen == [True, True] and worker.read_running() is None         # and nothing is left behind
