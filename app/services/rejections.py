"""Rejections — Python logic. See docs/architecture/three-layer-refactor.md §5.

Builds the pre-sanitized date clause here (POR §5: date-string
interpolation lives on the service side of the SQL boundary; the repo
only accepts the already-built clause fragment). Router remains
responsible for calling `clean_date_range` before passing values in.

`summary()` calls `kpis()` service-to-service.
"""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from functools import lru_cache

from app.repositories import rejections as repo
from app.services._sql.journeys import STEP_ORDER
from app.services.intel_funnel import _lender_reason_key, screening_groups
from app.utils.serializers import serialize_rows as _serialize
from app.utils.dates import today_ist


def _date_clause(date_from, date_to, col: str = "created_at") -> str:
    """AND-clause fragment. date_from/date_to must already be YYYY-MM-DD."""
    if date_from and date_to:
        return (f"AND {col} >= '{date_from}'::date "
                f"AND {col} < '{date_to}'::date + INTERVAL '1 day'")
    return ""


def kpis(date_from, date_to) -> dict:
    d = _date_clause(date_from, date_to)
    row = repo.fetch_kpi_row(d)
    total = row["total"] or 0
    rejected = row["rejected"] or 0

    top = repo.fetch_reasons(d, limit=1)
    top_reason = top[0]["reason"] if top else "—"

    return {
        "total_workflows": total,
        "total_rejected": rejected,
        "rejection_rate": round(rejected / total * 100, 1) if total else 0,
        "distinct_reasons": row["distinct_reasons"] or 0,
        "distinct_entities": row["distinct_entities"] or 0,
        "top_reason": top_reason,
    }


def reasons(date_from, date_to) -> list[dict]:
    d = _date_clause(date_from, date_to)
    return _serialize(repo.fetch_reasons(d))


def by_entity(date_from, date_to) -> list[dict]:
    d = _date_clause(date_from, date_to)
    return _serialize(repo.fetch_by_entity(d))


SCORE_TYPES =["Low bureau score (below lender cut-off)", "Bureau score missing / invalid",
               "No bureau record (NTC / new to credit)", "Bureau reject"]


def score_rejections(d: str, total_rejected: int) -> dict:
    """01-Dec-2026: 'Rejected due to score' block - one row per score reason, lender columns, total."""
    rows = repo.fetch_score_rejections(d)
    lenders = sorted({r["lender"] for r in rows}, key=lambda x: (x == "Unspecified", x))
    out = []
    for t in SCORE_TYPES:
        g = [r for r in rows if r["type"] == t]
        if not g:
            continue
        n = sum(r["cnt"] for r in g)
        out.append({"type": t, "cnt": n,
                    "pct": round(n / total_rejected * 100, 2) if total_rejected else 0,
                    **{L: sum(r["cnt"] for r in g if r["lender"] == L) for L in lenders}})
    total = sum(r["cnt"] for r in out)
    return {"total": total, "pct": round(total / total_rejected * 100, 2) if total_rejected else 0,
            "lenders": lenders, "rows": out}


# ── Rejection Analysis v2 ────────────────────────────────────────────────────
# Source: analytics.journey_facts (rollup). Categories and reason grouping are
# the Lending Intelligence funnel's (services/intel_funnel.py), so both pages
# agree. See repositories/rejections.py `_frame` for the row definitions.

CATS = ["Internal (system checks)", "Manual (credit team)", "Lender", "Unattributed"]
CAT_KEY = {"Internal (system checks)": "internal", "Manual (credit team)": "manual",
           "Lender": "lender", "Unattributed": "unattributed"}
KEY_CAT = {v: k for k, v in CAT_KEY.items()}
TTR_BUCKETS = {1: "< 1 hour", 2: "1–24 hours", 3: "1–3 days", 4: "3–7 days", 5: "7–30 days", 6: "30+ days"}
SEGMENT_DIMS = ("Age", "Income", "Employment", "State", "Platform")
_DAY_GRAIN_MAX_DAYS = 62


class AnalysisFilter:
    """Validated filters rendered as SQL predicates over the `_r` frame.
    Every value is a bound parameter; the SQL text only names parameters."""

    def __init__(self, date_from, date_to, basis: str, lender, channel, cats: list[str]):
        self.date_from, self.date_to = date_from, date_to
        self.basis, self.lender, self.channel, self.cats = basis, lender, channel, cats
        self.params = {"d0": date_from, "d1": date_to, "lender": lender, "channel": channel,
                       "cats": [KEY_CAT[c] for c in cats], "credit_rx": CREDIT_RX_SQL}
        ranged = bool(date_from and date_to)
        rng = lambda c: (f"({c} >= %(d0)s::date AND {c} < %(d1)s::date + 1)" if ranged else "TRUE")  # noqa: E731
        lf = ("f.lender IS NULL" if lender == "none" else "f.lender = %(lender)s") if lender else "TRUE"
        cf = "f.utm_source = %(channel)s" if channel else "TRUE"
        # Date pre-filter on the base scan (uses the signup_at index). Cohort:
        # exactly the signup range. Rejection-date basis: a superset — every row
        # whose signup OR rejection-date candidate can fall in the range.
        if not ranged:
            pre = "TRUE"
        elif basis == "event":
            pre = ("(f.signup_at < %(d1)s::date + 1 AND (f.signup_at >= %(d0)s::date "
                   "OR f.last_activity_at >= %(d0)s::date OR f.lender_rejected_at >= %(d0)s::date))")
        else:
            pre = "(f.signup_at >= %(d0)s::date AND f.signup_at < %(d1)s::date + 1)"
        self.scope = f"{pre} AND {lf} AND {cf}"
        self.scope_no_lender = f"{pre} AND {cf}"
        self.scope_no_channel = f"{pre} AND {lf}"
        self.sig_in = rng("signup_at")
        self.rej_col = "rej_at" if basis == "event" else "signup_at"
        self.rej_in = rng(self.rej_col)
        self.cat_in = "cat = ANY(%(cats)s)" if cats else "TRUE"
        if ranged and (date.fromisoformat(date_to) - date.fromisoformat(date_from)).days < _DAY_GRAIN_MAX_DAYS:
            self.grain = "day"
        else:
            self.grain = "month"

    def bucket(self, col: str) -> str:
        fmt = "YYYY-MM-DD" if self.grain == "day" else "YYYY-MM"
        return f"to_char({col}, '{fmt}')"

    def periods(self, seen: set[str]) -> list[str]:
        """Every period to plot: each day of the range (day grain) or every
        month seen in the data (month grain)."""
        if self.grain == "day":
            d0, d1 = date.fromisoformat(self.date_from), date.fromisoformat(self.date_to)
            d1 = min(d1, today_ist())
            return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
        return sorted(p for p in seen if p)


