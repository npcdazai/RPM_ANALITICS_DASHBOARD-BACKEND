"""RapidMoney analytics — thin HTTP shell over app/services/rpm_analytics.py.

Mounted at /api/rpm. Every endpoint takes the same optional filters, so the
KPI cards, charts and tables on a page stay in step:

    date_from, date_to   IST days, inclusive (omit both for all history)
    lender               exact lender_name, as /lenders returns them
"""
from datetime import date

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, Response, UploadFile

from app.core.cache import cached_endpoint
from app.core.dependencies import require_permission
from app.core.roles import UserPrincipal
from app.core.rpm_db import RpmDbUnavailable
from app.services import (
    audit,
    rpm_analytics as svc,
    rpm_bi as bi,
    rpm_collections as coll,
    rpm_explorer as explorer,
    rpm_filters as bi_f,
    rpm_money as money,
    rpm_ops as ops,
    rpm_partners as partners,
    rpm_channels as channels_svc,
    rpm_repeat as repeat_svc,
    rpm_today as today_svc,
    rpm_performance as perf,
)

_MAX_TARGET_UPLOAD_BYTES = 2 * 1024 * 1024

router = APIRouter()


def _guard(fn):
    """RapidMoney is a separate server: report it as unavailable rather than
    as a generic 500, so the page can say which dependency is down."""
    try:
        return fn()
    except RpmDbUnavailable as exc:
        raise HTTPException(503, f"RapidMoney database unavailable: {exc}") from exc


def _key(name: str, date_from, date_to, lender) -> str:
    return f"rpm_{name}:{date_from}:{date_to}:{lender}"


@router.get("/overview")
def overview(date_from: str | None = Query(None), date_to: str | None = Query(None),
             lender: str | None = Query(None), channel: str | None = Query(None)):
    """Headline funnel and money: applications, approvals, disbursals, book."""
    return cached_endpoint(f"{_key('overview', date_from, date_to, lender)}:{channel}",
                           lambda: _guard(lambda: svc.overview(date_from, date_to, lender, channel)))


@router.get("/status-breakdown")
def status_breakdown(date_from: str | None = Query(None), date_to: str | None = Query(None),
                     lender: str | None = Query(None), channel: str | None = Query(None)):
    """Every loan state with applications, distinct customers and share."""
    return cached_endpoint(f"{_key('status', date_from, date_to, lender)}:{channel}",
                           lambda: _guard(lambda: svc.status_breakdown(date_from, date_to, lender, channel)))


@router.get("/lenders/performance")
def lender_performance(date_from: str | None = Query(None), date_to: str | None = Query(None), channel: str | None = Query(None)):
    """One row per lender. Not lender-filtered -- it IS the lender comparison."""
    return cached_endpoint(f"{_key('lenderperf', date_from, date_to, None)}:{channel}",
                           lambda: _guard(lambda: svc.lender_performance(date_from, date_to, channel)))


@router.get("/trends/daily")
def daily_trend(date_from: str | None = Query(None), date_to: str | None = Query(None),
                lender: str | None = Query(None), channel: str | None = Query(None)):
    """Applications and disbursals per IST day, each on its own event date."""
    return cached_endpoint(f"{_key('daily', date_from, date_to, lender)}:{channel}",
                           lambda: _guard(lambda: svc.daily_trend(date_from, date_to, lender, channel)))


@router.get("/filters")
def filters():
    """What the UI needs to build its controls: lenders and the data span."""
    return cached_endpoint("rpm_filters", lambda: _guard(lambda: {
        "lenders": svc.lenders(),
        "span": svc.data_span(),
        "statuses": list(svc.DISBURSED_STATES) + list(svc.PRE_DISBURSAL_STATES) + ["rejected"],
    }))


@router.get("/kyc/funnel")
def kyc_funnel(date_from: str | None = Query(None), date_to: str | None = Query(None),
               lender: str | None = Query(None)):
    """Verification stages: credit check, selfie, face match, AF, lender approval."""
    return cached_endpoint(_key("kyc", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.kyc_funnel(date_from, date_to, lender)))


@router.get("/rejections/overview")
def rejections_overview(date_from: str | None = Query(None), date_to: str | None = Query(None),
                        lender: str | None = Query(None)):
    """Loan rejections and KYC refusals, kept apart (they are different stages)."""
    return cached_endpoint(_key("rejov", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.rejection_overview(date_from, date_to, lender)))


@router.get("/rejections/reasons")
def rejection_reasons(date_from: str | None = Query(None), date_to: str | None = Query(None),
                      lender: str | None = Query(None), top: int = Query(10, ge=1, le=50)):
    """Why the lender refused, from the integration's recorded sync error."""
    return cached_endpoint(f"{_key('rejwhy', date_from, date_to, lender)}:{top}",
                           lambda: _guard(lambda: svc.rejection_reasons(date_from, date_to, lender, top)))


