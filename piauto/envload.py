"""Tiny stdlib .env loader (no python-dotenv dependency). Reads KEY=VALUE lines from a .env at the
project root into os.environ WITHOUT overwriting anything already set in the real environment, so
real env vars always win over the file. Credentials therefore never need to live in code.

Called once at worker/panel startup. Never logs values."""
from __future__ import annotations

import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # project root (D:\APPA)


def load_env(path: str | None = None) -> int:
    path = path or os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return 0
    n = 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:   # real environment wins
                    os.environ[key] = val
                    n += 1
    except OSError:
        return n
    return n
