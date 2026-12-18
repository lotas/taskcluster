import numpy as np
import pytest
import pandas as pd

from scripts import group_eta_baselines as g
from scripts import group_eta_inflight as inflight
from scripts import group_eta_live as live
from tests.test_group_eta_baselines import DAY0, _group, _tasks


def test_live_frames_filters_late_and_small_groups():
    dec = pd.DataFrame({"task_group_id": ["A", "B"], "dec_created": [0.0, 0.0],
                        "dec_resolved": [100.0, 100.0], "t_pred": [220.0, 220.0]})
    tasks = pd.DataFrame({
        "task_group_id": ["A"] * 7 + ["B"] * 3,
        "repo_family": "try", "normalized_name": [f"n{i}" for i in range(10)],
        "created": [0, 60, 60, 60, 60, 60, 999, 0, 60, 60],
    })
    groups, known = live.live_frames(dec, tasks)
    assert list(groups.index) == ["A"]
    assert groups.loc["A", "n_known"] == 6  # the task created at 999 is after t_pred
    assert groups.loc["A", "t0"] == 0
    assert set(known.columns) == {"gid", "repo_family", "normalized_name"}


def test_fit_all_predict_all_round_trip():
    rng = np.random.default_rng(3)
    rows = _group("Z", DAY0 + 10)
    for i in range(400):
        t0 = DAY0 + 86400 + i * 3000
        rows += _group(f"G{i}", t0, offsets=list(rng.uniform(600, 3000, 8)))
    groups, known = g.build_groups(_tasks(rows), DAY0 + 40 * 86400, set())
    use = groups[groups["usable"]]
    d0 = DAY0 + 16 * 86400
    model = g.fit_all(use[use["end"] < d0], known, d0)
    test = use.iloc[-20:]
    out = g.predict_all(model, test, known[known["gid"].isin(test.index)])
    assert set(out) == set(g.ESTIMATORS)
    for p in out.values():
        assert p.notna().all().all()
        assert (p["p90"] >= p["p50"] * 0.999).all()


def _b2_model(seed=5):
    """fit_all + B2* factors on synthetic groups (8 tasks, offsets U(600, 3000) s)."""
    rng = np.random.default_rng(seed)
    rows = _group("Z", DAY0 + 10)
    for i in range(400):
        rows += _group(f"G{i}", DAY0 + 86400 + i * 3000, offsets=list(rng.uniform(600, 3000, 8)))
    groups, known = g.build_groups(_tasks(rows), DAY0 + 40 * 86400, set())
    use = groups[groups["usable"]]
    d0 = DAY0 + 16 * 86400
    tr = use[use["end"] < d0]
    model = g.fit_all(tr, known, d0)
    cal = tr[tr["day"].isin(sorted(tr["day"].unique())[-g.CAL_DAYS:])]
    model["b2_factors"] = inflight.fit_b2_factors(model["b1_full"], cal, known[known["gid"].isin(cal.index)])
    model["version"] = "test"
    return model


def test_b2_frames_original_graph_and_pending_state():
    due = pd.DataFrame({"task_group_id": ["A", "A"], "t0": [0.0, 0.0], "t_pred": [220.0, 220.0],
                        "repo_family": "try", "n_known": 4, "c_min": [15, 30]})
    tasks = pd.DataFrame({
        "task_group_id": "A", "repo_family": "try", "normalized_name": ["d", "a", "b", "c", "late"],
        "created": [0.0, 60, 60, 60, 999],
        "n_runs": [1, 1, 0, 2, 1], "n_unresolved": [0, 0, 0, 1, 0],
        "last_resolved": [100.0, 1500.0, None, 800.0, 2000.0],
    })
    groups, known = live.b2_frames(due, tasks)
    assert list(groups.index) == ["A"]
    assert list(known["normalized_name"]) == ["d", "a", "b", "c"]  # 'late' created after t_pred
    assert list(known["last_resolved"]) == [100.0, 1500.0, np.inf, np.inf]  # no runs / rerun pending


