"""Live PI check — cross-check the captured ERP/attachment PDF pairs with the real engine.

The desktop capture step saves each submitted PI as a pair in ``logs/erp_capture/``:
``piN_erp.pdf`` (the ERP Preview) and ``piN_att.pdf`` (the supplier attachment). This module
parses and cross-checks every pair, writes the observer report + JSONL run log, and returns
the results — so both the CLI (``live_report.py``) and the superadmin panel's "Run live check"
button share one code path. Read-only on the ERP: it only reads the already-saved PDFs.
"""
from __future__ import annotations

import glob
import json
import os
import re
from datetime import datetime

from .home import HOME
from .parse.pi_parser import parse_pi_file
from .parse import normalize as N
from .match import remark as remarks
from .match.engine import compare, load_config
from .models import PIType
from .report import build_report

CAP_DIR = os.path.join(HOME, "logs", "erp_capture")
REPORT = os.path.join(HOME, "logs", "report.html")
RUNLOG = os.path.join(HOME, "logs", "run.jsonl")


class _NullLog:
    """No-op stand-in for an execlog.ExecutionLog, so callers that don't track an execution
    (the demo/fixture run, the old panel check) keep working unchanged. Any ExecutionLog is a
    drop-in replacement; the real one records every event to disk for the live dashboard/logs."""

    def emit(self, *a, **k):
        return None

    def info(self, *a, **k):
        return None

    def success(self, *a, **k):
        return None

    def warning(self, *a, **k):
        return None

    def error(self, *a, **k):
        return None

    def set_total(self, *a, **k):
        pass

    def pi_processing(self, *a, **k):
        pass

    def pi_done(self, *a, **k):
        pass

    def stage(self, *a, **k):
        pass

    def stage_message(self, *a, **k):
        return ""

    def stage_state(self, *a, **k):
        return ""

    def pi_facts(self, *a, **k):
        pass

    def save_scan(self, *a, **k):
        return ""

    def save_evidence(self, *a, **k):
        return ""

    def save_extracted(self, *a, **k):
        return ""


def _detect_type(erp_doc) -> PIType:
    if re.search(r"Item\s*:?\s*Fabric", erp_doc.raw_text or "", re.I):
        return PIType.FABRIC
    return PIType.ACCESSORIES


def sniff_ext(path: str) -> str:
    """File extension from the content (the ERP's download names files inconsistently)."""
    from .extract import filetype
    return filetype.detect(path) or ".pdf"


def _all_erp_pdfs(cap_dir: str = CAP_DIR):
    return sorted(glob.glob(os.path.join(cap_dir, "pi*_erp.pdf")),
                  key=lambda p: int(re.search(r"pi(\d+)_erp", p).group(1)))


def _att_for(erp_pdf: str):
    """The saved supplier attachment for an ERP capture, of WHATEVER format the supplier used
    (pi{n}_att.pdf / .xlsx / .xls / .jpg / ...). Returns the path, or None if none was saved."""
    idx = int(re.search(r"pi(\d+)_erp", erp_pdf).group(1))
    cap = os.path.dirname(erp_pdf)
    hits = [p for p in glob.glob(os.path.join(cap, f"pi{idx}_att.*"))
            if not p.endswith(".part")]
    return hits[0] if hits else None


def list_pairs(cap_dir: str = CAP_DIR):
    """Return [(index, erp_pdf, att_file)] for every complete capture pair, in order. Prefers the
    capture manifest (files named by PI Number); falls back to the legacy ``pi{n}_`` naming. The
    attachment keeps its native format (PDF/Excel/image) — the extractor routes by extension."""
    from . import capmanifest
    man = capmanifest.read(cap_dir)
    if man:
        pairs = []
        for i, rowm in enumerate(man, 1):
            prev = rowm.get("preview")
            if not prev:
                continue
            ep = os.path.join(cap_dir, prev)
            att = rowm.get("attachment")
            ap = os.path.join(cap_dir, att) if att else None
            if os.path.exists(ep) and ap and os.path.exists(ap):
                pairs.append((i, ep, ap))
        return pairs
    pairs = []
    for erp_pdf in _all_erp_pdfs(cap_dir):
        att = _att_for(erp_pdf)
        if att:
            idx = int(re.search(r"pi(\d+)_erp", erp_pdf).group(1))
            pairs.append((idx, erp_pdf, att))
    return pairs


