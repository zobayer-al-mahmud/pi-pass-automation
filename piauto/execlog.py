"""Event-sourced execution log — the single source of truth for the live dashboard AND the
live log system.

Every processing run is one *execution* with a stable ``exec_id``. The
pipeline emits real, timestamped events as it works; the dashboard stats and the log console are
both just projections of that one append-only stream. Because the stream is on disk, the live view
survives a page refresh, an app restart, and job completion (spec: permanent audit history).

    logs/executions/<exec_id>/
        meta.json      - mode, submitted_by, selection, state, per-PI status, aggregate counts
        events.jsonl   - one real event per line: {seq, ts, pi, stage, level, message, detail}
        report.html    - consolidated report for this execution (written at finish)
    logs/executions/index.jsonl   - one summary line per execution (history list)

Nothing here is simulated: callers emit an event only when the backend actually does the thing.
The module is pure-stdlib and import-safe on any OS.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime

from .home import HOME
from .journal import clean

# Project root = the parent of the piauto package (e.g. D:\APPA), so paths are stable wherever
# the process is launched from (the detached worker's CWD is not always the project root).
ROOT = HOME
EXEC_ROOT = os.path.join(ROOT, "logs", "executions")
INDEX = os.path.join(EXEC_ROOT, "index.jsonl")

# Severity levels used across the UI (spec: clear status indicators).
LEVELS = ("INFO", "SUCCESS", "WARNING", "ERROR")

# Per-PI lifecycle statuses surfaced on the dashboard.
PI_PENDING = "pending"
PI_PROCESSING = "processing"
PI_MATCHED = "matched"
PI_MISMATCHED = "mismatched"
PI_FAILED = "failed"
PI_REVIEW = "review"            # not certain: a person has to decide
PI_STOPPED = "stopped"          # the run ended while this PI was still in progress

# The processing stages of one PI, in display order. A stage only changes state when the backend
# reports it, and each PI holds one record per stage, so counters derived from them cannot double
# count however often an event is delivered or a capture retried.
STAGES = (
    ("selected", "PI Selected"),
    ("located", "ERP PI Located"),
    ("preview_opening", "Preview Opening"),
    ("preview_opened", "Preview Opened"),
    ("preview_extracted", "Preview Data Extracted"),
    ("preview_validated", "Preview Validation Completed"),
    ("attachment_opening", "Attachment Opening"),
    ("attachment_opened", "Attachment Opened"),
    ("attachment_extracted", "Attachment Data Extracted"),
    ("attachment_validated", "Attachment Validation Completed"),
    ("crosscheck", "Preview vs Attachment Cross-Check"),
    ("result", "Final Result"),
)
STAGE_LABELS = dict(STAGES)
# waiting -> active -> done | failed | mismatch; skipped = never reached (or not applicable)
STAGE_STATES = ("waiting", "active", "done", "failed", "mismatch", "review", "skipped")
_FINISHED = ("done", "failed", "mismatch", "review")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _now_ms() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def _seconds(start: str, end: str):
    try:
        return round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds(), 3)
    except (TypeError, ValueError):
        return None


def _atomic_write(path: str, text: str) -> None:
    """Write via tmp + os.replace so a reader never sees a half-written file. Windows refuses the
    replace while a dashboard/stream reader has the file open, so retry briefly."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    for _ in range(40):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.025)
    os.replace(tmp, path)


def _new_stages() -> dict:
    return {k: {"state": "waiting", "started": None, "finished": None, "seconds": None,
                "message": ""} for k, _ in STAGES}


