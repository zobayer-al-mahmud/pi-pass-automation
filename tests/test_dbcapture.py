"""Headless DB-driven capture orchestration — mocked DB + HTTP (no live Oracle, no network).
Verifies: Preview saved as <PI>.pdf; attachment saved as <PI>.<real ext> for each storage kind
(blob/url/path) with extension preserved and no overwrite; manifest pairs them; unresolved PIs are
skipped. Also checks the SELECT-only / redaction guards in oradb."""
import io
import os
import zipfile

import pytest

from piauto.erp import dbcapture
from piauto.erp import oradb


def _xlsx_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", b"<x/>")
        z.writestr("[Content_Types].xml", b"<x/>")
    return buf.getvalue()


def _pdf_bytes():
    return b"%PDF-1.5\n%mock preview\n"


class _FakeHttp:
    def build_url(self, template, pid):
        return template.replace("{pi_id}", str(pid))

    def fetch_pdf(self, url, dest, **kw):
        with open(dest, "wb") as f:
            f.write(_pdf_bytes())
        return {"ok": True, "path": dest, "bytes": 1}

    def fetch_attachment(self, url, dest, **kw):
        with open(dest, "wb") as f:
            f.write(_xlsx_bytes())
        return {"ok": True, "path": dest}


SETTINGS = {"erp": {"report_url_template": "http://erp/rwservlet?...&P_PI_NO={pi_id}"}}


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(dbcapture, "httpcapture", _FakeHttp())
    monkeypatch.setattr(dbcapture.resolver, "resolve",
                        lambda nums, settings=None: {"resolved": {str(n): "141963" for n in nums},
                                                     "unresolved": [], "sources": {}})


def test_blob_attachment_named_and_paired(patched, monkeypatch, tmp_path):
    monkeypatch.setenv("PIAUTO_ATT_KIND", "blob")
    monkeypatch.setattr(dbcapture.oradb, "fetch_attachment_blob",
                        lambda pid: (_xlsx_bytes(), "orig.xlsx"))
    d = str(tmp_path)
    pairs = dbcapture.capture_pis_via_db(["2400116586"], d, settings=SETTINGS)
    assert len(pairs) == 1
    assert os.path.basename(pairs[0]["erp_pdf"]) == "2400116586.pdf"
    assert os.path.basename(pairs[0]["att_pdf"]) == "2400116586.xlsx"     # real ext preserved
    assert open(pairs[0]["erp_pdf"], "rb").read()[:4] == b"%PDF"
    from piauto import capmanifest
    m = capmanifest.read(d)
    assert m[0]["preview"] == "2400116586.pdf" and m[0]["attachment"] == "2400116586.xlsx"


def test_url_attachment(patched, monkeypatch, tmp_path):
    monkeypatch.setenv("PIAUTO_ATT_KIND", "url")
    monkeypatch.setattr(dbcapture.oradb, "fetch_attachment_meta",
                        lambda pid: [{"p_pi_no": pid, "doc": "http://erp/doc?id=1"}])
    d = str(tmp_path)
    pairs = dbcapture.capture_pis_via_db(["PI-029552/2026"], d, settings=SETTINGS)
    assert len(pairs) == 1
    # slash in PI number is sanitised in the filename, extension still preserved
    assert pairs[0]["att_pdf"].endswith(".xlsx")


def test_path_attachment(patched, monkeypatch, tmp_path):
    src = tmp_path / "supplier.xlsx"; src.write_bytes(_xlsx_bytes())
    monkeypatch.setenv("PIAUTO_ATT_KIND", "path")
    monkeypatch.setattr(dbcapture.oradb, "fetch_attachment_meta",
                        lambda pid: [{"p_pi_no": pid, "doc": str(src)}])
    d = str(tmp_path)
    pairs = dbcapture.capture_pis_via_db(["2400115670"], d, settings=SETTINGS)
    assert os.path.basename(pairs[0]["att_pdf"]) == "2400115670.xlsx"


def test_unresolved_pi_skipped(monkeypatch, tmp_path):
    monkeypatch.setattr(dbcapture, "httpcapture", _FakeHttp())
    monkeypatch.setattr(dbcapture.resolver, "resolve",
                        lambda nums, settings=None: {"resolved": {}, "unresolved": ["X"], "sources": {}})
    pairs = dbcapture.capture_pis_via_db(["X"], str(tmp_path), settings=SETTINGS)
    assert pairs == []


def test_oradb_select_only_and_redaction(monkeypatch):
    monkeypatch.setenv("PIAUTO_ORA_PASSWORD", "p@ss123")
    for bad in ["DELETE FROM t", "update t set x=1", "SELECT 1; DROP TABLE t"]:
        with pytest.raises(ValueError):
            oradb.run_select(bad)
    assert "p@ss123" not in oradb._redact("dsn //u:p@ss123@h err p@ss123")
