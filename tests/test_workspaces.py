"""Roles, and workspaces that are separate: the central panel and the PCs of two Admins as programs of their own."""
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import types
from datetime import datetime, timedelta

import pytest
import yaml

from piauto import desktop, station
from piauto.web import accounts, link, server

ROOT = server.cs.ROOT


def _client(name=None, password=None):
    c = server.app.test_client()
    if name:
        assert c.post("/login", json={"username": name, "password": password}).status_code == 200
    return c


@pytest.fixture
def boss():
    link._stations.clear()
    return _client("admin", "admin")


@pytest.fixture
def add(boss):
    def make(name):
        assert boss.post("/api/accounts", json={"username": name, "password": "first-pw"}).status_code == 200
        c = _client(name, "first-pw")
        assert c.post("/api/account/password", json={"new_password": name + "-own"}).status_code == 200
        return c
    return make


# --- roles, whatever the page offers -------------------------------------------------------------------
def test_an_admin_can_create_approve_and_change_no_account(boss, add):
    zed = add("Zed")
    add("Amy")
    before = accounts._load()["accounts"]
    for path, body in (("", {"username": "New", "password": "good-pw"}), ("", {"username": "New", "password": "good-pw", "role": "super_admin"}),
                       ("/reset", {"username": "Amy", "password": "good-pw"}), ("/reset", {"username": "admin", "password": "good-pw"}),
                       ("/active", {"username": "Amy", "active": False}), ("/active", {"username": "admin", "active": False}),
                       ("/delete", {"username": "Amy"}), ("/delete", {"username": "admin"}), ("/refuse", {"username": "Amy"}),
                       ("/unpair", {"username": "Amy"})):
        r = zed.post("/api/accounts" + path, json=body)
        assert r.status_code == 403 and "Super Admin" in r.json["error"], (path, r.json)
    assert accounts._load()["accounts"] == before
    seen = zed.get("/api/accounts").json
    assert [a["username"] for a in seen["accounts"]] == ["Zed"] and "Amy" not in json.dumps(seen)       # not even the names


def test_the_rule_is_in_the_accounts_themselves(boss, add):
    add("Zed")
    for by in ("Zed", "nobody", "", None):
        for change in (lambda: accounts.create("New", "good-pw", by), lambda: accounts.set_active("Zed", False, by),
                       lambda: accounts.delete("Zed", by), lambda: accounts.reset_password("Zed", "good-pw", by)):
            with pytest.raises(accounts.NotAllowed):
                change()


def test_nobody_creates_a_second_super_admin(boss):
    for role in ("super_admin", "Super_Admin", "root", None, ["admin"]):
        assert boss.post("/api/accounts", json={"username": "New", "password": "good-pw", "role": role}).status_code == 403
    assert boss.post("/api/accounts", json={"username": "New", "password": "good-pw", "role": "admin"}).status_code == 200
    data = accounts._load()
    data["accounts"][1]["role"] = "super_admin"                          # even a file that says so
    accounts._save(data)
    assert [a["role"] for a in accounts._load()["accounts"]] == ["super_admin", "admin"]


def test_accounts_from_before_belong_to_the_first(boss):
    data = accounts._load()
    data["accounts"] += [{"username": "Old", "password_hash": "x", "active": True, "session": "s"}]
    for a in data["accounts"]:
        a.pop("role", 0), a.pop("owner", 0)
    accounts._save(data)
    assert [(a["username"], a["role"], a["owner"]) for a in accounts.overview()] == [("admin", "super_admin", ""), ("Old", "admin", "admin")]


