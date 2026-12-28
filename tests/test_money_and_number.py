"""28 Dec 2026: the PI number as it is written, discounts and additional charges. Every case here is one that must
not become a PASS by mistake, or a good PI that must not be held up. All documents are made up."""
import datetime
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto import actions, execlog                              # noqa: E402
from piauto.match import charges, engine, remark, scancheck      # noqa: E402
from piauto.match.engine import compare, load_config             # noqa: E402
from piauto.models import LineItem, PIDocument                   # noqa: E402
from piauto.parse import normalize as N                          # noqa: E402

CFG = load_config()


def doc(side, amounts=(1000.0,), total=None, beside=0.0, text="", number="PI-4455/2026", printed=None, **k):
    lines = [LineItem(item_name="ZIPPER NYLON", description="ZIPPER NYLON", uom="PCS", quantity=100, unit_rate=a / 100, amount=a)
             for a in amounts]
    total = sum(amounts) + beside if total is None else total
    raw = f"Mill Ltd\nAnanta\nPI NO: {printed or number}\nDate: 01-Dec-2026\n{text}\nTotal Amount {total:,.2f}"
    base = dict(source=side, pi_number=number, pi_date=datetime.date(2026, 12, 1), supplier_name="Mill Ltd", lines=lines,
                total_quantity=100.0 * len(lines), total_amount=total, discount_charge=beside, currency="USD", raw_text=raw,
                second_text=raw)
    return PIDocument(**{**base, **k})


def judge(erp, att):
    r = compare(erp, att, CFG)
    return "PASS" if r.passed else "REVIEW" if r.review else "SEND BACK"


def test_the_plain_case_passes():
    assert judge(doc("erp"), doc("attachment")) == "PASS"


# --- the PI number ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("printed", ["PI-4455/2026.", "PI-4455/2026,", "PI-4455/2026.,"])
def test_a_comma_or_dot_after_the_number_is_sent_back(printed):
    erp, att = doc("erp"), doc("attachment", printed=printed)     # the parser's own field has lost the last dot
    r = compare(erp, att, CFG)
    assert [f.field_key for f in r.mismatches] == ["pi_number"] and not r.passed and not r.review
    assert remark.from_result(r) == f"Please correct the PI Number. ERP: PI-4455/2026, PI: {printed}."


@pytest.mark.parametrize("printed", ["PI-4455-2026", "PI.4455/2026", "PI-4455.2026", "PI4455/2026", "PI- 4455/2026", "PI-4455/2026/"])
def test_any_other_way_of_writing_it_is_for_a_person(printed):
    """Only a comma or dot after the number is sent back (user, 28 Dec 2026). The rest never passes either."""
    assert judge(doc("erp"), doc("attachment", printed=printed)) == "REVIEW"


def test_an_extra_comma_in_the_erp_is_sent_back_too():
    assert judge(doc("erp", number="PI-4455/2026,"), doc("attachment")) == "SEND BACK"
    # NL/AGL/PI-223/26: "PROFORMA INVOICE NO & DATE NL/AGL/PI-223/26, 26/12/2026" - that comma parts number and date
    beside_a_date = doc("attachment", number="", printed="x", text="INVOICE NO & DATE PI-4455/2026, 26/12/2026")
    r = compare(doc("erp", number="PI-4455/2026,"), beside_a_date, CFG)
    assert remark.from_result(r) == "Please correct the PI Number. ERP: PI-4455/2026,, PI: PI-4455/2026." and not r.review
    assert judge(doc("erp"), beside_a_date) == "PASS"


def test_a_dot_behind_a_prefixed_number_is_sent_back_too():
    assert judge(doc("erp"), doc("attachment", number="ABC/PI-4455/2026", printed="ABC/PI-4455/2026.")) == "SEND BACK"


@pytest.mark.parametrize("printed", ["PI-4455/2026, DATE: 01-Dec-2026", "*PI-4455/2026*", "pi-4455/2026", "PI-4455/2026   Buyer: X"])
def test_what_only_stands_next_to_the_number_is_not_part_of_it(printed):
    assert judge(doc("erp"), doc("attachment", printed=printed)) == "PASS"


