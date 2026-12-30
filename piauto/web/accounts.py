"""The accounts of the panel, kept in ``config/admin.yaml``.

There is one Super Admin, the first account. Only the Super Admin creates, approves, resets, disables and deletes
accounts; all of them are Admins and belong to the Super Admin (``owner``). An Admin has a workspace of their own on
their own PC (see link.py and piauto/station.py), can change only the own password, and can ask for another account,
which exists only once the Super Admin has approved it. These rules are checked here, not only in the routes.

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
from datetime import datetime, timedelta

from werkzeug.security import check_password_hash, generate_password_hash

from . import config_store as cs

ADMIN = os.path.join(cs.CONFIG_DIR, "admin.yaml")
LOG = os.path.join(cs.ROOT, "logs", "accounts.jsonl")
HEADER = "# Admin accounts of the panel. Managed in the panel under Accounts. Never commit this file."
MIN_PASSWORD = 4

_ONE = ("username", "salt", "password_hash", "must_change")      # of the one account in the first version
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{1,39}")
_lock = threading.RLock()                                        # the file is read on every request


SUPER, ADMIN_ROLE = "super_admin", "admin"
PAIR_MINUTES, MAX_REQUESTS = 30, 20


class AccountError(ValueError):
    """Why a change was refused, in words for the user."""
    status = 400


class NotAllowed(AccountError):
    """The account that asks does not have the right to do this."""
    status = 403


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
            if cs.hub():                         # never a server on which admin / admin opens the door
                raise RuntimeError("config/admin.yaml is missing on the server")
            salt = secrets.token_hex(8)
            data = {"secret_key": secrets.token_hex(16), "accounts": [
                {"username": "admin", "salt": salt, "password_hash": _hash("admin", salt),   # DEFAULT
                 "must_change": True, "active": True, "session": "", "created": _now(), "created_by": ""}]}
            cs.write_yaml(ADMIN, data, header=HEADER)
            return _with_roles(data)
        data = cs.read_yaml(ADMIN)
    if "accounts" not in data:
        one = {k: data[k] for k in _ONE if k in data}
        data = {**{k: v for k, v in data.items() if k not in _ONE},
                "accounts": [{**one, "username": str(one["username"]), "active": True, "session": ""}]}
    return _with_roles(data)


def _with_roles(data: dict) -> dict:
    """Exactly one Super Admin: the one the file names, or the first account in a file from before there were roles.
    Whatever else the file says about a role is an Admin of the Super Admin."""
    boss = next((a for a in data["accounts"] if a.get("role") == SUPER), data["accounts"][0])
    for a in data["accounts"]:
        a["role"] = SUPER if a is boss else ADMIN_ROLE
        a["owner"] = "" if a is boss else boss["username"]
    return data


def _super(data: dict, by) -> dict:
    a = _find(data, by)
    if a is None or not a["active"] or a["role"] != SUPER:
        raise NotAllowed("Only the Super Admin can do this.")
    return a


def _an_admin(data: dict, username, what: str) -> dict:
    """The account to change. The Super Admin's own cannot be taken away by anybody."""
    a = _need(data, username)
    if a["role"] == SUPER:
        raise AccountError(f"The Super Admin account cannot be {what}.")
    return a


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


def _new_name(data: dict, username) -> str:
    name = username.strip() if isinstance(username, str) else ""
    if not _NAME.fullmatch(name):
        raise AccountError("The username must have 2 to 40 characters: letters, digits and . _ @ - only, "
                           "starting with a letter or digit.")
    if _find(data, name):
        raise AccountError("There is already an account with this username.")
    return name


def create(username, password, by: str, role: str = ADMIN_ROLE) -> None:
    """A new Admin, linked to the Super Admin who creates it. A request for the same name is answered by that."""
    with _lock:
        data = _load()
        boss = _super(data, by)
        if role != ADMIN_ROLE:
            raise NotAllowed("Only Admin accounts can be created. There is one Super Admin.")
        name = _new_name(data, username)
        a = {"username": name, "role": ADMIN_ROLE, "owner": boss["username"]}
        _set(a, password, temporary=True)
        data["accounts"].append({**a, "active": True, "created": _now(), "created_by": boss["username"]})
        asked = [q for q in data.get("requests") or [] if q["username"].casefold() == name.casefold()]
        data["requests"] = [q for q in data.get("requests") or [] if q not in asked]
        _save(data)
        _record(by, "approved" if asked else "created", name)


def ask_for(username, by: str) -> None:
    """An Admin asks for another account. Nothing exists until the Super Admin creates it."""
    with _lock:
        data = _load()
        name, asked = _new_name(data, username), data.get("requests") or []
        if any(q["username"].casefold() == name.casefold() for q in asked):
            raise AccountError("This account was already asked for. The Super Admin has to approve it.")
        if len(asked) >= MAX_REQUESTS:
            raise AccountError("There are too many open requests. The Super Admin has to answer them first.")
        data["requests"] = asked + [{"username": name, "by": by, "ts": _now()}]
        _save(data)
        _record(by, "requested", name)


def refuse(username, by: str) -> None:
    with _lock:
        data = _load()
        _super(data, by)
        asked = data.get("requests") or []
        left = [q for q in asked if q["username"] != username]
        if len(left) == len(asked):
            raise AccountError("This request does not exist any more.")
        data["requests"] = left
        _save(data)
        _record(by, "request refused", username)


def reset_password(username, password, by: str) -> None:
    """Another account's password. It must be changed at the next sign-in."""
    with _lock:
        data = _load()
        _super(data, by)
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


