"""Collections MIS — thin HTTP shell over app/services/collections_mis.py (QuickMoney only).

Mounted in app/main.py at /api/collections-mis with the viewer role + `dash.collections_mis` page permission
(migration 021). The NPA "already paid" ledger write needs `dash.collections_mis.edit`.

    GET  /meta                      base-data age / size
    POST /refresh                   re-read loans + repayments now (kept when younger than 60 s)
    GET  /rows        kind=day|month, from, to, asof, through?, lender, exact, client
    GET  /split       by=lender|entity, from, to, asof, lender, client
    GET  /duewindow   start, end, asof, lender, client
    GET  /progress    mode=month|day, from, to, asof, align=calendar|age, lender, exact
    GET  /dpd         asof, lender, from?, to?
    GET  /npa         month, asof, lender
    GET  /payments    kind, from, to, asof, lender, exact
    GET  /autodebit   kind, from, to, asof, lender, exact
    GET  /ledger                    NPA already-paid entries
    POST /ledger      {month, lender, val}                       dash.collections_mis.edit
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from app.core.dependencies import require_permission
from app.core.roles import UserPrincipal
from app.services import audit
from app.services import collections_mis as svc

router = APIRouter()

LENDERS = ("all", *svc.LENDER_NAME)
CLIENTS = ("all", "fresh", "repeat")


def _ymd(v, name: str) -> str:
    try:
        return date.fromisoformat(str(v)[:10]).isoformat()
    except (TypeError, ValueError):
        raise HTTPException(400, f"bad {name}: expected YYYY-MM-DD") from None


def _pick(v: str, allowed, name: str) -> str:
    if v not in allowed:
        raise HTTPException(400, f"{name} must be one of {', '.join(allowed)}")
    return v


def _run(fn):
    try:
        return fn()
    except RuntimeError as e:
        raise HTTPException(503, str(e)[:300]) from None


@router.get("/meta")
def meta():
    return _run(lambda: (svc.ensure(), svc.meta())[1])


@router.post("/refresh")
def refresh():
    return _run(svc.refresh_now)


@router.get("/rows")
def rows(kind: str = "day", date_from: str = Query(..., alias="from"), to: str = Query(...), asof: str = Query(...),
         through: str | None = None, lender: str = "all", exact: int = 0, client: str = "all"):
    _pick(kind, ("day", "month"), "kind")
    f, t, a = _ymd(date_from, "from"), _ymd(to, "to"), _ymd(asof, "asof")
    th = _ymd(through, "through") if through else None
    lender, client = _pick(lender, LENDERS, "lender"), _pick(client, CLIENTS, "client")
    return _run(lambda: svc.rows(kind, f, t, a, lender, th, bool(exact), client))


@router.get("/split")
def split(by: str = "lender", date_from: str = Query(..., alias="from"), to: str = Query(...), asof: str = Query(...),
          lender: str = "all", client: str = "all"):
    _pick(by, ("lender", "entity"), "by")
    f, t, a = _ymd(date_from, "from"), _ymd(to, "to"), _ymd(asof, "asof")
    lender, client = _pick(lender, LENDERS, "lender"), _pick(client, CLIENTS, "client")
    return _run(lambda: svc.split(by, f, t, a, lender, client))


@router.get("/duewindow")
def duewindow(start: str = Query(...), end: str = Query(...), asof: str = Query(...), lender: str = "all",
              client: str = "all"):
    s, e, a = _ymd(start, "start"), _ymd(end, "end"), _ymd(asof, "asof")
    lender, client = _pick(lender, LENDERS, "lender"), _pick(client, CLIENTS, "client")
    return _run(lambda: svc.due_window(s, e, a, lender, client))


@router.get("/progress")
def progress(mode: str = "month", date_from: str = Query(..., alias="from"), to: str = Query(...),
             asof: str = Query(...), align: str = "calendar", lender: str = "all", exact: int = 0):
    _pick(mode, ("month", "day"), "mode")
    _pick(align, ("calendar", "age"), "align")
    f, t, a = _ymd(date_from, "from"), _ymd(to, "to"), _ymd(asof, "asof")
    if mode == "day" and (date.fromisoformat(t) - date.fromisoformat(f)).days > 92:
        raise HTTPException(400, "day x day is limited to 93 days; pick a shorter range")
    lender = _pick(lender, LENDERS, "lender")
    return _run(lambda: svc.progress(mode, f, t, a, align, lender, bool(exact)))


@router.get("/dpd")
def dpd(asof: str = Query(...), lender: str = "all", date_from: str | None = Query(None, alias="from"),
        to: str | None = None):
    a = _ymd(asof, "asof")
    f = _ymd(date_from, "from") if date_from else None
    t = _ymd(to, "to") if to else None
    lender = _pick(lender, LENDERS, "lender")
    return _run(lambda: svc.dpd(a, lender, f, t))


@router.get("/npa")
def npa(month: str = Query(...), asof: str = Query(...), lender: str = "all"):
    m, a = _ymd(str(month)[:7] + "-01", "month"), _ymd(asof, "asof")
    lender = _pick(lender, LENDERS, "lender")
    return _run(lambda: svc.npa(m, a, lender))


@router.get("/payments")
def payments(kind: str = "month", date_from: str = Query(..., alias="from"), to: str = Query(...),
             asof: str = Query(...), lender: str = "all", exact: int = 0):
    _pick(kind, ("day", "month"), "kind")
    f, t, a = _ymd(date_from, "from"), _ymd(to, "to"), _ymd(asof, "asof")
    lender = _pick(lender, LENDERS, "lender")
    return _run(lambda: svc.payments(kind, f, t, a, lender, bool(exact)))


@router.get("/autodebit")
def autodebit(kind: str = "day", date_from: str = Query(..., alias="from"), to: str = Query(...),
              asof: str = Query(...), lender: str = "all", exact: int = 0):
    _pick(kind, ("day", "month"), "kind")
    f, t, a = _ymd(date_from, "from"), _ymd(to, "to"), _ymd(asof, "asof")
    lender = _pick(lender, LENDERS, "lender")
    return _run(lambda: svc.autodebit(kind, f, t, a, lender, bool(exact)))


@router.get("/ledger")
def ledger():
    return svc.ledger()


@router.post("/ledger")
def ledger_add(request: Request, payload: dict = Body(...),
               principal: UserPrincipal = Depends(require_permission("dash.collections_mis.edit"))):
    month = _ymd(str(payload.get("month", ""))[:7] + "-01", "month")
    try:
        row = svc.ledger_add(month, str(payload.get("lender", "")), payload.get("val"), principal.username)
    except (TypeError, ValueError) as e:
        raise HTTPException(400, str(e) or "invalid entry") from None
    audit.write("collections_mis.npa_ledger.add", "ok", request=request, actor=principal,
                metadata={"month": row["month"], "lender": row["lender"], "prev": row["prev"], "val": row["val"]})
    return row
