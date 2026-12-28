"""Value normalization: money, quantity, dates, PI numbers, supplier names, rate units.

Supplier PIs quote rate per different bases (per pc / per 100 / per 1000 / per cone),
while the ERP stores a per-unit rate. Normalizing lets us compare like with like.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from difflib import SequenceMatcher
from typing import Optional

# The grouped form REQUIRES a comma group: with `*` the alternative also matched the first three
# digits of an ungrouped number and stopped there, so "1410" parsed as 141 and "24560" as 245 —
# silently wrong quantities and amounts on every attachment.
_NUM_RE = re.compile(r"-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+(?:\.\d+)?")


def parse_number(text) -> Optional[float]:
    """Pull the first number out of a string, tolerating thousands commas."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip()
    if not s:
        return None
    m = _NUM_RE.search(s.replace(" ", ""))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def parse_money(text) -> Optional[float]:
    """Money amount; strips currency symbols/words."""
    if text is None:
        return None
    s = str(text)
    s = re.sub(r"(?i)\b(us\$?|usd|dollar[s]?|\$|tk|bdt)\b", " ", s)
    return parse_number(s)


# --- currency ----------------------------------------------------------------
# Map a detected token/symbol to an ISO-ish 3-letter code.
_CURRENCY_MAP = {
    "USD": "USD", "US$": "USD", "US $": "USD", "$": "USD", "DOLLAR": "USD", "DOLLARS": "USD",
    "BDT": "BDT", "TK": "BDT", "TK.": "BDT", "TAKA": "BDT", "৳": "BDT",
    "EUR": "EUR", "€": "EUR", "EURO": "EUR", "EUROS": "EUR",
    "GBP": "GBP", "£": "GBP", "POUND": "GBP", "POUNDS": "GBP",
    "CNY": "CNY", "RMB": "CNY", "YUAN": "CNY", "¥": "CNY",
    **{c: c for c in ("JPY", "HKD", "SGD", "PKR", "LKR", "THB", "VND", "KRW", "CHF", "AUD", "TWD", "MYR", "IDR", "AED")},
    "HK$": "HKD", "INR": "INR", "RS": "INR", "RS.": "INR", "RUPEE": "INR", "RUPEES": "INR", "₹": "INR",
}
# Word-like currency tokens require word boundaries so "TK" does NOT match inside "TKT.NO.",
# and "RS" not inside a part code. Symbols are matched separately (boundaries don't apply).
_CURRENCY_WORD_RE = re.compile(
    r"(?i)(?<![A-Za-z])(US\s*\$|HK\s*\$|USD|JPY|HKD|SGD|PKR|LKR|THB|VND|KRW|CHF|AUD|TWD|MYR|IDR|AED|BDT|EUR(?:OS?)?|GBP|CNY|RMB|YUAN|INR|DOLLARS?|TAKA|POUNDS?"
    r"|RUPEES?|TK|RS)(?![A-Za-z])")
_CURRENCY_SYM_RE = re.compile(r"[€£¥৳₹]")   # $ excluded: too noisy alone; "US$" handled above


def detect_currency(text) -> str:
    """Best-effort currency code from free text. Returns "" when nothing is found.

    Uses a MAJORITY vote across all recognizable currency tokens (a lone stray token — e.g.
    a "Tk" in a bank line of an otherwise-USD invoice — must not flip the result). The
    comparison layer treats a blank as the default currency (these PIs transact in USD).
    """
    if text is None:
        return ""
    s = str(text)
    counts: dict = {}
    for m in _CURRENCY_WORD_RE.finditer(s):
        tok = re.sub(r"\s+", "", m.group(1)).upper()
        code = _CURRENCY_MAP.get(tok)
        if code:
            counts[code] = counts.get(code, 0) + 1
    for m in _CURRENCY_SYM_RE.finditer(s):
        code = _CURRENCY_MAP.get(m.group(0))
        if code:
            counts[code] = counts.get(code, 0) + 1
    if not counts:
        return ""
    # highest count wins; ties resolve to the first by document order would need positions,
    # but counts already disambiguate the real cases (6 USD vs 1 stray). Sort by -count, code.
    return max(counts.items(), key=lambda kv: (kv[1], kv[0] == "USD"))[0]


# --- HS / tariff codes -------------------------------------------------------
# Canonical dotted form (XXXX.XX.XX[.XX]) is distinctive; a labelled "HS Code: ..."
# catches the spaced/concatenated variants. We store digits-only for comparison.
_HS_DOTTED = re.compile(r"\b(\d{4}\.\d{2}(?:\.\d{2}){0,2})\b")
_HS_LABELLED = re.compile(
    r"(?i)\bH\.?\s*S\.?\s*(?:code|no|number|tariff)?\.?\s*[:#]?\s*"
    r"(\d{4}(?:[.\s]?\d{2}){1,3})")


def _hs_digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")


def extract_hs_codes(text) -> list:
    """Return distinct HS/tariff codes found (digits-only, sorted). Empty list when none."""
    if text is None:
        return []
    s = str(text)
    found = set()
    for m in _HS_LABELLED.finditer(s):
        d = _hs_digits(m.group(1))
        if len(d) >= 6:
            found.add(d)
    for m in _HS_DOTTED.finditer(s):
        d = _hs_digits(m.group(1))
        if len(d) >= 6:
            found.add(d)
    return sorted(found)


