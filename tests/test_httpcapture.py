"""Tests for the background HTTP capture backbone (no live server — opener is injected)."""
import os

import pytest

from piauto.erp import httpcapture as hc


# --- build_url ---------------------------------------------------------------
def test_build_url_pi_id():
    t = "http://h/reports/rwservlet?report=GR_2351&P_PI_NO={pi_id}&destype=cache"
    assert hc.build_url(t, "TFL/PI/2B733/26").endswith("P_PI_NO=TFL/PI/2B733/26&destype=cache")


def test_build_url_p_pi_no_placeholder():
    t = "http://h/r?P_PI_NO={P_PI_NO}"
    assert hc.build_url(t, 42) == "http://h/r?P_PI_NO=42"


def test_build_url_no_placeholder_raises():
    with pytest.raises(ValueError):
        hc.build_url("http://h/r?x=1", "123")


# --- fake openers ------------------------------------------------------------
class _Resp:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data


def _pdf_opener(data=b"%PDF-1.4\nstuff"):
    def _o(url, timeout):
        return _Resp(data)
    return _o


# --- fetch_pdf ---------------------------------------------------------------
def test_fetch_pdf_saves_valid_pdf(tmp_path):
    dest = str(tmp_path / "out" / "pi1_erp.pdf")
    r = hc.fetch_pdf("http://x", dest, opener=_pdf_opener(), sleep=lambda s: None)
    assert r["ok"] and os.path.exists(dest)
    assert r["attempts"] == 1 and r["bytes"] > 0
    with open(dest, "rb") as f:
        assert f.read(4) == b"%PDF"


def test_fetch_pdf_rejects_non_pdf(tmp_path):
    dest = str(tmp_path / "pi1_erp.pdf")
    r = hc.fetch_pdf("http://x", dest, retries=2, opener=_pdf_opener(b"<html>error</html>"),
                     sleep=lambda s: None)
    assert not r["ok"]
    assert r["attempts"] == 3                     # 1 + 2 retries
    assert not os.path.exists(dest)               # nothing written on failure
    assert "not a PDF" in r["error"]


def test_fetch_pdf_retries_then_succeeds(tmp_path):
    calls = {"n": 0}

    def _flaky(url, timeout):
        calls["n"] += 1
        if calls["n"] < 3:
            raise OSError("connection reset")
        return _Resp(b"%PDF-1.7 ok")

    dest = str(tmp_path / "pi2_erp.pdf")
    r = hc.fetch_pdf("http://x", dest, retries=3, opener=_flaky, sleep=lambda s: None)
    assert r["ok"] and r["attempts"] == 3 and os.path.exists(dest)


def test_fetch_pdf_exhausts_on_persistent_error(tmp_path):
    def _dead(url, timeout):
        raise OSError("refused")

    dest = str(tmp_path / "pi3_erp.pdf")
    r = hc.fetch_pdf("http://x", dest, retries=1, opener=_dead, sleep=lambda s: None)
    assert not r["ok"] and r["attempts"] == 2 and "refused" in r["error"]


# --- capture_previews --------------------------------------------------------
def test_capture_previews_names_files_and_reports(tmp_path):
    seen = []
    items = [(1, "PI-A"), (2, "PI-B")]
    t = "http://h/r?P_PI_NO={pi_id}"
    results = hc.capture_previews(
        items, t, str(tmp_path),
        status_cb=lambda **k: seen.append(k),
        opener=_pdf_opener(), sleep=lambda s: None)
    assert [r["ok"] for r in results] == [True, True]
    assert os.path.exists(tmp_path / "pi1_erp.pdf")
    assert os.path.exists(tmp_path / "pi2_erp.pdf")
    assert [s["index"] for s in seen] == [1, 2]
    assert all(s["ok"] for s in seen)


def test_capture_previews_one_failure_does_not_abort(tmp_path):
    def _mixed(url, timeout):
        return _Resp(b"%PDF ok" if "GOOD" in url else b"nope")

    items = [(1, "GOOD"), (2, "BAD"), (3, "GOOD")]
    t = "http://h/r?P_PI_NO={pi_id}"
    results = hc.capture_previews(items, t, str(tmp_path), retries=0, opener=_mixed,
                                  sleep=lambda s: None)
    assert [r["ok"] for r in results] == [True, False, True]
    assert os.path.exists(tmp_path / "pi1_erp.pdf")
    assert not os.path.exists(tmp_path / "pi2_erp.pdf")
    assert os.path.exists(tmp_path / "pi3_erp.pdf")


# --- fetch_attachment (any content type) -------------------------------------
def test_fetch_attachment_accepts_non_pdf(tmp_path):
    dest = str(tmp_path / "pi1_attach.xlsx")
    r = hc.fetch_attachment("http://x", dest, opener=_pdf_opener(b"PK\x03\x04xlsxbytes"),
                            sleep=lambda s: None)
    assert r["ok"] and os.path.exists(dest)


def test_fetch_attachment_rejects_empty(tmp_path):
    dest = str(tmp_path / "pi1_attach.bin")
    r = hc.fetch_attachment("http://x", dest, retries=0, opener=_pdf_opener(b""),
                            sleep=lambda s: None)
    assert not r["ok"] and "empty" in r["error"]
