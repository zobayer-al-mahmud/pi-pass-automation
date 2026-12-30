"""Pass ONE checked PI, or send it back, in the ERP. The only code in the project that saves anything there.

The way a person does it: PI Register -> search the PI -> the green ">>" at the end of its row -> window
"Win Approval" -> Select Task -> (send back only) Remarks/Message -> "<< Save".

Whether a PI may be passed or sent back is decided in ``piauto.actions``. Here every step is read from
the screen before the next click, and Save is pressed once, only when the PI number, the amount, the
status, the task and the remark on the screen are all the expected ones. Anything unclear ends without
saving. After Save the PI is searched again, and only what the register then shows counts as done.

Layout measured on the user's screenshots of 24 Dec 2026, relative to the ERP window at capture.FRAME.
The ERP does not always open the approval window at the same place (27 Dec 2026: 76 right, 35 down), so it
is found on the screen by its title bar, and everything in it is read and clicked where it really is.
"""
from __future__ import annotations

import os
import re
from difflib import SequenceMatcher

import time as real_time

from .. import control
from ..actions import PASS, SEND_BACK, TASKS
from ..control import clock as time
from . import capture as cap

POINT = {
    "search": (206, 183),           # PI No search box above the list
    "open": (911, 268),             # ">>" of the first row
    "task_arrow": (751, 364),       # Win Approval: arrow of Select Task
    "remark": (569, 452),           # Win Approval: Remarks/Message
    "save": (631, 554),
    "cancel": (745, 554),
}
BOX = {
    "number": cap.SELECTED_BOX,     # "Display": full PI number of the selected row
    "records": (107, 786, 163, 808),    # "Total record"
    "amount": (315, 258, 402, 279),     # PI Value, first row
    "status": (971, 259, 1048, 280),    # PI Status, first row
    "filter": (938, 178, 1026, 198),    # which list the register shows: "PI Submitted..."
    "window": (306, 213, 402, 234),     # title of the approval window
    "submitted": (312, 257, 810, 277),  # "PI Submitted By Dated-... by ..."
    "task": (438, 357, 738, 373),
    "remark": (314, 411, 825, 494),
    "save": (580, 544, 684, 565),
    "cancel": (694, 544, 797, 565),
}
IN_WINDOW = {"window", "submitted", "task", "task_arrow", "remark", "save", "cancel"}
TITLE_BAR = {"colour": (41, 56, 76), "left": 286, "bottom": 233, "width": 570}      # where it was measured
# Rows further down the list, empty when one PI is shown. A message box of the ERP covers part of it.
CALM = (440, 340, 870, 700)


class Refused(Exception):
    """This PI was not touched and the register is showing again: the next PI may go on."""


class Halt(Exception):
    """Nothing was saved, but the ERP is not on a known screen: stop here."""


class Unconfirmed(Exception):
    """Save was pressed and the result could not be read back: a person looks, or the register is asked again."""


class Message(Unconfirmed):
    """After Save the ERP shows a message. It is never answered here."""


def fold(s) -> str:
    """A PI number without what text recognition confuses: "PI/" read as "PV", I/l/| and 1, O and 0."""
    s = re.sub(r"P\s*[I1L|]\s*/", "PV", str(s or "").upper())
    s = re.sub(r"[IL|!]", "1", s).replace("O", "0")
    return re.sub(r"[^A-Z0-9]", "", s)


def same_text(want, shown) -> bool:
    """The remarks box shows ``want``. A long remark may be cut off at the edge of the box, so all that
    is shown must be in the remark, and enough of it must be shown."""
    squash = lambda t: re.sub(r"[^A-Z0-9]", "", re.sub(r"[IL|!]", "1", str(t or "").upper()).replace("O", "0"))
    a, b = squash(want), squash(shown)
    if not a or len(b) < min(len(a), 25) * 0.8 or len(b) > len(a) * 1.1 + 3:
        return False
    same = sum(m.size for m in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks())
    return same >= 0.92 * len(b) and SequenceMatcher(None, a[:12], b[:12]).ratio() >= 0.75


