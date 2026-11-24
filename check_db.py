from app.core.database import run_query

print("=== PG STAT ===", flush=True)
for r in run_query("SELECT pid, application_name, now() - query_start AS dur, state, left(query, 120) AS q FROM pg_stat_activity WHERE application_name = 'qm-rollup-worker'"):
    print(r, flush=True)

print("=== WATERMARKS ===", flush=True)
for r in run_query("SELECT source, synced_upto, backfilled_at, last_success_at, rows_written FROM analytics.rollup_watermarks"):
    print(r, flush=True)

print("=== JOURNEY FACTS COUNT ===", flush=True)
c = run_query("SELECT count(1) AS c FROM analytics.journey_facts")
print("count:", c[0]["c"], flush=True)
