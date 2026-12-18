"""Test cross-fitted M4 task wait estimates as inputs to C1 on the original folds."""
import argparse
from pathlib import Path

import pandas as pd

from scripts.group_eta_challengers import inputs
from scripts.group_eta_distribution import predict
from scripts.group_eta_meta import KEY
from scripts.group_eta_transfer import combine
from scripts.group_eta_wait_effect import predict as predict_wait


def aggregate(frame):
    # Preserve censored attempts at scoring time. Only earlier observed starts train rates.
    waits = predict_wait(frame)
    maxima = waits.groupby(KEY + ["estimator"])[["p50", "p90"]].max().unstack("estimator")
    maxima.columns = [f"wait_{name}_{q}" for q, name in maxima.columns]
    return maxima.reset_index()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--saved", type=Path, nargs=2, required=True)
    parser.add_argument("--history", type=Path, nargs="+", required=True)
    parser.add_argument("--later", type=Path, nargs="+", required=True)
    parser.add_argument("--tasks", type=Path, nargs=2, required=True)
    args = parser.parse_args()
    saved = pd.concat([pd.read_parquet(f, columns=KEY) for f in args.saved])
    rows = combine(inputs(args.history[0], args.history[1:]), inputs(args.later[0], args.later[1:]))
    features = pd.concat([aggregate(pd.read_parquet(f)) for f in args.tasks])
    joined = rows.merge(features, on=KEY, how="left", validate="one_to_one")
    if not joined[KEY].equals(rows[KEY]) or len(features) != joined.wait_pooled_p50.count():
        raise ValueError("Checkpoint alignment failed")
    valid = pd.MultiIndex.from_frame(rows[KEY]).isin(pd.MultiIndex.from_frame(saved[KEY]))
    predict(joined, valid, args.output, absolute=True, extra_features=features.columns.difference(KEY))
