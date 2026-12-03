"""Incremental KPI rollup worker.

Maintains `analytics.daily_metrics`, `analytics.journey_facts` and
`analytics.rollup_watermarks` (migration 009) so dashboard history is read from
small pre-aggregated tables instead of being recomputed from millions of
operational rows on every refresh.

    python -m app.workers.rollup status
    python -m app.workers.rollup backfill [--source NAME]   # initial full build
    python -m app.workers.rollup once                       # one incremental pass
    python -m app.workers.rollup run [--interval 60]        # loop forever
    python -m app.workers.rollup reconcile [--days 7]       # recompute recent days, purge deleted journeys
    python -m app.workers.rollup verify [--fix]             # compare monthly totals vs live, repair drift
    python -m app.workers.rollup nightly                    # reconcile + verify --fix (`run` does it daily)
    python -m app.workers.rollup rebuild --metric M [...]   # recompute all days of metrics (after a spec change)

Safety
  * Writes ONLY to the `analytics` schema. Never touches operational tables.
  * Uses the application's existing DB settings (DB_* in config). Creates no
    roles and changes no permissions.
  * A session-level advisory lock guarantees one worker at a time.
  * Every write is an idempotent recompute (delete + insert of the affected
    days / journeys inside one transaction): a retry, an overlap, or a crash
    mid-run can never double count.
  * The API ignores these tables until ANALYTICS_ROLLUPS_ENABLED=1 and the
    backfill + freshness checks pass (app/repositories/rollups.py).

Change detection
  The Mongo→PG sync stamps `_synced_at` on every write (`updated_at` on
  journey_workflow_utm, which has no `_synced_at`). Each pass processes rows
  with change-column > (previous watermark − ROLLUP_OVERLAP_SECONDS), recomputes
  the IST days those rows fall on plus the last ROLLUP_RECENT_DAYS days, and
  advances the watermark to the DB time captured *before* the pass started.

  What incremental passes cannot see, and how it is covered:
    * hard DELETEs in the source, and rows whose date column moved to a day
      outside the recent window → `reconcile` (recent days) and `verify --fix`
      (any month whose live total differs) repair them; schedule both.
    * a sync process whose clock lags the DB clock by more than the overlap
      → same repairs. (Assumption: `_synced_at` is set close to commit time.)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import date, timedelta

import psycopg2
import psycopg2.extras

from app.core.config import DB_HOST, DB_PORT, DB_NAME, ROLLUP_DB_PASSWORD, ROLLUP_DB_USER
from app.services._sql.journeys import (
    FACT_EXTRA_COLS,
    journey_fact_ext_flags,
    journey_fact_flags,
    journeys_raw_sql,
    not_test_predicate,
    phone_hash_expr,
)
from app.services._sql.loan_book import LOAN_BOOK_REFRESH_SQL
from app.services._sql.disbursed import completed_disbursal

logger = logging.getLogger("rpm.rollup")

OVERLAP_SECONDS = int(os.getenv("ROLLUP_OVERLAP_SECONDS", "600"))
RECENT_DAYS = int(os.getenv("ROLLUP_RECENT_DAYS", "2"))
STATEMENT_TIMEOUT_MS = int(os.getenv("ROLLUP_STATEMENT_TIMEOUT_MS", "600000"))
FACT_BATCH = int(os.getenv("ROLLUP_FACT_BATCH", "20000"))
_LOCK_KEY = "qm_rollup_worker"
_TZ = "Asia/Kolkata"


# ── Metric definitions ──────────────────────────────────────────────────────
# Each spec reproduces exactly the WHERE clause and aggregates of the live
# queries it replaces (see app/repositories/rollups.py for the read side).

@dataclass(frozen=True)
class MetricSpec:
    metric: str
    source: str
    date_col: str
    family: str
    where: str = "TRUE"
    dim1: str = "''"
    cnt_a: str = "0"
    cnt_b: str = "0"
    amount: str = "NULL::numeric"
    amount2: str = "NULL::numeric"
    amount_n: str = "0"
    change_col: str = "_synced_at"
    # Extra predicate for change detection only (affected_days). Lets a spec
    # detect changes through a partial index (e.g. status = 'completed').
    change_where: str = "TRUE"


# A paid assessment fee is the user's FIRST when no completed fee of the same
# user is strictly earlier (or at the same time with a lower kyc_id) — the
# exact rule of repositories/overview.repeat_fee_expr. Evaluated per row of
# the day being rolled up (correlated on the outer `billing_payments` row),
# so /overview/platform-summary can sum first/repeat fees over any range from
# daily rows instead of re-deciding it for every fee per request.
_AF_FIRST = """NOT EXISTS (
        SELECT 1 FROM billing_payments e
        WHERE e.user_id = billing_payments.user_id
          AND e.payment_type = 'assessment_fee' AND e.status = 'completed'
          AND NOT COALESCE(e.is_simulation, FALSE) AND e.completed_at IS NOT NULL
          AND (e.completed_at < billing_payments.completed_at
               OR (e.completed_at = billing_payments.completed_at AND e.kyc_id < billing_payments.kyc_id)))"""

# A completed step counts as "repeat" when its journey's user had a loan
# created before the journey started (= /funnel activity mode, 03-Dec-2026).
_STEP_REPEAT = """EXISTS (
        SELECT 1 FROM journey_workflows w JOIN lending_loans l ON l.borrower_id = w.user_id
        WHERE w.workflow_id = journey_workflow_steps.workflow_id
          AND l.created_at < w.workflow_started_at)"""

SPECS: tuple[MetricSpec, ...] = (
    # cnt_a / cnt_b = signups on web / app (platform split for the overview);
    # amount2 = 0 marks a day aggregated with that split (older rows: NULL).
    MetricSpec("signups", "core_users", "created_at", "signups",
               cnt_a="COUNT(*) FILTER (WHERE platform = 'web')",
               cnt_b="COUNT(*) FILTER (WHERE platform IN ('mobile', 'android', 'ios'))",
               amount2="0::numeric"),
    MetricSpec("kyc_profiles", "kyc_profiles", "created_at", "kyc"),
    # 01-Dec-2026 (validation F7): AF paid = completed assessment-fee payments (was the lagging confirmed flag)
    # 02-Dec-2026: cnt_a = first fees, amount2 = their amount (never NULL, so
    # NULL marks a day not yet aggregated with the split).
    MetricSpec("af_paid", "billing_payments", "completed_at", "fees",
               where="payment_type = 'assessment_fee' AND status = 'completed' AND NOT COALESCE(is_simulation, FALSE)",
               amount="SUM(amount)", amount_n="COUNT(amount)",
               cnt_a=f"COUNT(*) FILTER (WHERE {_AF_FIRST})",
               amount2=f"COALESCE(SUM(amount) FILTER (WHERE {_AF_FIRST}), 0)"),
    MetricSpec("af_confirmed_created", "billing_assessment_fees", "created_at", "funnel",
               where="assessment_fee_confirmed = true"),
    MetricSpec("loans_created", "lending_loans", "created_at", "funnel"),
    # 02-Dec-2026: a disbursal counts only when its loan is active/closed/overdue
    # (EXISTS on lending_loans, so the watermark source stays this table).
    MetricSpec("disbursed", "lending_loan_disbursements", "disbursed_at", "disbursements",
               where=completed_disbursal(),
               amount="SUM(amount)", amount2="SUM(net_disbursed_amount)",
               amount_n="COUNT(amount)"),
    MetricSpec("repayments", "billing_payments", "completed_at", "repayments",
               where="payment_type = 'loan_repayment' AND status = 'completed'",
               amount="SUM(amount)", amount_n="COUNT(amount)"),
    MetricSpec("workflows", "journey_workflows", "created_at", "rejections",
               cnt_a="COUNT(*) FILTER (WHERE is_rejected = true)"),
    MetricSpec("bre", "lending_loan_bre_evaluations", "evaluation_date", "bre",
               cnt_a="COUNT(*) FILTER (WHERE decision_status = 'approved')",
               cnt_b="COUNT(*) FILTER (WHERE decision_status = 'rejected')",
               amount="SUM(processing_time_ms) FILTER (WHERE processing_time_ms > 0)",
               amount_n="COUNT(*) FILTER (WHERE processing_time_ms IS NOT NULL AND processing_time_ms > 0)"),
    MetricSpec("credit", "kyc_credit_scores", "fetched_at", "credit",
               where="score IS NOT NULL AND score > 0",
               amount="SUM(score)",
               cnt_a="COUNT(*) FILTER (WHERE score >= 700)",
               cnt_b="COUNT(*) FILTER (WHERE score < 700)"),
    # Every bureau pull, scored or not: the exact whole-table total behind
    # /credit's bureau count (rollups.headline_totals()["bureau"]).
    MetricSpec("credit_all", "kyc_credit_scores", "fetched_at", "credit"),
    # 03-Dec-2026: completed journey steps per IST day and step (dim1), cnt_a =
    # repeat, for the /funnel activity mode. Changes are detected on
    # completed_at through idx_steps_completed_at (migration 008, partial on
    # status = 'completed'); the table has no _synced_at index. A step that
    # stops being completed, or a completed_at moved outside the recent days,
    # is repaired by the nightly reconcile + verify --fix.
    MetricSpec("steps_completed", "journey_workflow_steps", "completed_at", "funnel",
               where="status = 'completed'", dim1="COALESCE(step_code, '')",
               cnt_a=f"COUNT(*) FILTER (WHERE {_STEP_REPEAT})",
               change_col="completed_at", change_where="status = 'completed'"),
    MetricSpec("utm_source", "journey_workflow_utm", "utm_timestamp", "utm",
               dim1="COALESCE(NULLIF(TRIM(utm_source), ''), 'Direct')",
               change_col="updated_at"),
)

FACTS_SOURCE = "journey_facts"
FACTS_FAMILY = "business"
LOAN_BOOK_SOURCE = "loan_book"
LOAN_BOOK_FAMILY = "book"
# Pepper for the phone hash that joins journeys to WhatsApp campaign touches
# (app/workers/campaigns_import.py must use the same value).
PHONE_PEPPER = os.getenv("CAMPAIGN_PHONE_PEPPER", "")
# Journeys whose campaign family is recomputed on every pass even if their own
# rows did not change: a campaign touch credits signups up to 7 days later and
# touches arrive with the import's lag.
FAMILY_RECENT_DAYS = int(os.getenv("ROLLUP_FAMILY_RECENT_DAYS", "8"))


def sources() -> list[str]:
    seen: list[str] = []
    for s in SPECS:
        if s.source not in seen:
            seen.append(s.source)
    return seen


def specs_for(source: str) -> list[MetricSpec]:
    return [s for s in SPECS if s.source == source]


# ── Connection ──────────────────────────────────────────────────────────────

def connect(statement_timeout_ms: int = STATEMENT_TIMEOUT_MS):
    """A dedicated (non-pooled, read-write) connection as the worker's own
    role (ROLLUP_DB_USER, default: the app role). Session timezone matches the
    API pool so IST day buckets agree."""
    conn = psycopg2.connect(
        host=DB_HOST, port=DB_PORT, user=ROLLUP_DB_USER, password=ROLLUP_DB_PASSWORD, dbname=DB_NAME,
        connect_timeout=30, application_name="qm-rollup-worker",
        options=f"-c timezone={_TZ} -c statement_timeout={int(statement_timeout_ms)}",
    )
    conn.autocommit = False
    return conn


class AlreadyRunning(RuntimeError):
    pass


def acquire_lock(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (_LOCK_KEY,))
        ok = cur.fetchone()[0]
    conn.commit()
    if not ok:
        raise AlreadyRunning("another rollup worker holds the lock")


def release_lock(conn) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (_LOCK_KEY,))
        conn.commit()
    except psycopg2.Error:
        pass


# ── Watermarks / run log ────────────────────────────────────────────────────

def _db_now(cur):
    """DB clock (works with tuple and dict cursors)."""
    cur.execute("SELECT now() AS now")
    row = cur.fetchone()
    return row["now"] if isinstance(row, dict) else row[0]


def get_watermark(cur, source: str) -> dict | None:
    cur.execute("SELECT * FROM analytics.rollup_watermarks WHERE source = %s", (source,))
    return cur.fetchone()


def _mark_success(cur, source: str, synced_upto, rows: int, backfilled: bool = False) -> None:
    cur.execute(
        """
        INSERT INTO analytics.rollup_watermarks
            (source, synced_upto, backfilled_at, last_success_at, rows_written,
             consecutive_failures, lag_seconds)
        VALUES (%(s)s, %(u)s, CASE WHEN %(b)s THEN now() END, now(), %(r)s, 0,
                EXTRACT(EPOCH FROM now() - %(u)s))
        ON CONFLICT (source) DO UPDATE SET
            synced_upto = EXCLUDED.synced_upto,
            backfilled_at = COALESCE(CASE WHEN %(b)s THEN now() END,
                                     analytics.rollup_watermarks.backfilled_at),
            last_success_at = now(),
            rows_written = analytics.rollup_watermarks.rows_written + EXCLUDED.rows_written,
            consecutive_failures = 0,
            lag_seconds = EXCLUDED.lag_seconds
        """,
        {"s": source, "u": synced_upto, "r": rows, "b": backfilled},
    )


def _mark_failure(conn, source: str, err: Exception) -> None:
    conn.rollback()
    msg = f"{type(err).__name__}: {str(err).splitlines()[0][:500]}"
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO analytics.rollup_watermarks (source, last_error, last_error_at, consecutive_failures)
            VALUES (%s, %s, now(), 1)
            ON CONFLICT (source) DO UPDATE SET
                last_error = EXCLUDED.last_error, last_error_at = now(),
                consecutive_failures = analytics.rollup_watermarks.consecutive_failures + 1
            """,
            (source, msg),
        )
    conn.commit()
    logger.error("rollup source %s failed: %s", source, msg)


