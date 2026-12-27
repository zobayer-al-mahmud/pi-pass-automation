"""Audit of 23 Dec 2026: real ERP Previews and supplier PIs, through the real reader and engine.

``real_pairs/truth.json`` holds what each supplier document says, typed in by hand from the
documents themselves, so a reading error cannot confirm itself. Nothing here is mocked: the
tampering tests change the text of a real document and re-read it through the normal path.
"""
import copy
import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto.extract import ocr, router
from piauto.livecheck import _detect_type
from piauto.match.engine import compare, load_config
from piauto.match.scancheck import compare_scan
from piauto.parse import normalize as N
from piauto.parse.pi_parser import parse_pi_file

HERE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "real_pairs")
with open(os.path.join(HERE, "truth.json"), encoding="utf-8") as _f:
    TRUTH = json.load(_f)
CFG = load_config()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strict import ALL  # noqa: E402 - the checklist with every field switched on
_EXTRACT = router.extract
_seen = {}


def _extract(path):
    if path not in _seen:
        _seen[path] = _EXTRACT(path)
    ex = _seen[path]
    return {**ex, "warnings": list(ex.get("warnings", []))}


@pytest.fixture(autouse=True)
def _cached_extraction(monkeypatch):
    monkeypatch.setattr(router, "extract", _extract)       # same result, each file opened once


_parsed = {}


def _docs(k):
    if k not in _parsed:
        _parsed[k] = _parse(k)
    return copy.deepcopy(_parsed[k])


def _parse(k):
    erp = parse_pi_file(os.path.join(HERE, TRUTH[k]["erp"]), source="erp")
    kind = _detect_type(erp)
    pi = parse_pi_file(os.path.join(HERE, TRUTH[k]["pi"]), source="attachment", pi_type=kind)
    if pi.scan:                                             # as in a real run: several readings are compared
        pi = compare_scan(erp, pi, CFG, kind)[0]
    return erp, pi, kind


@pytest.mark.parametrize("k", sorted(TRUTH))
def test_document_is_read_exactly_and_judged_correctly(k):
    t = TRUTH[k]
    erp, pi, kind = _docs(k)
    assert N.pi_numbers_match(erp.pi_number, k)
    assert N.pi_numbers_match(pi.pi_number, k) or N.pi_number_in_text(k, pi.raw_text)
    assert pi.pi_date.isoformat() == t["date"]
    assert pi.total_quantity == t["quantity"]
    assert pi.total_amount == pytest.approx(t["amount"], abs=0.001)
    # a letterhead without "Ltd" is confirmed from the text, as compare() does
    assert t["supplier"] in pi.supplier_name.upper() or (
        not pi.supplier_name and N.supplier_in_text(t["supplier"], pi.raw_text))
    assert (pi.currency or "USD") == "USD"
    mr = compare(erp, pi, CFG, pi_type=kind)
    assert [f.field_key for f in mr.mismatches] == t["fails"], mr.remark
    assert mr.passed == (not t["fails"])


def _tampered(k, monkeypatch, change):
    path = os.path.join(HERE, TRUTH[k]["pi"])
    ex = _extract(path)
    text, changed = change(ex["text"]), []

    def third(p, real=ocr.third_reading):
        r = real(p)
        changed.append(change(r) != r)
        return change(r)
    tables = [[[change(c) if isinstance(c, str) else c for c in row] for row in g] for g in ex["tables"]]
    erp, _, kind = _docs(k)
    with monkeypatch.context() as m:
        fake = {**ex, "text": text, "tables": tables, "warnings": []}
        if ex.get("readings"):                          # a scan: every reading sees the change
            fake["readings"] = [change(r) for r in ex["readings"]]
        m.setattr(ocr, "third_reading", third)

        def as_scan(p, real=router.read_as_scan):       # a badly read hidden text: the page is read again
            r = real(p)
            changed.extend(change(x) != x for x in r["readings"])
            return {**r, "text": change(r["text"]), "readings": [change(x) for x in r["readings"]]}
        m.setattr(router, "read_as_scan", as_scan)
        m.setattr(router, "extract", lambda p: fake)
        pi = parse_pi_file(path, source="attachment", pi_type=kind)
    assert any(changed) or any(change(r) != r for r in ex.get("readings") or [ex["text"]]), \
        "the tampering did not change the document"
    return compare(erp, pi, CFG, pi_type=kind)


