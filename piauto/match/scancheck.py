"""Cross-check a SCANNED supplier PI with the ERP without trusting any single reading.

Every reading of the scan is parsed and compared with the ERP on its own. For each field that gives
votes: how many readings agree with the ERP, how many show another value (and which), how many could
not read it. More readings are made, and disputed figures are cut out and read again, until every field
is proven or nothing is left to try.

  match      enough readings agree with the ERP and no other value stands against them. A misreading that
             happens to give exactly the ERP's figure twice is not to be expected.
  mismatch   PROVEN: the same other value in at least ``min_readings`` readings, with a high confidence,
             in the enlarged cut-out too, and not one reading that agrees with the ERP. A figure that is
             only a digit away from the ERP's can be one blurred digit in every reading, so it also has to
             be borne out by the arithmetic of the PI, or by nearly every reading at 90%.
  unclear    everything else. It is neither passed nor held against the supplier.

PASS needs a match everywhere. A PI is only a MISMATCH when a difference is proven and the PI number
shows that it is the right document. Otherwise it is MANUAL REVIEW, with what was read.
"""
from __future__ import annotations

import re
from dataclasses import replace
from difflib import SequenceMatcher

from .. import control
from ..models import MatchResult, PIType
from ..parse import complete
from ..parse import normalize as N
from ..parse import pi_parser as P
from ..parse.table_lines import fabric_specs
from . import engine, remark

DEFAULTS = {"min_confidence": 80, "min_readings": 3, "agreeing_readings": 2}
FIGURES = {"pi_number": "pi_number", "pi_date": "pi_date", "item_quantity": "total_quantity",
           "total_amount": "total_amount"}
_BLANK = (None, "", "(blank)", "(not read)", "(missing)", "(no line items read)", "per-line", [], "(none)")


_WEIGHT = re.compile(r" Note: fabric weight differs, ERP .*? vs PI .*?\.(?=\s|$)")
_ALIKE = str.maketrans("OILBSZG", "0118526")         # letters and the digits they are taken for


def _digits(s) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(s or "").upper())


def _same(field, a, b) -> bool:
    if a in _BLANK or b in _BLANK:
        return False
    if field == "pi_number":
        return _digits(a) == _digits(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) < 0.005
    return a == b


def _shows(field, value, text) -> bool:
    """The printed word ``text`` is this value (or the telling part of it)."""
    if field in ("item_quantity", "total_amount"):
        return any(abs(float(m.replace(",", "")) - value) < 0.005
                   for m in re.findall(r"\d[\d,]*(?:\.\d+)?", text) if m.strip(",").replace(",", ""))
    if field == "pi_date":
        d = N.parse_date(text)
        return d == value or (value.strftime("%b").lower() in text.lower() and str(value.day) in text)
    return len(_digits(text)) >= 4 and _digits(text) in _digits(value)


def _words(reading, field, value) -> list:
    return [w for w in reading.words if _shows(field, value, w.text)]


