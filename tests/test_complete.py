"""Everything a document states is read, row by row, and what is not is named (27 Dec 2026). The rows are compared
with the total each supplier printed, so a row that was skipped cannot go unnoticed."""
import json
import os
import sys
from datetime import date

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

from piauto import execlog, livecheck, report
from piauto.match import certain
from piauto.match.engine import compare, load_config
from piauto.models import LineItem, PIDocument, PIType
from piauto.parse import complete
from piauto.parse.pi_parser import extract_pi_number, parse_pi_file, pi_number_behind_ref
from test_real_pairs import TRUTH, _cached_extraction, _docs      # noqa: F401 - the real supplier PIs

R = os.path.join(HERE, "real_pairs")
SCANS = ("10042272", "26TS168538-11", "PDL/", "TFL/", "ETL/", "PI 261214", "MNS")
TYPED = [k for k in sorted(TRUTH) if not k.startswith(SCANS)]


@pytest.mark.parametrize("k", TYPED)
def test_every_row_of_every_real_document_is_read(k):
    erp, pi, _ = _docs(k)
    assert complete.gaps(erp) == []                                      # number, date, supplier, rows, units, rates, totals
    assert pi.lines and complete.adds_up(pi.lines, pi.total_amount, pi.discount_charge)
    assert all(None not in (l.quantity, l.unit_rate, l.amount) and l.uom and (l.description or l.item_name) for l in pi.lines)
    allowed = {"CY261209": "quantities of the rows add up to 7,570.00", "2707205": "quantities of the rows"}      # printed that way
    left = [g for g in complete.gaps(pi) if g != "supplier not read"]                 # a letterhead that is a picture
    assert all(k in allowed and allowed[k] in g for g in left), left


def _parse(name):
    return parse_pi_file(os.path.join(R, name), source="attachment", pi_type=PIType.FABRIC)


def test_a_row_under_a_merged_description_and_a_charge_in_another_column():
    d = _parse("2026 NOV BUY- 7640077.xls")
    assert [(l.quantity, l.unit_rate, l.amount) for l in d.lines] == [(1200.0, 2.93, 3516.0), (400.0, 2.93, 1172.0)]
    assert "KHAKI" in d.lines[1].description and d.discount_charge == 144.0       # not the 0.090 a yard
    assert (d.total_quantity, d.total_amount, {l.uom for l in d.lines}) == (1600.0, 4832.0, {"YDS"})
    assert d.pi_number == "2026 NOV BUY- 7640077" and d.number_guess


def test_a_cost_column_and_the_unit_in_the_cell():
    d = _parse("MT2304426.docx")
    assert [(l.quantity, l.uom, l.unit_rate, l.amount) for l in d.lines] == [(800.0, "YDS", 0.75, 600.0)] and d.computed == []


def test_a_figure_that_is_not_printed_is_worked_out_and_says_so():
    d = _parse("K2612233.xls")
    assert d.lines[0].unit_rate == pytest.approx(1.87) and d.computed == ["unit rate of row 1 (amount / quantity)"]
    d = PIDocument(uoms=["PCS"], lines=[LineItem(item_name="a", quantity=10.0, unit_rate=2.5), LineItem(item_name="b", unit_rate=2.0, amount=8.0),
                                        LineItem(item_name="c", quantity=3.0)])
    complete.fill(d)
    assert (d.lines[0].amount, d.lines[1].quantity, d.lines[2].amount) == (25.0, 4.0, None) and len(d.computed) == 2


def test_colours_merged_into_one_cell_are_kept_one_by_one():
    from piauto.parse.table_lines import lines_from_tables
    grid = [["Description", "Color", "Quantity", "Unit Price", "Cost"],
            ["Pocketing 65/35", "White\n\nGrey", "4660 yds\n\n760 yds", "$ 1.40", "$ 6524.00\n\n$ 1064.00"], ["", "", "5420 yds", "Total $", "$ 7588.00"]]
    l, = lines_from_tables([grid])["lines"]
    assert (l.quantity, l.amount) == (5420.0, 7588.0) and l.parts == [(4660.0, 1.4, 6524.0), (760.0, 1.4, 1064.0)]


def test_what_is_missing_is_named():
    d = PIDocument(pi_number="A1", pi_date=date(2026, 12, 1), total_amount=120.0, currency="USD", total_quantity=30.0, lines=[
        LineItem(item_name="a", quantity=10.0, unit_rate=5.0, amount=50.0, uom="PCS"), LineItem(quantity=10.0, unit_rate=5.0, amount=50.0)])
    assert complete.gaps(d) == ["supplier not read", "description not read in row 2", "unit not read in row 2",
                                "the rows add up to 100.00, the total says 120.00",
                                "the quantities of the rows add up to 20.00, the total quantity says 30.00"]
    assert complete.gaps(PIDocument())[-1] == "no item row could be read" and len(complete.gaps(PIDocument())) == 7
    gross = PIDocument(pi_number="A1", pi_date=date(2026, 12, 1), supplier_name="S", total_amount=9.0, currency="USD", total_quantity=6480.0,
                       lines=[LineItem(item_name="a", quantity=45.0, unit_rate=0.2, amount=9.0, uom="GRS")])
    assert complete.gaps(gross) == []                                    # 45 gross are 6,480 pieces


