import os, sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto.models import PIDocument, LineItem, PIType
from piauto.match.engine import compare, load_config

from strict import ALL as CFG  # noqa: E402


def _doc(source, **kw):
    kw.setdefault("pi_type", PIType.ACCESSORIES)
    return PIDocument(source=source, **kw)


REST = dict(quantity=295, unit_rate=1.0125, amount=298.70, uom="CON")     # the rows have to add up to the total


def _rows(last):
    return [LineItem(quantity=420, unit_rate=1.00, amount=420.00, uom="CON"), LineItem(quantity=560, unit_rate=0.74, amount=414.40, uom="CON"),
            LineItem(**{**REST, "amount": last, "unit_rate": last / 295})]


def _base_pair(**att_over):
    erp = _doc("erp", pi_number="2400116918", pi_date=date(2026, 10, 28),
               supplier_name="Coats Bangladesh Ltd.", total_quantity=1275,
               total_amount=1133.10, uoms=["CON"],
               lines=[LineItem(quantity=560, unit_rate=0.74, amount=414.40, uom="CON"),
                      LineItem(quantity=420, unit_rate=1.00, amount=420.00, uom="CON"),
                      LineItem(**REST)])
    att_kw = dict(pi_number="2400116918", pi_date=date(2026, 10, 28),
                  supplier_name="COATS BANGLADESH LIMITED", total_quantity=1275,
                  total_amount=1133.10, uoms=["CON", "KG"],
                  lines=[LineItem(quantity=420, unit_rate=1.00, amount=420.00, uom="CON"),
                         LineItem(quantity=560, unit_rate=0.74, amount=414.40, uom="CON"),
                         LineItem(**REST)])
    att_kw.update(att_over)
    return erp, _doc("attachment", **att_kw)


def test_clean_match_passes():
    erp, att = _base_pair()
    assert compare(erp, att, CFG).passed


def test_amount_tolerance():
    # 0.08 difference is within the 0.09 tolerance -> still passes
    erp, att = _base_pair(total_amount=1133.18,
                          lines=[LineItem(quantity=420, unit_rate=1.00, amount=420.00, uom="CON"),
                                 LineItem(quantity=560, unit_rate=0.74, amount=414.40, uom="CON"),
                         LineItem(**REST)])
    assert compare(erp, att, CFG).passed


def test_amount_mismatch_fails_with_remark():
    erp, att = _base_pair(total_amount=1140.00, lines=_rows(305.60))
    att.raw_text = (att.raw_text or "") + "\nSub Total 1,140.00\nTotal Amount 1,140.00"
    mr = compare(erp, att, CFG)
    assert not mr.passed
    assert "Total PI Amount" in mr.remark


def test_quantity_tolerance():
    erp, att = _base_pair(total_quantity=1273)   # diff of 2 -> within tolerance
    assert compare(erp, att, CFG).passed


def test_wrong_pi_number_fails():
    erp, att = _base_pair(pi_number="9999999")
    mr = compare(erp, att, CFG)
    assert not mr.passed
    assert any(f.field_key == "pi_number" and not f.matched for f in mr.field_results)


def test_wrong_date_fails():
    erp, att = _base_pair(pi_date=date(2026, 10, 29))
    assert not compare(erp, att, CFG).passed


def test_supplier_mismatch_fails():
    erp, att = _base_pair(supplier_name="YKK Bangladesh Pte Ltd")
    assert not compare(erp, att, CFG).passed


def test_aggregation_path_passes_when_totals_reconcile():
    # ERP has 2 aggregated lines, attachment has 3 differently-split lines; totals match.
    erp = _doc("erp", pi_number="X1", pi_date=date(2026, 1, 1), supplier_name="Acme Ltd",
               total_quantity=300, total_amount=300.0, uoms=["PCS"],
               lines=[LineItem(quantity=200, unit_rate=1.0, amount=200.0, uom="PCS"),
                      LineItem(quantity=100, unit_rate=1.0, amount=100.0, uom="PCS")])
    att = _doc("attachment", pi_number="X1", pi_date=date(2026, 1, 1), supplier_name="Acme Ltd",
               total_quantity=300, total_amount=300.0, uoms=["PCS"],
               lines=[LineItem(quantity=150, unit_rate=1.0, amount=150.0, uom="PCS"),
                      LineItem(quantity=150, unit_rate=1.0, amount=150.0, uom="PCS")])
    assert compare(erp, att, CFG).passed


