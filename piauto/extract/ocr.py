"""OCR for scanned PDFs, photographed PIs and other image attachments (Tesseract).

An invoice is a table, and Tesseract's plain text output reads it column by column, which separates
every quantity from its price. The words are therefore taken with their positions and put back into
rows. Each page is read at least twice in different ways (see scan.py); ``readings`` carries both texts
so the parser can check one against the other instead of trusting a single misread digit.

Raises OcrUnavailable when the OCR stack is missing: the PI is then reported as unreadable, never
passed.
"""
from __future__ import annotations

import os
import re
import shutil
import statistics
from concurrent.futures import ThreadPoolExecutor

DPI = 300
READ_TIMEOUT = 30          # seconds for one page
_WORKERS = max(2, min(6, (os.cpu_count() or 4) // 2))
_BORDER = re.compile(r"[|{}\[\]\u2014_~\u00a6\ufffd]+")          # table rules read as characters
_checked = None


class OcrUnavailable(RuntimeError):
    pass


def _configure_cmd():
    """Find the Tesseract binary when the Windows installer left it off PATH."""
    try:
        import pytesseract
    except Exception:
        return
    # one core per page is faster overall than several cores fighting over each page
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    if shutil.which("tesseract"):
        return
    here = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for cand in (os.path.join(here, "tesseract", "tesseract.exe"),       # came with the setup of an Admin's PC
                 r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                 r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
                 os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe")):
        if os.path.exists(cand):
            pytesseract.pytesseract.tesseract_cmd = cand
            return


def available() -> bool:
    global _checked
    if _checked:
        return True
    try:
        import pytesseract
        from PIL import Image  # noqa: F401
        _configure_cmd()
        pytesseract.get_tesseract_version()
        _checked = True
    except Exception:
        return False
    return True


def _unrule(img, dpi: int = DPI):
    """The page without its ruled table lines. Tesseract takes a boxed table for a picture and drops
    the figures inside it. Only straight strokes longer than about 9 mm go; no printed character is
    that long."""
    from PIL import Image, ImageDraw
    run = re.compile(rb"\x01{%d,}" % int(dpi * 0.37))
    out = img.copy()
    draw = ImageDraw.Draw(out)
    for turned in (False, True):                                    # across the page, then down it
        page = img.transpose(Image.Transpose.TRANSPOSE) if turned else img
        w, h = page.size
        ink = page.point(lambda p: 1 if p < 150 else 0).tobytes()
        for y in range(h):
            for m in run.finditer(ink, y * w, (y + 1) * w):
                a, b = m.start() - y * w - 2, m.end() - y * w + 1
                draw.rectangle((y - 2, a, y + 2, b) if turned else (a, y - 2, b, y + 2), fill=255)
    return out


def _words(img, psm: int) -> list:
    """[(x, y_centre, height, text, confidence, width)] for one page. A page full of grain can keep
    Tesseract busy for minutes and yields nothing useful: such a reading is given up."""
    import pytesseract
    try:
        d = pytesseract.image_to_data(img, config=f"--psm {psm}", output_type=pytesseract.Output.DICT,
                                      timeout=READ_TIMEOUT)
    except RuntimeError:                            # too long, or Tesseract itself failed on this page:
        return []                                   # one reading less, which can only lead to a review
    out = []
    for i, t in enumerate(d["text"]):
        t = _BORDER.sub(" ", t).strip()
        if t and float(d["conf"][i]) >= 0:
            out.append((d["left"][i], d["top"][i] + d["height"][i] / 2.0, d["height"][i], t,
                        float(d["conf"][i]), d["width"][i]))
    return out


def _slope(words) -> float:
    """Tilt of the page: the slope at which the words fall into the fewest distinct rows."""
    h = statistics.median(w[2] for w in words)
    best = (-1, 0.0)
    for step in range(-15, 16):
        a = step / 500.0
        ys = sorted(w[1] - a * w[0] for w in words)
        tight = sum(1 for p, q in zip(ys, ys[1:]) if q - p < h * 0.12)
        if (tight, -abs(a)) > (best[0], -abs(best[1])):
            best = (tight, a)
    return best[1]


def _rows(words) -> str:
    """Words back into printed rows, left to right."""
    if not words:
        return ""
    a, h = _slope(words), statistics.median(w[2] for w in words)
    rows = []
    for w in sorted(words, key=lambda w: w[1] - a * w[0]):
        y = w[1] - a * w[0]
        if rows and abs(y - rows[-1][0]) < h * 0.55:
            r = rows[-1]
            r[1].append(w)
            r[0] += (y - r[0]) / len(r[1])
        else:
            rows.append([y, [w]])
    return "\n".join(_tidy(" ".join(w[3] for w in sorted(r[1]))) for r in rows)


def _tidy(line: str) -> str:
    """Join what OCR splits inside a printed number: '1, 205.00', '11 .33'. Digits are never changed."""
    line = re.sub(r"(?<=\d) ?, ?(?=\d{3}(?:\D|$))", ",", line)
    line = re.sub(r"(?<=\d)(?: \.|\. )(?=\d{2}(?:\D|$))", ".", line)
    line = re.sub(r"(?<=\d)\s*Pes\b", " Pcs", line)            # the unit, as OCR prints it
    # what dust leaves behind: a stray mark of its own, or one glued to a figure ("$- 9,030.00", "4200.")
    line = re.sub(r"(?<!\S)[.,;°¢§«»‘’“”'`*^=]+(?=\s|$)", " ", line)
    line = re.sub(r"\$\s*[-.,]+\s*(?=\d)", "$ ", line)
    line = re.sub(r"(?<=\d)[.,](?=\s|$)", "", line)
    return re.sub(r"\s{2,}", " ", line).strip()


def _quarter(img) -> int:
    """Degrees by which a page that was scanned sideways or upside down has to be turned."""
    import pytesseract
    try:
        osd = pytesseract.image_to_osd(img, output_type=pytesseract.Output.DICT, timeout=READ_TIMEOUT)
        return int(osd["rotate"]) if float(osd.get("orientation_conf", 0)) >= 2 else 0
    except Exception:
        return 0


def third_reading(scan) -> str:
    """One more look at a scan whose first two readings disagree or miss something."""
    return (scan.readings[2] if len(scan.readings) > 2 else scan.read()).text


def _read(path, load, typed="") -> dict:
    """The first two readings of a scan; ``scan`` makes the others when they are needed."""
    if not available():
        raise OcrUnavailable("Tesseract OCR is not installed")
    from .scan import SPLIT, Scan
    scan = Scan(path, load, typed)
    for _ in range(SPLIT):
        scan.read()
    readings = [r.text for r in scan.readings]
    return {"text": readings[0], "tables": [], "char_count": len(readings[0].strip()), "readings": readings,
            "confidence": scan.readings[0].conf, "scan": scan}


def extract_image(path: str) -> dict:
    """A photo or image file, incl. every page of a multi-page TIFF."""
    if not available():
        raise OcrUnavailable("Tesseract OCR is not installed")
    from PIL import Image, ImageOps, ImageSequence
    with Image.open(path) as im:
        pages = [ImageOps.exif_transpose(f.copy()).convert("L") for f in ImageSequence.Iterator(im)]
    return _read(path, lambda: [_enlarge(p) for p in pages])


def extract_images(files, path: str = "") -> dict:
    """Pictures taken out of another document, one page each."""
    from PIL import Image
    return _read(path, lambda: [_enlarge(Image.open(f).convert("L")) for f in files])


def _enlarge(img):
    """Small photos are enlarged to about 300 dpi for an A4 page, the size Tesseract reads best."""
    w = min(img.size)
    return img.resize((int(img.width * 2200 / w), int(img.height * 2200 / w))) if w < 1500 else img


def render_pages(path: str, pages=None, dpi: int = DPI) -> list:
    """Grey images of a PDF's pages. PDFium is not thread-safe, so rendering stays in one thread."""
    try:
        import pypdfium2 as pdfium
    except Exception as e:
        raise OcrUnavailable(f"no PDF renderer available: {e}")
    from .pdftext import PDFIUM
    with PDFIUM:
        pdf = pdfium.PdfDocument(path)
        try:
            return [pdf[i].render(scale=dpi / 72.0).to_pil().convert("L")
                    for i in (range(len(pdf)) if pages is None else pages)]
        finally:
            pdf.close()


def extract_scanned_pdf(path: str, pages=None, typed: str = "") -> dict:
    return _read(path, lambda: render_pages(path, pages), typed)
