"""KYC — Python logic. See docs/architecture/three-layer-refactor.md §5.

`summary()` calls `kpis()` service-to-service — POR §5 trap 2
(original kyc.py:14 was a router→router call).

Two month-join loops exist (summary + monthly_conversion). They differ
only by sort order: summary is ascending, monthly_conversion is
descending. Kept as separate code paths so the shape of each payload
is unchanged.
"""
from app.repositories import kyc as repo
from app.utils.dates import parse_range
from app.utils.serializers import serialize_rows as _serialize


def kpis() -> dict:
    """Backs /kpis; also called by summary()."""
    total_users, total_kyc = repo.fetch_user_kyc_totals()
    kyc_rate = (total_kyc / total_users * 100) if total_users > 0 else 0
    not_started = total_users - total_kyc
    return {
        "total_users": total_users,
        "total_kyc": total_kyc,
        "kyc_rate": round(kyc_rate, 1),
        "not_started": not_started,
    }


def monthly_signups() -> list[dict]:
    return _serialize(repo.fetch_monthly_signups())


def monthly_kyc() -> list[dict]:
    return _serialize(repo.fetch_monthly_kyc())


def monthly_conversion() -> list[dict]:
    """Monthly sign-ups vs KYC, sorted DESCENDING by month."""
    signups = repo.fetch_monthly_signups()
    kyc = repo.fetch_monthly_kyc()

    signup_map = {r["month"]: r["cnt"] for r in signups}
    kyc_map = {r["month"]: r["cnt"] for r in kyc}
    all_months = sorted(set(list(signup_map.keys()) + list(kyc_map.keys())), reverse=True)

    result = []
    for m in all_months:
        s = signup_map.get(m, 0)
        k = kyc_map.get(m, 0)
        conv = round(k / s * 100, 1) if s > 0 else 0
        result.append({
            "month": m,
            "signups": s,
            "kyc": k,
            "conversion": conv,
            "not_started": s - k,
        })
    return result


def summary(date_from: str | None = None, date_to: str | None = None) -> dict:
    """Backs /summary. Calls kpis() service-to-service.

    Note: this builds an ASCENDING month-comparison, unlike monthly_conversion
    which builds descending. Shapes are otherwise identical — do not merge.
    """
    k = kpis()
    if date_from or date_to:      # N12 (11-Dec-2026): totals for the IST range, monthly rows clipped to it
        d0, d1 = parse_range(date_from, date_to, default_days=30)
        users, kyc_n = repo.fetch_range_totals(d0, d1)
        k = {"total_users": users, "total_kyc": kyc_n,
             "kyc_rate": round(kyc_n / users * 100, 1) if users else 0, "not_started": users - kyc_n,
             "range": {"from": d0.isoformat(), "to": d1.isoformat()}}
        m0, m1 = d0.isoformat()[:7], d1.isoformat()[:7]
    else:
        m0, m1 = "0000-00", "9999-99"

    kyc_rows = [r for r in repo.fetch_monthly_kyc() if m0 <= r["month"] <= m1]

    signups = repo.fetch_monthly_signups()
    kyc = repo.fetch_monthly_kyc()

    signup_map = {r["month"]: r["cnt"] for r in signups}
    kyc_map = {r["month"]: r["cnt"] for r in kyc}
    all_months = sorted(m for m in set(list(signup_map.keys()) + list(kyc_map.keys())) if m0 <= m <= m1)

    monthly_comparison = []
    for m in all_months:
        s = signup_map.get(m, 0)
        kk = kyc_map.get(m, 0)
        conv = round(kk / s * 100, 1) if s > 0 else 0
        monthly_comparison.append({
            "month": m,
            "signups": s,
            "kyc": kk,
            "conversion": conv,
            "not_started": s - kk,
        })

    return {
        **k,
        "kyc_monthly": _serialize(kyc_rows),
        "monthly_comparison": monthly_comparison,
    }
