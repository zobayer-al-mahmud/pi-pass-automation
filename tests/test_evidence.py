"""Before a typed PDF is held against the supplier its page is also read as a picture, and the source of every
difference is kept. Real documents, real text recognition; only the misreading is put in by hand."""
import hashlib
import json
import os
import sys
from dataclasses import replace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

from piauto import evidence, execlog, livecheck
from piauto.extract import ocr
from piauto.match.engine import load_config
from piauto.web import server

R = os.path.join(HERE, "real_pairs")
CFG = load_config()
needs_ocr = pytest.mark.skipif(not ocr.available(), reason="text recognition not installed")


def _check(tmp_path, preview, attachment, monkeypatch=None, change=None):
    log = execlog.ExecutionLog("exec-1", root=str(tmp_path))
    if change:
        real = livecheck.parse_pi_file
        monkeypatch.setattr(livecheck, "parse_pi_file", lambda p, source="attachment", **k: (
            real(p, source=source, **k) if source == "erp" else change(real(p, source=source, **k))))
    r, _ = livecheck.check_pair(os.path.join(R, preview), os.path.join(R, attachment), CFG, log)
    log.finish("done")
    return r, log.meta["pis"][0], os.path.join(str(tmp_path), "exec-1")


@needs_ocr
def test_a_genuine_difference_is_seen_on_the_page_too_and_its_source_is_kept(tmp_path, monkeypatch):
    r, p, run = _check(tmp_path, "211226-6520.pdf", "211226-6520 (2).pdf")
    assert r["result"] == "SEND_BACK" and p["mismatch_fields"] == ["item_name"] and p["short_remark"].startswith("Please correct the Item")
    folder = os.path.join(run, *p["evidence_dir"].split("/"))
    with open(os.path.join(folder, "evidence.json"), encoding="utf-8") as f:
        rec = json.load(f)
    f = rec["fields"][0]
    assert (f["key"], f["state"]) == ("item_name", "mismatch")
    assert "PRICE TAG" in f["sides"]["preview"]["text"] and "HANGTAG" in f["sides"]["attachment"]["text"]
    assert f["sides"]["preview"]["page"] == 1 and all(os.path.getsize(os.path.join(folder, s["picture"])) for s in f["sides"].values())
    for side, name in (("preview", "211226-6520.pdf"), ("attachment", "211226-6520 (2).pdf")):
        with open(os.path.join(R, name), "rb") as a, open(os.path.join(folder, rec["documents"][side]["file"]), "rb") as b:
            a, b = a.read(), b.read()
        assert a == b and hashlib.sha256(a).hexdigest() == rec["documents"][side]["sha256"]
    # and the panel shows it, to signed-in users only, and nothing outside that folder
    monkeypatch.setattr(execlog, "EXEC_ROOT", str(tmp_path))
    real = execlog.read_meta
    monkeypatch.setattr(execlog, "read_meta", lambda e, root=str(tmp_path): real(e, root))
    c = server.app.test_client()
    url = "/api/executions/exec-1/pi/0/evidence"
    assert c.get(url).status_code in (302, 401)
    with c.session_transaction() as s:
        s["user"] = "admin"
    page = c.get(url)
    assert page.status_code == 200 and b"PRICE TAG" in page.data and b"SHA-256" in page.data
    assert c.get(url + "/" + f["sides"]["preview"]["picture"]).mimetype == "image/png"
    assert c.get(url + "/..%2F..%2Fmeta.json").status_code == 404 and c.get("/api/executions/exec-1/pi/7/evidence").status_code == 404


@needs_ocr
def test_the_picture_of_the_page_overrules_a_misread_text(tmp_path, monkeypatch):
    """The hidden space of 26JC6382 in the total amount: the text says 20.00 on every total row, the page 320.00."""
    def misread(d):
        lines = [replace(l, amount=20.0) for l in d.lines]
        return replace(d, total_amount=20.0, lines=lines, second_text="",
                       raw_text=d.raw_text.replace("320.00", "20.00").replace("Three Hundred Twenty", "Twenty"))
    r, p, _ = _check(tmp_path, "26JC6382.pdf", "26JC6382 (2).pdf", monkeypatch, misread)
    assert r["result"] == "REVIEW" and p["status"] == "review" and p["short_remark"] == "" and p["mismatch_fields"] == []
    assert "the page itself shows the ERP's value" in p["unclear"][0] and p["evidence_dir"]


def test_a_pass_keeps_no_evidence_and_reads_no_picture(tmp_path, monkeypatch):
    from piauto.extract import router
    monkeypatch.setattr(router, "read_as_scan", lambda p: pytest.fail("a clean typed PI needs no picture"))
    r, p, run = _check(tmp_path, "26JC6382.pdf", "26JC6382 (2).pdf")
    assert r["result"] == "PASS" and "evidence_dir" not in p and not os.path.exists(os.path.join(run, "evidence"))


def test_evidence_that_cannot_be_saved_never_changes_the_result(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "collect", lambda *a: 1 / 0)
    r, p, _ = _check(tmp_path, "MT2304426.pdf", "MT2304426.docx", monkeypatch, lambda d: replace(d, pi_date=None))
    assert r["result"] == "REVIEW" and "evidence_dir" not in p
    assert any("evidence could not be saved" in e["message"] for e in execlog.read_events("exec-1", root=str(tmp_path)))
