"""Projected, cache-only feature blocks for historical try checkpoints.

Older graph snapshots omit blocked_from. Opt in explicitly to evaluating the
older unblocked-aware baseline; keep those results separate from current ones.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from scripts import group_eta_capacity as cap
from scripts import group_eta_pressure as pressure
from scripts.group_eta_dependencies import features
from scripts.group_eta_queue_features import RUN_COLUMNS, active_day_features, cache_paths


def historical_columns(paths, columns, keys, legacy):
    parts = []
    for path in paths:
        cols = list(columns)
        if legacy:
            cols.remove("blocked_from")
        if not legacy and "blocked_from" not in pq.read_schema(path).names:
            raise ValueError(f"Missing blocked_from in {path.name}. Use --legacy for older comparisons.")
        frame = pd.read_parquet(path, columns=cols, use_threads=False)
        frame = frame.loc[frame.task_group_id.isin(keys)].copy()
        if legacy:
            frame["blocked_from"] = np.nan
        parts.append(frame)
    return pd.concat(parts, ignore_index=True)


def states_and_fanin(root, checkpoints, legacy):
    tasks_cols = ["task_group_id", "created", "dependency_count", "first_pending", "blocked_from"]
    run_cols = [*RUN_COLUMNS, "pending", "started", "resolved", "blocked_from"]
    parts = []
    for day, day_rows in checkpoints.groupby("day"):
        day = pd.Timestamp(day)
        keys = day_rows.task_group_id
        tasks = historical_columns(cache_paths(root, day, "tasks"), tasks_cols, keys, legacy)
        runs = historical_columns(cache_paths(root, day, "runs"), run_cols, keys, legacy)
        part = day_rows.assign(t_pred=day_rows.tau - day_rows.c_min * 60)
        states = active_day_features(runs, part)
        fan = []
        for c, ck in part.groupby("c_min"):
            block = features(tasks, ck)
            if not block.graph_tasks.eq(ck.n_known.to_numpy()).all():
                raise ValueError(f"Graph count mismatch for {day} at {c}")
            fan.append(block.drop(columns="graph_tasks").assign(c_min=c))
        parts.append(states.merge(pd.concat(fan), on=["gid", "c_min"], validate="one_to_one"))
        print(f"States {day.date()}: {len(states)} checkpoints", flush=True)
    return pd.concat(parts, ignore_index=True)


def capacity_windows(cache, checkpoints):
    # Pick the earliest window with full two-hour history for each checkpoint.
    remaining = checkpoints.copy()
    parts = []
    for path in sorted(cache.glob("queue_context_runs_*_rfv1.parquet")):
        _, _, _, start, end, _ = path.stem.split("_")
        begin = pd.Timestamp(start, tz="UTC")
        stop = pd.Timestamp(end, tz="UTC")
        keep = (remaining.tau >= begin.timestamp() + 7200) & (remaining.tau < stop.timestamp())
        if not keep.any():
            continue
        worker_start = begin.floor("h").strftime("%Y%m%dT%H%M%S")
        workers = cache / f"worker_counts_{worker_start}_{end}.parquet"
        if not workers.is_file():
            continue
        r = cap.read_m4(path, cap.RUN_COLUMNS)
        w = cap.read_m4(workers, cap.WORKER_COLUMNS)
        part = cap.checkpoint_capacity(remaining[keep], r, w, run_start=begin.timestamp(),
                                       cache_end=stop.timestamp())
        print(f"{path.name}: {len(part)} checkpoints", flush=True)
        parts.append(part)
        remaining = remaining[~keep]
        if remaining.empty:
            break
    if not remaining.empty:
        raise ValueError(f"No window for {len(remaining)} checkpoints")
    return pd.concat(parts, ignore_index=True)


def queue_pressure(root, checkpoints):
    def partitions():
        for path in pressure.run_cache_paths(root, checkpoints):
            with pq.ParquetFile(path) as p:
                yield pd.Timestamp(path.stem).timestamp(), pressure.read_m4_runs(p, False)
    return pressure.checkpoint_pressure(checkpoints, partitions())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / "qf-group-eta")
    parser.add_argument("--cache", type=Path, default=cap.CACHE_DIR)
    parser.add_argument("--legacy", action="store_true")
    parser.add_argument("--blocks", nargs="+", choices=["states", "pressure", "capacity"],
                        default=["states", "pressure", "capacity"])
    args = parser.parse_args()
    args.output.mkdir(exist_ok=True, parents=True)
    ck = pressure.checkpoint_times(args.data_dir, args.predictions)
    keys = ["gid", "c_min"]
    prediction = pd.read_parquet(args.predictions, columns=keys + ["day", "n_known"])
    ck = ck.merge(prediction, on=keys, validate="one_to_one")
    for name in args.blocks:
        if name == "states":
            block = states_and_fanin(args.data_dir, ck, args.legacy)
        elif name == "pressure":
            block = queue_pressure(args.data_dir, ck)
        else:
            block = capacity_windows(args.cache, ck)
        if len(block) != len(ck) or block.duplicated(keys).any():
            raise ValueError(f"Unpaired {name} features")
        block.to_parquet(args.output / f"{name}.parquet", index=False)
        print(f"Wrote {name}: {len(block)}", flush=True)


if __name__ == "__main__":
    main()
