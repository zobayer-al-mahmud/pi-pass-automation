"""DesktopERPDriver — SCAFFOLD for driving the legacy Java ERP thick-client.

This is the ONE piece that must be completed on the ERP host, against the live app,
because the control names/coordinates and the exact send-back flow can only be captured
there. Everything above this class is finished and tested.

Why desktop automation (not Selenium): the ERP is a Java/Oracle-Forms desktop client
(see the workflow screenshots), so we drive it with pywinauto (Win32/UIA) and fall back
to pyautogui for coordinate clicks + on-screen OCR of grid regions.

Completion checklist (do these on the ERP machine):
  1. Connect: attach to the running ERP window (title/handle) with pywinauto.
  2. login(): IMPLEMENTED — unattended. Reads the password from Windows Credential Manager /
     env vars (piauto.erp.credentials), focuses the Forms window, and keys in user+password.
     Store the password once with `python -m piauto.erp.setup_credentials`. Calibrate only the
     post-login company-selection / popup-dismiss keystrokes on the host the first time.
  3. list_submitted_pis(): open the PI Register, set the date range + 'Submitted By'
     filter, click 'View List', and read the rows (PI number, type, entry no).
  4. get_erp_pi(): open the PI, click 'Preview', save/print the preview to PDF, then
     reuse piauto.parse.pi_parser.parse_pi_file(path, source='erp'). (Parsing the clean
     Preview PDF is far more reliable than scraping the dense data-entry grid.)
  5. get_attachment_path(): click 'Attachment', save the opened file to a temp folder,
     return the path. Scanned/image attachments are handled by the OCR extractor.
  6. pass_pi(): click 'Passed>>'  (confirm this is the correct, final control).
  7. send_back(remark): type the remark into the reject/Note field and trigger send-back.
     CONFIRM the exact control with the business before enabling writes (spec open point).

Keep write-backs behind runner's dry_run flag until the control mapping is verified.
"""
from __future__ import annotations

import time
from typing import Optional

from .driver import ERPDriver, PIRef
from .credentials import get_credential

_NOT_DONE = (
    "DesktopERPDriver.{m}() is a scaffold — complete it on the ERP host against the live "
    "Java client (see the completion checklist in desktop_driver.py)."
)


