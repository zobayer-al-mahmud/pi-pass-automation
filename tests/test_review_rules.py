"""Code review of 28 Dec 2026, validation: cases that passed or were sent back by mistake. All documents are made up."""
import pytest

from piauto.match.engine import compare, load_config
from piauto.parse import normalize as N
from piauto.parse.pi_parser import extract_pi_number, parse_text
from test_money_and_number import doc, judge

CFG = load_config()
HEAD = "Mill Accessories Ltd\nTo: Ananta Garments Ltd\nPI NO: PI-4455/2026\nPI Date: 12-Dec-2026\n"
ROW = "ZIPPER NYLON 100 PCS 10.00 1,000.00\n"


def pi(text):
    d = parse_text(text, source="attachment")
    d.second_text = text
    return d


def against(text, **erp):
    import datetime
    base = dict(supplier_name="Mill Accessories Ltd", pi_date=datetime.date(2026, 12, 12), second_text="")     # one reader of the ERP is enough here
    return judge(doc("erp", **{**base, **erp}), pi(text))


def test_the_plain_document_passes():
    assert against(HEAD + ROW + "Total Amount USD 1,000.00\nFor Mill Accessories Ltd") == "PASS"


# --- money below the total --------------------------------------------------------------------------
@pytest.mark.parametrize("below", ["Freight Charge 35.00\nNet Payable USD 1,035.00", "VAT 15% 150.00\nTotal Payable USD 1,150.00",
                                   "Less: commission 50.00\nNet Payable USD 950.00", "Discount as per debit note no 45: 50.00\nNet Payable USD 950.00",
                                   "Handling 20.00\nBalance Due USD 1,020.00"])
def test_another_amount_asked_for_below_the_total_never_passes(below):
    assert against(HEAD + ROW + "Total Amount USD 1,000.00\n" + below) == "REVIEW"


@pytest.mark.parametrize("below", ["Net Payable USD 1,000.00", "Total payable within 90 days", "Freight US$ 8.69, which is included"])
def test_what_asks_for_nothing_else_still_passes(below):
    assert against(HEAD + ROW + "Total Amount USD 1,000.00\n" + below) == "PASS"


def test_a_discount_rate_of_the_payment_terms_is_not_sent_back():
    erp = doc("erp", beside=-50.0, text="Discount 5% -50.00")
    att = doc("attachment", beside=-50.0, text="Discount USD 50.00\n2% discount for payment in advance", second_text="")
    assert judge(erp, att) == "REVIEW"


# --- currency ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("total", ["EUR 1,000.40", "EUR 1,000.00", "JPY 1,000.00", "HKD 1,000.00", "HK$ 1,000.00", "€ 1,000.00", "SGD 1,000.00"])
def test_the_same_figure_in_another_currency_never_passes(total):
    assert against(HEAD + ROW + f"Total Amount {total}") == "REVIEW"


def test_dollars_in_the_bank_lines_do_not_hide_euros():
    text = HEAD + ROW.replace("10.00 1,000.00", "€ 10.00 € 1,000.00") + "Total Amount € 1,000.00\nUSD account 123\nPay in USD to bank"
    assert against(text) != "PASS"


# --- dates --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("written", ["DEC.12,2026", "12-12-26", "12 / 12 / 2026", "12-Dec'26", "12122026"])
def test_a_pi_date_that_cannot_be_read_is_not_replaced_by_the_order_date(written):
    text = HEAD.replace("PI Date: 12-Dec-2026", f"Order Date: 05-Dec-2026\nPI Date: {written}") + ROW + "Total Amount USD 1,000.00"
    assert against(text) in ("REVIEW", "PASS") and against(text) != "SEND BACK"


def test_the_pi_date_goes_before_the_order_date():
    import datetime
    text = HEAD.replace("PI Date", "Order Date: 05-Dec-2026\nPI Date") + ROW + "Total Amount USD 1,000.00"
    assert pi(text).pi_date == datetime.date(2026, 12, 12) and against(text) == "PASS"
    assert against(text, pi_date=datetime.date(2026, 12, 5)) != "PASS"


# --- figures, numbers, items, names ----------------------------------------------------------------------
def test_a_total_written_the_european_way_is_never_sent_back():
    text = HEAD + "Total 1.234,56\nTotal Amount USD 1.234,56"
    assert pi(text).total_amount != 1.23
    assert against(text, amounts=(1234.56,)) == "REVIEW"


@pytest.mark.parametrize("before", ["Previous PI No: ", "This replaces PI No: ", "Old PI No: ", "Cancelled PI NO: ", "Supersedes PI NO: "])
def test_the_number_of_a_replaced_pi_is_not_this_pis_number(before):
    text = f"{before}PI-4455/2026\nPI NO: PI-4460/2026\n"
    assert extract_pi_number(text) == "PI-4460/2026"
    assert against(HEAD.replace("PI NO: PI-4455/2026\n", text) + ROW + "Total Amount USD 1,000.00") != "PASS"


def test_how_an_item_is_packed_is_not_another_item():
    assert not N.item_kind_conflict("SEWING THREAD 40/2 5000M", "EPIC 120 TKT 40 5000M 12 CONE/CARTON")
    assert N.item_kind_conflict("SEWING THREAD 40/2 5000M", "5 PLY CARTON BOX")


@pytest.mark.parametrize("erp,issuer,line", [("Prime Ltd", "Mill Accessories Ltd", "Bank: Prime Bank Ltd"),
                                             ("Coats Bangladesh Ltd", "Mill Accessories Ltd", "Thread made by Coats Bangladesh Ltd"),
                                             ("Union Accessories Ltd", "Unison Accessories Ltd", "")])
def test_a_name_somewhere_in_the_text_is_not_the_issuer(erp, issuer, line):
    text = HEAD.replace("Mill Accessories Ltd", issuer) + ROW + f"Total Amount USD 1,000.00\n{line}\nFor {issuer}"
    assert against(text, supplier_name=erp) != "PASS"


def test_the_right_issuer_still_passes_when_others_are_named():
    text = HEAD + ROW + "Total Amount USD 1,000.00\nBeneficiary Bank: Prime Bank Ltd\nFor Mill Accessories Ltd"
    assert against(text) == "PASS"


def test_a_real_date_difference_is_still_sent_back():
    import datetime
    text = HEAD + ROW + "Total Amount USD 1,000.00\n"
    late = datetime.date(2026, 12, 14)
    assert against(text, pi_date=late) == "SEND BACK"
    assert against(text + "Report Date : 12-12-26, Time : 9:10AM", pi_date=late) == "SEND BACK"      # a page header
    ykk = text.replace("PI Date: 12-Dec-2026", "ORDER DATE:12/12/2026 PI-4455/2026 BANGLADESH 12/12/2026")
    assert against(ykk, pi_date=late) == "SEND BACK"
    assert against(ykk.replace("BANGLADESH 12/12/2026", ""), pi_date=late) == "REVIEW"
