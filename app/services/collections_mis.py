"""Collections MIS (QuickMoney): EMI dues, collections, overdue, recovery and NPA/FLDG settlement, AS OF ANY DATE.

Port of the MIS portal's collections module (mis_portal/collections_data.py, leadbase.cready.in/quickmoney/collections),
QuickMoney only. Same sources and the same rules; the pandas/numpy engine is rewritten in plain Python so this service
adds no dependency.

Base data (held in memory per worker, re-read from the replica when older than REFRESH_SECONDS):
  loans: one row per disbursed loan (single-EMI product: one EMI on the loan's due date)
         lender (ruloans / fintree / other), loan_id, due (IST date), emi = principal + interest, closed_at (IST),
         client = fresh (borrower's first disbursed loan) / repeat
  pays:  billing_payments loan_repayment rows with status completed (paid_at IST), mode from the gateway order prefix
         (PR = auto-debit eNACH, LO = app / web, EC = payment link), method (UPI, card, ...)
Rules (agreed with the collections team):
  collected(t) = min(principal + interest paid by the end of IST day t, EMI); a loan closed by then counts as fully collected
  fully paid   = collected >= EMI - Re 1   (partly paid = some collection, not full)
  unpaid       = EMI - collected;  DPD = days since the due date for EMIs not fully paid
  NPA          = not fully paid 75 days after the due date; settlement cycle 6th -> 5th; payable = EMI - collected
"""
from __future__ import annotations

import bisect
import logging
import threading
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from app.core.database import run_query
from app.services._sql.journeys import not_test_predicate
from app.utils.dates import now_ist

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 900          # base data older than this is re-read in the background
MANUAL_MIN_AGE = 60            # "Refresh now" re-reads only when the data is older than this
NPA_DPD = 75
LENDER_NAME = {"ruloans": "Ruloans", "fintree": "Fintree"}
ENTITY_NAME = {"qm": "QuickMoney"}

LOANS_SQL = """
SELECT l.loan_id::text AS loan_id, l.lender_name, l.status, l.borrower_id::text AS borrower, l.created_at,
       (l.due_date AT TIME ZONE 'Asia/Kolkata')::date AS due,
       (t.principal_amount + t.interest_amount)::float8 AS emi,
       (l.closed_at AT TIME ZONE 'Asia/Kolkata') AS closed_at
  FROM lending_loans l
  JOIN lending_loan_disbursements d ON d.loan_id = l.loan_id AND d.status = 'completed'
  JOIN lending_loan_terms t ON t.loan_id = l.loan_id
 WHERE l.status NOT IN ('cancelled', 'rejected') AND l.due_date IS NOT NULL AND {not_test}
"""
PAYS_SQL = """
SELECT p.loan_id::text AS loan_id, (p.completed_at AT TIME ZONE 'Asia/Kolkata') AS paid_at, p.amount::float8 AS amt,
       coalesce(p.payment_method, '') AS method, left(coalesce(p.gateway_order_id, ''), 2) AS pfx
  FROM billing_payments p
  JOIN lending_loan_disbursements d ON d.loan_id = p.loan_id AND d.status = 'completed'
 WHERE p.payment_type = 'loan_repayment' AND p.status = 'completed' AND p.loan_id IS NOT NULL
   AND p.completed_at IS NOT NULL
"""
# auto-debit presentments: one row per mandate's loan, latest presentment
PRESENT_SQL = """
SELECT DISTINCT ON (m.loan_id) m.loan_id::text AS loan_id, m.presentment_status AS pstatus,
       (m.presentment_updated_at AT TIME ZONE 'Asia/Kolkata') AS presented_at,
       nullif(m.raw_presentment_webhook->'data'->>'status_at_bank', '') AS bank_status
  FROM lending_mandates m
 WHERE m.loan_id IS NOT NULL AND m.presentment_status IS NOT NULL
 ORDER BY m.loan_id, m.presentment_updated_at DESC NULLS LAST
"""
MODE = {"PR": "Auto-debit (eNACH)", "LO": "App / web payment", "EC": "Payment link"}
METHOD = {"upi": "UPI", "debit_card": "Debit card", "credit_card": "Credit card", "net_banking": "Net banking",
          "wallet": "Wallet", "mw": "Wallet", "easycollect": "Payment link"}
