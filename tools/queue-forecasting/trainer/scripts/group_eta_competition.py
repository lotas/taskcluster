"""Cache-only task competition and observed prediction errors at try B2q checkpoints.

Features are measured on the frozen graph using only events visible at each
checkpoint. Competition quantiles are remaining seconds. Observed errors are
log(actual seconds / served median seconds) across completed run attempts, with
zero-second actual durations floored at one second.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts import group_eta_pressure as pressure
from scripts import group_eta_queueaware as queueaware
from scripts.group_eta_multiday import historical_columns
from scripts.group_eta_queue_features import cache_paths, write_active_features

RUN_COLUMNS = [
    "task_group_id", "task_id", "created", "run_id", "pending", "started",
    "resolved", "predicted_at", "wait_p50_s", "wait_p90_s", "run_p50_s",
    "run_p90_s", "blocked_from",
]


def competition_features(active, gids):
    """Compare active runs with usable as-of predictions."""
    running = active.started.le(active.tau)
    has_run = queueaware._valid(active.run_p50_s, active.run_p90_s)
    has_wait = queueaware._valid(active.wait_p50_s, active.wait_p90_s)
    served = np.isfinite(active.predicted_at) & active.predicted_at.le(active.tau)
    scored = active.loc[served & has_run & (running | has_wait)]
    scored = queueaware.cap_waits(scored)
    running = scored.started.le(scored.tau)
    scored["state"] = np.where(running, "running", "pending")
    # These rows all take the served-prediction branches of task_quantiles.
    quantiles = queueaware.task_quantiles(scored, None, None, "b1")
    quantiles[["p50", "p90"]] = quantiles[["p50", "p90"]].sub(scored.tau.to_numpy(), axis=0)
    by_gid = quantiles.groupby("gid")
    p50 = by_gid.p50.max()
    p90 = by_gid.p90.max()
    ranked = quantiles.sort_values("p50", ascending=False)
    runner_up = ranked.loc[ranked.groupby("gid").cumcount().eq(1)].set_index("gid").p50

    age = scored.tau - scored.started.where(running, scored.pending)
    fields = {
        "active_count": active.groupby("gid").size().reindex(gids, fill_value=0),
        "scored_count": by_gid.size().reindex(gids, fill_value=0),
        "lead_p50_s": p50.reindex(gids),
        "runner_up_p50_s": runner_up.reindex(gids),
        "top_p90_s": p90.reindex(gids),
        "gap_p50_s": (p50 - runner_up).reindex(gids),
    }
    for q, lead in (("p50", p50), ("p90", p90)):
        near = quantiles[q].ge(0.75 * quantiles.gid.map(lead))
        fields[f"near_{q}_count"] = near.groupby(quantiles.gid).sum().reindex(gids, fill_value=0)
        phase = scored[f"run_{q}_s"].where(running, scored[f"wait_{q}_s"])
        overdue = age.gt(phase)
        fields[f"overdue_{q}_count"] = overdue.groupby(scored.gid).sum().reindex(gids, fill_value=0)
    return pd.DataFrame(fields, index=gids).add_prefix("contest_")


def observed_features(completed, gids):
    """Summarize raw served-median errors from attempts completed by tau."""
    counts = completed.groupby("gid").size().reindex(gids, fill_value=0)
    served = np.isfinite(completed.predicted_at) & completed.predicted_at.le(completed.tau)
    started = completed.started.where(completed.started.le(completed.tau))
    fields = {"completed_count": counts}
    for phase, actual in (("run", completed.resolved - started), ("wait", started - completed.pending)):
        median = completed[f"{phase}_p50_s"]
        valid = served & np.isfinite(actual) & actual.ge(0) & np.isfinite(median) & median.gt(0)
        errors = np.log(actual[valid].clip(lower=1)) - np.log(median[valid])
        by_gid = errors.groupby(completed.gid)
        scored = by_gid.size().reindex(gids, fill_value=0)
        fields[f"{phase}_median_log_ratio"] = by_gid.median().reindex(gids)
        fields[f"{phase}_missing"] = scored.eq(0)
        fields[f"{phase}_missing_fraction"] = (counts - scored).div(counts.where(counts.gt(0)))
    return pd.DataFrame(fields, index=gids).add_prefix("observed_")


def day_features(runs, checkpoints):
    """Summarize each checkpoint without expanding the full day by checkpoint count."""
    cutoffs = checkpoints.groupby("gid").t_pred.agg(["min", "max"])
    if (cutoffs["max"] - cutoffs["min"]).gt(1e-6).any():
        raise ValueError("inconsistent initial graph cutoffs")
    groups = checkpoints.drop_duplicates("gid").set_index("task_group_id")
    runs = runs.join(groups[["gid", "t_pred"]], on="task_group_id", how="inner")
    runs = runs.loc[runs.created.le(runs.t_pred)]
    known = runs.drop_duplicates("task_id").groupby("gid").size()
    if not checkpoints.gid.map(known).fillna(0).eq(checkpoints.n_known).all():
        raise ValueError(f"{checkpoints.day.iloc[0]}: checkpoint graph does not match n_known")
    attempts = runs.loc[runs.run_id.notna()].sort_values("run_id")

    parts = []
    for c_min, checkpoint in checkpoints.groupby("c_min", sort=True):
        tau = checkpoint.set_index("gid").tau
        visible = attempts.loc[attempts.gid.isin(tau.index)].assign(tau=lambda r: r.gid.map(tau))
        latest = visible.loc[visible.pending.le(visible.tau)].drop_duplicates("task_id", keep="last")
        active = latest.loc[~latest.resolved.le(latest.tau)]
        completed = visible.loc[visible.resolved.le(visible.tau)]
        parts.append(pd.concat([competition_features(active, tau.index),
                                observed_features(completed, tau.index)], axis=1)
                     .assign(c_min=c_min).reset_index())
    return pd.concat(parts, ignore_index=True)


def feature_days(data_dir, predictions, legacy):
    checkpoints = pressure.checkpoint_times(data_dir, predictions)
    context = pd.read_parquet(
        predictions, columns=["gid", "c_min", "day", "n_known", "e"],
        filters=[("estimator", "==", pressure.BASELINE), ("repo_family", "==", "try")],
    )
    checkpoints = checkpoints.merge(context, on=["gid", "c_min"], validate="one_to_one")
    for day, part in checkpoints.groupby("day", sort=True):
        t_pred = part.tau - part.c_min * 60
        if not np.isfinite(t_pred).all() or not part.e.ge(part.c_min * 60).all() or not part.c_min.ge(0).all():
            raise ValueError(f"{day}: invalid initial graph cutoff")
        paths = cache_paths(data_dir, pd.Timestamp(day), "runs")
        runs = historical_columns(paths, RUN_COLUMNS, part.task_group_id, legacy)
        yield day_features(runs, part.assign(t_pred=t_pred))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--predictions", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--legacy", action="store_true", help="allow older run caches without blocked_from")
    args = parser.parse_args()
    count = write_active_features(feature_days(args.data_dir, args.predictions, args.legacy), args.output)
    print(f"wrote {count} checkpoints to {args.output}")


if __name__ == "__main__":
    main()
