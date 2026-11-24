"""Monthly period page — Mis_portal_manish/intel/metrics.py PAGES["monthly"] = page_period(f, "monthly")."""
from app.services.intel_period import page_period


def page(f: dict) -> dict:
    return page_period(f, "monthly")
