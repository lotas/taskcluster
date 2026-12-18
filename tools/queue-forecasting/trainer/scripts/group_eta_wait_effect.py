"""Pair M4 remaining-wait forecasts with archived group estimates without selecting eventual starters."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_remaining_wait import KEY, report


def predict(frame):
    results = []
    for day, test in frame.groupby("day"):
        train = frame.loc[(frame.day < day - pd.Timedelta(days=2)) & (frame.started < day.timestamp())
                          & frame.remaining.gt(0)]
        if train.day.nunique() < 3 or len(train) < 500:
            continue
        if test["rank"].lt(1).any():
            raise ValueError("Queue position must include the task itself")
        rate = train.remaining / train["rank"]
        out = test[[*KEY, "day", "remaining"]].copy()
        for q in (50, 90):
            pooled = test["rank"] * rate.quantile(q / 100)
            out[f"p{q}"] = pooled.clip(upper=(86400 - test.age).clip(lower=1))
        results.append(out.assign(estimator="pooled"))
        for q in (50, 90):
            out[f"p{q}"] = np.sqrt(out[f"p{q}"] * test[f"conditional{q}"])
        results.append(out.assign(estimator="geometric"))
    return pd.concat(results, ignore_index=True)


def group_effect(predictions, directory, scores):
    groups = pd.read_parquet(predictions)
    groups["day"] = pd.to_datetime(groups.day)
    groups = groups.loc[groups.day.isin(scores.day.unique())]
    dates = sorted(groups.day.dt.date.unique())
    c1 = pd.concat([pd.read_parquet(directory / f"{day}.parquet") for day in dates])
    keys = [*KEY, "day"]
    groups = groups.merge(c1, on=keys, how="left", validate="one_to_one")
    if groups[["median", "upper"]].isna().any().any():
        raise ValueError("Missing archived C1 predictions")
    # Use every pending task, including those later canceled or still censored.
    floors = scores.loc[scores.estimator.eq("geometric")].groupby(keys)[["p50", "p90"]].max()
    joined = groups.join(floors.add_prefix("wait_"), on=keys)
    out = joined[keys].assign(remaining=joined.span - joined.e, affected=joined.wait_p50.notna())
    variants = []
    for name, median, upper in [("B2q", joined.p50, joined.p90), ("C1", joined["median"], joined.upper)]:
        base = out.assign(estimator=name, p50=median - joined.e, p90=upper - joined.e)
        variants.append(base)
        variants.append(base.assign(estimator=name + "_floor", p50=np.fmax(base.p50, joined.wait_p50),
                                    p90=np.fmax(base.p90, joined.wait_p90)))
    return pd.concat(variants, ignore_index=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tasks", type=Path)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    scores = predict(pd.read_parquet(args.tasks))
    report(scores.loc[scores.remaining.gt(0)])
    effects = group_effect(args.predictions, args.directory, scores)
    effects.to_parquet(args.output, index=False)
    for subset in (effects, effects.loc[effects.affected]):
        for (quiet, estimator), rows in subset.groupby([subset.day.ge("2026-12-06"), "estimator"]):
            from scripts.group_eta_baselines import metrics

            result = metrics(*(rows[k].clip(lower=60) for k in ["remaining", "p50", "p90"]))
            print("quiet" if quiet else "dev", estimator, {k: round(v, 3) for k, v in result.items()})
