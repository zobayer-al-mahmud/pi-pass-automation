"""Read the submitted-PI list straight from the live PI Register grid - WITHOUT opening or
downloading any PDF (spec feature 1: populate the selection table from the grid only).

The Pridesys ERP is an Oracle Forms applet rendered on a Java ``SunAwtFrame`` canvas - there is no
DOM. The most reliable "accessible grid data" path on Windows is therefore the **Java Access
Bridge** (JAB); OCR of the grid region is the fallback when JAB is unavailable. Both need
host calibration, so they are exercised live with the user (Phase E); ``--probe`` reports what each
strategy can see. A ``fixture`` strategy backs the panel/tests here with no live ERP.

    list_submitted_pis(settings, strategy="auto") -> [PIRecord]
        strategy: "auto" (jab -> ocr), "jab", "ocr", "fixture", "captured"

    python -m piauto.erp.grid --probe      # on the ERP host, with the PI Register open + filtered

A PIRecord keeps ``row_index`` so selective capture can map a chosen PI back to its grid row, and
``id`` as the stable selection key the UI/worker use. De-duplicated by PI number; order preserved.
This module is import-safe on any OS (it only touches pyjab/pyautogui/pytesseract inside functions).
"""
from __future__ import annotations

import glob
import json
import os
import re
from dataclasses import dataclass, asdict
from typing import Optional

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CAP_DIR = os.path.join(ROOT, "logs", "erp_capture")
PI_LIST_FIXTURE = os.path.join(ROOT, "data", "fixtures", "pi_list.json")
PI_LIST_CACHE = os.path.join(ROOT, "logs", "pi_list.json")
SHOTS = os.path.join(ROOT, "logs", "live_cal")


@dataclass
class PIRecord:
    id: str                              # stable selection key (maps to the capture id, e.g. "pi1")
    pi_number: str = ""
    pi_date: str = ""
    supplier: str = ""
    amount: Optional[float] = None
    submitted_by: str = ""
    doc_available: bool = False
    row_index: Optional[int] = None      # grid row (0-based) for selective live capture
    report_id: str = ""                  # P_PI_NO for the Oracle Reports servlet (HTTP Preview)
    attachment_url: str = ""             # direct supplier-doc URL when the ERP exposes one
    entry_no: str = ""                   # ERP ENTRY_NO from the native export (Preview-id candidate)

    def to_dict(self):
        return asdict(self)


def _dedup(records):
    """Drop duplicate PI numbers (spec: no duplicated PI records), keeping first occurrence and
    preserving order. Records without a PI number are kept as-is (keyed by id)."""
    seen, out = set(), []
    for r in records:
        key = r.pi_number or r.id
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


# --- strategies --------------------------------------------------------------
def derive_from_captures(cap_dir: str = CAP_DIR) -> list:
    """DEV/fixture convenience: build the list by parsing the pairs ALREADY captured locally in
    logs/erp_capture (this reads local files only - it does NOT drive or download from the ERP).
    Used so the panel and tests have a realistic, selectable list without the live grid."""
    from ..livecheck import list_pairs, list_missing_attachments
    from ..parse.pi_parser import parse_pi_file
    out = []
    pairs = {idx: (erp, att) for idx, erp, att in list_pairs(cap_dir)}
    for idx, erp in list_missing_attachments(cap_dir):
        pairs.setdefault(idx, (erp, None))
    for idx in sorted(pairs):
        erp_pdf, att = pairs[idx]
        rec = PIRecord(id=f"pi{idx}", row_index=idx - 1, doc_available=bool(att))
        try:
            doc = parse_pi_file(erp_pdf, source="erp")
            rec.pi_number = doc.pi_number or f"pi{idx}"
            rec.pi_date = doc.pi_date.isoformat() if doc.pi_date else ""
            rec.supplier = doc.supplier_name or ""
            rec.amount = doc.total_amount
        except Exception:
            rec.pi_number = f"pi{idx}"
        out.append(rec)
    return _dedup(out)


