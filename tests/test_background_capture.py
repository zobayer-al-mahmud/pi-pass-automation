"""Integration test for the worker's background HTTP capture wiring (_background_http_capture).

Locks the glue between grid records and httpcapture: the id->capture-index mapping (pi{N}),
selection filtering, skip-when-no-report-id, attachment fetch, and real event emission. No network:
the default HTTP opener is monkeypatched to return fake PDF bytes."""
import os

from piauto import worker
from piauto.erp import grid, httpcapture
from piauto.execlog import ExecutionLog, read_events


class _Resp:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data


def _fake_grid(records):
    class G:
        PIRecord = grid.PIRecord
        build_url = staticmethod(httpcapture.build_url)

        @staticmethod
        def list_submitted_pis(settings, strategy="auto", cap_dir=None):
            return records
    return G


def _settings():
    return {"erp": {"background": True,
                    "report_url_template": "http://h/reports/rwservlet?P_PI_NO={pi_id}&destype=cache",
                    "attachment_url_template": "",
                    "grid_strategy": "fixture"}}


def test_background_http_capture_downloads_selected(tmp_path, monkeypatch):
    monkeypatch.setattr(httpcapture, "_default_opener",
                        lambda url, timeout: _Resp(b"%PDF-1.4 preview"))
    cap_dir = str(tmp_path / "cap")
    exec_root = str(tmp_path / "exec")
    records = [grid.PIRecord(id="pi1", pi_number="PI-A", report_id="RA"),
               grid.PIRecord(id="pi2", pi_number="PI-B", report_id="RB"),
               grid.PIRecord(id="pi3", pi_number="PI-C", report_id="RC")]
    log = ExecutionLog(mode="manual", root=exec_root)
    job = {"mode": "manual", "submitted_by": "zobayer", "selected_pis": ["pi1", "pi3"]}

    worker._background_http_capture(job, log, _settings(), cap_dir, _fake_grid(records))

    # only the selected PIs were fetched, named by their capture index
    assert os.path.exists(os.path.join(cap_dir, "pi1_erp.pdf"))
    assert os.path.exists(os.path.join(cap_dir, "pi3_erp.pdf"))
    assert not os.path.exists(os.path.join(cap_dir, "pi2_erp.pdf"))
    # real events were emitted (not simulated)
    evs = read_events(log.exec_id, root=exec_root)
    assert any("Background HTTP capture done" in e["message"] for e in evs)
    assert any(e["pi"] == "pi1" and e["level"] == "SUCCESS" for e in evs)


def test_background_http_capture_skips_record_without_report_id(tmp_path, monkeypatch):
    monkeypatch.setattr(httpcapture, "_default_opener",
                        lambda url, timeout: _Resp(b"%PDF ok"))
    cap_dir = str(tmp_path / "cap")
    exec_root = str(tmp_path / "exec")
    records = [grid.PIRecord(id="pi1", pi_number="PI-A", report_id=""),      # no report id -> skip
               grid.PIRecord(id="pi2", pi_number="PI-B", report_id="RB")]
    log = ExecutionLog(mode="manual", root=exec_root)
    job = {"mode": "manual", "selected_pis": "all"}

    worker._background_http_capture(job, log, _settings(), cap_dir, _fake_grid(records))

    assert not os.path.exists(os.path.join(cap_dir, "pi1_erp.pdf"))
    assert os.path.exists(os.path.join(cap_dir, "pi2_erp.pdf"))
    evs = read_events(log.exec_id, root=exec_root)
    assert any("no report id" in e["message"] and e["level"] == "WARNING" for e in evs)
    assert any("1 skipped" in e["message"] for e in evs)


def test_background_http_capture_fetches_attachment_when_templated(tmp_path, monkeypatch):
    monkeypatch.setattr(httpcapture, "_default_opener",
                        lambda url, timeout: _Resp(b"%PDF both"))
    cap_dir = str(tmp_path / "cap")
    exec_root = str(tmp_path / "exec")
    settings = _settings()
    settings["erp"]["attachment_url_template"] = "http://h/doc?id={pi_id}"
    records = [grid.PIRecord(id="pi1", pi_number="PI-A", report_id="RA")]
    log = ExecutionLog(mode="manual", root=exec_root)
    job = {"mode": "manual", "selected_pis": "all"}

    worker._background_http_capture(job, log, settings, cap_dir, _fake_grid(records))

    assert os.path.exists(os.path.join(cap_dir, "pi1_erp.pdf"))
    assert os.path.exists(os.path.join(cap_dir, "pi1_attach.pdf"))
