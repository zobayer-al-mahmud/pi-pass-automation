"""Management figures for the Overview page, computed from completed validation runs only.

Source of truth: the permanent execution records under ``logs/executions`` (one folder per run, with
the verdict of every PI) and the current PI Register list. Nothing is estimated or hardcoded:

* a PI counts once, with its most recent verdict, however many times it was re-run;
* a run that re-checked saved files (simulate) is not a validation run and is left out;
* a PI the automation could not finish has no verdict. It is listed separately, never as sent back.
"""
from __future__ import annotations

import glob
import json
import os
from datetime import datetime

from . import execlog
from .parse.normalize import normalize_pi_number

# The categories shown under Mismatch Analytics; every other failed check is counted as "other".
CATEGORIES = (("pi_number", "PI Number"), ("supplier_name", "Supplier"), ("pi_date", "Date"),
              ("item_name", "Item Description"), ("item_quantity", "Quantity"),
              ("item_rate", "Rate"), ("total_amount", "Total Amount"))
# How runs recorded before mismatch fields were stored name each check in their event log.
_LABELS = {"PI Number": "pi_number", "Supplier Name": "supplier_name", "PI Date": "pi_date",
           "Item Description": "item_name", "Total Quantity": "item_quantity",
           "Item Rate": "item_rate", "Total PI Amount": "total_amount",
           "Discount / Charge": "discount_charge", "Charges Add Up": "additional_charges", "Currency": "currency", "UOM": "uom",
           "HS Code": "hs_code", "GSM": "gsm", "Construction": "construction",
           "Fabric Width": "fabric_width", "Consumption": "consumption"}
VERDICT = {"matched": "passed", "mismatched": "sent_back", "review": "manual_review", "failed": "not_completed"}

_cache: dict = {}       # exec dir -> (meta mtime, rows); finished runs never change


def _from_events(exec_id: str, root: str) -> dict:
    """{pi_number: facts} for a run recorded before facts were stored with each PI."""
    out: dict = {}
    for ev in execlog.read_events(exec_id, root=root):
        pi, det, msg = ev.get("pi"), ev.get("detail") or {}, ev.get("message") or ""
        if not pi:
            continue
        f = out.setdefault(pi, {"mismatch_fields": []})
        f["ts"] = ev.get("ts")
        if ev.get("stage") == "parse" and "total_amount" in det:
            f["supplier"], f["amount"] = det.get("supplier"), det.get("total_amount")
        elif ev.get("stage") == "compare":
            name = msg.split(" — ", 1)[-1]
            key = next((k for lab, k in _LABELS.items() if name.startswith(lab)), None)
            if key == "pi_date" and det.get("erp") not in (None, "(blank)"):
                f["pi_date"] = det["erp"]
            if key and ev.get("level") == "WARNING" and key not in f["mismatch_fields"]:
                f["mismatch_fields"].append(key)
        elif ev.get("stage") == "extract" and ev.get("level") == "WARNING":
            f["mismatch_fields"].append("attachment")
    return out


def _exec_rows(exec_id: str, meta: dict, root: str) -> list:
    pis = [p for p in meta.get("pis", []) if p.get("status") in VERDICT]
    old = _from_events(exec_id, root) if any("mismatch_fields" not in p for p in pis) else {}
    rows = []
    for i, p in enumerate(meta.get("pis", [])):
        can_retry, tries = execlog.retryable(p), len(p.get("history") or [])
        check = tries + 1                                # which of its checks the row shows, for the stored documents
        if p.get("status") not in VERDICT and p.get("history"):
            check = tries
            p = {**p, **p["history"][-1]}            # being retried: the last result still stands
        if p.get("status") not in VERDICT:
            continue
        f = {**old.get(p["pi_number"], {}), **p}
        rows.append({"pi_number": p["pi_number"], "verdict": VERDICT[p["status"]],
                     "supplier": f.get("supplier") or "", "pi_date": f.get("pi_date") or "",
                     "amount": f.get("amount"), "remark": p.get("remark") or "",
                     "short_remark": p.get("short_remark") or "",
                     "mismatch_fields": list(dict.fromkeys(f.get("mismatch_fields") or [])),
                     "checked_at": p.get("finished") or f.get("ts") or meta.get("started"),
                     "exec_id": exec_id, "index": i, "retryable": can_retry, "retries": tries,
                     "documents": p.get("documents"), "check": check,
                     "report": f"/api/executions/{exec_id}/pi/{i}/report" if p.get("report") else ""})
    return rows