def _f(v):
    return None if v is None else float(v)


def _pct(n, d):
    return None if not d else round(100.0 * float(n or 0) / float(d), 1)


# ── Credit-score / bureau rules ──────────────────────────────────────────────
# Lender BRE outcomes are written into journey_workflows.rejection_reason, e.g.
#   "FINTREE BRE failed: Bureau score 15 < 550"
#   "FINTREE BRE failed: Max DPD in last 9 months 900 > 60; Max DPD in last 12 months 900 > 90"
#   "RULOANS BRE failed: Written-off trade line in last 18 months; Settled trade line in last 18 months"
#   "NTC - No Record Found in CRIF"      "Bureau Reject"
# (texts as found in production, 01-Dec-2026). rejected_by is 'quickmoney', so
# these sit in "Internal (system checks)". One text can fail several rules.
# Each rule: (key, label, python regex, variant builder).
def _v_score(m):
    return f"score < {m.group(2)}"


def _v_enq(m):
    return f"enquiries {m.group(3)} {m.group(4)} in {m.group(1)} days"


def _v_dpd(m):
    return f"DPD {m.group(3)} {m.group(4)} in {m.group(1)} months"


def _v_overdue(m):
    thr = float(m.group(3))
    if float(m.group(1)) == 0 and thr == 0:
        return "overdue >= ₹0 (fires at zero overdue)"
    return f"overdue {m.group(2)} ₹{thr:,.0f}"


CREDIT_RULES = [
    # score may be negative or decimal (e.g. "-1", "15.0"), as the /summary score block also allows
    ("score_low", "Bureau score below cut-off", re.compile(r"bureau score\s*(-?[\d.]+)\s*<\s*(\d+)", re.I), _v_score),
    ("score_missing", "Bureau score missing or invalid", re.compile(r"bureau score is missing|bureau score.*invalid", re.I), None),
    ("ntc", "No credit history (NTC / no bureau record)", re.compile(r"\bntc\b|no record found", re.I), None),
    ("enquiries", "Too many recent credit enquiries", re.compile(r"enquir\w*\s+in\s+last\s+(\d+)\s+days\s+(\d+)\s*(>=|>)\s*(\d+)", re.I), _v_enq),
    ("dpd", "Past repayment delays (DPD)", re.compile(r"dpd\s+in\s+last\s+(\d+)\s+months\s+(\d+)\s*(>=|>)\s*(\d+)", re.I), _v_dpd),
    ("writeoff", "Written-off loan on record", re.compile(r"written[- ]?off|write[- ]?off", re.I), None),
    ("settled", "Settled loan on record", re.compile(r"settled trade", re.I), None),
    ("overdue", "Current overdue amount on bureau",
     re.compile(r"overdue amount\s+([\d.]+)\s*(>=|>)\s*([\d.]+)", re.I), _v_overdue),
    ("overdue_group", "Overdue with group company (Rapid Money)", re.compile(r"overdue in rapid money", re.I), None),
    ("mfi", "Active microfinance (MFI) loan", re.compile(r"\bmfi\b", re.I), None),
    ("thin", "Thin credit exposure (low secured / unsecured aggregate)", re.compile(r"aggregate", re.I), None),
    ("bureau_reject", "Bureau reject (no detail)", re.compile(r"bureau reject", re.I), None),
    ("other_credit", "Other bureau / credit rule", re.compile(r"\bbureau\b|\bcibil\b|\bcrif\b|credit score|enquir|\bdpd\b", re.I), None),
]
CREDIT_RULE_LABEL = {k: lab for k, lab, _, _ in CREDIT_RULES}
# Same family in PostgreSQL regex syntax (\m \M = word boundaries), for the
# score-band query. Kept in step with CREDIT_RULES above.
CREDIT_RX_SQL = (r"(\mbureau\M|\mcibil\M|\mcrif\M|\mntc\M|no record found|credit score|enquir|\mdpd\M|"
                 r"written[- ]?off|write[- ]?off|settled trade|overdue amount|overdue in rapid money|\mmfi\M|aggregate)")
