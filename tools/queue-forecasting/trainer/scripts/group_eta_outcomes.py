"""Offline labels only. Do not join these columns into serving features."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_meta import load_predictions
from scripts.group_eta_pressure import checkpoint_times
from scripts.group_eta_queue_features import cache_paths, read_day

COLUMNS = ["task_group_id", "task_id", "task_queue_id", "created", "run_id", "pending",
           "started", "resolved", "blocked_from"]


def outcomes(runs, checkpoints):
    cp = checkpoints.set_index("task_group_id")
    frame = runs.join(cp[["gid", "tau", "c_min", "span", "e"]], on="task_group_id", how="inner")
    frame = frame.loc[frame.created.le(frame.tau - frame.c_min * 60)].copy()
    count = frame.groupby("gid").task_id.nunique()
    if not cp.gid.map(count).eq(cp.n_known).all():
        raise ValueError("Incomplete graph")
    frame["m4"] = frame.task_queue_id.str.contains("osx-1500-m4", regex=False, na=False)
    frame["first"] = frame.groupby("task_id").pending.transform("min")
    # Derive state from visible attempts only, independent of which run finishes last.
    latest = frame[frame.pending.le(frame.tau)].sort_values("run_id").drop_duplicates("task_id", keep="last").copy()
    latest["state"] = np.select([latest.resolved.le(latest.tau), latest.started.le(latest.tau)],
                                ["retry_gap", "running"], default="pending")
    state = latest.set_index("task_id").state
    frame["state"] = frame.task_id.map(state).fillna("unscheduled")
    end = frame.tau + frame.span - frame.e
    winners = frame[(frame.resolved - end).abs().le(.001)]
    result = cp[["gid", "c_min"]].set_index("gid")
    by = winners.groupby("gid")
    result["last_m4"] = by.m4.max()
    result["last_state"] = by.state.first().where(by.state.nunique().eq(1))
    result["last_ties"] = by.task_id.nunique()
    waiting = frame[(frame.state == "unscheduled") & ~frame.blocked_from.le(frame.tau)].drop_duplicates("task_id")
    pending = latest[latest.state == "pending"]
    for label, part, time in [("ready", waiting, "first"), ("dispatch", pending, "started")]:
        for suffix, block in [("", part), ("_m4", part[part.m4])]:
            key = label + suffix
            result[key + "_n"] = block.groupby("gid").size().reindex(result.index, fill_value=0)
            for minutes in (15, 30, 60):
                delay = block[time] - block.tau
                ok = delay.gt(0) & delay.le(minutes * 60)
                result[f"{key}_{minutes}"] = ok.groupby(block.gid).sum().reindex(result.index, fill_value=0)
    return result.reset_index()


def extract(root, path):
    labels = load_predictions(path)
    ck = checkpoint_times(root, path).merge(labels, on=["gid", "c_min"], validate="one_to_one")
    for day, part in ck.groupby("day"):
        runs = read_day(cache_paths(root, day, "runs"), COLUMNS, part.task_group_id)
        for _, group in part.groupby("c_min"):
            yield outcomes(runs, group).assign(day=day)
        print(day.date(), len(part), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--root", type=Path, default=Path.home() / "qf-group-eta")
    args = parser.parse_args()
    pd.concat(extract(args.root, args.predictions), ignore_index=True).to_parquet(args.output, index=False)
