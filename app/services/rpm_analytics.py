"""RapidMoney analytics — written against RapidMoney's own schema.

Not a translation of the QuickMoney queries: RapidMoney has its own tables,
its own status vocabulary and a third lender (Emkay), so the measures are
defined from what this database actually holds.

Definitions, taken from the data rather than assumed:

  * A loan is DISBURSED when its status is active, closed or overdue -- the
    states a loan can only reach after money has moved. `approved`,
    `agreement_signed`, `agreement_generated` and `ready_for_disbursement`
    are pre-disbursal; `rejected` never gets there.
  * A disbursal ROW counts only when status = 'completed'.
  * Dates are naive `timestamp` already in IST, so they are compared to IST
    dates directly -- no AT TIME ZONE conversion (that would shift every
    bucket by 5.5 hours).
"""
from __future__ import annotations

import re

from app.core.rpm_db import rpm_query, rpm_one
from app.services.rpm_channels import channel_predicate

# Loan states that only exist after money has moved.
DISBURSED_STATES = ("active", "closed", "overdue")
# Everything approved but not yet paid out.
PRE_DISBURSAL_STATES = ("approved", "agreement_generated", "agreement_signed",
                        "ready_for_disbursement")

_RANGE = """
    (%(d0)s::date IS NULL OR {col} >= %(d0)s::date)
    AND (%(d1)s::date IS NULL OR {col} < (%(d1)s::date + 1))
"""


def _range(col: str) -> str:
    return _RANGE.format(col=col)


def _params(d0, d1, lender=None, channel=None):
    return {"d0": d0, "d1": d1, "lender": lender, "channel": channel}


_LENDER = "(%(lender)s::text IS NULL OR l.lender_name = %(lender)s)"


def overview(d0=None, d1=None, lender=None, channel=None) -> dict:
    """Headline funnel: applications -> approved -> disbursed, with money."""
    row = rpm_one(f"""
        SELECT COUNT(*)                                                      AS applications,
               COUNT(DISTINCT l.customer_id)                                 AS customers,
               COUNT(*) FILTER (WHERE l.status = ANY(%(disb)s))              AS disbursed,
               COUNT(*) FILTER (WHERE l.status = 'rejected')                 AS rejected,
               COUNT(*) FILTER (WHERE l.status = ANY(%(pre)s))               AS in_pipeline,
               -- submitted_at / approved_at are set on EVERY row, rejected ones
               -- included, so they are sync timestamps and say nothing about
               -- state. Approval is derived from status: this table begins at
               -- the lender stage, so a loan is either rejected or approved.
               COUNT(*) FILTER (WHERE l.status <> 'rejected')                 AS approved,
               COALESCE(SUM(l.total_repaid), 0)                              AS repaid_amount,
               COALESCE(SUM(l.outstanding_amount)
                        FILTER (WHERE l.status IN ('active','overdue')), 0)  AS outstanding
        FROM rapidmoney_loans_table l
        WHERE {_range('l.application_date')} AND {_LENDER}
          AND {channel_predicate('l.application_id')}
    """, {**_params(d0, d1, lender, channel), "disb": list(DISBURSED_STATES), "pre": list(PRE_DISBURSAL_STATES)})

    money = rpm_one(f"""
        SELECT COUNT(*)                                   AS disbursals,
               COALESCE(SUM(d.amount), 0)                 AS gross,
               COALESCE(SUM(d.net_disbursed_amount), 0)   AS net,
               COUNT(DISTINCT l.customer_id)              AS borrowers
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND {_range('d.disbursed_at')} AND {_LENDER}
          AND {channel_predicate('l.application_id')}
    """, {**_params(d0, d1, lender, channel), "disb": list(DISBURSED_STATES)})

    # Sign-ups are registrations, a far larger population than applications:
    # over any 30 days roughly 258k people sign up and 36k reach a lender. They
    # are the true top of the funnel, so the disbursal rate that matters to the
    # business is measured from here, not from applications.
    #
    # A user carries no lender -- nobody is "a FINTREE customer" until they
    # apply -- so this count answers to the dates only and ignores the lender
    # filter. The response says so via signups_all_lenders, and the card must
    # label it, otherwise a lender-filtered page silently shows a global number.
    signups = int((rpm_one(f"""
        SELECT COUNT(*) AS n FROM rapidmoney_users_table u
        WHERE {_range('u.created_at')}
    """, _params(d0, d1)) or {}).get("n") or 0)

    apps = int(row.get("applications") or 0)
    disb = int(money.get("disbursals") or 0)
    gross = float(money.get("gross") or 0)
    return {
        "signups": signups,
        "signups_all_lenders": True,
        "applications": apps,
        "customers": int(row.get("customers") or 0),
        "approved": int(row.get("approved") or 0),
        "rejected": int(row.get("rejected") or 0),
        "in_pipeline": int(row.get("in_pipeline") or 0),
        "disbursed": disb,
        "borrowers": int(money.get("borrowers") or 0),
        "gross_amount": gross,
        "net_amount": float(money.get("net") or 0),
        "avg_ticket": round(gross / disb) if disb else 0,
        "repaid_amount": float(row.get("repaid_amount") or 0),
        "outstanding": float(row.get("outstanding") or 0),
        "approval_pct": _pct(row.get("approved"), apps),
        "rejection_pct": _pct(row.get("rejected"), apps),
        "disbursal_pct": _pct(disb, apps),
        # From the top of the funnel, not from applications. Expect ~10%, an
        # order of magnitude below disbursal_pct -- they answer different
        # questions and must never be shown as one number.
        "signup_to_disbursal_pct": _pct(disb, signups),
        "application_rate_pct": _pct(apps, signups),
    }


def _pct(n, d):
    n, d = float(n or 0), float(d or 0)
    return round(100.0 * n / d, 2) if d else None


def status_breakdown(d0=None, d1=None, lender=None, channel=None) -> list[dict]:
    """Every loan state with its share, applications and distinct customers."""
    rows = rpm_query(f"""
        SELECT l.status,
               COUNT(*)                      AS applications,
               COUNT(DISTINCT l.customer_id) AS customers
        FROM rapidmoney_loans_table l
        WHERE {_range('l.application_date')} AND {_LENDER}
          AND {channel_predicate('l.application_id')}
        GROUP BY 1 ORDER BY 2 DESC
    """, _params(d0, d1, lender, channel))
    total = sum(int(r["applications"]) for r in rows) or 0
    return [{"status": r["status"] or "unknown",
             "applications": int(r["applications"]),
             "customers": int(r["customers"]),
             "pct": _pct(r["applications"], total)} for r in rows]


def lender_performance(d0=None, d1=None, channel=None) -> list[dict]:
    """One row per lender: volume, approvals, rejections, money, conversion."""
    rows = rpm_query(f"""
        SELECT COALESCE(l.lender_name, 'Not assigned')                  AS lender,
               COUNT(*)                                                 AS applications,
               COUNT(*) FILTER (WHERE l.status = ANY(%(disb)s))         AS disbursed,
               COUNT(*) FILTER (WHERE l.status = 'rejected')            AS rejected,
               COUNT(DISTINCT l.customer_id)                            AS customers,
               COALESCE(SUM(l.total_repaid), 0)                         AS repaid,
               COALESCE(SUM(l.outstanding_amount)
                        FILTER (WHERE l.status IN ('active','overdue')), 0) AS outstanding
        FROM rapidmoney_loans_table l
        WHERE {_range('l.application_date')}
          AND {channel_predicate('l.application_id')}
        GROUP BY 1 ORDER BY 2 DESC
    """, {**_params(d0, d1, None, channel), "disb": list(DISBURSED_STATES)})
    out = []
    for r in rows:
        apps = int(r["applications"])
        out.append({"lender": r["lender"], "applications": apps,
                    "disbursed": int(r["disbursed"]), "rejected": int(r["rejected"]),
                    "customers": int(r["customers"]),
                    "repaid": float(r["repaid"]), "outstanding": float(r["outstanding"]),
                    "disbursal_pct": _pct(r["disbursed"], apps),
                    "rejection_pct": _pct(r["rejected"], apps)})
    return out


def daily_trend(d0=None, d1=None, lender=None, channel=None) -> list[dict]:
    """Applications and disbursals per IST day, on their own event dates."""
    return [{"day": str(r["day"]), "applications": int(r["applications"]),
             "disbursals": int(r["disbursals"]), "amount": float(r["amount"])}
            for r in rpm_query(f"""
        WITH a AS (
            SELECT l.application_date::date AS day, COUNT(*) AS applications
            FROM rapidmoney_loans_table l
            WHERE l.application_date IS NOT NULL AND {_range('l.application_date')} AND {_LENDER}
              AND {channel_predicate('l.application_id')}
            GROUP BY 1
        ), d AS (
            SELECT d.disbursed_at::date AS day, COUNT(*) AS disbursals,
                   COALESCE(SUM(d.amount), 0) AS amount
            FROM rapidmoney_loan_disbursement_table d
            JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
            WHERE d.status = 'completed' AND d.disbursed_at IS NOT NULL
              AND {_range('d.disbursed_at')} AND {_LENDER}
              AND {channel_predicate('l.application_id')}
            GROUP BY 1
        )
        SELECT COALESCE(a.day, d.day)             AS day,
               COALESCE(a.applications, 0)        AS applications,
               COALESCE(d.disbursals, 0)          AS disbursals,
               COALESCE(d.amount, 0)              AS amount
        FROM a FULL OUTER JOIN d ON d.day = a.day
        ORDER BY 1
    """, _params(d0, d1, lender, channel))]


def lenders() -> list[str]:
    """Lender names present in the data, for the filter."""
    return [r["lender_name"] for r in rpm_query(
        "SELECT DISTINCT lender_name FROM rapidmoney_loans_table "
        "WHERE lender_name IS NOT NULL ORDER BY 1")]


def data_span() -> dict:
    """Earliest and latest application, so the UI can bound its date pickers."""
    return rpm_one("""
        SELECT MIN(application_date)::date AS first_application,
               MAX(application_date)::date AS last_application
        FROM rapidmoney_loans_table WHERE application_date IS NOT NULL""")


# ── KYC / verification funnel ───────────────────────────────────────────────
# rapidmoney_kyc_table is one row per KYC attempt and carries the whole
# verification chain, so the funnel is read from the flags themselves rather
# than inferred from a status string.

_KYC_LENDER = "(%(lender)s::text IS NULL OR k.lender_name = %(lender)s)"