def test_unreadable_attachment_lines_fail_item_name():
    erp, att = _base_pair(lines=[], total_amount=999.0, total_quantity=1)
    mr = compare(erp, att, CFG)
    assert not mr.passed


def test_blank_currency_defaults_usd_and_passes():
    # neither side states a currency -> treated as USD, must not fail the PI
    erp, att = _base_pair()
    mr = compare(erp, att, CFG)
    cf = next(f for f in mr.field_results if f.field_key == "currency")
    assert cf.checked and cf.matched
    assert mr.passed


def test_explicit_currency_mismatch_fails():
    erp, att = _base_pair()
    erp.currency = "USD"; att.currency = "BDT"
    mr = compare(erp, att, CFG)
    assert not mr.passed
    assert any(f.field_key == "currency" and not f.matched for f in mr.field_results)


def test_hs_code_not_applicable_when_absent():
    erp, att = _base_pair()               # no hs codes on either side
    mr = compare(erp, att, CFG)
    hf = next(f for f in mr.field_results if f.field_key == "hs_code")
    assert not hf.checked                 # informational, never fails
    assert mr.passed


def test_hs_code_missing_in_attachment_fails():
    erp, att = _base_pair()
    erp.hs_codes = ["54011000"]; att.hs_codes = []
    mr = compare(erp, att, CFG)
    assert not mr.passed
    assert any(f.field_key == "hs_code" and not f.matched for f in mr.field_results)


def test_hs_code_prefix_match_passes():
    erp, att = _base_pair()
    erp.hs_codes = ["54011000"]; att.hs_codes = ["540110"]   # 6-digit intl vs 8-digit national
    mr = compare(erp, att, CFG)
    hf = next(f for f in mr.field_results if f.field_key == "hs_code")
    assert hf.matched and mr.passed


def test_fabric_adds_specs():
    cfg = CFG
    erp = _doc("erp", pi_type=PIType.FABRIC, pi_number="F1", pi_date=date(2026, 1, 1),
               supplier_name="Mill Ltd", total_quantity=100, total_amount=100.0, uoms=["YDS"],
               lines=[LineItem(quantity=100, unit_rate=1.0, amount=100.0, uom="YDS", gsm=180)])
    att = _doc("attachment", pi_type=PIType.FABRIC, pi_number="F1", pi_date=date(2026, 1, 1),
               supplier_name="Mill Ltd", total_quantity=100, total_amount=100.0, uoms=["YDS"],
               lines=[LineItem(quantity=100, unit_rate=1.0, amount=100.0, uom="YDS", gsm=200)])
    mr = compare(erp, att, cfg, pi_type=PIType.FABRIC)
    assert not mr.passed
    assert any(f.field_key == "gsm" and not f.matched for f in mr.field_results)


def test_different_fabric_never_passes_on_matching_numbers():
    def pair(att_desc):
        mk = lambda d: [LineItem(item_name=d, quantity=100, unit_rate=1.0, amount=100.0, uom="YDS")]
        kw = dict(pi_type=PIType.FABRIC, pi_number="F1", pi_date=date(2026, 1, 1),
                  supplier_name="Mill Ltd", total_quantity=100, total_amount=100.0, uoms=["YDS"])
        return compare(_doc("erp", lines=mk("98% COTTON 2% SPANDEX 240 GSM"), **kw),
                       _doc("attachment", lines=mk(att_desc), **kw), CFG, pi_type=PIType.FABRIC)
    assert not pair("98% POLYESTER 2% SPANDEX 240 GSM").passed
    same = pair("C/SP 98/2 245G/M2")
    assert same.passed
    item = next(f for f in same.field_results if f.field_key == "item_name")
    assert "ERP 240 GSM vs PI 245 GSM" in item.note      # shown to the observer, never hidden


def test_return_remark_names_only_the_mismatches():
    erp, att = _base_pair(total_amount=1140.00, lines=_rows(305.60), pi_number="")
    att.raw_text = (att.raw_text or "") + "\nSub Total 1,140.00\nTotal Amount 1,140.00"
    mr = compare(erp, att, CFG)
    r = mr.build_short_remark()
    # the PI number was not read, so it is not held against the supplier
    assert r == "Please correct the Total PI Amount. ERP: USD 1,133.10, PI: USD 1,140.00."
    ok = compare(*_base_pair(), CFG)
    assert ok.build_short_remark() == ""
