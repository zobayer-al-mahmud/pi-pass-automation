"""What a file really is, from its content. Suppliers and the ERP both hand over files whose
extension does not match (a scan saved as .pdf, an RTF named .doc), so names are never trusted."""
from __future__ import annotations

import zipfile


def detect(path: str):
    """The true extension incl. dot, or None when the content is not a recognized document."""
    try:
        with open(path, "rb") as f:
            head = f.read(1024)
    except OSError:
        return None
    if b"%PDF" in head[:1024]:
        return ".pdf"
    for magic, ext in ((b"\xFF\xD8\xFF", ".jpg"), (b"\x89PNG", ".png"), (b"II*\x00", ".tif"),
                       (b"MM\x00*", ".tif"), (b"GIF8", ".gif"), (b"BM", ".bmp"), (b"{\\rtf", ".rtf")):
        if head.startswith(magic):
            return ext
    if head[:4] == b"PK\x03\x04":                          # Office Open XML (or a plain zip)
        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
        except (OSError, zipfile.BadZipFile):
            return None
        for part, ext in (("word/", ".docx"), ("xl/", ".xlsx"), ("ppt/", ".pptx")):
            if any(n.startswith(part) for n in names):
                return ext
        return None                                        # some other zip: do not guess
    if head[:8] == b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1":    # legacy Office, told apart by stream name
        try:
            with open(path, "rb") as f:
                blob = f.read()
        except OSError:
            return None
        for stream, ext in (("WordDocument", ".doc"), ("Workbook", ".xls"), ("Book\x00", ".xls"),
                            ("PowerPoint", ".ppt")):
            if stream.encode("utf-16-le") in blob:
                return ext
        return None
    low = head.lstrip().lower()
    if low.startswith((b"<!doctype html", b"<html")):
        return ".html"
    return None
