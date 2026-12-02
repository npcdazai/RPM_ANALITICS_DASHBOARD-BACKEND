"""Overview — Python logic. See docs/architecture/three-layer-refactor.md §5.

Owns platform CTE construction (via app.services._sql.platform helpers), date-filter
f-string assembly, and all post-query arithmetic. Repo takes already-built
fragments as plain strings.

Preserves the `/today` quirks verbatim:
  * `_disb` + `_disb_filtered` CTEs are platform-filtered inside the service.
  * `_rep` has `today_repayments_partial = 0` (view has no partial status).
  * Response is a SUPERSET: raw column names from the big query AND the
    renamed card keys. Keep both.
"""
# 01-Dec-2026 (validation F7): fees are counted from the completed assessment-fee PAYMENTS (billing_payments),
# the same source as the Intel pages, instead of billing_assessment_fees.assessment_fee_confirmed (that flag lags:
# Nov 87,775 flagged vs 87,906 paid). The subquery keeps the old column names so the queries below are unchanged.
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from app.services._sql.disbursed import LOAN_STATUS_SQL, completed_disbursal
from app.services._sql.platform import platform_cte, pf_users
from app.repositories import overview as repo
from app.repositories import rollups

# IST has no daylight saving, so a fixed +05:30 offset is exact (and needs no
# tzdata, which Windows Python lacks).
_IST = timezone(timedelta(hours=5, minutes=30))


def kpis(platform: str) -> dict:
    cte, pf_ph, pf_uid, pf_lid = platform_cte(platform)
    row = repo.fetch_kpis(cte, pf_ph, pf_uid, pf_lid)

    s = row["total_signups"]
    k = row["total_kyc"]
    f = row["total_fees"]
    fa = float(row["total_fees_amt"])
    d = row["total_disb"]
    da = float(row["total_disb_amt"])

    return {
        "total_signups": s, "total_kyc": k, "total_fees": f,
        "total_fees_amt": fa, "total_disb": d, "total_disb_amt": da,
        "total_net": float(row["total_net"]), "pending": row["pending"],
        "avg_ticket": round(da / d) if d > 0 else 0,
        "kyc_rate": round(k / s * 100, 1) if s > 0 else 0,
        "fee_rate": round(f / k * 100, 1) if k > 0 else 0,
        "disb_rate": round(d / f * 100, 1) if f > 0 else 0,
    }


def hourly(platform: str) -> list[dict]:
    pfu = pf_users(platform)
    rows = repo.fetch_hourly(pfu)
    return [{"hour": int(r["hour"]), "today": r["today"], "yesterday": r["yesterday"]}
            for r in rows]


def hourly_fees(platform: str) -> list[dict]:
    # The original code called platform_cte twice and only kept the CTE part
    # when platform != "all". Preserved: same behavior.
    _, _, pf_uid, _ = platform_cte(platform)
    cte = ""
    if platform != "all":
        cte, _, pf_uid, _ = platform_cte(platform)
    rows = repo.fetch_hourly_fees(cte, pf_uid)
    return [
        {
            "hour": int(r["hour"]), "today": r["today"], "yesterday": r["yesterday"],
            "today_amt": float(r["today_amt"]),
            "yesterday_amt": float(r["yesterday_amt"]),
        }
        for r in rows
    ]


