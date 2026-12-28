"""Is a difference between the ERP and a TYPED supplier document proven, or could it be a reading mistake?

27 Dec 2026, 26JC6382: the PI said 500, the reader took it for 0, and the PI was sent back. So a difference is
now held against the supplier only when the document itself bears it out. Every doubt makes the field "unclear"
and the PI a Manual Review: it is neither passed nor sent back. (A scan is put to the vote in scancheck.py.)

  total amount   the PI's figure is confirmed by its amount in words, by its own lines, or is printed on two
                 total rows, and the ERP's figure is printed nowhere in the document;
  PI date        it stands behind a date caption, the ERP's date is printed nowhere, and the two are not the
                 same day and month swapped;
  supplier       another company signs or heads the document, and no distinctive word of the ERP's name is in it;
  description    both sides name a kind of item, or a composition, and they contradict each other;
  PI number      another number stands behind the PI number caption. The ERP's number elsewhere is a match already.

``explain(erp, att)`` can only take a mismatch back. It never turns a mismatch into a match, nor a match into
anything else."""
from __future__ import annotations

import re

from ..parse import normalize as N
from ..parse import pi_parser as P

_TOTAL_ROW = re.compile(r"(?i)\btotal\b|\bamount\b")
_FIGURE = re.compile(r"(?<![\d.,])\d[\d,]*(?:\.\d+)?(?![\d])")
# looked for at every place, so that a number in front ("PO 12 Date 11.12.2026") cannot swallow a part of a date
_DATE_LIKE = re.compile(r"(?<![A-Za-z0-9])(?=(\d{1,4}(?:st|nd|rd|th)?[ ./,\-]{1,2}[A-Za-z0-9]{1,9}[ ./,\-]{1,2}\d{2,4}(?!\d)|"
                        r"[A-Za-z]{3,9}\.? +\d{1,2}(?:st|nd|rd|th)? *,? *\d{4}(?!\d)))")


def figures(text) -> list:
    """Every number of a text, also when the digits of one number stand apart ("3 20.00")."""
    out = []
    for row in str(text or "").splitlines():
        closed = re.sub(r"(?<=\d) (?=[\d,]*\d\.\d\d(?!\d))|(?<=\d) (?=\d{0,2},\d{3})", "", row)
        for r in {row, closed}:
            for m in _FIGURE.finditer(r):
                try:
                    out.append(float(m.group(0).replace(",", "")))
                except ValueError:
                    pass
    return out


def dates(text) -> set:
    return {N.parse_date(m.group(1)) for m in _DATE_LIKE.finditer(str(text or ""))} - {None}


def _all_text(doc) -> str:
    """What both readers of a digital PDF saw."""
    return (doc.raw_text or "") + "\n" + (doc.second_text or "")


def _amount(erp, att) -> str:
    want, got = erp.total_amount, att.total_amount
    if got is None or got <= 0:
        return "the total amount could not be read in the supplier PI"
    text = att.raw_text or ""
    if _EUROPEAN.search(text):
        return "the PI writes its figures as 1.234,56"
    if any(abs(v - want) < 0.005 for v in figures(_all_text(att))):
        return f"the ERP's amount {want:,.2f} is printed in the supplier PI too"
    amts = [l.amount for l in att.lines]
    if amts and None not in amts and abs(sum(amts) - want) < 0.05:
        return f"the PI's own lines add up to the ERP's {want:,.2f}"
    words = N.parse_amount_words(text)
    if words is not None and (abs(words - want) < 0.005 or int(words) == int(want) != int(got)):
        return "the amount in words is the ERP's"
    rows = [r for r in text.splitlines() if _TOTAL_ROW.search(r) and any(abs(v - got) < 0.005 for v in figures(r))]
    if (words is not None and abs(words - got) < 0.05) or len(rows) >= 2 or (
            amts and None not in amts and abs(sum(amts) + (att.discount_charge or 0) - got) < 0.05):
        return ""
    charges = [v for r in text.splitlines() if re.search(r"(?i)charge|freight|discount|handling", r) for v in figures(r) if v > 0.5]
    if rows and any(abs(v + s * c - got) < 0.005 for v in set(figures(text)) for c in charges for s in (1, -1) if v > c):
        return ""                           # "fabric value 4,688.00, freight charge 144.00, total amount 4,832.00"
    return f"nothing else in the supplier PI confirms the amount read, {got:,.2f}"


