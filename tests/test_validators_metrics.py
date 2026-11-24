"""Input validation (cache-key hygiene) and metrics helpers."""
import json
import logging

import pytest
from fastapi import HTTPException

from app.core import metrics
from app.routers import executive_overview as eo_router
from app.utils.validators import (PLATFORMS, check_max_range, clean_choice, clean_lender)


def test_platform_choice():
    assert clean_choice(None, PLATFORMS, "platform", "all") == "all"
    assert clean_choice("WEB", PLATFORMS, "platform", "all") == "web"
    with pytest.raises(HTTPException) as e:
        clean_choice("web2", PLATFORMS, "platform", "all")
    assert e.value.status_code == 400


@pytest.mark.parametrize("ok", ["all", "fintree", "Ruloans", "abc finance & co.", None, ""])
def test_lender_ok(ok):
    assert clean_lender(ok) in ("all", (ok or "all").lower())


@pytest.mark.parametrize("bad", ["fin%tree", "a_b", "x' OR '1'='1", "a" * 61, "-leading"])
def test_lender_rejected(bad):
    with pytest.raises(HTTPException):
        clean_lender(bad)


def test_range_cap():
    check_max_range("2026-01-01", "2027-02-05")
    with pytest.raises(HTTPException):
        check_max_range("2025-01-01", "2026-11-24")


def test_exec_overview_filters():
    d0, d1, basis = eo_router._resolve_filters("2026-11-01", "2026-11-24", "weird")
    assert (d0, d1, basis) == ("2026-11-01", "2026-11-24", "cohort")
    with pytest.raises(HTTPException):
        eo_router._resolve_filters("2020-01-01", "2026-11-24", "cohort")


def test_sql_shape_strips_literals():
    sql = "SELECT * FROM t WHERE d >= '2026-10-01'::date AND lender LIKE '%fintree%' AND n > 42"
    shaped = metrics.sql_shape(sql)
    assert "2026" not in shaped and "fintree" not in shaped and "42" not in shaped
    assert metrics.sql_fingerprint(sql) == metrics.sql_fingerprint(sql.replace("42", "7"))


def test_slow_query_log_has_no_params_or_literals(caplog, monkeypatch):
    monkeypatch.setattr(metrics, "SLOW_QUERY_MS", 0)
    with caplog.at_level(logging.WARNING, logger="rpm.slowquery"):
        metrics.observe_query("read", "SELECT 1 FROM core_users WHERE phone_number = '9000000001'",
                              0.01, 1, "repo.fn")
    rec = json.loads(caplog.records[-1].getMessage())
    assert rec["event"] == "slow_query" and rec["caller"] == "repo.fn"
    assert "9000000001" not in caplog.text


def test_metrics_render():
    body, ctype = metrics.render()
    assert b"qm_http_request_duration_seconds" in body and "text/plain" in ctype
