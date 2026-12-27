"""Text + table extraction from Word attachments (.docx) via python-docx. Read-only.

Reads the document in printed order, including page headers and footers (where most suppliers keep
their letterhead) and text boxes. A merged cell is read once, not once per column it spans."""
from __future__ import annotations

import io
import zipfile


def _grid(tbl) -> list:
    out = []
    for row in tbl.rows:
        cells, seen = [], None
        for c in row.cells:
            cells.append("" if c._tc is seen else "\n".join(p.text for p in c.paragraphs).strip())
            seen = c._tc
        if any(cells):
            out.append(cells)
    return out


def extract(path: str) -> dict:
    """{'text','tables','char_count','images'}; ``images`` holds pictures when there is no text."""
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(path)
    lines, tables = [], []

    def block(parent, element):
        for el in element.iterchildren():
            if el.tag.endswith("}p"):
                t = Paragraph(el, parent).text.strip()
                boxed = [t.text for b in el.iter() if b.tag.endswith("}txbxContent")
                         for t in b.iter() if t.tag.endswith("}t") and t.text]
                lines.extend(x for x in (t, " ".join(boxed)) if x)
            elif el.tag.endswith("}tbl"):
                g = _grid(Table(el, parent))
                if g:
                    tables.append(g)
                    lines.extend("  ".join(c.replace("\n", " ") for c in r if c) for r in g)

    seen = set()
    for sec in doc.sections:
        for part in (sec.header, sec.first_page_header):
            if not part.is_linked_to_previous and id(part._element) not in seen:
                seen.add(id(part._element))
                block(part, part._element)
    block(doc, doc.element.body)
    for sec in doc.sections:
        if not sec.footer.is_linked_to_previous:
            block(sec.footer, sec.footer._element)
    text = "\n".join(lines)
    out = {"text": text, "tables": tables, "char_count": len(text.strip()), "images": []}
    if out["char_count"] < 80:                      # a scan pasted into Word
        with zipfile.ZipFile(path) as z:
            out["images"] = [io.BytesIO(z.read(n)) for n in z.namelist()
                             if n.startswith("word/media/") and n.lower().endswith(
                                 (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"))]
    return out
