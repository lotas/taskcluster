import pandas as pd

from scripts.group_eta_recalibrate import adjustment


def test_past_only_recalibration_ignores_recent_and_current_labels():
    rows = pd.DataFrame(dict(gid=[1,2,3,4], c_min=[15]*4, span=[3600]*4,
                             day=pd.date_range("2026-11-01", periods=4),
                             load=["quiet"]*4, actual=[150, 300, 300, 300], r90=[100]*4))
    cols = ["load", "c_min"]
    factors = adjustment(rows, cols, weight=0)
    assert factors.tolist() == [1., 1., 1., 1.5]
    rows.loc[1:, "actual"] = 1
    assert adjustment(rows, cols, weight=0).equals(factors)
    rows.loc[3, "load"] = "unknown"
    assert adjustment(rows, cols, weight=0).eq(1).all()
