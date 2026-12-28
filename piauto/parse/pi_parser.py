"""Heuristic parser: extracted text/tables -> normalized PIDocument.

Two layers:
  1. Generic header + totals + UOM extraction (works across every sample; these are the
     robust anchors the business circled in the screenshots).
  2. Supplier 'profiles' for line-item detail (rate basis + line extraction). Unknown
     suppliers fall back to a generic "trailing qty/rate/amount" line scan; whatever
     cannot be read with confidence is left blank and the engine treats it as a mismatch.
"""
from __future__ import annotations

import os
import re
from dataclasses import replace
from typing import Optional

from ..models import PIDocument, LineItem, PIType
from ..extract import router
from . import normalize as N
from . import complete
from . import erp_layout
from . import table_lines

# --- supplier registry: name hints + rate basis (units the rate is quoted per) -------
# Built-in fallback; overridden by config/suppliers.yaml when present (panel-editable).
_DEFAULT_SUPPLIER_PROFILES = [
    {"match": r"COATS",    "name": "Coats Bangladesh Ltd.",             "rate_basis": 1},
    {"match": r"YKK",      "name": "YKK Bangladesh Pte Ltd",            "rate_basis": 100},
    {"match": r"MAHEEN",   "name": "Maheen Dizayn Etiket (BD) Ltd.",    "rate_basis": 1000},
    {"match": r"ABEDIN",   "name": "Abedin Equipment Limited",          "rate_basis": 1},
    {"match": r"UNIGLORY", "name": "Uniglory Packaging Industries Ltd.", "rate_basis": 1},
]

_SUPPLIERS_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "config", "suppliers.yaml")


