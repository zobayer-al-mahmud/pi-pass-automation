import os, sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto.models import PIDocument, LineItem, PIType
from piauto.match.engine import compare, load_config
from piauto.match.mathcheck import validate_math

from strict import ALL as CFG  # noqa: E402


def _doc(source, **kw):
    kw.setdefault("pi_type", PIType.ACCESSORIES)
    return PIDocument(source=source, **kw)


def _consistent_pair(**att_over):
    """A pair whose line amounts sum exactly to the stated totals on both sides."""
    erp = _doc("erp", pi_number="PI100", pi_date=date(2026, 1, 1), supplier_name="Acme Ltd",
               total_quantity=300, total_amount=600.0, uoms=["PCS"],
               lines=[LineItem(quantity=200, unit_rate=1.5, amount=300.0, uom="PCS"),
                      LineItem(quantity=100, unit_rate=3.0, amount=300.0, uom="PCS")])
    att_kw = dict(pi_number="PI100", pi_date=date(2026, 1, 1), supplier_name="Acme Ltd",
                  total_quantity=300, total_amount=600.0, uoms=["PCS"],
                  lines=[LineItem(quantity=100, unit_rate=3.0, amount=300.0, uom="PCS"),
                         LineItem(quantity=200, unit_rate=1.5, amount=300.0, uom="PCS")])
    att_kw.update(att_over)
    return erp, _doc("attachment", **att_kw)


def _get(math, key):
    return next((c for c in math.checks if c.key == key), None)


def test_consistent_math_all_pass():
    erp, att = _consistent_pair()
    m = validate_math(erp, att, CFG)
    for k in ("erp_sum_amount", "att_sum_amount", "erp_sum_qty", "att_sum_qty",
              "x_total_amount", "x_total_qty", "x_weighted_avg",
              "erp_line_qty_rate", "att_line_qty_rate"):
        c = _get(m, k)
        assert c is not None, f"missing check {k}"
        assert c.status == "pass", (k, c.status, c.note)


def test_qty_rate_multiply_detects_bad_amount():
    erp, att = _consistent_pair()
    erp.lines[0].amount = 999.0          # 200 x 1.5 = 300, not 999
    m = validate_math(erp, att, CFG)
    assert _get(m, "erp_line_qty_rate").status == "fail"


def test_sum_amount_detects_internal_mismatch():
    erp, att = _consistent_pair()
    erp.total_amount = 650.0             # lines still sum to 600
    m = validate_math(erp, att, CFG)
    assert _get(m, "erp_sum_amount").status == "fail"


def test_mixed_uom_quantity_is_manual_not_fail():
    erp, att = _consistent_pair()
    erp.lines[0].uom = "PCS"; erp.lines[1].uom = "KG"
    m = validate_math(erp, att, CFG)
    assert _get(m, "erp_sum_qty").status == "manual"


def test_rounding_difference_rescues_total_amount():
    # Lines sum to 600 on both sides; only the stated grand total differs by 0.90 (rounding).
    erp, att = _consistent_pair(total_amount=600.90)
    mr = compare(erp, att, CFG)
    assert _get(mr.math, "x_total_amount").status == "pass"          # reconciles within rounding
    taf = next(f for f in mr.field_results if f.field_key == "total_amount")
    assert taf.matched                                               # rescued (rule 6)
    assert mr.passed


def test_real_amount_mismatch_is_not_rescued():
    erp, att = _consistent_pair(total_amount=650.0)
    mr = compare(erp, att, CFG)
    assert _get(mr.math, "x_total_amount").status == "fail"
    taf = next(f for f in mr.field_results if f.field_key == "total_amount")
    assert not taf.matched
    assert not mr.passed


def test_weighted_avg_manual_when_one_side_has_no_lines():
    erp, att = _consistent_pair(lines=[])
    m = validate_math(erp, att, CFG)
    assert _get(m, "x_weighted_avg").status == "manual"


def test_charge_percentage_is_computed():
    erp, att = _consistent_pair()
    erp.discount_charge = 60.0           # 60 / 600 = 10%
    m = validate_math(erp, att, CFG)
    c = _get(m, "erp_charge_pct")
    assert c.status == "pass" and abs(c.computed - 10.0) < 1e-6
