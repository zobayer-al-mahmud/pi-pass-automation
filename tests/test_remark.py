"""The remark for the merchant: exact fields, both values, and nothing that is not certain."""
import datetime
import os
import re
import sys
from dataclasses import replace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

from piauto.match import remark as R
from piauto.match.engine import compare, load_config
from piauto.models import LineItem, PIDocument
from strict import ALL
from test_real_pairs import TRUTH, _cached_extraction, _docs      # noqa: F401 - the real supplier PIs

CFG = load_config()
SCANS = ("10042272", "26TS168538-11", "PDL/26/", "TFL/PI/2B772/26", "MNS 2026")
TYPED = [k for k in sorted(TRUTH) if not TRUTH[k]["fails"] and not k.startswith(SCANS)]


def test_the_wording():
    one = R.difference("discount_charge", 0.0, 336.0)
    assert R.compose([one]) == "Please correct the Discount/Charge amount. ERP: USD 0.00, PI: USD 336.00."
    two = [R.difference("item_quantity", 3160.0, 3180.0), None, R.difference("total_amount", 1420.5, 1430)]
    assert R.compose(two) == ("Please correct: Total Quantity (ERP: 3,160, PI: 3,180); "
                              "Total PI Amount (ERP: USD 1,420.50, PI: USD 1,430.00).")
    assert R.compose([None]) == R.compose([]) == ""
    assert R.compose([R.difference("pi_date", datetime.date(2026, 12, 11), "2027-01-20")]) == (
        "Please correct the PI Date. ERP: 11-Dec-2026, PI: 20-Jan-2027.")
    assert R.compose([R.difference("item_rate", [], [], (R.rate(0.05), R.rate(0.0475), 2))]) == (
        "Please correct the Item Rate. ERP: USD 0.05, PI: USD 0.0475 and 2 more lines.")
    assert R.difference("total_amount", 5.0, 6.0, None, ("USD", "BDT"))[1:3] == ("USD 5.00", "BDT 6.00")


@pytest.mark.parametrize("key, erp, pi", [
    ("item_quantity", 100.0, None), ("total_amount", 5.0, "(blank)"), ("pi_number", "A1", "(blank)"), ("uom", ["PCS"], []),
    ("item_name", "SHIRT", "3 line(s) read"), ("item_rate", "per-line", "(not read)"), ("gsm", "per-line", "per-line"),
    ("pi_date", "2026-12-01", "no date"), ("total_amount", 5.0, 5.0)])
def test_what_was_not_read_or_not_located_is_not_named(key, erp, pi):
    assert R.difference(key, erp, pi) is None


def test_it_stays_short_typeable_and_never_drops_a_field_silently():
    many = [(f"Field {i}", "x" * 40, "y" * 40, 0) for i in range(6)]
    text = R.compose(many)
    assert len(text) <= R.LIMIT and re.search(r"and \d more fields\.$", text)
    fabric = R.item("96.2 % NYLON 3.8% ELASTANE::N/A::160D*70D+40D::N/A::PLAIN::N/A::135 GM")
    assert fabric == "96.2 % NYLON 3.8% ELASTANE, 160D*70D+40D, PLAIN, 135 GM"
    assert R.item("面料 “Twill” – 58") == '"Twill" - 58' and len(R.item("word " * 40)) <= 70


