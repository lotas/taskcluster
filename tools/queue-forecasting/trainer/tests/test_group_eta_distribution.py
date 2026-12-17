import numpy as np
import pandas as pd
import pytest

from scripts.group_eta_distribution import GRID, forecast, inverse, stacked
from scripts.group_eta_transfer import combine


def test_cdf_inversion_order_and_grid_limits():
    curve = np.linspace(0., 1., len(GRID))
    p = np.stack([curve, np.zeros_like(curve), np.ones_like(curve)])
    np.testing.assert_allclose(inverse(p, .5), [.5, GRID[-1], GRID[0]])
    result = forecast(p, np.array([120., 180., 60.]))
    assert (result["upper"] >= result["median"]).all()
    assert (result["interval"] >= 60).all()
    with pytest.raises(ValueError):
        inverse(p[:, ::-1], .5)


def test_stacked_thresholds_match_row_major_labels():
    x = np.array([[5], [7]])
    np.testing.assert_array_equal(stacked(x, np.array([[1, 2], [3, 4]])),
                                  [[5, 1], [5, 2], [7, 3], [7, 4]])


def test_no_overlapping_history_or_groups():
    a = pd.DataFrame(dict(gid=[1], day=[1], c_min=[15]))
    b = a.assign(gid=2, day=2)
    assert len(combine(a, b)) == 2
    for wrong in [b.assign(day=1), b.assign(gid=1), b.assign(other=3)]:
        with pytest.raises(ValueError):
            combine(a, wrong)
