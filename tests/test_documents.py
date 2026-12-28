"""Downloaded Previews and attachments are deleted after 7 days, and nothing else."""
import json
import os
import time
from datetime import datetime, timedelta

import pytest

from piauto import actions, documents

DAY = 86400


@pytest.fixture
def box(tmp_path, monkeypatch):
    folder = tmp_path / "erp_capture"
    folder.mkdir()
    monkeypatch.setattr(documents, "FOLDER", str(folder))
    monkeypatch.setattr(documents, "LOG", str(tmp_path / "deleted.jsonl"))
    monkeypatch.setattr(documents.wk, "worker_status", lambda: {"state": "idle"})

    def put(name, days):
        (folder / name).write_bytes(b"x")
        t = time.time() - days * DAY
        os.utime(folder / name, (t, t))
    box = type("Box", (), {})()
    box.put, box.left, box.log = put, lambda: sorted(os.listdir(folder)), tmp_path / "deleted.jsonl"
    return box


def test_only_documents_of_seven_days_and_older_are_deleted(box):
    for name in ("A1.pdf", "A1 (2).xls", "A1 (3).DOCX", "A2.jpg", "__att_9.download"):
        box.put(name, 7.01)
    box.put("B1.pdf", 6.99)
    box.put("B1 (2).pdf", 0)
    assert documents.delete_old() == 5
    assert box.left() == ["B1 (2).pdf", "B1.pdf"]
    rows = [json.loads(line) for line in box.log.read_text(encoding="utf-8").splitlines()]
    assert {r["file"] for r in rows} == {"A1.pdf", "A1 (2).xls", "A1 (3).DOCX", "A2.jpg", "__att_9.download"}
    assert all(r["ts"] and r["saved"] for r in rows)
    assert documents.delete_old() == 0


def test_the_programs_own_files_and_the_register_lists_stay(box):
    own = ["_ppino_capture.jsonl", "_preview_urls.log", "manifest.json", "pi_register_export.xlsx", "pi_register_upload.xlsx"]
    for name in own:
        box.put(name, 90)
    os.mkdir(os.path.join(documents.FOLDER, "folder.pdf"))
    assert documents.delete_old() == 0 and box.left() == sorted(own + ["folder.pdf"])


def test_nothing_is_deleted_during_a_run(box, monkeypatch):
    box.put("A.pdf", 30)
    monkeypatch.setattr(documents.wk, "worker_status", lambda: {"state": "busy"})
    assert documents.delete_old() == 0 and box.left() == ["A.pdf"]


def test_a_file_in_use_is_left_for_the_next_time(box, monkeypatch):
    box.put("A.pdf", 30)
    box.put("B.pdf", 30)
    real = os.remove

    def remove(path):
        if path.endswith("A.pdf"):
            raise PermissionError("in use")
        real(path)
    monkeypatch.setattr(documents.os, "remove", remove)
    assert documents.delete_old() == 1 and box.left() == ["A.pdf"]
    monkeypatch.setattr(documents.os, "remove", real)
    assert documents.delete_old() == 1 and box.left() == []


def test_a_missing_folder_is_no_error(box, monkeypatch, tmp_path):
    monkeypatch.setattr(documents, "FOLDER", str(tmp_path / "none"))
    assert documents.delete_old() == 0


def test_an_old_result_never_uses_a_newer_document_with_the_same_name(box):
    box.put("A.pdf", 1)
    p = {"stages": {"preview_opened": {"message": "Saved as A.pdf"}}}
    done = lambda days: (datetime.now() - timedelta(days=days)).isoformat(timespec="milliseconds")
    assert actions._saved({**p, "finished": done(9)}, "preview", documents.FOLDER) == ""
    assert actions._saved({**p, "finished": done(0.5)}, "preview", documents.FOLDER).endswith("A.pdf")
    assert actions._saved(p, "preview", documents.FOLDER).endswith("A.pdf")


def test_a_deleted_document_means_no_erp_action(box):
    p = {"pi_number": "A", "finished": datetime.now().isoformat(),
         "stages": {f"{s}_opened": {"message": f"Saved as {s}.pdf"} for s in ("preview", "attachment")}}
    assert actions.recheck(p, {"action": actions.PASS, "remark": ""}, documents.FOLDER) == actions.NOT_FOUND
