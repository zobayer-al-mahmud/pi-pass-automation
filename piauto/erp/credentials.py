"""Secure credential loading for the ERP bot — so login runs unattended, no human typing.

Resolution order for each slot (1..3 = the 3 dedicated bot passes):
  1. Windows Credential Manager via `keyring` (service "piauto-erp", username the ERP user)
  2. Environment variables  PIAUTO_ERP_USER_<n> / PIAUTO_ERP_PW_<n>
  3. settings.yaml `erp.users[<n-1>]` for the username only (never the password)

The plaintext password is NEVER stored in the repo or in settings.yaml. Store it once with
`python -m piauto.erp.setup_credentials` (writes to Windows Credential Manager), or set the env
vars in the scheduled-task / service environment on the ERP host.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

SERVICE = "piauto-erp"


@dataclass
class Credential:
    username: str
    password: str
    slot: int


def _from_keyring(username: str) -> Optional[str]:
    try:
        import keyring
        return keyring.get_password(SERVICE, username)
    except Exception:
        return None


def get_credential(slot: int = 1, settings: dict = None) -> Credential:
    """Return the (username, password) for a bot slot, or raise if the password is not configured."""
    user = os.environ.get(f"PIAUTO_ERP_USER_{slot}", "")
    if not user and settings:
        users = (settings.get("erp", {}) or {}).get("users", [])
        if 0 <= slot - 1 < len(users):
            user = users[slot - 1] or ""
    if not user:
        raise RuntimeError(f"No ERP username configured for slot {slot} "
                           f"(set PIAUTO_ERP_USER_{slot} or settings erp.users).")

    pw = os.environ.get(f"PIAUTO_ERP_PW_{slot}") or _from_keyring(user)
    if not pw:
        raise RuntimeError(
            f"No password found for ERP user '{user}'. Store it once with "
            f"`python -m piauto.erp.setup_credentials`, or set PIAUTO_ERP_PW_{slot} in the "
            f"bot's environment. The password is never kept in the repo or settings.yaml.")
    return Credential(username=user, password=pw, slot=slot)


def has_credential(slot: int = 1, settings: dict = None) -> bool:
    try:
        get_credential(slot, settings)
        return True
    except Exception:
        return False
