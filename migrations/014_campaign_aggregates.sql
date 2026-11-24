-- 014_campaign_aggregates.sql
--
-- STATUS: WRITTEN, NOT APPLIED. Rollback: 014_campaign_aggregates.rollback.sql
-- Depends on: 013 (analytics.campaign_touches, analytics.campaign_daily).
--
-- Tables filled by app/workers/campaigns_import.py for the WhatsApp campaigns
-- page (/api/intel/campaigns). They replace the portal's per-send-day pickle
-- cache (Mis_portal_manish/campaigns/alltime.py, data/campaign_alltime/*.pkl):
--
--   analytics.campaign_funnel  one row per campaign — exactly the row the
--                              portal's funnel(send_day, send_day) returns
--                              (campaigns/funnel.py FUNNEL_SQL, KEEP columns)
--   analytics.campaign_events  every QuickMoney outcome credited to a
--                              campaign (alltime.EVENTS_SQL: application /
--                              af_paid / disbursed / rejected), phone stored
--                              only as the peppered sha256 used by the
--                              journey facts (`phone_hash`)
--
-- Idempotent. One transaction.

BEGIN;

CREATE TABLE IF NOT EXISTS analytics.campaign_funnel (
    campaign_id       text PRIMARY KEY,
    send_day          date NOT NULL,
    campaign_name     text,
    family            text,
    campaign_type     text,
    cost              numeric(14,2) NOT NULL DEFAULT 0,
    audience          integer NOT NULL DEFAULT 0,
    delivered         integer NOT NULL DEFAULT 0,
    read              integer NOT NULL DEFAULT 0,
    clicked           integer NOT NULL DEFAULT 0,
    applications      integer NOT NULL DEFAULT 0,
    af_paid           integer NOT NULL DEFAULT 0,
    af_amount         numeric(14,2) NOT NULL DEFAULT 0,
    disbursed         integer NOT NULL DEFAULT 0,
    disbursed_amount  numeric(14,2) NOT NULL DEFAULT 0,
    rejected          integer NOT NULL DEFAULT 0,
    -- portal order of rows within a send day (funnel.py: family, campaign_name)
    ord               integer NOT NULL DEFAULT 0,
    refreshed_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS campaign_funnel_day_idx ON analytics.campaign_funnel (send_day);

CREATE TABLE IF NOT EXISTS analytics.campaign_events (
    campaign_id  text        NOT NULL,
    send_day     date        NOT NULL,
    phone_hash   text        NOT NULL,
    user_id      text,
    event        text        NOT NULL,     -- application | af_paid | disbursed | rejected
    at           timestamptz NOT NULL,
    amount       numeric(14,2),
    lender       text,                     -- the event's own lender (qm_events.lender)
    first_time   boolean     NOT NULL
);
CREATE INDEX IF NOT EXISTS campaign_events_campaign_idx ON analytics.campaign_events (campaign_id);
CREATE INDEX IF NOT EXISTS campaign_events_day_idx ON analytics.campaign_events (send_day);

-- Touches are re-copied per campaign when its contacts change.
CREATE INDEX IF NOT EXISTS campaign_touches_campaign_idx ON analytics.campaign_touches (campaign_id);

COMMIT;