GOOD = [k for k in sorted(TRUTH) if not TRUTH[k]["fails"]]


@pytest.mark.parametrize("k", GOOD)
def test_a_changed_pi_number_is_caught(k, monkeypatch):
    last = re.search(r"\d(?=\D*$)", k)
    other = k[:last.start()] + str((int(last.group()) + 1) % 10) + k[last.end():]
    printed = r"\s?".join(map(re.escape, k))               # a scan can read "2B772/ 26"
    run, new = (re.search(r"\d+(?=\D*$)", x).group() for x in (k, other))

    def change(s):                                         # the letters can be misread: "PY261214"
        s = re.sub(printed, other, s)
        return s.replace(run, new) if len(run) > 4 else s
    mr = _tampered(k, monkeypatch, change)
    assert "pi_number" in [f.field_key for f in mr.mismatches]


def _amount_forms(v):
    return [f"{v:,.2f}", f"{v:.2f}"]


@pytest.mark.parametrize("k", GOOD)
def test_a_changed_total_amount_is_caught(k, monkeypatch):
    """Two dollars more on every printed total, small against a 60,000 dollar PI."""
    v = TRUTH[k]["amount"]

    def change(s):
        for a, b in zip(_amount_forms(v), _amount_forms(v + 2)):
            s = re.sub(r"(?<![\d,.])" + re.escape(a) + r"(?!\d)", b, s)
            s = re.sub(r"(?<![\d,.])" + re.escape(a[0]) + r" (?=[\d,])" + re.escape(a[1:]) + r"(?!\d)", b[0] + " " + b[1:], s)
        return re.sub(r"(?i)(in\s*words?|say|USD [A-Z]+ ).*", "", s)
    mr = _tampered(k, monkeypatch, change)
    assert "total_amount" in [f.field_key for f in mr.mismatches]


@pytest.mark.parametrize("k", GOOD)
def test_a_changed_total_quantity_is_caught_when_it_is_checked(k, monkeypatch):
    q = TRUTH[k]["quantity"]
    erp, pi, kind = _docs(k)
    for wrong in (q + 3, q - 3, q * 10):
        pi.total_quantity = wrong
        assert "item_quantity" in [f.field_key for f in compare(erp, pi, ALL, pi_type=kind).mismatches]
        assert compare(erp, pi, CFG, pi_type=kind).passed       # ignored since 27 Dec 2026


@pytest.mark.parametrize("k", GOOD)
def test_a_changed_date_supplier_or_currency_is_caught(k):
    import datetime
    erp, pi, kind = _docs(k)
    pi.pi_date += datetime.timedelta(days=1)
    assert not compare(erp, pi, CFG, pi_type=kind).passed
    erp, pi, kind = _docs(k)
    erp.supplier_name = "ZENITH GLOBAL " + erp.supplier_name.split(" ", 1)[-1]
    assert not compare(erp, pi, CFG, pi_type=kind).passed
    erp, pi, kind = _docs(k)
    pi.currency = "BDT"
    assert not compare(erp, pi, CFG, pi_type=kind).passed


def test_no_pi_passes_with_another_pis_attachment():
    """Wrong pairing: every ERP Preview against the other attachments of the same supplier, which
    are the ones most alike."""
    docs = {k: _docs(k) for k in TRUTH}
    tried = 0
    for a, (erp, _, kind) in docs.items():
        for b, (_, pi, _) in docs.items():
            if a != b and TRUTH[a]["supplier"] == TRUTH[b]["supplier"]:
                tried += 1
                mr = compare(erp, pi, CFG, pi_type=kind)
                assert not mr.passed, (a, b)
                assert "pi_number" in [f.field_key for f in mr.mismatches], (a, b)
    assert tried > 80


# --- rules behind the fixes ------------------------------------------------------------------
def test_pi_numbers_are_never_matched_inside_longer_ones():
    for a, b in [("CY261207", "CY2612070"), ("K2612213", "12213"), ("14718521", "4718521"),
                 ("PI/FNJ-1936-AT/2026", "PI/FNJ-1936-BT/2026"), ("PI-029551/2026", "PI-029551/2025")]:
        assert not N.pi_numbers_match(a, b), (a, b)
    assert N.pi_numbers_match("TZBD- Z032766", "TZBD-Z032766")
    assert not N.pi_number_in_text("CY261207", "replaces PI CY261207")


