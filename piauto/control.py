"""Pause, resume and stop, honoured in the MIDDLE of a PI.

The panel writes the command to logs/jobs/control.json. While a job runs, its ``Gate`` is checked
before every click, every key press, every 0.05 s of every wait and at every processing stage, so the
mouse and keyboard are released at once instead of when the current PI is finished.

``clock`` replaces ``time`` and ``Hands`` wraps pyautogui in the code that drives the ERP. Without a
running job (tests, command line) both behave exactly like the originals.
"""
from __future__ import annotations

import threading
import time

TICK = 0.05


# BaseException on purpose: the capture code has many "except Exception" fallbacks, and none of them
# may swallow a stop.
class Stopped(BaseException):
    """The user pressed Stop."""


class Restart(BaseException):
    """After a pause the ERP no longer shows the screen this PI was on: start the PI again."""


_active = None


class Gate:
    """One per running job. ``read``/``clear``/``ask_pause`` access the command file."""

    def __init__(self, log, read, clear, ask_pause, sleep=time.sleep):
        self.log, self.read, self.clear, self.ask_pause, self._sleep = log, read, clear, ask_pause, sleep
        self.pauses = 0                 # how many pauses have ended
        self.away = 0.0                 # seconds spent paused; timeouts must not run out meanwhile
        self.on_resume = None           # puts the ERP back in front and checks the screen
        self.busy_with = ""             # set while a pause must wait, e.g. a password is being typed
        self._why, self._shown, self._told, self._seen = "", False, False, 0
        self._verify, self._verifying = None, False     # what must be true before the run may go on
        self._kind = ""                 # "erp_login": the panel asks for the login in a window of its own
        self._lock, self._done = threading.RLock(), threading.Event()
        self._owner = threading.current_thread()
        self._watcher = threading.Thread(target=self._watch, daemon=True)

    def __enter__(self):
        global _active
        _active, self.log.gate = self, self.check
        self._watcher.start()
        return self

    def __exit__(self, *_):
        global _active
        _active, self.log.gate = None, None
        self._done.set()
        self._watcher.join()

    def _watch(self):
        """Shows 'paused' at once even while a document is still being read or downloaded; the next
        step does not start."""
        while not self._done.wait(TICK * 2):
            try:
                self._sync()
            except OSError:
                pass

    def _sync(self):
        """Read the command and keep the run's visible state in line with it."""
        with self._lock:
            cmd = (self.read() or {}).get("command")
            # Only Resume ends a pause. A command file that cannot be read for a moment (Windows, while it is being
            # replaced) says nothing, and a Resume from before the pause was even shown has not been verified.
            if (cmd is None and (self._shown or self._verify)) or (cmd == "resume" and self._verify and not self._shown):
                cmd = "pause"
            if cmd == "resume" and self._verify and self._shown:
                if self._verifying or threading.current_thread() is not self._owner:
                    return "pause"                          # the run itself looks at the ERP first
                self._verifying = True
                try:
                    self._say("info", "Resume pressed: checking the ERP session", "resume_requested")
                    why = self._verify()
                finally:
                    self._verifying = False
                if (self.read() or {}).get("command") == "stop":
                    return "stop"
                if why:
                    self.clear()
                    self.ask_pause()
                    self._why = self.log.meta["pause_note"] = why
                    self.log.set_state("paused")
                    self._say("warning", "Not resumed: " + why, "resume_refused")
                    return "pause"
                self._say("info", "The ERP session is verified", "session_verified")
            if cmd == "pause" and self.busy_with:
                if not self._told:
                    self._told = True
                    self.log.info("control", f"Pause takes effect right after {self.busy_with}")
                return None
            if cmd == "pause" and not self._shown:
                self._shown = True
                why = self._why or "Paused by user"
                self.log.meta["pause_note"] = self._why
                self.log.meta["pause_kind"] = self._kind
                self.log.set_state("paused")
                self._say("warning", why, "session_lost" if self._kind else "paused")
            elif cmd == "resume":
                self.clear()
                if self._shown:
                    self._shown, self._why, self._verify, self._kind = False, "", None, ""
                    self.log.meta.pop("pause_note", None)
                    self.log.meta.pop("pause_kind", None)
                    self.pauses += 1
                    self.log.set_state("running")
                    self._say("info", "Resumed by user", "resumed")
                return None
            return cmd

    def _say(self, level, message, event):
        """On record with the kind of event and the ERP user the run belongs to, so that it can be found again."""
        getattr(self.log, level)("control", message, detail={"event": event, "erp_user": self.log.meta.get("erp_user") or ""})

    def check(self):
        """Return at once, wait while paused, or raise ``Stopped``."""
        if threading.current_thread() is not self._owner or self._verifying:
            return
        cmd = self._sync()
        if cmd == "pause":
            t = time.time()
            while cmd == "pause":
                self._sleep(TICK)
                cmd = self._sync()
            self.away += time.time() - t
        if cmd == "stop":
            raise Stopped()
        if self._seen != self.pauses:
            self._seen = self.pauses
            if self.on_resume:
                self.on_resume()


def check():
    if _active:
        _active.check()


def pauses() -> int:
    return _active.pauses if _active else 0


def on_resume(fn):
    if _active:
        _active.on_resume = fn


def hold(why: str, verify=None, kind: str = "") -> bool:
    """Pause the run ourselves and tell the user why. False when no job is running. ``verify`` is asked
    when Resume is pressed: it returns '' when the run may go on, else why it stays paused."""
    if not _active:
        return False
    _active.on_resume, _active.busy_with = None, ""
    _active._why, _active._verify, _active._kind = why, verify, kind
    _active.ask_pause()
    _active.check()
    return True


class _Clock:
    """Stands in for the ``time`` module."""
    wall = staticmethod(time.time)

    @staticmethod
    def time():
        return time.time() - (_active.away if _active else 0.0)

    def sleep(self, seconds):
        if not _active:
            time.sleep(seconds)
            return
        end = self.time() + seconds
        while True:
            _active.check()
            left = end - self.time()
            if left <= 0:
                return
            time.sleep(min(left, TICK))


clock = _Clock()


class Hands:
    """pyautogui, checked before every single click and key."""

    def __init__(self, real, timer=clock):
        self._real, self._timer = real, timer

    def __getattr__(self, name):
        return getattr(self._real, name)

    def click(self, *a, **k):
        check()
        self._real.click(*a, **k)

    def doubleClick(self, *a, **k):
        check()
        self._real.doubleClick(*a, **k)

    def hotkey(self, *a, **k):
        check()
        self._real.hotkey(*a, **k)

    def press(self, key, presses=1, interval=0.0):
        for _ in range(presses - 1):
            check()
            self._real.press(key, _pause=False)
            self._timer.sleep(interval)
        check()
        self._real.press(key)

    def typewrite(self, text, interval=0.0):
        for ch in text:
            check()
            self._real.typewrite(ch, _pause=False)
            self._timer.sleep(interval)
        self._timer.sleep(0.1)

    def fill(self, x, y, text, *, wipe, interval):
        """Click a field, empty it and type ``text``. Interrupted by a pause, it is done again from
        the click, so a half-typed value is never used."""
        while True:
            n = pauses()
            self.click(x, y)
            self._timer.sleep(0.3)
            self.hotkey("ctrl", "a")
            self.press("delete")
            self._timer.sleep(0.1)
            self.press("end")                                # for fields that ignore Ctrl+A
            self.press("backspace", presses=wipe, interval=0.01)
            self._timer.sleep(0.2)
            self.typewrite(text, interval=interval)
            self._timer.sleep(0.3)
            if pauses() == n:
                return