def hs_codes_match(erp_codes, att_codes) -> bool:
    """Match if any ERP code and any attachment code share a 6+ digit prefix.

    Handles 6-digit (international) vs 8/10-digit (national) differences.
    """
    for e in (erp_codes or []):
        for a in (att_codes or []):
            n = min(len(e), len(a), 8)
            if n >= 6 and e[:n] == a[:n]:
                return True
    return False


# --- dates -------------------------------------------------------------------
_MONTHS = {m.lower(): i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}

_DATE_PATTERNS = [
    ("%d/%m/%Y", re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")),
    ("%d.%m.%Y", re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")),
    ("%d-%m-%Y", re.compile(r"\b(\d{1,2})-(\d{1,2})-(\d{4})\b")),
]
# 29-Nov-2026 / 30-NOV-26 / 11th-Dec-2026 / 7th December 2026
_DMONY = re.compile(r"(?i)\b(\d{1,2})(?:st|nd|rd|th)?[-\s,.]{1,2}([A-Za-z]{3,})[-\s,.]{1,2}(\d{4}|\d{2})\b")
_YMD = re.compile(r"\b(20\d{2})[/\-.](\d{1,2})[/\-.](\d{1,2})\b")                 # 2026/12/12


def parse_date(text) -> Optional[date]:
    """Parse the common Bangladesh ERP/supplier date formats. Day-first."""
    if text is None:
        return None
    if isinstance(text, (date, datetime)):
        return text.date() if isinstance(text, datetime) else text
    s = str(text).strip()
    m = _DMONY.search(s)
    if m:
        d, mon, y = m.group(1), m.group(2)[:3].lower(), m.group(3)
        if mon in _MONTHS:
            year = int(y)
            if year < 100:
                year += 2000
            try:
                return date(year, _MONTHS[mon], int(d))
            except ValueError:
                pass
    m = _YMD.search(s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    for _, pat in _DATE_PATTERNS:
        m = pat.search(s)
        if m:
            d, mo, y = (int(x) for x in m.groups())
            try:
                return date(y, mo, d)
            except ValueError:
                continue
    # December, 9th, 2026 / Dec 9 2026
    m = re.search(r"\b([A-Za-z]{3,9})\s*[,.]?\s*(\d{1,2})(?:st|nd|rd|th)?\s*[,.]?\s*(20\d{2})\b", s)
    if m and m.group(1)[:3].lower() in _MONTHS:
        try:
            return date(int(m.group(3)), _MONTHS[m.group(1)[:3].lower()], int(m.group(2)))
        except ValueError:
            pass
    # dd/mm/yy; dd.mm.yy only when it is all there is (a dotted code or price is not a date)
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{2})\b", s) or re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{2})", s)
    if m:
        d, mo, y = (int(x) for x in m.groups())
        try:
            return date(2000 + y, mo, d)
        except ValueError:
            return None
    return None


# --- PI number ---------------------------------------------------------------
def normalize_pi_number(text) -> str:
    """Canonical PI number: upper, strip spaces/asterisks; keep digits, letters, / and -.

    Handles '*203-013327*', 'PI-027935/2026', 'PI00928806', '2400116918'.
    """
    if text is None:
        return ""
    s = str(text).upper()
    s = s.replace("*", "").strip()
    # strip only caption words (require a space before NO/NR so "PI-027935" is kept intact)
    s = re.sub(r"(?i)\b(PROFORMA\s+INVOICE\s+(NO|NUMBER)\.?|PI\s+(NO|NR|NUMBER)\.?)\s*[:#]?\s*", "", s)
    s = re.sub(r"[^A-Z0-9/\-]", "", s)
    return s.strip("/-")


def _pi_tokens(text) -> list:
    """'PI-027935/2026' -> ['027935', '2026']: the parts of a PI number, without a leading 'PI'."""
    toks = [t for t in re.split(r"[^A-Z0-9]+", str(text or "").upper()) if t]
    if toks and toks[0] == "PI" and len(toks) > 1:
        toks = toks[1:]
    elif toks and re.fullmatch(r"PI\d{4,}", toks[0]):
        toks[0] = toks[0][2:]
    return toks


def pi_numbers_match(a: str, b: str) -> bool:
    """The same PI number in any punctuation, or one side printing only the main part of it
    ('027935' for 'PI-027935/2026'). Digits are never matched inside a longer number: CY261207 is
    not CY2612070, and 4718521 is not 14718521."""
    ta, tb = _pi_tokens(a), _pi_tokens(b)
    if not ta or not tb:
        return False
    if "".join(ta) == "".join(tb):
        return True
    short, long_ = sorted((ta, tb), key=len)
    if len(short) == len(long_) or sum(c.isdigit() for t in short for c in t) < 5:
        return False
    return any(long_[i:i + len(short)] == short for i in range(len(long_) - len(short) + 1))


def _as_written(text) -> str:
    """A PI number as the document writes it: only the case and the space around it are left out."""
    return re.sub(r"\s+", " ", str(text or "").strip(" *\t\r\n").upper())


def _bare(text) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(text or "").upper())


def pi_numbers_exact(a: str, b: str) -> bool:
    """Written the same way, every dot, comma, dash, slash and space included (28 Dec 2026)."""
    return bool(_as_written(a)) and _as_written(a) == _as_written(b)


