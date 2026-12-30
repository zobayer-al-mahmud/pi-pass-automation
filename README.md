# Ananta P.I Pass Automation

Unattended bot that cross-checks each **submitted** Accessories/Fabric Proforma Invoice (PI) in the
ERP against its attached supplier invoice, **passes** the matches, and **sends back** the mismatches
with a short remark — once every 24 hours, no human input, one observer reads the run log.

> Full spec: [`Ananta_PI_Pass_Automation_Workflow.pdf`]. Architecture & decisions: [`PLAN.md`](PLAN.md).

---

## What's in this repo

| Path | What it is | Status |
|---|---|---|
| `piauto/` | The engine: extract → parse → normalize → **match** → decide → log → report | ✅ working, tested |
| `piauto/erp/fixture_driver.py` | Demo/test ERP source (JSON fixtures) | ✅ |
| `piauto/erp/desktop_driver.py` | Drives the live Java ERP client | 🧩 **scaffold — complete on the ERP host** |
| `config/checklist.yaml` | Mandatory criteria, the 9/13-field checklist + tolerances (edit without touching code) | ✅ |
| `tests/demo_data/` | 5 sample attachments + digitized ERP values, for the tests only (never committed) | ✅ |
| `tests/` | Unit + end-to-end tests (`python -m pytest tests -q`) | ✅ |

### Pass criteria (revised Dec-2026)
A PI is **PASSED when all seven criteria match**, verified in this order. Nothing else is checked:

1. **PI Number** 2. **Supplier Name** 3. **PI Date** 4. **Item Description** 5. **Total PI Amount**
6. **Discount / Charge** 7. **Charges Add Up** (6 and 7 since 28 Dec 2026, `piauto/match/charges.py`)

- **PI Number** has to be written the same way on both documents: a comma or dot after the number on only one of them is a
  mismatch. Any other punctuation that differs is a Manual Review. Only upper/lower case is left out. A comma that separates the number from the next word (`PI-222/26, 26/12/2026`) is not part
  of it. A supplier's own prefix of
  letters is accepted (`IDT/PI/ 211226-6520` for `211226-6520`) when the number behind it is exact. A difference in
  spaces only, or any difference in a scan, is a Manual Review.
- **Discount / Charge:** another amount or another discount rate is a mismatch. A charge that one document lists and the other
  has in its unit rate is the same money and is not counted twice. A discount only one side shows, although the money is
  the same, is a Manual Review.
- **Charges Add Up:** each document on its own: goods plus charge or minus discount is the total, the discount rate gives the
  discount, freight per unit gives the freight. If not, it is a Manual Review, also when both documents agree.
- **SEND BACK** only for a difference the document itself proves (`piauto/match/certain.py` for typed documents,
  `piauto/match/scancheck.py` for scans), with a remark naming the field and both values.
- **MANUAL REVIEW** also when another amount is asked for below the total ("Net Payable"), the total stands in another currency,
  the PI date cannot be read beside another date, figures are written as 1.234,56, or another company seems to have issued the PI.
- **MANUAL REVIEW** for everything that is missing, ambiguous or read with doubt. Such a PI is never passed or sent back
  by the bot.
- **Ignored:** quantity, unit, unit price, currency as a field of its own, HS code and the fabric specs
  (`check: false` in `config/checklist.yaml`). The report mentions them for information where the documents differ.
  The same figure in two currencies is not the same amount: that is a Manual Review.

### Reading the documents (27 Dec 2026)
- **Every row and figure** of the Preview and the attachment is extracted: item, quantity, unit, rate, amount, charge, totals.
  The rows have to add up to the printed total (`piauto/parse/complete.py`). Rows that one way of reading misses are taken from
  another (text, table, second PDF reader, further OCR readings) only when the figures prove them.
- **Nothing is skipped in silence.** What is not read or does not fit is an *open point* in the panel, the log and the report
  ("Extracted data"); a figure that is worked out is marked as calculated. Open points outside the criteria do not decide.
