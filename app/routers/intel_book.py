"""Lending Intelligence — loan-book pages: collections, npa, alloc, limits, economics.

Mounted in app/main.py at /api/intel (viewer role). Each GET adds
`require_permission("dash.<key>")`; writes need the matching `.edit` key.
Request handling: app/routers/_intel_common.py. Logic: app/services/intel_<key>.py.

PAGE_EXTRAS / PAGE_MAX_DAYS declare each page's own query parameters and range
cap; PAGE_PREPARE adds the derived keys a page's cache key needs (data-version
tokens of the qcm tables it reads), so the Excel export job builds the same f.

Writes (ports of the portal's forms, Mis_portal_manish/app.py:801-842 + intel.html pageBar):
    GET    /alloc/template          allocation upload format (CSV)       dash.alloc
    GET    /alloc/unmapped?within=  unpaid due cases with no allocation  dash.alloc.edit
    POST   /alloc/upload            multipart CSV / XLSX                 dash.alloc.edit
    POST   /expenses                {day, category, description, amount} dash.expenses.edit
    DELETE /expenses/{id}                                                dash.expenses.edit
    PUT    /limits                  {lender_limits: [{lender, limit, effective_from}]}  dash.limits.edit
    POST   /collections/target      {month, coll_amount}                 dash.rules.edit
    PUT    /npa/default             {npa_days}                           dash.rules.edit
"""
from __future__ import annotations


from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, Response, UploadFile

from app.core.cache import cached_endpoint
from app.core.dependencies import require_permission
from app.core.roles import UserPrincipal
from app.repositories import intel_alloc as alloc_repo
from app.repositories import intel_expenses as exp_repo
from app.routers._intel_common import (
    choice, envelope, integer, key_of, month, require_ready, resolve_filters, text,
)
from app.services import _intel_rules as R
from app.services import audit
from app.utils.dates import now_ist
from app.services import (
    intel_alloc, intel_book_common, intel_collections, intel_economics, intel_limits, intel_npa,
)

router = APIRouter()

_SOURCES = ("journey_facts", "loan_book")

# as_of (11-Dec-2026): the book as of now (default) or as of the end of the selected range
AS_OF = choice("now", "range_end", default="now")

PAGE_EXTRAS: dict = {
    "collections": {"buckets": text(60, r"[0-9 ,]+"), "npa_days": integer(1, 720),
                    "month": month(default_today=False), "as_of": AS_OF},
    "npa": {"npa_days": integer(1, 720), "grain": choice("daily", "monthly", "yearly"),
            "limit": integer(1, 5000), "as_of": AS_OF},
    "alloc": {"grain": choice("daily", "monthly"), "as_of": AS_OF},
    "limits": {"npa_days": integer(1, 720)},
    "economics": {},
}
PAGE_MAX_DAYS: dict = {}


def _with(f: dict, **tokens) -> dict:
    return {**f, **tokens}


PAGE_PREPARE: dict = {
    "collections": lambda f: _with(f, _tv=intel_book_common.data_version("intel_daily_targets", "uploaded_at")),
    "alloc": lambda f: _with(f, _av=intel_book_common.data_version("collection_allocations", "uploaded_at"),
                             _uv=intel_book_common.data_version("intel_upload_log", "uploaded_at")),
    "economics": lambda f: _with(f, _ev=intel_book_common.data_version("intel_expenses", "created_at")),
}


def _f(request: Request, key: str) -> dict:
    f = resolve_filters(request, PAGE_EXTRAS[key], PAGE_MAX_DAYS.get(key, 400))
    require_ready(*_SOURCES)
    prep = PAGE_PREPARE.get(key)
    return prep(f) if prep else f


# ── Pages ────────────────────────────────────────────────────────────────────

@router.get("/collections", dependencies=[Depends(require_permission("dash.collections"))])
def get_collections(request: Request):
    """Servicing & collections (portal ops.page_collections). buckets, npa_days, month."""
    f = _f(request, "collections")
    return cached_endpoint(f"intel_collections_{key_of(f)}", lambda: envelope(f, intel_collections.page))


@router.get("/npa", dependencies=[Depends(require_permission("dash.npa"))])
def get_npa(request: Request):
    """NPA (portal ops.page_npa). npa_days, grain = daily | monthly | yearly, limit."""
    f = _f(request, "npa")
    return cached_endpoint(f"intel_npa_{key_of(f)}", lambda: envelope(f, intel_npa.page))


@router.get("/alloc", dependencies=[Depends(require_permission("dash.alloc"))])
def get_alloc(request: Request):
    """Collection allocation (portal ops.page_alloc). grain = daily | monthly."""
    f = _f(request, "alloc")
    return cached_endpoint(f"intel_alloc_{key_of(f)}", lambda: envelope(f, intel_alloc.page))


@router.get("/limits", dependencies=[Depends(require_permission("dash.limits"))])
def get_limits(request: Request):
    """Lender limits (portal ops.page_limits). npa_days."""
    f = _f(request, "limits")
    return cached_endpoint(f"intel_limits_{key_of(f)}", lambda: envelope(f, intel_limits.page))


