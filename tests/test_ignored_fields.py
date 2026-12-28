"""Unit (UOM) and unit price are ignored since 27 Dec 2026: shown, never a reason to send back."""
import copy
import os
import sys
from dataclasses import replace
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto.match import remark
from piauto.match.engine import compare, ignored, load_config
from piauto.models import LineItem, PIDocument, PIType

CFG = load_config()
STRICT = copy.deepcopy(CFG)
for _k in ("uom", "item_rate"):
    STRICT["fields"][_k]["check"] = True


def _doc(source, unit, rate, name="100% POLYESTER Mesh 105 GSM", qty=800.0, amount=600.0):
    return PIDocument(source=source, pi_number="MT2304426", pi_date=date(2026, 12, 20), supplier_name="MIDLAND TEXTILE",
                      total_quantity=qty, total_amount=amount, uoms=[unit], currency="USD", discount_charge=0.0,
                      raw_text=f"MIDLAND TEXTILE MT2304426 {name}",
                      lines=[LineItem(item_name=name, quantity=qty, unit_rate=rate, amount=amount, uom=unit)])


def _run(att, cfg=CFG, erp=None):
    return compare(erp or _doc("erp", "KG", 0.75), att, cfg, pi_type=PIType.FABRIC)


def test_the_settings_ignore_unit_and_unit_price():
    assert ignored(CFG) == {"uom", "item_rate", "item_quantity", "currency", "hs_code", "consumption",
                            "construction", "fabric_width", "gsm"}
    assert CFG["mandatory_criteria"] == ["pi_number", "supplier_name", "pi_date", "item_name", "total_amount",
                                         "discount_charge", "additional_charges"]     # the last two since 28 Dec 2026


@pytest.mark.parametrize("unit,rate", [("YDS", 0.75), ("KG", 0.95), ("YDS", 75.0), ("", None)])
def test_unit_and_unit_price_never_decide(unit, rate):
    att = _doc("attachment", unit, rate)
    if rate is not None:
        assert not _run(att, STRICT).passed
    mr = _run(att)
    assert mr.passed and not mr.mismatches and remark.from_result(mr) == ""


def test_both_values_are_still_shown():
    by = {f.field_key: f for f in _run(_doc("attachment", "YDS", 0.95)).field_results}
    assert by["uom"].erp_value == ["KG"] and by["uom"].att_value == ["YDS"] and not by["uom"].checked
    assert "Ignored" in by["uom"].note and "differ" in by["uom"].note
    assert by["item_rate"].att_value == [0.95] and not by["item_rate"].checked


@pytest.mark.parametrize("change", [{"total_quantity": 810.0}, {"total_quantity": 0.0}, {"total_quantity": None},
                                    {"discount_charge": 40.0}, {"hs_codes": ["1234.56.78"]}])
def test_nothing_but_the_five_fields_can_fail_a_pi(change):
    mr = _run(replace(_doc("attachment", "YDS", 0.95), **change))
    assert mr.passed and not mr.mismatches and [f.field_key for f in mr.field_results if f.checked] == CFG["mandatory_criteria"]


def test_a_proven_amount_is_still_a_mismatch_and_names_nothing_else():
    att = replace(_doc("attachment", "YDS", 0.95), total_amount=640.0)
    att.lines[0].amount = 640.0
    mr = _run(att)
    assert not mr.passed and not mr.review and [f.field_key for f in mr.mismatches] == ["total_amount"]
    text = remark.from_result(mr)
    assert text == "Please correct the Total PI Amount. ERP: USD 600.00, PI: USD 640.00."


def test_the_same_figure_in_another_currency_is_not_the_same_amount():
    mr = _run(replace(_doc("attachment", "YDS", 0.95), currency="EUR"))
    assert not mr.passed and mr.review and "EUR" in mr.unclear[0].note and remark.from_result(mr) == ""


def test_they_do_not_fail_the_item_description_either():
    """An item identified by its numbers: quantity and amount agree, unit and price are not asked."""
    erp = _doc("erp", "CON", 0.75, name="THREAD OVERLOCK")
    att = _doc("attachment", "PCS", 0.95, name="Coats Astra Epic")
    mr = _run(att, erp=erp)
    note = next(f.note for f in mr.field_results if f.field_key == "item_name")
    assert mr.passed and "quantity and amount" in note and "rate" not in note
    assert "item_name" in [f.field_key for f in _run(att, STRICT, erp).mismatches]
    other = _doc("attachment", "PCS", 0.95, name="Coats Astra Epic", qty=700.0)
    assert not _run(other, erp=erp).passed


def test_the_report_asks_nothing_about_the_unit_price():
    price = {"erp_line_qty_rate", "att_line_qty_rate", "x_weighted_avg"}
    att = _doc("attachment", "YDS", None)
    assert not price & {c.key for c in _run(att).math.checks}
    assert price <= {c.key for c in _run(att, STRICT).math.checks}


def test_an_old_remark_about_the_unit_is_not_repeated():
    checks = [{"key": "uom", "label": "UOM", "erp": "KG", "pi": "YDS", "ok": False},
              {"key": "total_amount", "label": "Total PI Amount", "erp": 600.0, "pi": 640.0, "ok": False}]
    assert "UOM" in remark.from_checks(checks[:1])
    assert remark.from_checks(checks[:1], ignored(CFG)) == ""
    assert "UOM" not in remark.from_checks(checks, ignored(CFG)) and "640" in remark.from_checks(checks, ignored(CFG))


def test_a_main_criterion_cannot_be_ignored():
    cfg = copy.deepcopy(CFG)
    cfg["fields"]["total_amount"]["check"] = False
    assert "total_amount" not in ignored(cfg) and not _run(_doc("attachment", "KG", 0.75), cfg).passed
