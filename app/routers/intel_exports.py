"""Lending Intelligence — queued exports (INTEL_PORT_PLAN.md §0.7).

    POST /api/intel/export/leads.csv          lead explorer rows (CSV)
    POST /api/intel/export/{page}             every table of a page (Excel)
    GET  /api/intel/export/jobs/{job_id}      status; download_url once done
    GET  /api/intel/export/jobs/{job_id}/file the file (only for the requester)

The export takes the SAME query parameters as the page and validates them with
the page router's own `PAGE_EXTRAS` / `PAGE_MAX_DAYS` / `PAGE_PREPARE`, so an
export can never be built from filters the page itself would reject. The
caller needs the page's permission. Files are built by app/workers/exports.py.
"""
from __future__ import annotations

import importlib
import inspect

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from app.core.roles import Role, UserPrincipal
from app.routers._intel_common import require_ready, resolve_filters
from app.routers.auth import require_auth
from app.services import audit, export_jobs as X

router = APIRouter()

_ROUTER_MODULES = ("intel_core", "intel_funnel", "intel_period", "intel_book", "intel_ops",
                   "intel_campaigns")
# Pages whose permission key is not dash.<page> (migrations 006 / 011).
_PERMISSION = {"overview": "dash.executive_overview", "funnel": "dash.funnel_tat"}
# Pages that read the loan book as well as the journey facts.
_BOOK_PAGES = {"collections", "npa", "alloc", "limits", "economics"}
_NOT_EXPORTABLE = {"meta", "rules"}


def _page_router(page: str):
    for name in _ROUTER_MODULES:
        mod = importlib.import_module(f"app.routers.{name}")
        if page in getattr(mod, "PAGE_EXTRAS", {}):
            return mod
    return None


def _prepare(mod, page: str, f: dict, principal: UserPrincipal) -> dict:
    fn = getattr(mod, "PAGE_PREPARE", {}).get(page)
    if fn is None:
        return f
    return fn(f, principal) if len(inspect.signature(fn).parameters) >= 2 else fn(f)


def _filters_for(page: str, request: Request, principal: UserPrincipal) -> dict:
    if page in _NOT_EXPORTABLE:
        raise HTTPException(404, f"{page} has no export")
    mod = _page_router(page)
    if mod is None:
        raise HTTPException(404, f"unknown page: {page[:40]!r}")
    perm = _PERMISSION.get(page, f"dash.{page}")
    if not principal.has_permission(perm):
        raise HTTPException(403, f"missing_permission: requires {perm!r}")
    f = resolve_filters(request, mod.PAGE_EXTRAS[page],
                        getattr(mod, "PAGE_MAX_DAYS", {}).get(page, 400))
    if page == "api":      # I3: clamped like the page (last 31 days), not refused
        f = mod.clamp_range(f, mod.API_MAX_DAYS)
    require_ready(*(("journey_facts", "loan_book") if page in _BOOK_PAGES else ("journey_facts",)))
    return _prepare(mod, page, f, principal)


def _enqueue(page: str, f: dict, request: Request, principal: UserPrincipal) -> dict:
    try:
        job_id = X.enqueue(page, f, principal.username)
    except X.QueueUnavailable as e:
        raise HTTPException(503, str(e))
    audit.write("intel.export_requested", "ok", request=request, actor=principal,
                metadata={"page": page, "job_id": job_id})
    return {"job_id": job_id, "status": "queued",
            "status_url": f"/api/intel/export/jobs/{job_id}"}


@router.post("/export/leads.csv")
def export_leads_csv(request: Request, principal: UserPrincipal = Depends(require_auth)):
    if not principal.has_permission("dash.leads"):
        raise HTTPException(403, "missing_permission: requires 'dash.leads'")
    mod = _page_router("leads")
    if mod is None:
        raise HTTPException(404, "lead explorer is not available")
    f = resolve_filters(request, mod.PAGE_EXTRAS["leads"],
                        getattr(mod, "PAGE_MAX_DAYS", {}).get("leads", 400))
    require_ready("journey_facts")
    f = _prepare(mod, "leads", f, principal)
    f["pii"] = principal.has_permission("dash.leads.pii")
    return _enqueue(X.LEADS_CSV, f, request, principal)


@router.post("/export/{page}")
def export_page(page: str, request: Request, principal: UserPrincipal = Depends(require_auth)):
    f = _filters_for(page, request, principal)
    return _enqueue(page, f, request, principal)


def _own_job(job_id: str, principal: UserPrincipal) -> dict:
    try:
        job = X.get_job(job_id)
    except X.QueueUnavailable as e:
        raise HTTPException(503, str(e))
    if not job or (job.get("user") != principal.username and principal.role < Role.SUPERADMIN):
        raise HTTPException(404, "no such export")
    return job


@router.get("/export/jobs/{job_id}")
def export_status(job_id: str, principal: UserPrincipal = Depends(require_auth)):
    job = _own_job(job_id, principal)
    out = {"job_id": job_id, "status": job.get("status"), "page": job.get("page"),
           "error": job.get("error") or None}
    if job.get("status") == "done":
        out["download_url"] = f"/api/intel/export/jobs/{job_id}/file"
        out["filename"] = job.get("filename")
    return out


@router.get("/export/jobs/{job_id}/file")
def export_file(job_id: str, principal: UserPrincipal = Depends(require_auth)):
    job = _own_job(job_id, principal)
    path = X.file_path(job) if job.get("status") == "done" else None
    if path is None:
        raise HTTPException(404, "file not ready or expired")
    media = "text/csv" if path.suffix == ".csv" else \
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return FileResponse(path, filename=job.get("filename") or path.name, media_type=media)
