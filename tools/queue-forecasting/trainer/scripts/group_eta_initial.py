"""Offline initial try ETA experiment on the archived ran-label B1c folds."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from scripts.group_eta_baselines import FALLBACK_DELAY_S, PRED_DELAY_S, blocked_mask, metrics
from scripts.group_eta_historical import ROOT, ordered_groups

PATTERNS = {
    "mac": "macos|osx", "win": "windows|win32|win64", "linux": "linux",
    "android": "android", "build": "^build-", "test": "^test-", "lint": "lint",
    "perf": "raptor|talos|perftest", "debug": "debug", "package": "package|signing",
}


def graph_features(known):
    names = known.normalized_name.str.lower()
    counts = pd.DataFrame({key: names.str.contains(pattern, na=False)
                           for key, pattern in PATTERNS.items()})
    counts["released"] = known.first_pending.le(known.t_pred)
    graph = counts.groupby(known.gid).sum()
    graph["unique_names"] = names.groupby(known.gid).nunique()
    graph["creation_span"] = known.groupby("gid").created.max() - known.groupby("gid").created.min()
    return graph


def extract(root):
    ref = pd.read_parquet(root / "label-ran/predictions.parquet",
                          filters=[("estimator", "==", "B1c"), ("repo_family", "==", "try")])
    ref = ref.set_index("gid", verify_integrity=True)
    ref["day"] = pd.to_datetime(ref.day)
    ids = ordered_groups(root).loc[ref.index]
    if not ids.day.eq(ref.day).all():
        raise ValueError("Cache category order changed")
    mapping = ids.reset_index().set_index("task_group_id").gid
    parts = []
    for path in sorted((root / "tasks").glob("*.parquet")):
        if not ref.day.min() <= pd.Timestamp(path.stem) <= ref.day.max() + pd.Timedelta(days=3):
            continue
        t = pq.read_table(path, use_threads=False, columns=[
            "task_group_id", "created", "is_gid", "last_resolved", "first_pending",
            "normalized_name", "n_runs", "last_reason",
        ]).to_pandas()
        t = t.loc[t.task_group_id.isin(mapping.index)].copy()
        if t.empty:
            continue
        t["gid"] = t.pop("task_group_id").astype(object).map(mapping)
        t["end"] = t.last_resolved.mask(blocked_mask(t))
        parts.append(t.drop(columns=["last_reason", "n_runs"]))
    tasks = pd.concat(parts, ignore_index=True)
    ref["t0"] = tasks.groupby("gid").created.min()
    decision = tasks.loc[tasks.is_gid].set_index("gid", verify_integrity=True).last_resolved
    ref["t_pred"] = (decision + PRED_DELAY_S).reindex(ref.index).fillna(ref.t0 + FALLBACK_DELAY_S)
    tasks["t_pred"] = tasks.gid.map(ref.t_pred)
    known = tasks.loc[tasks.created <= tasks.t_pred]
    groups = known.groupby("gid")
    span = groups.end.max().reindex(ref.index) - ref.t0
    if not (groups.size().reindex(ref.index).eq(ref.n_known).all()
            and np.allclose(span, ref.span, rtol=0, atol=1e-5)):
        raise ValueError("Archived size or ran label mismatch")
    ref["settled"] = groups.last_resolved.max()
    ref["elapsed"] = ref.t_pred - ref.t0
    return ref.join(graph_features(known))


def training_rows(frame, day):
    cutoff = day.timestamp()
    return frame.loc[(frame.day < day - pd.Timedelta(days=2))
                     & (frame.settled < cutoff) & (frame.t_pred < cutoff)]


BASIC = ["p50", "p90", "n_known", "elapsed"]
GRAPH = [*BASIC, *PATTERNS, "released", "unique_names", "creation_span"]


def fit_correction(train, columns, key):
    from lightgbm import LGBMRegressor

    model = LGBMRegressor(objective="quantile", alpha={"p50": .5, "p90": .9}[key], n_jobs=1,
                          n_estimators=80, learning_rate=.06, num_leaves=15,
                          min_child_samples=60, random_state=17, verbosity=-1)
    model.fit(train[columns], np.log(train.span / train[key]))
    return model.booster_


def evaluate(frame):
    results = []
    for day, test in frame.groupby("day"):
        train = training_rows(frame, day)
        if train.day.nunique() < 7:
            continue
        results.append(test)
        for name, columns in [("adjusted", BASIC), ("graph", GRAPH)]:
            out = test.copy()
            out["estimator"] = name
            for key in ("p50", "p90"):
                model = fit_correction(train, columns, key)
                out[key] = test[key] * np.exp(model.predict(test[columns], num_threads=1))
            out["p90"] = np.maximum(out.p50, out.p90)
            results.append(out)
            if name == "graph":
                results.append(out.assign(estimator="median", p90=np.maximum(out.p50, test.p90)))
    return pd.concat(results)


def report(rows):
    for name, group in rows.groupby("estimator"):
        print(name, metrics(group.span, group.p50, group.p90))


def paired_intervals(rows):
    """Resample creation days together across estimators, weighting groups equally."""
    days = rows.day.nunique()
    draws = np.random.default_rng(17).multinomial(days, np.full(days, 1 / days), size=5000)
    scores = {}
    for name, group in rows.groupby("estimator"):
        error = group.span - group.p90
        daily = pd.DataFrame({
            "n": 1, "mae": (group.span - group.p50).abs() / 60,
            "within": group.span.between(group.p50 / 2, group.p50 * 2) * 100,
            "coverage": (error <= 0) * 100,
            "pin": np.maximum(.9 * error, -.1 * error) / 60,
        }).groupby(group.day).sum()
        totals = draws @ daily.to_numpy()
        scores[name] = totals[:, 1:] / totals[:, :1]
    for reference in ("B1c", "adjusted"):
        delta = scores["graph"] - scores[reference]
        print("graph minus", reference, list(daily.columns[1:]),
              np.quantile(delta, [.025, .975], axis=0).round(3))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    rows = evaluate(extract(args.root))
    rows.reset_index().to_parquet(args.output, index=False)
    report(rows)
    paired_intervals(rows)
