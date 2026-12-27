"""The six mandatory pass criteria and the Item Description check (revised criteria, Dec-2026).

PASS requires all six: PI Number, Supplier Name, PI Date, Item Description, Total Quantity,
Total PI Amount. Anything mismatched, missing or unreadable in them is a SEND BACK.
"""
import copy
from dataclasses import replace
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto.models import PIDocument, LineItem, PIType
from piauto.match.engine import compare, load_config

from strict import ALL as CFG  # noqa: E402
SIX = ["pi_number", "supplier_name", "pi_date", "item_name", "item_quantity", "total_amount"]


def _pair(erp_lines, att_lines, att_text="", **over):
    erp = PIDocument(source="erp", pi_type=PIType.ACCESSORIES, pi_number="AN-MWR2612-432A",
                     pi_date=date(2026, 12, 15), supplier_name="WEIXING INDUSTRIAL (BD) CO. LTD",
                     total_quantity=45, total_amount=136.0, uoms=["GRS"], lines=erp_lines)
    att_kw = dict(pi_number="AN-MWR2612-432A", pi_date=date(2026, 12, 15),
                  supplier_name="WEIXING INDUSTRIAL (BD) CO. LTD", total_quantity=45,
                  total_amount=136.0, uoms=["GRS"], lines=att_lines, raw_text=att_text)
    att_kw.update(over)
    att = PIDocument(source="attachment", pi_type=PIType.ACCESSORIES, **att_kw)
    return erp, att


def _erp_lines():
    return [LineItem(item_name="RIVET RI-002/COL 32", description="RIVET RI-002/COL 32",
                     uom="GRS", quantity=40, unit_rate=2.5, amount=100.0),
            LineItem(item_name="SHANK BUTTON JB-024/COL 55", description="SHANK BUTTON JB-024/COL 55",
                     uom="GRS", quantity=5, unit_rate=7.2, amount=36.0)]


def _field(mr, key):
    return next(f for f in mr.field_results if f.field_key == key)


# --- the mandatory set ----------------------------------------------------------------
def test_six_criteria_are_mandatory_and_in_order():
    erp, att = _pair(_erp_lines(), _erp_lines())
    mr = compare(erp, att, CFG)
    order = [f.field_key for f in mr.field_results if f.mandatory]
    assert order == SIX


def test_turning_a_mandatory_check_off_cannot_pass_the_pi():
    cfg = copy.deepcopy(CFG)
    cfg["fields"]["item_quantity"]["check"] = False     # someone disables a mandatory check
    erp, att = _pair(_erp_lines(), _erp_lines())
    mr = compare(erp, att, cfg)
    assert not mr.passed
    assert "mandatory check is switched off" in mr.remark
    assert _field(mr, "item_quantity").mandatory


def test_mandatory_failures_come_first_in_the_remark():
    erp, att = _pair(_erp_lines(), _erp_lines(), total_amount=200.0, currency="BDT")
    att.raw_text += "\nSub Total 200.00\nTotal Amount 200.00"             # the PI bears its own figure out
    att.lines = [replace(l, amount=None) for l in att.lines]
    mr = compare(erp, att, CFG)
    assert not mr.passed
    assert mr.remark.startswith("Total PI Amount:")
    assert [f.field_key for f in mr.mandatory_mismatches] == ["total_amount"]


# --- item description ------------------------------------------------------------------
def test_description_matched_by_item_code():
    # The supplier words the item differently but carries the same code (RI-002 / JB-024).
    att_lines = [LineItem(item_name="JI-RI-002, Rivet Button", description="JI-RI-002, Rivet Button",
                          uom="GRS", quantity=40, unit_rate=2.5, amount=100.0),
                 LineItem(item_name="JB-024 - SAB- SILVER", description="JB-024 - SAB- SILVER",
                          uom="GRS", quantity=5, unit_rate=7.2, amount=36.0)]
    mr = compare(*_pair(_erp_lines(), att_lines), CFG)
    assert _field(mr, "item_name").matched
    assert mr.passed


def test_description_matched_from_the_pi_text_when_lines_are_unlabelled():
    # Supplier line rows carry only "SILVER SILVER 19 MM"; the codes sit elsewhere in the PI.
    att_lines = [LineItem(item_name="SILVER SILVER 8 MM", description="SILVER SILVER 8 MM",
                          uom="GRS", quantity=40, unit_rate=2.5, amount=100.0),
                 LineItem(item_name="SILVER SILVER 17 MM", description="SILVER SILVER 17 MM",
                          uom="GRS", quantity=5, unit_rate=7.2, amount=36.0)]
    text = "RI-020 - SAB- COL 32\nJI-RI-002, Rivet Button\nJB-024 - SAB- COL 55\n"
    mr = compare(*_pair(_erp_lines(), att_lines, att_text=text), CFG)
    assert _field(mr, "item_name").matched