- **Before a typed PDF counts as a mismatch**, its page is also read as a picture. If the picture shows the ERP's value, or
  cannot confirm the difference, the PI goes to Manual Review.
- **Source evidence** of every mismatch and review is kept with the run (`evidence/`): both files unchanged with their
  checksums, and the row and place of every value. `extracted/` holds everything that was read.
- **Scans** get up to 8 readings, each prepared differently; the later ones only while there is doubt.

The numbered criteria appear in the HTML report and in the live log (`Criterion 3 — PI Date matched`).

### How the check works
Both the **ERP side** (the ERP's *Preview* PDF) and the **attachment side** (the supplier PI) are parsed
into the same normalized `PIDocument`, then compared field by field:

- **Identity guard:** the captured Preview must be the PI that was selected — a Preview that landed on
  another row is reported as an ERROR for that PI instead of being verified against this PI's attachment.
- **Header fields** are read from **labelled captions only**: the PI number comes from "PI No / Proforma
  Invoice No / Contract No", never from a bank A/C, BIN/VAT/TIN or the ERP's Entry No; the supplier is the
  PI's **issuer** (signature block, beneficiary line, letterhead), never the buyer (`own_company_names`);
  the PI date ignores delivery, validity and LC dates.
- **The ERP item table is read by column position** (`parse/erp_layout.py`), which is the only way to get
  the real Item Description — flat text glues the Buyer/Style/Qty columns onto it.
- **Item Description** is matched on the item **code** (RI-002, JB-024…), else on meaningful **words**,
  else — when the supplier splits an ERP line across work-orders — by **quantity + rate + amount**
  identity, which the report states on the row (`descriptions.accept_numeric_identity`).
- **The total stated in words** ("USD One Thousand Two Hundred Fifteen & Eighty One Cents") confirms which
  money value on the page is the PI total.

- **Robust anchors:** PI number, PI date, supplier, UOM, **total quantity**, **grand total**, discount/charge.
- **Line items:** matched on **(quantity, unit-rate, amount)** values — not row order or description text,
  because suppliers itemize per work-order while the ERP aggregates by item category. Rate units
  (per pc / 100 / 1000 / cone) are normalized to per-unit.
- **Tolerances (spec §4):** amount diff 0.01–0.09 USD and quantity diff 1–2 units count as a match.
- A PI **passes only when every applicable field matches**; anything unreadable counts as a mismatch.

---

## Quick start

```powershell
pip install -r requirements.txt
```

Run the bot over the bundled samples (dry-run — decides + logs + report, no ERP writes):

```powershell
python -m piauto run --fixtures tests/demo_data --report demo_report.html --log demo_run.jsonl
```

Expected: **4 PASS, 1 SENT BACK** (`2400116919` has an extra USD 5.00 charge keyed in the ERP).
Open `demo_report.html` for the observer view; `demo_run.jsonl` is the machine log. Never write them into `logs/`: that is the live record.

Check one attachment against one ERP record:

```powershell
python -m piauto check --erp erp.json --attachment "supplier_pi.pdf" --type accessories
```

Inspect what the parser reads from any PI file:

```powershell
python -m piauto parse "supplier_pi.pdf"
```

Run the tests:

```powershell
python -m pytest -q
```

---

## Superadmin panel (local web server)

A password-gated web UI to run the bot and configure everything — checklist fields, tolerances,
supplier profiles, the PI register, and runtime/ERP settings.

First time only: copy `config/settings.example.yaml` to `config/settings.yaml` and fill in your ERP address and user.
The real settings, `.env`, run records and supplier documents are never committed (see `.gitignore`).

```powershell
python -m piauto.web
```

Then open **http://127.0.0.1:8750** — default login **admin / admin** (change it under *Accounts* on
first sign-in). Host/port are overridable: `python -m piauto.web --host 0.0.0.0 --port 8750`.

