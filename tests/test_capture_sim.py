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
    assert "did not answer the search" in st["messages"][-1] and not list(tmp_path.glob("*.pdf"))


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


def test_a_pi_number_the_screen_spells_wrong_is_still_opened(tmp_path):
    """Live case: the register found NL/AGL/PI-222/26 ("Total record 1") but its 10 px Display field
    read as "NUAGUPL222/26", so the check timed out and the PI was reported as not found -- four
    retries in a row. The row moved, so the search plainly ran: open it and let the Preview, which
    carries the number as real text, say which PI it is."""
    st = {}
    pairs, _, clicks, steps = capture_sim.run(PREVIEW, ATT, tmp_path, previous="MT2304403",
                                              reads_as="GY2B1Z11", st=st)
    assert ("located", "failed") not in steps and "open_row" in clicks and pairs
    assert "could not be read on screen" in " ".join(st["messages"])
    assert "TARGETING MISS" not in " ".join(st["messages"])      # the Preview proves it was the right row


def test_an_unreadable_display_still_cannot_pass_the_wrong_pi(tmp_path):
    """Opening a row the screen could not spell is only safe because the Preview is checked against
    the PI that was asked for. On the wrong row that check fails the PI by name."""
    st = {}
    capture_sim.run(PREVIEW, ATT, tmp_path, pi="NL/AGL/PI-222/26", previous="MT2304403",
                    reads_as="NUAGUPL222/26", st=st)
    assert "TARGETING MISS: expected NL/AGL/PI-222/26 but Preview shows CY261211" in st["messages"]


def test_a_register_that_never_moves_is_still_a_failed_search(tmp_path):
    """The other half of the same rule: no movement at all means the search did not run, and that
    must keep failing rather than open whatever row happens to be there."""
    st = {}
    pairs, _, clicks, steps = capture_sim.run(PREVIEW, ATT, tmp_path, st=st, lag=300)
    assert pairs == [] and "open_row" not in clicks and ("located", "failed") in steps
    assert "did not answer the search" in st["messages"][-1]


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


@pytest.mark.parametrize("lost", [1, 2])
def test_an_exit_that_is_lost_after_the_download_is_repeated(tmp_path, lost):
    """29 Dec 2026, a PC with 100% scaling: Document Storage stayed open and the Preview was clicked on it."""
    pairs, _, clicks, steps = capture_sim.run(PREVIEW, ATT, tmp_path, st={"lost_exits": lost})
    assert pairs and ("preview_opened", "done") in steps
    assert clicks[-3:] == ["preview_btn", "action_menu", "action_exit"] and clicks.count("action_exit") == 2 + lost


def test_document_storage_that_never_closes_is_named_and_not_the_preview(tmp_path):
    st = {"lost_exits": 99}
    pairs, _, clicks, _ = capture_sim.run(PREVIEW, ATT, tmp_path, st=st)
    assert not pairs and "preview_btn" not in clicks and any("could not be closed" in (m or "") for m in st["messages"])


def test_a_menu_that_did_not_open_is_clicked_again_at_once(tmp_path):
    pairs, quick, clicks, _ = capture_sim.run(PREVIEW, ATT, tmp_path / "a", st={"lost_menus": 0})
    assert pairs and clicks.count("action_menu") == clicks.count("action_exit") == 2
    pairs, seconds, clicks, _ = capture_sim.run(PREVIEW, ATT, tmp_path / "b", st={"lost_menus": 1})
    assert pairs and clicks.count("action_menu") == 3 and clicks.count("action_exit") == 2
    assert seconds - quick < 3                                            # and not after waiting for the screen in vain


def test_exit_is_never_clicked_without_the_menu(tmp_path):
    """In Document Storage the "X" that deletes the second file is where Exit is in the menu."""
    st = {"lost_menus": 999}
    pairs, _, clicks, _ = capture_sim.run(PREVIEW, ATT, tmp_path, st=st)
    assert not pairs and "action_exit" not in clicks and "preview_btn" not in clicks and clicks.count("action_menu") >= 4