def list_missing_attachments(cap_dir: str = CAP_DIR):
    """Return [(index, erp_pdf)] for every captured ERP PI whose attachment PDF is absent.

    The ERP captured the PI (so it exists and was submitted) but no supplier document
    could be saved — a missing document, reported distinctly rather than skipped (step 7).
    """
    from . import capmanifest
    man = capmanifest.read(cap_dir)
    if man:
        missing = []
        for i, rowm in enumerate(man, 1):
            prev = rowm.get("preview")
            if not prev:
                continue
            ep = os.path.join(cap_dir, prev)
            if not os.path.exists(ep):
                continue
            att = rowm.get("attachment")
            ap = os.path.join(cap_dir, att) if att else None
            if not ap or not os.path.exists(ap):
                missing.append((i, ep))
        return missing
    missing = []
    for erp_pdf in _all_erp_pdfs(cap_dir):
        if not _att_for(erp_pdf):
            idx = int(re.search(r"pi(\d+)_erp", erp_pdf).group(1))
            missing.append((idx, erp_pdf))
    return missing


def _emit_detail_events(log, pino, mr):
    """Turn a MatchResult into real per-field and per-calculation log events (spec: log the
    mathematical calculations, field comparisons, and validation results). Nothing simulated —
    every line reflects a decision the engine actually made on this PI."""
    # Mathematical validation layer.
    if mr.math is not None and mr.math.checks:
        for c in mr.math.checks:
            lvl = {"pass": "SUCCESS", "fail": "ERROR", "manual": "WARNING"}.get(c.status, "INFO")
            verb = {"pass": "matched", "fail": "FAILED", "manual": "needs manual review"}.get(
                c.status, c.status)
            log.emit(lvl, "math", f"{c.label}: {verb}", pi=pino,
                     detail={"formula": c.formula, "computed": c.computed,
                             "stated": c.stated, "status": c.status})
        s = mr.math.summary()
        log.info("math", f"Mathematical validation completed "
                 f"({s['pass']} passed, {s['fail']} failed, {s['manual']} manual)", pi=pino)
    # Field-by-field comparison. The mandatory pass criteria are numbered in the log in the
    # order they are verified, so an observer sees exactly which criterion decided the outcome.
    crit = 0
    for f in mr.field_results:
        if not f.checked and not getattr(f, "mandatory", False):
            continue
        label = f.label
        if getattr(f, "mandatory", False):
            crit += 1
            label = f"Criterion {crit} — {f.label}"
        det = {"erp": _to_text(f.erp_value), "att": _to_text(f.att_value)}
        if f.note:
            det["note"] = f.note
        if f.matched:
            log.success("compare", f"{label} matched", pi=pino, detail=det)
        elif f.unclear:
            log.warning("compare", f.note or f"{label} is not certain", pi=pino, detail=det)
        else:
            log.warning("compare", (f.note or f"{label} mismatch detected"), pi=pino, detail=det)


def _unread(doc, *, supplier: bool) -> list:
    """Fields a document must yield before it can be compared with the other one."""
    need = [("PI number", doc.pi_number), ("PI date", doc.pi_date),
            ("total amount", doc.total_amount)]
    if supplier:
        need.append(("supplier", doc.supplier_name))
    return [name for name, v in need if v in (None, "")]


def _doc_stages(log, side: str, doc, *, supplier: bool, path: str, expect: str = "") -> None:
    """Report one document as extracted (text was read) and validated (every field the cross-check
    needs was found in it). Opening a file is never reported as having checked it. ``expect`` is the
    ERP's PI number: printed under another caption ("Ref.: DCPI261004ANA01") it has been found, by
    the same rule as in the cross-check."""
    if not (doc.raw_text or "").strip():
        log.stage(f"{side}_extracted", "failed", "No readable text in the document")
        log.stage(f"{side}_validated", "failed", "Nothing could be read")
        return
    log.stage(f"{side}_extracted", "done",
              f"{len(doc.lines)} item line(s) read from {os.path.basename(path)}")
    log.stage(f"{side}_validated", "active")
    miss = _unread(doc, supplier=supplier)
    if "PI number" in miss and expect and N.pi_number_in_text(expect, doc.raw_text, ocr=doc.ocr):
        miss.remove("PI number")
    if miss:
        log.stage(f"{side}_validated", "failed", "Not found in the document: " + ", ".join(miss))
    else:
        log.stage(f"{side}_validated", "done", "All required fields found")


