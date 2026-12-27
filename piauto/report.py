"""Self-contained HTML run report for the observer (no external assets, light/dark aware).

Includes the mathematical-validation detail per PI (formula, source values, computed vs stated,
tolerance, verdict) and a "Save as PDF" control that uses the browser's print-to-PDF — so the
superadmin report exports to PDF with no server-side dependency.
"""
from __future__ import annotations

import html
import re
from datetime import datetime


def _chip(result: str) -> str:
    color = {"PASS": "#15803d", "SEND_BACK": "#b45309", "REVIEW": "#6d28d9", "ERROR": "#b91c1c"}.get(result, "#475569")
    bg = {"PASS": "#dcfce7", "SEND_BACK": "#fef3c7", "REVIEW": "#ede9fe", "ERROR": "#fee2e2"}.get(result, "#e2e8f0")
    label = {"PASS": "PASS", "SEND_BACK": "SENT BACK", "REVIEW": "MANUAL REVIEW", "ERROR": "ERROR"}.get(result, result)
    return (f'<span style="background:{bg};color:{color};padding:2px 10px;border-radius:999px;'
            f'font-size:12px;font-weight:600;white-space:nowrap">{label}</span>')


# status -> (symbol, text colour) for a math check
_MSTAT = {"pass": ("✓", "#15803d"), "fail": ("✗", "#b91c1c"), "manual": ("⚠", "#b45309")}
_OPLABEL = {"multiply": "Qty×Rate", "sum": "Σ sum", "average": "average",
            "weighted_average": "wtd avg", "direct": "compare", "percentage": "percent",
            "precision": "rounding"}


def _math_table(math) -> str:
    """Render the mathematical-validation checks for one PI."""
    if math is None or not math.checks:
        return ""
    s = math.summary()
    bits = []
    if s["pass"]:
        bits.append(f'<span style="color:#15803d">✓ {s["pass"]} reconciled</span>')
    if s["fail"]:
        bits.append(f'<span style="color:#b91c1c">✗ {s["fail"]} discrepancy</span>')
    if s["manual"]:
        bits.append(f'<span style="color:#b45309">⚠ {s["manual"]} needs review</span>')
    head = " · ".join(bits)

    rows = []
    for c in math.checks:
        sym, col = _MSTAT.get(c.status, ("•", "#475569"))
        comp = html.escape(_fmt(c.computed)) if c.computed is not None else "—"
        stat = html.escape(_fmt(c.stated)) if c.stated is not None else "—"
        tol = html.escape(_fmt(c.tolerance)) if c.tolerance is not None else "—"
        op = _OPLABEL.get(c.operation, c.operation)
        note = f'<div class="mnote">{html.escape(c.note)}</div>' if c.note else ""
        rows.append(
            f'<tr><td style="color:{col};font-weight:700;text-align:center">{sym}</td>'
            f'<td><b>{html.escape(c.label)}</b> <span class="op">{html.escape(op)}</span></td>'
            f'<td class="mono">{html.escape(c.formula)}</td>'
            f'<td class="num">{comp}</td><td class="num">{stat}</td><td class="num">{tol}</td></tr>'
            + (f'<tr class="mnoterow"><td></td><td colspan="5">{note}</td></tr>' if note else ""))

    return (f'<div class="mathwrap"><div class="mathhdr">Mathematical validation '
            f'<span class="msum">{head}</span></div>'
            '<table class="math"><thead><tr><th></th><th>Validation</th><th>Formula</th>'
            '<th class="num">Computed</th><th class="num">Stated</th><th class="num">Tol.</th>'
            '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')


_ROWS = re.compile(r'<table class="main">.*?<tbody>(.*)</tbody></table>\s*</div></body></html>\s*$', re.S)