def _from_fixture() -> list:
    """Load a saved PI list (data/fixtures/pi_list.json) if present, else derive from captures."""
    if os.path.exists(PI_LIST_FIXTURE):
        with open(PI_LIST_FIXTURE, "r", encoding="utf-8") as f:
            rows = json.load(f)
        return _dedup([PIRecord(**{k: r.get(k) for k in PIRecord.__dataclass_fields__
                                   if k in r}) for r in rows])
    return derive_from_captures()


# --- native export strategy (the user's chosen path: "native export first") -----------------
# The PI Register (GR_1317) has an "Excel >>" button that exports the CURRENTLY FILTERED grid to a
# fresh Excel workbook (Book1) via OLE — so it respects the user's Submitted-By filter and gives a
# clean, structured, no-OCR read of every submitted PI. We click it, save the workbook to a file,
# and parse it. Frame-relative button coord (frame moved to capture.FRAME); override via
# settings.erp.register.excel_btn.
EXPORT_FILE = os.path.join(ROOT, "logs", "erp_capture", "pi_register_export.xlsx")
EXCEL_BTN_REL = (487, 832)   # "Excel >>" relative to the Forms frame origin (fallback only)
EXCEL_OFFSET_X = 90          # Excel >> sits ~90px right of the orange Refresh button's centre