def _saved_file_opened(log, side: str, path: str) -> None:
    """Re-checking files captured earlier: nothing was opened in the ERP, only the saved copy."""
    if log.stage_state(f"{side}_opened") == "waiting":
        log.stage(f"{side}_opening", "skipped", "Saved copy used; the ERP was not opened")
        log.stage(f"{side}_opened", "done", f"Saved file {os.path.basename(path)}")


def _to_text(v):
    if v is None:
        return "(blank)"
    if isinstance(v, (list, tuple)):
        return ", ".join(map(str, v)) if v else "(none)"
    return str(v)


def _facts(erp, pit) -> dict:
    """What the dashboard shows about a PI, as read from the ERP Preview."""
    return {"supplier": erp.supplier_name, "amount": erp.total_amount, "pi_type": pit.value,
            "pi_date": erp.pi_date.isoformat() if erp.pi_date else ""}


def check_pair(erp_pdf: str, att_pdf: str = None, cfg: dict = None, log=None,
               run_id: str = None, expected_pi: str = None):
    """Cross-check ONE captured PI and emit real events for every step. ``att_pdf=None`` is the
    missing-document case. Returns ``(result_dict, rec_dict)`` and does NOT write the report or run
    log — the caller aggregates. This is the single per-PI code path shared by the whole-batch
    ``run_live_check`` and the worker's selective, per-PI processing (so events/retries are uniform).
    """
    cfg = cfg or load_config()
    log = log or _NullLog()
    run_id = run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
    base = os.path.basename(erp_pdf)

    def _ts():
        return datetime.now().isoformat(timespec="seconds")

    log.pi_processing(base)
    if log.stage_state("located") == "waiting":
        log.stage("located", "skipped", "Re-check of saved documents; the ERP was not opened")
    _saved_file_opened(log, "preview", erp_pdf)

    # Missing supplier attachment — a captured ERP PI with no document to verify against (step 7).
    if att_pdf is None:
        log.stage("preview_extracted", "active", "Reading ERP Preview")
        erp = parse_pi_file(erp_pdf, source="erp")
        pit = _detect_type(erp)
        pino = erp.pi_number or base
        _doc_stages(log, "preview", erp, supplier=True, path=erp_pdf)
        log.pi_facts(**_facts(erp, pit), mismatch_fields=["attachment"])
        if log.stage_state("attachment_opened") != "failed":     # the capture already said why
            log.stage("attachment_opened", "failed", "No supplier document was saved for this PI")
        remark = "Attachment document missing — supplier PI not found, cannot verify. Please correct."
        log.warning("extract", remark, pi=pino)
        log.warning("result", "PI verification completed: MISMATCH (missing document)", pi=pino)
        none_there = "No supplier document is attached in the ERP" in (log.stage_message("attachment_opened") or "")
        if not none_there:
            log.pi_facts(no_remark="The supplier document was not saved. Retry this PI")
        log.pi_done(pino, "mismatched", remark, short_remark=NO_DOCUMENT if none_there else "")
        result = {"pi_number": pino, "pi_type": pit.value, "result": "SEND_BACK",
                  "remark": remark, "match": None, "erp": erp, "att": None}
        rec = {"run_id": run_id, "ts": _ts(), "pi_number": pino, "pi_type": pit.value,
               "result": "SEND_BACK", "remark": remark, "confidence": erp.confidence,
               "total_amount": erp.total_amount, "source": "live-erp", "missing_document": True}
        return result, rec

    log.info("parse", f"Reading ERP Preview PDF ({base})", pi=base)
    # If even the ERP Preview is unreadable, record an ERROR so one bad capture never aborts a run.
    log.stage("preview_extracted", "active", "Reading ERP Preview")
    try:
        erp = parse_pi_file(erp_pdf, source="erp")
        pit = _detect_type(erp)
    except Exception as e:  # pragma: no cover - defensive
        remark = f"ERP Preview PDF could not be read ({type(e).__name__}). Re-capture this PI."
        log.error("parse", remark, pi=base)
        log.pi_done(base, "failed", remark)
        result = {"pi_number": base, "pi_type": "?", "result": "ERROR", "remark": remark,
                  "match": None, "erp": None, "att": None}
        rec = {"run_id": run_id, "ts": _ts(), "pi_number": base, "pi_type": "?",
               "result": "ERROR", "remark": remark, "confidence": 0.0,
               "total_amount": None, "source": "live-erp"}
        return result, rec

    pino = erp.pi_number or base
    # Identity guard: the Preview must be the PI that was selected. A Preview that lands on the
    # wrong row would otherwise be verified against this PI's attachment — and could be passed.
    if expected_pi and erp.pi_number and not N.pi_numbers_match(erp.pi_number, expected_pi):
        remark = (f"Captured ERP Preview is for PI {erp.pi_number}, not the selected PI "
                  f"{expected_pi} — the Preview landed on the wrong row. Re-capture this PI.")
        log.error("parse", remark, pi=expected_pi)
        log.stage("preview_extracted", "done", f"Read PI {erp.pi_number}")
        log.stage("located", "failed", f"The ERP opened PI {erp.pi_number} instead")
        log.stage("preview_validated", "failed", f"Shows PI {erp.pi_number}, expected {expected_pi}")
        log.pi_done(expected_pi, "failed", remark)
        result = {"pi_number": expected_pi, "pi_type": pit.value, "result": "ERROR",
                  "remark": remark, "match": None, "erp": erp, "att": None}
        rec = {"run_id": run_id, "ts": _ts(), "pi_number": expected_pi, "pi_type": pit.value,
               "result": "ERROR", "remark": remark, "confidence": erp.confidence,
               "total_amount": erp.total_amount, "source": "live-erp", "wrong_preview": True}
        return result, rec

    log.success("parse", f"ERP Preview parsed: PI {pino} ({pit.value}, total {erp.total_amount})",
                pi=pino, detail={"supplier": erp.supplier_name,
                                 "total_amount": erp.total_amount, "lines": len(erp.lines)})

    _doc_stages(log, "preview", erp, supplier=True, path=erp_pdf)
    log.pi_facts(**_facts(erp, pit))

    # Supplier attachment. A non-PDF (Excel/Word) or an unreadable scan -> flag for manual review
    # rather than crashing the run.
    _saved_file_opened(log, "attachment", att_pdf)
    log.stage("attachment_extracted", "active", "Reading supplier attachment")
    att_ext = os.path.splitext(att_pdf)[1].lower()
    log.info("extract", f"Extracting attachment ({att_ext or 'unknown'})", pi=pino)
    try:
        att = parse_pi_file(att_pdf, source="attachment", pi_type=pit)
    except Exception as e:
        head = b""
        try:
            with open(att_pdf, "rb") as fh:
                head = fh.read(4)
        except OSError:
            pass
        kind = "an Excel/Word (Office) file" if head[:2] == b"PK" else "not a readable PDF"
        remark = (f"Attachment could not be read automatically — it is {kind}. "
                  f"Manual review required ({type(e).__name__}).")
        log.warning("extract", remark, pi=pino)
        log.warning("result", "PI verification completed: MANUAL REVIEW", pi=pino)
        log.pi_facts(mismatch_fields=["attachment"])
        log.pi_done(pino, "review", remark)
        result = {"pi_number": pino, "pi_type": pit.value, "result": "REVIEW",
                  "remark": remark, "match": None, "erp": erp, "att": None}
        rec = {"run_id": run_id, "ts": _ts(), "pi_number": pino, "pi_type": pit.value,
               "result": "REVIEW", "remark": remark, "confidence": 0.0,
               "total_amount": erp.total_amount, "source": "live-erp",
               "unreadable_attachment": True}
        return result, rec
    log.success("extract", f"Attachment extracted ({len(att.lines)} line(s))", pi=pino)
    att, mr = _compare(erp, att, cfg, pit, log, pino)
    _say_what_is_missing(erp, att, mr, log, pino)
    if not mr.passed:
        _keep_evidence(erp, att, mr, log, pino, erp_pdf, att_pdf)

    _doc_stages(log, "attachment", att, supplier=False, path=att_pdf, expect=erp.pi_number)

    log.stage("crosscheck", "active", "Comparing Preview with attachment")
    unclear = [f.label for f in mr.unclear]
    bad = [f.field_key for f in mr.mismatches if not f.unclear]
    log.stage("crosscheck", "done" if mr.passed else "review" if mr.review else "mismatch",
              "All checks matched" if mr.passed else "Not certain: " + ", ".join(unclear)
              if mr.review else "Differs: " + ", ".join(f.label for f in mr.mismatches if not f.unclear))
    log.pi_facts(mismatch_fields=bad, scan=att.ocr or None, scan_proven=(bool(bad) and not mr.review) or None,
                 unclear=[f.note for f in mr.unclear] or None, checks=[
        {"key": f.field_key, "label": f.label, "erp": _to_text(f.erp_value), "pi": _to_text(f.att_value),
         "ok": f.matched, "note": f.note, **({"unclear": True} if f.unclear else {}), **({"say": list(f.say)} if f.say and not f.matched else {})}
        for f in mr.field_results if f.mandatory or not f.matched])
    doubt = _own_lines_agree(erp, att, mr)
    if doubt:
        log.pi_facts(doubt=doubt)
        log.warning("compare", doubt, pi=pino)
    fix, why_none = remarks.verdict(mr, doubt)          # the remark for the merchant, or why there is none
    log.pi_facts(no_remark=why_none if not mr.passed and why_none else None)
    _emit_detail_events(log, pino, mr)
    result_s = "PASS" if mr.passed else "REVIEW" if mr.review else "SEND_BACK"
    pino = mr.pi_number or pino
    if result_s == "PASS":
        log.success("result", "PI verification completed: MATCH", pi=pino)
        log.pi_done(pino, "matched", mr.remark, short_remark="")
    elif result_s == "REVIEW":
        log.warning("result", "PI verification completed: MANUAL REVIEW REQUIRED", pi=pino)
        mr.remark = "Manual Review Required. " + (
            " ".join(f.note or f"{f.label}: not certain." for f in mr.unclear) + " " if unclear else "") + (
            "Seen, but not to be sent back before the document is checked: " + mr.remark if mr.remark else "")
        mr.remark = mr.remark.strip()
        log.pi_done(pino, "review", mr.remark, short_remark="")
    else:
        log.warning("result", "PI verification completed: MISMATCH", pi=pino,
                    detail={"remark": mr.remark})
        log.pi_done(pino, "mismatched", mr.remark, short_remark=fix)
    result = {"pi_number": pino, "pi_type": pit.value, "result": result_s, "remark": mr.remark,
              "match": mr, "erp": erp, "att": att}
    rec = {"run_id": run_id, "ts": _ts(), "pi_number": pino, "pi_type": pit.value,
           "result": result_s, "remark": mr.remark, "confidence": att.confidence,
           "total_amount": erp.total_amount, "source": "live-erp"}
    return result, rec