def kyc_funnel(d0=None, d1=None, lender=None) -> dict:
    """Verification stages, with each stage's share of KYC records started."""
    r = rpm_one(f"""
        SELECT COUNT(*)                                             AS started,
               COUNT(*) FILTER (WHERE k.credit_check_completed)     AS credit_checked,
               COUNT(*) FILTER (WHERE k.selfie_uploaded)            AS selfie_uploaded,
               COUNT(*) FILTER (WHERE k.face_match_verified)        AS face_matched,
               COUNT(*) FILTER (WHERE k.assessment_fee_confirmed)   AS af_confirmed,
               COUNT(*) FILTER (WHERE k.processing_fee_paid)        AS pf_paid,
               COUNT(*) FILTER (WHERE k.lender_approval_status IN ('approved','approved_by_lender'))
                                                                    AS lender_approved,
               COUNT(*) FILTER (WHERE k.lender_approval_status LIKE 'rejected%%')
                                                                    AS lender_rejected,
               COUNT(DISTINCT k.user_id)                            AS users,
               AVG(k.face_match_confidence) FILTER (WHERE k.face_match_verified)
                                                                    AS avg_face_confidence
        FROM rapidmoney_kyc_table k
        WHERE {_range('k.created_at')} AND {_KYC_LENDER}
    """, _params(d0, d1, lender))

    started = int(r.get("started") or 0)
    stages = [
        ("KYC started", started),
        ("Credit checked", int(r.get("credit_checked") or 0)),
        ("Selfie uploaded", int(r.get("selfie_uploaded") or 0)),
        ("Face matched", int(r.get("face_matched") or 0)),
        ("Assessment fee paid", int(r.get("af_confirmed") or 0)),
        ("Lender approved", int(r.get("lender_approved") or 0)),
    ]
    # Each stage is reported on its own flag, NOT as a subset of the one above:
    # the chain is not strictly ordered here (a credit check can complete before
    # a selfie), so presenting it as a cumulative funnel would invent an order
    # the data does not have. `pct` is the share of KYC records started.
    return {
        "started": started,
        "users": int(r.get("users") or 0),
        "lender_rejected": int(r.get("lender_rejected") or 0),
        "pf_paid": int(r.get("pf_paid") or 0),
        "avg_face_confidence": round(float(r["avg_face_confidence"]), 2)
                               if r.get("avg_face_confidence") is not None else None,
        "stages": [{"stage": n, "n": v, "pct": _pct(v, started)} for n, v in stages],
    }


# ── Rejections ──────────────────────────────────────────────────────────────
# Two different things are called a rejection here and they are kept apart:
#   * the LOAN was rejected (rapidmoney_loans_table.status = 'rejected');
#   * the KYC attempt was refused, either internally ('rejected') or by the
#     lender ('rejected_by_lender').
# A lender that refuses at KYC never produces a rejected loan row, so adding
# the two together would double-count the funnel.

def rejection_overview(d0=None, d1=None, lender=None) -> dict:
    loans = rpm_one(f"""
        SELECT COUNT(*)                                        AS applications,
               COUNT(*) FILTER (WHERE l.status = 'rejected')   AS rejected
        FROM rapidmoney_loans_table l
        WHERE {_range('l.application_date')} AND {_LENDER}
    """, _params(d0, d1, lender))

    kyc = rpm_one(f"""
        SELECT COUNT(*) FILTER (WHERE k.lender_approval_status = 'rejected')          AS internal,
               COUNT(*) FILTER (WHERE k.lender_approval_status = 'rejected_by_lender') AS by_lender,
               COUNT(*) FILTER (WHERE k.lender_approval_status IN ('approved','approved_by_lender'))
                                                                                       AS approved
        FROM rapidmoney_kyc_table k
        WHERE {_range('k.created_at')} AND {_KYC_LENDER}
    """, _params(d0, d1, lender))

    apps = int(loans.get("applications") or 0)
    internal = int(kyc.get("internal") or 0)
    by_lender = int(kyc.get("by_lender") or 0)
    decided = internal + by_lender + int(kyc.get("approved") or 0)
    return {
        "applications": apps,
        "loans_rejected": int(loans.get("rejected") or 0),
        "loan_rejection_pct": _pct(loans.get("rejected"), apps),
        "kyc_rejected_internal": internal,
        "kyc_rejected_by_lender": by_lender,
        "kyc_decided": decided,
        "kyc_rejection_pct": _pct(internal + by_lender, decided),
    }


def rejection_reasons(d0=None, d1=None, lender=None, top: int = 10) -> list[dict]:
    """Why the lender refused, from the sync error the integration recorded.

    Errors carry the lender's raw payload, so they are grouped by the first 60
    characters -- enough to separate 'Approve API error: 400' from a 503 or a
    lead-creation failure without exploding into one row per response body.
    """
    rows = rpm_query(f"""
        SELECT LEFT(COALESCE(NULLIF(TRIM(k.lender_sync_error), ''), '(no reason recorded)'), 60) AS reason,
               COUNT(*) AS n
        FROM rapidmoney_kyc_table k
        WHERE k.lender_approval_status LIKE 'rejected%%'
          AND {_range('k.created_at')} AND {_KYC_LENDER}
        GROUP BY 1 ORDER BY 2 DESC LIMIT %(top)s
    """, {**_params(d0, d1, lender), "top": top})
    total = sum(int(r["n"]) for r in rows) or 0
    return [{"reason": r["reason"], "n": int(r["n"]), "pct": _pct(r["n"], total)} for r in rows]


def rejection_by_lender(d0=None, d1=None) -> list[dict]:
    """Loan rejections per lender, beside their KYC refusals."""
    return [{"lender": r["lender"], "applications": int(r["applications"]),
             "loans_rejected": int(r["loans_rejected"]),
             "loan_rejection_pct": _pct(r["loans_rejected"], r["applications"])}
            for r in rpm_query(f"""
        SELECT COALESCE(l.lender_name, 'Not assigned')            AS lender,
               COUNT(*)                                           AS applications,
               COUNT(*) FILTER (WHERE l.status = 'rejected')      AS loans_rejected
        FROM rapidmoney_loans_table l
        WHERE {_range('l.application_date')}
        GROUP BY 1 HAVING COUNT(*) > 0 ORDER BY 2 DESC
    """, _params(d0, d1))]


def rejection_trend(d0=None, d1=None, lender=None) -> list[dict]:
    """Applications and rejections per IST day, with the rate."""
    return [{"day": str(r["day"]), "applications": int(r["applications"]),
             "rejected": int(r["rejected"]), "pct": _pct(r["rejected"], r["applications"])}
            for r in rpm_query(f"""
        SELECT l.application_date::date                      AS day,
               COUNT(*)                                      AS applications,
               COUNT(*) FILTER (WHERE l.status = 'rejected') AS rejected
        FROM rapidmoney_loans_table l
        WHERE l.application_date IS NOT NULL
          AND {_range('l.application_date')} AND {_LENDER}
        GROUP BY 1 ORDER BY 1
    """, _params(d0, d1, lender))]


# ── Source and campaign attribution ─────────────────────────────────────────
# Where the attribution actually lives, after checking the obvious candidates:
#
#   * rapidmoney_loan_applications_table.source is 'PMI' on every row;
#   * rapidmoney_workflows_table.source is 'mobile_app' on every row -- a
#     platform, not a lead source.
#
# The UTM is on the workflow, and the workflow joins to the loan on
# APPLICATION_ID -- the real key. workflows.loan_id is NULL throughout, which
# is what made this look impossible at first; application_id is populated on
# every loan and unique per workflow, and it matched 14,057 of 14,057
# December disbursals when checked.
#
# This replaces an earlier customer-level chain (workflow -> user -> customer
# -> loans, keeping only loans applied for after the visitor arrived). That
# heuristic landed within ~1% of these numbers, but it had to guess: it fanned
# out across every loan a customer ever took and then filtered by date. The
# key needs no guess, and a workflow with no application_id correctly
# contributes no loan -- it never became an application.
#
# The date filter is on the UTM row, i.e. when the visitor was acquired, which
# is the basis a source report wants: "of the people this source brought in
# during the period, how many went on to borrow". A loan counts against the
# source whatever month it was taken, so recent periods keep maturing.

_ATTRIB_FROM = """
        FROM rapidmoney_workflow_utm u
        JOIN rapidmoney_workflows_table w  ON w.workflow_id = u.workflow_id
        LEFT JOIN rapidmoney_loans_table l ON l.application_id = w.application_id
        LEFT JOIN rapidmoney_loan_disbursement_table d
               ON d.loan_id = l.loan_id AND d.status = 'completed'
"""


def _attribution(dim_sql: str, label: str, d0, d1, limit: int) -> list[dict]:
    rows = rpm_query(f"""
        SELECT {dim_sql}                                              AS dim,
               COUNT(DISTINCT w.user_id)                              AS users,
               COUNT(DISTINCT l.loan_id)                              AS applications,
               COUNT(DISTINCT l.loan_id) FILTER (WHERE l.status = ANY(%(disb)s))
                                                                      AS disbursed,
               COUNT(DISTINCT l.loan_id) FILTER (WHERE l.status = 'rejected')
                                                                      AS rejected,
               COALESCE(SUM(d.amount), 0)                             AS amount
        {_ATTRIB_FROM}
        WHERE {_range('u.created_at')}
        GROUP BY 1 ORDER BY 2 DESC LIMIT %(limit)s
    """, {**_params(d0, d1), "disb": list(DISBURSED_STATES), "limit": limit})
    out = []
    for r in rows:
        users = int(r["users"])
        apps = int(r["applications"])
        disb = int(r["disbursed"])
        amount = float(r["amount"])
        out.append({
            label: r["dim"],
            "users": users,
            "applications": apps,
            "disbursed": disb,
            "rejected": int(r["rejected"]),
            "amount": amount,
            # Two different conversions, because they answer different
            # questions: how good is the traffic, and how well does it close.
            "user_to_application_pct": _pct(apps, users),
            "application_to_disbursal_pct": _pct(disb, apps),
            "user_to_disbursal_pct": _pct(disb, users),
            "avg_ticket": round(amount / disb) if disb else 0,
        })
    return out


def source_performance(d0=None, d1=None, limit: int = 25) -> list[dict]:
    """Per utm_source: traffic in, applications, disbursals and money out."""
    return _attribution("COALESCE(NULLIF(TRIM(u.utm_source), ''), '(none)')",
                        "source", d0, d1, limit)


