"""Read-only replay of initial ETA corrections against stored live try forecasts."""
import argparse
import os
import time
from pathlib import Path

import pandas as pd
import psycopg

from scripts.group_eta_baselines import blocked_mask
from scripts.group_eta_initial import evaluate, graph_features, paired_intervals, report
from scripts.group_eta_live import B2_TASKS_SQL, B2_TASKS_COLS

REFERENCE = """
SELECT task_group_id, extract(epoch FROM t0)::float8 AS t0,
       extract(epoch FROM t_pred)::float8 AS t_pred, n_known, p50_s AS p50, p90_s AS p90
FROM queue_forecast_group_predictions_shadow
WHERE repo_family='try' AND estimator='B1c' AND t0 >= %s AND t0 < %s
AND t_pred < now() - interval '3 days'
ORDER BY t0, task_group_id
"""


def summarize(ref, tasks):
    tasks = tasks.merge(ref[["task_group_id", "t0", "t_pred"]].rename_axis("gid").reset_index(),
                        on="task_group_id", validate="many_to_one")
    tasks = tasks.loc[tasks.created.between(tasks.t0, tasks.t_pred)].copy()
    tasks["end"] = tasks.last_resolved.mask(blocked_mask(tasks))
    groups = tasks.groupby("gid")
    ref = ref.copy()
    ref["settled"] = groups.last_resolved.max()
    ref["span"] = groups.end.max() - ref.t0
    ref["elapsed"] = ref.t_pred - ref.t0
    ref["day"] = pd.to_datetime(ref.t0, unit="s").dt.normalize()
    ref["estimator"] = "B1c"
    ref["complete"] = (ref.n_known.eq(groups.size()) & groups.n_runs.min().gt(0)
                       & groups.n_unresolved.sum().eq(0) & ref.span.gt(0))
    return ref.drop(columns="task_group_id").join(graph_features(tasks)).rename_axis("gid")


def read_batch(conn, batch):
    params = dict(gids=batch.task_group_id.tolist(), lo=float(batch.t0.min()), hi=float(batch.t_pred.max()))
    try:
        tasks = pd.DataFrame(conn.execute(B2_TASKS_SQL, params).fetchall(), columns=B2_TASKS_COLS)
    except psycopg.errors.QueryCanceled as error:
        if len(batch) < 2 or "statement timeout" not in str(error):
            raise
        time.sleep(3)
        mid = len(batch) // 2
        return pd.concat([read_batch(conn, batch.iloc[:mid]), read_batch(conn, batch.iloc[mid:])])
    return summarize(batch, tasks)


def extract(conn, start, stop, parts_dir):
    parts_dir.mkdir(exist_ok=False)
    cur = conn.execute(REFERENCE, (start, stop))
    ref = pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])
    print(f"Eligible B1c groups: {len(ref)}", flush=True)
    parts = []
    for i in range(0, len(ref), 50):
        batch = ref.iloc[i:i + 50]
        part = read_batch(conn, batch)
        part.to_parquet(parts_dir / f"{i:06d}.parquet")
        parts.append(part)
        if not i % 1000:
            print(f"Through {batch.index.max()} on {parts[-1].day.max()}", flush=True)
        time.sleep(.5)
    return pd.concat(parts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--start", required=True, type=pd.Timestamp)
    parser.add_argument("--stop", required=True, type=pd.Timestamp)
    args = parser.parse_args()
    os.nice(19)
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, connect_timeout=5) as conn:
        conn.execute("SET default_transaction_read_only=on")
        conn.execute("SET timezone='UTC'")
        conn.execute("SET statement_timeout='10s'")
        conn.execute("SET lock_timeout='1s'")
        conn.execute("SET max_parallel_workers_per_gather=0")
        frame = extract(conn, args.start, args.stop, args.output.with_suffix(".parts"))
    frame.to_parquet(args.output)
    print(frame.complete.value_counts())
    rows = evaluate(frame.loc[frame.complete])
    rows.reset_index().to_parquet(args.output.with_suffix(".scores.parquet"), index=False)
    report(rows)
    paired_intervals(rows)