NO_DOCUMENT = "Please attach the supplier PI. No document is attached to this PI in the ERP."


def _own_lines_agree(erp, att, mr) -> str:
    """A total that differs from the ERP although the PI's own lines add up to the ERP's figure: either
    the supplier's total is wrong or it was misread. The result stays a mismatch, but a person decides. Not when a
    printed discount or charge, itself a proven difference, is what lies between those lines and the total."""
    out = []
    explained = any(f.field_key == "discount_charge" and not f.unclear for f in mr.mismatches)
    for f in mr.mismatches:
        if explained and f.field_key == "total_amount":
            continue
        name, line = {"item_quantity": ("total_quantity", "quantity"), "total_amount": ("total_amount", "amount")}.get(
            f.field_key, ("", ""))
        parts = [getattr(l, line) for l in att.lines] if name else []
        want = getattr(erp, name) if name else None
        if parts and None not in parts and want is not None and abs(sum(parts) - want) < 0.05:
            out.append(f"{f.label}: the PI's own lines add up to the ERP's {N._fmt(want)}")
    return "; ".join(out)


def _look_at_the_page(erp, att, mr, cfg, pit, log, pino) -> None:
    """A typed PDF differs from the ERP. Before that is held against the supplier, the page is also read as a
    picture, several times: the text inside a PDF is not always what is printed. A difference the picture does not
    show the same way is not certain."""
    from .extract import router
    from .match import scancheck
    wrong = [f for f in mr.mismatches if not f.unclear]
    if not wrong or mr.review or att.picture or not str(att.source_path).lower().endswith(".pdf"):
        return
    seen = router.read_as_scan(att.source_path)
    if not seen:
        return                                       # no text recognition installed: the document's own proof stands
    log.info("extract", "Reading the page itself before a difference is held against the supplier", pi=pino)
    chk = scancheck.ScanCheck(erp, seen["scan"], cfg, pit)
    said = chk.confirm({f.field_key: f.att_value if f.field_key == "pi_number" else
                        getattr(att, scancheck.FIGURES[f.field_key], None) if f.field_key in scancheck.FIGURES
                        else None for f in wrong})
    for f in wrong:
        if said[f.field_key]:
            f.unclear, f.say = True, None
            f.note = f"{f.label}: not certain, {said[f.field_key]}."
            log.warning("compare", f.note, pi=pino)
    left = [f for f in wrong if not f.unclear]
    mr.review = not left or any(f.unclear for f in wrong if f.field_key == "pi_number")
    mr.build_remark()