def test_b2_rows_only_running_groups_floored_at_elapsed():
    model = _b2_model()
    assert set(model["b2_factors"]) == set(inflight.CHECKPOINTS_MIN)
    t0, t_pred = 0.0, 220.0
    due = pd.DataFrame({"task_group_id": ["R", "R", "D"], "t0": t0, "t_pred": t_pred,
                        "repo_family": "try", "n_known": 6, "c_min": [15, 60, 15]})
    rows = []
    for gid, last in (("R", 5000.0), ("D", 900.0)):  # R: one task runs past +60 min; D: all done by +15
        rows.append((gid, "try", "decision", t0, 1, 0, 100.0))
        for i in range(5):
            rows.append((gid, "try", f"task{i}", 60.0, 1, 0, last if i == 0 else 700.0))
    tasks = pd.DataFrame(rows, columns=["task_group_id", "repo_family", "normalized_name", "created",
                                        "n_runs", "n_unresolved", "last_resolved"])
    out = live.b2_rows(model, due, tasks)
    by_est = {r[6]: r for r in out}
    assert set(by_est) == {"B2*+15m", "B2*+60m"}
    assert all(r[5] == "R" and r[1] == t_pred and r[4] == 6 for r in out)  # static t_pred and n_known kept
    for c in (15, 60):
        _, _, p50, p90, *_ = by_est[f"B2*+{c}m"]
        e = t_pred + c * 60 - t0
        assert e <= p50 <= p90


def test_b2_star_live_matches_offline_helper():
    """b2_rows == inflight.predict_b2_star on the same frames (live and eval share code)."""
    model = _b2_model()
    due = pd.DataFrame({"task_group_id": ["R"], "t0": 0.0, "t_pred": 220.0, "repo_family": "try",
                        "n_known": 6, "c_min": [30]})
    tasks = pd.DataFrame({"task_group_id": "R", "repo_family": "try",
                          "normalized_name": ["decision"] + [f"task{i}" for i in range(5)],
                          "created": [0.0] + [60.0] * 5, "n_runs": 1, "n_unresolved": 0,
                          "last_resolved": [100.0, 5000.0, 4000.0, 700, 700, 700]})
    (row,) = live.b2_rows(model, due, tasks)
    groups, known = live.b2_frames(due, tasks)
    ref = inflight.predict_b2_star(model["b1_full"], model["b2_factors"][30], groups, known, 1800.0)
    assert (row[2], row[3]) == (ref.at["R", "p50"], ref.at["R", "p90"])


def _b2q_model():
    model = _b2_model()
    unit = pd.DataFrame({"n": [100], "f50": [1.0], "f90": [1.0]}, index=["__global__"])
    model["b2q_factors"] = {c: unit for c in inflight.CHECKPOINTS_MIN}
    return model


def _b2q_runs():
    """B2Q_RUNS_SQL-shaped rows (plain strings, float run_id). R: task0 still running at
    +15 min (started 200, run p50/p90 3000/6000 s); D: everything resolved by 900 s."""
    nan = np.nan
    rows = []
    for gid in ("R", "D"):
        rows.append((gid, f"{gid}-dec", "try", "decision", "Q", 0.0, 0.0, 0.0, 10.0, 100.0, 5, 10, 90, 100))
        for i in range(5):
            running = gid == "R" and i == 0
            rows.append((gid, f"{gid}-t{i}", "try", f"task{i}", "Q", 60.0, 0.0, 100.0, 200.0,
                         nan if running else 700.0, 50, 100, 3000 if running else 500, 6000 if running else 900))
    return pd.DataFrame(rows, columns=live.B2Q_RUNS_COLS)


def test_b2q_rows_running_task_uses_its_served_run_prediction():
    from scripts import group_eta_queueaware as qa
    model = _b2q_model()
    t0, t_pred = 0.0, 220.0
    due = pd.DataFrame({"task_group_id": ["R", "R", "D"], "t0": t0, "t_pred": t_pred,
                        "repo_family": "try", "n_known": 6, "c_min": [15, 60, 15]})
    out = live.b2q_rows(model, due, _b2q_runs())
    by_est = {r[6]: r for r in out}
    assert set(by_est) == {"B2q*+15m", "B2q*+60m"}  # D has nothing unresolved at +15
    assert all(r[5] == "R" and r[1] == t_pred and r[4] == 6 for r in out)
    tau = t_pred + 900.0
    want = 200.0 + qa.lognormal_cond_q(3000.0, 6000.0, tau - 200.0, 0.5)  # factor 1: raw conditional
    assert by_est["B2q*+15m"][2] == pytest.approx(want - t0)
    for c in (15, 60):
        _, _, p50, p90, *_ = by_est[f"B2q*+{c}m"]
        assert t_pred + c * 60 - t0 <= p50 <= p90


