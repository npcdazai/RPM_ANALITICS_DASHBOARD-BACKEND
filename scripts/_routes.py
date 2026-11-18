"""Route table for the Phase 0 golden harness.

One source of truth for *what to hit*, *what to vary*, *what to blur*, and
*which tier* to compare at. Keep this file hand-maintained — adding a route
to the backend without adding it here means the harness won't exercise it,
which is the whole point of a static table.

Keys:
  path:          exact FastAPI path pattern (what app.routes exposes)
  variants:      list of query-string dicts; the harness takes the Cartesian
                 of them with the fixed baseline (empty dict = defaults only)
  volatile:      list of response-body keys whose values the "normalized"
                 tier blurs to "<X>". Also implicitly blurs any ISO-date /
                 datetime-looking string anywhere in the body — see
                 _harness.normalize_body.
  tier:          "raw" | "normalized" | "structural"
                 raw        — exact JSON equality after sort_keys
                 normalized — exact equality after volatile-key + ISO blur
                 structural — compare key-sets + leaf types only
                 Pick the strictest tier that still passes on a quiet system.
  cacheable:     True iff this endpoint goes through cache.cached_endpoint.
                 Used to decide whether to re-run under Redis-dead and
                 require the Redis-up vs Redis-down snapshots to agree
                 (shape only — raw values legitimately differ because of the
                 _json_default vs serialize_rows datetime disagreement
                 documented in three-layer-refactor.md §4).

No parameterized routes are in play — `.golden.local.json` is reserved for
future ones (see README).

Routes deliberately NOT in this table:
  /api/events           SSE stream; harness is one-shot HTTP
  /api/report/*         router is commented out in app/main.py
  /api/auth/me          trivial echo; one-off tested in the auth smoke step
"""
from __future__ import annotations

# A closed historic range — picked because it is well before today (so the
# window never slides across midnight into the "today" bucket) and well
# after the earliest signup (so results aren't empty for every endpoint).
# Change the pair here, not in individual variants.
HISTORIC_FROM = "2025-01-01"
HISTORIC_TO = "2025-01-31"

PLATFORM_VARIANTS = [
    {"platform": "all"},
    {"platform": "web"},
    {"platform": "app"},
]

HISTORIC_RANGE = [{"date_from": HISTORIC_FROM, "date_to": HISTORIC_TO}]

# Common volatile buckets. Keep names short — they're matched case-sensitively.
_TODAY_YEST = [
    "today", "yesterday", "today_amt", "yesterday_amt",
    "today_cnt", "yesterday_cnt",
    "today_signups", "yesterday_signups",
    "today_kyc", "yesterday_kyc",
    "today_fees", "yesterday_fees", "today_fees_amt", "yesterday_fees_amt",
    "today_disb", "yesterday_disb", "today_disb_amt", "yesterday_disb_amt",
    "today_disb_fresh", "today_disb_repeat",
    "today_disb_fresh_amt", "today_disb_repeat_amt",
    "today_repayments", "yesterday_repayments",
    "today_repayments_amt", "yesterday_repayments_amt",
    "today_repayments_full", "today_latest_payment",
    "mtd", "mtd_amt", "mtd_cnt",
    "pending",  # live counter
]


