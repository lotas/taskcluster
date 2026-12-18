import numpy as np
import pandas as pd

from scripts.group_eta_hour import differences
from scripts.group_eta_remaining_wait import pending_at
from scripts.group_eta_wait_effect import predict


def test_only_asof_pending_predictions_from_original_graph():
    runs = pd.DataFrame(dict(task_group_id="a", task_id=list("abcdef"), run_id=0,
                             created=[0, 101, 0, 0, 0, 0], pending=[500, 500, 500, 500, 500, 1001],
                             wait_p50_s=100, wait_p90_s=800, predicted_at=[500, 500, 500, 500, 1001, 500],
                             started=[1001, 1100, 1000, np.nan, 1100, 1100],
                             resolved=[1100, 1200, 1200, 1000, 1200, 1200]))
    checkpoints = pd.DataFrame([dict(task_group_id="a", gid=1, c_min=15, tau=1000)])
    result = pending_at(runs, checkpoints)
    assert result.task_id.tolist() == ["a"]
    assert result.age.item() == 500
    assert result.conditional90.item() >= result.conditional50.item() > 0


def test_rate_uses_only_past_starts_and_scores_censored_tasks():
    days = pd.date_range("2026-10-01", periods=6)
    frame = pd.DataFrame(dict(day=days, gid=range(6), c_min=15, remaining=100., started=1.,
                              rank=2, age=100., conditional50=400., conditional90=900.))
    frame.loc[5, ["remaining", "started"]] = np.nan
    frame.loc[3:4, "remaining"] = 10000.
    late = frame.iloc[[0]].assign(remaining=5000., started=days[-1].timestamp())
    scores = predict(pd.concat([frame, frame, late, late, frame] * 60, ignore_index=True))
    assert scores.gid.unique().tolist() == [5]
    assert scores.remaining.isna().all()
    assert scores.loc[scores.estimator.eq("geometric"), "p50"].eq(200).all()


def test_paired_hit_counts():
    base = pd.Series([True, True, False, False])
    new = pd.Series([True, False, True, True])
    result = differences(base, new)
    assert (result["gained"], result["lost"], result["delta"]) == (2, 1, .25)
