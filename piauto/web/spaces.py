"""The workspaces on the server, the one queue of all of them, and the worker that does their jobs in the ERP.

Every account has a folder below ``workspaces/`` with its own settings, switch, PI list, runs, documents and action log, and a
panel of its own (this program with PIAUTO_HOME, on a port of this server only). An account without such a folder is still
answered by its own PC (link.py). Nothing here works the ERP: the worker, a Windows PC, asks for the next job, gets the files
for it and sends back everything that happens (sync.py, ../agent.py). One job at a time, the oldest first, and only while the ERP
there is signed in as the ERP user of that account.
"""
from __future__ import annotations

import base64
import glob
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime

import yaml

from .. import execlog, journal, station
from ..home import PROGRAM
from . import accounts, link
from . import config_store as cs

ROOT = os.path.join(cs.ROOT, "workspaces")
ONLINE_SECONDS = 45
VERSION = station.version()
CONFIRMED_SECONDS = 15 * 60               # a Pass or Send Back confirmed longer ago is not done by surprise
INFO_HEADER = "X-Piauto-Worker"
_lock = threading.RLock()
_panels: dict = {}
_worker = {"seen": 0.0}                   # the last thing the worker said about itself
_commands: dict = {}


def folder(name: str) -> str:
    return os.path.join(ROOT, str(name).lower())


def has(name) -> bool:
    return cs.hub() and bool(name) and os.path.isdir(folder(name))


def create(name, erp_name="") -> None:
    """The workspace of a new account: the rules and suppliers of the program, the live ERP, the switch OFF, nothing else."""
    home = folder(name)
    if os.path.isdir(home):
        raise FileExistsError(home)                            # the data of an earlier account is never given to a new one
    tmp, given = home + ".new", os.path.join(PROGRAM, "defaults")
    given = given if os.path.isdir(given) else os.path.join(PROGRAM, "config")       # defaults/: from deploy/server/push.py
    os.makedirs(os.path.join(tmp, "config"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "logs"), exist_ok=True)
    for f in ("checklist.yaml", "suppliers.yaml"):
        shutil.copy2(os.path.join(given, f), os.path.join(tmp, "config", f))
    with open(os.path.join(given, "settings.example.yaml"), encoding="utf-8") as f:
        new = yaml.safe_load(f)
    try:
        with open(os.path.join(given, "erp.yaml"), encoding="utf-8") as f:      # the address of the company's ERP
            new["erp"].update(yaml.safe_load(f) or {})
    except FileNotFoundError:
        pass
    new["erp"].update(users=["", "", ""], user=erp_name.strip().upper(), report_url_template="", attachment_url_template="", auto_login=False)
    new["run"].update(erp_driver="desktop", submitted_by="")
    cs.write_yaml(os.path.join(tmp, "config", "settings.yaml"), new, header="# Settings of this workspace. Managed in the panel under Settings.")
    os.replace(tmp, home)


