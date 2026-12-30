"""Desktop capture of submitted PIs from the live Pridesys ERP (read-only).

For each submitted PI listed in the PI Register (GR_1317) this drives the Java Forms client to
save the pair the cross-check engine needs:
  * ``piN_erp.pdf`` — the ERP "Preview" (Oracle Reports GR_2351 PDF, opened in Safari)
  * ``piN_att.pdf`` — the supplier attachment (Document Storage download)

It never edits, passes, or sends back a PI; it only opens Preview/Attachment and saves the files.

Coordinates are expressed RELATIVE to the Forms frame, which is first moved to a known size, so
the flow survives the window being in a different place. The defaults match the layout captured on
the ERP host; override them via settings ``erp.capture`` if the live screen differs. Every step
writes a screenshot to ``logs/autorun_shots/`` for calibration/debugging.

This module is import-safe on any OS; it only touches pyautogui/win32 inside the functions.
"""
from __future__ import annotations

import os
import re

from .. import capmanifest, control, desktop
from ..home import HOME
from . import view
from ..control import clock as time          # every wait can be paused or stopped


# --- filename helpers: name captures by PI Number, keep the exact extension, never overwrite ------
_ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def _safe_name(s: str, fallback: str = "PI") -> str:
    """A filesystem-safe base name from a PI Number (which can contain '/', e.g. 'PI/ATA-1065/2026').
    Only path-illegal characters are swapped for '-'; the extension is handled separately."""
    s = _ILLEGAL.sub("-", (s or "").strip()).strip(" .-")
    return s or fallback


def _unique_path(save_dir: str, base: str, ext: str) -> str:
    """A path ``base+ext`` inside ``save_dir`` that does not exist yet — appends ' (2)', ' (3)' … on
    a clash, so an existing capture is NEVER overwritten (user rule). ``ext`` must include the dot."""
    if not ext.startswith("."):
        ext = "." + ext
    cand = os.path.join(save_dir, base + ext)
    n = 2
    while os.path.exists(cand):
        cand = os.path.join(save_dir, f"{base} ({n}){ext}")
        n += 1
    return cand


def _detect_ext_strict(path: str):
    """The file's exact extension from its content, for preserving it on rename, or ``None`` when the
    type cannot be determined — the caller must then NOT rename and must log an error (never guess)."""
    from ..extract import filetype
    return filetype.detect(path)


def _preserve_rename(tmp_path: str, save_dir: str, base: str, cb, pi_label: str):
    """Move a downloaded attachment to ``<base><detected_ext>``, preserving the EXACT original
    extension AND the bytes (os.replace moves, never rewrites). Validates the type + size before and
    after; on ANY failure it does NOT rename and reports an error, leaving the file untouched. Returns
    the final path, or None if the file was left unrenamed."""
    try:
        size_before = os.path.getsize(tmp_path)
    except OSError:
        return None
    if size_before <= 0:
        cb(stage="capture", ok=False, message=f"{pi_label}: attachment download is empty — not renamed.")
        return None
    ext = _detect_ext_strict(tmp_path)
    if not ext:
        cb(stage="capture", ok=False,
           message=(f"{pi_label}: could not detect the attachment's file type — NOT renamed, left as "
                    f"{os.path.basename(tmp_path)} for manual review (content untouched)."))
        return None
    final = _unique_path(save_dir, base, ext)
    try:
        os.replace(tmp_path, final)               # move only — the bytes are never altered
    except OSError as e:
        cb(stage="capture", ok=False,
           message=f"{pi_label}: rename failed ({e}) — kept {os.path.basename(tmp_path)}.")
        return None
    # validate AFTER: identical size and re-detected type, file still readable
    ok_after = False
    try:
        ok_after = (os.path.getsize(final) == size_before) and (_detect_ext_strict(final) == ext)
    except OSError:
        ok_after = False
    if not ok_after:
        cb(stage="capture", ok=False,
           message=(f"{pi_label}: post-rename validation failed — review {os.path.basename(final)} "
                    f"(bytes were moved, not rewritten)."))
    else:
        cb(stage="capture", ok=True,
           message=f"{pi_label}: attachment saved as {os.path.basename(final)} (extension {ext} preserved).")
    return final

# Forms frame target geometry (so relative coords are stable) and the relative click points.
FRAME = {"x": 320, "y": 60, "w": 1280, "h": 920}

# Points relative to the frame origin (FRAME x/y), derived from the validated live flow.
REL = {
    "grid_row0_unit": (45, 271),    # first register row, Unit cell (select the row)
    "grid_row0_pino": (226, 271),   # first register row, PI-No cell (double-click to open)
    "pi_filter_box": (206, 183),    # top PI-No SEARCH box: type PI Number + Enter to filter the grid
    "row_height": 24,
    "preview_btn": (693, 826),      # PI Entry -> Preview
    "attachment_btn": (1033, 826),  # PI Entry -> Attachment
    "action_menu": (34, 78),        # PI Entry -> Action menu
    "action_exit": (29, 443),       # Action -> Exit (back to the grid)
    "docstore_download": (1054, 422),  # Document Storage -> first row Download
}

# Absolute points for the Safari preview window + the native save dialogs (centred, frame-independent).
ABS = {
    "safari_save_icon": (106, 137),      # Safari toolbar "Save" disk icon
    "safari_save_name": (405, 705),      # "Save a Copy" filename field
    "safari_save_ok": (655, 705),        # "Save a Copy" Save button
    "java_save_name": (1008, 622),       # Java file-chooser File Name field
    "java_save_ok": (1113, 710),         # Java file-chooser Save button
}

# Navigation to the PI Register + "PI Submitted By" filter (frame-relative, NEEDS HOST
# CALIBRATION). Offsets below are first-pass defaults for the FRAME geometry above, estimated
# from the live Home-screen capture; calibrate against the live screen before unattended use.
# Override via settings: erp.register.rel.
#
# The Home screen's left pane is a menu TREE: Industrial Manufacturing Process Management ->
# Woven Garments Management -> Material Procurement -> Garments PI/Bill Information ->
# { PI Entry, PI Register }. We navigate by DOUBLE-CLICKING the "PI Register" leaf (GR_1317
# grid) — reliable and unambiguous — rather than the app-search box, which proved fragile
# (it accumulates stray typing, e.g. a leaked save-path). PI Entry (GR_1315) sits just ABOVE
# PI Register; do not double-click it.
REGISTER = {
    "search_box": (207, 280),       # tree app-search field (cleared before use; search fallback)
    "pi_register_node": (212, 461),  # "PI Register" tree leaf -> double-click to open GR_1317
    "pi_entry_node": (193, 431),    # "PI Entry" leaf (reference only — do NOT open)
    # Top-right "filter by" combo on the open PI Register (GR_1317). LIVE-CALIBRATED on the ERP host
    # (frame at FRAME geometry): clicking its arrow opens a poplist whose item #2 is "PI Submitted By".
    "submit_combo": (1033, 187),
    "combo_item_submitted": (900, 202),  # "PI Submitted By" row (reference; we use keyboard, below)
    "refresh_btn": (1180, 185),     # (unused with the combo poplist — Enter on the combo applies)
}


def _noop(**_):
    pass


def _shots_dir(shots_dir=None):
    d = shots_dir or os.path.join(HOME, "logs", "autorun_shots")
    os.makedirs(d, exist_ok=True)
    return d


def _find_forms_hwnd(window_title=r"Pridesys Synergy ERP.*"):
    import win32gui
    pat = re.compile(window_title)
    found = []

    def _enum(h, acc):
        if win32gui.IsWindowVisible(h):
            try:
                if (win32gui.GetClassName(h) == "SunAwtFrame"
                        and pat.search(win32gui.GetWindowText(h) or "")):
                    acc.append(h)
            except Exception:
                pass
        return True

    win32gui.EnumWindows(_enum, found)
    return found[0] if found else None


