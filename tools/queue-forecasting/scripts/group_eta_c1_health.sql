-- Operational checks before labels mature. Run with the report's since and version.
SET statement_timeout = '20s';
SET max_parallel_workers_per_gather = 0;
WITH eligible AS (
  SELECT b.task_group_id, b.predicted_at, c.c_min, b.t_pred + make_interval(mins=>c.c_min) AS checkpoint
  FROM queue_forecast_group_predictions_shadow b
  JOIN (VALUES (15),(30),(60),(120)) c(c_min) ON b.estimator='B2q*+'||c.c_min||'m'
  WHERE b.repo_family='try' AND b.predicted_at >= :'since'::timestamptz
    AND b.predicted_at < now()-interval '20 minutes'
)
SELECT b.c_min, count(*) AS eligible, count(x.predicted_at) AS paired,
  count(*) FILTER (WHERE b.predicted_at-b.checkpoint > interval '30 minutes') AS already_stale,
  round(avg(extract(epoch FROM x.predicted_at-b.predicted_at))) AS mean_extra_s,
  round(max(extract(epoch FROM x.predicted_at-b.checkpoint))) AS max_age_s,
  count(*) FILTER (WHERE (x.features->>'capacity_sample_missing')::float8 > 0) AS missing_worker,
  count(*) FILTER (WHERE x.m4_p90_s > x.p90_s) AS m4_adjusted,
  count(*) FILTER (WHERE (x.features->>'contest_active_count')::float8 = 0) AS no_active_runs
FROM eligible b LEFT JOIN queue_forecast_c1_shadow x
  ON b.task_group_id=x.task_group_id AND b.c_min=x.c_min AND x.model_version=:'version'
  AND x.baseline_at=b.predicted_at
GROUP BY 1 ORDER BY 1;

-- One comparison per worker-counter sample. Nearest API response within 90 seconds,
-- including later samples for diagnostics only. No imputation for unmatched rows.
WITH matched AS (
  SELECT w.task_queue_id, w.claimed_tasks AS local_claims, a.claimed_tasks AS api_claims,
         a.pending_tasks, abs(extract(epoch FROM a.sampled_at-w.sampled_at)) AS skew_s
  FROM queue_forecast_worker_counts w
  LEFT JOIN LATERAL (
    SELECT * FROM queue_forecast_api_counts a WHERE a.task_queue_id=w.task_queue_id
      AND a.sampled_at BETWEEN w.sampled_at-interval '90 seconds' AND w.sampled_at+interval '90 seconds'
    ORDER BY abs(extract(epoch FROM a.sampled_at-w.sampled_at)), a.sampled_at LIMIT 1
  ) a ON true
  WHERE w.sampled_at BETWEEN :'since'::timestamptz AND now()-interval '2 minutes'
    AND w.task_queue_id LIKE '%osx-1500-m4%'
)
SELECT task_queue_id, count(*) AS worker_samples, count(api_claims) AS matched,
  round(avg(skew_s),1) AS mean_skew_s, round(avg(api_claims-local_claims),1) AS api_minus_local,
  round(avg(abs(api_claims-local_claims)),1) AS mae_claims,
  max(abs(api_claims-local_claims)) AS max_gap, max(pending_tasks) AS peak_matched_pending
FROM matched GROUP BY 1 ORDER BY 1;

-- B2* commits before B2q*. Once B2* exists the scheduler skips that checkpoint.
-- These gaps are invisible in the C1 denominator. They can also reflect model
-- eligibility differences. A failure before both writes is invisible here too.
SELECT date_trunc('hour', b.predicted_at AT TIME ZONE 'UTC') AS hour_utc,
       count(*) AS b2_rows, count(*) FILTER (WHERE q.task_group_id IS NULL) AS without_b2q,
       count(*) FILTER (WHERE q.task_group_id IS NULL AND b.repo_family='try') AS try_without_b2q
FROM queue_forecast_group_predictions_shadow b
JOIN (VALUES (15),(30),(60),(120)) c(c_min) ON b.estimator='B2*+'||c.c_min||'m'
LEFT JOIN queue_forecast_group_predictions_shadow q
  ON q.task_group_id=b.task_group_id AND q.estimator='B2q*+'||c.c_min||'m'
WHERE b.predicted_at >= :'since'::timestamptz AND b.predicted_at < now()-interval '20 minutes'
GROUP BY 1 HAVING count(*) FILTER (WHERE q.task_group_id IS NULL)>0
ORDER BY 1;
