"""SIMULATED ERP screen for the capture code: no real window, mouse, keyboard or network. A virtual
clock adds up every wait the code asks for. It proves the click sequence runs and measures waiting;
it proves nothing about the real ERP.

``lag`` makes the ERP slow the way the real one is: clicks and keys wait in a queue, each takes ``lag``
seconds, acts on the screen that is open by then, and the old screen stays visible meanwhile."""
import os
import shutil
import sys
import types


def run(preview_src, attachment_src, save_dir, *, pi="CY261211", direct=None, preview_opens=True,
        on_action=None, st=None, lag=0.0, files=1, previous="CY261210", dialog=True, reads_as=None):
    """Returns (pairs, seconds, clicks, steps). ``direct``: (report id, entry no) already known.
    ``on_action(st)`` is called before every click and key; ``st["screen"]`` is the ERP screen shown.

    ``reads_as`` is what the register's tiny "Display" field is READ as once the search has run, when
    that differs from the PI number itself -- the real screen mangles slashed numbers badly."""
    from piauto import control
    from piauto.erp import capture as cap, grid, httpcapture, resolver
    st = {} if st is None else st
    st.setdefault("screen", "register")
    st.update({"t": 1_800_000_000.0, "clicks": [], "typed": "", "preview": False, "keys": 0, "actions": 0,
               "dialog": False, "selected": previous, "queue": [], "free": 0.0, "stray": []})

    def nap(s):
        control.check()
        st["t"] += s
    clock = types.SimpleNamespace(time=lambda: st["t"], wall=lambda: st["t"], sleep=nap)

    def act():
        st["actions"] += 1
        if on_action:
            on_action(st)

    def spend(s):
        st["t"] += s

    def later(effect):
        """The ERP works through its queue one by one."""
        st["free"] = max(st["free"], st["t"]) + lag
        st["queue"].append((st["free"], effect))
        settle()

    def settle():
        while st["queue"] and st["queue"][0][0] <= st["t"]:
            st["queue"].pop(0)[1]()

    def erp_click(name):
        scr = st["screen"]
        if st.get("trouble"):                                # logged out: nothing happens any more
            return
        if name == "attachment_btn" and scr == "entry":
            st["screen"] = "docstore"
        elif name == "docstore_download" and scr == "docstore":
            st["dialog"] = dialog
        elif name == "action_exit" and st.get("lost_exits"):  # still busy with the file: the click is lost
            st["lost_exits"] -= 1
        elif name == "action_exit":                          # one exit too many closes the register
            st["screen"] = {"docstore": "entry", "entry": "register"}.get(scr, "home")
        elif name in ("attachment_btn", "docstore_download"):
            st["stray"].append((name, scr))                  # landed on the wrong screen

    def click(x=None, y=None, **k):
        act()
        spend(0.1)
        ab, rel = cap.ABS, cap.REL
        for name, (px, py) in {**{n: (p[0] + 320, p[1] + 60) for n, p in rel.items() if isinstance(p, tuple)},
                               **ab}.items():
            if (x, y) == (px, py):
                st["clicks"].append(name)
                if name == "action_menu" and "lost_menus" in st:
                    st["menu"] = st.get("lost_menus", 0) <= 0
                    st["lost_menus"] = st.get("lost_menus", 0) - 1
                if name == "action_exit" and "lost_menus" in st:
                    assert st.get("menu"), "Exit was clicked without a menu: on the X that deletes a file"
                    st["menu"] = False
                if name in ("attachment_btn", "docstore_download", "action_exit"):
                    later(lambda name=name: erp_click(name))
                if name == "java_save_ok" and not st.get("trouble"):
                    st["dialog"] = False
                    shutil.copy(attachment_src, st["typed"])
                    os.utime(st["typed"], (st["t"] + 0.5, st["t"] + 0.5))
                if name == "preview_btn" and preview_opens and st["screen"] == "entry":
                    st["preview"] = True
                    st["seen_at"] = st["t"] + 3.0                    # the browser needs a moment

    def press(key, presses=1, interval=0.0, _pause=True, **k):
        act()
        st["keys"] += presses
        if key == "enter" and st["clicks"] and st["clicks"][-1] == "pi_filter_box":
            if st.get("answers") is not None:                    # [(seconds, what "Display" shows, records, message line)]
                for after, *shows in st["answers"]:
                    st["queue"].append((st["t"] + after, lambda s=shows: st.update(selected=s[0], records=s[1], line=s[2])))
                settle()
            else:
                later(lambda wanted=(reads_as or st["typed"]): st.__setitem__("selected", wanted))
        spend((0.1 if _pause else 0) + interval * presses)

    def open_row(*a, **k):
        act()
        st["clicks"].append("open_row")
        later(lambda: st.update(screen="entry", opened=st["selected"]))
        spend(0.1)

    def hotkey(*a, **k):
        act()
        st["typed"] = ""                                     # select all; whatever comes next replaces it
        spend(0.1)

    def typewrite(s, interval=0.0, _pause=True, **k):
        act()
        st["typed"] += s
        spend((0.1 if _pause else 0) + interval * len(s))

    pag = types.ModuleType("pyautogui")
    pag.click, pag.doubleClick = click, open_row
    pag.press, pag.hotkey = press, hotkey
    pag.typewrite = typewrite
    def screenshot(*a, **k):
        if "lost_menus" not in st:
            return types.SimpleNamespace(save=lambda p: spend(0.15))
        from PIL import Image
        im = Image.new("RGB", (1920, 1080), (200, 200, 200))
        if st.get("menu"):
            im.paste((60, 80, 120), (325, 160, 480, 510))
            st["menu"] = "seen"
        return im
    pag.screenshot = screenshot
    url = "http://h/reports/rwservlet?report=GR_2351&P_PI_NO=777"
    gui = types.ModuleType("win32gui")
    gui.IsWindowVisible, gui.GetClassName = lambda h: True, lambda h: "{X}"
    gui.GetWindowText = lambda h: url if st["preview"] and st["t"] >= st["seen_at"] else "Pridesys"
    gui.EnumWindows = lambda f, a: f(1, a)
    gui.PostMessage = lambda *a: st.__setitem__("preview", False)
    con = types.ModuleType("win32con")
    con.WM_CLOSE = con.SW_MINIMIZE = con.SW_RESTORE = 0
    steps = []
    saved = {k: sys.modules.get(k) for k in ("pyautogui", "win32gui", "win32con")}
    keep = (cap.time, cap._find_forms_hwnd, cap._minimize_safari, cap._focus_frame, cap._wait_for_save_dialog,
            cap._read_browser_address_url, httpcapture.fetch_pdf, resolver.cache_get, resolver.learn,
            grid.records_from_cache, cap._screen, cap._save_dialog_hwnd, cap._bring_front, cap._selected_pi,
            cap._attached_files, cap.session_trouble, cap.session_ready, cap._read_box, cap._LAST[0])
    cap._ERRORS.clear()

    def fetch(u, dest, **k):
        spend(3.0)
        shutil.copy(preview_src, dest)
        return {"ok": True}

    def chromium(timeout=8.0):                          # Safari only: the search runs its full time
        spend(max(timeout, 0.3))
        return None
    sys.modules.update(pyautogui=pag, win32gui=gui, win32con=con)
    try:
        cap.time = clock
        cap._find_forms_hwnd = lambda *a: 1
        cap._minimize_safari = lambda: None
        cap._focus_frame = lambda h: (spend(1.0), (320, 60, 1600, 980))[1]
        def dialog_shows(timeout=12.0):
            end = st["t"] + timeout
            while st["t"] < end:
                nap(0.4)
                settle()
                if st["dialog"]:
                    return True
            return False
        cap._wait_for_save_dialog = dialog_shows
        cap._selected_pi = lambda ox, oy: (spend(0.25), settle(), st["selected"])[2]
        cap._read_box = lambda ox, oy, box, psm=7: (spend(0.1), settle(), {
            cap.RECORDS_BOX: st.get("records", "1"), cap.STATUS_BOX: st.get("line", "")}.get(box, ""))[2]
        cap._LAST[0] = st.get("asked_before", "")
        cap._attached_files = lambda ox, oy: (spend(0.25), files)[1]
        cap._read_browser_address_url = chromium
        cap._screen = lambda ox, oy: (spend(0.25), settle(), None if st.get("trouble") else st["screen"])[2]
        cap.session_trouble = cap.session_ready = lambda: (spend(1.0), st.get("trouble", ""))[1]
        cap._save_dialog_hwnd = lambda: 2 if st["dialog"] else None
        cap._bring_front = lambda h: True
        httpcapture.fetch_pdf = fetch
        resolver.cache_get = lambda n: direct[0] if direct else None
        resolver.learn = lambda *a: None
        grid.records_from_cache = lambda: [grid.PIRecord(id="pi1", pi_number=pi, entry_no=direct[1])] if direct else []
        t0 = st["t"]
        pairs = cap.capture_submitted(
            str(save_dir), selected_rows=[0], index_labels=[1], pi_meta=[{"id": "pi1", "pi_number": pi}],
            settings={"erp": {"report_url_template": "http://h/r?P_PI_NO={pi_id}"}}, shots_dir=str(save_dir),
            status_cb=lambda **k: steps.append((k.get("step"), k.get("state"))) if k.get("step")
            else st.setdefault("messages", []).append(k.get("message")))
        return pairs, st["t"] - t0, st["clicks"], steps
    finally:
        (cap.time, cap._find_forms_hwnd, cap._minimize_safari, cap._focus_frame, cap._wait_for_save_dialog,
         cap._read_browser_address_url, httpcapture.fetch_pdf, resolver.cache_get, resolver.learn,
            grid.records_from_cache, cap._screen, cap._save_dialog_hwnd, cap._bring_front, cap._selected_pi,
            cap._attached_files, cap.session_trouble, cap.session_ready, cap._read_box, cap._LAST[0]) = keep
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


if __name__ == "__main__":                              # compare another copy of the code
    import tempfile
    sys.path.insert(0, sys.argv[1])
    R = os.path.join(os.path.dirname(os.path.abspath(__file__)), "real_pairs")
    with tempfile.TemporaryDirectory() as d:
        p, s, c, _ = run(os.path.join(R, "CY261211 (3).pdf"), os.path.join(R, "CY261211 (2).doc"), d)
        print(f"saved {bool(p)}  waiting {s:.1f}s  clicks {c}")