CLOSED_NO_PAY = "Closed without payment record"
TIMING = [("Before due date", -10 ** 6, -1), ("On due date", 0, 0), ("1–7 days late", 1, 7),
          ("8–15 days late", 8, 15), ("16–30 days late", 16, 30), ("31–60 days late", 31, 60),
          ("61–90 days late", 61, 90), ("91+ days late", 91, 10 ** 6)]
DPD_BANDS = [("Due today", 0, 0), ("1–7 DPD", 1, 7), ("8–15 DPD", 8, 15), ("16–30 DPD", 16, 30),
             ("31–60 DPD", 31, 60), ("61–74 DPD", 61, 74), ("75+ DPD (NPA)", 75, 10 ** 9)]


class Loan:
    __slots__ = ("key", "lender", "due", "emi", "closed", "client", "times", "cum", "pays")

    def __init__(self, key, lender, due, emi, closed, client):
        self.key, self.lender, self.due, self.emi, self.closed, self.client = key, lender, due, emi, closed, client
        self.pays: list[tuple] = []          # (paid_at, amt, mode, method), time order
        self.times: list[datetime] = []
        self.cum: list[float] = [0.0]        # cum[i] = sum of the first i payments

    def collected(self, end: datetime) -> float:
        """principal + interest collected before `end` (exclusive), capped at the EMI; closed before `end` = EMI"""
        if self.closed is not None and self.closed < end:
            return self.emi
        return min(self.cum[bisect.bisect_left(self.times, end)], self.emi)


_state: dict = {"loans": None, "dues": None, "present": None, "built_at": None, "error": None, "seconds": None,
                "n_pays": None}
_init_lock = threading.Lock()
_refresh_lock = threading.Lock()


# ------------------------------------------------------------------------------------------------ base data
def lender_key(name) -> str:
    n = (name or "").lower()
    return "fintree" if "fintree" in n else "ruloans" if "ruloan" in n else "emkay" if "emkay" in n else "other"


def _as_date(v) -> date:
    return v.date() if isinstance(v, datetime) else v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def build(loan_rows: list[dict], pay_rows: list[dict], present_rows: list[dict]):
    """Base data from raw query rows -> (loans sorted by due date, presentments by loan, number of payments)."""
    seen: set = set()
    loans: list[Loan] = []
    meta: list[tuple] = []
    for r in loan_rows:
        emi = float(r["emi"] or 0)
        key = str(r["loan_id"])
        if emi <= 0 or key in seen or r["due"] is None:
            continue
        seen.add(key)
        closed = r["closed_at"] if r["status"] == "closed" else None      # only closed loans count as settled
        loans.append(Loan(key, lender_key(r["lender_name"]), _as_date(r["due"]), emi, closed, "fresh"))
        meta.append((r["borrower"], r["created_at"]))
    # fresh / repeat: repeat = the borrower had an earlier disbursed loan (order by created_at per borrower)
    by_borrower: dict = defaultdict(list)
    for i, (b, created) in enumerate(meta):
        if b is not None:
            by_borrower[b].append((created is None, created or datetime.min, i))
    for items in by_borrower.values():
        items.sort(key=lambda t: (t[0], t[1]))
        for _, _, i in items[1:]:
            loans[i].client = "repeat"
    idx = {lo.key: lo for lo in loans}
    n = 0
    for p in sorted((p for p in pay_rows if p["paid_at"] is not None), key=lambda p: (str(p["loan_id"]), p["paid_at"])):
        lo = idx.get(str(p["loan_id"]))
        amt = float(p["amt"] or 0)
        if lo is None or amt <= 0:
            continue
        nach = (p["pfx"] or "") == "PR"
        mode = MODE["PR"] if nach else MODE.get(p["pfx"] or "", "Other")
        method = "eNACH" if nach else METHOD.get((p["method"] or "").lower(), "Not recorded")
        lo.pays.append((p["paid_at"], amt, mode, method))
        lo.times.append(p["paid_at"])
        lo.cum.append(lo.cum[-1] + amt)
        n += 1
    loans.sort(key=lambda lo: lo.due)
    present = {str(r["loan_id"]): r for r in present_rows if str(r["loan_id"]) in idx}
    return loans, present, n