def _start_run(conn, mode: str) -> int:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO analytics.rollup_runs (mode) VALUES (%s) RETURNING id", (mode,))
        run_id = cur.fetchone()[0]
    conn.commit()
    return run_id


def _finish_run(conn, run_id: int, status: str, details: dict, error: str | None = None) -> None:
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE analytics.rollup_runs SET finished_at = now(), status = %s, details = %s, error = %s "
            "WHERE id = %s",
            (status, json.dumps(details, default=str), error, run_id),
        )
    conn.commit()


# ── daily_metrics ───────────────────────────────────────────────────────────

def _day_expr(col: str) -> str:
    return f"({col} AT TIME ZONE '{_TZ}')::date"


def _checksum(cur, metric: str, days: list[date]) -> str | None:
    cur.execute(
        """
        SELECT md5(string_agg(concat_ws('|', day, dim1, cnt, cnt_a, cnt_b,
                                        amount, amount2, amount_n), ','
                              ORDER BY day, dim1))
        FROM analytics.daily_metrics
        WHERE metric = %s AND day = ANY(%s::date[])
        """,
        (metric, days),
    )
    return cur.fetchone()[0]


def recompute_days(cur, spec: MetricSpec, days: list[date]) -> tuple[int, bool]:
    """Replace the rows of `spec.metric` for `days` with freshly aggregated ones.
    Returns (rows_inserted, changed). Idempotent."""
    if not days:
        return 0, False
    days = sorted(set(days))
    before = _checksum(cur, spec.metric, days)
    cur.execute("DELETE FROM analytics.daily_metrics WHERE metric = %s AND day = ANY(%s::date[])",
                (spec.metric, days))
    dexpr = _day_expr(spec.date_col)
    cur.execute(
        f"""
        INSERT INTO analytics.daily_metrics
            (metric, day, dim1, cnt, cnt_a, cnt_b, amount, amount2, amount_n)
        SELECT %(m)s, {dexpr} AS day, {spec.dim1} AS dim1,
               COUNT(*), {spec.cnt_a}, {spec.cnt_b}, {spec.amount}, {spec.amount2}, {spec.amount_n}
        FROM {spec.source}
        WHERE ({spec.where})
          AND {spec.date_col} IS NOT NULL
          AND {spec.date_col} >= (%(lo)s::date)::timestamp AT TIME ZONE '{_TZ}'
          AND {spec.date_col} <  ((%(hi)s::date) + 1)::timestamp AT TIME ZONE '{_TZ}'
          AND {dexpr} = ANY(%(days)s::date[])
        GROUP BY 2, 3
        """,
        {"m": spec.metric, "lo": days[0], "hi": days[-1], "days": days},
    )
    inserted = cur.rowcount
    after = _checksum(cur, spec.metric, days)
    return inserted, before != after


