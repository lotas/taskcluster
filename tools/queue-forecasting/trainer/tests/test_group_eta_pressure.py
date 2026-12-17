import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest

from scripts.group_eta_pressure import (
    checkpoint_pressure,
    checkpoint_times,
    read_m4_runs,
    run_cache_paths,
)


def fixture_runs():
    columns = [
        "task_group_id", "task_id", "task_queue_id", "created",
        "run_id", "pending", "started", "resolved", "priority_at_pending",
    ]
    rows = [
        ("own", "retry", "osx-1500-m4", 100, 0, 100, 200, 300, "high"),
        ("own", "retry", "osx-1500-m4", 100, 1, 1000, 1500, 1700, "low"),
        ("other", "cancel", "osx-1500-m4", 100, 0, 150, None, 1000, None),
        ("other", "old", "osx-1500-m4", 100, 0, 250, None, None, "high"),
        ("other", "started", "osx-1500-m4", 100, 0, 700, 1000, 1200, "low"),
        ("other", "future", "osx-1500-m4", 1100, 0, 1100, 1200, 1300, "high"),
    ]
    return pd.DataFrame(rows, columns=columns)


def test_pressure_as_of_with_retries_and_window_edges():
    runs = fixture_runs()
    runs["priority_at_pending"] = runs.priority_at_pending.astype("category")
    checkpoints = pd.DataFrame({"gid": [1, 1], "c_min": [15, 30],
                                "task_group_id": ["own", "own"], "tau": [1000.0, 1500.0]})
    result = checkpoint_pressure(checkpoints, [(0, runs)], with_priority=True)
    early = result.iloc[0]
    assert early.m4_pressure_pending_count == 2
    assert early.m4_pressure_group_pending_count == early.m4_pressure_other_pending_count == 1
    assert early.m4_pressure_group_pending_low_count == early.m4_pressure_other_pending_high_count == 1
    assert early.m4_pressure_pending_unknown_count == 0
    assert early.m4_pressure_group_pending_share == 0.5
    assert early.m4_pressure_oldest_pending_age_s == 750
    assert early.m4_pressure_arrivals_5m_count == early.m4_pressure_starts_5m_count == 1
    assert early.m4_pressure_starts_30m_count == 2
    assert early.m4_pressure_drain_5m_s == 600
    assert np.isnan(early.m4_pressure_group_drain_5m_s)
    assert result.iloc[1].m4_pressure_group_pending_count == 0
    assert result.iloc[1].m4_pressure_group_drain_5m_s == 0

    # Erase all runs and event observations outside the prefix to test causality.
    prefix = runs[runs.created <= 1000].copy()
    for name in ["pending", "started", "resolved"]:
        prefix[name] = prefix[name].where(prefix[name].le(1000))
    prefix_result = checkpoint_pressure(checkpoints.iloc[:1], [(0, prefix)], with_priority=True)
    pd.testing.assert_frame_equal(result.iloc[:1], prefix_result)


def test_pressure_combines_creation_day_partitions_and_supersedes_old_attempt():
    runs = fixture_runs()
    old = runs.loc[runs.task_id == "retry"].copy()
    old.loc[old.run_id == 0, ["started", "resolved"]] = None
    fresh = runs.loc[runs.task_id == "old"].assign(created=200)
    checkpoints = pd.DataFrame({"gid": [1], "c_min": [15], "task_group_id": ["own"], "tau": [1000.]})
    result = checkpoint_pressure(checkpoints, [(0, old), (200, fresh)]).iloc[0]
    assert result.m4_pressure_pending_count == 2
    assert result.m4_pressure_group_pending_count == 1
    assert result.m4_pressure_oldest_pending_age_s == 750
    assert result.m4_pressure_no_dispatch_30m
    assert np.isnan(result.m4_pressure_last_start_age_s)
    assert "m4_pressure_pending_high_count" not in result.index


def test_cache_readers_use_benchmark_keys_and_filter_m4(tmp_path):
    tasks_dir = tmp_path / "tasks"
    runs_dir = tmp_path / "runs"
    tasks_dir.mkdir()
    runs_dir.mkdir()
    day = pd.Timestamp("2026-11-24")
    group_start = day.timestamp() + 100
    tasks = pd.DataFrame({
        "task_group_id": pd.Categorical(["other", "own"], categories=["own", "other"]),
        "created": [group_start + 5, group_start],
    })
    for i in (0, 1):
        tasks.to_parquet(tasks_dir / f"{(day + pd.Timedelta(days=i)).date()}.parquet")
    predictions = tmp_path / "predictions.parquet"
    pd.DataFrame({
        "gid": [0, 1, 0], "c_min": [15, 15, 15], "day": [day.date()] * 3, "e": [1800] * 3,
        "estimator": ["B2q*f1-b1", "B2q*f1-b1", "other"],
        "repo_family": ["try", "autoland", "try"],
    }).to_parquet(predictions)
    checkpoints = checkpoint_times(tmp_path, predictions)
    assert list(checkpoints.task_group_id) == ["own"]
    assert list(checkpoints.tau) == [group_start + 1800]

    runs = fixture_runs()
    runs.loc[1, "task_queue_id"] = "linux"
    runs["task_queue_id"] = runs.task_queue_id.astype("category")
    path = runs_dir / f"{day.date()}.parquet"
    runs.to_parquet(path)
    with pq.ParquetFile(path) as parquet:
        result = read_m4_runs(parquet, True)
    assert len(result) == len(runs) - 1
    prior = runs_dir / "2026-11-23.parquet"
    runs.iloc[:0].to_parquet(prior)
    assert run_cache_paths(tmp_path, checkpoints) == [prior, path]
    checkpoints["tau"] += 86400
    with pytest.raises(ValueError, match="missing run cache partition"):
        run_cache_paths(tmp_path, checkpoints)
