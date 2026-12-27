"""Line items + totals from an extracted TABLE grid (.doc / .docx / .xlsx attachments).

The flat-text line scanner in ``pi_parser`` needs each item on one text row. A supplier PI sent as a
Word/Excel table loses that once flattened, so when the extractor hands us a real grid we read the
columns by their header instead.

Every value returned is one the supplier STATED. Suppliers often merge a whole order into one row,
with per-colour values and the column total in the same cell::

    QTY "2560 1640  4200.00" | PRICE "2.50 2.50 Freight 0.05/y" | AMOUNT "6400 4100 210 10710"

so a cell's numbers are split into sub-lines, extra charges and the total, and that split is only
trusted when it adds up (2560+1640=4200, 6400+4100+210=10710). When it does not, nothing is guessed:
the charge is left unread and the cross-check reports the discrepancy.
"""
from __future__ import annotations

import re
from typing import Optional

from ..models import LineItem
from . import normalize as N

_DESC_KEYS = ("fabric", "description", "composition", "material", "particular", "goods", "commodity", "product",
              "quality", "item name")
_DESC_WEAK = ("item", "article", "style", "art")
_RATE_KEYS = ("price", "rate")
_AMT_KEYS = ("amount", "value")
_AMT_WEAK = ("amt", "total", "cost")
_QTY_KEYS = ("qty", "quantity", "q'ty", "qnty")

_CHARGE = re.compile(r"(?i)\b(?:freight|charges?|surcharge|handling|insurance|discount)\b")
_DISCOUNT = re.compile(r"(?i)\bdiscount\b")
_TOTAL = re.compile(r"(?i)\b(?:grand\s+|sub\s*)?total\b")
_AMOUNT_LABEL = re.compile(r"(?i)\s*(?:net\s+|invoice\s+)?amount\s*(?:\(?\s*(?:usd|us\$|\$)\s*\)?)?\s*:?\s*")
_PACKING = re.compile(r"(?i)\b(?:ctns?|cartons?|weight|cbm|bags?\s*/)\b")
_GSM = re.compile(r"(?i)(\d{2,4}(?:\.\d+)?)\s*(?:g\s*/\s*m\s*[2²]|gsm\b|gm2\b)")
_CONSTR = re.compile(r"\b\d{1,3}\s*[sS]?\s*[xX*]\s*\d{1,4}\s*[dD]?(?:\s*\+\s*\d+\s*[dD]?)?")
_WIDTH = re.compile(r"(?i)\b(\d{2,3})\s*cm\b")


def _nums(cell) -> list:
    """Every number in a cell. PDF text often detaches the leading digit ("$ 4 45.20", "7 ,000");
    those are rejoined first, but only after a currency sign or before a thousands comma, so two
    separate quantities in one cell stay separate."""
    s = str(cell or "")
    s = re.sub(r"(\d)\s+,(?=\d{3})", r"\1,", s)
    s = re.sub(r"(\$\s*\d)\s+(?=\d)", r"\1", s)
    return [float(m.group(0).replace(",", "")) for m in N._NUM_RE.finditer(s)]


def _joined(cell):
    """The cell as one number when a gap splits it: "1 6,405" is 16,405. None when there is no gap."""
    s = str(cell or "").strip()
    m = re.fullmatch(r"\D*(\d[\d,]*(?:\s+[\d,]*\d[\d,]*)+(?:\.\d+)?|\d[\d,]*(?:\s+[\d,]*\d[\d,]*)*\s*\.\s*\d+)\D*", s)
    return N.parse_number(re.sub(r"\s+", "", m.group(1))) if m and re.search(r"\d\s+[\d,]", s) else None


def _near(a, b, rel=0.001, floor=0.05) -> bool:
    return abs(a - b) <= max(floor, rel * max(abs(a), abs(b)))


