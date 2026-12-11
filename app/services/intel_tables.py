"""Registry of paged record-list tables on the intel pages.

Each entry: (page key, table id) -> (service module, page function, spec).
The page function has the signature `fn(f, req: PageReq) -> envelope` and
pages in the database (app/services/_paging.py). Used by
app/routers/intel_tables.py (GET /api/intel/<page>/table/<id>) and by the
Excel export (all rows of a paged table, fetched page by page).
"""
from __future__ import annotations

import importlib
from typing import Callable

from app.services import _paging as PG

# (page, table_id) -> (module, page-function name, spec attribute name)
_TABLES: dict[tuple[str, str], tuple[str, str, str]] = {
    ("repeat", "repaid_customers"): ("app.services.intel_repeat", "detail_page", "DETAIL_SPEC"),
    ("leads", "journeys"): ("app.services.intel_leads", "table_page", "TABLE_SPEC"),
    ("npa", "npa_accounts"): ("app.services.intel_npa", "detail_page", "DETAIL_SPEC"),
    ("alloc", "alloc_history"): ("app.services.intel_alloc", "history_page", "HISTORY_SPEC"),
    ("alloc", "upload_log"): ("app.services.intel_alloc", "log_page", "LOG_SPEC"),
    ("economics", "expenses"): ("app.services.intel_economics", "expenses_page", "EXPENSES_SPEC"),
    ("campaigns", "campaigns"): ("app.services.intel_campaigns", "campaigns_page", "CAMPAIGNS_SPEC"),
    ("infunnel", "list"): ("app.services.intel_infunnel", "table_page", "TABLE_SPEC"),
}


def lookup(page: str, table_id: str) -> tuple[Callable, PG.TableSpec] | None:
    ent = _TABLES.get((page, table_id))
    if ent is None:
        return None
    mod = importlib.import_module(ent[0])
    return getattr(mod, ent[1]), getattr(mod, ent[2])


def cached_rows(page: str, table_id: str, f: dict, build: Callable[[], list[dict]]) -> list[dict]:
    """The full COMPUTED row list of a Python-built table (cleaned, JSON-safe),
    cached per filter set (same key scheme as the page, incl. the rules
    version and the page's data-version keys), so paging through it does not
    recompute the loan-book ledger on every request."""
    from app.core import cache
    from app.routers._intel_common import key_of
    return cache.cached(f"intel_tblrows_{page}_{table_id}_{key_of(f)}", build)


def tables() -> list[tuple[str, str]]:
    return list(_TABLES)


def all_rows(page: str, table_id: str, f: dict, q: dict | None = None):
    """Every row of a paged table (exports / CSV), in its sort order, fetched
    100 rows per statement."""
    fn, spec = lookup(page, table_id)
    req = PG.parse(q or {}, spec)
    return PG.iter_all(lambda r: fn(f, r), req)