def test_an_asked_for_account_exists_only_when_approved(boss, add):
    zed = add("Zed")
    assert zed.post("/api/accounts/request", json={"username": "Tom"}).json["requests"][0]["by"] == "Zed"
    assert zed.post("/api/accounts/request", json={"username": "TOM"}).status_code == 400
    assert zed.post("/api/accounts/request", json={"username": "admin"}).status_code == 400
    assert accounts.sign_in("Tom", "") is None and [q["username"] for q in boss.get("/api/accounts").json["requests"]] == ["Tom"]
    assert add("Amy").get("/api/accounts").json["requests"] == []
    r = boss.post("/api/accounts", json={"username": "Tom", "password": "first-pw"}).json
    assert r["requests"] == [] and r["changes"][0]["action"] == "approved" and r["accounts"][-1]["owner"] == "admin"
    zed.post("/api/accounts/request", json={"username": "Bob"})
    assert boss.post("/api/accounts/refuse", json={"username": "Bob"}).json["requests"] == [] and accounts.role("Bob") == ""


# --- nothing of this PC for an Admin ---------------------------------------------------------------------
def _routes():
    for rule in server.app.url_map.iter_rules():
        if rule.endpoint not in server.CENTRAL | server.INNER:
            path = re.sub(r"<int:\w+>", "0", rule.rule)
            path = re.sub(r"<\w+>", "exec-1", path)
            for m in rule.methods - {"HEAD", "OPTIONS"}:
                yield m, path


def test_no_route_gives_an_admin_the_data_of_this_pc(boss, add, monkeypatch):
    zed, routes = add("Zed"), sorted(set(_routes()))
    assert len(routes) > 45
    for name, view in list(server.app.view_functions.items()):
        if name not in server.CENTRAL:
            monkeypatch.setitem(server.app.view_functions, name, lambda **k: pytest.fail("reached the workspace on this PC"))
    for m, path in routes:
        r = zed.open(path, method=m, json={} if m == "POST" else None)
        assert r.status_code == 503 and "not connected" in r.json["error"], (m, path, r.status_code)
    page = zed.get("/").text
    assert "Connect your automation PC" in page and "Setup.cmd" in page


def test_on_the_server_nobody_reaches_a_workspace_there(boss, add, monkeypatch):
    """Not the Super Admin either: the server passes everything on to a connected PC."""
    monkeypatch.setenv("PIAUTO_HUB", "1")
    for name in list(server.app.view_functions):
        if name not in server.CENTRAL:
            monkeypatch.setitem(server.app.view_functions, name, lambda **k: pytest.fail("reached a workspace on the server"))
    nobody = server.app.test_client()
    for rule in server.app.url_map.iter_rules():
        if rule.endpoint in server.INNER:                                  # asked by the panel itself only, for nobody else
            assert boss.open(rule.rule, method="GET" if "GET" in rule.methods else "POST", json={}).status_code == 404
    for m, path in sorted(set(_routes())):
        r = boss.open(path, method=m, json={} if m == "POST" else None)
        assert r.status_code == 503 and "not connected" in r.json["error"], (m, path, r.status_code)
    assert boss.get("/api/workspace").json == {"workspace": "admin", "viewing": False, "online": False}
    me = boss.get("/api/accounts").json["accounts"][0]
    assert (me["pc"], me["online"], me["outdated"]) == ("", False, False)
    code = boss.post("/api/accounts/pair", json={}).json["code"]
    token = nobody.post("/station/pair", json={"code": code, "account": "admin", "pc": "BOSS-PC"}).json["token"]
    assert accounts.of_station(token) == "admin" and boss.get("/api/accounts").json["accounts"][0]["pc"] == "BOSS-PC"
    monkeypatch.delenv("PIAUTO_HUB")                                        # back on a PC: the Super Admin's workspace is here
    assert accounts.of_station(token) == "" and boss.post("/api/accounts/pair", json={}).status_code == 400


def test_on_the_server_there_is_no_first_password(monkeypatch):
    monkeypatch.setenv("PIAUTO_HUB", "1")
    with pytest.raises(RuntimeError):
        accounts.sign_in("admin", "admin")
    assert not os.path.exists(accounts.ADMIN)


def test_a_route_that_is_new_is_not_central_by_accident():
    """Whoever adds a route has to decide. Central ones show no workspace data."""
    central = {r.endpoint for r in server.app.url_map.iter_rules()} & server.CENTRAL
    assert central == server.CENTRAL