def _role_map(header) -> dict:
    """Column index per role. Rate and amount are assigned before quantity, so a header such as
    'Price / Yard' is never taken for the quantity column."""
    low = [str(c or "").lower() for c in header]
    roles, used = {}, set()
    for role, keys in (("desc", _DESC_KEYS), ("rate", _RATE_KEYS), ("amount", _AMT_KEYS),
                       ("qty", _QTY_KEYS), ("amount", _AMT_WEAK), ("desc", _DESC_WEAK)):
        if role in roles:
            continue
        order = list(enumerate(low))
        if keys is _DESC_WEAK:                    # "Item" names the goods better than "Style No"
            order.sort(key=lambda ic: next((n for n, k in enumerate(keys) if k in ic[1]), len(keys)))
        for i, c in order:
            if i not in used and any(k in c for k in keys):
                roles[role] = i
                used.add(i)
                break
    return roles


def _find_header(grid):
    for i, row in enumerate(grid):
        roles = _role_map(row)
        if "desc" in roles and "qty" in roles and ("rate" in roles or "amount" in roles):
            return i, roles
    return None, {}


def fabric_specs(desc) -> dict:
    """GSM / construction / width as printed in an item description."""
    out = {}
    m = _GSM.search(desc or "")
    if m:
        out["gsm"] = float(m.group(1))
        out["weight"] = f"{N._fmt(out['gsm'])} GSM"
    else:
        m = re.search(r"(?i)\b(\d{1,3}(?:\.\d+)?)\s*oz\b", desc or "")
        if m:
            out["weight"] = f"{N._fmt(float(m.group(1)))} OZ"
    m = _CONSTR.search(desc or "")
    if m:
        out["construction"] = re.sub(r"\s+", "", m.group(0)).upper()
    m = _WIDTH.search(desc or "")
    if m:
        out["width"] = m.group(1) + "CM"
    return out


def _split_total(nums, labelled) -> tuple:
    """(parts, stated total). The last number is a total when the others add up to it, or when the
    row is labelled 'Total': then it is what the supplier states even if it does not add up."""
    if len(nums) > 1 and (labelled or _near(sum(nums[:-1]), nums[-1])):
        return nums[:-1], nums[-1]
    return nums, None


def _read_row(qty_cell, rate_cell, amt_cell, rate_basis, labelled=False) -> Optional[dict]:
    """One table row -> stated quantity, rate, line amount, charge and total."""
    parts, total_qty = _split_total(_nums(qty_cell), labelled)
    qty = sum(parts)
    if not parts:
        return None
    k = len(parts)
    # a freight rate printed under the unit prices is not a unit price
    rates = _nums(_CHARGE.split(str(rate_cell or ""))[0])[:k]
    amounts = _nums(amt_cell)
    if not rates and not amounts:
        return None
    per_unit = [N.rate_per_unit(r, rate_basis) for r in rates]
    if len(per_unit) == 1:
        per_unit = per_unit * k

    line_amts, rest = amounts[:k], amounts[k:]
    # one amount for several sub-quantities: the cell states only the combined amount
    if k > 1 and len(amounts) == 1:
        line_amts, rest = amounts, []
    amount = round(sum(line_amts), 2) if line_amts else None
    charge = total = None
    if rest:
        total = rest[-1]
        extra = round(sum(rest[:-1]), 2)
        if extra and _near(amount + extra, total):
            charge = extra

    rate = None
    if per_unit and len(per_unit) == k:
        rate = per_unit[0] if len(set(per_unit)) == 1 else (
            sum(p * r for p, r in zip(parts, per_unit)) / qty if qty else None)
    single = line_amts if len(line_amts) == k else [None] * k
    return {"qty": qty, "rate": rate, "amount": amount, "charge": charge, "total": total, "total_qty": total_qty,
            "parts": list(zip(parts, per_unit if len(per_unit) == k else [None] * k, single)) if k > 1 else []}


_UNIT = re.compile(r"(?i)(?<![a-z])(pcs?|pieces?|dzn?s?|doz(?:ens?)?|grs|gross|yds?|yards?|mtrs?|kgs?|cones?)(?![a-z])")
_THOUSANDS = re.compile(r"(?i)^/?\s*(?:k|k\s*pcs|thousands?)\.?$")


def _unit_beside(row, header, i) -> str:
    """The unit printed in its own unnamed column right after a figure: "17.850 | K"."""
    if i is None or i + 1 >= len(row) or (i + 1 < len(header) and str(header[i + 1] or "").strip()):
        return ""
    s = str(row[i + 1] or "").strip()
    return s if re.fullmatch(r"/?\s*[A-Za-z ]{1,10}\.?", s) else ""


