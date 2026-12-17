"""Paired day-clustered uncertainty and revision checks for the frozen M4 candidate."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_hardware import BASELINE, variants
from scripts.group_eta_meta import KEY

CANDIDATE = "backlog-claims"


def losses(rows, p50, p90):
    actual = np.maximum(rows.span - rows.e, 60)
    median = np.maximum(p50 - rows.e, 60)
    upper = np.maximum(np.maximum(p90, p50) - rows.e, 60)
    return pd.DataFrame({
        "w2x": ((median <= 2 * actual) & (actual <= 2 * median)).astype(float),
        "mae_min": (median - actual).abs() / 60,
        "bias_min": (median - actual) / 60,
        "cov90": (actual <= upper).astype(float),
        "pin90_min": np.maximum(.9 * (actual - upper), .1 * (upper - actual)) / 60,
        "width_min": (upper - median) / 60,
    })


def paired_interval(differences, days, draws=5000, seed=17):
    """Resample whole UTC creation days. Retain observation weighting within draws."""
    if differences.empty or differences.isna().any().any() or days.isna().any():
        raise ValueError("Require complete paired observations")
    groups = differences.groupby(days)
    totals = groups.sum().to_numpy()
    n = groups.size().to_numpy()
    if len(n) < 2:
        raise ValueError("At least two days are needed")
    weights = np.random.default_rng(seed).multinomial(len(n), np.full(len(n), 1 / len(n)), size=draws)
    samples = (weights @ totals) / (weights @ n)[:, None]
    interval = pd.DataFrame(np.quantile(samples, [.025, .975], axis=0).T,
                            index=differences.columns, columns=["lo", "hi"])
    return interval.assign(delta=differences.mean(), days=len(n), n=len(differences))


def report(rows):
    if rows.duplicated(KEY).any():
        raise ValueError("Duplicate checkpoints")
    rows = rows.sort_values(KEY, ignore_index=True)
    forecasts = {name: (p50, p90) for name, p50, p90 in variants(rows)
                 if name in (BASELINE, CANDIDATE)}
    base = losses(rows, *forecasts[BASELINE])
    candidate = losses(rows, *forecasts[CANDIDATE])
    intervals = []
    for name, mask in [("all", rows.c_min.notna()),
                       ("high", rows.m4_pressure_other_pending_count.ge(2235)),
                       ("normal", rows.m4_pressure_other_pending_count.lt(2235)),
                       *((f"+{c}", rows.c_min.eq(c)) for c in sorted(rows.c_min.unique()))]:
        if rows.day[mask].nunique() < 2:
            continue
        ci = paired_interval((candidate - base)[mask], rows.day[mask])
        intervals.append(ci.assign(slice=name, baseline=base[mask].mean(), candidate=candidate[mask].mean()))
    daily = (candidate - base).groupby(rows.day).mean()
    daily["n"] = rows.groupby("day").size()
    daily["candidate_cov90"] = candidate.cov90.groupby(rows.day).mean()
    revisions = []
    for name, (median, upper) in forecasts.items():
        for q, spans in [("p50", median), ("p90", np.maximum(median, upper))]:
            delta = spans.groupby([rows.day, rows.gid]).diff().abs().dropna() / 60
            revisions.append(dict(model=name, quantile=q, n=len(delta), median=delta.median(),
                                  p90=delta.quantile(.9), above_30=(delta > 30).mean()))
    return pd.concat(intervals).rename_axis("metric"), daily, pd.DataFrame(revisions)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("saved", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    ci, daily, revisions = report(pd.read_parquet(args.saved))
    ci.to_csv(args.output)
    daily.to_csv(args.output.with_suffix(".daily.csv"))
    revisions.to_csv(args.output.with_suffix(".revisions.csv"), index=False)
    print(ci[ci.slice == "all"].round(4).to_string())
    print(revisions.round(3).to_string(index=False))


if __name__ == "__main__":
    main()