@pytest.mark.parametrize("text, number", [
    ("REF NO.:  2026 NOV BUY- 7640077", "2026 NOV BUY- 7640077"), ("P/I NO.MNS 2026 ANANTA 07/8686 DATED: 14.12.2026", "MNS 2026 ANANTA 07/8686"),
    ("PFInvoice: 6482717", "6482717"), ("Your Ref: 1234567", ""), ("Ref: STYLE # buy", ""), ("Dhaka\nNo:  K2612233\n", "K2612233")])
def test_a_number_behind_a_general_caption(text, number):
    assert extract_pi_number(text) == "" and pi_number_behind_ref(text) == number


def test_such_a_number_can_confirm_but_never_convict():
    base = dict(pi_date=date(2026, 12, 1), supplier_name="Mill Ltd", total_amount=50.0, currency="USD",
                lines=[LineItem(item_name="Twill", quantity=10.0, unit_rate=5.0, amount=50.0, uom="YDS")])
    erp = PIDocument(source="erp", pi_number="K2612233", **base)
    pi = PIDocument(source="attachment", pi_number="REF99881", number_guess=True, raw_text="Mill Ltd Ananta Twill REF99881", **base)
    assert compare(erp, pi, load_config(), pi_type=PIType.FABRIC).review
    pi.raw_text += "\nK2612233"
    assert compare(erp, pi, load_config(), pi_type=PIType.FABRIC).passed


def test_a_long_row_behind_the_caption_is_cut_after_the_number():
    assert extract_pi_number("PI No. FVB-2026-AC-19(REV-01) Incoterm CFR Loading Port ex China by sea") == "FVB-2026-AC-19(REV-01)"


def test_two_readers_have_to_agree_before_a_difference_counts():
    erp, pi, kind = _docs("CY261207") if "CY261207" in TRUTH else (None, None, None)
    from dataclasses import replace
    pi = replace(pi, pi_date=date(2026, 12, 9), raw_text="PI Date: 09-Dec-2026\n" + pi.raw_text.replace("2026", "2025"))
    assert certain._date(replace(erp, second_text=""), replace(pi, second_text="")) == ""
    assert "printed" in certain._date(erp, replace(pi, second_text=f"Date {erp.pi_date.strftime('%d.%m.%Y')}"))
    assert "two readers of the ERP Preview" in certain._erp_doubt("total_amount", replace(erp, total_amount=1.23))


def test_the_run_the_log_and_the_report_show_all_of_it(tmp_path):
    log = execlog.ExecutionLog("exec-1", root=str(tmp_path))
    r, _ = livecheck.check_pair(os.path.join(R, "CY261209.pdf"), os.path.join(R, "CY261209.doc"), load_config(), log)
    log.finish("done")
    p = log.meta["pis"][0]
    assert r["result"] == "PASS" and p["gaps"] == {"attachment": [
        "the quantities of the rows add up to 7,570.00, the total quantity says 10,370.00"]}
    said = [e["message"] for e in execlog.read_events("exec-1", root=str(tmp_path)) if e["stage"] == "extract"]
    assert "ERP Preview: 1 item row(s), every value read" in said and any("10,370.00" in m for m in said)
    with open(os.path.join(str(tmp_path), "exec-1", "extracted", "CY261209.json"), encoding="utf-8") as f:
        rec = json.load(f)
    assert rec["attachment"]["charge"] == 302.8 and rec["preview"]["rows"][0]["amount"] == 22710.0
    page = report.build_report([r])
    assert "Extracted data" in page and "10,370.00" in page and "302.80" in page


def _rows(*rows):
    return PIDocument(lines=[LineItem(item_name=n, description=n, quantity=q, unit_rate=r, amount=a) for n, q, r, a in rows])


def test_rows_that_different_readings_of_a_scan_missed_are_put_together():
    from piauto.parse.pi_parser import _pooled_rows
    a, b, c = ("Zip 12", 100.0, 0.5, 50.0), ("Zip 14", 200.0, 0.5, 100.0), ("Zip 16", 40.0, 0.5, 20.0)
    got = _pooled_rows([_rows(a, b), _rows(b, c), _rows(a, c)], 170.0, 0.0)
    assert sorted(l.amount for l in got) == [20.0, 50.0, 100.0]
    assert [l.amount for l in _pooled_rows([_rows(a, a, b), _rows(a, b)], 200.0, 0.0)] == [50.0, 50.0, 100.0]     # ordered twice
    wrong = ("Zip 14", 208.0, 0.5, 104.0)                                # read once: it does not fit the total
    assert sorted(l.amount for l in _pooled_rows([_rows(a, b, c), _rows(a, wrong, c), _rows(a, b, c)], 170.0, 0.0)) == [20.0, 50.0, 100.0]
    assert _pooled_rows([_rows(a), _rows(b)], 170.0, 0.0) == []          # a row nobody read: nothing is made up
    assert _pooled_rows([_rows(("Zip", 100.0, 0.5, 170.0))], 170.0, 0.0) == []       # does not work out by itself
