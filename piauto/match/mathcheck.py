"""Mathematical cross-validation of a PI — the math layer on top of field comparison.

Beyond field-to-field matching, this derives and checks the ARITHMETIC of each PI:

  * per-line  Quantity x Unit Price = Line Amount          (operation: multiply)
  * sum of line amounts            = Total Amount          (operation: sum)
  * sum of line amounts + charges  = Grand Total           (operation: sum)
  * sum of line quantities         = Total Quantity        (operation: sum, single-UOM only)
  * weighted-average unit price    = Sum(amount)/Sum(qty)  (operation: weighted_average, ERP vs PI)
  * charge                         as % of subtotal        (operation: percentage)
  * currency & decimal precision   (rounding / currency)   (operation: precision)

Each check records the operation, a human formula, the source values, the computed result, the
value it is compared against, the tolerance, and a verdict:

  pass   — reconciles within tolerance.
  fail   — a genuine arithmetic discrepancy.
  manual — the data needed to apply the formula is missing or ambiguous (mixed UOM, unreadable
           lines, no stated total). Never a silent fail — flagged for human review (spec rule 7).

The report renders all of this so an observer can see *why* a number does or does not reconcile
(spec rule 5). Checks are evidence only: they never turn a matched field into a mismatch. They
let engine.compare() RESCUE a field whose values reconcile mathematically, e.g. a total that
differs only by rounding (spec rule 6). Read-only: operates on already-parsed PIDocuments.
"""
from __future__ import annotations

from ..models import PIDocument, MathCheck, MathReport
from ..parse import normalize as N


# --- small helpers -----------------------------------------------------------
def _nums(xs):
    return [x for x in xs if x is not None]


def _fmt(v):
    return N._fmt(v)


def _side_label(side: str) -> str:
    return "ERP" if side == "erp" else "PI"


def _distinct_uoms(doc: PIDocument):
    return {(l.uom or "").strip().upper() for l in doc.lines if (l.uom or "").strip()}


def round_tolerance(cfg_tol: dict, *vals) -> float:
    """How far apart two totals may be. The configured amount tolerance applies, except when one
    side is printed in whole units and the other is the same amount with cents (600 for 600.90):
    that is a rounded presentation, allowed up to ``rounding_abs``. It never scales with the size
    of the total: 60,790 is not a rounding of 60,843."""
    amount = float(cfg_tol.get("amount_usd", 0.09))
    v = [float(x) for x in vals if x is not None]
    if len(v) == 2 and (v[0] == int(v[0])) != (v[1] == int(v[1])):
        whole, cents = (v[0], v[1]) if v[0] == int(v[0]) else (v[1], v[0])
        if whole in (int(cents), round(cents)) and abs(whole) >= 100:
            return max(amount, float(cfg_tol.get("rounding_abs", 1.0)))
    return amount


def _weighted_avg(doc: PIDocument):
    """(weighted_avg_unit_price, sum_amount, sum_qty) across lines with qty>0 and amount; else Nones."""
    pairs = [(l.quantity, l.amount) for l in doc.lines
             if l.quantity not in (None, 0) and l.amount is not None]
    tot_q = sum(q for q, a in pairs)
    tot_a = sum(a for q, a in pairs)
    if tot_q:
        return tot_a / tot_q, tot_a, tot_q
    return None, None, None


