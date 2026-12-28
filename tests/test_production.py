"""Production mode: no demo data, no simulated run; and the protection of every request."""
import pytest

from piauto.web import accounts, server


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(server, "_failed", {})
    c = server.app.test_client()
    assert c.post("/login", json={"username": "admin", "password": "admin"}).status_code == 200
    return c


@pytest.fixture
def live(client, monkeypatch):
    """Signed in to a production panel whose settings say that no live ERP is selected."""
    assert client.post("/api/account/password", json={"new_password": "own-password"}).status_code == 200
    monkeypatch.setenv("PIAUTO_PRODUCTION", "1")
    monkeypatch.setattr(server.cs, "get_settings", lambda: {"run": {"erp_driver": "fixture"}})
    monkeypatch.setattr(server.wk, "active_ids", lambda: set())
    monkeypatch.setattr(server, "_refresh_worker", lambda: False)

    def never(*a, **k):
        raise AssertionError("a job was queued")
    monkeypatch.setattr(server.wk, "enqueue_job", never)
    return client


def test_the_demo_does_not_exist_in_production(live):
    assert live.post("/api/run", json={}).status_code == 404
    assert live.get("/api/register").status_code == 404 and live.post("/api/register", json=[]).status_code == 404
    assert live.post("/api/erp/autorun", json={"simulate": True}).status_code == 404
    for strategy in ("fixture", "captured"):
        assert live.post("/api/pis/fetch", json={"strategy": strategy}).status_code == 409
    page = live.get("/").text
    assert '<details class="adv" hidden>' in page and "loadSuppliers(); loadSettings();" in page


def test_no_simulated_run_in_production(live, monkeypatch):
    for body in ({"selected_pis": ["1"]}, {"selected_pis": ["1"], "simulate": True}):
        r = live.post("/api/jobs", json=body)
        assert r.status_code == 409 and "Nothing was started" in r.json["error"]
    monkeypatch.setattr(server.execlog, "read_meta", lambda i: {"simulate": True, "pis": [{"pi_number": "A", "status": "failed"}]})
    monkeypatch.setattr(server.execlog, "retryable", lambda row: True)
    monkeypatch.setattr(server.wk, "retry_pending", lambda pi: False)
    assert live.post("/api/pis/retry", json={"exec_id": "e", "index": 0}).status_code == 409
    assert live.post("/api/jobs/control", json={"command": "rerun", "exec_id": "e"}).status_code == 409


def test_the_demo_cannot_be_switched_on_in_production(live, monkeypatch):
    saved = []
    monkeypatch.setattr(server.cs, "get_settings", lambda: {"run": {"erp_driver": "desktop"}})
    monkeypatch.setattr(server.cs, "save_settings", saved.append)
    r = live.post("/api/config/settings", json={"run": {"erp_driver": "fixture", "submitted_by": "x"}, "erp": {"url": "u"}})
    assert r.status_code == 200 and saved == [{"run": {"erp_driver": "desktop", "submitted_by": "x"}, "erp": {"url": "u"}}]


def test_the_first_password_has_to_go_in_production_only(client, monkeypatch):
    assert client.get("/api/status").status_code == 200
    monkeypatch.setenv("PIAUTO_PRODUCTION", "1")
    assert client.get("/api/status").status_code == 403 and client.get("/").headers["Location"] == "/password"
    assert "still has its first password" in client.get("/password").text
    assert "Default admin" not in server.app.test_client().get("/login").text
    assert client.post("/api/account/password", json={"new_password": "own-password"}).status_code == 200
    assert client.get("/").status_code == 200


# --- every request ------------------------------------------------------------------
@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": "http://localhost:3300"},
                                     {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}])
def test_changes_from_another_site_are_refused(client, headers):
    before = accounts.overview()
    for path in ("/api/jobs", "/api/actions/switch", "/api/accounts", "/api/pis/import", "/login"):
        assert client.post(path, json={}, headers=headers).status_code == 403
    assert accounts.overview() == before and client.get("/api/status", headers=headers).status_code == 200