def campaign_performance(d0=None, d1=None, limit: int = 25) -> list[dict]:
    """Per utm_campaign. Campaigns are noisier than sources -- many carry a
    date or an id -- so this is capped and ordered by traffic."""
    return _attribution("COALESCE(NULLIF(TRIM(u.utm_campaign), ''), '(none)')",
                        "campaign", d0, d1, limit)


def medium_performance(d0=None, d1=None, limit: int = 15) -> list[dict]:
    """Per utm_medium: the channel type behind the source."""
    return _attribution("COALESCE(NULLIF(TRIM(u.utm_medium), ''), '(none)')",
                        "medium", d0, d1, limit)


def attribution_totals(d0=None, d1=None) -> dict:
    """Totals for the period, so the page can show coverage honestly: how much
    of the traffic carries a usable source at all."""
    r = rpm_one(f"""
        SELECT COUNT(DISTINCT w.user_id)                                        AS users,
               COUNT(DISTINCT w.user_id) FILTER (
                   WHERE NULLIF(TRIM(u.utm_source), '') IS NOT NULL
                     AND TRIM(u.utm_source) <> 'N/A')                           AS users_attributed,
               COUNT(DISTINCT NULLIF(TRIM(u.utm_source), ''))                   AS sources,
               COUNT(DISTINCT NULLIF(TRIM(u.utm_campaign), ''))                 AS campaigns
        FROM rapidmoney_workflow_utm u
        JOIN rapidmoney_workflows_table w ON w.workflow_id = u.workflow_id
        WHERE {_range('u.created_at')}
    """, _params(d0, d1))
    users = int(r.get("users") or 0)
    attributed = int(r.get("users_attributed") or 0)
    return {"users": users, "users_attributed": attributed,
            "attribution_pct": _pct(attributed, users),
            "sources": int(r.get("sources") or 0),
            "campaigns": int(r.get("campaigns") or 0)}


# ── Repayments ──────────────────────────────────────────────────────────────
# Two sources, because neither alone is the whole picture:
#
#   * rapidmoney_repayment_report  -- what was actually collected. It carries
#     emi_date beside payment_date, which is the only place the ON-TIME
#     question can be answered. It covers settled loans (112k Paid, 1k
#     Partial) and does NOT include the overdue book.
#   * rapidmoney_loans_table       -- the book as it stands: 14.6k active,
#     19.0k overdue carrying Rs 17.2 Cr, and their due dates for ageing.
#
# Collections are dated on payment_date (when money arrived), the book is as
# of now. Mixing them into one "repayment rate" would compare a flow with a
# stock, so they are reported side by side instead.

_REPORT_LENDER = "(%(lender)s::text IS NULL OR r.lender_name = %(lender)s)"


def repayment_overview(d0=None, d1=None, lender=None) -> dict:
    collected = rpm_one(f"""
        SELECT COUNT(*)                                        AS emis_paid,
               COALESCE(SUM(r.paid_total), 0)                  AS collected,
               COALESCE(SUM(r.principal_amount), 0)            AS principal,
               COALESCE(SUM(r.interest_amount), 0)             AS interest,
               COALESCE(SUM(r.charges_collected), 0)           AS charges,
               COUNT(*) FILTER (WHERE r.payment_date <= r.emi_date)  AS on_time,
               COUNT(*) FILTER (WHERE r.payment_date >  r.emi_date)  AS late,
               COALESCE(AVG(r.payment_date - r.emi_date), 0)   AS avg_days_late
        FROM rapidmoney_repayment_report r
        WHERE r.payment_date IS NOT NULL AND {_range('r.payment_date')} AND {_REPORT_LENDER}
    """, _params(d0, d1, lender))

    # The book is a position, not a flow: always "as of now", never date-filtered.
    book = rpm_one(f"""
        SELECT COUNT(*) FILTER (WHERE l.status = 'active')                      AS active,
               COUNT(*) FILTER (WHERE l.status = 'overdue')                     AS overdue,
               COUNT(*) FILTER (WHERE l.status = 'closed')                      AS closed,
               COALESCE(SUM(l.outstanding_amount) FILTER (WHERE l.status = 'active'), 0)  AS active_amount,
               COALESCE(SUM(l.outstanding_amount) FILTER (WHERE l.status = 'overdue'), 0) AS overdue_amount,
               COALESCE(AVG(CURRENT_DATE - l.due_date::date)
                        FILTER (WHERE l.status = 'overdue'), 0)                 AS avg_dpd
        FROM rapidmoney_loans_table l
        WHERE l.status IN ('active','overdue','closed') AND {_LENDER}
    """, {"lender": lender})

    paid = int(collected.get("emis_paid") or 0)
    on_time = int(collected.get("on_time") or 0)
    active_amt = float(book.get("active_amount") or 0)
    overdue_amt = float(book.get("overdue_amount") or 0)
    return {
        "emis_paid": paid,
        "collected": float(collected.get("collected") or 0),
        "principal": float(collected.get("principal") or 0),
        "interest": float(collected.get("interest") or 0),
        "charges": float(collected.get("charges") or 0),
        "on_time": on_time,
        "late": int(collected.get("late") or 0),
        "on_time_pct": _pct(on_time, paid),
        "avg_days_late": round(float(collected.get("avg_days_late") or 0), 1),
        "active": int(book.get("active") or 0),
        "overdue": int(book.get("overdue") or 0),
        "closed": int(book.get("closed") or 0),
        "active_amount": active_amt,
        "overdue_amount": overdue_amt,
        "book_outstanding": active_amt + overdue_amt,
        # Of the book still owing, how much is already past due.
        "overdue_share_pct": _pct(overdue_amt, active_amt + overdue_amt),
        "avg_dpd": round(float(book.get("avg_dpd") or 0)),
    }


# Ageing buckets for the overdue book. Boundaries follow the usual lending
# cut-offs (30 / 60 / 90 days), where 90+ is the provisioning concern.
_DPD_BUCKETS = [(0, 30, "1-30 days"), (30, 60, "31-60 days"),
                (60, 90, "61-90 days"), (90, None, "90+ days")]


def repayment_ageing(lender=None) -> list[dict]:
    """The overdue book by days past due. As of now, never date-filtered."""
    rows = rpm_query(f"""
        SELECT CASE
                 WHEN CURRENT_DATE - l.due_date::date <= 30 THEN '1-30 days'
                 WHEN CURRENT_DATE - l.due_date::date <= 60 THEN '31-60 days'
                 WHEN CURRENT_DATE - l.due_date::date <= 90 THEN '61-90 days'
                 ELSE '90+ days'
               END                                             AS bucket,
               COUNT(*)                                        AS loans,
               COALESCE(SUM(l.outstanding_amount), 0)          AS amount
        FROM rapidmoney_loans_table l
        WHERE l.status = 'overdue' AND l.due_date IS NOT NULL AND {_LENDER}
        GROUP BY 1
    """, {"lender": lender})
    by = {r["bucket"]: r for r in rows}
    total_amt = sum(float(r["amount"]) for r in rows) or 0
    return [{"bucket": label,
             "loans": int(by[label]["loans"]) if label in by else 0,
             "amount": float(by[label]["amount"]) if label in by else 0.0,
             "pct": _pct(float(by[label]["amount"]) if label in by else 0, total_amt)}
            for _, _, label in _DPD_BUCKETS]


def repayment_trend(d0=None, d1=None, lender=None) -> list[dict]:
    """Collections per IST day, split on-time vs late against the EMI date."""
    return [{"day": str(r["day"]), "emis": int(r["emis"]), "amount": float(r["amount"]),
             "on_time": int(r["on_time"]), "late": int(r["late"]),
             "on_time_pct": _pct(r["on_time"], r["emis"])}
            for r in rpm_query(f"""
        SELECT r.payment_date                                        AS day,
               COUNT(*)                                              AS emis,
               COALESCE(SUM(r.paid_total), 0)                        AS amount,
               COUNT(*) FILTER (WHERE r.payment_date <= r.emi_date)  AS on_time,
               COUNT(*) FILTER (WHERE r.payment_date >  r.emi_date)  AS late
        FROM rapidmoney_repayment_report r
        WHERE r.payment_date IS NOT NULL AND {_range('r.payment_date')} AND {_REPORT_LENDER}
        GROUP BY 1 ORDER BY 1
    """, _params(d0, d1, lender))]


def repayment_by_lender(d0=None, d1=None) -> list[dict]:
    """Collections and book health per lender."""
    return [{"lender": r["lender"], "emis_paid": int(r["emis_paid"]),
             "collected": float(r["collected"]), "on_time": int(r["on_time"]),
             "on_time_pct": _pct(r["on_time"], r["emis_paid"]),
             "avg_days_late": round(float(r["avg_days_late"] or 0), 1)}
            for r in rpm_query(f"""
        SELECT COALESCE(r.lender_name, 'Not assigned')               AS lender,
               COUNT(*)                                              AS emis_paid,
               COALESCE(SUM(r.paid_total), 0)                        AS collected,
               COUNT(*) FILTER (WHERE r.payment_date <= r.emi_date)  AS on_time,
               COALESCE(AVG(r.payment_date - r.emi_date), 0)         AS avg_days_late
        FROM rapidmoney_repayment_report r
        WHERE r.payment_date IS NOT NULL AND {_range('r.payment_date')}
        GROUP BY 1 ORDER BY 2 DESC
    """, _params(d0, d1))]


def repayment_modes(d0=None, d1=None) -> list[dict]:
    """How borrowers actually pay: method and gateway, completed repayments."""
    rows = rpm_query(f"""
        SELECT COALESCE(NULLIF(TRIM(t.payment_method), ''), '(not recorded)')  AS method,
               COALESCE(NULLIF(TRIM(t.payment_gateway), ''), '(not recorded)') AS gateway,
               COUNT(*)                                                        AS txns,
               COALESCE(SUM(t.amount), 0)                                      AS amount
        FROM rapidmoney_transactions_table t
        WHERE t.transaction_type = 'loan_repayment' AND t.status = 'completed'
          AND {_range('t.completed_at')}
        GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 15
    """, _params(d0, d1))
    total = sum(int(r["txns"]) for r in rows) or 0
    return [{"method": r["method"], "gateway": r["gateway"], "txns": int(r["txns"]),
             "amount": float(r["amount"]), "pct": _pct(r["txns"], total)} for r in rows]