# --- per-side internal consistency -------------------------------------------
def _side_checks(report: MathReport, side: str, doc: PIDocument, cfg_tol: dict):
    sl = _side_label(side)
    lines = doc.lines or []
    amount_tol = float(cfg_tol.get("amount_usd", 0.09))

    # 1) Per-line: Quantity x Unit Price = Line Amount
    priced = [(l.quantity, l.unit_rate, l.amount) for l in lines
              if l.quantity is not None and l.unit_rate is not None and l.amount is not None]
    if priced:
        comp_sum = sum(q * r for q, r, a in priced)
        stated_sum = sum(a for q, r, a in priced)
        worst, bad = 0.0, 0
        for q, r, a in priced:
            d = abs(q * r - a)
            worst = max(worst, d)
            if d > max(amount_tol, 0.01 * abs(a)):
                bad += 1
        q0, r0, a0 = priced[0]
        report.checks.append(MathCheck(
            key=f"{side}_line_qty_rate", label=f"{sl}: Line Qty x Unit Price = Amount",
            operation="multiply",
            formula=f"{_fmt(q0)} x {_fmt(r0)} = {_fmt(round(q0 * r0, 2))}  (stated {_fmt(a0)})",
            source_values=[f"{_fmt(q)} x {_fmt(r)}" for q, r, a in priced[:6]],
            computed=round(comp_sum, 2), stated=round(stated_sum, 2),
            tolerance=round(max(amount_tol, 0.01 * abs(stated_sum)), 2) if stated_sum else amount_tol,
            status="pass" if bad == 0 else "fail",
            note=(f"{len(priced)}/{len(lines)} line(s) checked; max diff {_fmt(round(worst, 4))}."
                  + ("" if bad == 0 else f" {bad} line(s) where Qty x Rate does not equal amount — verify.")),
            side=side))
    elif lines:
        report.checks.append(MathCheck(
            key=f"{side}_line_qty_rate", label=f"{sl}: Line Qty x Unit Price = Amount",
            operation="multiply", formula="qty / rate / amount not all present on any line",
            status="manual", note="Per-line price fields not fully readable — verify manually.", side=side))

    # 2) Sum of line amounts = Total Amount
    amts = _nums([l.amount for l in lines])
    if amts:
        comp = round(sum(amts), 2)
        stated = doc.total_amount
        src = [_fmt(a) for a in amts[:8]] + (["…"] if len(amts) > 8 else [])
        if stated is None:
            report.checks.append(MathCheck(
                key=f"{side}_sum_amount", label=f"{sl}: Sum of line amounts vs Total",
                operation="sum", formula=f"sum of {len(amts)} line(s) = {_fmt(comp)}",
                source_values=src, computed=comp, status="manual",
                note="Total amount not stated — computed from lines; confirm manually.", side=side))
        else:
            tol = round_tolerance(cfg_tol, comp, stated)
            ok = abs(comp - stated) <= tol + 1e-9
            report.checks.append(MathCheck(
                key=f"{side}_sum_amount", label=f"{sl}: Sum of line amounts = Total",
                operation="sum",
                formula=f"sum of {len(amts)} line(s) = {_fmt(comp)}  (stated {_fmt(round(stated, 2))})",
                source_values=src, computed=comp, stated=round(stated, 2), tolerance=round(tol, 2),
                status="pass" if ok else "fail",
                note=("" if ok else
                      f"Line amounts sum to {_fmt(comp)} but the total is {_fmt(round(stated, 2))} "
                      f"(diff {_fmt(round(abs(comp - stated), 2))})."),
                side=side))

        # 3) Grand total = sum(lines) + charge  (only when a charge is present)
        charge = doc.discount_charge
        if charge:
            g = round(comp + charge, 2)
            stated2 = doc.total_amount
            tol2 = round_tolerance(cfg_tol, g, stated2)
            ok2 = stated2 is not None and abs(g - stated2) <= tol2 + 1e-9
            report.checks.append(MathCheck(
                key=f"{side}_grand_total", label=f"{sl}: Grand Total = Sum(lines) + Charge",
                operation="sum",
                formula=f"{_fmt(comp)} + {_fmt(charge)} = {_fmt(g)}  (stated {_fmt(stated2)})",
                source_values=[_fmt(comp), _fmt(charge)], computed=g,
                stated=round(stated2, 2) if stated2 is not None else None, tolerance=round(tol2, 2),
                status="pass" if ok2 else ("manual" if stated2 is None else "fail"),
                note=("" if ok2 else
                      "Sum of lines plus charge does not equal the stated total — verify charge handling."),
                side=side))

    # 4) Sum of line quantities = Total Quantity (only meaningful within one UOM)
    qtys = _nums([l.quantity for l in lines])
    if qtys:
        comp = round(sum(qtys), 4)
        stated = doc.total_quantity
        uoms = _distinct_uoms(doc)
        src = [_fmt(q) for q in qtys[:8]] + (["…"] if len(qtys) > 8 else [])
        if len(uoms) > 1:
            report.checks.append(MathCheck(
                key=f"{side}_sum_qty", label=f"{sl}: Sum of line quantities",
                operation="sum",
                formula=f"sum of {len(qtys)} line(s) = {_fmt(comp)}  (mixed UOM {sorted(uoms)})",
                source_values=src, computed=comp, stated=stated, status="manual",
                note="Lines use different UOMs — quantities are not directly summable. Verify manually.",
                side=side))
        elif stated is None:
            report.checks.append(MathCheck(
                key=f"{side}_sum_qty", label=f"{sl}: Sum of line quantities",
                operation="sum", formula=f"sum of {len(qtys)} line(s) = {_fmt(comp)}",
                source_values=src, computed=comp, status="manual",
                note="Total quantity not stated — computed from lines; confirm manually.", side=side))
        else:
            qtol = float(cfg_tol.get("quantity_units", 2))
            ok = abs(comp - stated) <= qtol + 1e-9
            report.checks.append(MathCheck(
                key=f"{side}_sum_qty", label=f"{sl}: Sum of line quantities = Total Qty",
                operation="sum",
                formula=f"sum of {len(qtys)} line(s) = {_fmt(comp)}  (stated {_fmt(stated)})",
                source_values=src, computed=comp, stated=stated, tolerance=qtol,
                status="pass" if ok else "fail",
                note=("" if ok else f"Quantities sum to {_fmt(comp)} but the total is {_fmt(stated)}."),
                side=side))


