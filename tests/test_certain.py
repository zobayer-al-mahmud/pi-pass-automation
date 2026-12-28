"""A difference is held against the supplier only when the document proves it (27 Dec 2026).

26JC6382 met every criterion and was sent back live: its PDF says "5 00" for 500, because an invisible space lies
on top of the 5, and the reader took the quantity for 0. The real documents of that PI are in real_pairs/."""
import os
import sys
from dataclasses import replace
from datetime import date

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

from piauto import actions, execlog, livecheck
from piauto.extract import pdftext
from piauto.livecheck import _detect_type
from piauto.match import certain, remark
from piauto.match.engine import compare, load_config
from piauto.models import LineItem, PIDocument, PIType
from piauto.parse import normalize as N
from piauto.parse.pi_parser import parse_pi_file

R = os.path.join(HERE, "real_pairs")
CFG = load_config()


# --- 26JC6382 --------------------------------------------------------------------------------------
def _real():
    erp = parse_pi_file(os.path.join(R, "26JC6382.pdf"), source="erp")
    kind = _detect_type(erp)
    return erp, parse_pi_file(os.path.join(R, "26JC6382 (2).pdf"), source="attachment", pi_type=kind), kind


def test_26JC6382_is_read_as_printed():
    text = pdftext.extract(os.path.join(R, "26JC6382 (2).pdf"))["text"]
    assert "Total 500 Total Amt. $ 320.00" in text and "5 00" not in text and "3 20.00" not in text
    _, pi, _ = _real()
    assert (pi.pi_number, pi.pi_date, pi.total_quantity, pi.total_amount) == ("26JC6382", date(2026, 12, 14), 500.0, 320.0)
    assert [(l.quantity, l.unit_rate, l.amount) for l in pi.lines] == [(500.0, 0.64, 320.0)]


def test_26JC6382_passes():
    erp, pi, kind = _real()
    mr = compare(erp, pi, CFG, pi_type=kind)
    assert mr.passed and not mr.review and not mr.mismatches and remark.from_result(mr) == ""


@pytest.mark.parametrize("quantity", [0.0, 5.0, None])
def test_26JC6382_passes_even_if_its_quantity_were_misread_again(quantity):
    erp, pi, kind = _real()
    assert compare(erp, replace(pi, total_quantity=quantity), CFG, pi_type=kind).passed


@pytest.mark.parametrize("field, value", [("total_amount", 0.0), ("total_amount", 20.0), ("total_amount", None), ("pi_date", None),
                                          ("pi_date", date(2026, 12, 4)), ("supplier_name", ""), ("pi_number", "")])
def test_26JC6382_is_never_sent_back_for_a_misreading(field, value):
    """The same kind of mistake in any of the five fields: the document still shows the ERP's value."""
    erp, pi, kind = _real()
    mr = compare(erp, replace(pi, **{field: value}), CFG, pi_type=kind)
    assert mr.passed or (mr.review and remark.from_result(mr) == "" and all(f.unclear for f in mr.mismatches))


def test_26JC6382_from_the_check_to_the_action(tmp_path):
    """The whole path of a run: the check says PASS, the rule says pass, and there is no remark to send."""
    log = execlog.ExecutionLog("exec-1", root=str(tmp_path))
    log.begin_pis([{"id": "pi1", "pi_number": "26JC6382"}])
    log.start_pi("pi1")
    for s in ("preview", "attachment"):
        log.stage(f"{s}_opened", "done", "Saved as x")
    r, _ = livecheck.check_pair(os.path.join(R, "26JC6382.pdf"), os.path.join(R, "26JC6382 (2).pdf"), CFG, log, expected_pi="26JC6382")
    p = execlog.read_meta("exec-1", str(tmp_path))["pis"][0]
    assert r["result"] == "PASS" and p["status"] == "matched" and p["mismatch_fields"] == []
    d = actions.decide(log.meta, 0, latest={N.normalize_pi_number("26JC6382"): ("exec-1", 0)}, past=[])
    assert d == {"action": "pass", "remark": "", "reason": ""}


def test_spaces_that_cover_nothing_stay():
    class Page:
        def __init__(self, chars):
            self.chars = [dict(text=t, x0=a, x1=b, top=y, object_type="char") for t, a, b, y in chars]

        def filter(self, keep):
            return "".join(c["text"] for c in self.chars if keep(c))
    # a space on the 3; a real space between two columns; a space over the same place one row lower
    assert pdftext._without_hidden_spaces(Page([("$", 0, 4, 10), ("3", 10, 14, 10), (" ", 10, 12, 10), ("2", 14, 18, 10)])) == "$32"
    apart = Page([("7", 0, 4, 10), (" ", 4, 8, 10), ("9", 8, 12, 10), (" ", 8, 10, 30)])
    assert pdftext._without_hidden_spaces(apart) is apart


# --- proof -----------------------------------------------------------------------------------------
def _pair(text, **pi):
    line = dict(quantity=100.0, unit_rate=31.6, amount=3160.0)
    erp = PIDocument(source="erp", pi_number="PDL/26/6800", pi_date=date(2026, 12, 21), supplier_name="PIONEER DENIM LIMITED",
                     total_amount=3160.0, currency="USD", lines=[LineItem(item_name="DENIM FABRIC 10 OZ", **line)])
    att = PIDocument(source="attachment", pi_number="PDL/26/6800", pi_date=date(2026, 12, 21), supplier_name="Pioneer Denim Limited",
                     total_amount=3160.0, currency="USD", raw_text="Pioneer Denim Limited PDL/26/6800 Ananta DENIM FABRIC 10 OZ\n" + text,
                     lines=[LineItem(item_name="DENIM FABRIC 10 OZ", **line)])
    return erp, replace(att, **pi)


