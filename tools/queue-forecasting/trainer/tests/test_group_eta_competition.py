import numpy as np
import pandas as pd
import pytest

from scripts.group_eta_competition import day_features, feature_days
from scripts.group_eta_queueaware import lognormal_cond_q


def run(task, pending, started, resolved, *, run_id=0, predicted=20.0,
        wait=(20.0, 40.0), duration=(100.0, 200.0), created=0.0):
    return {
        "task_group_id": "group", "task_id": task, "run_id": run_id,
        "created": created, "pending": pending, "started": started, "resolved": resolved,
        "predicted_at": predicted, "wait_p50_s": wait[0], "wait_p90_s": wait[1],
        "run_p50_s": duration[0], "run_p90_s": duration[1], "blocked_from": np.nan,
    }


def checkpoint(n_known):
    return pd.DataFrame([{"gid": 3, "c_min": 1, "task_group_id": "group", "n_known": n_known,
                          "day": "2026-12-01", "t_pred": 40.0, "tau": 100.0}])


def test_competition_matches_served_pending_and_running_quantiles():
    runs = pd.DataFrame([
        run("pending", 60.0, 130.0, 300.0, predicted=100.0),
        run("running", 10.0, 80.0, 300.0),
        run("late prediction", 70.0, 105.0, 300.0, predicted=101.0),
        run("missing wait", 70.0, 105.0, 300.0, wait=(np.nan, 40.0)),
        run("late task", 75.0, 90.0, 300.0, created=50.0),
    ])
    row = day_features(runs, checkpoint(4)).iloc[0]
    def pending(q):
        return lognormal_cond_q(20, 40, 40, q) + lognormal_cond_q(100, 200, 0, q) - 40
    def running(q):
        return lognormal_cond_q(100, 200, 20, q) - 20
    assert row.contest_active_count == 4
    assert row.contest_scored_count == 2
    assert row.contest_lead_p50_s == pytest.approx(pending(0.5))
    assert row.contest_runner_up_p50_s == pytest.approx(running(0.5))
    assert row.contest_gap_p50_s == pytest.approx(pending(0.5) - running(0.5))
    assert row.contest_top_p90_s == pytest.approx(max(pending(0.9), running(0.9)))
    assert row.contest_near_p50_count == 1 + (running(0.5) >= 0.75 * pending(0.5))
    assert row.contest_overdue_p50_count == 1
    assert row.contest_overdue_p90_count == 0


def test_observed_progress_is_invariant_to_future_attempts_and_outcomes():
    past = run("completed", 10.0, 30.0, 80.0, duration=(25.0, 50.0), wait=(40.0, 60.0))
    missing = run("late prediction", 10.0, 30.0, 85.0, predicted=105.0)
    active = run("in flight", 10.0, 30.0, 105.0)
    before = day_features(pd.DataFrame([past, missing, active]), checkpoint(3))
    after = day_features(pd.DataFrame([
        past, missing, {**active, "resolved": 2500.0},
        run("completed", 101.0, 120.0, 200.0, run_id=1, predicted=104.0),
    ]), checkpoint(3))
    pd.testing.assert_frame_equal(before, after)
    row = after.iloc[0]
    assert row.contest_scored_count == 1
    assert np.isnan(row.contest_runner_up_p50_s)
    assert row.observed_completed_count == 2
    assert row.observed_run_median_log_ratio == pytest.approx(np.log(2))
    assert row.observed_wait_median_log_ratio == pytest.approx(-np.log(2))
    assert not row.observed_run_missing
    assert row.observed_run_missing_fraction == 0.5


def test_projected_legacy_cache_and_unscored_checkpoints(tmp_path):
    tasks_cache = tmp_path / "tasks"
    runs_cache = tmp_path / "runs"
    tasks_cache.mkdir()
    runs_cache.mkdir()
    day = pd.Timestamp("2026-12-01")
    epoch = day.timestamp()
    tasks = pd.DataFrame({"task_group_id": pd.Categorical(["group"]), "created": [epoch]})
    runs = pd.DataFrame([run("pending", epoch + 70, np.nan, np.nan, created=epoch, predicted=np.nan)])
    runs["task_group_id"] = runs.task_group_id.astype("category")
    runs = runs.drop(columns="blocked_from")
    for path, frame in ((tasks_cache, tasks), (runs_cache, runs)):
        frame.to_parquet(path / "2026-12-01.parquet")
        frame.iloc[:0].to_parquet(path / "2026-12-02.parquet")
    predictions = tmp_path / "predictions.parquet"
    pd.DataFrame([
        {"day": day, "gid": 0, "c_min": 1, "e": 100.0, "n_known": 1,
         "estimator": "B2q*f1-b1", "repo_family": "try"},
        {"day": day, "gid": 0, "c_min": 1, "e": 100.0, "n_known": 1,
         "estimator": "other", "repo_family": "try"},
    ]).to_parquet(predictions)

    result, = feature_days(tmp_path, predictions, legacy=True)
    row = result.iloc[0]
    assert len(result) == 1
    assert row.contest_active_count == 1
    assert row.contest_scored_count == 0
    assert np.isnan(row.contest_lead_p50_s)
    assert row.observed_run_missing
    assert np.isnan(row.observed_run_missing_fraction)
