"""Is everything of a document read? Every row with its quantity, unit, rate and amount, every charge, every
total. What one reading missed is taken from another reading of the same document when the figures prove it,
what can be worked out is worked out and says so, and what is still missing is listed. Nothing is dropped in
silence.

Only the five fields of the checklist decide about a PI. A gap in anything else is shown to the user, in the
report and in the panel, and never turns into a pass or a mismatch of its own."""
from __future__ import annotations

import re

from ..models import PIDocument
from . import normalize as N

HEAD = (("pi_number", "PI number"), ("pi_date", "PI date"), ("supplier_name", "supplier"), ("total_amount", "total amount"),
        ("total_quantity", "total quantity"), ("currency", "currency"))


def _sum(lines, name):
    values = [getattr(l, name) for l in lines]
    return round(sum(values), 2) if values and None not in values else None


def adds_up(lines, total, charge=0.0) -> bool:
    """The amounts of the rows, with the charge or without it, are the stated total. Each amount is rounded."""
    s = _sum(lines, "amount")
    slack = 0.05 + min(0.005 * len(lines), 0.05)
    return s is not None and total is not None and (abs(s - total) <= slack or abs(s + (charge or 0.0) - total) <= slack)


def better_rows(doc: PIDocument, table: dict) -> bool:
    """Take the rows of the document's own table instead of those found in its flat text? Only when they are
    proven: they add up to the stated total and the others do not, or they add up as well and there are more."""
    if not table or not table.get("lines"):
        return False
    if not doc.lines:
        return True
    ours = adds_up(doc.lines, doc.total_amount, doc.discount_charge)
    total = doc.total_amount if doc.total_amount is not None else table.get("total_amount")
    return adds_up(table["lines"], total, table.get("discount_charge")) and (not ours or len(table["lines"]) > len(doc.lines))


_UNIT = r"(PCS?|PIECES?|SETS?|PRS|PAIRS?|DZN?S?|DOZ(?:EN)?S?|GRS|GROSS|YDS?|YARDS?|MTRS?|METERS?|KGS?|CONES?)"
_HEADING = re.compile(r"(?i)\b(?:q'?ty|quantity)\b[^\n]{0,12}?[(\-/]\s*" + _UNIT + r"\b")
_PRICED = re.compile(r"(?i)\b(?:price|usd|us\$|\$)[^\n]{0,14}?(?:/|\bper)\s*" + _UNIT + r"\b")


def unit_of(doc: PIDocument) -> str:
    """The unit the goods are counted in: printed beside a quantity, else in the heading of the quantity column,
    else the one the price is given for. '' when the document does not say, or says two different things."""
    text, near = doc.raw_text or "", set()
    for q in [doc.total_quantity, *(l.quantity for l in doc.lines)]:
        if not q:
            continue
        whole = f"{q:,.0f}" if float(q).is_integer() else f"{q:,.2f}"
        for shown in {whole, whole.replace(",", "")}:
            near |= {N.normalize_uom(u) for u in re.findall(r"(?i)(?<![\d.,])" + re.escape(shown) + r"(?:\.0+)?\s*" + _UNIT + r"\b", text)}
    for found in (near, {N.normalize_uom(u) for u in _HEADING.findall(text)}, {N.normalize_uom(u) for u in _PRICED.findall(text)}):
        if found:
            return found.pop() if len(found) == 1 else ""
    return ""


def fill(doc: PIDocument) -> None:
    """Units and single figures that follow from what is printed. Every one is named in ``doc.computed``."""
    units = [u for u in doc.uoms if u]
    if any(not l.uom for l in doc.lines) and len(units) != 1:
        units = [u for u in [unit_of(doc)] if u]
    for n, l in enumerate(doc.lines, 1):
        if not l.uom and len(units) == 1:
            l.uom = units[0]                    # the document uses one unit throughout
        q, r, a = l.quantity, l.unit_rate, l.amount
        if q and r is not None and a is None:
            l.amount = round(q * r, 2)
            doc.computed.append(f"amount of row {n} (quantity x unit rate)")
        elif q and a is not None and r is None:
            l.unit_rate = a / q
            doc.computed.append(f"unit rate of row {n} (amount / quantity)")
        elif r and a is not None and q is None:
            l.quantity = round(a / r, 4)
            doc.computed.append(f"quantity of row {n} (amount / unit rate)")


def gaps(doc: PIDocument) -> list:
    """Everything that is not read or does not fit together, in plain words."""
    out = [f"{label} not read" for name, label in HEAD if getattr(doc, name) in (None, "")]
    if not doc.lines:
        return out + ["no item row could be read"]
    for name, label in (("description", "description"), ("quantity", "quantity"), ("uom", "unit"), ("unit_rate", "unit rate"), ("amount", "amount")):
        rows = [str(n) for n, l in enumerate(doc.lines, 1) if (getattr(l, name) in (None, "") if name != "description"
                                                              else not (l.description or l.item_name))]
        if rows:
            out.append(f"{label} not read in row{'s' if len(rows) > 1 else ''} {', '.join(rows[:12])}"
                       + (f" and {len(rows) - 12} more" if len(rows) > 12 else ""))
    s = _sum(doc.lines, "amount")
    if s is not None and doc.total_amount is not None and not adds_up(doc.lines, doc.total_amount, doc.discount_charge):
        out.append(f"the rows add up to {s:,.2f}" + (f" and the charge is {doc.discount_charge:,.2f}" if doc.discount_charge else "")
                   + f", the total says {doc.total_amount:,.2f}")
    q = _sum(doc.lines, "quantity")
    in_other_units = [q * k for k in (1, 12, 144, 1000)] + [q / k for k in (12, 144, 1000)] if q else []      # 45 gross are 6,480 pieces
    if q is not None and doc.total_quantity is not None and all(abs(v - doc.total_quantity) > 0.5 for v in in_other_units):
        out.append(f"the quantities of the rows add up to {q:,.2f}, the total quantity says {doc.total_quantity:,.2f}")
    if doc.amount_conflict:
        out.append(doc.amount_conflict)
    return out


def record(doc: PIDocument) -> dict:
    """What was extracted, for the report and the run's record."""
    n = lambda v: None if v is None else round(float(v), 6)
    return {"pi_number": doc.pi_number, "pi_date": doc.pi_date.isoformat() if doc.pi_date else "", "supplier": doc.supplier_name,
            "currency": doc.currency, "total_quantity": n(doc.total_quantity), "charge": n(doc.discount_charge or 0.0),
            "total_amount": n(doc.total_amount), "units": list(doc.uoms),
            "rows": [{"item": (l.description or l.item_name or "").strip(), "quantity": n(l.quantity), "unit": l.uom, "rate": n(l.unit_rate),
                      "amount": n(l.amount), "parts": [[n(x) for x in p] for p in l.parts]} for l in doc.lines],
            "gaps": gaps(doc), "computed": list(doc.computed)}