def refresh() -> bool:
    """Re-read loans + repayments + presentments (a few seconds). Keeps the previous data if the read fails."""
    t0 = time.time()
    try:
        lr = run_query(LOANS_SQL.format(not_test=not_test_predicate("l.borrower_id")))
        pr = run_query(PAYS_SQL)
        ps = run_query(PRESENT_SQL)
        loans, present, n = build(lr, pr, ps)
    except Exception as e:  # noqa: BLE001
        logger.exception("collections MIS base data read failed")
        _state["error"] = f"{now_ist():%d-%b %H:%M} {type(e).__name__}"
        return False
    _state.update(loans=loans, dues=[lo.due for lo in loans], present=present, built_at=now_ist(), error=None,
                  seconds=round(time.time() - t0, 1), n_pays=n)
    return True


def _age() -> float | None:
    b = _state["built_at"]
    return None if b is None else (now_ist() - b).total_seconds()


def _background_refresh() -> None:
    if _refresh_lock.acquire(blocking=False):
        def run():
            try:
                refresh()
            finally:
                _refresh_lock.release()
        threading.Thread(target=run, name="collections-mis-refresh", daemon=True).start()


def ensure() -> list[Loan]:
    """Base data, loaded on first use; stale data is served while a background re-read runs."""
    if _state["loans"] is None:
        with _init_lock:
            if _state["loans"] is None:
                with _refresh_lock:
                    refresh()
    if _state["loans"] is None:
        raise RuntimeError("collections data not available: " + str(_state["error"]))
    age = _age()
    if age is not None and age > REFRESH_SECONDS:
        _background_refresh()
    return _state["loans"]


def refresh_now() -> dict:
    """"Refresh now": waits for a read already running; data younger than MANUAL_MIN_AGE seconds is kept."""
    with _refresh_lock:
        age = _age()
        if _state["loans"] is not None and age is not None and age < MANUAL_MIN_AGE:
            return {"refreshed": False, **meta()}
        ok = refresh()
    return {"refreshed": bool(ok), **meta()}


def meta() -> dict:
    b, loans = _state["built_at"], _state["loans"]
    return {"built_at": b.strftime("%d-%b-%Y %H:%M") if b else None,
            "age_seconds": int(_age()) if b else None,
            "seconds": _state["seconds"], "error": _state["error"], "refresh_minutes": REFRESH_SECONDS // 60,
            "loans": None if loans is None else {"qm": len(loans)},
            "pays": _state["n_pays"]}


# ----------------------------------------------------------------------------------------------- helpers
def _d(s) -> date:
    return s if isinstance(s, date) and not isinstance(s, datetime) else date.fromisoformat(str(s)[:10])


def _end(d) -> datetime:
    """end of IST day d = midnight of the next day"""
    return datetime.combine(_d(d) + timedelta(days=1), datetime.min.time())


def _month_start(d: date) -> date:
    return d.replace(day=1)


def _month_end(d: date) -> date:
    nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return nxt - timedelta(days=1)


def _add_months(d: date, k: int) -> date:
    y, m = divmod(d.month - 1 + k, 12)
    y, m = d.year + y, m + 1
    return d.replace(year=y, month=m, day=min(d.day, _month_end(date(y, m, 1)).day))


def _iso(d) -> str:
    return _d(d).isoformat()


def _min_iso(*vals) -> str:
    return min(str(v)[:10] for v in vals if v is not None)


def subset(lender="all", d0=None, d1=None, client="all") -> list[Loan]:
    """loans due d0..d1 (inclusive), optional lender / client filter"""
    loans = ensure()
    dues = _state["dues"]
    lo = bisect.bisect_left(dues, _d(d0)) if d0 is not None else 0
    hi = bisect.bisect_right(dues, _d(d1)) if d1 is not None else len(loans)
    out = loans[lo:hi]
    if client in ("fresh", "repeat"):
        out = [x for x in out if x.client == client]
    if lender in LENDER_NAME:
        out = [x for x in out if x.lender == lender]
    return out


