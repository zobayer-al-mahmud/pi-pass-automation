"""Cross-check an ERP PIDocument against an attachment PIDocument (spec §3, §4).

A PI passes only when every applicable, checked field matches within tolerance.
Values the attachment could not yield (None where the ERP has a value) count as
mismatches — "a field that OCR cannot read with confidence counts as not matched".
"""
from __future__ import annotations

import os
import re
from dataclasses import replace
from typing import Optional

import yaml

from ..models import PIDocument, LineItem, MatchResult, FieldResult, PIType
from ..parse import normalize as N
from ..parse.table_lines import fabric_specs
from . import certain, remark
from . import charges
from .mathcheck import validate_math, apply_rescue

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "config", "checklist.yaml")


def load_config(path: str = None) -> dict:
    with open(path or _CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def ignored(cfg: dict) -> set:
    """The fields switched off in the checklist (check: false). Their values are shown for information and
    never decide a result or appear in a remark. A mandatory criterion cannot be ignored."""
    must = cfg.get("mandatory_criteria") or []
    return {k for k, f in (cfg.get("fields") or {}).items() if f.get("check", True) is False and k not in must}


# --- tolerant comparisons ----------------------------------------------------
def amount_match(a, b, tol) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= tol + 1e-9


def qty_match(a, b, tol) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= tol + 1e-9


def rate_match(a, b, rel) -> bool:
    if a is None or b is None:
        return False
    if a == 0 and b == 0:
        return True
    denom = max(abs(a), abs(b), 1e-9)
    return abs(a - b) / denom <= rel + 1e-9


# --- line-level matching (order/description differ between the two sides) -----
def match_lines(erp_lines, att_lines, cfg):
    """Greedy multiset match of ERP lines to attachment lines on (qty, rate, amount).

    Returns (pairs, unmatched_erp, unmatched_att) where pairs = [(erp_line, att_line)].
    """
    qtol = cfg["tolerance"]["quantity_units"]
    atol = cfg["tolerance"]["amount_usd"]
    rrel = cfg["tolerance"]["rate_rel"]
    remaining = list(att_lines)
    pairs, unmatched = [], []
    for e in erp_lines:
        best, best_cost = None, None
        for a in remaining:
            if e.amount is not None and a.amount is not None and amount_match(e.amount, a.amount, atol) \
               and (e.quantity is None or a.quantity is None or qty_match(e.quantity, a.quantity, qtol)):
                cost = abs((e.amount or 0) - (a.amount or 0))
                if best is None or cost < best_cost:
                    best, best_cost = a, cost
        if best is not None:
            pairs.append((e, best))
            remaining.remove(best)
        else:
            unmatched.append(e)
    return pairs, unmatched, remaining


# --- item descriptions ---------------------------------------------------------
# The two sides never word an item the same way: the ERP aggregates by item category
# ("RIVET RI-002/COL 24, 32, 55"), the supplier itemizes per work-order ("JI-RI-002, Rivet
# Button"). A description therefore counts as matched when the supplier PI carries the same item
# CODE, or enough of the same meaningful tokens — checked against the paired line first, then
# against every line, then against the document text (suppliers often print the code in a
# separate column or a wrapped row).
def _line_text(l) -> str:
    """All the item text a line carries (the ERP splits it over item_name + description)."""
    parts = [p for p in ((l.item_name or "").strip(), (l.description or "").strip()) if p]
    if len(parts) == 2 and parts[1].lower() in parts[0].lower():
        return parts[0]
    if len(parts) == 2 and parts[0].lower() in parts[1].lower():
        return parts[1]                       # item_name is the description cut to 60 characters
    return " ".join(parts)


def _att_evidence(att):
    descs = [_line_text(l) for l in att.lines]
    text = "\n".join([d for d in descs if d] + [att.raw_text or ""])
    return descs, text


def _numeric_identity(e, a, cfg, att=None, totals_agree=False) -> bool:
    """The same item beyond reasonable doubt from its numbers alone: quantity, unit rate and
    amount all agree on the paired line (and the UOM, where both state one). A unit or a unit rate
    that the checklist ignores is not held against the line here either: quantity and amount decide.

    With no paired line, the aggregation path applies: the supplier splits one ERP line over
    several work-order rows, so the ERP line is accepted when the grand totals reconcile and its
    unit rate is one of the rates the supplier charges (YKK bills one ERP "METAL ZIPPER" line of
    16,440 PCS @ .2264 as 10,600 + 5,840 PCS at the same rate)."""
    tol, skip = cfg["tolerance"], ignored(cfg)
    if a is None:
        if not (totals_agree and att is not None and att.lines and e.unit_rate is not None):
            return False
        return any(l.unit_rate is not None and rate_match(e.unit_rate, l.unit_rate, tol["rate_rel"])
                   for l in att.lines)
    if None in (e.amount, a.amount):
        return False
    same_quantity = qty_match(e.quantity, a.quantity, tol["quantity_units"])
    if not same_quantity and not ("item_quantity" in skip and rate_match(e.unit_rate, a.unit_rate, tol["rate_rel"])):
        return False                        # an ignored quantity needs the unit rate in its place
    if not amount_match(e.amount, a.amount, tol["amount_usd"]):
        return False
    if "item_rate" not in skip and not rate_match(e.unit_rate, a.unit_rate, tol["rate_rel"]):
        return False
    if "uom" in skip:
        return True
    eu, au = (e.uom or "").upper(), (a.uom or "").upper()
    return not (eu and au and eu != au)


def describe_lines(erp, att, pairs, cfg, totals_agree=False):
    """(matched, note, detail) for the Item Description criterion.

    Another kind of item (PRICE TAG against HANGTAG) or another cloth never matches, whatever the
    code or the numbers say. Otherwise the evidence is, strongest first:
      1. the supplier PI carries the same item CODE (RI-002, JB-024, …);
      2. enough of the same meaningful words, on the paired line, any line, or the PI text;
      3. the paired line agrees on quantity AND unit rate AND amount — the ERP's own item
         wording ("THREAD 40/2 @4000MTR") is often a category, not the supplier's product name
         ("Coats EcoVerde Astra 110T27 4000M"), so identical numbers identify the item. This
         rung is reported on the field, and can be switched off with
         descriptions.accept_numeric_identity: false in the checklist.
    """
    thr = float(cfg.get("fuzzy", {}).get("item_description", 0.55))
    allow_numeric = bool(cfg.get("descriptions", {}).get("accept_numeric_identity", True))
    no_rate = "item_rate" in ignored(cfg)
    pair_of = {id(e): a for e, a in pairs}
    erp_described = [l for l in erp.lines if _line_text(l)]
    if not erp_described:
        return None, "", []          # ERP side has no descriptions -> fall back to structure
    descs, att_text = _att_evidence(att)
    if not att_text.strip():
        return (False,
                "Item Description: the supplier PI text could not be read. Please correct.", [])

    detail, bad, by_numbers = [], [], []
    for e in erp_described:
        e_desc = _line_text(e)
        paired = pair_of.get(id(e))
        cand = _line_text(paired) if paired else ""
        score = N.desc_similarity(e_desc, cand) if cand else 0.0
        if score < thr:
            for d in descs:                      # any line, not only the paired one
                score = max(score, N.desc_similarity(e_desc, d))
        coverage = N.desc_similarity(e_desc, att_text)
        code = N.codes_supported(e_desc, att_text)
        # the supplier's own line for this item: the one with its code, else the one with its numbers
        own = [d for d in descs if d and N.codes_supported(e_desc, d)] or ([cand] if cand else [])
        why = ""
        if own and all(N.item_kind_conflict(e_desc, d) for d in own):
            how, why = "", "kind"                              # another item (PRICE TAG / HANGTAG) under one code
            cand = cand if cand in own else own[0]
        elif N.fabric_conflict(e_desc, cand or att_text):
            how, why = "", "cloth" if N.fabric_conflict(e_desc, att_text) else ""                              # a different cloth, even if the numbers agree
        elif code is True:
            how = "code"
        elif max(score, coverage) >= thr:
            how = "wording"
        elif allow_numeric and _numeric_identity(e, paired, cfg, att, totals_agree):
            how = "numbers"
            by_numbers.append((e_desc, cand))
        else:
            how = ""
        detail.append((e_desc, cand, round(max(score, coverage), 2), code, how, why))
        if not how:
            bad.append((e_desc, cand))

    if bad:
        e_desc, cand = bad[0]
        more = f" (+{len(bad) - 1} more)" if len(bad) > 1 else ""
        shown = f"'{cand}'" if cand else "not found in the PI"
        return False, f"Item Description: ERP '{e_desc}', PI {shown}{more}. Please correct.", detail
    by_code = sum(1 for d in detail if d[4] == "code")
    by_word = sum(1 for d in detail if d[4] == "wording")
    how_note = ", ".join(p for p in [
        f"{by_code} by item code" if by_code else "",
        f"{by_word} by wording" if by_word else "",
        f"{len(by_numbers)} by {'quantity/amount' if no_rate else 'quantity/rate/amount'}" if by_numbers else ""] if p)
    note = f"{len(detail)} ERP line(s) verified: {how_note}."
    if by_numbers:
        e_desc, cand = by_numbers[0]
        extra = f" (+{len(by_numbers) - 1} more)" if len(by_numbers) > 1 else ""
        note += (f" Wording differs on {len(by_numbers)}: ERP '{e_desc}' vs "
                 f"PI '{cand or '(no item text on the matched line)'}'{extra} — identified by "
                 f"matching {'quantity and amount' if no_rate else 'quantity, rate and amount'}.")
    for e in erp_described:                       # reported for the observer, not a pass criterion
        es = fabric_specs(_line_text(e))
        ps = fabric_specs(_line_text(pair_of[id(e)])) if id(e) in pair_of else {}
        ew, pw = es.get("weight"), ps.get("weight")
        if ew and pw and ew != pw:
            note += f" Note: fabric weight differs, ERP {ew} vs PI {pw}."
            break
    return True, note, detail


# --- field builders ----------------------------------------------------------
def _fr(key, cfg, erp_v, att_v, matched, note="", checked=True, mandatory=False):
    label = cfg["fields"].get(key, {}).get("label", key)
    return FieldResult(key, label, erp_v, att_v, matched, checked, note, mandatory)


_REVISED = re.compile(r"(?i)\bREVISED(?:\s+(?:DATE|ON))?\s*:?\s*(\d[\w/. -]{5,12}\d)")


def _revised_on(text) -> set:
    """The dates a supplier PI prints right after the word "REVISED"."""
    return {N.parse_date(m.group(1)) for m in _REVISED.finditer(text or "")} - {None}


_PIECES = {"PCS": 1, "DZ": 12, "GRS": 144, "TH": 1000}


def _same_unit(erp: PIDocument, att: PIDocument, qtol: float):
    """The supplier's quantities in the ERP's unit when one side counts in pieces and the other in
    dozens or gross (10 DZ is 120 PCS). Returns (attachment, note). Used only when each side counts
    in one unit throughout and the converted totals really agree, to the 1-2 units allowed counted in
    the smaller unit (2 pieces, not 2 dozen); otherwise nothing is changed and the difference is
    reported as printed."""
    eu, au = ({l.uom for l in d.lines if l.uom} for d in (erp, att))
    if eu == au and len(au) == 1 and None not in (erp.total_quantity, att.total_quantity):
        # lines in gross or dozens above a total in pieces: "45.0 Grs" ... "Total 6480.0 Pcs"
        u, qtys = next(iter(au)), [l.quantity for l in att.lines]
        k = _PIECES.get(u, 1)
        if k > 1 and None not in qtys and abs(sum(qtys) * k - att.total_quantity) < 0.01:
            return (replace(att, total_quantity=sum(qtys)),
                    f"Units converted: PI {N._fmt(att.total_quantity)} PCS is {N._fmt(sum(qtys))} {u}.")
        return att, ""
    if len(eu) != 1 or len(au) != 1 or eu == au or not (eu | au) <= set(_PIECES):
        return att, ""
    e, a = next(iter(eu)), next(iter(au))
    k = _PIECES[a] / _PIECES[e]
    if erp.total_quantity is None or att.total_quantity is None or \
            not qty_match(erp.total_quantity, att.total_quantity * k, min(qtol, qtol * k, 0.01 * erp.total_quantity)):
        return att, ""
    lines = [replace(l, uom=e, quantity=None if l.quantity is None else l.quantity * k,
                     unit_rate=None if l.unit_rate is None else l.unit_rate / k) for l in att.lines]
    return (replace(att, lines=lines, total_quantity=att.total_quantity * k, uoms=[e]),
            f"Units converted: PI {N._fmt(att.total_quantity)} {a} is {N._fmt(att.total_quantity * k)} {e}.")


def _forms(erp, text, ocr=False) -> list:
    """How the number stands in a supplier's text, without the supplier's own prefix."""
    return N.pi_number_forms(erp.pi_number, N.without_prefix(erp.pi_number, text), ocr=ocr)


def written_differently(erp, att) -> str:
    """'' when the supplier document writes the PI number exactly as the ERP does, else how it writes it."""
    want = re.sub(r"\s+", "" if att.ocr else " ", N._as_written(erp.pi_number))
    forms = _forms(erp, att.raw_text, att.ocr)
    if att.ocr:                             # several readings of one page: most of them decide
        same = sum(f == want for f in forms)
        other = [f for f in forms if f != want]
        return "" if same and same >= len(other) else other[0] if other else "not legible"
    if not forms:
        return "" if N.pi_numbers_exact(erp.pi_number, att.pi_number) else att.pi_number or "not legible"
    return "" if forms[0] == want else forms[0]     # the first is the one at the caption


def _pi_number(erp, att, cfg, mandatory) -> FieldResult:
    f = _fr("pi_number", cfg, erp.pi_number or "(blank)", att.pi_number or "(blank)", False, mandatory=mandatory)
    # "IDT/PI/ 211226-6520" is the ERP's 211226-6520 with the supplier's own prefix: accepted (user, 28 Dec 2026).
    # The number behind the prefix still has to be written exactly as in the ERP.
    prefix, printed = N.supplier_prefix(erp.pi_number, att.pi_number), att.pi_number
    if prefix:
        att = replace(att, pi_number=N._as_written(att.pi_number)[len(prefix):])
    same = N._bare(erp.pi_number) == N._bare(att.pi_number) and bool(N._bare(erp.pi_number))
    found = not same and (not att.pi_number or att.number_guess or (att.ocr and N.pi_number_in_text(
        erp.pi_number, att.pi_number, ocr=True))) and N.pi_number_in_text(erp.pi_number, att.raw_text, ocr=att.ocr)
    if not same and not found:
        return f                            # another number, or a longer one: certain.py says how sure that is
    form = written_differently(erp, att)
    if not form:
        f.matched, f.att_value = True, printed if prefix else erp.pi_number
        f.note = (f"The supplier writes it with its own prefix '{prefix.strip()}'." if prefix else
                  "PI number confirmed from the supplier PI text." if found else "")
        return f
    f.att_value = form if form != "not legible" else f.att_value
    f.note = f"PI Number: ERP '{erp.pi_number}', PI '{form}'. The number is not written the same way. Please correct."
    why, want = "", N._as_written(erp.pi_number)
    end = lambda s: s.rstrip(" .,")
    if att.ocr:
        why = f"in this scan it reads '{form}', the ERP has '{erp.pi_number}'"
    elif end(form) != end(want):
        # sent back only for a comma or dot after the number (user, 28 Dec 2026); any other way of writing: a person
        why = f"the PI writes '{form}', the ERP '{erp.pi_number}'"
    elif found and form != end(form):       # "... as per our PI-4455/2026." can be the end of a sentence
        why = f"it has no caption of its own; the PI writes '{form}', the ERP '{erp.pi_number}'"
    else:
        second = _forms(erp, att.second_text)
        if want in _forms(erp, att.raw_text) + second:
            why = f"the PI writes it both as '{form}' and as '{erp.pi_number}'"
        elif (att.second_text or "").strip() and form not in second:
            why = f"two readers of the PI do not agree on how it is written ('{form}')"
    if why:
        f.unclear, f.note = True, f"PI Number: not certain, {why}."
    return f


def other_currency(erp, att, cfg, result) -> None:
    """600 USD is not 600 EUR: with the currency not checked on its own, the amount is not certain then."""
    a, b = (erp.currency or "").upper(), (att.currency or "").upper()
    if a and b and a != b and "currency" in ignored(cfg):
        result.matched, result.unclear = False, True
        result.note = f"Total PI Amount: not certain, the same figure stands in {a} in the ERP and in {b} in the PI."


def compare(erp: PIDocument, att: PIDocument, cfg: dict = None,
            pi_type: Optional[PIType] = None) -> MatchResult:
    cfg = cfg or load_config()
    pi_type = pi_type or erp.pi_type or PIType.ACCESSORIES
    type_key = pi_type.value
    tol = cfg["tolerance"]
    fuzzy = cfg["fuzzy"]
    fields, skip = cfg["fields"], ignored(cfg)

    def enabled(key):
        f = fields.get(key, {})
        return f.get(type_key, False) and (f.get("check", True) or key in skip)

    e_money, a_money = charges.read(erp), charges.read(att)     # before any unit is converted
    if {l.uom for l in erp.lines if l.uom} == {"TH"}:       # counted in thousands: still 1-2 pieces
        att, unit_note = _same_unit(erp, att, tol["quantity_units"])
        tol = {**tol, "quantity_units": tol["quantity_units"] / _PIECES["TH"]}
        cfg = {**cfg, "tolerance": tol}
    else:
        att, unit_note = _same_unit(erp, att, tol["quantity_units"])

    results, desc_detail = [], []
    # The mandatory pass criteria, checked in this order. A PI passes when every one of them matches;
    # what the checklist ignores can neither fail it nor be written in a remark.
    mandatory = list(cfg.get("mandatory_criteria",
                             ["pi_number", "supplier_name", "pi_date", "item_name", "total_amount"]))

    # line matching feeds the item-level fields
    pairs, un_erp, un_att = match_lines(erp.lines, att.lines, cfg)
    lines_readable = bool(att.lines)
    # All ERP lines paired 1:1 -> we can trust strict per-line checks.
    line_level_reliable = lines_readable and len(un_erp) == 0 and len(erp.lines) > 0
    # Totals agree -> a safety net when the two sides itemize differently
    # (suppliers list per work-order; the ERP aggregates by item category).
    totals_agree = (amount_match(erp.total_amount, att.total_amount, tol["amount_usd"])
                    and ("item_quantity" in skip
                         or qty_match(erp.total_quantity, att.total_quantity, tol["quantity_units"])))
    # True when lines were read but cannot be paired 1:1 yet the totals reconcile.
    aggregated_ok = lines_readable and not line_level_reliable and totals_agree

    def mand(key):
        return key in mandatory

    # --- 1. PI Number ---------------------------------------------------------
    # Written the same way on both documents, every dot and comma included (28 Dec 2026).
    if enabled("pi_number"):
        results.append(_pi_number(erp, att, cfg, mand("pi_number")))

    # --- 2. Supplier Name -----------------------------------------------------
    if enabled("supplier_name"):
        m = N.supplier_names_match(erp.supplier_name, att.supplier_name)
        note = ""
        if not m and N.supplier_in_text(erp.supplier_name, att.raw_text):
            # The issuer is printed somewhere other than the line we read (letterhead, signature
            # block, beneficiary line) — that is still the supplier.
            m, note = True, "Supplier name confirmed from the supplier PI text."
        elif not m:
            note = (f"Supplier Name: ERP '{erp.supplier_name}', PI '{att.supplier_name}'. "
                    f"Please correct.")
        own = cfg.get("own_company_names") or ["ANANTA"]
        if m and att.raw_text and not any(str(o).upper() in att.raw_text.upper() for o in own):
            who = "/".join(str(o).title() for o in own)
            note = (note + (f" Note: the buyer's name ({who}) could not be read in this scan." if att.ocr
                            else f" Note: this supplier PI does not name {who} as the buyer.")).strip()
        results.append(_fr("supplier_name", cfg, erp.supplier_name or "(blank)",
                           att.supplier_name or (erp.supplier_name if m else "(blank)"), m,
                           note=note, mandatory=mand("supplier_name")))

    # --- 3. PI Date -----------------------------------------------------------
    if enabled("pi_date"):
        m = bool(erp.pi_date and att.pi_date and erp.pi_date == att.pi_date)
        shown, note = att.pi_date, ""
        if erp.pi_date and not m and not att.ocr and erp.pi_date in _revised_on(att.raw_text):
            m, shown = True, erp.pi_date
            note = "The PI prints this as its revised date" + (
                f"; it was first issued on {att.pi_date.isoformat()}." if att.pi_date else ".")
        results.append(_fr("pi_date", cfg,
                           erp.pi_date.isoformat() if erp.pi_date else None,
                           shown.isoformat() if shown else None, m, note=note,
                           mandatory=mand("pi_date")))

    # --- 4. Item Description --------------------------------------------------
    if enabled("item_name"):
        desc_m, desc_note, desc_detail = describe_lines(erp, att, pairs, cfg,
                                                        totals_agree=totals_agree)
        if desc_m is None:
            # No descriptions on the ERP side — fall back to structural evidence (pairing or
            # reconciled totals), which is all the data supports.
            if not lines_readable:
                results.append(_fr("item_name", cfg, f"{len(erp.lines)} line(s)", "(not read)", False,
                                   note="Item Description: attachment line items could not be read. "
                                        "Please correct.", mandatory=mand("item_name")))
            elif line_level_reliable or aggregated_ok:
                results.append(_fr("item_name", cfg, f"{len(erp.lines)} line(s)",
                                   f"{len(att.lines)} line(s)", True, mandatory=mand("item_name")))
            else:
                results.append(_fr("item_name", cfg, f"{len(erp.lines)} line(s)",
                                   f"{len(att.lines)} line(s)", False,
                                   note=f"Item Description: {len(un_erp)} ERP line(s) had no matching "
                                        f"item in the PI and totals do not reconcile. Please correct.",
                                   mandatory=mand("item_name")))
        else:
            erp_show = "; ".join(d[0] for d in desc_detail[:3]) + ("; …" if len(desc_detail) > 3 else "")
            att_show = "; ".join([d[1] for d in desc_detail[:3] if d[1]]) or \
                       (f"{len(att.lines)} line(s) read" if att.lines else "(no line items read)")
            results.append(_fr("item_name", cfg, erp_show, att_show, desc_m,
                               note=desc_note, mandatory=mand("item_name")))
            other = [(d[0], d[1]) for d in desc_detail if not d[4]]
            told = next((x for x in other if x[1]), None)       # a line with a text on both sides
            if not desc_m and told:
                results[-1].say = (remark.item(told[0]), remark.item(told[1]), len(other) - 1)

    # --- 5. Total Quantity ----------------------------------------------------
    if enabled("item_quantity"):
        # A quantity that could not be read is never assumed from lines that look alike: the supplier
        # may print a different total under them.
        m = qty_match(erp.total_quantity, att.total_quantity, tol["quantity_units"])
        note = unit_note or att.quantity_note
        if not m:
            note = (f"Total Quantity: ERP total {N._fmt(erp.total_quantity)}, "
                    f"PI total {N._fmt(att.total_quantity)}. Please correct.")
        results.append(_fr("item_quantity", cfg, erp.total_quantity, att.total_quantity, m,
                           note=note, mandatory=mand("item_quantity")))
        eu, au = (list(d.uoms) if len(d.uoms or []) == 1 else [] for d in (erp, att))
        if not m and eu and eu != au and None not in (erp.total_quantity, att.total_quantity):
            # counted in different units, or the PI's is not known: a bare figure would mislead
            results[-1].say = tuple(remark.quantity(d.total_quantity, u) for d, u in ((erp, eu), (att, au)))

    # --- Total PI Amount ------------------------------------------------------
    if enabled("total_amount"):
        m = amount_match(erp.total_amount, att.total_amount, tol["amount_usd"])
        note = "" if m else (f"Total PI Amount: ERP {N._fmt(erp.total_amount)}, "
                             f"PI {N._fmt(att.total_amount)}. Please correct.")
        results.append(_fr("total_amount", cfg, erp.total_amount, att.total_amount, m,
                           note=note, mandatory=mand("total_amount")))

        if m:
            other_currency(erp, att, cfg, results[-1])
        if att.amount_conflict and not att.ocr:
            results[-1].matched, results[-1].unclear = False, True
            results[-1].note = f"Total PI Amount: not certain, {att.amount_conflict}."

    # --- additional checks -----------------------------------------------------
    # Fabric-only specs (per matched line)
    for key, attr, label in [("consumption", "consumption", "Consumption"),
                             ("construction", "construction", "Construction"),
                             ("fabric_width", "width", "Fabric Width"),
                             ("gsm", "gsm", "GSM")]:
        if enabled(key):
            m, note, say = _compare_line_attr(pairs, attr, tol)
            results.append(_fr(key, cfg, "per-line", "per-line", m, note=note,
                               mandatory=mand(key)))
            results[-1].say = say

    # UOM
    if enabled("uom"):
        allowed = set(cfg["uom"][type_key])
        erp_u, att_u = set(erp.uoms), set(att.uoms)
        # match if they share UOMs and ERP UOMs are allowed for the type
        shared = bool(erp_u & att_u) if (erp_u and att_u) else False
        bad = erp_u - allowed
        m = shared and not bad
        note = ""
        if not m:
            if bad:
                note = f"UOM: ERP uses {sorted(bad)} which is not valid for {type_key}. Please correct."
            else:
                note = f"UOM: ERP {sorted(erp_u) or '(blank)'}, PI {sorted(att_u) or '(blank)'}. Please correct."
        results.append(_fr("uom", cfg, sorted(erp_u), sorted(att_u), m, note=note,
                           mandatory=mand("uom")))
        if bad and att_u:
            results[-1].say = (f"{', '.join(sorted(bad))} (not allowed for {type_key})", ", ".join(sorted(att_u)))

    # Item Rate (per matched line, unit-normalized)
    if enabled("item_rate"):
        if line_level_reliable:
            bad = [(e, a) for e, a in pairs
                   if e.unit_rate is not None and a.unit_rate is not None
                   and not rate_match(e.unit_rate, a.unit_rate, tol["rate_rel"])]
            m = not bad
            note = ""
            if bad:
                e, a = bad[0]
                note = (f"Item Rate: ERP {N._fmt(e.unit_rate)}, PI {N._fmt(a.unit_rate)}"
                        f"{' (+%d more)' % (len(bad)-1) if len(bad) > 1 else ''}. Please correct.")
            erp_rates = sorted({round(e.unit_rate, 4) for e, _ in pairs if e.unit_rate is not None})
            att_rates = sorted({round(a.unit_rate, 4) for _, a in pairs if a.unit_rate is not None})
            results.append(_fr("item_rate", cfg, erp_rates or "per-line", att_rates or "per-line",
                               m, note=note, mandatory=mand("item_rate")))
            if bad:
                results[-1].say = (remark.rate(bad[0][0].unit_rate, erp.currency or "USD"),
                                   remark.rate(bad[0][1].unit_rate, att.currency or "USD"), len(bad) - 1)
        elif aggregated_ok:
            # lines itemized differently but totals reconcile -> rate verified at total level
            results.append(_fr("item_rate", cfg, "per-line", "reconciled at total", True,
                               mandatory=mand("item_rate")))
        elif totals_agree and len(erp.lines) == 1 and erp.lines[0].unit_rate is not None:
            # one item, and its quantity and total both agree, so the price can only be the same
            results.append(_fr("item_rate", cfg, [round(erp.lines[0].unit_rate, 4)],
                               "follows from quantity and total", True, mandatory=mand("item_rate")))
        else:
            results.append(_fr("item_rate", cfg, "per-line", "(not read)", not erp.lines,
                               note="" if not erp.lines else
                               "Item Rate: attachment rates could not be matched and totals do not "
                               "reconcile. Please correct.", mandatory=mand("item_rate")))

    # Discount and additional charges (see charges.py)
    if enabled("discount_charge"):
        v = charges.compare(erp, att, e_money, a_money, tol["amount_usd"])
        results.append(_fr("discount_charge", cfg, e_money.beside if e_money.beside is not None else erp.discount_charge or 0.0,
                           a_money.beside if a_money.beside is not None else att.discount_charge or 0.0,
                           v.matched, note=v.note, mandatory=mand("discount_charge")))
        results[-1].unclear, results[-1].say = v.unclear, v.say
    if enabled("additional_charges"):
        v = charges.consistent(e_money, a_money)
        results.append(_fr("additional_charges", cfg, e_money.said(), a_money.said(), v.matched, note=v.note,
                           mandatory=mand("additional_charges")))
        results[-1].unclear = v.unclear

    # Currency — these PIs transact in USD, so a blank (unreadable) currency is
    # treated as USD rather than failed; only an explicit DIFFERENT currency is a mismatch.
    if enabled("currency"):
        default_cur = str(cfg.get("default_currency", "USD")).upper()
        ec = (erp.currency or default_cur).upper()
        ac = (att.currency or default_cur).upper()
        m = (ec == ac)
        note = "" if m else (f"Currency: ERP {ec}, PI {ac}. Please correct.")
        results.append(_fr("currency", cfg, ec, ac, m, note=note, mandatory=mand("currency")))

    # HS Code — applicable only where the ERP states one. When ERP has HS code(s)
    # but the attachment does not, flag as a missing field; when both have them, they
    # must overlap; when neither has them, the check does not apply.
    if enabled("hs_code"):
        e_hs = list(erp.hs_codes or [])
        a_hs = list(att.hs_codes or [])
        if not e_hs and not a_hs:
            results.append(_fr("hs_code", cfg, "(none)", "(none)", True, checked=False))
        elif not e_hs:
            # attachment states an HS code, ERP does not — informational, not a failure
            results.append(_fr("hs_code", cfg, "(none)", a_hs, True, checked=False))
        elif not a_hs:
            results.append(_fr("hs_code", cfg, e_hs, "(missing)", False,
                               note="HS Code: present in ERP but not found in the attachment. Please correct."))
        else:
            m = N.hs_codes_match(e_hs, a_hs)
            note = "" if m else "HS Code: ERP and attachment HS codes differ. Please correct."
            results.append(_fr("hs_code", cfg, e_hs, a_hs, m, note=note))

    # ignored fields: shown for information where the two documents differ, nothing more
    results = [r for r in results if r.field_key not in skip or not (
        r.matched or r.att_value in (None, "", [], "(not read)", "per-line") or r.erp_value in (None, "", [], "per-line"))]
    for r in results:
        if r.field_key in skip:
            read = all(v not in (None, "", [], "(blank)", "(not read)") for v in (r.erp_value, r.att_value))
            r.note = "Ignored, not part of the result." + (" The two documents differ here." if read and not r.matched else "")
            r.checked, r.matched, r.say = False, True, None

    # Mathematical validation layer (spec: math checks). Evidence shown in the report; it can only
    # RESCUE a field that reconciles mathematically (e.g. totals agree within rounding) — rule 6 —
    # never introduce a new mismatch.
    math = validate_math(erp, att, cfg)
    apply_rescue(results, math)
    for r in results:                       # an amount that only the rounding rule accepted, too
        if r.field_key == "total_amount" and r.matched:
            other_currency(erp, att, cfg, r)

    # No PI passes on partial validation: every mandatory criterion must have been verified and
    # matched. A mandatory field switched off in the checklist is reported as NOT VERIFIED, so
    # turning a check off can never turn a send-back into a pass.
    verified = {r.field_key for r in results}
    for key in mandatory:
        if key in verified:
            continue
        label = cfg["fields"].get(key, {}).get("label", key)
        results.append(_fr(key, cfg, "(not verified)", "(not verified)", False,
                           note=f"{label}: mandatory check is switched off in the checklist — "
                                f"the PI cannot be passed without it. Please correct.",
                           mandatory=True))

    if not att.ocr:                         # the readings of a scan are put to the vote in scancheck.py
        certain.explain(erp, att, results, desc_detail)
        certain.look_again(erp, att, results)
    passed = all(r.matched for r in results if r.checked or r.mandatory)
    mr = MatchResult(pi_number=erp.pi_number or att.pi_number, pi_type=pi_type,
                     passed=passed, field_results=results)
    mr.math = math
    # nothing is proven against the supplier, or not even that this is the right document
    wrong = [r for r in mr.mismatches if not r.unclear]
    mr.review = not passed and not att.ocr and (
        not wrong or any(r.unclear for r in results if r.field_key == "pi_number"))
    mr.build_remark()
    return mr


def _compare_line_attr(pairs, attr, tol):
    """(matched, note, what to say in the remark) for a fabric spec across matched line pairs."""
    checked = [(e, a) for e, a in pairs if getattr(e, attr) is not None]
    if not checked:
        return True, "", None   # ERP didn't specify -> nothing to fail on
    bad = []
    for e, a in checked:
        ev, av = getattr(e, attr), getattr(a, attr)
        if av is None:
            bad.append((e, a)); continue
        if isinstance(ev, (int, float)) and isinstance(av, (int, float)):
            if abs(ev - av) > max(abs(ev) * 0.02, 0.5):
                bad.append((e, a))
        else:
            if N.normalize_name(str(ev)) != N.normalize_name(str(av)):
                bad.append((e, a))
    if not bad:
        return True, "", None
    e, a = next((x for x in bad if getattr(x[1], attr) is not None), bad[0])
    label = {"consumption": "Consumption", "construction": "Construction",
             "width": "Fabric Width", "gsm": "GSM"}[attr]
    ev, av = getattr(e, attr), getattr(a, attr)
    return (False, f"{label}: ERP {N._fmt(ev)}, PI {N._fmt(av)}. Please correct.",
            None if av is None else (N._fmt(ev), N._fmt(av), len(bad) - 1))