class ScanCheck:
    def __init__(self, erp, scan, cfg, pi_type, extra_texts=()):
        self.erp, self.scan, self.cfg, self.pi_type = erp, scan, cfg, pi_type
        self.rule = {**DEFAULTS, **(cfg.get("scan") or {})}
        self.extra = list(extra_texts)
        self.docs, self.results, self.names, self.seen_again = [], [], [], {}
        self._row_cache = None

    # --- readings ---------------------------------------------------------------------------------
    def _add(self, name, text):
        d = P.parse_text(text, source="attachment", source_path=self.scan.path, pi_type=self.pi_type)
        if not d.discount_charge:
            d.discount_charge = P._stated_charge(d)
        d.ocr = True
        self.names.append(name)
        self.docs.append(d)
        self.results.append({f.field_key: f for f in
                             engine.compare(self.erp, d, self.cfg, pi_type=self.pi_type).field_results})
        self._row_cache = None

    def run(self):
        for i, t in enumerate(self.extra):
            self._add(f"text saved by the scanner {i + 1}", t)
        for r in list(self.scan.readings):
            self._add(r.name, r.text)
        while True:
            control.check()                 # Pause and Stop work between the readings
            out = self._judge()
            if out.passed or not self.scan.more:
                break
            for r in self.scan.read(2):
                self._add(r.name, r.text)
        if not out.passed and self._look_again(out):
            out = self._judge()
        self._all_rows()
        return out

    def _all_rows(self) -> None:
        """The five fields are settled. When the rows do not add up to the total yet, one more pair of readings is
        made to find the missing ones. That is for the record of what the PI says; the verdict stays as it is."""
        d = self.document
        if complete.adds_up(d.lines, d.total_amount, d.discount_charge) or not self.scan.more or len(self.scan.readings) >= 6:
            return
        texts = [P.parse_text(r.text, source="attachment", source_path=self.scan.path, pi_type=self.pi_type) for r in self.scan.read(2)]
        rows = P._pooled_rows(self.docs + texts, d.total_amount, d.discount_charge)
        if rows:
            d.lines, d.computed = [replace(l) for l in rows], []
            complete.fill(d)

    def confirm(self, typed: dict) -> dict:
        """The text of a typed PDF shows these values (None for a field without a figure), and they differ from
        the ERP. {field: '' when the picture of the page shows the same difference, else why it is in doubt}."""
        for r in list(self.scan.readings):
            self._add(r.name, r.text)

        def judge(key, value):
            v = self._votes(key)
            if key == "pi_number" and N.pi_numbers_punctuation_only(self.erp.pi_number, value):
                # the votes do not see punctuation: ask how the number is written on the picture
                bare = lambda s: re.sub(r"\s+", "", N._as_written(s))
                forms = [N.pi_number_forms(value, d.raw_text, ocr=True) for d in self.docs]
                if any(bare(self.erp.pi_number) in f for f in forms):
                    return "the page itself shows the number as the ERP writes it"
                return "" if sum(bare(value) in f for f in forms) >= 2 else "the picture of the page does not show how the number is written"
            if v["yes"]:
                return f"the page itself shows the ERP's value in {len(v['yes'])} of {v['n']} OCR readings"
            if value is not None and not any(_same(key, g["value"], value) for g in v["other"]):
                return "the picture of the page does not show the value that was read from the PDF's text"
            return ""
        while True:
            out = {k: judge(k, v) for k, v in typed.items()}
            # one more pair of readings when nothing was seen yet; a vote for the ERP's value is final
            if not any(out.values()) or not self.scan.more or len(self.scan.readings) >= 4:
                return out
            for r in self.scan.read(2):
                self._add(r.name, r.text)

    # --- votes ------------------------------------------------------------------------------------
    def _value(self, key, i):
        """What reading ``i`` shows for the field, None when it shows nothing."""
        if key in FIGURES:
            v = getattr(self.docs[i], FIGURES[key])
            if key == "pi_number" and self.docs[i].number_guess:
                return None                 # behind a general caption: no reading of the PI number
            if key == "pi_date" and v and self.erp.pi_date and abs(v.year - self.erp.pi_date.year) > 1:
                return None                 # "2600-12-19" is a misreading, not another date
            return None if v in _BLANK else v
        f = self.results[i].get(key)
        if f is None or f.att_value in _BLANK:
            return None
        if key == "item_name":              # only a stated other item or cloth is a reading
            return self._other_item(i)
        if key == "discount_charge" and not f.att_value:
            return None                     # no charge found is not the same as "no charge"
        return f.att_value if not isinstance(f.att_value, list) else tuple(f.att_value)

    def _kind_of_item(self, i):
        """Is it the same kind of item (PRICE TAG, HANGTAG, CARE LABEL ...)? The rows that carry an item's
        code say so even when the table could not be put together. Returns the other kinds that stand
        there, True when every kind the ERP names was read, None when one of them was not."""
        text = self.docs[i].raw_text or ""
        rows = [(N.compact(r), N.item_kinds(r)) for r in text.splitlines()]
        everywhere, sure = set().union(*(k for _, k in rows)) if rows else set(), True
        for e in (engine._line_text(l) for l in self.erp.lines):
            kinds = N.item_kinds(e)
            if not kinds:
                continue
            codes = [c for c in map(N.compact, N.item_codes(e)) if len(c) >= 5]
            own = [k for r, k in rows if k and any(c in r for c in codes)]
            if own and not any(k & kinds for k in own):
                return tuple(sorted(set().union(*own)))
            if not kinds & everywhere and everywhere - {"carton"}:
                sure = None
        return sure

    def _other_item(self, i):
        d = self.docs[i]
        read = [a for a in (engine._line_text(l) for l in d.lines) if a]
        if not read or len(d.lines) < len(self.erp.lines):
            return None                     # the line in question may be the one that could not be read
        for e in (engine._line_text(l) for l in self.erp.lines):
            if all(N.item_kind_conflict(e, a) for a in read):
                return tuple(sorted(set().union(*map(N.item_kinds, read))))
            if all(N.fabric_conflict(e, a) for a in read):
                return tuple(sorted((k, round(v)) for k, v in N.fabric_composition(read[0]).items()))
        return None

    def _named(self, key, text) -> bool:
        """A reading whose table could not be put together still counts for the ERP when it shows the
        ERP's exact figure on a row that says what it is, or the supplier's name but for a few letters."""
        e = self.erp
        if key == "pi_date":
            return bool(e.pi_date) and any(
                N.parse_date(m) == e.pi_date for row in str(text or "").splitlines()
                if re.search(r"(?i)(?:invoice|proforma|\bp\.?\s?i\.?)\s*(?:issue\s*)?date|^\W*date\b", row)
                and not re.search(r"(?i)deliver|expir|valid|ship|matur|due|order|booking|contract|l/?c", row)
                for m in re.findall(r"\d{1,4}\W{1,2}[A-Za-z0-9]{1,9}\W{1,2}\d{2,4}", row))
        if key in ("item_quantity", "total_amount"):
            return self._on_total_row(key, getattr(e, FIGURES[key]), text)
        if key == "discount_charge":
            return bool(e.discount_charge) and P._charge_printed(text, e.discount_charge) is not None
        elif key == "supplier_name":
            name = [w for w in re.findall(r"[a-z]{3,}", str(e.supplier_name or "").lower())
                    if w not in N._LEGAL_SUFFIX][:3]
            seen = re.findall(r"[a-z]{3,}", str(text or "").lower())
            return len(name) >= 2 and any(
                all(SequenceMatcher(None, a, b).ratio() >= 0.72 for a, b in zip(name, seen[i:i + len(name)]))
                and sum(SequenceMatcher(None, a, b).ratio() for a, b in zip(name, seen[i:])) >= 0.85 * len(name)
                for i in range(len(seen) - len(name) + 1))
        return False

    @staticmethod
    def _on_total_row(key, want, text) -> bool:
        """``want`` is printed on a row called total. For the amount only the last such row counts: the
        ones before it can be a subtotal without the discount."""
        amount = key == "total_amount"
        if not isinstance(want, (int, float)) or (not amount and want < 100):
            return False
        found = []
        for row in str(text or "").splitlines():
            m = re.search(r"(?i)\bt[o0]ta[l1ti]\b" + (r"|\bamount\b" if amount else ""), row)
            nums = re.findall(r"\d[\d,]*\.\d\d(?!\d)" if amount else r"\d[\d,]*(?:\.\d+)?", row[m.end():]) if m else []
            if nums:
                found.append(any(abs(float(x.replace(",", "")) - want) < 0.005 for x in nums))
        return bool(found) and (found[-1] if amount else any(found))

    def _packs(self, value) -> bool:
        """The same quantity counted in pieces: 6,480 pieces are the ERP's 45 gross."""
        units = {l.uom for l in self.erp.lines if l.uom}
        k = engine._PIECES.get(next(iter(units)), 1) if len(units) == 1 else 1
        return k > 1 and value is not None and abs(self.erp.total_quantity * k - value) < 0.5

    def _printed(self, key, group) -> int:
        """In how many readings the other value really stands on the page. A sum of the lines that could be
        read is not printed anywhere, and a line that is missing in every reading makes it wrong every time."""
        return sum(1 for i in group["in"] if (r := self._reading(i)) and _words(r, key, group["value"]))

    def _borne_out(self, key, value, group, sure, cut_other) -> bool:
        """Can this other value be trusted although it looks almost like the ERP's?"""
        want = getattr(self.erp, FIGURES[key])
        a, b = (_digits(x.isoformat() if hasattr(x, "isoformat") else f"{x:.2f}" if isinstance(x, float) else x)
                for x in (want, value))
        near = SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.7
        if not near:
            return True
        if key == "pi_number":
            return False                    # a person looks: a mistyped number and a blurred one look the same
        if key in ("item_quantity", "total_amount"):
            tol = self.cfg["tolerance"]
            for i in group["in"]:
                d = self.docs[i]
                if key == "total_amount" and abs((N.parse_amount_words(d.raw_text) or -1) - value) < 0.005:
                    return True
                for row in (d.raw_text or "").splitlines():
                    x = [float(t.replace(",", "")) for t in re.findall(r"\d[\d,]*(?:\.\d+)?|\.\d+", row) if t.strip(",")]
                    if any(abs(t - value) < 0.005 for t in x):
                        for q in x:
                            for r in x:
                                if key == "total_amount" and q > 1 and r not in (0, 1, value) and q != value and (
                                        abs(q * r - value) <= max(tol["amount_usd"], 0.0005 * value)):
                                    return True
                                if key == "item_quantity" and r not in (0, 1) and q != value and r != value and q > r and (
                                        abs(value * r - q) <= max(tol["amount_usd"], 0.0005 * q)):
                                    return True
                amts = [l.amount if key == "total_amount" else l.quantity for l in d.lines]
                if len(amts) > 1 and None not in amts and abs(sum(amts) - value) < 0.05:
                    return True
        return len(group["in"]) >= max(5, len(self.docs) - 1) and sure >= 90 and cut_other >= 2

    def _erp_figure_seen(self, key) -> bool:
        """The ERP's own figure stands somewhere in the scan, so the difference may be a wrong pick."""
        want = getattr(self.erp, FIGURES[key])
        if want in _BLANK or key == "pi_number":
            return False
        if key == "pi_date":
            return any(self._named(key, d.raw_text) for d in self.docs)
        if key == "item_quantity":              # 10 dozen printed as 120 pieces, or the other way round
            for g in self._votes(key)["other"]:
                if any(abs(g["value"] * k - want) < 0.5 or abs(want * k - g["value"]) < 0.5 for k in (12, 144, 1000)):
                    return True
        return want >= 100 and any(_words(r, key, want) for r in self.scan.readings)

    def _confidence(self, key, value, readings) -> float:
        """How sure the OCR was of this value: the best word of each reading, averaged."""
        got = []
        for i in readings:
            r = self._reading(i)
            if r is None:
                continue
            ws = _words(r, key, value) if key in FIGURES else []
            got.append(max(w.conf for w in ws) if ws else r.conf)
        return round(sum(got) / len(got), 1) if got else 0.0

    def _reading(self, i):
        i -= len(self.extra)
        return self.scan.readings[i] if 0 <= i < len(self.scan.readings) else None

    def _votes(self, key) -> dict:
        yes, other, blank = [], [], 0
        number = self._number_seen() if key == "pi_number" else []
        for i, res in enumerate(self.results):
            f, v = res.get(key), self._value(key, i)
            kind = self._kind_of_item(i) if key == "item_name" else True
            if isinstance(kind, tuple):
                v = kind                            # named as another item on its own row, whatever else fits
            if number and number[i]:
                yes.append(i)                       # also inside "IDT/PI/211226-6520"
            elif f is not None and f.matched and kind is True:
                yes.append(i)
            elif (v is None or (key in ("item_quantity", "total_amount")
                                and not self._on_total_row(key, v, self.docs[i].raw_text))) and self._named(
                    key, self.docs[i].raw_text):
                yes.append(i)                       # not put together, or put together from the lines only
            elif key == "discount_charge" and self._named(key, self.docs[i].raw_text):
                yes.append(i)                       # "Discount 2.5% 5.17": the percentage was taken for the amount
            elif key in ("item_quantity", "uom") and self._packs(self._value("item_quantity", i)):
                yes.append(i)
            elif v is None:
                blank += 1
            else:
                g = next((g for g in other if _same(key, g["value"], v)), None)
                if g is None:
                    other.append(g := {"value": v, "in": []})
                g["in"].append(i)
        other.sort(key=lambda g: -len(g["in"]))
        return {"yes": yes, "other": other, "blank": blank, "n": len(self.results)}

    # --- a figure cut out and read on its own -------------------------------------------------------
    def _look_again(self, out) -> bool:
        """For every unproven figure: read the places where the readings found it once more, enlarged."""
        done = False
        for f in out.field_results:
            key = f.field_key
            if key not in FIGURES or (f.matched and not f.unclear) or key in self.seen_again:
                continue
            erp = getattr(self.erp, FIGURES[key])
            v = self._votes(key)
            values = [g["value"] for g in v["other"][:3]] + ([erp] if erp not in _BLANK else [])
            places, tally = [], {}
            for val in values:
                for i in range(len(self.results)):
                    r = self._reading(i)
                    for w in (_words(r, key, val) if r else [])[:3]:
                        if all(p.page != w.page or abs(p.x - w.x) > 0.02 or abs(p.y - w.y) > 0.008 for p in places):
                            places.append(w)
            for w in places[:4]:
                for text, conf in self.scan.look_again(w):
                    hit = next((x for x in values if _shows(key, x, text)), None)
                    name = "erp" if hit is not None and _same(key, hit, erp) else (hit if hit is not None else "?")
                    tally.setdefault(name, []).append(conf)
            self.seen_again[key] = tally
            done = done or bool(tally)
        return done

    # --- the ERP's own lines found in the scan ------------------------------------------------------
    def _lines_seen(self) -> list:
        """For each ERP line: a printed row of the scan shows its quantity, its rate and its amount.
        Three figures that all agree with the ERP cannot be a misreading."""
        if self._row_cache is None:
            rows = [[float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?|\.\d+", row) if x.strip(",")]
                    for d in self.docs for row in (d.raw_text or "").splitlines()]
            tol = self.cfg["tolerance"]

            def seen(l):
                if None in (l.quantity, l.unit_rate, l.amount) or not l.amount:
                    return False
                return any(any(abs(x - l.amount) <= tol["amount_usd"] for x in r)
                           and any(abs(x - l.quantity) < 0.5 for x in r)
                           and any(x and engine.rate_match(l.unit_rate, x, tol["rate_rel"]) for x in r) for r in rows)
            self._row_cache = [seen(l) for l in self.erp.lines]
        return self._row_cache

    def _weight_note(self, note) -> str:
        """The remark that the fabric weight (GSM) differs stays only when several readings show the same."""
        m = _WEIGHT.search(note or "")
        if not m:
            return note
        same = sum(m.group(0) in (r["item_name"].note or "") for r in self.results if "item_name" in r)
        return note if same >= self.rule["min_readings"] else note.replace(
            m.group(0), " Note: the fabric weight is not certain in this scan.")

    def _number_seen(self) -> list:
        """[bool] for the readings that show the ERP's PI number. A letter read as the digit that looks like it (2B772 as
        28772) supports the number only when another reading shows it exactly; two digits are never
        taken for each other."""
        def shapes(s):                      # "PI/" runs together into "PU", "PV"
            return re.sub(r"P\s?(?:[I1L|]\s?/|U|V|Y)", "P1", str(s or "").upper()).translate(_ALIKE)
        number = self.erp.pi_number
        joined = re.sub(r"(?i)PI/", "PI", str(number or ""))
        exact = [N.pi_number_in_text(number, d.raw_text, ocr=True) or (joined != number and N.pi_number_in_text(
            joined, re.sub(r"P(?:[I1L|]\s?/|U|V|Y)(?=\s?\d)", "PI", str(d.raw_text or "").upper()), ocr=True)) for d in self.docs]
        alike = [N.pi_number_in_text(shapes(number), shapes(d.raw_text)) for d in self.docs]
        run = _digits(number)
        if len(run) >= 8 and run.isdigit():         # "211 226-6520": a gap inside a long number
            exact = [a or any(re.search(rf"(?<!\d){run}(?!\d)", _digits(r)) for r in str(d.raw_text or "").splitlines())
                     for a, d in zip(exact, self.docs)]
        return [bool(a or b) for a, b in zip(exact, alike)] if any(exact) else [False] * len(self.docs)

    # --- the verdict --------------------------------------------------------------------------------
    def _judge(self) -> MatchResult:
        """The combined document, compared as usual, with every field put to the vote."""
        base = P.settle_readings(self.docs)
        mr = engine.compare(self.erp, base, self.cfg, pi_type=self.pi_type)
        n = len(self.results)
        for f in mr.field_results:
            if not f.checked and not f.mandatory:
                continue
            if f.field_key == "additional_charges":
                continue                    # one document's own sums, judged on the combined document
            key, v = f.field_key, self._votes(f.field_key)
            rival = v["other"][0] if v["other"] else None
            again = self.seen_again.get(key) or {}
            for_erp = len(v["yes"]) + (1 if len(again.get("erp", [])) >= 2 else 0)
            need = self.rule["agreeing_readings"] if key in FIGURES or key == "discount_charge" else 1
            if key == "item_name":
                f.note = self._weight_note(f.note)
            strength = len(rival["in"]) if rival else 0
            sure = self._confidence(key, rival["value"], rival["in"]) if rival else 0.0
            cut_other = max((len(c) for k, c in again.items() if rival and k not in ("erp", "?")
                             and _same(key, k, rival["value"])), default=0)

            if key == "item_rate" and self.erp.lines and all(self._lines_seen()):
                for_erp, strength = max(for_erp, 1), 0
                f.note = "Every ERP line was found in the scan with its quantity, rate and amount."
            if key in ("uom", "currency", "hs_code", "supplier_name") and for_erp >= 2:
                strength = 0                # the ERP's own word stands there; a misreading does not invent it
            if key in ("item_quantity", "total_amount") and rival and sum(
                    self._named(key, d.raw_text) for d in self.docs) >= need and not any(
                    self._on_total_row(key, g["value"], d.raw_text) for g in v["other"] for d in self.docs):
                strength = 0                # the ERP's figure stands on the total row, the other one nowhere on it
            if for_erp >= need and strength < for_erp and not (
                    strength >= self.rule["agreeing_readings"] and sure >= self.rule["min_confidence"]
                    and key in FIGURES):
                if not f.matched and key in FIGURES:
                    f.att_value = f.erp_value
                    f.note = ""
                f.matched, f.unclear = True, False
                form = engine.written_differently(self.erp, base) if key == "pi_number" else ""
                if form:
                    f.matched, f.unclear = False, True
                    f.note = f"PI Number: not certain, in this scan it reads '{form}', the ERP has '{f.erp_value}'."
                    continue
                if for_erp < n and key in FIGURES:
                    f.note = (f.note + f" Confirmed in {for_erp} of {n} readings of the scan.").strip()
                continue
            proven = (for_erp == 0 and rival is not None and strength >= self.rule["min_readings"]
                      and strength == sum(len(g["in"]) for g in v["other"])
                      and sure >= self.rule["min_confidence"]
                      and (key not in FIGURES or (self._printed(key, rival) >= self.rule["min_readings"]
                                                  and not self._erp_figure_seen(key)))
                      and (key not in FIGURES or not again or (cut_other >= 2 and not again.get("erp")))
                      and (key not in FIGURES or self._borne_out(key, rival["value"], rival, sure, cut_other))
                      # a logo cannot be read and another company in the text is taken for the supplier
                      and key != "supplier_name"
                      and (f.mandatory or strength == n))
            if proven:
                if key == "item_name" and f.matched:
                    f.att_value = self._text(rival["value"])
                    f.note = f"Item Description: ERP '{f.erp_value}', PI is another item: {f.att_value}. Please correct."
                    f.say = (remark.item(f.erp_value), remark.item(f.att_value))
                f.matched, f.unclear = False, False
                if key in FIGURES or key == "discount_charge":
                    f.say = None                # said with the value that was proven, set here
                    f.att_value = rival["value"].isoformat() if hasattr(rival["value"], "isoformat") else rival["value"]
                    f.note = (f"{f.label}: ERP {N._fmt(f.erp_value)}, PI {N._fmt(f.att_value)}. Please correct.")
                f.note = (f.note + f" (scan: the same in {strength} of {n} readings, {sure:.0f}% sure)").strip()
                continue
            f.matched, f.unclear = False, True
            shown = [f"{self._text(g['value'])} ({len(g['in'])}x)" for g in v["other"][:3]]
            if v["yes"]:
                shown.insert(0, f"as in the ERP ({len(v['yes'])}x)")
            f.note = (f"{f.label}: not certain in this scan. Read: {', '.join(shown)}; not readable in {v['blank']} of {n}."
                      if shown else f"{f.label}: could not be read in this scan.")
        checked = [f for f in mr.field_results if f.checked or f.mandatory]
        for f in checked:
            if f.field_key == "total_amount" and f.matched:
                engine.other_currency(self.erp, base, self.cfg, f)
        by = {f.field_key: f for f in checked}
        rate = by.get("item_rate")
        if rate is not None and rate.unclear and not self._votes("item_rate")["other"] and all(
                by[k].matched for k in ("item_quantity", "total_amount") if k in by) and "total_amount" in by:
            # as for a typed PI whose lines are split differently: quantity and amount agree in total
            rate.matched, rate.unclear = True, False
            rate.note = "The line rates could not all be read; total quantity and total amount are confirmed."
        number = next((f for f in checked if f.field_key == "pi_number"), None)
        wrong = [f for f in checked if not f.matched and not f.unclear]
        mr.passed = all(f.matched for f in checked)
        # a difference only counts against the supplier when this certainly is the document of this PI
        # and only when one of the mandatory criteria is among the proven ones
        mr.review = not mr.passed and (not any(f.mandatory for f in wrong) or number is None or number.unclear)
        mr.build_remark()
        self.document = base
        return mr

    @staticmethod
    def _text(v):
        if hasattr(v, "isoformat"):
            return v.isoformat()
        if isinstance(v, tuple):
            return ", ".join(f"{x[1]}% {x[0].lower()}" if isinstance(x, tuple) else str(x) for x in v)
        return N._fmt(v)

    # --- the record ---------------------------------------------------------------------------------
    def _cloth(self) -> list:
        """Composition and weight (GSM) of the fabric, as each reading shows them. For information: the
        composition decides under Item Description, and a different weight is only noted."""
        out = []
        for label, read in (("Fabric composition", lambda t: self._text(tuple(sorted(
                (k, round(v)) for k, v in N.fabric_composition(t).items()))) if N.fabric_composition(t) else ""),
                ("Fabric weight (GSM)", lambda t: str(fabric_specs(t).get("weight") or ""))):
            want = sorted({read(engine._line_text(l)) for l in self.erp.lines} - {""})
            if not want:
                continue
            seen: dict = {}
            for d in self.docs:
                texts = [engine._line_text(l) for l in d.lines] or (d.raw_text or "").splitlines()
                for x in {read(t) for t in texts} - {""} or {None}:
                    seen[x] = seen.get(x, 0) + 1
            agree, other = sum(n for x, n in seen.items() if x in want), {x: n for x, n in seen.items() if x and x not in want}
            steady = not agree and len(other) == 1 and max(other.values()) >= self.rule["min_readings"]
            out.append({"field": label, "label": label,
                        "state": "match" if agree and not other else "note" if steady else "unclear",
                        "erp": "; ".join(want), "agree_with_erp": agree, "readings": len(self.docs), "unread": seen.get(None, 0),
                        "others": [{"value": x, "times": n} for x, n in sorted(other.items(), key=lambda i: -i[1])[:4]],
                        "confidence": round(sum(r.conf for r in self.scan.readings) / max(1, len(self.scan.readings)), 1),
                        "enlarged": [], "note": ""})
        return out

    def evidence(self, mr) -> dict:
        """Everything behind the verdict, for the report and the audit folder."""
        fields = []
        for f in mr.field_results:
            if not (f.checked or f.mandatory) or (f.matched and f.erp_value == "per-line" and f.field_key != "item_rate"):
                continue                    # nothing to compare: the ERP does not state it
            v = self._votes(f.field_key)
            top = v["other"][0] if v["other"] else None
            agree = v["yes"] if f.matched or not top else top["in"]
            value = getattr(self.erp, FIGURES[f.field_key]) if f.matched and f.field_key in FIGURES else (
                top["value"] if top else None)
            fields.append({
                "field": f.field_key, "label": f.label,
                "state": "match" if f.matched else "unclear" if f.unclear else "mismatch",
                "erp": self._text(f.erp_value) if not isinstance(f.erp_value, list) else ", ".join(map(str, f.erp_value)),
                "agree_with_erp": len(v["yes"]), "readings": v["n"], "unread": v["blank"],
                "others": [{"value": self._text(g["value"]), "times": len(g["in"])} for g in v["other"]],
                "confidence": self._confidence(f.field_key, value, agree) if agree and value is not None else (
                    self._confidence("", None, agree) if agree else 0.0),
                "enlarged": [{"read": "as in the ERP" if k == "erp" else "something else" if k == "?" else self._text(k),
                              "times": len(c), "confidence": round(sum(c) / len(c), 1)}
                             for k, c in (self.seen_again.get(f.field_key) or {}).items()],
                "note": f.note})
        fields += self._cloth()
        return {"readings": [{"name": nm, "confidence": (self._reading(i).conf if self._reading(i) else None)}
                             for i, nm in enumerate(self.names)],
                "noise": round(self.scan.noise, 2), "rule": self.rule, "fields": fields}


def compare_scan(erp, att, cfg=None, pi_type: PIType = None, extra_texts=()):
    """(attachment as finally read, MatchResult, evidence) for an attachment that carries a ``scan``."""
    cfg = cfg or engine.load_config()
    chk = ScanCheck(erp, att.scan, cfg, pi_type or erp.pi_type or PIType.ACCESSORIES, extra_texts)
    mr = chk.run()
    doc = replace(chk.document, scan=att.scan)
    doc.warnings = [w for w in att.warnings if "unclear" not in w]
    for f in mr.field_results:              # what the readings confirmed together is known for this document
        name = FIGURES.get(f.field_key)
        if name and f.matched and (getattr(doc, name) in _BLANK or f.att_value == f.erp_value):
            setattr(doc, name, getattr(erp, name))
    return doc, mr, chk.evidence(mr)
