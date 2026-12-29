"""The screen as it was when every position in the ERP was measured: with a display scaling of 125%.

The ERP is an old Java program that does not know about display scaling. Windows draws it as for 100% and stretches the
finished picture. So on a PC with 100% it is the same window in every detail, 0.8 times as large. Instead of a second
set of positions, the code that works the ERP goes on in the measured ones, and here they are converted: a click goes
to the point times 0.8, a picture of the screen is stretched the way Windows would have done it.

With 125% nothing is converted: ``mouse()`` is pyautogui itself.
"""
from __future__ import annotations

import re

from .. import desktop


def factor() -> float:
    """Real pixels for one measured pixel."""
    now = desktop.scaling()
    return now / desktop.MEASURED if now else 1.0


class _Scaled:
    """pyautogui, asked and answered in measured positions."""

    def __init__(self, real, k):
        self.__dict__.update(_real=real, _k=k)

    def __getattr__(self, name):
        return getattr(self._real, name)

    def __setattr__(self, name, value):                      # e.g. FAILSAFE
        setattr(self._real, name, value)

    def _at(self, x, y):
        return (x, y) if x is None or y is None else (round(x * self._k), round(y * self._k))

    def click(self, x=None, y=None, *a, **k):
        return self._real.click(*self._at(x, y), *a, **k)

    def doubleClick(self, x=None, y=None, *a, **k):
        return self._real.doubleClick(*self._at(x, y), *a, **k)

    def moveTo(self, x=None, y=None, *a, **k):
        return self._real.moveTo(*self._at(x, y), *a, **k)

    def screenshot(self):
        from PIL import Image
        im = self._real.screenshot()
        return im.resize((round(im.width / self._k), round(im.height / self._k)), Image.BICUBIC)


def mouse():
    """Mouse, keyboard and picture of the screen."""
    import pyautogui
    k = factor()
    return pyautogui if k == 1 else _Scaled(pyautogui, k)


def enlarged(box, times):
    """The part ``box`` of the screen in grey, enlarged for text recognition. From the real pixels in one step: small
    letters that are enlarged twice are read wrong ("PI-" as "Pt-")."""
    import pyautogui
    from PIL import Image
    x0, y0, x1, y1 = box
    size, k = ((x1 - x0) * times, (y1 - y0) * times), factor()
    im = pyautogui.screenshot().convert("L")
    if k == 1:
        return im.crop((x0, y0, x1, y1)).resize(size, Image.LANCZOS)
    x0, y0, x1, y1 = max(0, round(x0 * k)), max(0, round(y0 * k)), round(x1 * k), round(y1 * k)
    return im.crop((x0, y0, x1, y1)).resize(size, Image.LANCZOS)


def as_printed(text: str) -> str:
    """At 100% the "I" of "PI-030427" is so thin that it is always read as "t". The ERP prints numbers in capitals, so
    a small "t" there can be nothing else. The "PI" before the name of a task gets lost in the same way. No digit and
    no other word is ever changed."""
    if factor() == 1:
        return text
    return re.sub(r"^\W{1,3}\s*(?=(?:Send Back To|Verified By) )", "PI ", re.sub(r"\bPt-(?=\d)", "PI-", text))


def rect(hwnd) -> tuple:
    """GetWindowRect in measured positions."""
    import win32gui
    k = factor()
    r = win32gui.GetWindowRect(hwnd)
    return r if k == 1 else tuple(round(v / k) for v in r)


def move(hwnd, x, y, w, h) -> None:
    import win32gui
    k = factor()
    win32gui.MoveWindow(hwnd, *((x, y, w, h) if k == 1 else (round(v * k) for v in (x, y, w, h))), True)


# The Java Save dialog opens in the middle of the ERP window. Its corner on the picture the positions were taken from.
DIALOG = (646, 294)


def in_dialog(hwnd, point) -> tuple:
    """A point measured in the Save dialog. On a PC with another scaling the dialog is looked up, in case it opened
    somewhere else."""
    if factor() == 1 or not hwnd:
        return tuple(point)
    left, top = rect(hwnd)[:2]
    dx, dy = left - DIALOG[0], top - DIALOG[1]
    return tuple(point) if max(abs(dx), abs(dy)) <= 25 else (point[0] + dx, point[1] + dy)
