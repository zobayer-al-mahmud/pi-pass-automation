"""Backend worker: runs the jobs the panel queues, one at a time, in a process of its own.

It owns two things:

  1. A filesystem **job queue** (logs/jobs/) so the panel and the worker stay decoupled and either
     can restart without losing state. A job = one processing run, a retry, or confirmed ERP actions.
  2. An **executor** that processes the selected PIs through the real engine (piauto.livecheck.check_pair
     -> emits live events via piauto.execlog), passes or sends back each PI right after its check while
     Automated PI Actions are ON (piauto.erpactions), gives every failed check and every failed action one
     more try at the end, honours pause/resume/stop, waits for the login when the ERP session is lost, and
     writes a consolidated report per execution.

The ERP is a single desktop resource, so jobs run **one at a time**. Nothing starts by itself: every job
is queued by the user in the panel, which also starts the worker when it is needed.

    python -m piauto.worker              # run the daemon (the panel does this)
    python -m piauto.worker --once       # process one queued job then exit
    python -m piauto.worker --simulate   # enqueue + run one manual job on captured pairs (no ERP)

Import-safe on any OS. Live ERP capture is invoked only on the host.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from html import unescape

from . import control, execlog, journal
from .home import remote
from .execlog import ExecutionLog, ROOT, EXEC_ROOT

# --- filesystem layout -------------------------------------------------------
JOBS_DIR = os.path.join(ROOT, "logs", "jobs")
QUEUE_DIR = os.path.join(JOBS_DIR, "queue")
DONE_DIR = os.path.join(JOBS_DIR, "done")
RUNNING = os.path.join(JOBS_DIR, "running.json")
CONTROL = os.path.join(JOBS_DIR, "control.json")      # job-level: pause|resume|stop
WORKER = os.path.join(JOBS_DIR, "worker.json")        # heartbeat + current state
CAP_DIR = os.path.join(ROOT, "logs", "erp_capture")
REPORT = os.path.join(ROOT, "logs", "report.html")
RUNLOG = os.path.join(ROOT, "logs", "run.jsonl")

POLL_INTERVAL = 3.0

def code_stamp() -> float:
    """When the program's files were last changed."""
    here = os.path.dirname(os.path.abspath(__file__))
    return max(os.path.getmtime(f) for f in glob.glob(os.path.join(here, "**", "*.py"), recursive=True))


CODE = code_stamp()                                   # what THIS process was started with


def _ensure_dirs():
    for d in (JOBS_DIR, QUEUE_DIR, DONE_DIR):
        os.makedirs(d, exist_ok=True)


def _atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    # os.replace can fail on Windows with PermissionError (WinError 5) when another process
    # — a dashboard/SSE reader — momentarily holds the target file open. Retry briefly instead
    # of letting the whole run crash (this froze an execution's meta.json mid-run before).
    for _ in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05)
    os.replace(tmp, path)  # final attempt: surface the error if it is still locked


