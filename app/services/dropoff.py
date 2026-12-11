"""Dropoff — Python logic. See docs/architecture/three-layer-refactor.md §5.

Two bare-except: return [] swallows preserved verbatim — one around the
journey_workflow_steps call in summary(), one in step_completion(). Keep
them: the original path tolerates a missing/incomplete steps table.

d0/d1 (N12, 11-Dec-2026): optional inclusive IST days on the journey start;
None = all history (the original behaviour).
"""
from app.repositories import dropoff as repo
from app.utils.serializers import serialize_rows as _serialize


def _not_mpin(s: str) -> bool:
    return "mpin" not in s.lower()


def summary(d0=None, d1=None) -> dict:
    """Backs /summary. One combined query + a time query + a steps query."""
    combined = repo.fetch_combined(d0, d1)

    step_map: dict = {}
    current_map: dict = {}
    status_map: dict = {}
    total_workflows = 0
    for r in combined:
        c = r["cnt"]
        total_workflows += c
        step_map[r["drop_step"]] = step_map.get(r["drop_step"], 0) + c
        current_map[r["cur_step"]] = current_map.get(r["cur_step"], 0) + c
        status_map[r["status"]] = status_map.get(r["status"], 0) + c

    dropoff_steps_data = sorted(
        [{"step": k, "cnt": v} for k, v in step_map.items()
         if k != "Completed / Active" and _not_mpin(k)],
        key=lambda x: -x["cnt"],
    )
    current_steps_data = sorted(
        [{"step": k, "cnt": v} for k, v in current_map.items() if _not_mpin(k)],
        key=lambda x: -x["cnt"],
    )
    status_dist = sorted(
        [{"status": k, "cnt": v} for k, v in status_map.items()],
        key=lambda x: -x["cnt"],
    )

    completed = status_map.get("completed", 0)
    dropped = sum(v for k, v in step_map.items() if k != "Completed / Active")
    drop_rate = (dropped / total_workflows * 100) if total_workflows > 0 else 0

    time_rows = repo.fetch_time_analysis_filtered(d0, d1)

    try:
        comp_rows = repo.fetch_step_completion_filtered(d0, d1)
        step_completion_list = _serialize(comp_rows)
        for row in step_completion_list:
            t = row["total"] or 1
            row["comp_rate"] = round(row["completed"] / t * 100, 1)
            row["fail_rate"] = round(row["failed"] / t * 100, 1)
    except Exception:
        step_completion_list = []

    return {
        "total_workflows": total_workflows,
        "completed": completed,
        "dropped": dropped,
        "drop_rate": round(drop_rate, 1),
        "dropoff_steps": dropoff_steps_data,
        "current_steps": current_steps_data,
        "status_distribution": status_dist,
        "time_analysis": _serialize(time_rows),
        "step_completion": step_completion_list,
    }


def steps(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_dropoff_steps(d0, d1))


def current_steps(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_current_steps(d0, d1))


def workflow_status(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_workflow_status(d0, d1))


def time_analysis(d0=None, d1=None) -> list[dict]:
    return _serialize(repo.fetch_time_analysis(d0, d1))


def step_completion(d0=None, d1=None) -> list[dict]:
    """Preserves the original bare-except swallow verbatim."""
    try:
        return _serialize(repo.fetch_step_completion(d0, d1))
    except Exception:
        return []


def kpis(d0=None, d1=None) -> dict:
    rows = repo.fetch_kpi_rows(d0, d1)
    total = sum(r["cnt"] for r in rows)
    completed = sum(r["cnt"] for r in rows if r["status"] == "completed")
    dropped = sum(r["cnt"] for r in rows if r["step"] != "Completed / Active")
    drop_rate = (dropped / total * 100) if total > 0 else 0
    return {
        "total_workflows": total,
        "completed": completed,
        "dropped": dropped,
        "drop_rate": round(drop_rate, 1),
    }