def test_other_wording_is_looked_at_by_a_person_and_never_sent_back():
    # Numbers line up but the supplier PI is for different goods entirely.
    att_lines = [LineItem(item_name="Master Carton 5 Ply 70 54", description="Master Carton 5 Ply 70 54",
                          uom="GRS", quantity=40, unit_rate=2.5, amount=100.0),
                 LineItem(item_name="Top/Bottom 3 Ply 65 50", description="Top/Bottom 3 Ply 65 50",
                          uom="GRS", quantity=5, unit_rate=7.2, amount=36.0)]
    cfg = copy.deepcopy(CFG)
    cfg["descriptions"]["accept_numeric_identity"] = False
    mr = compare(*_pair(_erp_lines(), att_lines), cfg)
    assert not mr.passed and mr.review and mr.remark == ""
    assert _field(mr, "item_name").unclear


def test_an_unreadable_attachment_is_looked_at_by_a_person():
    cfg = copy.deepcopy(CFG)
    for k in ("item_quantity", "item_rate", "uom", "discount_charge", "currency", "hs_code"):
        cfg["fields"][k]["check"] = False
    cfg["mandatory_criteria"].remove("item_quantity")
    mr = compare(*_pair(_erp_lines(), [], att_text=""), cfg)
    assert not mr.passed and mr.review and mr.remark == ""


def test_numeric_identity_accepts_differently_worded_items_and_says_so():
    # The ERP's own wording is a category ("THREAD 40/2 @4000MTR"), the supplier names the
    # product; quantity, rate and amount agree exactly on every line.
    erp_lines = [LineItem(item_name="THREAD 40/2 @4000MTR", description="OVERLOCK", uom="CON",
                          quantity=40, unit_rate=2.5, amount=100.0)]
    att_lines = [LineItem(item_name="Coats EcoVerde Astra 110T27 4000M", description="",
                          uom="CON", quantity=40, unit_rate=2.5, amount=100.0)]
    erp, att = _pair(erp_lines, att_lines, total_quantity=40, total_amount=100.0)
    erp.total_quantity, erp.total_amount = 40, 100.0
    mr = compare(erp, att, CFG)
    f = _field(mr, "item_name")
    assert f.matched and "quantity, rate and amount" in f.note
    assert mr.passed

    strict = copy.deepcopy(CFG)
    strict["descriptions"]["accept_numeric_identity"] = False
    assert not compare(erp, att, strict).passed


# --- the other five still bite -----------------------------------------------------------
def test_real_mismatches_are_still_caught():
    base = _erp_lines()
    for over, expect, text in [
            ({"pi_number": "SOMETHING-ELSE"}, "PI Number", ""),
            ({"pi_date": date(2026, 12, 16)}, "PI Date", "PI Date: 16-Dec-2026"),
            ({"supplier_name": "YKK Bangladesh Pte Ltd"}, "Supplier Name", "YKK Bangladesh Pte Ltd\nFor YKK Bangladesh Pte Ltd"),
            ({"total_quantity": 90}, "Total Quantity", ""),
            ({"total_amount": 400.0}, "Total PI Amount", "Sub Total 400.00\nTotal Amount 400.00")]:
        erp, att = _pair(base, _erp_lines(), **over)
        if expect == "Supplier Name":
            att.raw_text = "RIVET RI-002/COL 32 SHANK BUTTON JB-024 Ananta"
        att.raw_text += "\n" + text
        if expect == "Total PI Amount":
            att.lines = [replace(l, amount=None) for l in att.lines]
        mr = compare(erp, att, CFG)
        assert not mr.passed, over
        assert expect in mr.remark, (over, mr.remark)


def test_supplier_confirmed_from_the_pi_text():
    # The supplier's name was not where the parser looked, but the PI text names it.
    erp, att = _pair(_erp_lines(), _erp_lines(), supplier_name="Ananta Sportswear Ltd.",
                     att_text="")
    att.raw_text = "Name of Beneficiary's: WEIXING INDUSTRIAL (BANGLADESH) CO. LTD"
    mr = compare(erp, att, CFG)
    assert _field(mr, "supplier_name").matched


def test_erp_preview_stops_at_the_subtotal_and_reads_charges():
    """Real capture (skipped when absent): page footers must not leak into item descriptions and a
    bank charge listed under 'Particular' is part of the ERP total."""
    import pytest
    from piauto.parse import erp_layout
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "logs", "erp_capture", "SPBL-PI-2026000563.pdf")
    if not os.path.exists(p):
        pytest.skip("capture not available")
    r = erp_layout.read_erp_preview(p)
    assert len(r["lines"]) == 8
    assert not any("Office" in l.description or "Pridesys" in l.description for l in r["lines"])
    assert r["charges"] == 25.0 and r["total_amount"] == 533.2


def test_charge_is_read_only_when_it_explains_the_total():
    from piauto.models import LineItem as LI, PIDocument as PD
    from piauto.parse.pi_parser import _stated_charge
    d = PD(lines=[LI(amount=96.95)], total_amount=94.53, raw_text="(-) Discount 2.5% = $2.42")
    assert _stated_charge(d) == -2.42
    d.raw_text = "(-) Discount 2.5% = $3.00"          # does not explain the difference: unread
    assert _stated_charge(d) == 0.0
    d.raw_text = "Paid 2.42 earlier"                  # not a charge line
    assert _stated_charge(d) == 0.0