def metrics(pairs) -> dict:
    """aggregate [(emi, collected)] -> dict in rupees"""
    n = full = part = 0
    amt = paid = part_amt = 0.0
    for emi, coll in pairs:
        n += 1
        amt += emi
        paid += coll
        if coll >= emi - 1.0:
            full += 1
        elif coll > 0.5:
            part += 1
            part_amt += coll
    return {"count": n, "amt": amt, "fullPaid": full, "partial": part, "partialAmt": part_amt, "paidAmt": paid,
            "recvCount": n - full, "recvAmt": amt - paid}


def _month_key(d: date) -> str:
    return d.replace(day=1).isoformat()


# ----------------------------------------------------------------------------------------------- views
def rows(kind, d0, d1, asof, lender="all", through=None, exact=False, client="all") -> list[dict]:
    """kind 'day' -> one row per due date in d0..min(d1, through, asof); 'month' -> per due month (key YYYY-MM-01).
    Positions as of `asof`."""
    asof = _iso(asof)
    lim = _min_iso(through, asof) if through else asof
    if kind == "month" and not exact:
        d0 = str(d0)[:7] + "-01"
        d1 = min(_month_end(_d(str(d1)[:7] + "-01")).isoformat(), lim)
    else:
        d1 = _min_iso(d1, lim)
    lo = subset(lender, d0, d1, client)
    end = _end(asof)
    groups: dict = defaultdict(list)
    for x in lo:
        groups[_month_key(x.due) if kind == "month" else x.due.isoformat()].append((x.emi, x.collected(end)))
    return [{"key": k, **metrics(groups[k])} for k in sorted(groups)]


def split(by, d0, d1, asof, lender="all", client="all") -> list[dict]:
    lo = subset(lender, d0, _min_iso(d1, asof), client)
    if not lo:
        return []
    end = _end(asof)
    if by == "entity":
        return [{"key": ENTITY_NAME["qm"], **metrics((x.emi, x.collected(end)) for x in lo)}]
    out = []
    for k, nm in LENDER_NAME.items():
        sub = [(x.emi, x.collected(end)) for x in lo if x.lender == k]
        if sub:
            out.append({"key": nm, **metrics(sub)})
    return out


def due_window(start, end, asof, lender="all", client="all") -> dict:
    """EMIs falling due start..end (inclusive), position as of `asof`."""
    lo = subset(lender, _iso(start), _iso(end), client)
    e = _end(asof)
    cnt = full = 0
    amt = coll_sum = 0.0
    for x in lo:
        c = x.collected(e)
        cnt += 1
        amt += x.emi
        coll_sum += c
        full += c >= x.emi - 1.0
    return {"count": cnt, "amt": amt, "prepaidCount": full, "prepaidAmt": coll_sum, "toCollectCount": cnt - full,
            "toCollect": amt - coll_sum}