# ── Lender analytics ────────────────────────────────────────────────────────
# A lender is judged on three different things, and they live in three tables,
# so the scorecard assembles rather than joins: joining loans to KYC to the
# repayment report would multiply rows and quietly inflate every count.
#
#   loans           what they were sent and what they funded
#   kyc             how well their integration behaves
#   repayment_report  how the book they funded actually pays

def lender_scorecard(d0=None, d1=None) -> list[dict]:
    """One row per lender: funnel, money, integration health, collections."""
    loans = {r["lender"]: r for r in rpm_query(f"""
        SELECT COALESCE(l.lender_name, 'Not assigned')                     AS lender,
               COUNT(*)                                                    AS applications,
               COUNT(DISTINCT l.customer_id)                               AS customers,
               COUNT(*) FILTER (WHERE l.status = ANY(%(disb)s))            AS disbursed,
               COUNT(*) FILTER (WHERE l.status = 'rejected')               AS rejected,
               COUNT(*) FILTER (WHERE l.status = ANY(%(pre)s))             AS in_pipeline,
               COUNT(*) FILTER (WHERE l.status = 'overdue')                AS overdue,
               COALESCE(SUM(l.outstanding_amount)
                        FILTER (WHERE l.status IN ('active','overdue')), 0) AS outstanding
        FROM rapidmoney_loans_table l
        WHERE {_range('l.application_date')}
        GROUP BY 1
    """, {**_params(d0, d1), "disb": list(DISBURSED_STATES), "pre": list(PRE_DISBURSAL_STATES)})}

    money = {r["lender"]: r for r in rpm_query(f"""
        SELECT COALESCE(l.lender_name, 'Not assigned')  AS lender,
               COUNT(*)                                 AS disbursals,
               COALESCE(SUM(d.amount), 0)               AS gross
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND {_range('d.disbursed_at')}
        GROUP BY 1
    """, {**_params(d0, d1), "disb": list(DISBURSED_STATES)})}

    kyc = {r["lender"]: r for r in rpm_query(f"""
        SELECT COALESCE(k.lender_name, 'Not assigned')                       AS lender,
               COUNT(*)                                                      AS kyc_sent,
               COUNT(*) FILTER (WHERE k.lender_approval_status
                                IN ('approved','approved_by_lender'))        AS kyc_approved,
               COUNT(*) FILTER (WHERE NULLIF(TRIM(k.lender_sync_error),'') IS NOT NULL)
                                                                             AS sync_errors
        FROM rapidmoney_kyc_table k
        WHERE {_range('k.created_at')}
        GROUP BY 1
    """, _params(d0, d1))}

    coll = {r["lender"]: r for r in rpm_query(f"""
        SELECT COALESCE(r.lender_name, 'Not assigned')               AS lender,
               COUNT(*)                                              AS emis_paid,
               COALESCE(SUM(r.paid_total), 0)                        AS collected,
               COUNT(*) FILTER (WHERE r.payment_date <= r.emi_date)  AS on_time
        FROM rapidmoney_repayment_report r
        WHERE r.payment_date IS NOT NULL AND {_range('r.payment_date')}
        GROUP BY 1
    """, _params(d0, d1))}

    out = []
    for name in sorted(set(loans) | set(kyc) | set(coll),
                       key=lambda n: -int((loans.get(n) or {}).get("applications") or 0)):
        L, M = loans.get(name, {}), money.get(name, {})
        K, C = kyc.get(name, {}), coll.get(name, {})
        apps = int(L.get("applications") or 0)
        disb = int(L.get("disbursed") or 0)
        gross = float(M.get("gross") or 0)
        sent = int(K.get("kyc_sent") or 0)
        emis = int(C.get("emis_paid") or 0)
        out.append({
            "lender": name,
            "applications": apps,
            "customers": int(L.get("customers") or 0),
            "disbursed": disb,
            "rejected": int(L.get("rejected") or 0),
            "in_pipeline": int(L.get("in_pipeline") or 0),
            "overdue": int(L.get("overdue") or 0),
            "outstanding": float(L.get("outstanding") or 0),
            "disbursals": int(M.get("disbursals") or 0),
            "gross_amount": gross,
            "avg_ticket": round(gross / int(M.get("disbursals") or 0))
                          if int(M.get("disbursals") or 0) else 0,
            "disbursal_pct": _pct(disb, apps),
            "rejection_pct": _pct(L.get("rejected"), apps),
            "overdue_pct": _pct(L.get("overdue"), disb),
            "kyc_sent": sent,
            "kyc_approved": int(K.get("kyc_approved") or 0),
            "kyc_approval_pct": _pct(K.get("kyc_approved"), sent),
            # How often their API refused or failed outright. A high rate is an
            # integration problem, not a credit decision.
            "sync_errors": int(K.get("sync_errors") or 0),
            "sync_error_pct": _pct(K.get("sync_errors"), sent),
            "emis_paid": emis,
            "collected": float(C.get("collected") or 0),
            "on_time_pct": _pct(C.get("on_time"), emis),
        })
    return out


def lender_trend(d0=None, d1=None) -> list[dict]:
    """Disbursals per lender per IST day, shaped wide for a stacked chart."""
    rows = rpm_query(f"""
        SELECT d.disbursed_at::date                    AS day,
               COALESCE(l.lender_name, 'Not assigned') AS lender,
               COUNT(*)                                AS disbursals,
               COALESCE(SUM(d.amount), 0)              AS amount
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND d.disbursed_at IS NOT NULL
          AND l.status = ANY(%(disb)s) AND {_range('d.disbursed_at')}
        GROUP BY 1, 2 ORDER BY 1
    """, {**_params(d0, d1), "disb": list(DISBURSED_STATES)})
    days: dict = {}
    for r in rows:
        day = str(r["day"])
        days.setdefault(day, {"day": day})[r["lender"]] = int(r["disbursals"])
    return list(days.values())


# ── Executive overview ──────────────────────────────────────────────────────
# The other pages answer "what is happening". This one answers "is it better
# or worse than it was", which needs a comparison period -- so every headline
# is computed twice, over the selected window and over the window of equal
# length immediately before it, and reported with the movement between them.
#
# Rates are compared in PERCENTAGE POINTS, not as a percentage of a
# percentage: an approval rate going 80% -> 84% moved 4 points, not 5%.

from datetime import date as _date, timedelta as _timedelta


def _previous_window(d0: str, d1: str) -> tuple[str, str]:
    """The window of equal length ending the day before d0."""
    a, b = _date.fromisoformat(d0), _date.fromisoformat(d1)
    span = (b - a).days + 1
    prev_end = a - _timedelta(days=1)
    return (prev_end - _timedelta(days=span - 1)).isoformat(), prev_end.isoformat()


def _period_metrics(d0, d1, lender=None) -> dict:
    """The headline numbers for one window. Flows only -- no book position,
    which is always 'now' and cannot be compared across windows."""
    loans = rpm_one(f"""
        SELECT COUNT(*)                                              AS applications,
               COUNT(DISTINCT l.customer_id)                         AS customers,
               COUNT(*) FILTER (WHERE l.status <> 'rejected')        AS approved,
               COUNT(*) FILTER (WHERE l.status = 'rejected')         AS rejected
        FROM rapidmoney_loans_table l
        WHERE {_range('l.application_date')} AND {_LENDER}
    """, _params(d0, d1, lender))

    money = rpm_one(f"""
        SELECT COUNT(*)                               AS disbursals,
               COALESCE(SUM(d.amount), 0)             AS gross,
               COUNT(DISTINCT l.customer_id)          AS borrowers
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND {_range('d.disbursed_at')} AND {_LENDER}
    """, {**_params(d0, d1, lender), "disb": list(DISBURSED_STATES)})

    coll = rpm_one(f"""
        SELECT COUNT(*)                                              AS emis_paid,
               COALESCE(SUM(r.paid_total), 0)                        AS collected,
               COUNT(*) FILTER (WHERE r.payment_date <= r.emi_date)  AS on_time
        FROM rapidmoney_repayment_report r
        WHERE r.payment_date IS NOT NULL AND {_range('r.payment_date')} AND {_REPORT_LENDER}
    """, _params(d0, d1, lender))

    kyc = rpm_one(f"""
        SELECT COUNT(*) AS kyc_started,
               COUNT(*) FILTER (WHERE k.lender_approval_status
                                IN ('approved','approved_by_lender')) AS kyc_approved
        FROM rapidmoney_kyc_table k
        WHERE {_range('k.created_at')} AND {_KYC_LENDER}
    """, _params(d0, d1, lender))

    apps = int(loans.get("applications") or 0)
    disb = int(money.get("disbursals") or 0)
    gross = float(money.get("gross") or 0)
    emis = int(coll.get("emis_paid") or 0)
    started = int(kyc.get("kyc_started") or 0)
    return {
        "applications": apps,
        "customers": int(loans.get("customers") or 0),
        "approved": int(loans.get("approved") or 0),
        "rejected": int(loans.get("rejected") or 0),
        "disbursed": disb,
        "borrowers": int(money.get("borrowers") or 0),
        "gross_amount": gross,
        "avg_ticket": round(gross / disb) if disb else 0,
        "collected": float(coll.get("collected") or 0),
        "emis_paid": emis,
        "kyc_started": started,
        "approval_pct": _pct(loans.get("approved"), apps),
        "rejection_pct": _pct(loans.get("rejected"), apps),
        "disbursal_pct": _pct(disb, apps),
        "on_time_pct": _pct(coll.get("on_time"), emis),
        "kyc_approval_pct": _pct(kyc.get("kyc_approved"), started),
    }


# Which measures are rates: compared in points, and where "up" is not good.
_RATE_KEYS = {"approval_pct", "rejection_pct", "disbursal_pct", "on_time_pct", "kyc_approval_pct"}
_LOWER_IS_BETTER = {"rejection_pct"}