def affected_days(cur, source: str, since) -> list[date]:
    days: set[date] = set()
    cols = {(s.date_col, s.change_col, s.change_where) for s in specs_for(source)}
    for date_col, change_col, change_where in cols:
        cur.execute(
            f"SELECT DISTINCT {_day_expr(date_col)} FROM {source} "
            f"WHERE ({change_where}) AND {change_col} > %s AND {date_col} IS NOT NULL",
            (since,),
        )
        days.update(r[0] for r in cur.fetchall())
    cur.execute("SELECT CURRENT_DATE")
    today = cur.fetchone()[0]
    days.update(today - timedelta(days=i) for i in range(RECENT_DAYS + 1))
    return sorted(days)


def incremental_source(conn, source: str) -> tuple[int, set[str]]:
    """One incremental pass for one source table. Commits on success."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        wm = get_watermark(cur, source)
        if not wm or wm["backfilled_at"] is None or wm["synced_upto"] is None:
            raise RuntimeError(f"{source}: not backfilled — run `backfill` first")
        run_start = _db_now(cur)
        since = wm["synced_upto"] - timedelta(seconds=OVERLAP_SECONDS)
    with conn.cursor() as cur:
        days = affected_days(cur, source, since)
        rows, fams = 0, set()
        for spec in specs_for(source):
            n, changed = recompute_days(cur, spec, days)
            rows += n
            if changed:
                fams.add(spec.family)
        _mark_success(cur, source, run_start, rows)
    conn.commit()
    return rows, fams


def _month_starts(lo: date, hi: date) -> list[date]:
    out, cur = [], date(lo.year, lo.month, 1)
    while cur <= hi:
        out.append(cur)
        cur = date(cur.year + (cur.month // 12), (cur.month % 12) + 1, 1)
    return out


def backfill_source(conn, source: str) -> int:
    """Full rebuild of every metric of one source, one month per transaction.
    The watermark is set to the DB time captured BEFORE the scan, so writes
    that land during the backfill are picked up by the next incremental pass."""
    with conn.cursor() as cur:
        started = _db_now(cur)
    conn.commit()
    total = 0
    for spec in specs_for(source):
        with conn.cursor() as cur:
            cur.execute(f"SELECT MIN({_day_expr(spec.date_col)}), MAX({_day_expr(spec.date_col)}) "
                        f"FROM {source} WHERE ({spec.where}) AND {spec.date_col} IS NOT NULL")
            lo, hi = cur.fetchone()
            cur.execute("DELETE FROM analytics.daily_metrics WHERE metric = %s", (spec.metric,))
        conn.commit()
        if lo is None:
            continue
        for m0 in _month_starts(lo, hi):
            m1 = date(m0.year + (m0.month // 12), (m0.month % 12) + 1, 1)
            days = [m0 + timedelta(days=i) for i in range((m1 - m0).days)]
            with conn.cursor() as cur:
                n, _ = recompute_days(cur, spec, days)
            conn.commit()
            total += n
    with conn.cursor() as cur:
        _mark_success(cur, source, started, total, backfilled=True)
    conn.commit()
    return total


# ── journey_facts ───────────────────────────────────────────────────────────

_BASE_FACT_COLS = (
    "journey_id, user_id, ckey, is_app, signup_at, utm_source, current_step, is_rejected, "
    "rejected_by_lc, last_activity_at, lender, af_at, af_amount, submitted_at, lender_decision, "
    "approved_at, lender_rejected_at, loan_id, loan_status, closed_at, disbursed_at, "
    "principal_amount, processing_fee, disbursed, screening_exit, lender_rejected, submitted, "
    "approved, af_paid"
)
# Raw extended columns copied as-is from the frame (journeys._EXT_COLS).
_EXT_RAW_COLS = (
    "customer_id", "application_id", "utm_medium", "journey_rejection_reason",
    "lender_rejection_reason", "kyc_started_at", "kyc_done_at", "af_attempts", "loan_number",
    "due_at", "charges_applied", "interest_amount", "repay_amount", "disbursed_txn_at",
    "gender", "dob", "state", "pincode", "employment_type", "income_range",
)
# Derived extended flags, in the order journeys.journey_fact_ext_flags() emits them.
_EXT_FLAG_COLS = ("channel", "step_idx", "app_done", "kyc_done", "rej_category", "age")
# Cross-journey columns written by refresh_customer_flags / refresh_campaign_family.
_CROSS_COLS = ("first_disb_at", "loan_seq", "repeat_loan", "repeat_af", "repeat_cust",
               "restarted", "campaign_family")

_INSERT_COLS = (_BASE_FACT_COLS + ", " + ", ".join(_EXT_RAW_COLS) + ", "
                + ", ".join(_EXT_FLAG_COLS) + ", phone_hash")
# Columns compared by the change checksum (everything the pages read).
_FACT_COLS = _INSERT_COLS + ", " + ", ".join(_CROSS_COLS)


def _facts_insert_sql(wf_filter: str, user_filter: str) -> str:
    """INSERT … SELECT of the extended journey frame. Takes the bound
    parameter %(pepper)s (plus whatever `wf_filter` / `user_filter` bind)."""
    helper, raw = journeys_raw_sql(wf_filter=wf_filter, user_filter=user_filter,
                                   extra_cols=FACT_EXTRA_COLS, extended=True)
    ext_raw = ", ".join(f"jr.{c}" for c in _EXT_RAW_COLS)
    return f"""
    WITH {helper},
    _raw AS ({raw})
    INSERT INTO analytics.journey_facts ({_INSERT_COLS})
    SELECT jr.journey_id, jr.user_id, jr.ckey, jr.is_app, jr.signup_at, jr.utm_source,
           jr.current_step, jr.is_rejected, jr.rejected_by_lc, jr.last_activity_at, jr.lender,
           jr.af_at, jr.af_amount, jr.submitted_at, jr.lender_decision, jr.approved_at,
           jr.lender_rejected_at, jr.loan_id, jr.loan_status, jr.closed_at, jr.disbursed_at,
           jr.principal_amount, jr.processing_fee,{journey_fact_flags()},
           {ext_raw}{journey_fact_ext_flags()},
           {phone_hash_expr('jr.phone')}
    FROM _raw jr
    WHERE {not_test_predicate('jr.user_id')}
    """


# Cross-journey flags (Mis_portal_manish/intel/data.py:183-197), computed on
# ALL journeys of each affected customer (customer = 10-digit phone, else
# user_id — the `ckey` hash), before any page filter, exactly like the portal.
# `scope` is a SQL predicate on analytics.journey_facts aliased `s` selecting
# the journeys whose customers must be recomputed.
_CUSTOMER_FLAGS_SQL = """
    WITH _c AS (
        SELECT DISTINCT s.ckey FROM analytics.journey_facts s WHERE {scope}
    ),
    _jj AS (
        SELECT f.journey_id, f.ckey, f.disbursed, f.disbursed_at, f.closed_at
        FROM analytics.journey_facts f JOIN _c USING (ckey)
    ),
    _agg AS (
        SELECT ckey,
               MIN(disbursed_at) FILTER (WHERE disbursed) AS first_disb,
               MIN(closed_at) FILTER (WHERE disbursed AND closed_at IS NOT NULL) AS first_closed
        FROM _jj GROUP BY ckey
    ),
    _seq AS (
        SELECT journey_id,
               ROW_NUMBER() OVER (PARTITION BY ckey ORDER BY disbursed_at, journey_id) AS s
        FROM _jj WHERE disbursed AND disbursed_at IS NOT NULL
    )
    UPDATE analytics.journey_facts f SET
        first_disb_at = a.first_disb,
        loan_seq      = q.s,
        repeat_loan   = COALESCE(q.s, 0) > 1,
        repeat_af     = COALESCE(f.af_at IS NOT NULL AND a.first_disb < f.af_at, FALSE),
        repeat_cust   = COALESCE(a.first_disb < f.signup_at, FALSE),
        restarted     = COALESCE(a.first_closed < f.signup_at, FALSE)
    FROM _jj j
    JOIN _agg a USING (ckey)
    LEFT JOIN _seq q ON q.journey_id = j.journey_id
    WHERE f.journey_id = j.journey_id