def test_changes_from_the_panel_itself_are_accepted(client):
    for headers in ({"Origin": "http://localhost"}, {"Sec-Fetch-Site": "same-origin"}, {}):
        name = f"user{len(accounts.overview())}"
        assert client.post("/api/accounts", json={"username": name, "password": "good-pw"}, headers=headers).status_code == 200


@pytest.mark.parametrize("target,goes", [("/api/report", "/api/report"), ("https://evil.example", "/"), ("//evil.example", "/"),
                                         ("/\\evil.example", "/"), ("javascript:alert(1)", "/"), ("/\t/evil.example", "/")])
def test_signing_in_never_leads_to_another_site(target, goes):
    c = server.app.test_client()
    r = c.post("/login", query_string={"next": target}, data={"username": "admin", "password": "admin"})
    assert r.status_code == 302 and r.headers["Location"] == goes


def test_guessing_passwords_is_stopped_for_a_while(monkeypatch):
    monkeypatch.setattr(server, "_failed", {})
    c = server.app.test_client()
    say = lambda p, **k: c.post("/login", json={"username": "admin", "password": p}, **k).status_code
    assert [say("wrong") for _ in range(server.FAILS)] == [401] * server.FAILS
    assert say("admin") == 429
    assert say("admin", environ_base={"REMOTE_ADDR": "10.0.0.9"}) == 200            # others are not locked out
    monkeypatch.setattr(server, "_failed", {a: [t - server.FAIL_SECONDS - 1 for t in x] for a, x in server._failed.items()})
    assert say("admin") == 200


def test_the_cookie_is_its_own_and_safe_over_https():
    for base, secure in (("https://panel", True), ("http://panel", False)):
        r = server.app.test_client().post("/login", json={"username": "admin", "password": "admin"}, base_url=base)
        cookie = r.headers["Set-Cookie"]
        assert cookie.startswith("piauto_session=") and "HttpOnly" in cookie and "SameSite=Lax" in cookie
        assert ("Secure" in cookie) is secure
        assert r.headers["X-Frame-Options"] == "SAMEORIGIN" and r.headers["X-Content-Type-Options"] == "nosniff"


def test_the_production_web_server(monkeypatch):
    """The real waitress on a free port: live progress arrives, and every user has an address of their own."""
    import json
    import socket
    import threading
    import time
    import urllib.request

    from piauto import documents
    monkeypatch.setenv("PIAUTO_PRODUCTION", "1")
    monkeypatch.setattr(documents, "start", lambda: None)
    monkeypatch.setattr(server.wk, "clear_interrupted", lambda **k: 0)
    monkeypatch.setattr(server, "_failed", {})
    state = {"state": "running"}
    monkeypatch.setattr(server.execlog, "read_meta", lambda i: dict(state))
    monkeypatch.setattr(server.execlog, "read_events", lambda i, since_seq=0: [])
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    threading.Thread(target=server.main, args=(["--port", str(port)],), daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    def ask(path, body=None, cookie="", user="10.0.0.1"):
        r = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "Cookie": cookie, "X-Forwarded-For": user, "X-Forwarded-Proto": "http"})
        try:
            return urllib.request.urlopen(r, timeout=20)
        except urllib.error.HTTPError as e:
            return e
    for _ in range(100):
        try:
            assert json.load(ask("/healthz")) == {"app": "piauto", "ok": True}
            break
        except urllib.error.URLError:
            time.sleep(0.1)
    accounts.change_own_password("admin", "own-password")
    cookie = ask("/login", {"username": "admin", "password": "own-password"}).headers["Set-Cookie"].split(";")[0]
    live = ask("/api/stream/exec-1", cookie=cookie)
    assert live.status == 200 and b"meta" in live.readline() and b"running" in live.readline()
    state["state"] = "done"
    assert b"event: end" in live.read()
    assert [ask("/login", {"username": "x", "password": "y"}, user="10.0.0.2").status for _ in range(server.FAILS + 1)][-1] == 429
    assert ask("/login", {"username": "x", "password": "y"}, user="10.0.0.3").status == 401
