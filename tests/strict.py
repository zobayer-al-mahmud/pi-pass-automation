"""The checklist with every field switched on, as it was until 27 Dec 2026. The optional checks still work when
somebody ticks them again, so they stay tested."""
from piauto.match.engine import load_config

ALL = load_config()
for _f in ALL["fields"].values():
    _f["check"] = True
ALL["mandatory_criteria"] = ["pi_number", "supplier_name", "pi_date", "item_name", "item_quantity", "total_amount"]
