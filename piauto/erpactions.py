"""Carries out the passes and send backs of one running job, whoever asked for them.

* ``after_check``: the switch is ON, so a PI is passed or sent back right after its own check. Only what
  ``actions.decide`` calls certain; everything else is left to the user, with the reason in the log.
* ``perform``: one PI that the user confirmed, whatever the switch says.
* ``retry_failed``: every action that did not succeed gets one more try, after all the PIs of the job. Only while ON.

An action counts as done only when the PI Register says so (erp/approve.py). When the ERP session is lost the
whole job waits for the login, and the same PI goes on afterwards. When something is left in the way in the
ERP, the job waits for the user instead of clicking on."""
from __future__ import annotations

import traceback
import uuid

from . import actions, control, journal


OFF = "Automatic Pass / Send Back was switched OFF"


class ErpActions:
    def __init__(self, log, job, settings, gate, *, exec_root, cap_dir, active_jobs, approve=None, cap=None):
        if approve is None:
            from .erp import approve
        if cap is None:
            from .erp import capture as cap
        self.log, self.job, self.settings, self.gate = log, job, settings, gate
        self.root, self.cap_dir, self.active, self.approve, self.cap = exec_root, cap_dir, active_jobs, approve, cap
        self.again = []                         # actions to retry once, in the order they failed
        self.place = {}                         # {"n", "of"} in a confirmed list, for the progress shown

    def allowed(self, it) -> bool:
        """The switch is only about what the bot does by itself. OFF: nothing automatic, no second try either; what
        a person confirms while it is OFF is done. Confirmed while it was ON and switched OFF since: stopped."""
        return actions.enabled() or (not it.get("auto") and (self.job.get("actions") or {}).get("switch_on") is False)

    # --- the record -------------------------------------------------------------------------------
    def note(self, it, result, message, level="info"):
        entry = actions.record({**it, "job_id": self.job["job_id"], "exec_id": self.log.exec_id, "result": result,
                                "message": message})
        getattr(self.log, level)("erp", f"{actions.TASKS[it['action']]}: {message}", pi=it["pi_number"],
                                 detail={"result": result, "remark": it["remark"]})
        self.log.meta["pis"][it["index"]]["erp_action"] = {
            k: entry.get(k) for k in ("ts", "action", "result", "message", "remark", "by_hand", "auto", "retry")}
        self.log._flush_meta()

    def known(self, own_job=True) -> dict:
        past = actions.history(self.active())
        return {"latest": actions._latest(self.root),
                "past": past if own_job else [e for e in past if e.get("job_id") != self.job["job_id"]]}

    # --- right after a check ----------------------------------------------------------------------
    def after_check(self, index) -> None:
        """Pass or send back the PI that was just checked, when the switch is ON and the result is certain."""
        if not actions.enabled() or self.log.meta.get("simulate"):
            return
        p = self.log.meta["pis"][index]
        now = actions.settle(p, actions.decide(self.log.meta, index, **self.known()), self.cap_dir)
        if not now["action"]:
            self.log.info("erp", "Not passed or sent back automatically: " + now["reason"], pi=p["pi_number"])
            return
        self.perform({"id": f"act-{uuid.uuid4().hex[:10]}-{index}", "index": index, "pi_number": p["pi_number"],
                      "status": p["status"], "action": now["action"], "task": actions.TASKS[now["action"]],
                      "remark": now["remark"], "by": self.job.get("by") or "", "by_hand": False, "auto": True}, now)

    # --- one action -------------------------------------------------------------------------------
    def perform(self, it, now, *, last_try=False) -> str:
        """Do ``it`` when the fresh decision ``now`` is still the same. Returns the recorded result."""
        self.log.meta["acting"] = {"pi_number": it["pi_number"], "action": it["action"], **self.place}
        try:
            return self._perform(it, now, last_try)
        finally:
            self.log.meta.pop("acting", None)
            self.log._flush_meta()

    def _perform(self, it, now, last_try) -> str:
        row = self.log.meta["pis"][it["index"]]
        pressed = bool(it.get("saved_before") or now.get("saved_before"))

        def refuse(why) -> str:
            """Not done. After an earlier Save that was not confirmed, that is still what the user has to look at."""
            if pressed:
                self.note(it, "unconfirmed", "Save was pressed before and the result is not confirmed. Check this PI in the "
                          "ERP. Not tried again: " + why, "error")
                return "unconfirmed"
            self.note(it, "refused", "Not done: " + why, "warning")
            return "refused"
        if (now["action"], now["remark"], row["pi_number"]) != (it["action"], it["remark"], it["pi_number"]):
            return refuse(now["reason"] or "the result changed after it was confirmed")
        if it.get("by_hand"):                               # not a verdict of the check: nothing to compare again
            self.log.info("erp", f"Send back chosen by {it.get('by') or 'the user'}", pi=it["pi_number"])
            why = ""
        else:
            self.log.info("erp", "Cross-checking the saved documents once more", pi=it["pi_number"])
            why = actions.recheck(row, now, self.cap_dir)
        if why:
            return refuse(why)
        self.gate.check()                                   # a pause can last long: is the switch still ON?
        if not self.allowed(it) and not pressed:
            return refuse(OFF)
        result, message, blocking = self._in_the_erp(it, row)
        if result == "done":
            return result
        if not last_try and actions.enabled():
            self.again.append({**it, "saved_before": result == "unconfirmed" or it.get("saved_before", False)})
            message += ". It is tried once more after the other PIs"
        self.note(it, result, message, "warning" if result == "refused" else "error")
        self._make_room(it, blocking)
        return result

    def _in_the_erp(self, it, row):
        """(result, message, what is in the way). Goes on by itself after a lost session."""
        saved_before = bool(it.get("saved_before"))
        while True:
            saved, blocking = False, ""
            self.gate.busy_with = f"the ERP step for {it['pi_number']}"      # never pause in an open window

            def saving():
                nonlocal saved
                if not self.allowed(it):                     # the last moment; what is open is closed with Cancel
                    raise self.approve.Halt(OFF + ". Nothing was saved")
                wrong = self.cap.wrong_user()
                if wrong:
                    raise self.approve.Halt(wrong + " Nothing was saved")
                if actions.under_review(actions.history(self.active()), it["pi_number"]):
                    raise self.approve.Halt("This PI was set to Manual Review meanwhile. Nothing was saved")
                self.note(it, "saving", "Pressing Save")
                saved = True
            try:
                shows = self.approve.act(it["action"], it["pi_number"], row.get("amount"), it["remark"],
                                         settings=self.settings, saving=saving, saved_before=saved_before,
                                         note=lambda m: self.log.info("erp", m, pi=it["pi_number"]))
                self.note(it, "done", shows, "success")
                return "done", shows, ""
            except self.approve.Refused as e:
                result, message = "unconfirmed" if saved_before else "refused", str(e)
            except self.approve.Message as e:
                result, message, blocking = "unconfirmed", str(e), str(e)
            except (self.approve.Unconfirmed, self.approve.Halt) as e:
                result, message = "unconfirmed" if saved or saved_before else "failed", str(e)
            except control.Stopped:
                self.note(it, "unconfirmed" if saved or saved_before else "stopped",
                          "Stopped after Save was pressed. Check this PI in the ERP" if saved or saved_before else
                          "Stopped by user before Save. Press Cancel if the approval window is open", "warning")
                raise
            except Exception as e:  # noqa: BLE001 - one PI never ends the run
                traceback.print_exc()
                journal.exception(e, f"The ERP action ended with an error ({'after' if saved else 'before'} Save)", run=self.log.exec_id,
                                  pi=it["pi_number"], action=it["action"], user=it.get("by"))
                result = "unconfirmed" if saved or saved_before else "failed"
                message = f"{type(e).__name__}: {e}" + (
                    ". Save was pressed: check this PI in the ERP" if saved else ". Nothing was saved")
            finally:
                self.gate.busy_with = ""
            trouble = self.cap.session_trouble() or ("" if blocking else self.cap.wrong_user())
            if not trouble:
                return result, message, blocking
            self.log.error("erp", f"{trouble} {it['pi_number']} goes on after the login", pi=it["pi_number"])
            saved_before = saved_before or saved
            self.cap.wait_for_login(trouble)                # returns when the login is verified
            if not saved_before and not self.allowed(it):  # that can take hours
                return "refused", "Not done: " + OFF, ""

    def _make_room(self, it, blocking) -> None:
        """Nothing else may be clicked or typed while a window or a message is open in the ERP."""
        why = f"{blocking}, then press Resume." if blocking else self.approve.tidy(it["remark"])
        if why:
            control.hold(why, verify=lambda: self.cap.session_ready() or self.approve.tidy(it["remark"]))

    # --- one more try -----------------------------------------------------------------------------
    def retry_failed(self) -> None:
        todo, self.again = self.again, []
        if todo:
            self.log.info("erp", f"Trying {len(todo)} ERP action(s) once more")
        for n, old in enumerate(todo):
            self.gate.check()
            if not actions.enabled():
                self.log.warning("erp", "Not tried again: Automatic Pass / Send Back was switched OFF")
                return
            it = {**old, "id": f"act-{uuid.uuid4().hex[:10]}-{old['index']}", "retry": 1}
            now = actions.retry_of(self.log.meta, it["index"], cap_dir=self.cap_dir, **self.known())
            self.perform({**it, "saved_before": now["saved_before"]}, now, last_try=True)
