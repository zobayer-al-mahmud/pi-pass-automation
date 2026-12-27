"""Text + tables from an HTML attachment (often a web page saved under a .doc or .xls name)."""
from __future__ import annotations

import re
from html.parser import HTMLParser

_BLOCK = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "table"}


class _Reader(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines, self.buf, self.tables, self.stack, self.skip = [], [], [], [], 0

    def _flush(self):
        t = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        self.buf = []
        return t

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag == "table":
            self._line()
            self.stack.append([])
        elif tag == "tr" and self.stack:
            self._cell_text()
            self.stack[-1].append([])
        elif tag in ("td", "th") and self.stack:
            self._cell_text()
            if not self.stack[-1]:
                self.stack[-1].append([])
            self.stack[-1][-1].append(None)
        elif tag in _BLOCK:
            self.buf.append(" ") if self.stack else self._line()

    def _line(self):
        t = self._flush()
        if t:
            self.lines.append(t)

    def _cell_text(self):
        t = self._flush()
        if self.stack and self.stack[-1] and self.stack[-1][-1] and self.stack[-1][-1][-1] is None:
            self.stack[-1][-1][-1] = t

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in ("td", "th"):
            self._cell_text()
        elif tag == "table" and self.stack:
            self._cell_text()
            grid = [[c or "" for c in r] for r in self.stack.pop() if any(r)]
            if grid:
                self.tables.append(grid)
                self.lines += ["  ".join(c for c in r if c) for r in grid]
        elif tag in _BLOCK and not self.stack:
            self._line()

    def handle_data(self, data):
        if not self.skip:
            self.buf.append(data)


def extract(path: str) -> dict:
    with open(path, "rb") as f:
        raw = f.read()
    m = re.search(rb"charset=[\"']?([\w-]+)", raw[:2048], re.I)
    for enc in ((m.group(1).decode() if m else "utf-8"), "utf-8", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except (UnicodeDecodeError, LookupError):
            text = raw.decode("cp1252", "replace")
    r = _Reader()
    r.feed(text)
    r._line()
    out = "\n".join(r.lines)
    return {"text": out, "tables": r.tables, "char_count": len(out.strip())}
