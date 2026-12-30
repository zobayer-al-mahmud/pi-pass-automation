"""Local web server: report viewer + superadmin panel for the P.I Pass Automation.

    python -m piauto.web            # http://127.0.0.1:8750
    python -m piauto.web --host 0.0.0.0 --port 8750

Everything is gated behind a login (default admin/admin — change it on first use).
The panel runs the bot and edits every config file (checklist, tolerances, supplier
profiles, PI register, runtime settings).
"""
from __future__ import annotations

import argparse
import base64
import functools
import hmac
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urlsplit

from flask import (Flask, g, jsonify, request, session, redirect, url_for,
                   render_template, Response, abort, send_from_directory)
from flask.sessions import SecureCookieSessionInterface

from . import accounts
from . import config_store as cs
from . import link
from . import spaces
from ..erp.fixture_driver import FixtureERPDriver
from ..runner import run_once
from ..runlog import RunLog
from ..report import build_report
from ..match.engine import load_config
from ..livecheck import run_live_check, stats_from_results, list_pairs
from ..winlaunch import run_detached, python_command, kill_matching, release_modifier_keys
from .. import worker as wk
from .. import actions
from .. import execlog
from .. import dashboard
from .. import documents
from .. import desktop
from .. import diagnostics
from .. import filestore
from .. import journal
from .. import station
from .. import sync
from ..home import PROGRAM, remote
from ..erp import grid

app = Flask(__name__, template_folder="templates", static_folder="static")
# Keep config documents in their written order: the panel GETs a config, edits part of it and POSTs
# it back, so alphabetising the keys here would rewrite checklist.yaml in a different order than the
# criteria are verified in (and shuffle the Fields table in the UI).
app.json.sort_keys = False
# On the PC of an Admin (piauto/station.py) nobody signs in: only the central panel is answered, by this secret.
STATION = os.environ.get("PIAUTO_STATION_SECRET") or ""
app.config["SECRET_KEY"] = uuid.uuid4().hex if STATION else accounts.secret_key()
# Browsers send the cookies of one address to every port, so other applications on the same address must
# not use the same name.
app.config.update(SESSION_COOKIE_NAME="piauto_session", SESSION_COOKIE_SAMESITE="Lax",
                  MAX_CONTENT_LENGTH=64 * 1024 * 1024)


class _Sessions(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):           # over HTTPS the cookie is for HTTPS only
        return request.is_secure


app.session_interface = _Sessions()

LOG_DIR = os.path.join(cs.ROOT, "logs")
RUN_LOG = os.path.join(LOG_DIR, "run.jsonl")
REPORT = os.path.join(LOG_DIR, "report.html")
CAP_DIR = os.path.join(LOG_DIR, "erp_capture")
AUTORUN_STATUS = os.path.join(LOG_DIR, "autorun_status.json")