# --- the panels of the workspaces ----------------------------------------------------------------------
class _Panel:
    def __init__(self, name):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.secret, home = secrets.token_urlsafe(32), folder(name)
        os.makedirs(os.path.join(home, "logs"), exist_ok=True)
        env = {k: v for k, v in os.environ.items() if k != "PIAUTO_HUB"}
        env.update(PIAUTO_HOME=home, PIAUTO_REMOTE="1", PIAUTO_PRODUCTION="1", PIAUTO_STATION_SECRET=self.secret,
                   PIAUTO_CENTRAL="the central panel", PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        with open(os.path.join(home, "logs", "panel.log"), "ab") as out:
            self.p = subprocess.Popen([sys.executable, "-m", "piauto.web", "--port", str(self.port)], cwd=PROGRAM, env=env,
                                      stdin=subprocess.DEVNULL, stdout=out, stderr=out)
        end = time.monotonic() + 40
        while time.monotonic() < end and self.p.poll() is None:
            try:
                with socket.create_connection(("127.0.0.1", self.port), 0.5):
                    return
            except OSError:
                time.sleep(0.1)
        self.end()
        raise OSError("the workspace could not be started")

    def end(self):
        if self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(10)
            except subprocess.TimeoutExpired:
                self.p.kill()


def _panel(name) -> _Panel:
    key = str(name).lower()
    with _lock:
        p = _panels.get(key)
        if p is None or p.p.poll() is not None:                # it is started when it is needed, and again when it ended
            p = _panels[key] = _Panel(name)
        return p


def stop_all() -> None:
    with _lock:
        for p in _panels.values():
            p.end()
        _panels.clear()


def ask(name, method, path, body: bytes = None, *, user="", kind="application/json", timeout=900) -> tuple:
    """(connection, answer) of the panel of one workspace."""
    p = _panel(name)
    c = http.client.HTTPConnection("127.0.0.1", p.port, timeout=timeout)
    info = base64.b64encode(json.dumps(status(name)).encode()).decode()
    c.request(method, path, body=body or None, headers={station.SECRET_HEADER: p.secret, station.USER_HEADER: user, INFO_HEADER: info,
                                                        **({"Content-Type": kind} if kind else {})})
    return c, c.getresponse()


def call(name, path, data=None):
    """One of the /ws/ requests, which only this program makes."""
    c, r = ask(name, "POST", path, json.dumps(data or {}).encode())
    try:
        out = r.read()
        if r.status != 200:
            raise LookupError(f"{path}: {r.status} {out[:200]!r}")
        return json.loads(out)
    finally:
        c.close()


def forward(name, req, *, user, viewing, still):
    """The answer of the workspace of ``name`` to a request of the page."""
    try:
        c, r = ask(name, req.method, req.full_path if req.query_string else req.path, req.get_data(), user=user, kind=req.content_type or "")
    except OSError:
        return link._error("This workspace is starting. Try again in a moment.")
    live = (r.getheader("Content-Type") or "").startswith("text/event-stream")

    def pieces():
        try:
            while True:
                data = r.read1(65536) if live else r.read(512 * 1024)
                if not data or (live and not still()):
                    return
                yield data
        except (OSError, http.client.HTTPException):
            return
        finally:
            c.close()
    return link.shown(r.status, dict(r.getheaders()), pieces(), viewing)


# --- the queue of all workspaces -------------------------------------------------------------------------
def _dispatched() -> dict:
    """The job the worker has now: {"job_id", "account", "started"}; {} when it has none. It survives a restart of this program."""
    try:
        return execlog.read_patiently(os.path.join(ROOT, "dispatch.json"), json.load)
    except (OSError, ValueError):
        return {}


def _keep(d: dict) -> None:
    os.makedirs(ROOT, exist_ok=True)
    execlog._atomic_write(os.path.join(ROOT, "dispatch.json"), json.dumps(d))


def waiting() -> list:
    """[(account, job)] of every active account, the oldest first."""
    out = []
    for a in accounts.overview():
        if a["active"] and has(a["username"]):
            for path in glob.glob(os.path.join(folder(a["username"]), "logs", "jobs", "queue", "*.json")):
                try:
                    out.append((a["username"], execlog.read_patiently(path, json.load)))
                except (OSError, ValueError):
                    continue
    return sorted(out, key=lambda x: str(x[1].get("enqueued")))


def erp_user(name) -> str:
    """The ERP user the runs of this account belong to, from its settings."""
    try:
        s = execlog.read_patiently(os.path.join(folder(name), "config", "settings.yaml"), yaml.safe_load) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return ""
    return str((s.get("erp") or {}).get("user") or "").strip().upper()


def online() -> bool:
    return time.monotonic() - _worker["seen"] < ONLINE_SECONDS and _worker["seen"] > 0


def outdated() -> bool:
    return online() and _worker.get("version") != VERSION


def _program() -> bytes:
    """The program of this server for the worker (agent.update)."""
    import io
    import zipfile
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for base, dirs, names in os.walk(os.path.join(PROGRAM, "piauto")):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            for n in sorted(names):
                if n.endswith((".py", ".html")):
                    path = os.path.join(base, n)
                    with open(path, "rb") as f:                # with a fixed time, so that it is the same file every time
                        z.writestr(zipfile.ZipInfo(os.path.relpath(path, PROGRAM).replace("\\", "/")), f.read())
    return out.getvalue()


_packed: list = []


def program() -> bytes:
    if not _packed:
        _packed.append(_program())
    return _packed[0]


CLOCK_SECONDS = 180
HOLD_SECONDS = 6 * 3600                   # a hold that somebody forgot does not stop the work for ever


def held() -> bool:
    """deploy/server/push.py waits for the end of the run in progress and lets no other one start before the update."""
    try:
        return time.time() - os.path.getmtime(os.path.join(ROOT, "hold")) < HOLD_SECONDS
    except OSError:
        return False


def _clock_wrong() -> str:
    """The times of a run, its documents and its actions are compared with each other, so both clocks have to agree."""
    try:
        said = datetime.fromisoformat(_worker["clock"])
    except (KeyError, TypeError, ValueError):
        return ""
    off = (said - _worker["heard"]).total_seconds()
    if abs(off) <= CLOCK_SECONDS:
        return ""
    return (f"The clock of the automation PC is wrong: it shows {said:%d %b %H:%M}, it is {_worker['heard']:%d %b %H:%M}. "
            "Set the time zone and the time there; the run then starts by itself.")


def _blocked(name) -> str:
    """Why no job of this account can be handed out now, or ''."""
    if not online():
        return "The automation PC is offline. The run starts by itself when it is back."
    if outdated():
        return "The automation PC is taking over a new version of the program. If this does not change within some minutes, run the setup again there."
    if held():
        return "The program is being updated. The run then starts by itself."
    wrong = _clock_wrong()
    if wrong:
        return wrong
    trouble = (_worker.get("report") or {}).get("trouble")
    if trouble:
        return trouble
    want, now = erp_user(name), _worker.get("erp_user") or ""
    if not want:
        return "Enter your ERP user under Settings first. Runs only work while that user is signed in to the ERP."
    if now and now != want:
        return f"The ERP on the automation PC is signed in as {now}. Sign in there as {want}; the run then starts by itself."
    return ""


def status(name) -> dict:
    """What the panel of ``name`` may know about the worker. Not who else is waiting."""
    now, queue = _dispatched(), waiting()
    mine = [i for i, (a, _) in enumerate(queue) if a.lower() == str(name).lower()]
    busy = "" if not now else "mine" if now["account"].lower() == str(name).lower() else "other"
    why = _blocked(name)
    if mine and not why and busy == "other":
        why = "A run of another user is going on. Yours starts by itself after it."
    return {"online": online(), "pc": _worker.get("pc") or "", "erp_user": _worker.get("erp_user") or "", "want": erp_user(name),
            "outdated": outdated(), "busy": busy, "place": mine[0] + 1 + (busy == "other") if mine else 0, "why": why if mine else "",
            "blocked": why, "report": _worker.get("report") or {},
            "seen": round(time.monotonic() - _worker["seen"]) if _worker["seen"] else None}


def _old(job) -> bool:
    try:
        return bool(job.get("actions")) and (datetime.now() - datetime.fromisoformat(job["enqueued"])).total_seconds() > CONFIRMED_SECONDS
    except (KeyError, TypeError, ValueError):
        return True


def _hand_out() -> dict:
    with _lock:
        now = _dispatched()
        if now:                                                 # it asks for work, so it does not have this job (any more)
            if now.get("started"):
                call(now["account"], "/ws/lost", {"job_id": now["job_id"]})
                _keep({})
            else:                                               # it never got it: nothing was done, so it gets it again
                return {"account": now["account"], **call(now["account"], "/ws/begin", {"job_id": now["job_id"]})}
        for name, job in waiting():
            if _old(job):
                call(name, "/ws/lost", {"job_id": job["job_id"], "why": "Confirmed more than 15 minutes ago and not started. Confirm it again"})
                continue
            if _blocked(name):
                continue
            _keep({"job_id": job["job_id"], "account": name, "started": False, "since": datetime.now().isoformat(timespec="seconds")})
            return {"account": name, **call(name, "/ws/begin", {"job_id": job["job_id"]})}
    return {}


# --- what the worker asks -------------------------------------------------------------------------------
def heard(about: dict) -> None:
    keep = ("pc", "version", "erp_user", "report", "clock")
    if "clock" in about:
        _worker["heard"] = datetime.now()
    _worker.update({k: about[k] for k in keep if k in about}, seen=time.monotonic())


def keep_records(lines) -> None:
    """Journal lines of the automation PC, into the server's journal. A line that is sent twice has the same id and counts once."""
    for line in lines if isinstance(lines, list) else ():
        try:
            e = json.loads(line)
            if e["kind"] in journal.KINDS and re.fullmatch(r"[0-9a-f]{12}", e["id"]):
                month = datetime.fromisoformat(e["ts"]).strftime("%Y%m")
                path = os.path.join(cs.ROOT, journal.FOLDER, f"{e['kind']}-{month}.jsonl")
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with journal._lock, open(path, "a", encoding="utf-8", newline="\n") as f:
                    f.write(json.dumps(journal.scrub(e), ensure_ascii=False) + "\n")
        except (KeyError, TypeError, ValueError, OSError):
            continue


def watch(every: float = 5.0) -> None:
    """Write down every change of the automation PC's state, once: offline, back, a wrong clock, an update, another ERP user."""
    def work():
        was, user = None, None
        while True:
            time.sleep(every)
            try:
                pc = _worker.get("pc") or "The automation PC"
                now = "never" if not _worker["seen"] else "offline" if not online() else "clock" if _clock_wrong() else "older" if outdated() else "ready"
                if now != was and not (was is None and now == "never"):
                    level, say = {"offline": ("ERROR", "The worker went offline"), "clock": ("ERROR", _clock_wrong()),
                                  "older": ("INFO", "The worker takes over a new version"), "ready": ("INFO", "The worker is online and ready"),
                                  "never": ("INFO", "")}[now]
                    journal.write("worker", level, say, pc=pc, result=now, run=_dispatched().get("job_id"))
                was = now
                name = _worker.get("erp_user") or ""
                if name and name != user:
                    if user is not None:
                        journal.write("worker", "INFO", f"The ERP on the worker is signed in as {name} now (before: {user})", pc=pc, erp_user=name)
                    user = name
            except Exception as e:  # noqa: BLE001 - it only writes down
                journal.exception(e, "The state of the worker could not be written down")
                time.sleep(60)
    threading.Thread(target=work, daemon=True, name="watch-worker").start()


def next_job(about: dict, wait: float = 15.0) -> dict:
    heard(about)
    keep_records(about.get("journal"))
    end = time.monotonic() + wait
    # a worker from before it could update itself would ask again and again without a pause: it says no time
    if outdated() and "clock" in about and not _dispatched().get("started"):
        return {"update": {"version": VERSION, "signature": accounts.worker_signature(program())}}
    while True:
        for c in list(_commands.values()):
            if not c.get("sent"):
                c["sent"] = True
                return {"command": {"id": c["id"], "name": c["name"]}}
        got = _hand_out()
        if got or time.monotonic() >= end:
            _worker["seen"] = time.monotonic()
            return got
        time.sleep(0.4)


def synced(msg: dict) -> dict:
    """A piece of the job in progress."""
    now = _dispatched()
    if now.get("job_id") != msg.get("job_id"):
        raise LookupError("this job is not in progress")
    heard(msg.get("about") or {})
    out = call(now["account"], "/ws/sync", msg)
    with _lock:
        if msg.get("final"):
            _keep({})
        elif not now.get("started"):
            _keep({**now, "started": True})
    return out


def file(name, wanted) -> tuple:
    from urllib.parse import urlencode
    now = _dispatched()
    if now.get("account") != name:                              # only the files of the job it has
        raise LookupError("not the workspace of the job in progress")
    c, r = ask(name, "GET", "/ws/file?" + urlencode({"name": wanted}))
    try:
        return r.status, r.read()
    finally:
        c.close()


def command(name: str, seconds: float = 40) -> dict:
    """Let the worker do something small between two jobs, e.g. look at the ERP window."""
    c = {"id": secrets.token_hex(8), "name": name, "done": threading.Event(), "answer": None}
    _commands[c["id"]] = c
    try:
        return c["answer"] if c["done"].wait(seconds) else {}
    finally:
        _commands.pop(c["id"], None)


def answered(cid, answer) -> None:
    c = _commands.get(cid)
    if c:
        c["answer"] = answer
        c["done"].set()
