"""Cache-only queue features for frozen B2q checkpoints.

Run with --data-dir ~/qf-group-eta --predictions <parquet> --output <parquet>.
Use --active for checkpoint task states, queue concentration and progress.
Counts are emitted only when the run cache accounts for every known task.
"""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

STATES = ("unscheduled", "pending", "running", "resolved")
RUN_COLUMNS = ["task_group_id", "task_id", "task_queue_id", "created", "run_id"]


def queue_features(runs, t_pred, n_known):
    """Summarize distinct known tasks; unknown queue assignments remain missing."""
    known = runs[runs.created <= t_pred].copy()
    known = known.sort_values(["task_id", "run_id"]).drop_duplicates("task_id")
    if len(known) != n_known:
        return None
    queues = known.task_queue_id.dropna().astype(str)
    counts = queues.value_counts()
    if counts.empty:
        return {"q_known": len(known), "q_missing": len(known), "q_distinct": 0,
                "q_max": np.nan, "q_max_share": np.nan, "q_top3_share": np.nan,
                "q_hhi": np.nan, "q_m4": np.nan}
    shares = counts / len(known)
    return {"q_known": len(known), "q_missing": len(known) - len(queues),
            "q_distinct": len(counts), "q_max": int(counts.iloc[0]),
            "q_max_share": shares.iloc[0], "q_top3_share": shares.iloc[:3].sum(),
            "q_hhi": (shares ** 2).sum(),
            "q_m4": int(queues.str.contains("osx-1500-m4", regex=False).sum())}


def active_day_features(runs, checkpoints):
    """Aggregate one day of frozen graphs at their checkpoint times."""
    groups = checkpoints.drop_duplicates("gid").set_index("task_group_id")
    runs = runs.join(groups[["gid", "t_pred"]], on="task_group_id", how="inner")
    runs = runs[runs.created <= runs.t_pred].sort_values("run_id")
    tasks = runs.drop_duplicates("task_id").set_index("task_id")
    known = tasks.groupby("gid").size().reindex(checkpoints.gid, fill_value=0).to_numpy()
    mismatch = known != checkpoints.n_known.to_numpy()
    if mismatch.any():
        day = checkpoints.day.iloc[0]
        raise ValueError(f"{day}: {mismatch.sum()} checkpoints do not match n_known; refusing partial output")

    # Queue and block metadata are task-level. Only runs visible at tau can change state.
    tasks = tasks[["gid", "task_queue_id", "created", "blocked_from"]]
    tasks["is_m4"] = tasks.task_queue_id.astype("string").str.contains("osx-1500-m4", regex=False, na=False)
    visible_runs = runs.loc[runs.run_id.notna(), ["gid", "task_id", "pending", "started", "resolved"]]
    parts = []
    for c_min, checkpoint in checkpoints.groupby("c_min", sort=True):
        tau = checkpoint.set_index("gid").tau
        run_tau = visible_runs.gid.map(tau)
        latest = visible_runs[visible_runs.pending.le(run_tau)].drop_duplicates("task_id", keep="last")
        state = tasks[tasks.gid.isin(tau.index)].join(latest.set_index("task_id")[["pending", "started", "resolved"]])
        state["tau"] = state.gid.map(tau)
        state = state[~(state.pending.isna() & state.blocked_from.le(state.tau))].copy()
        state["state"] = np.select(
            [state.pending.isna(), state.resolved.le(state.tau), state.started.le(state.tau)],
            ["unscheduled", "resolved", "running"], default="pending",
        )
        parts.append(summarize_checkpoint(state, tau.index).assign(c_min=c_min).reset_index())
    return pd.concat(parts, ignore_index=True)


def summarize_checkpoint(tasks, gids):
    counts = tasks.groupby("gid").size().reindex(gids, fill_value=0)
    fields = {}
    for state, entered in zip(STATES, ("created", "pending", "started", "resolved")):
        subset = tasks[tasks.state == state]
        count = subset.groupby("gid").size().reindex(gids, fill_value=0)
        fields[f"state_{state}_count"] = count
        fields[f"state_{state}_fraction"] = count.div(counts.where(counts > 0))
        fields[f"m4_{state}_count"] = subset[subset.is_m4].groupby("gid").size().reindex(gids, fill_value=0)

        queues = subset.groupby(["gid", "task_queue_id"], observed=True).size()
        by_gid = queues.groupby(level="gid")
        fields[f"queue_{state}_distinct"] = by_gid.size().reindex(gids, fill_value=0)
        busiest = by_gid.max().reindex(gids)
        fields[f"queue_{state}_max_count"] = busiest.fillna(0).astype(int)
        fields[f"queue_{state}_max_share"] = busiest.div(count.where(count > 0))
        sum_squares = queues.pow(2).groupby(level="gid").sum().reindex(gids)
        fields[f"queue_{state}_hhi"] = sum_squares.div(count.where(count > 0).pow(2))

        age = (subset.tau - subset[entered]).groupby(subset.gid)
        fields[f"progress_{state}_age_median_s"] = age.median().reindex(gids)
        fields[f"progress_{state}_age_max_s"] = age.max().reindex(gids)
        if state == "resolved":
            fields["progress_last_resolution_age_s"] = age.min().reindex(gids)
            for minutes in (5, 15, 30):
                recent = subset[subset.resolved.gt(subset.tau - minutes * 60)]
                fields[f"progress_resolved_{minutes}m_count"] = recent.groupby("gid").size().reindex(gids, fill_value=0)
    return pd.DataFrame(fields, index=gids)


