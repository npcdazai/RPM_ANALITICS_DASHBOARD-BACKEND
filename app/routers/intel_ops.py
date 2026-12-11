"""Lending Intelligence — records pages: leads, standards, api, rules, meta.

Mounted in app/main.py at /api/intel (viewer role). Each route adds its own
`require_permission("dash.<key>")`; writes add the matching `.edit` key and
write an audit row. Request handling: app/routers/_intel_common.py. Logic:
app/services/intel_<key>.py.

PAGE_EXTRAS / PAGE_MAX_DAYS / PAGE_PREPARE let other callers (the Excel export
job) validate and prepare filters exactly like these routes.
"""
from datetime import date, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from app.core.cache import cached_endpoint
from app.core.dependencies import require_permission
from app.core.roles import UserPrincipal
from app.routers._intel_common import (
    envelope, integer, key_of, require_ready, resolve_filters, text,
)
from app.services import audit
from app.services import _intel_rules as R
from app.services import intel_api, intel_leads, intel_meta, intel_rules, intel_standards

router = APIRouter()

PAGE_EXTRAS: dict = {
    "leads": {
        "q": text(80),
        "page": integer(1, 100000),
        "limit": integer(20, 100, default=20),
        # keyset cursor returned as `next_after`: "<signup epoch µs>.<journey_id>" (URL-safe)
        "after": text(60, r"\d{1,20}\.[0-9a-zA-Z]{1,24}"),
    },
    "standards": {},
    "api": {},
}
PAGE_MAX_DAYS: dict = {}
API_MAX_DAYS = 31      # lender-call scans stay bounded; longer ranges are clamped, not refused (I3)


def _leads_prepare(f: dict, principal: UserPrincipal | None) -> dict:
    """Unmasked phones only with dash.leads.pii; part of f so the cache key
    separates masked and unmasked responses."""
    f["pii"] = bool(principal is not None and principal.has_permission("dash.leads.pii"))
    return f


PAGE_PREPARE: dict = {"leads": _leads_prepare}


def _f(request: Request, key: str) -> dict:
    return resolve_filters(request, PAGE_EXTRAS[key], PAGE_MAX_DAYS.get(key, 400))


@router.get("/leads")
def get_leads(request: Request, principal: UserPrincipal = Depends(require_permission("dash.leads"))):
    """Lead explorer (portal metrics.page_leads), keyset-paginated: pass the
    response's `next_after` as `after` for the next page."""
    f = _leads_prepare(_f(request, "leads"), principal)
    require_ready("journey_facts")
    return cached_endpoint(f"intel_leads_{key_of(f)}", lambda: envelope(f, intel_leads.page))


@router.get("/standards", dependencies=[Depends(require_permission("dash.standards"))])
def get_standards(request: Request):
    """Standards vs actual (portal ops.page_standards)."""
    f = _f(request, "standards")
    require_ready("journey_facts", "loan_book")
    return cached_endpoint(f"intel_standards_{key_of(f)}", lambda: envelope(f, intel_standards.page))


@router.put("/standards")
def put_standards(request: Request, payload: dict = Body(...),
                  principal: UserPrincipal = Depends(require_permission("dash.standards.edit"))):
    """Body {"standards": {key: {value, direction}}, "note"?}."""
    st = payload.get("standards")
    if not isinstance(st, dict):
        raise HTTPException(422, "body must be {\"standards\": {key: {value, direction}}}")
    unknown = set(st) - {k for k, *_ in intel_standards.STANDARDS}
    if unknown:
        raise HTTPException(422, f"unknown standard(s): {', '.join(sorted(unknown))}")
    try:
        saved = R.update({"standards": st}, who=principal.username, note=payload.get("note") or "standards")
    except ValueError as e:
        raise HTTPException(422, f"invalid standards: {e}")
    audit.write("intel.standards.save", "ok", request=request, actor=principal,
                metadata={"keys": sorted(st), "version": R.version()})
    return {"ok": True, "standards": intel_standards.standards_meta(saved)}


@router.get("/api", dependencies=[Depends(require_permission("dash.api"))])
def get_api(request: Request):
    """API monitoring (portal ops.page_api). I3 (11-Dec-2026): a range longer
    than 31 days is clamped to its last 31 days with a note (was HTTP 400)."""
    f = clamp_range(_f(request, "api"), API_MAX_DAYS)
    return cached_endpoint(f"intel_api_{key_of(f)}", lambda: _with_clamp_note(f, envelope(f, intel_api.page)),
                           heavy=True)


def clamp_range(f: dict, max_days: int) -> dict:
    """Keep the last `max_days` days of f's range; remember what was asked."""
    d0, d1 = date.fromisoformat(f["d0"]), date.fromisoformat(f["d1"])
    if (d1 - d0).days + 1 > max_days:
        f = {**f, "requested_d0": f["d0"], "d0": (d1 - timedelta(days=max_days - 1)).isoformat()}
    return f


def _with_clamp_note(f: dict, out: dict) -> dict:
    if f.get("requested_d0"):
        out["notice"] = (f"API monitoring covers at most {API_MAX_DAYS} days: showing {f['d0']} to {f['d1']} "
                         f"(you picked {f['requested_d0']} to {f['d1']}).")
        out["needs"] = [*(out.get("needs") or []),
                        {"item": "Range clamped", "why": out["notice"], "how": "pick 31 days or fewer"}]
    return out


@router.get("/rules", dependencies=[Depends(require_permission("dash.rules"))])
def get_rules():
    """Current commercial rules + save history (portal GET /api/intel/rules)."""
    return intel_rules.page()


@router.post("/rules")
def post_rules(request: Request, payload: dict = Body(...),
               principal: UserPrincipal = Depends(require_permission("dash.rules.edit"))):
    """Body {"rules": {...}, "note"?}. Saves a new version; every intel page's
    cache key changes with it."""
    rules = payload.get("rules")
    if not isinstance(rules, dict):
        raise HTTPException(422, "body must be {\"rules\": {...}, \"note\": \"...\"}")
    note = (payload.get("note") or "")[:300] or None
    try:
        saved = intel_rules.save(rules, who=principal.username, note=note)
    except ValueError as e:
        raise HTTPException(422, f"invalid rules: {e}")
    audit.write("intel.rules.save", "ok", request=request, actor=principal,
                metadata={"note": note, "version": R.version()})
    return {"ok": True, "rules": saved, "version": R.version()}


@router.get("/meta")
def get_meta():
    """Slicer lists, freshness and standards for every intel page (viewer role)."""
    require_ready("journey_facts")
    return cached_endpoint(f"intel_meta_r{R.version()}", intel_meta.page)