def executive_summary(d0=None, d1=None, lender=None) -> dict:
    """Headlines for the window, the window before it, and the movement.

    Without an explicit range there is nothing to compare against, so the
    comparison is reported as absent rather than invented.
    """
    current = _period_metrics(d0, d1, lender)
    out = {"current": current, "previous": None, "delta": {},
           "range": {"from": d0, "to": d1}, "previous_range": None}

    if not (d0 and d1):
        return out

    p0, p1 = _previous_window(d0, d1)
    previous = _period_metrics(p0, p1, lender)
    out["previous"] = previous
    out["previous_range"] = {"from": p0, "to": p1}

    for key, now in current.items():
        then = previous.get(key)
        if now is None or then is None:
            out["delta"][key] = None
            continue
        if key in _RATE_KEYS:
            change = round(now - then, 2)            # percentage points
            unit = "pp"
        else:
            change = round(_pct(now - then, then), 2) if then else None
            unit = "%"
        better = None
        if change is not None:
            better = change < 0 if key in _LOWER_IS_BETTER else change > 0
            if change == 0:
                better = None
        out["delta"][key] = {"change": change, "unit": unit, "better": better}
    return out


def executive_book(lender=None) -> dict:
    """The book as it stands. Separate from the summary because a position
    has no 'previous window' to move against."""
    r = rpm_one(f"""
        SELECT COUNT(*) FILTER (WHERE l.status = 'active')                        AS active,
               COUNT(*) FILTER (WHERE l.status = 'overdue')                       AS overdue,
               COALESCE(SUM(l.outstanding_amount)
                        FILTER (WHERE l.status IN ('active','overdue')), 0)       AS outstanding,
               COALESCE(SUM(l.outstanding_amount)
                        FILTER (WHERE l.status = 'overdue'), 0)                   AS overdue_amount,
               COALESCE(SUM(l.total_repaid), 0)                                   AS lifetime_repaid
        FROM rapidmoney_loans_table l
        WHERE l.status IN ('active','overdue','closed') AND {_LENDER}
    """, {"lender": lender})
    outstanding = float(r.get("outstanding") or 0)
    overdue_amt = float(r.get("overdue_amount") or 0)
    return {"active": int(r.get("active") or 0), "overdue": int(r.get("overdue") or 0),
            "outstanding": outstanding, "overdue_amount": overdue_amt,
            "overdue_share_pct": _pct(overdue_amt, outstanding),
            "lifetime_repaid": float(r.get("lifetime_repaid") or 0)}


# ── Disbursals ──────────────────────────────────────────────────────────────
# Deliberately NOT here: time-to-disbursal. loans.application_date and
# loans.created_at are identical and both are written at sync time, not when
# the customer applied -- 52% of December's disbursals carry a disbursed_at
# EARLIER than their own application_date, and the median gap is -2 hours.
# Any turnaround built on them would be fiction, so the page omits it rather
# than publish a number that looks authoritative and is not.

# Ticket bands. Boundaries follow RapidMoney's own spread (avg ~Rs 8.9k,
# min 5k, max ~12k on the main product), so the bands separate real
# behaviour instead of being round numbers that all fall in one bucket.
_TICKET_BANDS = """
    CASE WHEN d.amount < 5000  THEN 'Under 5K'
         WHEN d.amount < 7500  THEN '5K - 7.5K'
         WHEN d.amount < 10000 THEN '7.5K - 10K'
         WHEN d.amount < 15000 THEN '10K - 15K'
         ELSE '15K+' END
"""
_TICKET_ORDER = ["Under 5K", "5K - 7.5K", "7.5K - 10K", "10K - 15K", "15K+"]


def disbursal_summary(d0=None, d1=None, lender=None) -> dict:
    """Completed disbursals for the window, plus the pipeline waiting now."""
    done = rpm_one(f"""
        SELECT COUNT(*)                                        AS disbursals,
               COUNT(DISTINCT l.customer_id)                   AS borrowers,
               COALESCE(SUM(d.amount), 0)                      AS gross,
               COALESCE(SUM(d.net_disbursed_amount), 0)        AS net,
               COALESCE(AVG(d.amount), 0)                      AS avg_ticket,
               COALESCE(MAX(d.amount), 0)                      AS max_ticket
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND {_range('d.disbursed_at')} AND {_LENDER}
    """, {**_params(d0, d1, lender), "disb": list(DISBURSED_STATES)})

    # The queue is a position: everything still sitting at 'pending', whatever
    # window the page is showing.
    queue = rpm_one(f"""
        SELECT COUNT(*)                            AS pending,
               COALESCE(SUM(d.amount), 0)          AS pending_amount
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'pending' AND {_LENDER}
    """, {"lender": lender})

    gross = float(done.get("gross") or 0)
    net = float(done.get("net") or 0)
    n = int(done.get("disbursals") or 0)
    return {
        "disbursals": n,
        "borrowers": int(done.get("borrowers") or 0),
        "gross": gross,
        "net": net,
        # What the customer does not receive: fees and charges taken at source.
        "deductions": gross - net,
        "deduction_pct": _pct(gross - net, gross),
        "avg_ticket": round(float(done.get("avg_ticket") or 0)),
        "max_ticket": float(done.get("max_ticket") or 0),
        "pending": int(queue.get("pending") or 0),
        "pending_amount": float(queue.get("pending_amount") or 0),
    }


def disbursal_ticket_bands(d0=None, d1=None, lender=None) -> list[dict]:
    """Completed disbursals by ticket size."""
    rows = {r["band"]: r for r in rpm_query(f"""
        SELECT {_TICKET_BANDS}                     AS band,
               COUNT(*)                            AS disbursals,
               COALESCE(SUM(d.amount), 0)          AS amount
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND {_range('d.disbursed_at')} AND {_LENDER}
        GROUP BY 1
    """, {**_params(d0, d1, lender), "disb": list(DISBURSED_STATES)})}
    total = sum(int(r["disbursals"]) for r in rows.values()) or 0
    return [{"band": b,
             "disbursals": int(rows[b]["disbursals"]) if b in rows else 0,
             "amount": float(rows[b]["amount"]) if b in rows else 0.0,
             "pct": _pct(int(rows[b]["disbursals"]) if b in rows else 0, total)}
            for b in _TICKET_ORDER]


def disbursal_banks(d0=None, d1=None, lender=None, limit: int = 12) -> list[dict]:
    """Where the money lands. Operationally useful: a bank that starts
    failing shows up here before anywhere else."""
    rows = rpm_query(f"""
        SELECT COALESCE(NULLIF(TRIM(d.bank_name), ''), '(not recorded)') AS bank,
               COUNT(*)                                                  AS disbursals,
               COALESCE(SUM(d.amount), 0)                                AS amount
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND l.status = ANY(%(disb)s)
          AND {_range('d.disbursed_at')} AND {_LENDER}
        GROUP BY 1 ORDER BY 2 DESC LIMIT %(limit)s
    """, {**_params(d0, d1, lender), "disb": list(DISBURSED_STATES), "limit": limit})
    total = sum(int(r["disbursals"]) for r in rows) or 0
    return [{"bank": r["bank"], "disbursals": int(r["disbursals"]),
             "amount": float(r["amount"]), "pct": _pct(r["disbursals"], total)} for r in rows]


def disbursal_daily(d0=None, d1=None, lender=None) -> list[dict]:
    """Disbursals, gross and net per IST day."""
    return [{"day": str(r["day"]), "disbursals": int(r["disbursals"]),
             "gross": float(r["gross"]), "net": float(r["net"]),
             "avg_ticket": round(float(r["gross"]) / int(r["disbursals"])) if int(r["disbursals"]) else 0}
            for r in rpm_query(f"""
        SELECT d.disbursed_at::date                       AS day,
               COUNT(*)                                   AS disbursals,
               COALESCE(SUM(d.amount), 0)                 AS gross,
               COALESCE(SUM(d.net_disbursed_amount), 0)   AS net
        FROM rapidmoney_loan_disbursement_table d
        JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
        WHERE d.status = 'completed' AND d.disbursed_at IS NOT NULL
          AND l.status = ANY(%(disb)s) AND {_range('d.disbursed_at')} AND {_LENDER}
        GROUP BY 1 ORDER BY 1
    """, {**_params(d0, d1, lender), "disb": list(DISBURSED_STATES)})]


# ── Customers ───────────────────────────────────────────────────────────────
# Customer-level, not loan-level: the unit is a person, and the question is
# whether they come back.
#
# Not here, because the columns carry no information: employment_type is '1'
# and monthly_income is exactly 25,000 on all 180k applications (defaults, not
# data), and is_profile_complete / is_mpin_set are false for every user.
# phone_verified is true for every user, so it measures nothing either.

# How many funded loans make a customer "repeat". One loan is a trial; the
# second is the behaviour the business actually wants.
_REPEAT_BANDS = [(1, "1 loan"), (2, "2 loans"), (3, "3 loans"),
                 (4, "4 loans"), (5, "5+ loans")]


def customer_summary(d0=None, d1=None, lender=None) -> dict:
    """Base, borrowers and repeat behaviour over the selected window."""
    r = rpm_one(f"""
        WITH per_customer AS (
            SELECT l.customer_id,
                   COUNT(*) FILTER (WHERE l.status = ANY(%(disb)s)) AS funded,
                   COUNT(*)                                          AS applications
            FROM rapidmoney_loans_table l
            WHERE {_range('l.application_date')} AND {_LENDER}
            GROUP BY 1
        )
        SELECT COUNT(*)                                   AS customers,
               COUNT(*) FILTER (WHERE funded > 0)         AS borrowers,
               COUNT(*) FILTER (WHERE funded > 1)         AS repeat_borrowers,
               COALESCE(SUM(applications), 0)             AS applications,
               COALESCE(SUM(funded), 0)                   AS funded_loans,
               COALESCE(AVG(funded) FILTER (WHERE funded > 0), 0) AS avg_loans_per_borrower
        FROM per_customer
    """, {**_params(d0, d1, lender), "disb": list(DISBURSED_STATES)})

    borrowers = int(r.get("borrowers") or 0)
    repeat = int(r.get("repeat_borrowers") or 0)
    return {
        "customers": int(r.get("customers") or 0),
        "borrowers": borrowers,
        "repeat_borrowers": repeat,
        "repeat_pct": _pct(repeat, borrowers),
        "applications": int(r.get("applications") or 0),
        "funded_loans": int(r.get("funded_loans") or 0),
        "avg_loans_per_borrower": round(float(r.get("avg_loans_per_borrower") or 0), 2),
    }


