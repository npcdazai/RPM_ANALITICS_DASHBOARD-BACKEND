"""Read side of the incremental KPI rollups (`analytics.*`).

The rollup worker (app/workers/rollup.py) keeps three tables current:
    analytics.daily_metrics      one row per (metric, IST day, dimension)
    analytics.journey_facts      one row per journey (Executive Overview frame)
    analytics.rollup_watermarks  per-source progress, freshness and errors

This module answers dashboard queries from them **only when it is safe**:
  * the feature flag ANALYTICS_ROLLUPS_ENABLED=1 is set, and
  * every source the query depends on has been backfilled, and its last
    successful incremental run is younger than ANALYTICS_MAX_LAG_SECONDS
    (default 300 s).

Otherwise every function returns None and the caller runs its original live
SQL. A missing `analytics` schema (migration 009 not applied) is treated as
"not ready" — the dashboard never fails because rollups are absent.

Output contract
    Each `*_rows()` function returns rows with the same column names, the same
    Python types (int for counts, Decimal for sums, str months, date days) and
    the same ordering as the live query it replaces. tests/db/test_rollup_parity.py
    proves this on fixture data.

Day semantics
    `day` is the Asia/Kolkata calendar date — identical to `col::date` and
    `TO_CHAR(col, 'YYYY-MM')` under the app's session timezone.
"""
from __future__ import annotations

import logging
import os
import threading
import time

import psycopg2

from app.core.database import run_query
from app.services._sql.disbursed import completed_disbursal

logger = logging.getLogger("rpm.rollups")

MAX_LAG_SECONDS = int(os.getenv("ANALYTICS_MAX_LAG_SECONDS", "300"))
_STATE_TTL_SECONDS = 15.0


def enabled() -> bool:
    # Read at call time so tests and ops can flip it without a re-import.
    return os.getenv("ANALYTICS_ROLLUPS_ENABLED", "0") == "1"


_state_lock = threading.Lock()
_state: dict = {"at": 0.0, "fresh": set()}
_warned_missing = False


def _fresh_sources() -> set[str]:
    """Sources that are backfilled and recently refreshed. Cached for 15 s per
    process so readiness checks cost at most one tiny query per 15 s."""
    global _warned_missing
    now = time.monotonic()
    with _state_lock:
        if now - _state["at"] < _STATE_TTL_SECONDS:
            return _state["fresh"]
    try:
        rows = run_query(
            """
            SELECT source
            FROM analytics.rollup_watermarks
            WHERE backfilled_at IS NOT NULL
              AND last_success_at IS NOT NULL
              AND last_success_at >= now() - make_interval(secs => %(lag)s)
            """,
            {"lag": MAX_LAG_SECONDS},
        )
        fresh = {r["source"] for r in rows}
    except psycopg2.errors.UndefinedTable:
        if not _warned_missing:
            _warned_missing = True
            logger.warning("analytics.rollup_watermarks missing — rollups disabled "
                           "until migration 009 is applied and backfilled.")
        fresh = set()
    except psycopg2.Error as e:
        logger.warning("rollup readiness check failed (%s) — serving live", e)
        fresh = set()
    with _state_lock:
        _state["at"] = now
        _state["fresh"] = fresh
    return fresh


def ready(*sources: str) -> bool:
    if not enabled():
        return False
    fresh = _fresh_sources()
    return all(s in fresh for s in sources)


def reset_state() -> None:
    """Forget the cached readiness (tests, or after a manual backfill)."""
    with _state_lock:
        _state["at"] = 0.0
        _state["fresh"] = set()


def journey_facts_ready() -> bool:
    return ready("journey_facts")


# Which source table feeds each metric (watermark key = source table name).
METRIC_SOURCE = {
    "signups": "core_users",
    "kyc_profiles": "kyc_profiles",
    "af_paid": "billing_payments",          # 01-Dec-2026: completed assessment-fee payments
    "af_confirmed_created": "billing_assessment_fees",
    "loans_created": "lending_loans",
    "disbursed": "lending_loan_disbursements",
    "repayments": "billing_payments",
    "workflows": "journey_workflows",
    "bre": "lending_loan_bre_evaluations",
    "credit": "kyc_credit_scores",
    "credit_all": "kyc_credit_scores",
    "utm_source": "journey_workflow_utm",
    "steps_completed": "journey_workflow_steps",
}


