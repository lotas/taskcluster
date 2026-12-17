"""Audit which offline checkpoints could depend on future run information.

Flags only. Never use these fields as prediction features.
"""
import argparse
from pathlib import Path

import pandas as pd

from scripts.group_eta_multiday import historical_columns
from scripts.group_eta_pressure import checkpoint_times
from scripts.group_eta_queue_features import cache_paths
from scripts.group_eta_queueaware import _valid

COLUMNS = ["task_group_id", "task_id", "created", "run_id", "pending", "started", "resolved",
           "predicted_at", "wait_p50_s", "wait_p90_s", "run_p50_s", "run_p90_s", "blocked_from"]


def audit_day(runs, checkpoints):
    groups = checkpoints.drop_duplicates("gid").set_index("task_group_id")
    frame = runs.join(groups[["gid", "t_pred"]], on="task_group_id", how="inner")
    frame = frame[frame.created.le(frame.t_pred) & frame.run_id.notna()].sort_values("run_id")
    parts = []
    for c, part in checkpoints.groupby("c_min"):
        tau = part.set_index("gid").tau
        rows = frame[frame.gid.isin(tau.index)].copy()
        rows["tau"] = rows.gid.map(tau)
        current = rows[rows.pending.le(rows.tau)].drop_duplicates("task_id", keep="last")
        active = current[~current.resolved.le(current.tau)]
        future = rows.loc[rows.pending.gt(rows.tau) & rows.run_id.gt(0), "task_id"]
        pending = ~active.started.le(active.tau)
        has_run = _valid(active.run_p50_s, active.run_p90_s)
        has_wait = _valid(active.wait_p50_s, active.wait_p90_s)
        used = has_run & (~pending | has_wait)

        def counts(data, mask):
            return data.loc[mask].groupby("gid").size().reindex(tau.index, fill_value=0)

        output = pd.DataFrame({
            "used": counts(active, used),
            "late": counts(active, used & active.predicted_at.gt(active.tau)),
            "unverified": counts(active, used & active.predicted_at.isna()),
            "retry_gap": counts(current, current.resolved.le(current.tau) & current.task_id.isin(future)),
        })
        parts.append(output.assign(c_min=c).reset_index())
    return pd.concat(parts, ignore_index=True)


def audit(root, predictions, legacy):
    keys = ["gid", "c_min"]
    ck = checkpoint_times(root, predictions).merge(
        pd.read_parquet(predictions, columns=keys + ["day"]), on=keys, validate="one_to_one")
    ck["t_pred"] = ck.tau - ck.c_min * 60
    for day, part in ck.groupby("day"):
        paths = cache_paths(root, pd.Timestamp(day), "runs")
        runs = historical_columns(paths, COLUMNS, part.task_group_id, legacy)
        yield audit_day(runs, part)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--legacy", action="store_true")
    parser.add_argument("--data-dir", type=Path, default=Path.home() / "qf-group-eta")
    args = parser.parse_args()
    df = pd.concat(audit(args.data_dir, args.predictions, args.legacy), ignore_index=True)
    df.to_parquet(args.output, index=False)
    print(df.drop(columns=["gid", "c_min"]).agg(["sum", "max"]))
