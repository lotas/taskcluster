import pandas as pd
import pytest

from scripts.group_eta_visibility import audit_day
from scripts.group_eta_sensitivity import screened


def test_late_prediction_and_retry_gap_are_screened():
    ck = pd.DataFrame({"gid": [1, 2, 3], "task_group_id": ["a", "b", "c"], "c_min": 15,
                       "t_pred": 100., "tau": 1000.})
    runs = pd.DataFrame(dict(task_group_id=["a", "b", "b", "c"], task_id=["A", "B", "B", "C"],
                             created=10, pending=[11., 11., 1100., 11.],
                             started=[200., 12., 1150., 30.], resolved=[2000., 50., 1300., 1100.],
                             run_id=[0, 0, 1, 0], predicted_at=[1010., 11., 1100., 1000.],
                             run_p50_s=300., run_p90_s=400., wait_p50_s=5., wait_p90_s=10.))
    flags = audit_day(runs, ck)
    assert flags.late.tolist() == [1, 0, 0]
    assert flags.retry_gap.tolist() == [0, 1, 0]
    assert screened(ck, flags).gid.tolist() == [3]
    with pytest.raises(ValueError, match="Incomplete audit"):
        screened(ck, flags.iloc[:2])
