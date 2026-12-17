import numpy as np
import pandas as pd

from scripts.group_eta_capacity import (
    RUN_COLUMNS,
    WORKER_COLUMNS,
    checkpoint_capacity,
    read_m4,
)

M4 = "gecko-t/osx-1500-m4"
M4_OTHER = "gecko-t/osx-1500-m4-other"


def dated_frame(rows, columns):
    frame = pd.DataFrame(rows, columns=columns)
    for name in set(columns) & {"pending_at", "started_at", "resolved_at", "sampled_at"}:
        frame[name] = pd.to_datetime(frame[name], unit="s", utc=True)
    return frame


def capacity(times, runs, samples, **bounds):
    checkpoints = pd.DataFrame({"gid": 1, "c_min": range(len(times)), "tau": times})
    features = checkpoint_capacity(checkpoints, runs, samples, **bounds)
    assert features[["gid", "c_min"]].equals(checkpoints[["gid", "c_min"]])
    assert all(pd.api.types.is_numeric_dtype(dtype) for dtype in features.dtypes)
    return features


def test_priority_pressure_at_checkpoint_boundaries():
    runs = dated_frame([
        [M4, 690, 700, 701, "high"],
        [M4, 700, 1_000, 1_001, "very-low"],
        [M4, 999, None, 1_000, "low"],
        [M4, 1_000, None, None, "unknown-priority"],
        [M4, 1_001, None, None, "highest"],
    ], RUN_COLUMNS)
    samples = dated_frame([], WORKER_COLUMNS)
    rows = capacity([999, 1_000, 1_001], runs, samples, run_start=0, cache_end=2_000)
    assert rows.capacity_pending.tolist() == [2, 1, 2]
    assert rows.capacity_pending_higher.tolist() == [1, 0, 1]
    assert rows.capacity_pending_very_low.tolist() == [1, 0, 0]
    assert rows.capacity_pending_unknown.tolist() == [0, 1, 1]
    assert rows.capacity_starts_higher_5m.tolist() == [1, 0, 0]
    assert rows.capacity_starts_very_low_5m.tolist() == [0, 1, 1]
    assert rows.capacity_starts_30m_missing.tolist() == [1, 1, 1]


def test_asof_capacity_freshness_and_matched_load():
    runs = dated_frame([
        [M4, 100, None, None, "very-low"],
        [M4_OTHER, 100, None, None, "high"],
    ], RUN_COLUMNS)
    samples = dated_frame([
        [M4, 100, 10, 8, 6],
        [M4, 102, 20, 12, 9],
        [M4_OTHER, 100, None, 3, 2],
        [M4_OTHER, 103, 0, 0, 0],
        ["future", 2_000, 100, 100, 100],
    ], WORKER_COLUMNS)
    rows = capacity([99, 101, 103, 1_002, 1_003, 2_000], runs, samples,
                    run_start=100, cache_end=2_000)
    assert rows.capacity_backlog_missing.tolist() == [1, 0, 0, 0, 0, 1]
    assert rows.capacity_sample_missing.tolist() == [1, 0, 0, 0, 0, 1]
    assert rows.capacity_static_queues.iloc[1] == 1
    assert rows.capacity_zero_queues.iloc[2] == 1
    assert rows.capacity_existing_capacity.iloc[1] == 10
    assert rows.capacity_running_workers.iloc[1] == 11
    assert rows.capacity_running_workers_per_existing_capacity.iloc[1] == .8
    assert rows.capacity_pending_per_existing_capacity.iloc[1] == .1
    assert rows.capacity_pending_higher_per_existing_capacity.iloc[1] == 0
    assert rows.capacity_positive_queue_share.iloc[1] == .5
    assert rows.capacity_sample_max_age_s.iloc[3] == 900
    assert rows.capacity_existing_capacity.iloc[4] == 0
    assert np.isnan(rows.capacity_pending_per_existing_capacity.iloc[4])
    assert np.isnan(rows.capacity_pending.iloc[-1])


def test_projected_read_filters_other_queues(tmp_path):
    parquet = tmp_path / "samples.parquet"
    frame = dated_frame([
        [M4, 100, 10, 8, 6],
        ["linux", 100, 20, 12, 9],
        [None, 100, 0, 0, 0],
    ], WORKER_COLUMNS)
    frame.assign(unneeded="unprojected").to_parquet(parquet, row_group_size=1)
    pd.testing.assert_frame_equal(
        read_m4(parquet, WORKER_COLUMNS), frame.iloc[[0]].reset_index(drop=True), check_dtype=False
    )
