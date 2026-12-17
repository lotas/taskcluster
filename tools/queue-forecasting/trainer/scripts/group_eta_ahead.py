"""Estimate the as-of queue position of a frozen group's last pending very-low M4 run."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_capacity import CACHE_DIR, CACHE_END, EXPECTED_PRIORITY, HIGHER_PRIORITIES
from scripts.group_eta_capacity import RUN_CACHE, RUN_COLUMNS, RUN_START, epoch_seconds, read_m4
from scripts.group_eta_pressure import checkpoint_times
from scripts.group_eta_queue_features import cache_paths, read_day
from src.queue_context import PRIORITY_RANK

GRAPH_COLUMNS = ["task_group_id", "task_id", "task_queue_id", "created", "run_id",
                 "pending", "started", "resolved"]
TIE_ORDER = ["pending", "task_id", "run_id"]


def pending_exit(pending, started, resolved):
    started = started.where(started.ge(pending))
    resolved = resolved.where(resolved.ge(pending))
    return started.fillna(resolved).fillna(np.inf)


def reference_intervals(raw):
    runs = raw.loc[raw.pending_at.notna()].drop_duplicates(["task_id", "run_id"]).copy()
    runs["pending"] = epoch_seconds(runs.pending_at)
    started = pd.Series(epoch_seconds(runs.started_at), index=runs.index)
    resolved = pd.Series(epoch_seconds(runs.resolved_at), index=runs.index)
    runs["exit"] = pending_exit(runs.pending, started, resolved)
    runs = runs.sort_values(TIE_ORDER, ignore_index=True)
    next_pending = runs.groupby("task_id", sort=False).pending.shift(-1)
    runs["exit"] = np.fmin(runs.exit, next_pending)
    return runs[["task_queue_id", "task_id", "run_id", "priority_at_pending", "pending", "exit"]]


def same_priority_ahead(exits, positions, tau):
    """Count pending runs from the ordered prefix ending at each target."""
    exit_order = np.argsort(exits)
    expired_counts = np.searchsorted(exits[exit_order], tau, side="right")
    ordered_exits = (exit_order[:expired_counts.max()] + 1).tolist()
    # A Fenwick tree counts exited runs in arrival-order prefixes.
    tree = [0] * (len(exits) + 1)
    count = positions + 1
    cursor = 0
    for query in np.argsort(tau):
        while cursor < expired_counts[query]:
            node = ordered_exits[cursor]
            while node < len(tree):
                tree[node] += 1
                node += node & -node
            cursor += 1
        node = int(positions[query]) + 1
        while node:
            count[query] -= tree[node]
            node -= node & -node
    return count


def checkpoint_ahead(checkpoints, graph_runs, raw_runs, *, run_start=RUN_START, cache_end=CACHE_END):
    checkpoints = checkpoints.reset_index(drop=True).copy()
    checkpoints["row"] = checkpoints.index
    checkpoints["cutoff"] = checkpoints.tau - checkpoints.c_min * 60
    runs = reference_intervals(raw_runs)
    eligible = runs.priority_at_pending.eq(EXPECTED_PRIORITY)
    tasks = graph_runs[["task_group_id", "task_id", "created"]].drop_duplicates()
    candidates = tasks.merge(runs.loc[eligible], on="task_id")

    # A graph run known to be pending but absent from the reference (or with
    # unknown priority) prevents a reliable selection for its group.
    visible = graph_runs.loc[graph_runs.pending.ge(graph_runs.created)].copy()
    visible = visible.sort_values(TIE_ORDER).drop_duplicates(["task_id", "run_id"])
    next_pending = visible.groupby("task_id", sort=False).pending.shift(-1)
    visible["exit"] = np.fmin(pending_exit(visible.pending, visible.started, visible.resolved),
                              next_pending)
    known = runs.loc[runs.priority_at_pending.isin(PRIORITY_RANK), ["task_id", "run_id"]]
    unmatched = visible.merge(known.assign(matched=True), on=["task_id", "run_id"], how="left")
    unmatched = unmatched.loc[unmatched.matched.isna(),
                              ["task_group_id", "created", "pending", "exit"]]

    def active(group_runs, part):
        joined = part.merge(group_runs, on="task_group_id")
        return joined.loc[(joined.created <= joined.cutoff) & (joined.pending <= joined.tau)
                          & (joined.tau < joined.exit)]

    missing = ~checkpoints.tau.between(run_start, cache_end, inclusive="left").to_numpy()
    selected = []
    for _, part in checkpoints.groupby("c_min", sort=False):
        if not unmatched.empty:
            missing[active(unmatched, part).row.to_numpy()] = True
        pending = active(candidates, part).sort_values(TIE_ORDER)
        selected.append(pending.drop_duplicates("row", keep="last"))
    targets = pd.concat(selected, ignore_index=True)
    targets = targets.loc[~missing[targets.row.to_numpy()]]
    no_pending = ~missing & ~checkpoints.row.isin(targets.row).to_numpy()
    features = {name: np.where(no_pending, 0., np.nan)
                for name in ("ahead_same", "ahead_higher", "ahead_age_s")}

    for queue, current in targets.groupby("task_queue_id", sort=False):
        queue_runs = runs.loc[runs.task_queue_id.eq(queue)]
        same = queue_runs.loc[queue_runs.priority_at_pending.eq(EXPECTED_PRIORITY)]
        higher = queue_runs.loc[queue_runs.priority_at_pending.isin(HIGHER_PRIORITIES)]
        positions = pd.MultiIndex.from_frame(same[["task_id", "run_id"]]).get_indexer(
            pd.MultiIndex.from_frame(current[["task_id", "run_id"]]))
        tau = current.tau.to_numpy()
        rows = current.row.to_numpy()
        features["ahead_same"][rows] = same_priority_ahead(same.exit.to_numpy(), positions, tau)
        features["ahead_higher"][rows] = (
            np.searchsorted(higher.pending.to_numpy(), tau, side="right")
            - np.searchsorted(np.sort(higher.exit.to_numpy()), tau, side="right")
        )
        features["ahead_age_s"][rows] = tau - current.pending.to_numpy()

    return checkpoints[["gid", "c_min"]].assign(
        **features, ahead_missing=missing, ahead_no_pending=no_pending
    )


def read_graph_runs(data_dir, predictions, checkpoints):
    days = pd.read_parquet(predictions, columns=["gid", "day"]).drop_duplicates()
    groups = checkpoints[["gid", "task_group_id"]].drop_duplicates().merge(
        days, on="gid", validate="one_to_one")
    parts = []
    for day, part in groups.groupby("day", sort=True):
        graph = read_day(cache_paths(data_dir, day, "runs"), GRAPH_COLUMNS, part.task_group_id)
        is_m4 = graph.task_queue_id.str.contains("osx-1500-m4", regex=False, na=False)
        parts.append(graph.loc[is_m4])
    return pd.concat(parts, ignore_index=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path.home() / "qf-group-eta")
    parser.add_argument("--predictions", type=Path, default=Path("/tmp/qf-final.parquet"))
    parser.add_argument("--cache-dir", type=Path, default=CACHE_DIR)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    checkpoints = checkpoint_times(args.data_dir, args.predictions)
    graph_runs = read_graph_runs(args.data_dir, args.predictions, checkpoints)
    runs = read_m4(args.cache_dir / RUN_CACHE, ["task_id", "run_id", *RUN_COLUMNS])
    result = checkpoint_ahead(checkpoints, graph_runs, runs)
    result.to_parquet(args.output, index=False)
    print(f"wrote {len(result):,} checkpoints to {args.output} "
          f"({result.ahead_missing.sum():,} missing, {result.ahead_no_pending.sum():,} without a target)")


if __name__ == "__main__":
    main()