@pytest.mark.parametrize("k", TYPED)
def test_one_altered_erp_value_gives_exactly_that_remark(k):
    """On every real typed PI: the ERP is off by one value, and the remark names it and nothing else."""
    erp, pi, kind = _docs(k)
    assert R.verdict(compare(erp, pi, CFG, pi_type=kind))[0] == ""
    from piauto.livecheck import _to_text
    day = lambda d: d.strftime("%d-%b-%Y")
    late, dear = erp.pi_date + datetime.timedelta(days=3), erp.total_amount + 77.13
    assert compare(replace(erp, total_quantity=erp.total_quantity * 2 + 50), pi, CFG, pi_type=kind).passed     # not checked
    erp = replace(erp, second_text="")                       # the value is altered by hand, not in the document
    for changed, want in (
            (replace(erp, pi_date=late), f"Please correct the PI Date. ERP: {day(late)}, PI: {day(erp.pi_date)}."),
            (replace(erp, total_amount=dear), f"Please correct the Total PI Amount. ERP: USD {dear:,.2f}, PI: USD {pi.total_amount:,.2f}.")):
        mr = compare(changed, pi, CFG, pi_type=kind)
        text = R.from_result(mr)
        stored = [{"key": f.field_key, "label": f.label, "erp": _to_text(f.erp_value),
                   "pi": _to_text(f.att_value), "ok": f.matched, "say": f.say, "unclear": f.unclear} for f in mr.field_results]
        assert text == want
        assert R.from_checks(stored) == text                 # the recorded check gives the same words
        assert R.typed(text) == text                         # and the ERP can be typed exactly that


def test_a_quantity_in_another_unit_is_given_with_its_unit():
    erp, pi, kind = _docs("6482717")                         # the ERP counts in thousands
    text = R.from_result(compare(replace(erp, total_quantity=50.0), pi, ALL, pi_type=kind))
    assert text == "Please correct the Total Quantity. ERP: 50 TH, PI: 98,400."


def _doc(source, **kw):
    line = LineItem(item_name="Fabric 240 GSM", quantity=100.0, unit_rate=1.0, amount=100.0, uom="YDS")
    base = dict(source=source, pi_number="F1", pi_date=datetime.date(2026, 12, 16), supplier_name="Mill Ltd", total_quantity=100.0,
                total_amount=100.0, uoms=["YDS"], lines=[line], discount_charge=0.0, raw_text="Fabric 240 GSM Mill Ltd F1 Ananta")
    return PIDocument(**{**base, **kw})


def test_a_revised_date_is_a_date_of_the_pi():
    """2026 NOV BUY - 7740139: issued 27 Nov, "REVISED: 16-Dec-2026"."""
    old = datetime.date(2026, 11, 27)
    judge = lambda text: compare(_doc("erp"), _doc("attachment", pi_date=old, raw_text="Fabric 240 GSM Mill Ltd F1 Ananta\n" + text), CFG)
    assert judge("DHAKA  REVISED:  16-Dec-2026").passed
    assert not judge("REVISED: 17-Dec-2026").passed and not judge("Shipment 16-Dec-2026").passed and not judge("").passed


def test_an_adjustment_that_is_only_rounding_is_no_difference():
    """FVB-2026-AC-19: the ERP carries a "PI Adjustment Amount" of -0.23 that brings its rounded lines to the PI's own
    total. Charges decide again since 28 Dec 2026, but both documents ask for the same 41,691.00."""
    erp, pi, kind = _docs("FVB-2026-AC-19(REV-01)")
    for cfg in (CFG, ALL):
        mr = compare(erp, pi, cfg, pi_type=kind)
        f = next(f for f in mr.field_results if f.field_key == "discount_charge")
        assert f.matched and "Rounding only" in f.note and "Discount" not in R.from_result(mr)
    assert compare(erp, pi, CFG, pi_type=kind).passed


def test_the_unit_of_the_weight_is_not_the_unit_of_the_goods():
    from piauto.parse.pi_parser import parse_text
    head = "PROFORMA INVOICE\nCOLOR  Qty  Unit Price  Amount\nORDER NO.  (Y)  C&F  (USD)\nBLACK  2000  2.93  5860.00\n"
    assert parse_text(head + "TOTAL QTY  2000\nTOTAL WEIGHT (KG)  490").uoms == ["YDS"]
    assert parse_text("PROFORMA INVOICE\nYarn 2000 KG  2.93  5860.00\nTOTAL WEIGHT (KG)  490").uoms == ["KG"]