def same_figures(want, shown) -> bool:
    """Every digit of ``want`` that is in view stands in ``shown`` at its place, and no other digit does. A key
    that was dropped or typed twice must not give the merchant another amount or date."""
    def signs(t):
        return [(re.sub("[IL|!]", "1", c.upper()).replace("O", "0"), c.isdigit()) for c in t or ""
                if re.match(r"[A-Za-z0-9|!]", c)]
    a, b = signs(want), signs(shown)
    same = [m for m in SequenceMatcher(None, "".join(c for c, _ in a), "".join(c for c, _ in b),
                                       autojunk=False).get_matching_blocks() if m.size]
    if not same:
        return False
    in_a = {i for m in same for i in range(m.a, m.a + m.size)}
    in_b = {i for m in same for i in range(m.b, m.b + m.size)}
    end = max(in_a) if len(b) < 0.9 * len(a) else len(a) - 1            # a long remark is cut off by the box
    return (all(i in in_a for i, (_, digit) in enumerate(a) if digit and i <= end)
            and all(i in in_b for i, (_, digit) in enumerate(b) if digit))


def _written(shown) -> str:
    """The text of a field, or '' when it is empty: the edge of an empty field is often read as "|"."""
    return (shown or "").strip() if re.search(r"[A-Za-z0-9]{2}", shown or "") else ""


def _amount(shown):
    m = re.fullmatch(r"\D{0,2}(\d{1,3}(?:,\d{3})*|\d+)\.(\d\d)\D{0,2}", (shown or "").strip())
    return float(m.group(1).replace(",", "") + "." + m.group(2)) if m else None


def find_window(picture):
    """How far the approval window is from where it was measured, as (right, down), or None when there is
    none. Its title bar is the only dark bar of this width in the ERP, and 22 rows high."""
    from PIL import Image, ImageChops
    picture = picture.convert("RGB")
    r, g, b = ImageChops.difference(picture, Image.new("RGB", picture.size, TITLE_BAR["colour"])).split()
    raw = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v <= 14 else 0).tobytes()
    bars = []                                                # (left, length) of the longest dark run of each row
    for y in range(picture.height):
        row = raw[y * picture.width:(y + 1) * picture.width]
        run = max(row.split(b"\0"), key=len)
        bars.append((row.index(run), len(run)) if run else (0, 0))
    whole = lambda y: abs(bars[y][1] - TITLE_BAR["width"]) <= 6
    for y in range(22, picture.height - 1):
        if whole(y) and whole(y + 1) and bars[y - 21][1] >= TITLE_BAR["width"] - 30 and \
                abs(bars[y - 21][0] - bars[y][0]) <= 25:
            return bars[y][0] - TITLE_BAR["left"], y - TITLE_BAR["bottom"]
    return None


def _shift(ox, oy):
    """``find_window`` on the screen as it is now."""
    pyautogui = cap.view.mouse()
    return find_window(pyautogui.screenshot().crop(
        (ox, oy, ox + cap.FRAME["w"], oy + cap.FRAME["h"])))


def _picture(ox, oy):
    """What the empty part of the list looks like."""
    pyautogui = cap.view.mouse()
    x0, y0, x1, y1 = CALM
    return pyautogui.screenshot().convert("L").crop((ox + x0, oy + y0, ox + x1, oy + y1))


HOLD = 0.15                      # seconds a button is held down


def press(mouse, x, y) -> None:
    """Press a button of the approval window the way a person does: go there, hold it down for a moment, let go. A click
    without any duration sometimes only moves the focus to the button, and the ERP does nothing (seen four times with Save:
    afterwards it had the focus frame, and nothing else had changed). Never interrupted halfway."""
    mouse.moveTo(x, y)
    real_time.sleep(HOLD)
    mouse.mouseDown()
    try:
        real_time.sleep(HOLD)
    finally:
        mouse.mouseUp()


def _covered(before, now) -> bool:
    """Something (a message of the ERP) lies over the part that looked like ``before``."""
    from PIL import ImageChops
    diff = ImageChops.difference(before, now).point(lambda v: 255 if v > 24 else 0)
    return diff.histogram()[255] > 0.01 * diff.width * diff.height


