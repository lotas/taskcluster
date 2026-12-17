"""Matched short-history absolute CDF comparisons with predicted M4 backlog changes."""
import argparse
from pathlib import Path

import pandas as pd

from scripts.group_eta_challengers import inputs
from scripts.group_eta_compare_cdf import join_folds
from scripts.group_eta_distribution import predict
from scripts.group_eta_meta import KEY, summary
from scripts.group_eta_pressure import checkpoint_times


def attach(checkpoints, forecasts):
    frame = forecasts[["time", "minutes", "pending", "predicted_change_model"]].copy()
    frame["delta"] = frame.predicted_change_model - frame.pending
    wide = frame.pivot(index="time", columns="minutes", values="delta").sort_index()
    wide.columns = [f"progress_backlog_delta_{int(m)}" for m in wide.columns]
    ck = checkpoints[["gid", "c_min"]].assign(time=pd.to_datetime(checkpoints.tau, unit="s", utc=True).astype("datetime64[ns, UTC]"))
    wide.index = wide.index.astype("datetime64[ns, UTC]")
    return pd.merge_asof(ck.sort_values("time"), wide, left_on="time", right_index=True,
                         direction="backward", tolerance=pd.Timedelta(minutes=15)).drop(columns="time")


def compare(rows, features, saved, directory):
    valid = pd.MultiIndex.from_frame(rows[KEY]).isin(pd.MultiIndex.from_frame(saved[KEY]))
    added = rows.merge(features, on=["gid", "c_min"], validate="one_to_one", how="left")
    if not rows[KEY].equals(added[KEY]):
        raise ValueError("Mismatched cohort")
    print("coverage", added.filter(like="backlog_delta").notna().sum().to_dict(), len(rows), flush=True)
    parts = [saved[KEY + ["e", "span", "estimator", "p50", "p90"]]]
    for name, data in [("control", rows), ("forecast", added)]:
        predict(data, valid, directory / name, absolute=True)
        part = join_folds(saved, directory / name, "trial")
        parts.append(part[KEY + ["e", "span"]].assign(estimator=name, p50=part.trial_median, p90=part.trial_upper))
    full = pd.concat(parts, ignore_index=True)
    for quiet, subset in full.groupby(full.day.ge("2026-12-06")):
        yield summary(subset).assign(quiet=quiet)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("forecasts", type=Path)
    p.add_argument("saved", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("predictions", type=Path)
    p.add_argument("features", type=Path, nargs="+")
    p.add_argument("--root", type=Path, default=Path.home() / "qf-group-eta")
    args = p.parse_args()
    features = attach(checkpoint_times(args.root, args.predictions), pd.read_csv(args.forecasts, parse_dates=["time"]))
    scores = pd.concat(compare(inputs(args.predictions, args.features), features,
                               pd.read_parquet(args.saved), args.output), ignore_index=True)
    scores.to_csv(args.output / "scores.csv", index=False)
    print(scores[scores.c_min.eq("all")].round(4).to_string(index=False))
