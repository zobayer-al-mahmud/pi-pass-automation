"""FixtureERPDriver — serves ERP data from JSON files and attachments from disk.

Used for the demo and tests. A fixture directory contains:
  register.json         -> [{pi_number, pi_type, submitted_by, entry_no,
                             erp: {...PIDocument fields...}, attachment: "<path>"}]
This lets the whole pipeline (parse -> match -> decide -> log -> report) run with no ERP.
"""
from __future__ import annotations

import json
import os
from datetime import date

from .driver import ERPDriver, PIRef
from ..models import PIDocument, LineItem, PIType


def _to_date(s):
    if not s:
        return None
    y, m, d = (int(x) for x in s.split("-"))
    return date(y, m, d)


def erp_doc_from_dict(d: dict, source_path: str = "") -> PIDocument:
    lines = [LineItem(**li) for li in d.get("lines", [])]
    return PIDocument(
        source="erp", source_path=source_path,
        pi_type=PIType(d.get("pi_type", "accessories")),
        pi_number=d.get("pi_number", ""),
        pi_date=_to_date(d.get("pi_date")),
        supplier_name=d.get("supplier_name", ""),
        total_quantity=d.get("total_quantity"),
        total_amount=d.get("total_amount"),
        discount_charge=d.get("discount_charge", 0.0) or 0.0,
        uoms=d.get("uoms", []),
        lines=lines,
        confidence=1.0,
    )


class FixtureERPDriver(ERPDriver):
    def __init__(self, fixture_dir: str):
        self.dir = fixture_dir
        with open(os.path.join(fixture_dir, "register.json"), "r", encoding="utf-8") as f:
            self._register = json.load(f)
        self._by_pi = {r["pi_number"]: r for r in self._register}
        self.actions = []  # audit of write-backs performed

    def login(self, user, password):
        self.actions.append(("login", user))

    def logout(self):
        self.actions.append(("logout",))

    def list_submitted_pis(self, submitted_by):
        out = []
        for r in self._register:
            if not submitted_by or r.get("submitted_by") == submitted_by:
                out.append(PIRef(pi_number=r["pi_number"], pi_type=r.get("pi_type", "accessories"),
                                 submitted_by=r.get("submitted_by", ""), entry_no=r.get("entry_no", "")))
        return out

    def get_erp_pi(self, ref):
        r = self._by_pi[ref.pi_number]
        return erp_doc_from_dict(r["erp"], source_path=f"fixture:{ref.pi_number}")

    def get_attachment_path(self, ref):
        r = self._by_pi[ref.pi_number]
        att = r.get("attachment")
        if not att:
            return None
        return att if os.path.isabs(att) else os.path.join(self.dir, att)

    def pass_pi(self, ref):
        self.actions.append(("pass", ref.pi_number))

    def send_back(self, ref, remark):
        self.actions.append(("send_back", ref.pi_number, remark))
