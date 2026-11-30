"""Queued exports for the Lending Intelligence pages (INTEL_PORT_PLAN.md §0.7).

    POST /api/intel/export/{page}        -> {job_id}   (Excel: every table of the page)
    POST /api/intel/export/leads.csv     -> {job_id}   (lead explorer rows, streamed)
    GET  /api/intel/export/jobs/{id}     -> status (+ download_url when done)
    GET  /api/intel/export/jobs/{id}/file

The request thread only validates and enqueues; `python -m app.workers.exports run`
builds the file. No new queue dependency: a Redis list (`qm:export:queue`) and
one Redis hash per job (`qm:export:job:<id>`, 48 h TTL).

Storage: local directory EXPORT_DIR (default <backend>/exports). Files are
deleted after EXPORT_TTL_HOURS (default 24) by the worker. Object storage
(S3 + signed URL) can replace `_store()` later; the API contract stays the same.

The page data comes from the same cache entry the page route uses
(`intel_<page>_<key_of(f)>`), so exporting a page someone just viewed costs no
extra query.
"""
from __future__ import annotations

import csv
import json
import os
import re
import time
import uuid
from pathlib import Path

from app.core import cache

QUEUE_KEY = "qm:export:queue"
JOB_PREFIX = "qm:export:job:"
JOB_TTL_SECONDS = 48 * 3600
EXPORT_DIR = Path(os.getenv("EXPORT_DIR", Path(__file__).resolve().parents[2] / "exports"))
EXPORT_TTL_HOURS = float(os.getenv("EXPORT_TTL_HOURS", "24"))
LEADS_CSV = "leads.csv"


class QueueUnavailable(RuntimeError):
    pass


def _redis():
    if not cache._redis_ok or cache._client is None:
        raise QueueUnavailable("export queue unavailable (Redis is down)")
    return cache._client


# ── Queue ────────────────────────────────────────────────────────────────────

def enqueue(page: str, f: dict, user: str | None) -> str:
    r = _redis()
    job_id = uuid.uuid4().hex
    r.hset(JOB_PREFIX + job_id, mapping={
        "status": "queued", "page": page, "f": json.dumps(f, default=str),
        "user": user or "", "created_at": str(time.time()),
    })
    r.expire(JOB_PREFIX + job_id, JOB_TTL_SECONDS)
    r.lpush(QUEUE_KEY, job_id)
    return job_id


def get_job(job_id: str) -> dict | None:
    if not re.fullmatch(r"[0-9a-f]{32}", job_id or ""):
        return None
    job = _redis().hgetall(JOB_PREFIX + job_id)
    return job or None


def _set(job_id: str, **fields) -> None:
    _redis().hset(JOB_PREFIX + job_id, mapping={k: str(v) for k, v in fields.items()})


def next_job(timeout: int = 1) -> str | None:
    # The shared client has socket_timeout=2 (app/core/cache.py); a BRPOP that
    # blocks longer than that raises TimeoutError on an empty queue. Stay under it.
    item = _redis().brpop(QUEUE_KEY, timeout=min(timeout, 1))
    return item[1] if item else None


# ── Builders ─────────────────────────────────────────────────────────────────

def page_data(page: str, f: dict) -> dict:
    """The page payload through the page route's own cache entry."""
    import importlib
    from app.routers._intel_common import envelope, key_of
    svc = importlib.import_module(f"app.services.intel_{page}")
    return cache.cached(f"intel_{page}_{key_of(f)}", lambda: envelope(f, svc.page))


def _cols(sec: dict) -> list[tuple[str, str, str]]:
    cols = []
    for c in sec.get("columns") or []:
        if isinstance(c, dict):
            cols.append((c["key"], c.get("label", c["key"]), c.get("fmt", "auto")))
        else:
            cols.append((c[0], c[1], c[2] if len(c) > 2 else "auto"))
    if not cols and sec.get("x"):
        cols = [(sec["x"], sec["x"], "text")] + [(k, lab, "auto") for k, lab in sec.get("series") or []]
    return cols