def pi_numbers_punctuation_only(a: str, b: str) -> bool:
    """The same letters and digits, written differently: '1000027429.' and '1000027429'."""
    return bool(_bare(a)) and _bare(a) == _bare(b) and not pi_numbers_exact(a, b)


_PREFIX = r"(?:[A-Z&]+\s?[/\-]\s?)+"               # letters only: a digit would make it another number


def supplier_prefix(number: str, shown: str) -> str:
    """The supplier's own prefix in front of the ERP's number: 'IDT/PI/ ' of 'IDT/PI/ 211226-6520' for '211226-6520'.
    '' when there is none, or when what follows is not this number."""
    shown, want = _as_written(shown), _bare(number)
    if sum(c.isdigit() for c in want) < 5:
        return ""
    return next((shown[:i] for i in range(1, len(shown)) if re.fullmatch(_PREFIX, shown[:i])
                 and not shown[i].isspace() and _bare(shown[i:]) == want), "")


def without_prefix(number: str, text: str) -> str:
    """The text with such a prefix taken away wherever it stands directly before this number."""
    toks = [re.escape(t) for t in re.split(r"[^A-Z0-9]+", str(number or "").upper()) if t]
    if sum(c.isdigit() for c in _bare(number)) < 5:
        return str(text or "")
    return re.sub(r"(?i)(?<![A-Z0-9/\-.&])" + _PREFIX + "(?=" + r"[^A-Z0-9\n]{0,4}?".join(toks) + "(?![A-Z0-9]))", " ", str(text or ""))


def pi_number_forms(number: str, text: str, ocr: bool = False) -> list:
    """Every way this number stands in a text, with its own punctuation, in reading order. The field read by the
    parser has lost its commas and end dots, so the text itself is looked at. A comma, colon or semicolon with
    more text after it separates two things ("PI-222/26, 26/12/2026") and is not part of the number; at the end
    of a row it is. A number inside a longer one ("IDT/PI/211226") is not this number. ``ocr``: I/1/l and O/0 are
    the same, and spaces, which a scan loses and invents, are left out."""
    toks = [t for t in re.split(r"[^A-Z0-9]+", str(number or "").upper()) if t]
    if sum(map(len, toks)) < 4:
        return []
    lit = lambda t: (" ?" if ocr else "").join(         # a scan also tears a number apart: "211 226-6520"
        "[I1L]" if ocr and c in "I1L" else "[O0]" if ocr and c in "O0" else c for c in t)
    # the parts can be joined or split differently: "PI-1234", "PI 1234", "PI1234"
    pat = re.compile(r"(?<![A-Z0-9])(?<![A-Z0-9][/\-.])" + r"[^A-Z0-9\n]{0,4}?".join(map(lit, toks))
                     + r"([^\sA-Z0-9]*)(?=(\s*\S)?)")
    out = []
    for row in str(text or "").upper().splitlines():
        for m in pat.finditer(row):
            end, rest = m.group(1), row[m.end():]
            if rest[:1].strip():                         # goes on without a space: a longer number, unless the
                if not re.search(r"[,;:|*()\[\]]", end):   # punctuation parts them ("1234,DATE")
                    continue
                end = re.split(r"[,;:|*()\[\]]", end)[0]
            elif rest.strip():
                end = end.rstrip(",;:")
            end = re.sub(r"[^\x21-\x7e]|[*|\"']", "", end)
            if ")" in end and "(" not in m.group(0)[:len(m.group(0)) - len(m.group(1))]:
                end = end.split(")")[0]
            form = m.group(0)[:len(m.group(0)) - len(m.group(1))] + end
            out.append(re.sub(r"\s+", "" if ocr else " ", form))
    if ocr:                                              # said with the letters of the number itself
        fold = str.maketrans("I1LO0", "11100")
        want = re.sub(r"\s+", "", _as_written(number))
        out = [want if f.translate(fold) == want.translate(fold) else f for f in out]
    return out


def pi_number_in_text(number: str, text: str, ocr: bool = False) -> bool:
    """The complete PI number is printed in a document (spacing and punctuation may differ). Used
    only when the document's own PI number field could not be read. A number quoted as replaced,
    cancelled or previous does not count. In a scan the letters I and O are interchangeable with the
    digits 1 and 0 (PI00984796 is read as P100984796); every other character must be exact."""
    toks = [t for t in re.split(r"[^A-Z0-9]+", str(number or "").upper()) if t]
    whole = "".join(toks)
    if len(whole) < 5 or sum(c.isdigit() for c in whole) < 2:
        return False
    def lit(tok):
        return "".join("[I1L]" if ocr and c in "I1L" else "[O0]" if ocr and c in "O0" else re.escape(c)
                       for c in tok)
    pat = re.compile(r"(?<![A-Z0-9])" + r"[^A-Z0-9\n]{0,3}".join(map(lit, toks)) + r"(?![A-Z0-9])")
    up = str(text or "").upper()
    return any(not re.search(r"REPLAC|SUPERSED|CANCEL|PREVIOUS|INSTEAD\s+OF", up[max(0, m.start() - 40):m.start()])
               for m in pat.finditer(up))


