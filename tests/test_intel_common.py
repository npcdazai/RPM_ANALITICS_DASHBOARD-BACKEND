"""Shared Lending-Intelligence plumbing: bound parameters, filter validation,
cache keys. No database (meta lists and rules are faked)."""
import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.routers import _intel_common as C
from app.services._sql import intel as I

EVIL = "x'; DROP TABLE qcm.app_users; --"

RULES = {
    "af_share": [{"channel": "*", "share_pct": 50.0, "window_days": 30, "effective_from": "2026-01-01"},
                 {"channel": EVIL, "share_pct": 40.0, "window_days": 20, "effective_from": "2026-10-01"}],
    "direct_channels": [EVIL],
    "lenders": [{"lender": EVIL, "client_share_pct": 3.5, "effective_from": "2026-01-01", "settle_days": 14}],
    "gst_pct": 18.0, "partner_payout_days": 15,
}


def test_filters_and_rules_are_bound_never_interpolated():
    f = {"d0": "2026-10-01", "d1": "2026-10-31", "basis": "event", "dim": "channel",
         "channel": EVIL, "lf": EVIL}
    b = I.Binder(I.base_params(f))
    sql = I.enriched_cte(f, RULES, b, where=I.window_sql("event")) + I.agg_select("event")
    assert "DROP TABLE" not in sql
    assert EVIL in b.params.values()
    assert [EVIL] in b.params.values()          # direct channels as an array parameter
    assert "%(d0)s" in sql and "%(d1)s" in sql


def test_lender_none_filter_and_family_dimension():
    b = I.Binder()
    sql = I.filters_sql({"lf": "none", "dim": "campaign_family", "channel": "Fam A"}, b)
    assert "f.lender IS NULL" in sql and "f.campaign_family = %(b1)s" in sql
    assert b.params == {"b1": "Fam A"}


def test_share_priority_specific_over_star():
    b = I.Binder()
    share, _ = I._share_exprs(RULES, b, "f")
    # the channel-specific term is tested first (highest priority)
    first = share.index("WHEN")
    assert "f.channel =" in share[first: share.index("THEN")]


def test_finish_agg_rates_and_costs():
    row = {"signups": 10, "af_paid": 4, "af_amount": 400, "disbursed": 2, "principal": 20000,
           "qm_commission": 1000, "partner_share": 100, "c_sig": 10, "c_af": 4, "c_af_dis": 1, "c_dis": 1}
    rules = {"costs": {"per_signup": 1, "per_af": 2, "per_disbursal": 10, "overhead_per_month": 300,
                       "include_whatsapp_cost": False}}
    o = I.finish_agg(row, "2026-10-01", "2026-10-10", rules, whatsapp_cost=999)
    assert o["signup_to_af"] == 40.0 and o["af_to_disb"] == 25.0 and o["avg_ticket"] == 10000
    assert o["whatsapp_cost"] == 0.0                     # include_whatsapp_cost False
    assert o["direct_cost"] == 10 + 8 + 20
    assert o["overhead"] == 100.0                        # 300 / 30 × 10 days
    assert o["contribution"] == 1400 - 100 - 38
    assert I.finish_agg({}, "2026-10-01", "2026-10-01")["af_to_disb"] is None


def _req(qs: str) -> Request:
    return Request({"type": "http", "query_string": qs.encode(), "headers": [], "method": "GET", "path": "/"})


@pytest.fixture()
def fake_meta(monkeypatch):
    monkeypatch.setattr(C, "meta_lists", lambda: {"channels": ["cready", "unknown"], "families": ["Fam A"],
                                                  "lenders": ["FINTREE FINANCE PRIVATE LIMITED"]})
    monkeypatch.setattr(C.R, "version", lambda: 7)


def test_resolve_filters_portal_shape(fake_meta):
    f = C.resolve_filters(_req("from=2026-10-01&to=2026-10-05&basis=event&channel=cready&lf=fintree"))
    assert f == {"d0": "2026-10-01", "d1": "2026-10-05", "basis": "event", "dim": "channel",
                 "dim_label": "Channel", "channel": "cready", "lf": "FINTREE FINANCE PRIVATE LIMITED"}
    f = C.resolve_filters(_req("date_from=2026-10-01&date_to=2026-10-01&view=family&channel=Fam+A&lf=none"))
    assert f["dim"] == "campaign_family" and f["channel"] == "Fam A" and f["lf"] == "none"


@pytest.mark.parametrize("qs", ["channel=nope", "lf=somebank", "bogus=1", "view=family&channel=cready",
                                "mode=sideways"])
def test_resolve_filters_rejects_unknown_values(fake_meta, qs):
    with pytest.raises(HTTPException) as e:
        C.resolve_filters(_req(qs), {"mode": C.choice("top", "bottom")})
    assert e.value.status_code == 422


def test_resolve_filters_bad_date_and_range(fake_meta):
    with pytest.raises(HTTPException) as e:
        C.resolve_filters(_req("date_from=2026-13-01"))
    assert e.value.status_code == 400
    with pytest.raises(HTTPException):
        C.resolve_filters(_req("date_from=2026-01-01&date_to=2026-03-01"), max_days=31)


def test_key_of_covers_every_value_and_rules_version(fake_meta, monkeypatch):
    f = C.resolve_filters(_req("date_from=2026-10-01&date_to=2026-10-31"))
    k1 = C.key_of(f)
    assert k1.startswith("r7_")
    assert C.key_of({**f, "basis": "event"}) != k1
    assert C.key_of({**f, "mode": "bottom"}) != k1
    monkeypatch.setattr(C.R, "version", lambda: 8)
    assert C.key_of(f) != k1