def _pid_alive(pid) -> bool:
    """True iff a process with this pid is currently running. Portable: ctypes on Windows,
    signal 0 on POSIX. A hard-killed, crashed or rebooted-away pid reads False, so a stale
    worker.json can never be mistaken for a live worker."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k = ctypes.windll.kernel32
        h = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = wintypes.DWORD()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_json(path, default=None):
    try:
        return execlog.read_patiently(path, json.load)
    except (OSError, ValueError):
        return default


# ============================================================================
# Client API — used by the Flask panel and the CLI (thin, no heavy imports)
# ============================================================================
def enqueue_job(mode="manual", *, submitted_by="", selected_pis="all", selected_rows=None,
                simulate=False, source_exec=None, title="", skip_login=False, retry_of=None, batch=None,
                actions=None, by="", pi_numbers=None) -> dict:
    """Append a job to the queue. ``selected_pis`` is a list of PI ids, or "all". The ids are places in the PI
    Register list, which can be read or imported anew while the job waits; ``pi_numbers`` ({id: PI number})
    keeps which PIs were meant.

    ``skip_login`` selects the login mode for a live desktop run: False = Auto Login (the driver
    logs in itself); True = Manual Login (the user has already signed in and opened the register, so
    the engine detects that ready state and starts from there, never attempting another login)."""
    _ensure_dirs()
    job = {
        "job_id": "job-" + datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6],
        "mode": mode,
        "by": by,                                      # who started it; named in the record of ERP actions
        "submitted_by": submitted_by,
        "selected_pis": selected_pis,                  # list[str] | "all"
        "pi_numbers": pi_numbers or None,              # {id: PI number} as the user saw them
        "selected_rows": selected_rows,                # list[int] | None (live capture mapping)
        "simulate": bool(simulate),
        "skip_login": bool(skip_login),                # True = Manual Login mode (no auto-login)
        "source_exec": source_exec,                    # set when this is a rerun
        "retry_of": retry_of,                          # {"exec_id","index","pi_number"}: one PI
        "batch": batch,                                # PIs retried together; Stop ends them all
        "actions": actions,                            # confirmed ERP actions; nothing is checked then
        "title": title,
        "enqueued": datetime.now().isoformat(),   # microsecond precision -> stable FIFO ordering
        "state": "queued",
        "exec_id": None,
    }
    _atomic_write(os.path.join(QUEUE_DIR, job["job_id"] + ".json"), job)
    return job


def list_queue() -> list:
    _ensure_dirs()
    jobs = [_read_json(p) for p in glob.glob(os.path.join(QUEUE_DIR, "*.json"))]
    jobs = [j for j in jobs if j]
    return sorted(jobs, key=lambda j: j.get("enqueued", ""))


def _bury(job, meta_state="stopped", message="") -> None:
    """Close the record of a job whose program ended in the middle of it. Only while ``erp.lock`` is held."""
    job = {**job, "state": "interrupted", "finished": datetime.now().isoformat(timespec="seconds")}
    if job.get("exec_id"):
        try:
            if execlog.read_meta(job["exec_id"], EXEC_ROOT).get("state") in ("running", "paused", "stopping"):
                execlog.force_state(job["exec_id"], meta_state, message or INTERRUPTED, root=EXEC_ROOT)
        except (OSError, ValueError, KeyError):
            pass
    _atomic_write(os.path.join(DONE_DIR, job["job_id"] + ".json"), job)


def give_up(job_id: str, why: str = "") -> bool:
    """On the server: this job does not wait and is not in progress any more. What was recorded of it stays."""
    path, run = os.path.join(QUEUE_DIR, job_id + ".json"), read_running()
    job = _read_json(path) or (run if run and run.get("job_id") == job_id else None)
    if not job:
        return False
    _bury(job, message=why)
    for p in [path] + ([RUNNING, CONTROL] if run and run.get("job_id") == job_id else []):
        try:
            os.remove(p)
        except OSError:
            pass
    return True


INTERRUPTED = "The program was interrupted. What was not finished has to be started again"


def clear_interrupted(older_than=600, every_run=False) -> int:
    """After a crash or a restart of the PC: close the run that was cut off, and take jobs out of the queue that
    have been waiting without a worker for ``older_than`` seconds. They are not run later by surprise. Returns
    how many jobs that were. Does nothing while a worker lives. ``every_run``: look at all runs, for the start."""
    if remote() or worker_status().get("state") in ("idle", "busy"):
        return 0                                  # on the server a job waits for the worker as long as it takes
    left = [j for j in list_queue() if _waiting_since(j) >= older_than]
    if not (left or read_running() or every_run):
        return 0
    n = 0
    with _OneAtATime() as mine:
        if not mine:
            return 0
        job = read_running()
        if job and job.get("job_id"):
            _bury(job)
            n += 1
        try:
            os.remove(RUNNING)
        except OSError:
            pass
        for job in left:
            try:
                os.remove(os.path.join(QUEUE_DIR, job["job_id"] + ".json"))
            except OSError:
                continue
            _bury(job)
            n += 1
        if every_run and os.path.isdir(EXEC_ROOT):
            for d in os.scandir(EXEC_ROOT):
                try:
                    if execlog.read_meta(d.name, EXEC_ROOT).get("state") in ("running", "paused", "stopping"):
                        execlog.force_state(d.name, "stopped", INTERRUPTED, root=EXEC_ROOT)
                except (OSError, ValueError, KeyError):
                    continue
    return n


def _waiting_since(job) -> float:
    try:
        return (datetime.now() - datetime.fromisoformat(job["enqueued"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return float("inf")


def drop_batch(batch) -> int:
    """Take the still waiting jobs of a retry batch out of the queue."""
    n = 0
    for job in list_queue():
        if batch and job.get("batch") == batch:
            try:
                os.remove(os.path.join(QUEUE_DIR, job["job_id"] + ".json"))
                n += 1
            except OSError:
                pass
    return n


def active_job_ids() -> set:
    run = read_running()
    return {j.get("job_id") for j in list_queue() + ([run] if run else [])}


def active_ids() -> set:
    """Register rows that a queued or running job is still going to process."""
    out = set()
    for job in list_queue():
        if not job.get("retry_of"):
            sel = job.get("selected_pis")
            out |= {"*"} if sel == "all" else set(sel or [])
    run = read_running()
    if run and run.get("exec_id") and not run.get("retry_of"):
        try:
            out |= {p.get("id") for p in execlog.read_meta(run["exec_id"], EXEC_ROOT)["pis"]
                    if p.get("status") in (execlog.PI_PENDING, execlog.PI_PROCESSING)}
        except (OSError, ValueError, KeyError):
            pass
    return out - {None, ""}


def retry_pending(pi_number: str) -> bool:
    """A check of this PI is already queued or running, so another retry must not start."""
    from .parse.normalize import normalize_pi_number as norm
    key = norm(pi_number)
    run = read_running()
    for job in list_queue() + ([run] if run else []):
        r = job.get("retry_of")
        if r and norm(r.get("pi_number")) == key:
            return True
    if run and run.get("exec_id") and not run.get("retry_of"):
        try:
            pis = execlog.read_meta(run["exec_id"], EXEC_ROOT)["pis"]
        except (OSError, ValueError, KeyError):
            return False
        return any(norm(p.get("pi_number")) == key and
                   p.get("status") in (execlog.PI_PENDING, execlog.PI_PROCESSING) for p in pis)
    return False


def read_running() -> dict:
    return _read_json(RUNNING)


def list_done(limit=50) -> list:
    _ensure_dirs()
    jobs = [_read_json(p) for p in glob.glob(os.path.join(DONE_DIR, "*.json"))]
    jobs = [j for j in jobs if j]
    jobs.sort(key=lambda j: j.get("finished", j.get("enqueued", "")), reverse=True)
    return jobs[:limit]


def send_control(command: str) -> None:
    """Job-level control: pause | resume | stop (stops the current job). shutdown stops the worker."""
    _ensure_dirs()
    _atomic_write(CONTROL, {"command": command,
                            "ts": datetime.now().isoformat(timespec="seconds")})


def read_control() -> dict:
    return _read_json(CONTROL, {"command": None}) or {"command": None}


def clear_control() -> None:
    try:
        os.remove(CONTROL)
    except OSError:
        pass


def worker_status() -> dict:
    st = _read_json(WORKER)
    if not st:
        return {"state": "stopped", "pid": None, "current_job": None, "current_exec": None,
                "last_beat": None}
    if remote():                                  # it is on the worker, another PC: what counts is when it was last heard
        try:
            heard = (datetime.now() - datetime.fromisoformat(st["last_beat"])).total_seconds()
        except (KeyError, TypeError, ValueError):
            heard = 1e9
        return st if heard < 45 else {**st, "state": "stopped"}
    # The recorded pid no longer being a live process means the worker is gone — a hard-kill,
    # crash or reboot — regardless of what its last heartbeat said. This is the authoritative
    # liveness check; without it a stale "idle" worker.json makes the panel skip launching a
    # worker, so jobs pile up in the queue and nothing ever drains them.
    if not _pid_alive(st.get("pid")):
        st["state"] = "stopped"
        return st
    # Alive pid, but consider it wedged if its heartbeat is stale.
    try:
        last = datetime.fromisoformat(st.get("last_beat"))
        if datetime.now() - last > timedelta(seconds=POLL_INTERVAL * 5):
            st["state"] = "stale"
    except Exception:
        pass
    return st


# ============================================================================
# Candidate PI list (what the fetch step yields)
# ============================================================================
def available_pis(cap_dir: str = CAP_DIR) -> list:
    """The PIs the executor can process right now. Prefers the capture manifest (files named by PI
    Number): each row's ``pi_id`` is the snapshot/selection id, so "process only selected" still
    matches. Falls back to the legacy ``pi{n}_`` naming when no manifest exists (already-captured
    pairs, fixtures, simulate)."""
    from . import capmanifest
    man = capmanifest.read(cap_dir)
    if man:
        out = []
        for rowm in man:
            prev = rowm.get("preview")
            if not prev:
                continue
            ep = os.path.join(cap_dir, prev)
            if not os.path.exists(ep):
                continue
            att = rowm.get("attachment")
            ap = os.path.join(cap_dir, att) if att else None
            if ap and not os.path.exists(ap):
                ap = None
            out.append({"id": rowm.get("pi_id") or _safe_slug(prev),
                        "pi_number": rowm.get("pi_number", ""), "erp_pdf": ep, "att_pdf": ap})
        return out
    from .livecheck import list_pairs, list_missing_attachments
    out = []
    for idx, erp_pdf, att_pdf in list_pairs(cap_dir):
        out.append({"id": f"pi{idx}", "erp_pdf": erp_pdf, "att_pdf": att_pdf})
    for idx, erp_pdf in list_missing_attachments(cap_dir):
        out.append({"id": f"pi{idx}", "erp_pdf": erp_pdf, "att_pdf": None})
    out.sort(key=lambda c: int(re.search(r"pi(\d+)", c["id"]).group(1)))
    return out


def _safe_slug(name: str) -> str:
    return os.path.splitext(os.path.basename(name))[0] or "pi"


# ============================================================================
# Executor
# ============================================================================
def _gate(log, read=read_control, sleep=time.sleep) -> control.Gate:
    """Pause/resume/stop for one job, effective in the middle of a PI (see piauto.control)."""
    return control.Gate(log, read, lambda: clear_control(), lambda: send_control("pause"), sleep)


def execute_job(job: dict, *, settings: dict = None, cap_dir: str = None,
                exec_root: str = None, report_path: str = None, runlog_path: str = None,
                control_reader=read_control, sleep=time.sleep) -> str:
    """Run one job end-to-end; return its exec_id. Serialized: the caller runs one at a time.

    Strictly PER-PI and sequential (user spec): each selected PI is captured (live) or taken from
    its already-captured pair, cross-checked field-by-field incl. math, and written to its OWN
    verification report — and only then does the next PI start. One PI's failure never aborts the
    rest, and documents are never mixed between PIs."""
    from .livecheck import write_outputs
    from .match.engine import load_config

    # Resolve paths at call time (not via def-time default args) so tests can monkeypatch the module
    # globals, and so a reconfigured worker picks up new locations.
    cap_dir = cap_dir or CAP_DIR
    exec_root = exec_root or EXEC_ROOT
    report_path = report_path or REPORT
    runlog_path = runlog_path or RUNLOG
    cfg = load_config()
    if job.get("actions"):
        return _execute_actions(job, settings or {}, exec_root, cap_dir)
    if job.get("retry_of"):
        return _execute_retry(job, settings or {}, cap_dir, exec_root, cfg)
    selected = job.get("selected_pis", "all")
    log = ExecutionLog(mode=job.get("mode", "manual"), submitted_by=job.get("submitted_by", ""),
                       selected=selected,
                       title=(job.get("title") or job.get("mode", "manual")), root=exec_root,
                       simulate=bool(job.get("simulate")))
    job["exec_id"] = log.exec_id
    job["state"] = "running"
    _ensure_dirs()
    _atomic_write(RUNNING, job)

    results, recs, stopped, retried = [], [], False, 0
    try:
        log.info("fetch", f"Fetching PI list (submitted_by={job.get('submitted_by') or 'all'})")
        # Strictly PER-PI and sequential (user spec). Two capture modes feed ONE per-PI loop:
        #   * Live DESKTOP driver (erp_driver=desktop): log in + open the register ONCE, then inside
        #     the loop capture EACH selected PI's Preview+Attachment just before cross-checking it —
        #     so a PI is fully captured -> checked -> reported before the next, one PI's capture
        #     failure never aborts the rest, and we never fall back to a stale pair.
        #   * Background HTTP / simulate / offline: the pairs already live in cap_dir (fetched up
        #     front for background), and the loop checks + reports each in turn.
        erp_cfg = (settings or {}).get("erp", {}) or {}
        run_cfg = (settings or {}).get("run", {}) or {}
        simulate = bool(job.get("simulate"))
        want_background = (not simulate) and bool(erp_cfg.get("background")) and bool(
            erp_cfg.get("report_url_template"))
        want_desktop = (not simulate) and (not erp_cfg.get("background")) and (
            run_cfg.get("erp_driver") == "desktop")

        try:
            with _gate(log, control_reader, sleep) as gate:
                if want_background:
                    try:
                        from .erp import grid as _grid
                        _background_http_capture(job, log, settings, cap_dir, _grid)
                    except Exception as e:  # noqa: BLE001
                        log.warning("capture", f"Background capture unavailable ({type(e).__name__}: {e})"
                                    " — using whatever pairs are already captured")

                if want_desktop:
                    # LIVE DESKTOP: log in + open the register once, build the per-PI capture plan, then
                    # capture -> cross-check -> write that PI's report, one PI fully done before the next.
                    gate.busy_with = "the ERP sign-in"           # never pause halfway through a password
                    plan = _not_passed(_desktop_prepare(job, log, settings), log)
                    gate.busy_with = ""
                    log.set_total(len(plan))
                    log.begin_pis([{"id": p["id"], "pi_number": p["pi_number"]} for p in plan])
                    log.info("fetch", f"{len(plan)} PI(s) selected for processing")
                    if plan:
                        _bind_user(log, settings)
                    from . import actions
                    from .erpactions import ErpActions
                    acts = ErpActions(log, job, settings, gate, exec_root=exec_root, cap_dir=cap_dir,
                                      active_jobs=active_job_ids)
                    if plan:
                        log.info("erp", "Automatic Pass / Send Back is ON: each PI is passed or sent back right after its check"
                                 if actions.enabled() else "Automatic Pass / Send Back is OFF: the PIs are only checked")
                    for i, item in enumerate(plan):
                        gate.check()
                        r, rec = _process_pi_live(item, settings, cap_dir, cfg, log)
                        results.append(r)
                        recs.append(rec)
                        acts.after_check(i)
                    # Every PI has had its turn. What could not be captured, read or verified gets one more try,
                    # then every pass or send back that did not succeed gets one.
                    todo = [i for i, p in enumerate(log.meta["pis"][:len(plan)])
                            if p.get("status") in (execlog.PI_FAILED, execlog.PI_MISMATCHED) and execlog.retryable(p)]
                    if todo:
                        log.info("retry", f"Checking {len(todo)} failed PI(s) once more")
                    for i in todo:
                        gate.check()
                        row = log.begin_retry(i)
                        retried += 1
                        log.info("retry", f"Automatic retry: checking {row['pi_number']} again from the beginning",
                                 pi=row["pi_number"], detail={"reason": row["history"][-1].get("remark")})
                        results[i], recs[i] = _process_pi_live(plan[i], settings, cap_dir, cfg, log)
                        acts.after_check(i)
                    acts.retry_failed()
                else:
                    # OFFLINE / SIMULATE / BACKGROUND: cross-check the already-captured pairs, one at a time.
                    candidates = available_pis(cap_dir)
                    log.success("fetch", f"PI Register data fetched — {len(candidates)} record(s) available")
                    # selection + dedup (prevent duplicate processing of the same PI in one cycle)
                    seen, chosen = set(), []
                    for c in candidates:
                        if c["id"] in seen:
                            continue
                        if selected == "all" or c["id"] in selected:
                            seen.add(c["id"])
                            chosen.append(c)
                    if not simulate:
                        chosen = _not_passed(chosen, log)
                    log.set_total(len(chosen))
                    log.begin_pis([{"id": c["id"], "pi_number": c.get("pi_number") or c["id"]} for c in chosen])
                    log.info("fetch", f"{len(chosen)} PI(s) selected for processing")
                    for c in chosen:
                        gate.check()
                        log.start_pi(c["id"])
                        log.info("capture", f"{c['id']} processing started", pi=c["id"])
                        r, rec = _process_pi_pair(c["erp_pdf"], c.get("att_pdf"), cfg, log)
                        results.append(r)
                        recs.append(rec)
        except control.Stopped:
            stopped = True
            log.set_state("stopping")
            log.warning("control", "Stopped by user — the current PI was cut off, remaining PIs skipped")

        # consolidated report (global latest + a permanent per-execution copy)
        html = write_outputs(results, recs, report_path=report_path, runlog_path=runlog_path,
                             title="P.I Pass Automation — Manual Run")
        c = log.meta["counts"]
        summary = _counted(c)
        if stopped:
            log.info("system", f"Run stopped - {summary}")
            log.finish(state="stopped", report_html=html, message=summary, reason="Stopped by user")
        else:
            log.success("system", f"Execution complete - {summary}")
            log.finish(state="done", report_html=html, message=summary)
        if retried:                                 # one page per PI, with its latest result
            refresh_run_report(log, report_path)
        return log.exec_id
    except Exception as e:
        ref = journal.exception(e, "The run ended with an error", run=log.exec_id, user=job.get("by"))
        log.error("system", f"Execution failed: {type(e).__name__}: {e}", detail={"ref": ref})
        traceback.print_exc()
        # Still emit a consolidated report of whatever PIs completed before the error, so an errored
        # run is never blank and its history link isn't dead (per-PI reports were already written).
        try:
            html = write_outputs(results, recs, report_path=report_path, runlog_path=runlog_path,
                                 title="P.I Pass Automation — Run (ended with an error)")
        except Exception:  # noqa: BLE001 — never let report-writing mask the original failure
            html = None
        log.finish(state="error", report_html=html, message=f"{type(e).__name__}: {e}")
        return log.exec_id
    finally:
        job["state"] = log.meta.get("state", "done")
        job["finished"] = datetime.now().isoformat(timespec="seconds")
        _atomic_write(os.path.join(DONE_DIR, job["job_id"] + ".json"), job)
        try:
            os.remove(RUNNING)
        except OSError:
            pass


def _counted(c) -> str:
    review = f"{c['review']} for manual review, " if c.get("review") else ""
    return f"{c['matched']} matched, {c['mismatched']} mismatched, {review}{c['failed']} failed of {c['total']}"


def _execute_retry(job, settings, cap_dir, exec_root, cfg) -> str:
    """Check ONE failed PI again from the beginning, inside the run it belongs to: the ERP Preview
    and the supplier attachment are opened and saved again (as new files, the earlier ones stay),
    then read, validated and compared by the same code as any other PI."""
    ref = job["retry_of"]
    exec_id, index = ref["exec_id"], int(ref["index"])
    job["exec_id"], job["state"] = exec_id, "running"
    _ensure_dirs()
    _atomic_write(RUNNING, job)
    log, before, reason = None, {}, ""
    try:
        log = ExecutionLog.reopen(exec_id, exec_root)
        before = {"state": log.meta.get("state"), "finished": log.meta.get("finished")}
        if before["state"] in ("running", "paused"):
            before["state"] = "stopped"
        if not _not_passed([log.meta["pis"][index]], log):   # passed while this retry was waiting
            return exec_id
        row = log.begin_retry(index)
        pi = row["pi_number"]
        log.info("retry", f"Retry {len(row['history'])} started: checking {pi} again from the beginning",
                 pi=pi, detail={"previous": row["history"][-1].get("status"),
                                "reason": row["history"][-1].get("remark")})
        with _gate(log) as gate:
            if log.meta.get("simulate") or job.get("simulate"):
                from .parse.normalize import normalize_pi_number as norm
                c = next((c for c in available_pis(cap_dir)
                          if norm(c.get("pi_number") or c["id"]) == norm(pi)), None)
                if c is None:
                    _pi_error_result(log, pi, "No saved documents were found for this PI.")
                else:
                    _process_pi_pair(c["erp_pdf"], c.get("att_pdf"), cfg, log)
            else:
                from .erpactions import ErpActions
                acts = ErpActions(log, job, settings, gate, exec_root=exec_root, cap_dir=cap_dir,
                                  active_jobs=active_job_ids)
                _bind_user(log, settings)
                _process_pi_live(_retry_target(row, settings), settings, cap_dir, cfg, log)
                acts.after_check(index)
                acts.retry_failed()
        done = log.meta["pis"][index]
        word = {"matched": "PASS", "mismatched": "MISMATCH", "review": "MANUAL REVIEW"}.get(done["status"], "FAILED")
        (log.success if word == "PASS" else log.warning)(
            "retry", f"Retry finished: {word}" + (f" - {done['remark']}" if done["remark"] else ""), pi=pi)
    except control.Stopped:
        reason = "Stopped by user"
        log.set_state("stopping")
        log.warning("retry", "Retry stopped by user")
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        journal.exception(e, "A retry ended with an error", run=exec_id, user=job.get("by"), pi=ref.get("pi_number"))
        if log is not None and log._cur is not None:
            _pi_error_result(log, log._cur["pi_number"], f"Retry stopped: {type(e).__name__}: {e}")
    finally:
        if log is not None and before:
            refresh_run_report(log)
            c = log.meta["counts"]
            log.finish(state=before["state"] or "done", finished=before["finished"], reason=reason,
                       message=_counted(c))
        job["state"] = "done"
        job["finished"] = datetime.now().isoformat(timespec="seconds")
        _atomic_write(os.path.join(DONE_DIR, job["job_id"] + ".json"), job)
        try:
            os.remove(RUNNING)
        except OSError:
            pass
    return exec_id


def _execute_actions(job, settings, exec_root, cap_dir=None, approve=None) -> str:
    """Pass or send back in the ERP the PIs the user confirmed, one after the other. The decision is
    made again for every PI right before its turn; it must still be what was confirmed. What does not
    succeed is tried once more after the others."""
    from . import actions
    from .erpactions import ErpActions
    cap_dir = cap_dir or CAP_DIR
    exec_id, todo = job["actions"]["exec_id"], list(job["actions"]["items"])
    job["exec_id"], job["state"] = exec_id, "running"
    _ensure_dirs()
    _atomic_write(RUNNING, job)
    log, acts, before, stop_why, of = None, None, {}, "", len(todo)
    try:
        log = ExecutionLog.reopen(exec_id, exec_root)
        before = {k: log.meta.get(k) for k in ("state", "finished", "message")}
        log.set_state("running")
        with _gate(log) as gate:
            acts = ErpActions(log, job, settings, gate, exec_root=exec_root, cap_dir=cap_dir,
                              active_jobs=active_job_ids, approve=approve)
            if todo:
                _bind_user(log, settings)
            while todo:
                item = todo[0]
                acts.place = {"n": of - len(todo) + 1, "of": of}
                gate.check()
                if not acts.allowed(item):
                    stop_why = "Automatic Pass / Send Back was switched OFF"
                    break
                if item.get("again"):                       # the user pressed Retry at this PI
                    now = actions.retry_of(log.meta, item["index"], cap_dir=cap_dir, **acts.known(own_job=False))
                    item = {**item, "saved_before": now["saved_before"]}
                elif item.get("by_hand"):
                    now = actions.by_hand(log.meta, item["index"], item["remark"], **acts.known(own_job=False))
                else:
                    now = actions.settle(log.meta["pis"][item["index"]],
                                         actions.decide(log.meta, item["index"], **acts.known(own_job=False)), cap_dir)
                todo.pop(0)
                acts.perform(item, now, last_try=bool(item.get("again")))
            if not stop_why:
                acts.retry_failed()
    except control.Stopped:
        stop_why = "Stopped by user"
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        journal.exception(e, "The confirmed ERP actions ended with an error", run=exec_id, user=job.get("by"))
        stop_why = f"{type(e).__name__}: {e}"
    finally:
        if log is not None and before:
            for it in todo if acts else ():
                acts.note(it, "stopped", f"Not started. {stop_why}", "warning")
            log.meta.pop("acting", None)
            log.finish(state=before["state"] or "done", finished=before["finished"], message=before["message"] or "")
        job["state"] = "done"
        job["finished"] = datetime.now().isoformat(timespec="seconds")
        _atomic_write(os.path.join(DONE_DIR, job["job_id"] + ".json"), job)
        try:
            os.remove(RUNNING)
        except OSError:
            pass
    return exec_id


def refresh_run_report(log, report_path: str = None) -> bool:
    """Rebuild the run's report from the current report of every PI, so that it shows what the
    dashboard shows after a retry. ``logs/report.html`` follows when it is this run's report."""
    from .report import combine_reports
    word = {"matched": "PASS", "mismatched": "SEND_BACK", "review": "REVIEW", "failed": "ERROR"}
    report_path = report_path or REPORT
    try:
        old = ""
        if os.path.exists(log.report_path):
            with open(log.report_path, encoding="utf-8") as f:
                old = f.read()
        pages, again = [], 0
        for p in log.meta["pis"]:
            src = p if p.get("report") else next(
                (h for h in reversed(p.get("history") or []) if h.get("report")), None)
            if src is None or src.get("status", p["status"]) not in word:
                continue
            with open(os.path.join(log.dir, src["report"]), encoding="utf-8") as f:
                pages.append((word[src["status"]], f.read()))
            again += bool(p.get("history"))
        title = re.search(r"<title>(.*?)</title>", old)
        html = combine_reports(pages, unescape(title.group(1)) if title else "P.I Pass Automation — Run Report",
                               f"includes the latest result of {again} PI(s) checked again" if again else "")
        latest = ""
        if report_path and os.path.exists(report_path):
            with open(report_path, encoding="utf-8") as f:
                latest = f.read()
        execlog._atomic_write(log.report_path, html)
        if old and latest == old:
            execlog._atomic_write(report_path, html)
        return True
    except Exception as e:  # noqa: BLE001 - the PI results themselves are already saved
        log.warning("report", f"The run report could not be updated ({type(e).__name__}: {e})")
        return False