def _date(erp, att) -> str:
    want, got = erp.pi_date, att.pi_date
    if got is None:
        return "the PI date could not be read in the supplier PI"
    if want in dates(_all_text(att)):
        return f"the ERP's date {want.isoformat()} is printed in the supplier PI too"
    found = P.date_captions(att.raw_text or "")
    backed = got in {d for k, d in found if k != "order"}
    if any(d is None and (kind == "pi" or kind == "date" and not backed) for kind, d in found):
        return "a date behind a date caption could not be read"
    # YKK prints its date behind "ORDER DATE" and once more beside the PI number: that one is the PI date
    if not backed and got in {d for k, d in found if k == "order"} and sum(
            N.parse_date(m.group(1)) == got for m in _DATE_LIKE.finditer(att.raw_text or "")) < 2:
        return "the date read is the order date, not the PI date"
    if (want.year, want.month, want.day) == (got.year, got.day, got.month):
        return "day and month may be swapped"
    if P.extract_pi_date(att.raw_text or "") != got:
        return "the date read has no caption that says it is the PI date"
    if abs((want - got).days) > 200:
        return f"the date read, {got.isoformat()}, is not plausible for this PI"
    return ""


def _supplier(erp, att) -> str:
    got, text = att.supplier_name, att.raw_text or ""
    if N.supplier_in_text(erp.supplier_name, att.second_text):
        return "the second reader finds the ERP's supplier name in the PI"
    if not got:
        return "the supplier's name could not be read (it may be a picture)"
    flat = N.compact(text)
    own = [t for t in N.normalize_name(erp.supplier_name).split()
           if len(t) >= 4 and t not in N._GENERIC_NAME and t not in N._LEGAL_SUFFIX and t.rstrip("s") not in N._TRADE]
    if any(t.upper() in flat for t in own):
        return f"part of the ERP's supplier name is printed in the supplier PI ('{erp.supplier_name}')"
    if re.search(r"(?i)\bbank\b", got) or flat.count(N.compact(got)) < 2:
        return f"'{got}' may not be the issuer of this PI"
    return ""


def _item(erp, att, detail) -> str:
    lost = [d for d in detail or [] if not d[4]]
    if lost and all(len(d) > 5 and d[5] in ("kind", "cloth") for d in lost):
        return ""
    return "the item is worded differently, and that alone does not prove another item"


def _number(erp, att) -> str:
    if not att.pi_number:
        return "the PI number could not be read in the supplier PI"
    if N.pi_number_in_text(erp.pi_number, att.second_text):
        return "the second reader finds the ERP's PI number in the PI"
    if N.pi_number_in_text(erp.pi_number, att.raw_text):
        return "the ERP's PI number is printed in the supplier PI too"
    return f"'{att.pi_number}' stands behind a general reference caption, not a PI number caption" if att.number_guess else ""


def _erp_doubt(key, erp) -> str:
    """The ERP Preview is a digital PDF too: its value has to be there for the second reader as well."""
    text = erp.second_text
    if not (text or "").strip():
        return ""
    ok = {"total_amount": lambda: any(abs(v - erp.total_amount) < 0.005 for v in figures(text)),
          "pi_date": lambda: erp.pi_date in dates(text), "pi_number": lambda: N.compact(erp.pi_number) in N.compact(text),
          "supplier_name": lambda: N.compact(erp.supplier_name) in N.compact(text)}.get(key, lambda: True)()
    return "" if ok else "two readers of the ERP Preview do not agree on the ERP's value"


