"""End-to-end: run over the sample fixtures and assert the expected outcomes."""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto.erp.fixture_driver import FixtureERPDriver
from piauto.runner import run_once
from piauto.runlog import RunLog

FIX = os.path.join(os.path.dirname(__file__), "..", "data", "fixtures")


def test_demo_outcomes(tmp_path):
    driver = FixtureERPDriver(FIX)
    log = RunLog(str(tmp_path / "run.jsonl"))
    results = run_once(driver, runlog=log, dry_run=True)
    by_pi = {r["pi_number"]: r["result"] for r in results}
    assert by_pi["2400116918"] == "PASS"
    assert by_pi["PI00928806"] == "PASS"
    assert by_pi["PI-027935/2026"] == "PASS"
    assert by_pi["1441/26/1075"] == "PASS"
    assert by_pi["2400116919"] == "SEND_BACK"
    assert log.summary()["ERROR"] == 0


def test_apply_calls_driver(tmp_path):
    driver = FixtureERPDriver(FIX)
    log = RunLog(str(tmp_path / "run.jsonl"))
    run_once(driver, runlog=log, dry_run=False)
    kinds = [a[0] for a in driver.actions]
    assert "pass" in kinds and "send_back" in kinds
    sb = [a for a in driver.actions if a[0] == "send_back"][0]
    assert "Please correct." in sb[2]
