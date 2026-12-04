import datetime as dt

import numpy as np
import pandas as pd
import pytest

from scripts import group_eta_baselines as g

DAY0 = dt.datetime(2026, 10, 1, tzinfo=dt.timezone.utc).timestamp()


def _tasks(rows):
    df = pd.DataFrame(rows, columns=["task_group_id", "repo_family", "normalized_name", "created",
                                     "is_gid", "n_runs", "n_unresolved", "last_resolved"])
    df["dependency_count"] = None
    df["first_pending"] = df["created"]
    df["last_reason"] = "completed"
    for c in ("task_group_id", "repo_family", "normalized_name", "last_reason"):
        df[c] = df[c].astype("category")
    return df


def _group(gid, t0, n=6, dec_dur=100, offsets=None, fam="try", late=False, unresolved=False):
    offsets = offsets or [1000 + 100 * i for i in range(n - 1)]
    rows = [(gid, fam, "decision", t0, True, 1, 0, t0 + dec_dur)]
    for i, off in enumerate(offsets):
        rows.append((gid, fam, f"task{i}", t0 + 60, False, 1, int(unresolved and i == 0),
                     None if (unresolved and i == 0) else t0 + off))
    if late:
        rows.append((gid, fam, "retrigger", t0 + dec_dur + g.PRED_DELAY_S + 600, False, 1, 0, t0 + 99999))
    return rows


def test_build_groups_label_excludes_late_tasks_and_sets_t_pred():
    t0 = DAY0 + 2 * 86400
    rows = _group("G1", t0, late=True) + _group("Z", DAY0 + 10, n=6)  # Z pins first_day
    groups, known = g.build_groups(_tasks(rows), data_end_ts=t0 + 10 * 86400, excluded=set())
    gi = groups.loc[groups.index[groups["t0"] == t0][0]]
    assert gi["t_pred"] == t0 + 100 + g.PRED_DELAY_S
    assert gi["n_known"] == 6 and gi["n_late"] == 1
    assert gi["span"] == 1400  # max offset of known tasks, not the late retrigger
    assert gi["usable"]


def test_build_groups_drops_unresolved_excluded_and_unsettled():
    first = _group("Z", DAY0 + 10)
    unres = _group("U", DAY0 + 2 * 86400, unresolved=True)
    excl = _group("E", DAY0 + 3 * 86400)
    recent = _group("R", DAY0 + 9.5 * 86400)
    groups, _ = g.build_groups(_tasks(first + unres + excl + recent), data_end_ts=DAY0 + 10 * 86400,
                               excluded={dt.date(2026, 10, 4)})
    usable_t0 = set(groups.loc[groups["usable"], "t0"])
    assert usable_t0 == set()  # Z is on first_day, U unresolved, E excluded, R too recent


def test_fallback_t_pred_without_decision_task():
    rows = _group("Z", DAY0 + 10)
    t0 = DAY0 + 2 * 86400
    no_dec = [("N", "try", f"t{i}", t0, False, 1, 0, t0 + 500 + i) for i in range(6)]
    groups, _ = g.build_groups(_tasks(rows + no_dec), DAY0 + 10 * 86400, set())
    row = groups[groups["t0"] == t0].iloc[0]
    assert not row["has_decision"] and row["t_pred"] == t0 + g.FALLBACK_DELAY_S


def _known(gid, names_offsets, fam="try"):
    return pd.DataFrame({"gid": gid, "repo_family": fam,
                         "normalized_name": [n for n, _ in names_offsets],
                         "offset": [float(o) for _, o in names_offsets]})


def test_b1_comonotone_is_max_of_task_quantiles_and_independent_is_larger():
    rng = np.random.default_rng(0)
    train = pd.concat([
        _known(i, [("a", rng.uniform(100, 200)), ("b", rng.uniform(1000, 2000))]) for i in range(200)
    ], ignore_index=True)
    m = g.fit_b1(train)
    test = _known(999, [("a", 0), ("b", 0), ("b", 0), ("b", 0)])
    b1c, b1i = g.predict_b1(m, test)
    qb = train.loc[train["normalized_name"] == "b", "offset"].quantile([0.5, 0.9])
    assert b1c.loc[999, "p50"] == pytest.approx(qb[0.5])
    assert b1c.loc[999, "p90"] == pytest.approx(qb[0.9])
    # max of 3 iid draws of b has higher quantiles than one draw
    assert b1i.loc[999, "p50"] > qb[0.5] * 0.98
    assert b1i.loc[999, "p90"] >= b1i.loc[999, "p50"]


