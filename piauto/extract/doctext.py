"""Text + table extraction from legacy Word ``.doc`` (OLE2) attachments.

Suppliers very often send the Proforma Invoice as a Word 97-2003 ``.doc`` (OLE2 compound
document, magic ``D0 CF 11 E0``). python-docx cannot read those — it only handles the modern
``.docx`` zip format — so without this module the router fell through to its "treat as a UTF-8
text file" last resort, which reads the binary stream with ``errors='ignore'`` and mangles the
line-item table: the item description, total quantity and currency all come out wrong while a
few loose ASCII runs (PI number, supplier, amount) survive. That produced false SEND-BACKs.

Strategy, best fidelity first:
  1. MS Word via COM (``win32com``) — opens the document read-only and invisibly and reads the
     body text plus every table cell, so the cross-check sees the real fields. Requires Word to
     be installed (it is, on the operator's machine).
  2. Printable byte-run scrape of the raw OLE2 stream — a dependency-free fallback that recovers
     the full invoice text linearly (verified on real supplier ``.doc`` files) when Word/COM is
     unavailable or errors.

Read-only throughout; the file is never modified. Import-safe on any OS (win32com is imported
lazily inside the Word path only).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Below this many characters the Word path is considered to have failed (empty/zero-content
# document) and we fall back to the raw scrape rather than return an empty result.
_MIN_WORD_CHARS = 40

# Printable ASCII runs of >= 4 chars — the readable text embedded in the OLE2 WordDocument
# stream. Short runs are mostly binary/structural noise.
_RUN = re.compile(rb"[\x20-\x7e]{4,}")

# OLE/structural tokens that leak into the scrape; dropping them keeps the parser's heuristics
# from tripping over compound-document plumbing.
_JUNK = re.compile(
    r"(?i)\b(?:Root Entry|WordDocument|SummaryInformation|DocumentSummaryInformation|"
    r"CompObj|ObjectPool|Data|1Table|0Table|Microsoft (?:Word|Office|Forms)|MSWordDoc|"
    r"Word\.Document(?:\.\d+)?|Bjbj|Normal\.dotm?|Times New Roman|Calibri|Arial|"
    r"Cambria Math|HYPERLINK)\b"
)


def _clean_cell(v: str) -> str:
    # Word cell/row marks: BEL (0x07) ends a cell, CR/VT end a line inside a cell.
    return (v or "").replace("\x07", " ").replace("\r", " ").replace("\x0b", " ") \
                    .replace("\n", " ").strip()


TIMEOUT = 60          # seconds; a Word dialog nobody can answer must not freeze the whole run


def _extract_via_word(path: str) -> dict:
    """Read the document in a separate process, so a hung Word can be ended without touching any
    Word window the user has open."""
    with tempfile.TemporaryDirectory() as tmp:
        out, pidfile = os.path.join(tmp, "out.json"), os.path.join(tmp, "pid")
        try:
            r = subprocess.run([sys.executable, "-m", "piauto.extract.doctext", os.path.abspath(path),
                                out, pidfile], cwd=_ROOT, timeout=TIMEOUT, capture_output=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            try:
                with open(pidfile) as f:
                    os.kill(int(f.read()), 9)          # only the Word this read started
            except (OSError, ValueError):
                pass
            raise RuntimeError(f"Word did not answer within {TIMEOUT} seconds")
        if r.returncode or not os.path.exists(out):
            raise RuntimeError((r.stderr or b"").decode("utf-8", "ignore").strip().splitlines()[-1:]
                               or "Word failed")
        with open(out, encoding="utf-8") as f:
            res = json.load(f)
        pdf = res.pop("pdf", None)
        if pdf and os.path.exists(pdf):                # a scan pasted into Word
            from . import ocr
            res = {**ocr.extract_scanned_pdf(pdf), "ocr_used": True}
        return res


def _word_main(path: str, out: str, pidfile: str) -> None:
    import pythoncom
    import win32com.client as win32
    import win32process

    pythoncom.CoInitialize()
    app = win32.DispatchEx("Word.Application")
    doc = None
    try:
        app.Visible = False
        app.DisplayAlerts = 0
        try:
            app.AutomationSecurity = 3                 # never run macros from a supplier's file
        except Exception:  # noqa: BLE001
            pass
        doc = app.Documents.Open(path, ReadOnly=True, AddToRecentFiles=False, Visible=False,
                                 ConfirmConversions=False)
        try:
            with open(pidfile, "w") as f:
                f.write(str(win32process.GetWindowThreadProcessId(doc.ActiveWindow.Hwnd)[1]))
        except Exception:  # noqa: BLE001
            pass
        lines = []

        def add(text):
            for ln in (text or "").replace("\r", "\n").replace("\x07", "\n").replace("\x0b", "\n").split("\n"):
                if ln.strip():
                    lines.append(ln.strip())
        for sec in doc.Sections:                       # letterheads usually sit in the page header
            for kind in (1, 2):
                if sec.Headers(kind).Exists:
                    add(sec.Headers(kind).Range.Text)
        add(doc.Content.Text)
        tables = []
        for t in doc.Tables:
            grid = []
            ncols = int(t.Columns.Count)
            for ri in range(1, int(t.Rows.Count) + 1):
                cells = []
                for ci in range(1, ncols + 1):
                    try:
                        cells.append(_clean_cell(t.Cell(ri, ci).Range.Text))
                    except Exception:  # noqa: BLE001 - merged cell
                        cells.append("")
                if any(cells):
                    grid.append(cells)
                    lines.append("\t".join(cells))
            if grid:
                tables.append(grid)
        for sec in doc.Sections:
            if sec.Footers(1).Exists:
                add(sec.Footers(1).Range.Text)
        text = "\n".join(lines)
        res = {"text": text, "tables": tables, "char_count": len(text.strip())}
        if res["char_count"] < 80:
            res["pdf"] = os.path.join(os.path.dirname(out), "page.pdf")
            doc.ExportAsFixedFormat(res["pdf"], 17)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(res, f)
    finally:
        for close in (lambda: doc.Close(False), app.Quit):
            try:
                close()
            except Exception:  # noqa: BLE001
                pass


def _extract_via_scrape(path: str) -> dict:
    with open(path, "rb") as f:
        data = f.read()
    runs = [m.group().decode("latin-1").strip() for m in _RUN.finditer(data)]
    runs = [r for r in runs if r and not _JUNK.fullmatch(r)]
    text = " ".join(runs)
    text = _JUNK.sub(" ", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return {"text": text, "tables": [], "char_count": len(text.strip())}


def extract(path: str) -> dict:
    """Return {'text','tables','char_count'} for a legacy .doc, via Word COM then raw scrape."""
    why = "the document looked empty"
    for attempt in range(2):                  # Word can still be closing from the previous document
        try:
            out = _extract_via_word(path)
            if out["char_count"] >= _MIN_WORD_CHARS:
                return out
            break
        except Exception as e:  # noqa: BLE001
            why = str(e) or type(e).__name__
            time.sleep(1.0)
    out = _extract_via_scrape(path)
    out["warnings"] = [f"Word could not open this .doc ({why}); its text was read without the table"]
    return out


if __name__ == "__main__":
    _word_main(*sys.argv[1:4])