@router.get("/economics", dependencies=[Depends(require_permission("dash.economics"))])
def get_economics(request: Request):
    """Revenue & expenses (portal metrics.page_economics incl. charges and manual expenses)."""
    f = _f(request, "economics")
    return cached_endpoint(f"intel_economics_{key_of(f)}", lambda: envelope(f, intel_economics.page),
                           heavy=True)


# ── Allocation files ─────────────────────────────────────────────────────────

def _csv(text_: str, name: str) -> Response:
    return Response(text_.encode("utf-8"), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/alloc/template", dependencies=[Depends(require_permission("dash.alloc"))])
def alloc_template():
    return _csv(alloc_repo.template_csv(), "QM_collection_allocation_format.csv")


@router.get("/alloc/unmapped")
def alloc_unmapped(request: Request, within: int = Query(0, ge=0, le=365),
                   principal: UserPrincipal = Depends(require_permission("dash.alloc.edit"))):
    require_ready(*_SOURCES)
    body, n = intel_alloc.unmapped_csv(within)
    audit.write("intel.alloc.unmapped_download", "ok", request=request, actor=principal,
                metadata={"within": within, "rows": n})
    return _csv(body, f"QM_unmapped_cases_{now_ist():%d%b_%H%M}.csv")


@router.post("/alloc/upload")
async def alloc_upload(request: Request, file: UploadFile = File(...),
                       principal: UserPrincipal = Depends(require_permission("dash.alloc.edit"))):
    data = await file.read()
    if not data:
        raise HTTPException(400, "empty file")
    try:
        res = alloc_repo.upload(data, intel_alloc.known_loan_numbers(), principal.username)
    except ValueError as e:
        raise HTTPException(400, f"Could not read the file: {e}")
    audit.write("intel.alloc.upload", "ok", request=request, actor=principal,
                metadata={k: res[k] for k in ("new", "changed", "unassigned", "unchanged", "batch")}
                | {"errors": len(res["errors"])})
    return res


# ── Expenses ─────────────────────────────────────────────────────────────────

@router.post("/expenses")
def expense_add(request: Request, payload: dict = Body(...),
                principal: UserPrincipal = Depends(require_permission("dash.expenses.edit"))):
    try:
        amount = float(payload.get("amount"))
        exp_repo.add(payload.get("day"), payload.get("category"), payload.get("description"),
                     amount, principal.username)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e) or "invalid expense")
    audit.write("intel.expense.add", "ok", request=request, actor=principal,
                metadata={"day": str(payload.get("day"))[:10], "category": str(payload.get("category"))[:80],
                          "amount": amount})
    return {"ok": True}


@router.delete("/expenses/{eid}")
def expense_delete(eid: int, request: Request,
                   principal: UserPrincipal = Depends(require_permission("dash.expenses.edit"))):
    n = exp_repo.delete(eid)
    if not n:
        raise HTTPException(404, "expense not found")
    audit.write("intel.expense.delete", "ok", request=request, actor=principal, metadata={"id": eid})
    return {"ok": True}


# ── Rules-backed settings ────────────────────────────────────────────────────

def _rules_update(request, principal, patch: dict, action: str, note: str):
    try:
        R.update(patch, who=principal.username, note=note)
    except ValueError as e:
        raise HTTPException(400, f"invalid rules: {e}")
    audit.write(action, "ok", request=request, actor=principal, metadata=patch)
    return {"ok": True, "rules_version": R.version()}


@router.put("/limits")
def limits_save(request: Request, payload: dict = Body(...),
                principal: UserPrincipal = Depends(require_permission("dash.limits.edit"))):
    rows = payload.get("lender_limits")
    if not isinstance(rows, list):
        raise HTTPException(400, "lender_limits must be a list of {lender, limit, effective_from}")
    return _rules_update(request, principal, {"lender_limits": rows}, "intel.limits.save", "lender limits")


@router.post("/collections/target")
def collection_target_save(request: Request, payload: dict = Body(...),
                           principal: UserPrincipal = Depends(require_permission("dash.rules.edit"))):
    m = month(default_today=False)(payload.get("month"), "month")
    if not m:
        raise HTTPException(400, "month (YYYY-MM) is required")
    try:
        amt = float(payload.get("coll_amount"))
    except (TypeError, ValueError):
        raise HTTPException(400, "coll_amount must be a number")
    if amt < 0:
        raise HTTPException(400, "coll_amount must be ≥ 0")
    cur = dict((R.current().get("targets") or {}).get(m) or {})
    cur["coll_amount"] = amt
    return _rules_update(request, principal, {"targets": {m: cur}}, "intel.collection_target.save",
                         f"collection target {m}")


@router.put("/npa/default")
def npa_default_save(request: Request, payload: dict = Body(...),
                     principal: UserPrincipal = Depends(require_permission("dash.rules.edit"))):
    n = integer(1, 720)(payload.get("npa_days"), "npa_days")
    if n is None:
        raise HTTPException(400, "npa_days is required")
    return _rules_update(request, principal, {"npa_days": n}, "intel.npa_days.save", f"NPA days = {n}")
