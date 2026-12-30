"""Keeps the production panel running on this Windows PC and connected to the server on the LAN.

    pythonw -m piauto.service           # run until stopped (started and kept running by Windows: deploy/autostart.ps1)
    python -m piauto.service --stop     # end the panel and the connection; a run in progress goes on. deploy/autostart.ps1 -Remove ends it for good

It starts the panel in production mode, for this PC only, and an SSH connection through which the server
passes the users' requests on. Whatever ends is started again. It needs a signed-in, unlocked Windows desktop,
because the ERP is worked with the mouse and keyboard. While it runs, Windows does not go to sleep by itself:
the other users' requests are no mouse or keyboard input, and a sleeping PC is offline for all of them. The connection is described in config/service.yaml (see
config/service.example.yaml); without that file only the panel on this PC runs. On the PC of an Admin
config/station.yaml takes its place, on the worker of the server config/worker.yaml (piauto/agent.py): that PC asks the central panel for its user's requests (piauto/station.py). Record: logs/service.log.
"""
from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.request

import yaml

from . import agent, station

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CONFIG = os.path.join(ROOT, "config", "service.yaml")
LOGS = os.path.join(ROOT, "logs")
STOP = os.path.join(LOGS, "service.stop")
PORT = 8750
MUTEX = "Local\\piauto.service"               # one per Windows session
CHECK_SECONDS, FAILS = 10, 6                     # a panel that does not answer for a minute is started again
_WINDOWLESS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
log = logging.getLogger("piauto.service")


def connection() -> list:
    """The ssh command, or [] when no server is configured."""
    try:
        with open(CONFIG, encoding="utf-8") as f:
            c = yaml.safe_load(f) or {}
    except FileNotFoundError:
        return []
    server, port = str(c.get("server") or ""), c.get("server_port", 8751)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", server) or type(port) is not int:
        raise ValueError("config/service.yaml: server must be user@address and server_port a number")
    return ["ssh", "-N", "-T", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=20",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "-o", "StrictHostKeyChecking=yes",
            "-R", f"127.0.0.1:{port}:127.0.0.1:{PORT}", server]


def answers(port: int = PORT) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=8) as r:
            return b"piauto" in r.read(200)
    except (OSError, ValueError):
        return False


def keep_awake(on: bool = True) -> bool:
    """Ask Windows not to sleep for lack of input, as long as the calling thread lives. No setting is changed; the
    screen may still go dark. A closed lid, the power button and an empty battery are stronger."""
    if os.name != "nt":
        return False
    import ctypes
    continuous, system_required = 0x80000000, 0x00000001
    return bool(ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(continuous | (system_required if on else 0))))


def _bound():
    """A Windows job that ends the panel and the connection together with this program, also when it is killed: left over,
    they would keep the port and an old program in use. What they start themselves is not in it, so a run goes on."""
    if os.name != "nt":
        return None
    try:
        import win32job
        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] = (win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                                                       | win32job.JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK)
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        return job
    except Exception as e:                       # everything works without it, only leftovers are possible
        log.warning("the panel cannot be bound to this program: %s", e)
        return None


class Child:
    """One program that has to run. When it ends it is started again: at once, then after 5, 10, ... 60 seconds."""

    def __init__(self, name: str, command: list, env: dict = None):
        self.name, self.command, self.env = name, command, env
        self.p, self.started, self.tries, self.next = None, 0.0, 0, 0.0
        self.port = PORT                             # of the panel
        self.job = None                              # _bound()

    def tend(self, now: float) -> None:
        if self.p and self.p.poll() is None:
            if now - self.started > 120:
                self.tries = 0
            return
        if self.p:
            log.warning("%s ended (code %s)", self.name, self.p.returncode)
            self.p, self.next = None, now + min(60, 5 * self.tries)
            self.tries += 1
        if now < self.next:
            return
        with open(os.path.join(LOGS, f"service_{self.name}.log"), "a", encoding="utf-8") as out:
            try:
                self.p = subprocess.Popen(self.command, cwd=ROOT, env=self.env, stdin=subprocess.DEVNULL, stdout=out,
                                          stderr=subprocess.STDOUT, creationflags=_WINDOWLESS)
            except OSError as e:
                self.tries += 1
                self.next = now + min(60, 5 * self.tries)
                log.error("%s could not be started: %s", self.name, e)
                return
        if self.job:
            try:
                import win32job
                win32job.AssignProcessToJobObject(self.job, int(self.p._handle))
            except Exception as e:
                log.warning("%s cannot be bound to this program: %s", self.name, e)
        self.started = now
        log.info("%s started (pid %s)", self.name, self.p.pid)

    def end(self) -> None:
        if self.p and self.p.poll() is None:
            self.p.terminate()
            try:
                self.p.wait(10)
            except subprocess.TimeoutExpired:
                self.p.kill()