def combine_reports(pages: list, title: str, note: str = "") -> str:
    """One run report from the individual reports of its PIs: ``pages`` is [(result, html), ...].
    Used after a retry, when only the PI that was checked again has fresh results in memory."""
    counts, rows = {"PASS": 0, "SEND_BACK": 0, "REVIEW": 0, "ERROR": 0}, []
    for result, page in pages:
        counts[result] = counts.get(result, 0) + 1
        m = _ROWS.search(page)
        if not m:
            raise ValueError("an individual report has an unknown layout")
        rows.append(m.group(1))
    return _page(rows, counts, len(pages), title, note)


def build_report(results: list, title: str = "P.I Pass Automation — Run Report") -> str:
    counts = {"PASS": 0, "SEND_BACK": 0, "REVIEW": 0, "ERROR": 0}
    for r in results:
        counts[r["result"]] = counts.get(r["result"], 0) + 1
    total = len(results)

    rows = []
    for r in results:
        mr = r.get("match")
        detail = ""
        if mr is not None:
            items = []
            crit = 0
            for fr in mr.field_results:
                if not fr.checked and not getattr(fr, "mandatory", False):
                    # informational row (e.g. an HS code only one side states)
                    ev = html.escape(_fmt(fr.erp_value)); av = html.escape(_fmt(fr.att_value))
                    items.append(
                        f'<tr style="opacity:.65"><td>–</td><td>{html.escape(fr.label)} '
                        f'<span class="op">info</span></td><td>{ev}</td><td>{av}</td>'
                        f'<td>{html.escape(fr.note or "not applicable")}</td></tr>')
                    continue
                mandatory = getattr(fr, "mandatory", False)
                if mandatory:
                    crit += 1
                mark = "✓" if fr.matched else "?" if fr.unclear else "✗"
                mcol = "#15803d" if fr.matched else "#6d28d9" if fr.unclear else "#b91c1c"
                ev = html.escape(_fmt(fr.erp_value)); av = html.escape(_fmt(fr.att_value))
                label = html.escape(fr.label)
                if mandatory:
                    label = (f'<b>{crit}. {label}</b> <span class="op">must match</span>')
                items.append(
                    f'<tr><td style="color:{mcol};font-weight:700">{mark}</td>'
                    f'<td>{label}</td><td>{ev}</td><td>{av}</td>'
                    f'<td>{html.escape(fr.note or "")}</td></tr>')
            detail = ('<table class="fields"><thead><tr><th></th><th>Field</th>'
                      '<th>ERP</th><th>Supplier PI</th><th>Note</th></tr></thead><tbody>'
                      + "".join(items) + "</tbody></table>")
            detail += _math_table(getattr(mr, "math", None))
            detail += _extracted(r.get("erp"), r.get("att"))
        remark = html.escape(r.get("remark", "") or r.get("error", ""))
        rows.append(
            f'<tr class="pi"><td class="mono">{html.escape(r["pi_number"])}</td>'
            f'<td>{html.escape(r["pi_type"])}</td><td>{_chip(r["result"])}</td>'
            f'<td class="remark">{remark}</td></tr>'
            f'<tr class="det"><td></td><td colspan="3">{detail}</td></tr>')
    return _page(rows, counts, total, title)


