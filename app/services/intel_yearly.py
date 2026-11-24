"""Yearly period page — Mis_portal_manish/intel/metrics.py PAGES["yearly"] = page_period(f, "yearly")."""
from app.services.intel_period import page_period


def page(f: dict) -> dict:
    return page_period(f, "yearly")
