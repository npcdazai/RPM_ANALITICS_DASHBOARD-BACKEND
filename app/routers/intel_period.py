"""Lending Intelligence — period pages: daily, monthly, quarterly, yearly, target, forecast.

Mounted in app/main.py at /api/intel (viewer role). Each route adds its own
`require_permission("dash.<key>")`; target writes need `dash.targets.edit`.
Request handling: app/routers/_intel_common.py. Logic: app/services/intel_<key>.py.

PAGE_EXTRAS / PAGE_MAX_DAYS declare each page's own query parameters (names
and values exactly as the portal's page bar, static/intel.html) and range cap,
so other callers (the Excel export job) validate exactly like the routes.

Target writes (portal app.py:774-798 + the "Save target" form):
    GET  /target/template?month=YYYY-MM   day-wise target CSV for the month
    POST /target/upload                   multipart CSV / .xlsx (date + metric columns)
    POST /target/clear?month=YYYY-MM      delete the month's uploaded day-wise targets
    PUT  /target/inputs                   monthly inputs → commercial rules (targets[month])
"""
from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, Response, UploadFile

from app.core.cache import cached_endpoint
from app.core.dependencies import require_permission
from app.core.roles import UserPrincipal
from app.repositories import intel_targets
from app.routers._intel_common import (
    choice, envelope, integer, iso_date, key_of, month, require_ready, resolve_filters,
)
from app.services import (
    _intel_rules as R, audit, intel_daily, intel_forecast, intel_monthly, intel_quarterly, intel_target,
    intel_yearly,
)
from app.services.intel_period import now_ist

router = APIRouter()

_FOLLOW = choice("7", "30")
_COMPLETE = choice("1", "true")
_MAX_UPLOAD_BYTES = 2 * 1024 * 1024

PAGE_EXTRAS: dict = {
    "daily": {"day": iso_date, "cmp": choice("dod", "wow", "mom", "best"),
              "best_by": choice("disbursed", "af_paid", "signups"), "hist": choice("7", "14", "30"),
              "follow": _FOLLOW, "complete_only": _COMPLETE},
    "monthly": {"month": month(default_today=False), "mode": choice("matched", "full"), "follow": _FOLLOW,
                "complete_only": _COMPLETE},
    "quarterly": {"quarter": iso_date, "mode": choice("matched", "full"), "follow": _FOLLOW,
                  "complete_only": _COMPLETE},
    "yearly": {"year_type": choice("fy", "cy"), "year": integer(2020, 2100), "mode": choice("ytd", "full"),
               "complete_only": _COMPLETE},
    "target": {"month": month(default_today=False)},
    "forecast": {"horizon": choice("7", "15", "30"), "supply_adj": integer(-90, 200),
                 "price_adj": integer(-90, 200)},
}
PAGE_MAX_DAYS: dict = {}


def _f(request: Request, key: str) -> dict:
    return resolve_filters(request, PAGE_EXTRAS[key], PAGE_MAX_DAYS.get(key, 400))


@router.get("/daily", dependencies=[Depends(require_permission("dash.daily"))])
def get_daily(request: Request):
    """Daily · DoD / WoW (portal page_period 'daily'). day, cmp, best_by, hist, follow."""
    f = _f(request, "daily")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_daily_{key_of(f)}", lambda: envelope(f, intel_daily.page), heavy=True)


@router.get("/monthly", dependencies=[Depends(require_permission("dash.monthly"))])
def get_monthly(request: Request):
    """Monthly · MoM (portal page_period 'monthly'). month, mode (matched | full), follow."""
    f = _f(request, "monthly")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_monthly_{key_of(f)}", lambda: envelope(f, intel_monthly.page), heavy=True)


@router.get("/quarterly", dependencies=[Depends(require_permission("dash.quarterly"))])
def get_quarterly(request: Request):
    """Quarterly · QoQ, financial-year quarters (portal page_period 'quarterly').
    quarter = first day of the quarter (YYYY-MM-DD), mode, follow."""
    f = _f(request, "quarterly")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_quarterly_{key_of(f)}", lambda: envelope(f, intel_quarterly.page), heavy=True)


@router.get("/yearly", dependencies=[Depends(require_permission("dash.yearly"))])
def get_yearly(request: Request):
    """Yearly · YoY (portal page_period 'yearly'). year_type (fy | cy), year, mode (ytd | full)."""
    f = _f(request, "yearly")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_yearly_{key_of(f)}", lambda: envelope(f, intel_yearly.page), heavy=True)


@router.get("/target", dependencies=[Depends(require_permission("dash.target"))])
def get_target(request: Request):
    """Target vs Actual (portal page_target + day-wise wrapper). month = YYYY-MM.
    The day-wise upload table's version is part of the cache key."""
    f = _f(request, "target")
    require_ready("journey_facts")
    f["tv"] = intel_targets.version_token()
    # The page's "today" (running day / full days / remaining days) is the IST
    # date, so it is part of the key: the portal's cache rolls with its 15-min
    # data build, and an entry computed before IST midnight must not be served
    # after it while the DB is quiet.
    return cached_endpoint(f"intel_target_{key_of(f)}_{now_ist().date().isoformat()}",
                           lambda: envelope(f, intel_target.page))