def _find_excel_button_xy(rect, offset_x: int = EXCEL_OFFSET_X, k: float = 1.0):
    """Locate the 'Excel >>' button WITHOUT assuming the window's size/position (so we never move or
    resize the Forms frame — doing so breaks the MDI layout and resets the user's filter). The
    register's bottom toolbar has a distinctive solid-orange 'Refresh' button ~70px wide; we find the
    longest horizontal orange run in the lower part of the frame and place Excel >> a fixed offset to
    its right. ``k``: real pixels for one measured pixel (view.py). Returns absolute (x, y) or None. Geometry-independent: validated on both the normal
    and maximised register layouts."""
    from PIL import ImageGrab
    l, t, r, b = rect
    img = ImageGrab.grab(all_screens=True).convert("RGB")
    W, H = img.size
    px = img.load()
    y_lo = int(t + 0.55 * (b - t))      # toolbar is in the lower part of the frame
    best = None                          # (runlen, y, x0, x1)
    for y in range(max(0, y_lo), min(H, b)):
        x = max(0, l)
        xr = min(W, r)
        while x < xr:
            pr, pg, pb = px[x, y]
            if pr > 225 and 120 < pg < 185 and pb < 80:
                x0 = x
                while x < xr:
                    pr, pg, pb = px[x, y]
                    if pr > 225 and 120 < pg < 185 and pb < 80:
                        x += 1
                    else:
                        break
                if 45 * k <= (x - x0) <= 120 * k and (best is None or (x - x0) > best[0]):
                    best = (x - x0, y, x0, x - 1)
            else:
                x += 1
    if best is None:
        return None
    _, y, x0, x1 = best
    return ((x0 + x1) // 2 + round(offset_x * k), y)

# Header-name -> PIRecord field. Matched case-insensitively on the export's header row (the row that
# contains "PI_ID"); the first occurrence of a duplicated header wins (the sheet repeats a couple).
_EXPORT_COLS = {
    "pi_id": "pi_number", "pi_date": "pi_date", "supplier_name": "supplier",
    "pi_value": "amount", "creator": "submitted_by", "entry_no": "entry_no",
    "no of attach.": "doc_available",
}


def _norm_header(v) -> str:
    return " ".join(str(v or "").split()).strip().lower()


def records_from_export_file(path: str = EXPORT_FILE) -> list:
    """Parse an 'Excel >>' register export (.xlsx) into [PIRecord]. Pure (openpyxl only) and
    unit-testable against a saved export — no live ERP. Finds the header row by locating 'PI_ID',
    maps columns by name, and reads every data row until PI_ID runs out. Keeps the grid order in
    ``row_index`` so selective live capture maps a chosen PI back to its on-screen row, and keeps
    ``id`` = 'pi{n}' as the stable selection/capture key."""
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    # locate the header row (contains PI_ID)
    hdr_i = next((i for i, r in enumerate(rows)
                  if any(_norm_header(c) == "pi_id" for c in r)), None)
    if hdr_i is None:
        raise RuntimeError("export has no PI_ID header row — not a PI Register export?")
    header = [_norm_header(c) for c in rows[hdr_i]]
    idx = {}
    for ci, name in enumerate(header):
        if name in _EXPORT_COLS and _EXPORT_COLS[name] not in idx.values():
            idx[ci] = _EXPORT_COLS[name]
    out, n = [], 0
    for r in rows[hdr_i + 1:]:
        fields = {}
        for ci, field in idx.items():
            fields[field] = r[ci] if ci < len(r) else None
        pino = fields.get("pi_number")
        if pino in (None, ""):
            continue                      # past the data (blank/footer row)
        n += 1
        rec = PIRecord(id=f"pi{n}", row_index=n - 1)
        rec.pi_number = str(pino).strip()
        d = fields.get("pi_date")
        rec.pi_date = d.date().isoformat() if hasattr(d, "date") else str(d or "").strip()
        rec.supplier = str(fields.get("supplier") or "").strip()
        try:
            rec.amount = float(str(fields.get("amount")).replace(",", "")) \
                if fields.get("amount") not in (None, "") else None
        except (TypeError, ValueError):
            rec.amount = None
        rec.submitted_by = str(fields.get("submitted_by") or "").strip()
        rec.entry_no = str(fields.get("entry_no") or "").strip().split(".")[0]
        try:
            rec.doc_available = float(fields.get("doc_available") or 0) > 0
        except (TypeError, ValueError):
            rec.doc_available = bool(fields.get("doc_available"))
        out.append(rec)
    return _dedup(out)


def _list_via_export(settings=None, *, export_file: str = None, timeout: float = 45.0) -> list:
    """Drive the live register's 'Excel >>' export, save the workbook, and parse it (host-only).

    Fully respects the user's current Submitted-By filter (the button exports exactly what the grid
    shows). Reads NO PDFs. Needs pywin32 + openpyxl + the register open. The workbook is bound from
    the COM Running Object Table (the export opens a fresh unsaved 'Book1'), saved to ``export_file``,
    then closed so Excel does not accumulate books across fetches."""
    import time
    try:
        import pyautogui
        import pythoncom
        import win32com.client.dynamic as _dyn
        import openpyxl  # noqa: F401
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f"native-export deps unavailable: {type(e).__name__}: {e}")
    from . import capture as cap

    import win32gui
    import win32con
    export_file = export_file or EXPORT_FILE
    reg_cfg = ((settings or {}).get("erp", {}) or {}).get("register", {}) or {}
    offset_x = int(reg_cfg.get("excel_offset", EXCEL_OFFSET_X))

    hwnd = cap._find_forms_hwnd()
    if not hwnd:
        raise RuntimeError("ERP Forms window (SunAwtFrame) not found — is the register open?")
    pyautogui.FAILSAFE = False
    # Bring the frame to the front WITHOUT resizing it (a resize breaks the Forms MDI layout and
    # resets the user's Submitted-By filter). Only if it sits on a secondary monitor (where this
    # host's DPI scaling mis-maps absolute clicks) do we move it onto the primary monitor, keeping
    # its exact size so the layout is preserved.
    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    rect = win32gui.GetWindowRect(hwnd)
    if rect[0] >= 1900 or rect[1] >= 1060 or rect[0] < -50:
        w, h = rect[2] - rect[0], rect[3] - rect[1]
        try:
            win32gui.MoveWindow(hwnd, 200, 80, w, h, True)
        except Exception:
            pass
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    time.sleep(0.8)
    rect = win32gui.GetWindowRect(hwnd)
    ox, oy = rect[0], rect[1]
    from . import view
    excel_xy = _find_excel_button_xy(rect, offset_x, view.factor())
    if excel_xy is None:
        raise RuntimeError("Could not locate the 'Excel >>' button on the register (orange Refresh "
                           "anchor not found) — is the PI Register the active screen?")

    def _find_book1():
        # The export opens a fresh UNSAVED workbook whose ROT moniker is just "Book<N>" (a saved
        # book's moniker is a full path ending .xlsx). Pick the highest-numbered unsaved book =
        # the most recent export.
        ctx = pythoncom.CreateBindCtx(0)
        rot = pythoncom.GetRunningObjectTable()
        best, best_n = None, -1
        for mk in rot:
            try:
                name = mk.GetDisplayName(ctx, None)
            except Exception:
                continue
            m = re.fullmatch(r"Book(\d+)", name or "")
            if m and int(m.group(1)) > best_n:
                try:
                    unk = rot.GetObject(mk)
                    best = _dyn.Dispatch(unk.QueryInterface(pythoncom.IID_IDispatch))
                    best_n = int(m.group(1))
                except Exception:
                    continue
        return best

    # A stale Book1 from a previous export would be parsed by mistake — close it first.
    stale = _find_book1()
    if stale is not None:
        try:
            stale.Close(False)
        except Exception:
            pass
        time.sleep(0.5)

    pyautogui.click(*excel_xy)           # "Excel >>" (orange-Refresh anchored)
    wb = None
    end = time.time() + timeout
    while time.time() < end:
        wb = _find_book1()
        if wb is not None:
            break
        time.sleep(0.6)
    if wb is None:
        raise RuntimeError("Excel export did not open a workbook — check the 'Excel >>' button "
                           "coordinate (settings.erp.register.excel_btn) and that Excel is installed.")
    os.makedirs(os.path.dirname(export_file), exist_ok=True)
    try:
        wb.SaveAs(os.path.abspath(export_file), 51)   # 51 = xlOpenXMLWorkbook (.xlsx)
    finally:
        try:
            wb.Close(False)
        except Exception:
            pass
    return records_from_export_file(export_file)


