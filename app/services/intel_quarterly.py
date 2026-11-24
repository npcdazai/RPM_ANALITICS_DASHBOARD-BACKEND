"""Quarterly period page — Mis_portal_manish/intel/metrics.py PAGES["quarterly"] = page_period(f, "quarterly")."""
from app.services.intel_period import page_period


def page(f: dict) -> dict:
    return page_period(f, "quarterly")
