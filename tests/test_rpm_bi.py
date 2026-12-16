"""Offline unit tests for RapidMoney Enterprise BI suite (no live DB required)."""
from __future__ import annotations

from app.services import rpm_bi as bi
from app.services import rpm_explorer as exp
from app.services import rpm_filters as flt


def test_journey_steps_ordered_and_unique():
    keys = [k for k, _ in flt.JOURNEY_STEPS]
    assert len(keys) == 17
    assert len(set(keys)) == 17
    assert keys[0] == "login_signup"
    assert keys[-1] == "disbursement"
    assert flt.STEP_ORDER["assessment_fee_payment"] < flt.STEP_ORDER["loan_application"]
    assert flt.STEP_ORDER["loan_application"] < flt.STEP_ORDER["disbursement"]


def test_filter_parser_and_sql_parameterization():
    f = flt.parse_bi_filter(
        date_from="2026-12-01",
        date_to="2026-12-15",
        compare_mode="prev_period",
        lenders="RULOANS FINANCIAL SERVICES P LTD, FINTREE FINANCE PRIVATE LIMITED",
        states="FakeInjectedState,Maharashtra",
        emp_types="Salaried",
        platforms="web,app",
        loan_amt_min=5000,
        loan_amt_max=15000,
        rejection_reason="credit'; DROP TABLE users;--",
        customer_type="returning",
    )
    assert f.lenders == ("RULOANS FINANCIAL SERVICES P LTD", "FINTREE FINANCE PRIVATE LIMITED")
    assert f.states == ("FakeInjectedState", "Maharashtra")
    assert f.compare_mode == "prev_period"

    w_sql = flt.wf_clauses(f)
    l_sql = flt.loan_clauses(f)
    # User values must never be interpolated directly into SQL text
    assert "DROP TABLE" not in w_sql
    assert "DROP TABLE" not in l_sql
    assert "FakeInjectedState" not in w_sql
    assert "%(rejection_reason)s" in w_sql
    assert "%(states)s" in w_sql

    params = flt.base_sql_params(f)
    assert params["disb_states"] == ["active", "closed", "overdue"]
    assert params["loan_amt_min"] == 5000
    assert flt.comparison_window(f) == ("2026-11-16", "2026-11-30")


def test_state_and_emp_normalization_sql():
    s_expr = flt.state_norm_sql("av.state")
    assert "UPPER(BTRIM(av.state)) = 'MH' THEN 'Maharashtra'" in s_expr
    assert "UPPER(BTRIM(av.state)) = 'TG' THEN 'Telangana'" in s_expr
    e_expr = flt.emp_norm_sql("ke.employment_type")
    assert "'Self-Employed'" in e_expr
    assert "'Salaried'" in e_expr


def test_delta_polarity_and_rate_units():
    # Rejection rate decrease is better=True and moves in pp
    d_rej = bi._delta(12.5, 16.0, "rejection_pct")
    assert d_rej == {"previous": 16.0, "change": -3.5, "unit": "pp", "better": True}

    # Overdue increase is better=False and moves in %
    d_disb = bi._delta(120, 100, "disbursed")
    assert d_disb == {"previous": 100.0, "change": 20.0, "unit": "%", "better": True}

    # Zero prior denominator returns None cleanly (never ZeroDivisionError or fake 0%)
    assert bi._delta(10, 0, "disbursed") is None
    assert bi._delta(None, 10, "disbursed") is None


def test_repayment_history_deduplication_and_utc_to_ist():
    raw = [
        {"status": "completed", "completed_at": "2026-12-10T10:00:00Z", "amount": 5500, "transaction_id": "T1"},
        {"status": "completed", "completed_at": "2026-12-10T10:00:00Z", "amount": 5500, "transaction_id": "T1"},
        {"status": "pending", "completed_at": None, "amount": 5500, "transaction_id": "T2"},
    ]
    cleaned = exp._repayment_entries_clean(raw)
    assert len(cleaned) == 1
    assert cleaned[0]["amount"] == 5500.0
    # 10:00 UTC == 15:30 IST
    assert cleaned[0]["completed_at_ist"] == "2026-12-10 15:30:00"


def test_pii_redaction_and_search_safety():
    rows = [{"rejection_reason": "Contact 9876543210 or user@test.com / PAN ABCDE1234F"}]
    out = exp._clean_rows(rows)
    txt = out[0]["rejection_reason"]
    assert "9876543210" not in txt
    assert "ABCDE1234F" not in txt
    assert "user@test.com" not in txt
    assert "***3210" in txt
