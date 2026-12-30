"""What a problem means: where it happened, why, and what to do about it. One entry per kind of problem, the first that fits.

The texts are for the person at the panel; ``code`` is what the logs are filtered by. Add an entry when a new problem has been
understood. Nothing here decides anything about a PI."""
from __future__ import annotations

import re

# (code, what the message looks like, where, why, what to do)
_FAULTS = [
    ("ERP_DATABASE_ERROR", r"FRM-?\s?405\d\d|ORA-\d{4,5}|ORACLE error|unable to perform query|lost its database|database error", "ERP, PI Register",
     "The ERP itself reported a database error. What its list shows at that moment cannot be trusted.",
     "Sign out of the ERP and in again, open the PI Register and press Resume. If it comes back, tell the ERP team the code in the message."),
    ("ERP_WRONG_USER", r"signed in as \S+, but this run belongs|belongs to the ERP user", "ERP login on the automation PC",
     "Another ERP user is signed in than the one this run belongs to, or the name could not be read.",
     "Sign in to the ERP as the user named in the message, open the PI Register with nothing covering it, then press Resume."),
    ("ERP_LOGIN_LOST", r"logged out|session has ended|FRM-9\d{4}|asks for the user name", "ERP login on the automation PC",
     "The ERP ended the session, usually after a time without activity or a lost connection.",
     "Sign in to the ERP again with the same user, open the PI Register and press Resume. Finished PIs are not done again."),
    ("ERP_CLOSED", r"ERP window is (?:still )?(?:closed|not open)|Forms window not found|no ERP", "Automation PC",
     "The ERP is not open in the Windows session the automation works in.",
     "Open the ERP on the automation PC, sign in, open the PI Register with the submitted list, then press Resume."),
    ("SAVE_NOT_CONFIRMED", r"approval window stayed open after Save|Save was pressed|Cut off after Save", "ERP, approval window",
     "Save was pressed, but the ERP did not show the result. The PI may or may not be passed.",
     "Look the PI up in the ERP, or press Retry action: it asks the PI Register first and never saves twice."),
    ("APPROVAL_WINDOW", r"approval window (?:did not open|is still open|changed|does not say|with a remark|that was left)", "ERP, approval window",
     "The approval window did not open, or an earlier one was still open. Nothing was saved.",
     "Close an open approval window with Cancel. Then press Retry action at this PI."),
    ("ERP_WRONG_SCREEN", r"not on the PI Register|PI Register cannot be seen|register is not open", "ERP, screen",
     "The ERP showed another screen, or another window covered the PI Register.",
     "Open the PI Register with the submitted list, with nothing in front of it, and press Resume or retry the PI."),
    ("PI_NOT_IN_REGISTER", r"did not show (?:exactly )?this (?:one )?PI|not waiting for approval", "ERP, PI Register search",
     "The search did not show exactly this PI: it is no longer in the list of submitted PIs, or the ERP was too slow to answer.",
     "Search the PI in the ERP. If it is there, retry it. If not, somebody has handled it already: import a new list."),
    ("PI_ENTRY_NOT_OPENED", r"PI Entry did not open|Document Storage could not be closed", "ERP, PI Entry",
     "The ERP did not open the PI in time, or a click was lost.", "Retry the PI. If it happens often, the ERP or the automation PC is slow."),
    ("PREVIEW_NOT_OPENED", r"Preview window did not open|Preview URL not found|no Preview PDF saved", "ERP, Preview",
     "The ERP report did not open in the browser in time, so there was nothing to compare.",
     "Retry the PI. If every PI fails here, open a Preview by hand on the automation PC and see what the browser says."),
    ("ATTACHMENT_NOT_SAVED", r"supplier document (?:was not saved|could not be downloaded)|No supplier document", "ERP, Document Storage",
     "The supplier's document is missing in the ERP, or could not be downloaded.",
     "Open Document Storage of this PI in the ERP. If the file is there, retry the PI."),
    ("AMOUNT_CHANGED", r"The register shows the amount", "ERP, PI Register",
     "The amount in the ERP is not the one that was checked: the PI was changed after the check, or it was read wrongly.",
     "Check the PI again from the beginning."),
    ("DOCUMENTS_CHANGED", r"second look|newer check|Check (?:it|this PI) again first|saved documents were not found", "Before the ERP action",
     "The result is too old, was replaced by a newer check, or its documents do not give the same result any more.",
     "Check the PI again, then decide."),
    ("VALUE_NOT_READ", r"not certain|MANUAL REVIEW|could not be read|not read|no item row", "Reading the documents",
     "A value could not be read for certain in one of the documents. The PI is left to a person on purpose.",
     "Open the PI and compare the named value in both documents yourself."),
    ("DIFFERENCE", r"MISMATCH|Differs:|\bdiffers?\b", "Cross-check", "The ERP and the supplier's document really differ in the named value.",
     "Send the PI back with the remark, or correct it in the ERP."),
    ("SWITCH_OFF", r"switched OFF", "Automatic Pass / Send Back", "The automatic switch was turned off, so nothing more was done by itself.",
     "Nothing is wrong. Confirm the PIs by hand, or switch it on again."),
    ("STOPPED", r"Stopped|interrupted|Cancelled before", "Run", "The run was stopped before this was finished.", "Start the open PIs again. Finished ones are not repeated."),
    ("PAUSED", r"Paused by user", "Run", "Somebody pressed Pause, or the server could not be reached for some seconds.", "Press Resume to go on."),
    ("WORKER_CLOCK", r"clock of the automation PC", "Automation PC", "Its time or time zone is wrong, so no job is given to it.",
     "Set the time zone (UTC+06:00) Dhaka and the right time there."),
    ("WORKER_OFFLINE", r"automation PC (?:is offline|cannot be reached)|worker went offline", "Automation PC",
     "It is switched off, asleep, not signed in to Windows, or its network is down.",
     "Switch it on and sign in to Windows. The program starts by itself within a minute."),
    ("UPDATE_FAILED", r"not updated:", "Automation PC", "It could not take over the new version of the program and works on with the one before.",
     "Look at the message. If it stays, run Worker-Setup.cmd there as administrator."),
    ("SERVER_UNREACHABLE", r"server cannot be reached|paused until the server", "Connection to the server", "The automation PC could not reach the server.",
     "Usually over by itself. If not, check the network and the server."),
    ("SIGN_IN_FAILED", r"[Ss]ign-in failed|Too many wrong", "Sign-in", "The username or the password was wrong, or the account is disabled.",
     "Try again. The Super Admin can reset the password under Accounts."),
]
_FAULTS = [(code, re.compile(p, re.I if code not in ("STOPPED",) else 0), *rest) for code, p, *rest in _FAULTS]
CODES = [f[0] for f in _FAULTS] + ["PROGRAM_ERROR", "OTHER"]


def explain(message: str, error_type: str = "") -> dict:
    """{"code", "where", "why", "fix"} for a problem. An unknown one says so instead of guessing."""
    for code, look, where, why, fix in _FAULTS:
        if look.search(message or ""):
            return {"code": code, "where": where, "why": why, "fix": fix}
    if error_type:
        return {"code": "PROGRAM_ERROR", "where": "Program", "why": f"The program met something it was not prepared for ({error_type}).",
                "fix": "Try once more. If it comes back, give the reference of this entry to the developer; the details are kept with it."}
    return {"code": "OTHER", "where": "", "why": "", "fix": ""}
