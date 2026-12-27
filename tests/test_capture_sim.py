"""The live capture's click sequence on a SIMULATED screen (see capture_sim.py)."""
import hashlib
import os
import re
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]
import capture_sim

R = os.path.join(HERE, "real_pairs")
PREVIEW, ATT = os.path.join(R, "CY261211 (3).pdf"), os.path.join(R, "CY261211 (2).doc")
SEQUENCE = ["pi_filter_box", "open_row", "attachment_btn", "docstore_download", "java_save_name", "java_save_ok",
            "action_menu", "action_exit"]


def _entry():
    import pdfplumber
    with pdfplumber.open(PREVIEW) as pdf:
        return re.search(r"Entry\s*No\s*:\s*(\d+)", pdf.pages[0].extract_text()).group(1)


def test_first_capture_uses_the_preview_button_and_keeps_the_file(tmp_path):
    pairs, _, clicks, steps = capture_sim.run(PREVIEW, ATT, tmp_path)
    assert clicks == SEQUENCE + ["preview_btn", "action_menu", "action_exit"]
    p = pairs[0]
    assert p["erp_pdf"].endswith("CY261211.pdf") and p["att_pdf"].endswith("CY261211.doc")
    md5 = lambda f: hashlib.md5(open(f, "rb").read()).hexdigest()
    assert md5(p["att_pdf"]) == md5(ATT)                                 # bytes and extension preserved
    assert ("preview_opened", "done") in steps and ("attachment_opened", "done") in steps


def test_known_pi_skips_the_button_only_when_the_record_is_the_same(tmp_path):
    pairs, _, clicks, _ = capture_sim.run(PREVIEW, ATT, tmp_path / "a", direct=("777", _entry()))
    assert pairs and "preview_btn" not in clicks
    pairs, _, clicks, _ = capture_sim.run(PREVIEW, ATT, tmp_path / "b", direct=("777", "1"))   # re-entered PI
    assert pairs and "preview_btn" in clicks


def test_preview_that_never_opens_is_a_failure_and_leaves_no_file(tmp_path):
    pairs, _, clicks, steps = capture_sim.run(PREVIEW, ATT, tmp_path, preview_opens=False)
    assert pairs == [] and clicks.count("preview_btn") == 2
    assert ("preview_opening", "failed") in steps and not (tmp_path / "CY261211.pdf").exists()


def test_the_wrong_pi_is_never_reported_as_located(tmp_path):
    other = os.path.join(R, "CY261208.pdf")
    _, _, _, steps = capture_sim.run(other, ATT, tmp_path)
    assert ("located", "failed") in steps


@pytest.mark.parametrize("lag", [2, 6, 11, 20])
def test_a_slow_erp_is_waited_for(tmp_path, lag):
    """Seen live on 23 Dec 2026: the register still showed the previous PI when "Attachment" was
    clicked. 7 PIs were compared with the previous PI's document and 8 were called undownloadable."""
    st = {}
    pairs, _, clicks, steps = capture_sim.run(PREVIEW, ATT, tmp_path, st=st, lag=lag)
    assert pairs and pairs[0]["att_pdf"] and st["opened"] == "CY261211"
    assert st["stray"] == [] and st["screen"] == "register"
    assert clicks == SEQUENCE + ["preview_btn", "action_menu", "action_exit"]
    assert not [s for s in steps if s[1] == "failed"]


def test_an_erp_that_does_not_answer_is_never_clicked_blindly(tmp_path):
    st = {}
    pairs, _, clicks, steps = capture_sim.run(PREVIEW, ATT, tmp_path, st=st, lag=300)
    assert pairs == [] and clicks == ["pi_filter_box"] and ("located", "failed") in steps
    assert "did not show this PI" in st["messages"][-1] and not list(tmp_path.glob("*.pdf"))


def test_a_download_that_fails_is_not_a_missing_document(tmp_path):
    st = {}
    pairs, _, _, steps = capture_sim.run(PREVIEW, ATT, tmp_path, st=st, dialog=False)
    assert pairs == [] and "could not be downloaded" in st["messages"][-1]      # tried again, then Failed
    assert ("attachment_opened", "failed") in steps and ("located", "failed") not in steps
    assert not list(tmp_path.glob("*.pdf"))


def test_a_pi_without_a_document_is_reported_as_such(tmp_path):
    pairs, _, clicks, steps = capture_sim.run(PREVIEW, ATT, tmp_path, files=0)
    assert pairs and pairs[0]["att_pdf"] is None and "docstore_download" not in clicks
    assert ("attachment_opened", "failed") in steps


def test_the_previous_pi_is_not_taken_for_the_searched_one():
    from piauto.erp import capture as cap
    cap._READ_AS.clear()
    assert not cap._is_selected("CY261213", "CY261210", "CY261210")             # still the previous one
    assert cap._is_selected("CY261213", "CY261213", "CY261210")
    assert cap._is_selected("TFL/PI/2B772/26", "TFLU/PV2B772/26", "PDL/26/6787")   # read badly, but it changed
    assert cap._is_selected("TFL/PI/2B772/26", "TFLU/PV2B772/26", "TFLU/PV2B772/26")     # and on its retry
    assert not cap._is_selected("CY261213", "2400119042", "CY261210")           # the whole list, not this PI
    assert not cap._is_selected("CY261213", "", "CY261210")
    cap._READ_AS.clear()
