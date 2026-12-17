"""Frozen absolute deadline model. Fit offline from the two archived replay cohorts."""
import argparse
import hashlib
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_challengers import feature_groups, inputs
from scripts.group_eta_compare_cdf import clearance
from scripts.group_eta_distribution import SEED, forecast, stacked, train_classifier
from scripts.group_eta_meta import FEATURES, MIN_REMAINING_S
from scripts.group_eta_transfer import combine

GRID = np.arange(-6., 5.01, .25)


def matrix(rows, names):
    base = rows.assign(**{"log_r" + k: np.log((rows["p" + k] - rows.e).clip(lower=MIN_REMAINING_S))
                          for k in ("50", "90")})
    x = base[list(names)].astype("float32")
    if np.isinf(x.to_numpy()).any():
        raise ValueError("Infinite model input")
    return x


def fit(rows, cutoff):
    mature = rows.day + pd.Timedelta(days=1) + pd.to_timedelta(rows.span, unit="s")
    mask = rows.day.lt(cutoff - pd.Timedelta(days=2)) & mature.le(cutoff)
    names = FEATURES + dict(feature_groups(rows))["together"]
    x = matrix(rows, names).to_numpy()
    y = np.log2((rows.span - rows.e).clip(lower=MIN_REMAINING_S) / 3600).to_numpy()
    bins = np.arange(GRID[0], GRID[-1])
    offsets = (bins + np.random.default_rng(SEED).random((len(rows), len(bins)))).astype(np.float32)
    return train_classifier(x, offsets, y, mask.to_numpy(), names + ["deadline"]).booster_


def score(model, rows):
    names = model.feature_name()
    if names[-1] != "deadline" or rows.empty:
        raise ValueError("Expected a C1 model and nonempty checkpoints")
    x = matrix(rows, names[:-1])
    grid = np.broadcast_to(GRID.astype(np.float32), (len(rows), len(GRID)))
    prob = model.predict(stacked(x.to_numpy(), grid), num_threads=1).reshape(grid.shape)
    pred = forecast(prob, np.full(len(rows), 3600.), GRID)
    result = rows.assign(abs_median=rows.e + pred["median"], abs_upper=rows.e + pred["upper"])
    _, guarded = clearance(result)
    result["m4_upper"] = guarded.where(rows.c_min.ge(60), result.abs_upper)
    if not np.isfinite(result[["abs_median", "abs_upper", "m4_upper"]]).all().all():
        raise ValueError("Invalid forecast")
    return result, x


def version(path):
    return "c1-v1-" + hashlib.sha256(path.read_bytes()).hexdigest()[:16]


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    p.add_argument("--history", nargs="+", required=True)
    p.add_argument("--later", nargs="+", required=True)
    p.add_argument("--cutoff", required=True, type=pd.Timestamp)
    args = p.parse_args()
    rows = combine(inputs(args.history[0], args.history[1:]), inputs(args.later[0], args.later[1:]))
    model = fit(rows, args.cutoff)
    score(model, rows.tail(100))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as f:
        f.write(model.model_to_string())
    print(version(args.output), model.num_feature(), rows.day.max())
