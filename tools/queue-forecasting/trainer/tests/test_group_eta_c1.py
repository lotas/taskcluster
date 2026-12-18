import json

import numpy as np
import pandas as pd
import pytest

from scripts.group_eta_c1 import GRID, matrix
from scripts.group_eta_c1_shadow import assemble, records
from scripts.group_eta_capacity import WORKER_COLUMNS
from scripts.group_eta_challengers import feature_groups
from scripts.group_eta_meta import FEATURES


def sample():
    due = pd.DataFrame(dict(task_group_id=["a"], n_known=1, baseline_version="b", baseline_at=5000,
                            p50=6000., p90=7200., t0=1000., t_pred=1200., c_min=60))
    tasks = pd.DataFrame(dict(task_group_id=["a"], task_id="t", n_runs=1, n_unresolved=1,
                              first_pending=1400., last_resolved=None, last_reason=None,
                              dependency_count=0, requires="all-completed", dependencies=[[]], created=1100.))
    runs = pd.DataFrame(dict(task_group_id=["a"], task_id="t", created=1100., run_id=0,
                             reason_resolved=None, pending=1400., started=None, resolved=None, predicted_at=4801.,
                             wait_p50_s=20., wait_p90_s=40., run_p50_s=600., run_p90_s=1200.,
                             task_queue_id="osx-1500-m4"))
    queue = pd.DataFrame(dict(task_queue_id=["osx-1500-m4"], pending_at=pd.to_datetime([1400], unit="s", utc=True),
                              started_at=None, resolved_at=None, priority_at_pending="very-low"))
    return due, tasks, runs, queue, pd.DataFrame(columns=WORKER_COLUMNS)


def test_live_features_and_guard():
    rows = assemble(*sample())
    assert rows.contest_scored_count.item() == 0
    assert rows.capacity_sample_missing.item() == 1
    assert rows.m4_pending_count.item() == 1
    names = FEATURES + dict(feature_groups(rows))["together"]

    class Model:
        def feature_name(self):
            return names + ["deadline"]

        def predict(self, x, num_threads):
            return np.linspace(0, 1, len(GRID))

    base = records(Model(), rows, "test")[0]
    assert base[-1] == base[-2]
    assert json.loads(base[7])["capacity_claimed_tasks"] is None
    rows["capacity_claimed_tasks"] = 2
    rows["capacity_pending_very_low"] = 20
    result = records(Model(), rows, "test")[0]
    assert result[-1] > result[-2] >= result[-3]
    assert result[-3] == base[-3]
    assert set(json.loads(result[7])) == set(names)


def test_reject_incomplete_graph():
    due, *other = sample()
    with pytest.raises(ValueError, match="n_known"):
        assemble(due.assign(n_known=2), *other)


def test_invalid_input():
    with pytest.raises(ValueError, match="Infinite"):
        matrix(pd.DataFrame(dict(p50=[np.inf], p90=[100], e=[0])), ["log_r50"])


def test_future_attempt_only_changes_outcomes():
    from scripts.group_eta_outcomes import outcomes

    due, _, runs, *_ = sample()
    due = due.assign(gid=1, tau=4800., e=3800., span=6000.)
    first = runs.assign(blocked_from=np.nan, started=5000., resolved=5500.)
    later = first.assign(run_id=1, pending=5600., started=6700., resolved=7000.)
    data = pd.concat([first, later], ignore_index=True)
    result = outcomes(data, due).iloc[0]
    assert result.last_state == "pending"
    assert result.dispatch_15 == 1
    assert result.ready_n == 0
    assert result.last_m4
    future = outcomes(later, due).iloc[0]
    assert future.last_state == "unscheduled"
    assert future.ready_m4_15 == 1
    assert future.dispatch_n == 0


def test_backlog_predictions_ignore_future_measurements():
    from scripts.group_eta_backlog import forecasts

    data = pd.DataFrame(dict(time=pd.date_range("2026-12-01", periods=200, freq="h", tz="UTC"),
                             period="development", pending=np.arange(200), claimed=100,
                             priority_ahead=2, starts_30=12, starts_120=15))
    first = next(forecasts(data)).iloc[0]
    data.loc[data.time > first.time, "pending"] = 0
    other = next(forecasts(data)).iloc[0]
    assert first.actual != other.actual
    assert first.prediction == other.prediction
    assert first.predicted_change_model == other.predicted_change_model


def test_backlog_asof_never_takes_actual_or_future():
    from scripts.group_eta_backlog_effect import attach

    checkpoints = pd.DataFrame(dict(gid=[1, 2, 3], c_min=15, tau=[901., 900., 2800.]))
    f = pd.DataFrame(dict(time=pd.to_datetime([900, 1800], unit="s", utc=True),
                          pending=[10, 20], actual=[1500, 1400], minutes=15,
                          predicted_change_model=[9, 30]))
    out = attach(checkpoints, f).set_index("gid")
    assert out.loc[1, "progress_backlog_delta_15"] == -1
    assert out.loc[2, "progress_backlog_delta_15"] == -1
    assert pd.isna(out.loc[3, "progress_backlog_delta_15"])
    assert "actual" not in out


def test_later_retry_cannot_hide_blocked_dependency():
    due, tasks, runs, queue, workers = sample()
    due["n_known"] = 2
    child = tasks.assign(task_id="child", dependencies=[["t"]], dependency_count=1)
    tasks = pd.concat([tasks, child], ignore_index=True)
    failed = runs.assign(started=1450., resolved=1550., reason_resolved="failed")
    future = runs.assign(run_id=1, pending=6000., started=6100., resolved=7000.,
                         reason_resolved="completed")
    waiting = runs.assign(task_id="child", pending=None, run_id=None)
    rows = pd.concat([failed, future, waiting], ignore_index=True)
    before = assemble(due, tasks, rows, queue, workers)
    assert before.state_unscheduled_count.item() == 0
    assert before.state_resolved_count.item() == 1
    after = assemble(due.assign(c_min=120), tasks, rows, queue, workers)
    assert after.state_unscheduled_count.item() == 1


def test_model_roundtrip_and_live_matrix(tmp_path):
    import lightgbm as lgb

    from scripts.group_eta_c1 import fit, score, version

    due, tasks, runs, queue, workers = sample()
    row = assemble(due, tasks, runs.assign(predicted_at=1410.), queue, workers)
    assert row.contest_scored_count.item() == 1
    rows = pd.concat([row] * 50, ignore_index=True).assign(span=8000.)
    model = fit(rows, pd.Timestamp("1970-01-10"))
    path = tmp_path / "model.txt"
    model.save_model(str(path))
    stored = lgb.Booster(model_file=str(path))
    pd.testing.assert_frame_equal(score(model, row)[0], score(stored, row)[0])
    batch = records(stored, row, version(path))
    assert len(batch) == 1
    assert len(json.loads(batch[0][7])) == 66


def test_changed_graph_does_not_suppress_other_groups():
    from scripts.group_eta_c1_shadow import matching_graphs

    due, tasks, *_ = sample()
    batch = pd.concat([due, due.assign(c_min=120), due.assign(task_group_id="b")], ignore_index=True)
    graph = pd.concat([tasks, tasks.assign(task_id="later", created=1201.),
                       tasks.assign(task_id="before", created=999.)], ignore_index=True)
    matched, known = matching_graphs(batch, graph)
    assert matched.c_min.tolist() == [60, 120]
    assert known.task_id.tolist() == ["t"]
    none, _ = matching_graphs(batch, graph.assign(created=1100.))
    assert none.empty
