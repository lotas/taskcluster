"""Separate C1/C1m pilot. Dry run unless --write is explicitly passed."""
import argparse
import os
from pathlib import Path

import lightgbm as lgb
import pandas as pd

from scripts import group_eta_baselines as baselines
from scripts.group_eta_c1 import score, version
from scripts.group_eta_capacity import checkpoint_capacity
from scripts.group_eta_competition import day_features
from scripts.group_eta_dependencies import features
from scripts.group_eta_queue_features import active_day_features

# Match the two M4 queues in the frozen worker cache. Use indexed equality
# on the task table instead of a substring scan across all retained tasks.
M4 = ["releng-hardware/gecko-t-osx-1500-m4", "releng-hardware/gecko-t-osx-1500-m4-staging"]

DUE = """
SELECT s.task_group_id, s.n_known, s.model_version AS baseline_version,
       s.predicted_at AS baseline_at, s.p50_s AS p50, s.p90_s AS p90,
       extract(epoch FROM s.t0)::float8 AS t0,
       extract(epoch FROM s.t_pred)::float8 AS t_pred, c.c_min
FROM queue_forecast_group_predictions_shadow s
JOIN (VALUES (15),(30),(60),(120)) c(c_min) ON s.estimator='B2q*+'||c.c_min||'m'
WHERE s.predicted_at >= now()-interval '20 minutes' AND s.repo_family='try'
  AND s.t_pred + make_interval(mins=>c.c_min) BETWEEN now()-interval '30 minutes' AND now()
  AND NOT EXISTS (SELECT 1 FROM queue_forecast_c1_shadow x
    WHERE x.task_group_id=s.task_group_id AND x.c_min=c.c_min AND x.model_version=%(version)s)
ORDER BY s.predicted_at, s.task_group_id LIMIT 100
"""
TASKS = """
SELECT t.task_group_id, t.task_id, t.dependency_count, t.requires, t.dependencies,
       extract(epoch FROM t.task_created)::float8 AS created
FROM queue_forecast_tasks t
WHERE t.task_group_id = ANY(%(gids)s)
  AND t.task_created BETWEEN to_timestamp(%(lo)s) AND to_timestamp(%(hi)s)
"""
RUNS = """
SELECT t.task_group_id, t.task_id, t.task_queue_id,
       extract(epoch FROM t.task_created)::float8 AS created, r.run_id,
       extract(epoch FROM r.pending_at)::float8 AS pending,
       extract(epoch FROM r.started_at)::float8 AS started,
       extract(epoch FROM r.resolved_at)::float8 AS resolved,
       r.reason_resolved, extract(epoch FROM p.predicted_at)::float8 AS predicted_at,
       p.wait_p50_s, p.wait_p90_s, p.run_p50_s, p.run_p90_s
FROM queue_forecast_tasks t
LEFT JOIN queue_forecast_task_runs r ON r.task_id=t.task_id
LEFT JOIN queue_forecast_run_predictions p ON p.task_id=r.task_id AND p.run_id=r.run_id
WHERE t.task_group_id = ANY(%(gids)s)
  AND t.task_created BETWEEN to_timestamp(%(lo)s) AND to_timestamp(%(hi)s)
"""
QUEUE = """
SELECT t.task_queue_id, r.pending_at, r.started_at, r.resolved_at, r.priority_at_pending
FROM queue_forecast_tasks t JOIN queue_forecast_task_runs r USING(task_id)
WHERE t.task_queue_id = ANY(%(queues)s)
  AND t.task_created >= to_timestamp(%(start)s) - interval '8 days'
  AND r.pending_at BETWEEN to_timestamp(%(start)s) - interval '8 days' AND to_timestamp(%(end)s)
  AND (coalesce(r.started_at,r.resolved_at) IS NULL OR coalesce(r.started_at,r.resolved_at)>to_timestamp(%(start)s))
"""
WORKERS = """
SELECT task_queue_id, sampled_at, existing_capacity, running_workers, claimed_tasks
FROM queue_forecast_worker_counts WHERE task_queue_id = ANY(%(queues)s)
AND sampled_at BETWEEN to_timestamp(%(start)s) AND to_timestamp(%(end)s)
"""
INSERT = """
INSERT INTO queue_forecast_c1_shadow
(task_group_id,c_min,model_version,baseline_version,baseline_at,checkpoint_at,t0,features,p50_s,p90_s,m4_p90_s)
VALUES (%s,%s,%s,%s,%s,to_timestamp(%s),to_timestamp(%s),%s::jsonb,%s,%s,%s)
ON CONFLICT DO NOTHING
"""


