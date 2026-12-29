"""The automation on the PC of one Admin, connected to the central panel.

    python -m piauto.station --pair CODE --account NAME --server http://HOST:8750    # once, by the setup
    python -m piauto.station                                           # started by piauto.service

This PC has its own program, settings, PI list, runs, reports, documents and ERP window. The central panel signs the
user in and passes the user's requests on. The PC fetches them itself, so no port is opened here. The panel on this
PC answers only requests that carry a secret, which is new at every start and known to this program only.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import logging
import os
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import yaml

from . import desktop

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CONFIG = os.path.join(ROOT, "config", "station.yaml")
PORT = 8750
SECRET_HEADER, USER_HEADER = "X-Piauto-Secret", "X-Piauto-User"
PIECE = 512 * 1024
log = logging.getLogger("piauto.station")


def config() -> dict:
    """{} when this PC is not connected to a central panel."""
    try:
        with open(CONFIG, encoding="utf-8") as f:
            c = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}
    u = urlsplit(str(c.get("server") or ""))
    if u.scheme not in ("http", "https") or not u.hostname or not c.get("token"):
        raise ValueError("config/station.yaml is not complete. Connect this PC again")
    return c


def version(root: str = ROOT) -> str:
    """The same for the same program, to notice a PC with an older one."""
    h = hashlib.sha256()
    for base, dirs, files in os.walk(os.path.join(root, "piauto")):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        for name in sorted(files):
            if name.endswith((".py", ".html")):
                with open(os.path.join(base, name), "rb") as f:
                    h.update(name.encode() + f.read().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:12]


def _open(server: str, timeout: float) -> http.client.HTTPConnection:
    u = urlsplit(server)
    kind = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    return kind(u.hostname, u.port, timeout=timeout)


def _post(conn, path, data: bytes, headers: dict) -> tuple:
    conn.request("POST", path, body=data, headers=headers)
    r = conn.getresponse()
    return r.status, r.read()


# --- connecting this PC -----------------------------------------------------------------
def _free_port() -> int:
    """The panel's port on this PC. Another program, or the panel of another Windows user, may have the usual one."""
    for port in range(PORT, PORT + 40):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise SystemExit("No free port was found on this PC.")


def pair(server: str, code: str, account: str) -> str:
    """Keeps the token of this PC in config/station.yaml. The code must be one of ``account``: this folder holds the
    data of that account and of no other."""
    server, before = server.rstrip("/"), config()
    if before and str(before["account"]).casefold() != account.strip().casefold():
        raise SystemExit(f"This folder belongs to the account {before['account']}.")
    status, body = _post(_open(server, 30), "/station/pair",
                         json.dumps({"code": code, "account": account, "pc": desktop.pc()}).encode(),
                         {"Content-Type": "application/json"})
    try:
        got = json.loads(body)
    except ValueError:
        got = {}
    if status != 200:
        raise SystemExit(got.get("error") or f"The central panel answered with {status}.")
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# The connection of this PC to the central panel. Private: never copy this file to another PC.\n")
        yaml.safe_dump({"server": server, "account": got["account"], "token": got["token"],
                        "port": _free_port()}, f, sort_keys=False)
    os.replace(tmp, CONFIG)
    return got["account"]


# --- one request ----------------------------------------------------------------------------
def answer(cfg: dict, item: dict, secret: str, port: int = PORT) -> None:
    """Ask the panel on this PC and send its answer on, piece by piece."""
    central, seq = _open(cfg["server"], 60), 0
    auth = {"Authorization": "Bearer " + cfg["token"], "Content-Type": "application/octet-stream"}

    def send(head, data: bytes, last: bool) -> bool:
        nonlocal central, seq
        more = {"X-Head": base64.b64encode(json.dumps(head).encode()).decode()} if head else {}
        for n in range(4):
            try:
                status, _ = _post(central, f"/station/reply/{item['id']}?seq={seq}&last={int(last)}", data, {**auth, **more})
                break
            except (OSError, http.client.HTTPException):
                central.close()
                central = _open(cfg["server"], 60)
                time.sleep(0.5 * (n + 1))
        else:
            return False
        seq += 1
        return status == 200

    local = http.client.HTTPConnection("127.0.0.1", port, timeout=900)
    try:
        try:
            headers = {SECRET_HEADER: secret, USER_HEADER: item["user"]}
            if item["type"]:
                headers["Content-Type"] = item["type"]
            local.request(item["method"], item["path"], body=base64.b64decode(item["body"]) or None, headers=headers)
            r = local.getresponse()
        except (OSError, http.client.HTTPException):
            send([503, {"Content-Type": "application/json"}],
                 json.dumps({"error": "The panel on the automation PC is starting. Try again in a moment."}).encode(), True)
            return
        head, live = [r.status, dict(r.getheaders())], (r.getheader("Content-Type") or "").startswith("text/event-stream")
        if item["method"] == "HEAD" or r.status in (204, 304):
            send(head, b"", True)
            return
        while True:
            data = r.read1(PIECE) if live else r.read(PIECE)
            if not send(head, data, not data) or not data:
                return
            head = None
    except (OSError, http.client.HTTPException, ValueError) as e:
        log.warning("%s %s: %s", item["method"], item["path"].split("?")[0], type(e).__name__)
        send([502, {"Content-Type": "application/json"}] if seq == 0 else None,
             json.dumps({"error": "The panel on the automation PC did not answer."}).encode() if seq == 0 else b"", True)
    finally:
        local.close()
        central.close()


def serve(cfg: dict, secret: str, *, port: int = PORT, stop: threading.Event = None) -> None:
    stop, was, conn = stop or threading.Event(), None, None
    about = {"version": version(), "pc": desktop.pc()}
    headers = {"Authorization": "Bearer " + cfg["token"], "Content-Type": "application/json"}
    with ThreadPoolExecutor(40) as pool:
        while not stop.is_set():
            try:
                conn = conn or _open(cfg["server"], 40)
                status, body = _post(conn, "/station/next", json.dumps(about).encode(), headers)
            except (OSError, http.client.HTTPException) as e:
                conn, status, body = None, type(e).__name__, b""
            if status != was:
                log.info("connected to %s" if status == 200 else "not connected to %s (%s)",
                         *([cfg["server"]] if status == 200 else [cfg["server"], status]))
                was = status
            if status != 200:
                # 401: disconnected in the panel, or the account was disabled. It can be enabled again
                stop.wait(60 if status == 401 else 5)
                continue
            for item in json.loads(body)["requests"]:
                pool.submit(answer, cfg, item, secret, port)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="piauto.station")
    ap.add_argument("--pair", metavar="CODE")
    ap.add_argument("--server", metavar="URL")
    ap.add_argument("--account", metavar="USERNAME", default="")
    a = ap.parse_args(argv)
    if a.pair:
        print("Connected to the account", pair(a.server or "", a.pair, a.account))
        return 0
    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg, secret = config(), os.environ.get("PIAUTO_STATION_SECRET") or ""
    if not cfg or not secret:
        print("This PC is not connected, or the program was not started by piauto.service")
        return 1
    serve(cfg, secret, port=int(cfg.get("port") or PORT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
