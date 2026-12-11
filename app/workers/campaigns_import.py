"""WhatsApp campaign import: campaign DB → analytics.* (INTEL_PORT_PLAN.md §0.5).

    python -m app.workers.campaigns_import once [--full]
    python -m app.workers.campaigns_import run [--interval 1800]

Schedule `run` (or `once` from cron) every 30 minutes OFFSET 10 MINUTES from
the portal's `campaigns.sync`, which TRUNCATEs and reloads qm_events (reads
during that reload would see an empty or locked table).

What it writes (all deletes + inserts of one table happen in one transaction):
  analytics.campaign_daily    every campaign: counts + SmartPing cost (portal
                              metrics.campaign_cost reads the same columns)
  analytics.campaign_touches  click (pri 1) / delivered-or-read (pri 2) per
                              hashed phone — feeds journey_facts.campaign_family
                              (portal data._campaign_family); re-copied per
                              campaign when its contacts were re-downloaded
  analytics.campaign_funnel   one row per campaign = portal funnel(day, day) row
  analytics.campaign_events   outcomes credited to each campaign = portal
                              alltime.EVENTS_SQL
Funnel / events: like the portal's per-send-day cache (campaigns/alltime.py),
days older than FROZEN_AFTER are not recomputed unless missing or --full.

Crediting (campaigns/funnel.py): every QuickMoney event goes to the phone's
latest campaign CLICK within 7 days before it, else the latest DELIVERED/READ
message within 7 days before it; applications / AF count first time only;
a campaign keeps events up to 8 days after its send date. Crediting of one
event does not depend on the send day, so all days are computed in one pass.

Phones are stored only as sha256(phone || CAMPAIGN_PHONE_PEPPER) — the same
hash the rollup worker writes to journey_facts.phone_hash
(app/services/_sql/journeys.py::phone_hash_expr).

Campaign DB timestamps are IST wall-clock `timestamp`; the analytics
connection's session time zone is Asia/Kolkata, so they land as the right
instant in the timestamptz columns.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
from datetime import date, datetime, timedelta

import psycopg2
import psycopg2.extras
from psycopg2.extras import execute_values

from app.core.config import CAMPAIGN_PHONE_PEPPER
from app.utils.dates import now_ist

logger = logging.getLogger("rpm.campaigns_import")

SOURCE = "campaigns"
FROZEN_AFTER = 10          # days (campaigns/alltime.py)
CONTACT_RECHECK_HOURS = 2  # re-copy touches of campaigns re-downloaded since the last run (with overlap)
_LOCK_KEY = "qm_campaigns_import"
WINDOW = "7 days"


def phone_hash(phone) -> str | None:
    """Python twin of journeys.phone_hash_expr (char(10) phones arrive padded)."""
    p = (phone or "").strip()
    if not p:
        return None
    return hashlib.sha256((p + CAMPAIGN_PHONE_PEPPER).encode("utf-8")).hexdigest()


# ── Source SQL (campaign DB, unqualified table names) ────────────────────────

_CREDIT_CTE = f"""
sel AS (
    SELECT c.campaign_id, c.campaign_name, c.family, c.send_date,
           COALESCE(o.campaign_type, c.campaign_type, 'Lead') AS campaign_type,
           COALESCE(c.cost, 0) AS cost
    FROM campaigns c LEFT JOIN campaign_type_overrides o ON o.family = c.family
    WHERE c.send_date BETWEEN %(d0)s AND %(d1)s
),
credit AS (
    SELECT e.phone, e.event, e.at, e.amount, e.lender, e.user_id, t.campaign_id, t.via_click,
           (e.event NOT IN ('af_paid', 'application')
            OR NOT EXISTS (SELECT 1 FROM qm_events p WHERE p.phone = e.phone AND p.event = e.event
                             AND p.at < t.touch_at)) AS first_time
    FROM qm_events e
    JOIN LATERAL (
        SELECT * FROM (
            (SELECT k.campaign_id, k.clicked_at AS touch_at, TRUE AS via_click, 1 AS pri
               FROM campaign_contacts k
              WHERE k.phone = e.phone AND k.clicked_at IS NOT NULL
                AND k.clicked_at <= e.at AND e.at < k.clicked_at + interval '{WINDOW}'
              ORDER BY k.clicked_at DESC LIMIT 1)
            UNION ALL
            (SELECT k.campaign_id, COALESCE(k.delivered_at, k.read_at), FALSE, 2
               FROM campaign_contacts k
              WHERE k.phone = e.phone AND COALESCE(k.delivered_at, k.read_at) IS NOT NULL
                AND COALESCE(k.delivered_at, k.read_at) <= e.at
                AND e.at < COALESCE(k.delivered_at, k.read_at) + interval '{WINDOW}'
              ORDER BY COALESCE(k.delivered_at, k.read_at) DESC LIMIT 1)
        ) x ORDER BY pri LIMIT 1) t ON TRUE
    WHERE e.event <> 'signup' AND e.at >= %(d0)s AND e.at < %(d1)s::date + interval '8 days'
),
credit_sel AS (
    SELECT cr.*, s.send_date FROM credit cr JOIN sel s USING (campaign_id)
    WHERE cr.at >= s.send_date AND cr.at < s.send_date + interval '8 days'
)"""

FUNNEL_ROWS_SQL = f"""
WITH {_CREDIT_CTE},
cc AS (
    SELECT c.campaign_id, c.phone,
           (c.delivered_at IS NOT NULL OR c.status IN ('DELIVERED','READ','CLICKED')) AS delivered,
           (c.read_at IS NOT NULL OR c.status IN ('READ','CLICKED'))                  AS read,
           (c.clicked_at IS NOT NULL OR c.status = 'CLICKED')                         AS clicked
    FROM campaign_contacts c JOIN sel USING (campaign_id)
),
after AS (
    SELECT campaign_id,
           COUNT(DISTINCT phone) FILTER (WHERE event = 'application' AND first_time) AS applications,
           COUNT(DISTINCT phone) FILTER (WHERE event = 'af_paid' AND first_time)     AS af_paid,
           SUM(amount)           FILTER (WHERE event = 'af_paid' AND first_time)     AS af_amount,
           COUNT(DISTINCT phone) FILTER (WHERE event = 'disbursed')                  AS disbursed,
           SUM(amount)           FILTER (WHERE event = 'disbursed')                  AS disbursed_amount,
           COUNT(DISTINCT phone) FILTER (WHERE event = 'rejected')                   AS rejected
    FROM credit_sel GROUP BY campaign_id
),
noclick AS (
    SELECT cr.campaign_id, COUNT(DISTINCT cr.phone) AS noclick_conv
    FROM credit_sel cr
    WHERE NOT cr.via_click
      AND ((cr.event IN ('application', 'af_paid') AND cr.first_time) OR cr.event = 'disbursed')
      AND NOT EXISTS (SELECT 1 FROM campaign_contacts k WHERE k.campaign_id = cr.campaign_id AND k.phone = cr.phone
                        AND (k.clicked_at IS NOT NULL OR k.status = 'CLICKED'))
    GROUP BY cr.campaign_id
),
agg AS (
    SELECT campaign_id, COUNT(*) AS audience, COUNT(*) FILTER (WHERE delivered) AS delivered,
           COUNT(*) FILTER (WHERE read) AS read, COUNT(*) FILTER (WHERE clicked) AS clicked_recorded
    FROM cc GROUP BY campaign_id
)
SELECT s.campaign_id, s.send_date AS send_day, s.campaign_name, s.family, s.campaign_type, s.cost,
       COALESCE(a.audience, 0) AS audience, COALESCE(a.delivered, 0) AS delivered, COALESCE(a.read, 0) AS read,
       COALESCE(a.clicked_recorded, 0) + COALESCE(n.noclick_conv, 0) AS clicked,
       COALESCE(f.applications, 0) AS applications, COALESCE(f.af_paid, 0) AS af_paid,
       COALESCE(f.af_amount, 0) AS af_amount, COALESCE(f.disbursed, 0) AS disbursed,
       COALESCE(f.disbursed_amount, 0) AS disbursed_amount, COALESCE(f.rejected, 0) AS rejected,
       -- portal order within a day (alltime._day iterates funnel()["families"]):
       -- families by family cost desc (ties: family name), then campaign name
       ROW_NUMBER() OVER (PARTITION BY s.send_date
                          ORDER BY s.fam_cost DESC, s.family, s.campaign_name) AS ord
