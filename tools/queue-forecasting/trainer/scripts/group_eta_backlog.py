"""Predict future M4 very-low backlog vs persistence using cached hourly service data."""
import argparse
from pathlib import Path

import lightgbm as lgb
import pandas as pd


def forecasts(source):
    for period, group in source.groupby("period"):
        if period == "earlier":
            continue
        group = source[source.time.le(group.time.max())]
        group = group.sort_values("time").set_index("time")
        if not group.index.is_unique:
            raise ValueError("Duplicate snapshot")
        valid = group.period.eq(period)
        x = group[["pending", "priority_ahead", "claimed", "starts_30", "starts_120"]].copy()
        x["previous"] = x.pending.shift(freq="1h")
        x["hour"] = x.index.hour
        horizons = (15, 30, 60, 120) if group.index.to_series().diff().median() == pd.Timedelta(minutes=15) else (60, 120)
        for horizon in horizons:
            y = x.pending.shift(freq=f"-{horizon}min").reindex(x.index)
            for day in x.index.normalize().unique():
                train = (x.index + pd.Timedelta(minutes=horizon) < day) & y.notna()
                test = (x.index.normalize() == day) & y.notna() & valid
                if train.sum() < 120 or not test.any():
                    continue
                model = lgb.LGBMRegressor(objective="regression_l1", n_estimators=50, num_leaves=7,
                                          n_jobs=1, min_child_samples=12, random_state=17, verbosity=-1)
                model.fit(x[train], y[train])
                pred = model.predict(x[test]).clip(0)
                model.fit(x[train], y[train] - x.pending[train])
                delta = (x.pending[test] + model.predict(x[test])).clip(lower=0)
                yield x[test].assign(period=period, minutes=horizon, actual=y[test], prediction=pred, predicted_change_model=delta,
                                     persistence_error=(y[test]-x.pending[test]).abs(),
                                     model_error=(y[test]-pred).abs(), delta_error=(y[test]-delta).abs()).reset_index()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("output", type=Path)
    args = p.parse_args()
    data = pd.read_csv(args.source, parse_dates=["time"])
    report = pd.concat(forecasts(data), ignore_index=True)
    report.to_csv(args.output, index=False)
    print(report.groupby(["period", "minutes"]).agg(n=("time", "size"), persistence=("persistence_error", "mean"),
                                                 model=("model_error", "mean"), change=("delta_error", "mean")).round(1))
