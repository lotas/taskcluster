"""Causal revision dampening for median group finish time, evaluated on saved folds."""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_hardware import BASELINE, KEY, variants
from scripts.group_eta_meta import summary
from scripts.group_eta_robustness import CANDIDATE


def smooth(rows, median, weight, stable_only=False):
    """Mix finish timestamps, only when the previous finish is still in the future."""
    if not 0 <= weight <= 1:
        raise ValueError("Invalid previous forecast weight")
    result = median.to_numpy(copy=True, dtype=float)
    prev = np.full(len(rows), -1, dtype=int)
    slots = rows.groupby(["day", "gid"], sort=False).ngroup().to_numpy()
    history = np.full(slots.max() + 1, -1, dtype=int)
    state = rows[["m4_pending_count", "m4_unscheduled_count", "state_pending_count",
                  "state_running_count", "state_unscheduled_count"]].gt(0).to_numpy()
    elapsed = rows.e.to_numpy()
    for checkpoint in sorted(rows.c_min.unique()):
        idx = np.flatnonzero(rows.c_min.to_numpy() == checkpoint)
        prev[idx] = history[slots[idx]]
        history[slots[idx]] = idx
        now = idx[prev[idx] >= 0]
        if stable_only:
            now = now[np.all(state[prev[now]] == state[now], axis=1)]
        valid = now[result[prev[now]] > elapsed[now]]
        result[valid] += weight * (result[prev[valid]] - result[valid])
    return pd.Series(result, index=rows.index)


def compare(rows):
    if rows.duplicated(KEY).any():
        raise ValueError("Duplicate checkpoints")
    rows = rows.sort_values(KEY).reset_index(drop=True)
    _, median, tail = next(v for v in variants(rows) if v[0] == CANDIDATE)
    models = [(BASELINE, rows.p50, rows.p90), (CANDIDATE, median, tail)]
    for weight in (.25, .5):
        for stable in (False, True):
            name = ("stable" if stable else "all") + f"-{int(weight * 100)}"
            models.append((name, smooth(rows, median, weight, stable), tail))
    frames = []
    for label, estimate, bound in models:
        frame = rows[KEY + ["span", "e"]].assign(
            estimator=label, p50=estimate, p90=np.maximum(estimate, bound))
        delta = estimate.groupby([rows.day, rows.gid]).diff().abs().dropna() / 60
        frames.append(summary(frame).assign(revision_n=len(delta), revision_med=delta.median(),
                                            revision_p90=delta.quantile(.9),
                                            revision_gt30=(delta > 30).mean()))
    return pd.concat(frames, ignore_index=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    metrics = compare(pd.read_parquet(args.input))
    metrics.to_csv(args.output, index=False)
    print(metrics[metrics.c_min == "all"].round(3).to_string(index=False))
