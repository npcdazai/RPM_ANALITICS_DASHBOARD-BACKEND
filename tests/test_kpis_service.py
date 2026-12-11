"""KPI explorer: pure logic (no database)."""
from datetime import date

import pytest
from fastapi import HTTPException

from app.repositories import kpis as repo
from app.routers import kpis as router
from app.services import kpis as svc


def test_previous_period_is_same_length_and_adjacent():
    p = svc.Period(date(2026, 11, 1), date(2026, 11, 30))
    assert p.days == 30
    assert p.prev == svc.Period(date(2026, 10, 2), date(2026, 10, 31))
    assert len(p.dates()) == 30 and p.dates()[-1] == date(2026, 11, 30)


def test_range_limit_and_defaults():
    with pytest.raises(HTTPException):
        svc.make_period("2025-01-01", "2026-12-01")
    p = svc.make_period(None, "2026-12-01")
    assert p.days == 30 and p.d1 == date(2026, 12, 1)


def test_ratio_value_and_change():
    conv = svc.KPIS["fee_conversion"]
    assert svc._value(conv, 30, 120) == 25.0
    assert svc._value(conv, 5, 0) is None
    ch = svc._change(conv, 25.0, 20.0)
    assert ch["change_pp"] == 5.0 and ch["change_pct"] == 25.0
    ticket = svc.KPIS["avg_ticket"]
    assert svc._value(ticket, 60000, 10) == 6000


def test_status_respects_direction_and_target():
    fees, rej = svc.KPIS["fees"], svc.KPIS["rejection_rate"]
    assert svc._status(fees, {"change_pct": 10, "change_pp": None}, None) == "good"
    assert svc._status(fees, {"change_pct": -10, "change_pp": None}, None) == "bad"
    assert svc._status(fees, {"change_pct": 0, "change_pp": None}, None) == "warn"
    assert svc._status(fees, {"change_pct": None, "change_pp": None}, None) == "neutral"
    # lower is better: a rising rejection rate is bad
    assert svc._status(rej, {"change_pct": 40, "change_pp": 5}, None) == "bad"
    assert svc._status(rej, {"change_pct": -40, "change_pp": -5}, None) == "good"
    # a target decides when present
    assert svc._status(fees, {"change_pct": -50, "change_pp": None}, 101) == "good"
    assert svc._status(fees, {"change_pct": 50, "change_pp": None}, 80) == "bad"


def test_formatting():
    assert svc._indian(12345678) == "1,23,45,678"
    assert svc._indian(999) == "999"
    assert svc.fmt(svc.KPIS["collections"], 28103659) == "₹2.81 Cr"
    assert svc.fmt(svc.KPIS["fee_conversion"], 29.61) == "29.6%"


def test_catalogue_is_consistent():
    for k in svc.KPIS.values():
        for m in k.measures:
            assert m in repo.ROLLUP_MEASURES or m in repo.JF_MEASURES, (k.key, m)
        for r in k.related:
            assert r in svc.KPIS, (k.key, r)
    assert not svc.KPIS["profiles"].has_breakdowns
    assert svc.KPIS["fees"].has_breakdowns


def test_drivers_skip_placeholders():
    fees = svc.KPIS["fees"]
    items = [{"value": "Not captured", "delta": 900, "share": 90.0},
             {"value": "cready / whatsapp", "delta": 50, "share": 70.0}]
    out = svc._drivers(fees, {"channel": items})
    assert "Not captured" not in " ".join(i["text"] for i in out)
    assert any("cready / whatsapp" in i["text"] for i in out)


def test_filter_sql_is_parameterised():
    where, params = repo._filter_sql({"region": "Maharashtra", "segment": None, "channel": "x'; DROP"},
                                     ("lender", "FINTREE"))
    assert "DROP" not in where and "FINTREE" not in where and where.count("%(f") == 3
    assert sorted(params.values()) == ["FINTREE", "Maharashtra", "x'; DROP"]


def test_router_validation():
    with pytest.raises(HTTPException):
        router._filters(None, "VIP", None)
    with pytest.raises(HTTPException):
        router._filters("x" * 500, None, None)
    assert router._filters(" Maharashtra ", "", None) == {"region": "Maharashtra", "segment": None, "channel": None}


def test_n8_one_source_rollup_only_for_profiles(monkeypatch):
    """N8 (11-Dec-2026): measures journey_facts has never come from the rollup."""
    from datetime import date as _d
    from app.repositories import kpis as krepo
    from app.services import kpis as ksvc
    asked = {}
    monkeypatch.setattr(krepo, "fetch_rollup_daily", lambda metrics, lo, hi: asked.setdefault("m", set(metrics)) and {})
    out = ksvc._daily_from_rollup({"signups", "fees", "profiles", "disbursals"}, _d(2026, 12, 1), _d(2026, 12, 9))
    assert asked["m"] == {"kyc_profiles"} and set(out) == {"profiles"}
