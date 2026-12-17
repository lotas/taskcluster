"""Generate offline M4 priority pressure and worker-capacity features for B2q.

The reference cache covers runs still pending at its start and runs arriving
within its window. Backlog and dispatch rates are cache-derived estimates.
Worker snapshots are joined by queue with a 15-minute freshness limit.
"""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.compute as pc
import pyarrow.parquet as pq

from scripts.group_eta_pressure import PRIORITIES, WINDOWS, checkpoint_times
from src.queue_context import PRIORITY_RANK

CACHE_DIR = Path(__file__).resolve().parents[1] / "data" / "cache"
RUN_CACHE = "queue_context_runs_20261117T223000_20261208T000000_rfv1.parquet"
WORKER_CACHE = "worker_counts_20261117T220000_20261208T000000.parquet"
RUN_START = pd.Timestamp("2026-11-17T22:30:00Z").timestamp()
CACHE_END = pd.Timestamp("2026-12-08T00:00:00Z").timestamp()
RUN_COLUMNS = ["task_queue_id", "pending_at", "started_at", "resolved_at", "priority_at_pending"]
WORKER_VALUES = ["existing_capacity", "running_workers", "claimed_tasks"]
WORKER_COLUMNS = ["task_queue_id", "sampled_at", *WORKER_VALUES]
STALENESS_S = 900
EXPECTED_PRIORITY = "very-low"
HIGHER_PRIORITIES = [
    priority for priority, rank in PRIORITY_RANK.items()
    if rank > PRIORITY_RANK[EXPECTED_PRIORITY]
]


def read_m4(path, columns):
    """Filter each projected batch before retaining M4 rows."""
    parts = []
    with pq.ParquetFile(path) as parquet:
        for batch in parquet.iter_batches(batch_size=64_000, columns=columns, use_threads=False):
            m4 = pc.match_substring(batch["task_queue_id"], "osx-1500-m4")
            if pc.any(m4).as_py():
                parts.append(batch.filter(m4).to_pandas(use_threads=False))
    return pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=columns)


def epoch_seconds(values):
    times = pd.to_datetime(values, utc=True)
    return (times - pd.Timestamp(0, tz="UTC")).dt.total_seconds().to_numpy(dtype=float)


def divide(numerator, denominator):
    return np.divide(
        numerator, denominator, out=np.full(len(denominator), np.nan), where=denominator > 0
    )


def queue_events(runs, tau):
    pending = epoch_seconds(runs.pending_at)
    started = epoch_seconds(runs.started_at)
    resolved = epoch_seconds(runs.resolved_at)
    started = np.where(started >= pending, started, np.nan)
    resolved = np.where(resolved >= pending, resolved, np.nan)
    exit_at = np.where(np.isfinite(started), started, resolved)
    priority = runs.priority_at_pending.where(runs.priority_at_pending.isin(PRIORITY_RANK), "unknown")
    known_pending = np.isfinite(pending)

    features = {}
    for value in PRIORITIES:
        selected = known_pending & priority.eq(value).to_numpy(dtype=bool)
        name = value.replace("-", "_")
        arrivals = np.sort(pending[selected])
        exits = np.sort(exit_at[selected & np.isfinite(exit_at)])
        features[f"pending_{name}"] = (
            np.searchsorted(arrivals, tau, side="right")
            - np.searchsorted(exits, tau, side="right")
        )
        starts = np.sort(started[selected & np.isfinite(started)])
        hi = np.searchsorted(starts, tau, side="right")
        for minutes in WINDOWS:
            lo = np.searchsorted(starts, tau - minutes * 60, side="right")
            features[f"starts_{name}_{minutes}m"] = hi - lo
    return features, np.min(pending[known_pending], initial=np.inf)


def worker_samples(samples, tau):
    sampled = epoch_seconds(samples.sampled_at)
    order = np.argsort(sampled, kind="stable")
    sampled = sampled[order]
    idx = np.searchsorted(sampled, tau, side="right") - 1
    age = np.where(idx >= 0, tau - np.append(sampled, np.nan)[idx], np.nan)
    fresh = age <= STALENESS_S
    values = {
        name: np.where(fresh, np.append(samples[name].to_numpy(dtype=float)[order], np.nan)[idx], np.nan)
        for name in WORKER_VALUES
    }
    return values, age, fresh