def test_only_the_super_admin_looks_into_another_workspace(boss, add):
    zed = add("Zed")
    add("Amy")
    assert zed.post("/api/workspace", json={"username": "Amy"}).status_code == 403
    with zed.session_transaction() as s:
        s["view"] = "Amy"
    assert zed.get("/api/workspace").json["workspace"] == "Zed"
    assert boss.post("/api/workspace", json={"username": "Nobody"}).status_code == 404
    assert boss.post("/api/workspace", json={"username": "Amy"}).json["viewing"] is True
    assert boss.get("/api/status").status_code == 503                    # Amy's, which is offline, and never the own instead
    boss.post("/api/accounts/delete", json={"username": "Amy"})
    assert boss.get("/api/workspace").json["workspace"] == "admin"


# --- the PC of an Admin ------------------------------------------------------------------------------------
def _pair(c, name, pc="PC-1"):
    code = c.post("/api/accounts/pair", json={}).json["code"]
    return server.app.test_client().post("/station/pair", json={"code": code, "account": name, "pc": pc})


def test_a_code_works_once_for_its_own_account_and_not_for_ever(boss, add):
    zed, pc = add("Zed"), server.app.test_client()
    add("Amy")
    code = zed.post("/api/accounts/pair", json={}).json["code"]
    assert code not in open(accounts.ADMIN, encoding="utf-8").read()
    for bad in ({"code": code, "account": "Amy"}, {"code": code}, {"code": "", "account": "Zed"}, {"code": None, "account": "Zed"}, {"code": code[:-1], "account": "Zed"}):
        assert pc.post("/station/pair", json=bad).status_code == 400
    r = pc.post("/station/pair", json={"code": f"{code[:5]}-{code[5:].lower()}", "account": "zed", "pc": "PC <b>1"})
    assert r.status_code == 200 and r.json["account"] == "Zed" and accounts.of_station(r.json["token"]) == "Zed"
    assert r.json["token"] not in open(accounts.ADMIN, encoding="utf-8").read() and server._linked_pc("Zed") == "PCb1"
    assert pc.post("/station/pair", json={"code": code, "account": "Zed"}).status_code == 400
    code = zed.post("/api/accounts/pair", json={}).json["code"]
    data = accounts._load()
    accounts._find(data, "Zed")["pair"]["until"] = (datetime.now() - timedelta(seconds=1)).isoformat()
    accounts._save(data)
    assert pc.post("/station/pair", json={"code": code, "account": "Zed"}).status_code == 400
    assert boss.post("/api/accounts/pair", json={}).status_code == 400


def test_codes_cannot_be_guessed(boss, add):
    add("Zed").post("/api/accounts/pair", json={})
    server._failed.clear()
    pc = server.app.test_client()
    codes = [pc.post("/station/pair", json={"code": f"AAAAA{i:05}", "account": "Zed"}).status_code for i in range(12)]
    server._failed.clear()
    assert codes == [400] * 10 + [429] * 2


def test_a_token_ends_with_the_account_the_pc_or_a_new_pc(boss, add):
    zed = add("Zed")
    ask = lambda t: server.app.test_client().post("/station/reply/x?seq=0", headers={"Authorization": f"Bearer {t}"}).status_code
    first = _pair(zed, "Zed").json["token"]
    assert ask(first) == 400 and ask("x") == ask("") == 401               # known, but not an answer; unknown
    second = _pair(zed, "Zed", "PC-2").json["token"]
    assert ask(first) == 401 and ask(second) == 400
    boss.post("/api/accounts/active", json={"username": "Zed", "active": False})
    assert ask(second) == 401
    boss.post("/api/accounts/active", json={"username": "Zed", "active": True})
    assert ask(second) == 400
    boss.post("/api/accounts/unpair", json={"username": "Zed"})
    assert ask(second) == 401


def _answer(name, status, kind, body, head=None):
    """Plays the PC: takes the next request and answers it."""
    def go():
        for _ in range(50):
            for item in link.pull(name, {"version": "x"}, wait=0.2):
                got.append(item)
                link.push(name, item["id"], 0, (status, {"Content-Type": kind, "Set-Cookie": "piauto_session=evil", **(head or {})}), body, True)
                return
    got = []
    link.pull(name, {"version": "x"}, wait=0)
    threading.Thread(target=go, daemon=True).start()
    return got