def customer_repeat_bands(lender=None) -> list[dict]:
    """How many funded loans each borrower has taken, all time.

    All time on purpose: repeat behaviour is a life-to-date property, and
    windowing it would call a long-standing customer a first-timer just
    because their earlier loans fall outside the dates.
    """
    rows = rpm_query(f"""
        SELECT LEAST(funded, 5)                       AS band,
               COUNT(*)                               AS customers,
               COALESCE(SUM(outstanding), 0)          AS outstanding
        FROM (
            SELECT l.customer_id,
                   COUNT(*) FILTER (WHERE l.status = ANY(%(disb)s))                AS funded,
                   SUM(l.outstanding_amount) FILTER (WHERE l.status IN ('active','overdue')) AS outstanding
            FROM rapidmoney_loans_table l
            WHERE {_LENDER}
            GROUP BY 1
        ) t
        WHERE funded > 0
        GROUP BY 1 ORDER BY 1
    """, {"lender": lender, "disb": list(DISBURSED_STATES)})
    by = {int(r["band"]): r for r in rows}
    total = sum(int(r["customers"]) for r in rows) or 0
    return [{"band": label,
             "customers": int(by[n]["customers"]) if n in by else 0,
             "outstanding": float(by[n]["outstanding"] or 0) if n in by else 0.0,
             "pct": _pct(int(by[n]["customers"]) if n in by else 0, total)}
            for n, label in _REPEAT_BANDS]


def customer_new_vs_returning(d0=None, d1=None, lender=None) -> list[dict]:
    """Per IST day: borrowers taking their first funded loan, vs returning.

    'First' is judged against the customer's whole history, not the window,
    so someone who borrowed last year counts as returning today.
    """
    return [{"day": str(r["day"]), "new": int(r["new_borrowers"]),
             "returning": int(r["returning"]),
             "new_pct": _pct(r["new_borrowers"], int(r["new_borrowers"]) + int(r["returning"]))}
            for r in rpm_query(f"""
        WITH funded AS (
            SELECT l.customer_id, d.disbursed_at,
                   ROW_NUMBER() OVER (PARTITION BY l.customer_id ORDER BY d.disbursed_at) AS seq
            FROM rapidmoney_loan_disbursement_table d
            JOIN rapidmoney_loans_table l ON l.loan_id = d.loan_id
            WHERE d.status = 'completed' AND d.disbursed_at IS NOT NULL
              AND l.status = ANY(%(disb)s) AND {_LENDER}
        )
        SELECT disbursed_at::date                      AS day,
               COUNT(*) FILTER (WHERE seq = 1)         AS new_borrowers,
               COUNT(*) FILTER (WHERE seq > 1)         AS returning
        FROM funded
        WHERE {_range('disbursed_at')}
        GROUP BY 1 ORDER BY 1
    """, {**_params(d0, d1, lender), "disb": list(DISBURSED_STATES)})]


def customer_profile(d0=None, d1=None) -> dict:
    """What the user record actually tells us: completion and language.

    Language is normalised for case -- the column holds 'english' and
    'English' as separate values, and reporting them apart would split one
    audience in two.
    """
    completion = rpm_query(f"""
        SELECT CASE WHEN profile_completion_percentage >= 80 THEN '80-100%%'
                    WHEN profile_completion_percentage >= 50 THEN '50-79%%'
                    WHEN profile_completion_percentage >= 20 THEN '20-49%%'
                    ELSE 'Under 20%%' END               AS band,
               COUNT(*)                                 AS users
        FROM rapidmoney_users_table
        WHERE {_range('created_at')}
        GROUP BY 1
    """, _params(d0, d1))
    order = ["Under 20%", "20-49%", "50-79%", "80-100%"]
    by = {r["band"]: int(r["users"]) for r in completion}
    total_c = sum(by.values()) or 0

    langs = rpm_query(f"""
        SELECT INITCAP(LOWER(TRIM(preferred_language))) AS language, COUNT(*) AS users
        FROM rapidmoney_users_table
        WHERE NULLIF(TRIM(preferred_language), '') IS NOT NULL AND {_range('created_at')}
        GROUP BY 1 ORDER BY 2 DESC LIMIT 8
    """, _params(d0, d1))
    total_l = sum(int(r["users"]) for r in langs) or 0
    return {
        "completion": [{"band": b, "users": by.get(b, 0), "pct": _pct(by.get(b, 0), total_c)}
                       for b in order],
        "languages": [{"language": r["language"], "users": int(r["users"]),
                       "pct": _pct(r["users"], total_l)} for r in langs],
        "language_declared": total_l,
        "users": total_c,
    }


# == Lead explorer =========================================================
# Record level, not aggregate. Three things shape it:
#
#   PII. The phone comes back as its last four digits only; email, bank
#   details and account numbers are never selected. Search by phone needs the
#   whole number, which an operator only has for a lead they already hold --
#   it finds a named person, it does not let anyone browse the phone book.
#
#   Search dispatch. ORing four identifier columns made Postgres seq-scan
#   loans AND users (2.0s). Each identifier has its own shape, so we pick the
#   one column the term can match and the lookup stays on its index (<0.2s).
#
#   The users join is separate. rapidmoney_users_table.customer_id carries no
#   index, so joining it inline hashes the whole table to decorate 50 rows
#   (0.25s -> 2.06s). We page the loans first, then fetch phones for just
#   that page's customer ids.

_LEAD_STATUSES = list(DISBURSED_STATES) + list(PRE_DISBURSAL_STATES) + ["rejected"]
_LEAD_MAX_COUNT = 50_000      # past this the UI says "50,000+" rather than scan on
_PHONE_RE = re.compile(r"^(?:\+?91)?([6-9]\d{9})$")


def _lead_search_clause(q: str | None) -> str:
    """One indexed predicate chosen from the term's shape. Identifiers match
    exactly -- a LIKE over 180k rows scans, and an operator searching for a
    lead always has the whole value."""
    if not q:
        return "TRUE"
    if q.upper().startswith("CUST"):
        return "l.customer_id = %(q)s"
    if _PHONE_RE.match(q.replace(" ", "")):
        return """l.customer_id IN (SELECT customer_id FROM rapidmoney_users_table
                                     WHERE phone_number = %(q)s)"""
    if re.fullmatch(r"[A-Za-z]{2,5}\d{6,}", q):
        return "l.application_id = %(q)s"
    # Anything else: a loan number. Only ~75% of rows carry one.
    return "NULLIF(TRIM(l.loan_number), '') = %(q)s"


def _lead_phones(customer_ids: list[str]) -> dict:
    """Last four digits, for one page of rows only."""
    ids = sorted({c for c in customer_ids if c})
    if not ids:
        return {}
    rows = rpm_query("""
        SELECT customer_id, RIGHT(phone_number, 4) AS last4
        FROM rapidmoney_users_table
        WHERE customer_id = ANY(%(ids)s)
    """, {"ids": ids})
    return {r["customer_id"]: r["last4"] for r in rows}


def lead_search(d0=None, d1=None, lender=None, status=None, q=None,
                limit: int = 50, offset: int = 0) -> dict:
    q = (q or "").strip() or None
    status = (status or "").strip() or None
    if q and _PHONE_RE.match(q.replace(" ", "")):
        q = _PHONE_RE.match(q.replace(" ", "")).group(1)   # normalise off any +91

    params = {**_params(d0, d1, lender), "q": q, "status": status,
              "limit": max(1, min(int(limit), 200)), "offset": max(0, int(offset))}
    where = f"""
        {_range('l.application_date')}
        AND {_LENDER}
        AND (%(status)s::text IS NULL OR l.status = %(status)s)
        AND {_lead_search_clause(q)}
    """

    rows = rpm_query(f"""
        SELECT l.customer_id,
               NULLIF(TRIM(l.loan_number), '') AS loan_number,
               l.application_id,
               l.lender_name,
               l.status,
               l.application_date,
               l.due_date,
               l.outstanding_amount,
               l.total_repaid,
               d.amount           AS disbursal_amount,
               d.disbursed_at,
               d.status           AS disbursal_status
        FROM rapidmoney_loans_table l
        LEFT JOIN rapidmoney_loan_disbursement_table d ON d.loan_id = l.loan_id
        WHERE {where}
        ORDER BY l.application_date DESC NULLS LAST
        LIMIT %(limit)s OFFSET %(offset)s
    """, params)

    counted = rpm_one(f"""
        SELECT COUNT(*) AS n FROM (
            SELECT 1 FROM rapidmoney_loans_table l WHERE {where} LIMIT {_LEAD_MAX_COUNT}
        ) t
    """, params)
    total = int((counted or {}).get("n") or 0)

    phones = _lead_phones([r["customer_id"] for r in rows])

    return {
        "rows": [{
            "customer_id": r["customer_id"],
            "loan_number": r["loan_number"],
            "application_id": r["application_id"],
            "lender": r["lender_name"],
            "status": r["status"],
            "applied": str(r["application_date"])[:10] if r["application_date"] else None,
            "due": str(r["due_date"])[:10] if r["due_date"] else None,
            "disbursed_at": str(r["disbursed_at"])[:10] if r["disbursed_at"] else None,
            # The disbursement row exists from the moment one is raised, so this
            # is the amount of a disbursal that may still be pending -- read it
            # together with disbursal_status, never as money already paid out.
            "disbursal_amount": float(r["disbursal_amount"]) if r["disbursal_amount"] is not None else None,
            "disbursal_status": r["disbursal_status"],
            "outstanding": float(r["outstanding_amount"] or 0),
            "repaid": float(r["total_repaid"] or 0),
            "phone_last4": phones.get(r["customer_id"]),
        } for r in rows],
        "total": total,
        "capped": total >= _LEAD_MAX_COUNT,
        "limit": params["limit"],
        "offset": params["offset"],
        "statuses": _LEAD_STATUSES,
        "searched": q is not None,
    }


# ── Journey section ─────────────────────────────────────────────────────────
# Four pages backed by rapidmoney_workflows_table (4.7M rows) and
# rapidmoney_assessment_fee_report (838k completed AF rows):
#
#   * JOURNEY_STEPS captures all 19 current_step values ordered empirically by
#     completion_percentage, including two legacy steps (mpin_set and
#     consent_permission, retired 2026-04-06) so All-time and In-funnel now
#     account for 100% of rows without silent unmapped buckets.
#   * drop_off_step is NEVER used (populated on <0.8% of rows). Drop-off is
#     read from overall_status = 'rejected' grouped by current_step.
#   * rapidmoney_workflow_steps (74M rows) is NOT scanned: duration_seconds
#     and completed_at - started_at are 0 at the median across steps, while
#     total_time_spent_seconds on completed workflows in rapidmoney_workflows_table
#     is 100% populated and consistent with workflow_completed_at - workflow_started_at.
#   * rapidmoney_assessment_fee_report contains ONLY completed payments
#     (transaction_status = 'completed' on every row), so it reports collected
#     fees and never fabricates a payment success rate.
#   * PII columns (customer_name, customer_phone, ip_address) are never selected.

