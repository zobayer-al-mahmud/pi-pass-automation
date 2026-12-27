"""Abstract ERP driver — the only part that touches the live ERP.

The orchestrator (runner.py) is written entirely against this interface, so the
matching engine and everything above it are fully testable without the ERP.
Two implementations:
  * FixtureERPDriver  — JSON fixtures, for the demo and tests.
  * DesktopERPDriver  — drives the Java thick-client via pywinauto/pyautogui (scaffold).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


class SessionExpiredError(RuntimeError):
    """Raised by a driver when the ERP has dropped/expired the session (e.g. the Forms
    Log On screen reappeared mid-run). ResilientERPDriver catches this, re-logs in from
    the secure store, and retries the operation — so a short ERP session timeout cannot
    break a run. A driver detects this condition itself (desktop: Log On window is back)
    and raises it instead of a generic error."""


@dataclass
class PIRef:
    """A PI as listed in the register."""
    pi_number: str
    pi_type: str = "accessories"          # "accessories" | "fabric"
    submitted_by: str = ""
    entry_no: str = ""
    extra: dict = field(default_factory=dict)


class ERPDriver:
    # --- session ---
    def login(self, user: str, password: str) -> None:
        raise NotImplementedError

    def logout(self) -> None:
        raise NotImplementedError

    # --- register ---
    def list_submitted_pis(self, submitted_by: str) -> list:
        """Return List[PIRef] for PIs in the register filtered by 'Submitted By'."""
        raise NotImplementedError

    # --- per PI ---
    def get_erp_pi(self, ref: PIRef):
        """Return a parsed PIDocument for the ERP side (e.g. from the Preview PDF)."""
        raise NotImplementedError

    def get_attachment_path(self, ref: PIRef) -> Optional[str]:
        """Open 'Attachment', save the file locally, and return its path (or None)."""
        raise NotImplementedError

    # --- write-back (guarded; confirm the exact controls on-site before enabling) ---
    def pass_pi(self, ref: PIRef) -> None:
        raise NotImplementedError

    def send_back(self, ref: PIRef, remark: str) -> None:
        raise NotImplementedError
