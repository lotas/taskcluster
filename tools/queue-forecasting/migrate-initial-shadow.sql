CREATE TABLE IF NOT EXISTS queue_forecast_initial_shadow (
  task_group_id text NOT NULL,
  model_version text NOT NULL,
  predicted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  baseline_at timestamptz NOT NULL,
  features jsonb NOT NULL,
  p50_s float8 NOT NULL,
  p90_s float8 NOT NULL,
  PRIMARY KEY(task_group_id, model_version),
  CHECK (p50_s > 0 AND p90_s >= p50_s)
);
CREATE INDEX IF NOT EXISTS initial_shadow_predicted_idx ON queue_forecast_initial_shadow(predicted_at);