def _list_via_jab(settings=None):
    """Read the grid via the Java Access Bridge (accessible table rows). Host-only; needs pyjab and
    a JRE with the Access Bridge enabled. Returns [PIRecord] or raises if unavailable/uncalibrated.

    The concrete accessible-tree walk for GR_1317 is calibrated with the user on the ERP host
    (Phase E) - at that point this reads each row's PI-No/Date/Supplier/Amount/Submitted-By/Doc
    cells. Until calibrated it signals "unavailable" so ``auto`` falls through to OCR."""
    try:
        from pyjab.jabdriver import JABDriver  # noqa: F401
    except Exception as e:  # pyjab or the Access Bridge not present
        raise RuntimeError(f"Java Access Bridge unavailable: {type(e).__name__}: {e}")
    # Calibrated live (Phase E): connect to the "Pridesys" window, find the GR_1317 table, iterate
    # rows -> cells. Kept as an explicit, un-guessed hook so an uncalibrated read can't invent data.
    raise RuntimeError("JAB grid read pending host calibration (Phase E) - run --probe on the host")


def _list_via_ocr(settings=None, *, save_shot=True):
    """Fallback: OCR the grid region, slicing by calibrated column x-ranges. Host-only; needs
    pyautogui + pytesseract (and the Tesseract binary). Column ranges come from settings
    erp.register.columns and MUST be calibrated on the host (Phase E)."""
    try:
        import pyautogui  # noqa: F401
        import pytesseract  # noqa: F401
    except Exception as e:
        raise RuntimeError(f"OCR deps unavailable: {type(e).__name__}: {e}")
    cols = (((settings or {}).get("erp", {}) or {}).get("register", {}) or {}).get("columns")
    if not cols:
        raise RuntimeError("OCR grid read needs calibrated column ranges "
                           "(settings.erp.register.columns) - run --probe on the host")
    # Calibrated live (Phase E): screenshot the grid rect, slice each row by `cols`, OCR each cell.
    raise RuntimeError("OCR grid read pending host calibration (Phase E) - run --probe on the host")


