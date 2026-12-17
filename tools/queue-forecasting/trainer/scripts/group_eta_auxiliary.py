"""Past-only diagnostics for readiness, dispatch and last-finisher signals."""
import argparse
from pathlib import Path

import lightgbm as lgb
import pandas as pd

from scripts.group_eta_c1 import matrix
from scripts.group_eta_challengers import feature_groups, inputs
from scripts.group_eta_meta import FEATURES, KEY, walk_forward


def targets(y):
    for name in ("ready", "dispatch", "ready_m4", "dispatch_m4"):
        yield name, y[name + "_30"].div(y[name + "_n"].replace(0, float("nan")))
    yield "last_m4", y.last_m4.astype(float)
    yield "last_unscheduled", y.last_state.eq("unscheduled").astype(float).where(y.last_state.notna())


def evaluate(rows, labels):
    x = matrix(rows, FEATURES + dict(feature_groups(rows))["together"])
    aligned = rows[KEY].merge(labels, on=KEY, validate="one_to_one", how="left")
    if aligned.ready_n.isna().any():
        raise ValueError("Missing outcomes")
    for name, target in targets(aligned):
        for day, train, test in walk_forward(rows):
            train &= target.notna()
            test &= target.notna()
            if not test.any() or train.sum() < 100:
                continue
            base = target[train].groupby(rows.loc[train, "c_min"]).mean()
            reference = rows.loc[test, "c_min"].map(base).fillna(target[train].mean())
            model = lgb.LGBMRegressor(objective="regression", num_leaves=12, n_estimators=50,
                                      min_child_samples=40, learning_rate=.08, n_jobs=1,
                                      random_state=17, verbosity=-1)
            model.fit(x[train], target[train])
            pred = model.predict(x[test]).clip(0, 1)
            yield rows.loc[test, KEY].assign(target=name, actual=target[test], prior=reference, prediction=pred)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("features", type=Path, nargs="+")
    args = parser.parse_args()
    frame = inputs(args.predictions, args.features)
    report = pd.concat(evaluate(frame, pd.read_parquet(args.labels)), ignore_index=True)
    report.to_parquet(args.output, index=False)
    print(report.assign(prior_error=(report.prior-report.actual)**2,
                        model_error=(report.prediction-report.actual)**2,
                        quiet=report.day.ge("2026-12-06")).groupby(["quiet", "target"]).agg(
        n=("actual", "size"), rate=("actual", "mean"), prior=("prior_error", "mean"),
        model=("model_error", "mean")).round(4))