# ── Headline totals: rollup + live tail ─────────────────────────────────────
# Exact all-time totals = rollup days before TAIL_CUTOFF_DAY + a live indexed
# COUNT/SUM of source rows dated on/after it. The cutoff is the start of
# YESTERDAY (IST), not today: the worker recomputes today and yesterday on
# every pass, so rows from the last minutes before midnight are still in the
# tail until a pass has rolled them up. A rollup day is
# (col AT TIME ZONE 'Asia/Kolkata')::date, so `day < cutoff` and
# `col >= cutoff::timestamp AT TIME ZONE 'Asia/Kolkata'` split the rows with
# no overlap and no gap.
TZ = "Asia/Kolkata"
TAIL_CUTOFF_DAY = f"((now() AT TIME ZONE '{TZ}')::date - 1)"

# name -> (rollup metric, source table, date column, exact KPI filter,
#          [(rollup sum column, live sum expression)])
HEADLINE_KPIS: dict[str, tuple] = {
    "signups": ("signups", "core_users", "created_at", "TRUE", []),
    "kyc": ("kyc_profiles", "kyc_profiles", "created_at", "TRUE", []),
    "bureau": ("credit_all", "kyc_credit_scores", "fetched_at", "TRUE", []),
    "fees": ("af_paid", "billing_payments", "completed_at",
             "payment_type = 'assessment_fee' AND status = 'completed' AND NOT COALESCE(is_simulation, FALSE) AND completed_at IS NOT NULL",
             [("amount", "amount")]),
    "disbursed": ("disbursed", "lending_loan_disbursements", "disbursed_at",
                  f"{completed_disbursal()} AND disbursed_at IS NOT NULL",
                  [("amount", "amount"), ("amount2", "net_disbursed_amount")]),
}


def _headline_sql() -> str:
    cut_ts = f"((SELECT d FROM c)::timestamp AT TIME ZONE '{TZ}')"
    metrics = ", ".join(f"'{k[0]}'" for k in HEADLINE_KPIS.values())
    cols, tails = [], []
    for name, (metric, src, col, where, sums) in HEADLINE_KPIS.items():
        live = ", ".join([f"count(*) AS n"] + [f"COALESCE(SUM({le}), 0) AS {rc}" for rc, le in sums])
        tails.append(f"(SELECT {live} FROM {src} WHERE ({where}) AND {col} >= {cut_ts}) t_{name}")
        cols.append(f"COALESCE((SELECT cnt FROM r WHERE metric = '{metric}'), 0)::bigint + t_{name}.n AS {name}")
        for rc, _ in sums:
            cols.append(f"COALESCE((SELECT {rc} FROM r WHERE metric = '{metric}'), 0) + t_{name}.{rc} "
                        f"AS {name}_{rc}")
    return f"""
        WITH c AS (SELECT {TAIL_CUTOFF_DAY} AS d),
        r AS (
            SELECT metric, SUM(cnt) AS cnt, SUM(amount) AS amount, SUM(amount2) AS amount2
            FROM analytics.daily_metrics, c
            WHERE metric IN ({metrics}) AND day < c.d
            GROUP BY metric
        )
        SELECT {", ".join(cols)},
               (SELECT count(*) FROM lending_loan_disbursements WHERE status = 'pending') AS pending
        FROM c, {", ".join(tails)}"""


_HEADLINE_SQL = _headline_sql()


def headline_totals() -> dict | None:
    """All headline totals in ONE query, exact: rollup days before the cutoff
    + live tail since it (see TAIL_CUTOFF_DAY), plus the live pending count.
    Keys: signups, kyc, bureau, fees, fees_amount, disbursed,
    disbursed_amount, disbursed_amount2 (net), pending. None (caller serves
    live SQL) unless every source rollup is backfilled and fresh."""
    if not ready(*{k[1] for k in HEADLINE_KPIS.values()}):
        return None
    try:
        return run_query(_HEADLINE_SQL)[0]
    except psycopg2.Error as e:
        logger.warning("headline totals rollup read failed (%s) — serving live", e)
        return None


# ── /overview/platform-summary: signups by platform + first/repeat fees ──────
# Range [d0, d1] (IST days) = rollup days before TAIL_CUTOFF_DAY + live tail
# from it (same split as headline_totals). Rollup rows written before the
# 02-Dec-2026 spec change carry amount2 = NULL (no split yet): if any such day
# falls in the range the function returns None and the caller runs the exact
# live query, so numbers are never wrong while `rollup rebuild` is running.
_AF_LIVE = ("p.payment_type = 'assessment_fee' AND p.status = 'completed' "
            "AND NOT COALESCE(p.is_simulation, FALSE) AND p.completed_at IS NOT NULL")