ROUTES = [
    # ── auth ────────────────────────────────────────────────────────────────
    # /api/auth/login and /me are POST / trivial — not snapshotted here.

    # ── overview ────────────────────────────────────────────────────────────
    {
        "path": "/api/overview/kpis",
        "variants": PLATFORM_VARIANTS,
        "volatile": ["pending"],   # live snapshot of status='pending' rows
        "tier": "normalized",
        "cacheable": True,
    },
    {
        "path": "/api/overview/hourly",
        "variants": PLATFORM_VARIANTS,
        "volatile": [],
        "tier": "structural",      # last 24h — buckets shift every hour
        "cacheable": True,
    },
    {
        "path": "/api/overview/hourly-fees",
        "variants": PLATFORM_VARIANTS,
        "volatile": [],
        "tier": "structural",
        "cacheable": True,
    },
    {
        "path": "/api/overview/today",
        "variants": PLATFORM_VARIANTS,
        "volatile": _TODAY_YEST,
        "tier": "structural",      # whole payload is today/yesterday deltas
        "cacheable": True,
    },
    {
        "path": "/api/overview/range",
        "variants": [{"platform": p, "date_from": HISTORIC_FROM, "date_to": HISTORIC_TO}
                     for p in ("all", "web", "app")],
        "volatile": [],
        "tier": "raw",             # closed historic window — fully stable
        "cacheable": True,
    },
    {
        "path": "/api/overview/platform-summary",
        "variants": HISTORIC_RANGE,
        "volatile": [],
        "tier": "raw",
        "cacheable": True,
    },
    {
        "path": "/api/overview/monthly",
        "variants": [{}],
        "volatile": [],
        "tier": "normalized",      # last/current month is still open
        "cacheable": True,
    },

    # ── signups ─────────────────────────────────────────────────────────────
    {
        "path": "/api/signups/summary",
        "variants": [{}],
        "volatile": _TODAY_YEST + ["ts"],    # signups.py:16 datetime.now()
        "tier": "normalized",
        "cacheable": True,
    },
    {
        "path": "/api/signups/monthly",
        "variants": [{}],
        "volatile": [],
        "tier": "normalized",      # current month row grows
        "cacheable": False,
    },
    {
        "path": "/api/signups/daily",
        "variants": [{}],
        "volatile": [],
        "tier": "structural",      # last-90-days window slides
        "cacheable": False,
    },
    {
        "path": "/api/signups/by-source",
        "variants": [{}],
        "volatile": [],
        "tier": "raw",
        "cacheable": False,
    },
    {
        "path": "/api/signups/kpis",
        "variants": [{}],
        "volatile": _TODAY_YEST + ["ts"],
        "tier": "normalized",
        "cacheable": False,
    },

    # ── fees ────────────────────────────────────────────────────────────────
    {
        "path": "/api/fees/summary",
        "variants": [{}],
        "volatile": _TODAY_YEST,
        "tier": "structural",       # today/yesterday/MTD buckets
        "cacheable": True,
    },
    {
        "path": "/api/fees/kpis",
        "variants": [{}],
        "volatile": _TODAY_YEST,
        "tier": "normalized",
        "cacheable": True,
    },
    {
        "path": "/api/fees/monthly",
        "variants": [{}],
        "volatile": [],
        "tier": "normalized",
        "cacheable": False,
    },
    {
        "path": "/api/fees/daily",
        "variants": [{}],
        "volatile": [],
        "tier": "structural",
        "cacheable": False,
    },
    {
        "path": "/api/fees/detail",
        "variants": HISTORIC_RANGE,
        "volatile": [],
        "tier": "raw",
        "cacheable": False,
    },

    # ── kyc ─────────────────────────────────────────────────────────────────
    {"path": "/api/kyc/summary",            "variants": [{}], "volatile": _TODAY_YEST, "tier": "normalized", "cacheable": False},
    {"path": "/api/kyc/kpis",               "variants": [{}], "volatile": _TODAY_YEST, "tier": "normalized", "cacheable": False},
    {"path": "/api/kyc/monthly-signups",    "variants": [{}], "volatile": [], "tier": "normalized", "cacheable": False},
    {"path": "/api/kyc/monthly-kyc",        "variants": [{}], "volatile": [], "tier": "normalized", "cacheable": False},
    {"path": "/api/kyc/monthly-conversion", "variants": [{}], "volatile": [], "tier": "normalized", "cacheable": False},

    # ── credit ──────────────────────────────────────────────────────────────
    {"path": "/api/credit/summary",             "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},
    {"path": "/api/credit/scores",              "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},
    {"path": "/api/credit/bureau-distribution", "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},
    {"path": "/api/credit/verification-status", "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},
    {"path": "/api/credit/kpis",                "variants": [{}], "volatile": [], "tier": "normalized",  "cacheable": False},
    {"path": "/api/credit/score-buckets",       "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},
    {"path": "/api/credit/monthly-trend",       "variants": [{}], "volatile": [], "tier": "normalized",  "cacheable": False},
    {"path": "/api/credit/monthly-quality",     "variants": [{}], "volatile": [], "tier": "normalized",  "cacheable": False},
    {"path": "/api/credit/bureau-scores",       "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},

    # ── bre (12 endpoints) ─────────────────────────────────────────────────
    {"path": "/api/bre/summary",                   "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/bre/kpis",                      "variants": [{}], "volatile": [], "tier": "normalized", "cacheable": False},
    {"path": "/api/bre/decision-status",           "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/bre/rejection-reasons",         "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/bre/limit-distribution",        "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/bre/processing-time",           "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/bre/rules-summary",             "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/bre/red-flags-distribution",    "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/bre/product-distribution",      "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/bre/lender-distribution",       "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/bre/monthly-trend",             "variants": [{}], "volatile": [], "tier": "normalized", "cacheable": False},
    {"path": "/api/bre/processing-time-trend",     "variants": [{}], "volatile": [], "tier": "normalized", "cacheable": False},

    # ── dropoff ─────────────────────────────────────────────────────────────
    {"path": "/api/dropoff/summary",         "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/dropoff/steps",           "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/dropoff/current-steps",   "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/dropoff/workflow-status", "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/dropoff/time-analysis",   "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/dropoff/step-completion", "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/dropoff/kpis",            "variants": [{}], "volatile": [], "tier": "normalized", "cacheable": False},

    # ── disbursements ───────────────────────────────────────────────────────
    {"path": "/api/disbursements/summary",         "variants": [{}], "volatile": _TODAY_YEST, "tier": "structural", "cacheable": True},
    {"path": "/api/disbursements/hourly",          "variants": [{}], "volatile": [],          "tier": "structural", "cacheable": True},
    {"path": "/api/disbursements/kpis",            "variants": [{}], "volatile": _TODAY_YEST, "tier": "normalized", "cacheable": False},
    {"path": "/api/disbursements/monthly",         "variants": [{}], "volatile": [],          "tier": "normalized", "cacheable": False},
    {"path": "/api/disbursements/daily",           "variants": [{}], "volatile": [],          "tier": "structural", "cacheable": False},
    {"path": "/api/disbursements/status",          "variants": [{}], "volatile": [],          "tier": "raw",        "cacheable": False},
    {"path": "/api/disbursements/ticket-amounts",  "variants": [{}], "volatile": [],          "tier": "raw",        "cacheable": False},
    {"path": "/api/disbursements/ticket-buckets",  "variants": [{}], "volatile": [],          "tier": "raw",        "cacheable": False},

    # ── repayments ──────────────────────────────────────────────────────────
    {"path": "/api/repayments/summary", "variants": [{}], "volatile": _TODAY_YEST, "tier": "structural", "cacheable": True},

    # ── funnel ──────────────────────────────────────────────────────────────
    {
        "path": "/api/funnel/stages",
        "variants": (
            [{"mode": "activity"}, {"mode": "cohort"}] +
            [{"mode": "activity", "date_from": HISTORIC_FROM, "date_to": HISTORIC_TO}]
        ),
        "volatile": [],
        "tier": "normalized",
        "cacheable": True,
    },
    {
        "path": "/api/funnel/standing",
        "variants": [{}],
        "volatile": [],
        "tier": "normalized",
        "cacheable": True,
    },
    {"path": "/api/funnel/months",   "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},
    {"path": "/api/funnel/data",     "variants": [{}], "volatile": [], "tier": "normalized",  "cacheable": False},
    {
        "path": "/api/funnel/counts",
        "variants": HISTORIC_RANGE + [{}],
        "volatile": [],
        "tier": "normalized",
        "cacheable": True,
    },
    {"path": "/api/funnel/monthly", "variants": [{}], "volatile": [], "tier": "normalized",  "cacheable": False},

    # ── utm ─────────────────────────────────────────────────────────────────
    {"path": "/api/utm/sources",         "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},
    {"path": "/api/utm/mediums",         "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},
    {"path": "/api/utm/campaigns",       "variants": [{}], "volatile": [], "tier": "raw",         "cacheable": False},
    {"path": "/api/utm/monthly-source",  "variants": [{}], "volatile": [], "tier": "normalized",  "cacheable": False},
    {"path": "/api/utm/source-funnel",   "variants": [{}], "volatile": [], "tier": "normalized",  "cacheable": False},

    # ── rejections ──────────────────────────────────────────────────────────
    {"path": "/api/rejections/summary",   "variants": HISTORIC_RANGE + [{}], "volatile": [], "tier": "normalized", "cacheable": True},
    {"path": "/api/rejections/kpis",      "variants": [{}], "volatile": [], "tier": "normalized", "cacheable": False},
    {"path": "/api/rejections/reasons",   "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},
    {"path": "/api/rejections/by-entity", "variants": [{}], "volatile": [], "tier": "raw",        "cacheable": False},

    # ── campaign ────────────────────────────────────────────────────────────
    # Keeps the 503-when-unconfigured path (see three-layer-refactor.md §5).
    # Harness records whichever response the server gives.
    {
        "path": "/api/campaign/summary",
        "variants": HISTORIC_RANGE,
        "volatile": [],
        "tier": "normalized",
        "cacheable": True,
        "allow_status": (200, 503),
    },

    # branch — feature removed. Nothing to snapshot.
]
