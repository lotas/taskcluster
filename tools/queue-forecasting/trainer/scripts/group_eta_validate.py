"""Validate frozen hybrid, check replay parity and score paired oracle experiments."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_ablate import protect_m4
from scripts.group_eta_meta import (
    BASELINE, KEY, RESIDUAL, fit_predict, join_features, load_predictions, summary,
)


def prepare(reference, replay, output, cutoff):
    old = load_predictions(reference)
    replay = pd.read_parquet(replay)
    replay["day"] = pd.to_datetime(replay.day)
    base = replay[replay.estimator == BASELINE]
    matched = old[old.day.isin(base.day)].merge(base, on=KEY, how="outer", indicator=True,
                                               suffixes=("_saved", ""), validate="one_to_one")
    overlap = matched[matched.day < cutoff]
    if overlap.empty or not overlap._merge.eq("both").all():
        raise ValueError("Replay must include a complete development control day")
    for col in ("span", "e", "p50", "p90", "n_known"):
        np.testing.assert_allclose(overlap[col], overlap[col + "_saved"], atol=1e-5, rtol=0)
    print(f"Exact checkpoint parity within 10 microseconds on {len(overlap)} control rows")
    fresh = base[base.day >= cutoff]
    if old.day.max() >= cutoff or fresh.empty:
        raise ValueError("Overlapping or empty evaluation period")
    rows = pd.concat([old, fresh[old.columns]], ignore_index=True)
    rows.assign(repo_family="try", estimator=BASELINE).to_parquet(output, index=False)
    if replay.duplicated(KEY + ["estimator"]).any() or not replay.groupby(KEY).size().eq(5).all():
        raise ValueError("Unpaired oracle rows")
    for day, part in replay.groupby("day"):
        scores = summary(part)
        print(day.date(), scores[scores.c_min == "all"].round(3).to_string(index=False))
    summary(replay).to_csv(output.with_suffix(".oracle.csv"), index=False)
    for state, part in replay.groupby("last_finisher_state", dropna=False):
        summary(part).to_csv(output.with_suffix(f".oracle-{state}.csv"), index=False)


def validate(path, active, cutoff, pressure=None):
    rows, columns, n = join_features(load_predictions(path), pd.read_parquet(active))
    if n != len(rows):
        raise ValueError("Missing active features")
    cols = [c for prefix in ("state_", "m4_") for c in columns if c.startswith(prefix)]
    pred, _ = fit_predict(rows, cols)
    ref = pred[pred.estimator == BASELINE]
    model = pred[pred.estimator == RESIDUAL]
    protected = protect_m4(model, ref)
    frames = [ref, protected]
    if pressure:
        rows, extra, n = join_features(rows, pd.read_parquet(pressure))
        if n != len(rows):
            raise ValueError("Missing pressure features")
        p, _ = fit_predict(rows, cols + extra)
        frames.extend([model, p[p.estimator == RESIDUAL].assign(estimator="residual+pressure")])
    scored = pd.concat(frames, ignore_index=True)
    results = []
    for label, group in [("development", scored[scored.day < cutoff]),
                         ("fresh", scored[scored.day >= cutoff])]:
        result = summary(group)
        print(label, result[result.c_min == "all"].round(3).to_string(index=False))
        results.append(result.assign(period=label))
    for day, part in scored[scored.day >= cutoff].groupby("day"):
        results.append(summary(part).assign(period=str(day.date())))
    if pressure:
        depth = "m4_pressure_other_pending_count"
        threshold = rows.loc[rows.day < cutoff, depth].quantile(.75)
        print("Development upper quartile external depth", threshold)
        for label, subset in [("high", rows[depth] > threshold), ("normal", rows[depth] <= threshold)]:
            for period, when in [("fresh", scored.day >= cutoff), ("development", scored.day < cutoff)]:
                part = scored[when].merge(rows.loc[subset, KEY], on=KEY, validate="many_to_one")
                if not part.empty:
                    results.append(summary(part).assign(period=period + "-" + label))
    pd.concat(results).to_csv(path.with_suffix(".scores.csv"), index=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--active", type=Path)
    parser.add_argument("--pressure", type=Path)
    parser.add_argument("--cutoff", default="2026-12-06", type=pd.Timestamp)
    args = parser.parse_args()
    if args.replay:
        prepare(args.reference, args.replay, args.path, args.cutoff)
    if args.active:
        validate(args.path, args.active, args.cutoff, args.pressure)