_PLATFORM_SUMMARY_SQL = f"""
    WITH c AS (SELECT {TAIL_CUTOFF_DAY} AS d),
    r AS (
        SELECT metric, SUM(cnt)::bigint AS cnt, SUM(cnt_a)::bigint AS a, SUM(cnt_b)::bigint AS b,
               SUM(amount) AS amt, SUM(amount2) AS amt2,
               COUNT(*) FILTER (WHERE amount2 IS NULL) AS unsplit
        FROM analytics.daily_metrics, c
        WHERE metric IN ('signups', 'af_paid')
          AND day >= %(d0)s::date AND day <= %(d1)s::date AND day < c.d
        GROUP BY metric
    ),
    lo AS (SELECT (GREATEST(%(d0)s::date, (SELECT d FROM c))::timestamp AT TIME ZONE '{TZ}') AS ts),
    hi AS (SELECT ((%(d1)s::date + 1)::timestamp AT TIME ZONE '{TZ}') AS ts),
    su_t AS (
        SELECT COUNT(*) AS cnt,
               COUNT(*) FILTER (WHERE platform = 'web') AS a,
               COUNT(*) FILTER (WHERE platform IN ('mobile', 'android', 'ios')) AS b
        FROM core_users WHERE created_at >= (SELECT ts FROM lo) AND created_at < (SELECT ts FROM hi)
    ),
    fee_t AS (
        SELECT COUNT(*) AS cnt, COALESCE(SUM(p.amount), 0) AS amt,
               COUNT(*) FILTER (WHERE f.first) AS a,
               COALESCE(SUM(p.amount) FILTER (WHERE f.first), 0) AS amt2
        FROM billing_payments p
        CROSS JOIN LATERAL (SELECT NOT EXISTS (
            SELECT 1 FROM billing_payments e
            WHERE e.user_id = p.user_id
              AND e.payment_type = 'assessment_fee' AND e.status = 'completed'
              AND NOT COALESCE(e.is_simulation, FALSE) AND e.completed_at IS NOT NULL
              AND (e.completed_at < p.completed_at
                   OR (e.completed_at = p.completed_at AND e.kyc_id < p.kyc_id))) AS first) f
        WHERE {_AF_LIVE}
          AND p.completed_at >= (SELECT ts FROM lo) AND p.completed_at < (SELECT ts FROM hi)
    )
    SELECT COALESCE((SELECT unsplit FROM r WHERE metric = 'signups'), 0)
             + COALESCE((SELECT unsplit FROM r WHERE metric = 'af_paid'), 0) AS unsplit,
           COALESCE((SELECT cnt FROM r WHERE metric = 'signups'), 0) + su_t.cnt AS su_all,
           COALESCE((SELECT a   FROM r WHERE metric = 'signups'), 0) + su_t.a   AS su_web,
           COALESCE((SELECT b   FROM r WHERE metric = 'signups'), 0) + su_t.b   AS su_app,
           COALESCE((SELECT cnt  FROM r WHERE metric = 'af_paid'), 0) + fee_t.cnt  AS fee_all,
           COALESCE((SELECT amt  FROM r WHERE metric = 'af_paid'), 0) + fee_t.amt  AS fee_amt,
           COALESCE((SELECT a    FROM r WHERE metric = 'af_paid'), 0) + fee_t.a    AS fee_first,
           COALESCE((SELECT amt2 FROM r WHERE metric = 'af_paid'), 0) + fee_t.amt2 AS fee_first_amt
    FROM su_t, fee_t"""


def platform_summary_totals(d0: str, d1: str) -> dict | None:
    """Signups by platform and first/repeat fees for IST days [d0, d1] from
    the daily rollup + live tail. None (caller serves the live query) when the
    rollups are not fresh or any day in the range lacks the split."""
    if not ready("core_users", "billing_payments"):
        return None
    try:
        row = run_query(_PLATFORM_SUMMARY_SQL, {"d0": d0, "d1": d1})[0]
    except psycopg2.Error as e:
        logger.warning("platform summary rollup read failed (%s) — serving live", e)
        return None
    if row["unsplit"]:
        return None
    return row


