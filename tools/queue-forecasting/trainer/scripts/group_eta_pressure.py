"""Offline M4 queue pressure at frozen try B2q checkpoints.

Run from trainer/ with --data-dir ~/qf-group-eta --predictions <parquet>
--output <parquet>. The run cache is partitioned by task creation date.
The pressure estimates cover grouped tasks on M4-labeled queues in that cache.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from scripts.group_eta_queue_features import RUN_COLUMNS, cache_paths, read_day
from src.queue_context import PRIORITY_RANK

BASELINE = "B2q*f1-b1"
WINDOWS = (5, 30, 120)
PRIORITIES = (*PRIORITY_RANK, "unknown")


def checkpoint_times(data_dir, predictions):
    columns = ["gid", "c_min", "day", "e", "estimator", "repo_family"]
    pred = pd.read_parquet(predictions, columns=columns)
    pred = pred.loc[(pred.estimator == BASELINE) & (pred.repo_family == "try")].copy()
    if pred.empty or pred.day.isna().any() or pred.duplicated(["gid", "c_min"]).any():
        raise ValueError("expected one row per try B2q checkpoint")

    # The benchmark uses union_categoricals on files in sorted path order.
    categories = {}
    for path in sorted((data_dir / "tasks").glob("*.parquet")):
        with pq.ParquetFile(path) as parquet:
            if parquet.num_row_groups:
                column = parquet.read_row_group(0, columns=["task_group_id"]).column(0)
                for chunk in column.chunks:
                    categories.update(dict.fromkeys(chunk.dictionary.to_pylist()))
    pred["task_group_id"] = pred.gid.map(dict(enumerate(categories)))
    if pred.task_group_id.isna().any():
        raise ValueError("prediction gids missing from task cache")

    parts = []
    for day, part in pred.groupby("day", sort=True):
        day = pd.Timestamp(day)
        tasks = read_day(cache_paths(data_dir, day, "tasks"),
                         ["task_group_id", "created"], part.task_group_id)
        t0 = part.task_group_id.map(tasks.groupby("task_group_id", observed=True).created.min())
        if not pd.to_datetime(t0, unit="s").dt.normalize().eq(day).all():
            raise ValueError(f"{day.date()}: group day mismatch")
        tau = t0 + part.e
        if not np.isfinite(tau).all() or tau.lt(t0).any():
            raise ValueError(f"{day.date()}: invalid checkpoint timestamp")
        parts.append(part[["gid", "c_min", "task_group_id"]].assign(tau=tau))
    return pd.concat(parts, ignore_index=True)


def read_m4_runs(parquet, has_priority):
    """Project only the relevant columns and filter before converting to pandas."""
    columns = [*RUN_COLUMNS, "pending", "started", "resolved"]
    if has_priority:
        columns.append("priority_at_pending")
    parts = []
    for batch in parquet.iter_batches(batch_size=64_000, columns=columns, use_threads=False):
        queues = pc.cast(batch["task_queue_id"], pa.string())
        parts.append(batch.filter(pc.match_substring(queues, "osx-1500-m4")).to_pandas())
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=columns)


def pressure_runs(runs):
    """Build pending intervals and dispatch events independent of any checkpoint."""
    runs = runs.loc[runs.run_id.notna()].drop_duplicates(["task_id", "run_id"]).copy()
    runs["pending"] = runs.pending.where(runs.pending.ge(runs.created))
    runs["started"] = runs.started.where(runs.started.ge(runs.pending.fillna(runs.created)))
    resolved = runs.resolved.where(runs.resolved.ge(runs.pending))
    end = np.fmin(runs.started, resolved).fillna(np.inf)
    # In case an earlier run is missing its exit, a visible retry supersedes it.
    arrivals = runs.loc[runs.pending.notna()].sort_values(["pending", "run_id"])
    next_pending = arrivals.groupby("task_id", sort=False).pending.shift(-1)
    runs["exit"] = np.fmin(end, next_pending.reindex(runs.index))
    return runs


def event_summary(runs, tau, with_priority):
    pending = runs.loc[runs.pending.notna()].sort_values("pending")
    arrivals = pending.pending.to_numpy(dtype=float)
    starts = np.sort(runs.started.dropna().to_numpy(dtype=float))
    exits = pending.exit.to_numpy(dtype=float)

    def count_pending(arrival, exit_time):
        return (np.searchsorted(arrival, tau, side="right")
                - np.searchsorted(np.sort(exit_time), tau, side="right"))

    counts = {"pending_count": count_pending(arrivals, exits)}
    for name, times in (("arrivals", arrivals), ("starts", starts)):
        hi = np.searchsorted(times, tau, side="right")
        for minutes in WINDOWS:
            lo = np.searchsorted(times, tau - minutes * 60, side="right")
            counts[f"{name}_{minutes}m_count"] = hi - lo

    # Prefix maximum exits identify the first arrival whose interval still covers tau.
    oldest_idx = np.searchsorted(np.maximum.accumulate(exits), tau, side="right")
    oldest = np.append(arrivals, np.inf)[oldest_idx]
    oldest = np.where(oldest <= tau, oldest, np.inf)
    last_start = np.append(-np.inf, starts)[np.searchsorted(starts, tau, side="right")]

    if with_priority:
        priority = pending.get("priority_at_pending", pd.Series(index=pending.index, dtype="string"))
        priority = priority.astype("string").where(priority.isin(PRIORITY_RANK), "unknown").to_numpy()
        for value in PRIORITIES:
            mask = priority == value
            counts[f"pending_{value.replace('-', '_')}_count"] = count_pending(arrivals[mask], exits[mask])
    return counts, oldest, last_start


def checkpoint_pressure(checkpoints, partitions, with_priority=False):
    tau = checkpoints.tau.to_numpy(dtype=float)
    indices_by_group = checkpoints.groupby("task_group_id", observed=True, sort=False).indices
    empty = pd.DataFrame(columns=["pending", "started", "exit"])
    totals, oldest, last_start = event_summary(empty, tau, with_priority)
    own = {name: np.zeros_like(values) for name, values in totals.items()}
    for day_start, raw in partitions:
        runs = pressure_runs(raw)
        if runs.empty:
            continue
        current = np.flatnonzero(tau >= day_start)
        counts, pending_since, last = event_summary(runs, tau[current], with_priority)
        for name, values in counts.items():
            totals[name][current] += values
        oldest[current] = np.minimum(oldest[current], pending_since)
        last_start[current] = np.maximum(last_start[current], last)

        matching = runs[runs.task_group_id.isin(indices_by_group)]
        for group_id, group_runs in matching.groupby("task_group_id", observed=True, sort=False):
            idx = indices_by_group[group_id]
            idx = idx[tau[idx] >= day_start]
            counts, _, _ = event_summary(group_runs, tau[idx], with_priority)
            for name, values in counts.items():
                own[name][idx] += values

    fields = {
        "oldest_pending_age_s": np.where(np.isfinite(oldest), tau - oldest, np.nan),
        "last_start_age_s": np.where(np.isfinite(last_start), tau - last_start, np.nan),
        "group_pending_share": np.divide(own["pending_count"], totals["pending_count"],
                                        out=np.full(len(tau), np.nan), where=totals["pending_count"] > 0),
    }
    others = {name: values - own[name] for name, values in totals.items()}
    for prefix, counts in (("", totals), ("group_", own), ("other_", others)):
        fields.update({prefix + name: values for name, values in counts.items()})
        for minutes in WINDOWS:
            starts = counts[f"starts_{minutes}m_count"]
            pending = counts["pending_count"]
            fields[f"{prefix}starts_{minutes}m_per_min"] = starts / minutes
            fields[f"{prefix}drain_{minutes}m_s"] = np.divide(
                pending * (minutes * 60), starts,
                out=np.where(pending == 0, 0.0, np.nan), where=starts > 0,
            )
    fields["no_dispatch_30m"] = (totals["pending_count"] > 0) & (totals["starts_30m_count"] == 0)
    features = pd.DataFrame(fields, index=checkpoints.index).add_prefix("m4_pressure_")
    return pd.concat([checkpoints[["gid", "c_min"]], features], axis=1)


def run_cache_paths(data_dir, checkpoints):
    latest = pd.to_datetime(checkpoints.tau.max(), unit="s").normalize()
    existing = sorted(path for path in (data_dir / "runs").glob("*.parquet")
                      if pd.Timestamp(path.stem) <= latest)
    first_window = pd.to_datetime(checkpoints.tau.min() - max(WINDOWS) * 60, unit="s").normalize()
    if not existing or pd.Timestamp(existing[0].stem) > first_window:
        raise ValueError("run cache must cover the full 120-minute window before the first checkpoint")
    paths = [data_dir / "runs" / f"{date.date()}.parquet"
             for date in pd.date_range(existing[0].stem, latest)]
    missing = set(paths) - set(existing)
    if missing:
        raise ValueError(f"missing run cache partition {min(missing)}")
    return paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--predictions", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    checkpoints = checkpoint_times(args.data_dir, args.predictions)
    paths = run_cache_paths(args.data_dir, checkpoints)
    priority_paths = set()
    for path in paths:
        with pq.ParquetFile(path) as parquet:
            if "priority_at_pending" in parquet.schema_arrow.names:
                priority_paths.add(path)

    def partitions():
        for path in paths:
            with pq.ParquetFile(path) as parquet:
                runs = read_m4_runs(parquet, path in priority_paths)
            yield pd.Timestamp(path.stem).timestamp(), runs

    result = checkpoint_pressure(checkpoints, partitions(), with_priority=bool(priority_paths))
    result.to_parquet(args.output, index=False)
    print(f"wrote {len(result):,} checkpoints from {len(paths)} run partitions to {args.output}"
          f" ({len(priority_paths)} partitions with priority)")


if __name__ == "__main__":
    main()
