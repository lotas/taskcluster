-- Compare stored inputs with a later reconstruction of the same checkpoints.
-- Differences can reflect late events, enrichment or retries. No accuracy labels.
BEGIN READ ONLY;
SET LOCAL statement_timeout = '20s';
SET LOCAL max_parallel_workers_per_gather = 0;
WITH sample AS MATERIALIZED (
  SELECT x.task_group_id, x.c_min, x.features, x.checkpoint_at AS tau,
         x.t0, b.t_pred, x.predicted_at
  FROM queue_forecast_c1_shadow x
  JOIN queue_forecast_group_predictions_shadow b ON b.task_group_id=x.task_group_id
    AND b.estimator='B2q*+'||x.c_min||'m' AND b.predicted_at=x.baseline_at
  WHERE x.model_version=:'version' AND x.baseline_at>=:'since'::timestamptz
    AND x.predicted_at < now()-interval '20 minutes'
  ORDER BY x.predicted_at DESC LIMIT 100
), bounds AS (
  SELECT min(tau)-interval '2 hours' AS lo, max(tau) AS hi FROM sample
), runs AS MATERIALIZED (
  SELECT r.pending_at, r.started_at, coalesce(r.started_at,r.resolved_at,'infinity') AS exited,
         t.task_queue_id
  FROM queue_forecast_tasks t JOIN queue_forecast_task_runs r USING(task_id)
  CROSS JOIN bounds
  WHERE t.task_queue_id IN ('releng-hardware/gecko-t-osx-1500-m4','releng-hardware/gecko-t-osx-1500-m4-staging')
    AND t.task_created >= lo-interval '8 days' AND r.pending_at BETWEEN lo-interval '8 days' AND hi
    AND r.priority_at_pending='very-low' AND coalesce(r.started_at,r.resolved_at,'infinity')>lo
), audit AS (
  SELECT s.*, q.*, g.*,
    (SELECT sum(claimed_tasks) FROM (
      SELECT DISTINCT ON (task_queue_id) claimed_tasks
      FROM queue_forecast_worker_counts
      WHERE task_queue_id IN ('releng-hardware/gecko-t-osx-1500-m4','releng-hardware/gecko-t-osx-1500-m4-staging')
        AND sampled_at BETWEEN s.tau-interval '15 minutes' AND s.tau
      ORDER BY task_queue_id,sampled_at DESC
    ) latest) AS claims
  FROM sample s
  CROSS JOIN LATERAL (
    SELECT count(*) FILTER (WHERE pending_at<=s.tau AND exited>s.tau) AS pending,
           count(*) FILTER (WHERE started_at>s.tau-interval '30 minutes' AND started_at<=s.tau) AS starts,
           count(*) FILTER (WHERE pending_at<=s.tau AND exited>s.tau AND task_queue_id LIKE '%-staging') AS staging
    FROM runs
  ) q
  CROSS JOIN LATERAL (
    SELECT count(*) AS known,
      count(*) FILTER (WHERE r.pending_at IS NOT NULL AND r.started_at<=s.tau
                        AND (r.resolved_at IS NULL OR r.resolved_at>s.tau)) AS running,
      count(*) FILTER (WHERE r.pending_at IS NOT NULL AND (r.started_at IS NULL OR r.started_at>s.tau)
                        AND (r.resolved_at IS NULL OR r.resolved_at>s.tau)) AS waiting
    FROM queue_forecast_tasks t LEFT JOIN LATERAL (
      SELECT pending_at,started_at,resolved_at FROM queue_forecast_task_runs r
      WHERE r.task_id=t.task_id AND r.pending_at<=s.tau ORDER BY run_id DESC LIMIT 1
    ) r ON true
    WHERE t.task_group_id=s.task_group_id AND t.task_created BETWEEN s.t0 AND s.t_pred
  ) g
)
SELECT count(*) AS audited,
  count(*) FILTER (WHERE known IS DISTINCT FROM (features->>'n_known')::float8) AS graph_diff,
  count(*) FILTER (WHERE running IS DISTINCT FROM (features->>'state_running_count')::float8) AS running_diff,
  count(*) FILTER (WHERE waiting IS DISTINCT FROM (features->>'state_pending_count')::float8) AS waiting_diff,
  count(*) FILTER (WHERE pending IS DISTINCT FROM (features->>'capacity_pending_very_low')::float8) AS queue_diff,
  count(*) FILTER (WHERE starts IS DISTINCT FROM (features->>'capacity_starts_very_low_30m')::float8) AS starts_diff,
  count(*) FILTER (WHERE claims IS DISTINCT FROM (features->>'capacity_claimed_tasks')::float8) AS claims_diff,
  max(staging) AS peak_staging_pending
FROM audit;
COMMIT;