def progress(mode, d0, d1, asof, align="calendar", lender="all", exact=False) -> dict:
    """% unpaid matrix. 'month': rows = due months, columns = month-ends (current month = asof) or ages M+0..;
    'day': rows = due dates, columns = dates or ages D+0.."""
    a = _d(asof)
    if mode == "month":
        r0 = _d(str(d0)[:7] + "-01")
        r1 = min(_d(str(d1)[:7] + "-01"), _month_start(a))
        keys = []
        k = r0
        while k <= r1:
            keys.append(k)
            k = _add_months(k, 1)
    else:
        k, last = _d(d0), min(_d(d1), a)
        keys = []
        while k <= last:
            keys.append(k)
            k += timedelta(days=1)
    if not keys:
        return {"keys": [], "heads": [], "cells": []}
    cur_m = _month_start(a)

    def snap_for(r, j):
        if mode == "month":
            tgt = _add_months(r, j) if align == "age" else keys[j]
            if tgt < r or tgt > cur_m:
                return None
            return a if tgt == cur_m else _month_end(tgt)
        s = r + timedelta(days=j) if align == "age" else keys[j]
        return None if (s < r or s > a) else s

    grid = [[snap_for(r, j) for j in range(len(keys))] for r in keys]
    end_due = _month_end(keys[-1]) if mode == "month" else keys[-1]
    lo_d0 = max(keys[0], _d(d0)) if exact else keys[0]
    lo_d1 = min(end_due, a, _d(d1)) if exact else min(end_due, a)
    lo = subset(lender, lo_d0, lo_d1)
    by_row: dict = defaultdict(list)
    for x in lo:
        by_row[_month_start(x.due) if mode == "month" else x.due].append(x)
    cells = []
    for r, row in zip(keys, grid):
        group = by_row.get(r, [])
        tot = sum(x.emi for x in group)
        line = []
        for s in row:
            if s is None or not tot:
                line.append(None)
                continue
            e = _end(s)
            line.append(round(float(100 * sum(x.emi - x.collected(e) for x in group) / tot), 4))
        cells.append(line)
    return {"keys": [k.isoformat() for k in keys], "cells": cells}


def dpd(asof, lender="all", d0=None, d1=None) -> dict:
    """overdue position by DPD band as of `asof`, and recovery since the 1st of the month on EMIs overdue on the 1st."""
    a = _d(asof)
    m1 = _month_start(a)
    start = m1 - timedelta(days=1)                      # end of the last day of the previous month
    lo = subset(lender, d0, _min_iso(d1, a) if d1 else a.isoformat())
    if not lo:
        return {"now": [{"key": b[0], **metrics([])} for b in DPD_BANDS], "rec": [], "monthStart": m1.isoformat()}
    e0, e1 = _end(start), _end(a)
    pos = [(x, x.collected(e0), x.collected(e1)) for x in lo]
    now = []
    for label, lo_d, hi_d in DPD_BANDS:
        now.append({"key": label, **metrics((x.emi, c1) for x, _, c1 in pos
                                             if c1 < x.emi - 1.0 and lo_d <= (a - x.due).days <= hi_d)})
    rec = []
    for label, lo_d, hi_d in DPD_BANDS[1:]:
        sel = [(x, c0, c1) for x, c0, c1 in pos
               if c0 < x.emi - 1.0 and x.due < m1 and max(lo_d, 1) <= (start - x.due).days <= hi_d]
        rec.append({"key": label, "n0": len(sel), "u0": float(sum(x.emi - c0 for x, c0, _ in sel)),
                    "uNow": float(sum(x.emi - c1 for x, _, c1 in sel))})
    return {"now": now, "rec": rec, "monthStart": m1.isoformat()}


def npa(month, asof, lender="all") -> dict:
    """Settlement month M (YYYY-MM-01), per lender:
       paidThisMonth = payable (EMI - collected on the 5th of M) of EMIs crossing 75 DPD in the cycle 6th (M-1) -> 5th M
       recovery      = principal+interest collected in M (up to asof) on loans already NPA when paid
                       (per loan capped at what was unpaid when it became NPA)
       p1 / p2       = EMIs crossing 75 DPD 6th M -> 5th M+1 / 6th M+1 -> 5th M+2, not fully paid as of asof"""
    a = _d(asof)
    M = _d(str(month)[:7] + "-01")
    lag = timedelta(days=NPA_DPD)
    c_prev = (_add_months(M, -1) + timedelta(days=5), M + timedelta(days=4))
    c1 = (M + timedelta(days=5), _add_months(M, 1) + timedelta(days=4))
    c2 = (_add_months(M, 1) + timedelta(days=5), _add_months(M, 2) + timedelta(days=4))
    loans = subset(lender)
    res: dict = {}
    for lk in LENDER_NAME:
        sub = [x for x in loans if x.lender == lk]
        if not sub:
            res[lk] = None
            continue
        settle = min(c_prev[1], a)

        def window(c, at, sub=sub):
            e = _end(at)
            emi = coll = 0.0
            for x in sub:
                if c[0] <= x.due + lag <= c[1]:
                    col = x.collected(e)
                    if col < x.emi - 1.0:
                        emi += x.emi
                        coll += col
            return {"emi": emi, "coll": coll}

        prev = window(c_prev, settle)
        p1, p2 = window(c1, a), window(c2, a)
        mstart = datetime.combine(M, datetime.min.time())
        mend = _end(min(_month_end(M), a))
        rec = 0.0
        for x in sub:
            npa_at = datetime.combine(x.due + lag, datetime.min.time())
            got = sum(amt for paid_at, amt, _, _ in x.pays if mstart <= paid_at < mend and paid_at >= npa_at)
            if got:
                unpaid_npa = max(x.emi - x.collected(npa_at), 0.0)   # collected by the end of the day before NPA
                rec += min(got, unpaid_npa)
        res[lk] = {"paidThisMonth": prev["emi"] - prev["coll"], "recovery": rec, "p1": p1, "p2": p2}
    return res