def _retry_target(row, settings) -> dict:
    """Where to find the PI in the ERP now. It is searched by its PI number; the row id kept from
    the first run may belong to another PI if the register was imported again since."""
    from .erp import grid
    from .parse.normalize import normalize_pi_number as norm, pi_numbers_match
    # a PI whose number could not be read was recorded under its file name ("26-12651J (2).pdf")
    pi = re.sub(r"(?i)(?:\s\(\d+\))?\.pdf$", "", row["pi_number"])
    recs = grid.records_from_cache()
    rec = next((r for r in recs if norm(r.pi_number) == norm(pi)), None) or next(
        (r for r in recs if pi_numbers_match(r.pi_number, pi)), None)
    pi = rec.pi_number.strip() if rec else pi
    by_number = (((settings.get("erp") or {}).get("capture")) or {}).get("target_by_number", True)
    if rec is None and not by_number:
        raise RuntimeError(f"{pi} is not in the current PI Register list; fetch the list and retry")
    m = re.search(r"(\d+)", (rec.id if rec else row.get("id")) or "")
    return {"id": (rec.id if rec else row.get("id")) or pi, "pi_number": pi,
            "row": int(rec.row_index or 0) if rec else 0, "label": int(m.group(1)) if m else 1}


def _not_passed(items, log) -> list:
    """The PIs that were not passed in the ERP yet. Whatever queued the job, and however long ago: a passed PI is
    never opened, checked or acted on again."""
    from . import actions
    done, keep = actions.passed(), []
    for it in items:
        pi = it.get("pi_number") or ""
        was = done.get(actions.norm(pi))
        if was:
            log.warning("fetch", f"{actions.already(was)}. It is not checked again", pi=pi)
        else:
            keep.append(it)
    return keep


