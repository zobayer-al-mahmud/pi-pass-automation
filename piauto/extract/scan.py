"""One scanned attachment, read several times in different ways.

A reading can be wrong and still look perfect, so no single one is trusted. The page is straightened
once; every further reading prepares it differently (sharpened at 400 dpi, specks removed, uneven
background evened out, reduced) and uses another page model, so that a mistake in one is not simply
repeated in the next. Every word keeps its confidence and its place: a figure in doubt can be cut out,
enlarged and read again on its own (``Scan.look_again``).

This module only reads. What the readings prove is decided in ``match/scancheck.py``. The original
file is never changed; all work happens on copies in memory.
"""
from __future__ import annotations

import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import ocr

MAX_SECONDS = 180               # no further readings are started after this
SPLIT = 2                       # readings that are always made; the others only when there is a doubt
NOISY = 2.2                     # mean difference to the smoothed page; clean scans measure below 1.8


# --- preparing a page ------------------------------------------------------------------------------
def tilt(img) -> float:
    """Degrees to turn the page so that its lines of print are level (within 5 degrees)."""
    from PIL import Image, ImageOps
    s = img.resize((800, max(120, int(800 * img.height / img.width))), Image.BOX)
    s = ImageOps.invert(ImageOps.autocontrast(s, cutoff=2))

    def level(a):               # level lines give the strongest change from one row to the next
        r = s.rotate(a, resample=Image.BILINEAR, fillcolor=0).crop((60, 40, 740, s.height - 40))
        r = r.resize((1, r.height), Image.BOX).tobytes()
        return sum((x - y) ** 2 for x, y in zip(r, r[1:]))
    a = max((i * 0.5 for i in range(-10, 11)), key=level)
    a = max((a + i * 0.1 for i in range(-5, 6)), key=level)
    return a if abs(a) >= 0.25 and level(a) > level(0.0) * 1.05 else 0.0


