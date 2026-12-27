"""Normalized data model shared by both sides of the comparison (ERP and attachment)."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict, replace
from datetime import date
from enum import Enum
from typing import Optional


class PIType(str, Enum):
    ACCESSORIES = "accessories"
    FABRIC = "fabric"


@dataclass
class LineItem:
    """One order/item line. Values are normalized: rate is per single UOM unit."""
    item_name: str = ""
    description: str = ""
    uom: str = ""                       # PCS, DZ, MTR, KG, YDS, CON...
    quantity: Optional[float] = None
    unit_rate: Optional[float] = None   # per single unit (rate-unit already normalized)
    amount: Optional[float] = None      # line total in USD
    # Fabric-only specs:
    consumption: Optional[float] = None
    construction: Optional[str] = None  # e.g. "40x40 / 133x72"
    width: Optional[str] = None         # e.g. "58/60"
    gsm: Optional[float] = None
    parts: list = field(default_factory=list, compare=False)     # (quantity, rate, amount) of each colour or size in one merged row

    def key_tuple(self):
        """Signature used to match lines across the two sides (order/desc differ)."""
        return (
            round(self.quantity, 2) if self.quantity is not None else None,
            round(self.unit_rate, 4) if self.unit_rate is not None else None,
            round(self.amount, 2) if self.amount is not None else None,
        )


@dataclass
class PIDocument:
    """A parsed Proforma Invoice, from the ERP preview or a supplier attachment."""
    source: str = ""                    # "erp" | "attachment"
    source_path: str = ""
    pi_type: PIType = PIType.ACCESSORIES

    pi_number: str = ""
    pi_date: Optional[date] = None
    supplier_name: str = ""

    total_quantity: Optional[float] = None
    quantity_note: str = ""                   # how the quantity was converted, shown in the report
    total_amount: Optional[float] = None      # grand total USD
    discount_charge: Optional[float] = None   # additional charge / discount, USD (0 if none)
    charge_note: str = ""                     # freight printed for information only, shown in the report
    currency: str = ""                        # detected currency code: USD, BDT, EUR... ("" = unknown)

    uoms: list = field(default_factory=list)  # distinct UOMs seen
    hs_codes: list = field(default_factory=list)  # distinct HS/tariff codes found (digits only)
    lines: list = field(default_factory=list) # List[LineItem]

    # parse diagnostics
    confidence: float = 1.0
    ocr: bool = False       # read from a scan or photo, where I/1 and O/0 can be confused
    picture: bool = False   # the pages are pictures; the text was put behind them by the scanner
    scan: object = field(default=None, repr=False, compare=False)   # extract.scan.Scan, for more readings
    warnings: list = field(default_factory=list)
    computed: list = field(default_factory=list)    # figures that are not printed but follow from the others
    second_text: str = field(default="", repr=False)    # a digital PDF read by a second, independent reader
    number_guess: bool = False  # the PI number stands behind a general caption ("REF NO."), not a PI number caption
    amount_conflict: str = ""   # the document states its own total in two ways that do not agree
    raw_text: str = ""

    def to_dict(self):
        d = asdict(replace(self, scan=None))
        d.pop("scan", None)
        d["pi_type"] = self.pi_type.value
        d["pi_date"] = self.pi_date.isoformat() if self.pi_date else None
        d.pop("raw_text", None)
        d.pop("second_text", None)
        return d


@dataclass
class FieldResult:
    field_key: str
    label: str
    erp_value: object
    att_value: object
    matched: bool
    checked: bool = True
    note: str = ""      # human remark fragment when mismatched or low-confidence
    mandatory: bool = False   # one of the mandatory pass criteria (all must match to PASS)
    unclear: bool = False     # a scan that cannot be read for certain here: never a remark to the supplier
    say: Optional[tuple] = None     # (ERP, PI, more lines) for the remark, where the values above are lists

    def remark(self) -> str:
        if self.matched or self.unclear or not self.checked:
            return ""
        if self.note:
            return self.note
        return f"{self.label}: ERP {_fmt(self.erp_value)}, PI {_fmt(self.att_value)}. Please correct."


@dataclass
class MathCheck:
    """One mathematical validation: a formula applied to source values, compared to a stated value.

    status is 'pass' (reconciles within tolerance), 'fail' (a genuine arithmetic discrepancy), or
    'manual' (the data to apply the formula is missing/ambiguous — flagged for human review, never a
    silent fail). operation is direct | sum | average | weighted_average | multiply | percentage |
    precision. Checks are evidence shown in the report; they never turn a matched field into a
    mismatch — they only let the engine RESCUE a field whose values reconcile mathematically.
    """
    key: str
    label: str
    operation: str
    formula: str
    source_values: list = field(default_factory=list)
    computed: Optional[float] = None
    stated: Optional[float] = None
    tolerance: Optional[float] = None
    status: str = "manual"          # "pass" | "fail" | "manual"
    note: str = ""
    side: str = "both"              # "erp" | "att" | "both"


@dataclass
class MathReport:
    """All mathematical validations for one PI (spec: math-validation layer)."""
    checks: list = field(default_factory=list)   # List[MathCheck]

    @property
    def passes(self):
        return [c for c in self.checks if c.status == "pass"]

    @property
    def fails(self):
        return [c for c in self.checks if c.status == "fail"]

    @property
    def manual(self):
        return [c for c in self.checks if c.status == "manual"]

    def summary(self) -> dict:
        return {"pass": len(self.passes), "fail": len(self.fails), "manual": len(self.manual)}


@dataclass
class MatchResult:
    pi_number: str
    pi_type: PIType
    passed: bool
    field_results: list = field(default_factory=list)  # List[FieldResult]
    remark: str = ""
    error: str = ""     # set when the PI could not be processed at all
    math: Optional[MathReport] = None   # mathematical validation detail (spec: math layer)
    review: bool = False    # not passed, but only because a scan cannot be read for certain

    @property
    def unclear(self):
        return [f for f in self.field_results if f.unclear]

    @property
    def mismatches(self):
        return [f for f in self.field_results if f.checked and not f.matched]

    @property
    def mandatory_mismatches(self):
        return [f for f in self.mismatches if f.mandatory]

    def build_remark(self) -> str:
        """Remark for the ERP send-back note: mandatory criteria first, then the rest."""
        ordered = self.mandatory_mismatches + [f for f in self.mismatches if not f.mandatory]
        parts = [f.remark() for f in ordered if f.remark()]
        self.remark = " ".join(parts)
        return self.remark

    def build_short_remark(self) -> str:
        """The remark for the merchant: every certain difference with both values (see match/remark.py)."""
        from .match import remark
        return remark.from_result(self)


def _fmt(v) -> str:
    if v is None:
        return "(blank)"
    if isinstance(v, float):
        s = f"{v:.4f}".rstrip("0").rstrip(".")
        return s if s else "0"
    return str(v)