| Panel section | What it controls | Backing file |
|---|---|---|
| Dashboard | Run the bot (dry-run toggle), see per-PI results with field breakdown | — |
| Report | The latest observer report | `logs/report.html` |
| Checklist & tolerances | Fields per type, amount/qty/rate/date tolerances, UOMs, fuzzy thresholds | `config/checklist.yaml` |
| Supplier profiles | Detection regex + rate basis (per pc/100/1000/cone) | `config/suppliers.yaml` |
| PI Register | The PIs to process (ERP values + attachment paths) | `data/fixtures/register.json` |
| Settings | Submitted-By filter, dry-run default, ERP driver, bot users | `config/settings.yaml` |
| Accounts | Admin accounts, your own password, record of account changes | `config/admin.yaml` |

Notes: the panel runs the **fixture** driver; switching the ERP driver to `desktop` requires the
completed `DesktopERPDriver` on the ERP host. The dev server is for the internal/LAN network — put it
behind a real WSGI server (waitress/gunicorn) and HTTPS if exposed more widely. `config/admin.yaml`
holds the salted password hashes and the session key — it is git-ignored, and so are its backups.

*Light mode / Dark mode* at the bottom of the menu (and on the sign-in page) switches the colours; each browser remembers its choice.

**Production mode** (environment variable `PIAUTO_PRODUCTION=1`): the demo register, the fixture driver and simulated runs are
refused and hidden, and the first password has to be changed at sign-in. In every mode the panel refuses changes that come from
another site, and stops sign-in attempts for 5 minutes after 10 wrong passwords from one address.

### Production: the service and the address on the LAN

The app needs a signed-in Windows desktop with the ERP (Safari, Java, Word), so the work is done on Windows PCs. The **central panel**
is on a Linux server on the LAN, which is always on: it signs users in and passes their requests on to their own PC. It has no ERP, no
PI, no document and no setting; those stay on the PCs. A PC that is off takes only its own workspace offline.

- **On the server:** `~/piauto/central`, a service of one user (`systemctl --user status piauto-central`, `deploy/server/piauto-central.service`),
  on 127.0.0.1:8751 behind nginx. `PIAUTO_HUB=1` makes it the central panel. The accounts are there: `config/admin.yaml`; back that up.
- **After every change of the program:** `python deploy/station/build.py --server http://<server>:8750`, `python deploy/server/push.py`,
  see *Updates* below. When the new program does not answer, `push.py` puts the one before back.
- **The first time:** `push.py --lib <folder with the wheels> --no-start`, copy `config/admin.yaml` to the server,
  `loginctl enable-linger` and `systemctl --user enable --now piauto-central` there; then connect the PC of the Super Admin like any other.
- **Without the server's central panel** (as before 30 Dec 2026): stop it there, take `config/station.yaml` on the Super Admin's PC away and
  run `deploy\autostart.ps1`. The PC is then the central panel again and gives nginx its address through an SSH connection (`config/service.yaml`).

- `piauto/service.py` keeps the program on a PC running (production mode, waitress, this PC only) with its connection, and starts again
  whatever ends. The service itself is a scheduled task of the user (`deploy/autostart.ps1`): it runs while the user is signed in, and
  Windows starts it again within a minute, whatever ended it. Stop it with `deploy\autostart.ps1 -Remove` (`--stop` alone lasts a minute);
  its record is `logs/service.log`.
- `config/service.yaml` (from `config/service.example.yaml`, never committed) names the server. Sign-in is by SSH key only.
- On the server, once: `sudo bash install.sh [port] [address]` from `deploy/` (port 8750 unless another is given). It adds one nginx site
  on that port and opens it for private networks, and for one more address if users come through a router; the other applications on the server are not touched.
  `sudo bash uninstall.sh [port]` takes it away again. The panel is then at `http://<server>:8750`.
- The address is plain HTTP: passwords and documents cross the LAN unencrypted.
- When a PC is off, asleep or nobody is signed in, its workspace says that the PC is not connected; the others go on. While the service
  runs, the PC does not go to sleep by itself. Keep it plugged in with the lid open: a closed lid still puts it to sleep.