EVIL = """<img src=x onerror=alert(1)>'"`\\&#39;&quot;&lt;"""


def test_what_another_pc_sends_never_works_as_a_program_here(boss, add):
    add("Zed")
    boss.post("/api/workspace", json={"username": "Zed"})
    data = {"records": [{"id": EVIL, "report": " java\nscript:alert(1)", "a&b": "A&E-BD-S0721287", "n": 5, EVIL: None}]}
    _answer("Zed", 200, "application/json", json.dumps(data).encode())
    r = boss.get("/api/pis/list")
    row = r.json["records"][0]
    assert r.status_code == 200 and "evil" not in str(r.headers) and row["a&b"] == "A&E-BD-S0721287" and row["n"] == 5 and row["report"] == ""
    assert not re.search(r"""[<>'"`\\]|&(#|quot|lt)""", row["id"] + "".join(row))
    for kind in ("text/html", "image/svg+xml", "application/pdf", ""):
        _answer("Zed", 200, kind, b"<script>alert(1)</script>")
        r = boss.get("/api/report")
        assert r.headers["Content-Security-Policy"].startswith("sandbox; default-src 'none'") and "svg" not in r.headers["Content-Type"]
        assert r.headers["X-Content-Type-Options"] == "nosniff"
    ev = "event: meta\ndata: " + json.dumps({"message": EVIL}) + "\n\nevent: evil\ndata: {}\n\n: waiting\n\n"
    _answer("Zed", 200, "text/event-stream", ev.encode())
    text = boss.get("/api/stream/exec-1").text
    assert "event: meta" in text and "evil" not in text and "<img" not in text and ": waiting" in text


def test_viewing_changes_nothing_but_a_stop(boss, add):
    add("Zed")
    link.pull("Zed", {}, wait=0)
    boss.post("/api/workspace", json={"username": "Zed"})
    for m, path in sorted(set(_routes())):
        if m == "POST":
            r = boss.post(path, json={"command": "pause"})
            assert r.status_code == 403 and "Only Zed can change" in r.json["error"], path
    got = _answer("Zed", 200, "application/json", b'{"ok": true}')
    assert boss.post("/api/jobs/control", json={"command": "stop"}).json == {"ok": True}
    assert got[0]["path"] == "/api/jobs/control" and got[0]["user"] == "admin"


def test_a_page_of_one_workspace_cannot_change_another(boss, add):
    """Two tabs: this one still shows Zed's list while the session went back to the own workspace."""
    r = boss.post("/api/jobs", json={"selected_pis": ["pi1"]}, headers={"X-Workspace": "Zed"})
    assert r.status_code == 409 and "another workspace" in r.json["error"]


def test_a_piece_sent_twice_counts_once_and_nobody_waits_for_ever(boss, add, monkeypatch):
    zed = add("Zed")

    def pc():
        item, = [i for _ in range(50) for i in link.pull("Zed", {}, wait=0.1)][:1]
        say = lambda *a: link.push("Zed", item["id"], *a)
        done.append([say(0, (200, {"Content-Type": "text/plain"}), b"a", False), say(0, (200, {}), b"a", False), say(1, None, b"b", False),
                     say(1, None, b"b", False), say(3, None, b"x", False), say(2, None, b"c", True)])
    done = []
    link.pull("Zed", {}, wait=0)
    monkeypatch.setattr(link, "pull", link.pull)
    t = threading.Thread(target=pc, daemon=True)
    t.start()
    assert zed.get("/api/report").text == "abc"
    t.join(20)
    assert done == [[True, True, True, True, False, True]]
    monkeypatch.setattr(link, "ONLINE_SECONDS", 1)
    link.pull("Zed", {}, wait=0)
    start = time.time()
    assert zed.get("/api/status").status_code == 503 and time.time() - start < 10      # it went away without an answer
    assert link._stations["Zed"].replies == {}


