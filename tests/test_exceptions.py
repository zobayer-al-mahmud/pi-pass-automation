"""Exception cases: a PI the bot must NOT decide by itself.

Rule (28 Dec 2026): when the ERP Preview and the supplier attachment cannot be reconciled with
certainty -- a mismatch it cannot prove, or an unusual document -- the PI is marked MANUAL REVIEW.
Nothing is passed, nothing is sent back, no remark goes to the merchant, the reason is written to
the run record, and the run carries on with the next PI.

The pair used here is the real one that prompted the rule: ERP Preview 1000027429 (USD 353.33)
against Hohenstein's advance payment invoice, which is written in EUR (330.00) and states the USD
figure only as a converted amount ("exchange rate 1.0707"). The totals do agree -- but only through
a conversion the bot has no way to verify, so it is not the bot's call.

The two documents are real and live in tests/real_pairs/, which git ignores; these tests skip when
they are not on the machine.
"""
import copy
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto import actions, execlog, worker                       # noqa: E402
from piauto.parse.normalize import normalize_pi_number as norm    # noqa: E402

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "real_pairs")
ERP = os.path.join(HERE, "1000027429_erp_preview.pdf")
ATT = os.path.join(HERE, "1000027429_supplier.pdf")

pytestmark = pytest.mark.skipif(not (os.path.exists(ERP) and os.path.exists(ATT)),
                                reason="real exception documents are not on this machine")

PI = "1000027429"


@pytest.fixture(scope="module")
def checked(tmp_path_factory):
    """Run the real pipeline over the pair once, offline, and hand back its run record."""
    import json
    import shutil
    d = tmp_path_factory.mktemp("exc")
    cap, ex = d / "cap", d / "exec"
    cap.mkdir()
    ex.mkdir()
    shutil.copy(ERP, cap / f"{PI}.pdf")
    shutil.copy(ATT, cap / f"{PI} (2).pdf")
    (cap / "manifest.json").write_text(json.dumps({"pairs": [
        {"pi_id": "pi1", "pi_number": PI, "preview": f"{PI}.pdf", "attachment": f"{PI} (2).pdf"}]}),
        encoding="utf-8")
    job = {"job_id": "job-exc", "mode": "manual", "by": "test", "selected_pis": ["pi1"],
           "simulate": True, "skip_login": True, "title": "exception pair"}
    with pytest.MonkeyPatch.context() as m:                  # nothing in the shared folder: other tests run at the same time
        for name, sub in (("JOBS_DIR", ""), ("QUEUE_DIR", "queue"), ("DONE_DIR", "done"), ("RUNNING", "running.json"),
                          ("CONTROL", "control.json"), ("WORKER", "worker.json")):
            m.setattr(worker, name, str(d / "jobs" / sub) if sub else str(d / "jobs"))
        exec_id = worker.execute_job(job, settings={"run": {"erp_driver": "simulate"}},
                                     cap_dir=str(cap), exec_root=str(ex),
                                     report_path=str(d / "report.html"), runlog_path=str(d / "run.jsonl"))
    return execlog.read_meta(exec_id, str(ex)), exec_id, str(cap)


def test_the_pair_is_marked_manual_review(checked):
    meta, _, _ = checked
    p = meta["pis"][0]
    assert p["pi_number"] == PI
    assert p["status"] == execlog.PI_REVIEW
    assert (meta["counts"]["matched"], meta["counts"]["mismatched"]) == (0, 0)
    assert meta["counts"]["review"] == 1


def test_the_reason_is_kept_for_the_person_who_looks(checked):
    meta, _, _ = checked
    p = meta["pis"][0]
    assert "Manual Review Required" in (p.get("remark") or "")
    assert p.get("unclear"), "the uncertain criterion has to be named, not just the verdict"
    assert any("Total PI Amount" in u for u in p["unclear"])


def test_nothing_is_decided_in_the_erp(checked):
    """The point of the rule: neither action may fire, and no remark may reach the merchant."""
    meta, exec_id, cap = checked
    live = copy.deepcopy(meta)
    live.pop("simulate", None)                  # a simulated run is blocked anyway; test the rule itself
    p = live["pis"][0]
    d = actions.decide(live, 0, latest={norm(PI): (exec_id, 0)}, past=[])
    assert d["action"] is None
    assert d["remark"] == ""
    assert "Manual Review Required" in d["reason"]
    remark, why = actions.fix(p, cap)
    assert remark == "" and "Manual Review Required" in why


def test_the_run_does_not_stop_at_the_exception(checked):
    """It is skipped, not treated as a crash: the run finishes and the next PI would follow."""
    meta, _, _ = checked
    assert meta["state"] == "done"
    assert meta["counts"]["processed"] == meta["counts"]["total"] == 1
    assert meta["counts"]["failed"] == 0 and meta["counts"]["remaining"] == 0
