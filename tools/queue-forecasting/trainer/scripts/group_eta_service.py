"""Evaluate M4 service proxies independently of group completion labels.

Take hourly snapshots, predict the following hour's very-low starts from
trailing windows, and score only hours fully covered by the reference cache.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_capacity import CACHE_DIR, RUN_COLUMNS, WORKER_COLUMNS, epoch_seconds, read_m4


def snapshot_target(runs, timestamps, horizon=3600):
    starts = np.sort(epoch_seconds(runs.loc[
        runs.priority_at_pending.eq("very-low") & runs.started_at.notna(), "started_at"]))
    return np.searchsorted(starts, timestamps + horizon, side="right") - np.searchsorted(
        starts, timestamps, side="right")


def window(root, start, end, run_file, worker_file, *, frequency="h"):
    cache_end = pd.Timestamp(run_file.stem.split("_")[4], tz="UTC")
    cache_start = pd.Timestamp(run_file.stem.split("_")[3], tz="UTC")
    if end >= cache_end or start < cache_start + pd.Timedelta(hours=2):
        raise ValueError("Full observation windows required")
    # Work from a single cache snapshot to avoid double counting overlapping extracts.
    from scripts.group_eta_capacity import checkpoint_capacity
    runs = read_m4(root / run_file, RUN_COLUMNS)
    workers = read_m4(root / worker_file, WORKER_COLUMNS)
    dates = pd.date_range(start, end, freq=frequency, inclusive="left")
    ts = (dates - pd.Timestamp(0, tz="UTC")).total_seconds().to_numpy()
    points = pd.DataFrame({"gid": range(len(ts)), "c_min": 0, "tau": ts})
    block = checkpoint_capacity(points, runs, workers, run_start=cache_start.timestamp(),
                                cache_end=cache_end.timestamp())
    result = pd.DataFrame({"time": dates, "pending": block.capacity_pending_very_low,
                           "priority_ahead": block.capacity_pending_higher,
                           "claimed": block.capacity_claimed_tasks,
                           "starts_30": 2 * block.capacity_starts_very_low_30m,
                           "starts_120": block.capacity_starts_very_low_120m / 2,
                           "actual": snapshot_target(runs, ts)})
    return result


def regimes(x):
    positive = x.claimed.gt(0) & x.claimed.notna()
    return np.select([~positive, x.pending.ge(10 * x.claimed), x.pending.ge(x.claimed)],
                     ["missing", "high", "moderate"], default="low")


def report(x):
    x = x.assign(regime=regimes(x))
    rows = []
    for (period, regime), group in x.groupby(["period", "regime"]):
        rows.append(dict(period=period, regime=regime, hours=len(group),
                         days=group.time.dt.date.nunique(), pending=group.pending.median(),
                         claims=group.claimed.median(), next_hour=group.actual.median(),
                         actual_zero=(group.actual == 0).sum(),
                         mae30=(group.actual - group.starts_30).abs().mean(),
                         mae120=(group.actual - group.starts_120).abs().mean()))
    return pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--cache", type=Path, default=CACHE_DIR)
    parser.add_argument("--frequency", choices=["h", "15min"], default="h")
    args = parser.parse_args()
    frames = []
    # End one hour before each cache boundary so even an event exactly at
    # the end of the last forecast horizon could have been observed.
    for first, end, name in [
        ("20261103", "20261124", "earlier"),
        ("20261117", "20261208", "development"),
        ("20261124", "20261215", "later"),
    ]:
        stop = pd.Timestamp(end, tz="UTC")
        start = pd.Timestamp({"earlier":"2026-11-04 01:00", "development":"2026-11-24",
                              "later":"2026-12-08"}[name], tz="UTC")
        frame = window(args.cache, start, stop - pd.Timedelta(hours=1),
                       Path(f"queue_context_runs_{first}T223000_{end}T000000_rfv1.parquet"),
                       Path(f"worker_counts_{first}T220000_{end}T000000.parquet"), frequency=args.frequency)
        frames.append(frame.assign(period=name))
    full = pd.concat(frames, ignore_index=True)
    full.to_csv(args.output, index=False)
    print(report(full).round(2).to_string(index=False))


if __name__ == "__main__":
    main()
