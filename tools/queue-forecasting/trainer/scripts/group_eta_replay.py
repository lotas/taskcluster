"""Offline try replay for fixed-factor component diagnostics and fresh checkpoints."""
import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from scripts import group_eta_baselines as g, group_eta_queueaware as q
from scripts.group_eta_meta import BASELINE
from scripts.group_eta_oracle import diagnose


def load_window(root, first, as_of):
    # Preserve the integer IDs of the full prediction cache while loading a smaller window.
    ids = {}
    historical_count = 0
    with TemporaryDirectory() as tmp:
        folder = Path(tmp) / "tasks"
        folder.mkdir()
        for path in sorted((root / "tasks").glob("*.parquet")):
            pf = pq.ParquetFile(path)
            if not pf.num_row_groups:
                continue
            for chunk in pf.read_row_group(0, columns=["task_group_id"]).column(0).chunks:
                for key in chunk.dictionary.to_pylist():
                    ids.setdefault(key, len(ids))
            if path.stem >= first.isoformat():
                (folder / path.name).symlink_to(path.resolve())
            else:
                historical_count = len(ids)
        tasks = g.load_tasks(Path(tmp))
    tasks["task_group_id"] = pd.Categorical(tasks.task_group_id, categories=list(ids))
    # Later additions to older graphs must not masquerade as new groups.
    tasks = tasks[tasks.task_group_id.cat.codes >= historical_count]
    return g.build_groups(tasks, as_of, set(g.DEFAULT_EXCLUDED), "ran"), ids


def replay(root, days, as_of):
    import datetime as dt

    first = min(days) - dt.timedelta(days=g.TRAIN_DAYS + 7)
    (groups, known), ids = load_window(root, first, as_of)
    use = groups[groups.usable & groups.repo_family.eq("try")]
    print(f"Loaded {len(use)} eligible try groups", flush=True)
    parts = []
    for d in g._days(min(days) - dt.timedelta(days=7), max(days) + dt.timedelta(days=1)):
        frame = q.load_runs(root, [d])
        frame["gid"] = frame.task_group_id.astype(str).map(ids)
        frame = frame[frame.gid.isin(use.index)].copy()
        frame["gid"] = frame.gid.astype(int)
        frame = frame[frame.created <= frame.gid.map(use.t_pred)]
        parts.append(frame.drop(columns=["task_group_id", "predicted_at"]))
    runs = q.cap_waits(pd.concat(parts, ignore_index=True))
    del parts
    results = []
    for day in days:
        test = use[use.day == day]
        if test.empty:
            raise ValueError(f"No eligible groups for {day}")
        train = use[(use.t0 >= g._ts(day) - g.TRAIN_DAYS * 86400) & (use.end < g._ts(day))]
        cal = train[train.day.isin(sorted(train.day.unique())[-g.CAL_DAYS:])]
        all_train = groups[groups.usable & (groups.t0 >= g._ts(day) - g.TRAIN_DAYS * 86400) & (groups.end < g._ts(day))]
        b1 = g.fit_b1(known[known.gid.isin(all_train.index)])
        crun = runs[runs.gid.isin(cal.index)]
        trun = runs[runs.gid.isin(test.index)]
        for subset, data in [(cal, crun), (test, trun)]:
            counts = data.groupby("gid").task_id.nunique().reindex(subset.index)
            if not counts.eq(subset.n_known).all():
                raise ValueError(f"Incomplete run cache on {day}")
        factors = q.fit_b2q_factors(b1, cal, crun, blocked_aware=True)
        for c, f in factors.items():
            if f.loc["try", "n"] < g.MIN_KEY_SAMPLES:
                raise ValueError("Global fallback requires all-family replay")
            out = diagnose(b1, f, test, trun, c * 60, True)
            out = out.join(test[["span", "n_known", "t_pred", "t0"]], on="gid")
            out["e"] = out.t_pred + c * 60 - out.t0
            out["estimator"] = out.oracle.replace({"baseline": BASELINE})
            results.append(out.assign(c_min=c, day=day, repo_family="try"))
        print(f"Replayed {day}", flush=True)
    return pd.concat(results, ignore_index=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("days", help="comma separated UTC dates")
    p.add_argument("as_of", help="conservative UTC extraction cutoff for label maturity")
    p.add_argument("output", type=Path)
    args = p.parse_args()
    result = replay(args.root, g.parse_days(args.days), pd.Timestamp(args.as_of, tz="UTC").timestamp())
    result.to_parquet(args.output, index=False)