def list_submitted_pis(settings: dict = None, strategy: str = "auto",
                       cap_dir: str = CAP_DIR, cache: bool = True) -> list:
    """Return the submitted PIs as [PIRecord]. See module docstring for strategies.

    ``auto`` prefers real grid data (JAB) over OCR, per the user. The caller (the panel/worker)
    picks ``fixture`` when there is no live ERP and ``auto`` on the host. Always re-reads fresh
    (spec/user: the list must re-pull on every login + Submitted-By filter) and, when ``cache``,
    snapshots the result to logs/pi_list.json for display only - never served in place of a pull."""
    strategy = (strategy or "auto").lower()
    if strategy == "fixture":
        records = _from_fixture()
    elif strategy == "captured":
        records = derive_from_captures(cap_dir)
    elif strategy in ("snapshot", "upload"):
        # Process exactly the list the user is looking at — the cached snapshot from an Excel
        # import (/api/pis/import) or a live "Fetch PIs from ERP" export. Drives nothing.
        records = _dedup(records_from_cache())
    elif strategy == "export":
        records = _dedup(_list_via_export(settings))
    elif strategy == "jab":
        records = _dedup(_list_via_jab(settings))
    elif strategy == "ocr":
        records = _dedup(_list_via_ocr(settings))
    else:  # auto: native export first (user's choice), then JAB, then OCR
        try:
            records = _dedup(_list_via_export(settings))
        except Exception:
            try:
                records = _dedup(_list_via_jab(settings))
            except Exception:
                records = _dedup(_list_via_ocr(settings))
    if cache:
        write_cache(records)
    return records


def read_cached() -> list:
    """The last fetched snapshot (display only, as dicts). Fresh fetches overwrite it."""
    try:
        with open(PI_LIST_CACHE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return []


def write_cache(records) -> None:
    """Persist a [PIRecord] (or dict) list as the current snapshot (logs/pi_list.json) so the panel
    (/api/pis/list) and the worker (strategy 'snapshot') both see the same list the user selected
    from. Used by the Excel-import endpoint and by list_submitted_pis after a fresh pull."""
    try:
        os.makedirs(os.path.dirname(PI_LIST_CACHE), exist_ok=True)
        rows = [(r if isinstance(r, dict) else r.to_dict()) for r in records]
        with open(PI_LIST_CACHE, "w", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def records_from_cache() -> list:
    """Reconstruct [PIRecord] from the cached snapshot (the Excel import / last fetch). Lets the
    worker process the EXACT rows the user imported and selected, with no live grid read."""
    fields = PIRecord.__dataclass_fields__
    return [PIRecord(**{k: r.get(k) for k in fields if k in r}) for r in read_cached()]


def _probe() -> int:
    """On the ERP host, with the PI Register open + filtered: report what each strategy can see.
    This is the 'first inspect the register grid' step, run live with the user (Phase E)."""
    print("PI Register grid probe\n" + "=" * 40)
    os.makedirs(SHOTS, exist_ok=True)
    try:
        import pyautogui
        shot = os.path.join(SHOTS, "grid_probe.png")
        pyautogui.screenshot().save(shot)
        print(f"[ok] saved a full screenshot for calibration: {shot}")
    except Exception as e:
        print(f"[--] screenshot unavailable: {type(e).__name__}: {e}")
    for name, fn in (("Java Access Bridge", _list_via_jab), ("OCR", _list_via_ocr)):
        try:
            recs = fn()
            print(f"[ok] {name}: {len(recs)} row(s)")
            for r in recs[:5]:
                print("     ", r.to_dict())
        except Exception as e:
            print(f"[--] {name}: {e}")
    print("\nNext: calibrate the working strategy (JAB tree or OCR column ranges) with the user,\n"
          "then wire it into capture of ONLY the selected rows.")
    return 0


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="piauto.erp.grid")
    ap.add_argument("--probe", action="store_true", help="report what each grid strategy can see")
    ap.add_argument("--strategy", default="fixture", help="fixture|captured|jab|ocr|auto")
    args = ap.parse_args(argv)
    if args.probe:
        return _probe()
    for r in list_submitted_pis(strategy=args.strategy):
        print(r.to_dict())
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(main())