def _read_runlog():
    """Read every JSONL row from the run log (tolerant of bad lines)."""
    import json
    rows = []
    if os.path.exists(RUN_LOG):
        with open(RUN_LOG, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    return rows


# --- every request -------------------------------------------------------------
@app.before_request
def same_site_only():
    """A page of another site may not change anything with the user's cookie. Browsers name the page a
    change comes from in Origin."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    origin = request.headers.get("Origin")
    if (urlsplit(origin).netloc != request.host if origin is not None
            else request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none")):
        return jsonify({"error": "This request came from another site and was refused."}), 403


@app.before_request
def real_run_only():
    """A run is named by its id. Anything else in its place could lead to a file somewhere else."""
    exec_id = (request.view_args or {}).get("exec_id")
    if exec_id is not None:
        try:
            execlog._exec_dir(exec_id)
        except ValueError:
            abort(404)


# Answered by this program itself. Everything else belongs to a workspace: the Super Admin's is on this PC (not on the
# server, see cs.hub), that of an Admin on the Admin's own PC. What is not named here can never show one account the data of another.
CENTRAL = {"static", "healthz", "login", "logout", "new_password", "index", "api_password", "api_accounts", "api_accounts_reset",
           "api_accounts_active", "api_accounts_delete", "api_accounts_ask", "api_accounts_refuse", "api_accounts_pair",
           "api_accounts_unpair", "api_accounts_worker", "api_workspace", "api_diagnostics", "station_pair", "station_next", "station_reply", "station_package",
           "worker_next", "worker_file", "worker_sync", "worker_answer", "worker_move", "worker_program"}
# Asked by the central panel itself of a workspace on the server, never passed on for a user.
INNER = {"ws_begin", "ws_file", "ws_sync", "ws_lost"}


def _here(name) -> bool:
    """This program itself keeps the workspace of this account: the Super Admin's, except on the server (PIAUTO_HUB)."""
    return not cs.hub() and accounts.role(name) == accounts.SUPER


def _workspace() -> str:
    """Whose data the signed-in user is looking at: the own, or as the Super Admin that of a linked account."""
    view = session.get("view")
    if view and accounts.role(session["user"]) == accounts.SUPER and accounts.role(view) == accounts.ADMIN_ROLE:
        return view
    return session["user"]


@app.before_request
def own_workspace():
    if STATION:
        if request.endpoint == "healthz":
            return None
        if not hmac.compare_digest(request.headers.get(station.SECRET_HEADER, "").encode(), STATION.encode()):
            say = "Open the panel at " + os.environ.get("PIAUTO_CENTRAL", "its central address")
            return (jsonify({"error": say}), 403) if request.path.startswith("/api/") else (say, 403, {"Content-Type": "text/plain"})
        if request.endpoint in CENTRAL or (request.endpoint in INNER and not remote()):
            abort(404)
        g.station_user = {"username": request.headers.get(station.USER_HEADER) or "", "active": True}
        session["user"] = g.station_user["username"]
        return None
    if request.endpoint in INNER:
        abort(404)
    if request.endpoint in CENTRAL:
        return None
    account = accounts.signed_in(session.get("user"), session.get("mark"))
    if not account or _must_choose(account):
        return None                              # login_required says so
    target, change = _workspace(), request.method not in ("GET", "HEAD", "OPTIONS")
    page = request.headers.get("X-Workspace")
    if change and page is not None and page != target:
        return jsonify({"error": "This page shows another workspace. Reload the page first."}), 409
    viewing = target != account["username"]
    if viewing and change and not (request.endpoint == "api_jobs_control" and (request.get_json(silent=True) or {}) == {"command": "stop"}):
        return jsonify({"error": f"You are viewing the workspace of {target}. Only {target} can change something there."}), 403
    if _here(target):
        return None                              # on this PC
    if request.endpoint is None:
        abort(404)
    who = account["username"], session.get("mark")
    if spaces.has(target):
        if request.endpoint == "api_pc_check":
            return _look(target)
        return spaces.forward(target, request, user=account["username"], viewing=viewing,
                              still=lambda: bool(accounts.signed_in(*who)) and (not viewing or bool(accounts.role(target))))
    return link.forward(target, request, user=account["username"], viewing=viewing,
                        still=lambda: bool(accounts.signed_in(*who)) and (not viewing or bool(accounts.role(target))))


def _number(name, default) -> int:
    try:
        return int(request.args.get(name, default))
    except ValueError:
        abort(400)


def _signed(what, name) -> None:
    """A sign-in on record. A name that is no account is not written down: people type their password there by mistake."""
    known = next((a["username"] for a in accounts.overview() if a["username"].casefold() == str(name or "").strip().casefold()), "")
    level, say = {"in": ("INFO", "Signed in"), "out": ("INFO", "Signed out"), "failed": ("WARNING", "Sign-in failed: wrong username or password, or a disabled account"),
                  "blocked": ("ERROR", "Too many wrong passwords from this address: sign-in is stopped for 5 minutes")}[what]
    journal.write("authentication", level, say, user=known or "(unknown name)", result=what, address=request.remote_addr,
                  browser=str(request.user_agent)[:200])


# What a user changed, in words. Reading is not written down. Runs, retries and ERP actions have records of their own as well.
DONE = {"api_jobs": "Started a run", "api_pi_retry": "Retried the check of a PI", "api_jobs_control": "Pause, resume or stop", "api_jobs_cancel": "Took a waiting run out of the queue",
        "api_pis_import": "Imported a PI list", "api_pis_fetch": "Fetched the PI list", "api_actions_switch": "Switched automatic Pass / Send Back",
        "api_actions_confirm": "Confirmed ERP actions", "api_actions_retry": "Retried an ERP action", "api_actions_lift": "Lifted a Manual Review",
        "api_checklist": "Changed the checklist", "api_suppliers": "Changed the supplier profiles", "api_settings": "Changed the settings",
        "api_password": "Changed the own password", "api_accounts": "Created an account", "api_accounts_reset": "Reset a password",
        "api_accounts_active": "Enabled or disabled an account", "api_accounts_delete": "Deleted an account", "api_accounts_ask": "Asked for an account",
        "api_accounts_refuse": "Refused a request", "api_accounts_pair": "Made a code for a PC", "api_accounts_unpair": "Disconnected a PC",
        "api_accounts_worker": "Made a code for the automation PC", "api_pc_check": "Looked at the automation PC", "api_workspace": "Opened a workspace"}
KNOWN = {"api_password", "api_actions_switch", "api_actions_confirm", "api_actions_retry", "api_actions_lift"}
_TOLD = ("command", "enabled", "exec_id", "index", "job_id", "username", "active", "login_mode")


@app.after_request
def activity(r):
    """Who changed what, and whether it was accepted. Written once, by the program the user is signed in to."""
    if STATION or request.method in ("GET", "HEAD", "OPTIONS") or request.endpoint not in DONE or not session.get("user"):
        return r
    if r.status_code < 400 and (request.endpoint in KNOWN or request.endpoint.startswith("api_accounts")):
        return r                                 # accounts.jsonl and actions.jsonl have it already
    body = request.get_json(silent=True) if request.is_json else None
    body = body if isinstance(body, dict) else {}
    told = {k: body[k] for k in _TOLD if isinstance(body.get(k), (str, int, bool))}
    for k in ("selected_pis", "items"):
        if isinstance(body.get(k), list):
            told[k] = len(body[k])
    why = ""
    if r.status_code >= 400 and r.is_json and not r.is_streamed:
        why = str((r.get_json(silent=True) or {}).get("error") or "")
    journal.write("activity", "WARNING" if r.status_code >= 400 else "INFO", DONE[request.endpoint] + (f": refused. {why}" if r.status_code >= 400 else ""),
                  user=session["user"], account=_workspace() if session.get("mark") is not None else session["user"], result="refused" if r.status_code >= 400 else "done",
                  status=r.status_code, detail=told)
    return r


@app.errorhandler(Exception)
def unexpected(e):
    """An error nobody was prepared for: in full in the log, with a reference for the user."""
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    ref = journal.exception(e, f"The panel could not answer {request.method} {request.path}", user=session.get("user"), endpoint=request.endpoint)
    say = f"Something went wrong in the program. Reference: {ref}. Try once more; if it comes back, give this reference to the Super Admin."
    return (jsonify({"error": say, "ref": ref}), 500) if request.path.startswith(("/api/", "/worker/", "/ws/", "/station/")) else (say, 500, {"Content-Type": "text/plain"})


@app.after_request
def safe_headers(r):
    r.headers.setdefault("X-Content-Type-Options", "nosniff")
    r.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    r.headers.setdefault("Referrer-Policy", "same-origin")
    return r


def not_in_production(fn):
    """Demo data and simulated runs."""
    @functools.wraps(fn)
    def wrap(*a, **k):
        if cs.production():
            return jsonify({"error": "Not available in production."}), 404
        return fn(*a, **k)
    return wrap


@app.route("/healthz")
def healthz():
    """For piauto.service, which keeps the panel running. Says nothing about the data."""
    return jsonify({"app": "piauto", "ok": True})


NOT_LIVE = "The live ERP is not selected in Settings. Nothing was started."


# --- auth --------------------------------------------------------------------
def login_required(fn):
    """Only for an open session of an active account. Somebody whose password was set by another admin
    can do nothing but choose a new one first."""
    @functools.wraps(fn)
    def wrap(*a, **k):
        api = request.path.startswith("/api/")
        account = g.get("station_user") or accounts.signed_in(session.get("user"), session.get("mark"))
        if not account:
            if api:
                return jsonify({"error": "auth required"}), 401
            return redirect(url_for("login", next=request.path))
        if _must_choose(account) and request.endpoint not in ("new_password", "api_password"):
            if api:
                return jsonify({"error": "Choose a new password first."}), 403
            return redirect(url_for("new_password"))
        return fn(*a, **k)
    return wrap


def _must_choose(account) -> bool:
    """A password set by another admin, and in production also the one that came with the program."""
    return bool(account.get("temporary") or (cs.production() and account.get("must_change")))


_failed: dict = {}                               # address -> times of wrong passwords
FAILS, FAIL_SECONDS = 10, 300


def _too_many(address) -> bool:
    old = time.time() - FAIL_SECONDS
    for a in [a for a, times in list(_failed.items()) if times[-1] < old]:
        _failed.pop(a, None)
    return sum(t > old for t in _failed.get(address, ())) >= FAILS


def _next_page() -> str:
    """Where to go after signing in: a page of this panel, never another site."""
    nxt = request.args.get("next") or ""
    ok = nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt and nxt.isprintable()
    return nxt if ok else url_for("index")


@app.route("/login", methods=["GET", "POST"])
def login():
    first = accounts.default_password_in_use() and not cs.production()
    if request.method == "POST":
        data = request.form or request.get_json()
        if not hasattr(data, "get"):
            abort(400)
        if _too_many(request.remote_addr):
            _signed("blocked", data.get("username"))
            say = "Too many wrong passwords. Wait 5 minutes and try again."
            return (jsonify({"error": say}) if request.is_json else render_template("login.html", error=say, first=first)), 429
        account = accounts.sign_in(data.get("username"), data.get("password"))
        _signed("in" if account else "failed", data.get("username"))
        if account:
            session["user"], session["mark"] = account["username"], account["session"]
            session.permanent = True
            _failed.pop(request.remote_addr, None)
            nxt = _next_page()
            if request.is_json:
                return jsonify({"ok": True, "next": nxt, "must_change": bool(account.get("must_change"))})
            return redirect(nxt)
        _failed.setdefault(request.remote_addr, []).append(time.time())
        if request.is_json:
            return jsonify({"error": "invalid credentials"}), 401
        return render_template("login.html", error="Invalid credentials", first=first), 401
    return render_template("login.html", error=None, first=first)


@app.route("/password")
@login_required
def new_password():
    """Where somebody lands who signs in with a password that another admin has set."""
    account = accounts.signed_in(session["user"], session.get("mark")) or {}
    return render_template("login.html", change=session["user"], least=accounts.MIN_PASSWORD,
                           by_admin=account.get("temporary"))


@app.route("/logout")
def logout():
    if session.get("user"):
        _signed("out", session["user"])
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    user, target = session["user"], _workspace()
    boss = accounts.role(user) == accounts.SUPER
    if not _here(target) and not spaces.has(target) and not link.online(target):
        return render_template("station.html", user=user, target=target, viewing=target != user, minutes=accounts.PAIR_MINUTES,
                               pc=_linked_pc(target), package=os.path.exists(PACKAGE))
    return render_template("index.html", user=user, production=cs.production(), boss=boss, workspace=target,
                           viewing=target != user, outdated=not _here(target) and not spaces.has(target) and _outdated(target),
                           shared=spaces.has(target))


# --- helpers -----------------------------------------------------------------
def _serialize_result(r):
    mr = r.get("match")
    out = {"pi_number": r["pi_number"], "pi_type": r.get("pi_type"),
           "result": r["result"], "remark": r.get("remark", ""), "error": r.get("error", "")}
    if mr is not None:
        out["fields"] = [
            {"key": f.field_key, "label": f.label, "erp": _s(f.erp_value),
             "att": _s(f.att_value), "matched": f.matched, "checked": f.checked}
            for f in mr.field_results]
    return out


def _s(v):
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        return ", ".join(map(str, v)) if v else ""
    return v


# --- run ---------------------------------------------------------------------
@app.route("/api/run", methods=["POST"])
@login_required
@not_in_production
def api_run():
    body = request.json or {}
    settings = cs.get_settings()
    run_cfg = settings.get("run", {})
    dry = body.get("dry_run", run_cfg.get("dry_run", True))
    submitted_by = body.get("submitted_by", run_cfg.get("submitted_by", ""))
    driver_kind = run_cfg.get("erp_driver", "fixture")

    if driver_kind != "fixture":
        return jsonify({"error": f"ERP driver '{driver_kind}' is not available from the panel. "
                                 "Use PI Register & Live to process PIs in the live ERP."}), 400

    os.makedirs(LOG_DIR, exist_ok=True)
    driver = FixtureERPDriver(cs.abspath(run_cfg.get("fixtures_dir", "data/fixtures")))
    log = RunLog(RUN_LOG)
    results = run_once(driver, submitted_by=submitted_by, runlog=log,
                       cfg=load_config(), dry_run=dry)
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write(build_report(results))
    return jsonify({"summary": log.summary(), "dry_run": dry,
                    "actions": driver.actions,
                    "results": [_serialize_result(r) for r in results]})


@app.route("/api/check", methods=["POST"])
@login_required
def api_check():
    """Manual start of the live PI check — cross-check every captured ERP/attachment pair
    (logs/erp_capture/piN_erp.pdf + piN_att.pdf) with the real engine. Read-only on the ERP."""
    os.makedirs(LOG_DIR, exist_ok=True)
    pairs = list_pairs(CAP_DIR)
    if not pairs:
        return jsonify({"error": "No captured PI pairs found in logs/erp_capture/ "
                                 "(expected piN_erp.pdf + piN_att.pdf). Capture PIs first."}), 400
    results = run_live_check(CAP_DIR, REPORT, RUN_LOG, cfg=load_config())
    return jsonify({"stats": stats_from_results(results),
                    "results": [_serialize_result(r) for r in results]})


@app.route("/api/stats")
@login_required
def api_stats():
    """Live stats from the most recent check (persisted in the run log)."""
    rows = _read_runlog()
    total = len(rows)
    npass = sum(1 for r in rows if r.get("result") == "PASS")
    nsend = sum(1 for r in rows if r.get("result") == "SEND_BACK")
    nreview = sum(1 for r in rows if r.get("result") == "REVIEW")
    nerr = sum(1 for r in rows if r.get("result") == "ERROR")
    total_value = round(sum((r.get("total_amount") or 0) for r in rows), 2)
    by_type: dict = {}
    for r in rows:
        t = r.get("pi_type", "?")
        d = by_type.setdefault(t, {"total": 0, "pass": 0})
        d["total"] += 1
        if r.get("result") == "PASS":
            d["pass"] += 1
    return jsonify({"total": total, "pass": npass, "send_back": nsend, "review": nreview, "error": nerr,
                    "pass_rate": round(100 * npass / total, 1) if total else 0.0,
                    "total_value": total_value, "by_type": by_type,
                    "last_run": rows[-1].get("ts") if rows else None,
                    "captured_pairs": len(list_pairs(CAP_DIR))})


@app.route("/api/dashboard")
@login_required
def api_dashboard():
    """Overview figures, recomputed from the stored validation runs on every request."""
    return jsonify(dashboard.build(grid.read_cached(), erp=actions.erp_states(actions.history(wk.active_job_ids()))))


@app.route("/api/executions/<exec_id>/pi/<int:index>/report")
@login_required
def api_pi_report(exec_id, index):
    """One PI's own verification report. The file is looked up in the run's record, never taken
    from the address, so the URL cannot reach any other file."""
    if exec_id != os.path.basename(exec_id):
        abort(404)
    try:
        row = execlog.read_meta(exec_id)["pis"][index]
        n = request.args.get("attempt")              # an earlier attempt kept in the PI's history
        rel = (row["history"][int(n)] if n is not None else row)["report"]
        with open(os.path.join(execlog.EXEC_ROOT, exec_id, "reports", os.path.basename(rel)),
                  encoding="utf-8") as f:
            return Response(f.read(), mimetype="text/html")
    except (OSError, ValueError, KeyError, IndexError):
        return Response("<p style='font-family:sans-serif;padding:20px'>No report was saved for "
                        "this PI.</p>", mimetype="text/html"), 404


def _scan_folder(exec_id, index):
    if exec_id != os.path.basename(exec_id):
        abort(404)
    try:
        p = execlog.read_meta(exec_id)["pis"][index]
    except (OSError, ValueError, KeyError, IndexError):
        abort(404)
    if request.args.get("attempt") is not None:
        try:
            p = p["history"][_number("attempt", 0)]
        except (KeyError, IndexError, ValueError):
            abort(404)
    folder = os.path.join(execlog.EXEC_ROOT, exec_id, *str(p.get("scan_dir") or "?").split("/"))
    if not p.get("scan_dir") or not os.path.isdir(folder):
        abort(404)
    return folder


def _evidence_folder(exec_id, index):
    if exec_id != os.path.basename(exec_id):
        abort(404)
    try:
        p = execlog.read_meta(exec_id)["pis"][index]
        if request.args.get("attempt") is not None:
            p = p["history"][_number("attempt", 0)]
    except (OSError, ValueError, KeyError, IndexError):
        abort(404)
    folder = os.path.join(execlog.EXEC_ROOT, exec_id, *str(p.get("evidence_dir") or "?").split("/"))
    if not p.get("evidence_dir") or not os.path.isdir(folder):
        abort(404)
    return folder


@app.route("/api/executions/<exec_id>/pi/<int:index>/evidence")
@login_required
def api_pi_evidence(exec_id, index):
    """Where every value that differs or is not certain stands in the two documents."""
    from ..report import evidence_page
    with open(os.path.join(_evidence_folder(exec_id, index), "evidence.json"), encoding="utf-8") as f:
        rec = json.load(f)
    q = f"?attempt={_number("attempt", 0)}" if request.args.get("attempt") is not None else ""
    return Response(evidence_page(rec, lambda name: f"evidence/{name}{q}"), mimetype="text/html")


@app.route("/api/executions/<exec_id>/pi/<int:index>/evidence/<name>")
@login_required
def api_pi_evidence_file(exec_id, index, name):
    folder = _evidence_folder(exec_id, index)
    if name not in os.listdir(folder):
        abort(404)
    r = send_from_directory(folder, name, as_attachment=not name.lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".txt", ".json")))
    r.headers["X-Content-Type-Options"] = "nosniff"
    return r


