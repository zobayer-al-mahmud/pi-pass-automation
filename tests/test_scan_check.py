"""Scanned attachments: doubt is never held against the supplier, and never becomes a PASS.

The rules are tested with written-out readings; the last part uses real scans, and poor scans that were
made from real supplier PIs for these tests (blurred, tilted, dirty, faint), whose values are known."""
import datetime
import hashlib
import json
import os
import sys
from dataclasses import replace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

from piauto import actions, dashboard, execlog, livecheck
from piauto.extract import ocr
from piauto.extract.scan import Reading, Word
from piauto.livecheck import _detect_type
from piauto.match.engine import load_config
from piauto.match.scancheck import compare_scan
from piauto.models import LineItem, PIDocument, PIType
from piauto.parse import normalize as N
from piauto.parse.pi_parser import parse_pi_file

CFG = load_config()
REAL, POOR = os.path.join(HERE, "real_pairs"), os.path.join(HERE, "poor_scans")
with open(os.path.join(REAL, "truth.json"), encoding="utf-8") as _f:
    TRUTH = json.load(_f)


# --- the rules, on written-out readings --------------------------------------------------------------
class FakeScan:
    """Stands in for extract.scan.Scan: the readings are given, nothing is recognised."""
    path, noise = "scan.pdf", 0.0

    def __init__(self, texts, conf=95.0, enlarged=None):
        self.kinds = [self._reading(i, t, conf) for i, t in enumerate(texts)]
        self.readings, self.crops, self.enlarged = self.kinds[:2], [], enlarged

    @staticmethod
    def _reading(i, text, conf):
        words = [Word(w, conf, 0, 0.1 * x, 0.02 * y, 0.05, 0.01) for y, row in enumerate(text.splitlines())
                 for x, w in enumerate(row.split())]
        return Reading(f"reading {i}", text, conf, words)

    @property
    def more(self):
        return len(self.readings) < len(self.kinds)

    def read(self, count=1):
        new = self.kinds[len(self.readings):len(self.readings) + count]
        self.readings = self.readings + new
        return new

    def look_again(self, word):
        return [(self.enlarged or word.text, 95.0)] * 3


def page(number="AT-10023", date="14-Dec-2026", qty="1,000", rate="0.10", amount="100.00", item="Main label", total=None):
    return (f"ACME TRIMS LTD\nTo: Ananta Garments Ltd.\nProforma Invoice No: {number} Date: {date}\n"
            f"{item} {qty} Pcs {rate} {amount}\nTotal Qty: {qty}\nTotal Amount: USD {total or amount}")


def erp(**k):
    d = PIDocument(source="erp", pi_number="AT-10023", pi_date=datetime.date(2026, 12, 14), supplier_name="Acme Trims Ltd",
                   total_quantity=1000.0, total_amount=100.0, uoms=["PCS"], currency="USD", discount_charge=0.0,
                   lines=[LineItem(item_name="Main label", quantity=1000.0, unit_rate=0.1, amount=100.0, uom="PCS")])
    return replace(d, **k)


def judge(texts, e=None, **k):
    _, mr, seen = compare_scan(e or erp(), PIDocument(source="attachment", ocr=True, scan=FakeScan(texts, **k)),
                               CFG, PIType.ACCESSORIES)
    return ("PASS" if mr.passed else "REVIEW" if mr.review else "MISMATCH"), mr, seen


def test_a_clean_scan_passes_on_two_readings():
    verdict, _, seen = judge([page()] * 6)
    assert verdict == "PASS" and len(seen["readings"]) == 2


def test_a_difference_is_proven_only_when_every_reading_agrees_on_it():
    other = page(qty="1,200", amount="120.00")
    verdict, mr, _ = judge([other] * 6)
    assert verdict == "MISMATCH"
    assert mr.build_short_remark() == "Please correct the Total PI Amount. ERP: USD 100.00, PI: USD 120.00."


@pytest.mark.parametrize("texts, conf", [
    ([page(total="180.00", amount="180.00"), page(total="160.00", amount="160.00")] * 3, 95),     # they contradict each other
    ([page(total="180.00", amount="180.00")] * 5 + [page()], 95),                                 # one agrees with the ERP
    ([page(total="180.00", amount="180.00")] * 6, 60),                                            # the same, but badly read
    ([page(total="180.00", amount="180.00")] * 2 + ["???"] * 4, 95),                              # seen only twice
    (["ACME TRIMS LTD\nProforma Invoice No: AT-10023 Date: 14-Dec-2026"] * 6, 95),                # figures not readable
    (["?? ~ ??"] * 6, 30), ([""] * 6, 0)])