def _in_pieces(r) -> bool:
    """Turn a row counted in thousands into pieces, when its own amount proves the reading."""
    q, rate, amt = r["qty"], r["rate"], r["amount"]
    if not (q and rate and amt):
        return False
    if _near(q * rate, amt):                       # 17.850 K at 59.00 / K
        r["rate"] = rate / 1000
    elif not _near(q * 1000 * rate, amt):          # 17.850 K at 0.059 each
        return False
    r["qty"] = round(q * 1000, 3)
    return True


def _priced_quantity(grid, hi, roles, basis):
    """The quantity column the price belongs to. A PI can state the same goods twice ("Qty (Pcs)"
    and "Qty (Dzn)" with a price per dozen); the right one is the one that, times the price, gives
    the amount on every row. Returns (column, its unit); the unit is "" unless a choice was made."""
    cols = [i for i, c in enumerate(grid[hi]) if i not in (roles.get("rate"), roles.get("amount"), roles.get("desc"))
            and any(k in str(c or "").lower() for k in _QTY_KEYS)]
    if len(cols) < 2 or "rate" not in roles or "amount" not in roles:
        return roles.get("qty"), ""

    def fits(i):
        seen = []
        for row in grid[hi + 1:]:
            q, r, a = (_nums(row[c]) if c < len(row) else [] for c in (i, roles["rate"], roles["amount"]))
            if len(q) == len(r) == len(a) == 1 and q[0] and r[0] and a[0]:
                seen.append(_near(q[0] * r[0] / (basis or 1), a[0], rel=0.03))
        return bool(seen) and all(seen)
    good = [i for i in cols if fits(i)]
    if len(good) != 1:
        return roles.get("qty"), ""
    cells = [grid[hi][good[0]]] + [row[good[0]] for row in grid[hi + 1:] if good[0] < len(row)]
    units = {N.normalize_uom(m) for c in cells for m in _UNIT.findall(str(c or ""))}
    return good[0], units.pop() if len(units) == 1 else ""


def _one(cells, i):
    """The number of a cell that holds exactly one, else None."""
    n = _nums(cells[i]) if i is not None and i < len(cells) else []
    return n[0] if len(n) == 1 else None


def _continues(row, roles, basis) -> bool:
    """A row without a description of its own that still sells something: quantity x price is its amount. The
    description cell was merged with the row above ("055 KHAKI | 400 | 2.93 | 1172.00")."""
    q, r, a = (_one(row, roles.get(k)) for k in ("qty", "rate", "amount"))
    return bool(q and r and a) and _near(q * r / (basis or 1), a, rel=0.01)


