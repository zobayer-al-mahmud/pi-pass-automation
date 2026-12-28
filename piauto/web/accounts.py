"""The admin accounts of the panel, kept in ``config/admin.yaml``. All accounts have the same rights.

Passwords are stored salted and hashed only. Every account has a ``session`` mark that is also in the
cookie of its open sessions: a new mark ends them all.

The first version of the file held one account (username, salt, password_hash, secret_key, must_change).
It is read as it is, and rewritten only when an account is changed for the first time; a copy of the old
file is kept next to it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
from datetime import datetime

from werkzeug.security import check_password_hash, generate_password_hash

from . import config_store as cs

ADMIN = os.path.join(cs.CONFIG_DIR, "admin.yaml")
LOG = os.path.join(cs.ROOT, "logs", "accounts.jsonl")
HEADER = "# Admin accounts of the panel. Managed in the panel under Accounts. Never commit this file."
MIN_PASSWORD = 4

_ONE = ("username", "salt", "password_hash", "must_change")      # of the one account in the first version
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{1,39}")
_lock = threading.RLock()                                        # the file is read on every request


class AccountError(ValueError):
    """Why a change was refused, in words for the user."""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _hash(password: str, salt: str) -> str:
    """The first version's hash. New passwords get a slower one that is harder to guess."""
    return hashlib.sha256((salt + password).encode("utf-8")).hexdigest()


def _right(a: dict, password: str) -> bool:
    if "salt" in a:
        return hmac.compare_digest(_hash(password, str(a["salt"])), str(a.get("password_hash")))
    return check_password_hash(a["password_hash"], password)


# --- the file --------------------------------------------------------------------
def _load() -> dict:
    with _lock:
        if not os.path.exists(ADMIN):
            salt = secrets.token_hex(8)
            data = {"secret_key": secrets.token_hex(16), "accounts": [
                {"username": "admin", "salt": salt, "password_hash": _hash("admin", salt),   # DEFAULT
                 "must_change": True, "active": True, "session": "", "created": _now(), "created_by": ""}]}
            cs.write_yaml(ADMIN, data, header=HEADER)
            return data
        data = cs.read_yaml(ADMIN)
    if "accounts" not in data:
        one = {k: data[k] for k in _ONE if k in data}
        data = {**{k: v for k, v in data.items() if k not in _ONE},
                "accounts": [{**one, "username": str(one["username"]), "active": True, "session": ""}]}
    return data


def _save(data: dict) -> None:
    if "accounts" not in cs.read_yaml(ADMIN):
        shutil.copy2(ADMIN, f"{ADMIN}.{datetime.now():%Y%m%d-%H%M%S}.bak")
    cs.write_yaml(ADMIN, data, header=HEADER)


def _find(data: dict, username) -> dict | None:
    name = username.strip().casefold() if isinstance(username, str) else None
    return next((a for a in data["accounts"] if a["username"].casefold() == name), None)


def _need(data: dict, username) -> dict:
    a = _find(data, username)
    if a is None:
        raise AccountError("This account does not exist.")
    return a


def _record(by: str, action: str, username: str) -> None:
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": _now(), "by": by, "action": action, "username": username}, ensure_ascii=False) + "\n")


# --- signing in --------------------------------------------------------------------
def secret_key() -> str:
    return _load()["secret_key"]


def sign_in(username, password) -> dict | None:
    """The account, when the name and password are right and it is not disabled."""
    a = _find(_load(), username)
    return a if a and a["active"] and isinstance(password, str) and _right(a, password) else None


def signed_in(username, session) -> dict | None:
    """The account of an open session, or None when the session has ended."""
    a = _find(_load(), username)
    return a if a and a["active"] and (session or "") == a["session"] else None


def must_change(username) -> bool:
    return bool((_find(_load(), username) or {}).get("must_change"))


def default_password_in_use() -> bool:
    """The account that came with the program was never given its own password."""
    return any(a.get("must_change") and not a.get("temporary") for a in _load()["accounts"])


# --- changes -----------------------------------------------------------------------
def _set(a: dict, password, *, temporary: bool) -> None:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise AccountError(f"The password must have at least {MIN_PASSWORD} characters.")
    a.pop("salt", None)
    a.update(password_hash=generate_password_hash(password), must_change=temporary, temporary=temporary,
             session=secrets.token_hex(8))


def create(username, password, by: str) -> None:
    name = username.strip() if isinstance(username, str) else ""
    if not _NAME.fullmatch(name):
        raise AccountError("The username must have 2 to 40 characters: letters, digits and . _ @ - only, "
                           "starting with a letter or digit.")
    with _lock:
        data = _load()
        if _find(data, name):
            raise AccountError("There is already an account with this username.")
        a = {"username": name}
        _set(a, password, temporary=True)
        data["accounts"].append({**a, "active": True, "created": _now(), "created_by": by})
        _save(data)
        _record(by, "created", name)


def reset_password(username, password, by: str) -> None:
    """Another account's password. It must be changed at the next sign-in."""
    with _lock:
        data = _load()
        a = _need(data, username)
        if a["username"] == by:
            raise AccountError("Change your own password under Your password.")
        _set(a, password, temporary=True)
        _save(data)
        _record(by, "password reset", a["username"])


def change_own_password(username: str, password) -> str:
    """Returns the new session mark: the session that made the change goes on, the others end."""
    with _lock:
        data = _load()
        a = _need(data, username)
        if a.get("must_change") and isinstance(password, str) and _right(a, password):
            raise AccountError("Choose a password that is different from the current one.")
        _set(a, password, temporary=False)
        _save(data)
        _record(a["username"], "password changed", a["username"])
        return a["session"]


def _not_the_last(data: dict, a: dict, what: str) -> None:
    if a["active"] and sum(1 for x in data["accounts"] if x["active"]) == 1:
        raise AccountError(f"This is the last active account. It cannot be {what}.")


def set_active(username, active: bool, by: str) -> None:
    with _lock:
        data = _load()
        a = _need(data, username)
        if a["active"] == active:
            return
        if not active:
            _not_the_last(data, a, "disabled")
        a.update(active=active, session=secrets.token_hex(8))
        _save(data)
        _record(by, "enabled" if active else "disabled", a["username"])


def delete(username, by: str) -> None:
    with _lock:
        data = _load()
        a = _need(data, username)
        _not_the_last(data, a, "deleted")
        data["accounts"].remove(a)
        _save(data)
        _record(by, "deleted", a["username"])


# --- for the page: never a password, a hash or a session mark ------------------------
def overview() -> list:
    return [{"username": a["username"], "active": a["active"], "must_change": bool(a.get("must_change")),
             "created": a.get("created") or "", "created_by": a.get("created_by") or ""} for a in _load()["accounts"]]


def changes(limit: int = 100) -> list:
    """The latest account changes, newest first."""
    out = []
    try:
        with open(LOG, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return out[-limit:][::-1]