def _chosen(pid, number, by_id, records, erp_cfg):
    """The record of a selected PI in the list as it is now, or a plan entry of its own when it is not there.
    The PI number decides: the same id can be another PI by now."""
    from .parse.normalize import normalize_pi_number as norm
    r, number = by_id.get(pid), str(number or "").strip()
    if not number:                                  # a job that does not say which PI was meant
        return r or {"id": pid, "pi_number": str(pid), "row": 0, "label": 1,
                     "error": "This PI is no longer in the PI Register list. Fetch or import the list and select it again"}
    if r is not None and norm(r.pi_number) == norm(number):
        return r
    r = next((x for x in records if norm(x.pi_number) == norm(number)), None)
    if r is not None:
        return r
    entry = {"id": pid, "pi_number": number, "row": 0, "label": 1}
    if not (erp_cfg.get("capture") or {}).get("target_by_number", True):
        entry["error"] = "This PI is no longer in the PI Register list. Fetch or import the list and select it again"
    return entry                                    # it is searched in the ERP by its number


def _mk_cb(log, pi: str = None, failures: list = None):
    """Route a capture ``status_cb(**k)`` into the execution log as real events. A call carrying
    ``step``/``state`` reports a processing stage of the PI being captured."""
    def _cb(**k):
        if k.get("step"):
            log.stage(k["step"], k["state"], k.get("message", ""))
            return
        if failures is not None and not k.get("ok") and k.get("message"):
            failures.append(k["message"])
        (log.success if k.get("ok") else log.warning)(k.get("stage", "capture"), k.get("message", ""),
                                                      pi=pi)
    return _cb


