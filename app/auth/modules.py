"""Module catalogue: per-user feature allocation, separate from roles.

A user can open a dashboard page only when BOTH hold:
  * one of their roles grants the page permission (e.g. `dash.daily`), and
  * the page's module (e.g. `business`) is allocated to them.

`PERMISSION_MODULE` maps every page and write permission to its module.
`effective_permissions()` drops the permissions whose module is not
allocated, so every existing `require_permission` / `has_permission` check
enforces modules with no per-route change. Admin permissions (users.*,
roles.*, permissions.*, audit.view) belong to no module: the permission
alone decides.

Mirrored on the frontend in src/lib/modules.js (keys must match).
"""
from __future__ import annotations

from typing import Iterable, Optional

MODULES: list[dict] = [
    {"key": "overview",    "label": "Dashboard",          "group": "Overview",
     "description": "Home dashboard: today, hourly, month and platform summary"},
    {"key": "business",    "label": "Business",           "group": "Lending intelligence",
     "description": "Executive overview, Target vs Actual, Daily / Monthly / Quarterly / Yearly"},
    {"key": "sources",     "label": "Sources & lenders",  "group": "Lending intelligence",
     "description": "WhatsApp campaigns, channel performance, lender, channel x lender, limits"},
    {"key": "journey",     "label": "Journey",            "group": "Lending intelligence",
     "description": "Daily funnel, funnel & turnaround, AF & attribution, segments, repeat customers"},
    {"key": "collections", "label": "Collections",        "group": "Lending intelligence",
     "description": "Servicing & collections, NPA, collection allocation"},
    {"key": "money",       "label": "Money",              "group": "Lending intelligence",
     "description": "Revenue & expenses, forecast & planning"},
    {"key": "records",     "label": "Records",            "group": "Lending intelligence",
     "description": "Lead explorer, standards, API monitoring, commercial rules"},
    {"key": "analytics",   "label": "Analytics",          "group": "Classic dashboards",
     "description": "Conversion funnel, campaign, UTM, drop-off, credit score, BRE"},
    {"key": "metrics",     "label": "Key metrics",        "group": "Classic dashboards",
     "description": "Sign-ups, profile, fees, disbursements, rejections, repayments"},
    {"key": "admin",       "label": "Administration",     "group": "Admin",
     "description": "Users, roles, permissions and the audit log (each still needs its permission)"},
]

MODULE_KEYS: tuple[str, ...] = tuple(m["key"] for m in MODULES)
_MODULE_SET = frozenset(MODULE_KEYS)

# New users get every feature module; `admin` is granted explicitly.
DEFAULT_MODULES: tuple[str, ...] = tuple(k for k in MODULE_KEYS if k != "admin")

_PAGES_BY_MODULE: dict[str, tuple[str, ...]] = {
    "overview":    ("dash.overview",),
    "business":    ("dash.executive_overview", "dash.target", "dash.daily", "dash.monthly",
                    "dash.quarterly", "dash.yearly", "dash.targets.edit"),
    "sources":     ("dash.campaigns", "dash.channels", "dash.lender", "dash.matrix",
                    "dash.limits", "dash.limits.edit"),
    "journey":     ("dash.dayfunnel", "dash.funnel_tat", "dash.af", "dash.segments", "dash.repeat",
                    "dash.infunnel"),
    "collections": ("dash.collections", "dash.servicing_collections", "dash.npa", "dash.alloc",
                    "dash.alloc.edit", "dash.collections_mis", "dash.collections_mis.edit"),
    "money":       ("dash.economics", "dash.forecast", "dash.expenses.edit"),
    "records":     ("dash.leads", "dash.leads.pii", "dash.standards", "dash.standards.edit",
                    "dash.api", "dash.rules", "dash.rules.edit"),
    "analytics":   ("dash.funnel", "dash.campaign", "dash.utm", "dash.dropoff", "dash.credit",
                    "dash.bre"),
    "metrics":     ("dash.signups", "dash.kyc", "dash.fees", "dash.disbursements",
                    "dash.rejections", "dash.repayments"),
}

PERMISSION_MODULE: dict[str, str] = {
    perm: module for module, perms in _PAGES_BY_MODULE.items() for perm in perms
}


def module_for_permission(key: str) -> Optional[str]:
    """Module that must be allocated for `key` to apply, or None (no module gate)."""
    return PERMISSION_MODULE.get(key)


def sanitize_modules(keys: Optional[Iterable[str]]) -> list[str]:
    """Known keys only, de-duplicated, in catalogue order."""
    wanted = {str(k).strip() for k in (keys or []) if k is not None}
    return [k for k in MODULE_KEYS if k in wanted]


def unknown_modules(keys: Optional[Iterable[str]]) -> list[str]:
    return sorted({str(k).strip() for k in (keys or [])} - _MODULE_SET)


def effective_permissions(permissions: Iterable[str], modules: Optional[Iterable[str]]) -> frozenset[str]:
    """Role-granted permissions minus those whose module is not allocated.

    `modules=None` means modules are not enforced (pre-migration-015 database,
    or the env-fallback user who has no row), so every permission applies."""
    perms = frozenset(permissions or ())
    if modules is None:
        return perms
    allocated = frozenset(modules)
    return frozenset(p for p in perms
                     if (m := PERMISSION_MODULE.get(p)) is None or m in allocated)