def test_uncertain_readings_are_a_manual_review_without_any_remark(texts, conf):
    verdict, mr, _ = judge(texts, conf=float(conf))
    assert verdict == "REVIEW" and mr.build_short_remark() == "" and mr.unclear


def test_a_figure_that_reads_differently_when_enlarged_is_not_proven():
    other = page(total="180.00", amount="180.00")
    assert judge([other] * 6)[0] == "MISMATCH"
    verdict, _, seen = judge([other] * 6, enlarged="100.00")
    assert verdict == "REVIEW"
    assert any(x["read"] == "as in the ERP" for f in seen["fields"] for x in f["enlarged"])


def test_only_the_proven_part_goes_into_the_remark():
    a, b = page(qty="1,200", amount="120.00", date="14-Dec-2026"), page(qty="1,200", amount="120.00", date="19-Dec-2026")
    verdict, mr, _ = judge([a, b, b, b, b, b])
    assert verdict == "MISMATCH" and "Total PI Amount" in mr.build_short_remark() and "Date" not in mr.build_short_remark()
    assert "pi_date" in [f.field_key for f in mr.unclear]


def test_no_difference_counts_while_the_pi_number_is_uncertain():
    wrong = [page(number=n, qty="1,200", amount="120.00") for n in ("AT-10023", "AT-1OO78", "AT-90028", "??", "AT-19023", "??")]
    verdict, _, _ = judge(["\n".join(t.splitlines()) for t in wrong], e=erp(pi_number="AT-10099"))
    assert verdict == "REVIEW"


def test_letters_are_taken_for_lookalike_digits_only_next_to_an_exact_reading():
    e = erp(pi_number="TFL/PI/2B772/26")
    texts = lambda *n: [page(number=x) for x in n]
    assert judge(texts("TFL/PI/2B772/26", *["TFL/PI/28772/26"] * 5), e)[0] == "PASS"
    assert judge(texts(*["TFL/PI/28772/26"] * 6), e)[0] != "PASS"
    assert judge(texts("TFL/PI/2B772/26", *["TFL/PI/2B773/26"] * 5), e)[0] != "PASS"      # another digit


def test_another_item_must_be_read_as_such_every_time():
    e = erp(lines=[LineItem(item_name="PRICE TAG HT202", quantity=1000.0, unit_rate=0.1, amount=100.0, uom="PCS")])
    hang, bad = page(item="HT202 HANGTAG"), page(item="HT202 H4NG7AC")
    verdict, mr, _ = judge([hang] * 6, e)
    assert verdict == "MISMATCH" and "Item Description" in mr.build_short_remark() and "HANGTAG" in mr.build_short_remark()
    assert judge([hang, bad, bad, hang, bad, bad], e)[0] != "MISMATCH"


def test_a_subtotal_or_another_date_never_stands_in_for_the_real_one():
    """The ERP shows the amount before the discount, or the order date: both stand in the scan too."""
    text = ("ACME TRIMS LTD\nTo: Ananta Garments Ltd.\nProforma Invoice No: AT-10023\nOrder Date: 14-Dec-2026\n"
            "Main label 1,000 Pcs 0.10 100.00\nTotal 1,000 100.00\nDiscount 5% 5.00\nTotal Amount: USD 95.00")
    verdict, mr, _ = judge([text] * 6)
    assert verdict != "PASS" and "total_amount" in [f.field_key for f in mr.mismatches]


def test_the_same_quantity_in_gross_and_pieces_is_not_a_difference():
    """Seen on a poor scan: 45 gross in the ERP, "Total 6480.0 Pcs" in the scan, the unit words not readable."""
    e = erp(total_quantity=45.0, uoms=["GRS"], lines=[
        LineItem(item_name="Main label", quantity=45.0, unit_rate=100 / 45, amount=100.0, uom="GRS")])
    verdict, mr, _ = judge([page(qty="6,480", rate="?")] * 6, e)
    assert verdict != "MISMATCH" and "item_quantity" not in [f.field_key for f in mr.mismatches]


def test_one_blurred_digit_in_every_reading_is_not_a_proven_difference():
    """1,000 pieces at 0.10 are 100.00: "180.00" on the total row alone does not fit the PI's own figures."""
    text = page().replace("USD 100.00", "USD 180.00")
    assert judge([text] * 4 + ["??"] * 2)[0] == "REVIEW"
    assert judge([page(number="AT-10028")] * 6)[0] == "REVIEW"                       # the PI number too
    assert judge([page(amount="180.00", rate="0.18")] * 4 + ["??"] * 2)[0] == "MISMATCH"      # 1,000 x 0.18 bears it out