def _minimize_safari():
    """Minimize Safari browser windows (GUID window class) so the Forms frame is unobstructed."""
    import win32gui
    import win32con
    wins = []
    win32gui.EnumWindows(lambda h, a: a.append(h) or True, wins)
    for h in wins:
        try:
            if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h).startswith("{"):
                win32gui.ShowWindow(h, win32con.SW_MINIMIZE)
        except Exception:
            pass


def _looks_like_report_url(s: str) -> bool:
    s = (s or "").lower()
    return "rwservlet" in s and "p_pi_no=" in s


def _with_scheme(url: str) -> str:
    """A browser address bar shows the URL without its scheme (Brave: 'ERP-HOST:8888/...');
    the rwservlet is plain HTTP, so restore the prefix for httpcapture.fetch_pdf."""
    u = (url or "").strip()
    return u if u.lower().startswith(("http://", "https://")) else "http://" + u


def _read_browser_address_url(timeout=8.0):
    """Read the Oracle Reports Preview URL from a Chromium browser's ADDRESS BAR (Brave/Chrome/Edge)
    via UI Automation, whichever browser the ERP opens the Preview in. Chromium puts the *document
    title* in the window title (not the URL), so a title scan misses it — the URL lives in the
    'Address and search bar' Edit. Read-only: reads a control value, drives nothing. Returns the
    URL (scheme restored) or None. Import-safe: no pywinauto import unless called."""
    try:
        from pywinauto import Desktop
    except Exception:
        return None
    end = time.time() + timeout
    while time.time() < end:
        try:
            for w in Desktop(backend="uia").windows():
                try:
                    if w.class_name() != "Chrome_WidgetWin_1":
                        continue
                except Exception:
                    continue
                val = ""
                try:                                    # fast path: the named address-bar Edit
                    val = w.child_window(title="Address and search bar",
                                         control_type="Edit").get_value() or ""
                except Exception:
                    val = ""
                if not _looks_like_report_url(val):      # fallback: any Edit holding the URL
                    try:
                        for e in w.descendants(control_type="Edit"):
                            try:
                                v = e.get_value() or ""
                            except Exception:
                                continue
                            if _looks_like_report_url(v):
                                val = v
                                break
                    except Exception:
                        pass
                if _looks_like_report_url(val):
                    return _with_scheme(val)
        except Exception:
            pass
        time.sleep(0.5)
    return None


def _safari_report_url():
    """The Preview's address from a Safari window title (Safari shows the URL as the title)."""
    import win32gui
    hit = []

    def _cb(h, _):
        try:
            t = win32gui.GetWindowText(h) or "" if win32gui.IsWindowVisible(h) else ""
            if _looks_like_report_url(t):
                hit.append(_with_scheme(t))
        except Exception:
            pass
        return True
    win32gui.EnumWindows(_cb, None)
    return hit


def _read_preview_url(timeout=8.0, ignore=()):
    """The Oracle Reports Preview URL opened by the ERP's Preview button, in whichever browser shows
    it. Safari's window title and the Chromium address bar are checked in turn until one has it.
    (They used to be tried one after the other, so with Safari every Preview first waited 12 seconds
    for a Chromium window that never comes.) ``ignore`` = report windows that were already open
    before the click. Read-only: it reads window text, drives nothing."""
    deadline, next_chromium = time.time() + timeout, 0.0
    while time.time() < deadline:
        for url in _safari_report_url():
            if url not in ignore:
                return url
        if time.time() >= next_chromium:
            url = _read_browser_address_url(timeout=0.05)          # one look
            if url and url not in ignore:
                return url
            next_chromium = time.time() + 2.0
        time.sleep(0.3)
    return None


def _drop(path, empty_only=True):
    """Remove the Preview file of an attempt that did not work out."""
    try:
        if not empty_only or os.path.getsize(path) == 0:
            os.remove(path)
    except OSError:
        pass


def _wait_for_file(path, since, timeout=10.0):
    """Wait until a download has arrived and stopped growing. True as soon as it has."""
    end, size = time.time() + timeout, -1
    while time.time() < end:
        try:
            now = os.path.getsize(path) if os.path.getmtime(path) >= since - 1 else 0
        except OSError:
            now = 0
        if now and now == size:
            return True
        size = now
        time.sleep(0.4)
    return False


def _shown_pi(pdf_path) -> tuple:
    """(PI number, Entry No) printed on a saved ERP Preview."""
    import pdfplumber
    from ..parse import pi_parser
    with pdfplumber.open(pdf_path) as pdf:
        text = pdf.pages[0].extract_text() or ""
    m = re.search(r"(?i)Entry\s*No\s*:\s*(\d+)", text)
    return (pi_parser._extract_erp_preview(text).get("pi_number") or pi_parser.extract_pi_number(text),
            m.group(1) if m else "")


class _DirectPreview:
    """Fetches the Preview PDF of a PI whose report id is already known straight from the ERP report
    server, in the background while the attachment is being downloaded on screen. It is the same
    report the Preview button opens. The result only counts when the PDF shows both the PI number and
    the Entry No of the current register: a PI that was deleted and entered again has a new record,
    and the remembered id would show the old one. Anything else falls back to the button."""

    def __init__(self, pi_number, settings, dest):
        import threading
        from . import resolver
        erp = (settings or {}).get("erp", {}) or {}
        template = erp.get("report_url_template") or ""
        rid = resolver.cache_get(pi_number) if pi_number else None
        self.entry = self._entry_no(pi_number) if rid and template else ""
        on = (erp.get("capture") or {}).get("direct_preview", True) and self.entry
        self.pi, self.dest, self.url, self.ok = pi_number, dest, None, False
        self.t = None
        if on:
            from . import httpcapture
            self.url = httpcapture.build_url(template, rid)
            self.t = threading.Thread(target=self._run, daemon=True)
            self.t.start()

    @staticmethod
    def _entry_no(pi_number) -> str:
        """The PI's Entry No in the current register list; '' when absent or listed twice."""
        from . import grid
        from ..parse.normalize import normalize_pi_number as norm
        found = {str(r.entry_no or "").strip() for r in grid.records_from_cache()
                 if norm(r.pi_number) == norm(pi_number)}
        return found.pop() if len(found) == 1 else ""

    def _run(self):
        from . import httpcapture
        from ..parse.normalize import pi_numbers_match
        try:
            if httpcapture.fetch_pdf(self.url, self.dest, retries=1, timeout=25).get("ok"):
                number, entry = _shown_pi(self.dest)
                self.ok = pi_numbers_match(number, self.pi) and entry == self.entry
        except Exception:  # noqa: BLE001 - the Preview button is the fallback
            self.ok = False

    def result(self) -> bool:
        if self.t:
            while self.t.is_alive():            # bounded: two tries of 25 seconds at most
                self.t.join(0.05)
                control.check()
            if not self.ok:
                open(self.dest, "wb").close()   # never leave another PI's Preview under this name
        return self.ok


def _close_preview_windows():
    """Close ONLY the Oracle Reports preview windows (GUID window class whose title is an rwservlet
    URL) — never the main ERP Safari/WebUtil windows. Scoped so it can't kill the ERP session."""
    import win32gui
    import win32con
    wins = []
    win32gui.EnumWindows(lambda h, a: a.append(h) or True, wins)
    for h in wins:
        try:
            if win32gui.IsWindowVisible(h) and win32gui.GetClassName(h).startswith("{"):
                if "rwservlet" in (win32gui.GetWindowText(h) or "").lower():
                    win32gui.PostMessage(h, win32con.WM_CLOSE, 0, 0)
        except Exception:
            pass


