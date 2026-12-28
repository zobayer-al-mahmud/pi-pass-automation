"""The remark that goes to the merchant with a send back. This is the only place where it is written, so
Per-PI Status, Copy remark and Execute PI Actions always show the same words.

A remark says what has to be corrected and gives both values, ERP and PI:

    Please correct the Discount/Charge amount. ERP: USD 0.00, PI: USD 336.00.
    Please correct: Total Quantity (ERP: 3,160, PI: 3,180); Total PI Amount (ERP: USD 1,420.50, PI: USD 1,430.00).

Only a difference that was really read on both sides is named. A field that matches, that is not certain in
a scan or that was not found in the document is left out. When nothing is left there is no remark, and a
person has to look at the PI."""
from __future__ import annotations

import re
import unicodedata
from datetime import date

NAMES = {
    "pi_number": "PI Number", "supplier_name": "Supplier Name", "pi_date": "PI Date",
    "item_name": "Item Description", "item_quantity": "Total Quantity", "total_amount": "Total PI Amount",
    "item_rate": "Item Rate", "discount_charge": "Discount/Charge amount",
    "additional_charges": "Charges Add Up", "currency": "Currency", "uom": "Unit (UOM)",
    "gsm": "GSM", "construction": "Construction", "fabric_width": "Fabric Width", "consumption": "Consumption",
    "hs_code": "HS Code",
}
LABELS = {"PI Number": "pi_number", "Supplier Name": "supplier_name", "PI Date": "pi_date",
          "Item Description": "item_name", "Total Quantity": "item_quantity", "Total PI Amount": "total_amount",
          "Item Rate": "item_rate", "Discount / Charge": "discount_charge",
          "Charges Add Up": "additional_charges", "Currency": "currency", "UOM": "uom"}
MONEY = {"total_amount", "discount_charge"}
PER_LINE = {"item_name", "item_rate", "gsm", "construction", "fabric_width", "consumption"}   # need ``say``
UNREAD = {"", "none", "(blank)", "(none)", "(missing)", "(not read)", "(no line items read)", "per-line"}
LIMIT = 300                             # the longest remark that is sent
_LONG = 70                              # an item text is shortened to this


def plain(text: str) -> str:
    """One line, with the dashes and quotes a word processor makes turned into those of a keyboard."""
    for a, b in (("–", "-"), ("—", "-"), ("‘", "'"), ("’", "'"), ("“", '"'), ("”", '"'), ("×", "x")):
        text = (text or "").replace(a, b)
    return " ".join((text or "").split())


def typed(text: str) -> str:
    """The text as it can be typed: one line of plain keyboard characters."""
    return plain(unicodedata.normalize("NFKD", plain(text)).encode("ascii", "ignore").decode())


def money(v, currency="USD", least=2) -> str:
    """At least two decimals, more only when the figure has them (a rate of 0.0475)."""
    s = f"{float(v) + 0.0:,.4f}".rstrip("0")
    whole, _, cents = s.partition(".")
    if least == 2 and len(cents) > 2:
        s = f"{float(v):,.2f}"
        return f"{currency} {s}".strip()
    return f"{currency} {whole}.{cents.ljust(2, '0')}".strip()


def rate(v, currency="USD") -> str:
    return money(v, currency, least=4)


def quantity(v, unit=()) -> str:
    return " ".join([f"{float(v):,.4f}".rstrip("0").rstrip("."), *unit])


def item(text) -> str:
    """An item text without the empty columns of the ERP ("::N/A::"), shortened at a word."""
    parts = [p.strip() for p in typed(str(text or "")).split("::")]
    s = ", ".join(p for p in parts if p and p.upper() not in ("N/A", "NA", "-"))
    return s if len(s) <= _LONG else s[:_LONG - 3].rsplit(" ", 1)[0].rstrip(" ,;") + "..."


def _text(key, v, currency) -> str:
    """A value as it stands in the remark; '' when it was not read."""
    if isinstance(v, (list, tuple, set)):
        v = ", ".join(str(x) for x in v)
    s = typed(v.isoformat() if isinstance(v, date) else "" if v is None else str(v))
    if s.lower() in UNREAD:
        return ""
    try:
        if key in MONEY:
            return money(s.replace(",", ""), currency)
        if key == "item_quantity":
            return quantity(s.replace(",", ""))
        if key == "pi_date":
            return date.fromisoformat(s[:10]).strftime("%d-%b-%Y")
    except ValueError:
        return ""
    return item(s) if key == "supplier_name" else s