def stage_counts(pis: list) -> dict:
    """Live counters, always recomputed from the per-PI stage records."""
    def n(key, *states):
        return sum(1 for p in pis if (p.get("stages") or {}).get(key, {}).get("state") in states)
    return {
        "preview_opened": n("preview_opened", "done"),
        "preview_read": n("preview_extracted", "done"),
        "preview_passed": n("preview_validated", "done"),
        "preview_failed": n("preview_validated", "failed"),
        "attachment_opened": n("attachment_opened", "done"),
        "attachment_read": n("attachment_extracted", "done"),
        "attachment_passed": n("attachment_validated", "done"),
        "attachment_failed": n("attachment_validated", "failed"),
        # fully processed = both documents went through validation AND were cross-checked
        "cross_checked": n("crosscheck", "done", "mismatch", "review"),
    }


def _another_number(p: dict) -> bool:
    """The PI numbers differ, and not only in a dot or a comma: that would be this PI, written differently."""
    from .parse.normalize import pi_numbers_punctuation_only
    if "pi_number" not in (p.get("mismatch_fields") or []):
        return False
    c = next((c for c in p.get("checks") or [] if c.get("key") == "pi_number"), {})
    return not pi_numbers_punctuation_only(c.get("erp"), c.get("pi"))


def retryable(p: dict) -> bool:
    """A PI whose check did not complete: it failed, was cut off, or one of its two documents could
    not be opened, read or validated. A genuine mismatch between two good documents is not a failure,
    but documents with different PI numbers may be of two PIs: those can be fetched again."""
    if p.get("status") in (PI_FAILED, PI_STOPPED, PI_REVIEW):      # review: a better copy may be there now
        return True
    st = p.get("stages") or {}
    return p.get("status") == PI_MISMATCHED and (_another_number(p) or any(
        st.get(f"{side}_{k}", {}).get("state") == "failed"
        for side in ("preview", "attachment") for k in ("opening", "opened", "extracted", "validated")))


# What a finished attempt leaves on a PI row; moved into its history when the PI is retried.
_ATTEMPT_KEYS = ("status", "remark", "short_remark", "stages", "started", "finished", "seconds",
                 "attempt", "report", "checks", "mismatch_fields", "supplier", "pi_date", "amount",
                 "pi_type", "scan", "unclear", "erp_action", "scan_proven", "scan_dir", "doubt",
                 "no_remark", "evidence_dir", "gaps", "documents")


def _close_open(meta: dict, reason: str) -> None:
    """When a run ends, nothing may be left looking 'in progress'."""
    for p in meta.get("pis", []):
        if p.get("status") != PI_PROCESSING:
            continue
        p["status"], p["remark"] = PI_STOPPED, p.get("remark") or reason
        p["finished"] = _now_ms()
        for st in (p.get("stages") or {}).values():
            if st["state"] == "active":
                st.update(state="failed", finished=p["finished"], message=reason,
                          seconds=_seconds(st["started"], p["finished"]))
            elif st["state"] == "waiting":
                st["state"] = "skipped"


