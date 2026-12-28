"""Tests for the Excel-import workflow (spec feature 1) and the ENTRY_NO -> Reports-servlet bridge.

Covers:
  * grid.write_cache / records_from_cache roundtrip and the 'snapshot' strategy,
  * the /api/pis/import endpoint (parse + validate + cache the uploaded register export),
  * worker._background_http_capture keying the Preview fetch on ENTRY_NO when no report_id is set
    (the imported Excel carries ENTRY_NO, not P_PI_NO).
No live ERP, no real HTTP — openpyxl + injected stubs only."""
import io

import openpyxl
import pytest

from piauto.erp import grid
from piauto.erp.grid import PIRecord

# Minimal register-export shape (title rows, a PI_ID header row, data rows) — same columns the live
# 'Excel >>' export produces; only the fields the parser reads are populated.
HEADER = ["PI_ID", "COMPANY_ALIAS", "BUYER_NAME", "PI_DATE", "ITEM_TYPE", "PI_VALUE", "CURRENCY",
          "Gmt Qty", "SUPPLIER_NAME", "MERCHANDISER", "Entry Date", "App Date", "PI Status",
          "BBLC_ID", "Total record", "TXT_SUM_PI_VAL", "Group", "PRIORITY_LEVEL", "Creator",
          "ENTRY_NO", "BBLC", "Consign", "Suggested", "Amnd", "SUPPDOC_ID", "CRI", "Suggested",
          "Order", "No of\nAttach.", "No of\nAttach.", "HS", "Pay", "BBLC Suggested"]


def _row(pi_id, supplier, creator, entry_no, attach):
    r = [None] * len(HEADER)
    r[0] = pi_id; r[3] = "06-DEC-26"; r[4] = "F"; r[5] = 100.0; r[8] = supplier
    r[18] = creator; r[19] = entry_no; r[28] = attach; r[29] = 0
    return r


def _export_bytes(rows):
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["Date Range:", "2026-11-07", "to", "2026-12-07"]); ws.append([None])
    ws.append(HEADER)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    return buf


def _write_export(tmp_path, rows):
    p = tmp_path / "export.xlsx"
    p.write_bytes(_export_bytes(rows).read())
    return str(p)


# --- cache roundtrip + snapshot strategy -------------------------------------
def test_cache_roundtrip_and_snapshot_strategy(tmp_path, monkeypatch):
    monkeypatch.setattr(grid, "PI_LIST_CACHE", str(tmp_path / "pi_list.json"))
    path = _write_export(tmp_path, [
        _row("MT-1", "MIDLAND", "SHATABDI", 26120792803, 1),
        _row("MT-2", "MIDLAND", "SHATABDI", 26120792802, 0),
    ])
    recs = grid.records_from_export_file(path)
    grid.write_cache(recs)
    back = grid.records_from_cache()
    assert [r.pi_number for r in back] == ["MT-1", "MT-2"]
    assert back[0].entry_no == "26120792803"          # servlet-id key survives the roundtrip
    assert back[0].doc_available is True and back[1].doc_available is False
    assert len(grid.list_submitted_pis(strategy="snapshot")) == 2


# --- /api/pis/import endpoint ------------------------------------------------
@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(grid, "PI_LIST_CACHE", str(tmp_path / "pi_list.json"))
    from piauto.web import server
    monkeypatch.setattr(server, "CAP_DIR", str(tmp_path / "erp_capture"))      # never the live file
    from piauto.web.server import app
    app.config.update(TESTING=True)
    c = app.test_client()
    with c.session_transaction() as sess:
        sess["user"] = "admin"          # satisfy @login_required
    return c


