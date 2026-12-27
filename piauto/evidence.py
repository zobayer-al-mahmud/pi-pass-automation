"""The source of every value a PI was judged by: for each field that differs or is not certain, where it stands
in the ERP Preview and in the supplier document, as text and as a picture of that place, next to unchanged
copies of both files. Written once per check into the run's folder (see execlog.ExecutionLog.save_evidence).

It only looks for values that were already read, and says so when one cannot be found again."""
from __future__ import annotations

import os
import re

from .match import certain
from .parse import normalize as N

ZOOM = 2.0                      # of the pictures, against 72 dpi
_WORDS = re.compile(r"[A-Za-z0-9]{3,}")


def _shows(key, value, text) -> float:
    """How well one row of a document shows this value: 0 = not at all."""
    if value in (None, "", "(blank)"):
        return 0.0
    if key == "total_amount":
        ok = isinstance(value, (int, float)) and any(abs(v - value) < 0.005 for v in certain.figures(text))
        return (2.0 if re.search(r"(?i)\btotal\b", text) else 1.0) if ok else 0.0
    if key == "pi_date":
        day = N.parse_date(str(value))
        return (2.0 if re.search(r"(?i)\bdate\b", text) else 1.0) if day and day in certain.dates(text) else 0.0
    if key == "pi_number":
        return 1.0 if len(N.compact(value)) >= 4 and N.compact(value) in N.compact(text) else 0.0
    want = {w.lower() for w in _WORDS.findall(str(value))} - {"ltd", "limited", "bangladesh", "the", "and"}
    have = {w.lower() for w in _WORDS.findall(text)}
    share = len(want & have) / len(want) if want else 0.0
    return share if share >= 0.4 else 0.0


def _pdf_rows(path) -> list:
    """[(page, text, (x0, top, x1, bottom))] of a PDF that carries its own text."""
    import pdfplumber
    from .extract.pdftext import _without_hidden_spaces
    out = []
    with pdfplumber.open(path) as pdf:
        for i, page in enumerate(pdf.pages):
            for r in _without_hidden_spaces(page).extract_text_lines(return_chars=False):
                out.append((i, r["text"], (r["x0"], r["top"], r["x1"], r["bottom"])))
    return out


def _picture(path, page, box):
    """The page around ``box`` with the row marked, as an image."""
    from PIL import ImageDraw
    from .extract import ocr
    img = ocr.render_pages(path, [page], dpi=int(72 * ZOOM))[0].convert("RGB")
    x0, y0, x1, y1 = (v * ZOOM for v in box)
    ImageDraw.Draw(img).rectangle((x0 - 6, y0 - 4, x1 + 6, y1 + 4), outline=(220, 38, 38), width=2)
    return img.crop((0, max(0, int(y0 - 70)), img.width, min(img.height, int(y1 + 70))))


def _scan_row(scan, key, value):
    """(reading name, text, picture) of the row of a scan that shows the value."""
    from PIL import ImageDraw
    best = (0.0, None)
    for r in scan.readings:
        for row in (r.text or "").splitlines():
            s = _shows(key, value, row)
            if s > best[0]:
                best = (s, (r, row))
    if not best[1]:
        return None
    r, row = best[1]
    marks = [w for w in r.words if len(w.text) > 1 and w.text in row]
    from .match.scancheck import FIGURES, _words
    exact = _words(r, key, value) if key in FIGURES and not isinstance(value, str) else []
    if not (exact or marks):
        return r.name, row, None
    w = exact[0] if exact else max(marks, key=lambda w: len(w.text))
    page = scan.pages[w.page].convert("RGB")
    W, H = page.size
    x0, y0, x1, y1 = w.x * W, (w.y - w.h / 2) * H, (w.x + w.w) * W, (w.y + w.h / 2) * H
    ImageDraw.Draw(page).rectangle((x0 - 8, y0 - 8, x1 + 8, y1 + 8), outline=(220, 38, 38), width=4)
    cut = page.crop((0, max(0, int(y0 - 130)), W, min(H, int(y1 + 130))))
    return r.name, row, cut.resize((cut.width // 2, cut.height // 2))


def find(path, doc, key, value) -> dict:
    """{"text", "page", "how", "image"} for one value in one document; "text" is '' when it is not there."""
    none = {"text": "", "page": None, "how": "", "image": None}
    if value in (None, "", "(blank)"):
        return none
    if doc.scan:
        got = _scan_row(doc.scan, key, value)
        return {"text": got[1], "page": None, "how": f"OCR reading: {got[0]}", "image": got[2]} if got else none
    if str(path).lower().endswith(".pdf"):
        rows = _pdf_rows(path)
        scored = [(s, -i) for i, (_, t, _) in enumerate(rows) if (s := _shows(key, value, t))]
        if not scored:
            return none
        page, text, box = rows[-max(scored)[1]]
        return {"text": text, "page": page + 1, "how": "text of the PDF", "image": _picture(path, page, box)}
    rows = (doc.raw_text or "").splitlines()
    scored = [(s, -i) for i, t in enumerate(rows) if (s := _shows(key, value, t))]
    if not scored:
        return none
    i = -max(scored)[1]
    return {"text": rows[i].strip()[:300], "page": None, "how": f"line {i + 1} of the document's text", "image": None}


def collect(erp, att, mr) -> list:
    """One record for every field that is not a plain match."""
    out = []
    for f in mr.field_results:
        if f.matched or not (f.checked or f.mandatory):
            continue
        rec = {"key": f.field_key, "label": f.label, "state": "unclear" if f.unclear else "mismatch", "erp": f.erp_value,
               "pi": f.att_value, "note": f.note, "sides": {}}
        erp_says, pi_says = f.erp_value, f.att_value
        if f.field_key == "item_name" and f.say:
            erp_says, pi_says = f.say[0], f.say[1]
        for side, doc, value in (("preview", erp, erp_says), ("attachment", att, pi_says)):
            try:
                rec["sides"][side] = find(doc.source_path, doc, f.field_key, value)
            except Exception as e:  # noqa: BLE001 - the evidence never changes or stops a check
                rec["sides"][side] = {"text": "", "page": None, "how": f"not found again ({type(e).__name__})", "image": None}
        # the ERP's value standing in the supplier document is what makes a difference doubtful
        if f.unclear:
            try:
                rec["sides"]["erp_value_in_attachment"] = find(att.source_path, att, f.field_key, erp_says)
            except Exception:  # noqa: BLE001
                pass
        out.append(rec)
    return out