def today(platform: str) -> dict:
    cte, pf_ph, pf_uid, pf_lid = platform_cte(platform)

    rep_cte = f"""_rep AS (
            SELECT
                COUNT(*) FILTER (WHERE paid_at::date = CURRENT_DATE)                    AS today_repayments,
                COUNT(*) FILTER (WHERE paid_at::date = CURRENT_DATE - 1)                AS yesterday_repayments,
                COALESCE(SUM(paid_amount) FILTER (WHERE paid_at::date = CURRENT_DATE), 0)     AS today_repayments_amt,
                COALESCE(SUM(paid_amount) FILTER (WHERE paid_at::date = CURRENT_DATE - 1), 0) AS yesterday_repayments_amt,
                COUNT(*) FILTER (WHERE paid_at::date = CURRENT_DATE)                    AS today_repayments_full,
                0                                                                      AS today_repayments_partial,
                MAX(paid_at) FILTER (WHERE paid_at::date = CURRENT_DATE)                AS today_latest_payment
            -- 02-Dec-2026: the same rows as v_repayment_report (completed loan
            -- repayments of an existing loan), read straight from billing_payments
            -- with an indexable completed_at range. The view joined loan terms and
            -- per-loan repayment totals and filtered on paid_at::date, which ruled
            -- out the (payment_type, status, completed_at) index: 4.8 s cold.
            FROM (SELECT p.loan_id, p.completed_at AS paid_at, p.amount AS paid_amount
                  FROM billing_payments p
                  WHERE p.payment_type = 'loan_repayment' AND p.status = 'completed'
                    AND ((p.completed_at AT TIME ZONE 'Asia/Kolkata')::date BETWEEN CURRENT_DATE - 1 AND CURRENT_DATE)   -- idx_payments_day
                    AND EXISTS (SELECT 1 FROM lending_loans l WHERE l.loan_id = p.loan_id)) r
            WHERE TRUE {pf_lid}
        )"""
    fee_cte = f"""_fees AS (
        SELECT
            COUNT(*) FILTER (WHERE d = 0 AND is_repeat = 0) AS today_fees_first,
            COUNT(*) FILTER (WHERE d = 0 AND is_repeat = 1) AS today_fees_repeat,
            COALESCE(SUM(amt) FILTER (WHERE d = 0 AND is_repeat = 0), 0) AS today_fees_first_amt,
            COALESCE(SUM(amt) FILTER (WHERE d = 0 AND is_repeat = 1), 0) AS today_fees_repeat_amt,
            COUNT(*) FILTER (WHERE d = 1 AND is_repeat = 0) AS yesterday_fees_first,
            COUNT(*) FILTER (WHERE d = 1 AND is_repeat = 1) AS yesterday_fees_repeat,
            COALESCE(SUM(amt) FILTER (WHERE d = 1 AND is_repeat = 0), 0) AS yesterday_fees_first_amt,
            COALESCE(SUM(amt) FILTER (WHERE d = 1 AND is_repeat = 1), 0) AS yesterday_fees_repeat_amt
        FROM (
            -- Only the two reported days are read; first/repeat is an indexed
            -- per-row check (repo.repeat_fee_expr) instead of ranking every
            -- paid fee in history. The platform filter is per user, so it
            -- never splits one user's fees.
            SELECT b.assessment_fee_amount AS amt,
                   {repo.repeat_fee_expr("b")} AS is_repeat,
                   CASE WHEN b.processing_fee_paid_at::date = CURRENT_DATE THEN 0 ELSE 1 END AS d
            FROM (SELECT p.user_id, p.kyc_id, p.amount AS assessment_fee_amount, p.completed_at AS processing_fee_paid_at, TRUE AS assessment_fee_confirmed, p.completed_at AS created_at FROM billing_payments p WHERE p.payment_type = 'assessment_fee' AND p.status = 'completed' AND NOT COALESCE(p.is_simulation, FALSE)) b
            WHERE b.assessment_fee_confirmed = true
              AND b.processing_fee_paid_at IS NOT NULL
              -- yesterday + today (IST), on the IST day: range scan of idx_payments_day
              AND ((b.processing_fee_paid_at AT TIME ZONE 'Asia/Kolkata')::date BETWEEN CURRENT_DATE - 1 AND CURRENT_DATE)
              {pf_uid}
            -- OFFSET 0 keeps this subquery from being flattened into the outer
            -- aggregate, which copied the per-row first/repeat check into each of
            -- the 4 FILTER clauses that read it (4x the index probes, 02-Dec-2026).
            OFFSET 0
        ) f
    )"""
    disb_cte = f"""_disb AS (
        SELECT
            d.loan_id,
            d.amount,
            d.disbursed_at,
            ROW_NUMBER() OVER (
                PARTITION BY l.customer_id
                ORDER BY d.disbursed_at ASC, d.loan_id ASC   -- deterministic on ties
            ) AS rn
        FROM lending_loan_disbursements d
        JOIN lending_loans l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status IN {LOAN_STATUS_SQL}
    ),
    _disb_filtered AS (
        SELECT * FROM _disb WHERE 1 = 1 {pf_lid}
    )"""
    full_cte = (f"{cte},\n{rep_cte},\n{fee_cte},\n{disb_cte}" if cte
                else f"WITH {rep_cte},\n{fee_cte},\n{disb_cte}")

    row = repo.fetch_today(full_cte, pf_ph, pf_uid, pf_lid)

    today_fees_count = row["today_fees_first"] + row["today_fees_repeat"]
    yesterday_fees_count = row["yesterday_fees_first"] + row["yesterday_fees_repeat"]
    today_disb_count = row["today_disb_fresh"] + row["today_disb_repeat"]
    yesterday_disb_count = row["yesterday_disb_fresh"] + row["yesterday_disb_repeat"]

    ready = repo.fetch_ready_for_disbursement()

    return {
        **{k: v for k, v in row.items()},
        "ready_for_disbursement_cnt": ready["cnt"],
        "ready_for_disbursement_amt": float(ready["amt"]),
        "today_signup_count": row["today_signups"],
        "yesterday_signup_count": row["yesterday_signups"],
        "today_fresh_fees_count": row["today_fees_first"],
        "today_repeat_fees_count": row["today_fees_repeat"],
        "today_fees_count": today_fees_count,
        "today_fresh_fees_amt": row["today_fees_first_amt"],
        "today_repeat_fees_amt": row["today_fees_repeat_amt"],
        "yesterday_fresh_fees_count": row["yesterday_fees_first"],
        "yesterday_repeat_fees_count": row["yesterday_fees_repeat"],
        "yesterday_fees_count": yesterday_fees_count,
        "yesterday_fresh_fees_amt": row["yesterday_fees_first_amt"],
        "yesterday_repeat_fees_amt": row["yesterday_fees_repeat_amt"],
        "today_fresh_disb_count": row["today_disb_fresh"],
        "today_repeat_disb_count": row["today_disb_repeat"],
        "today_disb_count": today_disb_count,
        "today_fresh_disb_amt": row["today_disb_fresh_amt"],
        "today_repeat_disb_amt": row["today_disb_repeat_amt"],
        "yesterday_fresh_disb_count": row["yesterday_disb_fresh"],
        "yesterday_repeat_disb_count": row["yesterday_disb_repeat"],
        "yesterday_disb_count": yesterday_disb_count,
        "yesterday_fresh_disb_amt": row["yesterday_disb_fresh_amt"],
        "yesterday_repeat_disb_amt": row["yesterday_disb_repeat_amt"],
    }


