"""Convenience demo: run the bot over the bundled fixtures and write the HTML report.

    python run_demo.py
"""
import os

from piauto.erp.fixture_driver import FixtureERPDriver
from piauto.runner import run_once
from piauto.runlog import RunLog
from piauto.report import build_report

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    fixtures = os.path.join(HERE, "data", "fixtures")
    os.makedirs(os.path.join(HERE, "logs"), exist_ok=True)
    log = RunLog(os.path.join(HERE, "logs", "run.jsonl"))

    print("Running P.I Pass Automation over sample fixtures (dry-run)...\n")
    results = run_once(driver=FixtureERPDriver(fixtures), runlog=log, dry_run=True)

    for r in results:
        line = f"  {r['pi_number']:<16} {r['result']}"
        if r["result"] != "PASS":
            line += f"   {r.get('remark') or r.get('error','')}"
        print(line)

    report_path = os.path.join(HERE, "logs", "report.html")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(build_report(results))

    print("\nSummary:", log.summary())
    print("Report :", report_path)
    print("Log    :", os.path.join(HERE, "logs", "run.jsonl"))


if __name__ == "__main__":
    main()