_BRE_LENDER_RX = re.compile(r"^\s*([A-Za-z]+)\s+BRE failed", re.I)
SCORE_BANDS = {0: "Not reached bureau check", 1: "No bureau pull on record", 2: "Bureau returned no score",
               3: "Below 300 (not a valid score)", 4: "300–549", 5: "550–649", 6: "650–699", 7: "700–749", 8: "750+"}
FAIL_SCORE_BUCKETS = [(0, 300, "Below 300 (not a valid 300–900 score)"), (300, 450, "300–449"),
                      (450, 500, "450–499"), (500, 550, "500–549"), (550, 600, "550–599"), (600, 10_000, "600+")]


# Cheap pre-check: a text matching none of these words cannot match any rule
# (each CREDIT_RULES pattern contains one of them), so it skips the 11 patterns.
_CREDIT_ANY_RX = re.compile(r"bureau|cibil|crif|ntc|no record found|credit score|enquir|inquir|dpd|"
                            r"written|write|settled|overdue|mfi|aggregate", re.I)


def credit_rules(*texts) -> list[tuple[str, list[str], list[int]]]:
    """[(rule key, [variants], [failing score values])] found in the texts,
    in order of first appearance. 'other_credit' only when nothing specific
    matched."""
    text = " ; ".join(str(t) for t in texts if t)
    if not text or not _CREDIT_ANY_RX.search(text):
        return []
    hits = []
    for key, _lab, rx, variant in CREDIT_RULES[:-1]:
        ms = list(rx.finditer(text))
        if not ms:
            continue
        variants = sorted({variant(m) for m in ms}) if variant else []
        scores = [int(float(m.group(1))) for m in ms if m.group(1).strip(".-")] if key == "score_low" else []
        hits.append((ms[0].start(), key, variants, scores))
    if not hits:
        m = CREDIT_RULES[-1][2].search(text)
        return [("other_credit", [], [])] if m else []
    return [(k, v, s) for _, k, v, s in sorted(hits)]


def bre_lender(*texts) -> str:
    """Whose BRE policy failed ('Fintree', 'Ruloans'), else 'Bureau check'."""
    for t in texts:
        m = _BRE_LENDER_RX.match(str(t or ""))
        if m:
            return m.group(1).title()
    return "Bureau check"


@lru_cache(maxsize=100_000)
def classify(cat: str, jrr, lrr) -> tuple:
    """(readable label, credit rules, BRE lender) for one raw reason pair —
    computed once per distinct text and memoised: ~22k distinct texts per
    month (scores / counts are embedded in them) cost ~3.7 s to classify on
    every request before this (measured 01-Dec-2026). Treat the result as
    read-only (it is shared through the cache)."""
    rules = tuple((k, tuple(v), tuple(s)) for k, v, s in credit_rules(jrr, lrr))
    return _reason_label(cat, jrr, lrr, rules), rules, bre_lender(jrr, lrr)


def _reason_label(cat: str, jrr, lrr, rules=None) -> str:
    """Readable reason. Credit / bureau rule failures (any category) ->
    "Credit · <first rule>"; Internal -> screening group (PAN, age, email …);
    Lender -> the lender's own reason (journey reason when the lender gave none);
    others -> the journey reason as recorded. Pass `rules` when already known."""
    if rules is None:
        rules = credit_rules(jrr, lrr)
    if rules:
        return f"Credit · {CREDIT_RULE_LABEL[rules[0][0]]}"
    if cat == "Lender":
        key = _lender_reason_key(lrr, jrr)
    elif cat.startswith("Internal"):
        return screening_groups({jrr: 1})[0][0]
    else:
        key = jrr
    key = "" if key is None else str(key).strip()
    return key[:90] if key else "(no reason recorded)"


def _short_lender(name) -> str:
    return "Not assigned" if not name else str(name).split(" ")[0].title()


# score_bands and segments (the slowest) are served by analysis_extra()
_ANALYSIS_QUERIES = ("reasons", "series", "by_cat", "denominators",
                     "lenders", "channels", "stage", "ttr")      # slowest first
_PARALLEL_QUERIES = 4   # per request; the read pool holds DB_MAX_CONNECTIONS (8) per worker


def _run_parallel(jobs: dict) -> dict:
    """Run independent zero-argument query functions concurrently and return
    {name: result}. The first error is re-raised (the others are still awaited)."""
    with ThreadPoolExecutor(max_workers=_PARALLEL_QUERIES, thread_name_prefix="rej-q") as ex:
        futs = {name: ex.submit(fn) for name, fn in jobs.items()}
        return {name: f.result() for name, f in futs.items()}


