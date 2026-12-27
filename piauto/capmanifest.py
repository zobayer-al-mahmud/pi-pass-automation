"""Capture manifest — maps each captured PI to the ORIGINAL-named files saved for it.

The user wants the ERP Preview and the supplier attachment saved to the capture folder *as they
are*, with their own filenames, not renamed to the generic ``pi13_erp.pdf`` / ``pi13_att.pdf``
convention. But the cross-check still has to know which Preview pairs with which attachment, and
which snapshot id (selection) each belongs to. This manifest is that bridge: one small JSON per
capture directory, written by the capture step and read by the pairing (livecheck / worker).

    logs/erp_capture/manifest.json
      {"pairs": [
         {"pi_id": "pi13", "pi_number": "MT2304352",
          "preview": "MT2304352.pdf", "attachment": "YKK PI00928806.pdf"}
      ]}

``preview`` / ``attachment`` are basenames inside the same capture directory (``attachment`` may be
absent = missing document). When no manifest exists the readers fall back to the legacy ``pi{n}_``
naming, so already-captured pairs and the fixture/simulate path keep working unchanged.

Pure-stdlib; import-safe on any OS.
"""
from __future__ import annotations

import json
import os


def path_for(cap_dir: str) -> str:
    return os.path.join(cap_dir, "manifest.json")


def read(cap_dir: str) -> list:
    """Return the list of pair records (possibly empty) recorded for this capture directory."""
    try:
        with open(path_for(cap_dir), "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    pairs = data.get("pairs") if isinstance(data, dict) else None
    return [p for p in pairs if isinstance(p, dict)] if isinstance(pairs, list) else []


def _write(cap_dir: str, pairs: list) -> None:
    os.makedirs(cap_dir, exist_ok=True)
    tmp = path_for(cap_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"pairs": pairs}, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path_for(cap_dir))


def upsert(cap_dir: str, *, pi_id: str, pi_number: str = "",
           preview: str = None, attachment: str = None) -> dict:
    """Record (or update) one PI's saved files by their ORIGINAL names. ``preview``/``attachment`` are
    full paths or basenames; only the basename is stored (files live in ``cap_dir``). Returns the row."""
    pairs = read(cap_dir)
    row = next((p for p in pairs if p.get("pi_id") == pi_id), None)
    if row is not None and pi_number and row.get("pi_number") not in ("", None, pi_number):
        # pi_id is only a row number in the register list: after a new import it belongs to another
        # PI, whose Preview must never be left paired with the previous PI's attachment
        pairs.remove(row)
        row = None
    if row is None and pi_number:              # the same PI, captured earlier under another row
        pairs = [p for p in pairs if p.get("pi_number") != pi_number]
    if row is None:
        row = {"pi_id": pi_id}
        pairs.append(row)
    if preview is not None:                    # a new capture replaces the pair, never half of it
        row.pop("attachment", None)
    if pi_number:
        row["pi_number"] = pi_number
    else:
        row.setdefault("pi_number", "")
    if preview is not None:
        row["preview"] = os.path.basename(preview)
    if attachment is not None:
        row["attachment"] = os.path.basename(attachment)
    _write(cap_dir, pairs)
    return row


def clear(cap_dir: str) -> None:
    try:
        os.remove(path_for(cap_dir))
    except OSError:
        pass
