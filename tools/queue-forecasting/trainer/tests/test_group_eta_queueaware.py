import numpy as np
import pandas as pd
import pytest

from scripts import group_eta_baselines as g
from scripts import group_eta_queueaware as q


def test_lognormal_cond_q_unconditioned_hits_p50_p90():
    assert q.lognormal_cond_q(600, 1800, 0.0, 0.5) == pytest.approx(600)
    assert q.lognormal_cond_q(600, 1800, 0.0, 0.9) == pytest.approx(1800)


def test_lognormal_cond_q_conditions_and_tail():
    # given X > p50 the conditional median is the unconditional 75th pct (> p50)
    v = q.lognormal_cond_q(600, 1800, 600, 0.5)
    assert 600 < v < 1800
    # far past the tail: elapsed * TAIL_MULT
    assert q.lognormal_cond_q(600, 1800, 1e6, 0.9) == pytest.approx(1e6 * 1.5)
    # degenerate p90 <= p50 still finite and >= p50
    assert q.lognormal_cond_q(600, 500, 0.0, 0.9) >= 600


def _b1():
    rng = np.random.default_rng(0)
    tk = pd.DataFrame({"gid": np.arange(400), "repo_family": "try", "normalized_name": "slow",
                       "offset": rng.uniform(10000, 20000, 400)})
    for c in ("repo_family", "normalized_name"):
        tk[c] = tk[c].astype("category")
    return g.fit_b1(tk)


def _runs():
    # group 1, tau = 100 + 900 = 1000:
    #   a: resolved at 500 -> dropped
    #   b: running since 800, run p50 600 / p90 1200
    #   c: pending since 900, wait p50 300 / p90 600, run p50 100 / p90 200
    #   d: no runs (unscheduled) -> queue mode uses queue Q / name "slow" stream
    #   e: run 0 resolved at 950, retry run 1 pending at 2000 -> unscheduled at tau
    nan = np.nan
    rows = [
        # task, name, queue, run, pending, started, resolved, w50, w90, r50, r90, predicted_at
        ("a", "fast", "Q", 0, 10, 20, 500, 10, 20, 400, 500, 11),
        ("b", "fast", "Q", 0, 700, 800, 1500, 100, 200, 600, 1200, 701),
        ("c", "fast", "Q", 0, 900, nan, nan, 300, 600, 100, 200, 901),
        ("d", "slow", "Q", None, nan, nan, nan, nan, nan, nan, nan, nan),
        ("e", "slow", "R", 0, 100, 200, 950, nan, nan, nan, nan, nan),
        ("e", "slow", "R", 1, 2000, 2100, 2500, nan, nan, nan, nan, nan),
    ]
    df = pd.DataFrame(rows, columns=["task_id", "normalized_name", "task_queue_id", "run_id", "pending", "started",
                                     "resolved", "wait_p50_s", "wait_p90_s", "run_p50_s", "run_p90_s", "predicted_at"])
    df["run_id"] = df["run_id"].astype("Int16")
    df["gid"] = 1
    df["repo_family"] = pd.Categorical(["try"] * len(df))
    df["normalized_name"] = df["normalized_name"].astype("category")
    return df


def test_task_states():
    st = q.task_states(_runs(), pd.Series({1: 1000.0})).set_index("task_id")
    assert "a" not in st.index
    assert st["state"].to_dict() == {"b": "running", "c": "pending", "d": "unscheduled", "e": "unscheduled"}


def test_task_quantiles_running_pending_and_queue_unscheduled():
    st = q.task_states(_runs(), pd.Series({1: 1000.0}))
    st["t0"] = 0.0
    stream = pd.DataFrame({"predicted_at": [990.0, 995.0], "task_queue_id": ["Q", "Z"],
                           "normalized_name": ["x", "slow"],
                           "wait_p50_s": [50.0, 9.0], "wait_p90_s": [100.0, 9.0],
                           "run_p50_s": [9.0, 1000.0], "run_p90_s": [9.0, 2000.0]})
    tq = q.task_quantiles(st, _b1(), stream, "queue").set_index(st["task_id"])
    assert tq.loc["b", "src"] == "running" and tq.loc["b", "p50"] > 1000 + 0  # started 800 + D | D > 200
    assert tq.loc["b", "p50"] == pytest.approx(800 + q.lognormal_cond_q(600, 1200, 200, 0.5))
    assert tq.loc["c", "p50"] == pytest.approx(900 + q.lognormal_cond_q(300, 600, 100, 0.5) + 100)
    assert tq.loc["d", "src"] == "queue"
    assert tq.loc["d", "p50"] == pytest.approx(1000 + 50 + 1000)
    # e: queue R has no stream -> B1 history fallback (slow ~ U(10000, 20000) given > 1000)
    assert tq.loc["e", "src"] == "b1"
    assert 14000 < tq.loc["e", "p50"] < 16000
    assert (tq["p90"] >= tq["p50"]).all()
    # b1 mode: d falls back to history too
    tb = q.task_quantiles(st, _b1(), stream, "b1").set_index(st["task_id"])
    assert tb.loc["d", "src"] == "b1"


