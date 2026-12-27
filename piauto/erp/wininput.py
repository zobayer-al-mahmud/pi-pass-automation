"""Background-friendly Win32 input and condition-based waiters for the legacy Java 6 ERP.

The old pipeline drove the Oracle Forms window with foreground ``pyautogui`` moves + fixed
``time.sleep``s: it needed the ERP window focused, stole the cursor, and broke whenever the window
lost focus, the screen refreshed, or a dialog was slow. This module replaces that with:

  * **Keyboard-first navigation.** Oracle Forms is fully keyboard-drivable (Tab/Enter/F-keys/
    accelerators). Keystrokes are far more reliable than pixel clicks on the AWT canvas and don't
    depend on cursor position.
  * **Condition-based waits.** Instead of ``sleep(5)`` and hoping, we poll a predicate (window
    present, title changed, a file arrived) until it is true or a timeout elapses. Robust to
    variable ERP loading delays and screen refreshes.
  * **Background send where it works.** ``PostMessage``-based keystrokes queue input to a specific
    window handle without it being the foreground window, so automation keeps going when the ERP
    isn't the active/clicked window.

IMPORTANT REALITY (validated earlier): synthetic *mouse* messages (``WM_LBUTTONDOWN`` etc.) posted
to a Java 6 AWT/Forms canvas are unreliable — the canvas ignores most of them. So the reliable
background path is: get PDFs over HTTP (see ``httpcapture``), and use keyboard navigation here only
for the few Forms steps that have no HTTP equivalent, bringing the window up just-in-time when a
step genuinely requires focus. The pure waiter/retry helpers below carry NO Windows dependency and
are unit-tested on any OS; the Win32 helpers import ``win32*`` lazily so this module imports safely
on non-Windows / CI.
"""
from __future__ import annotations

import time

# --- pure, OS-independent helpers (unit-tested on any platform) --------------


def wait_for(predicate, *, timeout: float = 30.0, interval: float = 0.5,
             clock=time.monotonic, sleep=time.sleep):
    """Poll ``predicate()`` until it returns a truthy value or ``timeout`` seconds elapse.

    Returns the truthy value on success, or None on timeout. ``clock`` and ``sleep`` are injectable
    so tests run instantly with a fake clock. This is the condition-based replacement for fixed
    sleeps: callers pass a cheap check (window exists? title changed? PDF on disk?) and get robust
    behaviour across variable ERP loading delays — never waiting longer than needed, never giving up
    too early."""
    deadline = clock() + timeout
    while True:
        try:
            val = predicate()
        except Exception:
            val = None
        if val:
            return val
        if clock() >= deadline:
            return None
        sleep(interval)


def retry(fn, *, attempts: int = 3, backoff: float = 1.0, exceptions=(Exception,),
          sleep=time.sleep, on_error=None):
    """Call ``fn()`` up to ``attempts`` times, with linear backoff between tries. Returns fn()'s
    value on first success; re-raises the last exception if every attempt fails. ``on_error(attempt,
    exc)`` is an optional hook for logging each failure. Used to make individual Forms/HTTP steps
    self-healing instead of aborting a whole run on one transient hiccup."""
    last = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except exceptions as e:  # noqa: BLE001
            last = e
            if on_error:
                on_error(attempt, e)
            if attempt < attempts:
                sleep(backoff * attempt)
    raise last


# --- Win32-backed helpers (import win32* lazily; no-op/raise off Windows) -----

# Virtual-key codes for the keys Forms navigation needs.
VK = {
    "ENTER": 0x0D, "TAB": 0x09, "ESC": 0x1B, "SPACE": 0x20,
    "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
    "F7": 0x76, "F8": 0x77, "F9": 0x78, "F10": 0x79, "F11": 0x7A, "F12": 0x7B,
    "DOWN": 0x28, "UP": 0x26, "LEFT": 0x25, "RIGHT": 0x27,
    "HOME": 0x24, "END": 0x23, "PGDN": 0x22, "PGUP": 0x21,
}
_WM_KEYDOWN = 0x0100
_WM_KEYUP = 0x0101
_WM_CHAR = 0x0102


def _require_win32():
    try:
        import win32gui  # noqa: F401
        import win32con  # noqa: F401
        import win32api  # noqa: F401
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            "win32 extensions (pywin32) not available — Windows-only; install pywin32 on the ERP "
            "host. All pure waiter/retry helpers work without it."
        ) from e


def find_window(title_substr: str):
    """Return the HWND of the first top-level window whose title contains ``title_substr`` (case-
    insensitive), or None. Used as a ``wait_for`` predicate to detect the ERP / a Preview dialog
    without any fixed sleep."""
    _require_win32()
    import win32gui
    needle = title_substr.lower()
    found = []

    def _cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd):
            t = win32gui.GetWindowText(hwnd) or ""
            if needle in t.lower():
                found.append(hwnd)
    win32gui.EnumWindows(_cb, None)
    return found[0] if found else None


def window_title(hwnd) -> str:
    _require_win32()
    import win32gui
    return win32gui.GetWindowText(hwnd) or ""


def post_key(hwnd, vk, *, char: str = None):
    """Queue a single key press to ``hwnd`` via PostMessage, WITHOUT making it the foreground window
    (background send). ``vk`` is a virtual-key code (see ``VK``); pass ``char`` to also post a
    WM_CHAR for a printable character. Returns True if posted.

    NOTE: background PostMessage is reliable for keyboard input to most windows but NOT for mouse
    clicks on the Java 6 AWT canvas — do not use this for clicking grid rows; prefer the HTTP path.
    """
    _require_win32()
    import win32api
    import win32gui
    win32api.PostMessage(hwnd, _WM_KEYDOWN, vk, 0)
    if char is not None:
        win32gui.PostMessage(hwnd, _WM_CHAR, ord(char), 0)
    win32api.PostMessage(hwnd, _WM_KEYUP, vk, 0)
    return True


def send_keys(hwnd, keys, *, gap: float = 0.05, sleep=time.sleep):
    """Post a sequence of named keys (from ``VK``) to ``hwnd`` in order, with a small gap so Forms
    processes each. ``keys`` is an iterable of VK names, e.g. ["TAB", "TAB", "ENTER"]."""
    for name in keys:
        vk = VK[name.upper()] if isinstance(name, str) else name
        post_key(hwnd, vk)
        sleep(gap)
    return True


def focus_window(hwnd):
    """Bring ``hwnd`` to the foreground — used only just-in-time for the rare Forms step that cannot
    be done in the background. Best-effort: Windows may refuse a focus steal, which is fine because
    the keyboard posts above do not require foreground."""
    _require_win32()
    import win32gui
    try:
        win32gui.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


def wait_for_window(title_substr: str, *, timeout: float = 30.0, interval: float = 0.5,
                    sleep=time.sleep, clock=time.monotonic):
    """Convenience: wait_for(find_window(title)) — block until the named window appears, or None."""
    return wait_for(lambda: find_window(title_substr), timeout=timeout, interval=interval,
                    sleep=sleep, clock=clock)