def _screen_is_taken():
    """The handle that says this Windows session has its automation, or None when another one is running. There is one
    mouse, one keyboard and one ERP window, so two programs, also of two accounts, must never work them at once."""
    if os.name != "nt":
        return True
    import win32api
    import win32event
    import winerror
    h = win32event.CreateMutex(None, False, MUTEX)
    return None if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS else h


def _only_one():
    """The open lock file, or None when another service is running."""
    f = open(os.path.join(LOGS, "service.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


def _children() -> list:
    python = re.sub(r"pythonw(\.exe)?$", r"python\1", sys.executable, flags=re.I)
    out = [Child("panel", [python, "-m", "piauto.web", "--host", "127.0.0.1", "--port", str(PORT)],
                 {**os.environ, "PIAUTO_PRODUCTION": "1", "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})]
    try:
        if agent.config():                       # the worker: it needs no panel of its own
            return [Child("agent", [python, "-m", "piauto.agent"], {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})]
        cfg = station.config()
        if cfg:                                  # the PC of an Admin: no accounts here, only the central panel is answered
            env = {**out[0].env, "PIAUTO_STATION_SECRET": secrets.token_urlsafe(32), "PIAUTO_CENTRAL": cfg["server"]}
            out[0].env, out[0].port = env, int(cfg.get("port") or PORT)
            out[0].command[-1] = str(out[0].port)
            return out + [Child("station", [python, "-m", "piauto.station"], env)]
        command = connection()
        if command:
            out.append(Child("connection", command))
        else:
            log.warning("config/service.yaml is missing: the panel can only be opened on this PC")
    except ValueError as e:
        log.error("%s", e)
    return out


def run() -> int:
    os.makedirs(LOGS, exist_ok=True)
    lock = _only_one()
    if lock is None:
        return 1
    h = logging.handlers.RotatingFileHandler(os.path.join(LOGS, "service.log"), maxBytes=2_000_000, backupCount=3,
                                             encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(h)
    log.setLevel(logging.INFO)
    if os.path.exists(STOP):
        os.remove(STOP)
    mine = _screen_is_taken()
    if mine is None:
        log.error("another P.I Pass Automation is already running in this Windows session. This one was not started")
        log.removeHandler(h)
        h.close()
        lock.close()
        return 1
    children, job = _children(), _bound()
    for c in children:
        c.job = job
        path = os.path.join(LOGS, f"service_{c.name}.log")
        if os.path.exists(path) and os.path.getsize(path) > 5_000_000:
            os.replace(path, path + ".1")
    log.info("service started")
    if not keep_awake():
        log.warning("Windows was not asked to stay awake: the panel is offline whenever this PC sleeps")
    silent, checked = 0, time.monotonic()
    try:
        while not os.path.exists(STOP):
            now = time.monotonic()
            for c in children:
                c.tend(now)
            if now - checked >= CHECK_SECONDS:
                silent = 0 if children[0].p is None or children[0].name != "panel" or answers(children[0].port) else silent + 1
                checked = time.monotonic()
                if silent >= FAILS:
                    log.error("the panel does not answer; it is started again")
                    children[0].end()
                    silent = 0
            time.sleep(1)
    finally:
        keep_awake(False)
        for c in children:
            c.end()
        log.info("service stopped")
        if os.path.exists(STOP):
            os.remove(STOP)
        lock.close()
        del mine
        log.removeHandler(h)
        h.close()
    return 0


def stop(seconds: float = 40) -> int:
    lock = _only_one()
    if lock is not None:
        lock.close()
        return 0                                 # not running
    open(STOP, "w").close()
    end = time.monotonic() + seconds
    while os.path.exists(STOP) and time.monotonic() < end:
        time.sleep(0.5)
    return int(os.path.exists(STOP))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(prog="piauto.service")
    ap.add_argument("--stop", action="store_true")
    sys.exit(stop() if ap.parse_args().stop else run())
