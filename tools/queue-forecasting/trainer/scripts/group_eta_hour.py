"""Paired within-2x differences at +60, one observation per group."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_hardware import BASELINE, variants
from scripts.group_eta_meta import KEY
from scripts.group_eta_robustness import CANDIDATE


def differences(base, candidate):
    delta = candidate.astype(int) - base.astype(int)
    counts = np.bincount(delta + 1, minlength=3)
    samples = np.random.default_rng(17).multinomial(len(base), counts / len(base), size=5000)
    lo, hi = np.quantile((samples[:, 2] - samples[:, 0]) / len(base), [.025, .975])
    return dict(n=len(base), baseline=base.mean(), model=candidate.mean(), gained=counts[2],
                lost=counts[0], delta=delta.mean(), lo=lo, hi=hi)


def compare(rows):
    if not rows.c_min.eq(60).all() or rows.gid.duplicated().any():
        raise ValueError("Expected one +60 checkpoint per group")
    actual = (rows.span - rows.e).clip(lower=60)

    def hit(median):
        remaining = (median - rows.e).clip(lower=60)
        return actual.between(remaining / 2, remaining * 2)

    forecasts = {name: hit(p50) for name, p50, _ in variants(rows) if name in (BASELINE, CANDIDATE)}
    forecasts["C1"] = hit(rows["median"])
    results = []
    for name in (CANDIDATE, "C1"):
        for label, mask in [("all", actual.notna()), ("<5m", actual.lt(300)),
                            ("5-30m", actual.ge(300) & actual.lt(1800)), ("30m+", actual.ge(1800))]:
            if mask.any():
                diff = differences(forecasts[BASELINE][mask], forecasts[name][mask])
                results.append(dict(estimator=name, remaining=label, **diff))
    return pd.DataFrame(results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("saved", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    saved = pd.read_parquet(args.saved, filters=[("c_min", "==", 60)])
    folds = pd.concat([pd.read_parquet(f, columns=KEY + ["median"]) for f in args.directory.glob("*.parquet")])
    rows = saved.merge(folds, on=KEY, how="left", validate="one_to_one")
    if rows["median"].isna().any():
        raise ValueError("Missing paired C1 median")
    for quiet, part in rows.groupby(rows.day.ge("2026-12-06")):
        print("Quiet" if quiet else "Development")
        print(compare(part).round(3).to_string(index=False))
