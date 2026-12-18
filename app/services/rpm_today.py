"""The live "today" dashboard: what has happened since midnight IST.

Every figure is today against yesterday, so the page answers "are we having a
normal day" rather than "how did the quarter go" -- the period pages do that.

Two honesty rules shape it:

  Platform. rapidmoney_users_table has NO platform column, so a sign-up
  genuinely cannot be attributed to web or app. The breakdown reports that as
  not tracked rather than filing every sign-up under web, which would read as
  "the app brings in nobody". Fees DO carry a platform and are split for real.

  Ready for disbursement is a live queue, not a day's flow. It is reported
  whole, with the recent slice beside it, because a backlog that only counts
  the last week hides the part that has been stuck longest.
"""
from __future__ import annotations

from app.core.rpm_db import rpm_one, rpm_query
from app.services.rpm_analytics import DISBURSED_STATES, _pct

# Day boundaries are compared naively against CURRENT_DATE, the same way the
# period pages do it.
#
# The pool opens every connection with timezone=Asia/Kolkata and the stored
# timestamps are already IST, so `col >= CURRENT_DATE` is the IST midnight we
# want. Writing it as `CURRENT_DATE AT TIME ZONE 'Asia/Kolkata'` also works
# today but only because the session is IST: under a UTC session the same
# expression shifts the window by five and a half hours and silently drops
# ~469 of today's sign-ups, while the period pages -- which compare naively --
# would not move. Two pages disagreeing by a timezone is the kind of bug that
# gets argued about rather than found, so both now use one form.
_TODAY = "CURRENT_DATE"
_YDAY = "(CURRENT_DATE - 1)"

# How recent a ready_for_disbursement loan must be to count as a live queue
# rather than backlog. 14 days, matched to RapidMoney's own dashboard: at 7
# days we reported 707 against their 737, at 14 we get 738 against 737. The
# figure is an operational convention, not a fact in the data, so it is
# pinned here and matched rather than guessed.
RFD_WINDOW_DAYS = 14
# Past this a loan in a "ready" state is abandoned, not pending.
RFD_STALE_DAYS = 90


def _win(col: str) -> tuple[str, str]:
    """(today, yesterday) predicates for a timestamp column, IST days."""
    return (f"{col} >= {_TODAY}", f"{col} >= {_YDAY} AND {col} < {_TODAY}")