def _wait_for_save_dialog(timeout=12.0):
    """Wait until the Java 'Save' (FileChooser) dialog is actually on screen before typing into it.
    It opens SLOWLY, and typing/clicking too early misses it — leaving the default filename and a stuck
    dialog that blocks every later step (seen live). Returns True once the dialog is visible, else False
    on timeout. Import-safe: only touches win32gui when called (host only)."""
    end = time.time() + timeout
    while time.time() < end:
        if _save_dialog_hwnd():
            time.sleep(0.4)   # let it finish painting before we interact
            return True
        time.sleep(0.4)
    return False


def _save_dialog_hwnd():
    """The Java 'Save' dialog, or None."""
    import win32gui
    found = []

    def _cb(h, _):
        try:
            t = (win32gui.GetWindowText(h) or "") if win32gui.IsWindowVisible(h) else ""
            if "All Files" in t or "*.*" in t:
                found.append(h)
        except Exception:
            pass
        return True
    win32gui.EnumWindows(_cb, None)
    return found[0] if found else None


# The screen title printed at the top left inside the ERP window, relative to the frame.
TITLE_BOX = (26, 36, 470, 58)


def _screen(ox, oy):
    """Which ERP screen is showing: 'register', 'entry', 'docstore', 'home', None (none of these, e.g.
    the Log On screen, or the ERP is covered), or 'unknown' when text recognition is not installed."""
    try:
        import pytesseract
        from PIL import ImageOps
        from ..extract import ocr
        if not ocr.available():
            return "unknown"
    except ImportError:
        return "unknown"
    x0, y0, x1, y1 = TITLE_BOX
    im = ImageOps.invert(view.enlarged((ox + x0, oy + y0, ox + x1, oy + y1), 3))
    return _screen_name(pytesseract.image_to_string(im, config="--psm 7"))


# PI Register: the "Display" field under the list, the full PI number of the selected row.
SELECTED_BOX = (747, 819, 962, 846)
# Document Storage: "Total File(s) : n".
FILES_BOX = (62, 636, 262, 666)


def _read_box(ox, oy, box, psm=7):
    """The text printed in one small area of the ERP window, or None without text recognition."""
    try:
        import pytesseract
        from ..extract import ocr
        if not ocr.available():
            return None
    except ImportError:
        return None
    x0, y0, x1, y1 = box
    im = view.enlarged((ox + x0, oy + y0, ox + x1, oy + y1), 4)
    return view.as_printed(pytesseract.image_to_string(im, config=f"--psm {psm}").strip())


def _selected_pi(ox, oy):
    """The PI number of the row selected in the PI Register, as read from the screen."""
    return _read_box(ox, oy, SELECTED_BOX)


def _attached_files(ox, oy):
    """How many files Document Storage lists for the PI, or None when that cannot be read."""
    m = re.search(r"File.{0,6}?[:;.]\s*([0-9OoIl]{1,2})\s*$", _read_box(ox, oy, FILES_BOX) or "")
    return int(re.sub("[Oo]", "0", re.sub("[Il]", "1", m.group(1)))) if m else None


LOGIN = "Sign in to the ERP, open the PI Register with the submitted list, then press Resume."
_LOG_ON = re.compile(r"(?i)user\s*name\s*:?[\s\S]{0,80}?password|change\s+password")
_GONE = re.compile(r"(?i)FRM-?\s?9\d{4}|ORA-0*(?:28|1012|2396|3113|3114|3135)\b|network\s+error|not\s+logged\s+(?:on|in)\b|"
                   r"log\s*(?:on|in)\s+again|(?:session|connection)\b[^\n]{0,40}\b(?:expired|timed?\s*-?out|lost|closed|terminated|"
                   r"interrupted)")


# The message line at the bottom of the ERP window, and "Total record" of the PI Register.
STATUS_BOX = (8, 858, 1000, 882)
RECORDS_BOX = (107, 786, 163, 808)
# 30 Dec 2026: the ERP had lost its database. Every search ended with "FRM-40505: ORACLE error: unable to perform query." and an
# empty list, which looked like a PI that is not there, and after Save like a PI that was passed.
_DATABASE = re.compile(r"(?i)(FRM-?\s?405(?:0[5-9]|1\d)\b[^\n|]{0,60}|ORACLE\s+error\b[^\n|]{0,50}|unable\s+to\s+perform\s+query)")


def database_error(text) -> str:
    """The ERP's own words when its database did not answer a search or a Save, else ''."""
    m = _DATABASE.search(text or "")
    return " ".join(m.group(0).split()).rstrip(" .") if m else ""


def no_database(ox, oy) -> str:
    """What the message line of the ERP says is wrong with its database, in words for the user; '' when nothing is."""
    said = database_error(_read_box(ox, oy, STATUS_BOX))
    return f"The ERP has lost its database connection and cannot search or save ({said}). Sign out of the ERP." if said else ""


def lost_session(text) -> str:
    """What a text read from the ERP window says about the session: '' when nothing is wrong with it."""
    said = database_error(text)
    if said:
        return f"The ERP has lost its database connection and cannot search or save ({said}). Sign out of the ERP."
    if _LOG_ON.search(text or ""):
        return "The ERP is logged out and asks for the user name and password."
    m = _GONE.search(text or "")
    return f"The ERP session has ended ({' '.join(m.group(0).split())})." if m else ""


def session_trouble() -> str:
    """'' while the ERP session looks alive, else what is wrong. Looks at the whole ERP window; reads only."""
    elsewhere = desktop.trouble()
    if elsewhere:
        return elsewhere
    hwnd = _find_forms_hwnd()
    if not hwnd:
        return desktop.no_erp()
    pyautogui = view.mouse()
    try:
        import pytesseract
        import win32gui
        from PIL import Image
        from ..extract import ocr
        if not ocr.available():
            return ""
        x0, y0, x1, y1 = view.rect(hwnd)
    except Exception:  # noqa: BLE001 - it cannot be seen, which is not proof of a lost session
        return ""
    at = _where(hwnd)
    if at and no_database(*at):
        return no_database(*at)
    im = pyautogui.screenshot().convert("L").crop((max(x0, 0), max(y0, 0), x1, y1))
    if im.width < 200 or im.height < 200:
        return ""                       # minimized
    return lost_session(pytesseract.image_to_string(im.resize((im.width * 2, im.height * 2), Image.LANCZOS), config="--psm 11"))


# "User: NAME" at the top right of every ERP form, relative to the frame. The home screen has none.
USER_BOX = (1040, 34, 1240, 60)
_USER = re.compile(r"\bUser\W{0,3}\s*([A-Z][A-Z0-9_.$#-]{1,29})$")
_owner = ""                             # the ERP user the run in progress belongs to


def user_in(pictures) -> str:
    """The ERP user name on pictures of that strip in different sizes. '' unless all of them say the same: a name that
    is not certain is no name."""
    import pytesseract
    from PIL import ImageOps
    names = set()
    for im in pictures:
        im = ImageOps.expand(ImageOps.autocontrast(ImageOps.invert(im)), 20, 255)
        m = _USER.search(pytesseract.image_to_string(im, config="--psm 7").strip())
        names.add(m.group(1) if m else "")
    return names.pop() if len(names) == 1 else ""


def erp_user() -> str:
    """Who is signed in to the ERP, as its window says it; '' when that cannot be read. Reads only."""
    hwnd = _find_forms_hwnd()
    at = _where(hwnd) if hwnd else None
    try:
        from ..extract import ocr
        if not at or not ocr.available():
            return ""
        x0, y0, x1, y1 = USER_BOX
        box = (at[0] + x0, at[1] + y0, at[0] + x1, at[1] + y1)
        return user_in([view.enlarged(box, 4), view.enlarged(box, 3)])
    except Exception:  # noqa: BLE001 - it cannot be read
        return ""


