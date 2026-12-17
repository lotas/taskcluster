import pandas as pd
import pytest

from scripts import group_eta_compare_cdf as compare
from scripts.group_eta_sensitivity import screened


def test_guard_and_group_weighting(monkeypatch):
    rows = pd.DataFrame(dict(day="2026-12-01", gid=[1, 1, 2], c_min=[30, 60, 60],
                             e=[1800, 3600, 3600], span=[6000, 6000, 18000],
                             capacity_claimed_tasks=[2, 2, 0], capacity_pending_very_low=20,
                             capacity_starts_very_low_120m=10, m4_pending_count=1,
                             p50=6000, p90=7000, abs_median=6000, abs_upper=7000,
                             rel_median=6000, rel_upper=7000, m4_unscheduled_count=0,
                             state_pending_count=1, state_running_count=0, state_unscheduled_count=0))
    monkeypatch.setattr(compare, "variants", lambda x: [(compare.CANDIDATE, x.p50, x.p90)])
    tails = {name: tail for name, _, tail in compare.estimators(rows)}
    assert tails["absolute-late"].tolist() == [7000, 18000, 7000]
    daily = compare.balanced_scores(rows)
    assert daily.groups.eq(2).all()
    assert daily.w2x.eq(.5).all()
    with pytest.raises(ValueError, match="Duplicate"):
        compare.balanced_scores(pd.concat([rows, rows]))


def test_screening_requires_complete_flags():
    rows = pd.DataFrame(dict(gid=[1, 2, 3, 4], c_min=60))
    flags = rows.assign(late=[0, 1, 0, 0], unverified=[0, 0, 1, 0], retry_gap=[0, 0, 0, 1])
    assert screened(rows, flags).equals(rows.iloc[:1])
    with pytest.raises(ValueError, match="Incomplete"):
        screened(rows, flags.iloc[1:])
