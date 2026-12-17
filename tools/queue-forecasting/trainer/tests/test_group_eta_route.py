import pandas as pd
import pytest

from scripts.group_eta_route import BASELINE, HYBRID, routed_scores


def test_routing_weights_by_checkpoint_count_and_rejects_changed_reference():
    def row(period, estimator, n, mae):
        return dict(c_min="all", estimator=estimator, period=period, n=n, mae_min=mae,
                    w2x=.6, cov90=.9, pinball90_min=20.)

    previous = pd.DataFrame([row("development-high", BASELINE, 1, 20.),
                             row("development-normal", BASELINE, 3, 40.),
                             row("development", BASELINE, 4, 35.),
                             row("development", HYBRID, 4, 30.),
                             row("development-high", HYBRID, 1, 10.)])
    trials = pd.DataFrame([row("high", BASELINE, 1, 20.), row("normal", BASELINE, 3, 40.),
                           row("normal", "combined", 3, 30.)])
    assert routed_scores(previous, trials).iloc[-1].mae_min == 25
    trials.loc[0, "n"] = 2
    with pytest.raises(AssertionError):
        routed_scores(previous, trials)