def write_xlsx(page: str, f: dict, d: dict, path: Path) -> None:
    """Port of Mis_portal_manish/app.py:845-903: a Summary sheet (KPIs + needs)
    and one sheet per table / chart section."""
    import xlsxwriter
    wb = xlsxwriter.Workbook(str(path), {"constant_memory": True, "nan_inf_to_errors": True})
    hdr = wb.add_format({"bold": True, "bg_color": "#37474F", "font_color": "white", "border": 1,
                         "text_wrap": True, "valign": "top"})
    ttl = wb.add_format({"bold": True, "font_size": 12, "font_color": "#1F4E78"})
    num = wb.add_format({"num_format": "[>=10000000]#,##,##,##0;[>=100000]#,##,##0;#,##0", "border": 1})
    dec = wb.add_format({"num_format": "#,##0.00", "border": 1})
    txt = wb.add_format({"border": 1})
    tot = wb.add_format({"bold": True, "bg_color": "#D9E1F2", "border": 1})

    ws = wb.add_worksheet("Summary")
    ws.set_column(0, 0, 42)
    ws.set_column(1, 2, 40)
    ws.write(0, 0, f"QuickMoney — {page} — {f.get('d0', '')} to {f.get('d1', '')}", ttl)
    kpis = d.get("kpis") or []
    for i, k in enumerate(kpis):
        v = k.get("value")
        ws.write(i + 2, 0, k.get("label"), txt)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            ws.write_number(i + 2, 1, v, dec)
        else:
            ws.write(i + 2, 1, "" if v is None else str(v), txt)
        ws.write(i + 2, 2, k.get("note") or "", txt)
    r0 = len(kpis) + 4
    for i, n in enumerate(d.get("needs") or []):
        ws.write(r0 + i, 0, "Needed: " + str(n.get("item", "")), txt)
        ws.write(r0 + i, 1, str(n.get("why", "")), txt)
        ws.write(r0 + i, 2, str(n.get("how", "")), txt)

    used = {"summary"}
    for s in d.get("sections") or []:
        if s.get("type") != "table" and not s.get("rows"):
            continue
        cols = _cols(s)
        name = re.sub(r"[\[\]:*?/\\]", " ", s.get("title", "Table"))[:28].strip() or "Table"
        base, n_ = name, 2
        while name.lower() in used:
            name = f"{base[:25]} {n_}"
            n_ += 1
        used.add(name.lower())
        w = wb.add_worksheet(name)
        for c_, (_, label, _) in enumerate(cols):
            w.set_column(c_, c_, max(10, min(45, len(str(label)) + 4)))
        w.freeze_panes(3, 1)
        w.write(0, 0, s.get("title", ""), ttl)
        for c_, (_, label, _) in enumerate(cols):
            w.write(2, c_, label, hdr)
        if (s.get("paging") or {}).get("id"):
            # Paged record list: the page payload holds page 1 only — export every
            # row, fetched from the database 100 at a time in the table's order.
            from app.services import intel_tables
            rows = list(intel_tables.all_rows(page, s["paging"]["id"], f))
        else:
            rows = list(s.get("rows") or []) + ([s["total"]] if s.get("total") else [])
        for r_, row in enumerate(rows):
            is_total = bool(s.get("total")) and r_ == len(rows) - 1 or bool(row.get("total") is True)
            for c_, (key, _, fmt) in enumerate(cols):
                v = row.get(key)
                if isinstance(v, (dict, list)):
                    v = None
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    w.write_number(3 + r_, c_, v, tot if is_total else
                                   (dec if fmt in ("pct", "days", "inr2", "pp") else num))
                else:
                    w.write(3 + r_, c_, "" if v is None else str(v), tot if is_total else txt)
        if s.get("note"):
            w.write(4 + len(rows), 0, s["note"])
    wb.close()


def write_leads_csv(f: dict, path: Path) -> int:
    from app.services import intel_leads
    n = 0
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = None
        for row in intel_leads.iter_csv_rows(f):
            if writer is None:
                writer = csv.DictWriter(fh, fieldnames=list(row))
                writer.writeheader()
            writer.writerow(row)
            n += 1
    return n


# ── Worker step ──────────────────────────────────────────────────────────────

def run_job(job_id: str) -> None:
    job = get_job(job_id)
    if not job:
        return
    page, f = job["page"], json.loads(job["f"])
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    _set(job_id, status="running", started_at=time.time())
    try:
        if page == LEADS_CSV:
            path = EXPORT_DIR / f"{job_id}.csv"
            rows = write_leads_csv(f, path)
            name = f"QM_journeys_{f.get('d0', '')}_{f.get('d1', '')}.csv"
        else:
            path = EXPORT_DIR / f"{job_id}.xlsx"
            write_xlsx(page, f, page_data(page, f), path)
            rows = ""
            name = f"QM_{page}_{f.get('d0', '')}_{f.get('d1', '')}.xlsx"
        _set(job_id, status="done", finished_at=time.time(), file=path.name, filename=name, rows=rows)
    except Exception as e:  # noqa: BLE001 — record and keep the worker alive
        _set(job_id, status="failed", finished_at=time.time(), error=f"{type(e).__name__}: {e}"[:500])


def cleanup(now: float | None = None) -> int:
    now = now or time.time()
    if not EXPORT_DIR.exists():
        return 0
    n = 0
    for p in EXPORT_DIR.iterdir():
        if p.suffix in (".xlsx", ".csv") and now - p.stat().st_mtime > EXPORT_TTL_HOURS * 3600:
            p.unlink(missing_ok=True)
            n += 1
    return n


def file_path(job: dict) -> Path | None:
    name = job.get("file") or ""
    if not re.fullmatch(r"[0-9a-f]{32}\.(xlsx|csv)", name):
        return None
    p = EXPORT_DIR / name
    return p if p.exists() else None
