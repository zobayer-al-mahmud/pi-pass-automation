"""Background, click-free capture of ERP PDFs over HTTP (no GUI, no window focus, no cursor).

The ERP "Preview" button opens an Oracle Reports servlet URL of the form

    http://<host>:<port>/reports/rwservlet?...&report=...GR_2351...&P_PI_NO=<id>&destype=cache

which returns the Preview PDF to a plain HTTP GET with no authentication (validated live on the ERP
host). Fetching PDFs this way needs no Forms window, no focus, and no mouse — so it runs fully in the
background while the user keeps using the machine, and it is robust to screen refresh / focus loss.
This replaces the per-PI desktop-automation loop (double-click row -> Preview -> save dialog -> ...)
for the Preview side, removing the bulk of the clicking the old flow required.

The exact query string is host-specific and is captured once from a live Preview (the Safari title IS
the URL) into settings ``erp.report_url_template`` (with ``{pi_id}`` where P_PI_NO goes). Everything
here is generic and unit-testable; only that template value and the id mapping are filled in live.

Pure-stdlib (urllib); import-safe on any OS.
"""
from __future__ import annotations

import os
import time
import urllib.request


def build_url(template: str, pi_id) -> str:
    """Substitute a PI's report id into the configured URL template. Supports ``{pi_id}`` and the
    ERP's own ``{P_PI_NO}`` placeholder. Raises if the template has no placeholder (misconfigured)."""
    pid = str(pi_id)
    if "{pi_id}" in template:
        return template.replace("{pi_id}", pid)
    if "{P_PI_NO}" in template:
        return template.replace("{P_PI_NO}", pid)
    raise ValueError("report_url_template has no {pi_id}/{P_PI_NO} placeholder")


def _default_opener(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "piauto/1.0"})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_pdf(url: str, dest: str, *, retries: int = 3, timeout: float = 30.0,
              backoff: float = 1.0, opener=None, sleep=time.sleep) -> dict:
    """GET ``url`` and save to ``dest`` only if the body is a real PDF. Retries transient failures
    and non-PDF responses (the Reports server sometimes returns an HTML error/"please wait" page
    under load) with linear backoff. Returns {"ok", "path"/"error", "bytes", "attempts"}.

    ``opener(url, timeout)`` is injectable so this is unit-testable without a live server; it must
    return an object with ``.read() -> bytes``.
    """
    opener = opener or _default_opener
    last = ""
    for attempt in range(1, retries + 2):
        try:
            resp = opener(url, timeout)
            data = resp.read()
            if data[:4] == b"%PDF" and len(data) > 2048 and b"%%EOF" not in data[-2048:]:
                last = f"the PDF was cut off after {len(data)} bytes"
            elif data[:4] == b"%PDF":
                os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
                with open(dest, "wb") as f:
                    f.write(data)
                return {"ok": True, "path": dest, "bytes": len(data), "attempts": attempt}
            else:
                last = f"response was not a PDF (starts {data[:16]!r})"
        except Exception as e:  # noqa: BLE001 - any network/HTTP error is retryable
            last = f"{type(e).__name__}: {e}"
        if attempt <= retries:
            sleep(backoff * attempt)
    return {"ok": False, "error": last, "attempts": retries + 1}


def capture_previews(items, template: str, save_dir: str, *, status_cb=None,
                     retries: int = 3, timeout: float = 30.0, opener=None, sleep=time.sleep) -> list:
    """Fetch the Preview PDF for each item over HTTP, fully in the background.

    ``items`` is an iterable of (capture_index, report_id) pairs — capture_index names the output
    file (pi{index}_erp.pdf, matching livecheck's pairing) and report_id is the PI's P_PI_NO. Returns
    a list of per-item result dicts. A failure on one PI never aborts the rest.
    """
    results = []
    for index, report_id in items:
        url = build_url(template, report_id)
        dest = os.path.join(save_dir, f"pi{index}_erp.pdf")
        r = fetch_pdf(url, dest, retries=retries, timeout=timeout, opener=opener, sleep=sleep)
        r["index"] = index
        r["report_id"] = report_id
        if status_cb:
            status_cb(index=index, report_id=report_id, ok=r["ok"],
                      message=("ERP Preview PDF downloaded" if r["ok"] else r.get("error", "failed")))
        results.append(r)
    return results


def fetch_attachment(url: str, dest: str, *, retries: int = 3, timeout: float = 30.0,
                     opener=None, sleep=time.sleep) -> dict:
    """Download a supplier attachment over HTTP when the ERP exposes a direct document URL
    (``erp.attachment_url_template``). The attachment keeps its native bytes (PDF/Excel/Word/image);
    the extension is sniffed afterwards by livecheck.sniff_ext. Returns the same shape as fetch_pdf,
    but accepts ANY content (not just PDF) since suppliers attach many formats."""
    opener = opener or _default_opener
    last = ""
    for attempt in range(1, retries + 2):
        try:
            resp = opener(url, timeout)
            data = resp.read()
            if data:
                os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
                with open(dest, "wb") as f:
                    f.write(data)
                return {"ok": True, "path": dest, "bytes": len(data), "attempts": attempt}
            last = "empty response"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        if attempt <= retries:
            sleep(1.0 * attempt)
    return {"ok": False, "error": last, "attempts": retries + 1}
