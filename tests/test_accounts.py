"""Several admin accounts: signing in, managing them, and ending sessions."""
import glob
import hashlib
import json
import os

import pytest
import yaml

from piauto.web import accounts, server

OLD = {"username": "Boss", "salt": "abcd", "password_hash": hashlib.sha256(b"abcdold-secret").hexdigest(),
       "secret_key": "the-key", "must_change": False, "note": "kept"}
CHANGES = ["/api/accounts", "/api/accounts/reset", "/api/accounts/active", "/api/accounts/delete", "/api/account/password"]


def _client(name=None, password=None, code=200):
    c = server.app.test_client()
    if name:
        assert c.post("/login", json={"username": name, "password": password}).status_code == code
    return c


def _file():
    with open(accounts.ADMIN, encoding="utf-8") as f:
        return f.read()


@pytest.fixture
def old():
    with open(accounts.ADMIN, "w", encoding="utf-8") as f:
        yaml.safe_dump(OLD, f)


@pytest.fixture
def admin():
    return _client("admin", "admin")


def _add(admin, name="Rina", first="first-pw", own="rina-own"):
    """A second account that has already chosen its own password."""
    assert admin.post("/api/accounts", json={"username": name, "password": first}).status_code == 200
    c = _client(name, first)
    assert c.post("/api/account/password", json={"new_password": own}).status_code == 200
    return c


# --- the file of the first version -------------------------------------------------
def test_the_old_file_works_unchanged_until_an_account_changes(old):
    before = _file()
    c = _client("Boss", "old-secret")
    assert c.get("/api/status").status_code == 200 and _file() == before
    _client("Boss", "wrong", 401)


def test_the_old_file_is_backed_up_and_nothing_is_lost(old):
    before = _file()
    c = _client("Boss", "old-secret")
    assert c.post("/api/accounts", json={"username": "Rina", "password": "first-pw"}).status_code == 200
    backups = glob.glob(accounts.ADMIN + ".*.bak")
    assert len(backups) == 1
    with open(backups[0], encoding="utf-8") as f:
        assert f.read() == before
    data = yaml.safe_load(_file())
    assert data["secret_key"] == "the-key" and data["note"] == "kept"
    boss = data["accounts"][0]
    assert {k: boss[k] for k in ("username", "salt", "password_hash", "must_change")} == {
        k: OLD[k] for k in ("username", "salt", "password_hash", "must_change")}
    assert c.get("/api/status").status_code == 200              # still signed in
    _client("Boss", "old-secret")
    c.post("/api/accounts/delete", json={"username": "Rina"})
    assert len(glob.glob(accounts.ADMIN + ".*.bak")) == 1       # only the first rewrite needs one


def test_a_session_from_before_the_update_goes_on(old):
    c = server.app.test_client()
    with c.session_transaction() as s:
        s["user"] = "Boss"
    assert c.get("/api/status").status_code == 200


# --- signing in ----------------------------------------------------------------------
def test_every_account_signs_in_with_its_own_password(admin):
    _add(admin)
    _client("Rina", "rina-own")
    _client(" rINA ", "rina-own")
    _client("Rina", "admin", 401)
    _client("admin", "rina-own", 401)
    _client("Nobody", "x", 401)
    for bad in (None, 5, ["x"], {}):
        _client("Rina", bad, 401)


@pytest.mark.parametrize("how", ["new", "reset"])
def test_a_password_set_by_somebody_else_must_be_changed_first(admin, how):
    if how == "new":
        admin.post("/api/accounts", json={"username": "Rina", "password": "temp-pw"})
    else:
        _add(admin)
        assert admin.post("/api/accounts/reset", json={"username": "Rina", "password": "temp-pw"}).status_code == 200
    r = server.app.test_client().post("/login", json={"username": "Rina", "password": "temp-pw"})
    assert r.json["must_change"] is True
    c = _client("Rina", "temp-pw")
    assert c.get("/").headers["Location"] == "/password"
    assert "Choose a new password" in c.get("/password").text
    assert c.get("/api/accounts").status_code == 403
    assert c.post("/api/jobs", json={"selected_pis": ["1"]}).status_code == 403
    assert c.post("/api/account/password", json={"new_password": "temp-pw"}).status_code == 400
    assert c.post("/api/account/password", json={"new_password": "my-own-pw"}).status_code == 200
    assert c.get("/").status_code == 200 and c.get("/api/status").json["must_change_password"] is False
    _client("Rina", "temp-pw", 401)


