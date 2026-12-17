import pandas as pd

from scripts.group_eta_service import snapshot_target, regimes


def test_next_hour_uses_starts_in_open_closed_interval():
    r = pd.DataFrame(dict(started_at=pd.to_datetime([0, 60, 3600, 3601, 3700, None], unit="s", utc=True),
                          priority_at_pending=["very-low", "high", "very-low", "very-low", "very-low", "very-low"]))
    assert snapshot_target(r, pd.Series([0, 3600])).tolist() == [1, 2]


def test_missing_capacity_does_not_imply_empty_queue():
    r = pd.DataFrame(dict(pending=[30, 45, 80, 30, 20], claimed=[3, 0, None, 6, 60]))
    assert regimes(r).tolist() == ["high", "missing", "missing", "moderate", "low"]
