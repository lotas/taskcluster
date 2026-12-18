"""Frozen graph median correction for initial try ETAs. Independent dry-run-first job."""
import argparse
import hashlib
import os
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.group_eta_initial import GRAPH, fit_correction, graph_features, training_rows

DUE = """
SELECT b.task_group_id, extract(epoch FROM b.t0)::float8 AS t0,
       extract(epoch FROM b.t_pred)::float8 AS t_pred, b.n_known,
       b.p50_s AS p50, b.p90_s AS p90, b.predicted_at AS baseline_at
FROM queue_forecast_group_predictions_shadow b
WHERE b.estimator='B1c' AND b.repo_family='try'
  AND b.predicted_at >= now()-interval '20 minutes'
  AND b.t_pred BETWEEN now()-interval '30 minutes' AND now()
  AND NOT EXISTS (SELECT FROM queue_forecast_initial_shadow x
                  WHERE x.task_group_id=b.task_group_id AND x.model_version=%s)
ORDER BY b.predicted_at, b.task_group_id LIMIT 100
"""
TASKS = """
SELECT t.task_group_id, coalesce(t.normalized_name,'?') AS normalized_name,
       extract(epoch FROM t.task_created)::float8 AS created,
       extract(epoch FROM r.first_pending)::float8 AS first_pending
FROM queue_forecast_tasks t
LEFT JOIN LATERAL (SELECT min(pending_at) AS first_pending FROM queue_forecast_task_runs
                   WHERE task_id=t.task_id) r ON true
WHERE t.task_group_id=ANY(%s) AND t.task_created BETWEEN to_timestamp(%s) AND to_timestamp(%s)
"""
INSERT = """
INSERT INTO queue_forecast_initial_shadow
(task_group_id,model_version,baseline_at,features,p50_s,p90_s)
VALUES (%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT DO NOTHING
"""


def assemble(due, tasks):
    tasks = tasks.merge(due[["task_group_id", "t0", "t_pred"]].rename_axis("gid").reset_index(),
                        on="task_group_id", validate="many_to_one")
    tasks = tasks.loc[tasks.created.between(tasks.t0, tasks.t_pred)].copy()
    tasks["first_pending"] = tasks.first_pending.astype(float)
    valid = due.n_known.eq(tasks.groupby("gid").size().reindex(due.index))
    return due.loc[valid].assign(elapsed=due.t_pred - due.t0).join(graph_features(tasks))


def score(model, rows):
    if model.feature_name() != GRAPH:
        raise ValueError("Unexpected initial model schema")
    median = rows.p50 * np.exp(model.predict(rows[GRAPH], num_threads=1))
    upper = np.maximum(median, rows.p90)
    if not np.isfinite([median, upper]).all() or (median <= 0).any():
        raise ValueError("Invalid initial forecast")
    return median, upper


def freeze(frame, cutoff, path):
    train = training_rows(frame.loc[frame.complete], cutoff)
    model = fit_correction(train, GRAPH, "p50")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as f:
        f.write(model.model_to_string())
    saved = lgb.Booster(model_file=str(path))
    np.testing.assert_array_equal(score(saved, train), score(model, train))
    print(f"Verified {len(train)} training predictions after serialization")


def predict(conn, path, write):
    tag = "initial-v1-" + hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    conn.execute("SET LOCAL statement_timeout='10s'")
    conn.execute("SET LOCAL lock_timeout='1s'")
    conn.execute("SET LOCAL max_parallel_workers_per_gather=0")
    cur = conn.execute(DUE, (tag,))
    due = pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])
    if due.empty:
        return 0
    cur = conn.execute(TASKS, (due.task_group_id.tolist(), float(due.t0.min()), float(due.t_pred.max())))
    rows = assemble(due, pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description]))
    print(f"{tag} eligible={len(due)} graph_mismatch={len(due)-len(rows)}")
    if rows.empty:
        return 0
    median, upper = score(lgb.Booster(model_file=str(path)), rows)
    batch = [(r.task_group_id, tag, r.baseline_at, rows.loc[i, GRAPH].to_json(double_precision=15),
              float(median[i]), float(upper[i])) for i, r in rows.iterrows()]
    if write:
        with conn.cursor() as cur:
            cur.executemany(INSERT, batch)
            return cur.rowcount
    return len(batch)


if __name__ == "__main__":
    import psycopg

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=Path("data/initial-shadow/model.txt"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--freeze", type=Path)
    mode.add_argument("--write", action="store_true")
    parser.add_argument("--cutoff", type=pd.Timestamp)
    args = parser.parse_args()
    if args.freeze:
        if args.cutoff is None:
            parser.error("--freeze requires --cutoff")
        freeze(pd.read_parquet(args.freeze), args.cutoff, args.model)
    else:
        with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as conn:
            count = predict(conn, args.model, args.write)
        print(f"Initial {'inserted' if args.write else 'dry run'} {count} pairs")