# --- amount in words ---------------------------------------------------------
# Supplier PIs restate the grand total in words ("USD One Thousand Two Hundred Fifteen &
# Eighty One Cents Only"). That sentence is the most reliable statement of the total in the
# whole document — it is typed, not derived — so it is used to confirm which money value on
# the page really is the PI total.
_W_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fourty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}
_W_SCALES = {"hundred": 100, "thousand": 1000, "million": 1000000, "billion": 1000000000}
_WORDS_RE = re.compile(
    r"(?i)(?:amount\s+in\s+words?|in\s+words?|say)\s*[:\-]?\s*(.{0,200}?)(?:\bonly\b|$)")
_WORDS_CURRENCY = re.compile(r"(?i)\b(?:u\.?\s*s\.?\s*a?|us\$|usd|dollars?|taka|bdt|tk)\b|[\$৳]")
_CENTS = r"(?:c[a-z]{0,3}nts?|paisa|poisha)"           # "cents", also as misprinted "celnts"
_WORDS_FRACTION = re.compile(r"(?i)^(.*?)\s*" + _CENTS + r"\b")
# "TWO THOUSAND ... AND CENTS FIFTY-EIGHT": the word comes before its number
_WORDS_CENTS_FIRST = re.compile(r"(?i)\s*(?:\band\b)?\s*\b" + _CENTS + r"\s+([a-z][a-z\s\-]*)$")
_WORDS_SPLIT = re.compile(r"(?i)\s*(?:&|\band\b|\bpoint\b)\s*")


def _words_to_number(tokens) -> Optional[float]:
    total, current, seen = 0, 0, False
    for t in tokens:
        t = t.lower().strip(".,")
        if not t or t in ("and", "&"):
            continue
        if t in _W_UNITS:
            current += _W_UNITS[t]
            seen = True
        elif t in _W_SCALES:
            scale = _W_SCALES[t]
            if scale == 100:
                current = (current or 1) * 100
            else:
                total += (current or 1) * scale
                current = 0
            seen = True
        else:
            return None if not seen else (total + current)
    return (total + current) if seen else None


def _cents_from_words(words: str) -> Optional[float]:
    """The cents of an amount in words. "FIVE ZERO" is read digit by digit: 50, not 5 + 0."""
    toks = [t for t in re.split(r"[\s\-]+", str(words).lower().strip()) if t]
    if len(toks) == 2 and all(_W_UNITS.get(t, 10) < 10 for t in toks):
        return _W_UNITS[toks[0]] * 10 + _W_UNITS[toks[1]]
    return _words_to_number(toks)


def parse_amount_words(text) -> Optional[float]:
    """Grand total restated in words -> a number, or None. '… Fifteen & Eighty One Cents' = .81."""
    if not text:
        return None
    m = _WORDS_RE.search(str(text))
    if not m:
        return None
    phrase = _WORDS_CURRENCY.sub(" ", m.group(1))
    phrase = re.sub(r"[^A-Za-z\s&\-]", " ", phrase)
    phrase = re.sub(r"\s+", " ", phrase).strip()
    if not phrase:
        return None

    m = _WORDS_CENTS_FIRST.search(phrase)
    if m:
        whole = _words_to_number(re.split(r"[\s\-]+", phrase[:m.start()].strip()))
        tail = _cents_from_words(m.group(1))
        if whole is not None and tail is not None and tail < 100:
            return round(whole + tail / 100.0, 2)

    # "... FORTY THREE AND FIFTY ONLY": after a finished number, "and" introduces the cents even
    # when the word itself is missing ("TWO HUNDRED AND FIFTY" is still 250).
    m = re.search(r"(?i)^(.*\b(\w+))\s+(?:and|&)\s+([a-z\-]+(?:\s+[a-z]+)?)$", phrase)
    if m and m.group(2).lower() in _W_UNITS and not re.search(r"(?i)\bpoint\b", phrase):
        whole = _words_to_number(re.split(r"[\s\-]+", m.group(1).strip()))
        tail = _cents_from_words(m.group(3))
        if whole is not None and tail is not None and tail < 100:
            return round(whole + tail / 100.0, 2)

    # "… Fifteen & Eighty One Cents" / "… NINETY-TWO AND SIXTY-FOUR CENTS" / "… SIX POINT SEVENTY"
    cents, whole_words = 0.0, phrase
    frac = _WORDS_FRACTION.match(phrase)
    head = frac.group(1) if frac else phrase
    parts = _WORDS_SPLIT.split(head)
    if (frac or re.search(r"(?i)\bpoint\b", head)) and len(parts) > 1:
        tail = _cents_from_words(parts[-1])
        if tail is not None and 0 <= tail < 100:
            cents = tail / 100.0
            whole_words = " ".join(parts[:-1])
        else:
            whole_words = head
    else:
        whole_words = head

    whole = _words_to_number(re.split(r"[\s\-]+", whole_words.strip()))
    if whole is None:
        return None
    return round(whole + cents, 2)