@router.get("/forecast", dependencies=[Depends(require_permission("dash.forecast"))])
def get_forecast(request: Request):
    """Forecast & planning (portal page_forecast). horizon (7 | 15 | 30), supply_adj, price_adj (%)."""
    f = _f(request, "forecast")
    require_ready("journey_facts")
    return cached_endpoint(f"intel_forecast_{key_of(f)}", lambda: envelope(f, intel_forecast.page), heavy=True)


# ── Target writes ────────────────────────────────────────────────────────────

def _month_or_400(value: str | None) -> str:
    """YYYY-MM; blank = the current IST month (portal app.py:777
    `datetime.now(IST)`, not the server's local date)."""
    if value in (None, ""):
        return now_ist().strftime("%Y-%m")
    try:
        return month(default_today=True)(value, "month")
    except HTTPException as e:
        raise HTTPException(400, e.detail)


@router.get("/target/template")
def target_template(month_: str | None = Query(None, alias="month"),
                    principal: UserPrincipal = Depends(require_permission("dash.targets.edit"))):
    """Day-wise target CSV for the month: uploaded values where present, else
    the monthly target split equally (portal ops.target_template_csv)."""
    m = _month_or_400(month_)
    text, name = intel_target.template_csv(m)
    return Response(text.encode("utf-8"), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/target/upload")
async def target_upload(request: Request, file: UploadFile = File(...),
                        principal: UserPrincipal = Depends(require_permission("dash.targets.edit"))):
    """Upsert day-wise targets from a CSV / .xlsx (columns: date, signups, af,
    disb_count, disb_amount, coll_amount; blank cells skipped)."""
    data = await file.read(_MAX_UPLOAD_BYTES + 1)
    if len(data) > _MAX_UPLOAD_BYTES:
        raise HTTPException(413, "file too large (max 2 MB)")
    try:
        res = intel_target.upload(data, principal.username)
    except (ValueError, KeyError) as e:
        raise HTTPException(400, f"Could not read the file: {e}")
    audit.write("intel.targets.upload", "ok", request=request, actor=principal,
                metadata={"filename": (file.filename or "")[:120], **res})
    return res


@router.post("/target/clear")
def target_clear(request: Request, month_: str = Query(..., alias="month"),
                 principal: UserPrincipal = Depends(require_permission("dash.targets.edit"))):
    """Delete the uploaded day-wise targets of one month."""
    m = _month_or_400(month_)
    n = intel_target.clear(m)
    audit.write("intel.targets.clear", "ok", request=request, actor=principal, metadata={"month": m, "rows": n})
    return {"ok": True, "month": m, "deleted": n}


@router.put("/target/inputs")
def target_inputs(request: Request, payload: dict = Body(...),
                  principal: UserPrincipal = Depends(require_permission("dash.targets.edit"))):
    """Save the month's target inputs into the commercial rules
    (targets[month] = {disb_amount, ats, af_to_disb_pct, signup_to_af_pct, coll_amount}).
    Body: {"month": "YYYY-MM", "disb_amount": …, "ats": …, "af_to_disb_pct": …,
    "signup_to_af_pct": …, "coll_amount": …, "segments": [...]?, "note": "…"}.

    Same payload the portal's "Save target" posts (intel.html:326-327): all
    four inputs always sent, a blank one as 0 (JS `+''`), so a partial target
    is refused by the positive check (400) instead of being saved and then
    breaking the page's target chain; a blank Collection ₹ is 0 = removed."""
    m = _month_or_400(payload.get("month"))

    def _v(k):
        v = payload.get(k)
        return 0 if v in (None, "") else v

    t = {k: _v(k) for k in ("disb_amount", "ats", "af_to_disb_pct", "signup_to_af_pct")}
    t["coll_amount"] = _v("coll_amount") or 0
    # 11-Dec-2026: optional lender × fresh/repeat targets [{lender, ctype, disb_count, disb_amount, af}];
    # when present the overall amount / ATS (and AF→disb % if every segment has AF) are their sum.
    # Not sent (older client) = keep the month's saved segments; [] = remove them.
    segs = payload.get("segments")
    if segs is None:
        segs = ((R.current().get("targets") or {}).get(m) or {}).get("segments")
    if segs:
        if not isinstance(segs, list):
            raise HTTPException(400, "invalid target: segments must be a list")
        t["segments"] = segs
    try:
        clean = R.update({"targets": {m: t}}, who=principal.username,
                         note=(payload.get("note") or f"target {m}")[:200])
    except ValueError as e:
        raise HTTPException(400, f"invalid target: {e}")
    audit.write("intel.targets.inputs", "ok", request=request, actor=principal,
                metadata={"month": m, **{k: v for k, v in t.items() if k != "segments"},
                          "segments": len(t.get("segments") or [])})
    return {"ok": True, "month": m, "target": clean["targets"].get(m), "rules_version": R.version()}
