"""Offline remaining wait for very-low M4 tasks at real try checkpoints."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd
from lightgbm import LGBMRegressor

from scripts.group_eta_ahead import GRAPH_COLUMNS, reference_intervals, same_priority_ahead
from scripts.group_eta_baselines import metrics
from scripts.group_eta_capacity import CACHE_DIR, CACHE_END, EXPECTED_PRIORITY, RUN_CACHE, RUN_COLUMNS, read_m4
from scripts.group_eta_pressure import checkpoint_times
from scripts.group_eta_queue_features import cache_paths, read_day
from scripts.group_eta_queueaware import _valid, cap_waits, lognormal_cond_q

KEY = ["gid", "c_min"]
QUEUE = "releng-hardware/gecko-t-osx-1500-m4"
CONTEXT = ["capacity_pending_very_low", "capacity_pending_higher", "capacity_claimed_tasks",
           "capacity_starts_very_low_5m", "capacity_starts_very_low_30m",
           "capacity_starts_very_low_120m", "capacity_starts_higher_30m"]
BASIC = ["age", "wait_p50_s", "wait_p90_s", "conditional50", "conditional90"]


def pending_at(runs, checkpoints):
    rows = runs.merge(checkpoints, on="task_group_id")
    rows = rows.loc[rows.created.le(rows.tau - rows.c_min * 60) & rows.pending.le(rows.tau)]
    rows = rows.sort_values("run_id").drop_duplicates([*KEY, "task_id"], keep="last")
    rows = rows.loc[~rows.started.le(rows.tau) & ~rows.resolved.le(rows.tau)
                    & rows.predicted_at.le(rows.tau) & _valid(rows.wait_p50_s, rows.wait_p90_s)]
    rows = cap_waits(rows)
    rows["age"] = rows.tau - rows.pending
    for q in (50, 90):
        wait = lognormal_cond_q(rows.wait_p50_s, rows.wait_p90_s, rows.age, q / 100)
        rows[f"conditional{q}"] = np.maximum(1., wait - rows.age)
    return rows


def add_rank(rows, path):
    raw = read_m4(path, [*RUN_COLUMNS, "task_id", "run_id"])
    intervals = reference_intervals(raw.loc[raw.task_queue_id.eq(QUEUE)])
    same = intervals.loc[intervals.priority_at_pending.eq(EXPECTED_PRIORITY)].reset_index(drop=True)
    ids = ["task_id", "run_id"]
    rows = rows.merge(same[ids + ["exit", "pending"]].rename_axis("position").reset_index(),
                      on=ids, validate="many_to_one", suffixes=("", "_ref"))
    if not np.allclose(rows.pending, rows.pending_ref, rtol=0, atol=1e-5):
        raise ValueError("Different pending timestamps across archives")
    rows = rows.loc[rows.exit.gt(rows.tau)].copy()
    rows["rank"] = same_priority_ahead(same.exit.to_numpy(), rows.position.to_numpy(), rows.tau.to_numpy())
    return rows


def historical_rank(rows):
    parts = []
    for path in sorted(CACHE_DIR.glob("queue_context_runs_*_rfv1.parquet")):
        start, end = path.stem.split("_")[3:5]
        lo = pd.Timestamp(start, tz="UTC").timestamp() + 7200
        hi = pd.Timestamp(end, tz="UTC").timestamp()
        keep = rows.tau.between(lo, hi, inclusive="left")
        if keep.any():
            parts.append(add_rank(rows.loc[keep], path))
            rows = rows.loc[~keep]
        if rows.empty:
            break
    if not rows.empty:
        raise ValueError("Missing historical rank window")
    return pd.concat(parts, ignore_index=True)


def extract(root, predictions, capacity, historical=False):
    checkpoints = checkpoint_times(root, predictions)
    days = pd.read_parquet(predictions, columns=[*KEY, "day"])
    checkpoints = checkpoints.merge(days, on=KEY, validate="one_to_one")
    checkpoints = checkpoints.loc[checkpoints.tau < CACHE_END]
    parts = []
    for day, part in checkpoints.groupby("day"):
        paths = cache_paths(root, pd.Timestamp(day), "runs")
        columns = [*GRAPH_COLUMNS, "predicted_at", "wait_p50_s", "wait_p90_s"]
        runs = read_day(paths, columns, part.task_group_id)
        parts.append(pending_at(runs.loc[runs.task_queue_id.eq(QUEUE)], part))
    rows = pd.concat(parts, ignore_index=True)
    if historical:
        rows = historical_rank(rows)
    else:
        rows = add_rank(rows, CACHE_DIR / RUN_CACHE)
    rows["remaining"] = rows.started - rows.tau
    rows["day"] = pd.to_datetime(rows.day)
    rows = rows.merge(pd.read_parquet(capacity, columns=KEY + CONTEXT), on=KEY, how="left",
                      validate="many_to_one")
    rows["drain"] = rows["rank"] * 7200 / rows.capacity_starts_very_low_120m.clip(lower=1)
    return rows[[*KEY, "day", "tau", "started", "remaining", *BASIC, *CONTEXT, "drain", "rank"]]


def evaluate(frame):
    # This diagnostic is conditional on starting. Never-started tasks have no wait label.
    frame = frame.loc[frame.remaining.gt(0)]
    results = []
    ranked = [*BASIC, *CONTEXT, "rank", "drain"]
    for day, test in frame.groupby("day"):
        train = frame.loc[(frame.day < day - pd.Timedelta(days=2)) & (frame.started < day.timestamp())]
        if train.day.nunique() < 3 or len(train) < 500:
            continue
        base = test[[*KEY, "day", "remaining"]].copy()
        results.append(base.assign(estimator="conditional", p50=test.conditional50, p90=test.conditional90))
        for name, columns in [("age", BASIC), ("pressure", BASIC + CONTEXT),
                              ("rank", ranked), ("ratio", ranked), ("per_slot", ranked)]:
            out = base.assign(estimator=name)
            for q in (50, 90):
                model = LGBMRegressor(objective="quantile", alpha=q / 100, num_leaves=15,
                                      learning_rate=.06, n_estimators=80, min_child_samples=100,
                                      random_state=17, n_jobs=1, verbosity=-1)
                anchor = {"ratio": f"conditional{q}", "per_slot": "rank"}.get(name)
                scale = train[anchor] if anchor else 1.
                model.fit(train[columns], np.log(train.remaining.clip(lower=1) / scale))
                out[f"p{q}"] = np.exp(model.predict(test[columns])) * (test[anchor] if anchor else 1.)
            out["p90"] = np.maximum(out.p50, out.p90)
            results.append(out)
    return pd.concat(results, ignore_index=True)


def report(scores):
    for quiet, period in scores.groupby(scores.day.ge("2026-12-06")):
        print("Quiet" if quiet else "Development", period.day.min(), period.day.max())
        latest = period.groupby(["estimator", *KEY])[["remaining", "p50", "p90"]].max().reset_index()
        for level, data in [("task", period), ("latest start", latest)]:
            for name, rows in data.groupby("estimator"):
                result = metrics(*(rows[key].clip(lower=60) for key in ["remaining", "p50", "p90"]))
                print(level, name, {k: round(v, 3) for k, v in result.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / "qf-group-eta")
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--historical", action="store_true")
    parser.add_argument("--capacity", type=Path, required=True)
    args = parser.parse_args()
    data = extract(args.data_dir, args.predictions, args.capacity, args.historical)
    data.to_parquet(args.output)
    print("Pending observations", len(data), "without observed start", data.started.isna().sum(), flush=True)
    scores = evaluate(data)
    scores.to_parquet(args.output.with_suffix(".scores.parquet"))
    report(scores)