def checkpoint_capacity(checkpoints, runs, workers, *, run_start=RUN_START, cache_end=CACHE_END):
    tau = checkpoints.tau.to_numpy(dtype=float)
    backlog_covered = (tau >= run_start) & (tau < cache_end)
    workers = workers.loc[workers.sampled_at.notna()]
    by_queue = dict(tuple(runs.groupby("task_queue_id", sort=False)))
    samples_by_queue = dict(tuple(workers.groupby("task_queue_id", sort=False)))

    empty_runs = runs.iloc[:0]
    empty_workers = workers.iloc[:0]
    empty_counts, _ = queue_events(empty_runs, tau)
    counts = {name: np.zeros_like(tau) for name in empty_counts}
    worker_totals = {name: np.zeros_like(tau) for name in WORKER_VALUES}
    worker_observed = {name: np.zeros_like(tau) for name in WORKER_VALUES}
    ratio_sums = {name: np.zeros_like(tau) for name in
                  ("existing_capacity", "pending", "pending_very_low", "pending_higher")}
    ratio_sums.update({name: np.zeros_like(tau) for name in WORKER_VALUES[1:]})
    metric_capacity = {name: np.zeros_like(tau) for name in WORKER_VALUES[1:]}
    n_queues = np.zeros_like(tau)
    n_fresh = np.zeros_like(tau)
    n_static = np.zeros_like(tau)
    n_zero = np.zeros_like(tau)
    n_positive = np.zeros_like(tau)
    max_age = np.full(len(tau), np.nan)

    for queue in sorted(by_queue.keys() | samples_by_queue.keys()):
        events, first_pending = queue_events(by_queue.get(queue, empty_runs), tau)
        for name, values in events.items():
            counts[name] += values
        samples, age, fresh = worker_samples(samples_by_queue.get(queue, empty_workers), tau)
        # A queue first observed after this checkpoint contributes no coverage flag.
        n_queues += (first_pending <= tau) | np.isfinite(age)
        n_fresh += fresh
        max_age = np.fmax(max_age, np.where(fresh, age, np.nan))

        capacity = samples["existing_capacity"]
        n_static += fresh & np.isnan(capacity)
        n_zero += capacity == 0
        positive = capacity > 0
        n_positive += positive
        for name, values in samples.items():
            observed = np.isfinite(values)
            worker_totals[name] += np.where(observed, values, 0)
            worker_observed[name] += observed
            if name in metric_capacity:
                comparable = observed & positive
                ratio_sums[name] += np.where(comparable, values, 0)
                metric_capacity[name] += np.where(comparable, capacity, 0)

        ratio_sums["existing_capacity"] += np.where(positive, capacity, 0)
        pending = sum(values for name, values in events.items() if name.startswith("pending_"))
        ratio_sums["pending"] += np.where(positive, pending, 0)
        ratio_sums["pending_very_low"] += np.where(positive, events["pending_very_low"], 0)
        higher = sum(events[f"pending_{priority.replace('-', '_')}"] for priority in HIGHER_PRIORITIES)
        ratio_sums["pending_higher"] += np.where(positive, higher, 0)

    priority_labels = [value.replace("-", "_") for value in PRIORITIES]
    higher_labels = [value.replace("-", "_") for value in HIGHER_PRIORITIES]
    counts["pending"] = sum(counts[f"pending_{value}"] for value in priority_labels)
    counts["pending_higher"] = sum(counts[f"pending_{value}"] for value in higher_labels)
    fields = {"backlog_missing": (~backlog_covered).astype(int)}
    for name in ("pending", *(key for key in counts if key.startswith("pending_"))):
        fields[name] = np.where(backlog_covered, counts[name], np.nan)
    for minutes in WINDOWS:
        covered = backlog_covered & (tau - minutes * 60 >= run_start)
        for value in priority_labels:
            name = f"starts_{value}_{minutes}m"
            fields[name] = np.where(covered, counts[name], np.nan)
        slices = {"": priority_labels, "_higher": higher_labels, "_very_low": ["very_low"]}
        for suffix, labels in slices.items():
            starts = sum(counts[f"starts_{value}_{minutes}m"] for value in labels)
            name = f"starts{suffix}_{minutes}m"
            fields[name] = np.where(covered, starts, np.nan)
            pending = counts[f"pending{suffix}"]
            drain = np.where(pending == 0, 0, divide(pending * minutes * 60, starts))
            fields[f"drain{suffix}_{minutes}m_s"] = np.where(covered, drain, np.nan)
        fields[f"starts_{minutes}m_missing"] = (~covered).astype(int)

    worker_covered = tau < cache_end
    for name in WORKER_VALUES:
        observed = worker_covered & (worker_observed[name] > 0)
        fields[name] = np.where(observed, worker_totals[name], np.nan)
        fields[f"{name}_missing"] = (~observed).astype(int)
    for name in ("pending", "pending_very_low", "pending_higher"):
        load = divide(ratio_sums[name], ratio_sums["existing_capacity"])
        fields[f"{name}_per_existing_capacity"] = np.where(backlog_covered, load, np.nan)
    for name, capacity in metric_capacity.items():
        load = divide(ratio_sums[name], capacity)
        fields[f"{name}_per_existing_capacity"] = np.where(worker_covered, load, np.nan)

    fields["sample_missing"] = (~worker_covered | (n_fresh == 0)).astype(int)
    fields["sample_max_age_s"] = np.where(worker_covered, max_age, np.nan)
    fields["sample_queue_share"] = np.where(worker_covered, divide(n_fresh, n_queues), np.nan)
    fields["positive_queue_share"] = np.where(worker_covered, divide(n_positive, n_queues), np.nan)
    for name, values in (
        ("queues", n_queues), ("sample_queues", n_fresh), ("static_queues", n_static),
        ("zero_queues", n_zero), ("positive_queues", n_positive),
    ):
        fields[name] = np.where(worker_covered, values, np.nan)
    features = pd.DataFrame(fields, index=checkpoints.index).add_prefix("capacity_")
    return pd.concat([checkpoints[["gid", "c_min"]], features], axis=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / "qf-group-eta")
    parser.add_argument("--predictions", type=Path, default=Path("/tmp/qf-final.parquet"))
    parser.add_argument("--cache-dir", type=Path, default=CACHE_DIR)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    checkpoints = checkpoint_times(args.data_dir, args.predictions)
    runs = read_m4(args.cache_dir / RUN_CACHE, RUN_COLUMNS)
    workers = read_m4(args.cache_dir / WORKER_CACHE, WORKER_COLUMNS)
    result = checkpoint_capacity(checkpoints, runs, workers)
    result.to_parquet(args.output, index=False)
    print(f"wrote {len(result):,} checkpoints using {len(runs):,} M4 runs "
          f"and {len(workers):,} M4 worker snapshots to {args.output}")


if __name__ == "__main__":
    main()