@router.get("/rejections/by-lender")
def rejections_by_lender(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Rejection rate per lender. Not lender-filtered -- it is the comparison."""
    return cached_endpoint(_key("rejlender", date_from, date_to, None),
                           lambda: _guard(lambda: svc.rejection_by_lender(date_from, date_to)))


@router.get("/rejections/trend")
def rejections_trend(date_from: str | None = Query(None), date_to: str | None = Query(None),
                     lender: str | None = Query(None)):
    """Applications, rejections and the rate per IST day."""
    return cached_endpoint(_key("rejtrend", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.rejection_trend(date_from, date_to, lender)))


@router.get("/sources/performance")
def sources_performance(date_from: str | None = Query(None), date_to: str | None = Query(None),
                        limit: int = Query(25, ge=1, le=100)):
    """Per utm_source: traffic in, applications, disbursals, money out.

    Not lender-filtered: a source brings in a visitor long before a lender is
    involved, so narrowing by lender would compare sources on a slice of their
    own work.
    """
    return cached_endpoint(f"rpm_src:{date_from}:{date_to}:{limit}",
                           lambda: _guard(lambda: svc.source_performance(date_from, date_to, limit)))


@router.get("/campaigns/performance")
def campaigns_performance(date_from: str | None = Query(None), date_to: str | None = Query(None),
                          limit: int = Query(25, ge=1, le=100)):
    """Per utm_campaign."""
    return cached_endpoint(f"rpm_camp:{date_from}:{date_to}:{limit}",
                           lambda: _guard(lambda: svc.campaign_performance(date_from, date_to, limit)))


@router.get("/sources/medium")
def sources_medium(date_from: str | None = Query(None), date_to: str | None = Query(None),
                   limit: int = Query(15, ge=1, le=50)):
    """Per utm_medium: the channel type behind the source."""
    return cached_endpoint(f"rpm_med:{date_from}:{date_to}:{limit}",
                           lambda: _guard(lambda: svc.medium_performance(date_from, date_to, limit)))


@router.get("/sources/totals")
def sources_totals(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Coverage: how much of the period's traffic carries a usable source."""
    return cached_endpoint(f"rpm_srctot:{date_from}:{date_to}",
                           lambda: _guard(lambda: svc.attribution_totals(date_from, date_to)))


@router.get("/repayments/overview")
def repayments_overview(date_from: str | None = Query(None), date_to: str | None = Query(None),
                        lender: str | None = Query(None)):
    """Collections for the period beside the book as it stands now.

    The two are reported separately on purpose: collections are a flow over
    the selected dates, the book is a position as of now. One rate spanning
    both would compare a flow with a stock.
    """
    return cached_endpoint(_key("repov", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.repayment_overview(date_from, date_to, lender)))


@router.get("/repayments/ageing")
def repayments_ageing(lender: str | None = Query(None)):
    """Overdue book by days past due. As of now -- takes no date range."""
    return cached_endpoint(f"rpm_age:{lender}",
                           lambda: _guard(lambda: svc.repayment_ageing(lender)))


@router.get("/repayments/trend")
def repayments_trend(date_from: str | None = Query(None), date_to: str | None = Query(None),
                     lender: str | None = Query(None)):
    """Collections per IST day, split on-time vs late against the EMI date."""
    return cached_endpoint(_key("reptrend", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.repayment_trend(date_from, date_to, lender)))


@router.get("/repayments/by-lender")
def repayments_by_lender(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Collections and punctuality per lender. Not lender-filtered."""
    return cached_endpoint(_key("replender", date_from, date_to, None),
                           lambda: _guard(lambda: svc.repayment_by_lender(date_from, date_to)))


@router.get("/repayments/modes")
def repayments_modes(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """How borrowers pay: method and gateway, completed repayments only."""
    return cached_endpoint(_key("repmode", date_from, date_to, None),
                           lambda: _guard(lambda: svc.repayment_modes(date_from, date_to)))


@router.get("/lenders/scorecard")
def lenders_scorecard(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """One row per lender: funnel, money, integration health, collections.

    Never lender-filtered -- the whole point is the comparison.
    """
    return cached_endpoint(_key("lenderscore", date_from, date_to, None),
                           lambda: _guard(lambda: svc.lender_scorecard(date_from, date_to)))


@router.get("/lenders/trend")
def lenders_trend(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Disbursals per lender per IST day, wide for a stacked chart."""
    return cached_endpoint(_key("lendertrend", date_from, date_to, None),
                           lambda: _guard(lambda: svc.lender_trend(date_from, date_to)))


@router.get("/executive/summary")
def executive_summary(date_from: str | None = Query(None), date_to: str | None = Query(None),
                      lender: str | None = Query(None)):
    """Headlines for the window, the window before it, and the movement.

    Rates move in percentage points; counts and money move in percent. With no
    explicit range there is nothing to compare against, and `previous` comes
    back null rather than a made-up baseline.
    """
    return cached_endpoint(_key("exec", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.executive_summary(date_from, date_to, lender)))


@router.get("/executive/book")
def executive_book(lender: str | None = Query(None)):
    """The book as it stands. No date range -- a position has no previous window."""
    return cached_endpoint(f"rpm_execbook:{lender}",
                           lambda: _guard(lambda: svc.executive_book(lender)))


@router.get("/disbursals/summary")
def disbursals_summary(date_from: str | None = Query(None), date_to: str | None = Query(None),
                       lender: str | None = Query(None)):
    """Completed disbursals for the window, plus the pending queue as of now."""
    return cached_endpoint(_key("disbsum", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.disbursal_summary(date_from, date_to, lender)))


@router.get("/disbursals/ticket-bands")
def disbursals_ticket_bands(date_from: str | None = Query(None), date_to: str | None = Query(None),
                            lender: str | None = Query(None)):
    """Completed disbursals by ticket size."""
    return cached_endpoint(_key("disbband", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.disbursal_ticket_bands(date_from, date_to, lender)))


@router.get("/disbursals/banks")
def disbursals_banks(date_from: str | None = Query(None), date_to: str | None = Query(None),
                     lender: str | None = Query(None), limit: int = Query(12, ge=1, le=50)):
    """Destination banks for completed disbursals."""
    return cached_endpoint(f"{_key('disbbank', date_from, date_to, lender)}:{limit}",
                           lambda: _guard(lambda: svc.disbursal_banks(date_from, date_to, lender, limit)))


@router.get("/disbursals/daily")
def disbursals_daily(date_from: str | None = Query(None), date_to: str | None = Query(None),
                     lender: str | None = Query(None)):
    """Disbursals, gross and net per IST day."""
    return cached_endpoint(_key("disbdaily", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.disbursal_daily(date_from, date_to, lender)))


@router.get("/customers/summary")
def customers_summary(date_from: str | None = Query(None), date_to: str | None = Query(None),
                      lender: str | None = Query(None)):
    """Base, borrowers and repeat rate over the window."""
    return cached_endpoint(_key("custsum", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.customer_summary(date_from, date_to, lender)))


@router.get("/customers/repeat-bands")
def customers_repeat_bands(lender: str | None = Query(None)):
    """Borrowers by number of funded loans. All time -- repeat behaviour is a
    life-to-date property and windowing it would mislabel long-standing
    customers as first-timers."""
    return cached_endpoint(f"rpm_custband:{lender}",
                           lambda: _guard(lambda: svc.customer_repeat_bands(lender)))


@router.get("/customers/new-vs-returning")
def customers_new_vs_returning(date_from: str | None = Query(None), date_to: str | None = Query(None),
                               lender: str | None = Query(None)):
    """Per day: first-time borrowers vs returning, judged on full history."""
    return cached_endpoint(_key("custnvr", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.customer_new_vs_returning(date_from, date_to, lender)))


@router.get("/customers/profile")
def customers_profile(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Profile completion and declared language."""
    return cached_endpoint(_key("custprof", date_from, date_to, None),
                           lambda: _guard(lambda: svc.customer_profile(date_from, date_to)))


@router.get("/leads")
def leads(date_from: str | None = Query(None), date_to: str | None = Query(None),
          lender: str | None = Query(None), status: str | None = Query(None),
          q: str | None = Query(None, description="exact customer id, application id, "
                                                  "loan number or phone number"),
          limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    """Record-level lead browse.

    Phone numbers come back as their last four digits only, and no other
    borrower identifiers (email, bank, PAN) are selected at all. A search is
    an exact match on an identifier the operator already holds, so this lists
    a known lead -- it is not a way to enumerate borrower contact details.

    Browse pages are cached; searches are not, because the key space is the
    set of every identifier anyone types.
    """
    call = lambda: _guard(lambda: svc.lead_search(date_from, date_to, lender,
                                                  status, q, limit, offset))
    if q:
        return call()
    return cached_endpoint(f"rpm_leads:{date_from}:{date_to}:{lender}:{status}:{limit}:{offset}", call)


@router.get("/journey/funnel")
def journey_funnel(date_from: str | None = Query(None), date_to: str | None = Query(None),
                   lender: str | None = Query(None)):
    """Cumulative step funnel, outcome/rejection breakdown, and completed-journey time."""
    return cached_endpoint(_key("jfunnel", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.journey_funnel(date_from, date_to, lender)))


@router.get("/journey/conversion")
def journey_conversion(date_from: str | None = Query(None), date_to: str | None = Query(None),
                       lender: str | None = Query(None)):
    """5-stage business conversion funnel plus daily started-vs-disbursed trend."""
    return cached_endpoint(_key("jconv", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.journey_conversion(date_from, date_to, lender)))


@router.get("/af/summary")
def af_summary(date_from: str | None = Query(None), date_to: str | None = Query(None),
               lender: str | None = Query(None)):
    """Collected assessment fees summary (completed payments only)."""
    heavy = not (date_from and date_to)
    return cached_endpoint(_key("afsum", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.af_summary(date_from, date_to, lender)),
                           heavy=heavy)


@router.get("/af/by-lender")
def af_by_lender(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Collected assessment fees per lender (not lender-filtered)."""
    heavy = not (date_from and date_to)
    return cached_endpoint(_key("aflender", date_from, date_to, None),
                           lambda: _guard(lambda: svc.af_by_lender(date_from, date_to)),
                           heavy=heavy)


@router.get("/af/daily")
def af_daily(date_from: str | None = Query(None), date_to: str | None = Query(None),
             lender: str | None = Query(None)):
    """Daily assessment fee collections (amount and count)."""
    heavy = not (date_from and date_to)
    return cached_endpoint(_key("afdaily", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.af_daily(date_from, date_to, lender)),
                           heavy=heavy)


@router.get("/af/by-platform")
def af_by_platform(date_from: str | None = Query(None), date_to: str | None = Query(None),
                   lender: str | None = Query(None)):
    """Collected assessment fees by payment platform/method and sourcing."""
    heavy = not (date_from and date_to)
    return cached_endpoint(_key("afplat", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.af_by_platform(date_from, date_to, lender)),
                           heavy=heavy)


@router.get("/af/repeat-bands")
def af_repeat_bands(date_from: str | None = Query(None), date_to: str | None = Query(None),
                    lender: str | None = Query(None)):
    """Collected assessment fees grouped by repeat_count (0 = first-time, 1..4, 5+)."""
    heavy = not (date_from and date_to)
    return cached_endpoint(_key("afrep", date_from, date_to, lender),
                           lambda: _guard(lambda: svc.af_repeat_bands(date_from, date_to, lender)),
                           heavy=heavy)


@router.get("/journey/in-funnel")
def journey_in_funnel(lender: str | None = Query(None)):
    """Live stock of in_progress workflows by step and ageing (ignores date filter)."""
    return cached_endpoint(f"rpm_infunnel:{lender}",
                           lambda: _guard(lambda: svc.in_funnel_now(lender)))


# ── Performance section (Target vs Actual · Daily · Monthly · Quarterly · Yearly) ──

def _valid_month(value: str | None) -> str:
    m = (value or perf.now_ist().strftime("%Y-%m"))[:7]
    try:
        date.fromisoformat(f"{m}-01")
    except ValueError as exc:
        raise HTTPException(400, "month must be YYYY-MM") from exc
    return m


def _valid_day(value: str | None) -> str | None:
    if not value:
        return None
    try:
        date.fromisoformat(value[:10])
    except ValueError as exc:
        raise HTTPException(400, "date must be YYYY-MM-DD") from exc
    return value[:10]


@router.get("/performance/target")
def performance_target(month: str | None = Query(None), lender: str | None = Query(None)):
    """Target vs Actual performance for a calendar month (YYYY-MM)."""
    m = _valid_month(month)
    tv = perf.target_version_token()
    today_str = perf.now_ist().date().isoformat()
    return cached_endpoint(
        f"rpm_perf_target:{m}:{lender}:{tv}:{today_str}",
        lambda: _guard(lambda: perf.target_vs_actual(m, lender)),
        heavy=True,
    )


@router.get("/performance/target/template")
def performance_target_template(
    month: str | None = Query(None),
    principal: UserPrincipal = Depends(require_permission("dash.targets.edit")),
):
    """Downloadable CSV template for day-wise targets."""
    m = _valid_month(month)
    text, name = perf.template_csv(m)
    return Response(
        text.encode("utf-8"),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.post("/performance/target/upload")
async def performance_target_upload(
    request: Request,
    file: UploadFile = File(...),
    principal: UserPrincipal = Depends(require_permission("dash.targets.edit")),
):
    """Upsert day-wise targets from CSV or .xlsx."""
    data = await file.read(_MAX_TARGET_UPLOAD_BYTES + 1)
    if len(data) > _MAX_TARGET_UPLOAD_BYTES:
        raise HTTPException(413, "file too large (max 2 MB)")
    try:
        res = perf.upload_daily_targets(data, principal.username)
    except (ValueError, KeyError) as exc:
        raise HTTPException(400, f"Could not read the file: {exc}") from exc
    audit.write("rpm.targets.upload", "ok", request=request, actor=principal,
                metadata={"filename": (file.filename or "")[:120], **res})
    return res


@router.post("/performance/target/clear")
def performance_target_clear(
    request: Request,
    month: str = Query(...),
    principal: UserPrincipal = Depends(require_permission("dash.targets.edit")),
):
    """Clear uploaded day-wise targets for a month."""
    m = _valid_month(month)
    n = perf.clear_daily_targets(m)
    audit.write("rpm.targets.clear", "ok", request=request, actor=principal,
                metadata={"month": m, "rows": n})
    return {"ok": True, "month": m, "deleted": n}


@router.put("/performance/target/inputs")
def performance_target_inputs(
    request: Request,
    payload: dict = Body(...),
    principal: UserPrincipal = Depends(require_permission("dash.targets.edit")),
):
    """Save monthly target inputs (and optional lender × fresh/repeat segment targets)."""
    try:
        saved = perf.save_monthly_target(payload, principal.username)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, f"invalid target: {exc}") from exc
    audit.write("rpm.targets.inputs", "ok", request=request, actor=principal,
                metadata={"month": saved["month"], "disb_amount": saved["disb_amount"],
                          "segments": len(saved.get("segments") or [])})
    return {"ok": True, "month": saved["month"], "target": saved}


@router.get("/performance/daily")
def performance_daily(
    day: str | None = Query(None),
    cmp: str = Query("dod", pattern="^(dod|wow|mom|best)$"),
    best_by: str = Query("disbursed", pattern="^(disbursed|af_paid|started)$"),
    hist: int = Query(14, ge=7, le=30),
    follow: int = Query(7, ge=7, le=30),
    complete_only: bool = Query(True),
    lender: str | None = Query(None),
):
    """Daily · DoD / WoW performance comparison."""
    d = _valid_day(day)
    today_str = perf.now_ist().date().isoformat()
    return cached_endpoint(
        f"rpm_perf_daily:{d}:{cmp}:{best_by}:{hist}:{follow}:{complete_only}:{lender}:{today_str}",
        lambda: _guard(lambda: perf.period_report(
            "daily", lender=lender, day=d, cmp=cmp, best_by=best_by,
            hist_n=hist, follow=follow, complete_only=complete_only,
        )),
        heavy=True,
    )


@router.get("/performance/monthly")
def performance_monthly(
    month: str | None = Query(None),
    mode: str = Query("matched", pattern="^(matched|full)$"),
    follow: int = Query(7, ge=7, le=30),
    complete_only: bool = Query(True),
    lender: str | None = Query(None),
):
    """Monthly · MoM performance comparison (matched days or full months)."""
    m = _valid_month(month) if month else None
    today_str = perf.now_ist().date().isoformat()
    return cached_endpoint(
        f"rpm_perf_monthly:{m}:{mode}:{follow}:{complete_only}:{lender}:{today_str}",
        lambda: _guard(lambda: perf.period_report(
            "monthly", lender=lender, month=m, mode=mode,
            follow=follow, complete_only=complete_only,
        )),
        heavy=True,
    )


@router.get("/performance/quarterly")
def performance_quarterly(
    quarter: str | None = Query(None),
    mode: str = Query("matched", pattern="^(matched|full)$"),
    follow: int = Query(7, ge=7, le=30),
    complete_only: bool = Query(True),
    lender: str | None = Query(None),
):
    """Quarterly · QoQ performance comparison (Indian FY quarters)."""
    q = _valid_day(quarter)
    today_str = perf.now_ist().date().isoformat()
    return cached_endpoint(
        f"rpm_perf_quarterly:{q}:{mode}:{follow}:{complete_only}:{lender}:{today_str}",
        lambda: _guard(lambda: perf.period_report(
            "quarterly", lender=lender, quarter=q, mode=mode,
            follow=follow, complete_only=complete_only,
        )),
        heavy=True,
    )


@router.get("/performance/yearly")
def performance_yearly(
    year_type: str = Query("fy", pattern="^(fy|cy)$"),
    year: int | None = Query(None, ge=2020, le=2100),
    mode: str = Query("ytd", pattern="^(ytd|full)$"),
    complete_only: bool = Query(True),
    lender: str | None = Query(None),
):
    """Yearly · YoY performance comparison (Financial Year Apr–Mar or Calendar Year)."""
    today_str = perf.now_ist().date().isoformat()
    return cached_endpoint(
        f"rpm_perf_yearly:{year_type}:{year}:{mode}:{complete_only}:{lender}:{today_str}",
        lambda: _guard(lambda: perf.period_report(
            "yearly", lender=lender, year_type=year_type, year=year,
            mode=mode, complete_only=complete_only,
        )),
        heavy=True,
    )


# ---------------------------------------------------------------------------
# Collections section (Collections MIS, Collections Servicing, NPA, Allocation)
# ---------------------------------------------------------------------------

@router.get("/collections/mis/meta")
def collections_mis_meta():
    """Date bounds, lenders, and IST today for Collections MIS."""
    return cached_endpoint(
        f"rpm_coll_mis_meta:{coll.today_ist().isoformat()}",
        lambda: _guard(coll.mis_meta),
    )


@router.get("/collections/mis/overview")
def collections_mis_overview(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    asof: str | None = Query(None),
    lender: str | None = Query(None),
):
    """Collections MIS overview: due, collected, unpaid, upcoming, lender & fresh/repeat."""
    d0, d1, af = _valid_day(date_from), _valid_day(date_to), _valid_day(asof)
    return cached_endpoint(
        f"rpm_coll_mis_ov:{d0}:{d1}:{af}:{lender}",
        lambda: _guard(lambda: coll.mis_overview(d0, d1, af, lender)),
        heavy=True,
    )


@router.get("/collections/mis/dues")
def collections_mis_dues(
    kind: str = Query("month", pattern="^(month|day)$"),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    asof: str | None = Query(None),
    lender: str | None = Query(None),
):
    """Collections MIS month-wise or day-wise dues vs collected vs yesterday."""
    d0, d1, af = _valid_day(date_from), _valid_day(date_to), _valid_day(asof)
    return cached_endpoint(
        f"rpm_coll_mis_dues:{kind}:{d0}:{d1}:{af}:{lender}",
        lambda: _guard(lambda: coll.mis_dues(kind, d0, d1, af, lender)),
        heavy=True,
    )


@router.get("/collections/mis/same-day")
def collections_mis_same_day(
    asof: str | None = Query(None),
    compare_month: str | None = Query(None),
    lender: str | None = Query(None),
):
    """Collections MIS same-day (DoD across months) and month-on-month comparison."""
    af = _valid_day(asof)
    return cached_endpoint(
        f"rpm_coll_mis_sameday:{af}:{compare_month}:{lender}",
        lambda: _guard(lambda: coll.mis_same_day(af, compare_month, lender)),
        heavy=True,
    )


@router.get("/collections/mis/progress")
def collections_mis_progress(
    mode: str = Query("month", pattern="^(month|day)$"),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    asof: str | None = Query(None),
    lender: str | None = Query(None),
):
    """Cohort recovery progress matrix (% unpaid across month-ends / dates)."""
    d0, d1, af = _valid_day(date_from), _valid_day(date_to), _valid_day(asof)
    return cached_endpoint(
        f"rpm_coll_mis_prog:{mode}:{d0}:{d1}:{af}:{lender}",
        lambda: _guard(lambda: coll.mis_recovery_progress(mode, d0, d1, af, lender)),
        heavy=True,
    )


@router.get("/collections/mis/overdue")
def collections_mis_overdue(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    asof: str | None = Query(None),
    lender: str | None = Query(None),
):
    """Unpaid EMIs bucketed by DPD as of `asof` (window and full portfolio)."""
    d0, d1, af = _valid_day(date_from), _valid_day(date_to), _valid_day(asof)
    return cached_endpoint(
        f"rpm_coll_mis_ovd:{d0}:{d1}:{af}:{lender}",
        lambda: _guard(lambda: coll.mis_overdue_dpd(d0, d1, af, lender)),
        heavy=True,
    )


@router.get("/collections/mis/payments")
def collections_mis_payments(
    kind: str = Query("month", pattern="^(month|day)$"),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    asof: str | None = Query(None),
    lender: str | None = Query(None),
):
    """Collection timing, payment modes, and eNACH mandate / gateway status."""
    d0, d1, af = _valid_day(date_from), _valid_day(date_to), _valid_day(asof)
    return cached_endpoint(
        f"rpm_coll_mis_pay:{kind}:{d0}:{d1}:{af}:{lender}",
        lambda: _guard(lambda: coll.mis_payments_and_mandates(kind, d0, d1, af, lender)),
        heavy=True,
    )


@router.get("/collections/mis/npa")
def collections_mis_npa(
    month: str | None = Query(None),
    asof: str | None = Query(None),
    lender: str | None = Query(None),
    npa_days: int = Query(75, ge=30, le=365),
):
    """NPA settlement & persistent local lender settlement ledger."""
    af = _valid_day(asof)
    m = _valid_month(month) if month else None
    return _guard(lambda: coll.mis_npa_settlement(m, af, lender, npa_days))


@router.post("/collections/mis/ledger")
def collections_mis_ledger_add(
    request: Request,
    payload: dict = Body(...),
    principal: UserPrincipal = Depends(require_permission("dash.collections_mis.edit")),
):
    """Append an entry to the persistent RapidMoney NPA settlement ledger."""
    try:
        entry = coll.save_npa_ledger_entry(
            payload.get("month", ""),
            payload.get("lender", ""),
            float(payload.get("val", 0)),
            principal.username,
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, f"Invalid ledger entry: {exc}") from exc
    audit.write("rpm.collections.ledger", "ok", request=request, actor=principal, metadata=entry)
    return {"ok": True, "entry": entry}


@router.get("/collections/servicing")
def collections_servicing(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    lender: str | None = Query(None),
    as_of: str = Query("now", pattern="^(now|range_end)$"),
    buckets: str | None = Query(None),
    npa_days: int = Query(90, ge=30, le=365),
):
    """Servicing & Collections page: dues, target attainment, ageing, payment timing."""
    d0, d1 = _valid_day(date_from), _valid_day(date_to)
    td_s = coll.today_ist().isoformat()
    return cached_endpoint(
        f"rpm_coll_serv:{d0}:{d1}:{lender}:{as_of}:{buckets}:{npa_days}:{td_s}",
        lambda: _guard(lambda: coll.collections_servicing(d0, d1, lender, as_of, buckets, npa_days)),
        heavy=True,
    )


@router.get("/collections/npa")
def collections_npa(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    lender: str | None = Query(None),
    npa_days: int = Query(90, ge=1, le=365),
    grain: str = Query("monthly", pattern="^(daily|monthly|yearly)$"),
):
    """NPA overview: current stock, turning-NPA pipeline, trend, by lender."""
    d0, d1 = _valid_day(date_from), _valid_day(date_to)
    td_s = coll.today_ist().isoformat()
    return cached_endpoint(
        f"rpm_coll_npa:{d0}:{d1}:{lender}:{npa_days}:{grain}:{td_s}",
        lambda: _guard(lambda: coll.npa_overview(d0, d1, lender, npa_days, grain)),
        heavy=True,
    )


@router.get("/collections/npa/accounts")
def collections_npa_accounts(
    lender: str | None = Query(None),
    npa_days: int = Query(90, ge=1, le=365),
    status_filter: str = Query("open", pattern="^(open|turning_soon|recovered|all)$"),
    q: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=10, le=100),
):
    """Paged zero-PII NPA accounts drilldown enriched with local allocation status."""
    return _guard(lambda: coll.npa_accounts(lender, npa_days, status_filter, q, page, page_size))


@router.get("/collections/alloc")
def collections_alloc(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    lender: str | None = Query(None),
    grain: str = Query("monthly", pattern="^(daily|monthly|yearly)$"),
):
    """Collection allocation overview: Internal vs Agency performance, TAT, log."""
    d0, d1 = _valid_day(date_from), _valid_day(date_to)
    return _guard(lambda: coll.alloc_overview(d0, d1, lender, grain))


@router.get("/collections/alloc/template")
def collections_alloc_template(
    principal: UserPrincipal = Depends(require_permission("dash.alloc")),
):
    """Sample CSV template for uploading RapidMoney collection allocations."""
    text = coll.alloc_template_csv()
    return Response(
        text.encode("utf-8"),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="rpm_collection_alloc_template.csv"'},
    )


@router.get("/collections/alloc/unmapped")
def collections_alloc_unmapped(
    lender: str | None = Query(None),
    min_dpd: int = Query(1, ge=0, le=3650),
    principal: UserPrincipal = Depends(require_permission("dash.alloc")),
):
    """Download overdue/due loans not currently actively allocated (zero PII)."""
    text = _guard(lambda: coll.alloc_unmapped_csv(lender, min_dpd))
    return Response(
        text.encode("utf-8"),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="rpm_unallocated_due_cases.csv"'},
    )


@router.post("/collections/alloc/upload")
async def collections_alloc_upload(
    request: Request,
    file: UploadFile = File(...),
    note: str = Query(""),
    principal: UserPrincipal = Depends(require_permission("dash.alloc.edit")),
):
    """Upload CSV / XLSX mapping loan_number -> Self / Agency / Unassign."""
    data = await file.read(_MAX_TARGET_UPLOAD_BYTES + 1)
    if len(data) > _MAX_TARGET_UPLOAD_BYTES:
        raise HTTPException(413, "file too large (max 2 MB)")
    try:
        res = _guard(lambda: coll.alloc_upload(data, file.filename or "upload.csv", principal.username, note))
    except (ValueError, KeyError) as exc:
        raise HTTPException(400, f"Could not process allocation file: {exc}") from exc
    audit.write(
        "rpm.collections.alloc_upload", "ok", request=request, actor=principal,
        metadata={"filename": (file.filename or "")[:120], "batch_id": res["batch_id"], "rows_applied": res["rows_applied"]},
    )
    return res


@router.post("/collections/alloc/assign")
def collections_alloc_assign(
    request: Request,
    payload: dict = Body(...),
    principal: UserPrincipal = Depends(require_permission("dash.alloc.edit")),
):
    """Quick single/list loan allocation or unassignment."""
    try:
        res = _guard(lambda: coll.alloc_assign_single(payload, principal.username))
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, f"Invalid allocation request: {exc}") from exc
    audit.write(
        "rpm.collections.alloc_assign", "ok", request=request, actor=principal,
        metadata={"batch_id": res["batch_id"], "rows_applied": res["rows_applied"]},
    )
    return res


# ---------------------------------------------------------------------------
# Money (Economics, Forecast) & Records (Standards, Rules) & Ops (API, BRE)
# ---------------------------------------------------------------------------

@router.get("/money/economics")
def money_economics(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    lender: str | None = Query(None),
):
    """Revenue, GST, charges, unit costs, manual expenses, and net contribution."""
    d0, d1 = _valid_day(date_from), _valid_day(date_to)
    return _guard(lambda: money.economics_overview(d0, d1, lender))


@router.post("/money/expenses")
def money_expense_add(
    request: Request,
    payload: dict = Body(...),
    principal: UserPrincipal = Depends(require_permission("dash.expenses.edit")),
):
    """Add a manual operational expense entry to local qcm.rpm_expenses."""
    try:
        saved = money.add_expense(
            payload.get("day", ""),
            payload.get("category", ""),
            payload.get("description", ""),
            float(payload.get("amount", 0)),
            principal.username,
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, f"Invalid expense: {exc}") from exc
    audit.write("rpm.money.expense.add", "ok", request=request, actor=principal, metadata=saved)
    return {"ok": True, "expense": saved}


@router.delete("/money/expenses/{exp_id}")
def money_expense_delete(
    request: Request,
    exp_id: int,
    principal: UserPrincipal = Depends(require_permission("dash.expenses.edit")),
):
    """Delete a manual expense row by id."""
    deleted = money.delete_expense(exp_id)
    if not deleted:
        raise HTTPException(404, "Expense entry not found")
    audit.write("rpm.money.expense.delete", "ok", request=request, actor=principal, metadata={"id": exp_id})
    return {"ok": True, "deleted": deleted}


@router.get("/money/forecast")
def money_forecast(
    lender: str | None = Query(None),
    horizon: int = Query(14, ge=3, le=60),
    supply_adj: float = Query(0.0, ge=-80.0, le=200.0),
    price_adj: float = Query(0.0, ge=-80.0, le=200.0),
):
    """Daily & scenario forecast from weekday supply + empirical lag curves + pipeline."""
    rv = money.current_rules().get("_version")
    td_s = money.today_ist().isoformat()
    return cached_endpoint(
        f"rpm_forecast:{lender}:{horizon}:{supply_adj}:{price_adj}:{rv}:{td_s}",
        lambda: _guard(lambda: money.forecast_overview(lender, horizon, supply_adj, price_adj)),
        heavy=True,
    )


@router.get("/records/standards")
def records_standards(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    lender: str | None = Query(None),
):
    """Benchmark standards vs actual ratios across Acquisition, Journey, Collections, API."""
    d0, d1 = _valid_day(date_from), _valid_day(date_to)
    td_s = money.today_ist().isoformat()
    actual = cached_endpoint(
        f"rpm_standards_act:{d0}:{d1}:{lender}:{td_s}",
        lambda: _guard(lambda: money.standards_actuals(d0, d1, lender)),
        heavy=True,
    )
    return money.standards_format(actual)


@router.put("/records/standards")
def records_standards_save(
    request: Request,
    payload: dict = Body(...),
    principal: UserPrincipal = Depends(require_permission("dash.standards.edit")),
):
    """Save benchmark standards to versioned qcm.rpm_rules."""
    st = payload.get("standards")
    if not isinstance(st, dict):
        raise HTTPException(422, "standards map is required")
    try:
        res = money.save_standards(st, principal.username, payload.get("note", ""))
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, f"Invalid standards: {exc}") from exc
    audit.write("rpm.records.standards.save", "ok", request=request, actor=principal, metadata={"keys": sorted(st.keys())})
    return res