JOURNEY_STEPS: list[tuple[str, str]] = [
    ("login_signup",           "Sign-up"),
    ("mpin_set",               "mPIN setup"),
    ("personal_details",       "Personal details"),
    ("consent_permission",     "Consent permission"),
    ("assessment_fee_payment", "Assessment fee"),
    ("pan_verification",       "PAN verification"),
    ("professional_details",   "Professional details"),
    ("consent_terms",          "Consent & terms"),
    ("consent_signing",        "Consent signing"),
    ("ekyc_ckyc",              "eKYC / cKYC"),
    ("selfie_match",           "Selfie match"),
    ("address_submission",     "Address"),
    ("credit_queue",           "Credit queue"),
    ("loan_application",       "Loan application"),
    ("bank_details",           "Bank details"),
    ("agreement_signing",      "Agreement signing"),
    ("enach_mandate",          "eNACH mandate"),
    ("pdq_check",              "PDQ check"),
    ("disbursement",           "Disbursement"),
]

_LEGACY_STEPS = {"mpin_set", "consent_permission"}
_STEP_INDEX = {code: idx for idx, (code, _) in enumerate(JOURNEY_STEPS)}
_STEP_LABEL = dict(JOURNEY_STEPS)
_LAST_STEP_IDX = len(JOURNEY_STEPS) - 1

_WF_LENDER = "(%(lender)s::text IS NULL OR w.lender_name = %(lender)s)"
_AF_LENDER = "(%(lender)s::text IS NULL OR a.lender_name = %(lender)s)"

# Business-stage thresholds:
#   * Waiting at current_step = 'assessment_fee_payment' means awaiting AF
#     (74,938 of 74,939 Dec rows there had no AF payment), so clearing the AF
#     gate begins at pan_verification.
#   * Disbursed requires overall_status = 'completed', excluding rows rejected
#     or still pending at the disbursement step so Disbursed ties 1:1 to Page 1.
_BUSINESS_STAGES = [
    ("Started",          "started",          0),
    ("AF cleared",       "af_cleared",       _STEP_INDEX["pan_verification"]),
    ("Loan application", "loan_application", _STEP_INDEX["loan_application"]),
    ("Approved",         "approved",         _STEP_INDEX["agreement_signing"]),
    ("Disbursed",        "disbursed",        None),
]

_AGEING_BUCKETS = [
    "< 1 day",
    "1–3 days",
    "3–7 days",
    "7–30 days",
    "> 30 days",
]

_AF_REPEAT_LABELS = {
    0: "0 (First-time)",
    1: "1",
    2: "2",
    3: "3",
    4: "4",
    5: "5+",
}


def _reached_idx(current_step: str | None, overall_status: str | None) -> int:
    """Highest step index reached by a workflow (completed implies final step)."""
    if overall_status == "completed":
        return _LAST_STEP_IDX
    return _STEP_INDEX.get(current_step or "", -1)


def journey_funnel(d0=None, d1=None, lender=None) -> dict:
    """Cumulative step funnel, outcome/rejection breakdown, and completed-journey turnaround."""
    # One row per PERSON, at their furthest step -- not one per workflow.
    #
    # 141,914 people have started more than one journey, so counting workflows
    # put 4,738,932 at the sign-up step while the Sign Ups KPI on every other
    # page said 4,597,018. A dashboard whose funnel contradicts its own
    # headline is worse than one that is merely imprecise, and the funnel is
    # the side that was wrong: it asks how far people get, so it has to count
    # people.
    #
    # A user's representative journey is their best outcome first (completed
    # beats rejected beats in-progress), then their furthest step, so somebody
    # who abandoned one application and completed another counts as completed.
    step_order_values = ", ".join(
        f"('{code}', {i})" for i, (code, _) in enumerate(JOURNEY_STEPS)
    )
    step_rows = rpm_query(f"""
        WITH ord(code, idx) AS (VALUES {step_order_values}),
        per_user AS (
            -- DISTINCT ON picks each user's representative row in one sorted
            -- pass; ARRAY_AGG over the same grouping took 64s.
            SELECT DISTINCT ON (w.user_id)
                   w.user_id, w.current_step, w.overall_status
            FROM rapidmoney_workflows_table w
            LEFT JOIN ord o ON o.code = w.current_step
            WHERE {_range('w.workflow_started_at')} AND {_WF_LENDER}
            ORDER BY w.user_id,
                     CASE w.overall_status WHEN 'completed' THEN 2
                                           WHEN 'rejected'  THEN 1
                                           ELSE 0 END DESC,
                     COALESCE(o.idx, -1) DESC
        )
        SELECT current_step, overall_status, COUNT(*) AS n
        FROM per_user GROUP BY 1, 2
    """, _params(d0, d1, lender))

    tat_rows = rpm_query(f"""
        SELECT GROUPING(COALESCE(w.lender_name, 'Not assigned')) AS is_overall,
               COALESCE(w.lender_name, 'Not assigned')           AS lender,
               COUNT(*)                                          AS completed,
               PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY w.total_time_spent_seconds)
                   FILTER (WHERE w.total_time_spent_seconds >= 0) AS p50_s,
               PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY w.total_time_spent_seconds)
                   FILTER (WHERE w.total_time_spent_seconds >= 0) AS p90_s,
               AVG(w.total_time_spent_seconds)
                   FILTER (WHERE w.total_time_spent_seconds >= 0) AS avg_s
        FROM rapidmoney_workflows_table w
        WHERE w.overall_status = 'completed'
          AND {_range('w.workflow_started_at')} AND {_WF_LENDER}
        GROUP BY GROUPING SETS ((COALESCE(w.lender_name, 'Not assigned')), ())
    """, _params(d0, d1, lender))

    status_totals = {"completed": 0, "rejected": 0, "in_progress": 0}
    sitting_by_step: dict[str, dict[str, int]] = {}
    reached_at = [0] * len(JOURNEY_STEPS)
    completed_total = 0

    for r in step_rows:
        step = r["current_step"] or ""
        status = r["overall_status"] or "in_progress"
        n = int(r["n"] or 0)
        status_totals[status] = status_totals.get(status, 0) + n

        bucket = sitting_by_step.setdefault(step, {"in_progress": 0, "rejected": 0, "completed": 0})
        bucket[status] = bucket.get(status, 0) + n

        if status == "completed":
            completed_total += n
        else:
            idx = _STEP_INDEX.get(step, -1)
            if idx >= 0:
                reached_at[idx] += n

    # Cumulative reach: reached[i] = completed + sum(non-completed sitting at >= i)
    running = completed_total
    cumulative = [0] * len(JOURNEY_STEPS)
    for i in range(len(JOURNEY_STEPS) - 1, -1, -1):
        running += reached_at[i]
        cumulative[i] = running

    total_started = sum(status_totals.values())
    first_reached = cumulative[0] if cumulative else 0

    steps_out = []
    for i, (code, label) in enumerate(JOURNEY_STEPS):
        reached = cumulative[i]
        prev = cumulative[i - 1] if i > 0 else reached
        drop = (prev - reached) if i > 0 else 0
        s_info = sitting_by_step.get(code, {})
        steps_out.append({
            "step": code,
            "label": label,
            "legacy": code in _LEGACY_STEPS,
            "reached": reached,
            "pct_of_first": _pct(reached, first_reached),
            "drop_from_previous": drop,
            "drop_pct": _pct(drop, prev) if i > 0 else 0.0,
            "in_progress_here": s_info.get("in_progress", 0),
            "rejected_here": s_info.get("rejected", 0),
            "completed_here": s_info.get("completed", 0),
        })

    outcomes = [
        {
            "status": st,
            "label": st.replace("_", " ").capitalize(),
            "count": status_totals.get(st, 0),
            "pct": _pct(status_totals.get(st, 0), total_started),
        }
        for st in ("completed", "rejected", "in_progress")
    ]

    rejected_total = status_totals.get("rejected", 0)
    rejections_by_step = sorted(
        (
            {
                "step": code,
                "label": _STEP_LABEL.get(code, code.replace("_", " ").title()),
                "count": counts["rejected"],
                "pct_of_rejected": _pct(counts["rejected"], rejected_total),
                "pct_of_started": _pct(counts["rejected"], total_started),
            }
            for code, counts in sitting_by_step.items()
            if counts.get("rejected", 0) > 0
        ),
        key=lambda x: (-x["count"], x["step"]),
    )

    to_hours = lambda sec: round(float(sec) / 3600.0, 2) if sec is not None else None
    overall_tat = None
    lender_tat = []
    for r in tat_rows:
        entry = {
            "lender": r["lender"],
            "completed": int(r["completed"] or 0),
            "median_hours": to_hours(r["p50_s"]),
            "p90_hours": to_hours(r["p90_s"]),
            "avg_hours": to_hours(r["avg_s"]),
        }
        if int(r["is_overall"] or 0) == 1:
            overall_tat = {k: v for k, v in entry.items() if k != "lender"}
        elif entry["completed"] > 0:
            lender_tat.append(entry)
    lender_tat.sort(key=lambda x: -x["completed"])

    return {
        "summary": {
            "started": total_started,
            "completed": status_totals["completed"],
            "rejected": rejected_total,
            "in_progress": status_totals["in_progress"],
            "completed_pct": _pct(status_totals["completed"], total_started),
            "rejected_pct": _pct(rejected_total, total_started),
            "in_progress_pct": _pct(status_totals["in_progress"], total_started),
        },
        "steps": steps_out,
        "outcomes": outcomes,
        "rejections_by_step": rejections_by_step,
        "turnaround": {
            "overall": overall_tat or {"completed": 0, "median_hours": None, "p90_hours": None, "avg_hours": None},
            "by_lender": lender_tat,
        },
    }


