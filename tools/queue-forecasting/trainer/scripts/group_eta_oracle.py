"""Offline-only component substitution for B2q*f1-b1.

Call diagnose() with one evaluation day's groups, known-task run rows, fitted B1,
and the already fitted checkpoint factors. Never use these predictions online.
"""
import numpy as np
import pandas as pd

from scripts import group_eta_queueaware as q


def diagnose(b1, factors, groups, runs, checkpoint_s, blocked_aware=False):
    """Return paired group predictions for each oracle and last-finisher state.

    Missing truth leaves the corresponding task prediction unchanged. Pending-wait
    substitution applies only where the baseline used its pending run model.
    """
    tau = groups.t_pred + checkpoint_s
    live = groups.index[groups.end > tau]
    groups = groups.loc[live]
    runs = runs[runs.gid.isin(live)]
    states = q.task_states(runs, tau.loc[live], blocked_aware)
    if states.empty:
        return pd.DataFrame()
    states['t0'] = states.gid.map(groups.t0)
    base = q.task_quantiles(states, b1, None, 'b1')
    final = runs.groupby('task_id', observed=True).resolved.max()
    finish = states.task_id.map(final).to_numpy(dtype=float, copy=True)
    started = states.started.to_numpy(dtype=float)
    state = states.state.to_numpy()
    queue = states.task_queue_id.astype('string').str.contains('osx-1500-m4', regex=False, na=False).to_numpy(dtype=bool)
    # The task that actually finishes last determines the reporting stratum.
    # Exclude deadline exceptions beyond the original graph's ran label.
    end = states.gid.map(groups.end).to_numpy()
    finish[finish > end] = np.nan
    truth = states.loc[finish == end].assign(finish=finish[finish == end])
    last = truth.sort_values('finish').drop_duplicates('gid', keep='last').set_index('gid').state
    results = []
    for name in ('baseline', 'pending_wait', 'running_duration', 'unscheduled_finish', 'm4_finish'):
        pred = base.copy()
        if name == 'pending_wait':
            mask = (state == 'pending') & (base.src.to_numpy() == 'pending') & np.isfinite(started)
            for col, quantile in [('p50', .5), ('p90', .9)]:
                w = q.lognormal_cond_q(states.wait_p50_s.to_numpy()[mask], states.wait_p90_s.to_numpy()[mask],
                                       (states.tau - states.pending).to_numpy()[mask], quantile)
                pred.loc[mask, col] += started[mask] - states.pending.to_numpy()[mask] - w
        else:
            mask = np.zeros(len(states), dtype=bool)
            if name == 'running_duration': mask = (state == 'running') & states.resolved.notna().to_numpy()
            if name == 'unscheduled_finish': mask = state == 'unscheduled'
            if name == 'm4_finish': mask = queue.copy()
            actual = states.resolved.to_numpy(dtype=float) if name == 'running_duration' else finish
            mask &= np.isfinite(actual)
            pred.loc[mask, ['p50', 'p90']] = np.repeat(actual[mask, None], 2, axis=1)
        agg = pred.dropna(subset=['p50']).groupby('gid')[['p50', 'p90']].max()
        raw = agg.subtract(groups.loc[agg.index, 't0'], axis=0)
        calibrated = q.calibrated(raw, groups, tau - groups.t0, factors).dropna()
        calibrated['oracle'] = name
        calibrated['last_finisher_state'] = calibrated.index.map(last)
        results.append(calibrated)
    return pd.concat(results).rename_axis('gid').reset_index()
