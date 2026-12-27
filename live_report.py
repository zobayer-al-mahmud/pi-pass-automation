"""Live ERP run report builder (CLI).

Cross-checks every captured PI pair in logs/erp_capture/ (piN_erp.pdf + piN_att.pdf) with the
real engine and writes logs/report.html + logs/run.jsonl — the exact files the superadmin panel
serves. Re-run after each PI is captured to refresh the panel. Read-only on the ERP.

    python live_report.py

The cross-check itself lives in piauto/livecheck.py so the panel's "Run live check" button
shares one code path with this CLI.
"""
from __future__ import annotations

from piauto.livecheck import run_live_check, stats_from_results, REPORT


def main():
    results = run_live_check()
    st = stats_from_results(results)
    print(f"PIs checked: {st['total']}  |  PASS {st['pass']}  |  SEND_BACK {st['send_back']}"
          f"  |  pass rate {st['pass_rate']}%")
    for r in results:
        print(f"  {r['pi_number']:<18} {r['pi_type']:<11} {r['result']}"
              + (f"   {(r['remark'] or '')[:70]}" if r["result"] != "PASS" else ""))
    print(f"Report: {REPORT}  (superadmin -> Report)")


if __name__ == "__main__":
    main()
