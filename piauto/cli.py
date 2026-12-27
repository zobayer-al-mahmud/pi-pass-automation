"""Command-line entry point.

    python -m piauto check --erp erp.json --attachment file.pdf [--type accessories|fabric]
    python -m piauto parse  <file.pdf>
    python -m piauto run    --fixtures data/fixtures [--report out.html] [--log logs/run.jsonl] [--apply]
"""
from __future__ import annotations

import argparse
import json
import sys

from .parse.pi_parser import parse_pi_file
from .match.engine import compare, load_config
from .models import PIType
from .erp.fixture_driver import FixtureERPDriver, erp_doc_from_dict
from .runner import run_once
from .runlog import RunLog
from .report import build_report


def _print_match(mr):
    head = "PASS" if mr.passed else "SEND BACK"
    print(f"\n=== {mr.pi_number}  [{mr.pi_type.value}]  ->  {head} ===")
    for fr in mr.field_results:
        if not fr.checked:
            continue
        mark = "OK " if fr.matched else "XX "
        print(f"  {mark} {fr.label:<18} ERP={_s(fr.erp_value):<28} PI={_s(fr.att_value)}")
    if not mr.passed:
        print(f"\n  REMARK: {mr.remark}")


def _s(v):
    if v is None:
        return "(blank)"
    if isinstance(v, (list, tuple)):
        return ",".join(map(str, v)) or "(none)"
    return str(v)


def cmd_parse(args):
    doc = parse_pi_file(args.file, source="attachment", pi_type=PIType(args.type))
    print(json.dumps(doc.to_dict(), indent=2, default=str, ensure_ascii=False))


def cmd_check(args):
    with open(args.erp, "r", encoding="utf-8") as f:
        erp_doc = erp_doc_from_dict(json.load(f))
    att_doc = parse_pi_file(args.attachment, source="attachment", pi_type=PIType(args.type))
    mr = compare(erp_doc, att_doc, pi_type=PIType(args.type))
    _print_match(mr)
    sys.exit(0 if mr.passed else 2)


def cmd_run(args):
    driver = FixtureERPDriver(args.fixtures)
    log = RunLog(args.log)
    results = run_once(driver, submitted_by=args.submitted_by, runlog=log,
                       dry_run=not args.apply, on_result=lambda r: print(
                           f"  {r['pi_number']:<16} {r['result']}"
                           + (f"  — {r.get('remark','')}" if r['result'] != 'PASS' else "")))
    print("\nSummary:", log.summary())
    print("Driver actions:", driver.actions)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(build_report(results))
        print("Report written to", args.report)


def main(argv=None):
    p = argparse.ArgumentParser(prog="piauto", description="Ananta P.I Pass Automation")
    sub = p.add_subparsers(dest="cmd", required=True)

    pp = sub.add_parser("parse", help="extract + parse a PI file to JSON")
    pp.add_argument("file")
    pp.add_argument("--type", default="accessories", choices=["accessories", "fabric"])
    pp.set_defaults(func=cmd_parse)

    pc = sub.add_parser("check", help="compare one ERP JSON against one attachment")
    pc.add_argument("--erp", required=True)
    pc.add_argument("--attachment", required=True)
    pc.add_argument("--type", default="accessories", choices=["accessories", "fabric"])
    pc.set_defaults(func=cmd_check)

    pr = sub.add_parser("run", help="run over a fixture register (demo)")
    pr.add_argument("--fixtures", required=True)
    pr.add_argument("--submitted-by", default="")
    pr.add_argument("--log", default="logs/run.jsonl")
    pr.add_argument("--report", default="")
    pr.add_argument("--apply", action="store_true",
                    help="actually call pass/send_back on the driver (default: dry-run)")
    pr.set_defaults(func=cmd_run)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