def test_import_endpoint_parses_and_caches(client):
    data = {"file": (_export_bytes([_row("PI-A", "ACME", "me", 26120792800, 2),
                                    _row("PI-B", "ACME", "me", 26120792799, 0)]), "reg.xlsx")}
    r = client.post("/api/pis/import", data=data, content_type="multipart/form-data")
    assert r.status_code == 200
    body = r.get_json()
    assert body["count"] == 2 and body["source"] == "excel-import"
    assert body["records"][0]["entry_no"] == "26120792800"
    # the imported list is now the snapshot the panel + worker read
    assert [x["pi_number"] for x in client.get("/api/pis/list").get_json()["records"]] == ["PI-A", "PI-B"]


def test_import_rejects_non_register_workbook(client):
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["not", "a", "register"]); buf = io.BytesIO(); wb.save(buf); buf.seek(0)
    r = client.post("/api/pis/import", data={"file": (buf, "bad.xlsx")},
                    content_type="multipart/form-data")
    assert r.status_code == 400 and "PI_ID" in r.get_json()["error"]


def test_import_rejects_wrong_extension(client):
    r = client.post("/api/pis/import", data={"file": (io.BytesIO(b"x"), "notes.txt")},
                    content_type="multipart/form-data")
    assert r.status_code == 400


# --- ENTRY_NO -> servlet-id bridge in the background capture -----------------
class _Log:
    def __init__(self): self.msgs = []
    def _add(self, lvl, stage, msg, **k): self.msgs.append((lvl, msg))
    def info(self, s, m, **k): self._add("info", s, m)
    def success(self, s, m, **k): self._add("success", s, m)
    def warning(self, s, m, **k): self._add("warning", s, m)
    def error(self, s, m, **k): self._add("error", s, m)


def test_background_capture_keys_on_entry_no(monkeypatch, tmp_path):
    from piauto import worker
    from piauto.erp import httpcapture

    # records as if imported from Excel: ENTRY_NO set, report_id (P_PI_NO) empty
    recs = [PIRecord(id="pi1", pi_number="PI-A", entry_no="26120792800"),
            PIRecord(id="pi2", pi_number="PI-B", entry_no="26120792799")]

    class _Grid:
        @staticmethod
        def list_submitted_pis(settings, strategy=None, cap_dir=None):
            return recs

    seen = {}
    def _fake_capture_previews(items, template, save_dir, *, status_cb=None, **kw):
        seen["items"] = list(items); seen["template"] = template
        return [{"ok": True, "index": i, "report_id": rid} for i, rid in seen["items"]]
    monkeypatch.setattr(httpcapture, "capture_previews", _fake_capture_previews)

    settings = {"erp": {"background": True,
                        "report_url_template": "http://h/reports/rwservlet?P_PI_NO={pi_id}",
                        "grid_strategy": "snapshot"}}
    job = {"selected_pis": ["pi1", "pi2"], "submitted_by": ""}
    worker._background_http_capture(job, _Log(), settings, str(tmp_path), _Grid)

    # the Preview fetch was keyed on ENTRY_NO (no report_id present), one item per selected PI
    assert seen["items"] == [(1, "26120792800"), (2, "26120792799")]


def test_background_capture_respects_selection(monkeypatch, tmp_path):
    from piauto import worker
    from piauto.erp import httpcapture
    recs = [PIRecord(id="pi1", pi_number="A", entry_no="111"),
            PIRecord(id="pi2", pi_number="B", entry_no="222"),
            PIRecord(id="pi3", pi_number="C", entry_no="333")]

    class _Grid:
        @staticmethod
        def list_submitted_pis(settings, strategy=None, cap_dir=None): return recs

    seen = {}
    def _cap(items, t, d, **k):
        seen["items"] = list(items)
        return []
    monkeypatch.setattr(httpcapture, "capture_previews", _cap)
    settings = {"erp": {"background": True, "report_url_template": "x{pi_id}",
                        "grid_strategy": "snapshot"}}
    worker._background_http_capture({"selected_pis": ["pi2"]}, _Log(), settings, str(tmp_path), _Grid)
    assert seen["items"] == [(2, "222")]      # only the selected PI, never the unselected ones
