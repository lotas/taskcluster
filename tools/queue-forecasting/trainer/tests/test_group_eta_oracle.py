import numpy as np
import pandas as pd
import pytest

from scripts import group_eta_oracle as oracle


def test_component_substitutions(monkeypatch):
    groups = pd.DataFrame(dict(t0=[0.] * 3, t_pred=[100.] * 3, end=[500., 550., 600.],
                               repo_family=["try"] * 3), index=[1, 2, 3])
    runs = pd.DataFrame(dict(gid=[1, 2, 3], task_id=list("abc"), resolved=[500., 550., 600.]))
    states = runs.assign(tau=200., pending=[100., 100., np.nan], started=[300., 150., np.nan],
                         state=["pending", "running", "unscheduled"], wait_p50_s=200., wait_p90_s=300.,
                         task_queue_id=pd.Categorical(["gecko-t-osx-1500-m4", "linux", None]))
    monkeypatch.setattr(oracle.q, "task_states", lambda *a: states.copy())
    monkeypatch.setattr(oracle.q, "task_quantiles", lambda *a: pd.DataFrame(
        dict(gid=[1, 2, 3], p50=[400.] * 3, p90=[450.] * 3, src=["pending", "running", "b1"])))
    factors = pd.DataFrame(dict(n=[100], f50=[1.], f90=[1.]), index=["try"])
    result = oracle.diagnose(None, factors, groups, runs, 100).set_index("oracle")
    assert result.loc["baseline"].p50.tolist() == [400.] * 3
    assert result.loc["m4_finish"].p50.tolist() == [500., 400., 400.]
    assert result.loc["running_duration"].p50.tolist() == [400., 550., 400.]
    assert result.loc["unscheduled_finish"].p50.tolist() == [400., 400., 600.]
    w = oracle.q.lognormal_cond_q(np.array([200.]), np.array([300.]), np.array([100.]), .5)[0]
    assert result.loc["pending_wait"].p50.iloc[0] == pytest.approx(400 + 200 - w)
    assert result.loc["baseline"].last_finisher_state.tolist() == states.state.tolist()


def test_validate_pairs_control_and_fresh(tmp_path):
    from scripts.group_eta_validate import prepare
    from scripts.group_eta_meta import BASELINE

    p = pd.DataFrame(dict(day=pd.to_datetime(["2026-12-04", "2026-12-06"]), gid=[1, 2],
                          c_min=15, e=900., n_known=10, span=1000., repo_family="try",
                          estimator=BASELINE, p50=990., p90=1200., last_finisher_state="running"))
    ref, replay, output = (tmp_path / name for name in ["old.parquet", "new.parquet", "out.parquet"])
    p.iloc[:1].to_parquet(ref)
    data = pd.concat([p.assign(estimator=name) for name in (BASELINE, "wait", "run", "unsched", "m4")])
    data.to_parquet(replay)
    cutoff = pd.Timestamp("2026-12-06")
    prepare(ref, replay, output, cutoff)
    assert pd.read_parquet(output).gid.tolist() == [1, 2]
    data.assign(p50=3000.).to_parquet(replay)
    with pytest.raises(AssertionError):
        prepare(ref, replay, output, cutoff)
