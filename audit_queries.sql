SELECT version();

-- Table sizes, estimated row counts, and scan vs. write activity
SELECT
  schemaname,
  relname AS table_name,
  n_live_tup AS est_rows,
  n_dead_tup AS dead_rows,
  pg_size_pretty(pg_table_size(relid)) AS table_size,
  pg_size_pretty(pg_indexes_size(relid)) AS index_size,
  pg_size_pretty(pg_total_relation_size(relid)) AS total_size,
  seq_scan,
  idx_scan,
  n_tup_ins + n_tup_upd + n_tup_del AS write_activity
FROM pg_stat_user_tables
ORDER BY pg_total_relation_size(relid) DESC;

-- Existing indexes
SELECT schemaname, tablename, indexname, indexdef
FROM pg_indexes
WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
ORDER BY tablename, indexname;

-- Foreign keys and constraints
SELECT
  tc.table_schema,
  tc.table_name,
  tc.constraint_type,
  tc.constraint_name,
  kcu.column_name
FROM information_schema.table_constraints tc
JOIN information_schema.key_column_usage kcu
  ON tc.constraint_name = kcu.constraint_name
  AND tc.table_schema = kcu.table_schema
WHERE tc.table_schema NOT IN ('pg_catalog', 'information_schema')
ORDER BY tc.table_name, tc.constraint_type;

-- Top 25 slowest queries (requires pg_stat_statements)
SELECT
  calls,
  round(total_exec_time::numeric, 2) AS total_ms,
  round(mean_exec_time::numeric, 2) AS mean_ms,
  rows,
  left(query, 200) AS query_snippet
FROM pg_stat_statements
ORDER BY total_exec_time DESC
LIMIT 25;