def tidy(remark="") -> str:
    """After an action that did not work out: '' when the PI Register is free for the next step, else what is
    in the way. An approval window left open is closed with Cancel, which saves nothing; never one with
    another remark than ours in it."""
    real = cap.view.mouse()
    hwnd = cap._find_forms_hwnd()
    if not hwnd:
        return cap.desktop.no_erp() + " " + cap.LOGIN
    ox, oy = cap._focus_frame(hwnd)[:2]

    def read(name, psm=7):
        x0, y0, x1, y1 = BOX[name]
        return cap._read_box(ox, oy, (x0 + dx, y0 + dy, x1 + dx, y1 + dy), psm) or ""
    for n in range(5):                                       # looked at once more after the last Cancel
        dx, dy = _shift(ox, oy) or (0, 0)
        if not re.search(r"Win\s*Approval", read("window"), re.I):
            return "" if cap._screen(ox, oy) in ("register", "unknown") else (
                "The ERP is not on the PI Register. Open it with the submitted list, then press Resume.")
        text = _written(read("remark", 6))
        if n == 4 or (text and not same_text(remark, text)) or not re.search(r"Cancel", read("cancel"), re.I):
            break
        control.check()
        press(real, ox + POINT["cancel"][0] + dx, oy + POINT["cancel"][1] + dy)
        time.sleep(2.0)
    return "An approval window is still open in the ERP. Close it with Cancel, then press Resume."