"""

# WhatsApp campaign family (data.py:123-146): the latest click within the 7
# days before signup, else the latest delivered / read message in that window.
_CAMPAIGN_FAMILY_SQL = """
    UPDATE analytics.journey_facts f SET campaign_family = COALESCE((
        SELECT t.family FROM analytics.campaign_touches t
        WHERE t.phone_hash = f.phone_hash
          AND t.touch_at <= f.signup_at
          AND f.signup_at < t.touch_at + interval '7 days'
        ORDER BY t.pri, t.touch_at DESC
        LIMIT 1), 'No WhatsApp campaign')
    WHERE {scope}
"""


def refresh_customer_flags(cur, scope_s: str, params: dict | None = None) -> int:
    """`scope_s`: predicate over analytics.journey_facts aliased `s`."""
    cur.execute(_CUSTOMER_FLAGS_SQL.format(scope=scope_s), params or {})
    return cur.rowcount


def refresh_campaign_family(cur, scope_f: str, params: dict | None = None) -> int:
    """`scope_f`: predicate over analytics.journey_facts aliased `f`."""
    cur.execute(_CAMPAIGN_FAMILY_SQL.format(scope=scope_f), params or {})
    return cur.rowcount


def _recent_family_scope() -> str:
    return f"f.signup_at >= now() - make_interval(days => {int(FAMILY_RECENT_DAYS)})"


# Workflows whose fact row may have changed since `since`. Mirrors every join
# in the journey frame: own row, user, UTM, KYC (by application and, for the
# orphan fallback, by user), AF payments, lender integration, loan, terms,
# disbursement, app-phone list.
_AFFECTED_SQL = """
    CREATE TEMP TABLE _aff_wf ON COMMIT DROP AS
    SELECT w.workflow_id FROM journey_workflows w
    WHERE w.user_id IN (
        SELECT user_id FROM core_users WHERE _synced_at > %(since)s
        UNION SELECT user_id FROM journey_workflows WHERE _synced_at > %(since)s
        UNION SELECT user_id FROM kyc_profiles WHERE _synced_at > %(since)s
        UNION SELECT k.user_id FROM billing_payments p JOIN kyc_profiles k ON k.kyc_id = p.kyc_id
              WHERE p._synced_at > %(since)s AND p.payment_type = 'assessment_fee'
        UNION SELECT k.user_id FROM journey_workflows w2 JOIN kyc_profiles k ON k.application_id = w2.application_id
              WHERE w2._synced_at > %(since)s
        UNION SELECT u.user_id FROM comms_firebase_logs c JOIN core_users u ON u.phone_number = c.phone_number
              WHERE c._synced_at > %(since)s
    )
    UNION
    SELECT w.workflow_id FROM journey_workflows w
    WHERE w.application_id IN (
        SELECT application_id FROM kyc_profiles WHERE _synced_at > %(since)s AND application_id IS NOT NULL
        UNION SELECT k.application_id FROM billing_payments p JOIN kyc_profiles k ON k.kyc_id = p.kyc_id
              WHERE p._synced_at > %(since)s AND p.payment_type = 'assessment_fee'
                AND k.application_id IS NOT NULL
        UNION SELECT application_id FROM lending_lender_integrations WHERE _synced_at > %(since)s
        UNION SELECT application_id FROM lending_loans WHERE _synced_at > %(since)s
        UNION SELECT l.application_id FROM lending_loan_disbursements d JOIN lending_loans l ON l.loan_id = d.loan_id
              WHERE d._synced_at > %(since)s
        UNION SELECT l.application_id FROM lending_loan_terms t JOIN lending_loans l ON l.loan_id = t.loan_id
              WHERE t._synced_at > %(since)s
    )
    UNION
    SELECT u.workflow_id FROM journey_workflow_utm u WHERE u.updated_at > %(since)s