# ----------------------------------------------------------------------------- payments: timing, mode, auto-debit
def _contrib(lo: list[Loan], asof) -> list[tuple]:
    """each payment's contribution to its EMI (time order, capped at the EMI) up to the end of `asof`, plus a
    'closed without payment record' remainder for loans closed by then. -> [(loan, paid_at, amt, mode, method)]"""
    end = _end(asof)
    out = []
    for x in lo:
        cum = got = 0.0
        for paid_at, amt, mode, method in x.pays:
            if paid_at >= end:
                break
            c = min(cum + amt, x.emi) - min(cum, x.emi)
            cum += amt
            if c > 0.005:
                out.append((x, paid_at, c, mode, method))
                got += c
        if x.closed is not None and x.closed < end:
            rest = max(x.emi - got, 0.0)
            if rest > 0.5:
                out.append((x, x.closed, rest, CLOSED_NO_PAY, "Not recorded"))
    return out


def _timing(days: int) -> str | None:
    for label, lo_d, hi_d in TIMING:
        if lo_d <= days <= hi_d:
            return label
    return None


def _period_range(kind, d0, d1, asof, exact):
    asof = _iso(asof)
    if kind == "month" and not exact:
        return str(d0)[:7] + "-01", min(_month_end(_d(str(d1)[:7] + "-01")).isoformat(), asof)
    return d0, _min_iso(d1, asof)


def payments(kind, d0, d1, asof, lender="all", exact=False) -> dict:
    """per due month / due date: EMI amount, collected split by timing (days from due date to payment, IST dates),
    by mode (auto-debit / app / payment link / other / closed) and by method (UPI, card, ...)"""
    d0, d1 = _period_range(kind, d0, d1, asof, exact)
    lo = subset(lender, d0, d1)
    timing_keys = [t[0] for t in TIMING] + [CLOSED_NO_PAY]
    if not lo:
        return {"rows": [], "timing": [t[0] for t in TIMING], "modes": [], "methods": []}
    gk = (lambda d: _month_key(d)) if kind == "month" else (lambda d: d.isoformat())
    emi_by: dict = defaultdict(lambda: [0, 0.0])
    for x in lo:
        g = emi_by[gk(x.due)]
        g[0] += 1
        g[1] += x.emi
    contrib = _contrib(lo, asof)
    modes = sorted({c[3] for c in contrib})
    methods = sorted({c[4] for c in contrib})
    per: dict = defaultdict(list)
    for x, paid_at, amt, mode, method in contrib:
        t = CLOSED_NO_PAY if mode == CLOSED_NO_PAY else _timing((paid_at.date() - x.due).days)
        per[gk(x.due)].append((x.key, amt, mode, method, t))
    out = []
    for g in sorted(emi_by):
        cnt, amt = emi_by[g]
        xs = per.get(g, [])
        r = {"key": g, "count": cnt, "amt": amt, "paidAmt": float(sum(c[1] for c in xs)) if xs else 0.0,
             "timing": {}, "mode": {}, "method": {}, "modeLoans": {}}
        if xs:
            r["timing"] = {k: float(sum(c[1] for c in xs if c[4] == k)) for k in timing_keys}
            r["mode"] = {k: float(sum(c[1] for c in xs if c[2] == k)) for k in modes}
            r["method"] = {k: float(sum(c[1] for c in xs if c[3] == k)) for k in methods}
            r["modeLoans"] = {k: len({c[0] for c in xs if c[2] == k}) for k in modes}
        out.append(r)
    return {"rows": out, "timing": timing_keys, "modes": modes, "methods": methods}


