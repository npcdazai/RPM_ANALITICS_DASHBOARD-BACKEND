"""Intel meta — Mis_portal_manish/app.py:727-738 (/api/intel/meta).

Slicer lists and freshness for every intel page: built_at, data_until,
refresh_seconds, first_signup, channels, families, lenders, rules_saved_at,
standards.

  * built_at   = last successful journey_facts refresh (the portal: last
                 in-memory rebuild).
  * data_until = latest signup in the facts (same as the portal).
  * refresh_seconds = how often the rollup worker refreshes (ROLLUP interval,
                 default 60 s; the portal rebuilt every 900 s).
"""
import os

from app.core.database import run_query
from app.services import _intel_rules as R
from app.services.intel_standards import standards_meta


def page(f: dict | None = None) -> dict:
    from app.routers._intel_common import facts_meta, meta_lists
    span = run_query("SELECT MIN(signup_at) AS first_signup, MAX(signup_at) AS data_until "
                     "FROM analytics.journey_facts")[0]
    fm = facts_meta()
    lists = meta_lists()
    rules = R.current()
    iso = lambda v: v.isoformat() if v is not None else None  # noqa: E731
    return {"built_at": fm.get("built_at"), "data_until": iso(span["data_until"]),
            "refresh_seconds": int(os.getenv("ROLLUP_INTERVAL_SECONDS", "60")),
            "first_signup": iso(span["first_signup"]),
            "channels": lists["channels"], "families": lists["families"], "lenders": lists["lenders"],
            "rules_saved_at": rules.get("_saved_at"), "rules_version": rules.get("_version"),
            "standards": standards_meta(rules)}
