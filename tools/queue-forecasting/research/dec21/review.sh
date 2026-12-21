#!/usr/bin/env bash
# Read-only operational evidence. No migrations, service changes or recurring jobs.
set -euo pipefail
cd "$(dirname "$0")/../.."
mode=${1:-health}
case "$mode" in
  health|scores|waits) ;;
  *) echo "Usage: $0 [health|scores|waits]" >&2; exit 2 ;;
esac
db=(docker compose exec -T -e PGOPTIONS="-c default_transaction_read_only=on -c lock_timeout=1s -c max_parallel_workers_per_gather=0 -c timezone=UTC" postgres psql -X -U postgres -d forecasting -v ON_ERROR_STOP=1)
c1=(-v version=c1-v1-3a9c9eca8508c000 -v since=2026-12-17T15:33:47Z)
if [[ $mode == waits ]]; then
  # Single connection, 120 samples over an hour. Keep SQL text and task IDs out of output.
  {
    for ((sample=1; sample<=120; sample++)); do
      cat <<'SQL'
SET statement_timeout='3s';
SELECT clock_timestamp() AS observed, pid, backend_type,
       now()-query_start AS age, wait_event_type, wait_event,
       CASE WHEN query ILIKE '%wait_all_good%' THEN 'dashboard bands'
            WHEN query ILIKE '%queue_forecast_c1_shadow%' THEN 'C1'
            WHEN query ILIKE '%queue_forecast_group_predictions_shadow%' THEN 'group forecasts'
            WHEN query ILIKE '%priority_at_pending%' AND query ILIKE '%coalesce(r.started_at,r.resolved_at)%' THEN 'queue history'
            ELSE 'other' END AS work,
       CASE WHEN wait_event_type='Lock' THEN pg_blocking_pids(pid) END AS blockers
FROM pg_stat_activity WHERE state='active' AND pid<>pg_backend_pid() AND datname=current_database()
ORDER BY age DESC;
SQL
      if ((sample < 120)); then sleep 30; fi
    done
  } | "${db[@]}" -P pager=off
  exit
fi
if [[ $mode == health ]]; then
  uptime
  docker compose ps
  docker compose logs --timestamps --since 96h dashboard-gen |
    grep -E 'cache|queryAggregations|groupedBands|queryGroupEtaScored|queryShadowVsServed|dashboard written' || true
  docker compose exec -T dashboard-gen node -e '
    const fs = require("node:fs");
    for (const file of ["groups.html", "group-score-cache.json"]) {
      const path = "/dashboard/" + file;
      console.log(file, fs.statSync(path).mtime.toISOString());
      if (file.endsWith(".json")) {
        const obj = JSON.parse(fs.readFileSync(path, "utf8"));
        const rows = obj.data?.rows ?? obj.rows;
        if (!Array.isArray(rows)) throw Error("Unknown scorecard format");
        console.log("labels", rows.length, "mature", rows.filter(r => r.mature).length,
          "mature complete B1c", rows.filter(r => r.mature && !r.incomplete && r.estimator === "B1c").length);
      }
    }'
  "${db[@]}" "${c1[@]}" < scripts/group_eta_c1_health.sql
else
  "${db[@]}" "${c1[@]}" < scripts/group_eta_c1_report.sql
  "${db[@]}" -v version=initial-v1-b50265d354ed9963 -v since=2026-12-17T16:24:57Z < scripts/group_eta_initial_report.sql
fi
