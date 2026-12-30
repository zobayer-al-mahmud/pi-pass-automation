"""Which checked PIs may be passed or sent back in the ERP, and the permanent record of each action.

This module decides and records; it never touches the ERP (see erp/approve.py for the clicks).

* The switch is OFF unless config/actions.yaml says ON. OFF: nothing is changed in the ERP.
* ``decide`` is the only place where a verdict becomes an action. A matched PI can only be passed and a
  mismatched PI can only be sent back; everything else is left for a person, with the reason.
* ``by_hand`` is the other way to an action: a person chose Send back in the summary and wrote the remark.
  There is no such way to a pass.
* While the switch is ON the worker acts on each PI right after its check (see erpactions.py). For PIs that
  were checked while it was OFF, or that the check leaves to a person, the user confirms the exact list. The
  worker decides again before each PI, and an answer that differs means that PI is not touched.
* logs/actions.jsonl is append-only: one line per event of an action, the last line of an id counts.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta

import yaml

from . import execlog
from .home import remote
from .match import remark as remarks
from .match.remark import plain as _plain, typed
from .parse.normalize import normalize_pi_number as norm

CONFIG = os.path.join(execlog.ROOT, "config", "actions.yaml")
LOG = os.path.join(execlog.ROOT, "logs", "actions.jsonl")

PASS, SEND_BACK = "pass", "send_back"
TASKS = {PASS: "PI Verified By Team ERP", SEND_BACK: "PI Send Back To Merchant"}
REVIEW, REVIEW_TASK = "manual_review", "Manual Review"      # a decision of a person, kept here only: nothing in the ERP
MIN_REMARK, MAX_REMARK = 5, remarks.LIMIT         # a remark written by hand
MAX_AGE_HOURS = 24                      # an older check may no longer describe what is in the ERP

# confirmed -> saving -> done | unconfirmed; or refused | failed | stopped, with nothing saved
OPEN = ("confirmed", "saving")
_lock = threading.Lock()


# --- the switch ----------------------------------------------------------------------------------
def enabled() -> bool:
    """ON only when the file says so in plain terms; missing or unreadable means OFF."""
    try:
        return (execlog.read_patiently(CONFIG, yaml.safe_load) or {}).get("enabled") is True
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        return False


def set_enabled(on: bool, by: str = "") -> bool:
    on = on is True
    if on != enabled():
        tmp = CONFIG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("# Automatic Pass / Send Back in the ERP. Switched in the panel (PI Register & Live).\n"
                    f"enabled: {'true' if on else 'false'}\n")
        os.replace(tmp, CONFIG)
        now = datetime.now()
        record({"id": now.strftime("switch-%Y%m%d-%H%M%S-%f"), "action": "switch",
                "result": "on" if on else "off", "by": by,
                "message": f"Automatic Pass / Send Back switched {'ON' if on else 'OFF'}"})
    return on


# --- the record ----------------------------------------------------------------------------------
def record(entry: dict) -> dict:
    entry = {**entry, "ts": datetime.now().isoformat(timespec="milliseconds")}
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with _lock, open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())            # "saving" must be on disk before Save is clicked
    return entry


def history(active_jobs=()) -> list:
    """Every action with its latest state, newest first. An action whose job is gone cannot still be
    open: cut off before Save it was not done, cut off after Save its result is not known."""
    out: dict = {}
    try:
        with open(LOG, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                    old = out.get(e["id"], {})      # the worker may be quicker than the panel's own line
                    out[e["id"]] = {**e, **old} if old and e["result"] == "confirmed" else {**old, **e}
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    for e in out.values():
        if e.get("result") in OPEN and e.get("job_id") not in active_jobs:
            if e["result"] == "saving":
                e.update(result="unconfirmed", message="Cut off after Save was pressed. Check this PI in the ERP.")
            else:
                e.update(result="stopped", message="Cut off before this PI; nothing was saved in the ERP")
    return sorted(out.values(), key=lambda e: e["ts"], reverse=True)


CSV_COLUMNS = (("ts", "Time"), ("pi_number", "PI number"), ("status", "Check result"), ("task", "ERP task"),
               ("remark", "Remarks"), ("result", "Execution result"), ("message", "Details"),
               ("by", "Confirmed by"), ("decided", "Decided by"), ("exec_id", "Run"))


def to_csv(rows) -> str:
    def cell(v):                        # a remark may not turn into a formula in Excel
        v = "" if v is None else str(v)
        return "'" + v if v[:1] in ("=", "+", "-", "@") else v
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in CSV_COLUMNS])
    w.writerows([cell({**r, "decided": "Person" if r.get("by_hand") else "Check result, automatic" if r.get("auto") else "Check result"}.get(k))
                 for k, _ in CSV_COLUMNS] for r in rows)
    return buf.getvalue()


# --- passed in the ERP: finished for good ----------------------------------------------------------
def passed(past: list = None) -> dict:
    """{PI number: its entry} of every PI that was passed in the ERP. Only a pass that the PI Register confirmed
    counts, and it counts for ever: such a PI is not selected, checked or acted on again, whatever list it comes
    back in. Its runs, reports and documents stay."""
    out: dict = {}
    for e in history() if past is None else past:           # newest first
        key = norm(e.get("pi_number"))
        if key and e.get("action") == PASS and e.get("result") == "done":
            out.setdefault(key, e)
    return out


def already(entry: dict) -> str:
    """What is said about a PI of ``passed`` wherever it is refused."""
    try:
        return "Already passed in the ERP on " + datetime.fromisoformat(entry["ts"]).strftime("%d %b %Y, %H:%M")
    except (KeyError, TypeError, ValueError):
        return "Already passed in the ERP"


def erp_states(past: list) -> dict:
    """{PI number: {"status", "ts", "by"}} for the lists: PASSED, or CHECK when Save was pressed last and the PI
    Register did not confirm it. A PI that is not in it is simply waiting."""
    out, seen = {}, set()
    for e in past:
        key = norm(e.get("pi_number"))
        if e.get("action") in TASKS and key not in seen:
            seen.add(key)
            if e.get("result") == "unconfirmed":
                out[key] = {"status": "CHECK", "ts": e.get("ts"), "by": e.get("by") or ""}
    for key, e in passed(past).items():
        out[key] = {"status": "PASSED", "ts": e.get("ts"), "by": e.get("by") or ""}
    return out


# --- set to Manual Review by a person --------------------------------------------------------------
def under_review(past: list, pi_number) -> dict:
    """The entry that set this PI to Manual Review, or {}. It holds for every check of the PI, also a new one, until
    somebody lifts it."""
    key = norm(pi_number)
    e = next((e for e in past or [] if e.get("action") == REVIEW and norm(e.get("pi_number")) == key), {})
    return e if e.get("result") == "done" else {}


def review_blocked(meta: dict, index: int, *, latest: dict, past: list) -> str:
    """Why this PI cannot be set to Manual Review now; '' when it can."""
    p = meta["pis"][index]
    key = norm(p.get("pi_number"))
    if meta.get("simulate"):
        return "This run only re-checked saved files"
    if key in (finished := passed(past or [])):
        return already(finished[key])
    if not key or p.get("status") not in (execlog.PI_MATCHED, execlog.PI_MISMATCHED, execlog.PI_REVIEW, execlog.PI_FAILED):
        return "The check did not finish"
    if under_review(past, key):
        return "Already set to Manual Review"
    if (latest or {}).get(key) != (meta["exec_id"], index):
        return "There is a newer check of this PI"
    for e in past or []:
        if e.get("action") in TASKS and norm(e.get("pi_number")) == key and e["ts"] >= (p.get("finished") or ""):
            if e.get("result") == "done":
                return "Already done in the ERP"
            if e.get("result") in OPEN:
                return "Already confirmed and waiting"
    return ""


def review_reason(text) -> tuple:
    """(reason, '') as it is recorded, or ('', what is wrong with it)."""
    reason = " ".join(text.split()) if isinstance(text, str) else ""
    if len(re.sub(r"\W", "", reason)) < MIN_REMARK:
        return "", "Write the reason for the Manual Review"
    if len(reason) > MAX_REMARK or not reason.isprintable():
        return "", f"The reason must be plain text of at most {MAX_REMARK} characters"
    return reason, ""


def set_review(meta: dict, index: int, reason: str, by: str, lift: bool = False) -> dict:
    p = meta["pis"][index]
    return record({"id": f"rev-{uuid.uuid4().hex[:10]}-{index}", "exec_id": meta["exec_id"], "index": index,
                   "pi_number": p.get("pi_number"), "status": p.get("status"), "action": REVIEW, "task": REVIEW_TASK,
                   "remark": reason, "by": by, "by_hand": True, "manual": True, "result": "lifted" if lift else "done",
                   "message": "Manual Review lifted" if lift else "Set to Manual Review. Nothing was changed in the ERP"})


# --- the decision --------------------------------------------------------------------------------
def _latest(root) -> dict:
    """{PI number: (exec_id, index)} of the newest live check of every PI, also one that did not finish."""
    from . import dashboard
    return {norm(r["pi_number"]): (r["exec_id"], r["index"])
            for r in dashboard.build([], root=root, newest=True)["records"]}


def _unsure(p: dict) -> str:
    """Why a person has to look, with the first thing that is not certain."""
    first = next(iter(p.get("unclear") or []), "")
    return "Manual Review Required: " + (first or "the documents could not be read for certain").rstrip(".")


def _no(reason: str) -> dict:
    return {"action": None, "remark": "", "reason": reason}


def blocked(meta: dict, index: int, *, latest: dict = None, past: list = None, now=None, again: bool = False) -> str:
    """Why nothing at all may be done with this PI in the ERP, whoever decides it; '' when it may. ``again``: a
    retry, which first asks the register what became of a Save that was not confirmed."""
    p = meta["pis"][index]
    if meta.get("simulate"):
        return "This run only re-checked saved files"
    key = norm(p.get("pi_number"))
    if key in (finished := passed(past or [])):
        return already(finished[key])
    if p.get("status") not in (execlog.PI_MATCHED, execlog.PI_MISMATCHED, execlog.PI_REVIEW):
        return "The check did not finish"
    if not key or sum(norm(q.get("pi_number")) == key for q in meta["pis"]) > 1:
        return "This PI number is in the run more than once"
    mark = under_review(past, key)
    if mark:
        return f"Set to Manual Review by {mark.get('by') or 'a user'}: {mark.get('remark')}"
    if (latest or {}).get(key) != (meta["exec_id"], index):
        return "There is a newer check of this PI"
    try:
        done = datetime.fromisoformat(p["finished"])
    except (KeyError, TypeError, ValueError):
        return "The time of the check is not known"
    if (now or datetime.now()) - done > timedelta(hours=MAX_AGE_HOURS):
        return f"Checked more than {MAX_AGE_HOURS} hours ago. Check it again first"
    for e in past or []:
        if (e.get("action") in TASKS and norm(e.get("pi_number")) == key and e["ts"] >= p["finished"]
                and e.get("result") in ("done", "unconfirmed") + OPEN and not (again and e["result"] == "unconfirmed")):
            return {"done": "Already done in the ERP", "unconfirmed": "Save was pressed, but the result was not "
                    "confirmed. Check this PI in the ERP"}.get(e["result"], "Already confirmed and waiting")
    if not isinstance(p.get("amount"), (int, float)):
        return "The ERP amount was not recorded, so the PI cannot be identified safely"
    return ""


def by_hand(meta: dict, index: int, remark: str, **known) -> dict:
    """A person chose to send this PI back, whatever the check says, and wrote the remark. The PI must
    still be the one that was checked, and not be done already. ``known`` is as for ``blocked``."""
    why = blocked(meta, index, **known)
    if why:
        return _no(why)
    remark = _plain(remark if isinstance(remark, str) else "")
    if len(re.sub(r"[^A-Za-z0-9]", "", typed(remark))) < MIN_REMARK and remark.isascii():
        return _no("Write a remark for the merchant")
    if len(remark) > MAX_REMARK:
        return _no(f"The remark is longer than {MAX_REMARK} characters")
    if not remark.isascii() or not remark.isprintable():
        return _no("The remark has characters that cannot be typed into the ERP. Use plain English letters")
    return {"action": SEND_BACK, "remark": remark, "reason": ""}


def decide(meta: dict, index: int, **known) -> dict:
    """{"action": "pass" | "send_back" | None, "remark", "reason"} for one PI of a run."""
    no = _no
    p = meta["pis"][index]
    status, st = p.get("status"), p.get("stages") or {}
    state = lambda k: (st.get(k) or {}).get("state")
    why = blocked(meta, index, **known)
    if why:
        return no(why)
    if status == execlog.PI_REVIEW:
        return no(_unsure(p))
    if execlog.retryable(p):
        return no("PI number differs: it may be the wrong document. Review it" if "pi_number" in
                  (p.get("mismatch_fields") or []) else "A document is missing or could not be read. Review it")
    read = all(state(f"{d}_{k}") == "done" for d in ("preview", "attachment") for k in ("extracted", "validated"))
    if not read:
        return no("Both documents were not fully checked. Review it")
    if p.get("scan") and not p.get("scan_dir"):
        return no("This scan was read before the strict scan check existed. Check it again first")
    checks, wrong = p.get("checks") or [], p.get("mismatch_fields") or []
    if status == execlog.PI_MATCHED:
        if state("crosscheck") != "done" or state("result") != "done" or wrong or not checks or not all(
                c.get("ok") is True for c in checks):
            return no("The result and its checks do not agree. Review it")
        return {"action": PASS, "remark": "", "reason": ""}
    if state("crosscheck") != "mismatch" or not wrong or all(c.get("ok") for c in checks):
        return no("The result and its checks do not agree. Review it")
    if (p.get("scan") or p.get("unclear")) and p.get("scan_proven") is not True:
        return no("The difference is not proven. " + _unsure(p))
    if p.get("doubt"):
        return no(p["doubt"] + ". Look at the PI before sending it back")
    remark = typed(p.get("short_remark"))
    if not remark:
        return no((p.get("no_remark") or remarks.NOT_CERTAIN) + ". No remark was written")
    return {"action": SEND_BACK, "remark": remark, "reason": ""}


def _saved(p: dict, side: str, cap_dir: str) -> str:
    msg = ((p.get("stages") or {}).get(f"{side}_opened") or {}).get("message") or ""
    m = re.match(r"Saved (?:as|file) (.+)", msg)
    path = os.path.join(cap_dir, os.path.basename(m.group(1).strip())) if m else ""
    if not path or not os.path.isfile(path):
        return ""
    # Downloads are deleted after some days (documents.py) and their name is then free again: a file that is
    # newer than this check belongs to a later one.
    if p.get("finished") and os.path.getmtime(path) > datetime.fromisoformat(p["finished"]).timestamp():
        return ""
    return path


NOT_FOUND = "The saved documents were not found. Check this PI again first"


def _second_look(p: dict, cap_dir: str) -> tuple:
    """(why not, ERP document, supplier document, result) of the saved documents, compared once more
    with the rules of today."""
    from .livecheck import _detect_type
    from .match.engine import compare, load_config
    from .parse.pi_parser import parse_pi_file
    no = lambda why: (why, None, None, None)
    preview, attachment = (_saved(p, side, cap_dir) for side in ("preview", "attachment"))
    if not preview or not attachment:
        return no(NOT_FOUND)
    if remote() and attachment.lower().endswith((".doc", ".rtf")):
        return no(NOT_FOUND)                     # Word reads these, on the worker; here what it recorded is used
    try:
        erp = parse_pi_file(preview, source="erp")
        kind = _detect_type(erp)
        att = parse_pi_file(attachment, source="attachment", pi_type=kind)
        mr = compare(erp, att, load_config(), pi_type=kind)
    except Exception as e:  # noqa: BLE001 - whatever it is, this PI is not certain
        return no(f"The saved documents could not be checked once more ({type(e).__name__}). Check this PI again first")
    if norm(erp.pi_number) != norm(p.get("pi_number")):
        return no("The saved ERP Preview is of another PI. Check this PI again first")
    return "", erp, att, mr


def recheck(p: dict, decision: dict, cap_dir: str) -> str:
    """Cross-check the saved documents of a PI once more, with the rules of today, before the ERP is
    touched. '' when they give the same action and the same remark, else why the PI is left alone.
    Nothing is written: the result of the run stays as it is. A scan was already read several times."""
    from .livecheck import _own_lines_agree
    if p.get("scan"):
        return ""
    why, erp, att, mr = _second_look(p, cap_dir)
    if why:
        return why
    now = PASS if mr.passed else SEND_BACK
    if mr.review:
        return "A second look at the saved documents is not certain. Look at the PI"
    if now != decision["action"]:
        return f"A second look at the saved documents gives {'PASS' if mr.passed else 'MISMATCH'}. Check this PI again first"
    doubt = "" if mr.passed else _own_lines_agree(erp, att, mr)
    if doubt:
        return doubt + ". Look at the PI before sending it back"
    if now == SEND_BACK and mr.build_short_remark() != decision["remark"]:
        return "A second look at the saved documents gives another remark. Check this PI again first"
    return ""


_fixes: dict = {}
_looking = threading.Lock()


def fix(p: dict, cap_dir: str) -> tuple:
    """(remark, '') for the merchant, or ('', why there is none), for one checked PI. Every place that
    shows or sends a remark takes it from here. The saved documents are compared once more with the rules
    of today, so a difference that was a mistake of an older check is never repeated. When they are gone,
    the values recorded with the check are used. The answer is kept until a document or a rule changes."""
    status = p.get("status")
    if status == execlog.PI_MATCHED:
        return "", "No difference was found, so there is nothing to correct"
    if status == execlog.PI_REVIEW:
        return "", _unsure(p)
    if status != execlog.PI_MISMATCHED:
        return "", "The check did not finish"
    if (p.get("mismatch_fields") or []) == ["attachment"]:
        none_there = "No supplier document is attached in the ERP" in (
            ((p.get("stages") or {}).get("attachment_opened") or {}).get("message") or "")
        from .livecheck import NO_DOCUMENT
        return (NO_DOCUMENT, "") if none_there else ("", "The supplier document was not saved. Retry this PI")
    if p.get("doubt"):
        return "", p["doubt"] + ". Look at the PI before sending it back"
    if remarks.another_pi(remarks.read_and_wrong(p.get("checks"))):
        return "", remarks.ANOTHER_PI
    if (p.get("scan") or p.get("unclear")) and p.get("scan_proven") is not True:
        return "", "The difference is not proven. " + _unsure(p)
    from .match import engine
    recorded = remarks.from_checks(p.get("checks"), engine.ignored(engine.load_config()))
    if p.get("scan"):                               # already read several times; reading it again takes minutes
        return (recorded, "") if recorded else ("", remarks.NOT_CERTAIN)
    from .parse import pi_parser
    saved = [_saved(p, side, cap_dir) for side in ("preview", "attachment")]
    stamp = lambda path: (path, os.path.getmtime(path)) if path and os.path.exists(path) else (path, 0)
    key = (norm(p.get("pi_number")), *map(stamp, saved), stamp(engine._CONFIG_PATH), stamp(pi_parser._SUPPLIERS_PATH))
    with _looking:                                  # one at a time, and never the same PI twice
        if key not in _fixes:
            from .livecheck import _own_lines_agree
            why, erp, att, mr = _second_look(p, cap_dir)
            if not why and mr.passed:
                out = "", "A second look at the saved documents gives PASS. Check this PI again first"
            elif not why and (att.scan or att.ocr or att.picture):
                out = "", "This attachment is a scan: one reading of it proves nothing. Check this PI again first"
            elif not why:
                out = remarks.verdict(mr, _own_lines_agree(erp, att, mr))
            else:
                out = None if why == NOT_FOUND else ("", why)
            if len(_fixes) > 2000:
                _fixes.clear()
            _fixes[key] = out
        out = _fixes[key]
    return out or ((recorded, "") if recorded else ("", NOT_FOUND))


def settle(p: dict, decision: dict, cap_dir: str) -> dict:
    """The decision with the remark of ``fix``: a send back without a certain remark is left to a person."""
    if decision["action"] != SEND_BACK:
        return decision
    text, why = fix(p, cap_dir)
    return {**decision, "remark": text} if text else _no(why)


RETRY = ("failed", "unconfirmed", "refused", "stopped")


def last_action(past: list, exec_id: str, index: int, since: str = "") -> dict:
    """The newest action on one PI of a run (``past`` is newest first), or {}."""
    return next((e for e in past if e.get("action") in TASKS and e.get("exec_id") == exec_id and e.get("index") == index
                 and e["ts"] >= (since or "")), {})


def retry_of(meta: dict, index: int, *, latest: dict, past: list, cap_dir: str) -> dict:
    """The same action once more for a PI whose action did not succeed: {"action", "remark", "reason", "by_hand",
    "saved_before"}. It is decided anew, with every rule of the first time."""
    p, last = meta["pis"][index], {}
    last = last_action(past, meta["exec_id"], index, p.get("finished"))
    if last.get("result") not in RETRY:
        return {**_no("There is no action to retry"), "by_hand": False, "saved_before": False}
    known = {"latest": latest, "past": past, "again": True}
    own = bool(last.get("by_hand"))
    now = (by_hand(meta, index, last.get("remark"), **known) if own
           else settle(p, decide(meta, index, **known), cap_dir))
    if now["action"] and now["action"] != last["action"]:
        now = _no("The result changed after the first attempt")
    key = norm(p.get("pi_number"))
    pressed = any(e.get("action") in TASKS and e.get("result") == "unconfirmed" and norm(e.get("pi_number")) == key
                  and e["ts"] >= (p.get("finished") or "") for e in past)
    return {**now, "by_hand": own, "saved_before": pressed}


def batch(past: list, exec_id: str) -> dict:
    """The newest batch of a run, with the state of every PI in it, in the order of execution."""
    mine = [e for e in past if e.get("exec_id") == exec_id and e.get("action") in TASKS and e.get("job_id")]
    if not mine:
        return {}
    job = max(mine, key=lambda e: e.get("first") or e["ts"])["job_id"]
    newest = {}                         # a retry of an action counts instead of the first attempt
    for e in sorted((e for e in mine if e["job_id"] == job), key=lambda e: e["ts"]):
        newest[e.get("index", 0)] = e
    items = [newest[i] for i in sorted(newest)]
    n = lambda *r: sum(1 for e in items if e.get("result") in r)
    return {"job_id": job, "by": items[0].get("by"), "auto": bool(items[0].get("auto")), "total": len(items), "done": n("done"),
            "passed": sum(1 for e in items if e["result"] == "done" and e["action"] == PASS),
            "sent_back": sum(1 for e in items if e["result"] == "done" and e["action"] == SEND_BACK),
            "not_done": n("refused", "failed", "stopped"), "check": n("unconfirmed"), "waiting": n(*OPEN),
            "items": [{k: e.get(k) for k in ("index", "pi_number", "action", "task", "remark", "result", "message", "ts", "by_hand")}
                      for e in items]}


def plan(exec_id: str, *, cap_dir: str, root: str = None, active_jobs=(), meta: dict = None, past: list = None) -> list:
    """The decision for every PI of a run, in the order of the run. ``by_hand``: a person may choose to
    send it back instead. ``fix``: the remark for the merchant, or ``no_fix`` says why there is none."""
    root = root or execlog.EXEC_ROOT
    meta = meta or execlog.read_meta(exec_id, root)
    latest, past = _latest(root), history(active_jobs) if past is None else past
    states = erp_states(past)
    out = []
    for i, p in enumerate(meta["pis"]):
        text, why = fix(p, cap_dir)
        last = last_action(past, meta["exec_id"], i, p.get("finished"))
        out.append({"index": i, "pi_number": p.get("pi_number"), "status": p.get("status"), "finished": p.get("finished"),
                    "retry": last.get("result") in RETRY and not blocked(meta, i, latest=latest, past=past, again=True),
                    "by_hand": not blocked(meta, i, latest=latest, past=past),
                    "can_review": not review_blocked(meta, i, latest=latest, past=past),
                    "erp": states.get(norm(p.get("pi_number"))),
                    "review": {k: v for k, v in under_review(past, p.get("pi_number")).items() if k in ("by", "remark", "ts")},
                    "fix": text, "no_fix": why,
                    **settle(p, decide(meta, i, latest=latest, past=past), cap_dir)})
    return out