# --- item descriptions ---------------------------------------------------------
# The ERP aggregates by item category ("RIVET RI-002/COL 24, 32, 55") while the supplier
# itemizes per work-order with its own wording ("JI-RI-002, Rivet Button"). Descriptions are
# therefore compared on MEANINGFUL TOKENS and on the item CODE, not as whole strings.
_DESC_NOISE = {
    "pc", "pcs", "piece", "pieces", "dz", "dzn", "doz", "dozen", "mtr", "mtrs", "mts", "meter",
    "metre", "kg", "kgs", "yd", "yds", "yard", "yards", "cone", "cones", "con", "grs",
    "gro", "gross", "set", "sets", "pr", "prs", "pair", "pairs", "unit", "units",
    "cm", "mm", "inch", "inches", "ply", "ply.", "no", "nos", "size", "sizes", "qty",
    "and", "the", "of", "for", "with", "a", "an", "each", "per", "item", "items",
}
# An item code: letters and digits together (HM723438, HMINC98317) or joined by a dash (RI-002).
_CODE_RE = re.compile(r"(?i)\b([A-Z]{1,8})(\d{3,8})\b|\b([A-Z]{1,6})\s*[-/]\s*(\d{2,6})\b")
# Letters that mark a measurement or a purpose, not an item: "TEX-40", "L-80", "COL 24".
_NOT_A_CODE = {"TEX", "TKT", "MTR", "MM", "CM", "NE", "GSM", "COL", "SIZE", "NO", "PO", "PI", "S",
               "L", "W", "F", "H", "X", "OPTION", "FOR"}
# The ERP notes where an item is used ("Used :waist"); that is not part of what the item is.
_USAGE = re.compile(r"(?is)\bused\s*:.*$")
# One product, two trade words.
_SYNONYMS = {"ZIPPER": ("ZIP", "SLIDEFASTNER", "SLIDEFASTENER")}


def desc_tokens(text) -> set:
    """Meaningful tokens of an item description (lower-case words/numbers, noise dropped)."""
    if not text:
        return set()
    s = re.sub(r"[^A-Za-z0-9]+", " ", _USAGE.sub("", str(text))).lower()
    out = set()
    for t in s.split():
        if t in _DESC_NOISE or len(t) < 2 and not t.isdigit():
            continue
        out.add(t)
    return out


def item_codes(text) -> set:
    """Item codes in compact form: 'RI - 002/' -> 'RI002', 'JI-JB-004' -> {'JI004','JB004'}."""
    if not text:
        return set()
    out = set()
    for m in _CODE_RE.finditer(_USAGE.sub("", str(text))):
        letters, digits = (m.group(1) or m.group(3)).upper(), m.group(2) or m.group(4)
        if letters not in _NOT_A_CODE:
            out.add(letters + digits)
    return out


def compact(text) -> str:
    """Upper-case alphanumerics only — for substring tests across punctuation differences."""
    return re.sub(r"[^A-Z0-9]", "", str(text or "").upper())


def _sig_desc_tokens(text) -> set:
    """Significant description tokens for containment matching: noise dropped, length >= 3,
    singularized (BAGS -> BAG), upper-cased."""
    out = set()
    for t in desc_tokens(text):
        if len(t) < 3:
            continue
        if len(t) > 3 and t.endswith("s"):
            t = t[:-1]
        out.add(t.upper())
    return out


def _desc_contain(a, b) -> float:
    """Fraction of a's significant tokens that appear as SUBSTRINGS of b's compacted (alnum-only)
    text. Tolerates concatenated, plural and extra wording the exact token-set misses — the ERP's
    "CARE BAG(S)" inside the supplier's "H&M CAREBAG- H5.5, 35 GSM", or a fabric composition stated
    at a different length on each side ("100% recycled polyester" vs "100% Recycled Post Consumer
    Polyester Interlinings")."""
    ta = _sig_desc_tokens(a)
    if not ta:
        return 0.0
    hb = compact(b)
    if not hb:
        return 0.0
    # Three-letter words turn up inside unrelated ones (NAT in "international"), so they count as a
    # whole word, or run together with their neighbour ("care bag" in "CAREBAG").
    words = {w.upper() for w in desc_tokens(b)} | _sig_desc_tokens(b)
    seq = re.sub(r"[^A-Z0-9]+", " ", _USAGE.sub("", str(a)).upper()).split()

    def found(t):
        if len(t) > 3:
            return t in hb
        if t in words:
            return True
        for i, w in enumerate(seq):
            if w in (t, t + "S"):
                near = ([seq[i - 1] + t] if i else []) + ([t + seq[i + 1]] if i + 1 < len(seq) else [])
                if any(len(n) >= 6 and n in hb for n in near):
                    return True
        return False
    return sum(1 for t in ta if found(t) or any(found(x) for x in _SYNONYMS.get(t, ()))) / len(ta)