@app.route("/api/executions/<exec_id>/pi/<int:index>/scan")
@login_required
def api_pi_scan(exec_id, index):
    """How a scanned attachment was read: every check with its readings, next to the original."""
    from ..report import scan_page
    with open(os.path.join(_scan_folder(exec_id, index), "ocr.json"), encoding="utf-8") as f:
        rec = json.load(f)
    q = f"?attempt={_number("attempt", 0)}" if request.args.get("attempt") is not None else ""
    return Response(scan_page(rec, lambda name: f"scan/{name}{q}"), mimetype="text/html")


@app.route("/api/executions/<exec_id>/pi/<int:index>/scan/<name>")
@login_required
def api_pi_scan_file(exec_id, index, name):
    folder = _scan_folder(exec_id, index)
    if name not in os.listdir(folder):
        abort(404)
    # shown in the browser only when it is a kind that cannot run anything; everything else is saved
    shown = name.lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".txt", ".json"))
    r = send_from_directory(folder, name, as_attachment=not shown)
    r.headers["X-Content-Type-Options"] = "nosniff"
    return r


@app.route("/api/documents")
@login_required
def api_documents():
    """Every stored Preview and attachment of a PI, newest first: ?pi_number="""
    return jsonify({"documents": [{**d, "address": f"/api/executions/{d['exec_id']}/pi/{d['pi_index']}/document/{d['side']}"
                                                   f"?attempt={d['attempt']}"}
                                  for d in filestore.find(request.args.get("pi_number") or "")]})


@app.route("/api/executions/<exec_id>/pi/<int:index>/document/<side>")
@login_required
def api_pi_document(exec_id, index, side):
    """A stored document, exactly as it was downloaded. Kinds that could run something are saved, never shown."""
    from io import BytesIO
    from flask import send_file
    got = filestore.read(exec_id, index, side, _number("attempt", 0) or None)
    if got is None:
        return Response("<p style='font-family:sans-serif;padding:20px'>This document was not stored.</p>",
                        mimetype="text/html"), 404
    name, content = got
    shown = name.lower().endswith((".pdf", ".png", ".jpg", ".jpeg", ".txt"))
    return send_file(BytesIO(content), download_name=name, as_attachment=not shown)


@app.route("/api/erp/ready")
@login_required
def api_erp_ready():
    """Report whether the ERP auto-start is ready (credentials stored, URL/user configured)."""
    from ..erp.credentials import has_credential
    s = cs.get_settings()
    erp = s.get("erp", {}) or {}
    users = erp.get("users", []) or []
    return jsonify({
        "user": (users[0] if users else "") or "",
        "cred_configured": has_credential(1, s),
        "url": erp.get("url") or "http://ERP-HOST:8888/forms/frmservlet?config=ananta",
        "autostart_available": os.path.exists(os.path.join(cs.ROOT, "erp_autostart.py")),
    })