def noise(img) -> float:
    from PIL import ImageChops, ImageFilter, ImageStat
    c = img.crop((img.width // 4, img.height // 4, img.width * 3 // 4, img.height * 3 // 4))
    return ImageStat.Stat(ImageChops.difference(c, c.filter(ImageFilter.MedianFilter(3)))).mean[0]


def _even(img, blur=1.5):
    """Smoothed, with the background (shadow, grey paper, faint print) evened out to white."""
    from PIL import Image, ImageChops, ImageFilter, ImageOps
    img = img.filter(ImageFilter.GaussianBlur(blur))
    paper = img.filter(ImageFilter.MaxFilter(5)).resize((img.width // 8, img.height // 8), Image.BOX)
    paper = paper.filter(ImageFilter.GaussianBlur(5)).resize(img.size, Image.BICUBIC)
    return ImageOps.invert(ImageOps.autocontrast(ImageChops.subtract(paper, img), cutoff=(20, 0.2)))


def _cleaned(img, light=180):
    """Without grain and specks. A speck stands alone; a decimal point has its digits beside it."""
    from PIL import ImageChops, ImageFilter, ImageOps
    img = _even(img, 1.2).point(lambda v: 0 if v < 70 else 255 if v > light else (v - 70) * 255 // (light - 70))
    near = img.point(lambda v: 255 if v < 150 else 0).filter(ImageFilter.BoxBlur(12))
    return ImageChops.lighter(img, near.point(lambda v: 0 if v > 12 else 255))


def _plain(img):
    """The page as scanned, with full contrast and without dust: only small dark dots that stand alone
    are whitened, every other pixel stays as it is."""
    from PIL import ImageChops, ImageFilter, ImageOps
    img = ImageOps.autocontrast(img, cutoff=1)
    dark = img.point(lambda v: 255 if v < 150 else 0)
    alone = dark.filter(ImageFilter.BoxBlur(12)).point(lambda v: 255 if v <= 12 else 0)
    dust = ImageChops.multiply(dark.filter(ImageFilter.MaxFilter(5)), alone)
    return ImageChops.lighter(img, dust)


def _scaled(img, k):
    from PIL import Image
    return img.resize((int(img.width * k), int(img.height * k)), Image.LANCZOS)


def _sharp(img):
    from PIL import ImageFilter, ImageOps
    return ImageOps.autocontrast(_scaled(_plain(img), 4 / 3), cutoff=2).filter(ImageFilter.UnsharpMask(3, 180, 2))


def _soft(img):
    return _cleaned(img, 235)


def _small(img):
    return _even(_scaled(img, 2 / 3), 0.8)


def _refocused(img):
    """A blurred or coarse page: enlarged, with the edges of the letters drawn sharp again."""
    from PIL import ImageFilter, ImageOps
    return ImageOps.autocontrast(_scaled(img, 2).filter(ImageFilter.UnsharpMask(9, 300, 0)).filter(ImageFilter.GaussianBlur(1)), cutoff=1)


def _refocused_small(img):
    from PIL import ImageFilter, ImageOps
    return ImageOps.autocontrast(_scaled(img, 1.5).filter(ImageFilter.UnsharpMask(6, 260, 0)), cutoff=1)


def _degrained(img):
    from PIL import ImageFilter, ImageOps
    return ImageOps.autocontrast(img.filter(ImageFilter.MedianFilter(5)), cutoff=1)


def _degrained_small(img):
    from PIL import ImageFilter
    return _scaled(_even(img.filter(ImageFilter.MedianFilter(3)).filter(ImageFilter.MedianFilter(3)), 1.0), 0.8)


# name, preparation, page model. The first two are made for every scan, the rest on doubt.
CLEAN_PAGES = (("standard", _plain, 6), ("automatic layout", _plain, 3), ("sharpened, 400 dpi", _sharp, 4),
               ("specks removed", _cleaned, 6), ("background evened", _even, 6), ("reduced", _small, 4),
               ("refocused, 600 dpi", _refocused, 6), ("refocused, 450 dpi", _refocused_small, 4))
NOISY_PAGES = (("specks removed", _cleaned, 6), ("specks removed, automatic layout", _cleaned, 3),
               ("background evened", _even, 6), ("grain removed", _soft, 4),
               ("specks removed, 400 dpi", lambda i: _sharp(_cleaned(i)), 4), ("reduced", _small, 4),
               ("grain filtered", _degrained, 6), ("grain filtered, reduced", _degrained_small, 6))


@dataclass
class Word:
    text: str
    conf: float
    page: int
    x: float                    # left, middle height, width and height, as a part of the page
    y: float
    w: float
    h: float


@dataclass
class Reading:
    name: str
    text: str
    conf: float
    words: list = field(default_factory=list)


class Scan:
    """``load(dpi)`` returns the page images; ``typed`` is the text of the pages that need no OCR."""

    def __init__(self, path: str, load, typed: str = ""):
        self.path, self.typed, self.readings, self.crops = path, typed, [], []
        self.started = time.monotonic()
        self.pages = [self._straight(p) for p in load()]
        self.noise = max((noise(p) for p in self.pages), default=0.0)
        self.kinds = NOISY_PAGES if self.noise > NOISY else CLEAN_PAGES
        self._skip = set()

    def _straight(self, img):
        from PIL import Image
        a = tilt(img)
        return img.rotate(a, resample=Image.BICUBIC, fillcolor=255, expand=True) if a else img

    @property
    def more(self) -> bool:
        return len(self.readings) < len(self.kinds) and time.monotonic() - self.started < MAX_SECONDS

    def read(self, count: int = 1):
        """Make the next reading of all pages, or the next ``count`` at the same time (a list)."""
        todo = self.kinds[len(self.readings):len(self.readings) + count]
        if count == 1 or not self.readings:             # the first one finds out how the pages lie
            out = [self._make(*k) for k in todo]
        else:
            with ThreadPoolExecutor(len(todo) or 1) as ex:
                out = list(ex.map(lambda k: self._make(*k), todo))
        self.readings += out
        return out[0] if count == 1 else out

    def _make(self, name, prepare, psm) -> Reading:
        first = not self.readings

        def one(i):
            if i in self._skip:
                return self.readings[0].words and [w for w in self.readings[0].words if w.page == i], None
            img = ocr._unrule(prepare(self.pages[i]), ocr.DPI)
            raw = ocr._words(img, psm)
            if first and (len(raw) < 15 or statistics.mean(w[4] for w in raw) < 55):
                q = ocr._quarter(prepare(self.pages[i]))             # scanned sideways or upside down
                if q:
                    page = self._straight(self.pages[i].rotate(-q, expand=True, fillcolor=255))
                    turned = ocr._unrule(prepare(page), ocr.DPI)
                    again = ocr._words(turned, psm)
                    if again and statistics.mean(w[4] for w in again) > (
                            statistics.mean(w[4] for w in raw) if raw else 0) + 10:
                        self.pages[i], img, raw = page, turned, again
            W, H = img.size
            return [Word(w[3], w[4], i, w[0] / W, w[1] / H, w[5] / W, w[2] / H) for w in raw], ocr._rows(raw)
        with ThreadPoolExecutor(min(ocr._WORKERS, max(1, len(self.pages)))) as ex:
            pages = list(ex.map(one, range(len(self.pages))))
        words = [w for p in pages for w in p[0]]
        texts = [t if t is not None else self._page_texts[i] for i, (_, t) in enumerate(pages)]
        if first:
            self._page_texts = texts
            # a well read page without a single money figure (terms and conditions) is not read again
            for i, (ws, t) in enumerate(pages):
                if ws and not re.search(r"\d[.,]\d{2}\b", t) and statistics.mean(w.conf for w in ws) >= 80:
                    self._skip.add(i)
        return Reading(name, "\n".join([self.typed] * bool(self.typed) + texts),
                       round(statistics.mean(w.conf for w in words), 1) if words else 0.0, words)

    def look_again(self, word: Word) -> list:
        """The place of one word, cut out, enlarged and read on its own in three ways: [(text, conf)]."""
        page = self.pages[word.page]
        W, H = page.size
        h = max(word.h * H, 18)
        x0, x1 = word.x * W - 1.2 * h, (word.x + word.w) * W + 1.2 * h
        y0, y1 = word.y * H - 0.85 * h, word.y * H + 0.85 * h
        cut = page.crop((max(0, int(x0)), max(0, int(y0)), min(W, int(x1)), min(H, int(y1))))
        out = []
        for prepare in (_plain, _even, _soft if self.kinds is NOISY_PAGES else _sharp):
            img = ocr._unrule(prepare(_scaled(cut, max(1.0, 64 / h))), ocr.DPI)
            got = ocr._words(_framed(img), 7)
            out.append((" ".join(w[3] for w in got), round(statistics.mean(w[4] for w in got), 1) if got else 0.0))
        self.crops.append({"word": word, "image": cut, "read": out})
        return out


def _framed(img):
    """White margin: Tesseract misses print that touches the edge."""
    from PIL import ImageOps
    return ImageOps.expand(img, 24, fill=255)