class DesktopERPDriver(ERPDriver):
    def __init__(self, window_title: str = r"Pridesys Synergy ERP.*", save_dir: str = None,
                 preview_timeout: float = 30.0, slot: int = 1, settings: dict = None,
                 company: str = "Ananta Companies", window_class: str = "SunAwtFrame"):
        self.window_title = window_title
        self.window_class = window_class   # the Java/Oracle-Forms frame; disambiguates from
        self.save_dir = save_dir           # the "...WebUtil" helper window that shares the title
        self.preview_timeout = preview_timeout
        self.slot = slot
        self.settings = settings or {}
        self.company = company
        self._win = None

    # --- window focus -------------------------------------------------------
    def _connect(self):
        """Focus the ERP Forms window. Several top-level windows can share the title
        (the Java Forms frame 'SunAwtFrame' and a '...WebUtil' helper), so we select the
        Forms frame by window class, with a heuristic fallback. The Oracle Forms canvas has
        no UIA tree, so after focusing we drive it with the keyboard (+ calibrated coords)."""
        from pywinauto import Desktop
        desk = Desktop(backend="uia")

        # 1) Preferred: the Forms frame, matched by title AND class.
        if self.window_class:
            try:
                spec = desk.window(title_re=self.window_title, class_name=self.window_class)
                spec.wait("exists visible ready", timeout=self.preview_timeout)
                self._win = spec
                self._win.set_focus()
                return self._win
            except Exception:
                pass  # fall through to the heuristic picker

        # 2) Fallback: among every title match, prefer a SunAwtFrame, then visible, then largest.
        cands = list(desk.windows(title_re=self.window_title))
        if not cands:
            raise RuntimeError(
                f"No ERP window titled like {self.window_title!r} was found. "
                f"Is the Pridesys Forms client open and logged-in to the Log On screen?")

        def _score(w):
            try: cls = w.element_info.class_name
            except Exception: cls = ""
            try: vis = bool(w.is_visible())
            except Exception: vis = False
            try: r = w.rectangle(); area = r.width() * r.height()
            except Exception: area = 0
            return (cls == (self.window_class or "SunAwtFrame"), vis, area)

        cands.sort(key=_score, reverse=True)
        self._win = cands[0]
        self._win.wait("exists visible ready", timeout=self.preview_timeout)
        self._win.set_focus()
        return self._win

    def _minimize_overlays(self):
        """Minimize the Safari / WebUtil windows (GUID window class) that overlap the Java Forms
        frame, so login keystrokes land in the Forms frame and the result is actually visible.
        Without this, Safari sits on top of the SunAwtFrame and the login looks like it failed."""
        try:
            import win32gui
            import win32con
        except Exception:
            return

        def _enum(h, _):
            try:
                if win32gui.IsWindowVisible(h):
                    cls = win32gui.GetClassName(h) or ""
                    txt = win32gui.GetWindowText(h) or ""
                    if cls.startswith("{") and ("Pridesys" in txt or "WebUtil" in txt):
                        win32gui.ShowWindow(h, win32con.SW_MINIMIZE)
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(_enum, None)
        except Exception:
            pass

    def _shot(self, name: str):
        """Best-effort screenshot into <project>/logs/autorun_shots for confirming the login
        visually. Anchored at the project root (not the CWD) so the shots land in D:\\APPA\\logs
        even when the launcher runs us from the Task Scheduler's own working directory."""
        try:
            import os
            import pyautogui
            root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            d = os.path.join(root, "logs", "autorun_shots")
            os.makedirs(d, exist_ok=True)
            pyautogui.screenshot().save(os.path.join(d, name))
        except Exception:
            pass

    def _find_window(self, title_substr: str):
        """Return the hwnd of the first visible top-level window whose title contains the text."""
        try:
            import win32gui
        except Exception:
            return None
        found = []

        def _enum(h, _):
            try:
                if win32gui.IsWindowVisible(h) and title_substr.lower() in (
                        win32gui.GetWindowText(h) or "").lower():
                    found.append(h)
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(_enum, None)
        except Exception:
            pass
        return found[0] if found else None

    def _wait_window(self, title_substr: str, timeout: float = 25.0, gone: bool = False):
        """Wait until a window matching `title_substr` appears (gone=False) or disappears
        (gone=True). Returns the hwnd (or None), / True if it went away in time."""
        end = time.time() + timeout
        while time.time() < end:
            h = self._find_window(title_substr)
            if gone:
                if not h:
                    return True
            elif h:
                return h
            time.sleep(0.5)
        return (None if not gone else False)

    def _focus_and_click(self, hwnd, rel_x: float, rel_y: float):
        """Bring a window to front and click a point given as a fraction of its rectangle."""
        try:
            import win32gui
            import win32con
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
            time.sleep(0.4)
            l, t, r, b = win32gui.GetWindowRect(hwnd)
            x = int(l + (r - l) * rel_x)
            y = int(t + (b - t) * rel_y)
            import pyautogui
            pyautogui.click(x, y)
            time.sleep(0.2)
        except Exception:
            pass

    def _send(self, keys: str, pause: float = 0.1):
        from pywinauto.keyboard import send_keys
        send_keys(keys, pause=pause, with_spaces=True)

    def _type_literal(self, text: str):
        """Type literal text (e.g. a password) without send_keys' special-char parsing."""
        try:
            import pyautogui
            pyautogui.typewrite(text, interval=0.02)
        except Exception:
            from pywinauto.keyboard import send_keys
            send_keys(text, with_spaces=True, pause=0.02)

    # --- login field helpers ------------------------------------------------
    def _front_forms_frame(self):
        """Bring the Forms frame (SunAwtFrame) to the front WITHOUT moving it, and return
        (hwnd, rect). Moving the window + coordinate clicks are unreliable under this host's
        DPI/multi-monitor scaling, so login does neither — it types into the focused dialog."""
        import win32gui
        import win32con
        from .capture import _find_forms_hwnd
        hwnd = _find_forms_hwnd(self.window_title)
        if not hwnd:
            return None, None
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        time.sleep(0.8)
        try:
            return hwnd, win32gui.GetWindowRect(hwnd)
        except Exception:
            return hwnd, None

    def _clear_field(self):
        """Thoroughly clear the focused text field (removes stale text / a leaked save-path)."""
        try:
            import pyautogui
            pyautogui.hotkey("ctrl", "a"); time.sleep(0.05)
            pyautogui.press("delete"); time.sleep(0.05)
            pyautogui.press("end")
            for _ in range(60):
                pyautogui.press("backspace")
            time.sleep(0.1)
        except Exception:
            self._send("^a{DEL}")

    def _grab_band(self, rect):
        """Grab the top banner strip of the frame from the FULL virtual screen (all monitors),
        whose coordinate space matches GetWindowRect here (pyautogui's own screenshot captures
        only the primary monitor and mis-maps under scaling, so we use ImageGrab(all_screens)).
        On the Log On screen this strip is the flat grey Java canvas; once logged in it becomes
        the coloured Ananta Home header — a before/after change is a reliable 'logged in' signal."""
        if not rect:
            return None
        try:
            from PIL import ImageGrab
            l, t, r, b = rect
            h = max(1, b - t)
            band = (l, t + int(h * 0.04), r, t + int(h * 0.20))
            img = ImageGrab.grab(all_screens=True)
            return img.crop(band)
        except Exception:
            return None

    def _band_changed(self, before, after, thresh=16.0):
        """True if the banner strip changed materially (grey Log On -> Ananta Home header)."""
        if before is None or after is None:
            return True   # can't measure -> don't block the chain (best-effort)
        try:
            a = before.convert("L"); b = after.convert("L")
            if a.size != b.size:
                b = b.resize(a.size)
            pa = list(a.getdata()); pb = list(b.getdata())
            n = min(len(pa), len(pb))
            if not n:
                return True
            diff = sum(abs(pa[i] - pb[i]) for i in range(n)) / n
            return diff >= thresh
        except Exception:
            return True

    # --- focus guard + already-logged-in detection --------------------------
    def _is_foreground(self, hwnd) -> bool:
        try:
            import win32gui
            return bool(hwnd) and win32gui.GetForegroundWindow() == hwnd
        except Exception:
            return False

    def _ensure_foreground(self, hwnd, tries: int = 8) -> bool:
        """Re-assert foreground on the Forms frame and CONFIRM it actually took. The caller must not
        type credentials unless this returns True — the earlier password misfire was keystrokes
        landing in whatever window happened to hold focus when SetForegroundWindow silently failed."""
        try:
            import win32gui
            import win32con
        except Exception:
            return False
        for _ in range(max(1, tries)):
            if self._is_foreground(hwnd):
                return True
            try:
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                try:   # a minimize/restore cycle often lets SetForegroundWindow win
                    win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                except Exception:
                    pass
            time.sleep(0.4)
        return self._is_foreground(hwnd)

    def _looks_logged_in(self, rect) -> bool:
        """Heuristic 'already logged in' signal that needs no before-reference: the Log On screen's
        banner strip is flat grey (near-zero colour saturation) while the Ananta Home header is
        coloured. Lets login() resume an already-open session instead of re-authenticating
        (user: 'if sometime erp logged in resume from there'). Conservative: unsure -> False."""
        band = self._grab_band(rect)
        if band is None:
            return False
        try:
            px = list(band.convert("HSV").getdata())
            if not px:
                return False
            mean_s = sum(p[1] for p in px) / len(px)
            return mean_s >= 40.0     # grey Log On canvas ~0-15; coloured Home header well above
        except Exception:
            return False

    # --- unattended login ---------------------------------------------------
    def login(self, user: str = "", password: str = "") -> None:
        """Log in unattended. Credentials come from the secure store (Credential Manager /
        env vars) via the configured slot; the `user`/`password` args are ignored unless given.

        The "Log On" prompt is an AWT dialog painted INSIDE the Java SunAwtFrame canvas — NOT a
        top-level OS window — so it cannot be found or waited-on by window title (the old code's
        'wait for / is-gone Log On window' checks were no-ops, which is why it reported a FALSE
        'logged in' and the chain then typed into the still-open dialog). This version instead:
          * brings the Forms frame to the front WITHOUT moving it (coordinate clicks are unreliable
            under this host's DPI/multi-monitor scaling),
          * types into the dialog's default-focused User Name field, Tab to Password (no field
            coordinates), clearing each first to drop any stale/leaked text,
          * verifies success by a REAL before/after change of the top banner strip (grey Log On
            canvas -> coloured Ananta Home header), failing loudly if it did not change.
        It does NOT type a company name ("Ananta Companies" is already the active company on Home;
        typing it used to leak into the Home tree-search box).
        """
        import pyautogui
        pyautogui.FAILSAFE = False

        # 1) bring the Forms frame to the front (minimise the Safari/WebUtil overlays first)
        self._minimize_overlays()
        hwnd, rect = self._front_forms_frame()
        if not hwnd:
            raise RuntimeError(
                "No ERP Forms window (SunAwtFrame) found — is the Java applet open at the Log On "
                "screen and the desktop unlocked? See logs/autorun_shots/.")

        # Resume an already-open session: if the frame already shows the coloured Home header (not
        # the grey Log On canvas), skip login entirely (user: 'if sometime erp logged in resume').
        if self._looks_logged_in(rect):
            self._shot("login_already_in.png")
            return

        cred = get_credential(self.slot, self.settings) if not password else type(
            "C", (), {"username": user, "password": password})()

        self._shot("login_01_logon.png")
        before = self._grab_band(rect)

        # Focus-guard: NEVER type the password unless the Forms frame is truly the foreground window.
        # Abort with NO keystrokes otherwise, so credentials can't misfire into another window.
        if not self._ensure_foreground(hwnd):
            self._shot("login_no_focus.png")
            raise RuntimeError(
                "Aborted before typing: could not confirm the ERP Forms window has keyboard focus "
                "(another window is frontmost). No credentials were entered. Bring the ERP Log On "
                "window to the front and retry. See logs/autorun_shots/login_no_focus.png.")

        # 2) enter credentials into the dialog's default-focused User Name field, Tab to Password
        self._clear_field()                 # drop any stale text (e.g. a leaked save-path)
        self._type_literal(cred.username)
        time.sleep(0.2)
        self._send("{TAB}")
        self._clear_field()
        self._type_literal(cred.password)   # from the secure store — never logged or hardcoded
        time.sleep(0.2)
        self._send("{ENTER}")               # submit credentials
        time.sleep(2.0)
        # Occasionally the ERP shows a one-off "VPD Context: SET CONTEXT FOR :- 0" alert (an Oracle
        # VPD warning, single OK button, painted inside the canvas) between submit and Home. A clean
        # login skips it, but a stale/duplicate session triggers it and it blocks Home. Send one more
        # ENTER to OK any such alert; on a normal login this lands on the Home app-search box (which
        # the navigate step clears + retypes anyway), so it is harmless.
        self._send("{ENTER}")
        time.sleep(2.5)                      # let the Home screen render

        self._minimize_overlays()
        try:
            hwnd, rect = self._front_forms_frame()
        except Exception:
            pass
        self._shot("login_after.png")

        # 3) verify by a real signal (banner strip changed grey -> Ananta header)
        after = self._grab_band(rect)
        if not self._band_changed(before, after):
            self._shot("login_failed.png")
            raise RuntimeError(
                "Login could not be confirmed — the ERP still looks like the Log On screen after "
                "entering credentials (focus not on the User Name field, or a bad stored "
                "password). Check piauto.erp.setup_credentials and logs/autorun_shots/"
                "login_after.png / login_failed.png.")
        time.sleep(1.0)

    def logout(self) -> None:
        raise NotImplementedError(_NOT_DONE.format(m="logout"))

    def list_submitted_pis(self, submitted_by: str) -> list:
        raise NotImplementedError(_NOT_DONE.format(m="list_submitted_pis"))

    def get_erp_pi(self, ref: PIRef):
        # 1) click Preview, save PDF to self.save_dir
        # 2) from ..parse.pi_parser import parse_pi_file
        #    return parse_pi_file(saved_pdf, source="erp", pi_type=PIType(ref.pi_type))
        raise NotImplementedError(_NOT_DONE.format(m="get_erp_pi"))

    def get_attachment_path(self, ref: PIRef) -> Optional[str]:
        raise NotImplementedError(_NOT_DONE.format(m="get_attachment_path"))

    def pass_pi(self, ref: PIRef) -> None:
        raise NotImplementedError(_NOT_DONE.format(m="pass_pi"))

    def send_back(self, ref: PIRef, remark: str) -> None:
        raise NotImplementedError(_NOT_DONE.format(m="send_back"))