@app.route("/api/erp/start", methods=["POST"])
@login_required
def api_erp_start():
    """Trigger the ERP auto-start: open Safari and (unless open_only) auto-log-in from the vault.

    The login runs in a detached process on this (interactive, unlocked) desktop. The password is
    read from Windows Credential Manager by the driver — never handled here.
    """
    if remote():
        return jsonify({"error": ON_THE_WORKER}), 409
    body = request.json or {}
    open_only = bool(body.get("open_only", False))
    script = os.path.join(cs.ROOT, "erp_autostart.py")
    if not os.path.exists(script):
        return jsonify({"error": "erp_autostart.py not found"}), 500
    # Launch in the interactive user session (outside this panel's sandbox Job object), so Safari's
    # Java plug-in can start — a direct child of a sandboxed panel shows "Missing Plug-in".
    flags = ["--open-only"] if open_only else []
    ok, msg = run_detached(python_command("erp_autostart.py", *flags), taskname="PiAutoErpStart")
    if not ok:
        try:  # fallback: direct spawn (fine when the panel itself runs in a normal session)
            subprocess.Popen([sys.executable, script] + flags, cwd=cs.ROOT,
                             creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            msg = "launched (direct)"
        except Exception as e:
            return jsonify({"error": f"{msg}; fallback failed: {type(e).__name__}: {e}"}), 500
    return jsonify({"started": True, "open_only": open_only, "detail": msg,
                    "mode": "Open Safari only" if open_only else "Open Safari + auto-login"})


@app.route("/api/erp/autorun", methods=["POST"])
@login_required
def api_erp_autorun():
    """Trigger the full one-click pipeline (open Safari -> login -> capture -> cross-check).

    Spawns autorun.py detached on this interactive desktop; progress streams to
    logs/autorun_status.json, which the UI polls via /api/erp/autorun_status. Accepts
    {simulate, skip_login, open_only, max_pis}. The password is never handled here — the
    desktop driver reads it from Windows Credential Manager inside the detached process.
    """
    if remote():
        return jsonify({"error": ON_THE_WORKER}), 409
    body = request.json or {}
    script = os.path.join(cs.ROOT, "autorun.py")
    if not os.path.exists(script):
        return jsonify({"error": "autorun.py not found"}), 500
    flags = []
    if body.get("simulate") and cs.production():
        return jsonify({"error": "Not available in production."}), 404
    if body.get("simulate"):
        flags.append("--simulate")
    if body.get("skip_login"):
        flags.append("--skip-login")
    if body.get("open_only"):
        flags.append("--open-only")
    try:
        flags += ["--max-pis", str(int(body.get("max_pis", 10)))]
    except (TypeError, ValueError):
        pass
    # A live run drives Safari + the Java applet, so it must run in the interactive user session,
    # outside this panel's sandbox Job object. Simulate needs no browser, so a direct spawn is fine.
    if body.get("simulate"):
        ok, msg = False, "simulate: direct"
    else:
        ok, msg = run_detached(python_command("autorun.py", *flags), taskname="PiAutoAutorun")
    if not ok:
        try:
            subprocess.Popen([sys.executable, script] + flags, cwd=cs.ROOT,
                             creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            msg = (msg + "; " if msg else "") + "launched (direct)"
        except Exception as e:
            return jsonify({"error": f"{type(e).__name__}: {e}"}), 500
    return jsonify({"started": True, "detail": msg, "simulate": bool(body.get("simulate")),
                    "skip_login": bool(body.get("skip_login"))})


@app.route("/api/erp/autorun_stop", methods=["POST"])
@login_required
def api_erp_autorun_stop():
    """Stop a running chain: end the scheduled task, kill the autorun process, mark status stopped."""
    from ..winlaunch import stop_autorun
    killed = stop_autorun()
    try:
        import json
        import time as _t
        if os.path.exists(AUTORUN_STATUS):
            with open(AUTORUN_STATUS, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("state") == "running":
                d["state"] = "error"
                d["message"] = "Stopped by user"
                d["finished"] = _t.strftime("%Y-%m-%d %H:%M:%S")
                for s in d.get("stages", []):
                    if s.get("state") == "running":
                        s["state"] = "error"
                        s["message"] = "stopped"
                with open(AUTORUN_STATUS, "w", encoding="utf-8") as f:
                    json.dump(d, f, indent=2)
    except Exception:
        pass
    return jsonify({"stopped": True, "killed": killed})


@app.route("/api/erp/autorun_status")
@login_required
def api_erp_autorun_status():
    """Return the live autorun progress (logs/autorun_status.json), or a resting state."""
    import json
    if not os.path.exists(AUTORUN_STATUS):
        return jsonify({"state": "idle", "stages": [], "message": "No run yet."})
    try:
        with open(AUTORUN_STATUS, "r", encoding="utf-8") as f:
            return jsonify(json.load(f))
    except Exception as e:
        return jsonify({"state": "idle", "stages": [],
                        "message": f"status unreadable: {type(e).__name__}"})


# =====================================================================================
# Bulk selection / live dashboard / live logs  (thin client to the worker)
# =====================================================================================
ON_THE_WORKER = "The ERP is opened and signed in to on the automation PC itself."


def _there() -> dict:
    """On the server: what the central panel knows about the worker right now, sent along with every request."""
    try:
        return json.loads(base64.b64decode(request.headers.get(spaces.INFO_HEADER) or "e30="))
    except ValueError:
        return {}


NOBODY = ("The automation PC is offline. A Pass or Send Back is not kept for later, so that nothing is done in the ERP unnoticed. "
          "Nothing was done; confirm it again when the PC is back.")


def _worker_alive() -> bool:
    return wk.worker_status().get("state") in ("idle", "busy")


def _launch_worker():
    wk.start()


def _refresh_worker() -> bool:
    """Before a job is queued: end a worker that was started before the program was last changed, so
    the job runs on the current version. Only an idle one with nothing waiting, never a run."""
    if remote():                                      # the worker is another PC and sees to itself
        return True
    st = wk.worker_status()
    if (st.get("state") != "idle" or st.get("pid") == os.getpid() or st.get("code") == wk.code_stamp()
            or wk.read_running() or wk.list_queue()):
        return False
    try:
        os.kill(st["pid"], signal.SIGTERM)
    except OSError:                              # started with more rights than this panel: it is asked to end
        return not wk.end_waiting(8)
    for _ in range(50):
        if wk.worker_status()["state"] == "stopped":
            break
        time.sleep(0.02)
    return True


def _kick_worker(simulate: bool, settings: dict) -> str:
    """Make sure *something* drains the queue. A live run must execute OUTSIDE this panel's sandbox
    (so the Java ERP can be driven), so route it through a detached process; a fixture/simulate run
    has no browser and runs fine in a background thread here."""
    if remote():
        w = _there()
        return w.get("blocked") or ("waiting for the run before it" if w.get("busy") else f"sent to {w.get('pc')}")
    if _worker_alive():
        return "worker daemon running"
    driver = (settings.get("run", {}) or {}).get("erp_driver", "fixture")
    if simulate or driver != "desktop":
        threading.Thread(target=wk.process_one, kwargs={"settings": settings},
                         daemon=True).start()
        return "processing in background"
    # Launch a persistent daemon (not --once): it drains the WHOLE queue one job at a time and stays
    # alive idle for later clicks. Prefer a DIRECT detached child — it runs in THIS panel's session,
    # so when the panel itself runs in a normal interactive session the worker can reach the ERP
    # desktop (Task Scheduler launches reported success but produced no desktop-capable worker). Task
    # Scheduler is the fallback (for a sandboxed panel); an in-process thread is the last resort.
    try:
        _launch_worker()
        return "launched worker (direct)"
    except Exception as e:  # noqa: BLE001
        direct_err = f"{type(e).__name__}: {e}"
    ok, msg = run_detached(f'"{sys.executable}" -m piauto.worker', taskname="PiAutoWorker",
                           cleanup=True)
    if ok:
        return f"launched detached worker (direct failed: {direct_err})"
    threading.Thread(target=wk.process_one, kwargs={"settings": settings}, daemon=True).start()
    return "direct+detached launch failed; processing in background"


@app.route("/api/pis/fetch", methods=["POST"])
@login_required
def api_pis_fetch():
    """Re-pull the submitted-PI list FRESH from the ERP register (spec feature 1; user: always
    update on login + Submitted-By filter). No PDFs are opened/downloaded to build this list.
    On the live host the strategy is 'auto' (Java Access Bridge, OCR fallback); without a live ERP
    it uses the fixture list so the panel is usable here."""
    body = request.json or {}
    s = cs.get_settings()
    erp = s.get("erp", {}) or {}
    driver = (s.get("run", {}) or {}).get("erp_driver", "fixture")
    # Prefer an explicit request strategy, then the configured erp.grid_strategy (e.g. "export" =
    # the native Excel export, the user's chosen live path), else a driver-based default.
    default_strategy = erp.get("grid_strategy") or ("auto" if driver == "desktop" else "fixture")
    strategy = body.get("strategy") or default_strategy
    submitted_by = body.get("submitted_by", (s.get("run", {}) or {}).get("submitted_by", ""))
    if cs.production() and strategy in ("fixture", "captured"):
        return jsonify({"error": NOT_LIVE}), 409
    try:
        records = grid.list_submitted_pis(settings=s, strategy=strategy)
    except Exception as e:
        return jsonify({"error": f"Could not read the PI Register ({type(e).__name__}: {e}). "
                        "On the ERP host, open the register + apply the Submitted-By filter, then "
                        "calibrate grid extraction (python -m piauto.erp.grid --probe)."}), 400
    return jsonify({"records": _with_erp_state(records), "count": len(records),
                    "strategy": strategy, "submitted_by": submitted_by})


def _with_erp_state(records) -> list:
    """The rows of the PI Register list with what is known of each PI in the ERP. A PI that was passed stays
    PASSED, however often the list is fetched or imported again."""
    states = actions.erp_states(actions.history(wk.active_job_ids()))
    rows = [r if isinstance(r, dict) else r.to_dict() for r in records]
    return [{**r, "erp": states.get(actions.norm(r.get("pi_number")))} for r in rows]


@app.route("/api/pis/import", methods=["POST"])
@login_required
def api_pis_import():
    """Spec feature 1: import an Excel register export the user uploads, validate it, and show its
    PIs in the selection table. Reuses the native-export parser (grid.records_from_export_file), so
    the file must be a PI Register 'Excel >>' export (.xlsx) with the PI_ID header + ENTRY_NO column.
    The parsed list becomes the current snapshot (logs/pi_list.json) that 'Process selected' then
    runs over HTTP (keyed on ENTRY_NO). No ERP is touched and no PDFs are opened here."""
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "No file uploaded."}), 400
    if not f.filename.lower().endswith((".xlsx", ".xlsm")):
        return jsonify({"error": "Please upload an .xlsx file exported from the PI Register."}), 400
    dest = os.path.join(CAP_DIR, "pi_register_upload.xlsx")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    try:
        f.save(dest)
        records = grid.records_from_export_file(dest)
    except Exception as e:  # noqa: BLE001 - surface any parse/save failure to the panel
        return jsonify({"error": f"Could not read the Excel ({type(e).__name__}: {e}). It must be a "
                        "PI Register export with a PI_ID header row."}), 400
    if not records:
        return jsonify({"error": "No PI rows found in the Excel (no PI_ID values)."}), 400
    grid.write_cache(records)
    return jsonify({"records": _with_erp_state(records), "count": len(records),
                    "source": "excel-import", "filename": f.filename})


@app.route("/api/pis/list")
@login_required
def api_pis_list():
    """The last fetched snapshot (display only; a fresh fetch always re-pulls and overwrites it)."""
    return jsonify({"records": _with_erp_state(grid.read_cached())})


@app.route("/api/jobs", methods=["GET", "POST"])
@login_required
def api_jobs():
    if request.method == "POST":
        body = request.json or {}
        wk.clear_interrupted()
        selected = body.get("selected_pis", "all")
        if isinstance(selected, list) and not selected:
            return jsonify({"error": "No PIs selected."}), 400
        numbers, done = _meant(selected, body.get("pi_numbers")), actions.passed()
        finished = {i: done[actions.norm(n)] for i, n in numbers.items() if actions.norm(n) in done}
        if finished and (len(finished) == len(numbers) if selected == "all" else set(finished) >= set(selected)):
            return jsonify({"error": _all_passed(finished.values())}), 409
        numbers = {i: n for i, n in numbers.items() if i not in finished}
        if isinstance(selected, list):
            selected = [i for i in selected if i not in finished]
        busy = wk.active_ids()
        skipped = 0
        if isinstance(selected, list):
            keep = [i for i in dict.fromkeys(selected) if i not in busy and "*" not in busy]
            skipped = len(selected) - len(keep)
            selected = keep
        if not selected or (selected == "all" and busy):
            return jsonify({"error": "These PIs are already queued or being processed."}), 409
        _refresh_worker()
        s = cs.get_settings()
        erp = s.get("erp", {}) or {}
        driver = (s.get("run", {}) or {}).get("erp_driver", "fixture")
        # Run live (not simulate) when the background HTTP path is armed (background + a captured
        # report URL template) or the desktop driver is selected; otherwise simulate over the
        # already-captured pairs. So until the Reports URL is captured live, jobs stay safe/simulated.
        live = bool(erp.get("background") and erp.get("report_url_template")) or driver == "desktop"
        simulate = bool(body.get("simulate", not live))
        if simulate and cs.production():
            return jsonify({"error": NOT_LIVE}), 409
        # Login mode (both feed the SAME engine): "manual" (default) => the user has already signed
        # in and opened the register, so skip auto-login and start from that ready state; "auto"
        # => the desktop driver logs in itself. Honored only on a live desktop run.
        login_mode = (body.get("login_mode") or "manual").lower()
        skip_login = bool(body.get("skip_login")) or login_mode == "manual"
        job = wk.enqueue_job("manual", submitted_by=body.get("submitted_by", ""),
                             selected_pis=selected, selected_rows=body.get("selected_rows"), simulate=simulate,
                             skip_login=skip_login, by=session.get("user") or "",
                             pi_numbers=numbers,
                             title=body.get("title", "Manual run (%s login)" % login_mode))
        detail = _kick_worker(simulate, s)
        if skipped:
            detail += f"; {skipped} already queued and not added again"
        if finished:
            detail += f"; {len(finished)} already passed in the ERP and left out"
        return jsonify({"job": job, "detail": detail, "already_passed": sorted(e.get("pi_number") or "" for e in finished.values())})
    return jsonify({"queue": wk.list_queue(), "running": wk.read_running(),
                    "done": wk.list_done(20)})


def _all_passed(entries) -> str:
    """The answer when nothing is left to check, because every PI was passed in the ERP before."""
    entries = list(entries)
    if len(entries) == 1:
        return f"{entries[0].get('pi_number')}: {actions.already(entries[0])}. It is not checked again."
    return f"All {len(entries)} PIs were already passed in the ERP. They are not checked again."


def _meant(selected, shown) -> dict:
    """{id: PI number} of the selected rows, as the page showed them or else as the list is now."""
    now = {r.get("id"): r.get("pi_number") for r in grid.read_cached()}
    if selected == "all":
        return {i: n for i, n in now.items() if i and n}
    shown = shown if isinstance(shown, dict) else {}
    both = {i: shown.get(i) if isinstance(shown.get(i), str) else now.get(i) for i in selected}
    return {i: n for i, n in both.items() if n}


_RETRY_LOCK = threading.Lock()


@app.route("/api/pis/retry", methods=["POST"])
@login_required
def api_pi_retry():
    """Check failed PIs again: one ({"exec_id", "index"}) or several ({"items": [...]}), one after
    the other. Read-only on the ERP, like every other check."""
    body = request.json or {}
    wk.clear_interrupted()
    _refresh_worker()
    if "items" not in body:
        job, error, code = _queue_retry(body.get("exec_id"), body.get("index"))
        if error:
            return jsonify({"error": error}), code
        return jsonify({"job": job, "detail": _kick_worker(job["simulate"], cs.get_settings())})
    items = body["items"]
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        return jsonify({"error": "No PIs selected."}), 400
    queued, skipped, batch = [], [], uuid.uuid4().hex[:8]
    for it in items:
        job, error, _ = _queue_retry(it.get("exec_id"), it.get("index"), batch)
        if error:
            skipped.append(error)
        else:
            queued.append(job)
    if not queued:
        return jsonify({"error": skipped[0]}), 409
    return jsonify({"jobs": queued, "skipped": skipped,
                    "detail": _kick_worker(queued[0]["simulate"], cs.get_settings())})


def _queue_retry(exec_id, index, batch=None):
    """(job, None, 200), or (None, why not, http status)."""
    exec_id = str(exec_id or "")
    try:
        index = int(index)
        if exec_id != os.path.basename(exec_id) or index < 0:
            raise ValueError
        meta = execlog.read_meta(exec_id)
        row = meta["pis"][index]
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return None, "This PI was not found in the run.", 404
    pi = row.get("pi_number") or ""
    done = actions.passed().get(actions.norm(pi))
    if done:
        return None, _all_passed([done]), 409
    if not execlog.retryable(row) and not wk.retry_pending(pi):
        return None, f"{pi} has no failed check to retry.", 409
    s = cs.get_settings()
    simulate = bool(meta.get("simulate")) or (s.get("run", {}) or {}).get("erp_driver") != "desktop"
    if simulate and cs.production():
        return None, NOT_LIVE, 409
    with _RETRY_LOCK:                                # two clicks at once must queue one retry
        if wk.retry_pending(pi):
            return None, f"{pi} is already being checked.", 409
        job = wk.enqueue_job("manual", selected_pis=[row.get("id") or pi], simulate=simulate,
                             skip_login=True, title=f"Retry {pi}", batch=batch, by=session.get("user") or "",
                             retry_of={"exec_id": exec_id, "index": index, "pi_number": pi})
    return job, None, 200


@app.route("/api/jobs/control", methods=["POST"])
@login_required
def api_jobs_control():
    """Pause / resume / stop the current job, or rerun a prior execution's selection."""
    body = request.json or {}
    cmd = body.get("command")
    if cmd == "rerun":
        src = body.get("exec_id")
        try:
            meta = execlog.read_meta(src)
        except Exception:
            return jsonify({"error": "execution not found"}), 404
        wk.clear_interrupted()
        # the PIs of that run, by number: the list may have changed since
        numbers = {p["id"]: p["pi_number"] for p in meta.get("pis", []) if p.get("id") and p.get("pi_number")}
        done = actions.passed()
        finished = {i: done[actions.norm(n)] for i, n in numbers.items() if actions.norm(n) in done}
        if finished and len(finished) == len(numbers):
            return jsonify({"error": _all_passed(finished.values())}), 409
        numbers = {i: n for i, n in numbers.items() if i not in finished}
        sel = list(numbers) or meta.get("selected") or "all"
        busy = wk.active_ids()
        if "*" in busy or (sel == "all" and busy) or (sel != "all" and busy & set(sel)):
            return jsonify({"error": "These PIs are already queued or being processed."}), 409
        s = cs.get_settings()
        simulate = (s.get("run", {}) or {}).get("erp_driver") != "desktop"
        if simulate and cs.production():
            return jsonify({"error": NOT_LIVE}), 409
        job = wk.enqueue_job("manual", submitted_by=meta.get("submitted_by", ""),
                             selected_pis=sel or "all", simulate=simulate, source_exec=src, by=session.get("user") or "",
                             pi_numbers=numbers,
                             title=f"Rerun of {src}")
        detail = _kick_worker(simulate, s)
        if finished:
            detail += f"; {len(finished)} already passed in the ERP and left out"
        return jsonify({"job": job, "detail": detail, "already_passed": sorted(e.get("pi_number") or "" for e in finished.values())})
    if cmd not in ("pause", "resume", "stop"):
        return jsonify({"error": "command must be pause|resume|stop|rerun"}), 400
    run = wk.read_running()
    if not run:
        return jsonify({"error": "Nothing is running."}), 409
    if cmd == "stop":
        return jsonify({"ok": True, "command": "stop", **_stop_run(run)})
    wk.send_control(cmd)
    # Answer once the worker has actually done it, so the page never claims a pause that is not real.
    want = "paused" if cmd == "pause" else "running"
    return jsonify({"ok": True, "command": cmd, "state": _wait_state(run, lambda st: st == want)})


# --- pass / send back in the ERP -------------------------------------------------
def _actions_view(exec_id="") -> dict:
    active = wk.active_job_ids()
    past = actions.history(active)
    out = {"enabled": actions.enabled(), "tasks": actions.TASKS, "exec_id": exec_id, "plan": [],
           "log": [e for e in past if e.get("action") in actions.TASKS or e.get("action") in ("switch", actions.REVIEW)][:200]}
    if exec_id:
        meta = execlog.read_meta(exec_id)
        out["running"] = meta.get("state") in ("running", "paused", "stopping")
        out["plan"] = actions.plan(exec_id, cap_dir=CAP_DIR, meta=meta, past=past)
        out["batch"] = actions.batch(past, exec_id)
    return out


@app.route("/api/actions")
@login_required
def api_actions():
    """The switch, what would be done for each PI of a run, and what has been done so far."""
    exec_id = request.args.get("exec_id") or ""
    if exec_id != os.path.basename(exec_id):
        return jsonify({"error": "execution not found"}), 404
    try:
        return jsonify(_actions_view(exec_id))
    except (OSError, ValueError, KeyError):
        return jsonify({"error": "execution not found"}), 404


@app.route("/api/actions/switch", methods=["POST"])
@login_required
def api_actions_switch():
    on = (request.json or {}).get("enabled")
    if not isinstance(on, bool):
        return jsonify({"error": "enabled must be true or false"}), 400
    return jsonify({"enabled": actions.set_enabled(on, session.get("user") or "")})


@app.route("/api/actions/summary", methods=["POST"])
@login_required
def api_actions_summary():
    """What will happen to the selected PIs, before anything happens: {"exec_id", "indexes": [...]}. Their
    saved documents are cross-checked once more. This only reads; nothing is queued."""
    body = request.json or {}
    exec_id, wanted = str(body.get("exec_id") or ""), body.get("indexes")
    if not isinstance(wanted, list) or not wanted or not all(type(i) is int for i in wanted):
        return jsonify({"error": "Select at least one PI."}), 400
    try:
        if exec_id != os.path.basename(exec_id):
            raise ValueError
        view, meta = _actions_view(exec_id), execlog.read_meta(exec_id)
    except (OSError, ValueError, KeyError):
        return jsonify({"error": "This run was not found."}), 404
    if view["running"]:
        return jsonify({"error": "This run is still working. Wait until it has finished."}), 409
    rows = []
    for r in view["plan"]:
        if r["index"] in wanted:
            p = meta["pis"][r["index"]]
            why = actions.recheck(p, r, CAP_DIR) if r["action"] else r["reason"]
            rows.append({**r, "action": None, "remark": "", "reason": why} if why else r)
    n = lambda a: sum(1 for r in rows if r["action"] == a)
    return jsonify({"exec_id": exec_id, "enabled": view["enabled"], "tasks": actions.TASKS, "rows": rows,
                    "pass": n(actions.PASS), "send_back": n(actions.SEND_BACK), "left_out": n(None)})


@app.route("/api/actions/confirm", methods=["POST"])
@login_required
def api_actions_confirm():
    """The user confirmed this exact list: {"exec_id", "items": [{"index", "action", "remark"}]}.
    Every item must still be what the server itself decides, or nothing is queued at all. The exception
    is an item with "by_hand": true, a send back the user chose with a remark of their own. An item with the action
    "manual_review" and a reason is only recorded here: nothing is done in the ERP, and nothing can be until it is lifted. Works with the switch ON
    or OFF: the switch is about what the bot does by itself."""
    body = request.json or {}
    exec_id, items = str(body.get("exec_id") or ""), body.get("items")
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        return jsonify({"error": "No PIs were confirmed."}), 400
    if (any(i.get("action") != actions.REVIEW for i in items)
            and (cs.get_settings().get("run", {}) or {}).get("erp_driver") != "desktop"):
        return jsonify({"error": "The live ERP is not selected in Settings."}), 409
    if remote() and not _there().get("online") and any(i.get("action") != actions.REVIEW for i in items):
        return jsonify({"error": NOBODY}), 409
    wk.clear_interrupted()
    with _RETRY_LOCK:                                # two clicks at once must queue one job
        try:
            if exec_id != os.path.basename(exec_id):
                raise ValueError
            view, meta = _actions_view(exec_id), execlog.read_meta(exec_id)
        except (OSError, ValueError, KeyError):
            return jsonify({"error": "This run was not found."}), 404
        if view["running"]:
            return jsonify({"error": "This run is still working. Wait until it has finished."}), 409
        by_index, chosen, review = {r["index"]: r for r in view["plan"]}, {}, {}
        known = {"latest": actions._latest(execlog.EXEC_ROOT), "past": actions.history(wk.active_job_ids())}
        for it in items:
            r = by_index.get(it.get("index"))
            if r and (r["index"] in chosen or r["index"] in review):
                return jsonify({"error": f"{r['pi_number']} is in the list twice. Nothing was done."}), 409
            if it.get("action") == actions.REVIEW:
                reason, why = actions.review_reason(it.get("remark"))
                why = (actions.review_blocked(meta, r["index"], **known) if r else "It is not in this run") or why
                if why:
                    return jsonify({"error": f"{r['pi_number'] if r else 'A PI'}: {why}. Nothing was done."}), 409
                review[r["index"]] = reason
                continue
            if r and it.get("by_hand") is True and it.get("action") == actions.SEND_BACK and r["index"] not in chosen:
                own = (actions.by_hand(meta, r["index"], it.get("remark"), **known) if r["by_hand"]
                       else {"action": None, "reason": r["reason"]})
                if not own["action"]:
                    return jsonify({"error": f"{r['pi_number']}: {own['reason']}. Nothing was done."}), 409
                chosen[r["index"]] = {**r, **own}
                continue
            r = r and {**r, "by_hand": False}
            if (r is None or not r["action"] or r["index"] in chosen or it.get("action") != r["action"]
                    or it.get("remark") != r["remark"]):
                name = r["pi_number"] if r else "A PI"
                return jsonify({"error": f"{name}: the list has changed. " + ((r or {}).get("reason") or "")
                                + " Nothing was done; look at the list again."}), 409
            chosen[r["index"]] = r
        by, stamp = session.get("user") or "", uuid.uuid4().hex[:10]
        for i, reason in sorted(review.items()):
            actions.set_review(meta, i, reason, by)
        if not chosen:
            return jsonify({"job": None, "count": 0, "reviewed": len(review)})
        todo = [{"id": f"act-{stamp}-{i}", "index": i, "pi_number": r["pi_number"], "status": r["status"],
                 "action": r["action"], "task": actions.TASKS[r["action"]], "remark": r["remark"], "by": by,
                 "by_hand": r["by_hand"], "manual": True}
                for i, r in sorted(chosen.items())]
        _refresh_worker()
        job = wk.enqueue_job("manual", selected_pis=[], skip_login=True, by=by,
                             title=f"ERP actions for {len(todo)} PI(s)", actions={"exec_id": exec_id, "items": todo, "switch_on": actions.enabled()})
        for it in todo:
            actions.record({**it, "exec_id": exec_id, "job_id": job["job_id"], "result": "confirmed",
                            "message": "Confirmed, waiting for its turn"})
    return jsonify({"job": job, "count": len(todo), "reviewed": len(review), "detail": _kick_worker(False, cs.get_settings())})


@app.route("/api/actions/retry", methods=["POST"])
@login_required
def api_actions_retry():
    """One pass or send back that did not succeed, once more: {"exec_id", "index"}. The same action and remark,
    decided anew. When Save had been pressed, the worker first asks the PI Register what became of it."""
    body = request.json or {}
    exec_id, index = str(body.get("exec_id") or ""), body.get("index")
    if (cs.get_settings().get("run", {}) or {}).get("erp_driver") != "desktop":
        return jsonify({"error": "The live ERP is not selected in Settings."}), 409
    if remote() and not _there().get("online"):
        return jsonify({"error": NOBODY}), 409
    wk.clear_interrupted()
    with _RETRY_LOCK:                                # two clicks at once must queue one retry
        try:
            if exec_id != os.path.basename(exec_id) or type(index) is not int or index < 0:
                raise ValueError
            meta = execlog.read_meta(exec_id)
            p = meta["pis"][index]
        except (OSError, ValueError, KeyError, IndexError):
            return jsonify({"error": "This PI was not found in the run."}), 404
        if meta.get("state") in ("running", "paused", "stopping"):
            return jsonify({"error": "This run is still working. Wait until it has finished."}), 409
        now = actions.retry_of(meta, index, latest=actions._latest(execlog.EXEC_ROOT),
                               past=actions.history(wk.active_job_ids()), cap_dir=CAP_DIR)
        if not now["action"]:
            return jsonify({"error": f"{p.get('pi_number')}: {now['reason']}."}), 409
        by = session.get("user") or ""
        it = {"id": f"act-{uuid.uuid4().hex[:10]}-{index}", "index": index, "pi_number": p["pi_number"],
              "status": p["status"], "action": now["action"], "task": actions.TASKS[now["action"]],
              "remark": now["remark"], "by": by, "by_hand": now["by_hand"], "again": True, "manual": True}
        _refresh_worker()
        job = wk.enqueue_job("manual", selected_pis=[], skip_login=True, by=by, title=f"Retry the ERP action of {p['pi_number']}",
                             actions={"exec_id": exec_id, "items": [it], "switch_on": actions.enabled()})
        actions.record({**it, "exec_id": exec_id, "job_id": job["job_id"], "result": "confirmed",
                        "message": "Retry requested, waiting for its turn"})
    return jsonify({"job": job, "count": 1, "detail": _kick_worker(False, cs.get_settings())})


@app.route("/api/actions/review/lift", methods=["POST"])
@login_required
def api_actions_lift():
    """End the Manual Review of one PI: {"exec_id", "index"}. Nothing happens to the PI by that; the check's own
    recommendation can be carried out again."""
    body = request.json or {}
    exec_id, index = str(body.get("exec_id") or ""), body.get("index")
    with _RETRY_LOCK:
        try:
            if type(index) is not int or index < 0:
                raise ValueError
            meta = execlog.read_meta(exec_id)
            p = meta["pis"][index]
        except (OSError, ValueError, KeyError, IndexError):
            return jsonify({"error": "This PI was not found in the run."}), 404
        if not actions.under_review(actions.history(wk.active_job_ids()), p.get("pi_number")):
            return jsonify({"error": f"{p.get('pi_number')} is not set to Manual Review."}), 409
        actions.set_review(meta, index, "", session.get("user") or "", lift=True)
    return jsonify({"ok": True})


@app.route("/api/actions/log.csv")
@login_required
def api_actions_csv():
    rows = [e for e in actions.history(wk.active_job_ids()) if e.get("action") in actions.TASKS or e.get("action") == actions.REVIEW]
    return Response("\ufeff" + actions.to_csv(rows), mimetype="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="erp_actions.csv"'})


def _wait_state(run, reached, seconds=1.0):
    """The run's state as soon as ``reached(state)`` is true, or whatever it is after ``seconds``."""
    end, state = time.time() + seconds, None
    while True:
        try:
            state = execlog.read_meta(run["exec_id"])["state"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if reached(state) or time.time() >= end:
            return state
        time.sleep(0.02)


def _stop_run(run) -> dict:
    """Stop the running job now. The worker checks for this before every click and key and lets go
    within a fraction of a second. If it is deep inside a download or a scan it cannot answer, and
    then its process is ended."""
    wk.drop_batch(run.get("batch"))                    # the other PIs selected for this retry
    wk.send_control("stop")
    state = _wait_state(run, lambda st: st not in ("running", "paused", None))
    if state not in ("running", "paused", None):
        return {"state": state, "terminated": 0}
    if remote():                                       # the worker lets go by itself within a second or two
        state = _wait_state(run, lambda st: st not in ("running", "paused", None), 6.0)
        if state in ("running", "paused", None) and not _there().get("online"):
            wk.give_up(run["job_id"], "Stopped by user while the automation PC could not be reached. Check its last PI in the ERP")
            state = "stopped"
        return {"state": state, "terminated": 0}
    status = wk.worker_status()
    pid = status.get("pid")
    if pid == os.getpid():                             # a re-check of saved files inside this panel
        return {"state": state, "terminated": 0}       # it stops at its next step
    killed = 0
    if status.get("state") in ("idle", "busy"):        # fresh heartbeat: this pid is the worker
        try:
            os.kill(pid, signal.SIGTERM)               # on Windows this ends the process at once
            killed = 1
        except OSError:
            pass
    if not killed:
        killed = kill_matching("piauto.worker")
    release_modifier_keys()
    try:
        if run.get("exec_id"):                         # it may not have come that far
            execlog.force_state(run["exec_id"], "stopped", "Stopped by user")
    except (OSError, ValueError, KeyError):
        pass
    for p in (wk.RUNNING, wk.CONTROL):                 # clear stale state so the fresh worker is clean
        try:
            os.remove(p)
        except OSError:
            pass
    _launch_worker()                                   # keeps the queue going
    return {"state": "stopped", "terminated": killed}


@app.route("/api/worker/status")
@login_required
def api_worker_status():
    return jsonify({"dispatch": _there() if remote() else None, "worker": wk.worker_status(), "queue": wk.list_queue(),
                    "running": wk.read_running(), "control": wk.read_control()})


@app.route("/api/executions")
@login_required
def api_executions():
    return jsonify(execlog.list_executions(limit=_number("limit", 100)))


@app.route("/api/executions/<exec_id>")
@login_required
def api_execution(exec_id):
    try:
        meta = execlog.read_meta(exec_id)
    except Exception:
        return jsonify({"error": "execution not found"}), 404
    since = _number("since", 0)
    return jsonify({"meta": meta, "events": execlog.read_events(exec_id, since_seq=since)})


@app.route("/api/executions/<exec_id>/events")
@login_required
def api_execution_events(exec_id):
    """Polling fallback for the log/dashboard when SSE is unavailable."""
    since = _number("since", 0)
    try:
        meta = execlog.read_meta(exec_id)
    except Exception:
        return jsonify({"error": "execution not found"}), 404
    return jsonify({"events": execlog.read_events(exec_id, since_seq=since), "meta": meta})


def _active_exec_id() -> str:
    run = wk.read_running()
    if run and run.get("exec_id"):
        return run["exec_id"]
    return execlog.latest_exec_id()


@app.route("/api/stream/active")
@app.route("/api/stream/<exec_id>")
@login_required
def api_stream(exec_id=None):
    """Server-Sent Events: push every new backend event (and a meta snapshot) live, no polling.
    ``since`` lets a reconnecting client (page refresh) resume with no loss or duplication."""
    exec_id = exec_id or _active_exec_id()
    since = _number("since", 0)
    who, at_station = (session.get("user"), session.get("mark")), bool(STATION)

    def gen():
        last, sent, quiet = since, None, 0.0
        if not exec_id:
            yield "event: end\ndata: {}\n\n"
            return
        deadline = time.time() + 1800           # safety cap; the browser reconnects and resumes
        while time.time() < deadline:
            if not at_station and not accounts.signed_in(*who):    # disabled, deleted or given another password meanwhile
                return
            try:
                meta = execlog.read_meta(exec_id)   # before the events, so 'done' is never early
                for ev in execlog.read_events(exec_id, since_seq=last):
                    last = ev["seq"]
                    yield "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
                snap = json.dumps(meta, ensure_ascii=False)
                if snap != sent:                    # push each stage change as soon as it is saved
                    sent, quiet = snap, 0.0
                    yield "event: meta\ndata: " + snap + "\n\n"
                if meta.get("state") in ("done", "error", "stopped"):
                    yield "event: end\ndata: {}\n\n"
                    return
            except (OSError, ValueError):
                pass
            time.sleep(0.4)
            quiet += 0.4
            if quiet >= 10:                         # keep-alive; also notices a closed page
                quiet = 0.0
                yield ": waiting\n\n"

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/executions/<exec_id>/report")
@login_required
def api_execution_report(exec_id):
    p = os.path.join(execlog.EXEC_ROOT, exec_id, "report.html")
    if not os.path.exists(p):
        return Response("<p style='font-family:sans-serif;padding:20px'>No report for this "
                        "execution.</p>", mimetype="text/html")
    with open(p, "r", encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html")


def _export_rows(exec_id):
    return execlog.read_events(exec_id)


@app.route("/api/executions/<exec_id>/logs.txt")
@login_required
def api_logs_txt(exec_id):
    lines = [f"{e['ts']}  {e['level']:<7} {e['stage']:<8} "
             f"{(e['pi'] or ''):<16} | {e['message']}" for e in _export_rows(exec_id)]
    return Response("\n".join(lines) or "(no events)", mimetype="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="{exec_id}.txt"'})


@app.route("/api/executions/<exec_id>/logs.csv")
@login_required
def api_logs_csv(exec_id):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["seq", "ts", "level", "stage", "pi", "message", "detail"])
    for e in _export_rows(exec_id):
        w.writerow([e["seq"], e["ts"], e["level"], e["stage"], e.get("pi", ""),
                    e["message"], json.dumps(e.get("detail")) if e.get("detail") else ""])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{exec_id}.csv"'})


@app.route("/api/executions/<exec_id>/logs.html")
@login_required
def api_logs_html(exec_id):
    """Printable log view (Export PDF = the browser's print-to-PDF, the same pattern as the report)."""
    try:
        meta = execlog.read_meta(exec_id)
    except Exception:
        return Response("<p>execution not found</p>", mimetype="text/html"), 404
    colors = {"INFO": "#334155", "SUCCESS": "#166534", "WARNING": "#92400e", "ERROR": "#991b1b"}
    rows = []
    for e in _export_rows(exec_id):
        c = colors.get(e["level"], "#334155")
        detail = ("<div style='color:#64748b;font-size:11px;margin-left:12px'>"
                  + _html_escape(json.dumps(e["detail"])) + "</div>") if e.get("detail") else ""
        rows.append(f"<tr><td style='white-space:nowrap;color:#64748b'>{e['ts']}</td>"
                    f"<td style='color:{c};font-weight:600'>{e['level']}</td>"
                    f"<td>{_html_escape(e['stage'])}</td><td>{_html_escape(e.get('pi') or '')}</td>"
                    f"<td>{_html_escape(e['message'])}{detail}</td></tr>")
    html = (f"<!doctype html><meta charset='utf-8'><title>Logs {exec_id}</title>"
            "<style>body{font-family:-apple-system,Segoe UI,sans-serif;padding:24px;font-size:12px}"
            "h1{font-size:16px}table{border-collapse:collapse;width:100%}"
            "td,th{border-bottom:1px solid #e2e8f0;padding:4px 8px;text-align:left;vertical-align:top}"
            "</style>"
            f"<h1>Execution log — {_html_escape(exec_id)}</h1>"
            f"<p>{_html_escape(meta.get('title',''))} · {meta.get('mode')} · state {meta.get('state')} · "
            f"started {meta.get('started')}</p>"
            "<table><thead><tr><th>Time</th><th>Level</th><th>Stage</th><th>PI</th><th>Message</th>"
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>")
    return Response(html, mimetype="text/html")


def _html_escape(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _newest_report():
    """(path, exec_id, changed) of the run report that changed last: a run that just ended, or an
    earlier run in which a PI was just retried."""
    best = ("", "", 0.0)
    try:
        for d in os.scandir(execlog.EXEC_ROOT):
            p = os.path.join(d.path, "report.html")
            if os.path.exists(p) and os.path.getmtime(p) > best[2]:
                best = (p, d.name, os.path.getmtime(p))
    except OSError:
        pass
    # logs/report.html is a copy of the latest run's; it only leads after a run without a record
    if os.path.exists(REPORT) and os.path.getmtime(REPORT) > best[2] + 5:
        best = (REPORT, "", os.path.getmtime(REPORT))
    return best


@app.route("/api/report")
@login_required
def api_report():
    path = _newest_report()[0]
    if not path:
        return Response("<p style='font-family:sans-serif;padding:20px'>No report yet — run the bot first.</p>",
                        mimetype="text/html")
    with open(path, "r", encoding="utf-8") as f:
        return Response(f.read(), mimetype="text/html")


@app.route("/api/report/info")
@login_required
def api_report_info():
    """Which report is shown and when it changed; the page asks this to stay up to date."""
    _, exec_id, changed = _newest_report()
    started = ""
    if exec_id:
        try:
            started = execlog.read_meta(exec_id).get("started") or ""
        except (OSError, ValueError):
            pass
    return jsonify({"exec_id": exec_id, "started": started, "changed": changed})


@app.route("/api/runs")
@login_required
def api_runs():
    limit = _number("limit", 200)
    rows = []
    if os.path.exists(RUN_LOG):
        import json
        with open(RUN_LOG, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    return jsonify(rows[-limit:][::-1])


# --- config CRUD -------------------------------------------------------------
@app.route("/api/config/checklist", methods=["GET", "POST"])
@login_required
def api_checklist():
    if request.method == "POST":
        cs.write_yaml(cs.CHECKLIST, request.json,
                      header="# Verification checklist & tolerances — managed by the superadmin panel.")
        return jsonify({"ok": True})
    return jsonify(cs.read_yaml(cs.CHECKLIST))


@app.route("/api/config/suppliers", methods=["GET", "POST"])
@login_required
def api_suppliers():
    if request.method == "POST":
        for p in (request.json or {}).get("profiles") or []:
            try:
                re.compile(str(p.get("match") or ""))
            except re.error as e:                # it would end every check with an error
                return jsonify({"error": f"The pattern {p.get('match')!r} is not valid: {e}"}), 400
        cs.write_yaml(cs.SUPPLIERS, request.json,
                      header="# Supplier profiles (regex match + rate basis) — managed by the panel.")
        return jsonify({"ok": True})
    return jsonify(cs.read_yaml(cs.SUPPLIERS))


@app.route("/api/config/settings", methods=["GET", "POST"])
@login_required
def api_settings():
    if request.method == "POST":
        new = request.get_json()
        if not isinstance(new, dict):
            abort(400)
        if cs.production():                      # the demo cannot be switched on by a request either
            now = (cs.get_settings().get("run") or {}).get("erp_driver")
            new["run"] = {**(new.get("run") or {}), "erp_driver": now}
        cs.save_settings(new)
        return jsonify({"ok": True})
    return jsonify(cs.get_settings())


@app.route("/api/register", methods=["GET", "POST"])
@login_required
@not_in_production
def api_register():
    path = cs.register_path()
    if request.method == "POST":
        cs.write_json(path, request.json)
        return jsonify({"ok": True})
    try:
        return jsonify(cs.read_json(path))
    except FileNotFoundError:
        return jsonify([])


@app.route("/api/status")
@login_required
def api_status():
    s = cs.get_settings()
    reg = []
    try:
        reg = cs.read_json(cs.register_path())
    except Exception:
        pass
    last = None
    if os.path.exists(RUN_LOG):
        import json
        with open(RUN_LOG, "r", encoding="utf-8") as f:
            lines = [l for l in f if l.strip()]
        if lines:
            last = json.loads(lines[-1]).get("run_id")
    return jsonify({"auto_actions": actions.enabled(), "settings": s, "register_count": len(reg), "last_run_id": last,
                    "must_change_password": not STATION and accounts.must_change(session["user"])})


@app.route("/api/pc")
@login_required
def api_pc():
    """The PC on which this workspace's automation works, and what keeps it from working. Only reads."""
    if remote():
        w = _there()
        out = {"erp": False, "say": [], "trouble": "", **(w.get("report") or {}), "pc": w.get("pc") or "the automation PC", "erp_user": w.get("erp_user")}
        if w.get("blocked"):
            out.update(ready=False, say=[w["blocked"]] + [s for s in out["say"] if s != w["blocked"]])
        return jsonify(out if w.get("online") else {**out, "erp": False, "ready": False, "say": [w.get("blocked") or "The automation PC is offline."]})
    return jsonify(desktop.report())


@app.route("/api/pc/check", methods=["POST"])
@login_required
def api_pc_check():
    """The same with a look at the ERP window, which comes to the front for that. Never during a run."""
    if wk.read_running() or wk.list_queue():
        return jsonify({"error": "A run is going on. Check the PC when it has finished."}), 409
    return jsonify(desktop.look())


SHOTS = os.path.join(LOG_DIR, "autorun_shots")


@app.route("/api/shots")
@login_required
def api_shots():
    """The newest pictures the bot took of the ERP while it worked, for finding out why a step failed."""
    try:
        files = sorted((f for f in os.scandir(SHOTS) if f.name.endswith(".png")), key=lambda f: f.stat().st_mtime, reverse=True)[:60]
    except OSError:
        files = []
    return jsonify([{"name": f.name, "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(f.stat().st_mtime))} for f in files])


@app.route("/api/shots/<name>")
@login_required
def api_shot(name):
    """One of them, only the part where the ERP window stands: the rest of the desktop is nobody's business."""
    import io
    from PIL import Image
    from ..erp.capture import FRAME
    path = os.path.join(SHOTS, os.path.basename(name))
    if name != os.path.basename(name) or not name.endswith(".png") or not os.path.isfile(path):
        abort(404)
    out = io.BytesIO()
    with Image.open(path) as im:
        im.convert("RGB").crop((FRAME["x"], FRAME["y"], FRAME["x"] + FRAME["w"], FRAME["y"] + FRAME["h"])).save(out, "PNG")
    return Response(out.getvalue(), mimetype="image/png", headers={"Cache-Control": "no-store"})


# --- accounts ----------------------------------------------------------------
# Changes are accepted by POST with a JSON body only. A page of another site cannot send that with the
# user's cookie: the browser asks this server first, and it never allows it.
def _json_body() -> dict:
    body = request.get_json()                # 415 for anything that is not JSON
    if not isinstance(body, dict):
        abort(400)
    return body


@app.errorhandler(accounts.AccountError)
def account_error(e):
    return jsonify({"error": str(e)}), e.status


def _accounts_view():
    me = session["user"]
    rows = accounts.overview(me)
    for a in rows:
        here = _here(a["username"])
        a["server"] = spaces.has(a["username"])
        a["online"] = here or a["server"] or bool(a["pc"]) and link.online(a["username"])
        a["outdated"] = a["online"] and not here and not a["server"] and _outdated(a["username"])
        if here:
            a["pc"] = desktop.pc()
    boss = accounts.role(me) == accounts.SUPER and cs.hub()
    return jsonify({"me": me, "role": accounts.role(me), "worker": {"pc": accounts.worker_pc(), "online": spaces.online(), "outdated": spaces.outdated(),
                                                                    "erp_user": spaces._worker.get("erp_user") or ""} if boss else None, "accounts": rows, "requests": accounts.requests(me), "changes": accounts.changes(me)})


@app.route("/api/account/password", methods=["POST"])
@login_required
def api_password():
    session["mark"] = accounts.change_own_password(session["user"], _json_body().get("new_password"))
    return jsonify({"ok": True})


@app.route("/api/accounts", methods=["GET", "POST"])
@login_required
def api_accounts():
    """All accounts and the latest changes, or a new account: {"username", "password"}."""
    if request.method == "POST":
        body = _json_body()
        accounts.create(body.get("username"), body.get("password"), session["user"], body.get("role", accounts.ADMIN_ROLE))
        if cs.hub():                             # sign in and work: nothing is installed on the user's own PC
            spaces.create(str(body.get("username")).strip(), str(body.get("erp_user") or ""))
    return _accounts_view()


@app.route("/api/accounts/reset", methods=["POST"])
@login_required
def api_accounts_reset():
    body = _json_body()
    accounts.reset_password(body.get("username"), body.get("password"), session["user"])
    return _accounts_view()


@app.route("/api/accounts/active", methods=["POST"])
@login_required
def api_accounts_active():
    body = _json_body()
    if not isinstance(body.get("active"), bool):
        return jsonify({"error": "active must be true or false"}), 400
    accounts.set_active(body.get("username"), body["active"], session["user"])
    if not body["active"]:
        link.forget(str(body.get("username")))
    return _accounts_view()


@app.route("/api/accounts/delete", methods=["POST"])
@login_required
def api_accounts_delete():
    name = _json_body().get("username")
    accounts.delete(name, session["user"])
    link.forget(str(name))
    return _accounts_view()


@app.route("/api/accounts/request", methods=["POST"])
@login_required
def api_accounts_ask():
    """An Admin asks the Super Admin for another account."""
    accounts.ask_for(_json_body().get("username"), session["user"])
    return _accounts_view()


@app.route("/api/accounts/refuse", methods=["POST"])
@login_required
def api_accounts_refuse():
    accounts.refuse(_json_body().get("username"), session["user"])
    return _accounts_view()


@app.route("/api/accounts/pair", methods=["POST"])
@login_required
def api_accounts_pair():
    """A code to connect the own PC with. Only for the account itself."""
    _json_body()
    return jsonify({"code": accounts.pair_code(session["user"]), "minutes": accounts.PAIR_MINUTES})


@app.route("/api/accounts/unpair", methods=["POST"])
@login_required
def api_accounts_unpair():
    name = _json_body().get("username")
    accounts.unpair(name, session["user"])
    link.forget(str(name))
    return _accounts_view()


# --- workspaces: one per account, on the account's own PC ------------------------------------
PACKAGE = os.path.join(PROGRAM, "dist", "PI-Pass-Automation-setup.zip")
VERSION = station.version()


def _outdated(name) -> bool:
    return link.online(name) and link.info(name).get("version") != VERSION


def _linked_pc(name) -> str:
    return next((a["pc"] for a in accounts.overview() if a["username"] == name), "")


def _homes(who) -> dict:
    """{account: folder} of the workspaces whose records ``who`` may see: the own, as the Super Admin all of them."""
    boss = accounts.role(who) == accounts.SUPER
    names = [a["username"] for a in accounts.overview() if boss or a["username"] == who]
    return {n: spaces.folder(n) if spaces.has(n) else cs.ROOT for n in names if spaces.has(n) or _here(n)}


@app.route("/api/diagnostics")
@login_required
def api_diagnostics():
    """Problems, sign-ins, activity and the state of the automation PC, searchable. An Admin gets the own ones only, whatever is asked for;
    traces and other accounts are for the Super Admin. ?format=jsonl for a file."""
    who = session["user"]
    boss = accounts.role(who) == accounts.SUPER
    asked = {k: request.args.get(k, "")[:200] for k in ("q", "pi", "user", "account", "kind", "level", "code", "since", "until", "run")}
    if not boss:
        asked["account"] = who
    book = diagnostics.Book(os.path.join(cs.ROOT, "logs", "diagnostics.db"))
    book.refresh(_homes(who), cs.ROOT)
    limit = max(1, min(_number("limit", 100), 5000))
    got = book.search(**asked, limit=limit, offset=max(0, _number("offset", 0)), traces=boss)
    if request.args.get("format") == "jsonl":
        return Response("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in got["entries"]), mimetype="application/x-ndjson",
                        headers={"Content-Disposition": 'attachment; filename="diagnostics.jsonl"'})
    return jsonify({**got, "codes": diagnostics.CODES, "kinds": diagnostics.KINDS, "boss": boss, "accounts": [a["username"] for a in accounts.overview(who)]})


@app.route("/api/workspace", methods=["GET", "POST"])
@login_required
def api_workspace():
    """Which workspace is shown. {"username"}: the Super Admin looks into a linked one, or goes back to the own."""
    if request.method == "POST":
        name = _json_body().get("username")
        if accounts.role(session["user"]) != accounts.SUPER:
            return jsonify({"error": "Only the Super Admin can look into another workspace."}), 403
        if name == session["user"]:
            session.pop("view", None)
        elif isinstance(name, str) and accounts.role(name) == accounts.ADMIN_ROLE and name in [a["username"] for a in accounts.overview()]:
            session["view"] = name
        else:
            return jsonify({"error": "This account does not exist."}), 404
    target = _workspace()
    return jsonify({"workspace": target, "viewing": target != session["user"], "online": _here(target) or spaces.has(target) or link.online(target)})


def _station_account() -> str:
    kind, _, token = request.headers.get("Authorization", "").partition(" ")
    name = accounts.of_station(token) if kind == "Bearer" else ""
    if not name:
        abort(401)
    return name


@app.route("/station/pair", methods=["POST"])
def station_pair():
    """A PC with a code from the panel becomes the PC of that account."""
    who = "pair " + str(request.remote_addr)
    if _too_many(who):
        return jsonify({"error": "Too many wrong codes. Wait 5 minutes and try again."}), 429
    body = _json_body()
    pc = re.sub(r"[^A-Za-z0-9._-]", "", str(body.get("pc") or ""))[:40] or "PC"          # of a user, or the worker
    try:
        name, token = accounts.pair(body.get("code"), pc, body.get("account"))
    except accounts.AccountError:
        _failed.setdefault(who, []).append(time.time())
        raise
    link.forget(name)
    return jsonify({"account": name, "token": token})


@app.route("/station/next", methods=["POST"])
def station_next():
    name, about = _station_account(), _json_body()
    return jsonify({"requests": link.pull(name, {"version": str(about.get("version"))[:20]})})


@app.route("/station/reply/<rid>", methods=["POST"])
def station_reply(rid):
    name, head = _station_account(), request.headers.get("X-Head")
    try:
        if head:
            head = json.loads(base64.b64decode(head))
            head = int(head[0]), {str(k): v for k, v in dict(head[1]).items()}
            if not 200 <= head[0] <= 599:
                raise ValueError
        seq = _number("seq", -1)
        if seq < 0 or (seq == 0) != bool(head):
            raise ValueError
    except (ValueError, TypeError, KeyError, IndexError):
        abort(400)
    ok = link.push(name, rid, seq, head, request.get_data(), request.args.get("last") == "1")
    return ("", 200) if ok else ("", 410)


# --- the worker: the PC that does the ERP work of all workspaces on the server ----------------------------
def _look(target):
    """The page asks for a look at the ERP window. Only between two runs."""
    w = spaces.status(target)
    if w["busy"]:
        return jsonify({"error": "A run is going on. Check the PC when it has finished."}), 409
    got = spaces.command("look") if w["online"] else {}
    return jsonify(got or {"pc": w["pc"] or "the automation PC", "erp": False, "ready": False, "say": [w["blocked"] or "The automation PC did not answer."]})


def _is_worker():
    kind, _, token = request.headers.get("Authorization", "").partition(" ")
    if not cs.hub() or kind != "Bearer" or not accounts.is_worker(token):
        abort(401)


@app.errorhandler(LookupError)
def not_this_one(e):
    if isinstance(e, KeyError) or not request.path.startswith(("/worker/", "/ws/")):
        raise e
    return jsonify({"error": str(e)}), 410


@app.route("/api/accounts/worker", methods=["POST"])
@login_required
def api_accounts_worker():
    """A code to connect the automation worker with. Only for the Super Admin."""
    _json_body()
    return jsonify({"code": accounts.worker_code(session["user"]), "minutes": accounts.PAIR_MINUTES})


@app.route("/worker/next", methods=["POST"])
def worker_next():
    _is_worker()
    return jsonify(spaces.next_job(_json_body()))


@app.route("/worker/program")
def worker_program():
    _is_worker()
    return Response(spaces.program(), mimetype="application/zip")


@app.route("/worker/file")
def worker_file():
    _is_worker()
    status, data = spaces.file(request.args.get("account"), request.args.get("name"))
    return Response(data, status=status, mimetype="application/octet-stream")


@app.route("/worker/sync", methods=["POST"])
def worker_sync():
    _is_worker()
    return jsonify(spaces.synced(_json_body()))


@app.route("/worker/move", methods=["POST"])
def worker_move():
    """The workspace of an account, from the PC it was on until now (move_in.py)."""
    from .. import move_in
    _is_worker()
    msg = _json_body()
    name = next((a["username"] for a in accounts.overview() if a["username"].lower() == str(msg.get("account")).lower()), None)
    if not name:
        raise LookupError("this account does not exist")
    try:
        return jsonify(move_in.receive(spaces.folder(name), msg))
    except (KeyError, TypeError, ValueError):
        abort(400)


@app.route("/worker/answer", methods=["POST"])
def worker_answer():
    _is_worker()
    body = _json_body()
    spaces.answered(body.get("id"), body.get("answer"))
    return jsonify({"ok": True})


# --- inside a workspace on the server ----------------------------------------------------------------------
@app.route("/ws/begin", methods=["POST"])
def ws_begin():
    """The worker takes this job: it is in progress from now on. Asked again for the same job, the answer is the same."""
    job_id, run = str(_json_body().get("job_id")), wk.read_running()
    path = os.path.join(wk.QUEUE_DIR, os.path.basename(job_id) + ".json")
    job = wk._read_json(path) or (run if run and run.get("job_id") == job_id else None)
    if not job:
        raise LookupError("this job is not waiting any more")
    wk.clear_control()
    wk._atomic_write(wk.RUNNING, job)
    if os.path.exists(path):
        os.remove(path)
    sync.begin(job_id)
    return jsonify({"job": job, "manifest": sync.manifest()})


@app.route("/ws/file")
def ws_file():
    try:
        path = sync.place(cs.ROOT, request.args.get("name"), sync.DOWN)
        with open(path, "rb") as f:
            return Response(f.read(), mimetype="application/octet-stream")
    except (OSError, ValueError):
        abort(404)


@app.route("/ws/sync", methods=["POST"])
def ws_sync():
    msg = _json_body()
    try:
        out = sync.accept(msg)
    except (KeyError, TypeError, ValueError):
        abort(400)
    run = wk.read_running() or {}
    wk._atomic_write(wk.WORKER, {"state": "idle" if msg.get("final") else "busy", "pid": None, "current_job": None if msg.get("final") else msg.get("job_id"),
                                 "current_exec": None if msg.get("final") else run.get("exec_id"), "pc": (msg.get("about") or {}).get("pc"),
                                 "last_beat": time.strftime("%Y-%m-%dT%H:%M:%S")})
    ours = run.get("job_id") == msg.get("job_id")
    if msg.get("final") and ours:
        wk.give_up(msg["job_id"]) if not os.path.exists(os.path.join(wk.DONE_DIR, os.path.basename(msg["job_id"]) + ".json")) else None
        for p in (wk.RUNNING, wk.CONTROL):
            if os.path.exists(p):
                os.remove(p)
    control = wk._read_json(wk.CONTROL) if ours else {"command": "stop", "ts": "given up"}
    try:
        with open(actions.CONFIG, encoding="utf-8") as f:
            switch = f.read()
    except OSError:
        switch = ""
    return jsonify({**out, "control": control, "switch": switch})


@app.route("/ws/lost", methods=["POST"])
def ws_lost():
    body = _json_body()
    return jsonify({"ok": wk.give_up(str(body.get("job_id")), str(body.get("why") or ""))})


@app.route("/api/jobs/cancel", methods=["POST"])
@login_required
def api_jobs_cancel():
    """Take a job that has not started out of the queue: {"job_id"}."""
    job_id = str((request.get_json(silent=True) or {}).get("job_id") or "")
    if not any(j.get("job_id") == job_id for j in wk.list_queue()):
        return jsonify({"error": "This run is not waiting any more."}), 409
    wk.give_up(job_id, "Cancelled before it started")
    return jsonify({"ok": True})


@app.route("/station/package")
@login_required
def station_package():
    """The program for the PC of an Admin (deploy/station). It holds no account, token or data."""
    if not os.path.exists(PACKAGE):
        return jsonify({"error": "The setup file has not been made yet. Ask the Super Admin."}), 404
    return send_from_directory(os.path.dirname(PACKAGE), os.path.basename(PACKAGE), as_attachment=True)


def main(argv=None):
    p = argparse.ArgumentParser(prog="piauto.web")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8750)
    p.add_argument("--debug", action="store_true")
    args = p.parse_args(argv)
    if cs.production():
        from waitress import serve
        if cs.hub():
            spaces.watch()
        left = 0 if cs.hub() else wk.clear_interrupted(older_than=60, every_run=True)
        if not cs.hub():
            documents.start()
        print(f"[panel] production, http://{args.host}:{args.port}, {left} interrupted job(s) closed", flush=True)
        # Every open live view keeps one thread.
        # The user's own address comes from the server in front (deploy/), over the connection on this PC.
        serve(app, host=args.host, port=args.port, threads=64, ident=None, trusted_proxy="127.0.0.1",
              trusted_proxy_count=1, trusted_proxy_headers={"x-forwarded-for", "x-forwarded-proto"})
        return
    print(f"\n  P.I Pass Automation — superadmin panel")
    print(f"  Open http://{args.host}:{args.port}   (default login: admin / admin)\n")
    left = wk.clear_interrupted(older_than=60, every_run=True)
    if left:
        print(f"[panel] {left} interrupted job(s) closed; they are not started again by themselves", flush=True)
    documents.start()                        # downloaded Previews and attachments older than 7 days
    # threaded=True so a live SSE stream (the live dashboard/logs) doesn't block other requests.
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)


if __name__ == "__main__":
    main()