def test_a_company_that_is_not_the_supplier_is_no_proof():
    """The letterhead is a logo; the only company name in the text is the forwarder's."""
    text = page().replace("ACME TRIMS LTD", "Beneficiary: GLOBAL CARGO LINES LTD")
    verdict, mr, _ = judge([text] * 6)
    assert verdict == "REVIEW" and mr.build_short_remark() == ""


def test_another_item_under_the_same_code_never_passes_when_the_table_is_not_readable():
    """Seen on a poor copy of 211226-6520: the row could not be split into columns, and the code alone
    let the ERP's PRICE TAG pass for the supplier's HANGTAG."""
    e = erp(lines=[LineItem(item_name="PRICE TAG IDTMXP-HT202", quantity=1000.0, unit_rate=0.1, amount=100.0, uom="PCS")])
    row = "Main label 1,000 Pcs 0.10 100.00"
    hang = page().replace(row, "IDTMXP-HT202 RFID HANGTAG 42X85 1.000 PCS ~ 100,00")
    price = page().replace(row, "IDTMXP-HT202 PRICE TAG 42X85 1.000 PCS ~ 100,00")
    none = page().replace(row, "IDTMXP-HT202 ~~ 42X85 1.000 PCS ~ 100,00\nCare label 9")
    item = lambda texts: next(f for f in judge(texts, e)[1].field_results if f.field_key == "item_name")
    verdict, mr, _ = judge([hang] * 6, e)
    assert verdict == "MISMATCH" and mr.build_short_remark().startswith("Please correct the Item Description. ERP: ")
    assert item([hang, none] * 3).matched is False and judge([none] * 6, e)[0] == "REVIEW"
    assert item([price] * 6).matched


def test_a_gap_inside_a_long_number_is_not_another_number():
    e = erp(pi_number="211226-6520")
    assert judge([page(number="IDT/PY 211 226-6520")] * 6, e)[0] == "PASS"
    assert judge([page(number="IDT/PY 211 227-6520")] * 6, e)[0] != "PASS"


def test_an_unread_item_line_is_not_another_item():
    e = erp(lines=[LineItem(item_name=n, quantity=500.0, unit_rate=0.1, amount=50.0, uom="PCS") for n in ("PRICE TAG 7", "CARE LABEL 9")])
    text = page().replace("Main label 1,000 Pcs 0.10 100.00", "Care label 9 500 Pcs 0.10 50.00\n## ~~ 5?? Pcs 50.00")
    assert judge([text] * 6, e)[0] != "MISMATCH"


def test_an_unread_rate_follows_from_confirmed_totals(monkeypatch):
    rows = "Main label 700 Pcs ?? 70.00\nMain label 300 Pcs ?? 30.00\nTotal Qty: 1,000\n"
    e = erp(lines=[LineItem(item_name="Main label", quantity=q, unit_rate=0.1, amount=q / 10, uom="PCS") for q in (600.0, 400.0)])
    unread = page().replace("Main label 1,000 Pcs 0.10 100.00\n", rows)
    verdict, mr, _ = judge([unread] * 6, e)
    assert verdict == "PASS" and "item_rate" not in [f.field_key for f in mr.field_results]     # not read is not a difference
    monkeypatch.setitem(CFG["fields"], "item_rate", {**CFG["fields"]["item_rate"], "check": True})
    verdict, mr, _ = judge([unread] * 6, e)
    assert verdict == "PASS" and "confirmed" in next(f.note for f in mr.field_results if f.field_key == "item_rate")


def test_a_fabric_weight_is_only_reported_when_several_readings_show_it():
    e = erp(lines=[LineItem(item_name="100% Cotton Twill 160 GSM", quantity=1000.0, unit_rate=0.1, amount=100.0, uom="PCS")])
    a, b = page(item="100% Cotton Twill 180 GSM"), page(item="100% Cotton Twill 160 GSM")
    unsure = page(item="100% Cotton Twill 180 GSM", date="??")
    note = lambda texts: next(f.note for f in judge(texts, e)[1].field_results if f.field_key == "item_name")
    assert "ERP 160" in note([unsure] * 6) and "PI 180" in note([unsure] * 6)
    assert "PI 180" not in note([a, b]) and judge([a, b], e)[0] == "PASS"


