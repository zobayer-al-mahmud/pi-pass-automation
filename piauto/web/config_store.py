"""Read/write the config files the superadmin panel manages, plus admin auth.

All paths resolve relative to the project root so the server can run from anywhere.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CONFIG_DIR = os.path.join(ROOT, "config")

CHECKLIST = os.path.join(CONFIG_DIR, "checklist.yaml")
SUPPLIERS = os.path.join(CONFIG_DIR, "suppliers.yaml")
SETTINGS = os.path.join(CONFIG_DIR, "settings.yaml")
ADMIN = os.path.join(CONFIG_DIR, "admin.yaml")


def abspath(rel: str) -> str:
    return rel if os.path.isabs(rel) else os.path.join(ROOT, rel)


# --- generic yaml/json io ----------------------------------------------------
def read_yaml(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def write_yaml(path: str, data: dict, header: str = "") -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if header:
            f.write(header.rstrip() + "\n\n")
        yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True, default_flow_style=False)
    os.replace(tmp, path)


def read_json(path: str):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: str, data) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


# --- settings ----------------------------------------------------------------
def get_settings() -> dict:
    return read_yaml(SETTINGS)


def save_settings(data: dict) -> None:
    write_yaml(SETTINGS, data, header="# Runtime settings — managed by the superadmin panel.")


def register_path() -> str:
    s = get_settings()
    return abspath(os.path.join(s["run"]["fixtures_dir"], "register.json"))


# --- admin auth --------------------------------------------------------------
def _hash(password: str, salt: str) -> str:
    return hashlib.sha256((salt + password).encode("utf-8")).hexdigest()


def ensure_admin() -> dict:
    """Create config/admin.yaml with a default login on first run."""
    if os.path.exists(ADMIN):
        return read_yaml(ADMIN)
    salt = secrets.token_hex(8)
    data = {
        "username": "admin",
        "salt": salt,
        "password_hash": _hash("admin", salt),   # DEFAULT — change on first login
        "secret_key": secrets.token_hex(16),
        "must_change": True,
    }
    write_yaml(ADMIN, data, header="# Superadmin credentials. Change the default password immediately.")
    return data


def verify_login(username: str, password: str) -> bool:
    a = ensure_admin()
    return username == a.get("username") and _hash(password, a["salt"]) == a.get("password_hash")


def set_password(new_password: str) -> None:
    a = ensure_admin()
    a["salt"] = secrets.token_hex(8)
    a["password_hash"] = _hash(new_password, a["salt"])
    a["must_change"] = False
    write_yaml(ADMIN, a, header="# Superadmin credentials. Change the default password immediately.")


def secret_key() -> str:
    return ensure_admin()["secret_key"]