# --- fabric composition ---------------------------------------------------------
# Fabric PIs state the composition two ways that must still match: the ERP spells it out
# ("90% NYLON 10% SPANDEX", "49% COTTON 48% POLYESTER 3% SPANDEX") while the supplier abbreviates
# it as a slash code ("N/SP 90/10", "C/T/SP49/48/3"). We canonicalise each fibre and compare the
# {fibre: percent} maps, so the same cloth matches regardless of notation (the user's rule: a
# fabric matches on its percentage and fibre name). Adjectives the supplier adds ("Recycled Post
# Consumer Polyester") are ignored — only the fibre keyword counts.
_FIBER_SYNONYMS = {
    "COTTON": ["COTTON", "CTN", "CO", "C"],
    "POLYESTER": ["POLYESTER", "POLY", "PES", "PET", "RPET", "TETORON", "PE", "P", "T"],
    "NYLON": ["NYLON", "POLYAMIDE", "PA", "NY", "N"],
    "SPANDEX": ["SPANDEX", "ELASTANE", "ELASTHANE", "ELASTIN", "LYCRA", "SPX", "EL", "EA", "SP"],
    "VISCOSE": ["VISCOSE", "RAYON", "VISC", "VIS", "VI", "RY", "R"],
    "WOOL": ["WOOL", "MERINO", "WO", "WL"],
    "ACRYLIC": ["ACRYLIC", "ACR", "AC"],
    "LINEN": ["LINEN", "FLAX", "LIN", "LI"],
    "TENCEL": ["TENCEL", "LYOCELL", "LYO"],
    "MODAL": ["MODAL", "MOD", "MD"],
    "SILK": ["SILK", "SE", "SI"],
    "POLYPROPYLENE": ["POLYPROPYLENE", "PP"],
    "CASHMERE": ["CASHMERE", "CASH"],
    "HEMP": ["HEMP"],
    "BAMBOO": ["BAMBOO"],
}
# Words safe to read as a fibre next to a percentage (single/double letters only count inside a
# slash code, where position disambiguates them).
_FIBER_WORDS = {w: canon for canon, words in _FIBER_SYNONYMS.items() for w in words if len(w) >= 3}
_FIBER_ABBR = {w: canon for canon, words in _FIBER_SYNONYMS.items() for w in words}
_COMP_TOKEN_RE = re.compile(
    r"(?i)(?P<pct>\d{1,3}(?:\.\d+)?)\s*%|\b(?P<fib>"
    + "|".join(sorted(_FIBER_WORDS, key=len, reverse=True)) + r")\b")
_SLASH_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9/])([A-Za-z]{1,4}(?:/[A-Za-z]{1,4}){1,5})\s*(\d{1,3}(?:/\d{1,3}){1,5})(?![\d/])")


# "Polyester/Spandex 87/13": the same with the fibres written out
_SLASH_WORDS_RE = re.compile(
    r"(?i)\b((?:" + "|".join(sorted(_FIBER_WORDS, key=len, reverse=True)) + r")(?:\s*/\s*(?:"
    + "|".join(sorted(_FIBER_WORDS, key=len, reverse=True)) + r")){1,5})\s*(\d{1,3}(?:\s*/\s*\d{1,3}){1,5})(?![\d/])")


def _sums_to_100(comp: dict) -> bool:
    return bool(comp) and 99.0 <= sum(comp.values()) <= 101.0


def fabric_compositions(text) -> list:
    """Every COMPLETE fabric composition in a text, as {canonical_fibre: percent} maps. Reads
    '90% NYLON 10% SPANDEX', 'COTTON 98% SPANDEX 2%' and the slash code 'N/SP 90/10'. Only groups
    adding up to 100% count, so yarn counts, tolerances ('3% over/under') and half-read
    compositions are never mistaken for one."""
    s = str(text or "")
    out = []

    def add(comp):
        if _sums_to_100(comp) and comp not in out:
            out.append(comp)

    toks = [("pct", float(m.group("pct")), m.start(), m.end()) if m.group("pct")
            else ("fib", _FIBER_WORDS[m.group("fib").upper()], m.start(), m.end())
            for m in _COMP_TOKEN_RE.finditer(s)]
    i = 0
    while i < len(toks) - 1:
        # the first token of a group says which order this group is written in
        first, second = toks[i][0], ("fib" if toks[i][0] == "pct" else "pct")
        gap = 40 if first == "pct" else 4       # "100% Recycled Post Consumer Polyester"
        comp, j = {}, i
        while (j < len(toks) - 1 and toks[j][0] == first and toks[j + 1][0] == second
               and toks[j + 1][2] - toks[j][3] <= gap):
            pct, fib = ((toks[j][1], toks[j + 1][1]) if first == "pct"
                        else (toks[j + 1][1], toks[j][1]))
            comp[fib] = comp.get(fib, 0.0) + pct
            j += 2
            if sum(comp.values()) >= 99.0:
                break
        add(comp)
        i = j if j > i else i + 1

    for m in [*_SLASH_CODE_RE.finditer(s), *_SLASH_WORDS_RE.finditer(s)]:
        mats, pcts = re.split(r"\s*/\s*", m.group(1).upper()), [float(x) for x in m.group(2).split("/")]
        if len(mats) == len(pcts) and all(x in _FIBER_ABBR for x in mats):
            comp = {}
            for x, p in zip(mats, pcts):
                comp[_FIBER_ABBR[x]] = comp.get(_FIBER_ABBR[x], 0.0) + p
            add(comp)
    return out


def fabric_composition(text) -> dict:
    """The first complete composition in a text, or {}."""
    comps = fabric_compositions(text)
    return comps[0] if comps else {}


def fabric_similarity(a, b) -> Optional[float]:
    """1.0 when both texts state the same composition (same fibres, each within 2 points); below
    0.5 when they state different ones; None when either side states none (nothing to compare)."""
    ca, cb = fabric_compositions(a), fabric_compositions(b)
    if not ca or not cb:
        return None
    best = 0.0
    for x in ca:
        for y in cb:
            fibres = set(x) | set(y)
            hit = sum(1 for f in fibres if f in x and f in y and abs(x[f] - y[f]) <= 2.0)
            best = max(best, 1.0 if hit == len(fibres) else 0.49 * hit / len(fibres))
    return best