def test_b1_unknown_name_falls_back_to_family():
    train = pd.concat([_known(i, [("a", 100 + i)]) for i in range(50)], ignore_index=True)
    m = g.fit_b1(train)
    b1c, _ = g.predict_b1(m, _known(7, [("never-seen", 0)]))
    assert b1c.loc[7, "p50"] == pytest.approx(train["offset"].quantile(0.5))


def test_calibration_scales_to_target_coverage():
    rng = np.random.default_rng(1)
    n = 1000
    groups = pd.DataFrame({"repo_family": ["try"] * n, "span": rng.uniform(100, 300, n)})
    pred = pd.DataFrame({"p50": np.full(n, 100.0), "p90": np.full(n, 100.0)})
    f = g.fit_calibration(pred, groups)
    out = g.apply_calibration(pred, groups, f)
    assert np.mean(groups["span"] <= out["p90"]) == pytest.approx(0.9, abs=0.01)
    assert np.median(groups["span"] / out["p50"]) == pytest.approx(1.0, abs=0.01)


def test_b0_fallbacks():
    tg = pd.DataFrame({"repo_family": ["try"] * 30 + ["autoland"] * 3,
                       "n_known": [20] * 30 + [20] * 3,
                       "span": list(range(100, 130)) + [5000, 6000, 7000]})
    m = g.fit_b0(tg)
    q = pd.DataFrame({"repo_family": ["try", "autoland", "try"], "n_known": [20, 20, 5000]})
    p = g.predict_b0(m, q)
    assert p.loc[0, "p50"] == pytest.approx(np.quantile(range(100, 130), 0.5))
    assert p.loc[1, "p50"] == pytest.approx(6000)  # family fallback (bucket too small)
    assert p.loc[2, "p50"] == pytest.approx(np.quantile(range(100, 130), 0.5))  # try family fallback


def test_metrics():
    m = g.metrics(np.array([100.0, 200.0]), np.array([100.0, 50.0]), np.array([150.0, 150.0]))
    assert m["w2x"] == 0.5 and m["cov90"] == 0.5
    assert m["mae_min"] == pytest.approx(75 / 60)


def test_parse_days():
    assert g.parse_days("2026-10-30..2026-11-01,2026-11-05") == [
        dt.date(2026, 10, 30), dt.date(2026, 10, 31), dt.date(2026, 11, 1), dt.date(2026, 11, 5)]


def test_md_table():
    out = g.md(pd.DataFrame({"a": [1], "b": ["x"]}))
    assert out.splitlines() == ["| a | b |", "|---|---|", "| 1 | x |"]


def test_fit_all_calibrates_on_last_present_days_across_gap():
    rng = np.random.default_rng(5)
    rows = _group("Z", DAY0 + 10)
    for i in range(300):
        day = 1 + i // 30          # days 1..10
        if day >= 7:
            day += 5               # gap: days 7..11 missing, like an excluded outage
        rows += _group(f"G{i}", DAY0 + day * 86400 + (i % 30) * 2000, offsets=list(rng.uniform(600, 3000, 6)))
    groups, known = g.build_groups(_tasks(rows), DAY0 + 60 * 86400, set())
    use = groups[groups["usable"]]
    d0 = DAY0 + 17 * 86400
    model = g.fit_all(use[use["end"] < d0], known, d0)  # must not raise on the gap
    assert model["cal_c"].loc["try", "n"] > 0


def test_predict_b1_empty_known():
    train = pd.concat([_known(i, [("a", 100 + i)]) for i in range(50)], ignore_index=True)
    c, i = g.predict_b1(g.fit_b1(train), _known(1, [("a", 0)]).iloc[0:0])
    assert c.empty and i.empty