def load_supplier_profiles():
    """Load supplier profiles from config/suppliers.yaml, falling back to the built-ins."""
    try:
        import yaml
        with open(_SUPPLIERS_PATH, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        profs = data.get("profiles")
        if profs:
            return profs
    except Exception:
        pass
    return _DEFAULT_SUPPLIER_PROFILES


SUPPLIER_PROFILES = load_supplier_profiles()

_GRAND_TOTAL_PATS = [
    re.compile(r"(?i)grand\s*total\s*[:\-]?\s*(?:us\$|usd|\$)?\s*([\d,]+\.\d{2})(?=0?(?!\d|,\d))"),
    re.compile(r"(?i)sales\s+amount.*?(?:us\s*dollar|usd|\$)\s*([\d,]+\.\d{2})(?=0?(?!\d|,\d))"),
    re.compile(r"(?i)total\s*(?:amount|value|amt\b\.?)\s*(?:\(?\s*(?:us\$|usd|\$)\s*\)?)?\s*[:\-]?\s*"
               r"(?:us\$|usd|\$)?\s*([\d,]+\.\d{2})(?=0?(?!\d|,\d))"),
    re.compile(r"(?i)total\s*[:=\-]?\s*(?:us\$|usd|\$)\s*([\d,]+\.\d{2})(?=0?(?!\d|,\d))"),
    re.compile(r"(?i)total\s*amount\s*about\s*[:\-]?\s*(?:us\$|usd|\$)?\s*([\d,]+\.\d{2})(?=0?(?!\d|,\d))"),
    re.compile(r"(?im)^\s*total\s*\(\s*(?:us\$|usd|\$)\s*\)\s*[:\-]?\s*([\d,]+\.\d{2})(?=0?(?!\d|,\d))\s*$"),
]
_TOTAL_QTY_PATS = [
    # "Total Qty PC 132,543.00" — the UOM can sit between the caption and the number.
    re.compile(r"(?i)total\s*qty\.?\s*(?:[A-Za-z.()]{1,6}\s*)?[:\-]?\s*([\d,]+(?:\.\d+)?)"),
    re.compile(r"(?i)^total\s*[:\-]?\s*([\d,]+)\s+[\d,]+\.\d{2}\s*$", re.M),
    # "Total Quantity 26,900 Total Amount 41,691.00", "TOTAL QUANTITY ABOUT: 8,234 YD TOTAL AMOUNT ..."
    re.compile(r"(?i)total\s*quantity\s*(?:about)?\s*[:\-]?\s*([\d,]+(?:\.\d+)?)\s*(?:[A-Za-z]{2,6}\s+)?total\s*amount"),
]
# A footer row that states BOTH totals: "TOTAL: 2,115.00 $ 1,215.81" / "Total : 127 398.30".
# Which number is the quantity and which the amount is decided against the line sums.
# A quantity total printed inside a table row or beside its unit: "... Total 10370.00 (Freight 0.04/y",
# "3,134.60MTS 22,667.00PCS (U) 2,566.86", "Total: Corrugated Box 1100 & Top Bottom 0 1100 Pcs".
_QTY_TOTAL_IN_ROW = [
    re.compile(r"(?i)([\d,]+\.\d{2})\s*PCS\s*\(U\)\s+[\d,]+\.\d{2}"),
    re.compile(r"(?im)^\s*total\b.*?\b([\d,]+(?:\.\d+)?)\s*(?:pcs|cones?|yds|yards|grs|gross|mtrs|dz)\b"),
    re.compile(r"(?i)(?<![a-z])t?otal\s+([\d,]+(?:\.\d+)?)(?=\s+[(]?[A-Za-z])(?!\s*(?:ctn|carton|kg|%))"),
]
_TOTAL_ROW_PATS = [
    # "Total 860.0 cone 1,282.00"
    re.compile(r"(?im)^\s*(?:grand\s+)?total\s*[:\-]?\s*([\d,]+(?:\.\d+)?)\s*"
               r"(?:pcs?|cones?|yds?|yards?|mtrs?|kgs?|grs|gross|dz|doz|sets?|pairs?)\.?\s*"
               r"(?:us\$|usd|\$)?\s*([\d,]+\.\d{1,3})\s*$"),
    re.compile(r"(?im)^\s*(?:grand\s+)?total\s*[:\-]?\s*(?:qty\w*\s*[:\-]?\s*)?"
               r"([\d,]+(?:\.\d+)?)\s*(?:us\$|usd|\$)?\s*([\d,]+\.\d{1,3})\s*(?:us\$|usd|\$)?\s*$"),
    re.compile(r"(?i)\btotal\s*[:\-]?\s*([\d,]+(?:\.\d+)?)\s*(?:us\$|[$s]\s*us|usd|\$)\s*([\d,]+\.\d{1,3})\b"),
]

# --- PI number ---------------------------------------------------------------
# Only LABELLED numbers are trusted. A supplier PI is full of long numbers that are not the PI
# number (bank A/C, routing, BIN/VAT, TIN, ERC/IRC, the ERP's own Entry No), and the old
# "longest number wins" fallback used to pick those (a bank account, for example).
_PINO_LABEL = re.compile(
    r"(?i)(?<![A-Za-z])(?:"
    r"P\.?[^\S\n]*I\.?[^\S\n]*(?:/[^\S\n]*BILL)?[^\S\n]*(?:NO|NUMBER|NR)|"
    r"PROFORMA[^\S\n]+INVOICE(?:[^\S\n]*(?:NO|NUMBER))?|"
    r"INVOICE[^\S\n]*(?:NO|NUMBER)|"
    r"(?<![\-/])P\.?I\.?[^\S\n]*(?=[-:][^\S\n]*\d)|"          # "P.I- 26/12651J"
    r"CONTRACT[^\S\n]*(?:NO|NUMBER)"
    r")[^\S\n]*\.?[^\S\n]*[:#：]?[^\S\n]*")
# Captions that must never be read as a PI number source.
_PINO_BLACKLIST = re.compile(
    r"(?i)(a\s*/?\s*c|account|routing|swift|vat|bin|tin|erc|irc|l\s*/?\s*c\b|letter\s+of\s+credit|"
    r"bank|phone|tel|fax|mobile|challan|entry|booking|bond|licen[cs]e|ud\b|hs\s*code|"
    r"bill\s+of\s+lading|b/l|pack(?:ing)?\s+list|style|po\b|p\.o\.)\s*$")
# "This replaces PI No: ...", "Previous PI No: ...": the number of another PI
_PINO_OLD = re.compile(r"(?i)\b(?:previous|prev|old|former|earlier|replac\w*|supersed\w*|cancel\w*|instead\s+of)\b[^\n\d]{0,16}$")
# Where a PI-number value ends: a double space (next column) or the next caption.
_PINO_STOP = re.compile(
    r"(?i)\s{2,}|\s*\b(?:date|日期|pi\s*value|value|buyer|style|ref|hs\s*code|page|supplier|"
    r"source|import|entry|booking|del(?:ivery)?|pay(?:ment)?|season|merchandiser|shipped|from|"
    r"to|type|status|previous|order\s*type|maturity|qty|amount|pi\s*date|advising|bank|mer\.?\s*name)\b")
_PINO_STAR = re.compile(r"\*\s*([A-Z0-9][A-Z0-9=/\-\. ]{2,40}?)\s*\*")
_PINO_FALLBACKS = [
    re.compile(r"\b(PI\d{6,})\b"),                           # YKK PI00928806
    re.compile(r"\b(\d{3,4}/\d{2}/\d{3,4})\b"),              # Abedin 1441/26/1075
]


def _valid_pino(cand: str) -> bool:
    if not cand:
        return False
    if len(cand) < 4 or len(cand) > 40:
        return False
    if not any(c.isdigit() for c in cand):
        return False
    digits = sum(c.isdigit() for c in cand)
    # "PI#VN-NOV-26" carries only two digits; a phrase with so few ("validity is 90 days") is prose
    return digits >= 3 or (digits == 2 and len(cand) >= 8 and " " not in cand)


def _clean_pino(raw: str) -> str:
    s = re.sub(r"[^\w\s/\-=\.&#()+]", " ", str(raw or ""), flags=re.UNICODE)
    s = re.sub(r"[^\x00-\x7F]+", " ", s)          # drop CJK captions (合同号)
    s = re.sub(r"\s+", " ", s).strip(" .:-")
    return s


def _ascii_only(text: str) -> str:
    """Drop CJK/other non-ASCII so bilingual captions ("DATE日期:", "CONTRACT NO.合同号") still
    read as labels — a caption glued to a Chinese word breaks every \\b anchor."""
    return re.sub(r"[^\x00-\x7F]+", " ", str(text or ""))


def _pino_value(rest: str) -> str:
    """The PI number at the start of what follows its caption."""
    rest = _clean_pino(rest)
    stop = _PINO_STOP.search(rest)
    if stop and stop.start() > 0:
        rest = rest[:stop.start()]
    cand = _clean_pino(rest)
    if len(cand) > 40:                      # the row goes on: "FVB-2026-AC-19(REV-01) Incoterm CFR Loading Port ex China"
        words = cand.split()
        n = next((i for i, w in enumerate(words) if i and not re.search(r"\d", w)), len(words))
        cand = " ".join(words[:n]) if re.search(r"\d", words[0]) else cand
    return cand


_REF_LABEL = re.compile(r"(?i)(?<![A-Za-z])(?:P\s*/\s*I\s*(?:NO|NUMBER)|P\.?F\.?\s*INVOICE(?:\s*NO)?|(?<!OUR )(?<!YOUR )REF(?:ERENCE)?\.?(?:\s*NO)?)\s*[.:#]+\s*(\S[^\n]*)")


def pi_number_behind_ref(text: str) -> str:
    """"P/I NO.MNS 2026 ANANTA 07/8686", "PFInvoice: 6482717", "REF NO.:  2026 NOV BUY- 7640077": a caption that can
    also stand for something else, so the number is good for a match but proves no difference."""
    for m in _REF_LABEL.finditer(_ascii_only(text)):
        cand = _pino_value(re.split(r"\s{2,}|\bDATED?\b", m.group(1))[0])
        if _valid_pino(cand):
            return cand.upper()
    m = re.search(r"(?im)^\s*NO\s*[.:]+\s*(\S+)\s*$", text)      # "No:  K2612233" on a row of its own
    return m.group(1).upper() if m and _valid_pino(m.group(1)) else ""


def extract_pi_number(text: str) -> str:
    """The PI / proforma-invoice number, read only from a labelled field."""
    text = _ascii_only(text)
    for m in _PINO_LABEL.finditer(text):
        head = text[max(0, m.start() - 24):m.start()]
        if _PINO_BLACKLIST.search(head.strip()) or _PINO_OLD.search(head.split("\n")[-1]):
            continue
        cand = _pino_value(text[m.end():].split("\n", 1)[0])
        if _valid_pino(cand):
            return cand.upper()
        # A caption with no usable value (e.g. "Proforma Invoice No. | Place & Date:" printed
        # above its value row) is skipped — junk is worse than nothing, since a blank reads as
        # "not found" and sends the PI back instead of matching the wrong number.
    # Star-wrapped PI/Bill No, as the ERP preview prints it: *YPL=C=26/13722*
    for m in _PINO_STAR.finditer(text):
        cand = _clean_pino(m.group(1))
        if _valid_pino(cand):
            return cand.upper()
    for pat in _PINO_FALLBACKS:
        for m in pat.finditer(text):
            if _valid_pino(m.group(1)):
                return m.group(1).strip().upper()
    return ""


# --- PI date ------------------------------------------------------------------
# Dates are ranked by their caption: a supplier PI also carries delivery, validity, bond and
# LC dates, and the old "first date on the page" rule picked those (9-Jan-27 instead of 15-Dec-26).
_DATE_VALUE = (r"(20\d{2}[\-/\.]\d{1,2}[\-/\.]\d{1,2}|"
               r"\d{1,2}(?:st|nd|rd|th)?[\-/\. ][A-Za-z0-9]{1,9}[\-/\. ]\d{2,4}|"
               r"[A-Za-z]{3,9}(?:\s+|\s*,\s*)\d{1,2}(?:st|nd|rd|th)?\s*,?\s*\d{4})")
_DATE_LABELLED = re.compile(r"(?i)([A-Za-z/\.\s]{0,28}?)\bDATE\b\s*[^\S\n]{0,2}[^\w\n]{0,6}\s*" + _DATE_VALUE)
_DATE_REJECT = re.compile(
    r"(?i)(deliver|\breq|ship|despatch|dispatch|validity|valid|expir|maturit|bond|licen[cs]e|"
    r"lc\s*open|l/c|ud\b|last|entry|ent\b|booking|print|issue\s*of|arrival|etd|eta)")
_DATE_MADE = re.compile(r"(?i)\bdate\s*(?:ordered|entered|printed)\s*:?\s*" + _DATE_VALUE)
_DATE_PREFER = re.compile(r"(?i)(p\.?\s*i\.?|proforma|invoice|contract|order)")
_UOM_TOKENS = re.compile(
    r"(?i)\b(PCS?|PC\(S\)|PIECES?|DZN?S?|DOZ|DOZENS?|MTR?S?|MTS|YDS?|YARDS?|KGS?|CONES?|CONE\(S\)|"
    r"GRS|GROSS)\b")
# "Qty" with "(Y)" beside it or in the row under it: the quantity column is in yards.
_QTY_IN_YARDS = re.compile(r"(?i)\bq(?:uanti)?ty\b[^\n]*(?:\n[^\n]*)?\(\s*Y\s*\)")
# Lines where a UOM-looking token is really a weight/measure, not an item unit.
_UOM_CONTEXT_REJECT = re.compile(r"(?i)(net\s+weight|gross\s+weight|total\s+weight|weight\s*:|measurement|volume|cbm)")


_DATE_PI = re.compile(r"(?i)(?<![A-Za-z])p\.?\s*i\.?(?![A-Za-z])|proforma|invoice")
_DATE_CAPTION = re.compile(r"(?i)([A-Za-z/\.\s]{0,28}?)\bDATE\b[^\S\n]*[^\w\n]{0,6}[^\S\n]*(?=(\S[^\n]{0,30}))")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"


def date_captions(text: str) -> list:
    """[(kind, date or None)] of every date caption that is not one of delivery and the like: "pi", "order" or
    "date" (no more than "Date"). None: something like a date stands there and could not be read."""
    text, out = _ascii_only(text), []
    for m in _DATE_CAPTION.finditer(text):
        prefix = (m.group(1) or "").strip()
        tail = text[max(0, m.start() - 30):m.start()].split("\n")[-1] + " " + prefix
        if _DATE_REJECT.search(tail) or re.search(r"(?i)\breport\b", tail) or not re.match(rf"(?i)\d|{_MONTH}", m.group(2)):
            continue
        v = re.match(_DATE_VALUE, m.group(2))
        kind = "pi" if _DATE_PI.search(prefix or tail) else "order" if re.search(r"(?i)\border\b", prefix or tail) else "date"
        out.append((kind, N.parse_date(v.group(1)) if v else None))
    return out


def extract_pi_date(text: str):
    """PI date from the best-captioned date on the page (delivery/validity dates ignored)."""
    text = _ascii_only(text)
    best, best_score = None, -1
    for m in _DATE_LABELLED.finditer(text):
        prefix = (m.group(1) or "").strip()
        tail = text[max(0, m.start() - 30):m.start()] + " " + prefix
        if _DATE_REJECT.search(tail):
            continue
        d = N.parse_date(m.group(2))
        if not d:
            continue
        score = 4 if _DATE_PI.search(prefix or tail) else 3 if _DATE_PREFER.search(prefix or tail) else 2
        if score > best_score:
            best, best_score = d, score
    if best is None:                    # "DateOrdered: 21.12.2026 ... DateEntered ... DatePrinted": one day
        days = {N.parse_date(m.group(1)) for m in _DATE_MADE.finditer(text)}
        best = days.pop() if len(days) == 1 else None
    return best



def first_unlabelled_date(text: str):
    """The first date on a page with no date caption of its own, never one captioned as delivery,
    shipment, validity and the like: a wrong date is worse than a blank one."""
    for raw in _ascii_only(text).splitlines():
        if not _DATE_REJECT.search(raw):
            d = N.parse_date(raw)
            if d:
                return d
    return None


# --- ERP "Preview" PDF (Pridesys Synergy, Oracle-Reports layout) ----------------------
# The ERP's own PI preview has a fixed layout we can read exactly; the generic header
# scan mis-picks the *entry* date and a BDT amount, so we override those three fields
# only when this format is detected. Isolated here so nothing else (and no test) changes.
_ERP_PI_DATE = re.compile(r"(?i)\bPI\s*Date\s*:\s*(\d{1,2}[-/][A-Za-z0-9]{2,3}[-/]\d{2,4})")
_ERP_PI_NO = re.compile(r"(?i)\bPI\s*No\s*:\s*(\S.*?)\s+PI\s*Value\s*:")
_ERP_PI_VALUE = re.compile(r"(?i)\bPI\s*Value\s*:\s*([\d,]+\.\d{2})\s*\$")
_ERP_TOTAL_QTY = re.compile(r"(?i)Total:\s*([\d,]+)\s+Total:")
# Supplier name sits between "Supplier :" and the next caption ("Source"/"Import Unit").
_ERP_SUPPLIER = re.compile(r"(?i)\bSupplier\s*:\s*(.+?)\s+(?:Source|Import\s*Unit)\s*:")
_ERP_LINE = re.compile(
    r"(\d[\d,]*)\s+(PCS?|DZ|DOZ|YDS?|YARDS?|MTRS?|MTS|KGS?|CONES?|GRS?|GROSS)\s+"
    r"(\.?\d+(?:\.\d+)?)\s+([\d,]+\.\d{2})\b", re.I)


def _is_erp_preview(text: str) -> bool:
    return ("PI Value" in text and "Booking No" in text) or "GR_2351" in text


def _erp_num(s: str):
    """Robust numeric parse for the ERP layout: bare integers (24560), Indian grouping
    (3,57,453) and leading-dot rates (.0029) — all of which the shared parse_number,
    tuned for the comma+decimal attachment formats, mishandles."""
    if s is None:
        return None
    s = s.replace(",", "").strip()
    if s.startswith("."):
        s = "0" + s
    try:
        return float(s)
    except ValueError:
        return None


def _extract_erp_preview(text: str) -> dict:
    out: dict = {}
    m = _ERP_PI_DATE.search(text)
    if m:
        out["pi_date"] = N.parse_date(m.group(1))
    m = _ERP_PI_NO.search(text)
    if m:
        out["pi_number"] = re.sub(r"\s+", " ", m.group(1)).strip(" *").upper()
    m = _ERP_PI_VALUE.search(text)
    if m:
        out["total_amount"] = _erp_num(m.group(1))
        out["currency"] = "USD"   # the PI Value is shown in $ — the authoritative ERP currency
    m = _ERP_TOTAL_QTY.search(text)
    if m:
        out["total_quantity"] = _erp_num(m.group(1))
    m = _ERP_SUPPLIER.search(text)
    if m:
        out["supplier_name"] = re.sub(r"\s{2,}", " ", m.group(1).strip())
    lines = []
    for lm in _ERP_LINE.finditer(text):
        qty = _erp_num(lm.group(1))
        rate = _erp_num(lm.group(3))
        amount = _erp_num(lm.group(4))
        if qty and amount is not None:
            lines.append(LineItem(
                item_name="", description="", uom=N.normalize_uom(lm.group(2)),
                quantity=qty, unit_rate=rate, amount=amount))
    if lines:
        out["lines"] = lines
    return out


# --- "Outrankerz"-generated supplier PI template (e.g. Shenzhen Metal) -----------------
# These supplier PIs carry an "Outrankerz generated document" footer and a fixed layout.
# The generic header scan mis-reads them (grabs the VAT/BIN as the PI no., a bond-licence
# date, the wrong total), so we read the labelled fields exactly when this format shows.
# Isolated, attachment-only; nothing else (and no test fixture) carries this marker.
_OZ_PINO = re.compile(r"(?i)\bP\.?\s*I\.?\s*No\.?\s*:\s*(.+?)\s+Date\s*:")
_OZ_DATE = re.compile(r"(?i)\bDate\s*:\s*([A-Za-z]{3,}\s+\d{1,2}\s*,\s*\d{4})")
_OZ_TOTAL = re.compile(r"(?i)\bTotal\s+Amount\s*\$?\s*([\d,]+\.\d{2})")
_OZ_LINE = re.compile(
    r"(\d[\d,]*)\s+(PCS?|DZ|DOZ|YDS?|MTRS?|MTS|KGS?|CONES?|GRS?|GROSS|PRS?|SET)\s*"
    r"\$?\s*(\d[\d.]*)\s*\$?\s*([\d,]+\.\d{2})\b", re.I)


def _is_outrankerz(text: str) -> bool:
    return "Outrankerz" in text


def _extract_outrankerz(text: str) -> dict:
    out: dict = {}
    m = _OZ_PINO.search(text)
    if m:
        out["pi_number"] = m.group(1).strip()
    m = _OZ_DATE.search(text)
    if m:
        mm = re.match(r"([A-Za-z]+)\s+(\d{1,2})\s*,\s*(\d{4})", m.group(1))
        if mm:   # "December 03, 2026" -> reuse the day-month-year date parser
            out["pi_date"] = N.parse_date(f"{mm.group(2)}-{mm.group(1)[:3]}-{mm.group(3)}")
    m = _OZ_TOTAL.search(text)
    if m:
        out["total_amount"] = N.parse_money(m.group(1))
    lines = []
    for lm in _OZ_LINE.finditer(text):
        qty = _erp_num(lm.group(1))
        rate = _erp_num(lm.group(3))
        amount = _erp_num(lm.group(4))
        # qty * rate ~= amount guards against the "Total ..." summary row being re-read
        # (regex backtracking can split "725.00" into rate 7 + amount 25.00).
        if qty and amount is not None and basis_ok(qty, rate, amount, 1):
            lines.append(LineItem(
                item_name="", description="", uom=N.normalize_uom(lm.group(2)),
                quantity=qty, unit_rate=rate, amount=amount))
    if lines:
        out["lines"] = lines
    return out


def detect_supplier(text: str):
    up = text.upper()
    for prof in load_supplier_profiles():   # reload so panel edits take effect at once
        if re.search(prof["match"], up, re.I):
            return prof
    return None


def _profile_issued(prof, text: str) -> bool:
    """The profile's company is printed in the document, not just its brand in an item line."""
    return bool(prof) and N.supplier_in_text(prof.get("name", ""), text)


def _first(patterns, text) -> Optional[str]:
    for pat in patterns:
        m = pat.search(text)
        if m:
            return m.group(1).strip()
    return None


# --- supplier (the PI's ISSUER, never the buyer) -------------------------------
# A supplier PI names Ananta too — as "To,", "BUYER", "Import Unit", "Delivery Place" — and the
# old "first company-looking line" rule returned ANANTA JEANSWEAR LTD. as the supplier. The
# issuer is taken from the signature block / beneficiary line / letterhead, with the buyer's own
# group names excluded.
_COMPANY_SUFFIX = re.compile(
    r"(?i)\b(ltd|limited|pte|inc|plc|industries|industry|corporation|corp|company|co\.?\s*ltd|"
    r"packtrims|packaging|enterprise|trading|mills?|textiles?|group)\b")
_ISSUER_PATS = [
    # Signature block: "For-YOUNGSHINE PACKTRIMS LIMITED" / "For: XYZ Ltd."
    re.compile(r"(?im)^\s*(?:for|for\s*[-:]|on\s+behalf\s+of)\s*[-:]?\s*([A-Z0-9][^\n]{3,70})$"),
    # "Name of Beneficiary's: WEIXING INDUSTRIAL (BANGLADESH) CO. LTD"
    re.compile(r"(?i)name\s+of\s+beneficiary'?s?\s*[:：]\s*([^\n]{3,70})"),
    re.compile(r"(?i)\bbeneficiary\s*(?:name)?\s*[:：]\s*([^\n]{3,70})"),
    re.compile(r"(?i)\b(?:supplier|the\s+seller)\s*[:：]\s*([^\n]{3,70})"),
    re.compile(r"(?i)\bin\s+favou?r\s+of\s*:?[^\S\n]*\n?\s*([^\n]{3,110})"),
]
_NOT_ISSUER = re.compile(r"(?i)\bbank(?:ing)?\b|\bHSBC\b|\bswift\b")
_BUYER_CONTEXT = re.compile(
    r"(?i)(^|\b)(to|buyer|consignee|applicant|import\s*unit|delivery\s*place|bill\s*to|ship\s*to|"
    r"messrs|m/s)\b")
_OWN_COMPANY_DEFAULT = ["ANANTA"]
_CHECKLIST_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "config", "checklist.yaml")


