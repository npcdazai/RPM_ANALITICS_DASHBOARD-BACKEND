"""Server-side pagination for record-list tables (database-level LIMIT/OFFSET).

One contract for every paged table (intel record lists and admin lists):

Request (query string)
    page        1-based page number                       (default 1)
    page_size   10 | 25 | 50 | 100                         (default 25)
    limit       alias of page_size (any value is snapped to the allowed sizes)
    offset      alternative to page: row offset, must be a multiple of the size
    sort        a column key the table declares sortable   (default: table's)
    dir         asc | desc                                 (default: table's)
    q           free-text search over the table's searchable columns (≤ 80 chars)

Response (`envelope`)
    {rows, total, page, page_size, pages, offset, limit, has_next, has_previous,
     sort, dir, q}

    Database-paged tables (paged_query) do NOT count the matching rows:
    `total` and `pages` are null and `has_next` comes from fetching one row
    more than the page (LIMIT n+1). Counting meant materialising and sorting
    the whole filtered set on every page request. Lists computed in Python
    (paged_rows) know their length for free and still return it.

Ordering is always `<sort column> <dir> NULLS LAST, <unique tiebreak>`, so the
order is total and deterministic: consecutive pages never repeat or skip a row
while the underlying data does not change. Sort keys are whitelisted (mapped to
SQL expressions by the table), never interpolated from the request.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Mapping

from fastapi import HTTPException

from app.core.database import run_query

PAGE_SIZES = (10, 25, 50, 100)
DEFAULT_PAGE_SIZE = 25
MAX_Q = 80
# Query-string keys owned by the paging contract (validated here, never by a page).
PAGING_KEYS = ("page", "page_size", "limit", "offset", "sort", "dir", "q", "format")


@dataclass(frozen=True)
class PageReq:
    page: int = 1
    page_size: int = DEFAULT_PAGE_SIZE
    sort: str | None = None
    dir: str = "desc"
    q: str = ""

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size

    @property
    def limit(self) -> int:
        return self.page_size


@dataclass(frozen=True)
class TableSpec:
    """What a paged table allows. `sortable` maps a column key to the SQL
    expression it sorts by (over the table's base SELECT, aliased `x`)."""
    sortable: Mapping[str, str]
    default_sort: str
    default_dir: str = "desc"
    tiebreak: str = "x.id"                      # unique per row
    search: tuple[str, ...] = field(default_factory=tuple)   # SQL text exprs over `x`


def _int(v, name, lo=None):
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        raise HTTPException(422, f"{name} must be an integer")
    if lo is not None and n < lo:
        raise HTTPException(422, f"{name} must be ≥ {lo}")
    return n


def snap_size(n: int) -> int:
    """Nearest allowed page size at or above n (100 at most)."""
    for s in PAGE_SIZES:
        if n <= s:
            return s
    return PAGE_SIZES[-1]


def parse(q: Mapping, spec: TableSpec) -> PageReq:
    raw_size = q.get("page_size") or q.get("limit")
    size = DEFAULT_PAGE_SIZE if raw_size in (None, "") else snap_size(_int(raw_size, "page_size", 1))
    if q.get("offset") not in (None, ""):
        off = _int(q.get("offset"), "offset", 0)
        if off % size:
            raise HTTPException(422, f"offset must be a multiple of page_size ({size})")
        page = off // size + 1
    else:
        page = 1 if q.get("page") in (None, "") else _int(q.get("page"), "page", 1)
    sort = q.get("sort") or spec.default_sort
    if sort not in spec.sortable:
        raise HTTPException(422, f"sort must be one of: {', '.join(spec.sortable)}")
    d = (q.get("dir") or (spec.default_dir if sort == spec.default_sort else "asc")).lower()
    if d not in ("asc", "desc"):
        raise HTTPException(422, "dir must be asc or desc")
    text = str(q.get("q") or "").strip()[:MAX_Q]
    return PageReq(page=page, page_size=size, sort=sort, dir=d, q=text)


def envelope(rows: list, total: int | None, req: PageReq, has_next: bool | None = None) -> dict:
    """`total=None` = not counted (pages is then null too); pass `has_next`."""
    if total is None:
        pages = None
        has_next = bool(has_next)
    else:
        pages = max(1, -(-total // req.page_size))
        has_next = req.offset + len(rows) < total
    return {"rows": rows, "total": total, "page": req.page, "page_size": req.page_size, "pages": pages,
            "offset": req.offset, "limit": req.limit,
            "has_next": has_next, "has_previous": req.page > 1,
            "sort": req.sort, "dir": req.dir, "q": req.q}


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def order_sql(spec: TableSpec, req: PageReq) -> str:
    """`tiebreak` follows the sort direction unless it fixes its own
    (e.g. "x.journey_id ASC" to mirror a stable sort of an ascending list)."""
    tb = spec.tiebreak if spec.tiebreak.rstrip().upper().endswith((" ASC", " DESC")) \
        else f"{spec.tiebreak} {req.dir.upper()}"
    return f"{spec.sortable[req.sort]} {req.dir.upper()} NULLS LAST, {tb}"


def where_sql(spec: TableSpec, req: PageReq, params: dict) -> str:
    if not (req.q and spec.search):
        return "TRUE"
    params["_pg_q"] = _like(req.q)
    return "(" + " OR ".join(f"({e})::text ILIKE %(_pg_q)s" for e in spec.search) + ")"


def paged_query(base_sql: str, params: dict, spec: TableSpec, req: PageReq,
                run: Callable = run_query, ctes: str = "") -> dict:
    """Page `base_sql` (a SELECT, wrapped as `x`) in the database:
    filter (q) → ORDER BY (sort, tiebreak) → LIMIT/OFFSET. One statement and
    no count: it fetches page_size + 1 rows, and the extra row (dropped) only
    says whether a next page exists. total / pages are null."""
    if req.sort is None:
        req = PageReq(page=req.page, page_size=req.page_size, sort=spec.default_sort,
                      dir=spec.default_dir, q=req.q)
    p = dict(params)
    where = where_sql(spec, req, p)
    p["_pg_lim"], p["_pg_off"] = req.limit + 1, req.offset
    # CTEs go at the top level, never inside `(...) x`: a subquery with its
    # own WITH is not flattened, so ORDER BY ... LIMIT could never use an
    # index that matches the order and always sorted the whole filtered set.
    sql = f"""
        {f"WITH {ctes}" if ctes else ""}
        SELECT x.*
        FROM ({base_sql}) x
        WHERE {where}
        ORDER BY {order_sql(spec, req)}
        LIMIT %(_pg_lim)s OFFSET %(_pg_off)s"""
    # Without a window count the planner tends to pick a parallel full scan
    # for these top-N sorts; run serially (see run_query's `serial`).
    rows = run_query(sql, p, serial=True) if run is run_query else run(sql, p)
    has_next = len(rows) > req.limit
    return envelope(rows[:req.limit], None, req, has_next=has_next)


def paged_rows(rows: list[dict], spec: TableSpec, req: PageReq) -> dict:
    """Server-side paging of a list the service COMPUTES in Python (rows that
    come from ledger logic, not one SQL statement — NPA accounts, allocation
    history). Same contract and ordering rules as paged_query: search over
    `spec.search` row keys, sort by `spec.sortable[key]` (a row key) with
    NULLs last, ties broken by `spec.tiebreak` (a row key, optional ASC/DESC).
    The caller caches `rows` per filter set so a page request does not
    recompute the ledger."""
    if req.sort is None:
        req = PageReq(page=req.page, page_size=req.page_size, sort=spec.default_sort,
                      dir=spec.default_dir, q=req.q)
    out = rows
    if req.q and spec.search:
        needle = req.q.lower()
        out = [r for r in out if any(needle in str(r.get(k) if r.get(k) is not None else "").lower()
                                     for k in spec.search)]
    tb = spec.tiebreak.split()
    tb_key, tb_dir = tb[0], (tb[1].lower() if len(tb) > 1 else req.dir)
    out = sorted(out, key=lambda r: (r.get(tb_key) is None, r.get(tb_key)), reverse=(tb_dir == "desc"))
    key = spec.sortable[req.sort]
    present = [r for r in out if r.get(key) is not None]
    missing = [r for r in out if r.get(key) is None]
    present.sort(key=lambda r: r[key], reverse=(req.dir == "desc"))      # stable: tiebreak order kept
    out = present + missing
    return envelope(out[req.offset:req.offset + req.limit], len(out), req)


def iter_all(fetch_page: Callable[[PageReq], dict], req: PageReq, chunk: int = 100):
    """Every row of a paged table in its sort order, one DB page at a time
    (exports): never materialises the whole result."""
    page = 1
    while True:
        d = fetch_page(PageReq(page=page, page_size=chunk, sort=req.sort, dir=req.dir, q=req.q))
        yield from d["rows"]
        if not d["has_next"]:
            return
        page += 1
