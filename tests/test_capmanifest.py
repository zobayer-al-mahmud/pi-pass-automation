"""Tests for the capture manifest + manifest-aware pairing: the cross-check must still pair a PI's
Preview and attachment when they're saved under original (PI-Number) names, and must fall back to the
legacy pi{n}_ naming when no manifest exists."""
import os

from piauto import capmanifest
from piauto import livecheck
from piauto import worker


def _touch(path, data=b"%PDF-1.4"):
    with open(path, "wb") as f:
        f.write(data)


def test_manifest_upsert_and_read(tmp_path):
    d = str(tmp_path)
    capmanifest.upsert(d, pi_id="pi13", pi_number="MT2304352", preview="MT2304352.pdf",
                       attachment="MT2304352.xlsx")
    capmanifest.upsert(d, pi_id="pi13", pi_number="MT2304352", attachment="MT2304352 (2).xlsx")  # update
    rows = capmanifest.read(d)
    assert len(rows) == 1
    assert rows[0]["pi_number"] == "MT2304352"
    assert rows[0]["preview"] == "MT2304352.pdf"            # preserved across the update
    assert rows[0]["attachment"] == "MT2304352 (2).xlsx"    # updated


def test_list_pairs_prefers_manifest(tmp_path):
    d = str(tmp_path)
    _touch(os.path.join(d, "MT2304352.pdf"))
    _touch(os.path.join(d, "MT2304352.xlsx"), b"PK\x03\x04data")
    capmanifest.upsert(d, pi_id="pi13", pi_number="MT2304352",
                       preview="MT2304352.pdf", attachment="MT2304352.xlsx")
    pairs = livecheck.list_pairs(d)
    assert len(pairs) == 1
    _, erp, att = pairs[0]
    assert erp.endswith("MT2304352.pdf") and att.endswith("MT2304352.xlsx")


def test_available_pis_uses_manifest_id_for_selection(tmp_path):
    d = str(tmp_path)
    _touch(os.path.join(d, "MT2304352.pdf"))
    _touch(os.path.join(d, "MT2304352.xlsx"), b"PK\x03\x04")
    capmanifest.upsert(d, pi_id="pi13", pi_number="MT2304352",
                       preview="MT2304352.pdf", attachment="MT2304352.xlsx")
    out = worker.available_pis(d)
    assert len(out) == 1
    assert out[0]["id"] == "pi13"                 # the snapshot/selection id, so "process selected" matches
    assert out[0]["pi_number"] == "MT2304352"
    assert out[0]["erp_pdf"].endswith("MT2304352.pdf")
    assert out[0]["att_pdf"].endswith("MT2304352.xlsx")


def test_manifest_missing_attachment(tmp_path):
    d = str(tmp_path)
    _touch(os.path.join(d, "MT9.pdf"))
    capmanifest.upsert(d, pi_id="pi9", pi_number="MT9", preview="MT9.pdf", attachment=None)
    assert livecheck.list_pairs(d) == []                       # no complete pair
    miss = livecheck.list_missing_attachments(d)
    assert len(miss) == 1 and miss[0][1].endswith("MT9.pdf")
    out = worker.available_pis(d)
    assert out[0]["id"] == "pi9" and out[0]["att_pdf"] is None


def test_legacy_pairing_without_manifest(tmp_path):
    d = str(tmp_path)
    _touch(os.path.join(d, "pi1_erp.pdf"))
    _touch(os.path.join(d, "pi1_att.pdf"))
    # no manifest.json -> legacy pi{n}_ pairing still works
    pairs = livecheck.list_pairs(d)
    assert len(pairs) == 1 and pairs[0][0] == 1
    out = worker.available_pis(d)
    assert out[0]["id"] == "pi1"
