"""Tests for the live desktop workflow 'Process selected' runs, now strictly PER-PI:
  * _desktop_prepare — auto-login (or resume a manual session) -> open the PI Register -> map the
    selected snapshot ids to grid rows, returning the per-PI capture PLAN (it does NOT capture).
  * _capture_one — capture exactly ONE PI per call, so each PI is captured -> checked -> reported
    before the next (never a batch).
The live pyautogui steps aren't exercised; login / register / capture are stubbed."""
from piauto import worker
from piauto.erp.grid import PIRecord


class _Log:
    def __init__(self): self.msgs = []
    def _a(self, lvl, s, m): self.msgs.append((lvl, s, m))
    def info(self, s, m, **k): self._a("info", s, m)
    def success(self, s, m, **k): self._a("success", s, m)
    def warning(self, s, m, **k): self._a("warning", s, m)
    def error(self, s, m, **k): self._a("error", s, m)


class _Grid:
    def __init__(self, recs): self._recs = recs
    def records_from_cache(self): return self._recs


def _stub_login(monkeypatch):
    from piauto.erp import desktop_driver as dd
    calls = {"login": 0}

    class _Drv:
        def __init__(self, **k): pass
        def login(self): calls["login"] += 1
    monkeypatch.setattr(dd, "DesktopERPDriver", _Drv)
    return calls


# --- _desktop_prepare: build the per-PI plan (no capture) --------------------
def test_prepare_maps_selected_ids_to_rows_and_labels(monkeypatch):
    calls = _stub_login(monkeypatch)
    recs = [PIRecord(id="pi1", pi_number="A", row_index=0),
            PIRecord(id="pi3", pi_number="C", row_index=2),
            PIRecord(id="pi7", pi_number="G", row_index=6)]
    job = {"selected_pis": ["pi3", "pi7"], "submitted_by": ""}
    settings = {"erp": {"background": False, "auto_login": True}}
    plan = worker._desktop_prepare(job, _Log(), settings, _Grid(recs))
    # only the two selected PIs, mapped to their grid rows, labeled + numbered for per-PI capture
    assert [p["row"] for p in plan] == [2, 6]
    assert [p["label"] for p in plan] == [3, 7]
    assert [p["pi_number"] for p in plan] == ["C", "G"]
    assert calls["login"] == 1            # auto-login attempted


def test_prepare_skip_login_uses_manual_session(monkeypatch):
    calls = _stub_login(monkeypatch)
    recs = [PIRecord(id="pi1", pi_number="A", row_index=0)]
    job = {"selected_pis": ["pi1"], "skip_login": True}
    worker._desktop_prepare(job, _Log(), {"erp": {"auto_login": True}}, _Grid(recs))
    assert calls["login"] == 0            # honored manual session, no auto-login


def test_prepare_all_selects_every_row(monkeypatch):
    _stub_login(monkeypatch)
    recs = [PIRecord(id="pi1", row_index=0), PIRecord(id="pi2", row_index=1)]
    plan = worker._desktop_prepare({"selected_pis": "all"}, _Log(), {"erp": {}}, _Grid(recs))
    assert [p["row"] for p in plan] == [0, 1] and [p["label"] for p in plan] == [1, 2]


def test_prepare_login_failure_does_not_abort(monkeypatch):
    from piauto.erp import desktop_driver as dd

    class _BadDrv:
        def __init__(self, **k): pass
        def login(self): raise RuntimeError("Login could not be confirmed")
    monkeypatch.setattr(dd, "DesktopERPDriver", _BadDrv)
    recs = [PIRecord(id="pi1", row_index=0)]
    log = _Log()
    plan = worker._desktop_prepare({"selected_pis": ["pi1"], "submitted_by": ""},
                                   log, {"erp": {"auto_login": True}}, _Grid(recs))
    # login failed but the plan is still built (capture proceeds in case of a manual session)
    assert [p["row"] for p in plan] == [0]
    assert any(lvl == "warning" and "Auto-login" in m for lvl, _, m in log.msgs)


# --- _capture_one: ONE PI per call -------------------------------------------
class _Cap:
    """Stub capture module recording the single-row capture_submitted call."""
    seen = {}

    @staticmethod
    def capture_submitted(save_dir, *, selected_rows=None, index_labels=None, pi_meta=None, **k):
        _Cap.seen = {"rows": selected_rows, "labels": index_labels, "meta": pi_meta}
        if not index_labels:
            return []
        return [{"index": index_labels[0], "pi_id": pi_meta[0]["id"],
                 "pi_number": pi_meta[0]["pi_number"], "erp_pdf": "e.pdf", "att_pdf": "a.pdf"}]


def test_capture_one_captures_single_pi(tmp_path):
    item = {"id": "pi3", "pi_number": "C", "row": 2, "label": 3}
    pair = worker._capture_one({"erp": {}}, str(tmp_path / "cap"), item, _Log(), cap=_Cap)
    # exactly one row driven, named + numbered for this PI, and its pair returned
    assert _Cap.seen["rows"] == [2] and _Cap.seen["labels"] == [3]
    assert _Cap.seen["meta"] == [{"id": "pi3", "pi_number": "C"}]
    assert pair["erp_pdf"] == "e.pdf"


def test_capture_one_returns_none_when_preview_missing(tmp_path):
    class _Empty:
        @staticmethod
        def capture_submitted(save_dir, **k):
            return []     # Preview did not land
    item = {"id": "pi1", "pi_number": "A", "row": 0, "label": 1}
    assert worker._capture_one({"erp": {}}, str(tmp_path / "cap"), item, _Log(), cap=_Empty) is None
