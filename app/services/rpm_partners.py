"""Channel partners — who sources business for RapidMoney, and what it returns.

A partner is identified by `sourcing` on the assessment-fee report. That field
is not a partner name: it is a per-lead tag shaped `Partner_SubId_LeadId`, so
over sixteen days it holds 7,722 distinct values of which 7,640 occur exactly
once. Grouped raw it produces a table of noise. Taking the segment before the
first underscore collapses it to 31 real partners, and case-folding merges the
spelling variants the tag picks up along the way (creditlinks / CreditLinks).

Deliberately NOT merged: names that differ by more than case, such as
ValueLeaf and ValueLeafDisb. They look related and may well be one partner on
two programmes, but nothing in the data says so, and merging two names on a
hunch is how a dashboard starts reporting a number nobody can reconcile.
They are reported separately and whoever knows the commercials can say.

repeat_count on the fee report is ZERO-BASED -- 0 is a borrower's first
loan -- so a repeat is >= 1. Reading it as one-based understates every
partner's repeat share.

Money is followed through `application_id`, the join key the rest of the
dashboard uses, so a partner's disbursals are the loans its own leads took.
"""
from __future__ import annotations

from app.core.rpm_db import rpm_query, rpm_one
from app.services.rpm_analytics import DISBURSED_STATES, _pct

# Partner = the segment before the first underscore, trimmed. Case-folded for
# grouping; the display label is the spelling seen most often.
_PARTNER = "NULLIF(TRIM(SPLIT_PART(a.sourcing, '_', 1)), '')"
_KEY = f"LOWER({_PARTNER})"

# Rows that name no partner. These are RapidMoney's own traffic, not a channel
# that anyone is owed a share on, so they are reported as Direct and kept out
# of the partner league table rather than appearing as a partner called "N/A".
_UNATTRIBUTED = "(a.sourcing IS NULL OR TRIM(a.sourcing) IN ('', 'N/A', 'NA', 'null'))"

_RANGE = "a.date >= %(d0)s::date AND a.date <= %(d1)s::date"


def _params(d0, d1) -> dict:
    return {"d0": d0, "d1": d1, "disb": list(DISBURSED_STATES)}


def partner_summary(d0=None, d1=None) -> dict:
    """Headline: how much of the book comes through partners at all."""
    r = rpm_one(f"""
        SELECT COUNT(*)                                                   AS af_payments,
               COALESCE(SUM(a.payable_amount), 0)                         AS af_amount,
               COUNT(*) FILTER (WHERE NOT {_UNATTRIBUTED})                AS partner_af,
               COALESCE(SUM(a.payable_amount) FILTER (WHERE NOT {_UNATTRIBUTED}), 0) AS partner_amount,
               COUNT(DISTINCT {_KEY}) FILTER (WHERE NOT {_UNATTRIBUTED})  AS partners,
               COUNT(DISTINCT a.customer_id)                              AS customers
        FROM rapidmoney_assessment_fee_report a
        WHERE {_RANGE}
    """, _params(d0, d1))

    af = int(r.get("af_payments") or 0)
    p_af = int(r.get("partner_af") or 0)
    return {
        "af_payments": af,
        "af_amount": float(r.get("af_amount") or 0),
        "partner_af_payments": p_af,
        "partner_af_amount": float(r.get("partner_amount") or 0),
        "direct_af_payments": af - p_af,
        "direct_af_amount": float(r.get("af_amount") or 0) - float(r.get("partner_amount") or 0),
        "partner_share_pct": _pct(p_af, af),
        "partners": int(r.get("partners") or 0),
        "customers": int(r.get("customers") or 0),
    }