# --- mouse, keyboard and session ------------------------------------------------------------------------------
@pytest.mark.parametrize("on, locked, java, words", [
    (False, False, set(), "not on the screen"), (True, True, set(), "is locked"), (True, False, {1}, ""), (True, False, set(), "")])
def test_a_desktop_that_cannot_be_worked_is_said_and_not_clicked(monkeypatch, on, locked, java, words):
    monkeypatch.setattr(desktop.os, "name", "nt")
    monkeypatch.setattr(desktop, "_on_screen", lambda: on)
    monkeypatch.setattr(desktop, "_locked", lambda: locked)
    monkeypatch.setattr(desktop, "scaling", lambda: 125)
    t = desktop.trouble()
    assert (words in t and desktop.pc() in t) if words else t == ""


@pytest.mark.parametrize("percent, stops", [(150, True), (175, True), (100, False), (125, False), (0, False)])
def test_another_display_scaling_is_said_before_anything_is_clicked(monkeypatch, percent, stops):
    monkeypatch.setattr(desktop.os, "name", "nt")
    monkeypatch.setattr(desktop, "_on_screen", lambda: True)
    monkeypatch.setattr(desktop, "_locked", lambda: False)
    monkeypatch.setattr(desktop, "scaling", lambda: percent)
    t = desktop.trouble()
    assert (f"is {percent}%" in t and "set Scale to 100%" in t) if stops else t == ""


def test_an_erp_in_the_session_of_somebody_else_is_named(monkeypatch):
    monkeypatch.setattr(desktop, "_session", lambda: 2)
    if os.name == "nt":
        monkeypatch.setattr(desktop, "_java_sessions", lambda: {0, 3})
        assert "session of another Windows user" in desktop.no_erp()
    monkeypatch.setattr(desktop, "_java_sessions", lambda: {0, 2})
    assert "not open on " + desktop.pc() in desktop.no_erp() and "another PC cannot be used" in desktop.no_erp()


def test_what_cannot_be_found_out_does_not_stop_a_run(monkeypatch):
    def broken():
        raise OSError
    monkeypatch.setattr(desktop, "_on_screen", broken)
    monkeypatch.setattr(desktop, "_java_sessions", broken)
    assert desktop.trouble() == "" and "not open" in desktop.no_erp()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_this_session_is_read_without_an_error():
    assert isinstance(desktop._session(), int) and isinstance(desktop._on_screen(), bool) and isinstance(desktop._locked(), bool)
    assert isinstance(desktop._java_sessions(), set) and min(desktop.screen()) > 0


# --- everything together: three programs, two of them other PCs ------------------------------------------------
def _folder(at):
    shutil.copytree(os.path.join(ROOT, "piauto"), at / "piauto", ignore=shutil.ignore_patterns("__pycache__"))
    (at / "logs").mkdir()
    (at / "config").mkdir()
    for f in ("checklist.yaml", "suppliers.yaml", "settings.example.yaml"):
        shutil.copy(os.path.join(ROOT, "config", f), at / "config" / f)
    (at / "config" / "settings.yaml").write_text("run: {erp_driver: fixture, submitted_by: ''}\nerp: {}\n", encoding="utf-8")


def _get(url, path, cookie="", body=None, **headers):
    import http.client
    host, port = url.split("//")[1].split(":")
    c = http.client.HTTPConnection(host, int(port), timeout=60)
    c.request("GET" if body is None else "POST", path, None if body is None else json.dumps(body),
              {"Cookie": cookie, **({} if body is None else {"Content-Type": "application/json"}), **headers})
    r = c.getresponse()
    data = r.read()
    kind = r.getheader("Content-Type") or ""
    return r.status, json.loads(data) if "json" in kind else data, (r.getheader("Set-Cookie") or "").split(";")[0]


