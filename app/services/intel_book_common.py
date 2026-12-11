"""Shared data access for the loan-book intel pages (collections, npa, alloc,
limits, economics).

The portal builds its loan book in pandas (Mis_portal_manish/intel/ops.py:72-132)
and then derives every table from the loan rows and the repayment rows. Here
the loan rows come from `analytics.loan_book` + the query-time NPA/DPD columns
of `loan_book_cte()` (app/services/_sql/loan_book.py), and the repayment rows
from `analytics.loan_payments` (already split interest → principal → penal).
The book is small (~18k loans in production), so the per-page derivations run
in Python over those rows, mirroring the portal's pandas code line by line.

All timestamps are returned as naive Asia/Kolkata datetimes, like the portal's
frame, so day bucketing (`.normalize()`) is identical.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
from datetime import timezone

from app.core.database import run_query
from app.services._sql import intel as I
from app.services._sql.loan_book import loan_book_cte
from app.utils.dates import today_ist

IST = timezone(timedelta(hours=5, minutes=30), "IST")   # no DST; no tzdata needed

# ops.py:60-61
TARGET_METRICS = [("signups", "Journeys started"), ("af", "AF paid"), ("disb_count", "Disbursals"),
                  ("disb_amount", "Disbursal ₹"), ("coll_amount", "Collection ₹")]


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def naive(v):
    if isinstance(v, datetime) and v.tzinfo is not None:
        return v.astimezone(IST).replace(tzinfo=None)
    return v


def _row(r: dict) -> dict:
    out = {}
    for k, v in r.items():
        if isinstance(v, Decimal):
            v = float(v)
        out[k] = naive(v)
    return out


def day0(dt: datetime) -> datetime:
    return datetime(dt.year, dt.month, dt.day)


def in_range(v, d0: str, d1: str) -> bool:
    """Portal _in: d0 <= v < d1 + 1 day (v naive IST)."""
    if v is None:
        return False
    return datetime.fromisoformat(d0) <= v < datetime.fromisoformat(d1) + timedelta(days=1)


def ssum(rows, key) -> float:
    """pandas .sum(): NaN/None skipped, empty -> 0."""
    return float(sum(r[key] for r in rows if r.get(key) is not None))


def npa_days_of(f: dict, rules: dict) -> int:
    return int(f.get("npa_days") or rules.get("npa_days") or 90)


def loans(f: dict | None, npa_days: int) -> list[dict]:
    """Loan-book rows (one per disbursed loan with a due date), global slicers
    of `f` applied (None = unfiltered), with dpd / NPA columns and customer_id."""
    b = I.Binder({"npa_days": int(npa_days)})
    flt = I.filters_sql(f, b, "b") if f else "TRUE"
    rows = run_query(f"""
        WITH {loan_book_cte()}
        SELECT b.*, jf.customer_id
        FROM _lb b
        LEFT JOIN {I.FACTS} jf ON jf.journey_id = b.journey_id
        WHERE {flt}
        ORDER BY b.loan_id""", b.params)
    out = [_row(r) for r in rows]
    for r in out:
        r["loan_id"] = (r["loan_id"] or "").strip()
    return out


def payments(loan_ids: list[str]) -> list[dict]:
    """Repayments of the given loans in payment order, each with its waterfall
    split (p_int / p_prin / p_pen) and running total `cum`."""
    if not loan_ids:
        return []
    rows = run_query("""
        SELECT loan_id, seq, paid_at, amount, mode, method, cum, p_int, p_prin, p_pen
        FROM analytics.loan_payments
        WHERE loan_id = ANY(%(ids)s::bpchar[])
        ORDER BY paid_at, loan_id, seq""", {"ids": list(loan_ids)})
    out = [_row(r) for r in rows]
    for r in out:
        r["loan_id"] = (r["loan_id"] or "").strip()
    return out


def as_of_time(f: dict) -> datetime:
    """E4 (11-Dec-2026): the moment "now" means on a book page. Default
    (as_of=now): now. With as_of=range_end: the end of the selected range
    (IST midnight after date_to), never later than now — picking an older
    range shows overdue / not-yet-due as of that date."""
    if f.get("as_of") != "range_end":
        return now_ist()
    end = datetime.fromisoformat(f["d1"]) + timedelta(days=1)
    return min(end, now_ist())


def as_of_label(f: dict) -> str:
    end = datetime.fromisoformat(f["d1"])
    return "as of now" if as_of_time(f) >= now_ist() - timedelta(minutes=1) else f"as of {end:%d %b %Y} (end of day)"


def as_of(L: list[dict], rep: list[dict], asof: datetime) -> tuple[list[dict], list[dict]]:
    """(loans, payments) as they stood at `asof`: loans disbursed before it,
    payments received before it, and balance / outstanding split / DPD /
    NPA recomputed from those payments (same rules as loan_book_cte). When
    `asof` is now the rows are returned unchanged."""
    if asof >= now_ist() - timedelta(minutes=1):
        return L, rep
    rep_a = [p for p in rep if p["paid_at"] is not None and p["paid_at"] < asof]
    by: dict = {}
    for p in rep_a:
        by.setdefault(p["loan_id"], []).append(p)
    out = []
    for x in L:
        if x.get("disbursed_at") is None or x["disbursed_at"] >= asof:
            continue
        ps = by.get(x["loan_id"], [])
        coll = float(sum(p["amount"] or 0 for p in ps))
        pi = float(sum(p.get("p_int") or 0 for p in ps))
        pp = float(sum(p.get("p_prin") or 0 for p in ps))
        pe = float(sum(p.get("p_pen") or 0 for p in ps))
        closed = x.get("closed_at") is not None and x["closed_at"] < asof
        rpay, intr = float(x.get("repay_amount") or 0), float(x.get("interest_amount") or 0)
        prin, chg = float(x.get("principal_amount") or 0), float(x.get("charges_applied") or 0)
        y = dict(x)
        y["collected"] = coll
        y["balance"] = 0.0 if closed else max(rpay - coll, 0.0)
        y["os_int"] = 0.0 if closed else max(intr - pi, 0.0)
        y["os_prin"] = 0.0 if closed else max(prin - pp, 0.0)
        y["os_pen"] = 0.0 if closed else max(chg - pe, 0.0)
        y["principal_os"] = 0.0 if closed else max(prin - max(coll - intr, 0.0), 0.0)
        fp = x.get("fully_paid_at")
        y["fully_paid_at"] = fp if fp is not None and fp < asof else None
        due = x.get("due_at")
        y["dpd"] = int((asof - due).total_seconds() // 86400) if due is not None and y["balance"] > 0.5 and due < asof else 0
        npa_at = x.get("npa_at")
        npa = bool(npa_at is not None and npa_at <= asof and float(x.get("bal_at_npa") or 0) > 0.5
                   and not (x.get("loan_status") == "closed" and x.get("closed_at") is not None
                            and x["closed_at"] < npa_at))
        y["is_npa"] = npa
        if not npa:
            for k in ("npa_payable", "npa_int", "npa_prin", "npa_pen", "npa_recovered", "rec_int", "rec_prin", "rec_pen"):
                if k in y:
                    y[k] = 0.0
            if "npa_recovered_at" in y:
                y["npa_recovered_at"] = None
        else:
            after = [p for p in ps if p["paid_at"] >= npa_at]
            y["npa_recovered"] = float(sum(p["amount"] or 0 for p in after))
            y["rec_int"] = float(sum(p.get("p_int") or 0 for p in after))
            y["rec_prin"] = float(sum(p.get("p_prin") or 0 for p in after))
            y["rec_pen"] = float(sum(p.get("p_pen") or 0 for p in after))
        out.append(y)
    return out, rep_a


# ── Targets (ops.py:291-311, metrics.py:1252) ────────────────────────────────

def target_plan(t: dict, days_in_month: int) -> dict:
    cnt = t["disb_amount"] / t["ats"]
    daily_disb = cnt / days_in_month
    daily_af = daily_disb / (t["af_to_disb_pct"] / 100)
    daily_sig = daily_af / (t["signup_to_af_pct"] / 100)
    return {"disb_amount": t["disb_amount"], "ats": t["ats"], "disb_count": cnt, "daily_disb": daily_disb,
            "daily_disb_amount": t["disb_amount"] / days_in_month, "af_to_disb_pct": t["af_to_disb_pct"],
            "daily_af": daily_af, "signup_to_af_pct": t["signup_to_af_pct"], "daily_signups": daily_sig}


def month_days(month: str) -> list[datetime]:
    y, m = int(month[:4]), int(month[5:7])
    return [datetime(y, m, d) for d in range(1, monthrange(y, m)[1] + 1)]


def monthly_from_rules(rules: dict, month: str) -> dict:
    t = (rules.get("targets") or {}).get(month) or {}
    if not t:
        return {}
    days = len(month_days(month))
    T = target_plan(t, days) if all(k in t for k in ("disb_amount", "ats", "af_to_disb_pct", "signup_to_af_pct")) else {}
    return {"signups": T.get("daily_signups", 0) * days, "af": T.get("daily_af", 0) * days,
            "disb_count": T.get("disb_count", 0), "disb_amount": t.get("disb_amount", 0),
            "coll_amount": float(t.get("coll_amount") or 0)}


def daily_targets(month: str, monthly: dict) -> dict:
    """{day: {metric: value, '_uploaded': bool}}: uploaded day-wise values win,
    else monthly ÷ days (qcm.intel_daily_targets, read-only here)."""
    days = month_days(month)
    try:
        up = run_query("SELECT day, metric, value FROM qcm.intel_daily_targets "
                       "WHERE day BETWEEN %(a)s AND %(b)s", {"a": days[0].date(), "b": days[-1].date()})
    except Exception:  # noqa: BLE001 — table missing = nothing uploaded
        up = []
    have = {(datetime(r["day"].year, r["day"].month, r["day"].day), r["metric"]): float(r["value"]) for r in up}
    out = {}
    for dd in days:
        out[dd] = {k: have.get((dd, k), (monthly.get(k) or 0) / len(days)) for k, _ in TARGET_METRICS}
        out[dd]["_uploaded"] = any((dd, k) in have for k, _ in TARGET_METRICS)
    return out


# ── qcm config reads ─────────────────────────────────────────────────────────

def upload_log(limit: int = 30) -> list[dict]:
    try:
        return run_query("SELECT uploaded_at, kind, month, rows, uploaded_by, note FROM qcm.intel_upload_log "
                         "ORDER BY id DESC LIMIT %(n)s", {"n": int(limit)})
    except Exception:  # noqa: BLE001
        return []


def data_version(table: str, ts_col: str) -> str:
    """Cheap change token for a qcm table (row count + latest timestamp + max id),
    put into f before key_of so a write changes the page's cache key."""
    try:
        r = run_query(f"SELECT count(*) AS n, max({ts_col}) AS t FROM qcm.{table}")[0]
        return f"{r['n']}-{r['t'].timestamp() if r['t'] else 0}"
    except Exception:  # noqa: BLE001
        return "0"


def iso_month_today() -> str:
    return today_ist().strftime("%Y-%m")
