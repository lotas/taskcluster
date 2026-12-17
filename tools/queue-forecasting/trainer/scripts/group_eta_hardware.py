"""Compare median routing and throughput-based M4 remaining-time estimates."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_ablate import protect_m4
from scripts.group_eta_feature_comparison import blocks
from scripts.group_eta_meta import BASELINE, KEY, RESIDUAL, fit_predict, join_features, load_predictions, summary


def forecasts(rows):
    state, fan, priority, worker = blocks(rows)
    short, _ = fit_predict(rows, state, estimators=(RESIDUAL,))
    full, _ = fit_predict(rows, state + fan + priority + worker, estimators=(RESIDUAL,))
    ref = short[short.estimator == BASELINE]
    fallback = protect_m4(short[short.estimator == RESIDUAL], ref)
    full = full[full.estimator == RESIDUAL]
    out = ref.copy()
    for frame, name in [(fallback, "protected"), (full, "combined")]:
        aligned = frame.set_index(KEY).reindex(pd.MultiIndex.from_frame(ref[KEY]))
        if aligned[["p50", "p90"]].isna().any().any():
            raise ValueError("Incomplete model predictions")
        for col in ("p50", "p90"):
            out[name + "_" + col] = aligned[col].to_numpy()
    return out


def variants(rows):
    high = rows.m4_pressure_other_pending_count >= 2235
    routed = rows.combined_p50.where(~high, rows.protected_p50)
    old_tail = rows.combined_p90.where(~high, rows.protected_p90)
    yield BASELINE, rows.p50, rows.p90
    yield "routed", routed, old_tail
    yield "median-only", routed, rows.p90
    # A hardware proxy: compare pending demand against claims, then 30-min throughput.
    claims = rows.capacity_claimed_tasks
    pending = rows.capacity_pending_very_low
    by_claims = pending >= 10 * claims
    by_rate = pending >= 4 * rows.capacity_starts_very_low_30m
    for label, mask in [("claims", by_claims & claims.gt(0)), ("throughput", by_rate & pending.gt(0))]:
        yield label, rows.combined_p50.where(~mask, rows.protected_p50), rows.p90
    for window in (30, 120):
        starts = rows[f"capacity_starts_very_low_{window}m"]
        # Assume one observed dispatch when the recent service rate is zero.
        # Cap the heuristic to one day from graph creation.
        for label, demand in [("backlog", pending), ("position", rows.get("ahead_same"))]:
            if demand is None:
                continue
            active = rows.m4_pending_count.gt(0) & demand.gt(0)
            wait = demand * window * 60 / starts.clip(lower=1)
            bound = (rows.e + wait).clip(upper=86400)
            tail = rows.p90.where(~active, np.maximum(rows.p90, bound))
            yield f"{label}-{window}", routed, tail
            if window == 120:
                yield f"{label}-high", routed, tail.where(high, rows.p90)
                yield f"{label}-claims", routed, tail.where(by_claims & claims.gt(0), rows.p90)


def evaluate(rows):
    parts = []
    for label, median, tail in variants(rows):
        part = rows[KEY + ["e", "span", "m4_pressure_other_pending_count"]].copy()
        part["p50"] = median
        part["p90"] = np.maximum(median, tail)
        if part[["p50", "p90"]].isna().any().any():
            raise ValueError(f"Missing predictions for {label}")
        parts.append(part.assign(estimator=label))
    scores = pd.concat(parts, ignore_index=True)
    dev = scores.day < pd.Timestamp("2026-12-06")
    heavy = scores.m4_pressure_other_pending_count.ge(2235)
    for name, mask in [("development", dev), ("high", dev & heavy),
                       ("normal", dev & ~heavy), ("follow-up", ~dev)]:
        if mask.any():
            yield summary(scores[mask]).assign(period=name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--saved", type=Path, required=True)
    parser.add_argument("--predictions", type=Path)
    parser.add_argument("--features", type=Path, nargs="+")
    parser.add_argument("--ahead", type=Path)
    args = parser.parse_args()
    if args.predictions:
        rows = load_predictions(args.predictions)
        for path in args.features:
            data = pd.read_parquet(path)
            if "m4_pressure_other_pending_count" in data:
                data = data[["gid", "c_min", "m4_pressure_other_pending_count"]]
            rows, _, n = join_features(rows, data)
            if n != len(rows):
                raise ValueError("Missing features")
        pred = forecasts(rows)
        pred.to_parquet(args.saved, index=False)
    else:
        pred = pd.read_parquet(args.saved)
    if args.ahead:
        pred, _, n = join_features(pred, pd.read_parquet(args.ahead))
        if n != len(pred):
            raise ValueError("Missing queue positions")
    result = pd.concat(evaluate(pred), ignore_index=True)
    result.to_csv(args.output, index=False)
    print(result[(result.c_min == "all") & result.period.isin(["development", "follow-up"])].round(3).to_string(index=False))


if __name__ == "__main__":
    main()