def range_summary(date_from, date_to, platform: str) -> dict:
    cte, pf_ph, pf_uid, pf_lid = platform_cte(platform)

    if date_from and date_to:
        su_filter  = f"created_at >= '{date_from}'::date AND created_at < '{date_to}'::date + INTERVAL '1 day' {pf_ph}"
        kyc_filter = f"created_at >= '{date_from}'::date AND created_at < '{date_to}'::date + INTERVAL '1 day' {pf_uid}"
        fee_filter = f"assessment_fee_confirmed = true AND processing_fee_paid_at >= '{date_from}'::date AND processing_fee_paid_at < '{date_to}'::date + INTERVAL '1 day' {pf_uid}"
        dis_filter = f"{completed_disbursal()} AND disbursed_at >= '{date_from}'::date AND disbursed_at < '{date_to}'::date + INTERVAL '1 day' {pf_lid}"
        rep_filter = f"payment_type = 'loan_repayment' AND status = 'completed' AND completed_at >= '{date_from}'::date AND completed_at < '{date_to}'::date + INTERVAL '1 day' {pf_uid}"
    else:
        su_filter  = f"created_at >= CURRENT_DATE {pf_ph}"
        kyc_filter = f"created_at >= CURRENT_DATE {pf_uid}"
        fee_filter = f"assessment_fee_confirmed = true AND processing_fee_paid_at >= CURRENT_DATE {pf_uid}"
        dis_filter = f"{completed_disbursal()} AND disbursed_at >= CURRENT_DATE {pf_lid}"
        rep_filter = f"payment_type = 'loan_repayment' AND status = 'completed' AND completed_at >= CURRENT_DATE {pf_uid}"

    row = repo.fetch_range(cte, su_filter, kyc_filter, fee_filter, dis_filter, rep_filter)
    return {k: (float(v) if hasattr(v, '__float__') and not isinstance(v, int) else v)
            for k, v in row.items()}


