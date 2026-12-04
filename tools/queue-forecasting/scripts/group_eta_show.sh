#!/usr/bin/env bash
# Show recent shadow task-group ETAs (group-eta-plan.md P2) next to actuals.
#   scripts/group_eta_show.sh [hours=6] [family=try] [estimator=B1c]
# finish_p50/p90 are wall-clock UTC estimates; actual is filled once every task
# of the original graph has resolved (blank = still running).
# Blocked tasks don't hold actual open: no run yet, requires all-completed, and a dependency whose
# latest run ended with a final non-completed reason (or that is itself blocked); same rule as
# src/api.js GROUP_SUMMARY_SQL (2026-12-04). Once expired (never ran, deadline-exceeded) they don't
# set actual either (label 'ran').
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
hours="${1:-6}"; fam="${2:-try}"; est="${3:-B1c}"
docker compose exec -T postgres psql -U postgres -d forecasting -X -q \
  -v hours="$hours" -v fam="$fam" -v est="$est" <<'SQL'
\pset footer off
WITH RECURSIVE p AS (
  SELECT * FROM queue_forecast_group_predictions_shadow
  WHERE estimator = :'est' AND repo_family = :'fam'
    AND t_pred > now() - make_interval(hours => :hours)
), kt AS (
  SELECT p.task_group_id, t.task_id, t.requires, t.dependencies,
         r.run_id, r.started_at, r.pending_at, r.resolved_at, r.reason_resolved
  FROM p
  JOIN queue_forecast_tasks t ON t.task_group_id = p.task_group_id
   AND t.task_created >= p.t0 AND t.task_created <= p.t_pred
  LEFT JOIN LATERAL (
    SELECT run_id, started_at, pending_at, resolved_at, reason_resolved FROM queue_forecast_task_runs r
    WHERE r.task_id = t.task_id ORDER BY run_id DESC LIMIT 1
  ) r ON true
), edges AS (
  SELECT kt.task_id, d.dep FROM kt CROSS JOIN LATERAL unnest(kt.dependencies) AS d(dep)
  WHERE kt.run_id IS NULL AND kt.requires = 'all-completed'
), bad AS (
  SELECT task_id FROM kt
  WHERE resolved_at IS NOT NULL
    AND reason_resolved <> ALL ('{completed,worker-shutdown,claim-expired,intermittent-task}'::text[])
  UNION
  SELECT e.task_id FROM edges e JOIN bad b ON b.task_id = e.dep
), lab AS (
  SELECT kt.task_group_id,
         max(kt.resolved_at) FILTER (WHERE (kt.run_id = 0 AND kt.started_at IS NULL AND kt.reason_resolved = 'deadline-exceeded' AND kt.pending_at = kt.resolved_at) IS NOT TRUE) AS done_at,
         bool_or(kt.resolved_at IS NULL AND NOT (kt.run_id IS NULL AND b.task_id IS NOT NULL)) AS running
  FROM kt LEFT JOIN bad b USING (task_id)
  GROUP BY 1
)
SELECT p.task_group_id, p.n_known AS tasks,
       to_char(p.t0, 'DD HH24:MI') AS pushed,
       to_char(p.t0 + make_interval(secs => p.p50_s), 'DD HH24:MI') AS finish_p50,
       to_char(p.t0 + make_interval(secs => p.p90_s), 'DD HH24:MI') AS finish_p90,
       CASE WHEN l.running THEN '' ELSE to_char(l.done_at, 'DD HH24:MI') END AS actual,
       CASE WHEN l.running THEN ''
            WHEN l.done_at <= p.t0 + make_interval(secs => p.p90_s) THEN 'in' ELSE 'LATE' END AS vs_p90
FROM p JOIN lab l USING (task_group_id)
ORDER BY p.t0 DESC;
SQL