# --- managing --------------------------------------------------------------------------
def test_usernames_are_unique_whatever_the_case(admin):
    _add(admin)
    for name in ("Rina", "RINA", " rina ", "ADMIN"):
        r = admin.post("/api/accounts", json={"username": name, "password": "good-pw"})
        assert r.status_code == 400 and "already" in r.json["error"]


@pytest.mark.parametrize("name,password", [("", "good-pw"), ("a", "good-pw"), ("a b", "good-pw"), ("<b>x</b>", "good-pw"),
                                           ("x" * 41, "good-pw"), (None, "good-pw"), (7, "good-pw"),
                                           ("good", "abc"), ("good", ""), ("good", None), ("good", 12345)])
def test_bad_names_and_passwords_are_refused(admin, name, password):
    before = _file()
    assert admin.post("/api/accounts", json={"username": name, "password": password}).status_code == 400
    assert _file() == before


def test_the_last_active_account_stays(admin):
    for path, body in (("delete", {}), ("active", {"active": False})):
        r = admin.post(f"/api/accounts/{path}", json={"username": "admin", **body})
        assert r.status_code == 400 and "last active" in r.json["error"]
    rina = _add(admin)
    assert rina.post("/api/accounts/active", json={"username": "admin", "active": False}).status_code == 200
    assert rina.post("/api/accounts/delete", json={"username": "Rina"}).status_code == 400      # admin is disabled
    assert rina.post("/api/accounts/delete", json={"username": "admin"}).status_code == 200     # a disabled one may go
    assert [a["username"] for a in rina.get("/api/accounts").json["accounts"]] == ["Rina"]


def test_an_unknown_account_is_an_error(admin):
    for path, body in (("delete", {}), ("active", {"active": False}), ("reset", {"password": "good-pw"})):
        assert admin.post(f"/api/accounts/{path}", json={"username": "Nobody", **body}).status_code == 400
    assert admin.post("/api/accounts/active", json={"username": "admin", "active": "no"}).status_code == 400


# --- sessions ------------------------------------------------------------------------------
@pytest.mark.parametrize("path,body", [("delete", {}), ("active", {"active": False}), ("reset", {"password": "temp-pw"})])
def test_open_sessions_end(admin, path, body):
    rina = _add(admin)
    assert rina.get("/api/status").status_code == 200
    assert admin.post(f"/api/accounts/{path}", json={"username": "Rina", **body}).status_code == 200
    assert rina.get("/api/status").status_code == 401 and rina.get("/").status_code == 302
    assert admin.get("/api/status").status_code == 200


def test_ended_sessions_do_not_come_back(admin):
    rina = _add(admin)
    admin.post("/api/accounts/active", json={"username": "Rina", "active": False})
    _client("Rina", "rina-own", 401)
    admin.post("/api/accounts/active", json={"username": "Rina", "active": True})
    assert rina.get("/api/status").status_code == 401
    rina = _client("Rina", "rina-own")
    admin.post("/api/accounts/delete", json={"username": "Rina"})
    _add(admin)                                                 # the same name again is another account
    assert rina.get("/api/status").status_code == 401


def test_a_new_own_password_ends_the_other_sessions_only(admin):
    here, there = _add(admin), _client("Rina", "rina-own")
    assert here.post("/api/account/password", json={"new_password": "another-pw"}).status_code == 200
    assert here.get("/api/status").status_code == 200 and there.get("/api/status").status_code == 401


def test_an_open_live_stream_ends_too(admin, monkeypatch):
    rina = _add(admin)
    monkeypatch.setattr(server.execlog, "read_meta", lambda i: {"state": "running"})
    monkeypatch.setattr(server.execlog, "read_events", lambda i, since_seq=0: [])
    stream = rina.get("/api/stream/exec-1").response
    assert b"running" in next(stream)
    admin.post("/api/accounts/active", json={"username": "Rina", "active": False})
    assert list(stream) == []