### Workspaces on the server, one worker for all

Users only sign in, from any PC of the office LAN. Every account has a folder on the server, `~/piauto/central/workspaces/<account>`, with
its own settings, switch, PI list, queue, runs, reports, documents and ERP action log. The ERP work is done by one always-on Windows PC,
the **worker**. Runs of all accounts wait in one queue and are done one after the other.

- **Server:** `piauto/web/spaces.py` starts one inner panel per workspace (this program with `PIAUTO_HOME`, `PIAUTO_REMOTE=1`) and hands out
  jobs. A job is only handed out while the ERP on the worker is signed in as the ERP user of that account (*Settings*).
- **Worker:** `piauto/agent.py`, started by `piauto.service` when `config/worker.yaml` exists. It asks for a job, gets the files of that workspace
  (`piauto/sync.py`), runs the usual `piauto.worker` in `accounts/<name>` and sends every event, report and document back within about a second.
- **When something ends:** the server's queue survives a restart. The agent takes a run up again after its own restart. Without the server for
  8 seconds the run pauses, and goes on by itself when the server is back. A job that was started is never started a second time.
- **Pass and Send Back** are refused while the worker is offline, and dropped when they were not started within 15 minutes.
- **Updates:** `python deploy/server/push.py` waits until the run in progress has ended, updates the server, and the worker fetches the new
  program from there by itself. It is used only when it is signed for this worker and can be loaded there. A worker with a wrong clock or
  an older program gets no jobs; the panel says why.
- **Setup of the worker, once:** unpack the setup file there, open `Worker-Setup.cmd`, enter the code from *Accounts >
  Connect a PC*. Workspaces that were on that PC are copied to the server and compared (`piauto/move_in.py`); the switch is OFF after that.
- **Backup:** `~/piauto/central/config` and `~/piauto/central/workspaces`.

An account without a folder on the server still works as described next.

### One workspace per account, on the account's own PC

The Super Admin's workspace is on the Super Admin's PC, in the project folder. Every Admin has a complete copy of the program on the PC where that person uses
the ERP, with its own settings, rules, PI list, runs, reports, documents, ERP action log, switch and ERP window. Nothing of it is shared.

- **Setup:** the Admin signs in to the central panel, downloads the setup file, runs `Setup.cmd` on the PC with the ERP and enters the code
  shown in the panel (once, 30 minutes). It needs no administrator rights and nothing installed; it goes to
  `%LOCALAPPDATA%\PI Pass Automation\<account>` and starts at Windows sign-in. An update is the same setup again; data and settings stay.
- **How it works:** `piauto/station.py` on that PC asks the central panel for its user's requests, so no port is opened there. The central
  panel signs in and decides who may see what (`own_workspace` in `piauto/web/server.py`); only routes named in `CENTRAL` are answered
  there for an Admin. The panel on the PC answers only its own station, by a secret that is new at every start.
- **VNC:** install it as the Windows user who is on the screen in VNC. The program works only the desktop of its own Windows session. It
  says so, and waits, when that session is not on the screen, the desktop is locked, or the ERP is open in another user's session.
  *Check this PC* on *PI Register & Live* looks at all that. One Windows session is worked by one account at a time.
- **Screen of every automation PC:** a display scaling of **100%** or **125%** (Settings > System > Display). The positions in the ERP were
  measured with 125% and are converted for 100% (`piauto/erp/view.py`); with another scaling the program says so and clicks nothing.
- **The Super Admin looks in:** *Workspace* in the menu, view only, except *Stop*. What another PC sends is shown as text only, never run.
- **Making the setup file:** `python deploy/station/build.py --server http://<server>:8750`, after every change of the program. It writes
  `dist/PI-Pass-Automation-setup.zip` (never committed); it holds no account, password, employee number or data.
