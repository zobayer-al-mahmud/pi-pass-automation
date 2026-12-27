"""Text + table extraction from Excel attachments (.xlsx via openpyxl, legacy .xls via xlrd).

Cells are given as they are displayed: a cell holding 10710 formatted 0.00 reads "10710.00", and
binary noise (10499.999999999998) is rounded away. Hidden sheets are ignored: suppliers keep earlier
invoices there."""
from __future__ import annotations

import datetime
import re


def _show(v, fmt: str = "") -> str:
    if v is None or isinstance(v, bool):
        return ""
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.strftime("%d-%b-%Y")
    if isinstance(v, (int, float)):
        m = re.search(r"0\.(0+)", fmt or "")
        if "%" in (fmt or ""):
            return f"{v * 100:g}%"
        if m:
            return f"{v:.{len(m.group(1))}f}"
        return str(int(v)) if float(v).is_integer() else f"{round(v, 6):g}" if abs(v) < 1 else f"{round(v, 4)}"
    return re.sub(r"\s+", " ", str(v)).strip()


def _pack(sheets) -> dict:
    tables, lines = [], []
    for grid in sheets:
        grid = [r for r in grid if any(r)]
        if grid:
            tables.append(grid)
            lines += ["  ".join(c for c in r if c) for r in grid]
    text = "\n".join(lines)
    return {"text": text, "tables": tables, "char_count": len(text.strip())}


def extract(path: str) -> dict:
    with open(path, "rb") as f:
        legacy = f.read(4) == b"\xD0\xCF\x11\xE0"
    return _xls(path) if legacy else _xlsx(path)


def _xlsx(path: str) -> dict:
    from openpyxl import load_workbook
    wb = load_workbook(path, data_only=True)
    try:
        out = _pack([[_show(c.value, c.number_format) for c in row] for row in ws.iter_rows()]
                    for ws in wb.worksheets if ws.sheet_state == "visible")
    finally:
        wb.close()
    # a workbook saved without calculated results shows its formulas as empty cells
    if _has_uncalculated(path):
        out["warnings"] = ["some Excel formulas carry no saved result, so their values are unread"]
    return out


def _has_uncalculated(path: str) -> bool:
    from openpyxl import load_workbook
    a, b = load_workbook(path, data_only=True), load_workbook(path)
    try:
        return any(isinstance(c.value, str) and c.value.startswith("=") and a[ws.title][c.coordinate].value is None
                   for ws in b.worksheets for row in ws.iter_rows() for c in row)
    finally:
        a.close()
        b.close()


def _xls(path: str) -> dict:
    import xlrd
    wb = xlrd.open_workbook(path, formatting_info=True)

    def cell(c):
        if c.ctype == xlrd.XL_CELL_DATE:
            return _show(xlrd.xldate_as_datetime(c.value, wb.datemode))
        if c.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
            return ""
        return _show(c.value, wb.format_map[wb.xf_list[c.xf_index].format_key].format_str)
    return _pack([[cell(c) for c in sh.row(i)] for i in range(sh.nrows)]
                 for sh in wb.sheets() if sh.visibility == 0)
