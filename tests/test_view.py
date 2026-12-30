"""The ERP on a PC with a display scaling of 100%: everything was measured with 125% and is converted (erp/view.py).
The pictures are the user's own ("screens"), reduced to what a PC with 100% shows."""
import os
import sys
import types

import pytest
from PIL import Image

from piauto import desktop
from piauto.erp import approve, capture as cap, grid, view
from test_actions import REMARK, erp                                     # noqa: F401 - fixture

SHOTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "screens")
RAW = {n: getattr(cap, n) for n in ("_read_box", "_screen", "_focus_frame", "_where", "_find_forms_hwnd")}
SHIFT = approve._shift


@pytest.fixture
def at100(monkeypatch):
    monkeypatch.setattr(desktop, "scaling", lambda: 100)


def _shown(monkeypatch, name):
    """The screen of a PC with 100% on which the ERP window stands where the bot puts it."""
    full = Image.new("RGB", (2400, 1350), (90, 90, 90))
    full.paste(Image.open(os.path.join(SHOTS, name)).convert("RGB"), (320, 60))
    small = full.resize((1920, 1080), Image.BOX)
    monkeypatch.setitem(sys.modules, "pyautogui", types.SimpleNamespace(screenshot=lambda: small))


def test_with_125_nothing_is_converted(monkeypatch):
    real = types.ModuleType("pyautogui")
    monkeypatch.setitem(sys.modules, "pyautogui", real)
    assert view.mouse() is real and view.factor() == 1
    monkeypatch.setattr(desktop, "scaling", lambda: 0)                    # not known: as before
    assert view.mouse() is real
    assert view.as_printed("Pt-030427/2026") == "Pt-030427/2026" and view.in_dialog(5, (1008, 622)) == (1008, 622)


def test_every_click_and_the_window_are_converted(at100, monkeypatch):
    done, moved = [], []
    real = types.ModuleType("pyautogui")
    real.click = lambda *a, **k: done.append(("click", *a))
    real.doubleClick = lambda *a, **k: done.append(("double", *a))
    real.press = lambda key, **k: done.append(("press", key))
    real.moveTo = lambda *a: done.append(("move", *a))
    real.mouseDown, real.mouseUp = lambda: done.append("down"), lambda: done.append("up")
    monkeypatch.setitem(sys.modules, "pyautogui", real)
    m = view.mouse()
    from piauto.erp import approve
    monkeypatch.setattr(approve, "HOLD", 0)
    approve.press(m, 320 + 631, 60 + 554)                                 # Save: where it is on this screen, held down, let go
    assert done == [("move", 761, 491), "down", "up"]
    done.clear()
    m.FAILSAFE = False
    m.click(320 + 206, 60 + 183)
    m.click()
    m.doubleClick(546, 331)
    m.press("enter")
    assert real.FAILSAFE is False and done == [("click", 421, 194), ("click", None, None), ("double", 437, 265), ("press", "enter")]
    gui = types.SimpleNamespace(GetWindowRect=lambda h: (256, 48, 1280, 784), MoveWindow=lambda *a: moved.append(a))
    monkeypatch.setitem(sys.modules, "win32gui", gui)
    view.move(7, 320, 60, 1280, 920)
    assert moved == [(7, 256, 48, 1024, 736, True)] and view.rect(7) == (320, 60, 1600, 980)


def test_the_save_dialog_is_found_where_it_opened(at100, monkeypatch):
    spot = lambda left, top: monkeypatch.setitem(sys.modules, "win32gui", types.SimpleNamespace(GetWindowRect=lambda h: (left, top, left + 500, top + 350)))
    spot(round(646 * .8), round(294 * .8))
    assert view.in_dialog(1, (1008, 622)) == (1008, 622)
    spot(round(646 * .8) + 100, round(294 * .8) + 60)
    assert view.in_dialog(1, (1008, 622)) == (1008 + 125, 622 + 75)
    assert view.in_dialog(None, (1008, 622)) == (1008, 622)


def test_the_real_screens_are_read_at_100_as_at_125(at100, monkeypatch):
    read = lambda box: RAW["_read_box"](320, 60, approve.BOX[box])
    _shown(monkeypatch, "register_one_pi.png")
    assert RAW["_screen"](320, 60) == "register" and SHIFT(320, 60) is None
    assert read("records") == "1" and approve._amount(read("amount")) is not None and "Submitted" in read("status")
    for name, task in (("approval_pass.png", "PI Verified By Team ERP"), ("approval_send_back.png", "PI Send Back To Merchant"),
                       ("approval_moved.png", None), ("approval_moved_send_back.png", None)):
        _shown(monkeypatch, name)
        got = SHIFT(320, 60)
        want = approve.find_window(Image.open(os.path.join(SHOTS, name)))
        assert got is not None and max(abs(a - b) for a, b in zip(got, want)) <= 3, (name, got, want)
        if task:
            x0, y0, x1, y1 = approve.BOX["task"]
            shown = RAW["_read_box"](320, 60, (x0 + got[0], y0 + got[1], x1 + got[0], y1 + got[1]))
            assert approve.fold(shown) == approve.fold(task), (name, shown)


