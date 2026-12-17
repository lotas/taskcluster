BEGIN;
CREATE TABLE IF NOT EXISTS queue_forecast_c1_shadow (
  task_group_id text NOT NULL, c_min integer NOT NULL CHECK (c_min IN (15,30,60,120)),
  model_version text NOT NULL, baseline_version text,
  predicted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  baseline_at timestamptz NOT NULL, checkpoint_at timestamptz NOT NULL,
  t0 timestamptz NOT NULL, features jsonb NOT NULL,
  p50_s float8 NOT NULL, p90_s float8 NOT NULL, m4_p90_s float8 NOT NULL,
  PRIMARY KEY(task_group_id,c_min,model_version),
  CHECK (p50_s > 0 AND p90_s >= p50_s AND m4_p90_s >= p90_s)
);
CREATE INDEX IF NOT EXISTS c1_predicted_idx ON queue_forecast_c1_shadow(predicted_at);
CREATE TABLE IF NOT EXISTS queue_forecast_api_counts (
  sampled_at timestamptz NOT NULL, task_queue_id text NOT NULL,
  pending_tasks integer NOT NULL CHECK (pending_tasks >= 0),
  claimed_tasks integer NOT NULL CHECK (claimed_tasks >= 0),
  PRIMARY KEY(sampled_at,task_queue_id)
);
COMMIT;
