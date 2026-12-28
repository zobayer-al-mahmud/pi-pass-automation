import os, sys, shutil

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from piauto import livecheck

FIX_ATT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "tests", "demo_data", "attachments", "2400116918.PDF")


def test_list_missing_attachments_reports_unpaired_erp(tmp_path):
    cap = tmp_path / "cap"
    cap.mkdir()
    # pi1 has both sides (paired); pi2 has only the ERP side (attachment missing)
    (cap / "pi1_erp.pdf").write_bytes(b"%PDF-1.4 erp")
    (cap / "pi1_att.pdf").write_bytes(b"%PDF-1.4 att")
    (cap / "pi2_erp.pdf").write_bytes(b"%PDF-1.4 erp")

    pairs = livecheck.list_pairs(str(cap))
    missing = livecheck.list_missing_attachments(str(cap))

    assert [p[0] for p in pairs] == [1]
    assert [m[0] for m in missing] == [2]


def test_run_live_check_reports_missing_document(tmp_path):
    cap = tmp_path / "cap"
    cap.mkdir()
    # a real, parseable ERP-side PDF with no attachment -> must be reported, not dropped
    shutil.copy(FIX_ATT, cap / "pi1_erp.pdf")
    results = livecheck.run_live_check(
        cap_dir=str(cap),
        report_path=str(tmp_path / "report.html"),
        runlog_path=str(tmp_path / "run.jsonl"))

    assert len(results) == 1
    r = results[0]
    assert r["result"] == "SEND_BACK"
    assert "missing" in r["remark"].lower()
    assert r["att"] is None and r["match"] is None

    stats = livecheck.stats_from_results(results)
    assert stats["total"] == 1 and stats["send_back"] == 1 and stats["pass"] == 0


def test_wrong_preview_is_not_verified_against_this_pis_attachment(tmp_path):
    """A Preview that landed on another row must never be validated as the selected PI."""
    cap = tmp_path / "cap"
    cap.mkdir()
    shutil.copy(FIX_ATT, cap / "pi1_erp.pdf")
    shutil.copy(FIX_ATT, cap / "pi1_att.pdf")

    r, rec = livecheck.check_pair(str(cap / "pi1_erp.pdf"), str(cap / "pi1_att.pdf"),
                                  expected_pi="SOME-OTHER-PI/2026")
    assert r["result"] == "ERROR"
    assert "not the selected PI" in r["remark"]
    assert rec["wrong_preview"] is True

    # the matching PI still verifies normally
    r2, _ = livecheck.check_pair(str(cap / "pi1_erp.pdf"), str(cap / "pi1_att.pdf"),
                                 expected_pi="2400116918")
    assert r2["result"] in ("PASS", "SEND_BACK")


def test_a_pi_number_under_another_caption_counts_as_found():
    from piauto.livecheck import _doc_stages
    from piauto.models import PIDocument
    from datetime import date

    class Log(dict):
        def stage(self, k, state, msg=""):
            self[k] = (state, msg)
    doc = PIDocument(raw_text="Ref.: DCPI261004ANA01", pi_date=date(2026, 12, 23), total_quantity=5, total_amount=1.0)
    for expect, state in (("DCPI261004ANA01", "done"), ("DCPI261004ANA02", "failed"), ("", "failed")):
        log = Log()
        _doc_stages(log, "attachment", doc, supplier=False, path="x.xls", expect=expect)
        assert log["attachment_validated"][0] == state
