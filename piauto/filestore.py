"""Every ERP Preview and supplier attachment, stored for good with the PI and the check it belongs to.

One SQLite database, ``storage/documents.db``. The files are kept unchanged, byte for byte; a file that comes again is
stored once and linked twice. The copies in ``logs/erp_capture`` are only for working and are deleted after 7 days
(documents.py). The database holds confidential documents: it is never committed, and the panel shows a file only to
somebody who is signed in."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime

from . import execlog
from .parse.normalize import normalize_pi_number as norm

DB = os.path.join(execlog.ROOT, "storage", "documents.db")
SIDES = ("preview", "attachment")
_lock = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, content BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY, pi_key TEXT NOT NULL, pi_number TEXT NOT NULL, side TEXT NOT NULL, name TEXT NOT NULL,
    exec_id TEXT NOT NULL, pi_index INTEGER NOT NULL, attempt INTEGER NOT NULL, stored TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES files(sha256), UNIQUE (exec_id, pi_index, attempt, side));
CREATE INDEX IF NOT EXISTS documents_pi ON documents (pi_key);
"""


def _open():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    c.executescript(_SCHEMA)
    return c


def store(pi_number: str, side: str, path: str, *, exec_id: str, index: int, attempt: int = 1) -> dict:
    """Store one document of one check. Returns its record. Raises when it is not certainly stored as it is."""
    if side not in SIDES:
        raise ValueError(side)
    with open(path, "rb") as f:
        content = f.read()
    if not content:
        raise ValueError(f"{os.path.basename(path)} is empty")
    digest = hashlib.sha256(content).hexdigest()
    with _lock, closing(_open()) as c, c:
        c.execute("INSERT OR IGNORE INTO files VALUES (?, ?, ?)", (digest, len(content), content))
        c.execute("""INSERT INTO documents (pi_key, pi_number, side, name, exec_id, pi_index, attempt, stored, sha256)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (exec_id, pi_index, attempt, side)
                     DO UPDATE SET name = excluded.name, sha256 = excluded.sha256, stored = excluded.stored""",
                  (norm(pi_number), pi_number, side, os.path.basename(path), exec_id, index, attempt,
                   datetime.now().isoformat(timespec="seconds"), digest))
        back = c.execute("SELECT content FROM files WHERE sha256 = ?", (digest,)).fetchone()
        if back is None or hashlib.sha256(back["content"]).hexdigest() != digest:
            raise OSError("the stored file is not the same")
    return {"name": os.path.basename(path), "size": len(content), "sha256": digest}


def find(pi_number: str = None, *, exec_id: str = None, index: int = None) -> list:
    """The stored documents of a PI, or of one check, newest first. Without their content."""
    where, args = [], []
    for column, value in (("pi_key", norm(pi_number) if pi_number else None), ("exec_id", exec_id), ("pi_index", index)):
        if value is not None:
            where.append(f"d.{column} = ?")
            args.append(value)
    if not where or not os.path.exists(DB):
        return []
    with closing(_open()) as c:
        return [dict(r) for r in c.execute(
            "SELECT d.id, d.pi_number, d.side, d.name, d.exec_id, d.pi_index, d.attempt, d.stored, d.sha256, f.size "
            f"FROM documents d JOIN files f USING (sha256) WHERE {' AND '.join(where)} ORDER BY d.id DESC", args)]


def read(exec_id: str, index: int, side: str, attempt: int = None):
    """(name, content) of a document of one check, by default of its last attempt, or None."""
    if not os.path.exists(DB):
        return None
    with closing(_open()) as c:
        r = c.execute("SELECT d.name, d.sha256, f.content FROM documents d JOIN files f USING (sha256) WHERE d.exec_id = ? AND "
                      "d.pi_index = ? AND d.side = ?" + ("" if attempt is None else " AND d.attempt = ?") +
                      " ORDER BY d.attempt DESC LIMIT 1", (exec_id, index, side) + (() if attempt is None else (attempt,))).fetchone()
    if r is None:
        return None
    if hashlib.sha256(r["content"]).hexdigest() != r["sha256"]:
        raise OSError("this stored file is damaged")
    return r["name"], r["content"]
