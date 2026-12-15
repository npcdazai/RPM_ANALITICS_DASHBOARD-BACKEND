"""Lender names: when to merge, and when to keep apart (15-Dec-2026).

FINTREE FINANCE PVT LTD was briefly folded into FINTREE FINANCE PRIVATE
LIMITED as a spelling variant. It is NOT one: it appeared on 14-Dec, lends
over ~19 days against the other's ~32, and the business calls it the PayDay
loan. Folding it hid a new product inside an old one. These tests pin that
it stays separate, and keep the merge machinery honest for a real duplicate.
No database needed."""
import pytest

from app.services import _intel_rules as R
from app.services._sql import intel as I
from app.services._sql.disbursed import lender_matches

CANON = "FINTREE FINANCE PRIVATE LIMITED"
PAYDAY = "FINTREE FINANCE PVT LTD"
RULOANS = "RULOANS FINANCIAL SERVICES P LTD"


# ── the two Fintrees are different products ──────────────────────────────────

def test_payday_is_not_merged_into_the_main_lender():
    """The regression this guards: merging these two hides the PayDay
    product's numbers inside the main one."""
    assert R.lender_spellings(PAYDAY) == [PAYDAY]
    assert R.lender_spellings(CANON) == [CANON]
    assert PAYDAY not in R.LENDER_NAME_VARIANTS.get(CANON, ())


def test_payday_is_labelled_so_the_two_can_be_told_apart():
    """Both names shorten to 'Fintree', so without the product a reader
    cannot tell which row is which."""
    assert I.lender_name(PAYDAY) == "Fintree (PayDay Loan)"
    assert I.lender_name(CANON) == "Fintree"


def test_full_name_carries_the_product_too():
    assert R.with_product(PAYDAY, PAYDAY) == f"{PAYDAY} (PayDay Loan)"
    assert R.with_product(CANON, CANON) == CANON


def test_product_is_display_only_and_never_filters():
    """The filter value stays the raw lender_name; only the text changes."""
    assert R.lender_product(PAYDAY) == "PayDay Loan"
    assert R.lender_spellings(PAYDAY) == [PAYDAY]       # unchanged by labelling


def test_lenders_without_a_product_are_untouched():
    assert I.lender_name(RULOANS) == "Ruloans"
    assert R.lender_product(RULOANS) is None
    assert R.with_product("Ruloans", RULOANS) == "Ruloans"


def test_no_lender_still_reads_no_lender():
    assert I.lender_name(None) == "No lender"
    assert R.lender_product(None) is None


# ── the merge machinery, kept for a genuine duplicate ────────────────────────

def test_spellings_fold_a_real_duplicate(monkeypatch):
    monkeypatch.setattr(R, "LENDER_NAME_VARIANTS", {CANON: (CANON, "FINTREE FIN LTD")})
    monkeypatch.setitem(R.LENDER_ALIASES, "fintree fin ltd", CANON)
    assert set(R.lender_spellings("FINTREE FIN LTD")) == {CANON, "FINTREE FIN LTD"}


def test_canonical_expr_is_a_no_op_with_no_duplicates():
    """Nothing is folded today, so the SQL and its plan stay as they were."""
    assert I.canonical_lender_expr("f.lender") == ("f.lender", {})


def test_canonical_expr_folds_when_a_duplicate_exists(monkeypatch):
    monkeypatch.setattr(R, "LENDER_NAME_VARIANTS", {CANON: (CANON, "FINTREE FIN LTD")})
    expr, params = I.canonical_lender_expr("f.lender")
    assert expr.startswith("CASE WHEN f.lender = ANY(")
    assert set(params["_lv0"]) == {CANON, "FINTREE FIN LTD"}


def test_unknown_lender_filters_to_itself():
    assert R.lender_spellings("SOME NEW NBFC") == ["SOME NEW NBFC"]


@pytest.mark.parametrize("blank", [None, "", "   "])
def test_blank_means_no_filter(blank):
    assert R.lender_spellings(blank) is None


def test_disbursed_predicate_binds_an_array():
    p = lender_matches("d")
    assert "%(lender_names)s::text[] IS NULL" in p
    assert "ll_.lender_name = ANY(%(lender_names)s)" in p


def test_intel_predicate_matches_the_chosen_lender_only():
    b = I.Binder()
    sql = I.filters_sql({"lf": CANON}, b)
    assert "= ANY(" in sql
    assert list(b.params.values())[0] == [CANON]      # PayDay not swept in


def test_intel_none_lender_still_means_null():
    b = I.Binder()
    assert "lender IS NULL" in I.filters_sql({"lf": "none"}, b)


def test_summary_labels_without_merging(monkeypatch):
    from app.services.disbursements import _label_lenders, _merge_lender_spellings
    rows = [{"lender_name": CANON, "range_cnt": 10}, {"lender_name": PAYDAY, "range_cnt": 4}]
    merged = _merge_lender_spellings(rows)
    assert [r["lender_name"] for r in merged] == [CANON, PAYDAY]    # two rows, not one
    labelled = _label_lenders(merged)
    assert labelled[0]["label"] == CANON
    assert labelled[1]["label"] == f"{PAYDAY} (PayDay Loan)"
    assert labelled[1]["lender_name"] == PAYDAY                     # filter value intact