def analysis(date_from, date_to, basis="cohort", lender=None, channel=None, cats=None) -> dict:
    flt = AnalysisFilter(date_from, date_to, basis, lender, channel, cats or [])
    # The 11 queries below are independent: run them 4 at a time on the
    # (thread-safe) read pool, slowest first, instead of one after another.
    # Production, last 30 days: ~19 s sequential.
    jobs = {n: (lambda n=n: getattr(repo, f"fetch_analysis_{n}")(flt)) for n in _ANALYSIS_QUERIES}
    jobs["options"] = repo.fetch_analysis_options
    res = _run_parallel(jobs)

    # ── headline + category split ────────────────────────────────────────────
    den = res["denominators"]
    signups, submitted = int(den["signups"] or 0), int(den["submitted"] or 0)
    by_cat = {r["cat"]: r for r in res["by_cat"]}
    tot = by_cat.get(None) or {}
    rejected = int(tot.get("n") or 0)
    categories = []
    for c in CATS:
        r = by_cat.get(c) or {}
        n = int(r.get("n") or 0)
        categories.append({
            "key": CAT_KEY[c], "cat": c, "n": n, "pct_of_rejected": _pct(n, rejected),
            # N4: share of the signup cohort rejected in this category (same population as the denominator)
            "pct_of_signups": _pct(int(den.get(f"cohort_{CAT_KEY[c]}") or 0), signups),
            "af_n": int(r.get("af_n") or 0), "af_amount": _f(r.get("af_amount")) or 0.0,
            "med_hrs": _f(r.get("med_hrs")),
            "customers": int(r.get("customers") or 0), "recovered": int(r.get("recovered") or 0),
        })
    totals = {
        "signups": signups, "submitted": submitted, "rejected": rejected,
        # N4 (11-Dec-2026): rejected ÷ signups on the SAME journeys (started in the range), any basis;
        # with the event basis `rejected` counts rejections dated in the range, so it can differ
        "rejection_rate": _pct(int(den.get("cohort_rejected") or 0), signups),
        "cohort_rejected": int(den.get("cohort_rejected") or 0),
        # declines among submitted applications ÷ submitted (never above 100 %)
        "lender_rejection_rate": _pct(den["submitted_declined"], submitted),
        "af_n": int(tot.get("af_n") or 0), "af_amount": _f(tot.get("af_amount")) or 0.0,
        "med_hrs": _f(tot.get("med_hrs")),
        "customers": int(tot.get("customers") or 0), "recovered": int(tot.get("recovered") or 0),
        "recovered_pct": _pct(tot.get("recovered"), tot.get("customers")),
    }

    # ── time series ──────────────────────────────────────────────────────────
    srows = res["series"]
    per: dict[str, dict] = {}
    empty = {"signups": 0, "submitted": 0, "submitted_declined": 0, "cohort_rejected": 0,
             **{k: 0 for k in CAT_KEY.values()}}
    for r in srows:
        p = per.setdefault(r["period"], dict(empty))
        if r["signups"] is not None:
            p["signups"], p["submitted"] = int(r["signups"]), int(r["submitted"] or 0)
            p["submitted_declined"] = int(r["submitted_declined"] or 0)
            p["cohort_rejected"] = int(r.get("cohort_rejected") or 0)
        if r["cat"]:
            p[CAT_KEY[r["cat"]]] += int(r["n"] or 0)
    series = []
    for period in flt.periods(set(per)):
        p = per.get(period) or dict(empty)
        rej = sum(p[k] for k in CAT_KEY.values())
        series.append({"period": period, **p, "rejected": rej,
                       "rejection_rate": _pct(p["cohort_rejected"], p["signups"]),   # N4: same journeys
                       # declines among submitted ÷ submitted (signup cohort) — never above 100 %
                       "lender_rejection_rate": _pct(p["submitted_declined"], p["submitted"])})

    # ── reasons (overall, by lender, trend) + credit rules ───────────────────
    sel_cats = {KEY_CAT[c] for c in flt.cats} or set(CATS)
    reasons: dict[tuple, dict] = {}
    cr = {"total": 0, "af_n": 0, "af_amount": 0.0, "multi_rule": 0, "by_category": {}, "by_bre_lender": {},
          "rules": {}, "variants": {}, "fail_scores": {lab: 0 for _, _, lab in FAIL_SCORE_BUCKETS}, "by_period": {}}
    for r in res["reasons"]:
        n = int(r["n"])
        label, rules, bl = classify(r["cat"], r["jrr"], r["lrr"])     # once per row, memoised
        if rules:                                   # credit block: all categories
            cr["total"] += n
            cr["af_n"] += int(r["af_n"] or 0)
            cr["af_amount"] += float(r["af_amount"] or 0)
            cr["multi_rule"] += n if len(rules) > 1 else 0
            ck = CAT_KEY[r["cat"]]
            cr["by_category"][ck] = cr["by_category"].get(ck, 0) + n
            cr["by_bre_lender"][bl] = cr["by_bre_lender"].get(bl, 0) + n
            cr["by_period"][r["period"]] = cr["by_period"].get(r["period"], 0) + n
            for key, variants, scores in rules:
                ru = cr["rules"].setdefault(key, {"n": 0, "only": 0, "by_bre_lender": {}})
                ru["n"] += n
                ru["only"] += n if len(rules) == 1 else 0
                ru["by_bre_lender"][bl] = ru["by_bre_lender"].get(bl, 0) + n
                for v in variants:
                    vk = (key, v, bl)
                    cr["variants"][vk] = cr["variants"].get(vk, 0) + n
                for s in scores[:1]:                # the score is the same in every clause of one text
                    lab = next(lab for lo, hi, lab in FAIL_SCORE_BUCKETS if lo <= s < hi)
                    cr["fail_scores"][lab] += n
        if r["cat"] not in sel_cats:                # category drill-down applies to the reasons list
            continue
        k = (r["cat"], label.lower())
        x = reasons.setdefault(k, {"cat": r["cat"], "cat_key": CAT_KEY[r["cat"]], "reason": label, "n": 0,
                                   "af_n": 0, "af_amount": 0.0, "_hrs": 0.0, "last_seen": None,
                                   "by_lender": {}, "by_period": {}})
        x["n"] += n
        x["af_n"] += int(r["af_n"] or 0)
        x["af_amount"] += float(r["af_amount"] or 0)
        x["_hrs"] += float(r["sum_hrs"] or 0)
        if r["last_seen"] and (x["last_seen"] is None or r["last_seen"] > x["last_seen"]):
            x["last_seen"] = r["last_seen"]
        ln = _short_lender(r["lender"])
        x["by_lender"][ln] = x["by_lender"].get(ln, 0) + n
        x["by_period"][r["period"]] = x["by_period"].get(r["period"], 0) + n
    for s in series:
        s["credit"] = cr["by_period"].get(s["period"], 0)
        s["credit_rate"] = _pct(s["credit"], s["signups"])

    credit_total = cr["total"]
    credit = {
        "total": credit_total, "pct_of_rejected": _pct(credit_total, rejected),
        "pct_of_signups": _pct(credit_total, signups),
        "af_n": cr["af_n"], "af_amount": round(cr["af_amount"], 2),
        "multi_rule": cr["multi_rule"], "multi_rule_pct": _pct(cr["multi_rule"], credit_total),
        "by_category": cr["by_category"], "by_bre_lender": cr["by_bre_lender"],
        "rules": sorted(({"key": k, "label": CREDIT_RULE_LABEL[k], "n": v["n"], "only": v["only"],
                          "pct_of_credit": _pct(v["n"], credit_total), "by_bre_lender": v["by_bre_lender"]}
                         for k, v in cr["rules"].items()), key=lambda x: -x["n"]),
        "variants": sorted(({"rule": k, "label": CREDIT_RULE_LABEL[k], "variant": v, "bre_lender": bl, "n": n}
                            for (k, v, bl), n in cr["variants"].items()), key=lambda x: (-x["n"], x["variant"])),
        "fail_scores": [{"bucket": lab, "n": cr["fail_scores"][lab]} for _, _, lab in FAIL_SCORE_BUCKETS],
        "score_bands": None,      # loaded separately: GET /rejections/analysis/extra
    }

    sel_total = sum(x["n"] for x in reasons.values())
    cat_totals: dict[str, int] = {}
    for x in reasons.values():
        cat_totals[x["cat"]] = cat_totals.get(x["cat"], 0) + x["n"]
    reason_rows = []
    for x in sorted(reasons.values(), key=lambda v: (-v["n"], v["reason"])):
        reason_rows.append({
            "cat": x["cat"], "cat_key": x["cat_key"], "reason": x["reason"], "n": x["n"],
            "pct_of_cat": _pct(x["n"], cat_totals[x["cat"]]), "pct_of_selection": _pct(x["n"], sel_total),
            "af_n": x["af_n"], "af_amount": round(x["af_amount"], 2),
            "avg_hrs": round(x["_hrs"] / x["n"], 1) if x["n"] else None,
            "last_seen": x["last_seen"].isoformat() if x["last_seen"] else None,
            "by_lender": x["by_lender"],
        })
    # Trend columns: months for month grain; for day grain, ISO weeks (Monday
    # start) — six single days are too short to show whether a reason grows.
    def tkey(p: str) -> str:
        if flt.grain != "day":
            return p
        d = date.fromisoformat(p)
        return (d - timedelta(days=d.weekday())).isoformat()
    trend_periods = sorted({tkey(s["period"]) for s in series})[-6:]
    top = sorted(reasons.values(), key=lambda v: -v["n"])[:10]
    rows_t = []
    for x in top:
        agg: dict[str, int] = {}
        for p, n in x["by_period"].items():
            agg[tkey(p)] = agg.get(tkey(p), 0) + n
        rows_t.append({"cat_key": x["cat_key"], "reason": x["reason"], "n": x["n"],
                       "values": [agg.get(p, 0) for p in trend_periods]})
    reason_trend = {"grain": "week" if flt.grain == "day" else "month", "periods": trend_periods, "rows": rows_t}

    # ── stage, time-to-reject ────────────────────────────────────────────────
    stage: dict[str, dict] = {}
    for r in res["stage"]:
        s = stage.setdefault(r["step"], {"step": r["step"], "total": 0, **{k: 0 for k in CAT_KEY.values()}})
        s[CAT_KEY[r["cat"]]] += int(r["n"])
        s["total"] += int(r["n"])
    order = {s: i for i, s in enumerate(STEP_ORDER)}
    stages = sorted(stage.values(), key=lambda s: (order.get(s["step"], 99), -s["total"]))

    ttr = {b: {"bucket": lab, **{k: 0 for k in CAT_KEY.values()}} for b, lab in TTR_BUCKETS.items()}
    for r in res["ttr"]:
        ttr[int(r["bucket"])][CAT_KEY[r["cat"]]] += int(r["n"])

    # ── lenders, channels, segments ──────────────────────────────────────────
    lenders = []
    for r in res["lenders"]:
        sub = int(r["submitted"] or 0)
        lenders.append({
            "lender": r["lender"], "short": _short_lender(None if r["lender"] == "(not assigned)" else r["lender"]),
            "submitted": sub, "approved": int(r["approved"] or 0), "disbursed": int(r["disbursed"] or 0),
            "lender_rejected": int(r["lender_rejected"] or 0), "other_rejected": int(r["other_rejected"] or 0),
            "approval_rate": _pct(r["approved"], sub), "lender_rejection_rate": _pct(r["submitted_declined"], sub),
            "af_amount": _f(r["af_amount"]) or 0.0, "med_decision_hrs": _f(r["med_decision_hrs"]),
        })
    channels = []
    for r in res["channels"]:
        rej, sg = int(r["rejected"] or 0), int(r["signups"] or 0)
        channels.append({
            "channel": "Direct / untagged" if r["utm_source"] in (None, "", "unknown") else r["utm_source"],
            "utm_source": r["utm_source"], "signups": sg, "rejected": rej,
            "rejection_rate": _pct(int(r.get("cohort_rejected") or 0), sg),   # N4: same journeys
            "internal": int(r["internal"] or 0), "manual": int(r["manual"] or 0), "lender": int(r["lender"] or 0),
            "af_amount": _f(r["af_amount"]) or 0.0,
        })
    opts = res["options"]
    iso = lambda v: v.isoformat() if v is not None else None  # noqa: E731
    return {
        "filters": {"date_from": date_from, "date_to": date_to, "basis": basis, "lender": lender,
                    "channel": channel, "categories": [CAT_KEY[KEY_CAT[c]] for c in flt.cats]},
        "grain": flt.grain,
        "options": {"lenders": [{"value": L, "label": _short_lender(L)} for L in opts["lenders"]],
                    "channels": opts["channels"], "categories": [{"key": CAT_KEY[c], "label": c} for c in CATS]},
        "freshness": {"built_at": iso(opts["built_at"]), "data_until": iso(opts["data_until"]),
                      "first_signup": iso(opts["first_signup"])},
        "totals": totals, "categories": categories, "series": series,
        "reasons": reason_rows, "reason_trend": reason_trend, "credit": credit,
        "stages": stages, "time_to_rejection": list(ttr.values()),
        "lenders": lenders, "channels": channels,
        "segments": None,         # loaded separately: GET /rejections/analysis/extra
    }