def write_active_features(days, output):
    # Stage the output beside its destination so validation failures preserve any previous file.
    with TemporaryDirectory(dir=output.parent) as temporary_dir:
        temporary = Path(temporary_dir) / output.name
        writer = None
        count = 0
        try:
            for day in days:
                table = pa.Table.from_pandas(day, preserve_index=False)
                if writer is None:
                    writer = pq.ParquetWriter(temporary, table.schema)
                writer.write_table(table)
                count += len(day)
        finally:
            if writer is not None:
                writer.close()
        temporary.replace(output)
    return count


def active_feature_days(pred, data_dir):
    for day, part in pred.groupby("day", sort=True):
        day = pd.Timestamp(day)
        paths = cache_paths(data_dir, day, "runs")
        task_paths = cache_paths(data_dir, day, "tasks")
        tasks = read_day(task_paths, ["task_group_id", "created"], part.task_group_id)
        start = part.task_group_id.map(tasks.groupby("task_group_id", observed=True).created.min()).astype(float)
        if not pd.to_datetime(start, unit="s").dt.normalize().eq(day).all():
            raise ValueError(f"{day.date()}: group day mismatch")
        t_pred = start + (part.e - part.c_min * 60)
        # The frozen graph must have the same initial cutoff at every checkpoint.
        cutoffs = t_pred.groupby(part.gid).agg(["min", "max"])
        if (cutoffs["max"] - cutoffs["min"]).gt(1e-6).any():
            raise ValueError(f"{day.date()}: inconsistent initial graph cutoffs")
        part = part.assign(t_pred=t_pred, tau=start + part.e)
        runs = read_day(paths, [*RUN_COLUMNS, "pending", "started", "resolved", "blocked_from"], part.task_group_id)
        yield active_day_features(runs, part)


def cache_paths(data_dir, day, kind):
    paths = [data_dir / kind / f"{(day + pd.Timedelta(days=i)).date()}.parquet" for i in (0, 1)]
    if not all(p.exists() for p in paths):
        raise ValueError(f"missing {kind} for {day.date()} or next day")
    return paths


def read_day(paths, columns, group_ids):
    parts = []
    for path in paths:
        cached = pd.read_parquet(path, columns=columns)
        parts.append(cached[cached.task_group_id.isin(group_ids)])
    return pd.concat(parts, ignore_index=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", type=Path, required=True)
    ap.add_argument("--predictions", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--active", action="store_true")
    args = ap.parse_args()
    files = sorted((args.data_dir / "tasks").glob("*.parquet"))
    if not files:
        raise ValueError("no task cache files")
    categories, seen = [], set()
    for path in files:
        pf = pq.ParquetFile(path)
        if not pf.num_row_groups:
            continue
        col = pf.read_row_group(0, columns=["task_group_id"]).column(0)
        for chunk in col.chunks:
            for value in chunk.dictionary.to_pylist():
                if value not in seen:
                    seen.add(value)
                    categories.append(value)
    pred = pd.read_parquet(args.predictions)
    pred = pred[(pred.estimator == "B2q*f1-b1") & (pred.repo_family == "try")].copy()
    if pred.duplicated(["gid", "c_min"]).any():
        raise ValueError("duplicate checkpoints")
    if pred.empty or pred.gid.min() < 0 or pred.gid.max() >= len(categories):
        raise ValueError("invalid or empty prediction gids")
    pred["group_id"] = pred.gid.map(dict(enumerate(categories)))
    if args.active:
        days = active_feature_days(pred.rename(columns={"group_id": "task_group_id"}), args.data_dir)
        count = write_active_features(days, args.output)
        print(f"wrote {count} checkpoints to {args.output}")
        return
    rows, mismatch = [], 0
    for day, part in pred.groupby("day", sort=True):
        day = pd.Timestamp(day)
        paths = [args.data_dir / "runs" / f"{(day + pd.Timedelta(days=i)).date()}.parquet" for i in (0, 1)]
        if not all(p.exists() for p in paths):
            raise ValueError(f"missing runs for {day.date()} or next day")
        task_paths = [args.data_dir / "tasks" / p.name for p in paths]
        if not all(p.exists() for p in task_paths):
            raise ValueError(f"missing tasks for {day.date()} or next day")
        tasks = pd.concat([pd.read_parquet(p, columns=["task_group_id", "created"]) for p in task_paths], ignore_index=True)
        tasks = tasks[tasks.task_group_id.isin(part.group_id)]
        t0 = tasks.groupby("task_group_id", observed=True).created.min().to_dict()
        runs = pd.concat([pd.read_parquet(p, columns=["task_group_id", "task_id", "task_queue_id", "created", "run_id"]) for p in paths], ignore_index=True)
        runs = runs[runs.task_group_id.isin(part.group_id)]
        groups = {str(k): v for k, v in runs.groupby("task_group_id", observed=True)}
        cache = {}
        for row in part.itertuples(index=False):
            group = groups.get(row.group_id)
            if row.gid not in cache:
                start = t0[row.group_id]
                if pd.Timestamp(start, unit="s").date() != day.date():
                    raise ValueError("group day mismatch")
                cutoff = start + (row.e - row.c_min * 60)
                cache[row.gid] = None if group is None else queue_features(group, cutoff, row.n_known)
            values = cache[row.gid]
            if values is None:
                mismatch += 1
                continue
            rows.append({"gid": row.gid, "c_min": row.c_min, **values})
    if mismatch:
        raise ValueError(f"{mismatch} checkpoints do not match n_known; refusing partial output")
    pd.DataFrame(rows).to_parquet(args.output, index=False)
    print(f"wrote {len(rows)} checkpoints to {args.output}")


if __name__ == "__main__":
    main()
