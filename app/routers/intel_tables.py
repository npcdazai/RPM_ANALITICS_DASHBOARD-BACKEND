"""Lending Intelligence — paged record-list tables.

    GET /api/intel/{page}/table/{table_id}

Query: the page's own filters (validated with the page router's PAGE_EXTRAS,
exactly like the page and its export) plus the paging contract of
app/services/_paging.py: page, page_size (10|25|50|100) or limit/offset,
sort, dir, q. `format=csv` streams every matching row (same filters, sort and
search) as CSV instead of one page.

Response: {filters, rows, total, page, page_size, pages, offset, limit,
           has_next, has_previous, sort, dir, q}
Permission: the page's own (dash.<page>).
"""
from __future__ import annotations

import csv
import io

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.core.cache import cached_endpoint
from app.core.roles import UserPrincipal
from app.routers._intel_common import key_of, require_ready, resolve_filters
from app.routers.auth import require_auth
from app.routers.intel_exports import _BOOK_PAGES, _PERMISSION, _page_router, _prepare
from app.services import _paging as PG, intel_tables as TB

router = APIRouter()


def _passthrough(value, name):
    return value


@router.get("/{page}/table/{table_id}")
def get_table(page: str, table_id: str, request: Request,
              principal: UserPrincipal = Depends(require_auth)):
    found = TB.lookup(page, table_id)
    mod = _page_router(page)
    if found is None or mod is None:
        raise HTTPException(404, f"unknown table: {page[:40]}/{table_id[:40]}")
    perm = _PERMISSION.get(page, f"dash.{page}")
    if not principal.has_permission(perm):
        raise HTTPException(403, f"missing_permission: requires {perm!r}")
    fn, spec = found
    extras = {**mod.PAGE_EXTRAS[page], **{k: _passthrough for k in PG.PAGING_KEYS}}
    f = resolve_filters(request, extras, getattr(mod, "PAGE_MAX_DAYS", {}).get(page, 400))
    for k in PG.PAGING_KEYS:
        f.pop(k, None)
    require_ready(*(("journey_facts", "loan_book") if page in _BOOK_PAGES else ("journey_facts",)))
    f = _prepare(mod, page, f, principal)
    req = PG.parse(request.query_params, spec)

    if request.query_params.get("format") == "csv":
        return _csv(page, table_id, f, req)

    rk = f"p{req.page}_s{req.page_size}_{req.sort}_{req.dir}_{req.q}"
    return cached_endpoint(f"intel_tbl_{page}_{table_id}_{key_of(f)}_{key_of({'r': rk})}",
                           lambda: {"filters": f, **fn(f, req)})


def _csv(page: str, table_id: str, f: dict, req: PG.PageReq) -> StreamingResponse:
    from app.services.export_jobs import page_data
    sec = next((s for s in page_data(page, f).get("sections") or []
                if (s.get("paging") or {}).get("id") == table_id), None)
    cols = [(c["key"], c["label"]) if isinstance(c, dict) else (c[0], c[1]) for c in (sec or {}).get("columns") or []]
    fn, _ = TB.lookup(page, table_id)

    def gen():
        buf = io.StringIO()
        w = csv.writer(buf)
        yield "﻿"
        w.writerow([lab for _, lab in cols])
        for row in PG.iter_all(lambda r: fn(f, r), req):
            w.writerow(["" if row.get(k) is None else row.get(k) for k, _ in cols])
            if buf.tell() > 64_000:
                yield buf.getvalue()
                buf.seek(0)
                buf.truncate()
        yield buf.getvalue()

    return StreamingResponse(gen(), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="QM_{page}_{table_id}.csv"'})