"""


def _facts_checksum(cur, table: str) -> str | None:
    cur.execute(f"SELECT md5(string_agg(md5(f::text), ',' ORDER BY f.journey_id)) FROM "
                f"(SELECT {_FACT_COLS} FROM analytics.journey_facts WHERE journey_id IN "
                f"(SELECT workflow_id FROM {table})) f")
    return cur.fetchone()[0]


def incremental_facts(conn, loans: set | None = None) -> tuple[int, bool]:
    """`loans` (optional) collects the loan_ids whose fact rows this pass may
    have changed, for the incremental loan book."""
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        wm = get_watermark(cur, FACTS_SOURCE)
        if not wm or wm["backfilled_at"] is None or wm["synced_upto"] is None:
            raise RuntimeError("journey_facts: not backfilled — run `backfill` first")
        run_start = _db_now(cur)
        since = wm["synced_upto"] - timedelta(seconds=OVERLAP_SECONDS)
    with conn.cursor() as cur:
        cur.execute(_AFFECTED_SQL, {"since": since})
        cur.execute("SELECT EXISTS (SELECT 1 FROM _aff_wf)")
        any_affected = cur.fetchone()[0]
        changed = False
        inserted = 0
        if any_affected:
            before = _facts_checksum(cur, "_aff_wf")
            if loans is not None:   # loans these journeys pointed to before the rewrite
                cur.execute("SELECT loan_id FROM analytics.journey_facts WHERE loan_id IS NOT NULL "
                            "AND journey_id IN (SELECT workflow_id FROM _aff_wf)")
                loans.update(r[0] for r in cur.fetchall())
            cur.execute("DELETE FROM analytics.journey_facts WHERE journey_id IN "
                        "(SELECT workflow_id FROM _aff_wf)")
            cur.execute(_facts_insert_sql(
                wf_filter="{w}.workflow_id IN (SELECT workflow_id FROM _aff_wf)",
                user_filter="o.user_id IN (SELECT jw.user_id FROM journey_workflows jw "
                            "WHERE jw.workflow_id IN (SELECT workflow_id FROM _aff_wf))",
            ), {"pepper": PHONE_PEPPER})
            inserted = cur.rowcount
            # Repeat flags depend on every journey of the customer, so recompute
            # them for all journeys of each affected customer (not just _aff_wf).
            refresh_customer_flags(cur, "s.journey_id IN (SELECT workflow_id FROM _aff_wf)")
            refresh_campaign_family(cur, "f.journey_id IN (SELECT workflow_id FROM _aff_wf)")
            changed = before != _facts_checksum(cur, "_aff_wf")
            if loans is not None:   # every loan of an affected customer (repeat flags)
                cur.execute("SELECT DISTINCT f.loan_id FROM analytics.journey_facts f "
                            "WHERE f.loan_id IS NOT NULL AND f.ckey IN (SELECT s.ckey FROM "
                            "analytics.journey_facts s WHERE s.journey_id IN (SELECT workflow_id FROM _aff_wf))")
                loans.update(r[0] for r in cur.fetchall())
        # New campaign touches can re-credit recent signups whose rows did not change.
        if refresh_campaign_family(cur, _recent_family_scope()
                                   + " AND f.campaign_family IS DISTINCT FROM COALESCE(("
                                   "SELECT t.family FROM analytics.campaign_touches t "
                                   "WHERE t.phone_hash = f.phone_hash AND t.touch_at <= f.signup_at "
                                   "AND f.signup_at < t.touch_at + interval '7 days' "
                                   "ORDER BY t.pri, t.touch_at DESC LIMIT 1), 'No WhatsApp campaign')"):
            changed = True
            if loans is not None:   # re-credited recent signups: their loans too
                cur.execute("SELECT f.loan_id FROM analytics.journey_facts f WHERE f.loan_id IS NOT NULL AND "
                            + _recent_family_scope())
                loans.update(r[0] for r in cur.fetchall())
        _mark_success(cur, FACTS_SOURCE, run_start, inserted)
    conn.commit()
    return inserted, changed


def backfill_facts(conn) -> int:
    """Rebuild every journey fact. Each batch REPLACES its journey_id range in
    one transaction (DELETE + INSERT), so the table is never empty or partial
    while it runs: readers see old rows until a batch commits, then new ones
    (02-Dec-2026; it used to DELETE the whole table up front and commit, which
    left the dashboards on partial data for the whole backfill). Facts outside
    every range (journeys deleted at the source) are purged at the end."""
    with conn.cursor() as cur:
        started = _db_now(cur)
        cur.execute(
            "SELECT workflow_id FROM (SELECT workflow_id, row_number() OVER (ORDER BY workflow_id) AS rn "
            "FROM journey_workflows) t WHERE (rn - 1) %% %s = 0 ORDER BY workflow_id",
            (FACT_BATCH,),
        )
        bounds = [r[0] for r in cur.fetchall()]
        if not bounds:
            cur.execute("DELETE FROM analytics.journey_facts")
    conn.commit()
    total = 0
    for i, lo in enumerate(bounds):
        hi = bounds[i + 1] if i + 1 < len(bounds) else None
        rng = "{w}.workflow_id >= %(lo)s" + (" AND {w}.workflow_id < %(hi)s" if hi else "")
        users = ("o.user_id IN (SELECT jw.user_id FROM journey_workflows jw WHERE jw.workflow_id >= %(lo)s"
                 + (" AND jw.workflow_id < %(hi)s" if hi else "") + ")")
        with conn.cursor() as cur:
            cur.execute("DELETE FROM analytics.journey_facts WHERE journey_id >= %(lo)s"
                        + (" AND journey_id < %(hi)s" if hi else ""), {"lo": lo, "hi": hi})
            cur.execute(_facts_insert_sql(rng, users), {"lo": lo, "hi": hi, "pepper": PHONE_PEPPER})
            total += cur.rowcount
        conn.commit()
        logger.info("backfill journey_facts batch %d/%d: %d rows so far", i + 1, len(bounds), total)
    purge_deleted_facts(conn)   # below the first bound / deleted / now a test user
    with conn.cursor() as cur:
        # Cross-journey flags need the whole frame, so they run once at the end.
        refresh_customer_flags(cur, "TRUE")
        refresh_campaign_family(cur, "TRUE")
        _mark_success(cur, FACTS_SOURCE, started, total, backfilled=True)
    conn.commit()
    return total


# ── loan_book ───────────────────────────────────────────────────────────────

def _loan_book_checksum(cur, scope: str = "TRUE") -> str | None:
    # Every column except refreshed_at, plus the payment ledger (`scope`: a
    # predicate on loan_id, for an incremental pass).
    cur.execute(
        "SELECT md5(coalesce((SELECT string_agg(md5(b::text), ',' ORDER BY b.loan_id) FROM "
        "(SELECT loan_id, journey_id, loan_number, lender, channel, utm_source, campaign_family, "
        "ckey, loan_seq, repeat_loan, principal_amount, interest_amount, charges_applied, "
        "processing_fee, repay_amount, signup_at, disbursed_at, due_at, closed_at, loan_status, "
        "collected, first_paid_at, last_paid_at, fully_paid_at, balance, charges_collected, "
        "paid_int, paid_prin, paid_pen, os_int, os_prin, os_pen, principal_os "
        f"FROM analytics.loan_book WHERE {scope}) b), '') || coalesce((SELECT string_agg(md5(p::text), ',' "
        f"ORDER BY p.loan_id, p.seq) FROM analytics.loan_payments p WHERE {scope}), ''))")
    return cur.fetchone()[0]


# Loans whose loan-book rows may have changed since `since` (02-Dec-2026):
# their loan / disbursement / repayment / NACH rows moved (indexed _synced_at),
# plus the loans the facts pass touched (passed in as %(loans)s).
_AFFECTED_LOANS_SQL = """
    CREATE TEMP TABLE _aff_loans (loan_id character(24) PRIMARY KEY) ON COMMIT DROP;
    INSERT INTO _aff_loans
    SELECT DISTINCT x.loan_id::character(24) FROM (
        SELECT loan_id::text FROM lending_loans WHERE _synced_at > %(since)s
        UNION SELECT loan_id::text FROM lending_loan_disbursements WHERE _synced_at > %(since)s
        UNION SELECT loan_id::text FROM billing_payments
              WHERE _synced_at > %(since)s AND payment_type = 'loan_repayment'
        UNION SELECT loan_id::text FROM lending_mandates WHERE _synced_at > %(since)s
        UNION SELECT unnest(%(loans)s::text[])
    ) x (loan_id) WHERE x.loan_id IS NOT NULL;