def test_calibration_keeps_p90_at_or_above_p50():
    groups = pd.DataFrame({"repo_family": ["try"] * 2})
    pred = pd.DataFrame({"p50": [100.0, 100.0], "p90": [110.0, 110.0]})
    f = pd.DataFrame({"n": [100], "f50": [3.0], "f90": [1.0]}, index=["try"])
    f.loc["__global__"] = [100, 1.0, 1.0]
    out = g.apply_calibration(pred, groups, f)
    assert (out["p90"] >= out["p50"]).all()


def test_sized_calibration_fixes_under_covered_large_bucket():
    # Family-only factors fit the (majority) small groups; large groups run 3x longer
    # relative to their raw prediction and stay under-covered. B1c** fixes that.
    rng = np.random.default_rng(2)
    n_small, n_large = 900, 100
    n_known = np.r_[np.full(n_small, 20), np.full(n_large, 300)]
    span = np.r_[rng.uniform(100, 300, n_small), rng.uniform(300, 900, n_large)]
    groups = pd.DataFrame({"repo_family": ["try"] * 1000, "n_known": n_known, "span": span})
    pred = pd.DataFrame({"p50": np.full(1000, 100.0), "p90": np.full(1000, 100.0)})
    large = n_known >= 200
    fam_only = g.apply_calibration(pred, groups, g.fit_calibration(pred, groups))
    sized_f = g.fit_calibration_sized(pred, groups)
    assert {"try", "__global__", "try|1", "try|3"} <= set(sized_f.index)
    sized = g.apply_calibration(pred, groups, sized_f)
    assert np.mean(span[large] <= fam_only["p90"][large]) < 0.5
    assert np.mean(span[large] <= sized["p90"][large]) == pytest.approx(0.9, abs=0.02)
    assert np.mean(span[~large] <= sized["p90"][~large]) == pytest.approx(0.9, abs=0.02)


def test_sized_calibration_small_bucket_falls_back_to_family():
    groups = pd.DataFrame({"repo_family": ["try"] * 120, "n_known": [20] * 100 + [300] * 20,
                           "span": [200.0] * 100 + [900.0] * 20})
    pred = pd.DataFrame({"p50": np.full(120, 100.0), "p90": np.full(120, 100.0)})
    f = g.fit_calibration_sized(pred, groups)
    assert "try|3" not in f.index  # 20 < MIN_CAL_SIZE_SAMPLES
    out = g.apply_calibration(pred, groups, f)
    fam = f.loc["try"]
    assert out["p90"].iloc[-1] == pytest.approx(100.0 * fam["f90"])
    assert out["p50"].iloc[0] == pytest.approx(100.0 * f.loc["try|1", "f50"])


def test_fit_all_predict_all_include_sized_estimator():
    rows = []
    for d in range(10):
        for i in range(30):
            rows += _group(f"g{d}_{i}", DAY0 + d * 86400 + i * 600, n=8)
    tasks = _tasks(rows)
    groups, known = g.build_groups(tasks, DAY0 + 20 * 86400, set())
    use = groups[groups["usable"]]
    model = g.fit_all(use, known, DAY0 + 10 * 86400)
    out = g.predict_all(model, use, known)
    assert "B1c**" in out and out["B1c**"]["p90"].notna().all()
    legacy = {k: v for k, v in model.items() if k != "cal_cs"}
    assert "B1c**" not in g.predict_all(legacy, use, known)


def _with_blocked(rows, gid, t0, deadline_off=86400):
    """rows + one blocked task in gid: never ran, resolved deadline-exceeded at t0 + deadline_off."""
    df = _tasks(rows + [(gid, "try", "blocked", t0 + 60, False, 1, 0, t0 + deadline_off)])
    df["last_reason"] = df["last_reason"].cat.add_categories(["deadline-exceeded"])
    b = (df["task_group_id"] == gid) & (df["normalized_name"] == "blocked")
    df.loc[b, "last_reason"] = "deadline-exceeded"
    df.loc[b, "first_pending"] = df.loc[b, "last_resolved"]
    return df