@pytest.mark.parametrize("change", [
    {"printed": "PI- 4455/2026"},                                                       # only a space
    {"printed": "PI-4455/2026.", "text": "Please quote PI-4455/2026 on payment"},       # written both ways
    {"printed": "PI-4455/2026.", "second_text": "PI NO: PI-4455-2026"},                 # two readers disagree
    {"number": "", "printed": "x", "text": "Our PI-4455/2026."},                        # no caption of its own
    {"number": "2/PI-4455/2026"},                                                       # a digit in front: another number
    {"number": "ABC PI-4455/2026"},                                                     # words, not a prefix
    {"printed": "PI-4455/2026.", "ocr": True},                                          # a scan invents dots
])
def test_when_it_is_not_certain_a_person_looks(change):
    r = compare(doc("erp"), doc("attachment", **change), CFG)
    assert not r.passed and (r.review or change.get("ocr"))
    assert next(f for f in r.field_results if f.field_key == "pi_number").unclear


@pytest.mark.parametrize("printed", ["ABC/PI-4455/2026", "IDT/PI/ PI-4455/2026", "abc-PI-4455/2026", "ABC / PI-4455/2026"])
def test_the_suppliers_own_prefix_is_accepted(printed):
    """"IDT/PI/ 211226-6520" against the ERP's "211226-6520" (user, 28 Dec 2026)."""
    r = compare(doc("erp"), doc("attachment", number=printed.upper()), CFG)
    f = next(f for f in r.field_results if f.field_key == "pi_number")
    assert r.passed and "own prefix" in f.note and f.att_value == printed.upper()


@pytest.mark.parametrize("printed", ["ABC/PI-4455/2026.", "ABC/PI-4455-2026", "ABC/PI-4455/2027", "ABC/PI-4455/2026-1", "ABC1/PI-4455/2026"])
def test_behind_a_prefix_the_number_still_has_to_be_exact(printed):
    assert judge(doc("erp"), doc("attachment", number=printed.rstrip("."), printed=printed)) != "PASS"


def test_a_prefix_only_the_erp_has_is_not_accepted():
    assert judge(doc("erp", number="ABC/PI-4455/2026"), doc("attachment")) != "PASS"


def test_a_longer_number_is_not_this_number():
    assert N.pi_number_forms("CY261207", "PI NO CY2612070\nPI NO CY261207-A\nPI NO X/CY261207") == []
    assert N.pi_number_forms("CY261207", "PI NO CY261207.") == ["CY261207."]


def _row(erp, pi):
    return {"status": "mismatched", "mismatch_fields": ["pi_number"], "stages": {},
            "checks": [{"key": "pi_number", "label": "PI Number", "erp": erp, "pi": pi, "ok": False}]}


def test_a_dot_is_not_taken_for_the_wrong_document():
    """A different number may be another PI's document: checked again, never sent back. A dot is not that."""
    assert not execlog.retryable(_row("1000027429", "1000027429."))
    assert execlog.retryable(_row("1000027429", "1000027430")) and execlog.retryable({**_row("", ""), "checks": []})


# --- discounts -------------------------------------------------------------------------------------------------
def test_the_same_discount_passes_with_and_without_its_rate():
    att = doc("attachment", beside=-25.0, text="(-) Discount 2.5% = $25.00")
    assert judge(doc("erp", beside=-25.0, text="Discount Amount 2.5% -25.00"), att) == "PASS"
    assert judge(doc("erp", beside=-25.0, text="Discount Amount -25.00"), att) == "PASS"