def today_snapshot() -> dict:
    """Every headline card in one round trip."""
    su_t, su_y = _win("u.created_at")
    signups = rpm_one(f"""
        SELECT COUNT(*) FILTER (WHERE {su_t}) AS today,
               COUNT(*) FILTER (WHERE {su_y}) AS yday,
               (SELECT COUNT(*) FROM rapidmoney_users_table) AS all_time
        FROM rapidmoney_users_table u WHERE u.created_at >= {_YDAY}
    """)

    # Profile submitted = a KYC record opened. is_profile_complete is false on
    # every row in the table and profile_completion_percentage tops out at 70,
    # so neither says whether a profile was actually submitted.
    k_t, k_y = _win("k.created_at")
    profiles = rpm_one(f"""
        SELECT COUNT(*) FILTER (WHERE {k_t}) AS today,
               COUNT(*) FILTER (WHERE {k_y}) AS yday
        FROM rapidmoney_kyc_table k WHERE k.created_at >= {_YDAY}
    """)

    f_t, f_y = _win("t.completed_at")
    fees = rpm_one(f"""
        SELECT COUNT(*) FILTER (WHERE {f_t})                               AS today,
               COALESCE(SUM(t.amount) FILTER (WHERE {f_t}), 0)             AS today_amt,
               COUNT(*) FILTER (WHERE {f_y})                               AS yday,
               COALESCE(SUM(t.amount) FILTER (WHERE {f_y}), 0)             AS yday_amt
        FROM rapidmoney_transactions_table t
        WHERE t.transaction_type = 'assessment_fee' AND t.status = 'completed'
          AND t.completed_at IS NOT NULL AND t.completed_at >= {_YDAY}
    """)

    # First-time vs repeat comes from the fee report's own repeat_count.
    #
    # That column is ZERO-BASED: 0 is the borrower's first loan, 1 their
    # second. Reading it as one-based filed everyone on their second loan
    # under first-time and halved the repeat share (129 vs 269 on the day this
    # was found). Verified against RapidMoney's own dashboard, which reports
    # 266 repeat for the same window.
    a_t = "a.date = CURRENT_DATE"
    a_y = "a.date = CURRENT_DATE - 1"
    split = rpm_one(f"""
        SELECT COUNT(*) FILTER (WHERE {a_t} AND COALESCE(a.repeat_count,0) = 0) AS t_first,
               COUNT(*) FILTER (WHERE {a_t} AND a.repeat_count >= 1)             AS t_repeat,
               COALESCE(SUM(a.payable_amount) FILTER (WHERE {a_t} AND COALESCE(a.repeat_count,0) = 0), 0) AS t_first_amt,
               COALESCE(SUM(a.payable_amount) FILTER (WHERE {a_t} AND a.repeat_count >= 1), 0)             AS t_repeat_amt,
               COALESCE(SUM(a.payable_amount) FILTER (WHERE {a_y} AND COALESCE(a.repeat_count,0) = 0), 0) AS y_first_amt,
               COALESCE(SUM(a.payable_amount) FILTER (WHERE {a_y} AND a.repeat_count >= 1), 0)             AS y_repeat_amt
        FROM rapidmoney_assessment_fee_report a
        WHERE a.date >= CURRENT_DATE - 1
    """)

    d_t, d_y = _win("d.disbursed_at")
    disb = rpm_one(f"""
        SELECT COUNT(*) FILTER (WHERE {d_t})                        AS today,
               COALESCE(SUM(d.amount) FILTER (WHERE {d_t}), 0)      AS today_amt,
               COUNT(*) FILTER (WHERE {d_y})                        AS yday,
               COALESCE(SUM(d.amount) FILTER (WHERE {d_y}), 0)      AS yday_amt
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND d.disbursed_at IS NOT NULL AND d.disbursed_at >= {_YDAY}
    """, {"disb": list(DISBURSED_STATES)})

    rep = rpm_one("""
        SELECT COUNT(*) FILTER (WHERE r.payment_date = CURRENT_DATE)                        AS today,
               COALESCE(SUM(r.paid_total) FILTER (WHERE r.payment_date = CURRENT_DATE), 0)  AS today_amt,
               COUNT(*) FILTER (WHERE r.payment_date = CURRENT_DATE - 1)                    AS yday,
               COALESCE(SUM(r.paid_total) FILTER (WHERE r.payment_date = CURRENT_DATE - 1), 0) AS yday_amt
        FROM rapidmoney_repayment_report r WHERE r.payment_date >= CURRENT_DATE - 1
    """)

    # "Ready for disbursement" has to mean money about to go out of the door.
    # The raw queue does not: 1,234 of 2,279 loans in this state are 90+ days
    # old (Rs 1.04 Cr of the Rs 1.84 Cr), abandoned rather than pending.
    # Headlining the lot reads as Rs 1.8 Cr about to disburse when roughly
    # Rs 53 L is actually live.
    #
    # So the headline is the actionable window -- applied in the last 7 days --
    # and the stale tail is returned beside it rather than dropped. A backlog
    # of 1,234 loans frozen in a "ready" state is a finding in its own right,
    # and a dashboard that silently filters it away hides the problem.
    rfd = rpm_one("""
        SELECT COUNT(*) FILTER (WHERE l.application_date >= CURRENT_DATE - %(win)s)   AS queued,
               COALESCE(SUM(d.amount) FILTER (WHERE l.application_date >= CURRENT_DATE - %(win)s), 0) AS queued_amt,
               COUNT(*)                                                          AS all_queued,
               COALESCE(SUM(d.amount), 0)                                        AS all_amt,
               COUNT(*) FILTER (WHERE l.application_date < CURRENT_DATE - %(stale)s)    AS stale,
               COALESCE(SUM(d.amount) FILTER (WHERE l.application_date < CURRENT_DATE - %(stale)s), 0) AS stale_amt
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_disbursement_table d
               ON d.loan_id = l.loan_id AND d.status = 'pending'
        WHERE l.status = 'ready_for_disbursement'
    """, {"win": RFD_WINDOW_DAYS, "stale": RFD_STALE_DAYS})

    t_first, t_repeat = int(split["t_first"] or 0), int(split["t_repeat"] or 0)
    return {
        "signups": {"today": int(signups["today"] or 0), "yesterday": int(signups["yday"] or 0),
                    "all_time": int(signups["all_time"] or 0)},
        "profiles": {"today": int(profiles["today"] or 0), "yesterday": int(profiles["yday"] or 0)},
        "fees": {"today": int(fees["today"] or 0), "today_amount": float(fees["today_amt"] or 0),
                 "yesterday": int(fees["yday"] or 0), "yesterday_amount": float(fees["yday_amt"] or 0)},
        "fees_split": {
            "first": t_first, "repeat": t_repeat,
            "first_amount": float(split["t_first_amt"] or 0),
            "repeat_amount": float(split["t_repeat_amt"] or 0),
            "yesterday_first_amount": float(split["y_first_amt"] or 0),
            "yesterday_repeat_amount": float(split["y_repeat_amt"] or 0),
            "repeat_share_pct": _pct(t_repeat, t_first + t_repeat),
        },
        "disbursals": {"today": int(disb["today"] or 0), "today_amount": float(disb["today_amt"] or 0),
                       "yesterday": int(disb["yday"] or 0), "yesterday_amount": float(disb["yday_amt"] or 0)},
        "repayments": {"today": int(rep["today"] or 0), "today_amount": float(rep["today_amt"] or 0),
                       "yesterday": int(rep["yday"] or 0), "yesterday_amount": float(rep["yday_amt"] or 0)},
        "rfd": {
            # Actionable: applied within 7 days and still ready.
            "queued": int(rfd["queued"] or 0),
            "queued_amount": float(rfd["queued_amt"] or 0),
            # Everything in the state, however old.
            "all_queued": int(rfd["all_queued"] or 0),
            "all_amount": float(rfd["all_amt"] or 0),
            # Frozen 90+ days: not a queue, a backlog worth chasing.
            "stale": int(rfd["stale"] or 0),
            "stale_amount": float(rfd["stale_amt"] or 0),
            "window_days": RFD_WINDOW_DAYS,
        },
    }


