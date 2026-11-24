"""Daily period page — Mis_portal_manish/intel/metrics.py PAGES["daily"] = page_period(f, "daily")."""
from app.services.intel_period import page_period


def page(f: dict) -> dict:
    return page_period(f, "daily")
