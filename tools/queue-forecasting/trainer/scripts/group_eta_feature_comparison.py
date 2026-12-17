"""Paired remaining-time feature trials on the Dec 2026 development and follow-up windows."""
import argparse
from pathlib import Path

import pandas as pd

from scripts.group_eta_meta import BASELINE, RESIDUAL, fit_predict, join_features, load_predictions, summary


def blocks(rows):
    state = [c for prefix in ("state_", "m4_") for c in rows if c.startswith(prefix) and not c.startswith("m4_pressure_")]
    fan_in = [c for c in rows if c.startswith("dep_")]
    priority = ["capacity_" + c for c in (
        "pending_very_low", "pending_higher", "starts_very_low_30m", "starts_higher_30m",
        "drain_very_low_30m_s", "drain_higher_30m_s", "starts_very_low_5m", "starts_very_low_120m")]
    worker = ["capacity_" + c for c in (
        "existing_capacity", "running_workers", "claimed_tasks", "sample_missing",
        "pending_per_existing_capacity", "claimed_tasks_per_existing_capacity")]
    if not state or not fan_in:
        raise ValueError("Missing state or fan-in features")
    return state, fan_in, priority, worker


def compare(rows):
    state, fan_in, priority, worker = blocks(rows)
    frames = []
    for label, extra in [("state", []), ("dependencies", fan_in), ("priority", priority),
                         ("workers", worker), ("combined", fan_in + priority + worker)]:
        pred, _ = fit_predict(rows, state + extra, estimators=(RESIDUAL,))
        if not frames:
            frames.append(pred[pred.estimator == BASELINE])
        frames.append(pred[pred.estimator == RESIDUAL].assign(estimator=label))
    scored = pd.concat(frames, ignore_index=True)
    early = scored.day < pd.Timestamp("2026-12-06")
    high = scored.m4_pressure_other_pending_count >= 2235
    for name, mask in (("development", early), ("high", early & high),
                       ("normal", early & ~high), ("follow-up", ~early)):
        yield summary(scored[mask]).assign(period=name)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("predictions", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("features", type=Path, nargs="+")
    args = p.parse_args()
    rows = load_predictions(args.predictions)
    for path in args.features:
        data = pd.read_parquet(path)
        if "m4_pressure_other_pending_count" in data:
            data = data[["gid", "c_min", "m4_pressure_other_pending_count"]]
        rows, _, n = join_features(rows, data)
        if n != len(rows):
            raise ValueError(f"Incomplete checkpoint coverage in {path}")
    result = pd.concat(compare(rows), ignore_index=True)
    result.to_csv(args.output, index=False)
    print(result[result.c_min == "all"].round(3).to_string(index=False))


if __name__ == "__main__":
    main()
