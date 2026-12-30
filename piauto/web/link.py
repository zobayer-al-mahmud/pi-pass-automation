"""Passes the requests of an Admin on to the program on that Admin's own PC, and the answers back.

The PC asks for work here (piauto/station.py), so nothing has to be opened on it: it only calls this address, with
the token it got when it was connected. Each PC gets the requests of its own account and no others.

When the Super Admin looks into a workspace the answers come from a PC that somebody else controls. They are shown on
a page of this address, so nothing in them may work as a program there: see ``harmless``.
"""
from __future__ import annotations

import base64
import json
import queue
import re
import threading
import time
import uuid

from flask import Response, jsonify

ONLINE_SECONDS = 45                       # a PC asks at least every 20 seconds
HEAD_SECONDS = 240                        # comparing the documents of many PIs once more can take minutes
PASS_ON = ("Content-Type", "Content-Disposition", "Cache-Control", "X-Accel-Buffering")
_lock = threading.Lock()
_stations: dict = {}


class _Reply:
    def __init__(self):
        self.q, self.closed, self.next = queue.Queue(64), False, 0


class _Station:
    def __init__(self):
        self.q, self.replies, self.seen, self.info = queue.Queue(200), {}, 0.0, {}


def _station(name: str) -> _Station:
    with _lock:
        return _stations.setdefault(name, _Station())


def forget(name: str) -> None:
    """The PC was disconnected, or the account disabled or deleted."""
    with _lock:
        st = _stations.pop(name, None)
    for r in list((st.replies if st else {}).values()):
        r.closed = True


def online(name: str) -> bool:
    st = _stations.get(name)
    return bool(st) and time.monotonic() - st.seen < ONLINE_SECONDS


def info(name: str) -> dict:
    st = _stations.get(name)
    return dict(st.info) if st else {}


# --- the side of the PC ----------------------------------------------------------------
def pull(name: str, about: dict, wait: float = 20.0) -> list:
    """The requests waiting for this PC; [] after ``wait`` seconds without any."""
    st = _station(name)
    st.seen, st.info = time.monotonic(), about
    out = []
    try:
        out.append(st.q.get(timeout=wait))
        while len(out) < 20:
            out.append(st.q.get_nowait())
    except queue.Empty:
        pass
    st.seen = time.monotonic()
    return [i for i in out if i["id"] in st.replies]


def push(name: str, rid: str, seq: int, head, data: bytes, last: bool) -> bool:
    """One piece of an answer. False: nobody waits for it any more. A piece that is sent twice counts once."""
    st = _stations.get(name)
    r = st.replies.get(rid) if st else None
    if r is None or r.closed or seq > r.next:
        return False
    if seq == r.next:
        try:
            r.q.put((head, data, last), timeout=30)
        except queue.Full:
            r.closed = True
            return False
        r.next += 1
    return True


# --- the side of the user ----------------------------------------------------------------
def _error(say: str, code: int = 503):
    return jsonify({"error": say, "offline": True}), code


def forward(name: str, req, *, user: str, viewing: bool, still) -> Response:
    """The answer of the PC of account ``name``. ``still()`` says whether the user may go on reading."""
    if not online(name):
        return _error("This account's automation PC is not connected.")
    st, rid, r = _station(name), uuid.uuid4().hex, _Reply()
    st.replies[rid] = r
    try:
        st.q.put_nowait({"id": rid, "method": req.method, "path": req.full_path if req.query_string else req.path,
                         "type": req.content_type or "", "user": user, "body": base64.b64encode(req.get_data()).decode()})
        head, data, last = _first(name, r)
    except (queue.Full, queue.Empty):
        r.closed = True
        st.replies.pop(rid, None)
        return _error("The automation PC did not answer. Check that it is switched on and signed in.")
    status, sent = head

    def pieces():
        try:
            piece, end = data, last
            while True:
                if piece:
                    yield piece
                if end:
                    return
                while True:
                    try:
                        _, piece, end = r.q.get(timeout=5)
                        break
                    except queue.Empty:
                        if r.closed or not online(name) or not still():
                            return
                if not still():
                    return
        finally:
            r.closed = True
            st.replies.pop(rid, None)
    return shown(status, sent, pieces(), viewing)


def shown(status, sent, pieces, viewing) -> Response:
    """An answer of a workspace for the page. For somebody who only looks into it, nothing in it works as a program."""
    headers = {k: v for k, v in sent.items() if k in PASS_ON and isinstance(v, str) and v.isprintable()}
    kind = headers.get("Content-Type", "").split(";")[0].strip().lower()
    if not viewing:
        return Response(pieces, status=status, headers=headers)
    if kind == "text/event-stream":
        return Response(_harmless_events(pieces), status=status, headers=headers)
    if kind == "application/json":
        try:
            body = json.dumps(harmless(json.loads(b"".join(pieces))), ensure_ascii=False)
        except ValueError:
            return _error("The automation PC sent an answer that cannot be read.", 502)
        return Response(body, status=status, mimetype="application/json")
    # a document or report of somebody else's PC: shown, but without scripts and without this address's cookies
    headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'"
    if kind in ("image/svg+xml", "text/xml", "application/xml", "application/xhtml+xml", ""):
        headers["Content-Type"] = "application/octet-stream"
    return Response(pieces, status=status, headers=headers)


def _first(name, r) -> tuple:
    end = time.monotonic() + HEAD_SECONDS
    while True:
        try:
            return r.q.get(timeout=2)
        except queue.Empty:
            if r.closed or not online(name) or time.monotonic() > end:
                raise


# --- nothing of another PC works as a program here ------------------------------------------
_SIGNS = str.maketrans({"<": "\u2039", ">": "\u203a", '"': "\u201d", "'": "\u2019", "`": "\u2019", "\\": "\uff3c"})
_ENTITY = re.compile(r"&(?=#|(?:quot|apos|lt|gt|amp|grave|bsol|tab|newline|colon)\b)", re.I)
_SCRIPT = re.compile(r"^(?:javascript|vbscript|data):", re.I)


def harmless(x):
    """The same data without any sign that could end a text, start a tag or be an address that runs a script."""
    if isinstance(x, str):
        s = _ENTITY.sub("\uff06", x.translate(_SIGNS))
        return "" if _SCRIPT.match(re.sub(r"[\x00-\x20]", "", s)) else s
    if isinstance(x, list):
        return [harmless(v) for v in x]
    if isinstance(x, dict):
        return {harmless(str(k)): harmless(v) for k, v in x.items()}
    return x


def _harmless_events(pieces):
    left = b""
    try:
        for piece in pieces:
            left += piece
            if len(left) > 32_000_000:
                return
            while b"\n\n" in left:
                event, left = left.split(b"\n\n", 1)
                out = []
                for line in event.decode("utf-8", "replace").splitlines():
                    if line.startswith("data: "):
                        try:
                            out.append("data: " + json.dumps(harmless(json.loads(line[6:])), ensure_ascii=False))
                        except ValueError:
                            continue
                    elif line in ("event: meta", "event: end") or line.startswith(":"):
                        out.append(line)
                if out:
                    yield ("\n".join(out) + "\n\n").encode()
    finally:
        pieces.close()