@router.get("/records/rules")
def records_rules():
    """Versioned RapidMoney commercial rules & edit history."""
    return _guard(money.rules_page)


@router.post("/records/rules")
def records_rules_save(
    request: Request,
    payload: dict = Body(...),
    principal: UserPrincipal = Depends(require_permission("dash.rules.edit")),
):
    """Validate and save a new revision of RapidMoney commercial rules."""
    raw = payload.get("rules")
    if not isinstance(raw, dict):
        raise HTTPException(422, "rules object is required")
    try:
        saved = money.save_rules(raw, principal.username, payload.get("note", ""))
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, f"Invalid commercial rules: {exc}") from exc
    audit.write("rpm.records.rules.save", "ok", request=request, actor=principal, metadata={"version": saved["version"]})
    return {"ok": True, **saved}


@router.get("/ops/api")
def ops_api_monitoring(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    lender: str | None = Query(None),
):
    """Lender API call telemetry & gateway operational signals (max 31d range)."""
    d0, d1 = _valid_day(date_from), _valid_day(date_to)
    td_s = ops.today_ist().isoformat()
    return cached_endpoint(
        f"rpm_ops_api:{d0}:{d1}:{lender}:{td_s}",
        lambda: _guard(lambda: ops.api_monitoring(d0, d1, lender)),
        heavy=True,
    )


