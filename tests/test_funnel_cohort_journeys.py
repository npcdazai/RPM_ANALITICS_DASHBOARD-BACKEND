"""11-Dec-2026: legacy Conversion Funnel cohort = journeys started in the
range at their furthest point; AF from payments (N2, N6, N10). No DB."""
from app.repositories import funnel as repo
from app.services import funnel as svc


def _capture(monkeypatch):
    seen = []
    monkeypatch.setattr(repo, "run_query", lambda sql, params=None: seen.append((sql, params)) or [])
    return seen


def test_cohort_is_journeys_started_not_core_users(monkeypatch):
    seen = _capture(monkeypatch)
    repo.fetch_stages_cohort("2026-12-01", "2026-12-09", [c for c, _ in svc.STAGES])
    sql, params = seen[0]
    assert "FROM journey_workflows w" in sql and "w.created_at >= %(date_from)s::date" in sql
    assert "core_users" not in sql
    assert "LIMIT 1" not in sql                                   # no "latest journey only"
    assert "billing_payments" in sql and "is_simulation" in sql   # AF from payments
    assert "billing_assessment_fees" not in sql
    assert "l.status IN ('active', 'closed', 'overdue')" in sql   # disbursed = any genuinely disbursed loan
    assert "6aa157ddb09d568f28833d2e" in sql                      # test user excluded
    assert params["af_idx"] == 3 and params["n_stages"] == len(svc.STAGES)


def test_activity_and_counts_af_from_payments(monkeypatch):
    seen = _capture(monkeypatch)
    monkeypatch.setattr(repo.rollups, "signups_count", lambda a, b: 1)
    monkeypatch.setattr(repo.rollups, "activity_steps", lambda a, b: [])
    repo.fetch_activity("2026-12-01", "2026-12-09")
    try:
        repo.fetch_counts_fees("2026-12-01", "2026-12-09")
    except IndexError:
        pass
    for sql, _ in seen:
        assert "assessment_fee_confirmed" not in sql
    assert "b.completed_at" in seen[0][0]
    assert "completed_at >= '2026-12-01'" in seen[1][0]


def test_monthly_fees_by_payment_month():
    assert "completed_at" in repo._SQL_MONTHLY_FEES and "billing_payments" in repo._SQL_MONTHLY_FEES