@pytest.fixture
def trio(tmp_path, request):
    """The central panel and the PCs of Zed and Amy, each started as on a PC of its own. With "hub" the central panel was moved
    to the server: it has no workspace, and the Super Admin has a connected PC too."""
    hub = getattr(request, "param", "") == "hub"
    import socket
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    url, programs = f"http://127.0.0.1:{port}", []

    def start(at, *args, **env):
        out = open(at / "out.txt", "ab")
        programs.append(subprocess.Popen([sys.executable, "-m", *args], cwd=at, stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                                         env={**{k: v for k, v in os.environ.items() if not k.startswith("PIAUTO")}, **env}))

    def until(test, seconds=60):
        end = time.time() + seconds
        while time.time() < end:
            try:
                got = test()
                if got:
                    return got
            except OSError:
                pass
            time.sleep(0.2)
        raise AssertionError("it did not happen in time")

    def sign_in(name, pw):
        s, _, cookie = _get(url, "/login", body={"username": name, "password": pw})
        assert s == 200
        return cookie
    try:
        for name in ("central", "Zed", "Amy") + ("admin",) * hub:
            (tmp_path / name).mkdir()
            _folder(tmp_path / name)
        start(tmp_path / "central", "piauto.web", "--port", str(port), PIAUTO_PRODUCTION="1")
        until(lambda: _get(url, "/healthz")[0] == 200)
        boss = sign_in("admin", "admin")
        _, _, boss = _get(url, "/api/account/password", boss, {"new_password": "boss-own"})
        jar = {"admin": boss}
        if hub:                                                          # the accounts move with their file, open sessions too
            old = programs.pop()
            old.kill()
            old.wait(20)
            start(tmp_path / "central", "piauto.web", "--port", str(port), PIAUTO_PRODUCTION="1", PIAUTO_HUB="1")
            until(lambda: _get(url, "/healthz")[0] == 200)
            assert _get(url, "/api/pis/list", boss)[0] == 503 and b"Connect your automation PC" in _get(url, "/", boss)[1]
        for name in ("Zed", "Amy") + ("admin",) * hub:
            if name != "admin":
                assert _get(url, "/api/accounts", boss, {"username": name, "password": "first-pw"})[0] == 200
                shutil.rmtree(tmp_path / "central" / "workspaces" / name.lower(), ignore_errors=True)    # not moved to the server yet
                c = sign_in(name, "first-pw")
                _, _, jar[name] = _get(url, "/api/account/password", c, {"new_password": name + "-own"})
            code = _get(url, "/api/accounts/pair", jar[name], {})[1]["code"]
            at = tmp_path / name
            done = subprocess.run([sys.executable, "-m", "piauto.station", "--pair", code, "--account", name, "--server", url], cwd=at,
                                  capture_output=True, text=True, timeout=60)
            assert done.returncode == 0, done.stderr
            local = str(yaml.safe_load((at / "config" / "station.yaml").read_text(encoding="utf-8"))["port"])
            start(at, "piauto.web", "--port", local, PIAUTO_STATION_SECRET="secret-" + name, PIAUTO_CENTRAL=url)
            until(lambda: _get(f"http://127.0.0.1:{local}", "/healthz")[0] == 200)
            start(at, "piauto.station", PIAUTO_STATION_SECRET="secret-" + name)
            # the panel on the PC answers nobody but its own station, whatever the request says
            for h in ({}, {"X-Piauto-Secret": "x"}, {"X-Piauto-User": name}):
                assert _get(f"http://127.0.0.1:{local}", "/api/status", **h)[0] == 403
            assert _get(f"http://127.0.0.1:{local}", "/api/accounts", **{"X-Piauto-Secret": "secret-" + name})[0] == 404
            until(lambda: _get(url, "/api/workspace", jar[name])[1]["online"])
        yield types.SimpleNamespace(url=url, jar=jar, programs=programs, until=until, at=tmp_path, own="admin" if hub else "central")
    finally:
        for p in programs:
            p.kill()
            p.wait(20)