def _shape_overview_score_bands(rows) -> list[dict]:
    bands = {int(r["band"]): r for r in rows}
    out = []
    for b, lab in SCORE_BANDS.items():
        r = bands.get(b) or {}
        sg = int(r.get("signups") or 0)
        out.append({
            "band": lab, "order": b, "has_score": b >= 3, "signups": sg,
            "rejected": int(r.get("rejected") or 0), "credit_rejected": int(r.get("credit_rejected") or 0),
            "lender_rejected": int(r.get("lender_rejected") or 0), "disbursed": int(r.get("disbursed") or 0),
            "rejection_rate": _pct(r.get("rejected"), sg), "credit_rejection_rate": _pct(r.get("credit_rejected"), sg),
            "disbursal_rate": _pct(r.get("disbursed"), sg), "avg_score": _f(r.get("avg_score")),
        })
    return out


def _shape_overview_segments(rows) -> dict:
    segments: dict[str, list] = {d: [] for d in SEGMENT_DIMS}
    for r in rows:
        sg = int(r["signups"])
        segments[r["dim"]].append({
            "segment": r["seg"], "signups": sg, "rejected": int(r["rejected"]),
            "rejection_rate": _pct(r["rejected"], sg), "internal_rate": _pct(r["internal"], sg),
            "manual_rate": _pct(r["manual"], sg), "lender_rate": _pct(r["lender"], sg),
        })
    for d in SEGMENT_DIMS:
        segments[d] = sorted(segments[d], key=lambda s: -s["signups"])[:12]
    return segments


