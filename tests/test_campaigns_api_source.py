"""HTTP source (portal partner API) vs campaign-DB source: same analytics rows (no DB, mocked HTTP).

The fake campaign DB answers the worker's own source SQL from in-memory fixture
rows (raw phones); the fake HTTP session serves the SAME rows the way the
portal's partner API encodes them (phone -> phone_hash with the shared pepper,
numerics as strings, ISO dates, NDJSON with an {"_end"} trailer). Both runs go
through run_import into a recording fake analytics connection, and must insert
identical rows into every analytics table.
"""
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
import requests

from app.core import campaigns_api as API
from app.workers import campaigns_import as CI
from app.workers import rollup as W

PEPPER = "pep-test"
IST = timezone(timedelta(hours=5, minutes=30))
SYNC = datetime(2026, 12, 10, 13, 40, 1, 123456, tzinfo=IST)

# ── fixture campaign data (what the campaign DB holds / the SQL returns) ──
DAILY = [  # campaign_id, send_date, family, campaign_name, campaign_type, lender, total..failed, cost
    ("c1", date(2026, 12, 1), "F1", "F1_011226_Part1", "Lead", "Quick.Money", 100, 98, 90, 50, 10, 2, Decimal("123.45")),
    ("c2", date(2026, 12, 1), "F2", "F2_011226", "In-funnel", "Quick.Money", 50, 50, 45, 20, 5, 0, Decimal("60.00")),
    ("c3", date(2026, 12, 3), "F1", "F1_031226_Part1", "Lead", None, 10, 10, 9, 3, 1, 0, None),
    ("c4", date(2026, 12, 6), "F3", "F3_061226", "Lead", "Quick.Money", 0, 0, 0, 0, 0, 0, Decimal("0")),
]
TOUCHES = [  # campaign_id, phone (char(10)), touch_at, pri, family
    ("c1", "9000000001", datetime(2026, 12, 1, 10, 0, 1), 1, "F1"),
    ("c1", "9000000002", datetime(2026, 12, 1, 10, 0, 2, 500000), 2, "F1"),
    ("c1", "          ", datetime(2026, 12, 1, 10, 0, 3), 2, "F1"),     # blank phone: dropped on both sides
    ("c2", "9000000003", datetime(2026, 12, 1, 11, 0), 2, "F2"),
    ("c3", "9000000001", datetime(2026, 12, 3, 9, 30), 1, "F1"),
]
FUNNEL = [  # FUNNEL_ROWS_SQL columns
    ("c1", date(2026, 12, 1), "F1_011226_Part1", "F1", "Lead", Decimal("123.45"), 100, 90, 50, 11, 3, 2,
     Decimal("198.00"), 1, Decimal("5000.00"), 0, 1),
    ("c2", date(2026, 12, 1), "F2_011226", "F2", "In-funnel", Decimal("60.00"), 50, 45, 20, 5, 1, 0,
     Decimal("0"), 0, Decimal("0"), 1, 2),
    ("c3", date(2026, 12, 3), "F1_031226_Part1", "F1", "Lead", Decimal("0"), 10, 9, 3, 1, 0, 0,
     Decimal("0"), 0, Decimal("0"), 0, 1),
    ("c4", date(2026, 12, 6), "F3_061226", "F3", "Lead", Decimal("0"), 0, 0, 0, 0, 0, 0,
     Decimal("0"), 0, Decimal("0"), 0, 1),
]
EVENTS = [  # campaign_id, send_date, phone, user_id, event, at, amount, lender, first_time
    ("c1", date(2026, 12, 1), "9000000001", "u1                      ", "application",
     datetime(2026, 12, 1, 12, 0), None, None, True),
    ("c1", date(2026, 12, 1), "9000000001", "u1", "af_paid", datetime(2026, 12, 2, 9, 0, 0, 1), Decimal("99.00"),
     "FINTREE FINANCE PRIVATE LIMITED", True),
    ("c1", date(2026, 12, 1), "9000000002", None, "disbursed", datetime(2026, 12, 5, 18, 0), Decimal("5000.00"),
     "FINTREE FINANCE PRIVATE LIMITED", False),
    ("c2", date(2026, 12, 1), "9000000003", "u3", "rejected", datetime(2026, 12, 2, 8, 0), None, None, True),
    ("c3", date(2026, 12, 3), "9000000004", "u4", "application", datetime(2026, 12, 4, 8, 0), None, None, False),
]