def _judge(text, **pi):
    erp, att = _pair(text, **pi)
    mr = compare(erp, att, CFG, pi_type=PIType.FABRIC)
    return ("PASS" if mr.passed else "REVIEW" if mr.review else "MISMATCH"), remark.from_result(mr)


OTHER = dict(total_amount=3180.0, lines=[LineItem(item_name="DENIM FABRIC 10 OZ", quantity=100.0, unit_rate=31.8, amount=3180.0)])


@pytest.mark.parametrize("text, more, result", [
    ("Total Amount 3,180.00", OTHER, "MISMATCH"),                                        # its own lines add up to it
    ("Total 3,180.00\nAmount in words: US Dollar Three Thousand One Hundred Eighty Only", dict(total_amount=3180.0, lines=[]), "MISMATCH"),
    ("Total 3,180.00", dict(total_amount=3180.0, lines=[]), "REVIEW"),                   # nothing confirms it
    ("Total 3,180.00\nSub total 3,160.00", OTHER, "REVIEW"),                             # the ERP's figure is there too
    ("Total 3,180.00\nSub total 3 ,160.00", OTHER, "REVIEW"),
    ("Total 3,180.00", dict(total_amount=3180.0), "REVIEW"),                             # the lines give the ERP's figure
    ("Total", dict(total_amount=0.0, lines=[]), "REVIEW"), ("", dict(total_amount=None, lines=[]), "REVIEW")])
def test_the_total_amount(text, more, result):
    got, said = _judge(text, **more)
    assert got == result and said == ("Please correct the Total PI Amount. ERP: USD 3,160.00, PI: USD 3,180.00."
                                      if result == "MISMATCH" else "")


@pytest.mark.parametrize("text, day, result", [
    ("PI Date: 18-Dec-2026", date(2026, 12, 18), "MISMATCH"),
    ("PI Date: 18-Dec-2026\nIssued 21.12.2026", date(2026, 12, 18), "REVIEW"),           # the ERP's date is there too
    ("Shipment 18-Dec-2026", date(2026, 12, 18), "REVIEW"),                              # no caption
    ("PI Date: 21-Dec-2016", date(2016, 12, 21), "REVIEW"), ("", None, "REVIEW")])
def test_the_pi_date(text, day, result):
    got, said = _judge(text, pi_date=day)
    assert got == result and bool(said) == (result == "MISMATCH")


@pytest.mark.parametrize("name, text, result", [
    ("Square Denims Ltd", "Square Denims Ltd\nFor and on behalf of Square Denims Ltd", "MISMATCH"),
    ("Square Denims Ltd", "Square Denims Ltd", "REVIEW"),                                # named once: maybe not the issuer
    ("Eastern Bank Ltd", "Eastern Bank Ltd\nEastern Bank Ltd", "REVIEW"),
    ("Square Denims Ltd", "Square Denims Ltd\nSquare Denims Ltd\nPIONEER washing", "REVIEW"), ("", "", "REVIEW")])
def test_the_supplier(name, text, result):
    erp, att = _pair("", supplier_name=name)
    att.raw_text = "PDL/26/6800 Ananta DENIM FABRIC 10 OZ\n" + text
    mr = compare(erp, att, CFG, pi_type=PIType.FABRIC)
    assert ("REVIEW" if mr.review else "MISMATCH") == result and not mr.passed


@pytest.mark.parametrize("erp_item, pi_item, result", [
    ("PRICE TAG HT202", "HT202 RFID HANGTAG", "MISMATCH"), ("98% COTTON 2% SPANDEX", "60% COTTON 40% POLYESTER", "MISMATCH"),
    ("FUSIBLE TAPE 12MM", "Master carton 5 ply", "REVIEW"), ("87% POLYESTER, 13% SPANDEX", "Woven Polyester/Spandex 87/13", "PASS")])
def test_the_item_description(erp_item, pi_item, result):
    erp, att = _pair("")
    erp.lines[0].item_name = erp_item
    att = replace(att, raw_text=f"Pioneer Denim Limited PDL/26/6800 Ananta\n{pi_item}",
                  total_amount=erp.total_amount,
                  # split another way than in the ERP, so that the figures do not identify the item
                  lines=[LineItem(item_name=pi_item, quantity=90.0, unit_rate=30.0, amount=2700.0),
                         LineItem(item_name=pi_item, quantity=10.0, unit_rate=46.0, amount=460.0)])
    mr = compare(erp, att, CFG, pi_type=PIType.FABRIC)
    assert ("PASS" if mr.passed else "REVIEW" if mr.review else "MISMATCH") == result


def test_a_value_missing_in_the_erp_preview_is_not_the_suppliers_fault():
    erp, att = _pair("")
    for name in ("total_amount", "pi_date", "pi_number"):
        mr = compare(replace(erp, **{name: None if name != "pi_number" else ""}), att, CFG, pi_type=PIType.FABRIC)
        assert mr.review and remark.from_result(mr) == "", name


def test_only_the_proven_difference_is_named():
    got, said = _judge("Total Amount 3,180.00", **OTHER, pi_date=None)
    assert got == "MISMATCH" and said == "Please correct the Total PI Amount. ERP: USD 3,160.00, PI: USD 3,180.00."


def test_figures_with_digits_apart_are_recognised():
    assert {3160.0, 11000.0, 320.0} <= set(certain.figures("Total $ 3 ,160.00\n1 1,000 pcs\n$ 3 20.00"))
