"""Every Preview and attachment is stored with its PI and check, unchanged, and can be opened again."""
import os
import sqlite3
import time
from contextlib import closing

import pytest

from piauto import documents, filestore, worker
from test_actions import LIVE, erp, user                        # noqa: F401 - fixtures
from test_auto_actions import ALSO, BAD, GOOD, _client, bot     # noqa: F401


@pytest.fixture
def paper(tmp_path):
    def make(name, content=b"%PDF one"):
        (tmp_path / name).write_bytes(content)
        return str(tmp_path / name)
    return make


def test_a_file_comes_back_exactly_as_it_was(paper):
    raw = bytes(range(256)) * 700
    filestore.store("PI-1/26", "preview", paper("PI-1-26.pdf", raw), exec_id="e1", index=0)
    assert filestore.read("e1", 0, "preview") == ("PI-1-26.pdf", raw)
    assert filestore.read("e1", 0, "attachment") is None and filestore.read("e1", 1, "preview") is None


def test_documents_are_found_by_pi_and_every_check_keeps_its_own(paper):
    a, b = paper("A.pdf"), paper("A (2).pdf", b"%PDF two")
    filestore.store("PI-1/26", "preview", a, exec_id="e1", index=0)
    filestore.store("PI-1/26", "preview", b, exec_id="e1", index=0, attempt=2)
    filestore.store("PI-1/26", "preview", a, exec_id="e2", index=3)
    filestore.store("PI-2/26", "preview", a, exec_id="e2", index=4)
    assert [(d["exec_id"], d["attempt"], d["name"]) for d in filestore.find("pi-1/26")] == [("e2", 1, "A.pdf"), ("e1", 2, "A (2).pdf"), ("e1", 1, "A.pdf")]
    assert filestore.read("e1", 0, "preview")[1] == b"%PDF two" and filestore.read("e1", 0, "preview", 1)[1] == b"%PDF one"
    with closing(sqlite3.connect(filestore.DB)) as c:
        assert c.execute("SELECT count(*) FROM files").fetchone()[0] == 2           # the same file is kept once
    assert filestore.find() == [] and filestore.find("") == []


def test_an_empty_or_missing_file_is_not_stored(paper):
    for path in (paper("E.pdf", b""), "missing.pdf"):
        with pytest.raises((ValueError, OSError)):
            filestore.store("X-1234", "preview", path, exec_id="e", index=0)
    with pytest.raises(ValueError):
        filestore.store("X-1234", "other", paper("A.pdf"), exec_id="e", index=0)


def test_a_damaged_file_is_never_handed_out(paper):
    filestore.store("X-1234", "preview", paper("A.pdf"), exec_id="e", index=0)
    with closing(sqlite3.connect(filestore.DB)) as c, c:
        c.execute("UPDATE files SET content = ?", (b"changed",))
    with pytest.raises(OSError):
        filestore.read("e", 0, "preview")


def test_a_run_stores_both_documents_of_every_pi(bot):
    m = bot.run(GOOD, BAD)
    c = _client()
    for i, p in enumerate(m["pis"]):
        assert set(p["documents"]) == {"preview", "attachment"}
        for side in filestore.SIDES:
            r = c.get(f"/api/executions/{bot.exec_id}/pi/{i}/document/{side}")
            with open(os.path.join(worker.CAP_DIR, p["documents"][side]), "rb") as f:
                assert r.status_code == 200 and r.data == f.read()
            assert r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.headers["Content-Disposition"].startswith("attachment") is not p["documents"][side].lower().endswith(".pdf")
    found = c.get("/api/documents?pi_number=" + GOOD).json["documents"]
    assert [d["side"] for d in found] == ["attachment", "preview"] and all(d["pi_number"] == GOOD for d in found)
    assert c.get(found[0]["address"]).data == filestore.read(bot.exec_id, 0, "attachment")[1]
    row = next(r for r in c.get("/api/dashboard").json["records"] if r["pi_number"] == GOOD)
    assert row["documents"] == m["pis"][0]["documents"] and row["check"] == 1


def test_they_outlive_the_working_copies(bot, monkeypatch):
    bot.run(GOOD)
    monkeypatch.setattr(documents, "FOLDER", worker.CAP_DIR)
    monkeypatch.setattr(documents, "LOG", os.path.join(worker.CAP_DIR, "..", "deleted.jsonl"))
    assert documents.delete_old(now=time.time() + 8 * 86400) == 2
    assert _client().get(f"/api/executions/{bot.exec_id}/pi/0/document/preview").status_code == 200


def test_a_retry_keeps_the_documents_of_the_first_check(bot, monkeypatch):
    from piauto import livecheck
    real, n = livecheck.check_pair, []

    def crash_once(*a, **k):
        n.append(1)
        if len(n) == 1:
            raise RuntimeError("broken")
        return real(*a, **k)
    monkeypatch.setattr(livecheck, "check_pair", crash_once)
    m = bot.run(GOOD)
    assert bot.status() == ["matched"] and m["pis"][0]["history"][0]["documents"] == m["pis"][0]["documents"]
    assert sorted({d["attempt"] for d in filestore.find(GOOD)}) == [1, 2]


def test_a_storage_problem_never_changes_the_result(bot, monkeypatch):
    monkeypatch.setattr(filestore, "store", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    m = bot.run(GOOD, BAD)
    assert bot.status() == ["matched", "mismatched"] and "documents" not in m["pis"][0]


def test_only_for_signed_in_users_and_only_real_documents(bot):
    from piauto.web import server
    bot.run(GOOD)
    at = f"/api/executions/{bot.exec_id}/pi/0/document/"
    out = server.app.test_client()
    assert out.get(at + "preview").status_code == 401 and out.get("/api/documents?pi_number=" + GOOD).status_code == 401
    c = _client()
    for bad in (at + "other", at + "preview?attempt=9", f"/api/executions/{bot.exec_id}/pi/7/document/preview", "/api/executions/..%5C/pi/0/document/preview"):
        assert c.get(bad).status_code == 404
    assert c.get(at + "preview?attempt=x").status_code == 400