def test_predict_b2q_max_over_tasks():
    groups = pd.DataFrame({"t0": [0.0], "t_pred": [100.0]}, index=[1])
    stream = pd.DataFrame(columns=["predicted_at", "task_queue_id", "normalized_name",
                                   "wait_p50_s", "wait_p90_s", "run_p50_s", "run_p90_s"], dtype=float)
    out = q.predict_b2q(_b1(), _runs(), groups, stream, 900.0, "queue")
    assert list(out.index) == [1]
    assert 14000 < out.loc[1, "p50"] < 16000  # max is the history-fallback "slow" tasks


def test_cap_waits_clamps_at_approx_deadline():
    runs = pd.DataFrame({"created": [0.0, 0.0, 0.0], "pending": [3600.0, 3600.0, np.nan],
                         "wait_p50_s": [400_000.0, 600.0, 500.0], "wait_p90_s": [900_000.0, 1800.0, 700.0]})
    out = q.cap_waits(runs)
    cap = q.DEADLINE_APPROX_S - 3600.0
    assert out.loc[0, "wait_p50_s"] == cap and out.loc[0, "wait_p90_s"] == cap
    assert out.loc[1, "wait_p50_s"] == 600.0 and out.loc[1, "wait_p90_s"] == 1800.0  # under the cap
    assert out.loc[2, "wait_p50_s"] == 500.0  # no pending: left as-is
    assert runs.loc[0, "wait_p50_s"] == 400_000.0  # input not mutated


def test_fit_b2q_factors_and_predict_star_b1_mode():
    """Factors fitted on groups whose raw B2q p50 is exact give f50 ~1; predict_b2q_star
    then returns the raw spans floored at the elapsed time."""
    runs = _runs()
    groups = pd.DataFrame({"t0": [0.0], "t_pred": [100.0], "repo_family": ["try"]}, index=[1])
    raw = q.predict_b2q(_b1(), runs, groups, None, 900.0, "b1")
    cal = groups.assign(end=raw.loc[1, "p50"], span=raw.loc[1, "p50"])
    f = q.fit_b2q_factors(_b1(), cal, runs)
    assert set(f) == {15, 30, 60, 120}
    assert f[15].loc["__global__", "f50"] == pytest.approx(1.0)
    assert all((f[c]["f90"] >= q.F90_FLOOR).all() for c in f)  # p90 factor only widens
    out = q.predict_b2q_star(_b1(), f[15], groups, runs, 900.0)
    assert out.loc[1, "p50"] == pytest.approx(raw.loc[1, "p50"])
    assert out.loc[1, "p90"] >= out.loc[1, "p50"] >= 1000.0


def test_runs_blocked_from_failed_dependency_and_chain():
    """A failed at 500; B (all-completed, needs A) never ran -> blocked from 500; C needs B -> 500
    (chain); D needs A but requires all-resolved -> not blocked; E needs a completed task."""
    nan = np.nan
    rows = [
        # task, requires, deps, run, pending, resolved, reason
        ("A", "all-completed", [], 0, 10, 500, "failed"),
        ("B", "all-completed", ["A"], None, nan, nan, None),
        ("C", "all-completed", ["B"], None, nan, nan, None),
        ("D", "all-resolved", ["A"], None, nan, nan, None),
        ("F", "all-completed", [], 0, 10, 300, "worker-shutdown"),  # retried: not final
        ("F", "all-completed", [], 1, 300, 400, "completed"),
        ("E", "all-completed", ["F"], None, nan, nan, None),
    ]
    df = pd.DataFrame(rows, columns=["task_id", "requires", "dependencies", "run_id", "pending", "resolved",
                                     "reason_resolved"])
    bf = q.runs_blocked_from(df)
    assert list(bf.index) == list(df.index)
    got = dict(zip(df["task_id"], bf))
    assert got["B"] == 500.0 and got["C"] == 500.0
    assert all(np.isnan(got[t]) for t in ("A", "D", "E", "F"))


def test_task_states_blocked_aware_drops_only_unscheduled_blocked_tasks():
    runs = _runs()
    # d (no run) blocked since 900 <= tau 1000 -> dropped; c is pending (has a run) -> kept
    runs["blocked_from"] = runs["task_id"].map({"c": 500.0, "d": 900.0}).astype(float)
    st = q.task_states(runs, pd.Series({1: 1000.0}), blocked_aware=True)
    assert set(st["task_id"]) == {"b", "c", "e"}
    # blocked only after tau: still counted
    runs["blocked_from"] = runs["task_id"].map({"d": 1500.0}).astype(float)
    st = q.task_states(runs, pd.Series({1: 1000.0}), blocked_aware=True)
    assert set(st["task_id"]) == {"b", "c", "d", "e"}
    # flag off ignores the column
    assert len(q.task_states(runs, pd.Series({1: 1000.0}))) == 4


