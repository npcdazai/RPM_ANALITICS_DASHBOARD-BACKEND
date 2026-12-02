"""Sign-up cohort funnel table (02-Dec-2026): same layout as the A.F. paid
cohort funnel, built from the per-stage cohort counts."""
from app.services.funnel import STAGES, signup_cohort_table


def _rows(total, completed, rejected=None, pending=None):
    rejected, pending = rejected or {}, pending or {}
    return {i: {"idx": i, "cohort_users": total, "completed": completed.get(i, 0),
                "rejected_here": rejected.get(i, 0), "pending_here": pending.get(i, 0)}
            for i in range(1, len(STAGES) + 1)}


def test_walks_down_and_adds_up():
    n = len(STAGES)
    completed = {1: 98, 2: 80, 3: 40, 4: 10, **{i: 6 for i in range(5, n)}, n: 3}
    t = signup_cohort_table(_rows(100, completed, rejected={2: 5, 4: 20}, pending={2: 13, 3: 40}), 100)
    rows = t["rows"]
    assert len(rows) == n and rows[0]["base"] == 100
    assert sum(r["wip"] + r["rejected"] for r in rows) + rows[-1]["completed"] == 100
    for a, b in zip(rows, rows[1:]):
        assert b["base"] == a["passed"] and b["base"] <= a["base"]       # never climbs back up
    assert rows[1] == {**rows[1], "base": 98, "passed": 80, "rejected": 5, "wip": 13}
    assert rows[-1]["passed"] is None and t["disbursed"] == 3 and t["disbursed_pct"] == 3.0
    assert all(r["base_pct"] <= 100 for r in rows)


def test_never_exceeds_base_with_inconsistent_counts():
    n = len(STAGES)
    # more "completed" than the base at a stage (counts drawn at different moments)
    t = signup_cohort_table(_rows(10, {1: 10, 2: 12, **{i: 0 for i in range(3, n + 1)}}, rejected={2: 1}), 10)
    r = t["rows"][1]
    assert r["passed"] <= r["base"] - r["rejected"] and r["wip"] >= 0


def test_empty_cohort():
    t = signup_cohort_table({}, 0)
    assert t["total"] == 0 and t["disbursed"] == 0 and t["disbursed_pct"] is None