def journey_conversion(d0=None, d1=None, lender=None) -> dict:
    """5-stage business conversion funnel and daily started-vs-disbursed trend."""
    rows = rpm_query(f"""
        SELECT w.workflow_started_at::date AS day,
               w.current_step,
               w.overall_status,
               COUNT(*)                    AS n
        FROM rapidmoney_workflows_table w
        WHERE w.workflow_started_at IS NOT NULL
          AND {_range('w.workflow_started_at')} AND {_WF_LENDER}
        GROUP BY 1, 2, 3
        ORDER BY 1
    """, _params(d0, d1, lender))

    stage_counts = [0] * len(_BUSINESS_STAGES)
    daily_map: dict[str, dict[str, int]] = {}

    for r in rows:
        day = str(r["day"])
        n = int(r["n"] or 0)
        status = r["overall_status"]
        r_idx = _reached_idx(r["current_step"], status)
        d_entry = daily_map.setdefault(day, {key: 0 for _, key, _ in _BUSINESS_STAGES})
        d_entry["started"] += n
        stage_counts[0] += n
        for s_i, (_, key, min_idx) in enumerate(_BUSINESS_STAGES[1:], start=1):
            reached_stage = (status == "completed") if min_idx is None else (r_idx >= min_idx)
            if reached_stage:
                stage_counts[s_i] += n
                d_entry[key] += n

    started = stage_counts[0]
    stages = []
    for i, (label, _, _) in enumerate(_BUSINESS_STAGES):
        cnt = stage_counts[i]
        prev = stage_counts[i - 1] if i > 0 else cnt
        stages.append({
            "stage": label,
            "count": cnt,
            "pct_of_started": _pct(cnt, started),
            "pct_of_previous": _pct(cnt, prev) if i > 0 else 100.0 if started else None,
        })

    daily = [
        {
            "day": day,
            **vals,
            "conversion_pct": _pct(vals["disbursed"], vals["started"]),
        }
        for day, vals in sorted(daily_map.items())
    ]

    return {"stages": stages, "daily": daily}


def af_summary(d0=None, d1=None, lender=None) -> dict:
    """Collected assessment fees headline KPIs (every row is a completed payment)."""
    r = rpm_one(f"""
        SELECT COUNT(*)                        AS payments,
               COALESCE(SUM(a.payable_amount), 0) AS total_amount,
               COALESCE(AVG(a.payable_amount), 0) AS avg_fee,
               COUNT(DISTINCT a.customer_id)   AS customers
        FROM rapidmoney_assessment_fee_report a
        WHERE {_range('a.date')} AND {_AF_LENDER}
    """, _params(d0, d1, lender))
    payments = int(r.get("payments") or 0)
    total_amount = float(r.get("total_amount") or 0)
    return {
        "payments": payments,
        "total_amount": total_amount,
        "avg_fee": round(float(r.get("avg_fee") or 0), 2) if payments else 0.0,
        "customers": int(r.get("customers") or 0),
    }


def af_by_lender(d0=None, d1=None) -> list[dict]:
    """Collected assessment fees by lender, descending by amount (not lender-filtered)."""
    rows = rpm_query(f"""
        SELECT COALESCE(a.lender_name, 'Not assigned') AS lender,
               COUNT(*)                                AS payments,
               COALESCE(SUM(a.payable_amount), 0)      AS amount
        FROM rapidmoney_assessment_fee_report a
        WHERE {_range('a.date')}
        GROUP BY 1
        ORDER BY 3 DESC, 2 DESC
    """, _params(d0, d1))
    total_amt = sum(float(r["amount"] or 0) for r in rows) or 0
    return [
        {
            "lender": r["lender"],
            "payments": int(r["payments"] or 0),
            "amount": float(r["amount"] or 0),
            "avg_fee": round(float(r["amount"] or 0) / int(r["payments"]), 2) if int(r["payments"] or 0) else 0.0,
            "pct": _pct(r["amount"], total_amt),
        }
        for r in rows
    ]


def af_daily(d0=None, d1=None, lender=None) -> list[dict]:
    """Daily assessment fee collections (amount and payment count)."""
    rows = rpm_query(f"""
        SELECT a.date                             AS day,
               COUNT(*)                           AS payments,
               COALESCE(SUM(a.payable_amount), 0) AS amount
        FROM rapidmoney_assessment_fee_report a
        WHERE a.date IS NOT NULL AND {_range('a.date')} AND {_AF_LENDER}
        GROUP BY 1
        ORDER BY 1
    """, _params(d0, d1, lender))
    return [
        {
            "day": str(r["day"]),
            "payments": int(r["payments"] or 0),
            "amount": float(r["amount"] or 0),
        }
        for r in rows
    ]


def af_by_platform(d0=None, d1=None, lender=None) -> dict:
    """Assessment fee breakdown by payment_platform/payment_method and by sourcing."""
    plat_rows = rpm_query(f"""
        SELECT COALESCE(NULLIF(TRIM(a.payment_platform), ''), '(not recorded)') AS platform,
               COALESCE(NULLIF(TRIM(a.payment_method), ''), '(not recorded)')   AS method,
               COUNT(*)                                                         AS payments,
               COALESCE(SUM(a.payable_amount), 0)                               AS amount
        FROM rapidmoney_assessment_fee_report a
        WHERE {_range('a.date')} AND {_AF_LENDER}
        GROUP BY 1, 2
        ORDER BY 3 DESC
    """, _params(d0, d1, lender))
    src_rows = rpm_query(f"""
        SELECT COALESCE(NULLIF(TRIM(a.sourcing), ''), '(none)') AS sourcing,
               COUNT(*)                                         AS payments,
               COALESCE(SUM(a.payable_amount), 0)               AS amount
        FROM rapidmoney_assessment_fee_report a
        WHERE {_range('a.date')} AND {_AF_LENDER}
        GROUP BY 1
        ORDER BY 2 DESC
        LIMIT 25
    """, _params(d0, d1, lender))

    plat_total = sum(int(r["payments"] or 0) for r in plat_rows) or 0
    return {
        "platforms": [
            {
                "platform": r["platform"],
                "method": r["method"],
                "payments": int(r["payments"] or 0),
                "amount": float(r["amount"] or 0),
                "pct": _pct(r["payments"], plat_total),
            }
            for r in plat_rows
        ],
        "sourcing": [
            {
                "sourcing": r["sourcing"],
                "payments": int(r["payments"] or 0),
                "amount": float(r["amount"] or 0),
                "pct": _pct(r["payments"], plat_total),
            }
            for r in src_rows
        ],
    }


def af_repeat_bands(d0=None, d1=None, lender=None) -> list[dict]:
    """Assessment fee collections grouped by raw repeat_count (0 = first-time, 1..4, 5+)."""
    rows = rpm_query(f"""
        SELECT CASE WHEN a.repeat_count IS NULL OR a.repeat_count <= 0 THEN 0
                    ELSE LEAST(a.repeat_count, 5) END AS band,
               COUNT(*)                               AS payments,
               COALESCE(SUM(a.payable_amount), 0)     AS amount
        FROM rapidmoney_assessment_fee_report a
        WHERE {_range('a.date')} AND {_AF_LENDER}
        GROUP BY 1
        ORDER BY 1
    """, _params(d0, d1, lender))
    by = {int(r["band"]): r for r in rows}
    total = sum(int(r["payments"] or 0) for r in rows) or 0
    return [
        {
            "band": label,
            "payments": int(by[k]["payments"] or 0) if k in by else 0,
            "amount": float(by[k]["amount"] or 0) if k in by else 0.0,
            "pct": _pct(int(by[k]["payments"] or 0) if k in by else 0, total),
        }
        for k, label in _AF_REPEAT_LABELS.items()
    ]


def in_funnel_now(lender=None) -> dict:
    """Live stock of overall_status = 'in_progress' across all time (ignores date filter)."""
    rows = rpm_query(f"""
        SELECT w.current_step,
               COUNT(*) FILTER (WHERE w.last_activity_at >= NOW() - interval '1 day')  AS b_lt_1d,
               COUNT(*) FILTER (WHERE w.last_activity_at >= NOW() - interval '3 days'
                                  AND w.last_activity_at <  NOW() - interval '1 day')  AS b_1_3d,
               COUNT(*) FILTER (WHERE w.last_activity_at >= NOW() - interval '7 days'
                                  AND w.last_activity_at <  NOW() - interval '3 days') AS b_3_7d,
               COUNT(*) FILTER (WHERE w.last_activity_at >= NOW() - interval '30 days'
                                  AND w.last_activity_at <  NOW() - interval '7 days') AS b_7_30d,
               COUNT(*) FILTER (WHERE w.last_activity_at <  NOW() - interval '30 days'
                                   OR w.last_activity_at IS NULL)                      AS b_gt_30d
        FROM rapidmoney_workflows_table w
        WHERE w.overall_status = 'in_progress' AND {_WF_LENDER}
        GROUP BY 1
    """, {"lender": lender})

    by_step = {r["current_step"]: r for r in rows}
    ageing_totals = {b: 0 for b in _AGEING_BUCKETS}
    total = 0

    for r in rows:
        total += (int(r["b_lt_1d"] or 0) + int(r["b_1_3d"] or 0) + int(r["b_3_7d"] or 0)
                  + int(r["b_7_30d"] or 0) + int(r["b_gt_30d"] or 0))

    steps_out = []
    biggest = None
    for code, label in JOURNEY_STEPS:
        r = by_step.get(code, {})
        b_counts = {
            "< 1 day": int(r.get("b_lt_1d") or 0),
            "1–3 days": int(r.get("b_1_3d") or 0),
            "3–7 days": int(r.get("b_3_7d") or 0),
            "7–30 days": int(r.get("b_7_30d") or 0),
            "> 30 days": int(r.get("b_gt_30d") or 0),
        }
        step_total = sum(b_counts.values())
        for b, cnt in b_counts.items():
            ageing_totals[b] += cnt
        entry = {
            "step": code,
            "label": label,
            "legacy": code in _LEGACY_STEPS,
            "total": step_total,
            "pct": _pct(step_total, total),
            "lt_1d": b_counts["< 1 day"],
            "d1_3": b_counts["1–3 days"],
            "d3_7": b_counts["3–7 days"],
            "d7_30": b_counts["7–30 days"],
            "gt_30d": b_counts["> 30 days"],
            "stale_pct": _pct(b_counts["> 30 days"], step_total),
        }
        steps_out.append(entry)
        if biggest is None or step_total > biggest["count"]:
            biggest = {"step": code, "label": label, "count": step_total, "pct": _pct(step_total, total)}

    return {
        "total": total,
        "biggest_step": biggest,
        "ageing_totals": [
            {"bucket": b, "count": ageing_totals[b], "pct": _pct(ageing_totals[b], total)}
            for b in _AGEING_BUCKETS
        ],
        "steps": steps_out,
    }