- The data of an Admin is on the Admin's PC only: back up `%LOCALAPPDATA%\PI Pass Automation` there.

### Finding out what went wrong

*Diagnostics* in the panel searches all records: runs, ERP actions, program errors, sign-ins, changes by users and the state of the automation PC, by
PI, user, day, status and kind of problem. Every problem is one entry with where it happened, why, and what to do. An Admin sees the own account,
the Super Admin all, with the error traces.

For a developer or Claude, on the server (one SSH call, reads only):

    cd ~/piauto/central && PYTHONPATH=.:lib python3 -m piauto.diagnostics --problems --since 1d
    ... --pi MT2304442          ... --code SAVE_NOT_CONFIRMED --json          ... --kind application --trace          ... <reference>

- **Records** (never changed, kept for good): `logs/executions/<run>/events.jsonl` and `logs/actions.jsonl` of a workspace, `logs/accounts.jsonl`, and
  `logs/journal/<application|authentication|activity|worker>-<yyyymm>.jsonl` (`piauto/journal.py`). `logs/diagnostics.db` is only an index and can be deleted.
- **A new kind of problem:** add it to `piauto/faults.py` with its cause and solution once it is understood.
- **Secrets** are taken out before anything is written (`journal.scrub`, `journal.clean`). A name that is no account is not kept either.

### Accounts and roles

There is one Super Admin, the first account. Only the Super Admin creates, approves, resets, disables and deletes accounts. All others are
Admins, linked to the Super Admin; they can change their own password and ask for another account, which exists once it is approved. The
rules are enforced in `piauto/web/accounts.py`, whatever the page shows.

- A new or reset password works once: the person has to choose their own before anything else opens.
- Usernames are unique, whatever the upper/lower case. The Super Admin account cannot be disabled or deleted.
- Disabling, deleting or resetting an account ends its open sessions at once. A changed own password ends the other
  sessions of that account.
- Account changes are recorded in `logs/accounts.jsonl` (who, what, when; never a password). Runs and ERP actions record
  the account that started them.
- A `config/admin.yaml` with one account (before 28 Dec 2026) keeps working. The first account change rewrites it and keeps
  the old file as `config/admin.yaml.<date>.bak`. A panel older than that cannot read the new file; put the backup back first.

### Every Preview and attachment is stored

Right after the download, the worker stores both documents of every PI unchanged in `storage/documents.db` (SQLite, never committed,
`piauto/filestore.py`), linked to the PI number, the run and the check; a retry adds its own. They are kept for good and open from
the PI's details and from *Reports*, for signed-in users only. `GET /api/documents?pi_number=...` lists all documents of a PI.
Include `storage/` in the backup of the PC. All comparing is done by the worker on the backend; the page only shows its results.

### The working copies are deleted after 7 days

The panel deletes ERP Previews and supplier attachments in `logs/erp_capture` once they are 7 days old: when it starts and
then every hour, never during a run (`piauto/documents.py`, `KEEP_DAYS`). `logs/documents_deleted.jsonl` lists what was
deleted. Results, reports, extracted values, the PI Register lists and the evidence and scans kept with each run stay. To act on
an older PI, check it again; that downloads its documents anew. The stored documents above are not affected.

---

### Automatic Pass / Send Back, session protection and retries

- **Switch ON:** right after its check, a PASS becomes *PI Verified By Team ERP* (no remarks) and a MISMATCH becomes
  *PI Send Back To Merchant* with the remark for that PI. Manual Review and uncertain results are never acted on.
  **Switch OFF:** the bot does nothing in the ERP by itself, in no run, retry or rerun, and tries nothing a second time.
  PIs are checked as usual and the recommended action is shown. *Execute PI Actions* carries out only the PIs that a person
  confirms, once. The worker checks the switch itself, right up to Save; a missing or unreadable setting means OFF.
  The state is shown on every page, and every change and action is on record (`logs/actions.jsonl`).
