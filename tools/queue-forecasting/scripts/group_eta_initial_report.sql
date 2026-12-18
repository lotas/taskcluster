-- Initial try shadow. Use baseline insert times, excluding manual startup pairs.
SET statement_timeout = '60s';
SET max_parallel_workers_per_gather = 0;
SELECT count(*) AS eligible, count(x.task_group_id) AS paired,
       round(avg(extract(epoch FROM x.predicted_at-b.predicted_at))) AS added_delay_s,
       round(max(extract(epoch FROM x.predicted_at-b.t_pred))) AS max_age_s,
       count(*) FILTER (WHERE x.p90_s > b.p90_s) AS upper_raised
FROM queue_forecast_group_predictions_shadow b
LEFT JOIN queue_forecast_initial_shadow x ON x.task_group_id=b.task_group_id
  AND x.baseline_at=b.predicted_at AND x.model_version=:'version'
WHERE b.repo_family='try' AND b.estimator='B1c'
  AND b.predicted_at >= :'since'::timestamptz AND b.predicted_at < now()-interval '20 minutes';

WITH pairs AS (
  SELECT b.task_group_id, b.t0, b.t_pred, b.n_known, b.p50_s AS ref50, b.p90_s AS ref90,
         x.p50_s, x.p90_s, x.predicted_at
  FROM queue_forecast_group_predictions_shadow b
  JOIN queue_forecast_initial_shadow x ON x.task_group_id=b.task_group_id AND x.baseline_at=b.predicted_at
  WHERE b.repo_family='try' AND b.estimator='B1c' AND b.predicted_at >= :'since'::timestamptz
    AND x.model_version=:'version' AND b.t_pred < now()-interval '3 days'
), labels AS (
  SELECT p.task_group_id, max(r.resolved_at) FILTER (WHERE (r.run_id=0 AND r.started_at IS NULL
         AND r.reason_resolved='deadline-exceeded' AND r.pending_at=r.resolved_at) IS NOT TRUE) AS finish
  FROM pairs p JOIN queue_forecast_tasks t ON t.task_group_id=p.task_group_id
    AND t.task_created BETWEEN p.t0 AND p.t_pred
  LEFT JOIN queue_forecast_task_runs r ON r.task_id=t.task_id
  GROUP BY p.task_group_id, p.n_known
  HAVING count(DISTINCT t.task_id)=p.n_known AND bool_and(r.resolved_at IS NOT NULL)
), scores AS (
  SELECT date_trunc('week',p.t_pred AT TIME ZONE 'UTC') AS week, l.finish>p.predicted_at AS timely,
         extract(epoch FROM l.finish-p.t0) AS y, v.*
  FROM pairs p JOIN labels l USING(task_group_id)
  CROSS JOIN LATERAL (VALUES ('B1c',ref50,ref90), ('initial',p.p50_s,p.p90_s)) v(est,p50,p90)
  WHERE l.finish>p.t0
)
SELECT week,timely,est,count(*) AS n,avg(abs(y-p50))/60 AS mae_min,
  avg((y BETWEEN p50/2 AND p50*2)::int) AS w2x, avg((y<=p90)::int) AS cov90,
  avg(greatest(.9*(y-p90),.1*(p90-y)))/60 AS pin90_min
FROM scores GROUP BY 1,2,3 ORDER BY 1,2,3;