def analysis_extra(date_from, date_to, basis="cohort", lender=None, channel=None) -> dict:
    """The two slowest parts of the overview, loaded after the page renders:
    outcome by actual bureau score (KYC join) and banded segments."""
    flt = AnalysisFilter(date_from, date_to, basis, lender, channel, [])
    res = _run_parallel({"score_bands": lambda: repo.fetch_analysis_score_bands(flt),
                         "segments": lambda: repo.fetch_analysis_segments(flt)})
    return {"score_bands": _shape_overview_score_bands(res["score_bands"]),
            "segments": _shape_overview_segments(res["segments"])}


DRILL_SUBSETS = ("af_paid", "recovered")


def _short_or_none(name) -> str:
    return _short_lender(name or None)


def _drill_slice(date_from, date_to, basis, lender, channel, cat_key, reason, subset):
    """(filter, SQL predicate, response base) for a deep-dive slice. The
    predicate is None when a reason label matches nothing in the range."""
    flt = AnalysisFilter(date_from, date_to, basis, lender, channel, [])
    cat = KEY_CAT[cat_key] if cat_key else None
    base = {"cat": cat, "cat_key": cat_key, "reason": reason, "subset": subset, "grain": flt.grain,
            "filters": {"date_from": date_from, "date_to": date_to, "basis": basis, "lender": lender, "channel": channel}}
    rj, rl = [], []
    if reason:
        want = reason.strip().lower()
        seen = set()
        # N4: on the event basis the rate counts the signup cohort's rejections too, so
        # resolve the label over both populations (texts seen only in one still match)
        sources = [flt] + ([AnalysisFilter(date_from, date_to, "cohort", lender, channel, [])]
                           if basis == "event" and flt.date_from and flt.date_to else [])
        for f in sources:
            for r in repo.fetch_analysis_reasons(f):
                if r["cat"] == cat and classify(cat, r["jrr"], r["lrr"])[0].lower() == want:
                    seen.add((r["jrr"] or "", r["lrr"] or ""))
        if not seen:
            return flt, None, base
        rj, rl = [k[0] for k in seen], [k[1] for k in seen]
    flt.params.update({"rcat": cat, "rj": rj, "rl": rl})
    return flt, repo.drill_where(cat=bool(cat), pairs=bool(reason), subset=subset), base


