"""Text + table extraction from PDFs that carry a text layer, via pdfplumber."""
from __future__ import annotations

import threading

PDFIUM = threading.RLock()      # PDFium may only be used by one thread at a time


def _without_hidden_spaces(page):
    """The page without the spaces that lie on top of a printed figure. Excel pads its columns with
    them ("$      320.00"), and the last one can cover the first digit: 500 was read as "5 00" and 320.00
    as "3 20.00". Every other space stays."""
    rows: dict = {}
    for c in page.chars:
        if c["text"] in "0123456789.,":
            rows.setdefault(round(c["top"] / 3), []).append((c["x0"], c["x1"], c["top"]))
    hidden = set()
    for c in page.chars:
        if c["text"].isspace():
            mid, k = (c["x0"] + c["x1"]) / 2, round(c["top"] / 3)
            if any(x0 < mid < x1 and x1 - x0 > 0.5 and abs(top - c["top"]) < 3
                   for n in (k - 1, k, k + 1) for x0, x1, top in rows.get(n, ())):
                hidden.add((c["x0"], c["x1"], c["top"]))
    if not hidden:
        return page
    return page.filter(lambda o: not (o.get("object_type") == "char" and o["text"].isspace()
                                      and (o["x0"], o["x1"], o["top"]) in hidden))


def second_reader(path: str) -> str:
    """The text of the same PDF as PDFium puts it together; '' when it cannot be read."""
    try:
        import pypdfium2 as pdfium
        with PDFIUM:
            pdf = pdfium.PdfDocument(path)
            try:
                return "\n".join(p.get_textpage().get_text_range() for p in pdf).replace("\r", "")
            finally:
                pdf.close()
    except Exception:  # noqa: BLE001 - the first reader stands on its own
        return ""


def extract(path: str) -> dict:
    """{'text','tables','char_count','page_texts','scanned_pages'}. ``scanned_pages`` lists pages that
    are pictures with (almost) no text of their own, so a mixed PDF can have just those read by OCR."""
    import pdfplumber

    page_texts, tables, scanned, pictures = [], [], [], 0
    with pdfplumber.open(path) as pdf:
        for i, page in enumerate(pdf.pages):
            page = _without_hidden_spaces(page)
            t = page.extract_text() or ""
            page_texts.append(t)
            tables += page.extract_tables() or []
            area = sum(max(0, im["x1"] - im["x0"]) * max(0, im["bottom"] - im["top"])
                       for im in page.images)
            pictures += area > 0.8 * page.width * page.height
            if len(t.strip()) < 80 or t.count("(cid:") > 20:
                if area > 0.3 * page.width * page.height or t.count("(cid:") > 20:
                    scanned.append(i)
    text = "\n".join(page_texts)
    return {"text": text, "tables": tables, "char_count": len(text.strip()),
            "page_texts": page_texts, "scanned_pages": scanned,
            "page_is_picture": bool(page_texts) and pictures == len(page_texts)}