def _extracted(erp, att) -> str:
    """Everything read from both documents, row by row, and by name what was not."""
    from .parse import complete
    out = []
    num = lambda v, d=2: "" if v is None else f"{v:,.{d}f}".rstrip("0").rstrip(".") if d > 2 else f"{v:,.2f}"
    for name, doc in (("ERP Preview", erp), ("Supplier attachment", att)):
        if doc is None:
            continue
        x = complete.record(doc)
        cell = lambda v: f"<td>{html.escape(str(v))}</td>" if v not in (None, "") else '<td class="gap">not read</td>'
        rows = "".join(
            f"<tr><td>{i}</td>{cell(l['item'][:160])}{cell(num(l['quantity'], 4))}{cell(l['unit'])}{cell(num(l['rate'], 6))}{cell(num(l['amount']))}</tr>"
            + "".join(f"<tr class='part'><td></td><td>part of row {i}</td><td>{num(q, 4)}</td><td>{html.escape(l['unit'])}</td>"
                      f"<td>{num(r, 6)}</td><td>{num(a)}</td></tr>" for q, r, a in l["parts"]) for i, l in enumerate(x["rows"], 1))
        gaps = "".join(f"<li>{html.escape(g[:1].upper() + g[1:])}</li>" for g in x["gaps"])
        more = f"<p>Calculated, not printed: {html.escape('; '.join(x['computed']))}.</p>" if x["computed"] else ""
        out.append(
            f'<h4>{name}: {len(x["rows"])} row(s)</h4><table class="fields"><thead><tr><th>#</th><th>Item</th><th>Quantity</th><th>Unit</th>'
            f'<th>Unit rate</th><th>Amount</th></tr></thead><tbody>{rows}<tr><td></td><td><b>Charge / discount</b></td><td></td><td></td><td></td>'
            f'<td>{num(x["charge"])}</td></tr><tr><td></td><td><b>Total</b></td>{cell(num(x["total_quantity"], 4))}<td></td><td></td>'
            f'{cell(num(x["total_amount"]))}</tr></tbody></table>' + (f'<ul class="gap">{gaps}</ul>' if gaps else "") + more)
    return f'<details class="data"><summary>Extracted data, for information</summary>{"".join(out)}</details>' if out else ""


