"""Reading every attachment format, scans, and the rule that doubt is never a PASS.

``real_formats`` holds real supplier PIs saved in other formats (by Word and Excel themselves) and as
photos. They are real invoices, but the format conversion was done for these tests."""
import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto import capmanifest, worker
from piauto.extract import filetype, ocr, router
from piauto.livecheck import _detect_type
from piauto.match.engine import compare, load_config
from piauto.models import LineItem, PIDocument, PIType
from piauto.parse import normalize as N, pi_parser as P

HERE = os.path.dirname(os.path.abspath(__file__))
FMT, REAL = os.path.join(HERE, "real_formats"), os.path.join(HERE, "real_pairs")
with open(os.path.join(REAL, "truth.json"), encoding="utf-8") as _f:
    TRUTH = json.load(_f)
with open(os.path.join(FMT, "files.json"), encoding="utf-8") as _f:
    FILES = json.load(_f)
CFG = load_config()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strict import ALL  # noqa: E402 - the checklist with every field switched on


@pytest.mark.parametrize("name", sorted(FILES))
def test_every_format_reads_like_the_original(name):
    if name.startswith("14718520") and not ocr.available():
        pytest.skip("Tesseract not installed")
    k, t = FILES[name], TRUTH[FILES[name]]
    erp = P.parse_pi_file(os.path.join(REAL, t["erp"]), source="erp")
    kind = _detect_type(erp)
    pi = P.parse_pi_file(os.path.join(FMT, name), pi_type=kind)
    assert N.pi_numbers_match(pi.pi_number, k)
    assert (pi.pi_date.isoformat(), pi.total_quantity, pi.total_amount) == (t["date"], t["quantity"], t["amount"])
    assert compare(erp, pi, CFG, pi_type=kind).passed


def test_content_decides_the_type_not_the_name():
    assert filetype.detect(os.path.join(FMT, "CY261213_named.pdf")) == ".doc"
    assert filetype.detect(os.path.join(FMT, "2400125334_named.doc")) == ".pdf"
    assert filetype.detect(os.path.join(FMT, "CY261207.rtf")) == ".rtf"


def test_unknown_file_is_reported_not_guessed(tmp_path):
    f = tmp_path / "x.bin"
    f.write_bytes(b"\x00\x01PI No: AB-12345 Total 100 pcs 50.00" * 9)
    out = router.extract(str(f))
    assert out["text"] == "" and "unsupported" in out["warnings"][0]


# --- scans: two readings, and doubt stays blank ---------------------------------------------------
SCAN = """ACME TRIMS LTD
Proforma Invoice No: AT-10023 Date: 14-Dec-2026
Main label 1,000 Pcs 0.10 100.00
{total}
Total Amount: USD 100.00"""


def _scan(a, b, c="", monkeypatch=None):
    monkeypatch.setattr(ocr, "third_reading", lambda p: c)
    return P.parse_scan({"readings": [a, b]}, "scan.pdf", PIType.ACCESSORIES, [])


def test_readings_that_disagree_leave_the_value_blank(monkeypatch):
    a, b = SCAN.format(total="Total Qty: 1,000"), SCAN.format(total="Total Qty: 7,000")
    d = _scan(a, b, "", monkeypatch)
    assert d.total_quantity is None and any("unclear" in w for w in d.warnings)
    assert _scan(a, b, a, monkeypatch).total_quantity == 1000          # a third reading decides


def test_lines_are_not_summed_over_a_different_printed_total(monkeypatch):
    """CY261209 as a scan: its line says 7,570 but the printed total is 10,370."""
    t = ("CY7024 UTIL BACK 7570 3.00 22710.00\nYBAW27 Total 10370.00 (Freight 0.04/y 302.80\n"
         "Proforma Invoice No: CY261209 Date: 14-Dec-2026\nTotal Amount: USD 23012.80")
    assert _scan(t, t, t, monkeypatch).total_quantity == 10370


def test_partly_read_lines_are_never_a_quantity():
    d = P.parse_text("Proforma Invoice No: AT-10023\nLabel 100 Pcs 1.00 100.00\n???\nTotal Amount: USD 900.00")
    assert d.total_quantity is None


