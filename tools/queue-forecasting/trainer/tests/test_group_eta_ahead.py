import numpy as np
import pandas as pd

from scripts.group_eta_ahead import GRAPH_COLUMNS, checkpoint_ahead


def test_checkpoint_ahead_uses_frozen_tasks_and_pending_exact_queue():
    graph_runs = pd.DataFrame([
        ("graph", "own-old", "m4", 40, 0, 110, 190, np.nan),
        ("graph", "own-new", "m4", 40, 0, 125, 140, np.nan),
        ("graph", "post-freeze", "m4", 81, 0, 129, np.nan, np.nan),
        ("missing", "unmatched", "m4", 40, 0, 120, np.nan, np.nan),
    ], columns=GRAPH_COLUMNS)
    runs = pd.DataFrame([
        ("own-old", 0, "m4", "very-low", 110, 190, np.nan),
        ("own-new", 0, "m4", "very-low", 125, 140, np.nan),
        ("post-freeze", 0, "m4", "very-low", 129, np.nan, np.nan),
        ("older", 0, "m4", "very-low", 105, np.nan, 200),
        ("already-exited", 0, "m4", "very-low", 100, np.nan, 130),
        ("newer", 0, "m4", "very-low", 128, np.nan, np.nan),
        ("a-tie-before", 0, "m4", "very-low", 125, np.nan, np.nan),
        ("z-tie-after", 0, "m4", "very-low", 125, np.nan, np.nan),
        ("higher", 0, "m4", "high", 128, np.nan, np.nan),
        ("other-queue", 0, "m4-other", "high", 90, np.nan, np.nan),
        ("future", 0, "m4", "high", 131, np.nan, np.nan),
        ("lower", 0, "m4", "lowest", 95, np.nan, np.nan),
    ], columns=["task_id", "run_id", "task_queue_id", "priority_at_pending",
                "pending_at", "started_at", "resolved_at"])
    for column in ("pending_at", "started_at", "resolved_at"):
        runs[column] = pd.to_datetime(runs[column], unit="s", utc=True)
    checkpoints = pd.DataFrame([
        (1, 1, "graph", 130),
        (1, 2, "graph", 190),
        (1, 3, "graph", 250),
        (2, 1, "missing", 130),
        (3, 1, "no-m4", 130),
        (3, 4, "no-m4", 310),
    ], columns=["gid", "c_min", "task_group_id", "tau"])

    actual = checkpoint_ahead(checkpoints, graph_runs, runs, run_start=100, cache_end=300)

    assert actual.loc[0, ["ahead_same", "ahead_higher", "ahead_age_s"]].tolist() == [4, 1, 5]
    assert actual.loc[1:2, "ahead_no_pending"].tolist() == [True, True]
    assert actual.loc[4, ["ahead_same", "ahead_higher", "ahead_age_s"]].tolist() == [0, 0, 0]
    assert actual.ahead_missing.tolist() == [False, False, False, True, False, True]
    assert actual.loc[[3, 5], "ahead_same"].isna().all()