def act(action, pi_number, amount, remark="", *, settings=None, note=None, saving=None, saved_before=False):
    """Do ``action`` for one PI. Returns what the register shows afterwards; raises Refused, Halt or
    Unconfirmed. ``saving()`` is called right before Save, so the attempt is on record first.
    ``saved_before``: Save was already pressed for this PI and the result is not known. Then the register is
    asked first, and Save is only pressed again when the PI is still waiting there."""
    pi_number, remark = (pi_number or "").strip(), (remark or "").strip()
    if action not in TASKS or not pi_number or amount is None:
        raise Refused("The action, the PI number or the amount is missing")
    if (action == SEND_BACK) != bool(remark):
        raise Refused("A send back needs a remark and a pass must not have one")
    if not remark.isascii() or "\n" in remark:
        raise Refused("The remark has characters that cannot be typed")

    real = cap.view.mouse()
    real.FAILSAFE = False
    hands = control.Hands(real, time)
    cfg = ((settings or {}).get("erp", {}) or {}).get("approve", {}) or {}
    point, box = {**POINT, **(cfg.get("point") or {})}, {**BOX, **(cfg.get("box") or {})}
    wait = {"search": 120.0, "window": 25.0, "result": 120.0, **(cfg.get("wait") or {})}
    note = note or (lambda message: None)

    hwnd = cap._find_forms_hwnd()
    if not hwnd:
        raise Halt("The ERP window is not open")
    cap._minimize_safari()
    ox, oy = cap._focus_frame(hwnd)[:2]

    moved = [0, 0]                                           # of the approval window, set by window_open()

    def follow():
        """The ERP window can be moved while this runs; everything is read and clicked where it is now."""
        nonlocal ox, oy
        now = cap._where(hwnd)
        if now is None:
            raise Halt("The ERP window was closed")
        if now != (ox, oy):
            ox, oy = now

    def read(name, psm=7):
        follow()
        dx, dy = moved if name in IN_WINDOW else (0, 0)
        x0, y0, x1, y1 = box[name]
        return cap._read_box(ox, oy, (x0 + dx, y0 + dy, x1 + dx, y1 + dy), psm)

    def at(name):
        follow()
        dx, dy = moved if name in IN_WINDOW else (0, 0)
        return ox + point[name][0] + dx, oy + point[name][1] + dy

    def click(name, pause=0.5):
        hands.click(*at(name))
        time.sleep(pause)

    def shot(name):
        try:
            real.screenshot().save(os.path.join(cap._shots_dir(), f"action_{cap._safe_name(pi_number)}_{name}.png"))
        except Exception:  # noqa: BLE001 - only evidence
            pass

    def window_open():
        follow()
        moved[:] = _shift(ox, oy) or (0, 0)
        return bool(re.search(r"Win\s*Approval", read("window") or "", re.I))

    def until(test, seconds, every=0.4):
        end, watch = time.time() + seconds, cap._Watch()
        while True:
            got = test()
            if got or time.time() >= end or watch() or cap.no_database(ox, oy):         # a lost session: no use waiting on
                return got
            time.sleep(every)

    def search():
        hands.fill(ox + point["search"][0], oy + point["search"][1], pi_number, wipe=40, interval=0.03)
        hands.press("enter")
        time.sleep(0.8)

    def shown():
        """The register shows this PI and no other."""
        return fold(read("number")) == fold(pi_number) and (read("records") or "") == "1"

    def gone():
        """The list is empty for this number. "Display" can go on showing the old number, so it is not asked."""
        return ((read("records") or "") in ("0", "O", "o") and _amount(read("amount")) is None
                and not _written(read("status")))

    def error():
        """The ERP lost its database: an empty list says nothing then."""
        said = cap.no_database(ox, oy)
        if said:
            shot("after_save")
            raise Unconfirmed("Save was pressed, but then the ERP could not search any more. " + said)

    def left():
        """The PI has really left the list. An empty list alone does not prove it: it is also empty while a search is running
        and when the ERP has lost its database. So the whole list is asked for first, which has to come, and then the PI
        again, for longer than that took."""
        asked = time.time()
        hands.fill(*at("search"), "", wipe=40, interval=0.03)
        hands.press("enter")
        time.sleep(0.8)
        alive = until(lambda: re.fullmatch(r"[1-9]\d*", read("records") or ""), wait["search"])
        error()
        took = time.time() - asked if alive else 20.0
        if saved_before and not alive:
            shot("after_save")
            raise Unconfirmed("Save was pressed before, and the PI Register shows no PI at all, so the result cannot be "
                              "confirmed. Check the filter of the PI Register")
        # After a new login the register opens with another list, in which the PI is missing for another reason.
        if saved_before and not until(lambda: re.search(r"Submit", read("filter") or "", re.I), 6.0):
            shot("after_save")
            raise Unconfirmed("Save was pressed before. The PI Register does not show the list of submitted PIs now, "
                              "so the result cannot be confirmed. Choose \"PI Submitted By\" there and press Retry")
        search()
        end, since = time.time() + wait["result"], None
        while time.time() < end:
            error()
            since = (since or time.time()) if gone() else None
            if since and time.time() - since >= max(3.0, 2 * took):
                error()
                return True
            if shown():
                return False
            time.sleep(0.5)
        return False

    def handled(status):
        return re.search(r"Verif|Approv|Pass" if action == PASS else r"Back|Return", status, re.I)

    def cancelled() -> bool:
        """Close the approval window with Cancel, which saves nothing. A Cancel that was lost is pressed again, but only
        while the window is seen to be open and says Cancel at that place."""
        for _ in range(3):
            if not (window_open() and re.search(r"Cancel", read("cancel") or "", re.I)):
                break
            control.check()
            press(real, *at("cancel"))
            if until(lambda: not window_open(), 6.0):
                break
        return not window_open() and cap._screen(ox, oy) == "register"

    def give_up(why):
        """Close the approval window. Nothing was saved."""
        shot("cancelled")
        if window_open():
            if cancelled():
                raise Refused(why + ". Cancelled, nothing was saved")
        raise Halt(why + ". Nothing was saved, but the approval window may still be open: press Cancel in it")

    # 1. the right PI, still waiting, with the amount that was checked
    screen = cap._screen(ox, oy)
    if screen == "unknown":
        raise Halt("The screen cannot be read: text recognition is not installed")
    if screen != "register":
        raise Halt("The ERP is not on the PI Register")
    if window_open():                                        # left open: closed with Cancel, which saves nothing
        if _written(read("remark", 6)) or not re.search(r"Cancel", read("cancel") or "", re.I):
            raise Halt("An approval window with a remark is already open in the ERP. Close it first")
        note("Closing the approval window that was left open")
        if not cancelled():
            raise Halt("The approval window that was left open could not be closed. Press Cancel in it")
    note("Save was pressed before. Asking the PI Register what became of it" if saved_before else "Searching the PI Register")
    search()
    if saved_before:
        seen = 0
        end = time.time() + wait["result"]
        while time.time() < end and seen < 3 and not shown():
            error()
            seen = seen + 1 if gone() else 0
            time.sleep(0.5)
        if seen >= 3 and left():
            shot("after_save")
            return "No longer in the list of submitted PIs"
        if shown() and handled((read("status") or "").strip()):
            shot("after_save")
            return f"PI Status: {(read('status') or '').strip()}"
    if not until(shown, wait["search"]):
        shot("search")
        raise Refused("The PI Register did not show exactly this one PI")
    time.sleep(0.5)
    until(lambda: _amount(read("amount")) is not None and (read("status") or ""), 6.0)
    listed, status = _amount(read("amount")), read("status") or ""
    if listed is None or abs(listed - float(amount)) > 0.005:
        shot("search")
        raise Refused(f"The register shows the amount {'unreadable' if listed is None else f'{listed:,.2f}'}, "
                      f"but {float(amount):,.2f} was checked")
    if not re.search(r"Submitted", status, re.I):
        shot("search")
        raise Refused(f"The PI is not waiting for approval any more (status: {status or 'unreadable'})")
    calm = _picture(ox, oy)
    if not shown():
        raise Refused("The PI Register changed while it was being read")

    # 2. the approval window and the task
    note("Opening the approval window")
    click("open")
    if not until(window_open, wait["window"]):
        shot("window")
        raise Halt("The approval window did not open")
    if not until(lambda: re.search(r"Submitted", read("submitted") or "", re.I), 8.0):
        give_up("The approval window does not say that the PI was submitted")
    is_task = lambda: fold(read("task")) == fold(TASKS[action])
    note(f"Selecting {TASKS[action]}")
    for _ in range(2):
        if until(is_task, 1.0):
            break
        click("task_arrow", 0.8)
        hands.press("home")
        time.sleep(0.3)
        if action == SEND_BACK:                              # the second of the two tasks
            hands.press("down")
            time.sleep(0.3)
        hands.press("enter")
        time.sleep(0.8)
    if not until(is_task, 2.0):
        give_up(f"The task could not be set to {TASKS[action]}")

    # 3. the remark, for a send back only
    if action == SEND_BACK:
        note("Writing the remark")
        hands.fill(*at("remark"), remark, wipe=5, interval=0.02)
        def as_written():
            return any(same_text(remark, t) and same_figures(remark, t) for t in (read("remark", 6), read("remark", 4)))
        if not until(as_written, 5.0, 0.8):
            give_up("The remark in the ERP does not read as it was written")

    # 4. everything once more, then Save, once
    if not (window_open() and is_task() and re.search(r"Save", read("save") or "", re.I)):
        give_up("The approval window changed before saving")
    shot("before_save")
    control.check()                                          # the last moment a Stop prevents the action
    if saving:
        saving()
    press(real, *at("save"))

    # 5. what the register says now
    note("Saved. Reading the result from the PI Register")
    time.sleep(1.0)
    if not until(lambda: not window_open(), wait["window"]):
        shot("after_save")
        raise Unconfirmed("The approval window stayed open after Save")
    time.sleep(1.0)
    if cap._screen(ox, oy) != "register" or _covered(calm, _picture(ox, oy)):
        shot("after_save")                                   # never answer a question we have not seen
        raise Message("The ERP shows a message after Save. Read and answer it in the ERP")
    search()
    seen, result = 0, ""
    end = time.time() + wait["result"]
    while time.time() < end:
        error()
        records, number, status = read("records") or "", read("number") or "", (read("status") or "").strip()
        if records in ("0", "O", "o") and gone():
            now = "No longer in the list of submitted PIs"
        elif records == "1" and fold(number) == fold(pi_number) and handled(status):
            now = f"PI Status: {status}"
        else:
            now = ""
        seen = seen + 1 if now and now == result else int(bool(now))
        result = now
        if seen >= 3 and result.startswith("No longer") and not left():
            seen, result, end = 0, "", max(end, time.time() + 10)
            continue
        if seen >= 3:                                        # not just a moment while the list is redrawn
            shot("after_save")
            return result
        time.sleep(0.5)
    shot("after_save")
    raise Unconfirmed("Save was pressed, but the PI Register still shows the PI as before" if shown() else
                      "Save was pressed, but the PI Register could not be read afterwards")
