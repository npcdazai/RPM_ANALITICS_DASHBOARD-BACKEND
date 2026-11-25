"""Campaign — Python logic. See docs/architecture/three-layer-refactor.md §5.

Domain constants (ENTITIES, SEGMENTS) and all KPI/aggregation helpers live
here. `LeadopsUnavailable` is intentionally NOT caught — it propagates to
the router, which maps it to HTTP 503 (POR Phase 6: keep the
503-when-unconfigured path).
"""
import datetime
from collections import defaultdict

from app.repositories import campaign as repo
from app.services import _paging as PG


ENTITIES = ("QCY", "Quick.Money P&L")
SEGMENTS = {
    "acquisition": "Acquisition · not signed up",
    "signup_af_not_paid": "Signed up · AF not paid",
    "af_paid_not_disbursed": "AF paid · not disbursed",
    "other": "Other",
}
_IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

_COUNTS = ("total", "sent", "delivered", "read", "clicked", "failed")


def _pct(num, den):
    return round(num / den * 100, 2) if den else 0.0


def _kpis(rows):
    """Sum a set of campaign rows and derive the rates shown on the page."""
    s = {k: sum(int(r[k]) for r in rows) for k in _COUNTS}
    cost = float(sum(r["cost"] for r in rows))
    return {
        "campaigns": len(rows),
        "audience": s["total"],
        "sent": s["sent"],
        "delivered": s["delivered"],
        "read": s["read"],
        "clicked": s["clicked"],
        "failed": s["failed"],
        "cost": round(cost, 2),
        "delivered_pct": _pct(s["delivered"], s["total"]),     # of audience
        "read_pct": _pct(s["read"], s["delivered"]),           # of delivered
        "click_pct_of_read": _pct(s["clicked"], s["read"]),
        "click_rate": _pct(s["clicked"], s["delivered"]),      # of delivered
        "failed_pct": _pct(s["failed"], s["total"]),
        "cost_per_delivered": round(cost / s["delivered"], 4) if s["delivered"] else 0.0,
        "cost_per_click": round(cost / s["clicked"], 2) if s["clicked"] else 0.0,
    }


def _group(rows, key):
    groups = defaultdict(list)
    for r in rows:
        groups[r[key]].append(r)
    return groups


LIST_SPEC = PG.TableSpec(
    sortable={"date": "x.day", "entity": "x.entity", "account": "x.account", "name": "x.name",
              "status": "x.status", "segment": "x.segment", "audience": "x.total", "sent": "x.sent",
              "delivered": "x.delivered", "read": "x.read", "clicked": "x.clicked", "failed": "x.failed",
              "cost": "x.cost"},
    default_sort="date", default_dir="desc",
    # the summary's order within a date: entity, name (repo: ORDER BY date DESC, entity, name);
    # the id only makes it total
    tiebreak="x.entity ASC, x.name ASC, x._id ASC",
    search=("x.name", "x.account", "x.entity", "x.status"))


def campaign_rows(rows) -> list[dict]:
    """The summary's campaign-list row shape (date, entity, …, per-row KPIs)."""
    out = []
    for r in rows:
        c = {"_id": r.get("_id"), "date": r["day"].isoformat(), "entity": r["entity"], "account": r["account"],
             "name": r["name"], "status": r["status"], "segment": r["segment"], **_kpis([r])}
        del c["campaigns"]
        out.append(c)
    return out


def campaign_page(date_from, date_to, entity, segment, req) -> dict:
    """Campaign list, one page, paged in the LeadOps database."""
    out = repo.page_campaigns(ENTITIES, date_from, date_to, entity, segment, LIST_SPEC, req)
    out["rows"] = campaign_rows(out["rows"])
    return out


def summary(date_from, date_to, entity, segment, include_campaigns: bool = True) -> dict:
    """KPIs, segment/entity/account breakdowns, daily trend, campaign list."""
    rows = repo.fetch_campaigns(ENTITIES, date_from, date_to)

    in_entity = [r for r in rows if not entity or r["entity"] == entity]
    in_segment = [r for r in rows if not segment or r["segment"] == segment]
    scoped = [r for r in in_entity if not segment or r["segment"] == segment]

    # Segment chips ignore the segment filter; entity chips ignore the entity filter.
    segments = [
        {"key": k, "label": SEGMENTS[k], **_kpis(g)}
        for k, g in _group(in_entity, "segment").items()
    ]
    segments.sort(key=lambda s: list(SEGMENTS).index(s["key"]))
    entities = [
        {"entity": k, **_kpis(g)}
        for k, g in sorted(_group(in_segment, "entity").items())
    ]
    accounts = sorted(
        ({"account": k or "—", **_kpis(g)} for k, g in _group(scoped, "account").items()),
        key=lambda a: -a["audience"],
    )
    daily = [
        {"date": d.isoformat(), **_kpis(g)}
        for d, g in sorted(_group(scoped, "day").items())
    ]
    # The full list stays available for existing callers; the page fetches it
    # page by page from /campaign/list instead (include_campaigns=False).
    campaigns = campaign_rows(scoped) if include_campaigns else None

    synced = max((r["updated_at"] for r in rows if r["updated_at"]), default=None)
    return {
        "meta": {
            "date_from": date_from,
            "date_to": date_to,
            "entity": entity,
            "segment": segment,
            "last_synced": (
                datetime.datetime.fromtimestamp(synced, _IST).strftime("%Y-%m-%d %H:%M:%S")
                if synced else None
            ),
            "latest_campaign_date": max((r["day"].isoformat() for r in rows), default=None),
            "rates": {"utility": 0.105, "marketing": 0.87},
        },
        "totals": _kpis(scoped),
        "segments": segments,
        "entities": entities,
        "accounts": accounts,
        "daily": daily,
        "campaigns": campaigns,
    }