def drill_extra(date_from, date_to, basis="cohort", lender=None, channel=None,
                cat_key: str | None = None, reason: str | None = None, subset: str | None = None) -> dict:
    """The slow half of a deep-dive: banded segments and bureau-score bands."""
    flt, where, base = _drill_slice(date_from, date_to, basis, lender, channel, cat_key, reason, subset)
    if where is None:
        return {"found": False, "segments": None, "score_bands": []}
    d = repo.fetch_drill_extra(flt, where)
    n = int(d["n"] or 0)
    segments: dict[str, list] = {dd: [] for dd in SEGMENT_DIMS}
    for s in d["segments"]:
        segments[s["dim"]].append({"segment": s["seg"], "n": int(s["n"]), "signups": int(s["signups"]),
                                   # N4: same journeys in numerator and denominator
                                   "rate": _pct(s.get("cohort_n"), s["signups"]), "share": _pct(s["n"], n)})
    for dd in SEGMENT_DIMS:
        segments[dd] = sorted(segments[dd], key=lambda x: -x["n"])[:10]
    bands = {int(b["band"]): b for b in d["score_bands"]}
    return {"found": bool(n), "segments": segments,
            "score_bands": [{"band": lab, "has_score": b >= 3, "n": int(bands[b]["n"]), "pct": _pct(bands[b]["n"], n),
                             "avg_score": _f(bands[b]["avg_score"])} for b, lab in SCORE_BANDS.items() if b in bands]}


