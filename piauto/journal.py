"""What happened beside the runs: errors of the program, sign-ins, what users did, and the state of the automation PC.

One line of JSON per entry in ``logs/journal/<kind>-<year><month>.jsonl``, only ever appended to, kept for good. The steps of a run
are in its own record (execlog.py) and the ERP actions in ``logs/actions.jsonl``; nothing is written twice. diagnostics.py puts
all of them together for searching. No password, token, code or cookie is ever written: ``scrub`` takes them out, whoever passes them.
"""
from __future__ import annotations

import json
import os
import re
import threading
import traceback
import uuid
from datetime import datetime

from .home import HOME

KINDS = ("application", "authentication", "activity", "worker")
FOLDER = os.path.join("logs", "journal")
MOST = 6000                                   # characters of one text
_lock = threading.Lock()
_SECRET = re.compile(r"pass(?:word|wd)?$|^pw$|_pw\b|secret|token|cookie|authorization|signature|credential|^code$|pair", re.I)
_IN_TEXT = (
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 ***"),
    (re.compile(r"(?i)((?:password|passwd|pwd|pw|secret|token|api[_-]?key|authorization|cookie|signature)[\"']?\s*[:=]\s*[\"']?)[^\s\"',;}&]+"), r"\1***"),
    (re.compile(r"(?i)(piauto_session=)[^\s;\"']+"), r"\1***"),
    (re.compile(r"(\w+://[^\s:/@]+:)[^\s@/]+@"), r"\1***@"),
    (re.compile(r"(?s)-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"), "*** private key ***"),
)


def clean(x):
    """The same with whatever looks like a secret inside its texts taken out; nothing else is changed. For the log of a run."""
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if isinstance(x, str):
        for look, put in _IN_TEXT:
            x = look.sub(put, x)
    return x


def scrub(x, key: str = ""):
    """The same without secrets: by the name they are under, and by what they look like inside a text."""
    if _SECRET.search(key) and x not in (None, "", True, False):
        return "***"
    if isinstance(x, dict):
        return {str(k): scrub(v, str(k)) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [scrub(v) for v in x[:200]]
    if isinstance(x, str):
        x = clean(x)
        return x if len(x) <= MOST else x[:MOST] + " …"
    return x if isinstance(x, (int, float, bool, type(None))) else scrub(str(x))


def write(kind: str, level: str, message: str, *, home: str = HOME, **more) -> dict:
    """Append one entry. ``more``: user, pi, run, stage, action, result, attempt, pc, detail ... Never raises: a full disk must
    not stop a run."""
    entry = {"id": uuid.uuid4().hex[:12], "ts": datetime.now().isoformat(timespec="milliseconds"), "kind": kind, "level": level,
             "message": scrub(str(message)), **{k: scrub(v, k) for k, v in more.items() if v not in (None, "", {}, [])}}
    try:
        folder = os.path.join(home, FOLDER)
        os.makedirs(folder, exist_ok=True)
        with _lock, open(os.path.join(folder, f"{kind}-{datetime.now():%Y%m}.jsonl"), "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except (OSError, ValueError):
        pass
    return entry


def exception(e: BaseException, doing: str, **more) -> str:
    """Record an unexpected error with its full trace. Returns the reference a user can pass on. ``doing``: in plain words."""
    frames = traceback.extract_tb(e.__traceback__)
    ours = [f for f in frames if "piauto" in f.filename.replace("\\", "/")] or frames
    at = f"{os.path.basename(ours[-1].filename)}:{ours[-1].lineno} in {ours[-1].name}" if ours else ""
    entry = write("application", "ERROR", f"{doing}: {type(e).__name__}: {e}", error_type=type(e).__name__, at=at,
                  trace="".join(traceback.format_exception(type(e), e, e.__traceback__))[-MOST:], **more)
    return entry["id"]