def test_blocked_mask_needs_single_never_started_deadline_run():
    t0 = DAY0 + 2 * 86400
    df = _with_blocked(_group("G1", t0), "G1", t0)
    assert g.blocked_mask(df).sum() == 1
    ran = df.copy()
    ran.loc[g.blocked_mask(df), "first_pending"] = t0 + 120  # pending earlier: it ran into the deadline
    assert g.blocked_mask(ran).sum() == 0


def test_label_ran_ignores_blocked_tasks_for_end_and_offsets():
    t0 = DAY0 + 2 * 86400
    df = _with_blocked(_group("G1", t0) + _group("Z", DAY0 + 10), "G1", t0)
    for label, span in (("all", 86400), ("ran", 1400)):
        groups, known = g.build_groups(df, data_end_ts=t0 + 10 * 86400, excluded=set(), label=label)
        gi = groups.loc[groups.index[groups["t0"] == t0][0]]
        assert gi["span"] == span and gi["usable"] and gi["n_known"] == 7
        assert gi["n_blocked"] == (1 if label == "ran" else 0)
    # fit_b1 drops the blocked task: no "blocked" key survives (and family CDF has no 24h mass)
    groups, known = g.build_groups(df, data_end_ts=t0 + 10 * 86400, excluded=set(), label="ran")
    kk = known[known["gid"].isin(groups.index[groups["usable"]])]
    kk = kk.assign(offset=kk["last_resolved"] - kk["t0"])
    m = g.fit_b1(pd.concat([kk] * 30, ignore_index=True))
    assert m["q_fam"].loc["try", 0.9] < 86400
    assert not any(k.endswith("\x1fblocked") for k in m["q_key"].index)


def test_build_groups_rejects_unknown_label():
    with pytest.raises(ValueError):
        g.build_groups(_tasks(_group("Z", DAY0 + 10)), DAY0 + 10 * 86400, set(), label="nope")


def _extract_rows(rows):
    cols = ["task_id", "requires", "dependencies", "n_runs", "n_unresolved",
            "first_pending", "last_resolved", "last_reason"]
    df = pd.DataFrame(rows, columns=cols)
    df["last_reason"] = df["last_reason"].astype("category")
    return df


def test_blocked_from_direct_transitive_and_retry_reasons():
    df = _extract_rows([
        # build failed at t=100; sign depends on it (no run); test depends on sign (no run)
        ("build", "all-completed", ["dec"], 1, 0, 10.0, 100.0, "failed"),
        ("sign", "all-completed", ["build"], 0, 0, np.nan, np.nan, None),
        ("test", "all-completed", ["sign", "tool"], 0, 0, np.nan, np.nan, None),
        ("tool", "all-completed", [], 1, 0, 5.0, 50.0, "completed"),
        # worker-shutdown is retried: not a failure
        ("flaky", "all-completed", ["dec"], 1, 0, 10.0, 60.0, "worker-shutdown"),
        ("after_flaky", "all-completed", ["flaky"], 0, 0, np.nan, np.nan, None),
        # all-resolved runs anyway
        ("summary", "all-resolved", ["build"], 0, 0, np.nan, np.nan, None),
        # expired at its deadline (never ran): blocked from its dep's failure time
        ("expired", "all-completed", ["build"], 1, 0, 86400.0, 86400.0, "deadline-exceeded"),
        # ran despite a failed dep (dep was rerun later, final = failed here): not a candidate
        ("ran", "all-completed", ["build"], 1, 0, 200.0, 300.0, "completed"),
    ])
    bf = pd.Series(g.blocked_from(df).to_numpy(), index=df["task_id"])
    assert bf["sign"] == 100.0
    assert bf["test"] == 100.0          # transitive through sign
    assert bf["expired"] == 100.0
    for t in ("build", "tool", "flaky", "after_flaky", "summary", "ran"):
        assert np.isnan(bf[t]), t


def test_blocked_from_no_candidates():
    df = _extract_rows([("a", "all-completed", [], 1, 0, 1.0, 2.0, "completed")])
    assert g.blocked_from(df).isna().all()