- **Manual Review** is the third choice beside Pass and Send Back in *Execute PI Actions*, for one PI or several, with a reason.
  It is recorded in the ERP action log (who, when, why) and changes nothing in the ERP. From then on the PI is neither passed nor
  sent back, by the bot or by hand and also after a new check, until somebody presses *Lift*.
- **A PI that was passed is finished.** Once the PI Register has confirmed the pass, the PI is `PASSED`: it leaves the selection list
  (*Show*, or a search, still finds it, without a tick box) and is not checked, passed, sent back or set to Manual Review again, also
  after a refresh, a new fetch or an import. The panel refuses it and the worker leaves it out of every job. The record is the ERP
  action log, `logs/actions.jsonl`: keep it. Its results, reports and stored documents stay. A pass that was not confirmed does not
  count: the PI shows *Check in ERP* and *Retry action* asks the register.
- **An action counts as done only when the PI Register says so.** When Save was pressed but not confirmed, a retry
  first asks the register whether the PI is still waiting there.
- **Lost ERP session** (Log On screen, session or network error, closed window): the whole run pauses; finished results
  and the waiting PIs are kept. *Resume* goes on only when the ERP is signed in and shows the PI Register.
- **Retries:** a check that failed, and an action that failed, are each tried once more after all the PIs of the run.
  Both can also be retried by hand in *Per-PI status*.
- Nothing starts by itself: every run is started by a person in the panel. Runs that were still waiting when the PC or the
  program stopped are closed as interrupted, not run later. A run that was cut off is closed the same way and can be followed up.
- **Switching OFF works at once:** also during a pause, while the ERP waits for the login, and up to the moment before Save.
- **A run keeps the PI numbers that were selected.** Importing or fetching a new register list while it waits, or a *Rerun* of an
  older run, never changes which PIs are checked.
- **Before Save, every digit of the remark is compared** with what the ERP shows. After a new login, a PI missing from the
  register counts as done only when the register shows the *PI Submitted* list.
- An older result is not used for an action once a newer check of that PI has failed.

Code: `piauto/erpactions.py` (who gets what, when), `piauto/actions.py` (the rules and the record),
`piauto/erp/approve.py` (the clicks), `piauto/control.py` and `piauto/erp/capture.py` (pause and session).

---

## Going live on the ERP (next step)

The matching brain is done and verified. To run end-to-end against the real ERP, complete
`piauto/erp/desktop_driver.py` on the ERP machine — it has a step-by-step checklist. In short:

1. Attach to the Java ERP window (pywinauto), log in with one of the 3 bot passes.
2. Open the PI Register, filter by **Submitted By**, read the rows.
3. Per PI: click **Preview** → save PDF → `parse_pi_file(pdf, source="erp")`; click **Attachment** → save file.
4. `compare(...)` → **Passed>>** or type the remark and send back.

Keep `dry_run=True` until the Pass / Send-back controls are verified on-site. Install Tesseract
(+poppler) on that host so scanned/photographed attachments go through OCR.

### Unattended login (no one types the password)

The bot logs itself in — the password is read from a **secure store**, never typed by a human at
run time and never kept in the repo. One-time setup on the ERP host:

```powershell
pip install keyring pywinauto pyautogui
python -m piauto.erp.setup_credentials      # prompts once; saves to Windows Credential Manager
```

Then set the bot user in `config/settings.yaml` (`erp.users: ["<erp user>", ...]`) and switch
`erp_driver` to `desktop`. At run time `DesktopERPDriver.login()` focuses the Pridesys Forms
window and keys in the username + the stored password automatically. Alternatively, supply
`PIAUTO_ERP_USER_1` / `PIAUTO_ERP_PW_1` as environment variables.

> Note on this assistant: Claude will **not** type a live login password itself in an interactive
> session — that's a safety rule. The *deployed bot* handling its own login from a secure store is
> the supported, unattended path and is fully built here.

**Open points to confirm with the business:** the exact send-back control + remark field, and how
block-raised PIs (outside the two checklists) should be handled (spec §5).
