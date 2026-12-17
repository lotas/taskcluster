"""Single-block median corrections with the frozen hardware fallback and upper bound."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_feature_comparison import blocks
from scripts.group_eta_hardware import variants
from scripts.group_eta_meta import BASELINE, KEY, RESIDUAL, fit_predict, join_features, load_predictions, summary
from scripts.group_eta_robustness import CANDIDATE
from scripts.group_eta_stability import smooth


def inputs(predictions, paths):
    rows = load_predictions(predictions)
    for path in paths:
        data = pd.read_parquet(path)
        if "m4_pressure_other_pending_count" in data:
            data = data[["gid", "c_min", "m4_pressure_other_pending_count"]]
        rows, _, matched = join_features(rows, data)
        if matched != len(rows):
            raise ValueError(f"Missing rows in {path}")
    return rows


def score(rows, prior, tail, label, median):
    x = rows[KEY + ["e", "span", "m4_pressure_other_pending_count"]].copy()
    x["p50"] = median
    x["p90"] = np.maximum(median, tail)
    x["estimator"] = label
    if x[["p50", "p90"]].isna().any().any() or len(x) != len(prior):
        raise ValueError(f"Unpaired {label}")
    return x


def feature_groups(rows):
    state, fan, priority, worker = blocks(rows)
    fixed = state + fan + priority + worker
    feature = {key: [c for c in rows.columns if c.startswith(key + "_")]
               for key in ("contest", "observed", "progress")}
    if not all(feature.values()):
        raise ValueError("Missing feature block")
    for name, cols in feature.items():
        yield name, fixed + cols
    yield "together", fixed + sum(feature.values(), [])


def aligned(frame, ref):
    ordered = frame.set_index(KEY).reindex(pd.MultiIndex.from_frame(ref[KEY])).reset_index()
    for field in ["e", "span", "n_known", "p50", "p90"]:
        if not np.allclose(ordered[field], ref[field], atol=1e-6, rtol=0):
            raise ValueError(f"Baseline mismatch in {field}")
    return ordered


def trials(rows, saved):
    saved = saved.sort_values(KEY, ignore_index=True)
    _, previous, tail = next(v for v in variants(saved) if v[0] == CANDIDATE)
    yield score(saved, saved, saved.p90, BASELINE, saved.p50)
    yield score(saved, saved, tail, CANDIDATE, previous)
    high = saved.m4_pressure_other_pending_count.ge(2235)
    for label, features in feature_groups(rows):
        pred, _ = fit_predict(rows, features, estimators=(RESIDUAL,))
        aligned(pred[pred.estimator == BASELINE], saved)
        new = pred[pred.estimator == RESIDUAL].sort_values(KEY, ignore_index=True)
        p50 = new.p50.where(~high, saved.protected_p50)
        yield score(saved, new, tail, label, p50)
        if label == "together":
            yield score(saved, new, tail, "together-stable", smooth(saved, p50, .5, True))
            yield score(saved, new, tail, "together-no-fallback", new.p50)
        print(f"Scored {label} on {len(saved)} rows", flush=True)


def reports(scores):
    heavy = scores.m4_pressure_other_pending_count.ge(2235)
    for period, mask in [("all", scores.c_min.notna()), ("high", heavy), ("normal", ~heavy),
                         ("development", scores.day.between("2026-11-27", "2026-12-05")),
                         ("quiet", scores.day.ge("2026-12-06"))]:
        if mask.any():
            yield summary(scores[mask]).assign(period=period)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("saved", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("features", type=Path, nargs="+")
    args = parser.parse_args()
    rows = inputs(args.predictions, args.features)
    scores = pd.concat(trials(rows, pd.read_parquet(args.saved)), ignore_index=True)
    scores.to_parquet(args.output.with_suffix(".parquet"), index=False)
    report = pd.concat(reports(scores), ignore_index=True)
    report.to_csv(args.output, index=False)
    print(report[(report.c_min == "all") & (report.period == "all")].round(3).to_string(index=False))
