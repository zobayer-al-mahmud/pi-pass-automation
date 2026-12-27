"""Pick the right reader for a document by its content, with OCR for scans and photos."""
from __future__ import annotations

import os

from . import doctext, excel, filetype, htmltext, ocr, pdftext, wordtext

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif"}
EXCEL_EXTS = {".xlsx", ".xlsm", ".xls"}
# Below this many characters a "text" PDF is really a scan -> try OCR.
MIN_TEXT_CHARS = 80


def _ocr(warnings, method, read) -> dict:
    try:
        out = read()
    except ocr.OcrUnavailable as e:
        warnings.append(f"This document is a scan and OCR is unavailable: {e}")
        return {"text": "", "tables": [], "char_count": 0, "method": method, "ocr_used": False,
                "warnings": warnings}
    if out.get("confidence", 100) < 60:
        warnings.append(f"poor scan: OCR confidence {out['confidence']:.0f}%")
    out.update(method=method, ocr_used=True, warnings=warnings)
    return out


def _pdf(path: str, warnings: list) -> dict:
    out = pdftext.extract(path)
    pages, texts = out.pop("scanned_pages"), out.pop("page_texts")
    if out["char_count"] < MIN_TEXT_CHARS:
        res = _ocr(warnings, "pdf-ocr", lambda: ocr.extract_scanned_pdf(path))
        return res if res["ocr_used"] else {**out, "method": "pdf-text", "ocr_used": False,
                                            "warnings": warnings}
    if pages:                                           # typed pages and scanned pages in one PDF
        typed = "\n".join(t for i, t in enumerate(texts) if i not in pages)
        res = _ocr(warnings, "pdf-mixed", lambda: ocr.extract_scanned_pdf(path, pages, typed))
        if res["ocr_used"]:
            return {**res, "tables": out["tables"]}
    out.update(method="pdf-text", ocr_used=False, warnings=warnings)
    return out


def read_as_scan(path: str):
    """The pages of a PDF read as pictures, whatever text the file carries; None without OCR."""
    out = _ocr([], "pdf-ocr", lambda: ocr.extract_scanned_pdf(path))
    return out if out["ocr_used"] and out.get("readings") else None


def extract(path: str) -> dict:
    """{'text','tables','char_count','method','ocr_used','warnings'} and, for scans, 'readings'."""
    ext = filetype.detect(path) or os.path.splitext(path)[1].lower()
    warnings: list = []
    if ext == ".pdf":
        return _pdf(path, warnings)
    if ext in IMAGE_EXTS:
        return _ocr(warnings, "ocr-image", lambda: ocr.extract_image(path))
    if ext in EXCEL_EXTS:
        out, method = excel.extract(path), "excel"
    elif ext == ".docx":
        out, method = wordtext.extract(path), "word"
        images = out.pop("images", [])
        if images:
            return _ocr(warnings, "word-ocr", lambda: ocr.extract_images(images, path))
    elif ext in (".doc", ".rtf"):
        out, method = doctext.extract(path), "word-doc"
        if out["char_count"] < MIN_TEXT_CHARS:
            warnings.append("legacy .doc yielded little readable text")
    elif ext in (".html", ".htm"):
        out, method = htmltext.extract(path), "html"
    elif ext in (".txt", ".csv", ""):
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        out, method = {"text": text, "tables": [], "char_count": len(text.strip())}, "plain"
    else:
        # reading an unknown binary as text produces plausible-looking fragments; report it instead
        return {"text": "", "tables": [], "char_count": 0, "method": "none", "ocr_used": False,
                "warnings": [f"unsupported attachment type {ext or 'unknown'}"]}
    used = bool(out.pop("ocr_used", False))
    out.update(method=method, ocr_used=used, warnings=warnings + out.pop("warnings", []))
    return out