# written in capitals or as a sign; "Tk" of a bank line does not stand beside the PI's own figures
_FOREIGN = re.compile(r"(?<![A-Za-z])(?:EURO?S?|GBP|JPY|HKD|SGD|CNY|RMB|INR|PKR|LKR|THB|VND|KRW|CHF|AUD|CAD|TWD|NTD|MYR|IDR|AED|"
                      r"SEK|DKK|NOK|PLN|BDT|TK)(?![A-Za-z])|HK\s*\$|NT\s*\$|(?<![UA-Z])S\$|[€£¥৳₹]")
_DOLLAR = re.compile(r"(?i)\bUSD?\b|US\s*\$|(?<![A-Za-z])\$|\bdollars?\b")
_EUROPEAN = re.compile(r"(?<![\d.,])\d{1,3}(?:\.\d{3})+,\d{2}(?!\d)")


def _foreign_row(att) -> str:
    """The row that gives the PI's total or a line amount in another currency than US dollars, or ''."""
    own = [v for v in [att.total_amount, *(l.amount for l in att.lines)] if v]
    for row in (att.raw_text or "").splitlines():
        if len(row) < 200 and _FOREIGN.search(row) and not _DOLLAR.search(row) and any(
                abs(v - x) < 0.005 for v in figures(row) for x in own):
            return row.strip()[:60]
    return ""


def _matched_amount(erp, att) -> str:
    row = _foreign_row(att) if (erp.currency or "USD").upper() == "USD" else ""
    return f"the PI gives it in another currency (\"{row}\")" if row else ""


def _matched_date(erp, att) -> str:
    found = P.date_captions(att.raw_text or "")
    if any(kind == "pi" and d is None for kind, d in found) and att.pi_date not in {d for k, d in found if k != "order"}:
        return "the date behind the PI date caption could not be read; the one that matches is an order date"
    return ""


def _matched_supplier(erp, att) -> str:
    name, text = erp.supplier_name, att.raw_text or ""
    if N.supplier_in_text(name, P.issuer_part(text)):
        return ""
    issuer = P.extract_supplier_name(text)
    if issuer and not N.supplier_names_match(name, issuer, exact=True):
        return f"the PI seems to be issued by '{issuer}'"
    if (att.supplier_name and not N.supplier_names_match(name, att.supplier_name, exact=True)
            and not N.supplier_in_text(name, text)):
        return f"'{att.supplier_name}' is written differently from '{name}'"
    return ""


def look_again(erp, att, field_results) -> None:
    """What matched in a typed document, but not for certain: a Manual Review instead of a pass."""
    for f in field_results:
        test = {"total_amount": _matched_amount, "pi_date": _matched_date, "supplier_name": _matched_supplier}.get(f.field_key)
        if test and f.matched and (f.checked or f.mandatory) and not f.unclear:
            why = test(erp, att)
            if why:
                f.matched, f.unclear, f.say = False, True, None
                f.note = f"{f.label}: not certain, {why}."


_CHECKS = {"total_amount": ("total_amount", _amount), "pi_date": ("pi_date", _date), "supplier_name": ("supplier_name", _supplier),
           "pi_number": ("pi_number", _number)}


def explain(erp, att, field_results, item_detail=None) -> None:
    """Marks every mismatch that is not proven as unclear, with the reason in its note."""
    for f in field_results:
        if f.matched or not (f.checked or f.mandatory) or f.unclear:
            continue
        if f.field_key == "pi_number" and N.pi_numbers_punctuation_only(f.erp_value, f.att_value):
            continue                        # this PI, written differently: the engine has asked both readers how
        if f.field_key in _CHECKS:
            name, test = _CHECKS[f.field_key]
            why = ("it could not be read in the ERP Preview" if getattr(erp, name) in (None, "") else
                   _erp_doubt(f.field_key, erp) or test(erp, att))
        elif f.field_key == "item_name":
            why = _item(erp, att, item_detail)
        else:
            continue
        if why:
            f.unclear, f.say = True, None
            f.note = f"{f.label}: not certain, {why}."