def set_active(username, active: bool, by: str) -> None:
    with _lock:
        data = _load()
        _super(data, by)
        a = _an_admin(data, username, "disabled")
        if a["active"] == active:
            return
        a.update(active=active, session=secrets.token_hex(8))
        _save(data)
        _record(by, "enabled" if active else "disabled", a["username"])


def delete(username, by: str) -> None:
    with _lock:
        data = _load()
        _super(data, by)
        a = _an_admin(data, username, "deleted")
        data["accounts"].remove(a)
        _save(data)
        _record(by, "deleted", a["username"])


# --- the PC of an Admin -----------------------------------------------------------------
def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


WORKER = "*worker"                               # in place of a username: the one PC that works the ERP for all


def worker_code(by) -> str:
    """A code to connect the worker with. A worker connected before goes on until the code is used."""
    with _lock:
        data = _load()
        _super(data, by)
        code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(10))
        data["worker"] = {**(data.get("worker") or {}), "pair": {
            "code": _digest(code), "until": (datetime.now() + timedelta(minutes=PAIR_MINUTES)).isoformat()}}
        _save(data)
        return code


def worker_pc() -> str:
    return (_load().get("worker") or {}).get("pc") or ""


def is_worker(token) -> bool:
    given = _digest(token) if isinstance(token, str) and token else ""
    return hmac.compare_digest((_load().get("worker") or {}).get("token") or "-", given)


def worker_signature(data: bytes) -> str:
    """Proves to the worker that a program comes from this server: only both of them know its token's digest."""
    key = (_load().get("worker") or {}).get("token") or secrets.token_hex(16)
    return hmac.new(key.encode(), data, "sha256").hexdigest()


def _pair_worker(data, given, pc) -> tuple:
    w = data.get("worker") or {}
    p = w.get("pair")
    if not (cs.hub() and p and hmac.compare_digest(p["code"], given) and p["until"] > datetime.now().isoformat()):
        return ()
    token = secrets.token_urlsafe(32)
    data["worker"] = {"token": _digest(token), "pc": pc, "since": _now()}
    _save(data)
    _record("", f"Automation worker connected: {pc}", "")
    return WORKER, token


def pair_code(username) -> str:
    """A code with which this account's PC is connected once, within half an hour."""
    with _lock:
        data = _load()
        a = _need(data, username)
        if a["role"] == SUPER and not cs.hub():
            raise AccountError("The Super Admin's workspace is on this PC already.")
        code = "".join(secrets.choice("ABCDEFGHJKMNPQRSTUVWXYZ23456789") for _ in range(10))
        a["pair"] = {"code": _digest(code), "until": (datetime.now() + timedelta(minutes=PAIR_MINUTES)).isoformat()}
        _save(data)
        return code


def pair(code, pc: str, username) -> tuple:
    """(username, token) for the PC that knows the code of ``username``. A PC connected before is not accepted any more."""
    given = _digest(re.sub(r"[^A-Z0-9]", "", code.upper()) if isinstance(code, str) else "")
    with _lock:
        data = _load()
        if username == WORKER:
            got = _pair_worker(data, given, pc)
            if got:
                return got
        for a in filter(None, [_find(data, username)]):
            p = a.get("pair")
            if p and hmac.compare_digest(p["code"], given) and p["until"] > datetime.now().isoformat() and a["active"]:
                token = secrets.token_urlsafe(32)
                a.pop("pair")
                a["station"] = {"token": _digest(token), "pc": pc, "since": _now()}
                _save(data)
                _record(a["username"], f"PC connected: {pc}", a["username"])
                return a["username"], token
    raise AccountError("The username or the code is wrong, or the code was used already or is older than half an hour. "
                       "Make a new one in the panel.")


def of_station(token) -> str:
    """The account whose PC this is, or ''. Nothing for a disabled or deleted account."""
    given = _digest(token) if isinstance(token, str) and token else ""
    return next((a["username"] for a in _load()["accounts"] if a["active"] and (a["role"] != SUPER or cs.hub())
                 and hmac.compare_digest((a.get("station") or {}).get("token") or "-", given)), "")


def unpair(username, by: str) -> None:
    """End the connection of a PC: one's own, or as the Super Admin any."""
    with _lock:
        data = _load()
        a = _need(data, username)
        if a["username"] != by:
            _super(data, by)
        if a.pop("station", None) is None:
            raise AccountError("No PC is connected to this account.")
        _save(data)
        _record(by, "PC disconnected", a["username"])


def role(username) -> str:
    return (_find(_load(), username) or {}).get("role") or ""


# --- for the page: never a password, a hash, a token or a session mark ----------------
def overview(by=None) -> list:
    """What ``by`` may know: the Super Admin all accounts, an Admin only the own one."""
    data = _load()
    me = _find(data, by) if by is not None else None
    return [{"username": a["username"], "role": a["role"], "owner": a["owner"], "active": a["active"],
             "must_change": bool(a.get("must_change")), "created": a.get("created") or "",
             "created_by": a.get("created_by") or "", "pc": (a.get("station") or {}).get("pc") or ""}
            for a in data["accounts"] if by is None or me is not None and (me["role"] == SUPER or a is me)]


def requests(by) -> list:
    data = _load()
    me = _find(data, by) or {}
    return [q for q in data.get("requests") or [] if me.get("role") == SUPER or q["by"] == me.get("username")]


def changes(by=None, limit: int = 100) -> list:
    """The latest account changes, newest first; for an Admin only those of the own account."""
    own = None if by is None or role(by) == SUPER else by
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
    return [e for e in out if own is None or own in (e.get("username"), e.get("by"))][-limit:][::-1]
