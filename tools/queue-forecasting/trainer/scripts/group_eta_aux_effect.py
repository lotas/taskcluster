"""Check incremental group ETA value of out-of-fold auxiliary forecasts."""
import argparse
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.group_eta_compare_cdf import clearance
from scripts.group_eta_meta import KEY, summary, walk_forward


def evaluate(rows, aux):
    extra = aux.pivot(index=KEY, columns="target", values="prediction").add_prefix("aux_")
    names = list(extra)
    base = rows.join(extra, on=KEY, validate="one_to_one")
    if base[names].isna().all(axis=1).any():
        raise ValueError("Missing out-of-fold forecasts")
    _, guarded = clearance(base)
    tail = guarded.where(base.c_min.ge(60), base.abs_upper)
    median = (base.abs_median - base.e).clip(lower=60)
    y = np.log((base.span - base.e).clip(lower=60) / median)
    core = ["c_min", "log_median", "log_upper"]
    x = base.assign(log_median=np.log(median), log_upper=np.log((tail-base.e).clip(lower=60)))
    blocks = {"control": [], "last": ["aux_last_m4", "aux_last_unscheduled"],
              "flow": [n for n in names if "last" not in n], "all": names}
    for day, train, test in walk_forward(base):
        if train.sum() < 1000:
            continue
        frame = base.loc[test, KEY + ["span", "e"]].assign(p50=base.abs_median, p90=tail)
        yield frame.assign(estimator="C1m")
        for name, block in blocks.items():
            model = lgb.LGBMRegressor(objective="quantile", alpha=.5, n_estimators=32, num_leaves=7,
                                      learning_rate=.07, min_child_samples=50, n_jobs=1,
                                      random_state=17, verbosity=-1)
            model.fit(x.loc[train, core+block], y[train])
            change = np.exp(model.predict(x.loc[test, core+block]))
            point = frame.e + (median[test]*change).clip(lower=60)
            yield frame.assign(estimator=name, p50=point, p90=np.maximum(point, frame.p90))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("saved", type=Path)
    p.add_argument("aux", type=Path)
    p.add_argument("absolute", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    # The absolute directory also includes historical folds.
    saved = pd.read_parquet(args.saved)
    folds = pd.concat([pd.read_parquet(f) for f in args.absolute.glob("*.parquet")], ignore_index=True)
    rows = saved.merge(folds[KEY+["median", "upper"]], on=KEY, how="left", validate="one_to_one")
    rows = rows.rename(columns={"median":"abs_median", "upper":"abs_upper"})
    if rows[["abs_median", "abs_upper"]].isna().any().any():
        raise ValueError("Missing C1 forecasts")
    results = pd.concat(evaluate(rows, pd.read_parquet(args.aux)), ignore_index=True)
    reports = []
    for quiet, frame in results.groupby(results.day.ge("2026-12-06")):
        reports.append(summary(frame).assign(quiet=quiet, first=str(frame.day.min().date())))
    scores = pd.concat(reports)
    scores.to_csv(args.output, index=False)
    print(scores[scores.c_min.eq("all")].round(4).to_string(index=False))
