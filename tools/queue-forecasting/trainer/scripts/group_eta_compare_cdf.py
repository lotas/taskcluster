"""Compare deadline parameterizations and a fixed equal-weight blend on identical checkpoints."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_hardware import BASELINE, KEY, variants
from scripts.group_eta_meta import summary
from scripts.group_eta_robustness import CANDIDATE, losses, paired_interval
from scripts.group_eta_stability import smooth


def join_folds(rows, directory, name):
    folds = pd.concat([pd.read_parquet(f) for f in sorted(directory.glob("*.parquet"))], ignore_index=True)
    fields = ["median", "upper"]
    out = rows.merge(folds[KEY + fields].rename(columns={x: name + "_" + x for x in fields}),
                     on=KEY, how="outer", indicator=True, validate="one_to_one")
    if not out._merge.eq("both").all():
        raise ValueError(f"Unmatched folds in {directory}")
    return out.drop(columns="_merge").sort_values(KEY, ignore_index=True)


def clearance(rows):
    # Separate the absolute CDF median from upper-tail protection. Use the
    # hardware bound only for actual pending M4 work during congestion.
    claims = rows.capacity_claimed_tasks
    pending = rows.capacity_pending_very_low
    protect = rows.m4_pending_count.gt(0) & claims.gt(0) & pending.ge(10 * claims)
    wait = 7200 * pending / rows.capacity_starts_very_low_120m.clip(lower=1)
    floor = (rows.e + wait).clip(upper=86400)
    guarded = rows.abs_upper.where(~protect, np.maximum(rows.abs_upper, floor))
    return protect, guarded


def estimators(rows):
    _, median, tail = next(v for v in variants(rows) if v[0] == CANDIDATE)
    yield BASELINE, rows.p50, rows.p90
    yield CANDIDATE, median, tail
    yield "relative", rows.rel_median, rows.rel_upper
    yield "absolute", rows.abs_median, rows.abs_upper
    protect, guarded = clearance(rows)
    yield "absolute-clearance", rows.abs_median, guarded
    yield "absolute-switch", rows.abs_median, rows.abs_upper.where(~protect, tail)
    smoothed = smooth(rows, rows.abs_median, .5, True)
    yield "absolute-smooth", smoothed, rows.abs_upper
    yield "absolute-stable", smoothed, guarded
    late = guarded.where(rows.c_min.ge(60), rows.abs_upper)
    yield "absolute-late", rows.abs_median, late
    yield "absolute-late-smooth", smoothed, late
    # Equal weights on quantiles; this does not imply a mixture of the CDFs.
    both = (rows.rel_median + rows.abs_median) / 2
    upper = (rows.rel_upper + rows.abs_upper) / 2
    yield "blend", both, upper
    yield "blend-stable", smooth(rows, both, .5, True), upper
    yield "blend-hardware", both, (upper + tail) / 2
    yield "relative-hardware", rows.rel_median, (rows.rel_upper + tail) / 2


def balanced_scores(rows):
    """Weight groups equally and retain per-day scores to expose workload shifts."""
    if rows.duplicated(KEY).any():
        raise ValueError("Duplicate group checkpoint")
    result = []
    for name, median, upper in estimators(rows):
        if name not in (BASELINE, "absolute", "absolute-late", "absolute-late-smooth"):
            continue
        measures = losses(rows, median, upper)
        by_group = measures.groupby([rows.day, rows.gid]).mean()
        daily = by_group.groupby(level="day")
        result.append(daily.mean().assign(groups=daily.size(), estimator=name).reset_index())
    return pd.concat(result, ignore_index=True)


def compare(rows):
    parts, stats, changes = [], [], []
    early = rows.day < "2026-11-24"
    development = rows.day.between("2026-11-27", "2026-12-05")
    high = rows.m4_pressure_other_pending_count.ge(2235)
    groups = {"historical": early, "development": development, "quiet": rows.day >= "2026-12-06",
              "historical-high": early & high, "development-high": development & high}
    for period, mask in groups.items():
        if not mask.any():
            continue
        cohort = rows.loc[mask].copy()
        baseline = losses(cohort, cohort.p50, cohort.p90)
        for name, p50, p90 in estimators(rows):
            frame = cohort[KEY + ["span", "e"]].assign(
                estimator=name, p50=p50, p90=np.maximum(p50, p90))
            if frame[["p50", "p90"]].isna().any().any():
                raise ValueError(f"Missing estimates for {name}")
            parts.append(summary(frame).assign(period=period))
            if period.endswith("-high"):
                continue
            delta = frame.p50.groupby([frame.day, frame.gid]).diff().abs().dropna() / 60
            change = dict(period=period, estimator=name, n=len(delta),
                          median=delta.median(), p90=delta.quantile(.9), gt30=(delta > 30).mean())
            changes.append(change)
            if name != BASELINE and frame.day.nunique() >= 5:
                diff = losses(frame, frame.p50, frame.p90) - baseline
                ci = paired_interval(diff, frame.day).assign(period=period, estimator=name)
                stats.append(ci.rename_axis("metric").reset_index())
    return pd.concat(parts, ignore_index=True), pd.concat(stats, ignore_index=True), pd.DataFrame(changes)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--relative", type=Path, required=True)
    parser.add_argument("--absolute", type=Path, required=True)
    parser.add_argument("--saved", type=Path, nargs="+", required=True)
    args = parser.parse_args()
    rows = pd.concat([pd.read_parquet(p) for p in args.saved], ignore_index=True)
    rows = join_folds(join_folds(rows, args.relative, "rel"), args.absolute, "abs")
    scores, stats, revisions = compare(rows)
    balanced_scores(rows).to_csv(args.output.with_suffix(".daily.csv"), index=False)
    scores.to_csv(args.output, index=False)
    stats.to_csv(args.output.with_suffix(".uncertainty.csv"), index=False)
    revisions.to_csv(args.output.with_suffix(".changes.csv"), index=False)
    print(scores[(scores.c_min == "all") & ~scores.period.str.endswith("-high")].round(3).to_string(index=False))