# ── /funnel activity: sign-ups in a range (03-Dec-2026) ─────────────────────
# Rollup days before TAIL_CUTOFF_DAY + live core_users count from the cutoff:
# the same split as headline_totals. All time when no range is given.
def signups_count(date_from: str | None, date_to: str | None) -> int | None:
    if not ready(METRIC_SOURCE["signups"]):
        return None
    cut_ts = f"(({TAIL_CUTOFF_DAY})::timestamp AT TIME ZONE '{TZ}')"
    if date_from and date_to:
        roll = "AND day >= %(date_from)s::date AND day <= %(date_to)s::date"
        tail = (f"created_at >= GREATEST({cut_ts}, %(date_from)s::date::timestamptz) "
                f"AND created_at < %(date_to)s::date + INTERVAL '1 day'")
        params = {"date_from": date_from, "date_to": date_to}
    else:
        roll, tail, params = "", f"created_at >= {cut_ts}", {}
    sql = f"""
        SELECT COALESCE((SELECT SUM(cnt) FROM analytics.daily_metrics
                         WHERE metric = 'signups' AND day < {TAIL_CUTOFF_DAY} {roll}), 0)::bigint
             + (SELECT COUNT(*) FROM core_users WHERE {tail}) AS n"""
    try:
        return int(run_query(sql, params)[0]["n"])
    except psycopg2.Error as e:
        logger.warning("signups rollup read failed (%s) - serving live", e)
        return None


# ── /funnel activity: completed steps (03-Dec-2026) ─────────────────────────
# Rollup days before TAIL_CUTOFF_DAY + the live query from the cutoff (same
# split as headline_totals). Rows: k='step', code (NULL for a step with no
# step_code, stored as '' in dim1), n, rep: the shape of the live step part.
def activity_steps(date_from: str | None, date_to: str | None):
    if not ready(METRIC_SOURCE["steps_completed"]):
        return None
    from app.repositories.funnel import STEPS_SELECT, steps_ctes   # avoid an import cycle
    cut_ts = f"(({TAIL_CUTOFF_DAY})::timestamp AT TIME ZONE '{TZ}')"
    if date_from and date_to:
        roll_rng = "AND day >= %(date_from)s::date AND day <= %(date_to)s::date"
        def tail_rng(col):
            return (f"{col} >= GREATEST({cut_ts}, %(date_from)s::date::timestamptz) "
                    f"AND {col} < %(date_to)s::date + INTERVAL '1 day'")
        params = {"date_from": date_from, "date_to": date_to}
    else:
        roll_rng = ""
        def tail_rng(col):
            return f"{col} >= {cut_ts}"
        params = {}
    sql = f"""
        WITH _roll AS (
            SELECT NULLIF(dim1, '') AS code, SUM(cnt)::bigint AS n, SUM(cnt_a)::bigint AS rep
            FROM analytics.daily_metrics
            WHERE metric = 'steps_completed' AND day < {TAIL_CUTOFF_DAY} {roll_rng}
            GROUP BY 1
        ),
        {steps_ctes(tail_rng)},
        _tail AS ({STEPS_SELECT}
        )
        SELECT 'step' AS k, code, SUM(n)::bigint AS n, SUM(rep)::bigint AS rep
        FROM (SELECT * FROM _roll UNION ALL SELECT * FROM _tail) x
        GROUP BY code"""
    try:
        return run_query(sql, params)
    except psycopg2.Error as e:
        logger.warning("steps_completed rollup read failed (%s) - serving live", e)
        return None


def _q(metric: str, sql: str, params: dict | None = None):
    if not ready(METRIC_SOURCE[metric]):
        return None
    p = {"m": metric}
    if params:
        p.update(params)
    try:
        return run_query(sql, p)
    except psycopg2.Error as e:
        logger.warning("rollup read failed for %s (%s) — serving live", metric, e)
        return None


_MONTH = "to_char(day, 'YYYY-MM')"


# ── Generic shapes ───────────────────────────────────────────────────────────

def monthly_count(metric: str, cnt_alias: str = "cnt"):
    """`SELECT TO_CHAR(col,'YYYY-MM') AS month, COUNT(*) AS <alias> … GROUP BY 1 ORDER BY 1`"""
    return _q(metric, f"""
        SELECT {_MONTH} AS month, SUM(cnt)::bigint AS {cnt_alias}
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1""")


def months_list(metric: str):
    """`SELECT DISTINCT TO_CHAR(col,'YYYY-MM') AS month … ORDER BY 1`"""
    return _q(metric, f"""
        SELECT DISTINCT {_MONTH} AS month
        FROM analytics.daily_metrics WHERE metric = %(m)s
        ORDER BY 1""")


def daily_count_since(metric: str, days: int):
    """`SELECT col::date AS day, COUNT(*) AS cnt … WHERE col >= CURRENT_DATE - <days> …`"""
    return _q(metric, """
        SELECT day AS day, SUM(cnt)::bigint AS cnt
        FROM analytics.daily_metrics
        WHERE metric = %(m)s AND day >= CURRENT_DATE - %(n)s
        GROUP BY 1 ORDER BY 1""", {"n": int(days)})