def assemble(due, tasks, runs, queue, workers):
    due = due.copy().reset_index(drop=True)
    due["gid"] = pd.factorize(due.task_group_id)[0]
    due["day"] = pd.to_datetime(due.t0, unit="s").dt.normalize()
    due["tau"] = due.t_pred + due.c_min * 60
    due["e"] = due.tau - due.t0
    for name in ("pending", "started", "resolved", "predicted_at", "wait_p50_s", "wait_p90_s",
                 "run_p50_s", "run_p90_s", "run_id"):
        runs[name] = runs[name].astype(float)
    # Reconstruct dependency failures separately at each checkpoint. Do not
    # let a subsequent retry hide a failure or reveal a later resolution.
    blocks = []
    for c, part in due.groupby("c_min"):
        group = part.set_index("task_group_id")
        graph = tasks.loc[tasks.created.le(tasks.task_group_id.map(group.t_pred))].copy()
        graph["dependency_count"] = graph.dependency_count.astype(float)
        attempts = runs[runs.task_id.isin(graph.task_id)].copy()
        cutoff = attempts.task_group_id.map(group.tau)
        visible = attempts.loc[attempts.pending.le(cutoff)].sort_values("run_id").copy()
        unfinished = ~visible.resolved.le(visible.task_group_id.map(group.tau))
        visible.loc[unfinished, "resolved"] = float("nan")
        visible.loc[unfinished, "reason_resolved"] = None
        grouped = visible.groupby("task_id")
        graph["first_pending"] = graph.task_id.map(grouped.pending.min())
        graph["n_runs"] = graph.task_id.map(grouped.size()).fillna(0)
        graph["n_unresolved"] = graph.n_runs - graph.task_id.map(grouped.resolved.count()).fillna(0)
        graph["last_resolved"] = graph.task_id.map(grouped.resolved.max())
        last = visible.drop_duplicates("task_id", keep="last").set_index("task_id")
        graph["last_reason"] = graph.task_id.map(last.reason_resolved)
        graph["blocked_from"] = baselines.blocked_from(graph).to_numpy()
        attempts["blocked_from"] = attempts.task_id.map(graph.set_index("task_id").blocked_from)
        blocks.append((active_day_features(attempts, part), day_features(attempts, part),
                       features(graph, part).assign(c_min=c)))
    capacity = checkpoint_capacity(due, queue, workers, run_start=due.tau.min()-7200, cache_end=due.tau.max()+1)
    result = due
    for block in [pd.concat(parts, ignore_index=True) for parts in zip(*blocks)] + [capacity]:
        result = result.merge(block, on=["gid", "c_min"], validate="one_to_one")
    if len(result) != len(due):
        raise ValueError("Incomplete shadow features")
    return result


def records(model, rows, tag):
    pred, x = score(model, rows)
    return [(r.task_group_id, int(r.c_min), tag, r.baseline_version, r.baseline_at, float(r.tau),
             float(r.t0), x.loc[i].to_json(double_precision=15), float(r.abs_median),
             float(r.abs_upper), float(r.m4_upper)) for i, r in pred.iterrows()]


def matching_graphs(due, tasks):
    """Leave changed graphs unpaired without dropping unrelated checkpoints."""
    groups = due.drop_duplicates("task_group_id").set_index("task_group_id")
    visible = tasks.created.between(tasks.task_group_id.map(groups.t0),
                                    tasks.task_group_id.map(groups.t_pred))
    known = tasks.loc[visible]
    counts = known.groupby("task_group_id").size()
    match = due.task_group_id.map(counts).eq(due.n_known)
    if not match.all():
        print(f"Skipped {sum(~match)} of {len(due)} checkpoints due to graph size changes", flush=True)
    return due.loc[match], known.loc[known.task_group_id.isin(due.loc[match, "task_group_id"])]


def predict(conn, path, write):
    def read(sql, params):
        cur = conn.execute(sql, params)
        return pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])

    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    conn.execute("SET LOCAL statement_timeout='10s'")
    conn.execute("SET LOCAL lock_timeout='1s'")
    conn.execute("SET LOCAL max_parallel_workers_per_gather=0")
    tag = version(path)
    due = read(DUE, {"version": tag})
    if due.empty:
        return 0
    tau = due.t_pred + due.c_min * 60
    params = dict(queues=M4, gids=due.task_group_id.unique().tolist(), lo=float(due.t0.min()),
                  hi=float(due.t_pred.max()), start=float(tau.min()-7200), end=float(tau.max()))
    due, tasks = matching_graphs(due, read(TASKS, params))
    if due.empty:
        return 0
    params["gids"] = due.task_group_id.unique().tolist()
    queue = read(QUEUE, params)
    if queue.empty:
        raise ValueError("No M4 queue context")
    rows = assemble(due, tasks, read(RUNS, params), queue, read(WORKERS, params))
    batch = records(lgb.Booster(model_file=str(path)), rows, tag)
    print(f"{tag} checkpoints={len(batch)} missing_worker_samples={rows.capacity_sample_missing.sum()} "
          f"m4_adjusted={sum(r[-1] > r[-2] for r in batch)}", flush=True)
    if write:
        with conn.cursor() as cur:
            cur.executemany(INSERT, batch)
            return cur.rowcount
    return len(batch)


if __name__ == "__main__":
    import psycopg
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=Path("data/c1-shadow/model.txt"))
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=5) as conn:
        count = predict(conn, args.model, args.write)
    print(f"C1/C1m {'inserted' if args.write else 'dry run'} {count} pairs")
