import pandas as pd
import pytest

from scripts.group_eta_queue_features import active_day_features, queue_features


def test_original_graph_queue_counts():
    runs = pd.DataFrame({
        "task_id": ["a", "a", "b", "c", "d", "late"],
        "run_id": [0, 1, 0, 0, 0, 0],
        "created": [0, 0, 1, 1, 2, 3],
        "task_queue_id": ["osx-1500-m4", "osx-1500-m4", "linux", "linux", None, "linux"],
    })
    q = queue_features(runs, 2, 4)
    assert q["q_distinct"] == 2 and q["q_missing"] == 1
    assert q["q_max_share"] == 0.5 and q["q_m4"] == 1
    assert q["q_hhi"] == 5 / 16
    assert queue_features(runs, 2, 5) is None


@pytest.fixture
def active_inputs():
    runs = pd.DataFrame(
        [
            ("retry", 0, "osx-1500-m4", 0, 100, 150, 250, None),
            ("retry", 1, "osx-1500-m4", 0, 650, 750, 850, None),
            ("pending", 0, "osx-1500-m4", 0, 600, 625, 900, None),
            ("running", 0, "linux", 0, 500, 600, 1000, 525),
            ("unscheduled", None, None, 0, None, None, None, None),
            ("blocked", 0, "osx-1500-m4", 0, 850, None, None, 600),
            ("late", 0, "linux", 101, 500, 550, 575, None),
        ],
        columns=["task_id", "run_id", "task_queue_id", "created", "pending", "started", "resolved", "blocked_from"],
    ).assign(task_group_id="try-group")
    checkpoints = pd.DataFrame({"gid": [1, 1], "c_min": [0, 5], "day": ["2026-11-01"] * 2,
                                "task_group_id": ["try-group"] * 2, "t_pred": [100, 100],
                                "tau": [600, 900], "n_known": [5, 5]})
    return runs, checkpoints


def test_active_states_and_progress_are_as_of_each_checkpoint(active_inputs):
    runs, checkpoints = active_inputs
    early, later = active_day_features(runs, checkpoints).itertuples(index=False)
    assert early.state_resolved_count == early.state_running_count == early.state_pending_count == 1
    assert early.state_unscheduled_count == 1
    assert early.state_pending_fraction == 0.25
    assert early.m4_pending_count == early.m4_resolved_count == 1
    assert early.progress_last_resolution_age_s == 350
    assert early.progress_resolved_5m_count == 0
    assert early.progress_resolved_15m_count == early.progress_resolved_30m_count == 1
    assert early.progress_pending_age_max_s == early.progress_running_age_max_s == 0
    assert later.state_resolved_count == later.m4_resolved_count == later.progress_resolved_5m_count == 2
    assert later.state_pending_count == 1
    assert later.queue_resolved_max_count == 2
    assert later.queue_resolved_distinct == later.queue_resolved_max_share == later.queue_resolved_hhi == 1
    assert later.queue_unscheduled_distinct == 0


def test_active_validates_frozen_known_count_at_every_checkpoint(active_inputs):
    runs, checkpoints = active_inputs
    checkpoints.loc[1, "n_known"] = 6
    with pytest.raises(ValueError, match="2026-11-01: 1 checkpoints do not match n_known"):
        active_day_features(runs, checkpoints)
