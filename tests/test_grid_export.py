"""Tests for the native Excel-export grid parser (records_from_export_file).

Builds a synthetic workbook shaped like the live 'Excel >>' export (two title rows, a header row
containing PI_ID, then data rows) so the parser is covered without a live ERP or a binary fixture."""
import openpyxl
import pytest

from piauto.erp.grid import records_from_export_file

# The real export's header row (order matters only for building the fixture; the parser matches by
# name, case-insensitively, first-occurrence-wins for the duplicated headers).
HEADER = ["PI_ID", "COMPANY_ALIAS", "BUYER_NAME", "PI_DATE", "ITEM_TYPE", "PI_VALUE", "CURRENCY",
          "Gmt Qty", "SUPPLIER_NAME", "MERCHANDISER", "Entry Date", "App Date", "PI Status",
          "BBLC_ID", "Total record", "TXT_SUM_PI_VAL", "Group", "PRIORITY_LEVEL", "Creator",
          "ENTRY_NO", "BBLC", "Consign", "Suggested", "Amnd", "SUPPDOC_ID", "CRI", "Suggested",
          "Order", "No of\nAttach.", "No of\nAttach.", "HS", "Pay", "BBLC Suggested"]


def _row(pi_id, date, item, value, supplier, creator, entry_no, attach):
    r = [None] * len(HEADER)
    r[0] = pi_id; r[3] = date; r[4] = item; r[5] = value; r[8] = supplier
    r[18] = creator; r[19] = entry_no; r[28] = attach; r[29] = 0
    return r


def _make(tmp_path, data_rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Date Range:", "2026-11-07", "to", "2026-12-07"])
    ws.append([None])
    ws.append(HEADER)
    for r in data_rows:
        ws.append(r)
    p = tmp_path / "export.xlsx"
    wb.save(p)
    return str(p)


def test_parses_all_rows_and_fields(tmp_path):
    path = _make(tmp_path, [
        _row("MT2304353", "06-DEC-26", "F", 4148.0, "MIDLAND TEXTILE", "SHATABDI", 26120792803, 1),
        _row("2707939", "04-DEC-26", "A", 3242.98, "Prym Fashion", "irin", 26120792800, 0),
    ])
    recs = records_from_export_file(path)
    assert len(recs) == 2
    a = recs[0]
    assert a.id == "pi1" and a.row_index == 0
    assert a.pi_number == "MT2304353"
    assert a.pi_date == "06-DEC-26"
    assert a.supplier == "MIDLAND TEXTILE"
    assert a.amount == 4148.0
    assert a.submitted_by == "SHATABDI"
    assert a.entry_no == "26120792803"
    assert a.doc_available is True
    assert recs[1].doc_available is False          # attach count 0
    assert recs[1].id == "pi2"


def test_amount_with_commas_and_float_entry_no(tmp_path):
    path = _make(tmp_path, [
        _row("X-1", "01-DEC-26", "F", "1,041.86", "ACME", "me", 26120792797.0, 2),
    ])
    r = records_from_export_file(path)[0]
    assert r.amount == 1041.86
    assert r.entry_no == "26120792797"             # trailing .0 trimmed


def test_dedup_by_pi_number(tmp_path):
    path = _make(tmp_path, [
        _row("DUP", "01-DEC-26", "F", 10.0, "S", "u", 1, 1),
        _row("DUP", "02-DEC-26", "F", 20.0, "S", "u", 2, 1),
        _row("UNIQ", "03-DEC-26", "F", 30.0, "S", "u", 3, 0),
    ])
    recs = records_from_export_file(path)
    assert [r.pi_number for r in recs] == ["DUP", "UNIQ"]


def test_stops_at_blank_pi_id(tmp_path):
    rows = [_row("A", "01-DEC-26", "F", 1.0, "S", "u", 1, 0)]
    blank = [None] * len(HEADER)                    # footer/total row with no PI_ID
    rows.append(blank)
    path = _make(tmp_path, rows)
    recs = records_from_export_file(path)
    assert len(recs) == 1 and recs[0].pi_number == "A"


def test_missing_pi_id_header_raises(tmp_path):
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["no", "header", "here"]); ws.append([1, 2, 3])
    p = tmp_path / "bad.xlsx"; wb.save(p)
    with pytest.raises(RuntimeError, match="PI_ID"):
        records_from_export_file(str(p))
