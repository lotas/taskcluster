import pandas as pd
import pytest

from scripts.group_eta_robustness import paired_interval, losses


def test_resample_clusters_preserves_observation_weights():
    days = pd.Series(["a"] * 3 + ["b"])
    values = pd.DataFrame({"m": [1., 1., 1., -1.]})
    result = paired_interval(values, days, 500)
    assert result.loc["m", "delta"] == .5
    assert result.loc["m", "lo"] == -1
    assert result.loc["m", "hi"] == 1
    with pytest.raises(ValueError):
        paired_interval(values.iloc[:3], days.iloc[:3])


def test_losses_enforce_order_and_floor():
    rows = pd.DataFrame({"span": [105., 700.], "e": [100., 100.]})
    result = losses(rows, pd.Series([100., 400.]), pd.Series([100., 350.]))
    assert result.w2x.tolist() == [1, 1]
    assert result.width_min.tolist() == [0, 0]
    assert result.pin90_min.tolist() == [0, 4.5]
