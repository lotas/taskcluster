import pandas as pd
import pytest

from scripts.group_eta_multiday import historical_columns, capacity_windows


def test_legacy_blocked_is_explicit(tmp_path):
    path = tmp_path / "old.parquet"
    pd.DataFrame({"task_group_id": ["a", "b"], "created": [1, 2]}).to_parquet(path)
    cols = ["task_group_id", "created", "blocked_from"]
    with pytest.raises(ValueError, match="Missing blocked_from"):
        historical_columns([path], cols, ["a"], False)
    frame = historical_columns([path], cols, ["a"], True)
    assert frame.created.tolist() == [1] and frame.blocked_from.isna().all()


def test_window_requires_history_before_checkpoint(tmp_path):
    rows = pd.DataFrame({"tau": [1.]})
    with pytest.raises(ValueError, match="No window"):
        capacity_windows(tmp_path, rows)
