"""SQL for the KPI explorer (/api/kpis): Overview cards -> KPI detail -> drill-down.

Two sources, chosen per request by the service:

* Daily rollups (analytics.daily_metrics) + a live tail for yesterday/today,
  the same split as rollups.headline_totals. Exact, ~0.2 s, but unfiltered:
  used for headline values and trends when no filter is applied.
* analytics.journey_facts (one row per journey, with channel, lender, state,
  new/repeat, platform, gender, employment and income). Used for every
  breakdown, and for headline + trend when a filter or drill-down is applied.
  Repayments come from analytics.loan_payments joined to the journey through
  analytics.loan_book.

All dates are IST calendar days: the read pool runs with timezone=Asia/Kolkata,
so `ts::date` is the IST day and `'YYYY-MM-DD'::date` bounds are IST midnight.
"""
from __future__ import annotations

import logging

import psycopg2

from app.core.database import run_query
from app.repositories import rollups
from app.workers.rollup import SPECS

logger = logging.getLogger("rpm.kpis")

# ── base measures ───────────────────────────────────────────────────────────
# name -> (rollup metric, rollup column). A KPI is one base measure, or the
# ratio of two (service layer).
ROLLUP_MEASURES: dict[str, tuple[str, str]] = {
    "signups": ("signups", "cnt"),
    "profiles": ("kyc_profiles", "cnt"),
    "fees": ("af_paid", "cnt"),
    "fee_amount": ("af_paid", "amount"),
    "disbursals": ("disbursed", "cnt"),
    "disbursed_amount": ("disbursed", "amount"),
    "repayments": ("repayments", "cnt"),
    "collections": ("repayments", "amount"),
    "journeys": ("workflows", "cnt"),
    "rejected": ("workflows", "cnt_a"),
}

_JF = "analytics.journey_facts j"
_REPAY = ("analytics.loan_payments lp "
          "JOIN analytics.loan_book lb ON lb.loan_id = lp.loan_id "
          "JOIN analytics.journey_facts j ON j.journey_id = lb.journey_id")

# name -> (FROM, event timestamp, row condition, per-row value). Counts use 1.
# `profiles` has no journey-level equivalent (profile records are not linked
# to a journey with the same definition), so it has no breakdowns.
JF_MEASURES: dict[str, tuple[str, str, str, str]] = {
    "signups": (_JF, "j.signup_at", "TRUE", "1"),
    "journeys": (_JF, "j.signup_at", "TRUE", "1"),
    "rejected": (_JF, "j.signup_at", "j.is_rejected", "1"),
    # journeys started in the period that went on to pay the fee (cohort)
    "fee_cohort": (_JF, "j.signup_at", "j.af_paid", "1"),
    "fees": (_JF, "j.af_at", "j.af_paid", "1"),
    "fee_amount": (_JF, "j.af_at", "j.af_paid", "COALESCE(j.af_amount, 0)"),
    "disbursals": (_JF, "j.disbursed_at", "j.disbursed", "1"),
    "disbursed_amount": (_JF, "j.disbursed_at", "j.disbursed", "COALESCE(j.principal_amount, 0)"),
    "repayments": (_REPAY, "lp.paid_at", "TRUE", "1"),
    "collections": (_REPAY, "lp.paid_at", "TRUE", "lp.amount"),
}

# ── dimensions ──────────────────────────────────────────────────────────────
# States arrive as full names and as 2-letter codes (MH, UP, TN...). Region
# folds both onto the full name so a state is one bar, not two.
_STATE_CODES = {
    "AN": "Andaman and Nicobar Islands", "AP": "Andhra Pradesh", "AR": "Arunachal Pradesh",
    "AS": "Assam", "BR": "Bihar", "CG": "Chhattisgarh", "CT": "Chhattisgarh",
    "CHATTISGARH": "Chhattisgarh", "CH": "Chandigarh", "DD": "Dadra and Nagar Haveli and Daman and Diu",
    "DN": "Dadra and Nagar Haveli and Daman and Diu", "DL": "Delhi", "GA": "Goa", "GJ": "Gujarat",
    "HP": "Himachal Pradesh", "HR": "Haryana", "JH": "Jharkhand", "JK": "Jammu and Kashmir",
    "KA": "Karnataka", "KL": "Kerala", "LA": "Ladakh", "LD": "Lakshadweep", "MH": "Maharashtra",
    "ML": "Meghalaya", "MN": "Manipur", "MP": "Madhya Pradesh", "MZ": "Mizoram", "NL": "Nagaland",
    "OD": "Odisha", "OR": "Odisha", "PB": "Punjab", "PY": "Puducherry", "RJ": "Rajasthan",
    "SK": "Sikkim", "TG": "Telangana", "TS": "Telangana", "TN": "Tamil Nadu", "TR": "Tripura",
    "UK": "Uttarakhand", "UT": "Uttarakhand", "UP": "Uttar Pradesh", "WB": "West Bengal",
    "JAMMU AND KASHMIR": "Jammu and Kashmir", "JAMMU & KASHMIR": "Jammu and Kashmir",
}
_REGION = ("CASE UPPER(TRIM(j.state)) "
           + " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in _STATE_CODES.items())
           + " ELSE COALESCE(INITCAP(NULLIF(TRIM(j.state), '')), 'Not captured') END")

