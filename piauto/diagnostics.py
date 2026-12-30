"""All records in one place, searchable: the runs, the ERP actions, errors, sign-ins, what users did, the automation PC.

``Book`` is an index (SQLite) that is made from the records and can be deleted at any time; the records themselves are never
changed. Every problem is in it once: a PI that could not be opened leaves five lines in the log of its run, here it is one entry
with its cause, and a second attempt is a second entry. ``faults.explain`` says where it happened, why, and what to do.

    python -m piauto.diagnostics --since 1d --problems                 # what went wrong since yesterday
    python -m piauto.diagnostics --pi MT2304442                        # everything about one PI
    python -m piauto.diagnostics --code SAVE_NOT_CONFIRMED --json
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta

from . import faults, journal
from .home import HOME, PROGRAM

KINDS = ("automation", "erp", "application", "authentication", "activity", "worker")
CODES = faults.CODES
VERSION = "2"                                  # another one: the index is made anew
FIELDS = ("id", "ts", "account", "user", "kind", "level", "code", "message", "pi", "run", "stage", "action", "attempt", "result",
          "pc", "erp_user", "place", "why", "fix", "at", "trace", "detail", "source")
_lock = threading.RLock()
_AGAIN = re.compile(r"^(?:Retry \d+ started|Automatic retry:)")
_TRIED = re.compile(r"\.? It is tried once more after the other PIs$")


def _json_lines(path, start=0):
    """(entry, end of its line) of every complete line from ``start`` on."""
    with open(path, "rb") as f:
        f.seek(start)
        at = start
        for raw in f:
            if not raw.endswith(b"\n"):
                return                                         # still being written
            at += len(raw)
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if isinstance(e, dict):
                yield e, at


def _entry(**e) -> dict:
    out = {k: e.get(k) for k in FIELDS}
    out["level"] = out["level"] or "INFO"
    if out["level"] in ("WARNING", "ERROR") and not out["code"]:
        x = faults.explain(out["message"], e.get("error_type") or "")
        out.update(code=x["code"], place=x["where"], why=x["why"], fix=x["fix"])
    for k in ("detail",):
        if out[k] not in (None, ""):
            out[k] = json.dumps(journal.scrub(out[k]), ensure_ascii=False)
    out["message"], out["trace"] = journal.scrub(out["message"] or ""), journal.scrub(out["trace"]) if out["trace"] else None
    return out


def _id(*parts) -> str:
    """Always the same for the same record, however the account is written: its folder is in small letters."""
    return hashlib.sha1("|".join(map(str, parts)).casefold().encode()).hexdigest()[:12]


# --- from the records to entries ----------------------------------------------------------------------------
def of_run(account, folder, by="") -> list:
    """What matters of one run: its start and end, the result of every PI with its cause, every pause. One entry each."""
    try:
        with open(os.path.join(folder, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
        events = [e for e, _ in _json_lines(os.path.join(folder, "events.jsonl"))]
    except (OSError, ValueError):
        return []
    run, user, erp = meta.get("exec_id"), by or "", meta.get("erp_user") or ""
    common = {"account": account, "user": user, "run": run, "erp_user": erp, "source": "run"}
    out, tries, causes, pc = [], {}, {}, ""

    def add(e, level, message, **more):
        out.append(_entry(id=_id(account, run, e.get("seq"), e.get("ts")), ts=e.get("ts"), level=level, message=message, pc=pc, **common, **more))
    for e in events:
        stage, level, text, pi = e.get("stage"), e.get("level"), str(e.get("message") or ""), e.get("pi") or None
        detail = e.get("detail") if isinstance(e.get("detail"), dict) else {}
        if stage == "desktop" and text.startswith("Working on "):
            pc = text[len("Working on "):].split(",")[0]
            continue
        if stage == "retry" and _AGAIN.match(text):
            tries[pi], causes[pi] = tries.get(pi, 1) + 1, []
        elif stage in ("compare", "extract", "capture") and level in ("WARNING", "ERROR"):
            causes.setdefault(pi, []).append(text)
        elif stage == "result" and "—" in text and "incomplete" in text:
            cause = text.split("—", 1)[1].strip()
            add(e, "ERROR", f"The check did not finish: {cause}", kind="automation", pi=pi, stage="result", result="failed", attempt=tries.get(pi, 1),
                detail={"seen": causes.pop(pi, [])} if causes.get(pi) else None)
            causes.pop(pi, None)
        elif stage == "result" and text.startswith("PI verification completed"):
            word = text.split(":")[-1].strip()
            seen = [c for c in causes.pop(pi, [])]
            if word == "MATCH":
                add(e, "INFO", "Checked: MATCH", kind="automation", pi=pi, stage="result", result="matched", attempt=tries.get(pi, 1),
                    detail={"seen": seen} if seen else None)
            else:
                review = "REVIEW" in word
                add(e, "WARNING", ("Manual review: " if review else "MISMATCH: ") + ("; ".join(seen[:4]) or word), kind="automation", pi=pi, stage="result",
                    result="review" if review else "mismatched", attempt=tries.get(pi, 1), code="VALUE_NOT_READ" if review else "DIFFERENCE",
                    **{k: v for k, v in _texts("VALUE_NOT_READ" if review else "DIFFERENCE").items()})
        elif stage == "control":
            login = (detail.get("event") or "") in ("session_lost", "session_verified", "resume_refused")
            if level in ("WARNING", "ERROR"):
                add(e, level, text, kind="erp" if login else "automation", stage="pause", result=detail.get("event") or "paused", pi=pi)
            elif detail.get("event") in ("session_verified", "resumed"):
                add(e, "INFO", text, kind="erp" if login else "automation", stage="pause", result=detail["event"], pi=pi)
        elif stage == "login" and detail.get("event") == "session_verified":
            add(e, "INFO", text, kind="erp", stage="login", result="session_verified")
        elif stage == "fetch" and text.endswith("selected for processing"):
            add(e, "INFO", f"Run started: {text}", kind="automation", stage="run", result="started")
        elif stage == "system" and text.startswith(("Execution complete", "Run stopped")):
            add(e, "INFO", text, kind="automation", stage="run", result=meta.get("state"))
        elif stage == "erp" and level in ("WARNING", "ERROR") and not detail.get("result"):
            add(e, level, text, kind="erp", stage="action", pi=pi)
        elif stage in ("storage", "system", "register", "login") and level in ("WARNING", "ERROR"):
            if not detail.get("ref"):                          # with a reference it is in the journal, with its trace
                add(e, level, text, kind="erp" if stage in ("register", "login") else "automation", stage=stage, pi=pi)
    last = events[-1] if events else {"seq": 0, "ts": meta.get("started")}
    for pi, seen in causes.items():                            # the run ended before this PI had a result
        fresh = [c for c in seen if c]
        if fresh and pi and not any(x["pi"] == pi and x["stage"] == "result" for x in out):
            add({**last, "seq": f"left-{pi}"}, "WARNING", f"Not finished: {fresh[-1]}", kind="automation", pi=pi, stage="result", result="stopped")
    return out


def _texts(code) -> dict:
    for c, _, where, why, fix in faults._FAULTS:
        if c == code:
            return {"place": where, "why": why, "fix": fix}
    return {}


def of_actions(account, path) -> list:
    """Every Pass, Send Back and Manual Review once, with how it ended; every use of the switch."""
    first, last = {}, {}
    for e, _ in _json_lines(path):
        if e.get("id"):
            first.setdefault(e["id"], e)
            old = last.get(e["id"], {})
            last[e["id"]] = {**e, **old} if old and e.get("result") == "confirmed" else {**old, **e}
    out = []
    for i, e in last.items():
        what, result = e.get("action"), e.get("result") or ""
        base = dict(id=_id(account, i), ts=e.get("ts"), account=account, user=e.get("by"), pi=e.get("pi_number"), run=e.get("exec_id"), action=what,
                    result=result, source="actions")
        if what == "switch":
            out.append(_entry(**base, kind="activity", level="INFO", message=e.get("message")))
            continue
        level = {"failed": "ERROR", "unconfirmed": "ERROR", "refused": "WARNING", "stopped": "WARNING"}.get(result, "INFO")
        name = {"pass": "Pass", "send_back": "Send Back"}.get(what, e.get("task") or what or "")
        out.append(_entry(**base, kind="erp", stage="action", level=level, message=f"{name}: {_TRIED.sub('', e.get('message') or result)}",
                          attempt=2 if e.get("retry") or e.get("again") else 1, erp_user=None,
                          detail={k: e.get(k) for k in ("remark", "auto", "by_hand", "status") if e.get(k)} | {"begun": first[i].get("ts")}))
    return out


def of_accounts(path) -> list:
    return [_entry(id=_id("account", n, e.get("ts")), ts=e.get("ts"), account=e.get("username") or e.get("by") or "", user=e.get("by"),
                   kind="worker" if "worker" in str(e.get("action")) else "authentication", level="INFO",
                   message=f"Account {e.get('username')}: {e.get('action')}" if e.get("username") else e.get("action"), result="done", source="accounts")
            for n, (e, _) in enumerate(_json_lines(path))]


def of_journal(e, account) -> dict:
    known = {"id", "ts", "kind", "level", "message", "user", "pi", "run", "stage", "action", "result", "attempt", "pc", "erp_user", "account", "at", "trace",
             "error_type", "detail"}
    rest = {k: v for k, v in e.items() if k not in known}
    detail = e.get("detail") if isinstance(e.get("detail"), dict) else {"detail": e["detail"]} if e.get("detail") else {}
    return _entry(**{k: e.get(k) for k in known if k not in ("detail", "account")}, account=e.get("account") or account or e.get("user") or "",
                  detail={**detail, **rest} or None, source="journal")


# --- the index -----------------------------------------------------------------------------------------------
class Book:
    def __init__(self, path: str):
        self.path = path

    def _open(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        have = c.execute("SELECT name FROM sqlite_master WHERE name = 'about'").fetchone()
        if not have or c.execute("SELECT value FROM about WHERE name = 'version'").fetchone()[0] != VERSION:
            c.executescript("DROP TABLE IF EXISTS entries; DROP TABLE IF EXISTS files; DROP TABLE IF EXISTS about;"
                            f"CREATE TABLE entries ({', '.join(FIELDS)}, PRIMARY KEY (id));"
                            "CREATE INDEX by_time ON entries (ts); CREATE INDEX by_pi ON entries (pi); CREATE INDEX by_run ON entries (run, source);"
                            "CREATE TABLE files (path PRIMARY KEY, size, time, at); CREATE TABLE about (name PRIMARY KEY, value);")
            c.execute("INSERT INTO about VALUES ('version', ?)", (VERSION,))
            c.commit()
        return c

    def refresh(self, homes: dict, central: str = None) -> int:
        """Take in what is new. ``homes``: {account: folder}. ``central``: the folder of the panel itself. Returns how many files changed."""
        n = 0
        with _lock, closing(self._open()) as c, c:
            for account, home in homes.items():
                logs = os.path.join(home, "logs")
                by = {}
                for path in glob.glob(os.path.join(logs, "jobs", "done", "*.json")):
                    try:
                        with open(path, encoding="utf-8") as f:
                            job = json.load(f)
                        if job.get("exec_id") and not job.get("retry_of") and not job.get("actions"):
                            by[job["exec_id"]] = job.get("by") or ""
                    except (OSError, ValueError):
                        continue
                for folder in glob.glob(os.path.join(logs, "executions", "*", "")):
                    n += self._whole(c, os.path.join(folder, "events.jsonl"), lambda p, a=account, d=folder: of_run(a, d, by.get(os.path.basename(os.path.normpath(d)), "") or a))
                n += self._whole(c, os.path.join(logs, "actions.jsonl"), lambda p, a=account: of_actions(a, p))
                if os.path.normcase(os.path.abspath(home)) != os.path.normcase(os.path.abspath(central or "")):
                    n += self._journals(c, home, account)
            if central:
                n += self._whole(c, os.path.join(central, "logs", "accounts.jsonl"), of_accounts)
                n += self._journals(c, central, "")
        return n

    def _changed(self, c, path):
        """(its row, size, time) when the file is not the one that was read, else None."""
        try:
            s = os.stat(path)
        except OSError:
            return None
        old = c.execute("SELECT * FROM files WHERE path = ?", (path,)).fetchone()
        return None if old and (old["size"], old["time"]) == (s.st_size, s.st_mtime_ns) else (old, s.st_size, s.st_mtime_ns)

    def _put(self, c, rows):
        c.executemany(f"INSERT OR REPLACE INTO entries VALUES ({', '.join('?' * len(FIELDS))})", [[r[k] for k in FIELDS] for r in rows])

    def _whole(self, c, path, read) -> int:
        new = self._changed(c, path)
        if not new:
            return 0
        self._put(c, read(path))
        c.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, 0)", (path, new[1], new[2]))
        return 1

    def _journals(self, c, home, account) -> int:
        n = 0
        for path in glob.glob(os.path.join(home, journal.FOLDER, "*.jsonl")):
            new = self._changed(c, path)
            if not new:
                continue
            at = new[0]["at"] if new[0] and new[0]["at"] <= new[1] else 0
            rows = []
            for e, at in _json_lines(path, at):
                if e.get("id") and e.get("kind") in KINDS:
                    rows.append(of_journal(e, account))
            self._put(c, rows)
            c.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)", (path, new[1], new[2], at))
            n += 1
        return n

    def search(self, q="", pi="", user="", account="", kind="", level="", code="", since="", until="", run="", limit=100, offset=0, traces=True) -> dict:
        """{"entries", "total", "summary"}: newest first. ``account`` limits everything to one account, with the state of the
        automation PC, which concerns everybody."""
        where, args = [], []

        def need(sql, *a):
            where.append(sql)
            args.extend(a)
        like = lambda s: "%" + str(s).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        if account:
            need("(account = ? COLLATE NOCASE OR (kind = 'worker' AND account = '' AND erp_user IS NULL AND source = 'journal'))", account)
        for word in str(q).split():
            fields = ["message", "pi", "user", "code", "place", "why", "run", "id", "pc", "erp_user", "result"] + (["trace", "at", "detail"] if traces else [])
            need("(" + " OR ".join(f"{f} LIKE ? ESCAPE '\\'" for f in fields) + ")", *[like(word)] * len(fields))
        if pi:
            need("REPLACE(REPLACE(pi, ' ', ''), '/', '-') LIKE ? ESCAPE '\\'", like(pi.replace(" ", "").replace("/", "-")))
        if user:
            need("(user = ? COLLATE NOCASE OR erp_user = ? COLLATE NOCASE)", user, user)
        for name, value in (("kind", kind), ("code", code), ("run", run)):
            if value:
                need(f"{name} = ?", value)
        if level:
            need("level IN ('WARNING', 'ERROR')" if level.upper() in ("PROBLEMS", "WARNING") else "level = ?", *([] if level.upper() in ("PROBLEMS", "WARNING") else [level.upper()]))
        if since:
            need("ts >= ?", since)
        if until:
            need("ts <= ?", until + "T99" if len(until) == 10 else until)
        cond = " WHERE " + " AND ".join(where) if where else ""
        with _lock, closing(self._open()) as c:
            rows = [dict(r) for r in c.execute(f"SELECT * FROM entries{cond} ORDER BY ts DESC, id LIMIT ? OFFSET ?", (*args, limit, offset))]
            total = c.execute(f"SELECT COUNT(*) FROM entries{cond}", args).fetchone()[0]
            summary = [dict(r) for r in c.execute(f"SELECT code, COUNT(*) AS n, COUNT(DISTINCT pi) AS pis, MAX(ts) AS last FROM entries"
                                                  f"{cond + ' AND' if cond else ' WHERE'} code IS NOT NULL AND level IN ('WARNING', 'ERROR') GROUP BY code ORDER BY n DESC", args)]
        for r in rows:
            r.pop("source")
            if r["detail"]:
                try:
                    r["detail"] = json.loads(r["detail"])
                except ValueError:
                    pass
            if not traces:
                r.pop("trace"), r.pop("at")
        return {"entries": rows, "total": total, "summary": summary}


# --- on the command line, for whoever looks for a fault -----------------------------------------------------------
def _since(text: str) -> str:
    m = re.fullmatch(r"(\d+)([mhd])", text or "")
    if not m:
        return text or ""
    return (datetime.now() - timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[m.group(2)]: int(m.group(1))})).isoformat(timespec="seconds")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="piauto.diagnostics", description="Search all records: runs, ERP actions, errors, sign-ins, activity, automation PC.")
    ap.add_argument("words", nargs="*", help="words that have to be in it")
    for name in ("pi", "user", "account", "kind", "code", "level", "run", "until"):
        ap.add_argument("--" + name, default="")
    ap.add_argument("--since", default="", help="2026-12-30, or 30m, 6h, 2d")
    ap.add_argument("--problems", action="store_true", help="warnings and errors only")
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--trace", action="store_true", help="with the full error trace")
    ap.add_argument("--json", action="store_true", help="one JSON object per line")
    a = ap.parse_args(argv)
    try:                                                       # only the names are looked at
        import yaml
        with open(os.path.join(HOME, "config", "admin.yaml"), encoding="utf-8") as f:
            names = {str(x["username"]).lower(): str(x["username"]) for x in (yaml.safe_load(f) or {}).get("accounts") or []}
    except (OSError, ValueError, KeyError, TypeError):
        names = {}
    homes = {names.get(os.path.basename(os.path.normpath(d)), os.path.basename(os.path.normpath(d))): d for d in glob.glob(os.path.join(PROGRAM, "workspaces", "*", "")) if not d.rstrip("/\\").endswith((".new", ".moving"))}
    book = Book(os.path.join(HOME, "logs", "diagnostics.db"))
    book.refresh(homes or {"": HOME}, HOME)
    got = book.search(q=" ".join(a.words), pi=a.pi, user=a.user, account=a.account, kind=a.kind, code=a.code, run=a.run, until=a.until,
                      level="problems" if a.problems else a.level, since=_since(a.since), limit=a.limit)
    if a.json:
        for e in got["entries"]:
            print(json.dumps({k: v for k, v in e.items() if v not in (None, "")}, ensure_ascii=False))
        return 0
    for s in got["summary"]:
        print(f"{s['n']:>5} x {s['code']}  ({s['pis']} PI, last {str(s['last'])[:16]})")
    print(f"--- {len(got['entries'])} of {got['total']}, newest first")
    for e in got["entries"]:
        print(f"{str(e['ts'])[:19]} {e['level']:<7} {e['kind']:<14} {e['account'] or '-'} {e['pi'] or ''} {e['message']}")
        extra = [f"{n}: {e[k]}" for n, k in (("code", "code"), ("where", "place"), ("why", "why"), ("do", "fix"), ("at", "at"), ("run", "run"), ("try", "attempt"), ("ref", "id")) if e.get(k)]
        if e["level"] != "INFO":
            print("        " + "\n        ".join(extra))
        if a.trace and e.get("trace"):
            print(e["trace"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
