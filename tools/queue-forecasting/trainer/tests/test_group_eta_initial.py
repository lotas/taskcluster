import pandas as pd

from scripts.group_eta_initial import graph_features, training_rows


def test_graph_ignores_future_releases_and_outcomes():
    tasks = pd.DataFrame({
        "gid": [1, 1, 2], "normalized_name": ["test-macos", "build-linux", "lint"],
        "created": [1, 5, 3], "t_pred": [10, 10, 9], "first_pending": [10, 11, None],
        "end": [20, 21, 22],
    })
    features = graph_features(tasks)
    assert features.released.tolist() == [1, 0]
    assert features.creation_span.tolist() == [4, 0]
    assert features.mac.tolist() == [1, 0]
    tasks.loc[1, "first_pending"] = None
    tasks["end"] = 999
    pd.testing.assert_frame_equal(features, graph_features(tasks))


def test_training_requires_gap_and_mature_outcomes():
    day = pd.Timestamp("2026-11-15")
    cutoff = day.timestamp()
    frame = pd.DataFrame({
        "day": day - pd.to_timedelta([3, 2, 4, 4], unit="D"),
        "settled": [cutoff - 1, cutoff - 1, cutoff, cutoff - 1],
        "t_pred": [1, 1, 1, cutoff],
    })
    assert training_rows(frame, day).index.tolist() == [0]


def test_initial_pilot_matches_replay_and_drops_changed_graphs():
    from scripts.group_eta_initial import GRAPH
    from scripts.group_eta_initial_replay import summarize
    from scripts.group_eta_initial_shadow import assemble

    due = pd.DataFrame(dict(task_group_id=["a", "b"], t0=0., t_pred=20., n_known=2,
                            p50=40., p90=100.))
    tasks = pd.DataFrame(dict(task_group_id=["a", "a", "a", "b"], created=[0., 20., 21., 0.],
                              normalized_name=["test-linux", "build-macos", "lint", "test"],
                              first_pending=[10., 22., None, None], n_runs=1, n_unresolved=0,
                              last_reason="completed", last_resolved=50.))
    live = assemble(due, tasks)
    replay = summarize(due, tasks)
    assert live.index.tolist() == [0]
    assert replay.complete.tolist() == [True, False]
    assert live.released.item() == 1 and live.lint.item() == 0
    pd.testing.assert_frame_equal(live[GRAPH], replay.loc[replay.complete, GRAPH], check_names=False)


def test_initial_median_only_preserves_upper_unless_crossing():
    import numpy as np

    from scripts.group_eta_initial import GRAPH
    from scripts.group_eta_initial_shadow import score

    class Model:
        def feature_name(self):
            return GRAPH

        def predict(self, rows, num_threads):
            return np.log([.5, 3.])

    rows = pd.DataFrame(1., index=[4, 6], columns=GRAPH).assign(p50=100., p90=200.)
    median, upper = score(Model(), rows)
    np.testing.assert_allclose(median, [50., 300.])
    np.testing.assert_allclose(upper, [200., 300.])