def test_supplier_names_need_a_distinctive_word():
    assert not N.supplier_names_match("COATS BANGLADESH LTD", "AMANN BANGLADESH LTD")
    assert not N.supplier_names_match("NICE DENIM MILLS LTD", "NICE FABRIC MILLS LTD")
    assert not N.supplier_names_match("A&E (BANGLADESH) LTD", "F & J ACCESSORIES")
    assert not N.supplier_in_text("XYZ ACCESSORIES", "Accessories for 100% Export Oriented Industry")
    assert N.supplier_names_match("A&E (BANGLADESH) LTD", "American & Efird (Bangladesh) Ltd.")
    assert N.supplier_names_match("COATS BANGLADESH LTD.", "Coats Bangladesh Limited")


def test_a_brand_in_an_item_line_is_not_the_supplier():
    from piauto.parse.pi_parser import parse_text
    d = parse_text("ACME ZIPPERS LTD\nPROFORMA INVOICE NO: AZ-10023 DATE: 01-Dec-2026\n"
                   "1 Zipper with YKK Logo 100 Pcs 0.50 50.00\n", source="attachment")
    assert "YKK" not in d.supplier_name.upper()


def test_amounts_in_words():
    for s, v in [("In Words: TWO THOUSAND NINE HUNDRED EIGHTY-THREE AND CENTS FIFTY-EIGHT ONLY", 2983.58),
                 ("Amount in words: ELEVEN THOUSAND EIGHT HUNDRED TWELVE AND FIFTY CELNTS ONLY", 11812.50),
                 ("In Word: Twenty Three Thousand Two Hundred Forty Three And Fifty only", 23243.50),
                 ("In words: ONE THOUSAND TWO HUNDRED AND FIFTY ONLY", 1250.0),
                 ("IN WORD: US Dollar Two Hundred One and Cents Five Zero Only.", 201.50),
                 ("IN WORD: US Dollar Two Hundred One and Cents Five Only.", 201.05)]:
        assert N.parse_amount_words(s) == pytest.approx(v), s


def test_rounding_never_excuses_a_real_difference():
    from piauto.match.mathcheck import round_tolerance
    tol = CFG["tolerance"]
    assert round_tolerance(tol, 60843.0, 60790.0) < 1        # was 60 dollars
    assert round_tolerance(tol, 7.12, 7.95) < 0.5
    assert round_tolerance(tol, 600.0, 600.90) == 1.0        # whole-dollar presentation


def test_yards_are_allowed_for_accessories():
    erp, pi, kind = _docs("PI#VN-NOV-26")
    assert kind.value == "accessories" and erp.uoms == ["YDS"]
    assert compare(erp, pi, CFG, pi_type=kind).passed
    pi.uoms = ["PCS"]                                       # the supplier sells by the piece
    assert compare(erp, pi, CFG, pi_type=kind).passed       # the unit is ignored since 27 Dec 2026
    strict = copy.deepcopy(CFG)
    strict["fields"]["uom"]["check"] = True                 # and compared again when switched on
    assert [f.field_key for f in compare(erp, pi, strict, pi_type=kind).mismatches] == ["uom"]


def test_manufacturing_is_not_a_company_name():
    tic = "TIC MANUFACTURING (BANGLADESH) LTD."
    assert N.supplier_names_match(tic, "TICManufacturing(Bangladesh)Ltd")
    for other in ("ZENITH GLOBAL MANUFACTURING (BANGLADESH) LTD.", "ABC MANUFACTURING (BANGLADESH) LTD."):
        assert not N.supplier_names_match(other, "TICManufacturing(Bangladesh)Ltd")
        assert not N.supplier_names_match(tic, other)


def test_the_quantity_allowance_is_in_the_smaller_unit():
    """1-2 pieces, also when the ERP counts in thousands (98.4 TH) or dozens."""
    from dataclasses import replace
    erp, pi, kind = _docs("6482717")
    for off, ok in ((0, True), (2, True), (-2, True), (3, False), (100, False), (900, False)):
        assert compare(erp, replace(pi, total_quantity=98400.0 + off), ALL, pi_type=kind).passed is ok, off
    from piauto.models import LineItem, PIDocument
    from piauto.match.engine import _same_unit
    dz = PIDocument(lines=[LineItem(uom="DZ", quantity=100)], total_quantity=100)
    for pcs, ok in ((1200, True), (1202, True), (1206, False), (1212, False)):
        att = PIDocument(lines=[LineItem(uom="PCS", quantity=pcs)], total_quantity=pcs)
        assert bool(_same_unit(dz, att, 2)[1]) is ok, pcs


