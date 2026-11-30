"""Workers exit cleanly on pm2 stop/restart (SIGINT -> KeyboardInterrupt), and
the campaigns worker idles quietly when its DB is not configured."""
import logging

import pytest

from app.workers import campaigns_import, exports


def _interrupt(*_a, **_k):
    raise KeyboardInterrupt


def test_campaigns_idle_when_unconfigured_then_clean_stop(monkeypatch, caplog):
    from app.core import campaigns_db
    monkeypatch.setattr(campaigns_db, "is_configured", lambda: False)
    monkeypatch.setattr(campaigns_import, "_once",
                        lambda full: pytest.fail("must not try to import without a campaign DB"))
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        if len(sleeps) == 3:
            raise KeyboardInterrupt
    monkeypatch.setattr(campaigns_import.time, "sleep", sleep)
    caplog.set_level(logging.INFO, logger="rpm.campaigns_import")
    assert campaigns_import.main(["run"]) == 0
    msgs = [r for r in caplog.records if r.name == "rpm.campaigns_import"]
    assert sum("idle" in r.getMessage() for r in msgs) == 1          # warned once, not every pass
    assert not [r for r in msgs if r.levelno >= logging.ERROR]
    assert any("stopped" in r.getMessage() for r in msgs)


def test_campaigns_configured_still_imports(monkeypatch):
    from app.core import campaigns_db
    monkeypatch.setattr(campaigns_db, "is_configured", lambda: True)
    calls = []
    monkeypatch.setattr(campaigns_import, "_once", lambda full: calls.append(full) or {"ok": 1})
    monkeypatch.setattr(campaigns_import.time, "sleep", _interrupt)
    assert campaigns_import.main(["run"]) == 0
    assert calls == [False]


def test_exports_clean_stop(monkeypatch):
    monkeypatch.setattr(exports.X, "next_job", _interrupt)
    assert exports.main(["run"]) == 0