@pytest.mark.parametrize("trio", ["", "hub"], indirect=True)
def test_two_admins_on_two_pcs_share_nothing(trio):
    from piauto.erp import grid
    url, jar, programs, until, tmp_path = trio.url, trio.jar, trio.programs, trio.until, trio.at
    boss = jar["admin"]
    # every workspace gets data of its own
    for name in {"central", "Zed", "Amy", trio.own}:
        rows = [grid.PIRecord(id="pi1", pi_number=f"PI-OF-{name}", row_index=0).to_dict()]
        (tmp_path / name / "logs" / "pi_list.json").write_text(json.dumps(rows), encoding="utf-8")
    for user, folder in (("admin", trio.own), ("Zed", "Zed"), ("Amy", "Amy")):
        c = jar[user]
        assert [r["pi_number"] for r in _get(url, "/api/pis/list", c)[1]["records"]] == [f"PI-OF-{folder}"]
        assert _get(url, "/", c)[0] == 200
    # what one changes, nobody else gets: switch, settings, rules, suppliers
    z = jar["Zed"]
    assert _get(url, "/api/actions/switch", z, {"enabled": True})[1] == {"enabled": True}
    s = _get(url, "/api/config/settings", z)[1]
    s["run"]["submitted_by"] = "ONLY-ZED"
    assert _get(url, "/api/config/settings", z, s)[0] == 200
    rules = _get(url, "/api/config/checklist", z)[1]
    assert _get(url, "/api/config/checklist", z, {**rules, "only_zed": 1})[0] == 200
    for user in ("admin", "Amy"):
        assert _get(url, "/api/actions", jar[user])[1]["enabled"] is False
        assert "ONLY-ZED" not in json.dumps(_get(url, "/api/config/settings", jar[user])[1])
        assert "only_zed" not in _get(url, "/api/config/checklist", jar[user])[1]
    log = _get(url, "/api/actions", z)[1]["log"]
    assert [e["by"] for e in log] == ["Zed"] and _get(url, "/api/actions", jar["Amy"])[1]["log"] == []
    # the Super Admin sees it and cannot change it; the names of files on the PCs stay on the PCs
    assert _get(url, "/api/workspace", boss, {"username": "Zed"})[0] == 200
    view = _get(url, "/api/workspace", boss, {"username": "Zed"})[2] or boss
    assert [r["pi_number"] for r in _get(url, "/api/pis/list", view)[1]["records"]] == ["PI-OF-Zed"]
    assert _get(url, "/api/actions/switch", view, {"enabled": False})[0] == 403 and _get(url, "/api/actions", z)[1]["enabled"] is True
    page = _get(url, "/", view)[1].decode()
    assert 'class="viewonly"' in page
    # a disabled account loses its workspace at once, the other goes on
    assert _get(url, "/api/accounts/active", boss, {"username": "Zed", "active": False})[0] == 200
    assert _get(url, "/api/pis/list", z)[0] == 401 and _get(url, "/api/pis/list", jar["Amy"])[0] == 200
    # a PC that is switched off
    for p in programs[3:]:
        p.kill()
    r = until(lambda: (lambda x: x if x[0] == 503 else None)(_get(url, "/api/status", jar["Amy"])), 70)
    assert r[1]["offline"] is True
    assert not os.path.exists(tmp_path / "Zed" / "config" / "admin.yaml")                    # no accounts on such a PC


def test_the_setup_file_holds_nothing_private(monkeypatch):
    sys.path.insert(0, os.path.join(ROOT, "deploy", "station"))
    try:
        import build
    finally:
        sys.path.pop(0)
    cfg = {"erp": {"url": "http://erp:1/f", "users": ["me"], "report_url_template": "http://erp/x&X_Emp_Id=E-1"}, "run": {"submitted_by": "me"}}
    real = open
    import io
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: io.StringIO(yaml.safe_dump(cfg)) if str(p).endswith("settings.yaml") else real(p, *a, **k))
    s = yaml.safe_load(build.settings())
    assert s["erp"]["url"] == "http://erp:1/f" and s["run"]["erp_driver"] == "desktop" and "me" not in json.dumps([s["erp"]["users"], s["run"]])
    assert "E-1" not in build.settings()
    monkeypatch.undo()
    names = build.program() if os.path.isdir(os.path.join(ROOT, ".git")) else []
    assert not [n for n in names if re.search(r"tests/|logs/|storage/|admin|service\.yaml|station\.yaml|actions\.yaml|settings\.yaml", n)]