@pytest.mark.parametrize("erp, att, want", [
    # the ERP forgot it, the supplier forgot it, another amount
    (dict(), dict(beside=-25.0, text="Discount 25.00"), "SEND BACK"),
    (dict(beside=-25.0, text="Discount Amount -25.00"), dict(), "SEND BACK"),
    (dict(beside=-25.0, text="Discount Amount -25.00"), dict(beside=-20.0, text="Discount 20.00"), "SEND BACK"),
    # the money agrees, the rate does not
    (dict(beside=-25.0, text="Discount Amount 2% -25.00"), dict(beside=-25.0, text="Discount 2.5% 25.00"), "SEND BACK"),
    # both make the same mistake: 2.5% of 1,000 is not 30
    (dict(beside=-30.0, text="Discount Amount 2.5% -30.00"), dict(beside=-30.0, text="Discount 2.5% 30.00"), "REVIEW"),
    # printed, but not taken off, and both totals agree
    (dict(), dict(text="Discount 2.5%"), "REVIEW"),
    (dict(), dict(text="Discount: 25.00", beside=25.0, total=1000.0), "REVIEW"),
    # only the supplier shows it, the ERP has net prices: same money, missing entry
    (dict(amounts=(975.0,)), dict(beside=-25.0, text="Discount 25.00"), "REVIEW"),
])
def test_a_wrong_or_missing_discount_never_passes(erp, att, want):
    assert judge(doc("erp", **erp), doc("attachment", **att)) == want


def test_the_rates_are_in_the_remark():
    r = compare(doc("erp", beside=-25.0, text="Discount Amount 2% -25.00"), doc("attachment", beside=-25.0, text="Discount 2.5% 25.00"), CFG)
    assert remark.from_result(r) == "Please correct the Discount/Charge amount. ERP: 2%, PI: 2.5%."


@pytest.mark.parametrize("text", ["Tolerance 5% (more or less) in quantity & value must be acceptable.", "BJORK S/LESS 20% PRE-CONSUMER RECYCLE",
                                  "2% discount if paid within 10 days", "No discount", "All bank charges are on account of the applicant"])
def test_terms_are_not_a_discount(text):
    assert judge(doc("erp"), doc("attachment", text=text)) == "PASS"


# --- additional charges ----------------------------------------------------------------------------------------
def test_a_charge_inside_the_unit_rate_is_not_counted_twice():
    att = doc("attachment", beside=50.0, text="Freight charge 50.00")
    assert judge(doc("erp", amounts=(1050.0,)), att) == "PASS"
    assert judge(doc("erp", beside=50.0, text="Sea Freight Charges 50.00"), doc("attachment", amounts=(1050.0,))) == "PASS"


def test_freight_printed_for_information_is_not_added():
    assert judge(doc("erp"), doc("attachment", text="Freight US$ 8.69, which is included with unit price")) == "PASS"


@pytest.mark.parametrize("erp, att, want", [
    (dict(), dict(beside=20.0, text="Bank charge 20.00"), "SEND BACK"),
    (dict(beside=20.0, text="Bank charge 20.00"), dict(beside=25.0, text="Bank charge 25.00"), "SEND BACK"),
    # the same total, which nothing on the supplier PI explains
    (dict(amounts=(1050.0,)), dict(total=1050.0), "REVIEW"),
    # 0.03 a yard on 100 is 3.00, not 5.00
    (dict(beside=5.0), dict(beside=5.0, text="Freight 0.03/y"), "REVIEW"),
])
def test_a_wrong_or_missing_charge_never_passes(erp, att, want):
    assert judge(doc("erp", **erp), doc("attachment", **att)) == want


def test_freight_per_yard_that_fits_passes():
    assert judge(doc("erp", beside=3.0), doc("attachment", beside=3.0, text="Freight 0.03/y")) == "PASS"


def test_a_misprinted_total_quantity_does_not_hold_up_the_freight():
    """CY261209: 7,570 yards at 0.04 are the 302.80 charged, the PI's own total says 10,370."""
    att = doc("attachment", beside=3.0, text="Freight 0.03/y", total_quantity=137.0)
    assert judge(doc("erp", beside=3.0), att) == "PASS"


def test_rounding_is_not_a_charge():
    assert judge(doc("erp", amounts=(999.96,), beside=0.04, text="PI Adjustment Amount .04"), doc("attachment")) == "PASS"


