"""Column-accurate reader for the ERP "Preview" PDF (Pridesys Synergy, report GR_2351).

The Preview is a generated PDF with a fixed table layout, so its item rows can be read by
COLUMN POSITION instead of by guessing at a flat text line. Plain text extraction glues the
Buyer / Season / Our Ref / Style / Qty columns onto the Item Description, which is why the
engine used to compare "3 line(s)" instead of real item descriptions.

Columns (header row): Buyer | Season | Our Ref | Style | Qty | Item Description | DZ Cons |
                      Item Qty | Unit | U.Rate | Amt ( $ ) | Amt (BDT)

Returns the per-line Item Description, Item Qty, Unit, U.Rate and Amt ($), plus the stated
"TOTAL :" row (total quantity + total amount). Falls back to None when pdfplumber is missing
or the header cannot be located, so the regex path in pi_parser stays the safety net.
"""
from __future__ import annotations

import re
from typing import Optional

from ..models import LineItem
from . import normalize as N

# Words that identify the item-table header row.
_HEADER_HINTS = ("Description", "U.Rate")
# Row grouping tolerance (points) — words of one visual line share nearly the same top.
_ROW_TOL = 2.5
_TOTAL_ROW = re.compile(r"(?i)^TOTAL\s*=?\s*:")      # "TOTAL =:" after a page break
# "Particular Note Amount ($) Amount (BDT)" then "Bank charge 25.00", then a bare "25.00" subtotal
_CHARGES_HEADER = re.compile(r"(?i)^Particular\b.*Amount")
_CHARGE_ROW = re.compile(r"^(?=[^\d-]*[A-Za-z]).*?(-?[\d,]*\.\d{2})(?:\s+[\d,]*\.\d{2})?$")
_SUBTOTAL_ROW = re.compile(r"(?i)^Total\s*:.*Total\s*:")


def _num(s: str) -> Optional[float]:
    """Numeric parse for the ERP layout: 24,560 / 3,57,453 (Indian grouping) / .0029."""
    if not s:
        return None
    s = s.replace(",", "").strip()
    if s.startswith("."):
        s = "0" + s
    try:
        return float(s)
    except ValueError:
        return None


def _rows(words, tol: float = _ROW_TOL):
    """Group words into visual rows by their top coordinate."""
    out = []
    for w in sorted(words, key=lambda w: (w["top"], w["x0"])):
        if out and abs(w["top"] - out[-1][0]) <= tol:
            out[-1][1].append(w)
        else:
            out.append([w["top"], [w]])
    return [(top, sorted(ws, key=lambda w: w["x0"])) for top, ws in out]


def _header_bounds(header_words) -> Optional[dict]:
    """Derive column x-ranges from the header row's anchor words.

    Numbers are right-aligned under their caption and descriptions are left-aligned, so each
    boundary is taken a little to the LEFT of the caption that starts the next column.
    """
    by_text = {}
    for w in header_words:
        by_text.setdefault(w["text"], []).append(w)

    def first(text, idx=0):
        hits = by_text.get(text)
        if not hits or len(hits) <= idx:
            return None
        return hits[idx]

    qty_hdr = first("Qty", 0)          # garment Qty (left of the description)
    dz = first("DZ", 0)
    item_qty = first("Qty", 1)         # the second "Qty" caption = Item Qty
    unit = first("Unit", 0)
    rate = first("U.Rate", 0)
    amt_usd = first("Amt", 0)
    amt_bdt = first("Amt", 1)
    if not all([qty_hdr, dz, item_qty, unit, rate, amt_usd]):
        return None
    right_edge = (amt_bdt["x0"] - 10) if amt_bdt else (amt_usd["x1"] + 60)
    return {
        "desc": (qty_hdr["x1"] + 2.0, dz["x0"] - 6.0),
        "cons": (dz["x0"] - 6.0, item_qty["x0"] - 16.0),
        "qty": (item_qty["x0"] - 16.0, unit["x0"] - 3.0),
        "unit": (unit["x0"] - 3.0, rate["x0"] - 5.0),
        "rate": (rate["x0"] - 5.0, amt_usd["x0"] - 6.0),
        "amount": (amt_usd["x0"] - 6.0, right_edge),
    }


def _col_text(words, span) -> str:
    lo, hi = span
    return " ".join(w["text"] for w in words if lo <= w["x0"] < hi).strip()


def _clean_desc(s: str) -> str:
    s = re.sub(r"\s*,\s*", ", ", s)
    s = re.sub(r"\s*/\s*", "/", s)
    s = re.sub(r"\s*-\s*", "-", s)
    return re.sub(r"\s{2,}", " ", s).strip(" ,-")


def read_erp_preview(path: str) -> Optional[dict]:
    """Read the ERP Preview item table by column. Returns a dict or None when unavailable.

    {"lines": [LineItem, ...], "total_quantity": float|None, "total_amount": float|None}
    """
    try:
        import pdfplumber
    except Exception:
        return None
    try:
        with pdfplumber.open(path) as pdf:
            pages = [p.extract_words(use_text_flow=False, keep_blank_chars=False)
                     for p in pdf.pages]
    except Exception:
        return None

    lines: list = []
    total_qty = total_amt = None
    found_table = False
    charges = None          # the "Particular | Note | Amount ($)" block (bank / freight charges)
    last_bounds = None

    for words in pages:
        rows = _rows(words)
        bounds, in_charges = None, False
        for top, ws in rows:
            text = " ".join(w["text"] for w in ws)
            if all(h in text for h in _HEADER_HINTS):
                bounds = _header_bounds(ws)
                last_bounds = bounds or last_bounds
                found_table = found_table or bounds is not None
                in_charges = False
                continue
            if _CHARGES_HEADER.match(text.strip()):
                bounds, in_charges, charges = None, True, charges or 0.0
                continue
            if in_charges and not _TOTAL_ROW.match(text.strip()):
                m = _CHARGE_ROW.match(text.strip())
                if m:
                    charges += _num(m.group(1)) or 0.0

            if _SUBTOTAL_ROW.match(text.strip()):
                bounds = None                 # "Total: 2,191 Total: 1,215.81" ends this booking's
                continue                      # items; what follows is captions and page footers
            if _TOTAL_ROW.match(text.strip()) and last_bounds:
                q = _num(_col_text(ws, last_bounds["qty"]))
                a = _num(_col_text(ws, last_bounds["amount"]))
                if q is not None:
                    total_qty = q
                if a is not None:
                    total_amt = a
                bounds, in_charges = None, False
                continue
            if bounds is None:
                continue

            desc = _clean_desc(_col_text(ws, bounds["desc"]))
            qty = _num(_col_text(ws, bounds["qty"]))
            unit = _col_text(ws, bounds["unit"])
            rate = _num(_col_text(ws, bounds["rate"]))
            amount = _num(_col_text(ws, bounds["amount"]))

            if qty is not None and amount is not None:
                lines.append(LineItem(
                    item_name=desc[:60], description=desc,
                    uom=N.normalize_uom(unit), quantity=qty,
                    unit_rate=rate, amount=amount))
            elif desc and lines and qty is None and amount is None:
                # Wrapped description continuation (e.g. "24,28,32,55" under the item above).
                lines[-1].description = _clean_desc(f"{lines[-1].description} {desc}")
                lines[-1].item_name = lines[-1].description[:60]

    if not found_table:
        return None
    return {"lines": lines, "total_quantity": total_qty, "total_amount": total_amt,
            "charges": charges}