def _qruns(n_done, wait, n_pend=0, pend_elapsed=0.0, tau=100_000.0, p90=100.0, qid="q/a"):
    """n_done runs started just before tau with actual wait `wait`; n_pend runs pending at tau
    for pend_elapsed seconds (not started)."""
    st = np.full(n_done, tau - 60.0)
    rows = {"task_queue_id": [qid] * (n_done + n_pend),
            "pending": np.r_[st - wait, np.full(n_pend, tau - pend_elapsed)],
            "started": np.r_[st, np.full(n_pend, np.nan)],
            "resolved": np.r_[st + 10.0, np.full(n_pend, np.nan)],
            "wait_p90_s": np.full(n_done + n_pend, p90)}
    return pd.DataFrame(rows)


def test_queue_wait_widen_factor_from_started_and_censored_runs():
    tau = 100_000.0
    # calibrated queue: actual waits below p90 -> k = 1 (never shrinks)
    w = q.QueueWaitWiden(_qruns(30, 50.0), 3600.0)
    assert w.k_at("q/a", tau) == 1.0
    # waits 3x p90 -> k = 3
    w = q.QueueWaitWiden(_qruns(30, 300.0), 3600.0)
    assert w.k_at("q/a", tau) == pytest.approx(3.0)
    # too few scores -> 1; censored misses count toward n and the quantile
    w = q.QueueWaitWiden(_qruns(10, 300.0), 3600.0)
    assert w.k_at("q/a", tau) == 1.0
    w = q.QueueWaitWiden(_qruns(10, 300.0, n_pend=20, pend_elapsed=500.0), 3600.0)
    assert w.k_at("q/a", tau) == pytest.approx(5.0)
    # pending runs still under their p90 are not scores; started runs outside the window are ignored
    w = q.QueueWaitWiden(_qruns(10, 300.0, n_pend=20, pend_elapsed=50.0), 3600.0)
    assert w.k_at("q/a", tau) == 1.0
    w = q.QueueWaitWiden(_qruns(30, 300.0, tau=tau - 7200.0), 3600.0)
    assert w.k_at("q/a", tau) == 1.0
    assert w.k_at("unknown/queue", tau) == 1.0


def test_queue_wait_widen_apply_only_pending_and_capped():
    tau = 100_200.0  # floors to the 100_200 bucket (600 s buckets): 100_200 = 167 * 600
    w = q.QueueWaitWiden(_qruns(30, 300.0, tau=tau), 3600.0)
    st = pd.DataFrame({"state": ["pending", "running", "pending"], "task_queue_id": ["q/a", "q/a", "q/a"],
                       "tau": [tau] * 3, "pending": [tau - 10.0, tau - 500.0, tau - 10.0],
                       "created": [tau - 20.0, tau - 600.0, tau - q.DEADLINE_APPROX_S + 150.0],
                       "wait_p90_s": [100.0, 100.0, 100.0]})
    out = w.apply(st)
    assert out["wait_p90_s"].tolist() == pytest.approx([300.0, 100.0, 160.0])  # x3; running kept; cap
    assert st["wait_p90_s"].tolist() == [100.0, 100.0, 100.0]  # input untouched


def test_queue_wait_widen_backlog_gate_censor_all_and_spec():
    tau = 100_000.0
    assert q.parse_widen_spec("2:q80:b:u") == {"window_s": 7200.0, "q": 0.8, "backlog_min": 5, "censor_all": True}
    # waits 3x p90 but nothing pending past p90: backlog gate keeps k = 1
    assert q.QueueWaitWiden(_qruns(30, 300.0), 3600.0, backlog_min=5).k_at("q/a", tau) == 1.0
    assert q.QueueWaitWiden(_qruns(60, 300.0, n_pend=5, pend_elapsed=500.0), 3600.0,
                            backlog_min=5).k_at("q/a", tau) == pytest.approx(3.0)
    # censor_all: 30 pending under p90 (0.5) outweigh 10 slow completions at q90
    r = _qruns(10, 300.0, n_pend=30, pend_elapsed=50.0)
    assert q.QueueWaitWiden(r, 3600.0).k_at("q/a", tau) == 1.0  # only 10 scores < n_min
    assert q.QueueWaitWiden(r, 3600.0, censor_all=True).k_at("q/a", tau) == pytest.approx(3.0)
    assert q.QueueWaitWiden(r, 3600.0, q=0.7, censor_all=True).k_at("q/a", tau) == 1.0