_INCOME = ("CASE TRIM(j.income_range) WHEN 'upto-10000' THEN 'Up to 10k' "
           "WHEN '10001-25000' THEN '10k - 25k' WHEN '25001-50000' THEN '25k - 50k' "
           "WHEN '50001-100000' THEN '50k - 1L' WHEN 'above-100000' THEN 'Above 1L' "
           "ELSE COALESCE(NULLIF(TRIM(j.income_range), ''), 'Not captured') END")

# key -> (label, SQL on alias j). Order = tab order in the UI.
DIMS: dict[str, tuple[str, str]] = {
    "channel": ("Channel", "CASE WHEN NULLIF(TRIM(j.channel), '') IS NULL OR LOWER(TRIM(j.channel)) = 'unknown' "
                           "THEN 'Unknown' ELSE TRIM(j.channel) END"),
    "lender": ("Lender", "COALESCE(NULLIF(TRIM(j.lender), ''), 'Not assigned')"),
    "region": ("Region", _REGION),
    "segment": ("Customer segment", "CASE WHEN j.repeat_cust THEN 'Repeat customer' ELSE 'New customer' END"),
    "platform": ("Platform", "CASE WHEN j.is_app THEN 'App' WHEN NOT j.is_app THEN 'Web' ELSE 'Unknown' END"),
    "gender": ("Gender", "COALESCE(INITCAP(NULLIF(TRIM(j.gender), '')), 'Not captured')"),
    "employment": ("Employment", "COALESCE(INITCAP(NULLIF(TRIM(j.employment_type), '')), 'Not captured')"),
    "income": ("Monthly income", _INCOME),
}
ROW_DIMS = ("channel", "lender", "region", "segment")   # columns of the drill-down table
FILTER_DIMS = ("region", "segment", "channel")           # global filters
# Placeholder buckets: shown in breakdowns, never named as a driver.
PLACEHOLDERS = frozenset({"Unknown", "Not captured", "Not assigned"})


def _filter_sql(filters: dict, drill: tuple[str, str] | None) -> tuple[str, dict]:
    parts, params = [], {}
    for i, (dim, value) in enumerate([*((k, v) for k, v in filters.items() if v), *([drill] if drill else [])]):
        parts.append(f"({DIMS[dim][1]}) = %(f{i})s")
        params[f"f{i}"] = value
    return (" AND " + " AND ".join(parts)) if parts else "", params


def fetch_jf(measure: str, lo: str, hi: str, cur_from: str, filters: dict,
             drill: tuple[str, str] | None = None, *, dims: bool = True, rows: bool = False) -> list[dict]:
    """One scan of the measure's journey rows dated [lo, hi] (IST days), grouped
    at once into: totals per period (cur = day >= cur_from), totals per day,
    per-dimension totals per period, and (rows=True) the drill-down table grain.
    Each output row has `kind` = total | day | <dim key> | rows."""
    src, ts, cond, val = JF_MEASURES[measure]
    where, params = _filter_sql(filters, drill)
    # GROUPING() may only name columns that appear in some grouping set.
    dim_keys = list(DIMS) if dims else list(ROW_DIMS) if rows else []
    sets = ["(cur)", "(d)"]
    if dims:
        sets += [f"(cur, {k})" for k in DIMS]
    if rows:
        sets.append(f"(d, {', '.join(ROW_DIMS)})")
    dim_cols = "".join(f",\n                   ({DIMS[k][1]}) AS {k}" for k in dim_keys)
    sel_dims = "".join(f", {k}" for k in dim_keys)
    grouping = f"GROUPING(d, cur{sel_dims})"
    sql = f"""
        WITH b AS (
            SELECT ({ts})::date AS d,
                   ({ts})::date >= %(cur_from)s::date AS cur,
                   ({val})::numeric AS v{dim_cols}
            FROM {src}
            WHERE ({cond}) AND {ts} >= %(lo)s::date AND {ts} < %(hi)s::date + 1{where}
        )
        SELECT {grouping} AS g, d, cur{sel_dims}, COUNT(*) AS n, SUM(v) AS v
        FROM b
        GROUP BY GROUPING SETS ({', '.join(sets)})"""
    out = []
    n_dims = len(dim_keys)
    for r in run_query(sql, {"lo": lo, "hi": hi, "cur_from": cur_from, **params}):
        g = r["g"]   # bit set = column NOT grouped; order (d, cur, dims...) high -> low bit
        grouped = lambda i: not (g >> (n_dims + 1 - i)) & 1   # noqa: E731  i: 0 = d, 1 = cur, 2.. = dims
        dims_in = [k for i, k in enumerate(dim_keys) if grouped(i + 2)]
        if grouped(0) and dims_in:
            kind = "rows"
        elif grouped(0):
            kind = "day"
        elif dims_in:
            kind = dims_in[0]
        else:
            kind = "total"
        out.append({"kind": kind, "d": r["d"], "cur": r["cur"], "n": int(r["n"]),
                    "v": float(r["v"] or 0),
                    **({k: r[k] for k in dims_in} if dims_in else {}),
                    **({"key": r[kind]} if kind in DIMS else {})})
    return out


