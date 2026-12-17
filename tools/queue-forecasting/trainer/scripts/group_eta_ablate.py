"""Compare active feature blocks on identical walk-forward try rows."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_meta import (
    BASELINE, KEY, fit_predict, join_features, load_predictions, remaining_metrics, summary,
)


def variants(columns):
    blocks = {}
    for name in ("state", "queue", "m4", "progress"):
        blocks[name] = [c for c in columns if c.startswith(name + "_")]
        if not blocks[name]:
            raise ValueError(f"missing {name} features")
    yield "core", []
    yield "state", blocks["state"]
    for name in ("queue", "m4", "progress"):
        yield "state+" + name, blocks["state"] + blocks[name]
    yield "all", sum(blocks.values(), [])


def hybrid(model, baseline):
    """Use learned median with the original upper bound, enforcing quantile order."""
    paired = model.merge(baseline[KEY + ["p90"]], on=KEY, validate="one_to_one",
                         suffixes=("", "_base"), how="left")
    if paired.p90_base.isna().any():
        raise ValueError("missing reference")
    paired["p90"] = np.maximum(paired.p50, paired.p90_base)
    return paired.assign(estimator=paired.estimator + "-hybrid")


def protect_m4(model, ref):
    """Keep baseline for unfinished M4 work and retain baseline P90 elsewhere."""
    result = hybrid(model, ref)
    active = result[["m4_" + state + "_count" for state in
                     ("pending", "running", "unscheduled")]].sum(axis=1).gt(0)
    base = ref.set_index(KEY).reindex(pd.MultiIndex.from_frame(result[KEY]))
    result.loc[active, ["p50", "p90"]] = base.loc[active.to_numpy(), ["p50", "p90"]].to_numpy()
    result["estimator"] = result.estimator + "-protect-m4"
    return result


def evaluate(rows, columns):
    for name, features in variants(columns):
        pred, _ = fit_predict(rows, features)
        ref = pred[pred.estimator == BASELINE]
        frames = [ref] if name == "core" else []
        for _, model in pred[pred.estimator != BASELINE].groupby("estimator"):
            frames.extend([model, hybrid(model, ref)])
            if name == "state+m4":
                frames.append(protect_m4(model, ref))
        yield name, pd.concat(frames, ignore_index=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("features", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    rows, columns, n = join_features(load_predictions(args.predictions), pd.read_parquet(args.features))
    if n != len(rows):
        raise ValueError(f"incomplete checkpoint coverage {n}/{len(rows)}")
    scores, daily = [], []
    for name, pred in evaluate(rows, columns):
        scores.append(summary(pred).assign(variant=name))
        for (day, model), part in pred.groupby(["day", "estimator"]):
            daily.append(dict(day=day.date(), estimator=model, variant=name, **remaining_metrics(part)))
    result = pd.concat(scores, ignore_index=True)
    result.to_csv(args.output, index=False)
    pd.DataFrame(daily).to_csv(args.output.with_suffix(".daily.csv"), index=False)
    print(result[result.c_min == "all"].round(3).to_string(index=False))


if __name__ == "__main__":
    main()
