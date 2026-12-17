import pandas as pd
import pytest

from scripts.group_eta_meta import join_features, summary, walk_forward


def test_walk_forward_embargo_maturity_and_gid_exclusion():
    rows = pd.DataFrame(
        {
            "day": pd.to_datetime(["2026-11-24", "2026-11-24", "2026-11-24", "2026-11-25",
                                   "2026-11-27", "2026-11-27"]),
            "gid": [1, 2, 3, 4, 3, 3],
            "span": [7200, 3 * 86400, 7200, 7200, 7200, 7200],
        }
    )

    [(day, train, test)] = walk_forward(rows)

    assert day == pd.Timestamp("2026-11-27")
    assert rows.index[train].tolist() == [0]
    assert rows.index[test].tolist() == [4, 5]


def test_summary_scores_remaining_time_with_floor():
    rows = pd.DataFrame(
        {
            "c_min": [15, 30],
            "estimator": ["baseline", "baseline"],
            "e": [900, 1800],
            "span": [920, 2100],
            "p50": [900, 1900],
            "p90": [930, 2040],
        }
    )

    scores = summary(rows).set_index("c_min")
    assert scores.loc[15, "mae_min"] == 0.0
    assert scores.loc["all", "n"] == 2
    assert scores.loc["all", "w2x"] == 0.5
    assert scores.loc["all", "cov90"] == 0.5
    assert scores.loc["all", "pinball90_min"] == pytest.approx(0.45)
    assert scores.loc["all", "mae_min"] == pytest.approx(100 / 60)


def test_join_features_preserves_rows_and_rejects_duplicate_keys():
    rows = pd.DataFrame({"gid": [4, 4], "c_min": [15, 30]})
    extra = pd.DataFrame({"gid": [4, 9], "c_min": [30, 15], "queue_wait": [123, 456]})

    joined, columns, matched = join_features(rows, extra)

    pd.testing.assert_frame_equal(joined[rows.columns], rows)
    assert columns == ["queue_wait"]
    assert matched == 1
    assert pd.isna(joined.loc[0, "queue_wait"])
    assert joined.loc[1, "queue_wait"] == 123
    with pytest.raises(pd.errors.MergeError):
        join_features(rows, pd.concat([extra, extra], ignore_index=True))


def test_ablation_blocks_and_hybrid_alignment():
    from scripts.group_eta_ablate import hybrid, variants

    blocks = dict(variants(["state_n", "m4_n", "queue_max", "progress_age"]))
    assert blocks["state+queue"] == ["state_n", "queue_max"]
    assert len(blocks["all"]) == 4
    model = pd.DataFrame(dict(day=[1, 1], gid=[1, 2], c_min=[15, 15], p50=[7, 9],
                              p90=[11, 12], estimator=["test", "test"]))
    ref = model.assign(p90=[8, 6]).iloc[::-1]
    assert hybrid(model, ref).p90.tolist() == [8, 9]
    with pytest.raises(ValueError, match="missing reference"):
        hybrid(model, ref.iloc[:1])


def test_protect_m4_only_unfinished_and_restore_both_quantiles():
    from scripts.group_eta_ablate import protect_m4

    model = pd.DataFrame(dict(day=[1, 1], gid=[1, 2], c_min=[15, 15], p50=[7, 9],
                              p90=[11, 12], estimator=["test", "test"],
                              m4_pending_count=[1, 0], m4_resolved_count=[0, 1],
                              m4_running_count=[0, 0], m4_unscheduled_count=[0, 0]))
    ref = model.assign(p50=[2, 3], p90=[6, 10]).iloc[::-1]
    result = protect_m4(model, ref)
    assert result.p50.tolist() == [2, 9]
    assert result.p90.tolist() == [6, 10]