def partner_league(d0=None, d1=None, limit: int = 40) -> list[dict]:
    """Per partner: fees brought in, and what those leads went on to borrow.

    Disbursal is followed from the partner's own fee rows through
    application_id, so it answers "what did this partner's leads draw", not
    "what did the business draw while this partner was active".
    """
    rows = rpm_query(f"""
        SELECT {_KEY}                                              AS key,
               MODE() WITHIN GROUP (ORDER BY {_PARTNER})            AS partner,
               COUNT(*)                                             AS af_payments,
               COALESCE(SUM(a.payable_amount), 0)                   AS af_amount,
               COUNT(DISTINCT a.customer_id)                        AS customers,
               COUNT(*) FILTER (WHERE a.repeat_count >= 1)          AS repeat_af,
               COUNT(*) FILTER (WHERE l.status = ANY(%(disb)s))     AS disbursed,
               COALESCE(SUM(d.amount) FILTER (WHERE d.status = 'completed'), 0) AS disb_amount,
               COUNT(*) FILTER (WHERE l.status = 'rejected')        AS rejected,
               COUNT(DISTINCT a.lender_name)                        AS lenders,
               MIN(a.date)                                          AS first_seen,
               MAX(a.date)                                          AS last_seen
        FROM rapidmoney_assessment_fee_report a
        LEFT JOIN rapidmoney_loans_table l            ON l.application_id = a.application_id
        LEFT JOIN rapidmoney_loan_disbursement_table d ON d.loan_id = l.loan_id
        WHERE {_RANGE} AND NOT {_UNATTRIBUTED}
        GROUP BY 1
        ORDER BY af_amount DESC
        LIMIT {max(1, min(int(limit), 200))}
    """, _params(d0, d1))

    out = []
    for r in rows:
        af = int(r["af_payments"] or 0)
        disb = int(r["disbursed"] or 0)
        amt = float(r["disb_amount"] or 0)
        out.append({
            "partner": r["partner"],
            "af_payments": af,
            "af_amount": float(r["af_amount"] or 0),
            "customers": int(r["customers"] or 0),
            "repeat_pct": _pct(r["repeat_af"], af),
            "disbursed": disb,
            "disb_amount": amt,
            "rejected": int(r["rejected"] or 0),
            # The number that separates a good partner from a busy one: of the
            # leads that paid a fee, how many actually drew money.
            "af_to_disbursal_pct": _pct(disb, af),
            "avg_ticket": round(amt / disb) if disb else None,
            "lenders": int(r["lenders"] or 0),
            "first_seen": str(r["first_seen"])[:10] if r["first_seen"] else None,
            "last_seen": str(r["last_seen"])[:10] if r["last_seen"] else None,
        })
    return out


def partner_daily(d0=None, d1=None) -> list[dict]:
    """Partner-sourced versus direct fees per day."""
    rows = rpm_query(f"""
        SELECT a.date                                                        AS day,
               COUNT(*) FILTER (WHERE NOT {_UNATTRIBUTED})                   AS partner_af,
               COUNT(*) FILTER (WHERE {_UNATTRIBUTED})                       AS direct_af,
               COALESCE(SUM(a.payable_amount) FILTER (WHERE NOT {_UNATTRIBUTED}), 0) AS partner_amount
        FROM rapidmoney_assessment_fee_report a
        WHERE {_RANGE}
        GROUP BY 1 ORDER BY 1
    """, _params(d0, d1))
    return [{
        "day": str(r["day"])[:10],
        "partner_af": int(r["partner_af"] or 0),
        "direct_af": int(r["direct_af"] or 0),
        "partner_amount": float(r["partner_amount"] or 0),
    } for r in rows]


def partner_payouts(d0=None, d1=None, limit: int = 40) -> dict:
    """What each partner is owed, from the configured AF share.

    The share is a commercial term held in the rules, not a system fact, so
    this is an estimate of a liability and is labelled as one. A partner with
    no rule of its own falls to the '*' default; if there is no default
    either, its payout is reported as unset rather than as zero -- nobody
    should read "0" and conclude nothing is owed.
    """
    from app.services.rpm_money import current_rules

    rules = current_rules()
    shares = {str(r.get("channel", "*")).strip().lower(): r
              for r in (rules.get("af_share") or [])}
    default = shares.get("*")

    league = partner_league(d0, d1, limit)
    total, unset = 0.0, 0
    for row in league:
        cfg = shares.get((row["partner"] or "").lower(), default)
        pct = float(cfg.get("share_pct")) if cfg else None
        if pct is None:
            row["share_pct"] = None
            row["payout"] = None
            row["payout_basis"] = "no share configured"
            unset += 1
        else:
            row["share_pct"] = pct
            row["payout"] = round(row["af_amount"] * pct / 100, 2)
            row["payout_basis"] = "partner rule" if cfg is not default else "default (*)"
            total += row["payout"]

    return {
        "rows": league,
        "total_payout": round(total, 2),
        "unset_count": unset,
        "payout_days": rules.get("partner_payout_days"),
        "rules_version": rules.get("_version"),
    }