@router.get("/ops/bre")
def ops_bre(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    lender: str | None = Query(None),
):
    """RapidMoney BRE decisions, rejection reasons, failed rules, limits & latency."""
    d0, d1 = _valid_day(date_from), _valid_day(date_to)
    return cached_endpoint(
        f"rpm_ops_bre:{d0}:{d1}:{lender}",
        lambda: _guard(lambda: ops.bre_overview(d0, d1, lender)),
        heavy=True,
    )


# ---------------------------------------------------------------------------
# Enterprise BI Suite (Global filters, Command Center, Stage Inspector,
# Multi-Lender Compare, Cohorts, DB Table Health, Explorer, Journey 360)
# ---------------------------------------------------------------------------

def _bi_filter_dep(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    compare_mode: str = Query("prev_period"),
    lender: str | None = Query(None),
    lenders: str | None = Query(None),
    sources: str | None = Query(None),
    campaigns: str | None = Query(None),
    mediums: str | None = Query(None),
    stages: str | None = Query(None),
    wf_statuses: str | None = Query(None),
    loan_statuses: str | None = Query(None),
    disb_status: str | None = Query(None),
    states: str | None = Query(None),
    cities: str | None = Query(None),
    emp_types: str | None = Query(None),
    platforms: str | None = Query(None),
    rejection_reason: str | None = Query(None),
    customer_type: str | None = Query(None),
    loan_amt_min: float | None = Query(None),
    loan_amt_max: float | None = Query(None),
    tenure_min: int | None = Query(None),
    tenure_max: int | None = Query(None),
    inc_min: float | None = Query(None),
    inc_max: float | None = Query(None),
) -> bi_f.BiFilter:
    try:
        return bi_f.parse_bi_filter(
            date_from=date_from, date_to=date_to, compare_mode=compare_mode,
            lender=lender, lenders=lenders, sources=sources, campaigns=campaigns,
            mediums=mediums, stages=stages, wf_statuses=wf_statuses,
            loan_statuses=loan_statuses, disb_status=disb_status, states=states,
            cities=cities, emp_types=emp_types, platforms=platforms,
            rejection_reason=rejection_reason, customer_type=customer_type,
            loan_amt_min=loan_amt_min, loan_amt_max=loan_amt_max,
            tenure_min=tenure_min, tenure_max=tenure_max,
            inc_min=inc_min, inc_max=inc_max,
        )
    except ValueError as exc:
        raise HTTPException(422, f"Invalid filter parameters: {exc}") from exc


