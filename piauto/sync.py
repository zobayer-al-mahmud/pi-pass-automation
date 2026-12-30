"""The files of a workspace on the server and their working copy on the worker, while one job is done there.

The server's copy is the one that counts. Before a job the worker gets what has changed (``manifest``). While the job runs
the worker is the only one that writes its records and sends every change within about a second (``collect`` there,
``accept`` here). What somebody does in the panel meanwhile goes back with each answer: pause, stop, the switch, and new
lines of the ERP action log. A piece that is sent twice counts once.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import threading
from contextlib import closing

from .home import HOME

# Only these can be named by the other side. No drive, no "..", nothing else in the folder.
_NAME = r"[^/\\:\x00-\x1f]{1,200}"
DOWN = re.compile(rf"config/(?:checklist|suppliers|settings|actions)\.yaml|logs/(?:pi_list|ppino_map)\.json|logs/actions\.jsonl|"
                  rf"logs/executions/index\.jsonl|logs/executions/{_NAME}/(?:{_NAME}/){{0,6}}{_NAME}|logs/erp_capture/{_NAME}")
UP = re.compile(rf"logs/ppino_map\.json|logs/report\.html|logs/run\.jsonl|logs/executions/{_NAME}/(?:{_NAME}/){{0,6}}{_NAME}|"
                rf"logs/erp_capture/{_NAME}|logs/autorun_shots/{_NAME}\.png|logs/jobs/running\.json|logs/jobs/done/{_NAME}\.json")
LINES = re.compile(rf"logs/journal/[a-z]+-\d{{6}}\.jsonl|logs/actions\.jsonl|logs/executions/index\.jsonl|logs/executions/{_NAME}/events\.jsonl")
ACTIONS = "logs/actions.jsonl"
STATE = os.path.join("logs", "jobs", "sync.json")              # on the server: what was accepted of the job in progress
PIECE = 6_000_000                                              # of files in one message
_lock = threading.RLock()


def place(home: str, name: str, allowed) -> str:
    """The path of a file the other side named, or ValueError."""
    if not isinstance(name, str) or not allowed.fullmatch(name) or any(p in ("", ".", "..") or p.endswith((".", " ")) for p in name.split("/")):
        raise ValueError(f"not a file of a workspace: {name!r}")
    return os.path.join(home, *name.split("/"))


def files(home: str, allowed) -> dict:
    """{name: path} of the files there are."""
    out = {}
    for top in ("config", "logs"):
        for folder, _, names in os.walk(os.path.join(home, top)):
            for n in names:
                path = os.path.join(folder, n)
                name = os.path.relpath(path, home).replace("\\", "/")
                if allowed.fullmatch(name) and not name.endswith(".tmp"):
                    out[name] = path
    return out


_sums: dict = {}


def digest(path: str) -> str:
    s = os.stat(path)
    key = (path, s.st_size, s.st_mtime_ns)
    if key not in _sums:
        if len(_sums) > 50_000:
            _sums.clear()
        with open(path, "rb") as f:
            _sums[key] = hashlib.sha256(f.read()).hexdigest()
    return _sums[key]


def manifest(home: str = HOME) -> dict:
    """{name: [sha256, time]} of everything a job may need."""
    return {name: [digest(path), os.path.getmtime(path)] for name, path in files(home, DOWN).items()}


def write(path: str, data: bytes, mtime: float = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    if mtime:
        os.utime(tmp, (mtime, mtime))                          # documents are told apart by when they were saved
    _replace(tmp, path)


def _replace(tmp, path):
    import time
    for _ in range(80):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.025)
    os.replace(tmp, path)


# --- on the server ---------------------------------------------------------------------------------
def _state(home) -> dict:
    try:
        with open(os.path.join(home, STATE), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _keep(home, state) -> None:
    write(os.path.join(home, STATE), json.dumps(state).encode())


def begin(job_id: str, home: str = HOME) -> None:
    """From now on lines are counted for this job. ``known``: how much of the action log the worker gets with the files."""
    with _lock:
        path = os.path.join(home, *ACTIONS.split("/"))
        _keep(home, {"job_id": job_id, "counts": {}, "known": os.path.getsize(path) if os.path.exists(path) else 0, "down": []})


def accept(msg: dict, home: str = HOME) -> dict:
    """Keep what the worker sent. Returns {"counts": lines accepted per file, "lines": new lines of the action log for it}."""
    with _lock:
        state = _state(home)
        if state.get("job_id") != msg.get("job_id"):
            raise LookupError("another job is in progress")
        actions = os.path.join(home, *ACTIONS.split("/"))
        if os.path.exists(actions) and os.path.getsize(actions) > state["known"]:       # written by the panel meanwhile
            with open(actions, "rb") as f:
                f.seek(state["known"])
                new = f.read()
            state["down"] += [l.decode("utf-8") for l in new[:new.rfind(b"\n") + 1].splitlines()]
            state["known"] += new.rfind(b"\n") + 1
        for f in msg.get("files") or []:
            write(place(home, f["name"], UP), base64.b64decode(f["data"]), float(f["time"]))
        for part in msg.get("lines") or []:
            path, had = place(home, part["name"], LINES), state["counts"].get(part["name"], 0)
            if part["from"] > had:
                continue                                       # something before it is missing: it is asked for again
            new = part["lines"][had - part["from"]:]
            if new:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "ab") as out:
                    out.write("".join(l + "\n" for l in new).encode("utf-8"))
                    out.flush()
                    os.fsync(out.fileno())
                state["counts"][part["name"]] = had + len(new)
                if part["name"] == ACTIONS:
                    state["known"] = os.path.getsize(path)
        for d in msg.get("documents") or []:
            _store(home, d)
        _keep(home, state)
        return {"counts": state["counts"], "lines": state["down"][int(msg.get("have") or 0):]}


def _store(home, d) -> None:
    from . import filestore
    content = base64.b64decode(d["content"])
    if hashlib.sha256(content).hexdigest() != d["sha256"]:
        raise ValueError("a document arrived damaged")
    with filestore._lock, closing(filestore._open()) as c, c:
        c.execute("INSERT OR IGNORE INTO files VALUES (?, ?, ?)", (d["sha256"], len(content), content))
        c.execute("""INSERT INTO documents (pi_key, pi_number, side, name, exec_id, pi_index, attempt, stored, sha256)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (exec_id, pi_index, attempt, side)
                     DO UPDATE SET name = excluded.name, sha256 = excluded.sha256, stored = excluded.stored""",
                  tuple(d[k] for k in ("pi_key", "pi_number", "side", "name", "exec_id", "pi_index", "attempt", "stored", "sha256")))


# --- on the worker ----------------------------------------------------------------------------------
class Sender:
    """What the job in ``home`` has changed since the last message that arrived."""

    def __init__(self, home: str, job_id: str, saved: dict = None):
        self.home, self.job_id = home, job_id
        saved = saved or {}
        self.stamps = {k: tuple(v) for k, v in (saved.get("stamps") or {}).items()} or None
        self.at = saved.get("at") or {}                        # name -> bytes of the local file that were looked at
        self.count = saved.get("count") or {}                  # name -> own lines the server has
        self.got = saved.get("got") or []                      # lines of the action log that came from the server
        self.docs = saved.get("docs", 0)
        if self.stamps is None:                                # a new job: what is there now came from the server
            self.stamps = {n: self._stamp(p) for n, p in files(home, UP).items()}
            self.at = {n: os.path.getsize(p) for n, p in files(home, LINES).items()}
            self.docs = self._last_doc()

    @staticmethod
    def _stamp(path):
        s = os.stat(path)
        return s.st_size, s.st_mtime_ns

    def saved(self) -> dict:
        return {"stamps": self.stamps, "at": self.at, "count": self.count, "got": self.got, "docs": self.docs}

    def _db(self):
        path = os.path.join(self.home, "storage", "documents.db")
        if not os.path.exists(path):
            return None
        c = sqlite3.connect(path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def _last_doc(self) -> int:
        c = self._db()
        if c is None:
            return 0
        with closing(c):
            return c.execute("SELECT COALESCE(MAX(id), 0) FROM documents").fetchone()[0]

    def collect(self) -> tuple:
        """(message, what to remember once it has arrived)."""
        msg = {"job_id": self.job_id, "files": [], "lines": [], "documents": [], "have": len(self.got)}
        stamps, at, size = {}, {}, 0
        for name, path in sorted(files(self.home, UP).items(), key=lambda x: x[0].endswith(("meta.json", "running.json"))):
            if LINES.fullmatch(name):
                continue
            try:                                               # events first, then the record that says "done"
                stamp = self._stamp(path)
                if self.stamps.get(name) == stamp or size > PIECE:
                    continue
                with open(path, "rb") as f:
                    data = f.read()
            except OSError:
                continue                                       # being replaced: next time
            size += len(data)
            stamps[name] = stamp
            msg["files"].append({"name": name, "time": stamp[1] / 1e9, "data": base64.b64encode(data).decode()})
        for name, path in files(self.home, LINES).items():
            with open(path, "rb") as f:
                f.seek(self.at.get(name, 0))
                new = f.read(PIECE)
            new = new[:new.rfind(b"\n") + 1]
            if not new:
                continue
            lines, at[name] = [l.decode("utf-8") for l in new.splitlines()], self.at.get(name, 0) + len(new)
            if name == ACTIONS:
                theirs = set(self.got)
                lines = [l for l in lines if l not in theirs]
            if lines:
                msg["lines"].append({"name": name, "from": self.count.get(name, 0), "lines": lines})
        doc, c = self.docs, self._db()
        if c is not None:
            with closing(c):
                for r in c.execute("SELECT d.*, f.content FROM documents d JOIN files f USING (sha256) WHERE d.id > ? ORDER BY d.id LIMIT 4", (self.docs,)):
                    row, doc = dict(r), r["id"]
                    row["content"] = base64.b64encode(row["content"]).decode()
                    row.pop("id")
                    msg["documents"].append(row)
        return msg, (stamps, at, {p["name"]: p["from"] + len(p["lines"]) for p in msg["lines"]}, doc)

    def arrived(self, kept: tuple, answer: dict) -> bool:
        """True when there was something in the message, so that more may be waiting."""
        stamps, at, counts, doc = kept
        for name, n in counts.items():
            if (answer.get("counts") or {}).get(name, 0) < n:
                raise LookupError(f"the server has fewer lines of {name} than were sent")
        some = bool(stamps or counts or doc != self.docs)
        self.stamps.update(stamps)
        self.at.update(at)
        self.count.update(counts)
        self.docs = doc
        new = [l for l in answer.get("lines") or []]
        if new:
            self.got += new                                    # first remembered, then written: never sent back
            path = os.path.join(self.home, *ACTIONS.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "ab") as f:
                f.write("".join(l + "\n" for l in new).encode("utf-8"))
        return some
