import pandas as pd

from scripts.group_eta_dependencies import features


def test_fan_in_at_checkpoint_excludes_late_blocked_and_pending_tasks():
    checkpoint = pd.DataFrame(dict(task_group_id=["a"], gid=[5], tau=[1000], c_min=[15]))
    tasks = pd.DataFrame(dict(task_group_id=["a"] * 5, created=[50, 50, 50, 50, 101],
                              first_pending=[1000, None, 1100, None, None],
                              blocked_from=[None, 900, None, 1200, None],
                              dependency_count=[2, 3, 4, 1, 1000]))
    row = features(tasks, checkpoint).iloc[0]
    assert row.graph_tasks == 4 and row.dep_total == 10
    assert row.dep_waiting_total == 5 and row.dep_waiting_max == 4
    assert row.dep_waiting_multi == 1 and row.dep_waiting_share == .5
    tasks.loc[2, "first_pending"] = None
    tasks.loc[3, "blocked_from"] = None
    assert features(tasks, checkpoint).iloc[0].equals(row)