def _say_what_is_missing(erp, att, mr, log, pino) -> None:
    """Nothing that could not be read is passed over in silence: the log, the panel and the report name it."""
    from .parse import complete
    for f in mr.field_results:                       # confirmed from the text of the document, so it is known now
        if f.matched and f.field_key in ("pi_number", "supplier_name") and not getattr(att, f.field_key):
            setattr(att, f.field_key, getattr(erp, f.field_key))
    found = {"preview": complete.record(erp), "attachment": complete.record(att)}
    log.save_extracted(pino, found)
    gaps = {k: v["gaps"] for k, v in found.items() if v["gaps"]}
    for side, name in (("preview", "ERP Preview"), ("attachment", "supplier attachment")):
        rows = len(found[side]["rows"])
        log.info("extract", f"{name}: {rows} item row(s), every value read" if side not in gaps else
                 f"{name}: {rows} item row(s) read", pi=pino)
        for g in gaps.get(side, ()):
            log.warning("extract", f"{name}: {g}", pi=pino)
    log.pi_facts(gaps=gaps or None)


def _keep_evidence(erp, att, mr, log, pino, erp_pdf, att_pdf) -> None:
    from . import evidence
    try:
        folder = log.save_evidence(pino, {"preview": erp_pdf, "attachment": att_pdf}, evidence.collect(erp, att, mr),
                                   "MANUAL REVIEW" if mr.review else "MISMATCH")
        if folder:
            log.pi_facts(evidence_dir=folder)
    except Exception as e:  # noqa: BLE001 - the result stands, but nobody should think the evidence is there
        log.warning("report", f"The source evidence could not be saved ({type(e).__name__}: {e})", pi=pino)