def _ids_since(d, since):
    return [r[0] for r in DAILY if r[1] >= d]


# ── fake campaign DB (DbSource) ──
class _SrcCursor:
    itersize = 0

    def __init__(self):
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        if sql == CI.DAILY_SQL:
            self.rows = list(DAILY)
        elif sql == CI.TOUCHES_SQL:
            self.rows = [r for r in TOUCHES if r[0] in params["ids"]]
        elif sql == CI.FUNNEL_ROWS_SQL:
            d0, d1 = date.fromisoformat(params["d0"]), date.fromisoformat(params["d1"])
            self.rows = [r for r in FUNNEL if d0 <= r[1] <= d1]
        elif sql == CI.EVENTS_SQL:
            d0, d1 = date.fromisoformat(params["d0"]), date.fromisoformat(params["d1"])
            self.rows = [r for r in EVENTS if d0 <= r[1] <= d1]
        elif "FROM sync_runs" in sql:
            self.rows = [(SYNC,)]
        elif "min(send_date), max(send_date)" in sql:
            self.rows = [(min(r[1] for r in DAILY), max(r[1] for r in DAILY))]
        elif sql.startswith("SELECT campaign_id FROM campaigns WHERE send_date >="):
            self.rows = [(i,) for i in _ids_since(params[0], params[1])]
        elif sql.startswith("SET LOCAL"):
            self.rows = []
        else:
            raise AssertionError(f"unexpected source SQL: {sql[:80]}")

    def fetchall(self):
        out, self.rows = self.rows, []
        return out

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchmany(self, n):
        out, self.rows = self.rows[:n], self.rows[n:]
        return out

    def close(self):
        pass


class FakeSrc:
    def cursor(self, name=None):
        return _SrcCursor()

    def rollback(self):
        pass


# ── fake analytics connection (records what the worker writes) ──
class _DstCursor:
    def __init__(self, dst):
        self.dst = dst
        self.last = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.dst.sql.append(sql.split()[0])
        self.last = sql
        if sql.startswith("SAVEPOINT"):          # savepoint semantics for the recorded inserts
            self.dst.sp = {t: len(r) for t, r in self.dst.inserts.items()}
        elif sql.startswith("ROLLBACK TO SAVEPOINT"):
            self.dst.inserts = {t: r[:self.dst.sp.get(t, 0)] for t, r in self.dst.inserts.items()}

    def fetchone(self):
        return self.dst.watermark if "rollup_watermarks" in self.last else None

    def fetchall(self):
        if "FROM analytics.campaign_touches" in self.last:
            return [(c,) for c in self.dst.have_touches]
        if "FROM analytics.campaign_funnel" in self.last:
            return [(c,) for c in self.dst.have_funnel]
        return []


class FakeDst:
    def __init__(self, watermark=None, have=()):
        self.watermark = watermark
        self.have_touches = set(have)
        self.have_funnel = set(have)
        self.sql = []
        self.inserts = {}

    def cursor(self):
        return _DstCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(CI, "CAMPAIGN_PHONE_PEPPER", PEPPER)
    monkeypatch.setattr(W, "_db_now", lambda cur: datetime(2026, 12, 11, 9, 0, tzinfo=IST))
    monkeypatch.setattr(W, "refresh_campaign_family", lambda cur, where: 0)
    monkeypatch.setattr(W, "_mark_success", lambda cur, src, synced, n, backfilled: cur.dst.__dict__.update(
        marked=(src, synced, n, backfilled)))
    monkeypatch.setattr(CI, "_bump", lambda: None)
    monkeypatch.setattr(CI.time, "sleep", lambda s: None)
    monkeypatch.setattr(API.time, "sleep", lambda s: None)

    def rec(cur, sql, rows, *a, **k):
        table = sql.split("INSERT INTO ")[1].split()[0]
        cur.dst.inserts.setdefault(table, []).extend(rows)
    monkeypatch.setattr(CI, "execute_values", rec)