def belongs_to(user: str) -> None:
    """The run in progress belongs to this ERP user; '' ends that."""
    global _owner
    _owner = (user or "").strip().upper()


def wrong_user() -> str:
    """'' while the ERP is signed in as the user this run belongs to, else what is wrong. Never signs anybody in or out."""
    if not _owner:
        return ""
    now = erp_user()
    if now == _owner:
        return ""
    if not now:
        return f"It cannot be read who is signed in to the ERP. This run belongs to the ERP user {_owner}."
    return f"The ERP is signed in as {now}, but this run belongs to {_owner}. Sign out there and sign in as {_owner}."


def session_ready() -> str:
    """'' when the ERP is signed in and shows the PI Register, else what is still missing. Asked when the
    user presses Resume after a lost session."""
    elsewhere = desktop.trouble()
    if elsewhere:
        return elsewhere
    hwnd = _find_forms_hwnd()
    if not hwnd:
        return desktop.no_erp() + " " + LOGIN
    _minimize_safari()
    ox, oy = _focus_frame(hwnd)[:2]
    trouble = session_trouble()
    if trouble:
        return trouble + " " + LOGIN
    seen = _screen(ox, oy)
    if seen in ("register", "unknown"):
        wrong = wrong_user()
        return wrong and wrong + " Open the PI Register with nothing covering it, then press Resume."
    if seen in ("home", "entry", "docstore"):
        return "The ERP is signed in, but the PI Register is not open. Open it with the submitted list, then press Resume."
    return "The PI Register cannot be seen. Open it with the submitted list and nothing covering it, then press Resume."


def wait_for_login(trouble: str) -> bool:
    """Pause the whole run until the user has signed in and the PI Register is verified. False when no job runs."""
    return control.hold(f"{trouble} {LOGIN}", verify=session_ready, kind="erp_login")


class _Watch:
    """Called again and again while the code waits for the ERP: looks for a lost session after a few seconds
    and then now and then. A slow ERP is not a lost one."""

    def __init__(self, first=4.0, every=10.0):
        self.next, self.every = time.time() + first, every

    def __call__(self) -> str:
        if time.time() < self.next:
            return ""
        self.next = time.time() + self.every
        return session_trouble()


NOT_LISTED = ("The ERP's list of submitted PIs does not contain this PI (0 records). It may have been handled already, or it is "
              "outside the dates chosen in the PI Register")
_LAST = [""]                        # the PI number that was searched last in this run, also by the PI before


class NotReady(Exception):
    """The ERP did not get to the screen the next step needs. Nothing is clicked on a wrong screen;
    this PI is tried again from the PI Register."""


_READ_AS = {}                       # PI number -> how the screen showed it when its search had run
_ERRORS = {}                        # PI number -> how often its search ended with a database error


def _of_earlier(pi_number, shown, asked) -> bool:
    """``shown`` is the answer to an EARLIER search, which the ERP gave late, or still stands there from it. PI numbers
    asked one after the other often differ in one digit, so the closer one counts."""
    from difflib import SequenceMatcher
    from ..parse.normalize import normalize_pi_number as norm
    like = lambda n: SequenceMatcher(None, norm(n), norm(shown)).ratio()
    return any(norm(a) != norm(pi_number) and like(a) > like(pi_number) for a in asked)


def _is_selected(pi_number, shown, before):
    """Does the register show ``pi_number`` as its selected row? ``before`` is what it showed before
    the search. Small reading errors ("PI/" read as "PV") are accepted only when the field changed:
    an unchanged field can be the previous PI, whose number often differs in one digit."""
    from difflib import SequenceMatcher
    from ..parse.normalize import normalize_pi_number as norm, pi_number_in_text
    if not shown:
        return False
    if pi_number_in_text(pi_number, shown, ocr=True) or shown == _READ_AS.get(pi_number):
        return True
    if shown != before and SequenceMatcher(None, norm(pi_number), norm(shown)).ratio() >= 0.75:
        _READ_AS[pi_number] = shown
        return True
    return False


def _screen_name(title):
    for name, pat in (("register", r"GR.?1317"), ("entry", r"GR.?1315"), ("docstore", r"SA.?1041"),
                      ("home", r"Home\s*:")):
        if re.search(pat, title or ""):
            return name
    return None


def _bring_front(hwnd):
    """SetForegroundWindow, insisting: Windows ignores it while the user is active in another window,
    which is always the case right after they pressed Resume in the browser."""
    import win32gui
    import win32con
    import win32process
    owner = win32process.GetWindowThreadProcessId(hwnd)[1]

    def front():
        for _ in range(6):                                   # the change can take a moment
            if win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())[1] == owner:
                return True
            time.sleep(0.05)
        return False
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    if front():
        return True
    import win32api
    flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
    for z in (win32con.HWND_TOPMOST, win32con.HWND_NOTOPMOST):      # on top, but not "always on top"
        win32gui.SetWindowPos(hwnd, z, 0, 0, 0, 0, flags)
    # Windows only lets the program that made the last input choose the active window. Releasing a key
    # that is not pressed counts as input and does nothing else.
    win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    return front()


def _where(hwnd):
    """The top left corner of the ERP window as it is now, or None when it is gone."""
    import win32gui
    try:
        return tuple(view.rect(hwnd)[:2]) if win32gui.IsWindow(hwnd) else None
    except Exception:  # noqa: BLE001 - an invalid window
        return None


_as_it_was: dict = {}               # window -> where the user had it, in real pixels


def give_back() -> None:
    """Put the ERP window back to the place and size it had before the bot set its own. Not when somebody has moved it
    since: then that is what is wanted."""
    import win32gui
    while _as_it_was:
        hwnd, (before, ours) = _as_it_was.popitem()
        try:
            if ours and win32gui.IsWindow(hwnd) and tuple(win32gui.GetWindowRect(hwnd)) == ours != before:
                win32gui.MoveWindow(hwnd, before[0], before[1], before[2] - before[0], before[3] - before[1], True)
        except Exception:  # noqa: BLE001
            pass


MENU_BOX = (12, 100, 170, 440)         # where the Action menu drops down


def _menu_area(ox, oy):
    """That part of the screen, or None when it cannot be seen."""
    try:
        x0, y0, x1, y1 = MENU_BOX
        return view.mouse().screenshot().convert("L").crop((ox + x0, oy + y0, ox + x1, oy + y1))
    except Exception:  # noqa: BLE001 - then the click counts as it always did
        return None


def _same_picture(a, b) -> bool:
    from PIL import ImageChops
    if a is None or b is None:
        return False
    changed = sum(ImageChops.difference(a, b).histogram()[25:])
    return changed < 0.03 * a.width * a.height


def _focus_frame(hwnd):
    import win32gui
    import win32con
    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    if hwnd not in _as_it_was:
        try:
            _as_it_was[hwnd] = (tuple(win32gui.GetWindowRect(hwnd)), None)
        except Exception:  # noqa: BLE001
            pass
    try:
        view.move(hwnd, FRAME["x"], FRAME["y"], FRAME["w"], FRAME["h"])
        if hwnd in _as_it_was:
            _as_it_was[hwnd] = (_as_it_was[hwnd][0], tuple(win32gui.GetWindowRect(hwnd)))
    except Exception:
        pass
    try:
        _bring_front(hwnd)
    except Exception:
        pass
    time.sleep(1.0)
    return view.rect(hwnd)


