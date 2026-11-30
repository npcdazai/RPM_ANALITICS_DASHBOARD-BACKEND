"""Unit tests for the shared server-side paging contract (app/services/_paging.py). No DB."""
import pytest
from fastapi import HTTPException

from app.services import _paging as PG

SPEC = PG.TableSpec(sortable={"day": "x.day", "amount": "x.amount", "name": "x.name"},
                    default_sort="day", default_dir="desc", tiebreak="x.id", search=("x.name",))


def test_parse_defaults():
    r = PG.parse({}, SPEC)
    assert (r.page, r.page_size, r.sort, r.dir, r.q) == (1, 25, "day", "desc", "")
    assert (r.offset, r.limit) == (0, 25)


@pytest.mark.parametrize("q, page, size", [
    ({"page": "3", "page_size": "10"}, 3, 10),
    ({"page_size": "100", "page": "2"}, 2, 100),
    ({"limit": "50"}, 1, 50),                    # limit = alias of page_size
    ({"limit": "30"}, 1, 50),                    # snapped up to an allowed size
    ({"page_size": "1000"}, 1, 100),             # capped at 100
    ({"offset": "50", "limit": "25"}, 3, 25),    # offset → page
])
def test_parse_page_and_size(q, page, size):
    r = PG.parse(q, SPEC)
    assert (r.page, r.page_size) == (page, size)


@pytest.mark.parametrize("q", [{"page": "0"}, {"page": "x"}, {"page_size": "0"}, {"offset": "-1"},
                               {"offset": "7", "page_size": "25"}, {"sort": "password"}, {"dir": "up"}])
def test_parse_rejects_bad_input(q):
    with pytest.raises(HTTPException) as e:
        PG.parse(q, SPEC)
    assert e.value.status_code == 422


def test_parse_sort_dir_and_search():
    r = PG.parse({"sort": "amount", "q": "  rent  "}, SPEC)
    assert (r.sort, r.dir, r.q) == ("amount", "asc", "rent")    # non-default sort starts ascending
    assert PG.parse({"sort": "amount", "dir": "DESC"}, SPEC).dir == "desc"
    assert len(PG.parse({"q": "x" * 500}, SPEC).q) == PG.MAX_Q


def test_envelope_flags():
    req = PG.PageReq(page=2, page_size=10, sort="day", dir="desc")
    e = PG.envelope(list(range(10)), 35, req)
    assert (e["pages"], e["offset"], e["has_next"], e["has_previous"]) == (4, 10, True, True)
    last = PG.envelope(list(range(5)), 35, PG.PageReq(page=4, page_size=10))
    assert not last["has_next"] and last["has_previous"]
    empty = PG.envelope([], 0, PG.PageReq())
    assert (empty["pages"], empty["has_next"], empty["has_previous"]) == (1, False, False)


def test_order_sql_whitelisted_with_tiebreak():
    req = PG.PageReq(sort="amount", dir="asc")
    assert PG.order_sql(SPEC, req) == "x.amount ASC NULLS LAST, x.id ASC"
    fixed = PG.TableSpec(sortable={"d": "x.d"}, default_sort="d", tiebreak="x.seq ASC")
    assert PG.order_sql(fixed, PG.PageReq(sort="d", dir="desc")) == "x.d DESC NULLS LAST, x.seq ASC"


def test_where_sql_escapes_like_wildcards():
    p = {}
    w = PG.where_sql(SPEC, PG.PageReq(q="50%_off\\"), p)
    assert "ILIKE %(_pg_q)s" in w and p["_pg_q"] == "%50\\%\\_off\\\\%"
    assert PG.where_sql(SPEC, PG.PageReq(q=""), {}) == "TRUE"


def test_paged_query_sql_and_has_next():
    """No count: fetches page_size + 1 rows; the extra row only sets has_next."""
    seen = []

    def run(sql, params):
        seen.append((sql, params))
        return [{"id": i} for i in range(11)]
    out = PG.paged_query("SELECT * FROM t", {"a": 1}, SPEC, PG.PageReq(page=2, page_size=10, sort="name",
                                                                           dir="asc", q="bob"), run=run)
    sql, params = seen[0]
    assert "COUNT(" not in sql and "ORDER BY x.name ASC NULLS LAST, x.id ASC" in sql
    assert params["_pg_lim"] == 11 and params["_pg_off"] == 10 and params["a"] == 1 and params["_pg_q"] == "%bob%"
    assert out["rows"] == [{"id": i} for i in range(10)] and out["has_next"] and out["has_previous"]
    assert out["total"] is None and out["pages"] is None and len(seen) == 1


def test_paged_query_last_page_and_past_the_end():
    calls = []

    def run(sql, params):
        calls.append(sql)
        return [{"id": 1}, {"id": 2}] if len(calls) == 1 else []
    last = PG.paged_query("SELECT * FROM t", {}, SPEC, PG.PageReq(page=3, page_size=10, sort="day"), run=run)
    assert last["rows"] == [{"id": 1}, {"id": 2}] and not last["has_next"]
    past = PG.paged_query("SELECT * FROM t", {}, SPEC, PG.PageReq(page=9, page_size=10, sort="day"), run=run)
    assert past["rows"] == [] and past["total"] is None and not past["has_next"] and len(calls) == 2


ROWS = [{"id": i, "name": n, "amount": a} for i, (n, a) in enumerate(
    [("rent", 500), ("tools", None), ("Rent b", 500), ("ads", 900), ("salary", 100)])]
LSPEC = PG.TableSpec(sortable={"amount": "amount", "name": "name", "pos": "id"}, default_sort="pos",
                     default_dir="asc", tiebreak="id ASC", search=("name",))


def test_paged_rows_sort_nulls_last_stable_tiebreak():
    asc = PG.paged_rows(ROWS, LSPEC, PG.PageReq(page=1, page_size=10, sort="amount", dir="asc"))
    assert [r["id"] for r in asc["rows"]] == [4, 0, 2, 3, 1]          # 500-ties keep id order; None last
    desc = PG.paged_rows(ROWS, LSPEC, PG.PageReq(page=1, page_size=10, sort="amount", dir="desc"))
    assert [r["id"] for r in desc["rows"]] == [3, 0, 2, 4, 1]


def test_paged_rows_pages_cover_everything_once():
    ids = []
    for p in (1, 2, 3):
        d = PG.paged_rows(ROWS, LSPEC, PG.PageReq(page=p, page_size=2))
        ids += [r["id"] for r in d["rows"]]
    assert ids == [0, 1, 2, 3, 4] and d["has_next"] is False


def test_paged_rows_search_case_insensitive():
    d = PG.paged_rows(ROWS, LSPEC, PG.PageReq(q="RENT"))
    assert d["total"] == 2 and {r["id"] for r in d["rows"]} == {0, 2}


def test_iter_all_walks_pages_in_order():
    data = list(range(250))

    def fetch(req):
        rows = data[req.offset:req.offset + req.limit]
        return PG.envelope(rows, len(data), req)
    assert list(PG.iter_all(fetch, PG.PageReq(sort="day"))) == data