def test_another_kind_of_item_is_reported_even_under_the_same_code():
    """211226-6520: sent back by the human check, everything but the item's name agrees."""
    erp, pi, kind = _docs("211226-6520")
    mr = compare(erp, pi, CFG, pi_type=kind)
    assert [f.field_key for f in mr.mismatches] == ["item_name"]
    assert "PRICE TAG" in mr.remark and "HANGTAG" in mr.remark
    for l in pi.lines:                       # the same PI with the ERP's word passes
        l.item_name, l.description = (s.replace("RFID HANGTAG", "PRICE TAG") for s in (l.item_name, l.description))
    assert compare(erp, pi, CFG, pi_type=kind).passed


@pytest.mark.parametrize("a,b,differs", [
    ("PRICE TAG IDTMXP-HT202", "IDTMXP-HT202 RFID HANGTAG 42X85 MM", True),
    ("HANG TAG HM1", "Price Ticket HM1", True),
    ("CARE LABEL HM30105", "(Main Label)HM30105", True),
    ("HANG TAG HM1", "HANG-TAG HM1", False),
    ("PRICE TAG HM1", "Hangtag with price HM1", False),
    ("CARE LABEL IDT", "Wash Label", False),
    ("LABEL HM1", "CARE LABEL HM1", False),          # a general word is not another item
    ("STICKER HM1", "(TR 1 26X8", False),
    ("RIVET RI-002", "JI-RI-002, Rivet Button", False),
    ("THREAD 40/2 Used :button hole", "Coats Epic 80T40 3000M", False),
    ("ZIPPER Used :button fly", "YKK zip 5", False)])
def test_item_kinds(a, b, differs):
    assert N.item_kind_conflict(a, b) is differs and N.item_kind_conflict(b, a) is differs


_TWO_UNITS = ("PROFORMA INVOICE\nINVOICE NO. AB/1/2026\nISSUE DATE : 23.12.2026\n"
              "01 Security sticker 31000.00 Pcs 2583.33 Dzn {rate} $ 103.33\n"
              "02 Caution tag 31000.00 Pcs 2583.33 Dzn 0.040 $ 103.33\n"
              "62000.00 Pcs $ 206.67\n(-) Discount = 2.50% $ {disc}\nTotal = $ 201.50\n")


def test_a_quantity_in_pieces_and_dozens_is_read_with_its_own_price():
    from piauto.parse.pi_parser import _stated_charge, parse_text
    d = parse_text(_TWO_UNITS.format(rate="0.040", disc="5.17"), source="attachment")
    assert [(l.description, l.uom, l.quantity, l.unit_rate) for l in d.lines] == [
        ("Security sticker", "DZ", 2583.33, 0.04), ("Caution tag", "DZ", 2583.33, 0.04)]
    assert (d.total_quantity, d.total_amount) == (pytest.approx(5166.66), 201.50)
    assert _stated_charge(d) == -5.17
    # a discount that does not explain the total is not accepted, nor is a price that does not work out
    d = parse_text(_TWO_UNITS.format(rate="0.040", disc="5.47"), source="attachment")
    assert _stated_charge(d) == 0 and d.total_quantity is None
    assert len(parse_text(_TWO_UNITS.format(rate="0.080", disc="5.17"), source="attachment").lines) == 1


def test_a_table_with_two_quantity_columns_uses_the_priced_one():
    from piauto.parse.table_lines import lines_from_tables
    head = ["Sl", "Style No", "Item", "Qty (Pcs)", "Qty ( DZN )", "Price/per Dzn", "Total Amt"]
    foot = [["(-) Discount =", None, None, None, "", "2.50%", "$ 5.17"], ["Total =", None, None, None, "", "", "$ 201.50"]]
    def read(price):
        return lines_from_tables([[head] + [[n, "S1", item, "31000.00 Pcs", "2583.33 Dzn", price, "$ 103.33"]
                                            for n, item in (("01", "Security sticker"), ("02", "Caution tag"))] + foot])
    out = read("0.040")
    assert [(l.description, l.uom, l.quantity) for l in out["lines"]] == [
        ("Security sticker", "DZ", 2583.33), ("Caution tag", "DZ", 2583.33)]
    assert (out["total_amount"], out["discount_charge"]) == (201.50, -5.17)
    assert read("0.00333")["lines"][0].uom == "PCS"
