"""Commercial rules page — Mis_portal_manish/app.py:741-755 (/api/intel/rules GET/POST).

"Which sharing and commission rules drive every number?"

The rules themselves live in app/services/_intel_rules.py (qcm.intel_rules);
this module only shapes the page payload. The portal has no page function for
it (the browser renders a form from {rules, history}).
"""
from app.services import _intel_rules as R

# Keys added by _intel_rules for internal use / Executive Overview back-compat;
# not part of the editable document.
_INTERNAL = ("pf_rate", "partner_af_share", "partner_window_days")


def editable(rules: dict) -> dict:
    return {k: v for k, v in rules.items() if not k.startswith("_") and k not in _INTERNAL}


def page(f: dict | None = None) -> dict:
    cur = R.current()
    return {"rules": editable(cur), "history": R.history(),
            "saved_at": cur.get("_saved_at"), "saved_by": cur.get("_saved_by"),
            "version": cur.get("_version"),
            "lender_aliases": R.LENDER_ALIASES}


def save(rules: dict, who: str | None, note: str | None) -> dict:
    """Validate + save. Raises ValueError on invalid input."""
    return editable(R.save(rules, who=who, note=note))