def lines_from_tables(tables, rate_basis: int = 1) -> Optional[dict]:
    """{'lines','total_quantity','total_amount','discount_charge'} from the first usable table, or
    None when no table has a recognizable header with at least one priced row."""
    for grid in tables or []:
        hi, roles = _find_header(grid)
        if hi is None:
            continue
        roles["qty"], qty_unit = _priced_quantity(grid, hi, roles, rate_basis)
        lines, charge, total_qty, total_amt = [], 0.0, None, None
        units, thousands, split_qty, above = [], 0.0, None, ""
        for row in grid[hi + 1:]:
            def cell(role):
                i = roles.get(role)
                return str(row[i] or "").strip() if i is not None and i < len(row) else ""

            desc = cell("desc")
            joined = " ".join(str(c or "") for c in row)
            # merged cells repeat the same text across columns; an item row has its own description
            is_item = bool(re.search(r"[A-Za-z]{2,}", desc)) and not re.match(
                r"(?i)\s*(?:grand\s+|sub\s*)?total\b", desc)
            if is_item and not _nums(cell("qty")) and _CHARGE.search(joined):
                is_item = False
            if is_item:
                above = desc
            elif above and not _TOTAL.search(joined) and not _CHARGE.search(joined) and _continues(row, roles, rate_basis):
                own = [str(c).strip() for i, c in enumerate(row) if i not in roles.values() and re.search(r"[A-Za-z]{2,}", str(c or ""))]
                is_item, desc = True, " ".join([above, *own])
            if not is_item:
                if _PACKING.search(joined):       # "TOTAL CTN 7", "NET WEIGHT 91.41 KG"
                    continue
                amts, qtys = _nums(cell("amount")), _nums(cell("qty"))
                lab = next((i for i, c in enumerate(row) if _TOTAL.search(str(c or ""))
                            and re.search(r"(?i)quantity|qty|amount|value", str(c))), None)
                if lab is not None:               # a footer line with its own label: "Total Amount"
                    after = [n for c in row[lab + 1:] for n in _nums(c)]
                    tail = str(row[lab])[_TOTAL.search(str(row[lab])).start():]
                    if after and re.search(r"(?i)quantity|qty", tail):
                        total_qty = after[-1]
                    elif after:
                        total_amt = after[-1]
                elif _TOTAL.search(joined):
                    total_qty = qtys[-1] if qtys else total_qty
                    split_qty = _joined(cell("qty"))
                    total_amt = amts[-1] if amts else total_amt
                elif amts and any(_AMOUNT_LABEL.fullmatch(str(c or "")) for c in row[:roles.get("amount", 0)]):
                    total_amt = amts[-1]          # "Amount: 2445.45" under the lines, without "Total"
                elif _CHARGE.search(joined):
                    # "FREIGHT CHARGE | 144.00" in any column but the price's: that is a rate, not a charge
                    named = next(i for i, c in enumerate(row) if _CHARGE.search(str(c or "")))
                    amts = amts or [n for i, c in enumerate(row) if i > named and i != roles.get("rate") for n in _nums(c)]
                    if amts:
                        charge += -abs(amts[-1]) if _DISCOUNT.search(joined) else amts[-1]
                continue
            r = _read_row(cell("qty"), cell("rate"), cell("amount"), rate_basis,
                          labelled=bool(_TOTAL.search(joined)))
            if r is None:
                continue
            unit = _unit_beside(row, grid[hi], roles.get("qty"))
            stated = r["qty"]
            if _THOUSANDS.match(unit) and _in_pieces(r):
                thousands += stated
            units.append(unit.strip("/ .").upper())
            li = LineItem(item_name=desc, description=desc, uom=qty_unit, quantity=r["qty"], unit_rate=r["rate"],
                          amount=r["amount"], parts=r["parts"])
            for k, v in fabric_specs(desc).items():
                if k != "weight":
                    setattr(li, k, v)
            lines.append(li)
            charge += r["charge"] or 0.0
            total_amt = r["total"] if r["total"] is not None else total_amt
            total_qty = r["total_qty"] if r["total_qty"] is not None else total_qty
        if not lines:
            continue
        # a printed total with a gap in it ("1 6,405") is one number only when the lines add up to it
        if split_qty and total_qty != split_qty and _near(sum(l.quantity for l in lines), split_qty, rel=0, floor=0.01):
            total_qty = split_qty
        # Tooling supplied free in a unit of its own ("DIE SET ... 1 SET ... 0.00") is not part of the
        # quantity of goods.
        priced = {u for l, u in zip(lines, units) if l.amount}
        free = [(l, u) for l, u in zip(lines, units)
                if u and priced and u not in priced and l.amount == 0 and not l.unit_rate]
        lines = [l for l in lines if all(l is not f for f, _ in free)]
        notes = []
        if thousands:
            notes.append(f"PI counts in thousands: {N._fmt(thousands)} K is {N._fmt(thousands * 1000)}")
            if total_qty is not None and _near(total_qty, thousands):
                total_qty = round(total_qty * 1000, 3)
            for l in lines:                       # turned into pieces above
                l.uom = l.uom or "PCS"
        if free:
            notes.append("not counted: " + ", ".join(
                f"{N._fmt(l.quantity)} {u} free of charge ({l.description[:50].strip()})" for l, u in free))
        amts = [l.amount for l in lines]
        line_amt = round(sum(amts), 2) if None not in amts else None
        if total_amt is None and line_amt is not None:
            total_amt = round(line_amt + charge, 2)
        # only report a charge that explains the difference between the lines and the total
        ok = charge and line_amt is not None and _near(line_amt + charge, total_amt)
        return {"lines": lines, "quantity_note": "; ".join(notes),
                "total_quantity": total_qty if total_qty is not None else sum(l.quantity for l in lines),
                "total_amount": total_amt, "discount_charge": round(charge, 2) if ok else None}
    return None
