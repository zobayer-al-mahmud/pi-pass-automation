"""Resolve a human PI Number -> the internal ``P_PI_NO`` that the Oracle Reports Preview needs.

``P_PI_NO`` is NOT in the register Excel export or any unauthenticated list endpoint; it lives only
in (a) the Oracle DB and (b) the live Forms session (it appears in the Preview URL the ERP generates
for a specific PI). This resolver makes the DB **optional** and puts a **persistent cache** first, so
that once a PI's ``P_PI_NO`` is known from any source, every future Preview is pure background HTTP
(no DB, no GUI, no focus).

Resolution order for each PI number:
  1. cache  -> ``logs/ppino_map.json`` (learned from a prior DB or Forms resolution)
  2. db     -> ``oradb`` read-only, ONLY if credentials are configured (optional; absent today)
  3. unresolved -> the caller obtains it from the ERP Forms session (foreground, with login),
                   then calls ``learn()`` to cache it for all future background runs.
"""
from __future__ import annotations

import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # D:\APPA
CACHE_PATH = os.path.join(ROOT, "logs", "ppino_map.json")

_PPINO_RE = re.compile(r"[?&]P_PI_NO=(\d+)", re.IGNORECASE)


# --- persistent cache ----------------------------------------------------------------------------
def load_cache() -> dict:
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_cache(d: dict) -> None:
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    tmp = CACHE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2, sort_keys=True)
    os.replace(tmp, CACHE_PATH)


def cache_get(pi_number) -> str | None:
    return load_cache().get(str(pi_number))


def learn(pi_number, p_pi_no) -> None:
    """Record a PI number -> P_PI_NO mapping so future runs resolve it from cache (background)."""
    if pi_number is None or p_pi_no is None:
        return
    d = load_cache()
    d[str(pi_number)] = str(p_pi_no)
    _save_cache(d)


def extract_ppino(url: str) -> str | None:
    """Pull P_PI_NO out of a Preview rwservlet URL (the ERP's own Preview link)."""
    if not url:
        return None
    m = _PPINO_RE.search(url)
    return m.group(1) if m else None


def learn_from_preview_url(pi_number, url) -> str | None:
    """Given the Preview URL the ERP opened for a known PI number, cache + return its P_PI_NO."""
    pid = extract_ppino(url)
    if pid:
        learn(pi_number, pid)
    return pid


# --- optional DB ---------------------------------------------------------------------------------
def db_configured() -> bool:
    """True only if read-only Oracle credentials AND object names are set. Never raises."""
    try:
        from .. import envload
        envload.load_env()
    except Exception:
        pass
    need = ("PIAUTO_ORA_HOST", "PIAUTO_ORA_SERVICE", "PIAUTO_ORA_USER", "PIAUTO_ORA_PASSWORD",
            "PIAUTO_PI_VIEW", "PIAUTO_PI_COL_NUMBER", "PIAUTO_PI_COL_PPINO")
    return all(os.environ.get(k) for k in need)


def _db_resolve(pi_numbers):
    """Resolve via oradb (read-only). Returns {pi: ppino}. Never raises — logs and returns what it got."""
    out = {}
    try:
        from . import oradb
        res = oradb.resolve_pis(list(pi_numbers))
        for pi, row in res.get("resolved", {}).items():
            if row.get("p_pi_no") is not None:
                out[str(pi)] = str(row["p_pi_no"])
    except Exception:
        pass
    return out


# --- public API ----------------------------------------------------------------------------------
def resolve(pi_numbers, settings=None):
    """Resolve many PI numbers. Returns:
        {"resolved": {pi: ppino}, "unresolved": [pi, ...], "sources": {pi: "cache"|"db"}}
    Cache first, then DB (only if configured). Unresolved PIs need a one-time Forms-session lookup."""
    pis = [str(p) for p in pi_numbers]
    cache = load_cache()
    resolved, sources = {}, {}
    for pi in pis:
        if pi in cache:
            resolved[pi] = cache[pi]
            sources[pi] = "cache"
    todo = [p for p in pis if p not in resolved]
    if todo and db_configured():
        for pi, ppino in _db_resolve(todo).items():
            resolved[pi] = ppino
            sources[pi] = "db"
            learn(pi, ppino)          # persist DB hits so later runs are cache/background
    unresolved = [p for p in pis if p not in resolved]
    return {"resolved": resolved, "unresolved": unresolved, "sources": sources}