# ── fake portal API (encodes exactly like mis_portal/partner_api.py) ──
def _ph(p):
    p = (p or "").strip()
    return hashlib.sha256((p + PEPPER).encode()).hexdigest() if p else None


def _enc(v):
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


def _obj(cols, row, phone_col=None):
    return {("phone_hash" if c == phone_col else c): (_ph(v) if c == phone_col else _enc(v)) for c, v in zip(cols, row)}


DCOLS = [c for c, _ in API.DAILY_COLS]
TCOLS = ["campaign_id", "phone", "touch_at", "pri", "family"]
FCOLS = [c for c, _ in API.FUNNEL_COLS]
ECOLS = ["campaign_id", "send_date", "phone", "user_id", "event", "at", "amount", "lender", "first_time"]


class _Resp:
    def __init__(self, status, lines=None, payload=None, break_after=None):
        self.status_code, self.lines, self.payload, self.break_after = status, lines or [], payload, break_after
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self.payload

    def iter_lines(self):
        for i, ln in enumerate(self.lines):
            if self.break_after is not None and i == self.break_after:
                raise requests.exceptions.ChunkedEncodingError("connection broken")
            yield ln.encode()

    def close(self):
        pass


class FakePortal:
    def __init__(self, token="tok", pepper=PEPPER, break_touches_once=False, flaky_meta=0):
        self.token, self.pepper = token, pepper
        self.calls = []
        self.break_touches = break_touches_once
        self.flaky_meta = flaky_meta

    @staticmethod
    def _nd(objs, break_after=None):
        return _Resp(200, [json.dumps(o) for o in objs] + [json.dumps({"_end": True, "rows": len(objs)})],
                     break_after=break_after)

    def get(self, url, params=None, headers=None, stream=False, timeout=None):
        path = url.rsplit("/", 1)[1]
        self.calls.append((path, dict(params or {})))
        assert timeout is not None
        if headers.get("Authorization") != f"Bearer {self.token}":
            return _Resp(401, payload={"detail": "invalid or missing bearer token"})
        p = params or {}
        if path == "meta":
            if self.flaky_meta:
                self.flaky_meta -= 1
                raise requests.ConnectionError("refused")
            return _Resp(200, payload={
                "sync_time": SYNC.isoformat(), "min_send_date": min(r[1] for r in DAILY).isoformat(),
                "max_send_date": max(r[1] for r in DAILY).isoformat(),
                "pepper_check": hashlib.sha256(("0000000000" + self.pepper).encode()).hexdigest()})
        if path == "ids":
            return _Resp(200, payload={"campaign_ids": _ids_since(date.fromisoformat(p["send_date_from"]), None)})
        if path == "daily":
            return self._nd([_obj(DCOLS, r) for r in DAILY])
        if path == "touches":
            ids = p["ids"].split(",")
            objs = [_obj(TCOLS, r, "phone") for r in TOUCHES if r[0] in ids]
            if self.break_touches and len(objs) > 1:
                self.break_touches = False
                return self._nd(objs, break_after=1)
            return self._nd(objs)
        d0, d1 = date.fromisoformat(p["d0"]), date.fromisoformat(p["d1"])
        assert (d1 - d0).days < 120
        if path == "funnel":
            return self._nd([_obj(FCOLS, r) for r in FUNNEL if d0 <= r[1] <= d1])
        if path == "events":
            return self._nd([_obj(ECOLS, r, "phone") for r in EVENTS if d0 <= r[1] <= d1])
        raise AssertionError(path)


def _http(portal, **kw):
    return API.HttpSource("https://portal.example/quickmoney/api/partner/campaigns", "tok", session=portal,
                          window_days=kw.pop("window_days", 2), backoff=0, **kw)


def _norm(inserts):
    return {t: sorted(rows, key=repr) for t, rows in inserts.items()}


