import datetime as dt

import numpy as np
import pandas as pd
import pytest

from scripts.group_eta_historical import CALIBRATED, RAW, match_fingerprints, reconstruct
from scripts.group_eta_meta import load_predictions


def test_reconstruct_historical_baseline(tmp_path):
    common = dict(day=dt.date(2026, 10, 8), c_min=15, repo_family="try", e=1200, n_known=20, span=2400)
    source = tmp_path / "old.parquet"
    pd.DataFrame([
        dict(common, gid=3, estimator=RAW, p50=1300, p90=1600),
        dict(common, gid=3, estimator=CALIBRATED, p50=1400, p90=1500),
        dict(common, gid=4, estimator=RAW, p50=1200, p90=np.nan),
        dict(common, gid=4, estimator=CALIBRATED, p50=np.nan, p90=1210),
        dict(common, gid=5, estimator=CALIBRATED, p50=1250, p90=1700),
        dict(common, gid=6, estimator=RAW, p50=1250, p90=1650),
        dict(common, gid=7, estimator=RAW, p50=1250, p90=1650, repo_family="autoland"),
        dict(common, gid=8, estimator=CALIBRATED, p50=1400, p90=np.nan),
    ]).to_parquet(source, index=False)
    target = tmp_path / "new.parquet"
    reconstruct(source).to_parquet(target, index=False)
    result = load_predictions(target)
    assert result[["gid", "p50", "p90"]].values.tolist() == [
        [3, 1400, 1600], [4, 1200, 1260], [5, 1250, 1700], [6, 1200, 1650], [8, 1400, 1400],
    ]


def test_fingerprint_match_requires_unique_candidates():
    observed = pd.DataFrame({
        "gid": [8], "n_known": [20], "span_ms": [2400000], "initial_e_ms": [300000],
        "span": [2400], "initial_e": [300],
    })
    assert match_fingerprints(observed, observed.assign(gid=19)).to_dict() == {8: 19}
    ambiguous = pd.concat([observed.assign(gid=19), observed.assign(gid=20)])
    with pytest.raises(ValueError, match="unique cache match"):
        match_fingerprints(observed, ambiguous)
    with pytest.raises(ValueError, match="unique cache match"):
        match_fingerprints(observed, observed.assign(span=2400.0004))