def fabric_conflict(a, b) -> bool:
    """Both texts state a fabric composition and none of them agree: not the same cloth, whatever
    the other words or numbers say."""
    s = fabric_similarity(a, b)
    return s is not None and s < 1.0


# What an accessory IS. Two texts that both name a kind and share none are different items, even
# under one item code: the ERP's "PRICE TAG IDTMXP-HT202" against the supplier's "IDTMXP-HT202 RFID
# HANGTAG" was sent back by the human check. A plain "label", "tag" or "sticker" names no kind.
_ITEM_KINDS = {k: re.compile(r"(?i)" + p) for k, p in {
    "price tag": r"\bprice\W*(?:hang\W*)?(?:tag|ticket)s?\b|\bhang\W*tags?\b.*\bprice\b",
    "hang tag": r"\b(?:hang|swing)\W*(?:tag|ticket)s?\b",
    "care label": r"\b(?:care|wash|composition)\W*labels?\b",
    "main label": r"\bmain\W*labels?\b",
    "size label": r"\bsize\W*labels?\b",
    "zipper": r"\bzip(?:per)?s?\b",
    "button": r"\bbuttons?\b",
    "rivet": r"\brivets?\b",
    "thread": r"\bthreads?\b",
    "carton": r"\bcartons?\b",
}.items()}


def item_kinds(text) -> set:
    # "Used :At fly" / "Used :bobbin" says where the item goes, not what it is
    s = re.sub(r"(?is)\bused\s*:.*", "", str(text or ""))
    s = re.sub(r"(?i)(?:/|\bper\b|\d)\s*cartons?\b", " ", s)      # "12 CONE/CARTON" is how it is packed
    return {k for k, rx in _ITEM_KINDS.items() if rx.search(s)}


def item_kind_conflict(a, b) -> bool:
    ka, kb = item_kinds(a), item_kinds(b)
    return bool(ka and kb and not ka & kb)


def desc_similarity(erp_desc, att_desc) -> float:
    """How well the ERP item description and the attachment describe the SAME item (0..1).

    Keyword-based, not exact: an item matches when enough of one side's meaningful words appear in
    the other, in EITHER direction, so a short ERP category name ("care bag", "100% recycled
    polyester") still matches a fuller or concatenated supplier wording ("H&M CAREBAG- H5.5, 35 GSM",
    "100% Recycled Post Consumer Polyester Interlinings"). Falls back to a whole-string ratio for
    near-identical descriptions.
    """
    et, at = desc_tokens(erp_desc), desc_tokens(att_desc)
    if not et or not at:
        return 0.0
    # Fabric matches on its percentages and fibre names, so a stated composition decides it: the
    # same one matches in any notation, a different one never matches on shared filler words.
    fab = fabric_similarity(erp_desc, att_desc)
    if fab is not None:
        return fab
    inter = len(et & at)
    # Bidirectional exact-token coverage: one side's words (largely) contained in the other's.
    covered = max(inter / len(et), inter / len(at))
    # Substring-token containment also catches concatenated / plural / extra wording.
    contain = _desc_contain(erp_desc, att_desc)
    if len(str(att_desc)) <= 2000:
        contain = max(contain, _desc_contain(att_desc, erp_desc))
    covered = max(covered, contain)
    # Whole-string ratio only against another description (against a whole document it means
    # nothing and SequenceMatcher would cost O(len(doc)) per ERP line).
    if len(str(att_desc)) > 2000:
        return covered
    ratio = SequenceMatcher(None, normalize_name(erp_desc), normalize_name(att_desc)).ratio()
    return max(covered, ratio)


def codes_supported(erp_desc, att_text) -> Optional[bool]:
    """True/False when the ERP description carries item code(s) and the attachment text does
    (or does not) contain them; None when the description has no code to test."""
    codes = item_codes(erp_desc)
    if not codes:
        return None
    hay = str(att_text or "").upper()
    return any(re.search(r"(?<![A-Z0-9])" + re.sub(r"(?<=[A-Z])(?=\d)", r"[\\s\\-/]*", c)
                         + r"(?!\d)", hay) for c in codes)


# --- names -------------------------------------------------------------------
_COMPANY_STOP = re.compile(
    r"(?i)\b(ltd|limited|pte|inc|co|company|industries|industry|packaging|bangladesh|bd|bangla|"
    r"equipment|dizayn|etiket|the|and|&|dhaka)\b")


def normalize_name(text) -> str:
    if text is None:
        return ""
    s = re.sub(r"[^A-Za-z0-9 ]", " ", str(text)).lower()
    return re.sub(r"\s+", " ", s).strip()


def name_similarity(a: str, b: str) -> float:
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    full = SequenceMatcher(None, na, nb).ratio()
    # also compare on significant tokens (drop generic company words)
    ta = [t for t in na.split() if not _COMPANY_STOP.fullmatch(t)]
    tb = [t for t in nb.split() if not _COMPANY_STOP.fullmatch(t)]
    if ta and tb:
        sa, sb = set(ta), set(tb)
        jacc = len(sa & sb) / len(sa | sb)
        return max(full, jacc)
    return full