def load_own_companies() -> list:
    """Name fragments of the buyer's own group — never a supplier (config: own_company_names)."""
    try:
        import yaml
        with open(_CHECKLIST_PATH, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        names = data.get("own_company_names")
        if names:
            return [str(n).upper() for n in names]
    except Exception:
        pass
    return list(_OWN_COMPANY_DEFAULT)


def is_own_company(name: str, own=None) -> bool:
    up = (name or "").upper()
    return any(o and o in up for o in (own if own is not None else load_own_companies()))


# A captioned value runs until the NEXT caption on the same line ("Supplier : X Source : Y").
_CAPTION_STOP = re.compile(
    r"(?i)\s+(?:source|import\s*unit|address|tel|phone|mobile|e-?mail|fax|attn|vendor|"
    r"supplier\s*code|account|bank|swift|routing|date|entry|booking)\s*[:：]")


def _cut_at_caption(s: str) -> str:
    m = _CAPTION_STOP.search(str(s or ""))
    return s[:m.start()] if m else s


def _clean_company(s: str) -> str:
    s = _cut_at_caption(str(s or "").strip()).split(" | ")[0]
    s = re.split(r"(?i)[,.]?\s+plot\s*(?:#|no)", s)[0]
    s = re.sub(r"(?i)^\s*(?:for|m/s|messrs)\s*[-:.]?\s*", "", s.strip())
    s = re.sub(r"(?i)\b(signature|seal|authorised|authorized|stamp)\b", " ", s)
    s = re.sub(r"[^\x00-\x7F]+", " ", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip(" ,:-.")


def issuer_part(text: str) -> str:
    """Where a PI names who issued it: the letterhead, the signature, the beneficiary. Not the item rows or the bank."""
    rows = [l.strip() for l in str(text or "").splitlines() if l.strip()]
    first = next((i for i, r in enumerate(rows) if re.search(r"\d\.\d{2}(?!\d)", r)), len(rows))      # the first item
    part = [r for r in rows[:min(first, 8)] if not _BUYER_CONTEXT.search(r) and not _NOT_ISSUER.search(r)]
    part += [m.group(1) for pat in _ISSUER_PATS for m in pat.finditer(str(text or "")) if not _NOT_ISSUER.search(m.group(1))]
    return "\n".join(part)


def extract_supplier_name(text: str, own=None) -> str:
    """Name of the company that ISSUED this PI (the supplier), or ""."""
    own = own if own is not None else load_own_companies()
    for pat in _ISSUER_PATS:
        for m in pat.finditer(text):
            cand = _clean_company(m.group(1))
            if (len(cand) >= 4 and _COMPANY_SUFFIX.search(cand) and not is_own_company(cand, own)
                    and not _NOT_ISSUER.search(cand)):
                return cand
    # Letterhead: a company line at the very top that is not the buyer.
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    for i, line in enumerate(lines[:12]):
        cand = _clean_company(line)
        if len(cand) > 70 or not _COMPANY_SUFFIX.search(cand):
            continue
        if is_own_company(cand, own) or _NOT_ISSUER.search(cand):
            continue
        if _BUYER_CONTEXT.search(cand) or (i and _BUYER_CONTEXT.search(lines[i - 1])):
            continue
        return cand
    # Last resort: any non-buyer company line in the document (e.g. a footer).
    for line in lines:
        cand = _clean_company(line)
        if (4 <= len(cand) <= 70 and _COMPANY_SUFFIX.search(cand)
                and not is_own_company(cand, own) and not _NOT_ISSUER.search(cand)
                and not _BUYER_CONTEXT.search(cand)):
            return cand
    return ""


# --- generic line extraction: rows ending in  <qty> [uom] <rate> [uom] <amount> ------
# Supplier PIs print this tail in many shapes:
#   "285 Pcs $ 1.46200 $ 416.670"      (currency symbols, 5-decimal rate, 3-decimal amount)
#   "60,000 Pcs. 0.215 Pc. 12,900.00"  (unit after both numbers)
#   "1 GROSS 5.76 5.76 MWR2612-432A"   (a trailing reference code)
# A row only becomes a line item when qty x rate reconciles to the amount (``basis_ok``), so a
# loose pattern cannot invent lines out of unrelated numbers.
_UOM_WORD = (r"(?:PCS?|PC\(S\)|PIECES?|DZN?S?|DOZ(?:ENS?)?|YDS?|YARDS?|MTRS?|MTS?|METERS?|KGS?|"
             r"CONES?|CON|GRS|GROSS|SETS?|PRS?|PAIRS?|UNITS?)")
_CUR = r"(?:US\s*\$|\$\s*US|USD|\$|৳)"
_NUMBER = r"\d[\d,]*(?:\.\d+)?|\.\d+"
_LINE_TAILS = [
    re.compile(
        r"(?P<qty>" + _NUMBER + r")\s*(?P<uom>" + _UOM_WORD + r")?\.?\s*"
        r"(?:" + _CUR + r")?\s*(?P<rate>" + _NUMBER + r")\s*"
        r"(?:/\s*[A-Za-z.()]{1,6})?\s*(?:(?P<per>\d{1,4})\s+" + _UOM_WORD + r"\s+|[A-Za-z.()]{1,6}\s+)?"
        r"(?:" + _CUR + r")?\s*(?P<amount>" + _NUMBER + r")\s*(?:" + _CUR + r")?"
        r"(?:\s+(?:[A-Z0-9][A-Z0-9\-_/]{3,}|\d{4}\.\d{2}\.\d{2,4}))?\s*$", re.I),
]
_ROW_SKIP = re.compile(
    r"(?i)grand\s*total|^\s*total\b|\btotal\s*[:\-]|amount\s+in\s+words|in\s+words|say\s*:|sub\s*total|"
    r"weight\s*:|net\s+weight|gross\s+weight|account|routing|swift|vat|bin\s*no|tin\s*no|"
    r"terms|condition|signature|page\s+\d+\s+of")
_SL_PREFIX = re.compile(r"^\s*\d{1,3}\s*[.)\-]?\s+")


def _clean_row_desc(s: str) -> str:
    s = _SL_PREFIX.sub("", s)
    s = re.sub(r"[^\x00-\x7F]+", " ", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip(" .,-:|")


_PIECES = {"PCS": 1, "DZ": 12, "GRS": 144}
_QTY_AT_END = re.compile(r"(?i)\s+([\d,]+(?:\.\d+)?)\s*(" + _UOM_WORD + r")\.?$")


def _drop_same_quantity(desc: str, qty: float, uom: str) -> str:
    """"Caution tag 31000.00 Pcs" before "2583.33 Dzn": the same goods counted in another unit are not
    part of the item's name. Kept when the two do not agree."""
    m = _QTY_AT_END.search(desc)
    other = N.normalize_uom(m.group(2)) if m else ""
    if other == uom or other not in _PIECES or uom not in _PIECES:
        return desc
    a, b = N.parse_number(m.group(1)) * _PIECES[other], qty * _PIECES[uom]
    return desc[:m.start()].strip() if abs(a - b) <= max(_PIECES[uom], _PIECES[other]) * 0.01 else desc


def _extract_lines_generic(text: str, uom_default: str, rate_basis: int):
    lines = []
    for raw in text.splitlines():
        s = re.sub(r"(?<=\s)(\d) (\.\d{3,})(?=\s)", r"\1\2", raw.strip())       # "1 .54985" is one number
        if not s or _ROW_SKIP.search(s):
            continue
        m = None
        for pat in _LINE_TAILS:
            m = pat.search(s)
            if m:
                break
        if not m:
            continue
        qty = N.parse_number(m.group("qty"))
        rate = N.parse_number(m.group("rate"))
        amount = N.parse_number(m.group("amount"))
        if qty is None or amount is None or rate is None:
            continue
        # sanity: qty * (rate/basis) ~= amount  (guards against grabbing 3 unrelated numbers)
        basis = rate_basis
        if m.group("per"):                        # "0.98 1 cone": the price unit is printed
            basis = int(m.group("per")) or rate_basis
        if not basis_ok(qty, rate, amount, basis):
            continue
        desc = _clean_row_desc(s[:m.start()])
        um = m.group("uom") or ""
        if not um:
            hit = _UOM_TOKENS.search(s)
            um = hit.group(1) if hit else ""
        desc = _drop_same_quantity(desc, qty, N.normalize_uom(um))
        lines.append(LineItem(
            item_name=desc[:60], description=desc,
            uom=N.normalize_uom(um) if um else uom_default,
            quantity=qty, unit_rate=N.rate_per_unit(rate, basis), amount=amount))
    return lines or _lines_per_thousand(text, uom_default) or _lines_priced_apart(text) or _lines_without_amounts(text)


_CURS = r"(?:US\s*\$|\$\s*US|USD|\$)"
_ROW_QTY_FIRST = re.compile(r"(?i)^\W*([\d,]+(?:\.\d+)?)\s*(" + _UOM_WORD + r")\b(.{0,60}?)" + _CURS +
                            r"\s*([\d,]+\.\d+)\s*" + _CURS + r"\s*=?\s*([\d,]+\.\d{2})\W*$")
_ROW_NO_AMOUNT = re.compile(r"(?i)\s(\d{1,3}(?:[.,]\d{3})+|\d{1,6})\s*(" + _UOM_WORD + r")\s+(\d+\.\d{2,4})\s*" + _CURS + r"(?=\s|$)")


def _lines_priced_apart(text: str):
    """"31,500 YDS BLACK COLOR USD 0.880 USD 27,720.00": the quantity stands before the description.
    Used only when every such row works out and together they give a total printed on its own."""
    lines = []
    for raw in text.splitlines():
        m = _ROW_QTY_FIRST.search(raw)
        if not m:
            continue
        qty, rate, amount = (N.parse_number(m.group(i)) for i in (1, 4, 5))
        if not basis_ok(qty, rate, amount, 1):
            return []
        desc = _clean_row_desc(m.group(3))
        lines.append(LineItem(item_name=desc[:60], description=desc, uom=N.normalize_uom(m.group(2)),
                              quantity=qty, unit_rate=rate, amount=amount))
    printed = {N.parse_number(x) for x in re.findall(r"(?im)^\W*" + _CURS + r"\s*=?\s*([\d,]+\.\d{2})\W*$", text)}
    return lines if lines and round(sum(l.amount for l in lines), 2) in printed else []


def _lines_without_amounts(text: str):
    """Rows with a quantity and a price but no amount ("1.923 YD 3.0200 USD", a dot for thousands).
    Used only when they add up exactly to both the printed total quantity and the printed total."""
    rows = [m for m in map(_ROW_NO_AMOUNT.search, text.splitlines()) if m]
    qtys = [float(re.sub("[.,]", "", m.group(1))) for m in rows]
    tq, ta = _first(_TOTAL_QTY_PATS, text), _first(_GRAND_TOTAL_PATS, text)
    amounts = [round(q * float(m.group(3)), 2) for q, m in zip(qtys, rows)]
    if not (rows and tq and ta) or abs(sum(qtys) - N.parse_number(tq)) > 0.01 or \
            abs(sum(amounts) - N.parse_number(ta)) > 0.05:
        return []
    return [LineItem(item_name=(d := _clean_row_desc(m.string[:m.start()]))[:60], description=d,
                     uom=N.normalize_uom(m.group(2)), quantity=q, unit_rate=float(m.group(3)), amount=a)
            for m, q, a in zip(rows, qtys, amounts)]


_PACKED_ROW = re.compile(r"(?i)=\s*([\d,]+)\s*(PCS?|SETS?|PRS?)\s+([\d,]+\.\d+)\s*(?:USD|US\$|\$)\s*/\s*([\d,]+\.\d{2})\s*$")


def _lines_per_thousand(text: str, uom_default: str):
    """"10 AC19C1185 18BAGx200Pcs=3,600Pcs 6.20USD/ 22.32" with "1,000Pcs", the price unit, on the
    next line. A row counts only when quantity x price gives its own amount."""
    rows, lines = text.splitlines(), []
    for i, raw in enumerate(rows):
        m = _PACKED_ROW.search(raw)
        per = m and re.search(r"(?i)\b([\d,]+)\s*(?:PCS?|SETS?|PRS?)\s*$", rows[i + 1] if i + 1 < len(rows) else "")
        if not per:
            continue
        qty, rate, amount, basis = (N.parse_number(x) for x in (m.group(1), m.group(3), m.group(4), per.group(1)))
        if basis and basis_ok(qty, rate, amount, basis):
            desc = _clean_row_desc(raw[:m.start()])
            lines.append(LineItem(item_name=desc[:60], description=desc, uom=N.normalize_uom(m.group(2)),
                                  quantity=qty, unit_rate=N.rate_per_unit(rate, basis), amount=amount))
    return lines


def _extract_total_row(text: str):
    """The footer row that states total quantity AND total amount. Returns (qty, amount)."""
    for pat in _TOTAL_ROW_PATS:
        for m in pat.finditer(text):
            a = N.parse_number(m.group(1))
            b = N.parse_number(m.group(2))
            if a is None or b is None:
                continue
            return a, b
    return None, None


def basis_ok(qty, rate, amount, basis, rel=0.03) -> bool:
    # A priced line must have a real quantity, rate and amount: a row whose rate or amount is
    # zero reconciles trivially (0 x 0 = 0) and used to pull header text in as a line item.
    if not qty or not rate or not amount:
        return False
    expected = qty * (rate / basis)
    return abs(expected - amount) / max(abs(amount), 0.01) <= rel


# "Prym Fashion" proforma invoices have three quirks the generic reader cannot handle:
#   1. European number format — "2.800" means 2,800 (the dot groups thousands, not a decimal).
#   2. A price-basis column — "119.37 1 TH" is 119.37 per 1,000; "15.00 1 PC" is 15.00 per piece.
#   3. The article/description is on one line and the figures on the NEXT line.
# The buttons are billed as the components of an assembled set (cap+socket+stud+eyelet of a snap
# button are each 2,800 for 2,800 sets), so those component quantities REPEAT rather than add;
# dies and moulds are discrete tools, so their quantities add up. This is exactly how the ERP
# aggregates them, so the total quantity reconciles (2,800 + 3,900 + 8 + 4 = 6,712) and the amounts
# sum to the stated grand total. Isolated behind _is_prym so no other supplier is affected.
_PRYM_NUM = re.compile(r"(?m)^\s*(\d{6,8})\s*/\s*(\d{1,2}\.\d{1,2}\.\d{4})\b")
_PRYM_ROW = re.compile(r"(?m)^\s*(\d{1,3}(?:\.\d{3})+|\d{1,7})\s+(\d+\.\d{2,4})\s+"
                       r"(\d{1,3})\s+(TH|PC|PCS|PR|PRS|SET)\s+([\d,]+\.\d{2})\s*$")
_PRYM_TOTAL = re.compile(r"(?i)\bTotal\s+Amount\s+(?:USD|US\s*\$|\$)?\s*([\d,]+\.\d{2})")
_PRYM_SKIP_DESC = re.compile(r"(?i)^(country of origin|value of goods|total amount|page|currency|"
                             r"bangladesh|dhaka|savar|account|banker|swift|tel|fax|www|incoterms|"
                             r"port of|terms of|shipping|contact|please|we deliver|your)")


def _is_prym(text: str) -> bool:
    return bool(re.search(r"(?i)\bprym\s+fashion\b", text or ""))


def _prym_qty(raw: str) -> float:
    """European integer: "2.800"/"3.900" -> 2800/3900; a bare "2" stays 2."""
    return float(raw.replace(".", "").replace(",", ""))


def _extract_prym(text: str) -> dict:
    out: dict = {}
    m = _PRYM_NUM.search(text)
    if m:
        out["pi_number"] = m.group(1)
        d = N.parse_date(m.group(2))
        if d:
            out["pi_date"] = d
    mt = _PRYM_TOTAL.search(text)
    if mt:
        out["total_amount"] = N.parse_number(mt.group(1))

    lines, bases, last_desc = [], [], ""
    for raw in text.splitlines():
        rm = _PRYM_ROW.match(raw)
        if not rm:
            s = raw.strip()
            if s and re.search(r"[A-Za-z]", s) and not _PRYM_SKIP_DESC.match(s):
                last_desc = s                     # pending article/description for the next figures row
            continue
        qty = _prym_qty(rm.group(1))
        price, per, unit, amount = (float(rm.group(2)), int(rm.group(3)) or 1,
                                    rm.group(4).upper(), N.parse_number(rm.group(5)))
        basis = per * (1000 if unit == "TH" else 1)
        if not (qty and price and amount) or abs(qty * price / basis - amount) > max(0.05, 0.006 * amount):
            last_desc = ""                        # three numbers that do not work out are not a line
            continue
        desc = _clean_row_desc(last_desc)
        # "TH"/"PC" is the PRICE basis, not the order unit: these goods are counted in sets, as the
        # ERP lists them. Reading "PC" as the item UOM would wrongly flag a UOM mismatch.
        lines.append(LineItem(item_name=desc[:60], description=desc, uom="SET",
                              quantity=qty, unit_rate=N.rate_per_unit(price, basis), amount=amount))
        bases.append("TH" if unit == "TH" else "PC")
        last_desc = ""
    if lines:
        out["lines"] = lines
        # Total quantity the ERP way: set components (billed per TH) that share a quantity are counted
        # once per set; discrete tools (billed per PC) add up.
        total, prev = 0.0, None
        for l, b in zip(lines, bases):
            if b == "TH":
                if l.quantity != prev:
                    total += l.quantity
                prev = l.quantity
            else:
                total += l.quantity
                prev = None
        out["total_quantity"] = total
    return out


def parse_text(text: str, source: str = "attachment", source_path: str = "",
               pi_type: PIType = PIType.ACCESSORIES, warnings=None) -> PIDocument:
    warnings = list(warnings or [])
    doc = PIDocument(source=source, source_path=source_path, pi_type=pi_type, raw_text=text)

    prof = detect_supplier(text)
    if source == "attachment" and prof and not _profile_issued(prof, text):
        prof = None
    rate_basis = prof["rate_basis"] if prof else 1

    # supplier name — the issuer of this PI, never the buyer (Ananta appears on both sides)
    doc.supplier_name = (prof["name"] if prof else "") or extract_supplier_name(text)
    if not doc.supplier_name:
        warnings.append("supplier name not found")

    # PI number — labelled fields only (a bank A/C or BIN is never a PI number)
    doc.pi_number = extract_pi_number(text)
    if not doc.pi_number and source == "attachment":
        doc.pi_number = pi_number_behind_ref(text)
        doc.number_guess = bool(doc.pi_number)
    if not doc.pi_number:
        warnings.append("PI number not found")

    # PI date — the best-captioned date (delivery / validity dates are not the PI date)
    doc.pi_date = extract_pi_date(text)
    if not doc.pi_date:
        doc.pi_date = first_unlabelled_date(text)
        if doc.pi_date:
            warnings.append("PI date read from an unlabelled date — verify")
    if not doc.pi_date:
        warnings.append("PI date not found")

    # UOMs present (a "KG" in a net-weight line is not an item unit)
    uom_tokens = set()
    for raw in text.splitlines():
        if _UOM_CONTEXT_REJECT.search(raw):
            continue
        uom_tokens |= {N.normalize_uom(u) for u in _UOM_TOKENS.findall(raw)}
    if not uom_tokens - {""} and _QTY_IN_YARDS.search(text):
        uom_tokens = {"YDS"}
    doc.uoms = sorted(uom_tokens - {""})

    # grand total (labelled)
    gt = _first(_GRAND_TOTAL_PATS, text)
    doc.total_amount = N.parse_money(gt) if gt else None

    # total qty (labelled)
    tq = _first(_TOTAL_QTY_PATS, text)
    doc.total_quantity = N.parse_number(tq) if tq else None

    # currency + HS/tariff codes (best-effort; blank when not present).
    # The ERP preview mixes the USD PI Value with BDT equivalents, so a whole-doc scan mis-reads
    # it as BDT. The ERP's authoritative currency comes from the PI Value ($), set in the ERP
    # override block below; here we leave ERP blank (engine defaults blank -> USD).
    doc.currency = "" if source == "erp" else N.detect_currency(text)
    doc.hs_codes = N.extract_hs_codes(text)

    # line items
    # only a document that uses one unit throughout says what an unlabelled quantity is in
    uom_default = doc.uoms[0] if len(doc.uoms) == 1 else ""
    doc.lines = _extract_lines_generic(text, uom_default, rate_basis)
    line_qty = sum(l.quantity for l in doc.lines if l.quantity is not None) or None
    line_amt = sum(l.amount for l in doc.lines if l.amount is not None) or None

    # The footer row states both totals ("TOTAL: 2,115.00 $ 1,215.81"). Decide which number is
    # the quantity and which the amount against the line sums — never by position alone.
    row_a, row_b = _extract_total_row(text)
    if row_a is not None and row_b is not None:
        pairs = [(row_a, row_b), (row_b, row_a)]
        best = pairs[0]
        if line_qty is not None or line_amt is not None:
            def _fit(q, a):
                d = 0.0
                if line_qty:
                    d += abs(q - line_qty) / max(line_qty, 1)
                if line_amt:
                    d += abs(a - line_amt) / max(line_amt, 1)
                return d
            best = min(pairs, key=lambda p: _fit(*p))
        if doc.total_quantity is None:
            doc.total_quantity = best[0]
        if doc.total_amount is None:
            doc.total_amount = best[1]

    # The total restated in words picks the right figure when several were read, and stands in when
    # none was. It never replaces a printed figure: words are often cut short or misprinted
    # ("... AND FIFTY CELNTS"), so a disagreement is reported instead.
    words_amt, printed = N.parse_amount_words(text), doc.total_amount
    if words_amt is not None:
        figures = [c for c in (doc.total_amount, row_b, row_a, line_amt) if c is not None]
        near = [c for c in figures if abs(c - words_amt) <= 0.05]
        if near:
            doc.total_amount = near[0]
        elif doc.total_amount is None:
            doc.total_amount = words_amt
            warnings.append("grand total taken from the amount stated in words")
        elif int(doc.total_amount) != int(words_amt):
            warnings.append(f"amount in words reads {words_amt}, the printed total is {doc.total_amount}")
        # the PI contradicts itself: whoever is right, this total is not certain
        if printed is not None and words_amt is not None and (abs(printed - (doc.total_amount or 0)) > 0.05
                                                              or int(printed) != int(words_amt)):
            doc.amount_conflict = f"the PI prints the total {printed:,.2f}, but its amount in words says {words_amt:,.2f}"

    if doc.total_quantity is None:
        for pat in _QTY_TOTAL_IN_ROW:
            m = pat.search(text)
            if m:
                doc.total_quantity = N.parse_number(m.group(1))
                break

    # derive totals from lines when still missing
    if doc.total_amount is None and line_amt:
        doc.total_amount = round(line_amt, 2)
        warnings.append("grand total derived from line items")
    if doc.total_quantity is None and line_qty:
        # Only when every line was read, which shows in the amounts adding up to the printed total.
        # A sum of the lines that happened to be readable is not the PI's quantity.
        gap = (doc.total_amount or 0) - (line_amt or 0)
        if doc.total_amount is not None and line_amt and (
                abs(gap) <= max(0.05, 0.0005 * line_amt) or _charge_printed(text, gap, len(doc.lines))):
            doc.total_quantity = line_qty
            warnings.append("total quantity derived from line items")
    if doc.total_amount is None:
        warnings.append("grand total not found")
    if doc.total_quantity is None:
        warnings.append("total quantity not found")

    # discount / additional charge (0 unless stated)
    mch = re.search(r"(?i)(?:additional\s+charge|discount|freight\s+charges?)\s*[:\-]?\s*([\d,]+\.\d{2})", text)
    doc.discount_charge = N.parse_money(mch.group(1)) if mch else 0.0

    # ERP Preview layout: override the few fields the generic scan gets wrong
    if source == "erp" and _is_erp_preview(text):
        ev = _extract_erp_preview(text)
        if ev.get("pi_date"):
            doc.pi_date = ev["pi_date"]
        if ev.get("total_amount") is not None:
            doc.total_amount = ev["total_amount"]
        if ev.get("currency"):
            doc.currency = ev["currency"]
        if ev.get("pi_number"):
            doc.pi_number = ev["pi_number"]
        # The ERP names the supplier in its own field. A brand mentioned in an item description
        # ("ZIPPER YKK Logo") must never replace it.
        if ev.get("supplier_name"):
            doc.supplier_name = ev["supplier_name"]
        if ev.get("lines"):
            doc.lines = ev["lines"]
            # The UOMs on this screen ("DZ Cons" header, etc.) mislead the generic token
            # scan; the real item UOMs are the ones on the extracted lines.
            lu = sorted({l.uom for l in doc.lines if l.uom})
            if lu:
                doc.uoms = lu
            # The labeled "Total:" is the garment-qty column; the PI item quantity is the
            # sum of the Item-Qty line column (this is what the supplier invoice totals to).
            qsum = sum(l.quantity for l in doc.lines if l.quantity is not None)
            if qsum:
                doc.total_quantity = qsum
        elif ev.get("total_quantity") is not None:
            doc.total_quantity = ev["total_quantity"]

    # "Outrankerz"-generated supplier attachment: read the labelled fields exactly
    if source == "attachment" and _is_outrankerz(text):
        ov = _extract_outrankerz(text)
        if ov.get("pi_number"):
            doc.pi_number = ov["pi_number"]
        if ov.get("pi_date"):
            doc.pi_date = ov["pi_date"]
        if ov.get("total_amount") is not None:
            doc.total_amount = ov["total_amount"]
        if ov.get("lines"):
            doc.lines = ov["lines"]
            lu = sorted({l.uom for l in doc.lines if l.uom})
            if lu:
                doc.uoms = lu
            qsum = sum(l.quantity for l in doc.lines if l.quantity is not None)
            if qsum:
                doc.total_quantity = qsum

    # "Prym Fashion" supplier attachment: European numbers, a per-TH/per-PC price basis, and
    # figures on the line below the article — read exactly, and reconcile the set components.
    if source == "attachment" and _is_prym(text):
        pv = _extract_prym(text)
        if pv.get("pi_number"):
            doc.pi_number = pv["pi_number"]
        if pv.get("pi_date"):
            doc.pi_date = pv["pi_date"]
        if pv.get("total_amount") is not None:
            doc.total_amount = pv["total_amount"]
        if pv.get("lines"):
            doc.lines = pv["lines"]
            doc.uoms = ["SET"]                     # the basis column ("1 PC"/"1 TH") is not the item unit
        if pv.get("total_quantity") is not None:
            doc.total_quantity = pv["total_quantity"]
        for w in ("PI number not found", "total quantity not found",
                  "PI date read from an unlabelled date — verify"):
            if w in warnings:
                warnings.remove(w)

    if source == "attachment":
        _drop_included_freight(doc)

    # confidence
    doc.confidence = _confidence(doc)
    doc.warnings = warnings
    return doc


_CHARGE_LINE = re.compile(r"(?i)\b(?:discount|freight|charges?|adjustment|surcharge)\b")


def _charge_printed(text: str, amount: float, n_lines: int = 0) -> Optional[float]:
    """The figure printed on a line that names a charge or discount, when it is this amount; else
    None. Each of ``n_lines`` line amounts is rounded to a cent, so their sum can be half a cent per
    line away from the supplier's own subtotal (103.33 + 103.33 against 206.67)."""
    if abs(amount) < 0.01:
        return None
    slack = 0.005 + min(0.005 * n_lines, 0.05)
    found = [float(m.group(0).replace(",", "")) for raw in str(text or "").splitlines() if _CHARGE_LINE.search(raw)
             for m in re.finditer(r"\d[\d,]*(?:\.\d+)?", raw)]
    near = [v for v in found if v and abs(v - abs(amount)) < slack]
    return min(near, key=lambda v: abs(v - abs(amount))) if near else None


def _stated_charge(doc: PIDocument) -> float:
    """The charge (+) or discount (-) that takes the line amounts to the stated total, returned only
    when the document prints that exact figure on a line that names a charge or discount."""
    amts = [l.amount for l in doc.lines]
    if not amts or None in amts or doc.total_amount is None:
        return 0.0
    diff = round(doc.total_amount - sum(amts), 2)
    if abs(diff) < 0.01:
        return 0.0
    printed = _charge_printed(doc.raw_text, diff, len(amts))
    return 0.0 if printed is None else (printed if diff > 0 else -printed)


_FREIGHT_TERMS = re.compile(r"(?i)\b(?:CNF|C\s?&\s?F|CFR|CIF|CPT|CIP)\b")


def _drop_included_freight(doc: PIDocument) -> None:
    """Freight printed for information is not a charge on top of the PI. Under CNF, CFR, CIF, CPT and
    CIP the price already includes it, and some suppliers print how much of the price it is
    ("Freight charge: 336" under a total that is exactly quantity x rate).

    Everything has to say so: the lines add up to the total, the terms include freight, the figure is
    named as freight and nothing else, and no total with the freight added or taken off is printed.
    Otherwise the charge stays and is compared with the ERP."""
    charge, amts, total = doc.discount_charge, [l.amount for l in doc.lines], doc.total_amount
    if not charge or not amts or None in amts or total is None or abs(sum(amts) - total) > 0.05:
        return
    text = str(doc.raw_text or "")
    if not _FREIGHT_TERMS.search(text):
        return
    figures = lambda s: [float(m.replace(",", "")) for m in re.findall(r"\d[\d,]*(?:\.\d+)?", s)]
    named = [raw for raw in text.splitlines() if _CHARGE_LINE.search(raw)
             and any(abs(v - abs(charge)) < 0.005 for v in figures(raw))]
    if not named or any(not re.search(r"(?i)\bfreight\b", raw)
                        or re.search(r"(?i)\b(?:discount|adjustment|surcharge|additional|extra|add|plus)\b", raw)
                        for raw in named):
        return
    if any(abs(v - t) <= 0.05 for v in figures(text) for t in (total + abs(charge), total - abs(charge))):
        return
    doc.discount_charge = 0.0
    doc.charge_note = f"Freight {abs(charge):,.2f} is printed for information; the price already includes it."


_SCAN_FIELDS = ("pi_number", "pi_date", "total_quantity", "total_amount")


def _settle(values):
    """(value, sure): what the readings of a scan agree on. A figure read once stands; two different
    figures cancel out unless a third reading sides with one of them."""
    seen = [v for v in values if v not in (None, "")]
    if not seen:
        return None, False
    best = max(seen, key=seen.count)
    if seen.count(best) == len(seen):
        return best, len(seen) == len(values)
    return (best, True) if seen.count(best) * 2 > len(seen) else (None, False)


def _reconciles(doc: PIDocument) -> bool:
    amts, qtys = [l.amount for l in doc.lines], [l.quantity for l in doc.lines]
    if not doc.lines or None in amts or None in qtys or None in (doc.total_amount, doc.total_quantity):
        return False
    gap = doc.total_amount - sum(amts)
    return abs(sum(qtys) - doc.total_quantity) < 0.5 and (
        abs(gap) <= 0.05 or _charge_printed(doc.raw_text, gap, len(amts)) is not None)


def parse_scan(ex: dict, path: str, pi_type: PIType, warnings: list) -> PIDocument:
    """Read a scan from two independent OCR readings (and a third when they leave a doubt). A value
    they disagree on is left blank, which can only send the PI back, never pass it."""
    def read(text):
        d = parse_text(text, source="attachment", source_path=path, pi_type=pi_type)
        if not d.discount_charge:
            d.discount_charge = _stated_charge(d)
        return d
    texts = list(ex["readings"])
    docs = [read(t) for t in texts]
    settled = {f: _settle([getattr(d, f) for d in docs]) for f in _SCAN_FIELDS}
    if any(v in (None, "") or not sure for v, sure in settled.values()):
        try:
            from ..extract import ocr
            texts.append(ocr.third_reading(ex.get("scan")))
            docs.append(read(texts[-1]))
            settled = {f: _settle([getattr(d, f) for d in docs]) for f in _SCAN_FIELDS}
        except Exception as e:  # noqa: BLE001 - the first two readings still stand
            warnings.append(f"third OCR reading failed ({type(e).__name__})")
    base = settle_readings(docs, settled, warnings)
    base.warnings = warnings + [w for w in base.warnings if "not found" not in w]
    base.scan = ex.get("scan")
    return base


def _pooled_rows(docs: list, total, charge) -> list:
    """The rows of all readings together, when no single reading has every row. Only rows that work out by
    themselves (quantity x rate = amount) count, and only a set that adds up to the printed total is used."""
    found: dict = {}
    for d in docs:
        mine: dict = {}
        for i, l in enumerate(d.lines):
            if None in (l.quantity, l.unit_rate, l.amount) or not l.amount or abs(l.quantity * l.unit_rate - l.amount) > max(0.05, 0.01 * l.amount):
                continue
            key = (round(l.quantity, 2), round(l.amount, 2))
            mine[key] = n = mine.get(key, 0) + 1                # the same row can be ordered twice
            at = found.setdefault((key, n), {"line": l, "seen": 0, "place": i})
            at["seen"] += 1
            if len(l.description or "") > len(at["line"].description or ""):
                at["line"] = l
    rows = sorted(found.values(), key=lambda f: f["place"])
    for least in (1, 2):                                        # a row that only one reading shows may be a misreading
        lines = [f["line"] for f in rows if f["seen"] >= least]
        if lines and complete.adds_up(lines, total, charge):
            return lines
    return []


def settle_readings(docs: list, settled: dict = None, warnings: list = None) -> PIDocument:
    """One document from the parsed readings of a scan: each value as most of them have it."""
    settled = settled or {f: _settle([getattr(d, f) for d in docs]) for f in _SCAN_FIELDS}
    warnings = [] if warnings is None else warnings
    base = replace(max(docs, key=lambda d: (_reconciles(d), len(d.lines))))
    for f, (v, _) in settled.items():
        if v in (None, "") and any(getattr(d, f) not in (None, "") for d in docs):
            shown = " / ".join(dict.fromkeys(str(getattr(d, f)) for d in docs if getattr(d, f) not in (None, "")))
            warnings.append(f"{f.replace('_', ' ')} is unclear in this scan ({shown}); left blank")
        setattr(base, f, v if v is not None else ("" if f == "pi_number" else None))
    if not base.discount_charge:
        base.discount_charge = next((d.discount_charge for d in docs if d.discount_charge), 0.0)
    base.supplier_name = base.supplier_name or next((d.supplier_name for d in docs if d.supplier_name), "")
    if not complete.adds_up(base.lines, base.total_amount, base.discount_charge):
        base.lines = _pooled_rows(docs, base.total_amount, base.discount_charge) or base.lines
    cur, _ = _settle([d.currency for d in docs])
    base.currency = cur or base.currency
    base.uoms = sorted({u for d in docs for u in d.uoms})
    base.hs_codes = sorted({h for d in docs for h in d.hs_codes})
    base.raw_text = "\n".join(d.raw_text for d in docs)
    base.lines, base.computed = [replace(l) for l in base.lines], []
    complete.fill(base)
    base.ocr = True
    return base


def _confidence(doc: PIDocument) -> float:
    score, total = 0, 4
    if doc.pi_number:
        score += 1
    if doc.pi_date:
        score += 1
    if doc.total_amount is not None:
        score += 1
    if doc.supplier_name:
        score += 1
    return round(score / total, 2)


def _missing(doc: PIDocument) -> list:
    return [f for f in _SCAN_FIELDS if getattr(doc, f) in (None, "")]


def _second_reader(doc: PIDocument, path: str) -> None:
    """A digital PDF is read again by PDFium, which puts the characters together in its own way. What the first
    reader could not find is taken from it; what both found is there to be compared (see match/certain.py)."""
    from ..extract import pdftext
    doc.second_text = pdftext.second_reader(path)
    if not doc.second_text.strip():
        return
    blank = [f for f in ("pi_number", "pi_date", "supplier_name", "total_amount", "total_quantity") if getattr(doc, f) in (None, "")]
    if not blank:
        return
    again = parse_text(doc.second_text, source=doc.source, source_path=path, pi_type=doc.pi_type)
    for f in blank:
        v = getattr(again, f)
        if v not in (None, ""):
            setattr(doc, f, v)
            doc.number_guess = doc.number_guess or (f == "pi_number" and again.number_guess)
            doc.warnings.append(f"{f.replace('_', ' ')} found by the second reader")


def parse_pi_file(path: str, source: str = "attachment",
                  pi_type: PIType = PIType.ACCESSORIES) -> PIDocument:
    """Extract (pdf/excel/ocr) then parse a PI file into a PIDocument."""
    ex = router.extract(path)
    warnings = list(ex.get("warnings", []))
    if ex["char_count"] == 0:
        warnings.append("no readable text extracted")
    if source == "attachment" and ex.get("readings"):
        doc = parse_scan(ex, path, pi_type, warnings)
    else:
        doc = parse_text(ex["text"], source=source, source_path=path,
                         pi_type=pi_type, warnings=warnings)
        if source == "attachment" and ex.get("page_is_picture") and _missing(doc):
            # a scanner's own hidden text, often badly read: look at the page itself
            again = router.read_as_scan(path)
            if again:
                seen = parse_scan(again, path, pi_type, list(again.get("warnings", [])))
                figures = [set(_missing(d)) - {"pi_number"} for d in (seen, doc)]
                if len(figures[0]) < len(figures[1]):
                    ex, doc = again, seen

    # Supplier attachment delivered as a Word/Excel TABLE (.doc/.docx/.xlsx): the flat-text line
    # scan can't read a glued table, so when the extractor gave us a real grid and the text pass
    # found no lines, recover lines + totals from the columns. Only fills gaps — a good text parse
    # (most PDFs, which already have lines) is left untouched.
    if source == "attachment" and ex.get("tables"):
        prof = detect_supplier(ex.get("text", ""))
        basis = prof["rate_basis"] if _profile_issued(prof, ex.get("text", "")) else 1
        tl = table_lines.lines_from_tables(ex["tables"], rate_basis=basis)
        had = bool(doc.lines)
        if complete.better_rows(doc, tl):
            doc.lines = tl["lines"]
            if had and tl.get("discount_charge") is not None:       # it explains the total; the one found in the text did not
                doc.discount_charge = tl["discount_charge"]
            lu = sorted({l.uom for l in doc.lines if l.uom})
            if lu and not doc.uoms:
                doc.uoms = lu
            if tl.get("total_quantity") is not None and (not had or doc.total_quantity is None):
                doc.total_quantity = tl["total_quantity"]
                doc.quantity_note = tl.get("quantity_note") or ""
            tt = tl.get("total_amount")
            # an amount-in-words total can lose the cents ("... EIGHTY TWO ONLY"); the table has them
            if tt is not None and (doc.total_amount is None or (
                    doc.total_amount == int(doc.total_amount) and 0 < tt - doc.total_amount < 1)):
                doc.total_amount = tt
            if (not doc.discount_charge) and tl.get("discount_charge") is not None:
                doc.discount_charge = tl["discount_charge"]
            doc.warnings.append("line items read from the attachment table columns")

    # ERP Preview: read the item table by COLUMN position, which is the only way to get the
    # real Item Description (flat text glues the Buyer/Style/Qty columns onto it).
    if source == "erp" and path.lower().endswith(".pdf") and _is_erp_preview(ex.get("text", "")):
        try:
            lay = erp_layout.read_erp_preview(path)
        except Exception as e:                      # pragma: no cover - defensive
            lay = None
            doc.warnings.append(f"ERP table layout read failed ({type(e).__name__})")
        if lay and lay.get("lines"):
            doc.lines = lay["lines"]
            lu = sorted({l.uom for l in doc.lines if l.uom})
            if lu:
                doc.uoms = lu
            qsum = sum(l.quantity for l in doc.lines if l.quantity is not None)
            if lay.get("total_quantity") is not None:
                doc.total_quantity = lay["total_quantity"]
            elif qsum:
                doc.total_quantity = qsum
            if lay.get("total_amount") is not None:
                doc.total_amount = lay["total_amount"]
            # every charge the ERP lists (bank, freight, ...), kept only when it explains the total
            ch, amts = lay.get("charges"), [l.amount for l in doc.lines if l.amount is not None]
            if ch and doc.total_amount is not None and abs(sum(amts) + ch - doc.total_amount) <= 0.09:
                doc.discount_charge = round(ch, 2)
            doc.warnings.append("ERP item table read by column layout")

    if not doc.discount_charge:
        doc.discount_charge = _stated_charge(doc)
    if source == "attachment":
        _drop_included_freight(doc)                     # lines may have come from the table just now
    if not doc.scan and path.lower().endswith(".pdf"):
        _second_reader(doc, path)
    complete.fill(doc)

    doc.confidence = _confidence(doc)
    doc.picture = bool(ex.get("page_is_picture"))
    doc.warnings.append(f"extraction method: {ex.get('method')}, ocr_used={ex.get('ocr_used')}")
    return doc
