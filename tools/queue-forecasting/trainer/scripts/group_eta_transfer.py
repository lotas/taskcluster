"""Test whether earlier congestion episodes transfer to the later try checkpoints.

The upper bound and checkpoint eligibility are frozen. The two baseline files
must have the same GID dictionary and no overlapping groups. No current-day
observations or holdout labels are available to an earlier training fold.
"""
import argparse
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.group_eta_challengers import inputs, feature_groups
from scripts.group_eta_feature_comparison import blocks
from scripts.group_eta_hardware import variants
from scripts.group_eta_meta import KEY, FEATURES, MIN_REMAINING_S, summary, walk_forward
from scripts.group_eta_robustness import CANDIDATE


def combine(history, later):
    if (history.day.max() >= later.day.min() or history.gid.isin(later.gid).any()
            or set(history.columns) != set(later.columns)):
        raise ValueError("Need aligned, disjoint history and evaluation windows")
    return pd.concat([history, later], ignore_index=True).sort_values(KEY, ignore_index=True)


def median_prediction(train, test, x, y, baseline):
    model = lgb.LGBMRegressor(objective="quantile", alpha=.5, n_estimators=64,
                             learning_rate=.05, num_leaves=15, min_child_samples=50,
                             n_jobs=1, random_state=0, verbosity=-1)
    model.fit(x.loc[train], y.loc[train])
    return np.exp(model.predict(x.loc[test]) + baseline.loc[test])


def transfer(rows, saved, extra, split=False, max_age=None):
    first_day = saved.day.min()
    base = np.log((rows.p50 - rows.e).clip(lower=MIN_REMAINING_S))
    upper = np.log((rows.p90 - rows.e).clip(lower=MIN_REMAINING_S))
    y = np.log((rows.span - rows.e).clip(lower=MIN_REMAINING_S)) - base
    x = rows.assign(log_r50=base, log_r90=upper)[FEATURES + extra]
    pred = pd.Series(np.nan, index=rows.index)
    for day, train, test in walk_forward(rows):
        if day < first_day:
            continue
        if max_age:
            train = train & (rows.day >= day - pd.Timedelta(days=max_age))
        for mask in ([rows.c_min < 60, rows.c_min >= 60] if split else [rows.c_min.notna()]):
            if not (mask & test).any():
                continue
            if not (train & mask).any():
                raise ValueError("Empty training subset")
            estimate = median_prediction(train & mask, test & mask, x, y, base)
            pred.loc[test & mask] = estimate.clip(lower=MIN_REMAINING_S) + rows.e.loc[test & mask]
    pred = rows[KEY].assign(estimate=pred).set_index(KEY).estimate.reindex(pd.MultiIndex.from_frame(saved[KEY]))
    if pred.isna().any():
        raise ValueError("Unmatched checkpoints")
    return pd.Series(pred.to_numpy(), index=saved.index)


def compare(rows, saved):
    saved = saved.sort_values(KEY, ignore_index=True)
    _, prev, tail = next(v for v in variants(saved) if v[0] == CANDIDATE)
    result = saved[KEY + ["span", "e", "m4_pressure_other_pending_count"]].copy()
    result["baseline"] = saved.p50
    result["reference90"] = saved.p90
    result["previous"] = prev
    result["tail"] = tail
    state, fan, priority, worker = blocks(rows)
    core = state + fan + priority + worker
    extended = dict(feature_groups(rows))["together"]
    high = saved.m4_pressure_other_pending_count.ge(2235)
    for name, features, split, age in [("core", core, False, None),
                                      ("extended", extended, False, None),
                                      ("split", extended, True, None),
                                      ("last21", extended, False, 21)]:
        estimate = transfer(rows, saved, features, split, age)
        result[name] = estimate
        result[name + "-protected"] = estimate.where(~high, saved.protected_p50)
        result[name + "-mix"] = estimate.where(~high, saved.e + np.sqrt(
            (saved.protected_p50 - saved.e).clip(lower=60) * (estimate - saved.e).clip(lower=60)))
        print(f"Scored {name}", flush=True)
    return result


def scores(result):
    cols = KEY + ["span", "e", "m4_pressure_other_pending_count"]
    estimates = result.columns.difference([*cols, "reference90", "tail"])
    frames = []
    for name in estimates:
        upper = result.reference90 if name == "baseline" else result["tail"]
        frames.append(result[cols].assign(estimator=name, p50=result[name],
                                          p90=np.maximum(upper, result[name])))
    all_rows = pd.concat(frames, ignore_index=True)
    high = all_rows.m4_pressure_other_pending_count.ge(2235)
    early = all_rows.day.lt(pd.Timestamp("2026-12-06"))
    for label, mask in [("development", early), ("high", early & high),
                        ("normal", early & ~high), ("quiet", ~early)]:
        if mask.any():
            yield summary(all_rows[mask]).assign(period=label)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("saved", type=Path)
    parser.add_argument("--history", type=Path, nargs="+", required=True)
    parser.add_argument("--later", type=Path, nargs="+", required=True)
    args = parser.parse_args()
    before = inputs(args.history[0], args.history[1:])
    after = inputs(args.later[0], args.later[1:])
    result = compare(combine(before, after), pd.read_parquet(args.saved))
    result.to_parquet(args.output.with_suffix(".parquet"), index=False)
    report = pd.concat(scores(result), ignore_index=True)
    report.to_csv(args.output, index=False)
    print(report[(report.c_min == "all") & (report.period == "development")].round(3).to_string(index=False))