def difference(key, erp, pi, say=None, currencies=("USD", "USD")):
    """(name, ERP text, PI text, how many more lines) of one mismatched field, or None when it cannot be
    stated with both values."""
    more = 0
    if say:
        e, p, more = typed(str(say[0])), typed(str(say[1])), int(say[2]) if len(say) > 2 else 0
    elif key in PER_LINE:
        return None                     # which line differs is not known
    else:
        e, p = _text(key, erp, currencies[0]), _text(key, pi, currencies[1])
    return (NAMES.get(key, key), e, p, more) if e and p and e != p else None


def compose(differences) -> str:
    """One short remark out of what ``difference`` found, in the given order."""
    found = [d for d in differences if d]
    if not found:
        return ""
    also = lambda n: f" and {n} more line{'s' if n > 1 else ''}" if n else ""
    if len(found) == 1:
        name, e, p, more = found[0]
        return f"Please correct the {name}. ERP: {e}, PI: {p}{also(more)}."
    parts = [f"{name} (ERP: {e}, PI: {p}{also(more)})" for name, e, p, more in found]
    for keep in range(len(parts), 0, -1):
        left = len(parts) - keep
        text = "Please correct: " + "; ".join(parts[:keep]) + (f"; and {left} more field{'s' if left > 1 else ''}" if left else "") + "."
        if len(text) <= LIMIT:
            return text
    return text


def from_result(mr) -> str:
    """The remark of a fresh comparison (a MatchResult), mandatory fields first."""
    wrong = [f for f in mr.field_results if f.checked and not f.matched and not f.unclear]
    cur = next(((str(f.erp_value or "USD"), str(f.att_value or "USD")) for f in mr.field_results
                if f.field_key == "currency"), ("USD", "USD"))
    return compose(difference(f.field_key, f.erp_value, f.att_value, f.say, cur)
                   for f in sorted(wrong, key=lambda f: not f.mandatory))


def key(check: dict) -> str:
    return check.get("key") or LABELS.get(check.get("label"), "")


def read_and_wrong(checks) -> list:
    """The fields of a recorded check that differ and for which the PI does show a value."""
    return [key(c) for c in checks or [] if not c.get("ok") and not c.get("unclear") and _text("", c.get("pi"), "")]


def from_checks(checks, ignore=()) -> str:
    """The same remark out of the checks recorded with a run, without the fields that are ignored today."""
    wrong = [c for c in checks or [] if not c.get("ok") and not c.get("unclear") and key(c) not in ignore]
    cur = next(((c.get("erp") or "USD", c.get("pi") or "USD") for c in wrong if key(c) == "currency"), ("USD", "USD"))
    return compose(difference(key(c), c.get("erp"), c.get("pi"), c.get("say"), cur) for c in wrong if key(c))


ANOTHER_PI = ("The attachment looks like the document of another PI: the PI number and other main fields differ. "
              "Look at the document")
NOT_CERTAIN = "The difference could not be read for certain. Compare the two documents yourself"


def another_pi(wrong_keys) -> bool:
    """The PI number differs, and so do two or more of the other main fields."""
    return "pi_number" in wrong_keys and len(
        {"supplier_name", "pi_date", "item_name", "item_quantity", "total_amount"} & set(wrong_keys)) >= 2


def verdict(mr, doubt: str = "") -> tuple:
    """(remark, '') or ('', why a person has to look) for a fresh comparison."""
    if mr.passed:
        return "", "No difference was found, so there is nothing to correct"
    if mr.review:
        return "", "Manual Review Required: " + next((f.note for f in mr.field_results if f.unclear), "not certain")
    if another_pi([f.field_key for f in mr.mismatches if not f.unclear and _text("", f.att_value, "")]):
        return "", ANOTHER_PI
    if doubt:
        return "", doubt + ". Look at the PI before sending it back"
    text = from_result(mr)
    return (text, "") if text else ("", NOT_CERTAIN)