"""
_IN_AFFECTED = "loan_id IN (SELECT loan_id FROM _aff_loans)"


def refresh_loan_book(conn, backfilled: bool = False, *, full: bool = True,
                      loans: set | None = None) -> tuple[int, bool]:
    """Rebuild analytics.loan_book + analytics.loan_payments in one
    transaction. DPD / NPA are computed at query time, so a row depends only on
    its own loan. Reads the journey facts, so it runs after the facts pass.

    full=True (backfill, nightly): every loan. full=False (each incremental
    pass, 02-Dec-2026; it used to rebuild all ~15k loans every minute): only
    the loans that changed since the watermark (_AFFECTED_LOANS_SQL), falling
    back to a full rebuild until the loan book has been backfilled."""
    not_test = not_test_predicate("p.user_id")
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as dcur:
        wm = get_watermark(dcur, LOAN_BOOK_SOURCE)
    if not full and (not wm or wm["backfilled_at"] is None or wm["synced_upto"] is None):
        full = True
    with conn.cursor() as cur:
        started = _db_now(cur)
        if full:
            before = _loan_book_checksum(cur)
            cur.execute(LOAN_BOOK_REFRESH_SQL.format(not_test=not_test, lb_scope="", del_scope=""))
            after = _loan_book_checksum(cur)
        else:
            since = wm["synced_upto"] - timedelta(seconds=OVERLAP_SECONDS)
            cur.execute(_AFFECTED_LOANS_SQL, {"since": since, "loans": sorted(str(x).strip() for x in (loans or ()))})
            cur.execute("SELECT count(*) FROM _aff_loans")
            n_aff = cur.fetchone()[0]
            before = after = None
            if n_aff:
                before = _loan_book_checksum(cur, _IN_AFFECTED)
                cur.execute(LOAN_BOOK_REFRESH_SQL.format(
                    not_test=not_test, lb_scope="AND f." + _IN_AFFECTED, del_scope="WHERE " + _IN_AFFECTED))
                after = _loan_book_checksum(cur, _IN_AFFECTED)
            logger.info("loan_book incremental: %d loans rebuilt", n_aff)
        cur.execute("SELECT count(*) FROM analytics.loan_book")
        n = cur.fetchone()[0]
        _mark_success(cur, LOAN_BOOK_SOURCE, started, n, backfilled=backfilled)
    conn.commit()
    return n, before != after


def purge_deleted_facts(conn) -> int:
    """Remove facts whose journey was deleted at the source or now belongs to
    an excluded test user."""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM analytics.journey_facts f "
            "WHERE NOT EXISTS (SELECT 1 FROM journey_workflows w WHERE w.workflow_id = f.journey_id) "
            f"   OR NOT ({not_test_predicate('f.user_id')})"
        )
        n = cur.rowcount
    conn.commit()
    return n


# ── Modes ───────────────────────────────────────────────────────────────────

def _bump(families: set[str]) -> None:
    if not families:
        return
    try:
        from app.core.cache import bump_family
        bump_family(*sorted(families))
    except Exception as e:  # noqa: BLE001 — invalidation hints are best-effort
        logger.warning("family bump failed: %s", e)


@dataclass
class PassResult:
    rows: int = 0
    families: set = field(default_factory=set)
    failed: list = field(default_factory=list)


def run_incremental(conn) -> PassResult:
    res = PassResult()
    for source in sources():
        try:
            n, fams = incremental_source(conn, source)
            res.rows += n
            res.families |= fams
        except Exception as e:  # noqa: BLE001 — one bad source must not stop the others
            _mark_failure(conn, source, e)
            res.failed.append(source)
    try:
        facts_loans: set = set()
        n, changed = incremental_facts(conn, loans=facts_loans)
        res.rows += n
        if changed:
            res.families.add(FACTS_FAMILY)
    except Exception as e:  # noqa: BLE001
        _mark_failure(conn, FACTS_SOURCE, e)
        res.failed.append(FACTS_SOURCE)
    if FACTS_SOURCE not in res.failed:
        try:
            n, changed = refresh_loan_book(conn, full=False, loans=facts_loans)
            res.rows += n
            if changed:
                res.families.add(LOAN_BOOK_FAMILY)
        except Exception as e:  # noqa: BLE001
            _mark_failure(conn, LOAN_BOOK_SOURCE, e)
            res.failed.append(LOAN_BOOK_SOURCE)
    _bump(res.families)
    return res


def run_backfill(conn, only: str | None = None) -> dict:
    out = {}
    for source in sources():
        if only and only != source:
            continue
        out[source] = backfill_source(conn, source)
    if not only or only == FACTS_SOURCE:
        out[FACTS_SOURCE] = backfill_facts(conn)
    if not only or only in (FACTS_SOURCE, LOAN_BOOK_SOURCE):
        out[LOAN_BOOK_SOURCE] = refresh_loan_book(conn, backfilled=True)[0]
    _bump({s.family for s in SPECS} | {FACTS_FAMILY, LOAN_BOOK_FAMILY})
    return out


def run_reconcile(conn, days: int) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT CURRENT_DATE")
        today = cur.fetchone()[0]
    window = [today - timedelta(days=i) for i in range(days + 1)]
    fams: set[str] = set()
    for spec in SPECS:
        with conn.cursor() as cur:
            _, changed = recompute_days(cur, spec, window)
        conn.commit()
        if changed:
            fams.add(spec.family)
    purged = purge_deleted_facts(conn)
    if purged:
        fams.add(FACTS_FAMILY)
    _bump(fams)
    return {"days": days, "families_changed": sorted(fams), "facts_purged": purged}


def run_rebuild(conn, metrics: list[str]) -> dict:
    """Recompute every day of the given metrics, one month per transaction.
    Unlike `backfill` there is no up-front DELETE: each month's rows are
    replaced atomically (recompute_days = DELETE + INSERT in one transaction),
    so readers never see a gap. Use after changing a metric's spec."""
    chosen = [s for s in SPECS if s.metric in metrics]
    unknown = set(metrics) - {s.metric for s in chosen}
    if unknown:
        raise ValueError(f"unknown metric(s): {sorted(unknown)}")
    out, fams = {}, set()
    for spec in chosen:
        with conn.cursor() as cur:
            cur.execute(f"SELECT MIN({_day_expr(spec.date_col)}), MAX({_day_expr(spec.date_col)}) "
                        f"FROM {spec.source} WHERE ({spec.where}) AND {spec.date_col} IS NOT NULL")
            lo, hi = cur.fetchone()
        conn.commit()
        rows = 0
        if lo is not None:
            for m0 in _month_starts(lo, hi):
                m1 = date(m0.year + (m0.month // 12), (m0.month % 12) + 1, 1)
                with conn.cursor() as cur:
                    n, changed = recompute_days(cur, spec, [m0 + timedelta(days=i) for i in range((m1 - m0).days)])
                conn.commit()
                rows += n
                if changed:
                    fams.add(spec.family)
                logger.info("rebuild %s %s: %s rows", spec.metric, m0.strftime("%Y-%m"), n)
        out[spec.metric] = {"from": str(lo), "to": str(hi), "rows": rows}
    _bump(fams)
    return out


def run_verify(conn, fix: bool) -> dict:
    """Compare monthly COUNTs per metric between the source and the rollup.
    Full scans of the sources: schedule off-peak (e.g. nightly)."""
    drift: dict[str, list[str]] = {}
    for spec in SPECS:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                WITH live AS (
                    SELECT to_char({_day_expr(spec.date_col)}, 'YYYY-MM') AS m, COUNT(*) AS n
                    FROM {spec.source}
                    WHERE ({spec.where}) AND {spec.date_col} IS NOT NULL GROUP BY 1
                ), roll AS (
                    SELECT to_char(day, 'YYYY-MM') AS m, SUM(cnt) AS n
                    FROM analytics.daily_metrics WHERE metric = %s GROUP BY 1
                )
                SELECT COALESCE(live.m, roll.m) FROM live FULL JOIN roll ON roll.m = live.m
                WHERE live.n IS DISTINCT FROM roll.n ORDER BY 1
                """,
                (spec.metric,),
            )
            bad = [r[0] for r in cur.fetchall()]
        conn.commit()
        if bad:
            drift[spec.metric] = bad
            if fix:
                for m in bad:
                    m0 = date.fromisoformat(m + "-01")
                    m1 = date(m0.year + (m0.month // 12), (m0.month % 12) + 1, 1)
                    with conn.cursor() as cur:
                        recompute_days(cur, spec, [m0 + timedelta(days=i) for i in range((m1 - m0).days)])
                    conn.commit()
    if fix and drift:
        _bump({s.family for s in SPECS if s.metric in drift})
    return {"drift": drift, "fixed": bool(fix and drift)}


# ── Nightly repair ──────────────────────────────────────────────────────────
# Incremental passes recompute every day touched by a changed row (via the
# change column), so late inserts and status changes are covered. Hard
# DELETEs leave no changed row behind; the nightly repair catches them:
# reconcile (recompute the last N days) + verify --fix (any month whose live
# count differs from the rollup). `run` triggers it once per IST day.
NIGHTLY_HOUR_IST = int(os.getenv("ROLLUP_NIGHTLY_HOUR_IST", "2"))
NIGHTLY_RECONCILE_DAYS = int(os.getenv("ROLLUP_NIGHTLY_RECONCILE_DAYS", "7"))


def nightly_due(conn) -> bool:
    """Past the nightly hour (IST) and no successful nightly run yet today."""
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT extract(hour FROM now() AT TIME ZONE '{_TZ}') >= %s
               AND NOT EXISTS (SELECT 1 FROM analytics.rollup_runs
                               WHERE mode = 'nightly' AND status = 'ok'
                                 AND (started_at AT TIME ZONE '{_TZ}')::date
                                     = (now() AT TIME ZONE '{_TZ}')::date)
            """,
            (NIGHTLY_HOUR_IST,),
        )
        due = cur.fetchone()[0]
    conn.commit()
    return bool(due)


def run_nightly(conn) -> dict:
    out = {"reconcile": run_reconcile(conn, NIGHTLY_RECONCILE_DAYS)}
    out["verify"] = run_verify(conn, fix=True)
    # Passes rebuild only changed loans; the nightly full rebuild also catches
    # what change detection cannot see (deleted journeys, test-user changes).
    n, changed = refresh_loan_book(conn, full=True)
    out["loan_book"] = {"loans": n, "changed": changed}
    if changed:
        _bump({LOAN_BOOK_FAMILY})
    return out


def status(conn) -> list[dict]:
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT source, synced_upto, backfilled_at, last_success_at, last_error, "
                    "last_error_at, consecutive_failures, rows_written, lag_seconds "
                    "FROM analytics.rollup_watermarks ORDER BY source")
        rows = [dict(r) for r in cur.fetchall()]
    conn.commit()
    return rows


