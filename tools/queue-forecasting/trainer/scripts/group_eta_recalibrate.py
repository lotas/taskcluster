"""Evaluate past-only upper-bound recalibration. These are empirical, not formal coverage guarantees."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_meta import KEY, summary, walk_forward
from scripts.group_eta_hardware import BASELINE, variants
from scripts.group_eta_robustness import CANDIDATE


def prepare(saved, absolute=None):
    rows = saved.sort_values(KEY, ignore_index=True).copy()
    if absolute is None:
        _, median, tail = next(v for v in variants(rows) if v[0] == CANDIDATE)
    else:
        from scripts.group_eta_compare_cdf import clearance, join_folds

        rows = join_folds(rows, absolute, "abs")
        median = rows.abs_median
        _, guarded = clearance(rows)
        tail = guarded.where(rows.c_min.ge(60), rows.abs_upper)
    rows["r50"] = (median - rows.e).clip(lower=60)
    rows["r90"] = np.maximum(rows.r50, tail - rows.e)
    rows["actual"] = (rows.span - rows.e).clip(lower=60)
    m4 = rows[["m4_pending_count", "m4_unscheduled_count", "m4_running_count"]].sum(axis=1).gt(0)
    claims = rows.capacity_claimed_tasks
    depth = rows.capacity_pending_very_low
    rows["load"] = np.select([~m4, claims.isna() | claims.le(0), depth.lt(claims),
                              depth.lt(10 * claims)], ["other", "unknown", "quiet", "moderate"],
                             default="congested")
    return rows


def adjustment(rows, by, *, lookback=21, weight=200):
    # Empirical ratio corrections shrink towards no change, especially in
    # small state/checkpoint cells. Only use outcomes available before the fold.
    result = pd.Series(1., index=rows.index)
    for day, train, test in walk_forward(rows):
        train &= rows.day.ge(day - pd.Timedelta(days=lookback))
        block = rows.loc[train]
        if block.empty:
            continue
        scores = (block.actual / block.r90).groupby([block[key] for key in by])
        count = scores.size()
        log_factor = np.log(scores.quantile(.90).clip(.5, 2)) * count / (count + weight)
        keys = rows.loc[test, by]
        index = pd.MultiIndex.from_frame(keys) if len(by) > 1 else keys.iloc[:, 0]
        result.loc[test] = np.exp(log_factor.reindex(index).fillna(0).to_numpy())
    return result


def evaluate(rows, candidate=CANDIDATE):
    by_time = adjustment(rows, ["c_min"])
    by_load = adjustment(rows, ["load", "c_min"])
    # A separate one-sided comparison narrows only when the group has no
    # outstanding M4 work or the very-low queue has less than one task per claim.
    low = rows.load.isin(["quiet", "other"])
    quiet = by_load.clip(upper=1).where(low, 1.)
    base = rows[KEY + ["span", "e", "p50", "p90", "load"]]
    parts = [base.assign(estimator=BASELINE)]
    for name, factor in [(candidate, 1.), ("checkpoint", by_time), ("load", by_load),
                         ("quiet-only", quiet)]:
        parts.append(base.assign(estimator=name, p50=rows.e + rows.r50,
                                 p90=rows.e + np.maximum(rows.r50, rows.r90 * factor)))
    result = pd.concat(parts, ignore_index=True)
    for label, mask in [("historical", result.day < "2026-11-24"),
                        ("development", result.day.between("2026-11-27", "2026-12-05")),
                        ("quiet", result.day >= "2026-12-06")]:
        if mask.any():
            yield summary(result[mask]).assign(period=label)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("saved", nargs="+", type=Path)
    parser.add_argument("--absolute", type=Path)
    args = parser.parse_args()
    rows = prepare(pd.concat([pd.read_parquet(f) for f in args.saved], ignore_index=True), args.absolute)
    if rows.duplicated(KEY).any():
        raise ValueError("Duplicate checkpoint in input files")
    scores = pd.concat(evaluate(rows, "absolute-late" if args.absolute else CANDIDATE), ignore_index=True)
    scores.to_csv(args.output, index=False)
    print(scores[scores.c_min == "all"].round(3).to_string(index=False))