def _simulated(jobs_done: str) -> set:
    """Runs that only re-checked saved files, from the job records (older runs carry no flag)."""
    out = set()
    for path in glob.glob(os.path.join(jobs_done, "*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                job = json.load(f)
            if job.get("simulate") and job.get("exec_id"):
                out.add(job["exec_id"])
        except (OSError, ValueError):
            continue
    return out


def _duration(a, b):
    try:
        return max(0, round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()))
    except (TypeError, ValueError):
        return None


def build(register: list, *, root: str = None, jobs_done: str = None, recent: int = 8, newest: bool = False,
          erp: dict = None) -> dict:
    """``erp``: actions.erp_states, what is known of each PI in the ERP. One that was passed there is not pending
    and not checked again; its results stay. ``newest``: the last check of a PI counts even when it did not finish. For the ERP actions, where an
    older result may not be used after a later check failed."""
    root = root or execlog.EXEC_ROOT
    sim = _simulated(jobs_done or os.path.join(execlog.ROOT, "logs", "jobs", "done"))
    rows, activity = [], []
    for ex in execlog.list_executions(root=root, limit=100000):
        exec_id = ex["exec_id"]
        path = os.path.join(root, exec_id, "meta.json")
        try:
            mtime = os.path.getmtime(path)
            hit = _cache.get(path)
            if hit and hit[0] == mtime:
                meta, ex_rows = hit[1], hit[2]
            else:
                meta = execlog.read_meta(exec_id, root)
                ex_rows = _exec_rows(exec_id, meta, root)
                _cache[path] = (mtime, meta, ex_rows)
        except (OSError, ValueError):
            continue
        if meta.get("simulate") or exec_id in sim or meta.get("title") == "Simulate":
            continue
        rows += ex_rows
        if len(activity) < recent:
            c = meta.get("counts", {})
            errors = list(dict.fromkeys(r["remark"] for r in ex_rows if r["verdict"] == "not_completed"))
            if meta.get("state") == "error":
                errors.insert(0, meta.get("message") or "Run failed")
            activity.append({
                "exec_id": exec_id, "title": meta.get("title") or exec_id, "mode": meta.get("mode"),
                "state": meta.get("state"), "started": meta.get("started"),
                "finished": meta.get("finished"),
                "seconds": _duration(meta.get("started"), meta.get("finished")),
                "total": c.get("total", 0), "passed": c.get("matched", 0),
                "sent_back": c.get("mismatched", 0), "manual_review": c.get("review", 0), "not_completed": c.get("failed", 0),
                "error": errors[0] if errors else "",
                "has_report": os.path.exists(os.path.join(root, exec_id, "report.html"))})

    # latest verdict per PI; an attempt that did not finish never replaces an earlier verdict
    latest: dict = {}
    for r in sorted(rows, key=lambda r: r["checked_at"] or ""):
        key = normalize_pi_number(r["pi_number"])
        if not newest and r["verdict"] == "not_completed" and latest.get(key, r)["verdict"] != "not_completed":
            continue
        latest[key] = r
    reg = {}
    for x in register or []:
        reg.setdefault(normalize_pi_number(x.get("pi_number") or x.get("id") or ""), x)
    for key, r in latest.items():
        src = reg.get(key) or {}
        for f in ("supplier", "pi_date", "amount"):
            if r[f] in (None, "") and src.get(f) not in (None, ""):
                r = latest[key] = {**r, f: src[f]}
    erp = erp or {}
    finished = {k for k, e in erp.items() if e["status"] == "PASSED"}
    latest = {k: {**r, "erp": erp.get(k), "retryable": r["retryable"] and k not in finished} for k, r in latest.items()}
    records = sorted(latest.values(), key=lambda r: r["checked_at"] or "", reverse=True)

    done = [r for r in records if r["verdict"] in ("passed", "sent_back")]
    review = [r for r in records if r["verdict"] == "manual_review"]
    passed = [r for r in done if r["verdict"] == "passed"]
    sent = [r for r in done if r["verdict"] == "sent_back"]
    decided = {k for k, r in latest.items() if r["verdict"] != "not_completed"} | finished
    known = {k for k, _ in CATEGORIES}
    mism = [{"key": k, "label": lab, "count": sum(1 for r in sent if k in r["mismatch_fields"])}
            for k, lab in CATEGORIES]
    # what is not checked any more is only listed while an older result still names it
    mism = [m for m in mism if m["count"] or m["key"] not in ("item_quantity", "item_rate")]
    mism.append({"key": "other", "label": "Other checks",
                 "count": sum(1 for r in sent if set(r["mismatch_fields"]) - known)})
    return {
        "summary": {"checked": len(done), "passed": len(passed), "sent_back": len(sent),
                    "manual_review": len(review), "not_completed": len(records) - len(done) - len(review),
                    "pass_rate": round(100 * len(passed) / len(done), 1) if done else None,
                    "value": round(sum(r["amount"] or 0 for r in done), 2),
                    "pending": sum(1 for k in reg if k not in decided), "register": len(reg)},
        "recent": done[:recent], "records": records, "mismatches": mism, "activity": activity,
        "pending_ids": [x.get("id") for k, x in reg.items() if k not in decided],
        "updated": datetime.now().isoformat(timespec="seconds"),
    }