def fetch_rollup_daily(metrics: set[str], lo: str, hi: str) -> dict[tuple[str, object], dict] | None:
    """{(metric, day): {cnt, cnt_a, amount}} for days [lo, hi]: rollup days
    before the tail cutoff + a live tail from it (see rollups.TAIL_CUTOFF_DAY).
    None when the rollups are not ready (caller uses journey_facts)."""
    specs = {s.metric: s for s in SPECS if s.metric in metrics}
    if not specs or not rollups.ready(*{rollups.METRIC_SOURCE[m] for m in specs}):
        return None
    cut_ts = f"(({rollups.TAIL_CUTOFF_DAY})::timestamp AT TIME ZONE '{rollups.TZ}')"
    tails = []
    for m, s in specs.items():
        # cnt_a only where a KPI reads it (workflows = rejected); the af_paid
        # cnt_a is a correlated first-fee test that is not needed here.
        cnt_a = s.cnt_a if m == "workflows" else "0"
        tails.append(f"""
            SELECT '{m}'::text AS metric, ({s.date_col})::date AS day, COUNT(*)::bigint AS cnt,
                   ({cnt_a})::bigint AS cnt_a, ({s.amount})::numeric AS amount
            FROM {s.source}
            WHERE ({s.where}) AND {s.date_col} >= GREATEST({cut_ts}, %(lo)s::date::timestamptz)
              AND {s.date_col} < %(hi)s::date + 1
            GROUP BY 2""")
    sql = f"""
        SELECT metric, day, SUM(cnt)::bigint AS cnt, SUM(cnt_a)::bigint AS cnt_a, SUM(amount) AS amount
        FROM analytics.daily_metrics
        WHERE metric = ANY(%(metrics)s) AND day >= %(lo)s::date AND day <= %(hi)s::date
          AND day < {rollups.TAIL_CUTOFF_DAY}
        GROUP BY metric, day
        UNION ALL {' UNION ALL '.join(tails)}"""
    try:
        rows = run_query(sql, {"metrics": list(specs), "lo": lo, "hi": hi})
    except psycopg2.Error as e:
        logger.warning("kpi rollup read failed (%s) - using journey_facts", e)
        return None
    out: dict = {}
    for r in rows:
        k = (r["metric"], r["day"])
        cur = out.setdefault(k, {"cnt": 0, "cnt_a": 0, "amount": 0.0})
        cur["cnt"] += int(r["cnt"] or 0)
        cur["cnt_a"] += int(r["cnt_a"] or 0)
        cur["amount"] += float(r["amount"] or 0)
    return out


# Day-wise targets uploaded on the intel Target page (qcm.intel_daily_targets).
TARGET_METRIC = {"signups": "signups", "fees": "af", "disbursals": "disb_count",
                 "disbursed_amount": "disb_amount", "collections": "coll_amount"}


def fetch_targets(lo: str, hi: str) -> dict[str, float]:
    try:
        rows = run_query("""SELECT metric, SUM(value) AS v, COUNT(*) AS days FROM qcm.intel_daily_targets
                            WHERE day >= %(lo)s::date AND day <= %(hi)s::date GROUP BY metric""",
                         {"lo": lo, "hi": hi})
    except psycopg2.Error as e:
        logger.info("targets unavailable (%s)", e)
        return {}
    return {r["metric"]: {"value": float(r["v"] or 0), "days": int(r["days"])} for r in rows}


def fetch_filter_options(lo: str, hi: str) -> dict[str, list[dict]]:
    """Values (with journey counts) for the global filters, from journeys started in [lo, hi]."""
    sets = ", ".join(f"({k})" for k in FILTER_DIMS)
    cols = ", ".join(f"({DIMS[k][1]}) AS {k}" for k in FILTER_DIMS)
    rows = run_query(f"""
        WITH b AS (SELECT {cols} FROM analytics.journey_facts j
                   WHERE j.signup_at >= %(lo)s::date AND j.signup_at < %(hi)s::date + 1)
        SELECT {', '.join(FILTER_DIMS)}, COUNT(*) AS n FROM b GROUP BY GROUPING SETS ({sets})
        ORDER BY n DESC""", {"lo": lo, "hi": hi})
    out: dict[str, list[dict]] = {k: [] for k in FILTER_DIMS}
    for r in rows:
        for k in FILTER_DIMS:
            if r[k] is not None:
                out[k].append({"value": r[k], "n": int(r["n"])})
                break
    return out
