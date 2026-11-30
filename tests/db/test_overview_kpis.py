"""overview.fetch_kpis: the one-pass-per-table query returns exactly what the
original eight scalar subqueries returned, for every platform filter.
Local disposable fixture DB only."""
import pytest

from app.core.database import run_query
from app.repositories import overview, rollups
from app.services._sql.platform import platform_cte

# The query fetch_kpis ran before it was collapsed (kept verbatim as the oracle).
_OLD = """
    {cte}
    SELECT
        (SELECT COUNT(*) FROM core_users WHERE 1=1 {pf_ph}) AS total_signups,
        (SELECT COUNT(*) FROM kyc_profiles WHERE 1=1 {pf_uid}) AS total_kyc,
        (SELECT COUNT(*) FROM billing_assessment_fees
         WHERE assessment_fee_confirmed = true AND processing_fee_paid_at IS NOT NULL {pf_uid}) AS total_fees,
        (SELECT COALESCE(SUM(assessment_fee_amount), 0) FROM billing_assessment_fees
         WHERE assessment_fee_confirmed = true AND processing_fee_paid_at IS NOT NULL {pf_uid}) AS total_fees_amt,
        (SELECT COUNT(*) FROM lending_loan_disbursements
         WHERE status = 'completed' AND disbursed_at IS NOT NULL {pf_lid}) AS total_disb,
        (SELECT COALESCE(SUM(amount), 0) FROM lending_loan_disbursements
         WHERE status = 'completed' AND disbursed_at IS NOT NULL {pf_lid}) AS total_disb_amt,
        (SELECT COALESCE(SUM(net_disbursed_amount), 0) FROM lending_loan_disbursements
         WHERE status = 'completed' AND disbursed_at IS NOT NULL {pf_lid}) AS total_net,
        (SELECT COUNT(*) FROM lending_loan_disbursements
         WHERE status='pending' {pf_lid}) AS pending
"""


@pytest.mark.parametrize("platform", ["all", "app", "web"])
def test_fetch_kpis_matches_old_subqueries(fixture_db, monkeypatch, platform):
    monkeypatch.setenv("ANALYTICS_ROLLUPS_ENABLED", "0")   # live path
    rollups.reset_state()
    cte, pf_ph, pf_uid, pf_lid = platform_cte(platform)
    old = run_query(_OLD.format(cte=cte, pf_ph=pf_ph, pf_uid=pf_uid, pf_lid=pf_lid))[0]
    new = overview.fetch_kpis(cte, pf_ph, pf_uid, pf_lid)
    assert {k: (type(v).__name__, v) for k, v in new.items()} == \
           {k: (type(v).__name__, v) for k, v in old.items()}
    assert old["total_signups"] > 0