# Words that say what kind of company it is, not which one.
_GENERIC_NAME = {
    "ltd", "limited", "pte", "inc", "plc", "llc", "co", "company", "corp", "corporation", "group",
    "industries", "industry", "industrial", "bangladesh", "bd", "bangla", "international", "the",
    "and", "enterprise", "enterprises", "trading", "mills", "mill", "textile", "textiles",
    "fabric", "fabrics", "accessories", "packaging", "garments", "garment", "equipment", "private",
    "pvt", "hk", "i", "e", "im", "ex", "import", "export", "manufacturing", "manufacturer", "mfg"}
_TRADE = {"textile", "fabric", "accessorie", "packaging", "garment", "equipment", "denim", "label"}
_LEGAL_SUFFIX = {"ltd", "limited", "pte", "inc", "plc", "llc", "co", "company", "corp",
                 "corporation", "private", "pvt", "bd"}


def _initials_pattern(name):
    """'A&E (BANGLADESH) LTD' -> matches 'American & Efird': a trade name made of two initials."""
    m = re.match(r"\s*([A-Za-z])\s*&\s*([A-Za-z])\b", str(name or ""))
    return re.compile(rf"(?i)\b{m.group(1)}[a-z]{{2,}}\s*(?:&|and)\s*{m.group(2)}[a-z]{{2,}}\b") if m else None


def supplier_names_match(a: str, b: str, exact: bool = False) -> bool:
    """``exact``: without tolerance for a misread letter. The same company: every distinctive word of one name is in the other. Shared generic words
    prove nothing (COATS BANGLADESH LTD is not AMANN BANGLADESH LTD)."""
    for x, y in ((a, b), (b, a)):
        ini = _initials_pattern(x)
        if ini and ini.search(str(y or "")):
            return True
    ta, tb = ([t for t in re.sub(r"(?<=\w)(?=manufacturing\b)", " ", normalize_name(n)).split()      # "TICManufacturing"
               if t not in _GENERIC_NAME] for n in (a, b))
    if not ta or not tb:
        na, nb = normalize_name(a), normalize_name(b)
        return bool(na) and na == nb
    if "".join(ta) == "".join(tb):
        return True
    # a trade word one name has and the other contradicts: NICE DENIM MILLS / NICE FABRIC MILLS
    wa, wb = ({w.rstrip("s") for w in normalize_name(n).split()} for n in (a, b))
    if (wa & _TRADE) - wb and wb - wa - _LEGAL_SUFFIX and (wa & _TRADE) != (wb & _TRADE):
        return False
    if (wb & _TRADE) - wa and wa - wb - _LEGAL_SUFFIX and (wa & _TRADE) != (wb & _TRADE):
        return False
    short, long_ = sorted((ta, tb), key=len)

    def has(t):          # tolerate one misread letter in a longer word
        return any(t == u or t.rstrip("s") == u.rstrip("s") or (not exact and len(t) > 4 and abs(len(t) - len(u)) < 3
                              and SequenceMatcher(None, t, u).ratio() >= 0.85) for u in long_)
    return all(has(t) for t in short) and any(len(t) > 2 for t in short)


def supplier_in_text(name: str, text: str) -> bool:
    """The full supplier name is printed somewhere in a document (letterhead, signature, bank
    beneficiary), ignoring only the legal ending (Ltd., Co., (BD))."""
    words = normalize_name(name).split()
    while words and words[-1] in _LEGAL_SUFFIX:
        words.pop()
    key = "".join(words)
    if len(key) >= 5 and key.upper() in compact(text):
        return True
    ini = _initials_pattern(name)
    return bool(ini and ini.search(str(text or "")))


# --- UOM ---------------------------------------------------------------------
_UOM_CANON = {
    "PC": "PCS", "PCS": "PCS", "PIECE": "PCS", "PIECES": "PCS", "PC(S)": "PCS",
    "DZ": "DZ", "DZS": "DZ", "DZN": "DZ", "DZNS": "DZ", "DOZ": "DZ", "DOZEN": "DZ", "DOZENS": "DZ",
    "MTR": "MTR", "MTRS": "MTR", "M": "MTR", "MT": "MTR", "MTS": "MTR", "MET": "MTR", "METER": "MTR", "METRE": "MTR",
    "KG": "KG", "KGS": "KG", "KILOGRAM": "KG",
    "YDS": "YDS", "YD": "YDS", "YARD": "YDS", "YARDS": "YDS",
    "CON": "CON", "CONE": "CON", "CONES": "CON", "CONE(S)": "CON",
    "GRS": "GRS", "GRO": "GRS", "GROSS": "GRS", "GR(S)": "GRS",  # gross = 144 pcs (hooks/buttons)
}


def normalize_uom(text) -> str:
    if not text:
        return ""
    s = re.sub(r"[^A-Za-z()]", "", str(text)).upper()
    return _UOM_CANON.get(s, s)


# --- rate unit basis ---------------------------------------------------------
def rate_per_unit(rate: Optional[float], basis: int) -> Optional[float]:
    """Convert a quoted rate (per `basis` units) to a per-single-unit rate."""
    if rate is None or not basis:
        return rate
    return rate / basis


def _fmt(v) -> str:
    """Human-readable value for remarks (trims trailing zeros on floats)."""
    if v is None:
        return "(blank)"
    if isinstance(v, float):
        s = f"{v:.4f}".rstrip("0").rstrip(".")
        return s if s else "0"
    return str(v)