def test_http_mode_writes_same_rows_as_db_mode_full(patched):
    db, http = FakeDst(), FakeDst()
    out_db = CI.run_import(FakeSrc(), db, full=True, today=date(2026, 12, 11))
    portal = FakePortal(break_touches_once=True)       # one broken stream: rolled back and refetched
    out_http = CI.run_import(_http(portal), http, full=True, today=date(2026, 12, 11))
    assert out_db == out_http
    assert set(db.inserts) == {"analytics.campaign_daily", "analytics.campaign_touches", "_ci_hash",
                               "analytics.campaign_funnel", "analytics.campaign_events"}
    assert db.inserts == http.inserts            # same rows, same order, every table
    # exact types, not just equal-looking values
    assert [tuple(map(type, r)) for r in db.inserts["analytics.campaign_funnel"]] == \
           [tuple(map(type, r)) for r in http.inserts["analytics.campaign_funnel"]]
    assert db.marked == http.marked == ("campaigns", SYNC, out_db["campaign_funnel"] + out_db["campaign_events"]
                                        + out_db["campaign_touches"], True)
    assert out_http["campaign_touches"] == 4 and out_http["campaign_events"] == 5
    assert "ROLLBACK" in http.sql and "SAVEPOINT" not in db.sql   # savepoints only for the HTTP source
    # funnel / events fetched in <= 2-day windows covering 1..6 Dec exactly once
    wins = [(c[1]["d0"], c[1]["d1"]) for c in portal.calls if c[0] == "funnel"]
    assert wins == [("2026-12-01", "2026-12-02"), ("2026-12-03", "2026-12-04"), ("2026-12-05", "2026-12-06")]
    # no raw phone ever requested or written
    assert not any("9000000001" in repr(r) for rows in http.inserts.values() for r in rows)


def test_http_mode_incremental_same_as_db_mode(patched):
    wm = (datetime(2026, 12, 10, tzinfo=IST), datetime(2026, 12, 10, 12, 0, tzinfo=IST), datetime(2026, 12, 1, tzinfo=IST))
    db, http = FakeDst(wm, have={"c1", "c2", "c3", "c4"}), FakeDst(wm, have={"c1", "c2", "c3", "c4"})
    out_db = CI.run_import(FakeSrc(), db, today=date(2026, 12, 15))
    portal = FakePortal()
    out_http = CI.run_import(_http(portal, window_days=7), http, today=date(2026, 12, 15))
    assert out_db == out_http and out_db["recomputed_from"] == "2026-12-05"
    assert _norm(db.inserts) == _norm(http.inserts)
    ids_call = next(c for c in portal.calls if c[0] == "ids")[1]
    assert ids_call["send_date_from"] == "2026-12-02" and ids_call["contacts_synced_since"].startswith("2026-12-10T10:00")


def test_pepper_mismatch_or_missing_refused(patched):
    with pytest.raises(API.CampaignsApiError, match="differs"):
        CI.run_import(_http(FakePortal(pepper="other")), FakeDst(), full=True)
    p = FakePortal()
    p.get_orig = p.get

    def no_pepper(url, **kw):
        r = p.get_orig(url, **kw)
        if url.endswith("/meta"):
            r.payload["pepper_check"] = None
        return r
    p.get = no_pepper
    with pytest.raises(API.CampaignsApiError, match="no phone pepper"):
        CI.run_import(_http(p), FakeDst(), full=True)


def test_bad_token_not_retried_and_transient_errors_retried(patched):
    portal = FakePortal(token="right")
    with pytest.raises(API.CampaignsApiError, match="401"):
        _http(portal).meta()
    assert len(portal.calls) == 1
    portal = FakePortal(flaky_meta=2)
    assert _http(portal).meta()["min_send_date"] == "2026-12-01"
    assert len(portal.calls) == 3


def test_stream_without_trailer_is_incomplete(patched):
    src = _http(FakePortal())
    src.session.get = lambda url, **kw: _Resp(200, [json.dumps(_obj(DCOLS, DAILY[0]))])
    with pytest.raises(API.CampaignsApiError, match="without trailer"):
        src.daily()


def test_configured_requires_url_and_token(monkeypatch):
    monkeypatch.setattr(API, "CAMPAIGNS_API_URL", "https://x/api/partner/campaigns")
    monkeypatch.setattr(API, "CAMPAIGNS_API_TOKEN", "")
    assert not API.is_configured()
    monkeypatch.setattr(API, "CAMPAIGNS_API_TOKEN", "t")
    assert API.is_configured()
