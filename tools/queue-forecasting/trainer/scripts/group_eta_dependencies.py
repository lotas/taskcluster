"""Checkpoint fan-in features from the edge-free task cache, without reconstructing the DAG."""
import argparse
from pathlib import Path

import pandas as pd

from scripts.group_eta_pressure import checkpoint_times
from scripts.group_eta_queue_features import cache_paths, read_day


def features(tasks, checkpoints):
    groups = checkpoints.set_index("task_group_id")
    rows = tasks.join(groups[["gid", "tau", "c_min"]], on="task_group_id", how="inner")
    rows = rows[rows.created <= rows.tau - rows.c_min * 60]
    ids = pd.Index(groups.gid, name="gid")
    counts = rows.groupby("gid").size().reindex(ids, fill_value=0)
    pending = rows.first_pending.le(rows.tau)
    waiting = rows[~pending & ~rows.blocked_from.le(rows.tau)]
    dep = waiting.groupby("gid").dependency_count
    total = rows.groupby("gid").dependency_count.sum().reindex(ids)
    sums = dep.sum().reindex(ids, fill_value=0)
    result = pd.DataFrame({
        "graph_tasks": counts,
        "dep_total": total,
        "dep_waiting_total": sums,
        "dep_waiting_max": dep.max().reindex(ids, fill_value=0),
        "dep_waiting_share": sums.div(total.clip(lower=1)),
        "dep_waiting_multi": waiting[waiting.dependency_count > 1].groupby("gid").size().reindex(ids, fill_value=0),
        "dep_waiting_unknown": waiting[waiting.dependency_count.isna()].groupby("gid").size().reindex(ids, fill_value=0),
    })
    return result.reset_index()


def build(root, predictions):
    checkpoints = checkpoint_times(root, predictions)
    keys = ["gid", "c_min"]
    labels = pd.read_parquet(predictions, columns=keys + ["day", "n_known"])
    checkpoints = checkpoints.merge(labels, on=keys, validate="one_to_one")
    parts = []
    for day, day_rows in checkpoints.groupby("day"):
        tasks = read_day(cache_paths(root, pd.Timestamp(day), "tasks"),
                         ["task_group_id", "created", "dependency_count", "first_pending", "blocked_from"],
                         day_rows.task_group_id)
        for c, checkpoint in day_rows.groupby("c_min"):
            part = features(tasks, checkpoint)
            if not part.graph_tasks.eq(checkpoint.n_known.to_numpy()).all():
                raise ValueError(f"Known graph mismatch on {day} at +{c} min")
            parts.append(part.drop(columns="graph_tasks").assign(c_min=c))
    return pd.concat(parts, ignore_index=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    build(args.root, args.predictions).to_parquet(args.output, index=False)
