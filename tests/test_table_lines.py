import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto.parse import table_lines as T


def test_merged_supplier_row():
    """A supplier PI whose single table row crams per-colour splits AND the column totals into one
    cell: the LAST number in a qty/amount cell is its total, the line amount is qty x rate (the
    subtotal), and the freight falls out as grand_total - subtotal."""
    tables = [[
        ["ART NO.", "FABRIC.", "COLOR", "QTY (YARD)", "Unit Price", "Amount"],
        ["", "", "", "", "(USD)/Y", "(USD)"],
        ["CY3108  Style No: YBAW27-99", "CY3108  N/SP 90/10,  160X91,  221G/M2,  145CM(CW)",
         "B04289  V79932  Total", "2560 1640  4200.00", "2.50 2.50 Freight 0.05/y CNF Chittagong",
         "6400.00 4100.00 210.00 10710.00"],
    ]]
    out = T.lines_from_tables(tables)
    assert out is not None
    assert len(out["lines"]) == 1
    ln = out["lines"][0]
    assert ln.quantity == 4200.0
    assert ln.unit_rate == 2.5
    assert ln.amount == 10500.0            # subtotal, pairs with the ERP line
    assert "N/SP 90/10" in ln.description
    assert ln.gsm == 221.0
    assert ln.construction == "160X91"
    assert out["total_quantity"] == 4200.0
    assert out["total_amount"] == 10710.0  # grand total (incl. freight)
    assert out["discount_charge"] == 210.0


def test_no_usable_header_returns_none():
    assert T.lines_from_tables([[["a", "b"], ["1", "2"]]]) is None
    assert T.lines_from_tables([]) is None


HEAD = ["Description", "Qty", "Unit Price", "Amount"]


def test_total_row_is_not_an_item():
    out = T.lines_from_tables([[HEAD, ["Main label", "1,000", "0.10", "100.00"],
                                ["Care label", "500", "0.20", "100.00"],
                                ["Total", "1,500", "", "200.00"]]])
    assert len(out["lines"]) == 2
    assert out["total_quantity"] == 1500 and out["total_amount"] == 200.0
    assert out["discount_charge"] is None


def test_line_amount_is_the_stated_one_not_recomputed():
    # the supplier's own arithmetic is wrong: report what the PI says so the check can catch it
    out = T.lines_from_tables([[HEAD, ["Main label", "1000", "0.10", "150.00"]]])
    assert out["lines"][0].amount == 150.0


def test_charge_is_only_reported_when_it_adds_up():
    good = T.lines_from_tables([[HEAD, ["Fabric A", "100", "2.00 Freight 0.1", "200 10 210"]]])
    bad = T.lines_from_tables([[HEAD, ["Fabric A", "100", "2.00 Freight 0.1", "200 10 250"]]])
    assert good["discount_charge"] == 10.0
    assert bad["discount_charge"] is None and bad["total_amount"] == 250.0


def test_colours_at_different_prices():
    out = T.lines_from_tables([[HEAD, ["Fabric A", "100 300 400", "2.00 3.00", "200 900 1100"]]])
    ln = out["lines"][0]
    assert ln.quantity == 400 and ln.amount == 1100 and abs(ln.unit_rate - 2.75) < 1e-9
    assert out["total_amount"] == 1100


def test_price_per_yard_column_is_not_the_quantity():
    out = T.lines_from_tables([[["Fabric", "Price / Yard", "Quantity (Yard)", "Amount"],
                                ["Twill", "2.5", "40", "100"]]])
    assert out["lines"][0].quantity == 40 and out["lines"][0].unit_rate == 2.5


def test_digits_detached_by_the_pdf_are_rejoined():
    out = T.lines_from_tables([[["Pos", "Description", "Quantity", "Price", "Total (USD)"],
                                ["1", "Care bag H5.5", "1,000", "$0.0630", "$ 6 3.00"],
                                ["2", "Care bag H6", "6,000", "$0.0742", "$ 4 45.20"],
                                ["", "Total", "7 ,000", "", "$ 5 08.20"],
                                ["", "TOTAL CTN", "7", "", ""]]])
    assert [l.amount for l in out["lines"]] == [63.0, 445.2]
    assert out["total_quantity"] == 7000 and out["total_amount"] == 508.2


def test_labelled_footer_rows_with_shifted_columns():
    out = T.lines_from_tables([[["Pos", "Description", "Quantity", "Price", "Total (USD)"],
                                ["1", "Care bag H6", "6,000", "$0.0742", "$ 4 45.20"],
                                ["", "", "Bank Charge:", "", "$ 2 5.00"],
                                ["", "", "Total Quantity (Pcs):", "", "6,000"],
                                ["", "", "", "Total Amount", "$ 4 70.20"]]])
    assert out["total_quantity"] == 6000 and out["total_amount"] == 470.2
    assert out["discount_charge"] == 25.0


def _thousands(qty, rate, amount, unit="K"):
    return [[["Description", "", "Unit Price", "", "Qty", "", "Amount"],
             ["Metal button", "", rate, "/ K", qty, unit, amount],
             ["Metal button DIE SET", "", "0.00", "/ SET", "2.000", "SET", "0.00"]]]


def test_quantity_in_thousands_becomes_pieces():
    r = T.lines_from_tables(_thousands("17.850", "59.00", "1053.15"))
    assert r["total_quantity"] == 17850 and abs(r["lines"][0].unit_rate - 0.059) < 1e-9
    assert "thousands" in r["quantity_note"] and "2 SET free of charge" in r["quantity_note"]


def test_thousands_need_the_amount_to_prove_them():
    assert T.lines_from_tables(_thousands("17.850", "59.00", "1500.00"))["total_quantity"] == 17.85
    assert T.lines_from_tables(_thousands("17.850", "59.00", "1053.15", "KG"))["total_quantity"] == 17.85


def test_a_priced_second_unit_is_still_counted():
    g = _thousands("17.850", "59.00", "1053.15")
    g[0][2][2], g[0][2][6] = "5.00", "10.00"
    assert T.lines_from_tables(g)["total_quantity"] == 17852


def test_amount_footer_is_the_stated_total():
    g = _thousands("17.850", "59.00", "1053.15")
    g[0].append(["", "", "", "", "", "Amount:", "1100.00"])
    assert T.lines_from_tables(g)["total_amount"] == 1100.0


def test_a_total_with_a_gap_is_joined_only_when_the_lines_add_up_to_it():
    """26JC6525 prints "Total 1 6,405" under 9,240 + 1,255 + 5,910; it was read as 6,405."""
    head = ["Article No.", "Composition", "Quantity In Yds", "Unit Price", "Amount In US Dollar"]
    rows = [["Y-520", "Fusible White", "9 ,240", "$ 0.07", "$ 6 46.80"], ["Y-520", "Fusible Off-White", "1 ,255", "$ 0.07", "$ 8 7.85"],
            ["Y-520", "Fusible Charcoal", "5 ,910", "$ 0.07", "$ 4 13.70"]]
    total = lambda q, r=rows: T.lines_from_tables([[head, *r, ["Total", "", q, "Total Amt.", "$ 1 ,148.35"]]])["total_quantity"]
    assert total("1 6,405") == 16405
    assert total("1 6,406") == 6406                      # does not add up: stays as printed, and is compared so
    assert total("16,405") == 16405 and total("12,000") == 12000