def _with_run(conn, mode: str, fn):
    run_id = _start_run(conn, mode)
    try:
        details = fn()
        _finish_run(conn, run_id, "ok", details if isinstance(details, dict) else {"result": details})
        return details
    except Exception as e:
        _finish_run(conn, run_id, "failed", {}, f"{type(e).__name__}: {e}"[:1000])
        raise


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="python -m app.workers.rollup")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    b = sub.add_parser("backfill")
    b.add_argument("--source", choices=sources() + [FACTS_SOURCE, LOAN_BOOK_SOURCE])
    sub.add_parser("once")
    r = sub.add_parser("run")
    r.add_argument("--interval", type=int, default=60)
    rc = sub.add_parser("reconcile")
    rc.add_argument("--days", type=int, default=7)
    v = sub.add_parser("verify")
    v.add_argument("--fix", action="store_true")
    sub.add_parser("nightly")   # reconcile --days N + verify --fix (run does this daily)
    rb = sub.add_parser("rebuild")   # recompute all days of some metrics, atomically per month
    rb.add_argument("--metric", action="append", required=True, choices=[s.metric for s in SPECS])
    args = p.parse_args(argv)

    conn = connect()
    try:
        if args.cmd == "status":
            print(json.dumps(status(conn), default=str, indent=1))
            return 0
        acquire_lock(conn)
        if args.cmd == "backfill":
            print(json.dumps(_with_run(conn, "backfill", lambda: run_backfill(conn, args.source))))
        elif args.cmd == "once":
            res = _with_run(conn, "incremental", lambda: run_incremental(conn).__dict__)
            print(json.dumps(res, default=sorted))
            return 1 if res["failed"] else 0
        elif args.cmd == "reconcile":
            print(json.dumps(_with_run(conn, "reconcile", lambda: run_reconcile(conn, args.days))))
        elif args.cmd == "verify":
            print(json.dumps(_with_run(conn, "verify", lambda: run_verify(conn, args.fix))))
        elif args.cmd == "rebuild":
            print(json.dumps(_with_run(conn, "rebuild", lambda: run_rebuild(conn, args.metric))))
        elif args.cmd == "nightly":
            print(json.dumps(_with_run(conn, "nightly", lambda: run_nightly(conn)), default=str))
        elif args.cmd == "run":
            while True:
                t0 = time.monotonic()
                try:
                    res = _with_run(conn, "incremental", lambda: run_incremental(conn).__dict__)
                    logger.info("pass: rows=%s families=%s failed=%s",
                                res["rows"], sorted(res["families"]), res["failed"])
                    if nightly_due(conn):
                        try:
                            out = _with_run(conn, "nightly", lambda: run_nightly(conn))
                            logger.info("nightly: drift=%s purged=%s failed=[]",
                                        out["verify"]["drift"], out["reconcile"]["facts_purged"])
                        except psycopg2.OperationalError:
                            raise
                        except Exception as e:  # noqa: BLE001 — retried on the next pass
                            logger.error("nightly: failed=['nightly'] (%s)", e)
                except psycopg2.OperationalError as e:
                    logger.error("connection lost (%s); reconnecting", e)
                    try:
                        conn.close()
                    except psycopg2.Error:
                        pass
                    time.sleep(5)
                    conn = connect()
                    acquire_lock(conn)
                time.sleep(max(1.0, args.interval - (time.monotonic() - t0)))
        return 0
    except AlreadyRunning as e:
        logger.warning("%s", e)
        return 2
    except KeyboardInterrupt:
        # pm2 stop / restart (SIGINT). Any open transaction is rolled back with
        # the connection; every write is an idempotent recompute, so the next
        # run redoes it. Exit cleanly instead of dumping a traceback.
        logger.info("rollup worker stopped")
        return 0
    finally:
        release_lock(conn)
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
