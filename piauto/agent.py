"""The worker: the one Windows PC that does the ERP work of all accounts for the central panel on the server.

    python -m piauto.agent --pair CODE --server http://HOST:8750      # once, by the setup
    python -m piauto.agent                                            # started by piauto.service

It asks the server for the next job, gets the files of that workspace, lets the usual worker program do the job in a folder
of its own (accounts/<name>), and sends every step, report and document back while it happens. It decides nothing: the queue,
the switch, pause and stop are the server's. When the server cannot be reached for some seconds a run is paused, because
nobody could stop it then; it goes on when the server is back. Nothing here signs in to the ERP.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from urllib.parse import urlencode

import yaml

from . import desktop, journal, station, sync
from .home import PROGRAM

CONFIG = os.path.join(PROGRAM, "config", "worker.yaml")
STATE = os.path.join(PROGRAM, "logs", "agent.json")
HOMES = os.path.join(PROGRAM, "accounts")
PAUSE_AFTER = 8.0                         # seconds without the server
WORKER = "*worker"                        # stands for an account name when it is connected
log = logging.getLogger("piauto.agent")


def config() -> dict:
    try:
        with open(CONFIG, encoding="utf-8") as f:
            c = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return {}
    if not str(c.get("server") or "").startswith(("http://", "https://")) or not c.get("token"):
        raise ValueError("config/worker.yaml is not complete. Connect this PC again")
    return c


def pair(server: str, code: str) -> None:
    server = server.rstrip("/")
    status, body = station._post(station._open(server, 30), "/station/pair", json.dumps(
        {"code": code, "account": WORKER, "pc": desktop.pc()}).encode(), {"Content-Type": "application/json"})
    try:
        got = json.loads(body)
    except ValueError:
        got = {}
    if status != 200:
        raise SystemExit(got.get("error") or f"The central panel answered with {status}.")
    sync.write(CONFIG, ("# The connection of this worker to the central panel. Private: never copy this file.\n"
                        + yaml.safe_dump({"server": server, "token": got["token"]})).encode())


class Refused(Exception):
    """The server answered, but not with what was asked for."""

    def __init__(self, status, body=b""):
        super().__init__(f"{status} {body[:200]!r}")
        self.status = status


class Agent:
    def __init__(self, cfg, *, program=None):
        self.cfg, self.conn, self.was, self.once = cfg, None, None, False
        self.version, self.failed = station.version(), None
        self.program = program or [sys.executable, "-m", "piauto.worker", "--once"]
        self.auth = {"Authorization": "Bearer " + cfg["token"], "Content-Type": "application/json"}

    # --- the server ------------------------------------------------------------------------------------
    def ask(self, path, data=None, *, method="POST", timeout=60) -> bytes:
        try:
            if self.conn is None:
                self.conn = station._open(self.cfg["server"], timeout)
            self.conn.request(method, path, body=None if data is None else json.dumps(data).encode(), headers=self.auth)
            r = self.conn.getresponse()
            body = r.read()
        except (OSError, http.client.HTTPException):
            if self.conn is not None:
                self.conn.close()
            self.conn = None
            self.said(None)
            raise
        self.said(r.status)
        if r.status != 200:
            raise Refused(r.status, body)
        return body

    def records(self, arrived: dict = None):
        """The journal lines of this PC that the server does not have yet, and how far that is. ``arrived``: they are there now."""
        folder, mark = os.path.join(PROGRAM, journal.FOLDER), os.path.join(PROGRAM, "logs", "journal_sent.json")
        if arrived is not None:
            if arrived:
                sync.write(mark, json.dumps(arrived).encode())
            return None
        try:
            with open(mark, encoding="utf-8") as f:
                at = json.load(f)
        except (OSError, ValueError):
            at = {}
        lines, new = [], dict(at)
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else ():
            with open(os.path.join(folder, name), "rb") as f:
                f.seek(at.get(name, 0))
                data = f.read(200_000)
            data = data[:data.rfind(b"\n") + 1]
            if data:
                lines += data.decode("utf-8", "replace").splitlines()
                new[name] = at.get(name, 0) + len(data)
        return lines, new if lines else {}

    def said(self, status) -> None:
        if status != self.was:
            if status is None and self.was == 200:
                journal.write("worker", "WARNING", "The server cannot be reached from the automation PC", pc=desktop.pc())
            elif status == 200 and self.was is None and self.once:
                journal.write("worker", "INFO", "The automation PC reaches the server again", pc=desktop.pc())
            self.once = True
            log.info("the server answers" if status == 200 else f"the server answers with {status}" if status else "the server cannot be reached")
            self.was = status

    def about(self, idle: bool) -> dict:
        out = {"pc": desktop.pc(), "version": self.version, "clock": datetime.now().isoformat(timespec="seconds")}
        if idle:
            from .erp import capture as cap
            try:
                out["report"], out["erp_user"] = desktop.report(), cap.erp_user()
            except Exception as e:  # noqa: BLE001 - only what is shown in the panel
                log.warning("this PC could not be looked at: %s: %s", type(e).__name__, e)
        return out

    # --- one job ----------------------------------------------------------------------------------------
    def home(self, account: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]{1,39}", account):
            raise ValueError("not the name of an account")
        return os.path.join(HOMES, account.lower())

    def fetch(self, home: str, account: str, wanted: dict) -> None:
        """Make the working copy the same as the server's."""
        have = sync.files(home, sync.DOWN)
        for name, path in have.items():
            if name not in wanted:
                os.remove(path)
        for name, (digest, when) in wanted.items():
            path = sync.place(home, name, sync.DOWN)
            if name not in have or sync.digest(path) != digest:
                sync.write(path, self.ask("/worker/file?" + urlencode({"account": account, "name": name}), method="GET"), when)
                if sync.digest(path) != digest:
                    raise OSError(f"{name} arrived damaged")
            elif abs(os.path.getmtime(path) - when) > 0.001:
                os.utime(path, (when, when))

    def do(self, got: dict) -> None:
        account, job = got["account"], got["job"]
        home, jobs = self.home(account), None
        jobs = os.path.join(home, "logs", "jobs")
        self.fetch(home, account, got["manifest"])
        for d in ("queue", "done"):
            os.makedirs(os.path.join(jobs, d), exist_ok=True)
            for f in os.scandir(os.path.join(jobs, d)):
                os.remove(f.path)
        for f in ("running.json", "control.json"):
            if os.path.exists(os.path.join(jobs, f)):
                os.remove(os.path.join(jobs, f))
        sender = sync.Sender(home, job["job_id"])
        self.ask("/worker/sync", {"job_id": job["job_id"], "about": self.about(False)})       # from here on it counts as started
        sync.write(os.path.join(jobs, "queue", job["job_id"] + ".json"), json.dumps(job, ensure_ascii=False).encode())
        env = {k: v for k, v in os.environ.items() if not k.startswith("PIAUTO_STATION")}
        env.update(PIAUTO_HOME=home, PIAUTO_PRODUCTION="1", PYTHONIOENCODING="utf-8")
        log.info("job %s of %s", job["job_id"], account)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        with open(os.path.join(home, "logs", "worker.log"), "ab") as out:
            p = subprocess.Popen(self.program, cwd=PROGRAM, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, creationflags=flags)
        state = {"account": account, "job_id": job["job_id"], "pid": p.pid}
        self.remember(state, sender)
        self.follow(state, sender, lambda: p.poll() is None)

    def remember(self, state, sender) -> None:
        sync.write(STATE, json.dumps({**state, "sender": sender.saved()}).encode())

    def go_on(self) -> None:
        """This program was started again while a job was being done, or its last records had not arrived yet."""
        try:
            with open(STATE, encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            return
        from .worker import _pid_alive
        log.info("job %s of %s is taken up again", state["job_id"], state["account"])
        sender = sync.Sender(self.home(state["account"]), state["job_id"], state.pop("sender"))
        self.follow(state, sender, lambda: _pid_alive(state["pid"]))

    def follow(self, state, sender, alive) -> None:
        home = sender.home
        control = os.path.join(home, "logs", "jobs", "control.json")
        command, silent, mine, ended = None, None, False, False

        def tell(what):
            sync.write(control, json.dumps({"command": what, "ts": datetime.now().isoformat(timespec="seconds")}).encode())

        def told():
            try:
                with open(control, encoding="utf-8") as f:
                    return json.load(f).get("command")
            except (OSError, ValueError):
                return None
        while True:
            if not ended and not alive():
                ended = True
                self.tidy(home)
            msg, kept = sender.collect()
            some = bool(msg["files"] or msg["lines"] or msg["documents"])
            msg.update(about=self.about(False), final=ended and not some)
            try:
                answer = json.loads(self.ask("/worker/sync", msg))
            except (OSError, http.client.HTTPException, Refused) as e:
                if isinstance(e, Refused) and e.status in (404, 410):      # the server gave this job up
                    log.error("job %s is not known to the server any more; its records stay in %s", state["job_id"], home)
                    if not ended:
                        tell("stop")
                        time.sleep(2)
                        continue
                    os.replace(STATE, STATE + ".lost")
                    return
                silent = silent or time.monotonic()
                if not ended and not mine and time.monotonic() - silent > PAUSE_AFTER and told() is None:
                    log.warning("the run is paused until the server is back")
                    tell("pause")
                    mine = True
                time.sleep(2)
                continue
            silent = None
            sender.arrived(kept, answer)
            if msg["final"]:
                os.remove(STATE)
                log.info("job %s is done and all its records are on the server", state["job_id"])
                return
            self.remember(state, sender)
            switch, path = answer.get("switch") or "", os.path.join(home, "config", "actions.yaml")
            if self.text(path) != switch:
                sync.write(path, switch.encode())
            if answer.get("control") and answer["control"] != command:
                command, mine = answer["control"], False
                if not ended:
                    tell(command["command"])
            elif mine:
                mine = False
                tell("resume")
            if not some:
                time.sleep(1.0)

    @staticmethod
    def text(path) -> str:
        try:
            with open(path, encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    @staticmethod
    def tidy(home) -> None:
        """Close the record of a job whose program ended in the middle of it."""
        if os.path.exists(os.path.join(home, "logs", "jobs", "running.json")):
            subprocess.run([sys.executable, "-c", "from piauto import worker; worker.clear_interrupted(0, every_run=True)"], cwd=PROGRAM,
                           env={**os.environ, "PIAUTO_HOME": home}, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    # --- a new program ------------------------------------------------------------------------------------
    def update(self, wanted: dict) -> bool:
        """Take over the program of the server. Only between two runs. It is used only when it is signed for this worker,
        complete, and can be loaded here; the one before is kept beside it."""
        import hmac
        import io
        import shutil
        import zipfile
        data = self.ask("/worker/program", method="GET", timeout=120)
        key = hashlib.sha256(self.cfg["token"].encode()).hexdigest().encode()
        if not hmac.compare_digest(hmac.new(key, data, "sha256").hexdigest(), str(wanted.get("signature"))):
            raise ValueError("the new program is not signed for this worker")
        new = os.path.join(PROGRAM, "update")
        shutil.rmtree(new, ignore_errors=True)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for name in z.namelist():
                if not re.fullmatch(r"piauto/(?:[A-Za-z0-9_]+/){0,4}[A-Za-z0-9_]+\.(?:py|html)", name):
                    raise ValueError(f"unexpected file {name!r}")
            z.extractall(new)
        if station.version(new) != wanted.get("version"):
            raise ValueError("the new program is not complete")
        test = subprocess.run([sys.executable, "-c", "import piauto.agent, piauto.worker, piauto.erpactions, piauto.erp.capture, piauto.erp.approve"],
                              cwd=new, env={**os.environ, "PIAUTO_HOME": new}, capture_output=True, text=True, timeout=120,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if test.returncode:
            raise ValueError("the new program cannot be loaded here: " + test.stderr[-300:])
        here, before = os.path.join(PROGRAM, "piauto"), os.path.join(PROGRAM, "piauto.before")

        def text(folder):
            with open(os.path.join(folder, "service.py"), "rb") as f:
                return f.read().replace(b"\r\n", b"\n")
        supervisor = text(here) != text(os.path.join(new, "piauto"))
        shutil.rmtree(before, ignore_errors=True)
        os.replace(here, before)
        try:
            os.replace(os.path.join(new, "piauto"), here)
        except OSError:
            os.replace(before, here)
            raise
        shutil.rmtree(new, ignore_errors=True)
        if supervisor:                                         # it ends, and Windows starts the new one within a minute
            sync.write(os.path.join(PROGRAM, "logs", "service.stop"), b"")
        log.info("updated to %s; it is started again", wanted["version"])
        return True

    # --- for ever --------------------------------------------------------------------------------------
    def run(self, rounds: int = 0) -> None:
        n = 0
        while not rounds or n < rounds:
            n += 1
            try:
                self.go_on()
                about, seen = self.about(True), self.records()
                got = json.loads(self.ask("/worker/next", {**about, "journal": seen[0]}))
                self.records(seen[1])
                if got.get("command"):
                    c = got["command"]
                    self.ask("/worker/answer", {"id": c["id"], "answer": desktop.look() if c["name"] == "look" else {}})
                elif got.get("update"):
                    if self.failed != got["update"].get("version"):
                        try:
                            if self.update(got["update"]):
                                return                         # piauto.service starts the new one
                        except (OSError, ValueError, subprocess.SubprocessError) as e:
                            self.failed = got["update"].get("version")      # not again and again; the panel says that it is older
                            log.error("not updated: %s", e)
                            journal.write("worker", "ERROR", f"The automation PC was not updated: {e}", pc=desktop.pc())
                    time.sleep(10)
                elif got.get("job"):
                    self.do(got)
            except Refused as e:
                time.sleep(60 if e.status == 401 else 5)       # 401: disconnected in the panel
            except (OSError, http.client.HTTPException):
                time.sleep(3)
            except Exception:  # noqa: BLE001 - the worker must keep running
                log.exception("something unexpected")
                journal.exception(sys.exc_info()[1], "The program of the automation PC met an error", pc=desktop.pc())
                time.sleep(5)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="piauto.agent")
    ap.add_argument("--pair", metavar="CODE")
    ap.add_argument("--server", metavar="URL", default="")
    a = ap.parse_args(argv)
    if a.pair:
        pair(a.server, a.pair)
        print("This PC is the automation worker now")
        return 0
    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = config()
    if not cfg:
        print("This PC is not connected as the worker")
        return 1
    Agent(cfg).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
