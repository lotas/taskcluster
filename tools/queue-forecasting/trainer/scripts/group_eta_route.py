"""Post-hoc routing check using disjoint, identically partitioned scorecards.

Pick combined features below 2,235 pending external M4 runs, hybrid otherwise.
This is exploratory. The threshold was chosen after looking at development data.
"""
import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.group_eta_meta import BASELINE

METRICS = ["w2x", "cov90", "mae_min", "pinball90_min"]
HYBRID = "B3-residual-hybrid-protect-m4"


def routed_scores(previous, trials):
    def score(frame, period, estimator):
        part = frame[(frame.period == period) & (frame.estimator == estimator)]
        if part.empty or part.c_min.duplicated().any():
            raise ValueError(f"Missing or duplicate scores for {period} {estimator}")
        return part.set_index("c_min")[["n", *METRICS]].sort_index()

    for label in ("high", "normal"):
        old = score(previous, "development-" + label, BASELINE)
        new = score(trials, label, BASELINE)
        pd.testing.assert_frame_equal(old, new)
    high = score(previous, "development-high", HYBRID)
    low = score(trials, "normal", "combined")
    n = high.n + low.n
    baseline = score(previous, "development", BASELINE)
    pd.testing.assert_series_equal(n, baseline.n)
    if not (n > 0).all():
        raise ValueError("Empty evaluation slice")
    weighted = high[METRICS].mul(high.n, axis=0) + low[METRICS].mul(low.n, axis=0)
    routed = weighted.div(n, axis=0).assign(n=n)
    if not np.isfinite(routed.to_numpy()).all():
        raise ValueError("Unpaired scorecards")
    return pd.concat([baseline.assign(estimator=BASELINE),
                      score(previous, "development", HYBRID).assign(estimator="hybrid"),
                      routed.assign(estimator="routed")]).reset_index()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("previous", "trials", "output"):
        parser.add_argument(key, type=Path)
    args = parser.parse_args()
    scores = routed_scores(pd.read_csv(args.previous), pd.read_csv(args.trials))
    scores.to_csv(args.output, index=False)
    print(scores[scores.estimator == "routed"].round(3).to_string(index=False))