def _bind_user(log, settings) -> None:
    """The run belongs to the ERP user who is signed in when it starts, and to nobody else until it ends, also for a
    retry or a confirmed action later. An ERP user named in the settings has to be that one. While nobody can be
    verified the run waits; nobody is signed in or out."""
    from .erp import capture as cap
    want = str((((settings or {}).get("erp") or {}).get("user")) or log.meta.get("erp_user") or "").strip().upper()
    cap.belongs_to(want)
    log.meta["erp_user"] = want
    while True:
        why = cap.session_ready()
        name = "" if why else cap.erp_user()
        if name and name == (want or name):
            break
        why = why or cap.wrong_user() or "It cannot be read who is signed in to the ERP. Open the PI Register with nothing covering it, then press Resume."
        if not control.hold(why, verify=cap.session_ready, kind="erp_login"):
            raise RuntimeError(why)
    cap.belongs_to(name)
    log.meta["erp_user"] = name
    log.success("login", f"ERP user verified: {name}", detail={"event": "session_verified", "erp_user": name})


def _desktop_prepare(job, log, settings, grid=None):
    """Host-only, read-only: log in (or resume the user's manual session), open the PI Register +
    Submitted-By filter when asked, and map the selected snapshot ids to live grid rows. Returns the
    per-PI capture PLAN ``[{"id","pi_number","row","label"}]`` — it does NOT capture; each PI is
    captured just before it is cross-checked (see the per-PI loop), so one is fully done before the
    next. Degrades gracefully: any step failing is logged and an empty plan means nothing is driven."""
    erp_cfg = (settings or {}).get("erp", {}) or {}
    if grid is None:
        try:
            from .erp import grid as _grid_mod
            grid = _grid_mod
        except Exception as e:  # noqa: BLE001
            log.warning("capture", f"Live prepare unavailable ({type(e).__name__}) — no PIs captured")
            return []

    from . import desktop
    log.info("desktop", desktop.where())

    # 1) auto-login (the hardened login resumes if already logged in, so a manual login is fine too),
    #    unless the job/settings opt out.
    if erp_cfg.get("auto_login", True) and not job.get("skip_login"):
        try:
            from .erp.desktop_driver import DesktopERPDriver
            DesktopERPDriver(settings=settings).login()
            log.success("login", "ERP login OK (or already logged in)")
        except Exception as e:  # noqa: BLE001
            log.warning("login", f"Auto-login did not confirm ({type(e).__name__}: {e}) — continuing "
                        "in case you are logged in manually")
    else:
        log.info("login", "Skipping auto-login (using your existing manual session)")

    # 2) open the PI Register + filter — only when asked to auto-navigate; otherwise assume the user
    #    already has it open and filtered (navigating blind on the register screen is the bigger risk).
    if erp_cfg.get("auto_navigate"):
        try:
            from .erp import capture as cap
            res = cap.open_submitted_register(settings=settings, status_cb=_mk_cb(log),
                                              submitted_by=job.get("submitted_by") or "PI Submitted By")
            if not res.get("ok"):
                log.warning("register", f"Could not confirm the PI Register opened ({res.get('message')})"
                            " — if it is already open and filtered, continuing")
        except Exception as e:  # noqa: BLE001
            log.warning("register", f"Navigate/filter: {type(e).__name__}: {e} — continuing")
    else:
        log.info("register", "Using the PI Register you already have open + filtered (auto_navigate off)")

    # 3) map the selected snapshot ids -> grid rows (output label = the id number; carry the PI Number
    #    so capture names files by it and each PI's documents stay paired to the right PI).
    try:
        records = grid.records_from_cache()
    except Exception as e:  # noqa: BLE001 — a cache read error must not crash the whole run
        log.warning("capture", f"Could not read the PI grid cache ({type(e).__name__}: {e}) — "
                    "no PIs captured")
        return []
    by_id = {getattr(r, "id", None): r for r in records}
    sel, meant = job.get("selected_pis", "all"), job.get("pi_numbers") or {}
    if sel == "all" and meant:
        sel = list(meant)
    chosen = records if sel == "all" else [_chosen(i, meant.get(i), by_id, records, erp_cfg) for i in dict.fromkeys(sel)]
    plan = []
    for r in chosen:
        if isinstance(r, dict):                     # not in the list any more
            plan.append(r)
            continue
        ri = getattr(r, "row_index", None)
        if ri is None:
            continue
        m = re.search(r"(\d+)", getattr(r, "id", "") or "")
        label = int(m.group(1)) if m else len(plan) + 1
        plan.append({"id": getattr(r, "id", "") or f"pi{label}",
                     "pi_number": (getattr(r, "pi_number", "") or "").strip(),
                     "row": int(ri), "label": label})
    log.info("capture", f"Desktop automation: {len(plan)} selected PI(s) -> grid rows "
             f"{[p['row'] for p in plan]}")
    if not plan:
        log.warning("capture", "No selected PI mapped to a grid row — nothing to capture")
    return plan


