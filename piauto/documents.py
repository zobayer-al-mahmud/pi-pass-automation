"""Deletes the downloaded ERP Previews and supplier attachments once they are 7 days old.

Only the downloads in ``logs/erp_capture`` are deleted. The results, the reports, the values that were
read and the evidence kept with each run stay. The panel does this when it starts and once an hour.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime

from . import execlog
from . import worker as wk

KEEP_DAYS = 7
FOLDER = wk.CAP_DIR
LOG = os.path.join(execlog.ROOT, "logs", "documents_deleted.jsonl")

_OWN_FILES = (".json", ".jsonl", ".log", ".tmp")       # the program's own records in the same folder
_REGISTER = "pi_register_"                             # the PI Register lists (Excel), not a PI's document


def old_documents(folder: str = None, now: float = None) -> list:
    """[(path, when it was saved)] of every download that is at least ``KEEP_DAYS`` old. Only reads."""
    before = (time.time() if now is None else now) - KEEP_DAYS * 86400
    out = []
    try:
        with os.scandir(folder or FOLDER) as files:
            for f in files:
                name = f.name.lower()
                if not f.is_file(follow_symlinks=False) or name.endswith(_OWN_FILES) or name.startswith(_REGISTER):
                    continue
                saved = f.stat(follow_symlinks=False).st_mtime
                if saved <= before:
                    out.append((f.path, saved))
    except FileNotFoundError:
        pass                                           # nothing was ever downloaded
    return sorted(out)


def delete_old(folder: str = None, now: float = None) -> int:
    """Delete them and write down which. Nothing is deleted while a run is working. A file that is open
    in another program is left for the next time."""
    if wk.worker_status().get("state") == "busy":
        return 0
    n = 0
    for path, saved in old_documents(folder, now):
        try:
            os.remove(path)
        except OSError:
            continue
        n += 1
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "file": os.path.basename(path),
                                "saved": datetime.fromtimestamp(saved).isoformat(timespec="seconds")},
                               ensure_ascii=False) + "\n")
    return n


def start(every: float = 3600) -> None:
    """Now and then every hour, for as long as the panel runs."""
    def work():
        while True:
            try:
                n = delete_old()
                if n:
                    print(f"[documents] deleted {n} downloaded documents older than {KEEP_DAYS} days", flush=True)
            except Exception as e:  # noqa: BLE001 - the panel must keep running; tried again next time
                print(f"[documents] cleanup failed: {type(e).__name__}: {e}", flush=True)
            time.sleep(every)
    threading.Thread(target=work, daemon=True, name="delete-old-documents").start()