def drill(date_from, date_to, basis="cohort", lender=None, channel=None,
          cat_key: str | None = None, reason: str | None = None, subset: str | None = None) -> dict:
    """Deep analysis of a slice of rejections, under the page's filters:
      * every rejection                       (cat_key=None, reason=None)
      * one category                          (cat_key='internal' …)
      * one reason as labelled on the page    (cat_key + reason)
      * optionally only AF payers / customers who later got a loan (subset)
    A reason label is resolved to every raw (journey, lender) reason pair that
    maps to it, so the numbers equal the reason's count on the page.
    Segments and bureau-score bands come from drill_extra() (loaded after)."""
    flt, where, base = _drill_slice(date_from, date_to, basis, lender, channel, cat_key, reason, subset)
    if where is None:
        return {**base, "found": False}
    d = repo.fetch_drill(flt, where)
    t = d["totals"] or {}
    n = int(t.get("n") or 0)
    if not n:
        return {**base, "found": False}
    signups = int(d["signups"] or 0)

    # per-period series: count, AF ₹ at stake, median time to rejection, rate
    sig = {x["period"]: int(x["n"]) for x in d["sig_series"]}
    # N4 (11-Dec-2026): the rate's numerator is the slice's rejections among that period's
    # signups (by signup date), not the event-dated count shown as `n`
    coh = {x["period"]: int(x["n"]) for x in d.get("cohort_series") or []}
    ser = {x["period"]: x for x in d["series"]}
    series = []
    for p in flt.periods(set(ser) | set(sig)):
        x = ser.get(p) or {}
        cnt = int(x.get("n") or 0)
        series.append({"period": p, "n": cnt, "signups": sig.get(p, 0), "rate": _pct(coh.get(p, 0), sig.get(p, 0)),
                       "af_amount": _f(x.get("af_amount")) or 0.0, "med_hrs": _f(x.get("med_hrs"))})

    # readable reasons in this slice (+ exact texts and credit rules)
    reasons: dict[tuple, dict] = {}
    texts, rules, variants, fail = [], {}, {}, {lab: 0 for _, _, lab in FAIL_SCORE_BUCKETS}
    credit_n = 0
    for pr in sorted(d["pairs"], key=lambda x: -int(x["n"])):
        cnt, jrr, lrr = int(pr["n"]), pr["jrr"], pr["lrr"]
        label, prules, bl = classify(pr["cat"], jrr, lrr)         # once per pair, memoised
        credit_n += cnt if prules else 0
        g = reasons.setdefault((pr["cat"], label.lower()), {
            "cat_key": CAT_KEY[pr["cat"]], "reason": label, "n": 0, "af_n": 0, "af_amount": 0.0, "_hrs": 0.0})
        g["n"] += cnt
        g["af_n"] += int(pr["af_n"] or 0)
        g["af_amount"] += float(pr["af_amount"] or 0)
        g["_hrs"] += float(pr["sum_hrs"] or 0)
        if reason:
            j, lr = jrr or "", lrr or ""
            shown = j if lr in ("", j) or lr.strip().lower() == "rejected" else f"{j} | lender: {lr}"
            texts.append({"text": (shown or "(no reason recorded)")[:300], "n": cnt, "pct": _pct(cnt, n)})
        for key, vs, scores in prules:
            rules[key] = rules.get(key, 0) + cnt
            for vv in vs:
                variants[(key, vv, bl)] = variants.get((key, vv, bl), 0) + cnt
            for s in scores[:1]:
                fail[next(lab for lo, hi, lab in FAIL_SCORE_BUCKETS if lo <= s < hi)] += cnt
    reason_rows = sorted(({"cat_key": g["cat_key"], "reason": g["reason"], "n": g["n"], "pct": _pct(g["n"], n),
                           "af_n": g["af_n"], "af_amount": round(g["af_amount"], 2),
                           "avg_hrs": round(g["_hrs"] / g["n"], 1) if g["n"] else None}
                          for g in reasons.values()), key=lambda x: (-x["n"], x["reason"]))
    credit = None
    if rules:
        credit = {
            "n": credit_n, "pct": _pct(credit_n, n),
            "rules": sorted(({"key": k, "label": CREDIT_RULE_LABEL[k], "n": v, "pct": _pct(v, n)} for k, v in rules.items()),
                            key=lambda x: -x["n"]),
            "variants": sorted(({"label": CREDIT_RULE_LABEL[k], "variant": vv, "bre_lender": bl, "n": c}
                                for (k, vv, bl), c in variants.items()), key=lambda x: -x["n"])[:30],
            "fail_scores": [{"bucket": lab, "n": fail[lab]} for _, _, lab in FAIL_SCORE_BUCKETS if fail[lab]],
        }

    cats = {c["cat"]: c for c in d["cats"]}
    categories = [{"key": CAT_KEY[c], "cat": c, "n": int(cats[c]["n"]), "pct": _pct(cats[c]["n"], n),
                   "af_n": int(cats[c]["af_n"]), "af_amount": _f(cats[c]["af_amount"]) or 0.0,
                   "med_hrs": _f(cats[c]["med_hrs"]), "p90_hrs": _f(cats[c]["p90_hrs"])}
                  for c in CATS if c in cats]
    lenders: dict[str, dict] = {}
    for x in d["lenders"]:
        g = lenders.setdefault(_short_or_none(x["lender"]), {"n": 0, "af_amount": 0.0, "med_hrs": None})
        g["n"] += int(x["n"])
        g["af_amount"] += float(x["af_amount"] or 0)
        g["med_hrs"] = _f(x["med_hrs"]) if g["med_hrs"] is None else g["med_hrs"]

    order = {s: i for i, s in enumerate(STEP_ORDER)}
    iso = lambda v: v if v is None or isinstance(v, str) else v.isoformat()  # noqa: E731
    return {
        **base, "found": True,
        "totals": {
            "n": n, "pct_of_all_rejected": _pct(n, d["all_rejected"]), "pct_of_category": _pct(n, d["cat_rejected"]),
            # N4: share of the signup cohort rejected in this slice (same journeys as `signups`)
            "pct_of_signups": _pct(int(d.get("cohort_n") or 0), signups), "cohort_n": int(d.get("cohort_n") or 0),
            "signups": signups, "all_rejected": int(d["all_rejected"] or 0),
            "af_n": int(t.get("af_n") or 0), "af_amount": _f(t.get("af_amount")) or 0.0,
            "med_hrs": _f(t.get("med_hrs")), "p90_hrs": _f(t.get("p90_hrs")),
            "customers": int(t.get("customers") or 0), "recovered": int(t.get("recovered") or 0),
            "recovered_pct": _pct(t.get("recovered"), t.get("customers")),
            "reached_lender": int(t.get("reached_lender") or 0),
            "first_seen": iso(t.get("first_seen")), "last_seen": iso(t.get("last_seen")),
            "distinct_texts": len(d["pairs"]),
        },
        "series": series,
        "categories": categories,
        "reasons": reason_rows[:25],
        "by_lender": sorted(({"lender": k, "n": v["n"], "pct": _pct(v["n"], n), "af_amount": round(v["af_amount"], 2),
                              "med_hrs": v["med_hrs"]} for k, v in lenders.items()), key=lambda x: -x["n"]),
        "channels": [{"channel": "Direct / untagged" if c["utm_source"] in (None, "", "unknown") else c["utm_source"],
                      "n": int(c["n"]), "share": _pct(c["n"], n), "signups": int(c["signups"] or 0),
                      "rate": _pct(c.get("cohort_n"), c["signups"])} for c in d["channels"]],   # N4
        "steps": sorted(({"step": s["step"], "n": int(s["n"]), "pct": _pct(s["n"], n), "med_hrs": _f(s["med_hrs"])}
                         for s in d["steps"]), key=lambda s: (order.get(s["step"], 99), -s["n"])),
        "time_to_rejection": [{"bucket": TTR_BUCKETS[b], "n": next((int(x["n"]) for x in d["ttr"] if int(x["bucket"]) == b), 0)}
                              for b in TTR_BUCKETS],
        "texts": texts[:30],
        "credit": credit,
    }


def summary(date_from, date_to) -> dict:
    """Backs /summary. Calls kpis() service-to-service."""
    d = _date_clause(date_from, date_to)
    k = kpis(date_from, date_to)

    reasons_rows = repo.fetch_reasons(d)
    by_entity_rows = repo.fetch_by_entity(d)
    by_stage_rows = repo.fetch_by_stage(d)

    monthly_rows = repo.fetch_monthly(d, date_from, date_to) if (date_from and date_to) \
        else repo.fetch_monthly(d)
    monthly = [
        {
            "month": r["month"],
            "total": r["total"],
            "rejected": r["rejected"],
            "rejection_rate": round(r["rejected"] / r["total"] * 100, 1) if r["total"] else 0,
        }
        for r in monthly_rows
    ]

    return {
        **k,
        "score_rejections": score_rejections(d, k["total_rejected"]),
        "reasons": _serialize(reasons_rows),
        "by_entity": _serialize(by_entity_rows),
        "by_stage": _serialize(by_stage_rows),
        "monthly": monthly,
    }