# --- status, record and actions ------------------------------------------------------------------------
@pytest.fixture
def log(tmp_path):
    lg = execlog.ExecutionLog("exec-1", root=str(tmp_path))
    lg.begin_pis([{"id": "pi1", "pi_number": "X"}])
    lg.set_total(1)
    lg.start_pi("pi1")
    return lg


def _check(k, log, pdf=None, monkeypatch=None):
    t = TRUTH[k]
    return livecheck.check_pair(os.path.join(REAL, t["erp"]), pdf or os.path.join(REAL, t["pi"]), CFG, log)


needs_ocr = pytest.mark.skipif(not ocr.available(), reason="Tesseract not installed")


@needs_ocr
def test_an_unreadable_scan_is_reviewed_and_never_sent_back(log, tmp_path):
    from PIL import Image
    f = str(tmp_path / "blank.jpg")
    Image.effect_noise((1700, 2200), 60).save(f)
    before = hashlib.sha256(open(f, "rb").read()).hexdigest()
    r, rec = _check("PDL/26/6799", log, f)
    p = log.meta["pis"][0]
    assert r["result"] == rec["result"] == "REVIEW" and p["status"] == "review" and "Manual Review Required" in p["remark"]
    assert p["stages"]["result"]["state"] == "review" and log.meta["counts"]["review"] == 1 and log.meta["counts"]["mismatched"] == 0
    assert "Please correct" not in p["remark"] and execlog.retryable(p)
    log.finish()
    past = dict(latest={actions.norm(p["pi_number"]): (log.meta["exec_id"], 0)}, past=[])
    d = actions.decide(log.meta, 0, **past)
    assert d["action"] is None and "Manual Review" in d["reason"]
    s = dashboard.build([], root=str(tmp_path), jobs_done=str(tmp_path))["summary"]
    assert (s["manual_review"], s["sent_back"], s["checked"], s["not_completed"]) == (1, 0, 0, 0)
    assert hashlib.sha256(open(f, "rb").read()).hexdigest() == before
    log.meta["state"] = "done"
    assert log.begin_retry(0)["history"][0]["status"] == "review" and log.meta["counts"]["review"] == 0


@needs_ocr
def test_a_proven_difference_in_a_real_scan_is_kept_with_all_evidence(log, tmp_path, monkeypatch):
    """PDL/26/6800: the ERP says 3,160, the supplier's scan says 3,180."""
    from piauto.web import server
    r, _ = _check("PDL/26/6800", log)
    p = log.meta["pis"][0]
    assert r["result"] == "SEND_BACK" and p["scan_proven"] is True
    assert p["short_remark"] == "Please correct the Total PI Amount. ERP: USD 3,160.00, PI: USD 3,180.00."
    folder = os.path.join(log.dir, p["scan_dir"])
    original = os.path.join(REAL, TRUTH["PDL/26/6800"]["pi"])
    assert open(os.path.join(folder, "original.pdf"), "rb").read() == open(original, "rb").read()
    rec = json.load(open(os.path.join(folder, "ocr.json"), encoding="utf-8"))
    assert len(rec["reading_files"]) == 8 and all("3,180" in open(os.path.join(folder, n), encoding="utf-8").read()
                                                   for n in rec["reading_files"][:2])
    assert rec["enlarged"] and rec["sha256"] == hashlib.sha256(open(original, "rb").read()).hexdigest()
    log.finish()
    assert actions.decide(log.meta, 0, latest={N.normalize_pi_number("PDL/26/6800"): ("exec-1", 0)}, past=[])["action"] == "send_back"

    monkeypatch.setattr(execlog, "EXEC_ROOT", str(tmp_path))
    real = execlog.read_meta
    monkeypatch.setattr(execlog, "read_meta", lambda e, root=str(tmp_path): real(e, root))
    c = server.app.test_client()
    assert c.get("/api/executions/exec-1/pi/0/scan").status_code in (302, 401)
    with c.session_transaction() as s:
        s["user"] = "admin"
    assert "Different, proven" in c.get("/api/executions/exec-1/pi/0/scan").data.decode()
    assert c.get("/api/executions/exec-1/pi/0/scan/original.pdf").data == open(original, "rb").read()
    assert c.get("/api/executions/exec-1/pi/0/scan/..%2F..%2Fmeta.json").status_code == 404
    assert log.save_scan("PDL/26/6800", original, r["att"].scan, {}).endswith("-2")          # never overwritten


