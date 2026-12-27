"""Fully headless capture — NO ERP GUI, mouse, or window focus.

For each selected PI number:
  1. resolve its internal ``P_PI_NO`` from Oracle (read-only, oradb).
  2. Preview: fetch the Oracle Reports PDF over HTTP (httpcapture, unchanged) -> ``<PI Number>.pdf``.
  3. Attachment: fetch by the discovered storage kind (blob | path | url) and save with its real,
     content-sniffed extension preserved, never overwriting -> ``<PI Number>.<ext>``.
  4. record the pair in the capture manifest so the existing cross-check pairs them.

Everything a GUI run produced (PI-Number naming, strict extension preservation, no-overwrite,
manifest pairing) is reused from capture.py; only the *source* of the files changes (DB + HTTP
instead of driving the Forms window). The attachment KIND is set after live discovery
(PIAUTO_ATT_KIND = blob | path | url), never assumed.
"""
from __future__ import annotations

import os

from . import httpcapture
from . import oradb
from . import resolver                 # DB-optional P_PI_NO resolution + persistent cache
from . import capture as _cap          # reuse _safe_name / _unique_path / _preserve_rename
from .. import capmanifest


def _noop(**_):
    pass


def _save_attachment(kind, pi_number, p_pi_no, meta_rows, save_dir, cb):
    """Fetch + save ONE PI's attachment per the discovered storage kind. Returns the saved path or
    None. Uses capture.py's byte-preserving, extension-sniffing, no-overwrite rename."""
    base = _cap._safe_name(pi_number)
    tmp = os.path.join(save_dir, f"__att_{_cap._safe_name(str(p_pi_no))}.download")
    try:
        if kind == "blob":
            data, _name = oradb.fetch_attachment_blob(p_pi_no)
            if not data:
                cb(stage="extract", ok=False, message=f"{base}: no attachment BLOB for this PI")
                return None
            with open(tmp, "wb") as f:
                f.write(data)
        elif kind == "path":
            if not meta_rows:
                cb(stage="extract", ok=False, message=f"{base}: no attachment row for this PI")
                return None
            src = str(meta_rows[0].get("doc") or "")
            if not src or not os.path.exists(src):
                cb(stage="extract", ok=False, message=f"{base}: attachment path not reachable: {src!r}")
                return None
            with open(src, "rb") as fin, open(tmp, "wb") as fout:
                fout.write(fin.read())
        elif kind == "url":
            if not meta_rows:
                cb(stage="extract", ok=False, message=f"{base}: no attachment ref for this PI")
                return None
            url = str(meta_rows[0].get("doc") or "")
            r = httpcapture.fetch_attachment(url, tmp)
            if not r.get("ok"):
                cb(stage="extract", ok=False, message=f"{base}: attachment download failed: {r.get('error')}")
                return None
        else:
            cb(stage="extract", ok=False, message=f"{base}: unknown attachment kind {kind!r} (set PIAUTO_ATT_KIND)")
            return None
    except Exception as e:  # noqa: BLE001
        cb(stage="extract", ok=False, message=f"{base}: attachment error: {type(e).__name__}: {e}")
        return None
    # byte-preserving rename to <PI Number>.<sniffed-ext>, no overwrite
    return _cap._preserve_rename(tmp, save_dir, base, cb, base)


def capture_pis_via_db(pi_numbers, save_dir, *, settings=None, status_cb=None):
    """Headless capture for the given PI numbers. Returns the list of saved pairs
    [{pi_number, p_pi_no, erp_pdf, att_pdf}]. No ERP window is touched."""
    cb = status_cb or _noop
    os.makedirs(save_dir, exist_ok=True)
    erp_cfg = ((settings or {}).get("erp", {}) or {})
    template = erp_cfg.get("report_url_template") or ""
    if not template:
        cb(stage="capture", ok=False, message="report_url_template not set (cannot fetch Preview)")
        return []
    att_kind = (os.environ.get("PIAUTO_ATT_KIND", "") or "").lower()

    res = resolver.resolve(list(pi_numbers), settings)
    mapping, unresolved = res["resolved"], res["unresolved"]
    for p in unresolved:
        cb(stage="fetch", ok=False,
           message=f"P_PI_NO unresolved for {p} (needs DB creds or a one-time ERP Forms lookup)")

    pairs = []
    for pi in pi_numbers:
        p_pi_no = mapping.get(str(pi))
        if p_pi_no is None:
            continue
        base = _cap._safe_name(str(pi))
        # 1) Preview over HTTP (no focus/mouse)
        erp_pdf = _cap._unique_path(save_dir, base, ".pdf")
        url = httpcapture.build_url(template, p_pi_no)
        pr = httpcapture.fetch_pdf(url, erp_pdf, retries=2)
        got_erp = bool(pr.get("ok"))
        if got_erp:
            cb(stage="parse", ok=True, message=f"Preview PDF fetched for {base} (P_PI_NO={p_pi_no})")
        else:
            cb(stage="parse", ok=False, message=f"{base}: Preview fetch failed: {pr.get('error')}")
        # 2) Attachment by discovered kind
        att_final = None
        if att_kind:
            meta = oradb.fetch_attachment_meta(p_pi_no) if att_kind in ("path", "url") else []
            att_final = _save_attachment(att_kind, str(pi), p_pi_no, meta, save_dir, cb)
        # 3) manifest + result
        capmanifest.upsert(save_dir, pi_id=str(pi), pi_number=str(pi),
                           preview=os.path.basename(erp_pdf) if got_erp else None,
                           attachment=os.path.basename(att_final) if att_final else None)
        if got_erp:
            pairs.append({"pi_number": str(pi), "p_pi_no": p_pi_no,
                          "erp_pdf": erp_pdf, "att_pdf": att_final})
            cb(stage="capture", ok=True, captured=len(pairs),
               message=f"Captured {base}" + ("" if att_final else " (attachment pending/none)"))
    return pairs
