"""Discounts and additional charges: is the money beside the goods right? (28 Dec 2026)

Every document is first added up on its own: goods, plus a charge or minus a discount, has to be its total. A
figure the parser found is not trusted before that sum works. Then the two documents are compared.

  another amount, or another discount rate, on the two documents       a difference (sent back when proven)
  a charge listed by one side and inside the unit rate of the other    the same money: fine, never counted twice
  a discount that only one side shows although the money is the same   Manual Review
  a document that contradicts itself                                    Manual Review: nobody can tell from the
                                                                        document which of its figures is wrong

The last one covers a total that nothing explains, a discount printed but not taken off, a rate that gives another
amount, and freight per yard that does not give the freight charged."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

ROUNDING = 1.0                  # an adjustment below this is rounding ("PI Adjustment Amount .04"), not a charge

# "Less" is not a discount word: "Tolerance 5% (more or less)", and "S/LESS" is a sleeveless style.
_DISCOUNT = re.compile(r"(?i)\b(?:discount|rebate)\b")
# a condition that mentions a discount, not one that was given
_CONDITION = re.compile(r"(?i)\b(?:if|within|unless|overdue|interest|subject\s+to|may|will|shall|no(?!\W{0,3}\d)|not|without)\b")
# what is really asked for, when it stands below the total: "Net Payable USD 1,035.00"
_PAYABLE = re.compile(r"(?i)\b(?:net|total|grand|amount|balance)\b[^\n\d]{0,20}\bpayable\b|\bpayable\s+amount\b|"
                      r"\bnet\s+(?:amount|total|value)\b|\b(?:balance|amount)\s+due\b")
_MONEY = re.compile(r"(?<![\d.,])\d[\d,]*\.\d{2}(?!\d)")
_PCT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_FIGURE = re.compile(r"(?<![\d.,])(?:\d[\d,]*(?:\.\d+)?|\.\d+)(?![\d%]|\.\d|\s*%)")
# "Freight 0.03/y", and "FREIGHT CHARGE  0.090" in the unit price column
_PER_UNIT = re.compile(r"(?i)\bfreight(?:\s+charges?)?\W{0,4}(0?\.\d{2,4})\s*(?:/\s*(?:y|yds?|yards?|m|mtrs?|pcs?|kgs?)\b|$)")


def _figures(row) -> list:
    out = []
    for m in _FIGURE.finditer(row):
        try:
            out.append(float(m.group(0).replace(",", "")))
        except ValueError:
            pass
    return [v for v in out if v]


def discount_rows(text) -> list:
    """[(row, rate or None, [amounts])] of the rows that give a discount: "(-) Discount = 2.50% $ 5.17"."""
    out = []
    for raw in str(text or "").splitlines():
        row = raw.strip()
        if len(row) > 90 or not _DISCOUNT.search(row) or _CONDITION.search(row):
            continue
        rate = next((float(m.group(1)) for m in _PCT.finditer(row) if 0 < float(m.group(1)) < 100), None)
        amounts = _figures(row)
        if rate is not None or amounts:
            out.append((row, rate, amounts))
    return out


@dataclass
class Money:
    """How one document gets from its goods to its total."""
    goods: Optional[float]              # the line amounts added up; None when one of them was not read
    total: Optional[float]
    beside: Optional[float]             # + charge, - discount, 0 nothing; None when it cannot be told
    rates: list = field(default_factory=list)           # the discount rates printed
    discount: bool = False              # a discount is printed
    doubts: list = field(default_factory=list)          # what does not fit within this document

    @property
    def asks(self) -> Optional[float]:
        return None if None in (self.goods, self.beside) else round(self.goods + self.beside, 2)

    def said(self) -> str:
        if self.doubts:
            return "does not add up"
        if self.beside is None:
            return "could not be read"
        if not self.beside:
            return "no separate charge"
        return f"{'discount' if self.beside < 0 else 'charge'} {abs(self.beside):,.2f}"


def read(doc) -> Money:
    amounts = [l.amount for l in doc.lines]
    goods = round(sum(amounts), 2) if amounts and None not in amounts else None
    rows, total = discount_rows(doc.raw_text), doc.total_amount
    rates = list(dict.fromkeys(r for _, r, _ in rows if r is not None))
    m = Money(goods, total, None, rates, bool(rows))
    if goods is None or total is None:
        return m
    gap = round(total - goods, 2)
    slack = 0.05 + min(0.005 * len(amounts), 0.05)          # every line amount is rounded to a cent
    found = abs(doc.discount_charge or 0.0)
    if found and abs(abs(gap) - found) <= slack:
        m.beside = found if gap > 0 or (gap == 0 and (doc.discount_charge or 0) > 0) else -found
    elif abs(gap) < ROUNDING:                               # tolerance.rounding_abs in the checklist
        m.beside = 0.0
    else:
        m.doubts.append(f"the lines add up to {goods:,.2f}, the total says {total:,.2f}, and nothing printed "
                        f"explains the difference of {gap:+,.2f}")
        return m

    below = _asked_below(doc.raw_text, total, slack)
    if below:
        m.doubts.append(f"the total says {total:,.2f}, but below it stands \"{below}\"")
    if found >= ROUNDING and not m.beside and any(_printed(total + s * found, doc.raw_text) for s in (1, -1)):
        m.doubts.append(f"{found:,.2f} is printed beside the total of {total:,.2f}, and so is the total with it")

    off = -m.beside if m.beside < 0 else 0.0
    if rows and not off:
        m.doubts.append("a discount is printed (" + rows[0][0][:60] + ") but the total does not take it off")
    elif off and len(rates) == 1 and abs(goods * rates[0] / 100 - off) > max(slack, 0.005 * off):
        m.doubts.append(f"{rates[0]:g}% of {goods:,.2f} is {goods * rates[0] / 100:,.2f}, but the discount is {off:,.2f}")
    # the rows first: a printed total quantity can be wrong (CY261209 says 10,370 for 7,570 yards)
    rows_qty = [l.quantity for l in doc.lines]
    quantities = [q for q in (sum(rows_qty) if None not in rows_qty else None, doc.total_quantity) if q]
    if m.beside >= ROUNDING and quantities:
        each = {float(x.group(1)) for row in str(doc.raw_text or "").splitlines() for x in _PER_UNIT.finditer(row.strip())}
        if len(each) == 1:
            wants = [next(iter(each)) * q for q in quantities]
            want = wants[0]
            if all(abs(w - m.beside) > max(slack, 0.01 * w) for w in wants):
                m.doubts.append(f"freight of {next(iter(each)):g} on a quantity of {quantities[0]:,.2f} is "
                                f"{want:,.2f}, but {m.beside:,.2f} is charged")
    return m


def _asked_below(text, total, slack) -> str:
    """The row that asks for another amount than the total, or ''."""
    for raw in str(text or "").splitlines():
        row = raw.strip()
        if len(row) <= 120 and _PAYABLE.search(row):
            asked = [float(x.replace(",", "")) for x in _MONEY.findall(row)]
            if asked and all(abs(v - total) > slack for v in asked):
                return row[:60]
    return ""


def _rate_fits(m) -> bool:
    """The one rate printed is the one that gives the discount taken off, not a term of payment."""
    return bool(m.goods and m.beside and m.beside < 0
                and abs(m.goods * m.rates[0] / 100 + m.beside) <= max(0.1, 0.005 * -m.beside))


@dataclass
class Verdict:
    matched: bool
    unclear: bool = False
    note: str = ""
    say: Optional[tuple] = None


def _printed(value, text) -> bool:
    return any(abs(v - abs(value)) < 0.005 for row in str(text or "").splitlines() for v in _figures(row))


def compare(erp, att, e: Money, a: Money, tol: float) -> Verdict:
    """The discount or charge of the two documents against each other."""
    doubt = lambda why: Verdict(False, True, f"Discount / Charge: not certain, {why}.")
    if e.beside is None or a.beside is None:
        if e.doubts or a.doubts or e.discount or a.discount or erp.discount_charge or att.discount_charge:
            return doubt("one of the documents does not show how its total comes about")
        return Verdict(True, note="No discount or charge is printed on either document.")
    if len(e.rates) == len(a.rates) == 1 and abs(e.rates[0] - a.rates[0]) > 0.005:
        er, ar = f"{e.rates[0]:g}%", f"{a.rates[0]:g}%"
        if not _rate_fits(a):
            return doubt(f"the discount rate reads {er} in the ERP and {ar} in the PI, but the PI does not take off {ar}")
        if att.ocr:
            return doubt(f"the discount rate reads {er} in the ERP and {ar} in this scan")
        return Verdict(False, note=f"Discount rate: ERP {er}, PI {ar}. Please correct.", say=(er, ar))
    if abs(e.beside - a.beside) <= tol + 1e-9:
        return Verdict(True, note=att.charge_note)
    how = f"ERP {e.beside:+,.2f}, PI {a.beside:+,.2f}"
    if abs(e.asks - a.asks) <= tol + 1e-9:
        if e.discount != a.discount or min(e.beside, a.beside) <= -ROUNDING:
            return doubt(f"only one of the documents shows this discount ({how}), although both ask for the same money")
        if max(abs(e.beside), abs(a.beside)) < ROUNDING:
            return Verdict(True, note=f"Rounding only ({how}).")
        return Verdict(True, note=f"One document lists the charge, the other has it in the unit rate ({how}). "
                                  f"The money is the same, so it is not counted twice.")
    if att.ocr:
        return doubt(f"{how}, and this is a scan")
    if e.beside and _printed(e.beside, (att.raw_text or "") + "\n" + (att.second_text or "")):
        return doubt(f"the ERP's {abs(e.beside):,.2f} is printed in the supplier PI too")
    if a.beside and (att.second_text or "").strip() and not _printed(a.beside, att.second_text):
        return doubt(f"two readers of the supplier PI do not agree on {abs(a.beside):,.2f}")
    return Verdict(False, note=f"Discount / Charge: {how}. Please correct.")


def consistent(e: Money, a: Money) -> Verdict:
    """Does each document add up on its own? Never a send back: which figure is wrong is for a person to say."""
    doubts = [f"{name}: {d}" for name, m in (("ERP Preview", e), ("supplier PI", a)) for d in m.doubts]
    return Verdict(False, True, "Charges Add Up: not certain, " + "; ".join(doubts) + ".") if doubts else Verdict(True)