@pytest.mark.parametrize("read, meant", [
    ("Pt-030427/2026", "PI-030427/2026"), (">| Send Back To Merchant", "PI Send Back To Merchant"), ("NL/AGL/Pt-222/26", "NL/AGL/PI-222/26"),
    ("PT-030427/2026", "PT-030427/2026"), ("MT2304412", "MT2304412"), ("Pt-A12", "Pt-A12"), ("Script-5", "Script-5"), ("4,071.83", "4,071.83")])
def test_only_the_one_known_misreading_is_corrected(at100, read, meant):
    assert view.as_printed(read) == meant


@pytest.mark.parametrize("action, pi, remark", [("pass", "PI/ATA-1/2026", ""), ("send_back", "CY261207", REMARK)])
def test_a_whole_pass_and_send_back_at_100(at100, erp, monkeypatch, tmp_path, action, pi, remark):
    """The simulated ERP gets the real pixels; it knows its buttons in the measured positions only."""
    places = [(320 + x + mx, 60 + y + my) for x, y in approve.POINT.values() for mx, my in ((0, 0), erp.moved)]

    def click(x, y):
        hit = [p for p in places if abs(p[0] * .8 - x) <= .5 and abs(p[1] * .8 - y) <= .5]
        assert len(hit) == 1, (x, y, hit)
        erp.click(*hit[0])
    pag = sys.modules["pyautogui"]
    monkeypatch.setattr(pag, "click", click)
    monkeypatch.setattr(cap, "_shots_dir", lambda *a: str(tmp_path))
    monkeypatch.setattr(pag, "screenshot", lambda: Image.new("RGB", (100, 100)))
    approve.act(action, pi, erp.pis[pi]["amount"], remark)
    assert erp.saves == [(pi, action, remark)] and "?" not in erp.clicks


def test_the_excel_button_is_found_at_100(monkeypatch):
    im = Image.new("RGB", (1920, 1080), (200, 200, 200))
    im.paste((255, 140, 0), (600, 700, 658, 720))                        # Refresh: 72 measured pixels wide
    from PIL import ImageGrab
    monkeypatch.setattr(ImageGrab, "grab", lambda all_screens=True: im)
    x, y = grid._find_excel_button_xy((256, 48, 1280, 784), k=0.8)
    assert x == (600 + 657) // 2 + 72 and 700 <= y < 720


def test_the_check_of_the_pc_knows_both_scalings(monkeypatch):
    from piauto.extract import ocr
    monkeypatch.setattr(desktop, "trouble", lambda: "")
    monkeypatch.setattr(cap, "_find_forms_hwnd", lambda *a: 1)
    monkeypatch.setattr(ocr, "available", lambda: True)
    for percent, size, ready in ((100, (1366, 768), False), (100, (1600, 900), True), (125, (1920, 1080), True), (125, (1600, 900), False)):
        monkeypatch.setattr(desktop, "scaling", lambda: percent)
        monkeypatch.setattr(desktop, "screen", lambda: size)
        assert desktop.report()["ready"] is ready, (percent, size, desktop.report())


def test_the_pictures_of_a_run_can_be_seen_in_the_panel_but_not_the_rest_of_the_desktop(tmp_path, monkeypatch):
    import io
    from piauto.web import server
    im = Image.new("RGB", (1920, 1080), (255, 0, 0))
    im.paste((0, 255, 0), (320, 60, 1600, 980))
    im.save(tmp_path / "pi1_03_preview.png")
    (tmp_path / "notes.txt").write_text("x")
    monkeypatch.setattr(server, "SHOTS", str(tmp_path))
    c = server.app.test_client()
    assert c.get("/api/shots").status_code == 401 and c.get("/api/shots/pi1_03_preview.png").status_code == 401
    with c.session_transaction() as s:
        s["user"] = "admin"
    assert [x["name"] for x in c.get("/api/shots").json] == ["pi1_03_preview.png"]
    r = c.get("/api/shots/pi1_03_preview.png")
    got = Image.open(io.BytesIO(r.data))
    assert r.mimetype == "image/png" and got.size == (1280, 920) and got.getcolors() == [(1280 * 920, (0, 255, 0))]
    for bad in ("notes.txt", "..%5Cnotes.txt", "nothing.png"):
        assert c.get("/api/shots/" + bad).status_code == 404
