"""Offline conditional CDF of log2 remaining time relative to the B2q median.

Fit one binary LightGBM per UTC fold with a monotone deadline feature. The
probability of completion by a later deadline cannot be lower. Train on a
seeded subset of deadline offsets per observation; evaluate the full grid.
"""
import argparse
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.group_eta_challengers import feature_groups, inputs
from scripts.group_eta_hardware import variants
from scripts.group_eta_meta import BASELINE, FEATURES, KEY, MIN_REMAINING_S, summary, walk_forward
from scripts.group_eta_robustness import CANDIDATE
from scripts.group_eta_transfer import combine

GRID = np.arange(-4., 5.01, .25)
SEED = 17


def inverse(prob, q, grid=GRID):
    """Interpolate log-time at CDF q, saturating at the grid endpoints."""
    if not np.isfinite(prob).all() or (np.diff(prob, axis=1) < -1e-7).any():
        raise ValueError("Nonmonotone or missing probability")
    right = (prob < q).sum(axis=1)
    lo = np.maximum(right - 1, 0)
    hi = np.minimum(right, len(grid) - 1)
    idx = np.arange(len(prob))
    before, after = prob[idx, lo], prob[idx, hi]
    fraction = np.divide(q - before, after - before, out=np.zeros(len(prob)), where=after > before)
    return grid[lo] + (grid[hi] - grid[lo]) * fraction


def forecast(prob, anchor, grid=GRID):
    median = inverse(prob, .5, grid)
    upper = inverse(prob, .9, grid)
    # Maximize predicted mass in [t/2, 2t]. Resolve near ties towards the median.
    radius = int(round(1 / (grid[1] - grid[0])))
    centers = grid[radius:-radius]
    mass = prob[:, 2 * radius:] - prob[:, :-2 * radius]
    estimate = centers[(mass - .025 * np.abs(centers - median[:, None])).argmax(axis=1)]
    return {col: np.maximum(MIN_REMAINING_S, anchor * np.exp2(offset))
            for col, offset in [("median", median), ("upper", upper), ("interval", estimate)]}


def stacked(x, thresholds):
    repeated = np.repeat(x, thresholds.shape[1], axis=0)
    return np.column_stack([repeated, thresholds.ravel()])


def train_classifier(x, offsets, y, train, names="auto"):
    model = lgb.LGBMClassifier(objective="binary", learning_rate=.07, n_estimators=80,
                              num_leaves=31, min_child_samples=200, random_state=SEED,
                              n_jobs=1, verbosity=-1, force_col_wise=True,
                              monotone_constraints=[0] * x.shape[1] + [1])
    model.fit(stacked(x[train], offsets[train]), (y[train, None] <= offsets[train]).ravel(), feature_name=names)
    return model


def predict(rows, valid, out_dir, *, absolute=False, extra_features=()):
    anchor = (rows.p50 - rows.e).clip(lower=MIN_REMAINING_S)
    p90 = (rows.p90 - rows.e).clip(lower=MIN_REMAINING_S)
    features = dict(feature_groups(rows))["together"]
    data = rows.assign(log_r50=np.log(anchor), log_r90=np.log(p90))[FEATURES + features + list(extra_features)]
    x = data.to_numpy(dtype=np.float32, na_value=np.nan)
    grid_offsets = np.arange(-6., 5.01, .25) if absolute else GRID
    if absolute:
        anchor = pd.Series(3600., index=rows.index)
    y = np.log2((rows.span - rows.e).clip(lower=MIN_REMAINING_S) / anchor).to_numpy()
    # Fixed seed, stratified thresholds independent of the actual label.
    random = np.random.default_rng(SEED)
    bins = np.arange(grid_offsets[0], grid_offsets[-1])
    offsets = (bins + random.random((len(rows), len(bins)))).astype(np.float32)
    out_dir.mkdir(parents=True, exist_ok=False)
    for day, train, test in walk_forward(rows):
        test = test & valid
        if not test.any():
            continue
        model = train_classifier(x, offsets, y, train)
        grid = np.broadcast_to(grid_offsets.astype(np.float32), (test.sum(), len(grid_offsets)))
        probs = model.booster_.predict(stacked(x[test], grid), num_threads=1).reshape(grid.shape)
        estimates = forecast(probs, anchor[test].to_numpy(), grid_offsets)
        result = rows.loc[test, KEY].copy()
        for key, remaining in estimates.items():
            result[key] = rows.loc[test, "e"].to_numpy() + remaining
        result.to_parquet(out_dir / f"{day.date()}.parquet", index=False)
        print(day.date(), int(train.sum()), len(result), flush=True)


def evaluate(saved, predictions):
    rows = saved.merge(predictions, on=KEY, how="left", validate="one_to_one")
    if rows[["median", "upper", "interval"]].isna().any().any():
        raise ValueError("Missing predictions")
    _, prior, tail = next(v for v in variants(rows) if v[0] == CANDIDATE)
    high = rows.m4_pressure_other_pending_count.ge(2235)
    parts = []
    for label, median, upper in [(BASELINE, rows.p50, rows.p90), (CANDIDATE, prior, tail),
                                 ("cdf", rows["median"], rows.upper),
                                 ("cdf-median", rows["median"], tail),
                                 ("interval", rows.interval, tail),
                                 ("cdf-protected", rows["median"].where(~high, prior), tail)]:
        frame = rows[KEY + ["span", "e"]].assign(p50=median, p90=np.maximum(upper, median), estimator=label)
        parts.append(frame)
    scored = pd.concat(parts, ignore_index=True)
    for name, mask in [("historical", scored.day < "2026-11-24"),
                       ("development", scored.day.between("2026-11-27", "2026-12-05")),
                       ("quiet", scored.day >= "2026-12-06")]:
        if mask.any():
            yield summary(scored[mask]).assign(period=name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--saved", type=Path, nargs=2, required=True)
    parser.add_argument("--history", type=Path, nargs="+")
    parser.add_argument("--later", type=Path, nargs="+")
    parser.add_argument("--absolute", action="store_true", help="Use log-hours as deadline grid")
    parser.add_argument("--score-only", action="store_true")
    args = parser.parse_args()
    saved = pd.concat([pd.read_parquet(f) for f in args.saved], ignore_index=True)
    if not args.score_only:
        rows = combine(inputs(args.history[0], args.history[1:]), inputs(args.later[0], args.later[1:]))
        valid = pd.MultiIndex.from_frame(rows[KEY]).isin(pd.MultiIndex.from_frame(saved[KEY]))
        predict(rows, valid, args.output, absolute=args.absolute)
    predictions = pd.concat([pd.read_parquet(f) for f in sorted(args.output.glob("*.parquet"))])
    report = pd.concat(evaluate(saved, predictions), ignore_index=True)
    report.to_csv(args.output / "scores.csv", index=False)
    print(report[report.c_min == "all"].round(3).to_string(index=False))


if __name__ == "__main__":
    main()
