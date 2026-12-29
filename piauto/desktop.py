"""Which PC and which Windows session this program works in, and whether its mouse and keyboard reach the ERP there.

A program can only see and work the desktop of its own Windows session. Over VNC that is the session on the screen of
the PC, which is what is wanted. It does not work in a session that is disconnected (a closed Remote Desktop, or
another user on the screen), while the desktop is locked, or when the ERP is open in another user's session.
Everything here only reads.
"""
from __future__ import annotations

import os
import platform

# Every position in the ERP was measured with a display scaling of 125% (capture.py, approve.py). erp/view.py converts
# them for the other ones named here; with a scaling that was never tried the bot clicks nothing.
MEASURED, SCALES = 125, (100, 125)
NEEDED = (1600, 980)                      # measured: the ERP window is 1280 x 920 and is put at 320, 60 (capture.FRAME)


def pc() -> str:
    return os.environ.get("COMPUTERNAME") or platform.node() or "this PC"


def _session() -> int:
    import win32ts
    return win32ts.ProcessIdToSessionId(os.getpid())


def _on_screen() -> bool:
    """Our session is the active one: on the screen of the PC (with or without VNC) or in an open Remote Desktop."""
    import win32ts
    return win32ts.WTSQuerySessionInformation(0, _session(), win32ts.WTSConnectState) == win32ts.WTSActive


def _locked() -> bool:
    """Windows gives nobody the desktop while it is locked or asks for an administrator's consent."""
    import ctypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.OpenInputDesktop.restype = ctypes.c_void_p
    h = user32.OpenInputDesktop(0, False, 0x0001 | 0x0100)            # read objects, switch desktop
    if not h:
        return True
    name = ctypes.create_unicode_buffer(64)
    user32.GetUserObjectInformationW(ctypes.c_void_p(h), 2, name, ctypes.sizeof(name), None)
    user32.CloseDesktop(ctypes.c_void_p(h))
    return name.value.lower() != "default"


def _java_sessions() -> set:
    """The Windows sessions in which a Java program, like the ERP, is running."""
    import win32ts
    return {s for s, _, name, _ in win32ts.WTSEnumerateProcesses(0, 1)
            if (name or "").lower() in ("java.exe", "javaw.exe", "jp2launcher.exe")}


def scaling() -> int:
    """The display scaling of the main screen in percent, 0 when it is not known."""
    import ctypes
    from ctypes import wintypes
    user32, value = ctypes.WinDLL("user32"), ctypes.c_int()
    user32.MonitorFromPoint.restype = ctypes.c_void_p
    user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
    main = ctypes.c_void_p(user32.MonitorFromPoint(wintypes.POINT(0, 0), 1))
    return value.value if ctypes.WinDLL("shcore").GetScaleFactorForMonitor(main, ctypes.byref(value)) == 0 else 0


def wrong_scaling() -> str:
    now = scaling()
    return "" if now in (0, *SCALES) else (
        f"The display scaling of {pc()} is {now}%, but the automation knows only {' and '.join(f'{s}%' for s in SCALES)}: the ERP is drawn in another "
        f"size and cannot be read or clicked safely. On {pc()} open Settings > System > Display and set Scale to 100%.")


def trouble() -> str:
    """'' when mouse and keyboard reach the desktop, else what a person has to do. What cannot be found out is not
    a reason to stop."""
    if os.name != "nt":
        return ""
    try:
        if not _on_screen():
            return (f"The automation on {pc()} runs in a Windows session that is not on the screen. Sign in to {pc()} as the "
                    "Windows user who runs it, at the PC or through VNC, and keep that session open.")
        if _locked():
            return f"The desktop of {pc()} is locked. Unlock it, at the PC or through VNC, and leave it unlocked during the run."
        return wrong_scaling()
    except Exception:  # noqa: BLE001
        pass
    return ""


def no_erp() -> str:
    """Why there is no ERP window, for a person who may sit at another PC."""
    try:
        if os.name == "nt" and _java_sessions() - {_session()} - {0}:
            return (f"The ERP is open on {pc()} in the session of another Windows user. The automation works only in its own "
                    "session: open the ERP there.")
    except Exception:  # noqa: BLE001
        pass
    return f"The ERP window is not open on {pc()}, the PC on which this automation works. An ERP open on another PC cannot be used."


def screen() -> tuple:
    """Real pixels of the main screen, whatever the display scaling."""
    import win32api
    import win32con
    m = win32api.EnumDisplaySettings(None, win32con.ENUM_CURRENT_SETTINGS)
    return m.PelsWidth, m.PelsHeight


def where() -> str:
    """For the log of a run."""
    try:
        return f"Working on {pc()}, Windows session {_session()}" + (" on the screen" if _on_screen() else ", not on the screen")
    except Exception:  # noqa: BLE001
        return f"Working on {pc()}"


def report() -> dict:
    """What the panel shows about the PC that does the work."""
    from .erp import capture as cap
    from .extract import ocr
    out = {"pc": pc(), "erp": False, "trouble": trouble(), "say": []}
    try:
        out["erp"] = bool(cap._find_forms_hwnd())
        w, h = out["screen"] = list(screen())
        out["scaling"] = scaling()
        least = [round(v * (out["scaling"] or MEASURED) / MEASURED) for v in NEEDED]
        if w < least[0] or h < least[1]:
            out["say"].append(f"The main screen of {pc()} has {w} x {h} pixels. The automation needs at least {least[0]} x {least[1]}.")
        if not ocr.available():
            out["say"].append("Text recognition (Tesseract) is not installed there, so the ERP screen cannot be read.")
    except Exception:  # noqa: BLE001 - not on Windows
        pass
    if out["trouble"]:
        out["say"].insert(0, out["trouble"])
    elif not out["erp"]:
        out["say"].append(no_erp())
    out["ready"] = not out["say"]
    return out


def look() -> dict:
    """``report`` and a look at the ERP window itself: is it at its size, and does it show the PI Register? Brings the
    window to the front; clicks and types nothing."""
    from .erp import capture as cap
    out = report()
    if not out["ready"]:
        return out
    import pyautogui  # noqa: F401 - from here on real pixels are counted
    x0, y0, x1, y1 = cap._focus_frame(cap._find_forms_hwnd())
    out["window"] = [x1 - x0, y1 - y0]
    shows = cap._screen(x0, y0)
    cap.give_back()
    if abs(x1 - x0 - cap.FRAME["w"]) > 12 or abs(y1 - y0 - cap.FRAME["h"]) > 12:
        out["say"].append(f"The ERP window could not be set to its size ({x1 - x0} x {y1 - y0} instead of "
                          f"{cap.FRAME['w']} x {cap.FRAME['h']} pixels). Close the ERP, open it again and check once more.")
    elif shows != "register":
        out["say"].append("The PI Register was not recognised in the ERP window. Open it with the submitted list. If it is open, close the "
                          "ERP and open it again, and check once more.")
    out["ready"] = not out["say"]
    return out
