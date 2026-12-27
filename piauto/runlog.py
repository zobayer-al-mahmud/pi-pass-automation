"""Append-only run log (JSONL). Every PI records: number, type, result, remark, timestamp.

The observer reads this log; the bot never waits for approval (spec §5).
"""
from __future__ import annotations

import json
import os
from datetime import datetime


class RunLog:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.entries = []
        self.run_id = datetime.now().strftime("%Y%m%d-%H%M%S")

    def record(self, *, pi_number, pi_type, result, remark="", error="",
               extraction="", confidence=None, extra=None):
        entry = {
            "run_id": self.run_id,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "pi_number": pi_number,
            "pi_type": pi_type,
            "result": result,            # PASS | SEND_BACK | ERROR
            "remark": remark,
            "error": error,
            "extraction": extraction,
            "confidence": confidence,
        }
        if extra:
            entry.update(extra)
        self.entries.append(entry)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def summary(self):
        s = {"PASS": 0, "SEND_BACK": 0, "ERROR": 0}
        for e in self.entries:
            s[e["result"]] = s.get(e["result"], 0) + 1
        return s