def test_b2q_rows_skipped_checkpoint_without_factors():
    model = _b2q_model()
    model["b2q_factors"] = {15: model["b2q_factors"][15]}
    due = pd.DataFrame({"task_group_id": ["R"], "t0": 0.0, "t_pred": 220.0, "repo_family": "try",
                        "n_known": 6, "c_min": [60]})
    assert live.b2q_rows(model, due, _b2q_runs()) == []


class _FakeConn:
    """psycopg stand-in: execute(sql) answers from a {sql: rows} map; inserts are recorded."""

    def __init__(self, answers):
        self.answers, self.inserted = answers, []

    def execute(self, sql, params=None):
        rows = self.answers[sql]
        return type("R", (), {"fetchall": lambda _self: rows})()

    def cursor(self):
        conn = self

        class C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def executemany(self, sql, rows):
                conn.inserted += list(rows)
        return C()

    def commit(self):
        pass


def _blocked_answers():
    """Group R at tau = 220 + 900: task0 failed at 300, task1 (needs task0) never ran -> blocked
    since 300; everything else resolved by 700. Only task1 is 'unresolved' at tau."""
    nan = np.nan
    due = [("R", 0.0, 220.0, "try", 6, 15)]
    tasks = [("R", "try", "decision", 0.0, 1, 0, 100.0, "R", "all-completed", [], 0.0, "completed"),
             ("R", "try", "task0", 60.0, 1, 0, 300.0, "R-t0", "all-completed", ["R"], 100.0, "failed"),
             ("R", "try", "task1", 60.0, 0, 0, None, "R-t1", "all-completed", ["R-t0"], None, None)]
    tasks += [("R", "try", f"task{i}", 60.0, 1, 0, 700.0, f"R-t{i}", "all-completed", ["R"], 100.0, "completed")
              for i in (2, 3, 4)]
    runs = [("R", "R", "try", "decision", "Q", 0.0, 0.0, 0.0, 10.0, 100.0, 5, 10, 90, 100),
            ("R", "R-t0", "try", "task0", "Q", 60.0, 0.0, 100.0, 200.0, 300.0, 50, 100, 500, 900),
            ("R", "R-t1", "try", "task1", "Q", 60.0, nan, nan, nan, nan, nan, nan, nan, nan)]
    runs += [("R", f"R-t{i}", "try", f"task{i}", "Q", 60.0, 0.0, 100.0, 200.0, 700.0, 50, 100, 500, 900)
             for i in (2, 3, 4)]
    return {live.B2_DUE_SQL: due, live.B2_TASKS_SQL: tasks, live.B2Q_RUNS_SQL: runs}


@pytest.mark.parametrize("blocked_aware, want", [(False, {"B2*+15m", "B2q*+15m"}), (True, set())])
def test_predict_inflight_blocked_aware_drops_groups_waiting_only_on_blocked_tasks(blocked_aware, want):
    model = _b2q_model()
    model["blocked_aware"] = blocked_aware
    conn = _FakeConn(_blocked_answers())
    live.predict_inflight(conn, model, lookback_min=30)
    assert {r[6] for r in conn.inserted} == want


def test_model_without_blocked_flag_predicts_as_before():
    model = _b2q_model()
    assert "blocked_aware" not in model
    conn = _FakeConn(_blocked_answers())
    live.predict_inflight(conn, model, lookback_min=30)
    assert {r[6] for r in conn.inserted} == {"B2*+15m", "B2q*+15m"}


def test_days_missing(tmp_path):
    import datetime as dt
    d = dt.date(2026, 12, 1)
    pd.DataFrame({"a": [1]}).to_parquet(tmp_path / "2026-12-01.parquet")
    pd.DataFrame({"a": [1], "blocked_from": [1.0]}).to_parquet(tmp_path / "2026-12-02.parquet")
    assert live._days_missing(tmp_path, d, d + dt.timedelta(days=2), "blocked_from") == [d]


def test_static_try_only_persists_preferred_available_estimate():
    names = ["B1c", "B1c*", "B0"]
    preds = {name: pd.DataFrame({"p50": [120.], "p90": [240.]}) for name in names}
    assert list(live.static_estimators(preds, 0, "try", None)) == ["B1c"]
    assert list(live.static_estimators(preds, 0, "try", names)) == names
    assert list(live.static_estimators(preds, 0, "autoland", None)) == names
    preds["B1c"].at[0, "p90"] = np.nan
    assert list(live.static_estimators(preds, 0, "try", None)) == ["B1c*"]
    preds["B1c*"].at[0, "p50"] = np.nan
    assert list(live.static_estimators(preds, 0, "try", None)) == ["B0"]