# --- cross-document checks ---------------------------------------------------
def _cross_checks(report: MathReport, erp: PIDocument, att: PIDocument, cfg_tol: dict, default_cur: str):
    amount_tol = float(cfg_tol.get("amount_usd", 0.09))
    qty_tol = float(cfg_tol.get("quantity_units", 2))
    rate_rel = float(cfg_tol.get("rate_rel", 0.02))

    # C1) Total amount: ERP vs PI (rounding-aware — this is what can rescue a false mismatch)
    ea, aa = erp.total_amount, att.total_amount
    if ea is not None and aa is not None:
        tol = round_tolerance(cfg_tol, ea, aa)
        diff = abs(ea - aa)
        ok = diff <= tol + 1e-9
        if ok and diff > amount_tol:
            note = f"Totals agree within rounding (diff {_fmt(round(diff, 2))} ≤ {_fmt(round(tol, 2))})."
        elif ok:
            note = ""
        else:
            note = f"Totals differ by {_fmt(round(diff, 2))} (beyond tolerance {_fmt(round(tol, 2))})."
        report.checks.append(MathCheck(
            key="x_total_amount", label="Total Amount: ERP vs PI", operation="direct",
            formula=f"ERP {_fmt(round(ea, 2))}  vs  PI {_fmt(round(aa, 2))}  (diff {_fmt(round(diff, 2))})",
            source_values=[_fmt(round(ea, 2)), _fmt(round(aa, 2))], computed=round(ea, 2),
            stated=round(aa, 2), tolerance=round(tol, 2), status="pass" if ok else "fail",
            note=note, side="both"))
    else:
        report.checks.append(MathCheck(
            key="x_total_amount", label="Total Amount: ERP vs PI", operation="direct",
            formula=f"ERP {_fmt(ea)}  vs  PI {_fmt(aa)}", source_values=[_fmt(ea), _fmt(aa)],
            computed=ea, stated=aa, status="manual",
            note="One side has no readable total — verify manually.", side="both"))

    # C2) Total quantity: ERP vs PI
    eq, aq = erp.total_quantity, att.total_quantity
    if eq is not None and aq is not None:
        ok = abs(eq - aq) <= qty_tol + 1e-9
        report.checks.append(MathCheck(
            key="x_total_qty", label="Total Quantity: ERP vs PI", operation="direct",
            formula=f"ERP {_fmt(eq)}  vs  PI {_fmt(aq)}", source_values=[_fmt(eq), _fmt(aq)],
            computed=eq, stated=aq, tolerance=qty_tol, status="pass" if ok else "fail",
            note=("" if ok else f"Quantities differ by {_fmt(round(abs(eq - aq), 4))}."), side="both"))

    # C3) Weighted-average unit price: ERP vs PI
    ew, eta, etq = _weighted_avg(erp)
    aw, ata, atq = _weighted_avg(att)
    if ew is not None and aw is not None:
        denom = max(abs(ew), abs(aw), 1e-9)
        rel = abs(ew - aw) / denom
        ok = rel <= rate_rel + 1e-9
        report.checks.append(MathCheck(
            key="x_weighted_avg", label="Weighted-avg Unit Price: ERP vs PI",
            operation="weighted_average",
            formula=(f"ERP {_fmt(round(eta, 2))}/{_fmt(etq)} = {_fmt(round(ew, 4))}   vs   "
                     f"PI {_fmt(round(ata, 2))}/{_fmt(atq)} = {_fmt(round(aw, 4))}"),
            source_values=[f"{_fmt(round(eta, 2))}/{_fmt(etq)}", f"{_fmt(round(ata, 2))}/{_fmt(atq)}"],
            computed=round(ew, 4), stated=round(aw, 4), tolerance=rate_rel,
            status="pass" if ok else "fail",
            note=("" if ok else f"Weighted-average unit price differs by {round(100 * rel, 2)}%."),
            side="both"))
    else:
        report.checks.append(MathCheck(
            key="x_weighted_avg", label="Weighted-avg Unit Price: ERP vs PI",
            operation="weighted_average", formula="need qty & amount on both sides",
            computed=round(ew, 4) if ew else None, stated=round(aw, 4) if aw else None,
            status="manual", note="Not enough line data on one side to weight the average — verify manually.",
            side="both"))

    # C4) Charge as a percentage of the line subtotal (informational)
    for side, doc in (("erp", erp), ("att", att)):
        charge = doc.discount_charge
        if charge:
            sl = _side_label(side)
            sub = sum(_nums([l.amount for l in doc.lines])) or None
            if sub:
                pct = 100.0 * charge / sub
                report.checks.append(MathCheck(
                    key=f"{side}_charge_pct", label=f"{sl}: Charge as % of subtotal",
                    operation="percentage",
                    formula=f"{_fmt(charge)} / {_fmt(round(sub, 2))} x 100 = {round(pct, 2)}%",
                    source_values=[_fmt(charge), _fmt(round(sub, 2))], computed=round(pct, 2),
                    status="pass", note=f"Charge is {round(pct, 2)}% of the line subtotal.", side=side))
            else:
                report.checks.append(MathCheck(
                    key=f"{side}_charge_pct", label=f"{sl}: Charge as % of subtotal",
                    operation="percentage", formula=f"charge {_fmt(charge)} / subtotal (unknown)",
                    source_values=[_fmt(charge)], status="manual",
                    note="Subtotal not available to express the charge as a percentage.", side=side))

    # C5) Currency & decimal precision (informational)
    ec = (erp.currency or default_cur).upper()
    ac = (att.currency or default_cur).upper()
    if ea is not None and aa is not None:
        diff = abs(ea - aa)
        if ec != ac:
            status = "fail"
            note = f"Currencies differ (ERP {ec}, PI {ac}) — amounts are not directly comparable."
        elif 0 < diff <= round_tolerance(cfg_tol, ea, aa):
            status = "pass"
            note = f"Same currency ({ec}); totals agree to rounding (ERP {_fmt(ea)} vs PI {_fmt(aa)})."
        else:
            status = "pass"
            note = f"Same currency ({ec}); decimal precision consistent."
        report.checks.append(MathCheck(
            key="x_currency_precision", label="Currency & decimal precision", operation="precision",
            formula=f"ERP {ec} {_fmt(ea)}   ·   PI {ac} {_fmt(aa)}",
            source_values=[f"{ec} {_fmt(ea)}", f"{ac} {_fmt(aa)}"], status=status, note=note, side="both"))