def open_submitted_register(*, settings=None, status_cb=None, shots_dir=None,
                            window_title=r"Pridesys Synergy ERP.*", submitted_by="PI Submitted By",
                            method="search"):
    """Navigate the live Forms client to the PI Register and apply the Submitted-By filter (step 3).

    From the Home screen, so capture_submitted() (which requires the PI Register to already be
    the active screen) has something to open it:
      1. Focus the Forms frame (Home screen), minimizing Safari/WebUtil overlays.
      2. CLEAR the tree app-search box (it defaults to the current app name, e.g. "Companies", and
         can also accumulate stray typing — a leaked save-path — so we always clear it first).
      3. Open the PI Register (GR_1317):
           method="search" (default): type "PI Register" into the search box + Enter.
           method="tree":            DOUBLE-CLICK the "PI Register" tree leaf (fallback).
      4. Click the filter combo (defaults to "PI Created By") and pick "PI Submitted By".
      5. Click Refresh / View List to apply the filter and load the submitted rows.

    READ-ONLY: it only navigates and filters; it never opens, edits, passes or sends back a PI.
    The tree fallback targets the PI Register leaf specifically and never the PI Entry leaf above it.

    NOT auto-run by the chain: coordinates (REGISTER) are first-pass defaults and MUST be
    calibrated on the ERP host (override via settings.erp.register.rel) before unattended use —
    an uncalibrated click on the live client could land on the wrong control. Returns a status
    dict {"ok": bool, "message": str, "shot": path} and writes screenshots for verification.
    """
    pyautogui = view.mouse()
    pyautogui.FAILSAFE = False
    pyautogui = control.Hands(pyautogui, time)
    cb = status_cb or _noop
    shots = _shots_dir(shots_dir)

    reg = dict(REGISTER)
    reg_cfg = ((settings or {}).get("erp", {}) or {}).get("register", {}) or {}
    reg.update(reg_cfg.get("rel", {}) or {})

    hwnd = _find_forms_hwnd(window_title)
    if not hwnd:
        cb(stage="register", ok=False, message="ERP Forms window not found — is it logged in?")
        return {"ok": False, "message": "Forms window not found", "shot": ""}
    _minimize_safari()
    rect = _focus_frame(hwnd)
    ox, oy = rect[0], rect[1]

    def shot(name):
        p = os.path.join(shots, name)
        try:
            pyautogui.screenshot().save(p)
        except Exception:
            pass
        return p

    def clear_search_box():
        """Clear any stale text in the tree app-search box so it doesn't filter the tree."""
        sx, sy = reg["search_box"]
        pyautogui.click(ox + sx, oy + sy); time.sleep(0.3)
        pyautogui.hotkey("ctrl", "a"); time.sleep(0.1)
        pyautogui.press("delete"); time.sleep(0.1)
        # belt-and-braces for fields that ignore Ctrl+A
        pyautogui.press("end")
        for _ in range(60):
            pyautogui.press("backspace")
        time.sleep(0.3)

    try:
        # 2) always clear the search box first — it holds the current app name ("Companies") and
        #    can accumulate stray typing (a leaked save-path), either of which must be removed.
        clear_search_box()
        shot("register_00_cleared.png")

        # 3) open the PI Register
        if method == "search":
            # type "PI Register" into the now-empty search field and run it (focus is already here)
            pyautogui.typewrite("PI Register", interval=0.04)
            pyautogui.press("enter"); time.sleep(3.0)
        else:  # "tree": double-click the "PI Register" leaf (GR_1317), not PI Entry above it
            nx, ny = reg["pi_register_node"]
            pyautogui.doubleClick(ox + nx, oy + ny); time.sleep(3.0)
        shot("register_01_opened.png")

        # 4) open the top-right "filter by" combo and choose "PI Submitted By", then apply.
        #    The combo poplist opens scrolled to its current (blank) selection, so pixel-clicking the
        #    item is fragile. Instead, drive it by KEYBOARD (live-verified on the host): open it, HOME
        #    to the first item ("PI Created By"), DOWN once to land on "PI Submitted By" (always item
        #    #2), ENTER to commit — committing the combo re-queries the grid with the filter applied
        #    (e.g. 105 total -> 29 submitted). No separate Refresh click is needed.
        cx, cy = reg["submit_combo"]
        pyautogui.click(ox + cx, oy + cy); time.sleep(1.0)
        shot("register_02_combo.png")
        pyautogui.press("home"); time.sleep(0.4)
        pyautogui.press("down"); time.sleep(0.4)
        pyautogui.press("enter"); time.sleep(2.5)
        p = shot("register_03_filtered.png")

        cb(stage="register", ok=True,
           message=f"Opened PI Register and applied '{submitted_by}' filter (verify screenshot)")
        return {"ok": True,
                "message": f"PI Register opened, '{submitted_by}' filter applied (verify {p})",
                "shot": p}
    except Exception as e:
        p = shot("register_99_error.png")
        cb(stage="register", ok=False, message=f"{type(e).__name__}: {e}")
        return {"ok": False, "message": f"{type(e).__name__}: {e}", "shot": p}