FROM (SELECT s0.*, SUM(s0.cost) OVER (PARTITION BY s0.send_date, s0.family) AS fam_cost FROM sel s0) s
LEFT JOIN agg a USING (campaign_id)
LEFT JOIN after f USING (campaign_id)
LEFT JOIN noclick n USING (campaign_id)
"""

EVENTS_SQL = f"""
WITH {_CREDIT_CTE}
SELECT campaign_id, send_date, phone, user_id, event, at, amount, lender, first_time FROM credit_sel
"""

TOUCHES_SQL = """
SELECT k.campaign_id, k.phone, k.clicked_at AS touch_at, 1 AS pri, c.family
  FROM campaign_contacts k JOIN campaigns c USING (campaign_id)
 WHERE k.clicked_at IS NOT NULL AND k.campaign_id = ANY(%(ids)s)
UNION ALL
SELECT k.campaign_id, k.phone, COALESCE(k.delivered_at, k.read_at), 2, c.family
  FROM campaign_contacts k JOIN campaigns c USING (campaign_id)
 WHERE COALESCE(k.delivered_at, k.read_at) IS NOT NULL AND k.campaign_id = ANY(%(ids)s)
"""

DAILY_SQL = """
SELECT c.campaign_id, c.send_date, c.family, c.campaign_name,
       COALESCE(o.campaign_type, c.campaign_type, 'Lead') AS campaign_type, c.lender,
       c.total, c.sent, c.delivered, c.read, c.clicked, c.failed, c.cost
  FROM campaigns c LEFT JOIN campaign_type_overrides o ON o.family = c.family
