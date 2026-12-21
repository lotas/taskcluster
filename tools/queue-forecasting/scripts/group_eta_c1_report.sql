-- Paired mature try groups. Include the shadow coverage denominator separately.
SET statement_timeout = '60s';
SET max_parallel_workers_per_gather = 0;
SELECT count(*) AS eligible, count(x.task_group_id) AS paired,
       max(x.predicted_at - x.checkpoint_at) AS max_lag
FROM queue_forecast_group_predictions_shadow b
LEFT JOIN queue_forecast_c1_shadow x ON x.task_group_id=b.task_group_id
  AND b.estimator='B2q*+'||x.c_min||'m' AND x.model_version=:'version' AND x.baseline_at=b.predicted_at
WHERE b.repo_family='try' AND b.estimator IN ('B2q*+15m','B2q*+30m','B2q*+60m','B2q*+120m')
  AND b.predicted_at >= :'since'::timestamptz AND b.predicted_at < now()-interval '20 minutes';

WITH b AS (
  SELECT x.*, s.t_pred, s.p50_s AS ref50, s.p90_s AS ref90, s.n_known
  FROM queue_forecast_c1_shadow x JOIN queue_forecast_group_predictions_shadow s
    ON s.task_group_id=x.task_group_id AND s.estimator='B2q*+'||x.c_min||'m'
  WHERE x.model_version=:'version' AND x.baseline_at=s.predicted_at AND s.predicted_at >= :'since'::timestamptz
    AND s.t_pred < now()-interval '3 days' AND s.repo_family='try'
), pg AS (
  SELECT DISTINCT task_group_id,t0,t_pred,n_known FROM b
), labels AS (
  SELECT pg.task_group_id,
    max(r.resolved_at) FILTER (WHERE (r.run_id=0 AND r.started_at IS NULL
      AND r.reason_resolved='deadline-exceeded' AND r.pending_at=r.resolved_at) IS NOT TRUE) AS finish
  FROM pg JOIN queue_forecast_tasks t ON t.task_group_id=pg.task_group_id
    AND t.task_created BETWEEN pg.t0 AND pg.t_pred
  LEFT JOIN queue_forecast_task_runs r ON r.task_id=t.task_id
  GROUP BY pg.task_group_id, pg.n_known
  HAVING count(DISTINCT t.task_id)=pg.n_known AND bool_and(r.resolved_at IS NOT NULL)
), scores AS (
  SELECT date_trunc('week', b.t_pred AT TIME ZONE 'UTC') AS week, b.c_min, v.est,
    l.finish>b.predicted_at AS timely,
    CASE WHEN (b.features->>'capacity_claimed_tasks')::float8 > 0
      THEN CASE WHEN (b.features->>'capacity_pending_very_low')::float8 >=
                     10*(b.features->>'capacity_claimed_tasks')::float8
                THEN 'high' ELSE 'below_gate' END
      ELSE 'unknown' END AS pressure,
    greatest(60,extract(epoch FROM l.finish-b.checkpoint_at)) AS y,
    greatest(60,v.p50-extract(epoch FROM b.checkpoint_at-b.t0)) AS p50,
    greatest(60,v.p90-extract(epoch FROM b.checkpoint_at-b.t0)) AS p90
  FROM b JOIN labels l USING(task_group_id)
  CROSS JOIN LATERAL (VALUES ('B2q*',b.ref50,b.ref90),('C1',b.p50_s,b.p90_s),
                             ('C1m',b.p50_s,b.m4_p90_s)) v(est,p50,p90)
  WHERE l.finish>b.checkpoint_at
)
SELECT week,c_min,est,coalesce(pressure,'all') AS pressure,
  coalesce(timely::text,'all') AS timely,count(*) AS n,avg(abs(y-p50))/60 AS mae_min,
  avg((y BETWEEN p50/2 AND p50*2)::int) AS w2x, avg((y<=p90)::int) AS cov90,
  avg(greatest(.9*(y-p90),.1*(p90-y)))/60 AS pin90_min
-- Use pressure='all', timely='true' for the primary checkpoint comparison.
FROM scores GROUP BY GROUPING SETS (
  (week,c_min,est), (week,c_min,est,timely), (week,c_min,est,pressure,timely)
)
ORDER BY 1,2,3,4,5;

-- Stability across consecutive observed checkpoints of the same group.
WITH updates AS (
  SELECT x.task_group_id, x.c_min, x.checkpoint_at, x.predicted_at, x.p50_s, s.p50_s AS ref,
    lag(x.p50_s) OVER w AS prev, lag(s.p50_s) OVER w AS ref_prev
  FROM queue_forecast_c1_shadow x JOIN queue_forecast_group_predictions_shadow s
    ON s.task_group_id=x.task_group_id AND s.estimator='B2q*+'||x.c_min||'m'
  WHERE x.model_version=:'version' AND x.baseline_at=s.predicted_at AND s.predicted_at >= :'since'::timestamptz
  WINDOW w AS (PARTITION BY x.task_group_id ORDER BY x.c_min)
)
SELECT c_min,count(*) AS n,count(prev) AS revisions,
       avg((abs(ref-ref_prev)>1800)::int) AS baseline_large,
       avg((abs(p50_s-prev)>1800)::int) AS c1_large,
       percentile_cont(.9) WITHIN GROUP (ORDER BY extract(epoch FROM predicted_at-checkpoint_at)) AS p90_lag_s
FROM updates GROUP BY 1 ORDER BY 1;