# --- who may ask, and how -----------------------------------------------------------------
def test_every_route_needs_a_login():
    c = server.app.test_client()
    assert c.get("/api/accounts").status_code == 401 and c.get("/password").status_code == 302
    assert all(c.post(p, json={}).status_code == 401 for p in CHANGES)


def test_changes_only_by_post_and_json(admin):
    _add(admin)
    before = _file()
    for p in CHANGES:
        if p != "/api/accounts":
            assert admin.get(p).status_code == 405
        # what a form or a script on another site can send with the user's cookie
        for kind in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            sent = admin.post(p, data='{"username": "Rina", "password": "good-pw", "new_password": "good-pw", "active": false}',
                              content_type=kind)
            assert sent.status_code == 415
        assert admin.post(p, json=["x"]).status_code == 400
    assert admin.options("/api/accounts/delete").headers.get("Access-Control-Allow-Origin") is None
    assert _file() == before


# --- what is written down ---------------------------------------------------------------------
def test_changes_are_recorded_and_no_password_is_ever_shown(admin):
    _add(admin, first="Secret-one", own="Secret-two")
    admin.post("/api/accounts/reset", json={"username": "rina", "password": "Secret-three"})
    admin.post("/api/accounts/active", json={"username": "Rina", "active": False})
    admin.post("/api/accounts/active", json={"username": "Rina", "active": True})
    r = admin.post("/api/accounts/delete", json={"username": "Rina"})
    with open(accounts.LOG, encoding="utf-8") as f:
        log = f.read()
    rows = [json.loads(line) for line in log.splitlines()]
    assert [(x["by"], x["action"], x["username"]) for x in rows] == [
        ("admin", "created", "Rina"), ("Rina", "password changed", "Rina"), ("admin", "password reset", "Rina"),
        ("admin", "disabled", "Rina"), ("admin", "enabled", "Rina"), ("admin", "deleted", "Rina")]
    assert all(set(x) == {"ts", "by", "action", "username"} and x["ts"] for x in rows)
    assert r.json["changes"] == rows[::-1]
    _add(admin, first="Secret-one", own="Secret-two")
    seen = admin.get("/api/accounts").text
    stored = yaml.safe_load(_file())["accounts"]
    assert "Secret" not in log + _file() + seen
    for a in stored:
        assert a["password_hash"] not in seen and (not a["session"] or a["session"] not in seen)
    assert stored[1]["password_hash"].startswith("scrypt:")


def test_runs_carry_the_name_of_who_started_them(admin, monkeypatch):
    _add(admin)
    rina, by = _client("RINA", "rina-own"), []
    monkeypatch.setattr(server.wk, "active_ids", lambda: set())
    monkeypatch.setattr(server, "_refresh_worker", lambda: False)
    monkeypatch.setattr(server, "_kick_worker", lambda *a: "test")
    monkeypatch.setattr(server.cs, "get_settings", lambda: {})
    monkeypatch.setattr(server.wk, "enqueue_job", lambda *a, **k: by.append(k["by"]) or {"job_id": "x"})
    for c in (rina, admin):
        assert c.post("/api/jobs", json={"selected_pis": ["1"]}).status_code == 200
    assert by == ["Rina", "admin"]
    rina.post("/api/actions/switch", json={"enabled": True})
    with open(server.actions.LOG, encoding="utf-8") as f:
        assert json.loads(f.read().splitlines()[-1])["by"] == "Rina"


def test_the_page_offers_the_accounts_and_both_themes(admin):
    page = admin.get("/").text
    assert 'id="accRows"' in page and "data-theme=light" in page and 'id="themeBtn"' in page
    assert 'id="themeBtn"' in server.app.test_client().get("/login").text


def test_backups_can_never_be_committed():
    with open(os.path.join(server.cs.ROOT, ".gitignore"), encoding="utf-8") as f:
        assert "config/admin.yaml*" in f.read().split()