OF_FIELD = {"item_rate": {"erp_line_qty_rate", "att_line_qty_rate", "x_weighted_avg"},
            "item_quantity": {"erp_sum_qty", "att_sum_qty", "x_total_qty"},
            "discount_charge": {"erp_charge_pct", "att_charge_pct"}}


# --- public entry point ------------------------------------------------------
def validate_math(erp: PIDocument, att: PIDocument, cfg: dict) -> MathReport:
    """Run every mathematical validation for one ERP/attachment pair and return a MathReport."""
    cfg = cfg or {}
    tol = cfg.get("tolerance", {}) or {}
    default_cur = str(cfg.get("default_currency", "USD")).upper()
    report = MathReport()
    _side_checks(report, "erp", erp, tol)
    _side_checks(report, "att", att, tol)
    _cross_checks(report, erp, att, tol, default_cur)
    # nothing about an ignored field is asked of the reader either
    fields = cfg.get("fields") or {}
    drop = set().union(*(keys for k, keys in OF_FIELD.items() if fields.get(k, {}).get("check", True) is False))
    report.checks = [c for c in report.checks if c.key not in drop]
    return report


# Field -> the cross-check whose 'pass' can rescue that field from a rounding-only mismatch.
RESCUE_MAP = {"total_amount": "x_total_amount", "item_quantity": "x_total_qty"}


def apply_rescue(field_results, report: MathReport) -> None:
    """Spec rule 6: never fail a field solely for a valid mathematical presentation difference.

    If a field failed the strict comparison but its matching cross-check reconciles (status 'pass',
    e.g. the two totals agree within rounding), flip it to matched. Rescue can only turn a mismatch
    into a match — never the reverse — so it can never introduce a new failure.
    """
    by_key = {c.key: c for c in report.checks}
    for fr in field_results:
        if fr.matched or not fr.checked or fr.unclear:
            continue
        ck = by_key.get(RESCUE_MAP.get(fr.field_key, ""))
        if ck is not None and ck.status == "pass":
            fr.matched = True
            fr.note = ""
