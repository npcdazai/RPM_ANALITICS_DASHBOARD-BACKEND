"""Queued Lending-Intelligence exports: queue round trip and the Excel writer.
No database, no real Redis (a tiny in-memory stand-in)."""
import json

import pytest

from app.core import cache
from app.services import export_jobs as X


class FakeRedis:
    def __init__(self):
        self.h, self.lists = {}, {}

    def hset(self, key, mapping):
        self.h.setdefault(key, {}).update(mapping)

    def hgetall(self, key):
        return dict(self.h.get(key, {}))

    def expire(self, key, ttl):
        return True

    def lpush(self, key, v):
        self.lists.setdefault(key, []).insert(0, v)

    def brpop(self, key, timeout=0):
        lst = self.lists.get(key) or []
        return (key, lst.pop()) if lst else None


@pytest.fixture()
def fake_queue(monkeypatch, tmp_path):
    monkeypatch.setattr(cache, "_client", FakeRedis())
    monkeypatch.setattr(cache, "_redis_ok", True)
    monkeypatch.setattr(X, "EXPORT_DIR", tmp_path)
    return tmp_path


PAGE = {
    "kpis": [{"label": "Signups", "value": 12, "fmt": "int", "note": "n"},
             {"label": "AF: fresh | repeat", "value": "3 | 1", "fmt": "text", "note": ""}],
    "needs": [{"item": "Collection target", "why": "empty", "how": "enter it"}],
    "sections": [
        {"type": "table", "title": "Channel ledger", "columns": [
            {"key": "name", "label": "Channel", "fmt": "text"},
            {"key": "signups", "label": "Signups", "fmt": "int"},
            {"key": "signup_to_af", "label": "Signup→AF", "fmt": "pct"}],
         "rows": [{"name": "cready", "signups": 7, "signup_to_af": 28.57}],
         "total": {"name": "Total", "signups": 12, "signup_to_af": 25.0}},
        {"type": "lines", "title": "Daily: activity / AF", "x": "date",
         "series": [["signups", "Signups"]], "rows": [{"date": "01 Oct", "signups": 3}]},
        {"type": "table", "title": "Channel ledger", "columns": [{"key": "name", "label": "X", "fmt": "text"}],
         "rows": []},
    ],
}


def test_queue_round_trip_builds_xlsx(fake_queue, monkeypatch):
    monkeypatch.setattr(X, "page_data", lambda page, f: PAGE)
    job = X.enqueue("channels", {"d0": "2026-10-01", "d1": "2026-10-31"}, "alice")
    assert X.get_job(job)["status"] == "queued"
    assert X.next_job() == job
    X.run_job(job)
    done = X.get_job(job)
    assert done["status"] == "done", done
    path = X.file_path(done)
    assert path is not None and path.suffix == ".xlsx"

    import zipfile
    with zipfile.ZipFile(path) as z:
        wb = z.read("xl/workbook.xml").decode()
    # Summary + three section sheets; ':' / '/' removed; duplicate title renamed.
    for name in ("Summary", "Channel ledger", "Daily  activity   AF", "Channel ledger 2"):
        assert f'name="{name}"' in wb


def test_failed_job_is_recorded(fake_queue, monkeypatch):
    def boom(page, f):
        raise RuntimeError("db down")
    monkeypatch.setattr(X, "page_data", boom)
    job = X.enqueue("channels", {}, "alice")
    X.run_job(X.next_job())
    j = X.get_job(job)
    assert j["status"] == "failed" and "db down" in j["error"]
    assert X.file_path(j) is None


def test_job_ids_and_file_names_are_validated(fake_queue):
    assert X.get_job("../../etc/passwd") is None
    assert X.file_path({"file": "../secret.xlsx"}) is None


def test_queue_unavailable_without_redis(monkeypatch):
    monkeypatch.setattr(cache, "_redis_ok", False)
    with pytest.raises(X.QueueUnavailable):
        X.enqueue("channels", {}, "alice")


def test_cleanup_removes_old_files(fake_queue):
    old = fake_queue / ("a" * 32 + ".xlsx")
    old.write_bytes(b"x")
    import os
    os.utime(old, (0, 0))
    assert X.cleanup() == 1 and not old.exists()


def test_leads_csv(fake_queue, monkeypatch):
    import sys
    import types
    fake = types.ModuleType("app.services.intel_leads")
    fake.iter_csv_rows = lambda f: iter([{"journey_id": "j1", "phone": "98XXXXXX10"},
                                         {"journey_id": "j2", "phone": "97XXXXXX11"}])
    monkeypatch.setitem(sys.modules, "app.services.intel_leads", fake)
    import app.services as pkg
    monkeypatch.setattr(pkg, "intel_leads", fake, raising=False)
    job = X.enqueue(X.LEADS_CSV, {"d0": "2026-10-01", "d1": "2026-10-02"}, "bob")
    X.run_job(X.next_job())
    j = X.get_job(job)
    assert j["status"] == "done" and j["rows"] == "2"
    text = X.file_path(j).read_text(encoding="utf-8-sig")
    assert text.splitlines()[0] == "journey_id,phone"
    assert json.dumps(j)  # serialisable status
