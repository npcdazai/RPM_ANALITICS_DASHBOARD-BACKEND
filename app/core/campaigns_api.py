"""
HTTP source for the WhatsApp campaign import: the MIS portal's read-only,
token-protected partner API (portal module partner_api.py, mounted at
<portal>/api/partner/campaigns). Used ONLY by app/workers/campaigns_import.py,
as an alternative to the direct campaign-DB connection (app/core/campaigns_db.py).

Enabled when CAMPAIGNS_API_URL and CAMPAIGNS_API_TOKEN are set (backend/.env).

Contract (all GET, `Authorization: Bearer <token>`):
  /meta                         JSON {sync_time, min_send_date, max_send_date, pepper_check}
  /ids?send_date_from=D[&contacts_synced_since=TS]
                                JSON {campaign_ids: [...]}
  /daily                        NDJSON, DAILY_SQL columns
  /touches?ids=a,b,...          NDJSON campaign_id, phone_hash, touch_at, pri, family
  /funnel?d0=D&d1=D             NDJSON, FUNNEL_ROWS_SQL columns
  /events?d0=D&d1=D             NDJSON campaign_id, send_date, phone_hash, user_id, event, at,
                                amount, lender, first_time
NDJSON = one JSON object per line, numerics as strings (exact), dates /
timestamps ISO (campaign-DB IST wall clock, no offset), and a LAST line
{"_end": true, "rows": N}. A stream without that trailer (or with an
{"_error": ...} line) is incomplete and is retried. phone_hash =
sha256(phone.strip() + CAMPAIGN_PHONE_PEPPER), computed by the portal — raw
phones never leave it; /meta.pepper_check = the same hash of "0000000000" lets
the worker refuse a pepper mismatch instead of silently importing hashes that
join to nothing.

Memory stays bounded: rows are parsed line by line and handed over in batches;
touches are requested IDS_PER_CALL campaigns at a time and funnel / events
WINDOW_DAYS send days at a time (the portal caps a call at 120 days).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Callable, Iterator

import requests

from app.core.config import (
    CAMPAIGNS_API_TIMEOUT, CAMPAIGNS_API_TOKEN, CAMPAIGNS_API_URL, CAMPAIGNS_API_WINDOW_DAYS,
)

logger = logging.getLogger("rpm.campaigns_api")

IDS_PER_CALL = 50
BATCH = 20000
_ATTEMPTS = 4            # per request (connect errors, timeouts, 429, 5xx)
_BACKOFF = 5.0           # seconds, doubled per attempt
PEPPER_PROBE = "0000000000"


class CampaignsApiError(RuntimeError):
    """The campaigns API refused the request or kept failing."""


class SourceRetry(Exception):
    """A stream broke after rows were already handed over: the caller rolls
    back what it wrote for this chunk and calls the chunk again."""


def is_configured() -> bool:
    return bool(CAMPAIGNS_API_URL and CAMPAIGNS_API_TOKEN)


# ── Row decoding: the same Python types psycopg2 returns in DB mode ──────────

def _d(v):
    return None if v is None else date.fromisoformat(v)


def _ts(v):
    return None if v is None else datetime.fromisoformat(v)


def _num(v):
    return None if v is None else Decimal(str(v))


def _int(v):
    return None if v is None else int(v)


def _s(v):
    return v


def _b(v):
    return None if v is None else bool(v)


DAILY_COLS = [("campaign_id", _s), ("send_date", _d), ("family", _s), ("campaign_name", _s),
              ("campaign_type", _s), ("lender", _s), ("total", _int), ("sent", _int), ("delivered", _int),
              ("read", _int), ("clicked", _int), ("failed", _int), ("cost", _num)]
TOUCH_COLS = [("campaign_id", _s), ("phone_hash", _s), ("touch_at", _ts), ("pri", _int), ("family", _s)]
FUNNEL_COLS = [("campaign_id", _s), ("send_day", _d), ("campaign_name", _s), ("family", _s),
               ("campaign_type", _s), ("cost", _num), ("audience", _int), ("delivered", _int), ("read", _int),
               ("clicked", _int), ("applications", _int), ("af_paid", _int), ("af_amount", _num),
               ("disbursed", _int), ("disbursed_amount", _num), ("rejected", _int), ("ord", _int)]
EVENT_COLS = [("campaign_id", _s), ("send_date", _d), ("phone_hash", _s), ("user_id", _s), ("event", _s),
              ("at", _ts), ("amount", _num), ("lender", _s), ("first_time", _b)]


def _decode(obj: dict, cols) -> tuple:
    return tuple(conv(obj.get(name)) for name, conv in cols)


def _windows(d0: date, d1: date, days: int):
    days = max(1, days)
    while d0 <= d1:
        e = min(d1, d0 + timedelta(days=days - 1))
        yield d0, e
        d0 = e + timedelta(days=1)


class HttpSource:
    """Campaign data from the portal API. Same methods as campaigns_import.DbSource."""

    retryable = True

    def __init__(self, base_url: str | None = None, token: str | None = None, *, session=None,
                 timeout: int | None = None, window_days: int | None = None, backoff: float = _BACKOFF):
        self.base = (base_url or CAMPAIGNS_API_URL).rstrip("/")
        self.token = token or CAMPAIGNS_API_TOKEN
        if not (self.base and self.token):
            raise CampaignsApiError("campaigns API is not configured (CAMPAIGNS_API_URL / CAMPAIGNS_API_TOKEN)")
        self.session = session or requests.Session()
        self.timeout = (15, timeout or CAMPAIGNS_API_TIMEOUT)
        self.window_days = window_days or CAMPAIGNS_API_WINDOW_DAYS
        self.backoff = backoff
        self._meta = None

    # ── transport ──
    def _get(self, path: str, params=None, *, stream=False):
        url = f"{self.base}/{path}"
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/x-ndjson, application/json"}
        last = None
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                r = self.session.get(url, params=params, headers=headers, stream=stream, timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as e:
                last = f"{type(e).__name__}: {e}"
            else:
                if r.status_code == 200:
                    return r
                body = (r.text or "")[:300] if not stream else ""
                r.close()
                last = f"HTTP {r.status_code} {body}".strip()
                if r.status_code not in (429, 502, 503, 504) and r.status_code < 500:
                    raise CampaignsApiError(f"campaigns API {path}: {last}")
            if attempt < _ATTEMPTS:
                wait = self.backoff * 2 ** (attempt - 1)
                logger.warning("campaigns API %s failed (%s); retry %d in %.0fs", path, last, attempt, wait)
                time.sleep(wait)
        raise CampaignsApiError(f"campaigns API {path} failed after {_ATTEMPTS} attempts: {last}")

    def _json(self, path: str, params=None) -> dict:
        r = self._get(path, params)
        try:
            return r.json()
        finally:
            r.close()

    def _stream(self, path: str, params, cols, hashed: bool = False) -> Iterator[list[tuple]]:
        """Decoded rows in batches; SourceRetry if the stream breaks or ends without its trailer."""
        r = self._get(path, params, stream=True)
        batch: list[tuple] = []
        n = 0
        try:
            for line in r.iter_lines():
                if not line:
                    continue
                obj = json.loads(line)
                if "_end" in obj:
                    if obj.get("rows") != n:
                        raise SourceRetry(f"{path}: trailer says {obj.get('rows')} rows, got {n}")
                    if batch:
                        yield batch
                    return
                if "_error" in obj:
                    raise SourceRetry(f"{path}: server error mid-stream: {obj['_error']}")
                n += 1
                if hashed and not obj.get("phone_hash"):
                    continue          # blank phone: DB mode's phone_hash() drops these rows too
                batch.append(_decode(obj, cols))
                if len(batch) >= BATCH:
                    yield batch
                    batch = []
        except (requests.RequestException, ValueError) as e:
            raise SourceRetry(f"{path}: stream broken after {n} rows: {e}") from e
        finally:
            r.close()
        raise SourceRetry(f"{path}: stream ended without trailer after {n} rows")

    def _collect(self, path: str, params, cols, attempts: int = _ATTEMPTS) -> list[tuple]:
        """A whole (small) stream in memory, re-requested if it breaks."""
        for attempt in range(1, attempts + 1):
            try:
                return [row for b in self._stream(path, params, cols) for row in b]
            except SourceRetry as e:
                if attempt == attempts:
                    raise CampaignsApiError(str(e)) from e
                logger.warning("%s; retry %d", e, attempt)
                time.sleep(self.backoff * 2 ** (attempt - 1))
        return []

    # ── source interface ──
    def meta(self) -> dict:
        if self._meta is None:
            self._meta = self._json("meta")
        return self._meta

    def check_pepper(self, local_hash: Callable[[str], str | None]) -> None:
        theirs = self.meta().get("pepper_check")
        if not theirs:
            raise CampaignsApiError("campaigns API has no phone pepper configured yet "
                                    "(portal must set CAMPAIGN_PHONE_PEPPER to this backend's value)")
        if theirs != local_hash(PEPPER_PROBE):
            raise CampaignsApiError("campaigns API phone pepper differs from CAMPAIGN_PHONE_PEPPER here — "
                                    "hashes would not join to journeys; import refused")

    def sync_time(self):
        v = self.meta().get("sync_time")
        return datetime.fromisoformat(v) if v else None

    def daily(self) -> list[tuple]:
        return self._collect("daily", None, DAILY_COLS)

    def campaign_ids_since(self, send_date_from: date, contacts_synced_since) -> list[str]:
        p = {"send_date_from": send_date_from.isoformat()}
        if contacts_synced_since is not None:
            p["contacts_synced_since"] = contacts_synced_since.isoformat()
        return list(self._json("ids", p)["campaign_ids"])

    def send_date_bounds(self):
        m = self.meta()
        return _d(m.get("min_send_date")), _d(m.get("max_send_date"))

    def touch_chunks(self, ids: list[str]) -> list[Callable[[], Iterator[list[tuple]]]]:
        """Re-callable chunks of (campaign_id, phone_hash, touch_at, pri, family) batches."""
        return [(lambda part=ids[i:i + IDS_PER_CALL]: self._stream("touches", {"ids": ",".join(part)}, TOUCH_COLS, True))
                for i in range(0, len(ids), IDS_PER_CALL)]

    def funnel_rows(self, d0: date, d1: date) -> list[tuple]:
        out: list[tuple] = []
        for a, b in _windows(d0, d1, self.window_days):
            out += self._collect("funnel", {"d0": a.isoformat(), "d1": b.isoformat()}, FUNNEL_COLS)
        return out

    def event_chunks(self, d0: date, d1: date) -> list[Callable[[], Iterator[list[tuple]]]]:
        return [(lambda a=a, b=b: self._stream("events", {"d0": a.isoformat(), "d1": b.isoformat()}, EVENT_COLS, True))
                for a, b in _windows(d0, d1, self.window_days)]