def _pair(qty_pi, uom_pi="PCS", rate_pi=1.0, amount=120.0, qty=120.0):
    kw = dict(pi_number="AT-10023", pi_date=__import__("datetime").date(2026, 12, 14), supplier_name="Acme Trims Ltd",
              total_amount=amount)
    e = PIDocument(source="erp", total_quantity=qty, uoms=["PCS"], **kw,
                   lines=[LineItem(item_name="main label", quantity=qty, unit_rate=1.0, amount=amount, uom="PCS")])
    a = PIDocument(source="attachment", total_quantity=qty_pi, uoms=[uom_pi], **kw,
                   lines=[LineItem(item_name="main label", quantity=qty_pi or qty, unit_rate=rate_pi, amount=amount, uom=uom_pi)])
    return compare(e, a, ALL)


def test_a_blank_quantity_never_passes():
    assert _pair(120.0).passed
    assert [f.field_key for f in _pair(None).mismatches] == ["item_quantity"]


def test_dozens_and_pieces_are_compared_in_one_unit():
    mr = _pair(10.0, "DZ", rate_pi=12.0)
    assert mr.passed and any("10 DZ is 120 PCS" in f.note for f in mr.field_results)
    assert not _pair(11.0, "DZ", rate_pi=12.0).passed                  # 132 pieces is not 120
    assert not _pair(120.0, "DZ", rate_pi=1.0).passed                  # same figure, different unit


def test_scan_letters_only_excuse_i_and_o():
    assert N.pi_number_in_text("PI00984796", "No P100984796", ocr=True)
    assert not N.pi_number_in_text("PI00984796", "No P100984796")
    assert not N.pi_number_in_text("PI00984796", "No P100984798", ocr=True)


# --- reliability -----------------------------------------------------------------------------------
def test_a_new_pi_never_inherits_an_old_attachment(tmp_path):
    d = str(tmp_path)
    capmanifest.upsert(d, pi_id="pi1", pi_number="OLD-1001", preview="OLD-1001.pdf", attachment="OLD-1001.doc")
    capmanifest.upsert(d, pi_id="pi1", pi_number="NEW-2002", preview="NEW-2002.pdf", attachment=None)
    assert capmanifest.read(d) == [{"pi_id": "pi1", "pi_number": "NEW-2002", "preview": "NEW-2002.pdf"}]
    capmanifest.upsert(d, pi_id="pi7", pi_number="NEW-2002", preview="NEW-2002 (2).pdf", attachment="NEW-2002.xls")
    assert [r["pi_id"] for r in capmanifest.read(d)] == ["pi7"]         # one current pair per PI


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    for n, s in (("JOBS_DIR", ""), ("QUEUE_DIR", "queue"), ("DONE_DIR", "done"), ("RUNNING", "running.json"),
                 ("CONTROL", "control.json"), ("WORKER", "worker.json")):
        monkeypatch.setattr(worker, n, os.path.join(str(tmp_path), s) if s else str(tmp_path))


def test_only_one_process_drives_the_erp(jobs, monkeypatch):
    worker.enqueue_job("manual")
    ran = []
    monkeypatch.setattr(worker, "execute_job", lambda job, settings=None: ran.append(job["job_id"]) or "x")
    with worker._OneAtATime() as first:
        assert first and worker.process_one(settings={}) == "" and not ran
        assert len(worker.list_queue()) == 1                            # still queued, not lost
    assert worker.process_one(settings={}) == "x" and len(ran) == 1


def test_a_long_job_keeps_the_worker_alive_in_the_panel(jobs, monkeypatch):
    monkeypatch.setattr(worker, "POLL_INTERVAL", 0.05)
    done = threading.Event()
    beats = []
    real = worker._beat
    monkeypatch.setattr(worker, "_beat", lambda *a, **k: (beats.append(a[0]), real(*a, **k)))
    with worker._Heartbeat("j1"):
        done.wait(0.6)
    assert beats.count("busy") >= 4 and worker.worker_status()["state"] in ("busy", "stale")


def test_the_same_pi_is_not_queued_twice(jobs):
    worker.enqueue_job("manual", selected_pis=["pi1", "pi2"])
    assert worker.active_ids() == {"pi1", "pi2"}


def test_unread_values_are_not_blamed_on_the_supplier():
    mr = _pair(None)
    assert mr.build_short_remark() == ""