class ExecutionLog:
    """Writer for one execution. Thread-safe (the worker may emit from a helper thread)."""

    def __init__(self, exec_id: str = None, *, mode: str = "manual", submitted_by: str = "",
                 selected=None, title: str = "", root: str = EXEC_ROOT,
                 simulate: bool = False):
        self.exec_id = exec_id or ("exec-" + time.strftime("%Y%m%d-%H%M%S"))
        self.root = root
        self.dir = os.path.join(root, self.exec_id)
        self.events_path = os.path.join(self.dir, "events.jsonl")
        self.meta_path = os.path.join(self.dir, "meta.json")
        self.report_path = os.path.join(self.dir, "report.html")
        self.index_path = os.path.join(root, "index.jsonl")
        os.makedirs(self.dir, exist_ok=True)
        self._lock = threading.RLock()
        self._seq = 0
        self._cur = None                        # the PI row being processed right now
        self._last = None                       # the PI row that finished last
        self.gate = None                        # pause/stop check, set while a job runs
        self.meta = {
            "exec_id": self.exec_id,
            "title": title or self.exec_id,
            "mode": mode,
            "submitted_by": submitted_by,
            "selected": list(selected) if selected not in (None, "all") else (selected or []),
            "simulate": bool(simulate),         # re-check of saved files, not a live validation
            "state": "running",                 # queued|running|paused|stopping|stopped|done|error
            "started": _now_iso(),
            "finished": None,
            "counts": {"total": 0, "processed": 0, "processing": None,
                       "matched": 0, "mismatched": 0, "review": 0, "failed": 0, "remaining": 0},
            "pis": [],                          # [{pi_number, status, remark}] in processing order
            "last_seq": 0,
            "message": "",
        }
        self._flush_meta()
        self._append_index()

    @classmethod
    def reopen(cls, exec_id: str, root: str = EXEC_ROOT) -> "ExecutionLog":
        """Continue a finished run's record, to retry one of its PIs. Nothing already recorded is
        rewritten: events are appended and the earlier result moves into the PI's history."""
        self = cls.__new__(cls)
        self.exec_id, self.root = exec_id, root
        self.dir = os.path.join(root, exec_id)
        self.events_path = os.path.join(self.dir, "events.jsonl")
        self.meta_path = os.path.join(self.dir, "meta.json")
        self.report_path = os.path.join(self.dir, "report.html")
        self.index_path = os.path.join(root, "index.jsonl")
        self._lock = threading.RLock()
        self._cur = self._last = self.gate = None
        self.meta = read_meta(exec_id, root)
        events = read_events(exec_id, root=root)
        self._seq = max([e.get("seq", 0) for e in events] + [self.meta.get("last_seq") or 0])
        return self

    def begin_retry(self, index: int) -> dict:
        """Archive the PI's current result and make it the PI in progress, from the first stage."""
        with self._lock:
            p = self.meta["pis"][index]
            if not retryable(p):
                raise ValueError(f"{p.get('pi_number')} has no failed check to retry")
            c = self.meta["counts"]
            was = {PI_FAILED: "failed", PI_MISMATCHED: "mismatched", PI_REVIEW: "review"}.get(p["status"])
            if was:                                  # it is counted again when the retry finishes
                c[was] = max(c.get(was, 0) - 1, 0)
                c["processed"] = max(c["processed"] - 1, 0)
            p.setdefault("history", []).append(
                {k: p.pop(k) for k in _ATTEMPT_KEYS if k in p})
            now = _now_ms()
            p.update(status=PI_PROCESSING, remark="", started=now, stages=_new_stages())
            p["stages"]["selected"].update(state="done", started=now, finished=now, seconds=0.0,
                                           message=f"Retry {len(p['history'])}")
            c["remaining"] = max(c["total"] - c["processed"], 0)
            c["processing"] = p["pi_number"]
            self.meta["state"] = "running"
            self._cur = p
            self._flush_meta()
            return p

    # --- internal io ---------------------------------------------------------
    def _flush_meta(self) -> None:
        self.meta["last_seq"] = self._seq
        self.meta["counts"]["stages"] = stage_counts(self.meta["pis"])
        _atomic_write(self.meta_path, json.dumps(self.meta, ensure_ascii=False, indent=2))

    def _append_index(self) -> None:
        os.makedirs(self.root, exist_ok=True)
        with open(self.index_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(self._summary(), ensure_ascii=False) + "\n")

    def _summary(self) -> dict:
        c = self.meta["counts"]
        return {"exec_id": self.exec_id, "title": self.meta["title"], "mode": self.meta["mode"],
                "submitted_by": self.meta["submitted_by"], "state": self.meta["state"],
                "started": self.meta["started"], "finished": self.meta["finished"],
                "total": c["total"], "matched": c["matched"], "mismatched": c["mismatched"],
                "review": c.get("review", 0), "failed": c["failed"]}

    # --- event emission ------------------------------------------------------
    def emit(self, level: str, stage: str, message: str, pi: str = None, detail=None) -> dict:
        """Append one real backend event. Returns the event dict (also echoed to stdout)."""
        level = level.upper()
        if level not in LEVELS:
            level = "INFO"
        message, detail = clean(message), clean(detail)        # an error text can quote anything
        with self._lock:
            self._seq += 1
            ev = {"seq": self._seq, "ts": _now_iso(), "pi": pi or "",
                  "stage": stage, "level": level, "message": message,
                  "detail": detail if detail is not None else None}
            with open(self.events_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            self.meta["message"] = message
            self._flush_meta()
            print(f"[{self.exec_id}] {ev['ts']} {level:<7} {stage}"
                  + (f" {pi}" if pi else "") + f" | {message}", flush=True)
            return ev

    # convenience wrappers ----------------------------------------------------
    def info(self, stage, message, **k):
        return self.emit("INFO", stage, message, **k)

    def success(self, stage, message, **k):
        return self.emit("SUCCESS", stage, message, **k)

    def warning(self, stage, message, **k):
        return self.emit("WARNING", stage, message, **k)

    def error(self, stage, message, **k):
        return self.emit("ERROR", stage, message, **k)

    # --- per-PI status + counts ---------------------------------------------
    def set_total(self, total: int, selected=None) -> None:
        with self._lock:
            self.meta["counts"]["total"] = total
            self.meta["counts"]["remaining"] = max(total - self.meta["counts"]["processed"], 0)
            if selected is not None:
                self.meta["selected"] = list(selected)
            self._flush_meta()

    def _pi_entry(self, pi_number: str) -> dict:
        for p in self.meta["pis"]:
            if p["pi_number"] == pi_number:
                return p
        p = {"pi_number": pi_number, "status": PI_PENDING, "remark": ""}
        self.meta["pis"].append(p)
        return p

    def begin_pis(self, items: list) -> None:
        """Register every selected PI up front, so the ones still waiting are visible too.
        ``items`` = [{"id", "pi_number"}] in processing order."""
        with self._lock:
            now = _now_ms()
            for it in items:
                st = _new_stages()
                st["selected"].update(state="done", started=now, finished=now, seconds=0.0)
                self.meta["pis"].append({"id": it.get("id", ""),
                                         "pi_number": it.get("pi_number") or it.get("id", ""),
                                         "status": PI_PENDING, "remark": "", "stages": st})
            self._flush_meta()

    def start_pi(self, pi_id: str) -> None:
        """Make the registered PI ``pi_id`` the current one."""
        with self._lock:
            if self._cur is not None:               # a retry already selected its row
                return
            self._cur = next((p for p in self.meta["pis"]
                              if p.get("id") == pi_id and p["status"] == PI_PENDING), None)
            if self._cur is not None:
                self._cur["status"] = PI_PROCESSING
                self._cur["started"] = _now_ms()
                self.meta["counts"]["processing"] = self._cur["pi_number"]
                self._flush_meta()

    def stage(self, key: str, state: str, message: str = "") -> None:
        """Record that the current PI's stage ``key`` started or finished. Repeating the state a
        stage already has is ignored; a retried stage restarts its own clock. A pause or stop takes
        effect here too, which covers the reading and comparing steps."""
        if self.gate:
            self.gate()
        self._stage(key, state, message)

    def _stage(self, key: str, state: str, message: str = "") -> None:
        if key not in STAGE_LABELS or state not in STAGE_STATES:
            raise ValueError(f"unknown stage/state {key}/{state}")
        with self._lock:
            p = self._cur
            if p is None or not p.get("stages"):
                return
            st, now = p["stages"][key], _now_ms()
            if st["state"] == state and st["message"] == (message or st["message"]):
                return
            if state == "active":
                st.update(state=state, started=now, finished=None, seconds=None, message=message)
                p["current"] = message or STAGE_LABELS[key]
            else:
                if state in _FINISHED:
                    st["started"] = st["started"] or now
                    st["finished"], st["seconds"] = now, _seconds(st["started"], now)
                st["state"] = state
                st["message"] = message or st["message"]
            if state in _FINISHED or key.endswith("_opening"):
                level = {"failed": "ERROR", "mismatch": "WARNING", "review": "WARNING", "done": "SUCCESS"}.get(state, "INFO")
                word = {"active": "started", "done": "completed", "review": "manual review"}.get(state, state)
                self.emit(level, "stage", f"{STAGE_LABELS[key]}: {word}"
                          + (f" - {message}" if message else ""), pi=p["pi_number"],
                          detail={"key": key, "state": state, "seconds": st["seconds"]})
            else:
                self._flush_meta()

    def stage_state(self, key: str) -> str:
        with self._lock:
            return ((self._cur or {}).get("stages") or {}).get(key, {}).get("state", "")

    def stage_message(self, key: str) -> str:
        with self._lock:
            return ((self._cur or {}).get("stages") or {}).get(key, {}).get("message", "")

    def restart_stages(self) -> None:
        """The current PI is being captured again from the start: forget the failed attempt."""
        with self._lock:
            if self._cur is not None and self._cur.get("stages"):
                self._cur["stages"].update({k: v for k, v in _new_stages().items()
                                            if k != "selected"})
                self._cur["attempt"] = self._cur.get("attempt", 1) + 1
                self._flush_meta()

    def pi_facts(self, **facts) -> None:
        """Attach what was read from the documents (supplier, date, amount, ...) to the current PI."""
        with self._lock:
            row = self._cur or next((e for e in self.meta["pis"]
                                     if e["status"] == PI_PROCESSING), None)
            if row is not None:
                row.update({k: v for k, v in facts.items() if v not in (None, "")})
                self._flush_meta()

    def pi_processing(self, pi_number: str) -> None:
        with self._lock:
            if self._cur is not None:           # registered PI already in progress
                return
            row = next((p for p in self.meta["pis"] if p["pi_number"] == pi_number
                        and p["status"] == PI_PENDING), None)
            if row is None:
                row = {"pi_number": pi_number, "remark": ""}
                self.meta["pis"].append(row)
            row["status"] = PI_PROCESSING
            row["started"] = _now_ms()
            self.meta["counts"]["processing"] = pi_number
            self._flush_meta()

    def pi_done(self, pi_number: str, status: str, remark: str = "",
                short_remark: str = None) -> None:
        """Mark a PI finished with one of matched|mismatched|failed and update aggregate counts.

        Processing is serial, so the PI now finishing is the one currently in progress. THAT row is
        re-labelled with the PI number read from the document — never an already-finished row that
        happens to share the number — so two PIs cannot collapse into one row."""
        with self._lock:
            p = self._cur or next((e for e in self.meta["pis"]
                                   if e["status"] == PI_PROCESSING), None)
            if p is None:
                p = next((e for e in self.meta["pis"] if e["pi_number"] == pi_number), None)
            if p is None:
                p = {"pi_number": pi_number}
                self.meta["pis"].append(p)
            final = {PI_MATCHED: "done", PI_FAILED: "failed", PI_REVIEW: "review"}.get(status, "mismatch")
            if p.get("stages"):
                self._cur = p
                for k, st in p["stages"].items():       # whatever was under way did not finish
                    if k != "result" and st["state"] == "active":
                        self._stage(k, "failed", remark)
                    elif k != "result" and st["state"] == "waiting":
                        st["state"] = "skipped"
                self._stage("result", final, {"done": "PASS", "failed": "FAILED", "review": "MANUAL REVIEW"}.get(final, "MISMATCH"))
            p["pi_number"] = pi_number
            p["status"] = status
            p["remark"] = remark
            p["short_remark"] = remark if short_remark is None else short_remark
            p["finished"] = _now_ms()
            p["seconds"] = _seconds(p.get("started"), p["finished"])
            p.pop("current", None)
            c = self.meta["counts"]
            c["processed"] += 1
            if status == PI_MATCHED:
                c["matched"] += 1
            elif status == PI_FAILED:
                c["failed"] += 1
            elif status == PI_REVIEW:
                c["review"] = c.get("review", 0) + 1
            else:
                c["mismatched"] += 1
            c["remaining"] = max(c["total"] - c["processed"], 0)
            c["processing"] = None     # nothing is processing until the next PI starts
            self._cur, self._last = None, p
            self._flush_meta()

    def write_pi_report(self, pi_number: str, html: str) -> str:
        """Save ONE PI's individual verification report under this execution and link it from that
        PI's meta entry (spec: generate and save the individual PI verification report). Returns the
        absolute path. Filenames are PI-Number-safe and de-duplicated so two PIs never clash."""
        import re as _re
        with self._lock:
            safe = _re.sub(r"[^A-Za-z0-9._-]+", "-", (pi_number or "pi").strip()).strip("-.") or "pi"
            os.makedirs(os.path.join(self.dir, "reports"), exist_ok=True)
            rel = os.path.join("reports", safe + ".html")
            path = os.path.join(self.dir, rel)
            n = 2
            while os.path.exists(path):
                rel = os.path.join("reports", f"{safe}-{n}.html")
                path = os.path.join(self.dir, rel)
                n += 1
            _atomic_write(path, html)
            # Link it to the row that JUST finished. Two PIs can resolve to the same number, and
            # each must keep its OWN report.
            p = self._last if self._last and self._last["pi_number"] == pi_number else None
            if p is None:
                p = next((e for e in self.meta["pis"]
                          if e["pi_number"] == pi_number and not e.get("report")), None)
            if p is None:
                p = self._pi_entry(pi_number)
            p["report"] = rel.replace("\\", "/")
            self._flush_meta()
            return path

    def save_scan(self, pi_number: str, original: str, scan, evidence: dict) -> str:
        """Keep a scanned attachment as it was received, with every OCR reading and what was concluded
        from it. Each check gets its own folder; nothing in an earlier one is touched."""
        import hashlib
        import shutil
        from dataclasses import asdict
        with self._lock:
            base = re.sub(r"[^A-Za-z0-9._-]+", "-", (pi_number or "pi").strip()).strip("-.") or "pi"
            rel, n = f"scans/{base}", 2
            while os.path.exists(os.path.join(self.dir, rel)):
                rel, n = f"scans/{base}-{n}", n + 1
            folder = os.path.join(self.dir, rel)
            os.makedirs(folder)
            name = "original" + (os.path.splitext(original)[1].lower() or ".bin")
            shutil.copyfile(original, os.path.join(folder, name))
            with open(os.path.join(folder, name), "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
            files = []
            for i, r in enumerate(scan.readings, 1):
                files.append(f"reading-{i}.txt")
                _atomic_write(os.path.join(folder, files[-1]), r.text)
            cuts = []
            for i, c in enumerate(scan.crops, 1):
                cuts.append({"file": f"enlarged-{i}.png", "word": c["word"].text, "page": c["word"].page + 1,
                             "read": c["read"]})
                c["image"].save(os.path.join(folder, cuts[-1]["file"]))
            words = [{"reading": i, **asdict(w)} for i, r in enumerate(scan.readings, 1) for w in r.words]
            _atomic_write(os.path.join(folder, "words.json"), json.dumps(words, ensure_ascii=False))
            _atomic_write(os.path.join(folder, "ocr.json"), json.dumps(
                {"pi_number": pi_number, "checked": _now_iso(), "original": name, "saved_as": os.path.basename(original),
                 "sha256": digest, "reading_files": files, "enlarged": cuts, **evidence}, ensure_ascii=False, indent=2))
            return rel

    def save_extracted(self, pi_number: str, found: dict) -> str:
        """Everything that was read from both documents of one PI, row by row."""
        with self._lock:
            base = re.sub(r"[^A-Za-z0-9._-]+", "-", (pi_number or "pi").strip()).strip("-.") or "pi"
            os.makedirs(os.path.join(self.dir, "extracted"), exist_ok=True)
            rel, n = f"extracted/{base}.json", 2
            while os.path.exists(os.path.join(self.dir, rel)):
                rel, n = f"extracted/{base}-{n}.json", n + 1
            _atomic_write(os.path.join(self.dir, rel), json.dumps({"pi_number": pi_number, "read": _now_iso(), **found},
                                                                  ensure_ascii=False, indent=2))
            return rel

    def save_evidence(self, pi_number: str, files: dict, fields: list, result: str) -> str:
        """Keep the source of every difference: unchanged copies of both documents, and for each field where its
        values stand in them. Each check gets its own folder; nothing in an earlier one is touched."""
        import hashlib
        import shutil
        with self._lock:
            base = re.sub(r"[^A-Za-z0-9._-]+", "-", (pi_number or "pi").strip()).strip("-.") or "pi"
            rel, n = f"evidence/{base}", 2
            while os.path.exists(os.path.join(self.dir, rel)):
                rel, n = f"evidence/{base}-{n}", n + 1
            folder = os.path.join(self.dir, rel)
            os.makedirs(folder)
            kept = {}
            for side, path in files.items():
                name = side + (os.path.splitext(path)[1].lower() or ".bin")
                shutil.copyfile(path, os.path.join(folder, name))
                with open(os.path.join(folder, name), "rb") as f:
                    kept[side] = {"file": name, "saved_as": os.path.basename(path), "sha256": hashlib.sha256(f.read()).hexdigest()}
            out = []
            for f in fields:
                sides = {}
                for side, s in f["sides"].items():
                    image = s.get("image")
                    name = f"{f['key']}-{side}.png" if image is not None else ""
                    if name:
                        image.save(os.path.join(folder, name))
                    sides[side] = {**{k: v for k, v in s.items() if k != "image"}, "picture": name}
                plain = lambda v: v if isinstance(v, (int, float, str)) or v is None else ", ".join(map(str, v))
                out.append({**f, "erp": plain(f["erp"]), "pi": plain(f["pi"]), "sides": sides})
            _atomic_write(os.path.join(folder, "evidence.json"), json.dumps(
                {"pi_number": pi_number, "checked": _now_iso(), "result": result, "documents": kept, "fields": out},
                ensure_ascii=False, indent=2))
            return rel

    def set_state(self, state: str, message: str = "") -> None:
        with self._lock:
            self.meta["state"] = state
            if message:
                self.meta["message"] = message
            self._flush_meta()

    # --- completion ----------------------------------------------------------
    def finish(self, state: str = "done", report_html: str = None, message: str = "",
               finished: str = None, reason: str = "") -> None:
        """``reason`` is what a PI that was cut off shows as its remark."""
        with self._lock:
            self.meta["state"] = state
            self.meta["finished"] = finished or _now_iso()
            self._cur = None
            _close_open(self.meta, reason or message or f"Run ended ({state})")
            if message:
                self.meta["message"] = message
            self.meta["counts"]["processing"] = None
            self._flush_meta()
            if report_html is not None:
                _atomic_write(self.report_path, report_html)
            self._append_index()   # second index line = the final summary (readers take the last)


# --- readers (used by the Flask thin client) ---------------------------------
def _exec_dir(exec_id: str, root: str = EXEC_ROOT) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", str(exec_id or "")):      # never a path to somewhere else
        raise ValueError("not the id of a run")
    return os.path.join(root, exec_id)


def force_state(exec_id: str, state: str = "stopped", message: str = "",
                root: str = EXEC_ROOT) -> None:
    """Externally set an execution's final state when its own process can't (e.g. a hard Stop killed
    the worker mid-capture). Without this the dashboard/history would show the run 'running' forever
    and the SSE stream would never send its 'end'. Reads meta, marks it terminal, writes it back, and
    appends a final index summary (readers take the last line per exec_id)."""
    meta = read_meta(exec_id, root)
    meta["state"] = state
    meta["finished"] = _now_iso()
    meta.pop("acting", None)
    if message:
        meta["message"] = message
    meta.setdefault("counts", {})["processing"] = None
    _close_open(meta, message or f"Run {state}")
    meta["counts"]["stages"] = stage_counts(meta.get("pis", []))
    _atomic_write(os.path.join(_exec_dir(exec_id, root), "meta.json"),
                  json.dumps(meta, ensure_ascii=False, indent=2))
    try:
        c = meta.get("counts", {})
        summary = {"exec_id": exec_id, "title": meta.get("title", exec_id), "mode": meta.get("mode"),
                   "submitted_by": meta.get("submitted_by", ""), "state": state,
                   "started": meta.get("started"), "finished": meta.get("finished"),
                   "total": c.get("total", 0), "matched": c.get("matched", 0),
                   "mismatched": c.get("mismatched", 0), "review": c.get("review", 0),
                   "failed": c.get("failed", 0)}
        idx = INDEX if root == EXEC_ROOT else os.path.join(root, "index.jsonl")
        with open(idx, "a", encoding="utf-8") as f:
            f.write(json.dumps(summary, ensure_ascii=False) + "\n")
    except Exception:
        pass


def read_patiently(path: str, load, seconds: float = 1.0):
    """``load(file)`` of a file that another program replaces now and then. Windows refuses to open it in that moment,
    which says nothing about what is in it: it is asked again. A file that is not there is not waited for."""
    end = time.monotonic() + seconds
    while True:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return load(f)
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.01)


def read_meta(exec_id: str, root: str = EXEC_ROOT) -> dict:
    return read_patiently(os.path.join(_exec_dir(exec_id, root), "meta.json"), json.load)


def read_events(exec_id: str, since_seq: int = 0, limit: int = None,
                root: str = EXEC_ROOT) -> list:
    """Every event with seq > since_seq, in order. Cheap tail for SSE/poll reconnection."""
    path = os.path.join(_exec_dir(exec_id, root), "events.jsonl")
    out = []
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if ev.get("seq", 0) > since_seq:
                out.append(ev)
    if limit:
        out = out[-limit:]
    return out


def latest_exec_id(root: str = EXEC_ROOT) -> str:
    """The most recently started execution (by directory name), or ''."""
    if not os.path.isdir(root):
        return ""
    ids = [d for d in os.listdir(root)
           if os.path.isdir(os.path.join(root, d)) and os.path.exists(
               os.path.join(root, d, "meta.json"))]
    return sorted(ids)[-1] if ids else ""


def list_executions(root: str = EXEC_ROOT, limit: int = 200) -> list:
    """Execution history, newest first. Folds index.jsonl (last line per exec_id wins) and also
    picks up any execution dir missing from the index (robust to a crash before the index write)."""
    latest: dict = {}
    if os.path.exists(INDEX if root == EXEC_ROOT else os.path.join(root, "index.jsonl")):
        idx = INDEX if root == EXEC_ROOT else os.path.join(root, "index.jsonl")
        with open(idx, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    latest[row["exec_id"]] = row
                except Exception:
                    continue
    if os.path.isdir(root):
        for d in os.listdir(root):
            meta_p = os.path.join(root, d, "meta.json")
            if d not in latest and os.path.exists(meta_p):
                try:
                    m = read_patiently(meta_p, json.load)
                    c = m.get("counts", {})
                    latest[d] = {"exec_id": d, "title": m.get("title", d), "mode": m.get("mode"),
                                 "submitted_by": m.get("submitted_by", ""), "state": m.get("state"),
                                 "started": m.get("started"), "finished": m.get("finished"),
                                 "total": c.get("total", 0), "matched": c.get("matched", 0),
                                 "mismatched": c.get("mismatched", 0), "review": c.get("review", 0),
                                 "failed": c.get("failed", 0)}
                except Exception:
                    continue
    rows = sorted(latest.values(), key=lambda r: r.get("started") or "", reverse=True)
    return rows[:limit]
