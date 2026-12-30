"""Read/write the config files the superadmin panel manages. The admin accounts are in accounts.py.

All paths resolve relative to the project root so the server can run from anywhere.
"""
from __future__ import annotations

import json
import os

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CONFIG_DIR = os.path.join(ROOT, "config")

CHECKLIST = os.path.join(CONFIG_DIR, "checklist.yaml")
SUPPLIERS = os.path.join(CONFIG_DIR, "suppliers.yaml")
SETTINGS = os.path.join(CONFIG_DIR, "settings.yaml")


def production() -> bool:
    """PIAUTO_PRODUCTION=1, set by piauto.service. Demo data, simulated runs and their controls do not exist then."""
    return os.environ.get("PIAUTO_PRODUCTION") == "1"


def hub() -> bool:
    """PIAUTO_HUB=1: the central panel on the server (deploy/server). It signs in and passes on, and has no workspace itself:
    the Super Admin's is on a connected PC too, like that of every Admin."""
    return os.environ.get("PIAUTO_HUB") == "1"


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