@needs_ocr
def test_a_poor_scan_that_is_confirmed_passes_from_start_to_finish(log):
    """Its table cannot be put together in every reading; what the readings confirm together is what counts."""
    r, _ = _check("PI/FNJ-1936-AT/2026", log, os.path.join(POOR, "PI-FNJ-1936-AT-2026__tilt.pdf"))
    p = log.meta["pis"][0]
    assert r["result"] == "PASS" and p["stages"]["attachment_validated"]["state"] == "done"
    log.finish()
    assert actions.decide(log.meta, 0, latest={N.normalize_pi_number("PI/FNJ-1936-AT/2026"): ("exec-1", 0)}, past=[])["action"] == "pass"


@needs_ocr
def test_one_failed_ocr_run_is_only_a_missing_reading(monkeypatch):
    import pytesseract

    def broken(*a, **k):
        raise pytesseract.TesseractError(1, "out of memory")
    monkeypatch.setattr(pytesseract, "image_to_data", broken)
    from PIL import Image
    assert ocr._words(Image.new("L", (50, 50), 255), 6) == []


# --- preparing the page ----------------------------------------------------------------------------------
def test_dust_goes_and_decimal_points_stay():
    from PIL import Image, ImageDraw
    from piauto.extract import scan
    im = Image.new("L", (900, 400), 255)
    d = ImageDraw.Draw(im)
    for x in (100, 130, 175, 205):                                       # digits, with a point between them
        d.rectangle((x, 100, x + 18, 140), fill=0)
    d.rectangle((158, 135, 163, 140), fill=0)
    d.rectangle((600, 300, 604, 304), fill=0)                            # dust
    out = scan._plain(im)
    assert out.getpixel((160, 137)) < 60 and out.getpixel((110, 120)) < 60 and out.getpixel((602, 302)) > 240


def test_a_tilted_page_is_straightened():
    from PIL import Image, ImageDraw
    from piauto.extract import scan
    im = Image.new("L", (1700, 2200), 255)
    d = ImageDraw.Draw(im)
    for y in range(200, 2000, 60):
        for x in range(200, 1400, 90):
            d.rectangle((x, y, x + 70, y + 18), fill=0)
    assert scan.tilt(im) == 0.0
    assert scan.tilt(im.rotate(2.0, fillcolor=255)) == pytest.approx(-2.0, abs=0.2)


# --- real scans and poor scans -----------------------------------------------------------------------------
def _pair(k, pdf):
    e = parse_pi_file(os.path.join(REAL, TRUTH[k]["erp"]), source="erp")
    kind = _detect_type(e)
    return e, parse_pi_file(pdf, pi_type=kind), kind


def _verdict(e, a, kind):
    _, mr, _ = compare_scan(e, a, CFG, kind)
    return ("PASS" if mr.passed else "REVIEW" if mr.review else "MISMATCH"), mr.build_short_remark()


def _nothing_altered_passes(e, a, kind):
    """The same scan against an ERP Preview that is off by one figure."""
    n = e.pi_number
    last = max(i for i, c in enumerate(n) if c.isdigit())
    for changed in (replace(e, total_amount=e.total_amount + 30),
                    replace(e, pi_date=e.pi_date + datetime.timedelta(days=1)),
                    replace(e, pi_number=n[:last] + str((int(n[last]) + 1) % 10) + n[last + 1:])):
        assert _verdict(changed, a, kind)[0] != "PASS"


@needs_ocr
@pytest.mark.parametrize("k, want", [("10042272", "PASS"), ("26TS168538-11", "PASS"), ("PDL/26/6787", "PASS"),
                                     ("PDL/26/6799", "PASS"), ("PDL/26/6800", "MISMATCH"), ("TFL/PI/2B772/26", "PASS")])
def test_real_scans(k, want):
    e, a, kind = _pair(k, os.path.join(REAL, TRUTH[k]["pi"]))
    assert _verdict(e, a, kind)[0] == want
    _nothing_altered_passes(e, a, kind)


@needs_ocr
@pytest.mark.parametrize("name", sorted(os.listdir(POOR)) if os.path.isdir(POOR) else [])
def test_a_poor_scan_of_a_correct_pi_is_never_sent_back(name):
    k = next(k for k in TRUTH if k.replace("/", "-") == name.split("__")[0])
    e, a, kind = _pair(k, os.path.join(POOR, name))
    verdict, remark = _verdict(e, a, kind)
    if TRUTH[k]["fails"]:                                                # 211226-6520: another item
        assert verdict != "PASS" and (remark == "" or remark.startswith("Please correct the Item Description. ERP: "))
    else:
        assert verdict != "MISMATCH" and remark == ""
    _nothing_altered_passes(e, a, kind)
