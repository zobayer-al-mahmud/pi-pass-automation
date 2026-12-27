"""ResilientERPDriver — makes a run survive a short ERP session timeout.

The Pridesys ERP expires its session after only a few minutes. That is fine *between*
runs (every run starts with a fresh login), but a long run could, in principle, be dropped
part-way. This wrapper closes that gap: it guards every data/write operation, and if the
underlying driver reports the session is gone (`SessionExpiredError`), it **re-logs in from
the secure store** (Windows Credential Manager / env — nobody types the password) and retries.

Wrap any ERPDriver:

    inner = DesktopERPDriver(settings=settings, company=company)
    driver = ResilientERPDriver(inner, settings=settings)
    run_once(driver, dry_run=...)              # now auto-recovers from session drops

The credentials are NOT held here: re-login calls `inner.login()`, which reads the password
from the vault itself (the `password` arg stays empty). So this class never sees the secret.
"""
from __future__ import annotations

from typing import Optional

from .driver import ERPDriver, PIRef, SessionExpiredError


class ResilientERPDriver(ERPDriver):
    def __init__(self, inner: ERPDriver, *, user: str = "", password: str = "",
                 max_relogins: int = 2, settings: dict = None, on_relogin=None):
        self._inner = inner
        self._user = user
        self._password = password          # normally "" — the inner driver reads the vault
        self._max = max(0, int(max_relogins))
        self._settings = settings or {}
        self._on_relogin = on_relogin      # optional callback(attempt:int) for logging

    # --- session (pass-through; remember creds so a re-login can repeat it) ---
    def login(self, user: str = "", password: str = "") -> None:
        if user:
            self._user = user
        if password:
            self._password = password
        self._inner.login(self._user, self._password)

    def logout(self) -> None:
        return self._inner.logout()

    def _relogin(self, attempt: int) -> None:
        if self._on_relogin:
            try:
                self._on_relogin(attempt)
            except Exception:
                pass
        # Re-authenticate from the secure store (password arg stays empty -> vault).
        self._inner.login(self._user, self._password)

    def _guard(self, fn, *args, **kwargs):
        """Run fn; on a dropped ERP session, re-login and retry (bounded)."""
        attempt = 0
        while True:
            try:
                return fn(*args, **kwargs)
            except SessionExpiredError:
                if attempt >= self._max:
                    raise
                attempt += 1
                self._relogin(attempt)

    # --- guarded operations -------------------------------------------------
    def list_submitted_pis(self, submitted_by: str) -> list:
        return self._guard(self._inner.list_submitted_pis, submitted_by)

    def get_erp_pi(self, ref: PIRef):
        return self._guard(self._inner.get_erp_pi, ref)

    def get_attachment_path(self, ref: PIRef) -> Optional[str]:
        return self._guard(self._inner.get_attachment_path, ref)

    def pass_pi(self, ref: PIRef) -> None:
        return self._guard(self._inner.pass_pi, ref)

    def send_back(self, ref: PIRef, remark: str) -> None:
        return self._guard(self._inner.send_back, ref, remark)