@router.get("/bi/filters/meta", dependencies=[Depends(require_permission("dash.overview"))])
def bi_filters_meta():
    """Centralized multi-dimensional filter options and normalized domain values."""
    today_s = perf.now_ist().date().isoformat()
    return cached_endpoint(f"rpm_bi_meta:{today_s}", lambda: _guard(bi_f.bi_filter_meta), heavy=True)


@router.get("/bi/presets")
def bi_presets_list(principal: UserPrincipal = Depends(require_permission("dash.overview"))):
    """List saved filter presets visible to the current user."""
    return bi_f.list_presets(principal.username)


@router.post("/bi/presets")
def bi_presets_save(
    request: Request,
    payload: dict = Body(...),
    principal: UserPrincipal = Depends(require_permission("dash.overview")),
):
    """Save a reusable Enterprise BI filter preset."""
    try:
        saved = bi_f.save_preset(
            name=payload.get("name", ""),
            scope=payload.get("scope", "global"),
            filters=payload.get("filters") or {},
            username=principal.username,
            is_shared=bool(payload.get("is_shared", False)),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    audit.write("rpm.bi.preset.save", "ok", request=request, actor=principal, metadata={"id": saved["id"], "name": saved["name"]})
    return saved


@router.delete("/bi/presets/{preset_id}")
def bi_presets_delete(
    preset_id: int,
    request: Request,
    principal: UserPrincipal = Depends(require_permission("dash.overview")),
):
    """Delete a saved BI filter preset owned by the user (or admin)."""
    ok = bi_f.delete_preset(preset_id, principal.username)
    if not ok:
        raise HTTPException(404, "Preset not found or not owned by current user")
    audit.write("rpm.bi.preset.delete", "ok", request=request, actor=principal, metadata={"id": preset_id})
    return {"ok": True, "id": preset_id}


@router.get("/bi/executive", dependencies=[Depends(require_permission("dash.overview"))])
def bi_executive(f: bi_f.BiFilter = Depends(_bi_filter_dep)):
    """Enterprise Executive Command Center: KPIs, deltas, sparklines, book & insights."""
    today_s = perf.now_ist().date().isoformat()
    return cached_endpoint(
        f"rpm_bi_exec:{f.cache_key()}:{today_s}",
        lambda: _guard(lambda: bi.bi_executive(f)),
        heavy=True,
    )


@router.get("/bi/funnel/stage-inspector", dependencies=[Depends(require_permission("dash.overview"))])
def bi_stage_inspector(
    step: str = Query(...),
    f: bi_f.BiFilter = Depends(_bi_filter_dep),
):
    """Deep stage drill-down across any step of JOURNEY_STEPS."""
    today_s = perf.now_ist().date().isoformat()
    try:
        return cached_endpoint(
            f"rpm_bi_stage:{step}:{f.cache_key()}:{today_s}",
            lambda: _guard(lambda: bi.stage_inspector(step, f)),
            heavy=True,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/bi/lenders/compare", dependencies=[Depends(require_permission("dash.overview"))])
def bi_lenders_compare(f: bi_f.BiFilter = Depends(_bi_filter_dep)):
    """Side-by-side lender comparison across integrations, loan funnel, book, and APIs."""
    today_s = perf.now_ist().date().isoformat()
    return cached_endpoint(
        f"rpm_bi_lcomp:{f.cache_key()}:{today_s}",
        lambda: _guard(lambda: bi.lender_compare(f)),
        heavy=True,
    )


@router.get("/bi/cohorts", dependencies=[Depends(require_permission("dash.overview"))])
def bi_cohorts(
    anchor: str = Query("first_disbursal", pattern="^(registration|first_disbursal)$"),
    months: int = Query(8, ge=3, le=14),
    f: bi_f.BiFilter = Depends(_bi_filter_dep),
):
    """Monthly cohort progression and repeat-borrowing retention heatmap."""
    today_s = perf.now_ist().date().isoformat()
    return cached_endpoint(
        f"rpm_bi_cohorts:{anchor}:{months}:{f.cache_key()}:{today_s}",
        lambda: _guard(lambda: bi.cohort_matrix(anchor, f, months)),
        heavy=True,
    )


@router.get("/bi/tables/health", dependencies=[Depends(require_permission("dash.overview"))])
def bi_tables_health():
    """Table-wise database volume, schema bounds, ingestion freshness, and quality diagnostics."""
    today_s = perf.now_ist().date().isoformat()
    return cached_endpoint(
        f"rpm_bi_tblhealth:{today_s}",
        lambda: _guard(bi.table_health_audit),
        heavy=True,
    )


@router.get("/bi/explorer", dependencies=[Depends(require_permission("dash.overview"))])
def bi_explorer(
    dataset: str = Query("applications", pattern="^(applications|loans|rejections|api_calls)$"),
    q: str | None = Query(None, max_length=80),
    sort: str | None = Query(None),
    dir: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1, le=500),
    page_size: int = Query(25, ge=10, le=100),
    f: bi_f.BiFilter = Depends(_bi_filter_dep),
):
    """Server-paginated, sorted, PII-masked record explorer."""
    return _guard(lambda: explorer.explore_records(dataset=dataset, f=f, q=q, sort=sort, direction=dir, page=page, page_size=page_size))


@router.get("/bi/journey/{identifier}", dependencies=[Depends(require_permission("dash.overview"))])
def bi_journey_timeline(identifier: str):
    """360-degree non-PII application/loan journey timeline drill-down."""
    res = _guard(lambda: explorer.application_journey_timeline(identifier))
    if res is None:
        raise HTTPException(404, f"No workflow or loan found matching '{identifier}'")
    return res


@router.get("/bi/exports")
def bi_export(
    request: Request,
    format: str = Query("csv", pattern="^(csv|xlsx)$"),
    dataset: str = Query("applications", pattern="^(applications|loans|rejections|api_calls)$"),
    q: str | None = Query(None, max_length=80),
    sort: str | None = Query(None),
    dir: str = Query("desc", pattern="^(asc|desc)$"),
    max_rows: int = Query(3000, ge=1, le=5000),
    f: bi_f.BiFilter = Depends(_bi_filter_dep),
    principal: UserPrincipal = Depends(require_permission("dash.overview")),
):
    """Export filtered PII-scrubbed records as CSV or Excel workbook."""
    data, media, filename = _guard(
        lambda: explorer.export_explorer_bytes(fmt=format, dataset=dataset, f=f, q=q, sort=sort, direction=dir, max_rows=max_rows)
    )
    audit.write(
        "rpm.bi.export", "ok", request=request, actor=principal,
        metadata={"dataset": dataset, "format": format, "bytes": len(data)},
    )
    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/lending/limits")
def lending_limits(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """How much of each lender's agreed limit is left for disbursal.

    Deliberately not lender-filtered: the page IS the comparison across
    lenders, and filtering to one would answer a question nobody asks here.
    """
    return cached_endpoint(_key("lendlimits", date_from, date_to, None),
                           lambda: _guard(lambda: money.lender_limits_page(date_from, date_to)))


# ── Channel partners ────────────────────────────────────────────────────────

@router.get("/partners/summary")
def partners_summary(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """How much of the fee book arrives through partners rather than direct."""
    return cached_endpoint(_key("pnrsum", date_from, date_to, None),
                           lambda: _guard(lambda: partners.partner_summary(date_from, date_to)))


@router.get("/partners/league")
def partners_league(date_from: str | None = Query(None), date_to: str | None = Query(None),
                    limit: int = Query(40, ge=1, le=200)):
    """Per partner: fees brought in, and what those leads went on to borrow."""
    return cached_endpoint(f"rpm_pnrleague:{date_from}:{date_to}:{limit}",
                           lambda: _guard(lambda: partners.partner_league(date_from, date_to, limit)))


@router.get("/partners/daily")
def partners_daily(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Partner-sourced versus direct fees per day."""
    return cached_endpoint(_key("pnrdaily", date_from, date_to, None),
                           lambda: _guard(lambda: partners.partner_daily(date_from, date_to)))


@router.get("/partners/payouts")
def partners_payouts(date_from: str | None = Query(None), date_to: str | None = Query(None),
                     limit: int = Query(40, ge=1, le=200)):
    """Estimated AF share owed per partner, from the configured rules."""
    return cached_endpoint(f"rpm_pnrpay:{date_from}:{date_to}:{limit}",
                           lambda: _guard(lambda: partners.partner_payouts(date_from, date_to, limit)))


# ── Today dashboard ─────────────────────────────────────────────────────────
# Every key carries today's IST date. Without it these three held a fixed key
# and went on serving yesterday's figures after midnight -- for as long as
# nothing else invalidated the cache. The period reports already did this; it
# was missed here.
# Freshness comes from the cache layer's DB change signal, same as every other
# endpoint; the page also polls, so a figure is never more than a tick stale.

@router.get("/today/snapshot")
def today_snapshot():
    """Every headline card for today, against yesterday."""
    return cached_endpoint(f"rpm_today_snap:{perf.now_ist().date().isoformat()}",
                           lambda: _guard(today_svc.today_snapshot))


@router.get("/today/breakdown")
def today_breakdown():
    """Today by platform; web/app are null where the data cannot say."""
    return cached_endpoint(f"rpm_today_break:{perf.now_ist().date().isoformat()}",
                           lambda: _guard(today_svc.today_breakdown))


@router.get("/today/hourly")
def today_hourly():
    """Sign-ups per IST hour, today against yesterday."""
    return cached_endpoint(f"rpm_today_hourly:{perf.now_ist().date().isoformat()}",
                           lambda: _guard(today_svc.today_hourly))


# ── Repeat customers ────────────────────────────────────────────────────────

@router.get("/funnel/repeat")
def funnel_repeat(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Of customers who repaid, how many came back and how far they got.

    Not lender-filtered: a customer can repay one lender and return through
    another, and filtering would drop exactly the journeys worth seeing.
    """
    return cached_endpoint(_key("repeatfunnel", date_from, date_to, None),
                           lambda: _guard(lambda: repeat_svc.repeat_funnel(date_from, date_to)))


@router.get("/funnel/repeat-gap")
def funnel_repeat_gap(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """How soon repeat customers come back, in bands."""
    return cached_endpoint(_key("repeatgap", date_from, date_to, None),
                           lambda: _guard(lambda: repeat_svc.repeat_return_gap(date_from, date_to)))


@router.get("/funnel/sequential")
def funnel_sequential(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Sequential drop-off from the assessment fee to disbursement.

    Anchored on the fee, so it does not depend on the pre-A.F. step ordering
    that is still unsettled against RapidMoney's own funnel.
    """
    return cached_endpoint(_key("seqdrop", date_from, date_to, None),
                           lambda: _guard(lambda: repeat_svc.sequential_dropoff(date_from, date_to)))


# ── Warming the heavy period reports ────────────────────────────────────────

def warm_period_reports() -> dict[str, str]:
    """Build the default Daily/Monthly/Quarterly/Yearly reports into the cache.

    Cold, these cost 28-42s: each scans ~13 months across seven multi-million
    row tables, because the monthly report alone carries twelve months of
    history. Warm, they answer in ~15ms. Nothing in between is reachable --
    the work is the work -- so the only question is who waits for it, and it
    should not be a person looking at a spinner.

    The cache key carries today's date, so the entries roll at IST midnight.
    This is therefore run on a schedule, not once at startup.

    Keys are built the same way the routes build them; if a route's defaults
    change this warms a key nobody reads, which costs a little time and
    misleads nobody. The parity test keeps the two in step.
    """
    today_str = perf.now_ist().date().isoformat()
    day = _valid_day(None)
    jobs = [
        (f"rpm_perf_daily:{day}:dod:disbursed:14:7:True:None:{today_str}",
         lambda: perf.period_report("daily", day=day, cmp="dod", best_by="disbursed",
                                    hist_n=14, follow=7, complete_only=True)),
        (f"rpm_perf_monthly:None:matched:7:True:None:{today_str}",
         lambda: perf.period_report("monthly", month=None, mode="matched",
                                    follow=7, complete_only=True)),
        # Bound once: calling _valid_day twice could straddle IST midnight and
        # warm a key the route will never build.
        (f"rpm_perf_quarterly:{day}:matched:7:True:None:{today_str}",
         lambda: perf.period_report("quarterly", quarter=day, mode="matched",
                                    follow=7, complete_only=True)),
        # The journey funnel is 22s cold: it resolves one representative
        # workflow per user across 4.7M rows.
        (_key("jfunnel", None, None, None),
         lambda: svc.journey_funnel(None, None, None)),
        (f"rpm_perf_yearly:fy:None:ytd:True:None:{today_str}",
         lambda: perf.period_report("yearly", year_type="fy", year=None,
                                    mode="ytd", complete_only=True)),
    ]
    out: dict[str, str] = {}
    for key, build in jobs:
        try:
            cached_endpoint(key, build, heavy=True)
            out[key.split(":")[0]] = "ok"
        except Exception as exc:                       # one slow report must not
            out[key.split(":")[0]] = f"failed: {exc}"  # stop the others warming
    return out


@router.get("/channels")
def channels_list(date_from: str | None = Query(None), date_to: str | None = Query(None)):
    """Acquisition channels worth filtering by, busiest first.

    Scoped to channels that actually produced loans: a dropdown of every
    utm_source ever seen is a dropdown nobody can use.
    """
    return cached_endpoint(_key("channels", date_from, date_to, None),
                           lambda: _guard(lambda: channels_svc.channels(date_from, date_to)))
