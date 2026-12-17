import pandas as pd

from scripts.group_eta_stability import smooth


def test_smoothing_uses_only_prior_unexpired_finish_for_same_group():
    x = pd.DataFrame(dict(day=1, gid=[2, 1, 2, 1, 1], e=[30, 30, 15, 15, 60],
                          c_min=[30, 30, 15, 15, 60], m4_pending_count=0, m4_unscheduled_count=0,
                          state_pending_count=[0, 1, 0, 0, 1], state_running_count=1,
                          state_unscheduled_count=0))
    m = pd.Series([100., 60., 20., 40., 120.])
    assert smooth(x, m, .5).tolist() == [100., 50., 20., 40., 120.]
    assert smooth(x, m, .5, True).tolist() == m.tolist()
