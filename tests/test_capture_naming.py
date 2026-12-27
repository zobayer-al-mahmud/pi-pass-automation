"""Tests for the 'name captures by PI Number, keep the exact extension, never overwrite' rule:
strict content-based extension detection, byte-preserving rename with before/after validation, and
unique (non-clobbering) paths. No live ERP / pyautogui is exercised — these are the pure helpers."""
import io
import os
import zipfile

from piauto.erp import capture as c


def _zip(path, *entries):
    with zipfile.ZipFile(path, "w") as z:
        for name in entries:
            z.writestr(name, b"x")


def _ole(path, marker: bytes):
    # Minimal OLE2 compound header + a UTF-16LE stream-name marker somewhere in the body.
    with open(path, "wb") as f:
        f.write(b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1" + b"\x00" * 24 + marker + b"\x00" * 64)


def test_detect_ext_strict_recognizes_each_type(tmp_path):
    pdf = tmp_path / "a"; pdf.write_bytes(b"%PDF-1.5\n%...")
    png = tmp_path / "b"; png.write_bytes(b"\x89PNG\r\n\x1a\n0000")
    jpg = tmp_path / "c"; jpg.write_bytes(b"\xFF\xD8\xFF\xE0JFIF")
    xlsx = tmp_path / "d"; _zip(str(xlsx), "xl/workbook.xml", "[Content_Types].xml")
    docx = tmp_path / "e"; _zip(str(docx), "word/document.xml", "[Content_Types].xml")
    pptx = tmp_path / "f"; _zip(str(pptx), "ppt/presentation.xml")
    doc = tmp_path / "g"; _ole(str(doc), "W\x00o\x00r\x00d\x00D\x00o\x00c\x00u\x00m\x00e\x00n\x00t".encode("latin1"))
    xls = tmp_path / "h"; _ole(str(xls), "W\x00o\x00r\x00k\x00b\x00o\x00o\x00k".encode("latin1"))
    assert c._detect_ext_strict(str(pdf)) == ".pdf"
    assert c._detect_ext_strict(str(png)) == ".png"
    assert c._detect_ext_strict(str(jpg)) == ".jpg"
    assert c._detect_ext_strict(str(xlsx)) == ".xlsx"
    assert c._detect_ext_strict(str(docx)) == ".docx"
    assert c._detect_ext_strict(str(pptx)) == ".pptx"
    assert c._detect_ext_strict(str(doc)) == ".doc"
    assert c._detect_ext_strict(str(xls)) == ".xls"


def test_detect_ext_strict_returns_none_when_unknown(tmp_path):
    # Strict rule: an unrecognized type must NOT be guessed (returns None -> caller logs an error).
    unk = tmp_path / "x"; unk.write_bytes(b"not a known magic header at all")
    plainzip = tmp_path / "z"; _zip(str(plainzip), "random/file.txt")   # zip, but not an Office doc
    assert c._detect_ext_strict(str(unk)) is None
    assert c._detect_ext_strict(str(plainzip)) is None


def test_unique_path_never_overwrites(tmp_path):
    d = str(tmp_path)
    p1 = c._unique_path(d, "MT2304352", ".pdf")
    assert os.path.basename(p1) == "MT2304352.pdf"
    open(p1, "wb").close()
    p2 = c._unique_path(d, "MT2304352", ".pdf")
    assert os.path.basename(p2) == "MT2304352 (2).pdf"
    open(p2, "wb").close()
    p3 = c._unique_path(d, "MT2304352", ".pdf")
    assert os.path.basename(p3) == "MT2304352 (3).pdf"


def test_preserve_rename_keeps_bytes_and_exact_extension(tmp_path):
    d = str(tmp_path)
    tmp = os.path.join(d, "__att_pi5.download")
    _zip(tmp, "xl/workbook.xml")
    raw = open(tmp, "rb").read()
    msgs = []
    final = c._preserve_rename(tmp, d, "MT2304345", lambda **k: msgs.append(k), "MT2304345")
    assert final is not None and os.path.basename(final) == "MT2304345.xlsx"   # PI Number + real ext
    assert open(final, "rb").read() == raw                                     # content untouched
    assert not os.path.exists(tmp)                                             # moved, not copied
    assert any(k.get("ok") and "preserved" in k.get("message", "") for k in msgs)


def test_preserve_rename_refuses_unknown_type(tmp_path):
    d = str(tmp_path)
    tmp = os.path.join(d, "__att_pi9.download")
    with open(tmp, "wb") as f:
        f.write(b"mystery bytes, no known signature")
    msgs = []
    final = c._preserve_rename(tmp, d, "MT9999", lambda **k: msgs.append(k), "MT9999")
    assert final is None                      # not renamed
    assert os.path.exists(tmp)                # left untouched for manual review
    assert any((not k.get("ok")) and "could not detect" in k.get("message", "") for k in msgs)


def test_preserve_rename_no_overwrite_on_clash(tmp_path):
    d = str(tmp_path)
    open(os.path.join(d, "MT1.pdf"), "wb").close()       # a prior capture already exists
    tmp = os.path.join(d, "__att_pi1.download")
    with open(tmp, "wb") as f:
        f.write(b"%PDF-1.4 attachment that is itself a pdf")
    final = c._preserve_rename(tmp, d, "MT1", lambda **k: None, "MT1")
    assert os.path.basename(final) == "MT1 (2).pdf"      # did not overwrite MT1.pdf
