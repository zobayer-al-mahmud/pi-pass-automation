"""Field-level regression tests for the PI validation fixes (Dec-2026).

Each test pins one real defect found on live PIs 26121593162 (Youngshine) and AN-MWR2612-432A
(Weixing), where the bot sent back two PIs whose every value actually agreed.
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto.parse import normalize as N
from piauto.parse import pi_parser as P
from piauto.parse.pi_parser import (extract_pi_number, extract_pi_date, extract_supplier_name,
                                    parse_text)
from piauto.models import PIType

# --- the two live documents, trimmed to the lines that matter -------------------------
ERP_PREVIEW = """Ananta Companies
Proforma Invoice
File No :
PI/Bill No
*YPL=C=26/13722*
Supplier : YOUNGSHINE PACKTRIMS LIMITED Source : Own Source Import Unit : Ananta Jeanswear Ltd.
Entry No : 26121593162 Ent Date:15-DEC-26 02:41 PM Item :Accessories
PI Date : 13-DEC-26 PI No : YPL C 26/13722 PI Value : 1,215.81 $ BDT@ = Type :Local
Booking No : 2676130/10 Booking Date : 15-DEC-26
Buyer Season Our Ref Style Qty Item Description DZ Cons Item Qty Unit U.Rate Amt ( $ ) Amt (BDT)
K-MART L 2676130 70NS27CBO628 432 CARTON 70 54 21 12 420 PCS 1.52 638.40
Total: 2,191 Total: 1,215.81
TOTAL : 2,115.00 1,215.81 0.00
"""

ATTACHMENT = """PROFORMA INVOICE
To,
PI No: YPL C 26/13722
ANANTA JEANSWEAR LTD.
277/2, KABI JASHIM UDDIN ROAD, TONGI, GAZIPUR- PI Date: 13-Dec-26
Item Name: Master Carton H S Code: 4819.10.00
SL Description of Products Qty Unit Unit Price Amount
1 Master Carton 5 Ply 70 54 18 cm 285 Pcs $ 1.46200 $ 416.670
2 Master Carton 5 Ply 70 54 21 cm 420 Pcs $ 1.52000 $ 638.400
3 Top/Bottom 3 Ply 65 50 cm 1410 Pcs $ 0.11400 $ 160.740
Master Carton 5 Ply=705 Pcs, Top/Bottom 3 Ply=1410 Pcs TOTAL: 2,115.00 $ 1,215.81
In Words: USD One Thousand Two Hundred Fifteen & Eighty One Cents Only.
Net Weight: 655.90 KG, Gross Weight: 758.27 KG
11. Advising Bank: Example Bank PLC, Main Branch. A/C No: 1234500009876, Routing No: 123456789.
12. Beneficiary Information: VAT/BIN Number: 000111222-0101 , Tin Number: 123412341234
Customers Signature & Seal Authorised Signature
For-YOUNGSHINE PACKTRIMS LIMITED
"""

BILINGUAL = """WEIXING INDUSTRIAL(BANGLADESH) CO.LTD
Plot#170-174,Comilla EPZ,Comilla 3500,Bangladesh.
PROFORMA INVOICE 形式发票
CONTRACT NO.合同号 : AN-MWR2612-432A DATE日期: 15-Dec-26
SHIPPED BY发运人: RAFI DELIVERY DATE 9-Jan-27
PI VALIDITY 60 DAYS
BUYER合同方: TO:Ananta Sportswear Ltd.Nishchintapur,
SILVER SILVER 19 MM 1 GROSS 5.76 5.76 MWR2612-432A
Total : 127 398.30
8)BIN NO : 000333444-0101
Name of Beneficiary's：WEIXING INDUSTRIAL (BANGLADESH) CO. LTD
"""


# --- numbers -------------------------------------------------------------------------
def test_parse_number_reads_ungrouped_thousands():
    # The thousands-group alternative used to match only the first three digits: 1410 -> 141,
    # which silently halved quantities and amounts on every attachment.
    assert N.parse_number("1410") == 1410
    assert N.parse_number("24560") == 24560
    assert N.parse_number("2,115.00") == 2115.0
    assert N.parse_money("$ 416.670") == 416.67


def test_amount_in_words():
    assert N.parse_amount_words(
        "In Words: USD One Thousand Two Hundred Fifteen & Eighty One Cents Only.") == 1215.81
    assert N.parse_amount_words("SAY:US DOLLAR FIVE HUNDRED FORTY SIX POINT SEVENTY ONLY.") == 546.70
    assert N.parse_amount_words("no words here") is None


# --- PI number -----------------------------------------------------------------------
def test_pi_number_from_erp_preview_is_the_pi_no_not_the_entry_no():
    assert extract_pi_number(ERP_PREVIEW) == "YPL C 26/13722"


def test_pi_number_from_attachment_ignores_bank_and_bin_numbers():
    pino = extract_pi_number(ATTACHMENT)
    assert pino == "YPL C 26/13722"
    assert "1234500009876" not in pino        # the advising bank's A/C number


def test_pi_number_from_bilingual_contract_caption():
    assert extract_pi_number(BILINGUAL) == "AN-MWR2612-432A"


def test_pi_number_blank_when_only_unrelated_numbers():
    assert extract_pi_number("A/C No: 1234500009876 Routing No: 123456789") == ""


def test_pi_numbers_match_across_separator_styles():
    assert N.pi_numbers_match("YPL=C=26/13722", "YPL C 26/13722")
    assert not N.pi_numbers_match("26121593162", "1234500009876")


# --- PI date -------------------------------------------------------------------------
def test_pi_date_prefers_the_pi_caption():
    assert extract_pi_date(ATTACHMENT) == date(2026, 12, 13)


def test_pi_date_ignores_delivery_date():
    # "DELIVERY DATE 9-Jan-27" must not win over "DATE日期: 15-Dec-26"
    assert extract_pi_date(BILINGUAL) == date(2026, 12, 15)


# --- supplier ------------------------------------------------------------------------
def test_supplier_is_the_issuer_not_the_buyer():
    name = extract_supplier_name(ATTACHMENT)
    assert "YOUNGSHINE" in name.upper()
    assert "ANANTA" not in name.upper()


def test_supplier_from_beneficiary_line():
    assert "WEIXING" in extract_supplier_name(BILINGUAL).upper()


def test_supplier_from_erp_caption_stops_at_next_caption():
    name = extract_supplier_name(ERP_PREVIEW)
    assert name.upper().startswith("YOUNGSHINE")
    assert "SOURCE" not in name.upper()


# --- totals, lines, UOM ---------------------------------------------------------------
def test_attachment_totals_and_lines():
    doc = parse_text(ATTACHMENT, source="attachment", pi_type=PIType.ACCESSORIES)
    assert doc.total_quantity == 2115.0           # not the amount, and not 211
    assert doc.total_amount == 1215.81            # not 2115 (the quantity)
    assert len(doc.lines) == 3
    assert sorted(round(l.quantity) for l in doc.lines) == [285, 420, 1410]
    assert sorted(round(l.unit_rate, 3) for l in doc.lines) == [0.114, 1.462, 1.52]
    assert doc.uoms == ["PCS"]                    # the KG of "Net Weight" is not an item UOM


def test_total_row_orientation_follows_the_line_sums():
    q, a = P._extract_total_row("TOTAL: 2,115.00 $ 1,215.81")
    assert {q, a} == {2115.0, 1215.81}
    doc = parse_text(ATTACHMENT, source="attachment")
    assert doc.total_amount == 1215.81


def test_header_text_is_not_mistaken_for_a_line_item():
    doc = parse_text(BILINGUAL, source="attachment")
    # "HS Code HS : 83082000 , 96062200" reconciled as 0 x 0 = 0 before the zero-value guard.
    assert all(l.amount and l.unit_rate for l in doc.lines)


def _freight_doc(text, amounts=(6283.2,), total=6283.2, charge=336.0):
    from piauto.models import LineItem, PIDocument
    from piauto.parse import pi_parser
    d = PIDocument(source="attachment", total_amount=total, discount_charge=charge, raw_text=text,
                   lines=[LineItem(amount=a) for a in amounts])
    pi_parser._drop_included_freight(d)
    return d


def test_freight_inside_the_price_is_not_a_charge():
    """K2612233: price CNF CTG, 3,360 x 1.87 = 6,283.20 is the total, and "Freight charge: 336" only
    says how much of it is freight. It was reported as a mismatch against the ERP's 0."""
    d = _freight_doc("Unit Price CNF CTG\nTotal: 3360 6283.20\nInco term:CNF CTG\nFreight charge: 336.00")
    assert d.discount_charge == 0 and "336.00" in d.charge_note


def test_a_charge_on_top_is_never_dropped():
    base = "Inco term: CNF CTG\nTotal: 6283.20\n"
    kept = lambda text, **k: _freight_doc(text, **k).discount_charge == k.get("charge", 336.0)
    assert kept(base + "Freight charge: 336.00\nGrand total: 6,619.20")            # freight added below
    assert kept(base + "Freight charge: 336.00\nNet payable 5947.20")              # or taken off
    assert kept("Total: 6283.20\nFreight charge: 336.00")                          # terms do not include it
    assert kept("FOB Shanghai\nTotal: 6283.20\nFreight charge: 336.00")
    assert kept(base + "Discount: 336.00") and kept(base + "Bank charge: 336.00")
    assert kept(base + "Additional freight charge: 336.00") and kept(base + "Plus freight 336.00")
    assert kept(base + "Freight charge: 336.00", total=6619.2)                     # the total holds the charge
    assert kept(base + "Freight charge: 336.00", amounts=(6000.0,))                 # lines do not add up
    assert kept(base + "Freight charge: 336.00", amounts=(6283.2, None))            # a line was not read