def _capture_one(settings, cap_dir, item, log, cap=None, failures=None):
    """Capture ONE PI's Preview + Attachment from the live ERP, reusing the proven per-row capture
    (one row per call, fresh window setup). Returns the pair dict
    ``{index,pi_id,pi_number,erp_pdf,att_pdf}`` or None if the Preview did not land. Read-only."""
    if cap is None:
        from .erp import capture as cap
    os.makedirs(cap_dir, exist_ok=True)
    pairs = cap.capture_submitted(cap_dir, selected_rows=[item["row"]],
                                  index_labels=[item["label"]],
                                  pi_meta=[{"id": item["id"], "pi_number": item["pi_number"]}],
                                  settings=settings,
                                  status_cb=_mk_cb(log, item["pi_number"] or item["id"], failures))
    return pairs[0] if pairs else None


def _other_pis_document(log, pair, pi_number):
    """The number of another PI of this run whose supplier document was saved for this one, or ''.
    A slow ERP can still show the previous PI. Two PIs may share one document, so it only counts when
    this PI's own number is not in it."""
    from .parse import normalize as N
    from .parse.pi_parser import parse_pi_file
    att = pair.get("att_pdf")
    if not att or not pi_number:
        return ""
    def data(p):
        try:
            with open(p, "rb") as f:
                return f.read()
        except OSError:
            return None
    mine = data(att)
    for p in log.meta.get("pis") or []:
        msg = ((p.get("stages") or {}).get("attachment_opened") or {}).get("message") or ""
        other = os.path.join(os.path.dirname(att), msg[len("Saved as "):])
        if (msg.startswith("Saved as ") and mine and not N.pi_numbers_match(p.get("pi_number"), pi_number)
                and os.path.basename(other) != os.path.basename(att) and data(other) == mine):
            try:
                doc = parse_pi_file(att, source="attachment")
            except Exception:  # noqa: BLE001 - unreadable: the cross-check reports that
                return ""
            return "" if N.pi_number_in_text(pi_number, doc.raw_text, ocr=doc.ocr) else p["pi_number"]
    return ""


def _process_pi_live(item, settings, cap_dir, cfg, log):
    """Capture ONE PI, cross-check it, write its individual report. A capture miss OR a crash while
    verifying THIS PI is recorded for this PI alone — it never aborts the batch and never falls back
    to a stale pair. It is not tried again here: the run does that once, after all the other PIs."""
    from .livecheck import check_pair
    label = item.get("pi_number") or item.get("id")
    log.start_pi(item.get("id"))
    log.info("capture", f"{label} processing started", pi=label)
    if item.get("error"):
        return _pi_error_result(log, label, item["error"], mark_processing=True, extra={"capture_failed": True})
    pair, failures = None, []

    def _attempt():
        while True:
            failures.clear()                        # the reason shown is the last attempt's
            try:
                got = _capture_one(settings, cap_dir, item, log, failures=failures)
                other = _other_pis_document(log, got, item.get("pi_number")) if got else ""
                if not other:
                    return got
                failures.append(f"The ERP gave the supplier document of PI {other} for this PI")
                log.stage("attachment_opened", "failed", failures[-1])
                return None
            except control.Restart:                 # after a pause or a new login; not a failed attempt
                log.info("control", f"The ERP screen changed during the pause; {label} starts again",
                         pi=label)
                log.restart_stages()

    try:
        pair = _attempt()
    except Exception as e:  # noqa: BLE001
        failures.append(f"{type(e).__name__}: {e}")
        journal.exception(e, "Opening a PI in the ERP ended with an error", run=log.exec_id, pi=label)
        log.error("capture", f"{label}: capture failed ({type(e).__name__}: {e})",
                  pi=label)
    if not pair or not pair.get("erp_pdf"):
        # No check_pair ran, so mark this PI 'processing' first — that gives the reordered pi_done an
        # in-flight row to finish, so a duplicate PI Number can't overwrite an earlier PI's row.
        return _pi_error_result(
            log, label, failures[-1] if failures else "The ERP Preview could not be saved: it did not open",
            mark_processing=True,
            extra={"capture_failed": True})
    _store_documents(log, label, pair)
    try:
        r, rec = check_pair(pair["erp_pdf"], pair.get("att_pdf"), cfg, log, run_id=log.exec_id,
                            expected_pi=item.get("pi_number"))
    except Exception as e:  # noqa: BLE001 — one PI's verification crash must not abort the rest
        journal.exception(e, "Checking a PI ended with an error", run=log.exec_id, pi=label)
        return _pi_error_result(log, label, f"verification crashed ({type(e).__name__}: {e}) — "
                                "re-check this PI", extra={"verify_crashed": True})
    _write_pi_report(log, r)
    return r, rec


