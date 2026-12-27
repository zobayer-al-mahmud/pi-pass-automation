import os, sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto.parse import normalize as N


def test_parse_number_commas():
    assert N.parse_number("1,592.64") == 1592.64
    assert N.parse_number("132,543.00") == 132543.0
    assert N.parse_number("10,090") == 10090
    assert N.parse_number("abc") is None


def test_parse_money_strips_currency():
    assert N.parse_money("US$ 546.70") == 546.70
    assert N.parse_money("USD 12,900.00") == 12900.0


def test_detect_currency_majority_ignores_stray_token():
    # "TKT.NO." must not read as TK; USD-family majority wins
    t = "Description ART. TKT.NO. ... AMOUNT US$ 100 ... USD 100 DOLLAR"
    assert N.detect_currency(t) == "USD"


def test_detect_currency_genuine_bdt_and_blank():
    assert N.detect_currency("Grand Total Tk. 50,000 BDT Taka") == "BDT"
    assert N.detect_currency("Total EUR 200 €") == "EUR"
    assert N.detect_currency("no currency here") == ""


def test_extract_hs_codes_dotted_and_labelled():
    assert N.extract_hs_codes("HS Code: 5401.10.00 and part 1234") == ["54011000"]
    assert N.extract_hs_codes("H.S. No 54011000") == ["54011000"]
    assert N.extract_hs_codes("no codes, just 12 and 3456") == []


def test_hs_codes_match_prefix():
    assert N.hs_codes_match(["54011000"], ["540110"])      # 8-digit vs 6-digit intl prefix
    assert not N.hs_codes_match(["54011000"], ["610910"])
    assert not N.hs_codes_match([], ["540110"])


def test_parse_date_formats():
    assert N.parse_date("25/11/2026") == date(2026, 11, 25)
    assert N.parse_date("28.10.2026") == date(2026, 10, 28)
    assert N.parse_date("29-Nov-2026") == date(2026, 11, 29)
    assert N.parse_date("30-NOV-26") == date(2026, 11, 30)


def test_normalize_pi_number():
    assert N.normalize_pi_number("*203-013327*") == "203-013327"
    assert N.normalize_pi_number("PI-027935/2026") == "PI-027935/2026"


def test_pi_numbers_match():
    assert N.pi_numbers_match("PI-027935/2026", "PI-027935/2026")
    assert N.pi_numbers_match("2400116918", " 2400116918 ")
    assert N.pi_numbers_match("027935", "PI-027935/2026")
    assert not N.pi_numbers_match("2400116918", "2400116919")


def test_name_similarity():
    assert N.name_similarity("Coats Bangladesh Ltd.", "COATS BANGLADESH LIMITED") >= 0.8
    assert N.name_similarity("YKK Bangladesh Pte Ltd", "YKK BGD") >= 0.5
    assert N.name_similarity("Coats", "Maheen Dizayn") < 0.5


def test_uom_canon():
    assert N.normalize_uom("Pcs") == "PCS"
    assert N.normalize_uom("CONE(S)") == "CON"
    assert N.normalize_uom("MTS") == "MTR"


def test_rate_per_unit():
    assert abs(N.rate_per_unit(8.32, 1000) - 0.00832) < 1e-9
    assert abs(N.rate_per_unit(13.04, 100) - 0.1304) < 1e-9
    assert N.rate_per_unit(0.74, 1) == 0.74


def test_desc_similarity_keyword_and_fabric():
    """Item descriptions match by KEYWORDS, not exact text: a short ERP category name matches a
    fuller/concatenated supplier wording, and a fabric composition matches at any length — while
    genuinely unrelated items stay below the match threshold (0.55)."""
    # accessories: ERP "care bag(s)" vs the supplier's concatenated "H&M CAREBAG- H5.5, 35 GSM"
    assert N.desc_similarity("care bag", "H&M CAREBAG- H5.5, 35 GSM") >= 0.55
    assert N.desc_similarity("CARE BAGS", "H&M CAREBAG- H5.5, 35 GSM") >= 0.55
    # fabric composition: % + fibre name, matched in EITHER direction regardless of extra words
    assert N.desc_similarity("100% recycled polyester",
                             "100% Recycled Post Consumer Polyester Interlinings") >= 0.55
    assert N.desc_similarity("100% Recycled Post Consumer Polyester Interlinings",
                             "100% recycled polyester") >= 0.55
    # unrelated items must NOT match on keywords
    assert N.desc_similarity("metal zipper", "plastic hangtag carton") < 0.55
    assert N.desc_similarity("woven main label", "poly bag sticker") < 0.55


def test_fabric_composition_abbreviations():
    """The supplier's slash code ('N/SP 90/10') states the same composition as the ERP's
    spelled-out form ('90% NYLON 10% SPANDEX'); both parse to the same {fibre: percent} map."""
    assert N.fabric_composition("90% NYLON 10% SPANDEX") == {"NYLON": 90.0, "SPANDEX": 10.0}
    assert N.fabric_composition("N/SP 90/10") == {"NYLON": 90.0, "SPANDEX": 10.0}
    assert N.fabric_composition("49% COTTON 48% POLYESTER 3% SPANDEX") == \
        {"COTTON": 49.0, "POLYESTER": 48.0, "SPANDEX": 3.0}
    # 'C/T/SP 49/48/3' -> cotton / polyester(T=Tetoron) / spandex
    assert N.fabric_composition("C/T/SP49/48/3") == \
        {"COTTON": 49.0, "POLYESTER": 48.0, "SPANDEX": 3.0}
    # a yarn count ('60S*150D') is not a composition and must not be read as one
    assert N.fabric_composition("60S*150D+40D") == {}


def test_fabric_similarity_matches_and_rejects():
    # same cloth, two notations -> full match (used by the Item Description check)
    assert N.fabric_similarity("90% NYLON 10% SPANDEX",
                               "N/SP 90/10,  160X91,  221G/M2") == 1.0
    assert N.desc_similarity("90% NYLON 10% SPANDEX::160X91::221 GSM",
                             "CY3108  N/SP 90/10,  160X91,  221G/M2,  145CM(CW)") >= 0.55
    # genuinely different compositions do not match
    assert N.fabric_similarity("100% COTTON", "100% POLYESTER") == 0.0
    assert N.fabric_similarity("80% COTTON 20% POLYESTER", "50% COTTON 50% POLYESTER") < 0.55
    # one fibre swapped is a different cloth, however much of the rest agrees
    assert N.desc_similarity("49% COTTON 48% POLYESTER 3% SPANDEX WOVEN 240 GSM",
                             "49% COTTON 48% VISCOSE 3% SPANDEX WOVEN 240 GSM") < 0.55
    # fibre-first wording, and a shipment tolerance that is not a composition
    assert N.fabric_composition("Cotton 98% Spandex 2%") == {"COTTON": 98.0, "SPANDEX": 2.0}
    assert N.fabric_compositions("OVER/UNDER 3% IS ACCEPTABLE polyester") == []
    # no composition on one side -> not fabric-comparable (falls back to token logic)
    assert N.fabric_similarity("metal zipper", "100% cotton") is None
    assert not N.fabric_conflict("metal zipper", "100% cotton")