def platform_summary(date_from, date_to) -> dict:
    """All/Web/App breakdown — one SQL guarantees All = Web + App."""
    if date_from and date_to:
        d_su  = f"created_at >= '{date_from}'::date AND created_at < '{date_to}'::date + INTERVAL '1 day'"
        d_rep = f"payment_type='loan_repayment' AND status='completed' AND completed_at >= '{date_from}'::date AND completed_at < '{date_to}'::date + INTERVAL '1 day'"
    else:
        d_su  = "created_at >= CURRENT_DATE"
        d_rep = "payment_type='loan_repayment' AND status='completed' AND completed_at >= CURRENT_DATE"
    fee_lo = f"'{date_from}'::date" if date_from and date_to else "CURRENT_DATE"
    fee_hi = f"'{date_to}'::date + INTERVAL '1 day'" if date_from and date_to else "CURRENT_DATE + INTERVAL '1 day'"

    # Fast path: signups by platform and first/repeat fees summed from the
    # daily rollup (+ live tail), the rest from one light query.
    # Measured on production for a month: 73 s live -> about 1 s.
    today = datetime.now(_IST).date().isoformat()
    tot = rollups.platform_summary_totals(date_from or today, date_to or today)
    if tot is not None:
        rest = repo.fetch_platform_rest(d_rep, fee_lo, fee_hi)
        row = {
            **rest,
            "su_all": tot["su_all"], "su_web": tot["su_web"], "su_app": tot["su_app"],
            "su_unknown": tot["su_all"] - tot["su_web"] - tot["su_app"],
            "fee_all": tot["fee_all"],
            "fee_first_all": tot["fee_first"], "fee_repeat_all": tot["fee_all"] - tot["fee_first"],
            "fee_first_amt_all": tot["fee_first_amt"], "fee_repeat_amt_all": tot["fee_amt"] - tot["fee_first_amt"],
        }
    else:
        # Live path (rollups not ready / not yet rebuilt): two independent
        # statements in parallel (the request takes the slower one, not the
        # sum): signups by platform (a core_users scan) and fees / disbursals /
        # repayments (one sorted pass over the fee history).
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="platform-q") as ex:
            f_su = ex.submit(repo.fetch_signups_split, d_su)
            f_rest = ex.submit(repo.fetch_platform_summary, d_su, d_rep, fee_lo, fee_hi, live_signups=False)
            row = {**f_rest.result(), **f_su.result()}

    def _split(all_v, web_v, app_v, unknown_v):
        return {"all": all_v, "web": web_v, "app": app_v,
                "unknown": unknown_v, "tracked": True}

    def _total(all_v):
        # web/app are None (not 0) so the UI renders "—" rather than
        # claiming zero app volume. tracked=False marks it as un-measured.
        return {"all": all_v, "web": None, "app": None,
                "unknown": None, "tracked": False}

    return {
        "signups":    _split(row["su_all"], row["su_web"],
                             row["su_app"], row["su_unknown"]),
        "fees":       _split(row["fee_all"], row["fee_web"],
                             row["fee_app"], row["fee_unknown"]),
        "fees_first": _total(row["fee_first_all"]),
        "fees_repeat": _total(row["fee_repeat_all"]),
        "fees_first_amt": _total(row["fee_first_amt_all"]),
        "fees_repeat_amt": _total(row["fee_repeat_amt_all"]),
        "disbursals": _total(row["dis_all"]),
        "disbursals_amt": _total(row["dis_amt_all"]),
        "disbursals_first": _total(row["disb_first_all"]),
        "disbursals_repeat": _total(row["disb_repeat_all"]),
        "disbursals_first_amt": _total(row["disb_first_amt_all"]),
        "disbursals_repeat_amt": _total(row["disb_repeat_amt_all"]),
        "repayments": _split(row["rep_all"], row["rep_web"],
                             row["rep_app"], row["rep_unknown"]),
    }


def monthly() -> dict:
    signups = repo.fetch_monthly_signups()
    kyc = repo.fetch_monthly_kyc()
    fees = repo.fetch_monthly_fees()
    disb = repo.fetch_monthly_disb()

    kyc_list = [{"month": r["month"], "cnt": r["kyc_cnt"]} for r in kyc]
    fees_list = [
        {"month": r["month"], "cnt": r["fees_cnt"], "total": float(r["fees_total"])}
        for r in fees if r["fees_cnt"] > 0
    ]
    return {
        "signups": [{"month": r["month"], "cnt": r["cnt"]} for r in signups],
        "kyc": kyc_list,
        "fees": fees_list,
        "disbursements": [
            {"month": r["month"], "cnt": r["cnt"],
             "total": float(r["total"]), "net": float(r["net"])}
            for r in disb
        ],
    }