# ── Specific shapes (one per replaced live query) ────────────────────────────

def overview_monthly_fees():
    return _q("af_paid", f"""
        SELECT {_MONTH} AS month, SUM(cnt)::bigint AS fees_cnt,
               COALESCE(SUM(amount), 0) AS fees_total
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1""")


def fees_monthly():
    return _q("af_paid", f"""
        SELECT {_MONTH} AS month, SUM(cnt)::bigint AS cnt, SUM(amount) AS total
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1""")


def fees_daily(with_avg: bool, aliases=("day", "cnt", "total", "avg_amount"), desc=False):
    d, c, t, a = aliases
    avg = (f", ROUND(SUM(amount) / NULLIF(SUM(amount_n), 0), 2) AS {a}"
           if with_avg else "")
    return _q("af_paid", f"""
        SELECT day AS {d}, SUM(cnt)::bigint AS {c}, SUM(amount) AS {t}{avg}
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1 {'DESC' if desc else ''}""")


def fees_agg():
    return _q("af_paid", """
        SELECT COALESCE(SUM(cnt), 0)::bigint AS cnt, COALESCE(SUM(amount), 0) AS total
        FROM analytics.daily_metrics WHERE metric = %(m)s""")


def disb_monthly(aliases=("cnt", "gross", "net")):
    c, g, n = aliases
    return _q("disbursed", f"""
        SELECT {_MONTH} AS month, SUM(cnt)::bigint AS {c},
               SUM(amount) AS {g}, SUM(amount2) AS {n}
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1""")


def disb_daily():
    return _q("disbursed", """
        SELECT day AS day, SUM(cnt)::bigint AS cnt, SUM(amount) AS total
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1""")


def disb_kpi_agg():
    return _q("disbursed", """
        SELECT COALESCE(SUM(cnt), 0)::bigint AS cnt,
               COALESCE(SUM(amount), 0) AS gross,
               COALESCE(SUM(amount2), 0) AS net
        FROM analytics.daily_metrics WHERE metric = %(m)s""")


def repay_monthly():
    return _q("repayments", f"""
        SELECT {_MONTH} AS month, SUM(cnt)::bigint AS cnt, SUM(amount) AS total
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1""")


def repay_daily_since(days: int):
    return _q("repayments", """
        SELECT day AS day, SUM(cnt)::bigint AS cnt, SUM(amount) AS total
        FROM analytics.daily_metrics
        WHERE metric = %(m)s AND day >= CURRENT_DATE - %(n)s
        GROUP BY 1 ORDER BY 1""", {"n": int(days)})


def workflows_monthly(date_from=None, date_to=None):
    rng = ""
    params = {}
    if date_from and date_to:
        rng = "AND day >= %(df)s::date AND day <= %(dt)s::date"
        params = {"df": date_from, "dt": date_to}
    return _q("workflows", f"""
        SELECT {_MONTH} AS month, SUM(cnt)::bigint AS total, SUM(cnt_a)::bigint AS rejected
        FROM analytics.daily_metrics WHERE metric = %(m)s {rng}
        GROUP BY 1 ORDER BY 1""", params)


def bre_monthly_trend():
    return _q("bre", f"""
        SELECT {_MONTH} AS month, SUM(cnt)::bigint AS total,
               SUM(cnt_a)::bigint AS approved, SUM(cnt_b)::bigint AS rejected
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1""")


def bre_processing_trend(alias: str):
    return _q("bre", f"""
        SELECT {_MONTH} AS month, SUM(amount) / SUM(amount_n) AS {alias}
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 HAVING SUM(amount_n) > 0 ORDER BY 1""")


def credit_monthly_trend():
    return _q("credit", f"""
        SELECT {_MONTH} AS month, SUM(cnt)::bigint AS cnt,
               SUM(amount) / SUM(cnt) AS avg_score
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1""")


def credit_monthly_quality():
    return _q("credit", f"""
        SELECT {_MONTH} AS month, SUM(cnt_a)::bigint AS good, SUM(cnt_b)::bigint AS below
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1 ORDER BY 1""")


def utm_monthly_source():
    return _q("utm_source", f"""
        SELECT {_MONTH} AS month, dim1 AS source, SUM(cnt)::bigint AS cnt
        FROM analytics.daily_metrics WHERE metric = %(m)s
        GROUP BY 1, 2 ORDER BY 1, 2""")
