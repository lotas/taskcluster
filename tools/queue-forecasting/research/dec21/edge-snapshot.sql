-- Prospective pilot input only. Use one consistent statement snapshot and bound
-- the batch to five recent try groups. No historical as-of inference from enriched_at.
BEGIN READ ONLY;
SET LOCAL statement_timeout='8s';
SET LOCAL lock_timeout='1s';
SET LOCAL max_parallel_workers_per_gather=0;
SET LOCAL timezone='UTC';
COPY (
  WITH recent AS MATERIALIZED (
    SELECT task_group_id, t0, t_pred, n_known, statement_timestamp() AS observed
    FROM queue_forecast_group_predictions_shadow
    WHERE repo_family='try' AND estimator='B1c'
      AND predicted_at >= statement_timestamp()-interval '45 minutes'
      AND t_pred BETWEEN statement_timestamp()-interval '35 minutes'
                     AND statement_timestamp()-interval '15 minutes'
    ORDER BY t_pred DESC, task_group_id LIMIT 5
  ), graph AS MATERIALIZED (
    SELECT g.*, t.task_id, t.dependencies, t.requires, t.normalized_name,
           count(*) OVER (PARTITION BY g.task_group_id) AS graph_size
    FROM recent g JOIN queue_forecast_tasks t USING (task_group_id)
    WHERE t.task_created BETWEEN g.t0 AND g.t_pred
  ), state AS MATERIALIZED (
    SELECT t.*, r.run_id, r.started_at, r.resolved_at, r.reason_resolved
    FROM graph t LEFT JOIN LATERAL (
      SELECT run_id, started_at, resolved_at, reason_resolved
      FROM queue_forecast_task_runs
      WHERE task_id=t.task_id AND pending_at<=t.observed
      ORDER BY run_id DESC LIMIT 1
    ) r ON true
  )
  SELECT c.observed, c.task_group_id, c.t_pred, c.n_known, c.graph_size,
         c.task_id AS child_id, c.normalized_name, c.requires,
         cardinality(c.dependencies) AS dependency_count, e.parent_id,
         CASE WHEN e.parent_id IS NULL THEN NULL
              WHEN p.task_id IS NULL THEN 'outside_graph'
              WHEN p.run_id IS NULL THEN 'unreleased'
              WHEN p.resolved_at<=c.observed THEN coalesce(p.reason_resolved,'unknown')
              WHEN p.started_at<=c.observed THEN 'running'
              ELSE 'pending' END AS parent_state
  FROM state c LEFT JOIN LATERAL unnest(c.dependencies) e(parent_id) ON true
  LEFT JOIN state p ON p.task_group_id=c.task_group_id AND p.task_id=e.parent_id
  WHERE c.run_id IS NULL
  ORDER BY c.task_group_id, c.task_id, e.parent_id
) TO STDOUT WITH (FORMAT csv, HEADER true);
COMMIT;