def _compare(erp, att, cfg, pit, log, pino):
    """(attachment, MatchResult). A scan is put to the vote of several readings, and all of them are kept
    with the original. A typed document is compared directly."""
    from .match.scancheck import compare_scan
    extra = ()
    mr = None if att.scan else compare(erp, att, cfg, pi_type=pit)
    if mr is not None and not mr.passed and att.picture:
        # the text of these pages was put there by a scanner: look at the pages themselves
        from .extract import router
        again = router.read_as_scan(att.source_path)
        if again:
            extra, att.scan = (att.raw_text,), again["scan"]
    if att.scan:
        log.info("extract", "This attachment is a scan: comparing several OCR readings", pi=pino)
        poor = [w for w in att.warnings if "poor scan" in w]
        att, mr, seen = compare_scan(erp, att, cfg, pit, extra)
        att.warnings += poor
        folder = log.save_scan(pino, att.source_path, att.scan, {
            **seen, "result": "PASS" if mr.passed else "MANUAL REVIEW" if mr.review else "MISMATCH"})
        if folder:
            log.pi_facts(scan_dir=folder)
        decide = [f for f in seen["fields"] if f["field"] != f["label"]]        # without the fabric notes
        sure = sum(1 for f in decide if f["state"] != "unclear")
        log.info("extract", f"{len(seen['readings'])} OCR readings compared: {sure} of {len(decide)} checks "
                 "are certain", pi=pino, detail={f["label"]: f"{f['state']}, {f['confidence']:.0f}% sure" for f in seen["fields"]})
    elif not mr.passed and not (att.raw_text or "").strip():
        for f in mr.mismatches:                      # nothing could be read: that says nothing about the supplier
            f.unclear, f.note = True, f"{f.label}: the attachment could not be read."
        mr.review = True
        mr.build_remark()
    else:
        _look_at_the_page(erp, att, mr, cfg, pit, log, pino)
    return att, mr