def today_breakdown() -> list[dict]:
    """Today by platform AND by money. `web`/`app` are None where the data
    cannot say; `amount` is always populated, because a count of disbursals
    without the rupees behind it answers half the question."""
    f_t, _ = _win("t.completed_at")
    fees = rpm_one(f"""
        SELECT COUNT(*)                                            AS all_n,
               COALESCE(SUM(t.amount), 0)                          AS amount,
               COUNT(*) FILTER (WHERE t.platform = 'web')          AS web,
               COUNT(*) FILTER (WHERE t.platform IN ('mobile','android','ios','app')) AS app
        FROM rapidmoney_transactions_table t
        WHERE t.transaction_type = 'assessment_fee' AND t.status = 'completed'
          AND t.completed_at IS NOT NULL AND {f_t}
    """)
    signups = rpm_one(f"SELECT COUNT(*) AS n FROM rapidmoney_users_table u WHERE u.created_at >= {_TODAY}")
    d_t, _ = _win("d.disbursed_at")
    disb = rpm_one(f"""
        SELECT COUNT(*)                                       AS n,
               COALESCE(SUM(d.amount), 0)                     AS gross,
               COALESCE(SUM(d.net_disbursed_amount), 0)       AS net
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s) AND {d_t}
    """, {"disb": list(DISBURSED_STATES)})
    rep = rpm_one("""
        SELECT COUNT(*) AS n, COALESCE(SUM(r.paid_total), 0) AS amount
        FROM rapidmoney_repayment_report r WHERE r.payment_date = CURRENT_DATE
    """)

    def row(metric, all_n, amount=None, web=None, app=None, note=None, net=None):
        known = (web or 0) + (app or 0) if web is not None else 0
        return {
            "metric": metric, "all": int(all_n or 0),
            "amount": float(amount) if amount is not None else None,
            "net": float(net) if net is not None else None,
            "web": int(web) if web is not None else None,
            "app": int(app) if app is not None else None,
            "app_pct": _pct(app, known) if web is not None and known else None,
            "note": note,
        }

    return [
        # No platform column exists on users, so this cannot be split at all.
        # Reporting 100% web would say the app brings in nobody, which is not
        # something the data supports either way.
        row("Sign Ups", signups["n"], note="platform not recorded on sign-up"),
        row("Fees Paid", fees["all_n"], fees["amount"], fees["web"], fees["app"]),
        row("Disbursals", disb["n"], disb["gross"], net=disb["net"],
            note="platform not recorded on disbursal"),
        row("Repayments", rep["n"], rep["amount"], note="platform not recorded on repayment"),
    ]


def today_hourly() -> list[dict]:
    """Sign-ups per IST hour, today against yesterday."""
    rows = rpm_query(f"""
        SELECT EXTRACT(HOUR FROM u.created_at)::int                  AS hour,
               COUNT(*) FILTER (WHERE u.created_at >= {_TODAY})      AS today,
               COUNT(*) FILTER (WHERE u.created_at >= {_YDAY}
                                  AND u.created_at < {_TODAY})       AS yesterday
        FROM rapidmoney_users_table u
        WHERE u.created_at >= {_YDAY}
        GROUP BY 1 ORDER BY 1
    """, {})
    by_hour = {int(r["hour"]): r for r in rows}
    return [{
        "hour": f"{h:02d}:00",
        "today": int((by_hour.get(h) or {}).get("today") or 0),
        "yesterday": int((by_hour.get(h) or {}).get("yesterday") or 0),
    } for h in range(24)]