def capture_submitted(save_dir, *, max_pis=10, settings=None, status_cb=None,
                      shots_dir=None, window_title=r"Pridesys Synergy ERP.*",
                      selected_rows=None, index_labels=None, pi_meta=None):
    """Capture submitted PIs currently listed in the open PI Register.

    By default captures the first ``max_pis`` rows (row 0, 1, 2 ...). Pass ``selected_rows`` (a list
    of 0-based grid row indices, e.g. from grid.PIRecord.row_index) to capture ONLY those rows -
    this is how "process only the selected PIs" is driven on the live client.

    ``pi_meta`` (one ``{"id", "pi_number"}`` per selected row) names the saved files by the PI Number
    (user rule) — Preview as ``<PI Number>.pdf`` and the attachment as ``<PI Number>.<native ext>``,
    the extension detected from the bytes and preserved exactly, never overwriting an existing file.
    A capmanifest row records which files belong to which PI so the cross-check still pairs them.
    Without ``pi_meta`` it falls back to the legacy ``pi{n}_erp.pdf`` / ``pi{n}_att.*`` naming.

    Returns a list of {"index", "pi_id", "pi_number", "erp_pdf", "att_pdf"} for the pairs saved.
    Best-effort: a Preview that can't be read stops the run; a missing/undetectable attachment is
    logged but does not corrupt or discard anything. Requires the PI Register (GR_1317) to be the
    active Forms screen with the submitted list shown.
    """
    pyautogui = view.mouse()
    pyautogui.FAILSAFE = False
    pyautogui = control.Hands(pyautogui, time)
    cb = status_cb or _noop
    os.makedirs(save_dir, exist_ok=True)
    shots = _shots_dir(shots_dir)

    # merge coordinate overrides from settings.erp.capture
    rel = dict(REL)
    ab = dict(ABS)
    cap_cfg = ((settings or {}).get("erp", {}) or {}).get("capture", {}) or {}
    rel.update(cap_cfg.get("rel", {}) or {})
    ab.update(cap_cfg.get("abs", {}) or {})
    # Targeting mode. Default: find each PI by QUERYING the grid by its PI Number (F7 -> type -> F8),
    # which lands the cursor on the exact PI no matter how the live grid is ordered or filtered — the
    # fix for the position-based mismatch. Set erp.capture.target_by_number: false for the legacy
    # row-position fallback. query_pause tunes the Forms query waits if the host is slow.
    target_by_number = cap_cfg.get("target_by_number", True)
    qpause = cap_cfg.get("query_pause", {}) or {}

    hwnd, ox, oy, expect = None, 0, 0, ()

    def click_rel(key, pause=0.6):
        x, y = rel[key]
        pyautogui.click(ox + x, oy + y)
        time.sleep(pause)

    def click_abs(key, pause=0.6):
        x, y = ab[key]
        pyautogui.click(x, y)
        time.sleep(pause)

    def exit_screen(pause):
        """Action -> Exit. The first click after another window was in front can be lost (seen on a PC over VNC). A menu
        that did not drop down is clicked again at once. Exit is NEVER clicked without the menu: in Document Storage the
        "X" that deletes the second file is at that very place."""
        for _ in range(4):
            before = _menu_area(ox, oy)
            click_rel("action_menu", pause=0.8)
            if not _same_picture(before, _menu_area(ox, oy)):
                click_rel("action_exit", pause=pause)
                return
            _focus_frame(hwnd)

    def shot(name):
        try:
            pyautogui.screenshot().save(os.path.join(shots, name))
        except Exception:
            pass

    def signed_in(trouble):
        """After a lost session the whole run waits for the user, and this PI starts again."""
        if trouble and wait_for_login(trouble):
            raise control.Restart()
        if trouble:
            raise NotReady(trouble)

    def follow():
        """Somebody moved the ERP window: put it back where the clicks go."""
        try:
            moved = tuple(view.rect(hwnd)[:2]) != (ox, oy)
        except Exception:  # noqa: BLE001
            return
        if moved:
            _focus_frame(hwnd)

    def on(*screens):
        """The ERP screens (or 'dialog') that are right at this moment."""
        nonlocal expect
        expect = screens

    def until(want, timeout, pause=0.0):
        """Wait until the ERP shows one of the ``want`` screens; returns it, or None after ``timeout``.
        The ERP can take many seconds, and a click made too early lands on the previous screen.
        Without text recognition the screen cannot be seen: then only ``pause`` is waited."""
        end, watch = time.time() + timeout, _Watch()
        while True:
            seen = _screen(ox, oy)
            if seen == "unknown":
                time.sleep(pause)
                return seen
            if seen in want:
                return seen
            signed_in(watch())
            if seen is None:
                follow()
            if time.time() >= end:
                return None
            time.sleep(0.4)

    def to_register(blind=False):
        """Go back to the PI Register with Action -> Exit, looking at the screen before every click.
        Exiting once too often closes the register itself, and every following PI then fails."""
        exits = 0
        for _ in range(8):
            seen = _screen(ox, oy)
            if seen == "register" or (seen == "unknown" and not blind):
                return True
            if seen in ("entry", "docstore", "unknown") and exits < 3:
                _focus_frame(hwnd)
                exit_screen(2.0)
                exits += 1
                if seen == "unknown":
                    return True
                until({"register", "entry", "docstore", "home"} - {seen}, 30.0)   # one exit at a time
            elif seen == "home":
                return False
            else:
                time.sleep(1.0)                             # still painting, or covered
        return False

    def back_to_work():
        """After a pause: bring the ERP to the front again and carry on only if it still shows the
        screen it was on. Otherwise this PI starts again from the PI Register."""
        control.on_resume(None)
        try:
            _minimize_safari()
            _focus_frame(hwnd)
            dialog = _save_dialog_hwnd()
            if dialog:
                _bring_front(dialog)
            seen = "dialog" if dialog else _screen(ox, oy)
        except Exception:                                   # the ERP window was closed
            seen = None
        if seen not in expect and seen != "unknown":
            raise control.Restart()
        control.on_resume(back_to_work)

    while True:
        hwnd = _find_forms_hwnd(window_title)
        if hwnd:
            _minimize_safari()
            ox, oy = _focus_frame(hwnd)[:2]
            trouble = ""
            if to_register():
                trouble = wrong_user()
                if not trouble:
                    break
            trouble = trouble or session_trouble()
            why = trouble + " " + LOGIN if trouble else (
                "The ERP is not on the PI Register. Open the PI Register with the submitted list and nothing covering it, "
                "then press Resume.")
        else:
            why = (desktop.trouble() or desktop.no_erp()) + " " + LOGIN
        if not control.hold(why, verify=session_ready, kind="erp_login"):
            cb(stage="capture", ok=False, message="The ERP is not on the PI Register" if hwnd else
               "ERP Forms window not found — is it logged in?")
            return []

    pairs = []
    r0x, r0y = rel["grid_row0_unit"]
    p0x, p0y = rel["grid_row0_pino"]
    rh = rel["row_height"]

    # Only count a file that was actually (re)saved during THIS run — otherwise stale PDFs left in
    # save_dir from a previous session make an empty capture look like a success.
    started = time.wall()

    def _fresh(path):
        try:
            return os.path.exists(path) and os.path.getmtime(path) >= started - 1
        except OSError:
            return False

    asked = []                                      # the PI numbers searched before this one
    rows_to_do = list(selected_rows) if selected_rows is not None else list(range(max_pis))
    # Output file index per captured row (used for debug screenshot names + a legacy fallback label).
    labels = list(index_labels) if index_labels is not None else [k + 1 for k in range(len(rows_to_do))]
    metas = list(pi_meta) if pi_meta is not None else [None] * len(rows_to_do)
    for k, row in enumerate(rows_to_do):
        idx = labels[k]
        meta = metas[k] if k < len(metas) else None
        pi_id = (meta or {}).get("id") or f"pi{idx}"
        pi_number = ((meta or {}).get("pi_number") or "").strip()
        # Name every saved file by the PI Number (user rule); fall back to the id when no number.
        base = _safe_name(pi_number or pi_id)
        erp_pdf = _unique_path(save_dir, base, ".pdf")                 # Preview is always a PDF
        tmp_att = os.path.join(save_dir, f"__att_{_safe_name(pi_id)}.download")
        att_final = None

        def step(key, state, message=""):
            """Report a processing stage of this PI. Never allowed to disturb the capture."""
            if status_cb is None:
                return
            try:
                cb(step=key, state=state, message=message)
            except Exception:  # noqa: BLE001
                pass

        try:
            on("register")
            control.on_resume(back_to_work)
            located = False
            step("located", "active", "Searching the PI Register")
            if target_by_number and pi_number:
                # Find the PI via the PI-No SEARCH box at the top of the register (the reliable human
                # workflow) — NOT Forms enter-query (F7/F8), which matched 0 records on this screen
                # (the grid came back "Total record 0", so nothing opened and no Preview ever landed).
                # Type the PI Number into the search box and Enter to filter the grid to just that PI.
                # Strictly read-only — a search, never an edit. Override the box via
                # settings.erp.capture.rel.pi_filter_box if the live screen differs.
                before = _selected_pi(ox, oy)
                asked = [a for a in asked if a != pi_number] + ([_LAST[0]] if _LAST[0] and _LAST[0] != pi_number else [])
                _LAST[0] = pi_number
                fbx, fby = rel["pi_filter_box"]
                # The box is emptied first: a previous PI's number can linger in it.
                pyautogui.fill(ox + fbx, oy + fby, pi_number, wipe=40, interval=0.03)
                pyautogui.press("enter")
                # The list keeps showing the PREVIOUS PI until the search has run (seen live: 10+ s).
                # Opening it too early gave the next PI the previous PI's document.
                if before is None:
                    time.sleep(float(qpause.get("after_filter", 2.8)))
                else:
                    end = time.time() + float(qpause.get("search_timeout", 120.0))      # measured: 24 s, at times 55 s
                    # The grid has to be given time to filter before a changed row means anything.
                    settled = time.time() + float(qpause.get("after_filter", 2.8))
                    time.sleep(0.8)
                    watch = _Watch()
                    # The screen does not always spell the PI number well enough to recognise it. The
                    # "Display" field is ~10 px high, and a number written with slashes comes back
                    # mangled: "NL/AGL/PI-222/26" reads as "NUAGUPL222/26" at every scale, psm and
                    # whitelist tried. Reading it is therefore allowed to fail -- but the row still has
                    # to CHANGE, which proves the search ran and the grid filtered. Matching more
                    # loosely instead is not an option: PI-222/26 and PI-223/26 are 0.94 alike, so a
                    # looser rule would happily accept the neighbouring PI. Which PI this really is gets
                    # proved where the number is real text, not pixels: the Preview is compared with the
                    # PI that was asked for, and a wrong row is failed there by name.
                    moved = last = unreadable = ""
                    empty = None                            # since when the list has been empty, with nothing left in "Display"
                    while True:
                        wrong = no_database(ox, oy)
                        if wrong:
                            shot(f"pi{idx}_00_query.png")
                            _ERRORS[pi_number] = _ERRORS.get(pi_number, 0) + 1
                            if _ERRORS[pi_number] > 2:       # also after a new login: it is this search, the others go on
                                raise NotReady("The ERP answers the search for this PI with an error, also after a new login: "
                                               + wrong[wrong.find("(") + 1:wrong.rfind(")")])
                            signed_in(wrong)
                        shown = _selected_pi(ox, oy)
                        records = _read_box(ox, oy, RECORDS_BOX) or ""
                        none = records in ("0", "O", "o")
                        late = bool(shown) and _of_earlier(pi_number, shown, asked)
                        if not none and not late and _is_selected(pi_number, shown, before):
                            break
                        empty = (empty or time.time()) if none and not shown else None
                        if empty and time.time() - empty >= float(qpause.get("empty_settle", 10.0)):
                            shot(f"pi{idx}_00_query.png")
                            raise NotReady(NOT_LISTED)
                        if shown and shown != before and not late and not none:
                            moved = moved or shown
                            if shown == last and time.time() >= settled:
                                unreadable = shown          # a new row, twice the same: it has settled
                                break
                            last = shown
                        else:
                            last = ""
                        signed_in(watch())
                        follow()
                        if time.time() >= end:
                            shot(f"pi{idx}_00_query.png")
                            if not moved:
                                # The register never left the row it was on: the search did not run.
                                raise NotReady(NOT_LISTED if none else "The ERP did not answer the search for this PI in time")
                            unreadable = moved
                            break
                        time.sleep(0.4)
                    if unreadable:
                        cb(stage="register", ok=True, message=(
                            f"{pi_number}: the search ran and the register moved to another row, but its "
                            f"PI number could not be read on screen (read as {unreadable!r}). Opening that "
                            f"row; the Preview confirms which PI it actually is."))
                asked.append(pi_number)
                shot(f"pi{idx}_00_query.png")
                # the filtered PI is now the first row — open it into PI Entry. Give PI Entry time to
                # actually render before the attachment step below (it opened slowly in a failed run).
                on("register", "entry")
                pyautogui.doubleClick(ox + p0x, oy + p0y)
                if not until({"entry"}, float(qpause.get("open_timeout", 45.0)),
                             float(qpause.get("after_open", 4.0))):
                    raise NotReady("PI Entry did not open")
                time.sleep(1.0)                              # the record fills in after the screen opens
            else:
                # Legacy fallback: select + open the row by its position (order-dependent).
                pyautogui.click(ox + r0x, oy + r0y + row * rh); time.sleep(0.4)
                pyautogui.doubleClick(ox + p0x, oy + p0y + row * rh); time.sleep(2.5)
            shot(f"pi{idx}_01_entry.png")
            step("located", "done", "Search run and first result opened; the PI number is confirmed "
                                    "when the Preview is read")

            located = True
            # Reserve the Preview's <PI>.pdf name NOW, so the attachment captured just below (which may
            # itself be a PDF) cannot take it; the Preview fetch overwrites this placeholder with the real
            # PDF, and we delete it again if the Preview never lands. Keeps Preview and attachment two
            # distinct files whichever one is a PDF.
            try:
                open(erp_pdf, "wb").close()
            except OSError:
                pass

            # --- ATTACHMENT FIRST, while PI Entry is freshly open and stable --------------------------
            # The Preview (next) opens a browser and the Forms window can drift back to the register by
            # the time an attachment click would fire; the Attachment button lives ONLY on PI Entry, so a
            # drift loses the attachment (seen live). Grabbing it here — right after the PI opened, before
            # any browser window exists — makes it reliable. Document Storage -> Download to a TEMP name,
            # then preserve the EXACT native extension (sniffed from the bytes) via _preserve_rename.
            _focus_frame(hwnd)
            on("register", "entry", "docstore")
            direct = _DirectPreview(pi_number, settings, erp_pdf)
            if direct.t:
                step("preview_opening", "active", "Fetching from the ERP report server")
            step("attachment_opening", "active", "Opening Document Storage")
            pressed = time.time()
            click_rel("attachment_btn", pause=0.5)
            store = until({"docstore"}, float(qpause.get("docstore_timeout", 45.0)), 3.0)
            answers_in = time.time() - pressed                  # how quick the ERP is at the moment
            files, empty = None, 0
            while store == "docstore" and not files and empty < 8:       # the list fills in after the screen
                time.sleep(0.6)
                files, empty = _attached_files(ox, oy), empty + 1
            shot(f"pi{idx}_02_attachment.png")
            # delete any stale download first, so the ERP's WebUtil writes a FRESH file (a leftover temp
            # of the same name can also trigger "Error transfering local file").
            try:
                if os.path.exists(tmp_att):
                    os.remove(tmp_att)
            except OSError:
                pass
            on("docstore", "dialog")
            if store and files != 0:
                click_rel("docstore_download", pause=1.0)
            # WAIT for the Java save dialog to actually appear before typing — it opens SLOWLY, and typing
            # early misses it entirely, leaving the default filename and a stuck dialog that blocks every
            # step after (confirmed live). Only interact once the dialog window is on screen.
            trouble = ""
            if not store:
                trouble = "Document Storage did not open"
                step("attachment_opening", "failed", trouble)
            elif files == 0:
                step("attachment_opening", "failed", "Document Storage lists no file for this PI")
            elif _wait_for_save_dialog(timeout=float(qpause.get("save_dialog_timeout", 40.0))):
                step("attachment_opening", "done", "Download dialog opened")
                step("attachment_opened", "active", "Downloading the supplier document")
                # Leftover text in the name field mangles the path and the ERP then reports "Error
                # transfering local file", so the field is emptied first.
                on("dialog")
                pyautogui.fill(*view.in_dialog(_save_dialog_hwnd(), ab["java_save_name"]), os.path.abspath(tmp_att), wipe=60, interval=0.02)
                asked = time.wall()
                pyautogui.click(*view.in_dialog(_save_dialog_hwnd(), ab["java_save_ok"]))
                on("dialog", "docstore")
                _wait_for_file(tmp_att, asked, float(qpause.get("download_timeout", 30.0)))
            else:
                trouble = "The download dialog did not open in time"
                step("attachment_opening", "failed", trouble)
            if store and files != 0 and not _fresh(tmp_att):
                # the download didn't land — an "Error transfering local file" dialog may be up; dismiss it
                # (OK is the default button) so it cannot block the Preview/Exit that follow.
                pyautogui.press("enter"); time.sleep(0.5)
            if _fresh(tmp_att):
                att_final = _preserve_rename(tmp_att, save_dir, base, cb, base)
            if att_final:
                step("attachment_opened", "done", f"Saved as {os.path.basename(att_final)}")
            elif files == 0:
                step("attachment_opened", "failed", "No supplier document is attached in the ERP")
            else:
                step("attachment_opened", "failed", "No usable supplier document was saved")
                if _fresh(tmp_att):
                    trouble = "The type of the downloaded supplier document is not known"
                trouble = trouble or "The supplier document was not saved"
            # EXIT Document Storage (SA_1041) back to PI Entry for the Preview. It is a full Forms screen,
            # NOT a dismissable popup — Esc does nothing (confirmed live: the Preview click then landed on
            # Document Storage's Download button and the Preview never opened). Close it via Action -> Exit
            # (the same Exit used to return to the grid), which returns to the calling PI Entry form.
            # Read-only: we only downloaded a file, we never changed Document Storage.
            on("docstore", "entry", "register")
            for patience in (min(30.0, 6.0 + 3 * answers_in),) * 2 + (30.0,):
                # Right after a download the click can be lost (29 Dec 2026). Then once more, but only while Document
                # Storage is really the open screen and a slow answer would have come: an Exit too many closes the PI.
                _focus_frame(hwnd)
                seen = _screen(ox, oy) or until({"docstore", "entry", "register"}, 15.0)
                if seen not in ("docstore", "unknown"):
                    break
                exit_screen(0.5)
                if until({"entry", "register"}, patience, 1.5):
                    break
            shot(f"pi{idx}_02b_back_to_entry.png")
            if _screen(ox, oy) is None:
                signed_in(session_trouble())
            if trouble:
                # Not the supplier's fault: never report it as a missing document. Try this PI again.
                direct.result()
                raise NotReady("The supplier document could not be downloaded: " + trouble)
            _focus_frame(hwnd)

            # --- PREVIEW SECOND -> the Oracle Reports PDF opens in the browser; read the rwservlet URL
            # from its address bar (any browser) and fetch over HTTP (proven, save-dialog-free). The
            # Preview button exists on BOTH PI Entry and the register and previews the current PI, so this
            # is robust to the exact screen. The browser can be slow, so give it time and RE-CLICK Preview
            # once if the URL isn't visible yet. ``preview_ok`` tracks whether the fetch saved a real PDF.
            preview_ok = direct.result()
            url = direct.url if preview_ok else None
            url_timeout = float(qpause.get("preview_url_timeout", 18.0))
            if preview_ok:
                step("preview_opening", "done", "Fetched from the ERP report server")
                step("preview_opened", "done", f"Saved as {os.path.basename(erp_pdf)}")
            else:
                seen = _screen(ox, oy)
                if seen in ("docstore", "register"):         # the Preview button is only on PI Entry
                    raise NotReady("Document Storage could not be closed, so the Preview could not be opened" if seen == "docstore"
                                   else "The PI was closed before its Preview was opened")
                already = set(_safari_report_url())
                step("preview_opening", "active", "Opening the ERP Preview")
                click_rel("preview_btn", pause=0.5)
                url = _read_preview_url(timeout=url_timeout, ignore=already)
                shot(f"pi{idx}_03_preview.png")
                if not url:
                    click_rel("preview_btn", pause=1.0)          # re-open the Preview, then read again
                    url = _read_preview_url(timeout=url_timeout)
                    shot(f"pi{idx}_03b_preview_retry.png")
            if url:
                from . import httpcapture
                if not preview_ok:
                    step("preview_opening", "done", "Preview report opened in the browser")
                    step("preview_opened", "active", "Saving the Preview PDF")
                    _pr = httpcapture.fetch_pdf(url, erp_pdf, retries=2)
                    preview_ok = bool(_pr.get("ok"))
                    saved = preview_ok
                else:
                    _pr, saved = {"ok": True}, False
                if saved:
                    step("preview_opened", "done", f"Saved as {os.path.basename(erp_pdf)}")
                elif not preview_ok:
                    step("preview_opened", "failed", f"The PDF could not be saved ({_pr.get('error')})")
                try:   # evidence + live targeting self-check + verified P_PI_NO cache
                    import json as _json
                    from ..parse.normalize import pi_numbers_match as _same
                    from . import resolver as _res
                    ppino = _res.extract_ppino(url)
                    actual = ""
                    try:
                        actual = _shown_pi(erp_pdf)[0]
                    except Exception:
                        pass
                    with open(os.path.join(save_dir, "_ppino_capture.jsonl"), "a",
                              encoding="utf-8") as _f:
                        _f.write(_json.dumps({"pi_intended": pi_number or pi_id, "pi_actual": actual,
                                              "pdf": os.path.basename(erp_pdf), "url": url,
                                              "ppino": ppino}) + "\n")
                    # Verify the Preview really shows the intended PI (spacing and punctuation aside).
                    hit = bool(actual and pi_number and _same(pi_number, actual))
                    if hit and ppino:
                        _res.learn(pi_number, ppino)   # cache the verified pairing (known PI number)
                    if actual and pi_number and not hit:
                        step("located", "failed", f"The ERP opened PI {actual} instead")
                        cb(stage="capture", ok=False, captured=len(pairs),
                           message=f"TARGETING MISS: expected {pi_number} but Preview shows {actual}")
                except Exception:
                    pass
            else:
                step("preview_opening", "failed", "The Preview window did not open in time")
                cb(stage="capture", ok=False, captured=len(pairs),
                   message=f"{base}: Preview URL not found (see logs/autorun_shots/pi{idx}_03_preview.png)")
            _close_preview_windows(); time.sleep(0.4)
            # drop the reserved placeholder if the Preview never wrote a real PDF
            if not preview_ok:
                try:
                    if os.path.exists(erp_pdf) and os.path.getsize(erp_pdf) == 0:
                        os.remove(erp_pdf)
                except OSError:
                    pass

            # return to the grid for the next row
            _minimize_safari(); _focus_frame(hwnd)
            to_register(blind=True)
            shot(f"pi{idx}_04_back.png")

            # The Preview counts as captured ONLY if the HTTP fetch actually saved a real PDF — not
            # merely if a file of that name is fresh. Otherwise a PDF attachment that took the Preview's
            # <PI>.pdf name (when the Preview failed) would masquerade as the Preview and get validated
            # against itself. Preview and attachment must remain two distinct files.
            got_erp = preview_ok and os.path.exists(erp_pdf)
            got_att = att_final is not None and os.path.exists(att_final)
            # Record which original-named files belong to this PI, so the cross-check still pairs them.
            capmanifest.upsert(save_dir, pi_id=pi_id, pi_number=pi_number,
                               preview=os.path.basename(erp_pdf) if got_erp else None,
                               attachment=os.path.basename(att_final) if got_att else None)
            if got_erp:
                pairs.append({"index": idx, "pi_id": pi_id, "pi_number": pi_number,
                              "erp_pdf": erp_pdf, "att_pdf": att_final})
                cb(stage="capture", ok=True, captured=len(pairs),
                   message=f"Captured {base}" + ("" if got_att else " (attachment missing/unreadable)"))
            else:
                cb(stage="capture", ok=False, captured=len(pairs),
                   message=(f"{base}: no Preview PDF saved — the Preview did not land (wrong screen, "
                            f"e.g. not on the PI Register, or a layout mismatch). See "
                            f"logs/autorun_shots/pi{idx}_*.png."))
                break
        except Exception as e:
            trouble = session_trouble()
            if trouble:                                     # not this PI's fault: wait for the login, then start it again
                _drop(erp_pdf, empty_only=not isinstance(e, NotReady))
                if wait_for_login(trouble):
                    raise control.Restart() from None
            if isinstance(e, NotReady) and not located:
                step("located", "failed", str(e))
            _drop(erp_pdf, empty_only=not isinstance(e, NotReady))
            cb(stage="capture", ok=False, captured=len(pairs),
               message=str(e) if isinstance(e, NotReady) else f"{base}: {type(e).__name__}: {e}")
            break
        except (control.Stopped, control.Restart):
            _drop(erp_pdf)                                  # the reserved, still empty Preview name
            raise
        finally:
            control.on_resume(None)
    return pairs