def write_outputs(results: list, recs: list, report_path: str = REPORT,
                  runlog_path: str = RUNLOG, title: str = "P.I Pass Automation — LIVE ERP Run") -> str:
    """Write the consolidated HTML report + JSONL run log from aggregated results. Returns the
    report HTML (so a per-execution copy can be stored too). Shared by run_live_check and the worker."""
    html = build_report(results, title=title)
    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(html)
    if runlog_path:
        os.makedirs(os.path.dirname(os.path.abspath(runlog_path)), exist_ok=True)
        with open(runlog_path, "w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return html


def run_live_check(cap_dir: str = CAP_DIR, report_path: str = REPORT,
                   runlog_path: str = RUNLOG, cfg: dict = None, log=None) -> list:
    """Cross-check every captured pair; write the report + run log; return the results.

    ``log`` is an optional execlog.ExecutionLog — when given, every real step (ERP preview parsed,
    attachment extracted, math validation, field comparison, result) is emitted as an event for the
    live dashboard/log console.
    """
    cfg = cfg or load_config()
    log = log or _NullLog()
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S")
    pairs = list_pairs(cap_dir)
    missing = list_missing_attachments(cap_dir)
    log.set_total(len(pairs) + len(missing))

    results, recs = [], []
    for _, erp_pdf, att_pdf in pairs:
        r, rec = check_pair(erp_pdf, att_pdf, cfg, log, run_id)
        results.append(r)
        recs.append(rec)
    for _, erp_pdf in missing:
        r, rec = check_pair(erp_pdf, None, cfg, log, run_id)
        results.append(r)
        recs.append(rec)

    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(build_report(results, title="P.I Pass Automation — LIVE ERP Run"))
    if runlog_path:
        os.makedirs(os.path.dirname(os.path.abspath(runlog_path)), exist_ok=True)
        with open(runlog_path, "w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return results


def stats_from_results(results: list) -> dict:
    """Aggregate live-check results into dashboard stats."""
    total = len(results)
    npass = sum(1 for r in results if r["result"] == "PASS")
    nsend = sum(1 for r in results if r["result"] == "SEND_BACK")
    nreview = sum(1 for r in results if r["result"] == "REVIEW")
    nerr = sum(1 for r in results if r["result"] == "ERROR")

    def _amt(r):
        try:
            return r["erp"].total_amount or 0
        except Exception:
            return r.get("total_amount") or 0

    by_type: dict = {}
    for r in results:
        t = r.get("pi_type", "?")
        d = by_type.setdefault(t, {"total": 0, "pass": 0})
        d["total"] += 1
        if r["result"] == "PASS":
            d["pass"] += 1
    return {"total": total, "pass": npass, "send_back": nsend, "review": nreview, "error": nerr,
            "pass_rate": round(100 * npass / total, 1) if total else 0.0,
            "total_value": round(sum(_amt(r) for r in results), 2),
            "by_type": by_type}
