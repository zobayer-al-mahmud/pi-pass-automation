"""Orchestrator: one unattended run over the submitted PIs (spec §2 workflow).

Written entirely against the ERPDriver interface, so it runs identically with the
FixtureERPDriver (demo/tests) and the DesktopERPDriver (on-site). Failures on one PI
never stop the run — they are logged and the bot moves on (spec §5).
"""
from __future__ import annotations

from datetime import date
from typing import Optional

from .erp.driver import ERPDriver, PIRef
from .parse.pi_parser import parse_pi_file
from .match.engine import compare, load_config
from .models import PIType
from .runlog import RunLog


def run_once(driver: ERPDriver, *, user: str = "", password: str = "",
             submitted_by: str = "", runlog: RunLog = None, cfg: dict = None,
             dry_run: bool = True, on_result=None) -> list:
    """Process every submitted PI once. Returns the list of per-PI result dicts.

    dry_run=True (default): decide + log, but DO NOT click Pass / Send-back in the ERP.
    Flip to False only after the DesktopERPDriver write-backs are verified on-site.
    """
    cfg = cfg or load_config()
    runlog = runlog or RunLog("logs/run.jsonl")
    results = []

    driver.login(user, password)
    try:
        refs = driver.list_submitted_pis(submitted_by)
        for ref in refs:
            res = _process_one(driver, ref, cfg, runlog, dry_run)
            results.append(res)
            if on_result:
                on_result(res)
    finally:
        driver.logout()
    return results


def _process_one(driver, ref: PIRef, cfg, runlog: RunLog, dry_run: bool) -> dict:
    pi_type = PIType(ref.pi_type) if ref.pi_type else PIType.ACCESSORIES
    try:
        erp_doc = driver.get_erp_pi(ref)
        att_path = driver.get_attachment_path(ref)
        if not att_path:
            remark = "Attachment missing or could not be opened. Please correct."
            runlog.record(pi_number=ref.pi_number, pi_type=pi_type.value,
                          result="SEND_BACK", remark=remark, extraction="no-attachment")
            if not dry_run:
                driver.send_back(ref, remark)
            return {"pi_number": ref.pi_number, "pi_type": pi_type.value,
                    "result": "SEND_BACK", "remark": remark, "match": None}

        att_doc = parse_pi_file(att_path, source="attachment", pi_type=pi_type)
        mr = compare(erp_doc, att_doc, cfg, pi_type=pi_type)
        extraction = next((w for w in att_doc.warnings if w.startswith("extraction method")), "")

        if mr.passed:
            runlog.record(pi_number=mr.pi_number, pi_type=pi_type.value, result="PASS",
                          extraction=extraction, confidence=att_doc.confidence)
            if not dry_run:
                driver.pass_pi(ref)
            result = "PASS"
        else:
            runlog.record(pi_number=mr.pi_number, pi_type=pi_type.value, result="SEND_BACK",
                          remark=mr.remark, extraction=extraction, confidence=att_doc.confidence)
            if not dry_run:
                driver.send_back(ref, mr.remark)
            result = "SEND_BACK"

        return {"pi_number": mr.pi_number, "pi_type": pi_type.value, "result": result,
                "remark": mr.remark, "match": mr, "erp": erp_doc, "att": att_doc}

    except Exception as e:  # one bad PI must not stop the run
        err = f"{type(e).__name__}: {e}"
        runlog.record(pi_number=ref.pi_number, pi_type=pi_type.value,
                      result="ERROR", error=err)
        return {"pi_number": ref.pi_number, "pi_type": pi_type.value,
                "result": "ERROR", "error": err, "match": None}
