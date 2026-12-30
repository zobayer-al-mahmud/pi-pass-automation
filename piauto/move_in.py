"""Moves the workspace of one account from this PC to the server, once.

    python -m piauto.move_in --account NAME --home FOLDER        # on the worker, by its setup

Everything is copied and compared by its checksum before the server uses it; the folder here is left as it is. An account that
already has a workspace on the server is never overwritten. The automatic switch is OFF after the move.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing

from . import sync

PIECE = 8_000_000
_N = r"[^/\\:\x00-\x1f]{1,200}"
MOVED = re.compile(rf"config/(?:checklist|suppliers|settings|actions)\.yaml|storage/documents\.db|logs/(?:pi_list|ppino_map)\.json|"
                   rf"logs/report\.html|logs/(?:run|actions|documents_deleted)\.jsonl|logs/jobs/done/{_N}\.json|"
                   rf"logs/(?:executions|erp_capture|autorun_shots)/(?:{_N}/){{0,7}}{_N}")


def contents(home: str) -> dict:
    out = sync.files(home, MOVED)
    db = os.path.join(home, "storage", "documents.db")
    if os.path.exists(db):
        out["storage/documents.db"] = db
    return out


def busy(home: str) -> bool:
    jobs = os.path.join(home, "logs", "jobs")
    return os.path.exists(os.path.join(jobs, "running.json")) or bool(os.path.isdir(os.path.join(jobs, "queue")) and os.listdir(os.path.join(jobs, "queue")))


def digest(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for piece in iter(lambda: f.read(1 << 20), b""):
            h.update(piece)
    return h.hexdigest()


def send(home: str, account: str, ask) -> int:
    """``ask(data)`` posts one message to the server. Returns how many files were moved."""
    if busy(home):
        raise SystemExit("A run is going on or waiting in this workspace. Stop it first.")
    todo = contents(home)
    if not os.path.exists(os.path.join(home, "config", "settings.yaml")):
        raise SystemExit(f"{home} is not a workspace.")
    with tempfile.TemporaryDirectory() as tmp:
        if "storage/documents.db" in todo:                     # a copy that is complete in itself
            copy = os.path.join(tmp, "documents.db")
            with closing(sqlite3.connect(todo["storage/documents.db"])) as a, closing(sqlite3.connect(copy)) as b:
                a.backup(b)
            todo["storage/documents.db"] = copy
        ask({"account": account, "step": "start"})
        sums = {}
        for name, path in sorted(todo.items()):
            with open(path, "rb") as f:
                at = 0
                while True:
                    data = f.read(PIECE)
                    ask({"account": account, "step": "file", "name": name, "at": at, "time": os.path.getmtime(path), "data": base64.b64encode(data).decode()})
                    at += len(data)
                    if len(data) < PIECE:
                        break
            sums[name] = digest(path)
        ask({"account": account, "step": "finish", "sums": sums})
    return len(sums)


# --- on the server -----------------------------------------------------------------------------------
def receive(home: str, msg: dict) -> dict:
    """One message of ``send``. ``home`` appears only when every file has arrived as it was."""
    import shutil
    new = home + ".moving"
    if os.path.isdir(home):
        raise LookupError("this account has a workspace on the server already")
    step = msg.get("step")
    if step == "start":
        shutil.rmtree(new, ignore_errors=True)                 # of a move that was cut off
        os.makedirs(new)
    elif step == "file":
        path, data = sync.place(new, msg.get("name"), MOVED), base64.b64decode(msg["data"])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if (os.path.getsize(path) if os.path.exists(path) else 0) != msg["at"]:
            raise LookupError(f"{msg['name']}: a piece is missing")
        with open(path, "ab") as f:
            f.write(data)
        os.utime(path, (msg["time"], msg["time"]))
    elif step == "finish":
        got = {n: digest(p) for n, p in contents(new).items()}
        if got != msg.get("sums"):
            raise LookupError("not everything arrived as it was")
        _switch_off(new)
        os.replace(new, home)
    else:
        raise ValueError("step")
    return {"ok": True}


def _switch_off(home: str) -> None:
    import yaml
    from datetime import datetime
    path = os.path.join(home, "config", "actions.yaml")
    try:
        with open(path, encoding="utf-8") as f:
            on = (yaml.safe_load(f) or {}).get("enabled") is True
    except (OSError, ValueError, yaml.YAMLError):
        on = False
    if on:
        sync.write(path, b"# Automatic Pass / Send Back in the ERP. Switched in the panel (PI Register & Live).\nenabled: false\n")
        now = datetime.now()
        line = {"id": now.strftime("switch-%Y%m%d-%H%M%S-%f"), "action": "switch", "result": "off", "by": "move to the server",
                "message": "Automatic Pass / Send Back switched OFF for the move to the server", "ts": now.isoformat(timespec="milliseconds")}
        with open(os.path.join(home, "logs", "actions.jsonl"), "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(line) + "\n")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="piauto.move_in")
    ap.add_argument("--account", required=True)
    ap.add_argument("--home", required=True)
    a = ap.parse_args(argv)
    from . import agent
    worker = agent.Agent(agent.config())
    try:
        n = send(os.path.abspath(a.home), a.account, lambda m: worker.ask("/worker/move", m, timeout=300))
    except agent.Refused as e:
        print(f"The workspace of {a.account} was NOT moved: {e}")
        return 1
    print(f"The workspace of {a.account} is on the server: {n} files, all compared. The switch is OFF.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
