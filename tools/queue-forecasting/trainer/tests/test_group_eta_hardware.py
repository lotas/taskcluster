import numpy as np
import pandas as pd

from scripts.group_eta_hardware import variants


def test_backlog_tail_is_gated_and_never_shortens_baseline():
    rows = pd.DataFrame(dict(
        p50=1500, p90=3000, e=900, combined_p50=1300, combined_p90=2500,
        protected_p50=1400, protected_p90=3000, m4_pressure_other_pending_count=2500,
        capacity_pending_very_low=2000, capacity_claimed_tasks=[200, 201, 0, np.nan, 150, 160],
        capacity_starts_very_low_30m=200, capacity_starts_very_low_120m=[1000]*5 + [0],
        m4_pending_count=[1, 1, 1, 1, 0, 1], ahead_same=[500, 1, 1, 1, 1, 0]))
    results = {name: (median, tail) for name, median, tail in variants(rows)}
    median, tail = results["backlog-claims"]
    assert median.eq(1400).all()
    assert tail.tolist() == [15300, 3000, 3000, 3000, 3000, 86400]
    assert results["position-claims"][1].tolist() == [4500, 3000, 3000, 3000, 3000, 3000]
    assert results["median-only"][1].equals(rows.p90)