"""


# ── Import ───────────────────────────────────────────────────────────────────

def _src_rows(src, sql, params=None, named=False):
    if named:
        cur = src.cursor(name="ci_stream")
        cur.itersize = 20000
    else:
        cur = src.cursor()
    cur.execute(sql, params)
    return cur


def _source_sync_time(src):
    """Last successful portal sync (data freshness shown on the page)."""
    with src.cursor() as cur:
        try:
            cur.execute("SELECT max(finished_at) FROM sync_runs WHERE error IS NULL")
            return cur.fetchone()[0]
        except psycopg2.Error:
            src.rollback()
            return None


def run_import(src, dst, *, full: bool = False, today: date | None = None) -> dict:
    """Copy / recompute everything from the campaign DB connection `src` into
    analytics.* through the read-write connection `dst` (session time zone
    Asia/Kolkata). `src` and `dst` may be the same connection (fixture DB)."""
    from app.workers import rollup as W

    today = today or now_ist().date()
    out: dict = {}
    with dst.cursor() as cur:
        started = W._db_now(cur)
        cur.execute("SELECT synced_upto, last_success_at, backfilled_at FROM analytics.rollup_watermarks "
                    "WHERE source = %s", (SOURCE,))
        wm = cur.fetchone()
    dst.commit()
    full = full or not wm or wm[2] is None
    last_ok = wm[1] if wm else None

    # 1. campaign_daily — full copy (small table).
    cur_s = _src_rows(src, DAILY_SQL)
    daily = cur_s.fetchall()
    cur_s.close()
    src_ids = [r[0] for r in daily]
    with dst.cursor() as cur:
        cur.execute("DELETE FROM analytics.campaign_daily")
        execute_values(cur, "INSERT INTO analytics.campaign_daily (campaign_id, send_day, family, campaign_name, "
                            "campaign_type, lender, total, sent, delivered, read, clicked, failed, cost) VALUES %s",
                       daily)
    dst.commit()
    out["campaign_daily"] = len(daily)

    # 2. touches — campaigns that are new, recent, or re-downloaded since the last run.
    with src.cursor() as cur:
        if full:
            touch_ids = src_ids
        else:
            since = (last_ok - timedelta(hours=CONTACT_RECHECK_HOURS)) if last_ok else None
            cur.execute("SELECT campaign_id FROM campaigns WHERE send_date >= %s "
                        "OR (%s::timestamptz IS NOT NULL AND contacts_synced_at >= %s::timestamptz)",
                        (today - timedelta(days=FROZEN_AFTER + 3), since, since))
            touch_ids = [r[0] for r in cur.fetchall()]
    with dst.cursor() as cur:
        cur.execute("SELECT DISTINCT campaign_id FROM analytics.campaign_touches")
        have = {r[0] for r in cur.fetchall()}
    touch_ids = sorted(set(touch_ids) | (set(src_ids) - have))
    gone = sorted(have - set(src_ids))
    n_t = 0
    with dst.cursor() as cur:
        cur.execute("CREATE TEMP TABLE IF NOT EXISTS _ci_hash (phone_hash text) ON COMMIT DELETE ROWS")
        cur.execute("WITH d AS (DELETE FROM analytics.campaign_touches WHERE campaign_id = ANY(%s) "
                    "RETURNING phone_hash) INSERT INTO _ci_hash SELECT DISTINCT phone_hash FROM d",
                    (touch_ids + gone,))
        if touch_ids:
            cs = _src_rows(src, TOUCHES_SQL, {"ids": touch_ids}, named=src is not dst)
            while True:
                batch = cs.fetchmany(20000)
                if not batch:
                    break
                rows = [(h, at, pri, fam, cid) for cid, ph, at, pri, fam in batch if (h := phone_hash(ph))]
                execute_values(cur, "INSERT INTO analytics.campaign_touches "
                                    "(phone_hash, touch_at, pri, family, campaign_id) VALUES %s", rows)
                execute_values(cur, "INSERT INTO _ci_hash (phone_hash) VALUES %s",
                               [(r[0],) for r in rows])
                n_t += len(rows)
            cs.close()
        # Journeys whose credited family may have changed (old or new touches).
        n_f = W.refresh_campaign_family(cur, "f.phone_hash IN (SELECT phone_hash FROM _ci_hash)")
    dst.commit()
    out.update(campaign_touches=n_t, touch_campaigns=len(touch_ids), facts_family_updated=n_f)

    # 3. funnel rows + credited events — recent days, missing days, or everything.
    with src.cursor() as cur:
        cur.execute("SELECT min(send_date), max(send_date) FROM campaigns")
        first, last = cur.fetchone()
    n_rows = n_ev = 0
    if first is not None:
        with dst.cursor() as cur:
            cur.execute("SELECT DISTINCT campaign_id FROM analytics.campaign_funnel")
            have_f = {r[0] for r in cur.fetchall()}
        d0 = first if full else today - timedelta(days=FROZEN_AFTER)
        missing = [r for r in daily if r[0] not in have_f]
        if missing:
            d0 = min(d0, min(r[1] for r in missing))
        d0 = max(d0, first)
        params = {"d0": d0.isoformat(), "d1": last.isoformat()}
        with src.cursor() as cur:
            cur.execute("SET LOCAL work_mem = '256MB'") if src is not dst else None
            cur.execute(FUNNEL_ROWS_SQL, params)
            funnel_rows = cur.fetchall()
            cur.execute(EVENTS_SQL, params)
            ev = cur.fetchall()
        with dst.cursor() as cur:
            cur.execute("DELETE FROM analytics.campaign_funnel WHERE send_day >= %s OR NOT (campaign_id = ANY(%s))",
                        (d0, src_ids))
            cur.execute("DELETE FROM analytics.campaign_events WHERE send_day >= %s OR NOT (campaign_id = ANY(%s))",
                        (d0, src_ids))
            execute_values(cur, "INSERT INTO analytics.campaign_funnel (campaign_id, send_day, campaign_name, family, "
                                "campaign_type, cost, audience, delivered, read, clicked, applications, af_paid, "
                                "af_amount, disbursed, disbursed_amount, rejected, ord) VALUES %s", funnel_rows)
            erows = [(cid, sd, h, uid, e, at, amt, ld, ft)
                     for cid, sd, ph, uid, e, at, amt, ld, ft in ev if (h := phone_hash(ph))]
            execute_values(cur, "INSERT INTO analytics.campaign_events (campaign_id, send_day, phone_hash, user_id, "
                                "event, at, amount, lender, first_time) VALUES %s", erows)
        dst.commit()
        n_rows, n_ev = len(funnel_rows), len(erows)
        out["recomputed_from"] = d0.isoformat()
    out.update(campaign_funnel=n_rows, campaign_events=n_ev)

    synced = _source_sync_time(src) or started
    with dst.cursor() as cur:
        W._mark_success(cur, SOURCE, synced, n_rows + n_ev + n_t, backfilled=full)
    dst.commit()
    _bump()
    return out


def _bump():
    try:
        from app.core.cache import bump_family
        bump_family("campaigns", "business")
    except Exception as e:  # noqa: BLE001 — best effort
        logger.warning("family bump failed: %s", e)


def run_fixture_import(conn) -> dict:
    """Parity harness / tests: read the `campaign_src` schema of the LOCAL
    fixture DB through `conn` and write analytics.* through the same `conn`."""
    with conn.cursor() as cur:
        cur.execute("SET search_path = campaign_src, public")
    conn.commit()
    try:
        # Fixture data spans late Aug – Nov 2026: recompute everything.
        return run_import(conn, conn, full=True)
    finally:
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("RESET search_path")
        conn.commit()


# ── CLI ──────────────────────────────────────────────────────────────────────

def _once(full: bool) -> dict:
    from app.core import campaigns_db
    from app.workers import rollup as W
    dst = W.connect()
    try:
        with dst.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (_LOCK_KEY,))
            if not cur.fetchone()[0]:
                raise W.AlreadyRunning("another campaigns import holds the lock")
        dst.commit()
        try:
            with campaigns_db.connection() as src:
                return run_import(src, dst, full=full)
        except Exception as e:
            W._mark_failure(dst, SOURCE, e)   # page shows the last good import + the error
            raise
    finally:
        try:
            with dst.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (_LOCK_KEY,))
            dst.commit()
        except psycopg2.Error:
            pass
        dst.close()


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(prog="python -m app.workers.campaigns_import")
    sub = p.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("once")
    o.add_argument("--full", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("--interval", type=int, default=1800)
    a = p.parse_args(argv)
    if a.cmd == "once":
        print(json.dumps(_once(a.full), default=str))
        return 0
    from app.core import campaigns_db
    idle_logged = False
    try:
        while True:
            t0 = time.monotonic()
            if not campaigns_db.is_configured():
                # Not an error to repeat every pass: nothing can change until
                # CAMPAIGNS_DB_* is set and the worker restarted. The watermark
                # keeps the last recorded error for the campaigns page.
                if not idle_logged:
                    logger.warning("campaign import idle: CAMPAIGNS_DB_* not set in backend/.env "
                                   "(set it and restart qm-campaigns to enable)")
                    idle_logged = True
            else:
                try:
                    logger.info("import: %s", _once(False))
                except Exception as e:  # noqa: BLE001 — keep the loop alive
                    logger.error("campaign import failed: %s", e)
            time.sleep(max(60.0, a.interval - (time.monotonic() - t0)))
    except KeyboardInterrupt:   # pm2 stop / restart (SIGINT): exit cleanly, no traceback
        logger.info("campaign import worker stopped")
        return 0


if __name__ == "__main__":
    sys.exit(main())