def _store_documents(log, pi_number, pair) -> None:
    """Keep both documents of the PI being checked. A problem here is reported and never changes the result."""
    from . import filestore
    row = log._cur
    index = next((i for i, p in enumerate(log.meta["pis"]) if p is row), None)
    if index is None:
        return
    kept = {}
    for side, path in (("preview", pair.get("erp_pdf")), ("attachment", pair.get("att_pdf"))):
        if not path:
            continue
        try:
            kept[side] = filestore.store(pi_number, side, path, exec_id=log.exec_id, index=index,
                                         attempt=len(row.get("history") or []) + 1)["name"]
        except Exception as e:  # noqa: BLE001
            log.warning("storage", f"The {side} could not be stored ({type(e).__name__}: {e})", pi=pi_number)
    if kept:
        log.pi_facts(documents=kept)
        log.info("storage", "Stored: " + " and ".join(kept), pi=pi_number)


def _process_pi_pair(erp_pdf, att_pdf, cfg, log):
    """Cross-check ONE already-captured pair and write its individual report (offline / simulate /
    background path). A crash while verifying this PI is contained to this PI (never aborts the
    batch); exactly one check per PI, so the live counts stay exact."""
    from .livecheck import check_pair
    try:
        r, rec = check_pair(erp_pdf, att_pdf, cfg, log, run_id=log.exec_id)
    except Exception as e:  # noqa: BLE001 — one PI's verification crash must not abort the rest
        journal.exception(e, "Checking a PI ended with an error", run=log.exec_id, pi=(log._cur or {}).get("pi_number"))
        return _pi_error_result(log, os.path.basename(erp_pdf),
                                f"verification crashed ({type(e).__name__}: {e}) — re-check this PI",
                                extra={"verify_crashed": True})
    _write_pi_report(log, r)
    return r, rec


def _pi_error_result(log, label, remark, *, mark_processing=False, extra=None):
    """Record ONE PI as failed (a capture miss, or a crash during its own verification), write its
    individual report, and return (result, rec). Never raises. ``mark_processing`` marks the PI
    'processing' first when no check_pair ran for it, so the reordered pi_done finishes a distinct
    in-flight row instead of overwriting an earlier PI that shares this PI Number."""
    remark = journal.clean(remark)
    if mark_processing:
        log.pi_processing(label)
    log.error("result", f"PI verification incomplete — {remark}", pi=label)
    log.pi_done(label, execlog.PI_FAILED, remark)
    result = {"pi_number": label, "pi_type": "?", "result": "ERROR", "remark": remark,
              "match": None, "erp": None, "att": None}
    rec = {"run_id": log.exec_id, "ts": datetime.now().isoformat(timespec="seconds"),
           "pi_number": label, "pi_type": "?", "result": "ERROR", "remark": remark,
           "confidence": 0.0, "total_amount": None, "source": "live-erp"}
    if extra:
        rec.update(extra)
    _write_pi_report(log, result)
    return result, rec


def _write_pi_report(log, result):
    """Build + save this PI's individual verification report (matches, mismatches, missing data) and
    link it from the per-PI meta. A report hiccup is logged, never fatal to the run."""
    from .report import build_report
    try:
        pino = result.get("pi_number") or "pi"
        html = build_report([result], title=f"P.I Pass Automation — PI {pino}")
        log.write_pi_report(pino, html)
    except Exception as e:  # noqa: BLE001
        log.warning("report", f"Could not write the individual report for {result.get('pi_number')}"
                    f" ({type(e).__name__})")


def _background_http_capture(job, log, settings, cap_dir, grid):
    """Download the Preview PDF (and attachment, when a URL template is configured) for each selected
    PI over HTTP — fully in the background, no window focus or mouse. Emits real per-PI events."""
    from .erp import httpcapture
    erp_cfg = (settings or {}).get("erp", {}) or {}
    template = erp_cfg.get("report_url_template") or ""
    att_template = erp_cfg.get("attachment_url_template") or ""
    strategy = erp_cfg.get("grid_strategy") or "auto"

    src = "imported/fetched snapshot" if strategy in ("snapshot", "upload") else "live PI Register"
    log.info("capture", f"Background HTTP capture: reading the {src} "
             f"(submitted_by={job.get('submitted_by') or 'all'}, strategy={strategy})")
    records = grid.list_submitted_pis(settings, strategy=strategy, cap_dir=cap_dir)
    log.success("fetch", f"{len(records)} record(s) available for capture")

    selected = job.get("selected_pis", "all")
    chosen = [r for r in records if selected == "all" or getattr(r, "id", None) in selected]
    left = {c["id"] for c in _not_passed([{"id": id(r), "pi_number": getattr(r, "pi_number", "")} for r in chosen], log)}
    chosen = [r for r in chosen if id(r) in left]

    # Build (capture_index, report_id) pairs for the Preview fetch; the index names pi{index}_erp.pdf
    # so the pair lines up with livecheck's pairing and the attachment below.
    items, skipped = [], 0
    for r in chosen:
        # Preview id for the Oracle Reports servlet: the ERP's P_PI_NO (report_id) when a live grid
        # supplied it, else the ENTRY_NO carried in the imported/exported Excel (the chosen key).
        rid = (getattr(r, "report_id", "") or getattr(r, "entry_no", "") or "").strip()
        m = re.search(r"(\d+)", getattr(r, "id", "") or "")
        if not rid or not m:
            skipped += 1
            log.warning("capture", f"{getattr(r, 'id', '?')}: no report id / ENTRY_NO — cannot fetch "
                        "Preview over HTTP", pi=getattr(r, "pi_number", "") or getattr(r, "id", ""))
            continue
        items.append((int(m.group(1)), rid))

    def _status(index, report_id, ok, message):
        control.check()
        pi = f"pi{index}"
        (log.success if ok else log.error)("capture", f"{pi} (P_PI_NO={report_id}): {message}", pi=pi)

    os.makedirs(cap_dir, exist_ok=True)
    results = httpcapture.capture_previews(items, template, cap_dir, status_cb=_status)
    ok = sum(1 for r in results if r.get("ok"))

    # Attachments (optional, when the ERP exposes a direct URL).
    att_ok = 0
    if att_template or any(getattr(r, "attachment_url", "") for r in chosen):
        for r in chosen:
            m = re.search(r"(\d+)", getattr(r, "id", "") or "")
            if not m:
                continue
            index = int(m.group(1))
            rid = getattr(r, "report_id", "") or getattr(r, "entry_no", "") or ""
            url = getattr(r, "attachment_url", "") or (
                httpcapture.build_url(att_template, rid) if att_template and rid else "")
            if not url:
                continue
            dest = os.path.join(cap_dir, f"pi{index}_attach.pdf")
            ar = httpcapture.fetch_attachment(url, dest)
            if ar.get("ok"):
                att_ok += 1
                log.success("capture", f"pi{index}: supplier attachment downloaded", pi=f"pi{index}")
            else:
                log.warning("capture", f"pi{index}: attachment fetch failed ({ar.get('error')})",
                            pi=f"pi{index}")

    log.success("capture", f"Background HTTP capture done — {ok}/{len(items)} Preview PDF(s)"
                + (f", {att_ok} attachment(s)" if (att_template or att_ok) else "")
                + (f"; {skipped} skipped (no report id)" if skipped else ""))


