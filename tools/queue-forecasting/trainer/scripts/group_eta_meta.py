"""Try-only B3 group ETA pilot on the saved B2q benchmark predictions.

Run from trainer with a one-thread numeric runtime:
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 nice -n 19 python -m scripts.group_eta_meta \
        ~/qf-group-eta/b2q-bench-qw2/b2q_predictions.parquet
"""
from __future__ import annotations

import argparse
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
from pandas.api.types import is_numeric_dtype

from scripts.group_eta_baselines import md
from scripts.group_eta_inflight import MIN_REMAINING_S, remaining_metrics

BASELINE = "B2q*f1-b1"
DIRECT = "B3-direct"
RESIDUAL = "B3-residual"
QUANTILES = {"p50": 0.5, "p90": 0.9}
FEATURES = ["c_min", "e", "n_known", "log_r50", "log_r90"]
KEY = ["day", "gid", "c_min"]
EMBARGO_DAYS = 2


def load_predictions(path: Path) -> pd.DataFrame:
    """One row per live try group/checkpoint, using the fixed B2q baseline."""
    columns = [*KEY, "e", "n_known", "span", *QUANTILES]
    rows = pd.read_parquet(
        path,
        columns=columns,
        filters=[("repo_family", "==", "try"), ("estimator", "==", BASELINE)],
    )
    rows["day"] = pd.to_datetime(rows["day"])
    if rows.empty or rows.duplicated(KEY).any():
        raise ValueError("Expected nonempty, unique try baseline rows by day, gid and checkpoint")
    return rows.sort_values(KEY, ignore_index=True)


def walk_forward(rows: pd.DataFrame):
    """Expanding day folds with two intervening UTC days and mature labels."""
    # day buckets t0, and end = t0 + span. Day-end plus span bounds end
    # even though the artifact omits the exact t0.
    end_upper_bound = rows["day"] + pd.Timedelta(days=1) + pd.to_timedelta(rows["span"], unit="s")
    for day in sorted(rows["day"].unique()):
        test = rows["day"].eq(day)
        train = (
            rows["day"].lt(day - pd.Timedelta(days=EMBARGO_DAYS))
            & end_upper_bound.le(day)
            & ~rows["gid"].isin(rows.loc[test, "gid"])
        )
        if train.any():
            yield day, train, test


def join_features(rows: pd.DataFrame, extra: pd.DataFrame) -> tuple[pd.DataFrame, list[str], int]:
    """Attach numeric checkpoint-time predictors, retaining every baseline row."""
    keys = ["gid", "c_min"]
    columns = [column for column in extra.columns if column not in keys]
    reserved = set(rows.columns) | set(FEATURES) | {"_merge", "repo_family", "estimator"}
    if not columns or any(column in reserved or not is_numeric_dtype(extra[column]) for column in columns):
        raise ValueError("Expected numeric checkpoint features with names distinct from baseline columns")
    merged = rows.merge(extra, on=keys, how="left", validate="many_to_one", indicator=True)
    matched = int(merged["_merge"].eq("both").sum())
    if not matched:
        raise ValueError("No supplied checkpoint features matched the try baseline")
    return merged.drop(columns="_merge"), columns, matched


def fit_predict(
    rows: pd.DataFrame, extra_features: list[str] | None = None, *, estimators=(DIRECT, RESIDUAL)
) -> tuple[pd.DataFrame, pd.DataFrame]:
    target = np.log((rows["span"] - rows["e"]).clip(lower=MIN_REMAINING_S))
    baseline_log = np.log(rows[list(QUANTILES)].sub(rows["e"], axis=0).clip(lower=MIN_REMAINING_S))
    features = rows.assign(log_r50=baseline_log["p50"], log_r90=baseline_log["p90"])[
        FEATURES + (extra_features or [])
    ]
    # All estimators share the same held-out group and checkpoint rows.
    predictions = []
    folds = []
    for day, train, test in walk_forward(rows):
        held_out = rows.loc[test]
        predictions.append(held_out.assign(estimator=BASELINE))
        folds.append({"day": day.date(), "n_train": int(train.sum()), "n_test": len(held_out)})
        for estimator in estimators:
            spans = {}
            for column, alpha in QUANTILES.items():
                offset = baseline_log[column] if estimator == RESIDUAL else pd.Series(0.0, index=rows.index)
                model = lgb.LGBMRegressor(
                    objective="quantile",
                    alpha=alpha,
                    n_estimators=64,
                    learning_rate=0.05,
                    num_leaves=15,
                    min_child_samples=50,
                    n_jobs=1,
                    random_state=0,
                    verbosity=-1,
                )
                model.fit(features.loc[train], (target - offset).loc[train])
                remaining = np.exp(model.predict(features.loc[test]) + offset.loc[test])
                spans[column] = held_out["e"] + remaining.clip(lower=MIN_REMAINING_S)
            spans["p90"] = spans["p90"].clip(lower=spans["p50"])
            predictions.append(held_out.assign(estimator=estimator, **spans))
    if not folds:
        raise ValueError("No walk-forward folds have training data after the embargo")
    return pd.concat(predictions, ignore_index=True), pd.DataFrame(folds)


def summary(predictions: pd.DataFrame) -> pd.DataFrame:
    """Score each checkpoint and the pooled checkpoint rows."""
    pooled = predictions.assign(c_min="all")
    scores = []
    for (checkpoint, estimator), rows in pd.concat([predictions, pooled]).groupby(
        ["c_min", "estimator"], sort=False
    ):
        scores.append({"c_min": checkpoint, "estimator": estimator, **remaining_metrics(rows)})
    return pd.DataFrame(scores)[["c_min", "estimator", "n", "w2x", "cov90", "pinball90_min", "mae_min"]]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path, help="Path to b2q_predictions.parquet")
    parser.add_argument(
        "--features",
        type=Path,
        help="Optional Parquet with unique (gid, c_min) keys and numeric checkpoint-time predictors",
    )
    args = parser.parse_args()
    rows = load_predictions(args.predictions)
    extra_features = None
    if args.features:
        rows, extra_features, matched = join_features(rows, pd.read_parquet(args.features))
        print(f"Extra features matched {matched:,} of {len(rows):,} input try checkpoint rows.")
    predictions, folds = fit_predict(rows, extra_features)
    print(md(folds))
    print()
    print(md(summary(predictions).round(3)))


if __name__ == "__main__":
    main()