def autodebit(kind, d0, d1, asof, lender="all", exact=False) -> dict:
    """auto-debit (eNACH) result per due date / month as of `asof`: due, presented / success / failed (bank status) /
    cancelled from the mandate presentments, and the amount collected by eNACH."""
    d0, d1 = _period_range(kind, d0, d1, asof, exact)
    lo = subset(lender, d0, d1)
    out: dict = {"rows": [], "reasons": []}
    if not lo:
        return out
    end = _end(asof)
    gk = (lambda d: _month_key(d)) if kind == "month" else (lambda d: d.isoformat())
    nach_amt: dict = defaultdict(float)
    for x, _, amt, mode, _ in _contrib(lo, asof):
        if mode == MODE["PR"]:
            nach_amt[x.key] += amt
    present = _state["present"] or {}
    st = {}
    fails = []
    for x in lo:
        p = present.get(x.key)
        if p is not None and p["presented_at"] is not None and p["presented_at"] < end:
            st[x.key] = p["pstatus"]
            if p["pstatus"] == "failure":
                fails.append(p["bank_status"] or "Not given by the bank")
    groups: dict = defaultdict(list)
    for x in lo:
        groups[gk(x.due)].append(x)
    for g in sorted(groups):
        xb = groups[g]
        ok_keys = [x.key for x in xb if x.key in nach_amt]
        s_ = [st[x.key] for x in xb if x.key in st]
        out["rows"].append({"key": g, "qm": {
            "due": len(xb), "amt": float(sum(x.emi for x in xb)), "success": len(ok_keys),
            "successAmt": float(sum(nach_amt[k] for k in ok_keys)) if ok_keys else 0.0,
            "presented": len(s_), "presentedOk": s_.count("success"), "failed": s_.count("failure"),
            "cancelled": s_.count("cancelled")}})
    if fails:
        out["reasons"] = [{"reason": k, "count": v} for k, v in Counter(fails).most_common(15)]
    return out


# ----------------------------------------------------------------------------------------- NPA "already paid" ledger
LEDGER_SQL = """
SELECT month, entity, lender, prev, val, created_at, created_by
  FROM qcm.collections_npa_ledger ORDER BY id
"""


def ledger() -> list[dict]:
    """entries of the 'NPA already paid' ledger, oldest first (table missing = empty)"""
    try:
        rs = run_query(LEDGER_SQL)
    except Exception:  # noqa: BLE001
        return []
    return [{"month": r["month"].isoformat()[:7] if hasattr(r["month"], "isoformat") else str(r["month"])[:7],
             "entity": r["entity"], "lender": r["lender"], "prev": float(r["prev"] or 0), "val": float(r["val"]),
             "at": r["created_at"].isoformat() if r["created_at"] else None, "user": r["created_by"]} for r in rs]


def ledger_add(month, lender, val, user=None) -> dict:
    from app.core.database import run_write
    if lender not in LENDER_NAME:
        raise ValueError("lender must be ruloans or fintree")
    m = _d(str(month)[:7] + "-01")
    v = float(val)
    if v < 0 or v != v or v > 1e12:
        raise ValueError("amount must be a positive number")
    prev = next((r["val"] for r in reversed(ledger()) if r["month"] == m.isoformat()[:7] and r["lender"] == lender), 0.0)
    run_write("INSERT INTO qcm.collections_npa_ledger (month, entity, lender, prev, val, created_by) "
              "VALUES (%s, 'qm', %s, %s, %s, %s)", (m, lender, prev, v, user))
    return {"month": m.isoformat()[:7], "entity": "qm", "lender": lender, "prev": prev, "val": v,
            "at": now_ist().isoformat(), "user": user}