# ============================================================================
# Daemon loop
# ============================================================================
class _OneAtATime:
    """Held while a job runs. There is one ERP screen, so whichever process starts a job (the
    worker or the panel) must be the only one driving it. The operating system
    releases the lock if the process dies."""

    def __init__(self, name="erp.lock"):
        self.path, self.f = os.path.join(JOBS_DIR, name), None

    def __enter__(self):
        _ensure_dirs()
        f = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.f = f
        except OSError:
            f.close()
        return self.f is not None

    def __exit__(self, *_):
        if self.f:
            self.f.close()
            self.f = None


class _Heartbeat:
    """Keeps saying 'busy' during a long job. Without it the worker looked dead after 15 seconds and
    the panel started a second one onto the same ERP screen."""

    def __init__(self, job_id):
        self.job_id, self.stop = job_id, threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.wait(POLL_INTERVAL):
            try:
                _beat("busy", current_job=self.job_id)
            except OSError:
                pass

    def __enter__(self):
        _beat("busy", current_job=self.job_id)
        self.t.start()

    def __exit__(self, *_):
        self.stop.set()
        self.t.join()


def _beat(state, current_job=None, current_exec=None):
    _ensure_dirs()
    _atomic_write(WORKER, {"state": state, "pid": os.getpid(), "code": CODE,
                           "current_job": current_job, "current_exec": current_exec,
                           "last_beat": datetime.now().isoformat(timespec="seconds")})


def process_one(settings=None) -> str:
    """Pop the oldest queued job and run it. Returns its exec_id, or '' if the queue was empty."""
    if settings is None:   # --once / direct callers: load real settings so live capture is enabled
        import piauto.web.config_store as cs
        settings = cs.get_settings()
    if not list_queue():
        return ""
    with _OneAtATime() as mine:
        if not mine:
            return ""                    # another process is running a job; ours stays queued
        q = list_queue()                 # read again: it may have been taken while we waited
        if not q:
            return ""
        job, dead = q[0], read_running()
        if dead and dead.get("job_id"):
            _bury(dead)                  # its program ended in the middle of it: nothing else can hold the lock
        _atomic_write(RUNNING, job)      # first, so that at no moment the job looks as if it were gone
        try:
            try:
                os.remove(os.path.join(QUEUE_DIR, job["job_id"] + ".json"))
            except OSError:
                return ""
            clear_control()   # a fresh job starts clean
            with _Heartbeat(job["job_id"]):
                exec_id = execute_job(job, settings=settings)
        finally:
            try:
                from .erp import capture
                capture.belongs_to("")
                capture.give_back()                  # the ERP window as the user had it
            except Exception:  # noqa: BLE001 - only a convenience
                pass
            if (read_running() or {}).get("job_id") == job["job_id"]:      # it ended before it could tidy up
                try:
                    os.remove(RUNNING)
                except OSError:
                    pass
        _beat("idle")
        return exec_id


def start():
    """A worker of its own, which goes on when the program that started it ends."""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen([sys.executable, "-m", "piauto.worker"], cwd=ROOT, creationflags=flags, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)


def end_waiting(seconds=15.0) -> str:
    """For an update: end a worker that has nothing to do. '' when none is left, else why it is still there. It is asked
    to end; the program that asks may not have the right to end it."""
    if read_running():
        return "A run is going on or paused. Press Stop in the panel first"
    if worker_status().get("state") not in ("idle", "busy"):
        return ""
    send_control("shutdown")
    end = time.time() + seconds
    while time.time() < end and worker_status().get("state") in ("idle", "busy"):
        time.sleep(0.2)
    clear_control()
    return "" if worker_status().get("state") not in ("idle", "busy") else "The earlier version is still running. Restart the PC"


def serve(poll_interval=POLL_INTERVAL):
    """Run forever: drain the queue one job at a time. Stopped by a 'shutdown'
    control command or by killing the process."""
    import piauto.web.config_store as cs  # lazy; keeps import-safe without Flask present
    _ensure_dirs()
    guard = _OneAtATime("worker.lock")
    if not guard.__enter__():
        print("[worker] another worker is already running", flush=True)
        return
    _beat("idle")
    with _OneAtATime() as mine:
        dead = read_running()
        if mine and dead and dead.get("job_id"):
            _bury(dead)
            os.remove(RUNNING)
    print(f"[worker] started pid={os.getpid()} root={ROOT}", flush=True)
    while True:
        if read_control().get("command") == "shutdown":
            clear_control()
            _beat("stopped")
            print("[worker] shutdown", flush=True)
            return
        try:
            if code_stamp() != CODE:              # the program was updated while this one waited, perhaps in a paused run
                print("[worker] the program was changed; the new version takes over", flush=True)
                _beat("stopped")
                guard.__exit__()
                start()
                return
            settings = cs.get_settings()
            if list_queue():
                if not process_one(settings=settings):
                    time.sleep(poll_interval)
            else:
                _beat("idle")
                time.sleep(poll_interval)
        except Exception as e:  # keep the daemon alive across unexpected errors
            print(f"[worker] loop error: {type(e).__name__}: {e}", flush=True)
            journal.exception(e, "The worker program met an error between two runs")
            traceback.print_exc()
            time.sleep(poll_interval)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="piauto.worker")
    ap.add_argument("--once", action="store_true", help="process one queued job then exit")
    ap.add_argument("--simulate", action="store_true",
                    help="enqueue + run one manual job on captured pairs (no live ERP)")
    args = ap.parse_args(argv)
    _ensure_dirs()
    if args.simulate:
        job = enqueue_job("manual", selected_pis="all", simulate=True, title="Simulate")
        print(f"[worker] enqueued {job['job_id']}", flush=True)
        exec_id = process_one()
        print(f"[worker] done exec_id={exec_id}", flush=True)
        if exec_id:
            print(json.dumps(execlog.read_meta(exec_id)["counts"], indent=2))
        return 0
    if args.once:
        exec_id = process_one()
        print(f"[worker] exec_id={exec_id or '(queue empty)'}", flush=True)
        return 0
    serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())
