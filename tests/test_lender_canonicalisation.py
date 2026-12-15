"""One lender, two legal spellings (15-Dec-2026).

Upstream began sending 'FINTREE FINANCE PVT LTD' alongside 'FINTREE FINANCE
PRIVATE LIMITED' on 14-Dec. lending_loans is a synced replica, so the names
are merged on read instead of rewritten. No database needed."""
import pytest

from app.services import _intel_rules as R
from app.services._sql import intel as I
from app.services._sql.disbursed import lender_matches

CANON = "FINTREE FINANCE PRIVATE LIMITED"
VARIANT = "FINTREE FINANCE PVT LTD"
RULOANS = "RULOANS FINANCIAL SERVICES P LTD"


@pytest.mark.parametrize("given", [CANON, VARIANT, "fintree", "  FINTREE FINANCE PVT LTD  "])
def test_every_spelling_canonicalises_to_one_name(given):
    assert R.canonical_lender(given) == CANON


def test_spellings_cover_both_forms():
    assert set(R.lender_spellings(VARIANT)) == {CANON, VARIANT}
    assert set(R.lender_spellings(CANON)) == {CANON, VARIANT}


def test_a_lender_with_one_spelling_is_unaffected():
    assert R.lender_spellings(RULOANS) == [RULOANS]


def test_unknown_lender_filters_to_itself():
    """An unmapped lender must still filter to its own rows, not to none."""
    assert R.lender_spellings("SOME NEW NBFC") == ["SOME NEW NBFC"]


@pytest.mark.parametrize("blank", [None, "", "   "])
def test_blank_means_no_filter(blank):
    assert R.lender_spellings(blank) is None


def test_intel_predicate_matches_every_spelling():
    b = I.Binder()
    sql = I.filters_sql({"lf": CANON}, b)
    assert "= ANY(" in sql
    assert set(next(iter(b.params.values()))) == {CANON, VARIANT}


def test_intel_none_lender_still_means_null():
    b = I.Binder()
    assert "lender IS NULL" in I.filters_sql({"lf": "none"}, b)


def test_disbursed_predicate_binds_an_array():
    p = lender_matches("d")
    assert "%(lender_names)s::text[] IS NULL" in p
    assert "ll_.lender_name = ANY(%(lender_names)s)" in p


def test_summary_folds_duplicate_lender_rows():
    from app.services.disbursements import _merge_lender_spellings
    merged = _merge_lender_spellings([
        {"lender_name": CANON, "range_cnt": 10, "range_amt": 100.0},
        {"lender_name": RULOANS, "range_cnt": 5, "range_amt": 50.0},
        {"lender_name": VARIANT, "range_cnt": 4, "range_amt": 40.0},
    ])
    assert [r["lender_name"] for r in merged] == [CANON, RULOANS]
    assert merged[0]["range_cnt"] == 14 and merged[0]["range_amt"] == 140.0
    assert merged[1]["range_cnt"] == 5


def test_merge_keeps_non_numeric_fields_from_the_first_row():
    from app.services.disbursements import _merge_lender_spellings
    merged = _merge_lender_spellings([
        {"lender_name": CANON, "cnt": 1, "note": "keep"},
        {"lender_name": VARIANT, "cnt": 2, "note": "drop"},
    ])
    assert merged[0]["note"] == "keep" and merged[0]["cnt"] == 3
