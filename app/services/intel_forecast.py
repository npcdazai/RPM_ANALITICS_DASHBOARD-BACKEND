"""Forecast & planning — Mis_portal_manish/intel/metrics.py:1111-1205
(page_forecast) + wrapper 1722-1727 (needs).

"What lead supply, AF, disbursals and money may come next?"

SQL fetches small inputs from analytics.journey_facts (weekday lead counts,
lag histograms, pipeline age histograms, averages); the projection itself is
the portal's numpy arithmetic, reimplemented in plain Python:
    * weekday baseline per source over the last min(56, max(7, history)) days
    * lag curves (signup→AF, AF→disbursal) learned from journeys at least
      `mat` days old, only within `mat` days (mat = history/2, clamped 3..14)
    * new leads convolved with the AF lag, plus the existing unpaid /
      undisbursed pipeline by age, then AF convolved with the disbursal lag.
"now" is the request time in IST (the portal: its data build time).
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta

from app.core.database import run_query
from app.services import _intel_rules as R
from app.services._sql import intel as I
from app.services.intel_period import now_ist

N_LAG = 61   # lag curves cover day 0..60 (np.bincount(..., minlength=61)[:61])


def _hist_counts(rows, key="d") -> dict[int, int]:
    return {int(r_[key]): int(r_["n"]) for r_ in rows if r_[key] is not None}


def bincount_lag(counts: dict[int, int], mat: int, denom: int) -> list[float]:
    """np.bincount(lags[(lags >= 0) & (lags < mat)], minlength=61)[:61] / denom."""
    out = [0.0] * N_LAG
    for k, n in counts.items():
        if 0 <= k < mat and k < N_LAG:
            out[k] += n
    return [x / denom for x in out]


def cumsum(xs: list[float]) -> list[float]:
    out, s = [], 0.0
    for x in xs:
        s += x
        out.append(s)
    return out


def convolve(series: list[float], lag: list[float], H: int) -> list[float]:
    """out[k] = Σ_{i≤k, k−i≤60} series[i] · lag[k−i] (metrics.py:1158 / 1173)."""
    return [sum(series[i] * lag[k - i] for i in range(k + 1) if k - i <= 60) for k in range(H)]


def pipeline(age_counts: dict[int, int], lag: list[float], cum: list[float], H: int) -> list[float]:
    """Expected events per future day for journeys already aged `a` days that
    have not converted yet (metrics.py:1159-1169)."""
    out = [0.0] * H
    for a in sorted(age_counts):
        cnt = age_counts[a]
        rem = 1 - (cum[a - 1] if a > 0 else 0)
        if rem <= 1e-9:
            continue
        for kk in range(H):
            if a + kk <= 60:
                out[kk] += cnt * lag[a + kk] / rem
    return out


def _weekday_counts(d0: date, n_days: int) -> dict[int, int]:
    out: dict[int, int] = {}
    for i in range(n_days):
        wd = (d0 + timedelta(days=i)).weekday()
        out[wd] = out.get(wd, 0) + 1
    return out


def _inputs(f: dict, rules: dict, now: datetime, today: date) -> dict:
    b = I.Binder({"now": now, "today": today.isoformat()})
    flt = I.filters_sql(f, b)
    base = run_query(f"""
        SELECT MIN(f.signup_at)::date AS min_day,
               to_timestamp(percentile_cont(0.001) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM f.signup_at))) AS q001
        FROM {I.FACTS} f WHERE {flt} AND f.signup_at IS NOT NULL""", b.params)[0]
    return {"min_day": base["min_day"], "q001": base["q001"], "b": b, "flt": flt}


def page(f: dict) -> dict:
    rules = R.current()
    now = now_ist()
    today = now.date()
    H = int(f.get("horizon") or 7)
    sup = 1 + float(f.get("supply_adj") or 0) / 100
    price = 1 + float(f.get("price_adj") or 0) / 100
    dim = I.dim_col(f)
    dim_label = f.get("dim_label", "Channel")

    inp = _inputs(f, rules, now, today)
    b, flt = inp["b"], inp["flt"]
    min_day = inp["min_day"] or today
    hist_days = min(56, max(7, (today - min_day).days))
    hstart = today - timedelta(days=hist_days)
    b.params.update(hstart=hstart.isoformat(), q001=inp["q001"] or now)

    # weekday baseline per source
    wd_rows = run_query(f"""
        SELECT f.{dim} AS ch, (EXTRACT(ISODOW FROM f.signup_at)::int - 1) AS wd, COUNT(*) AS n
        FROM {I.FACTS} f
        WHERE {flt} AND f.signup_at >= %(hstart)s::date AND f.signup_at < %(today)s::date AND f.{dim} IS NOT NULL
        GROUP BY 1, 2""", b.params)
    n_wd = _weekday_counts(hstart, hist_days)
    base: dict[str, dict[int, float]] = {}
    for r_ in wd_rows:
        base.setdefault(r_["ch"], {})[int(r_["wd"])] = int(r_["n"]) / n_wd.get(int(r_["wd"]), float("nan"))
    days = [today + timedelta(days=k) for k in range(H)]

    # lag curves from "real" journeys (signup ≥ 0.1% quantile) old enough
    real_min = run_query(f"SELECT MIN(f.signup_at)::date AS d FROM {I.FACTS} f WHERE {flt} AND f.signup_at >= %(q001)s",
                         b.params)[0]["d"] or today
    mat = int(min(14, max(3, (today - real_min).days // 2)))
    b.params["mat"] = mat
    real = f"{flt} AND f.signup_at >= %(q001)s"
    old = "%(now)s - make_interval(days => %(mat)s)"
    ns = int(run_query(f"SELECT COUNT(*) AS n FROM {I.FACTS} f WHERE {real} AND f.signup_at <= {old}",
                       b.params)[0]["n"])
    la = _hist_counts(run_query(f"""
        SELECT FLOOR(EXTRACT(EPOCH FROM f.af_at - f.signup_at) / 86400)::int AS d, COUNT(*) AS n
        FROM {I.FACTS} f WHERE {real} AND f.signup_at <= {old} AND f.af_at IS NOT NULL GROUP BY 1""", b.params))
    n_paid = int(run_query(f"SELECT COUNT(*) AS n FROM {I.FACTS} f WHERE {real} AND f.af_paid AND f.af_at <= {old}",
                           b.params)[0]["n"])
    ld = _hist_counts(run_query(f"""
        SELECT FLOOR(EXTRACT(EPOCH FROM f.disbursed_at - f.af_at) / 86400)::int AS d, COUNT(*) AS n
        FROM {I.FACTS} f WHERE {real} AND f.af_paid AND f.af_at <= {old}
          AND f.disbursed AND f.disbursed_at IS NOT NULL GROUP BY 1""", b.params))
    lag_af = bincount_lag(la, mat, max(ns, 1))
    lag_d = bincount_lag(ld, mat, max(n_paid, 1))

    # averages: recent AF price, commission and ticket of all disbursals
    b.params.update(d0=(today - timedelta(days=28)).isoformat(), d1=today.isoformat())
    ra = run_query(f"""SELECT COUNT(*) AS n, AVG(f.af_amount) AS avg FROM {I.FACTS} f
                       WHERE {flt} AND {I.in_range('f.af_at')}""", b.params)[0]
    avg_af = ((float(ra["avg"]) if ra["avg"] is not None else float("nan")) if int(ra["n"]) else 99.0) * price
    be = I.Binder({"d0": "1900-01-01", "d1": "2999-12-31"})
    dh = run_query(f"WITH {I.enriched_cte(f, rules, be, where='f.disbursed')} "
                   f"SELECT COUNT(*) AS n, AVG(qm_commission) AS comm, AVG(principal_amount) AS ticket FROM _e",
                   be.params)[0]
    avg_comm = float(dh["comm"]) if int(dh["n"]) and dh["comm"] is not None else 0.0
    avg_ticket = float(dh["ticket"]) if int(dh["n"]) and dh["ticket"] is not None else (float("nan") if int(dh["n"]) else 0.0)

    # existing pipeline by age (days, clipped 0..60)
    pend_age = _hist_counts(run_query(f"""
        SELECT LEAST(GREATEST(FLOOR(EXTRACT(EPOCH FROM %(now)s - f.signup_at) / 86400), 0), 60)::int AS d, COUNT(*) AS n
        FROM {I.FACTS} f WHERE {flt} AND NOT COALESCE(f.af_paid, FALSE) AND NOT COALESCE(f.is_rejected, FALSE)
          AND f.signup_at > %(now)s - interval '30 days' GROUP BY 1""", b.params))
    po_age = _hist_counts(run_query(f"""
        SELECT LEAST(GREATEST(FLOOR(EXTRACT(EPOCH FROM %(now)s - f.af_at) / 86400), 0), 60)::int AS d, COUNT(*) AS n
        FROM {I.FACTS} f WHERE {flt} AND f.af_paid AND NOT COALESCE(f.disbursed, FALSE)
          AND NOT COALESCE(f.lender_rejected, FALSE) AND NOT COALESCE(f.screening_exit, FALSE) AND f.af_at > %(now)s - interval '30 days' GROUP BY 1""", b.params))

    cum_af, cum_d = cumsum(lag_af), cumsum(lag_d)
    leads = [0.0] * H
    ch_rows: dict[str, dict] = {}
    for ch in sorted(base):
        v = [base[ch].get(dd.weekday(), 0) * sup for dd in days]
        leads = [a + x for a, x in zip(leads, v)]
        ch_rows[ch] = {"name": ch, "leads": float(sum(v))}
    af_new = convolve(leads, lag_af, H)
    af_old = pipeline(pend_age, lag_af, cum_af, H)
    af_tot = [a + x for a, x in zip(af_new, af_old)]
    dis = [a + x for a, x in zip(convolve(af_tot, lag_d, H), pipeline(po_age, lag_d, cum_d, H))]
    star = [t for t in sorted(rules["af_share"], key=lambda t: t["effective_from"], reverse=True) if t["channel"] == "*"]
    share_rate = float(star[0]["share_pct"] if star else 50) / 100
    elig = sum(lag_af[:30]) / max(sum(lag_af), 1e-9)

    rows = []
    for k, dd in enumerate(days):
        rows.append({"date": dd.strftime("%a %d %b"), "leads": leads[k], "af_new": af_new[k], "af_existing": af_old[k],
                     "af": af_tot[k], "af_amount": af_tot[k] * avg_af,
                     "partner_share": af_tot[k] * avg_af * share_rate * elig,
                     "disbursed": dis[k], "principal": dis[k] * avg_ticket, "commission": dis[k] * avg_comm})
    T = {k: float(sum(r_[k] for r_ in rows)) for k in rows[0] if k != "date"}
    T["contribution"] = T["af_amount"] + T["commission"] - T["partner_share"]
    tot_leads = sum(leads)
    for ch in ch_rows:
        share = ch_rows[ch]["leads"] / max(tot_leads, 1e-9)
        ch_rows[ch].update({"af": T["af_new"] * share, "per_day": ch_rows[ch]["leads"] / H})
    scen = [{"scenario": s, "leads": T["leads"] * m, "af": T["af"] * m, "af_amount": T["af_amount"] * m,
             "disbursed": T["disbursed"] * m, "contribution": T["contribution"] * m}
            for s, m in (("−20% volume", .8), ("Base", 1.0), ("+20% volume", 1.2))]
    col = I.col
    avg_af_txt = "nan" if isinstance(avg_af, float) and math.isnan(avg_af) else f"{avg_af:.0f}"
    return {
        "kpis": [I.kpi(f"Expected leads ({H} d)", T["leads"]),
                 I.kpi("Expected AF payments", T["af"], note=f"{T['af_existing']:.0f} from existing unpaid leads"),
                 I.kpi("Expected AF ₹", T["af_amount"], "inr", f"₹{avg_af_txt} per payment"),
                 I.kpi("Expected disbursals", T["disbursed"]),
                 I.kpi("Expected QM commission", T["commission"], "inr"),
                 I.kpi("Expected contribution", T["contribution"], "inr", "before costs")],
        "sections": [
            I.chart("lines", "Daily forecast", "date",
                    [["leads", "Leads"], ["af", "AF payments"], ["disbursed", "Disbursals"]], rows),
            I.table("Daily forecast", [col("date", "Day", "text"), col("leads", "Leads"), col("af_new", "AF from new"),
                                       col("af_existing", "AF from existing"), col("af_amount", "AF ₹", "inr"),
                                       col("partner_share", "Partner share ₹", "inr"), col("disbursed", "Disbursals"),
                                       col("commission", "QM commission ₹", "inr")],
                    rows, total=I.clean([{"date": "Total", **T}])[0]),
            I.table(f"Lead supply by {dim_label}", [col("name", dim_label, "text"), col("leads", f"Leads ({H} d)"),
                                                    col("per_day", "Per day"), col("af", "AF from these leads")],
                    sorted(ch_rows.values(), key=lambda r_: -r_["leads"])),
            I.table("Volume scenarios (not confidence intervals)",
                    [col("scenario", "Scenario", "text"), col("leads", "Leads"), col("af", "AF payments"),
                     col("af_amount", "AF ₹", "inr"), col("disbursed", "Disbursals"),
                     col("contribution", "Contribution ₹", "inr")], scen,
                    note=f"Supply = weekday average of the last {hist_days} days per source. Conversion lags learned from "
                         f"journeys ≥{mat} days old ({ns:,} signups, {n_paid:,} AF payers), only within {mat} days; "
                         "history is short, so treat as a planning guide, not a prediction."),
        ],
        "needs": [{"item": "Longer history",
                   "why": "QuickMoney lending started mid-September; lags are learned from a few weeks",
                   "how": "improves automatically"},
                  {"item": "Campaign plan & lender capacity",
                   "why": "the forecast cannot know planned campaigns, holidays or lender caps",
                   "how": "share the campaign calendar / lender limits (limits can be entered on the Lender limits tab)"}],
    }