def _page(rows, counts, total, title, note="") -> str:
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font-family: -apple-system, Segoe UI, Roboto, system-ui, sans-serif; margin:0;
         background:#f8fafc; color:#0f172a; }}
  @media (prefers-color-scheme: dark) {{ body {{ background:#0b1220; color:#e2e8f0; }}
    header, .card, table.main {{ background:#111827 !important; }}
    td, th {{ border-color:#1f2937 !important; }} .remark {{ color:#fca5a5 !important; }}
    .mathwrap {{ background:rgba(148,163,184,.08) !important; }} }}
  header {{ background:#fff; padding:20px 28px; border-bottom:1px solid #e2e8f0; }}
  h1 {{ font-size:18px; margin:0 0 4px; }} .sub {{ color:#64748b; font-size:13px; }}
  .wrap {{ max-width:1080px; margin:20px auto; padding:0 16px; }}
  .cards {{ display:flex; gap:12px; margin-bottom:18px; flex-wrap:wrap; }}
  .card {{ background:#fff; border:1px solid #e2e8f0; border-radius:12px; padding:14px 18px; min-width:120px; }}
  .card .n {{ font-size:28px; font-weight:700; }} .card .l {{ font-size:12px; color:#64748b; }}
  table.main {{ width:100%; border-collapse:collapse; background:#fff; border-radius:12px; overflow:hidden;
                border:1px solid #e2e8f0; }}
  table.main th {{ text-align:left; font-size:12px; color:#64748b; padding:10px 12px; border-bottom:1px solid #e2e8f0; }}
  tr.pi td {{ padding:12px; border-bottom:1px solid #f1f5f9; vertical-align:top; }}
  tr.det td {{ padding:0 12px 10px 12px; }}
  .mono {{ font-family: ui-monospace, Menlo, Consolas, monospace; font-size:13px; }}
  .remark {{ color:#b91c1c; font-size:13px; }}
  table.fields {{ width:100%; border-collapse:collapse; font-size:12px; margin-top:4px;
                  background:rgba(148,163,184,.08); border-radius:8px; }}
  table.fields th {{ text-align:left; color:#64748b; padding:4px 8px; font-weight:600; }}
  table.fields td {{ padding:3px 8px; }}
  details.data {{ margin:8px 0 2px; font-size:12px; }} details.data summary {{ cursor:pointer; font-weight:700; color:#334155; }}
  details.data h4 {{ margin:10px 0 2px; font-size:12px; }} .gap {{ color:#b45309; }} tr.part td {{ opacity:.7; }}
  /* math-validation block */
  .mathwrap {{ margin:8px 0 2px; padding:8px 10px; background:rgba(148,163,184,.10); border-radius:8px; }}
  .mathhdr {{ font-size:12px; font-weight:700; color:#334155; margin-bottom:4px; }}
  .mathhdr .msum {{ font-weight:600; margin-left:8px; }}
  table.math {{ width:100%; border-collapse:collapse; font-size:12px; }}
  table.math th {{ text-align:left; color:#64748b; padding:4px 8px; font-weight:600; border-bottom:1px solid rgba(148,163,184,.3); }}
  table.math td {{ padding:4px 8px; vertical-align:top; }}
  table.math td.num, table.math th.num {{ text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }}
  table.math .op {{ font-size:10px; color:#64748b; background:rgba(148,163,184,.18); padding:1px 6px;
                    border-radius:999px; margin-left:4px; white-space:nowrap; }}
  table.math .mnote {{ color:#64748b; font-size:11px; padding:0 0 4px 2px; }}
  table.math tr.mnoterow td {{ padding-top:0; }}
  /* floating PDF export control */
  .pdfbtn {{ position:fixed; top:16px; right:18px; z-index:50; background:#2563eb; color:#fff;
             border:0; border-radius:9px; padding:9px 16px; font-size:13px; font-weight:600;
             cursor:pointer; box-shadow:0 6px 18px rgba(0,0,0,.18); }}
  .pdfbtn:hover {{ filter:brightness(1.08); }}
  @media print {{
    .noprint {{ display:none !important; }}
    body {{ background:#fff !important; color:#000 !important; }}
    header, .card, table.main, .wrap {{ background:#fff !important; }}
    .mathwrap, table.fields {{ background:#f5f6f8 !important; }}
    tr.pi, tr.det, .mathwrap, table.math tr {{ break-inside:avoid; }}
    .wrap {{ max-width:none; margin:0; }}
    a[href]:after {{ content:""; }}
  }}
</style></head><body>
<button class="pdfbtn noprint" onclick="window.print()" title="Export this report to PDF">⤓ Save as PDF</button>
<header><h1>{html.escape(title)}</h1>
  <div class="sub">Generated {datetime.now().strftime('%d %b %Y %H:%M')} · {total} PI(s) processed ·{f" {html.escape(note)} ·" if note else ""}
  observer review only — the bot does not wait for approval ·
  <span class="noprint">use <b>Save as PDF</b> (top-right) to export</span></div></header>
<div class="wrap">
  <div class="cards">
    <div class="card"><div class="n" style="color:#15803d">{counts['PASS']}</div><div class="l">Passed</div></div>
    <div class="card"><div class="n" style="color:#b45309">{counts['SEND_BACK']}</div><div class="l">Sent back</div></div>
    <div class="card"><div class="n" style="color:#6d28d9">{counts['REVIEW']}</div><div class="l">Manual review</div></div>
    <div class="card"><div class="n" style="color:#b91c1c">{counts['ERROR']}</div><div class="l">Errors</div></div>
    <div class="card"><div class="n">{total}</div><div class="l">Total</div></div>
  </div>
  <table class="main"><thead><tr><th>PI Number</th><th>Type</th><th>Result</th><th>Remark</th></tr></thead>
  <tbody>{''.join(rows)}</tbody></table>
</div></body></html>"""


def _fmt(v):
    if v is None:
        return "(blank)"
    if isinstance(v, float):
        s = f"{v:.4f}".rstrip("0").rstrip(".")
        return s or "0"
    if isinstance(v, (list, tuple)):
        return ", ".join(str(x) for x in v) if v else "(none)"
    return str(v)


_STATE = {"match": ("Matches the ERP", "#15803d", "#dcfce7"), "mismatch": ("Different, proven", "#b45309", "#fef3c7"),
          "unclear": ("Not certain", "#6d28d9", "#ede9fe"), "note": ("Different, note only", "#475569", "#e2e8f0")}


def scan_page(rec: dict, link) -> str:
    """The record of one scanned attachment for the person who reviews it. ``link(name)`` is the address
    of a file in the same folder."""
    e = lambda v: html.escape(str(v if v is not None else ""))
    rows = []
    order = {"mismatch": 0, "unclear": 1, "note": 2, "match": 3}
    for f in sorted(rec["fields"], key=lambda f: order[f["state"]]):
        word, col, bg = _STATE[f["state"]]
        seen = [f"as in the ERP: {f['agree_with_erp']}x"] if f["agree_with_erp"] else []
        seen += [f"{o['value']}: {o['times']}x" for o in f["others"]]
        seen += [f"not readable: {f['unread']}x"] if f["unread"] else []
        big = "; ".join(f"{x['read']} {x['times']}x ({x['confidence']:.0f}%)" for x in f["enlarged"])
        rows.append(f'<tr><td><b>{e(f["label"])}</b></td><td><span class="chip" style="color:{col};background:{bg}">{word}</span></td>'
                    f'<td>{e(f["erp"])}</td><td>{e("; ".join(seen))}</td><td class="n">{f["confidence"]:.0f}%</td>'
                    f'<td>{e(big)}</td></tr>')
    reads = "".join(f'<li><a href="{e(link(n))}" target="_blank">{e(r["name"])}</a>'
                    f'{"" if r["confidence"] is None else f" ({r["confidence"]:.0f}% average confidence)"}</li>'
                    for r, n in zip([r for r in rec["readings"] if r["confidence"] is not None], rec["reading_files"]))
    cuts = "".join(f'<figure><img src="{e(link(c["file"]))}" alt="{e(c["word"])}"><figcaption>Page {c["page"]}: read as '
                   f'{e(" / ".join(dict.fromkeys(t or "nothing" for t, _ in c["read"])))}</figcaption></figure>'
                   for c in rec["enlarged"])
    original = link(rec["original"])
    frame = (f'<iframe src="{e(original)}" title="Original scan"></iframe>' if rec["original"].endswith(".pdf") else
             f'<img class="page" src="{e(original)}" alt="Original scan">' if rec["original"].endswith((".png", ".jpg", ".jpeg"))
             else "<p>This file type opens in its own program.</p>")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Scan check {e(rec["pi_number"])}</title><style>
 body {{ font-family:-apple-system,Segoe UI,Roboto,system-ui,sans-serif; margin:0; background:#f8fafc; color:#0f172a; }}
 main {{ max-width:1200px; margin:0 auto; padding:24px 20px; }} h1 {{ font-size:20px; margin:0 0 4px; }} h2 {{ font-size:15px; margin:26px 0 8px; }}
 p {{ font-size:13.5px; color:#475569; margin:4px 0; }} .wrap {{ overflow-x:auto; }}
 table {{ width:100%; border-collapse:collapse; background:#fff; border:1px solid #e2e8f0; font-size:13px; }}
 th,td {{ text-align:left; padding:8px 10px; border-bottom:1px solid #e2e8f0; vertical-align:top; overflow-wrap:break-word; }} th {{ white-space:nowrap; color:#475569; font-size:12px; }}
 td:first-child {{ white-space:nowrap; }} td:nth-child(4) {{ min-width:210px; }} .chip {{ padding:2px 9px; border-radius:99px; font-size:12px; font-weight:600; white-space:nowrap; }} .n {{ text-align:right; }}
 li {{ font-size:13.5px; margin:3px 0; }} a {{ color:#1d4ed8; }} iframe {{ width:100%; height:80vh; border:1px solid #cbd5e1; }} .page {{ max-width:100%; border:1px solid #cbd5e1; }}
 .cuts {{ display:flex; gap:14px; flex-wrap:wrap; }} figure {{ margin:0; background:#fff; border:1px solid #e2e8f0; padding:8px; max-width:360px; }} figure img {{ max-width:100%; }} figcaption {{ font-size:12px; color:#475569; margin-top:4px; }}
</style></head><body><main>
<h1>Scan check: {e(rec["pi_number"])}</h1>
<p>Result: <b>{e(rec["result"])}</b>. Checked {e(rec["checked"].replace("T", " "))}. {len(rec["readings"])} readings compared.</p>
<p>A difference counts as proven only when at least {rec["rule"]["min_readings"]} readings show the same other value with {rec["rule"]["min_confidence"]}% confidence and none agrees with the ERP.</p>
<h2>What was read</h2><div class="wrap"><table><thead><tr><th>Check</th><th>State</th><th>ERP</th><th>Readings of the scan</th><th class="n">Confidence</th><th>Enlarged and read again</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>
{f'<h2>Figures that were enlarged</h2><div class="cuts">{cuts}</div>' if cuts else ""}
<h2>OCR text of every reading</h2><ul>{reads}</ul>
<h2>Original scan</h2><p>As received ({e(rec["saved_as"])}), unchanged. <a href="{e(original)}" target="_blank">Open the original</a></p>{frame}
</main></body></html>"""


def evidence_page(rec: dict, link) -> str:
    """The source of every difference of one PI, for the person who checks it."""
    e = lambda v: html.escape(str(v if v is not None else ""))
    names = {"preview": "ERP Preview", "attachment": "Supplier attachment",
             "erp_value_in_attachment": "The ERP's value, looked for in the supplier attachment"}
    parts = []
    for f in rec["fields"]:
        word, col, bg = _STATE[f["state"]]
        boxes = []
        for side, s in f["sides"].items():
            value = f["pi"] if side == "attachment" else f["erp"]
            where = (f"Page {s['page']}, " if s.get("page") else "") + e(s.get("how") or "")
            pic = f'<img src="{e(link(s["picture"]))}" alt="{e(names[side])}">' if s.get("picture") else ""
            boxes.append(f'<div class="side"><h3>{e(names[side])}</h3><p class="v">{e(value) or "(blank)"}</p>'
                         + (f'<p class="q">“{e(s["text"])}”</p><p>{where}</p>{pic}' if s.get("text") else
                            "<p>This value was not found in the document.</p>") + "</div>")
        parts.append(f'<section><h2>{e(f["label"])} <span class="chip" style="color:{col};background:{bg}">{word}</span></h2>'
                     f'<p>{e(f["note"])}</p><div class="sides">{"".join(boxes)}</div></section>')
    docs = "".join(f'<li>{e(names[k])}: <a href="{e(link(d["file"]))}" target="_blank">{e(d["saved_as"])}</a>'
                   f'<br><span class="h">SHA-256 {e(d["sha256"])}</span></li>' for k, d in rec["documents"].items())
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Source evidence {e(rec["pi_number"])}</title><style>
 body {{ font-family:-apple-system,Segoe UI,Roboto,system-ui,sans-serif; margin:0; background:#f8fafc; color:#0f172a; }}
 main {{ max-width:1200px; margin:0 auto; padding:24px 20px; }} h1 {{ font-size:20px; margin:0 0 4px; }} h2 {{ font-size:16px; margin:0 0 6px; }} h3 {{ font-size:13px; margin:0 0 6px; color:#475569; }}
 p, li {{ font-size:13.5px; color:#475569; margin:4px 0; overflow-wrap:anywhere; }} section {{ background:#fff; border:1px solid #e2e8f0; border-radius:10px; padding:16px; margin:18px 0; }}
 .sides {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,440px),1fr)); gap:16px; margin-top:12px; }} .side {{ min-width:0; }}
 .v {{ font-size:17px; font-weight:600; color:#0f172a; }} .q {{ color:#0f172a; }} .side img {{ width:100%; border:1px solid #cbd5e1; margin-top:8px; }}
 .chip {{ padding:2px 9px; border-radius:99px; font-size:12px; font-weight:600; }} .h {{ font-size:11.5px; font-family:ui-monospace,Consolas,monospace; }} a {{ color:#1d4ed8; }}
</style></head><body><main><h1>Source evidence: {e(rec["pi_number"])}</h1>
<p>Result: <b>{e(rec["result"])}</b>. Checked {e(rec["checked"].replace("T", " "))}. The place of each value is marked in red.</p>
{"".join(parts)}<section><h2>Documents as received, unchanged</h2><ul>{docs}</ul></section></main></body></html>"""