def test_a_line_that_was_not_read_is_only_held_up_when_there_is_a_charge():
    for text, want in (("", "PASS"), ("Discount 2.5% 25.00", "REVIEW")):
        att = doc("attachment", text=text)
        att.lines[0].amount = None
        v = charges.compare(doc("erp"), att, charges.read(doc("erp")), charges.read(att), 0.09)
        assert (v.matched, v.unclear) == ((True, False) if want == "PASS" else (False, True))


def test_a_scan_proves_nothing_about_money():
    att = doc("attachment", beside=-20.0, text="Discount 20.00", ocr=True)
    r = compare(doc("erp", beside=-25.0, text="Discount Amount -25.00"), att, CFG)
    assert not r.passed and next(f for f in r.field_results if f.field_key == "discount_charge").unclear


# --- scans, and the page read as a picture ------------------------------------------------------------------------
def test_most_readings_of_a_scan_decide_how_the_number_is_written():
    att = lambda *seen: doc("attachment", ocr=True, raw_text="\n".join(f"PI NO: {s}" for s in seen))
    how = lambda *seen: engine.written_differently(doc("erp"), att(*seen))
    assert how("PI-4455/2026", "PI- 44 55/2O26", "PI-4455/2026.") == ""           # spaces, an O, one stray dot
    assert how("PI-4455/2026.", "PI-4455/2026.", "PI-4455/2026") == "PI-4455/2026."
    assert how("PW4455/2026") == "not legible" and how() == "not legible"


@pytest.mark.parametrize("pictures, sent_back", [
    (["PI-4455/2026.", "PI-4455/2026."], True), (["PI-4455/2026.", "PI-4455/2026"], False),
    (["PI-4455/2026.", ""], False), (["", ""], False)])
def test_a_dot_has_to_be_seen_on_the_page_before_it_is_sent_back(pictures, sent_back):
    chk = object.__new__(scancheck.ScanCheck)
    chk.erp, chk.extra = doc("erp"), []
    chk.scan = types.SimpleNamespace(readings=[], more=False)
    chk.docs = [doc("attachment", ocr=True, raw_text=f"PI NO: {t}") for t in pictures]
    chk.results = [{} for _ in pictures]
    assert (chk.confirm({"pi_number": "PI-4455/2026."})["pi_number"] == "") is sent_back


def test_a_proven_difference_is_really_sent_back_and_a_doubt_is_not(tmp_path, monkeypatch):
    """From the check through the record to the decision, as in a live run."""
    from piauto import livecheck
    for i, (change, want) in enumerate([
            (dict(printed="PI-4455/2026."), "send_back"), (dict(), "pass"), (dict(printed="PI- 4455/2026"), None),
            (dict(beside=-25.0, text="Discount 25.00"), "send_back"), (dict(text="Discount 2.5%"), None)]):
        pair = {"erp": doc("erp", source_path="a.pdf"), "attachment": doc("attachment", source_path="b.docx", **change)}
        monkeypatch.setattr(livecheck, "parse_pi_file", lambda p, source="attachment", **k: pair[source])
        log = execlog.ExecutionLog(f"exec-{i}", root=str(tmp_path))
        log.begin_pis([{"id": "1", "pi_number": "PI-4455/2026"}])
        log.start_pi("1")
        (tmp_path / "a.pdf").write_bytes(b"x"), (tmp_path / "b.docx").write_bytes(b"x")
        livecheck.check_pair(str(tmp_path / "a.pdf"), str(tmp_path / "b.docx"), CFG, log)
        log.finish("done")
        d = actions.decide(log.meta, 0, latest={N.normalize_pi_number("PI-4455/2026"): (f"exec-{i}", 0)}, past=[])
        assert d["action"] == want, (change, d)
        if change.get("printed") == "PI-4455/2026.":
            assert d["remark"] == "Please correct the PI Number. ERP: PI-4455/2026, PI: PI-4455/2026.."
