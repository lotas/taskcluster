// Read the two pilots independently of estimator selection. Keep manual startup
// pairs outside the prospective cohort, even after the first rows expire.
const PAIRS = `
WITH b AS (
  SELECT task_group_id, estimator, predicted_at, t0, n_known, p50_s, p90_s
  FROM queue_forecast_group_predictions_shadow
  WHERE repo_family='try' AND predicted_at >= now()-interval '7 days'
    AND predicted_at < now()-interval '20 minutes'
    AND estimator IN ('B1c','B2q*+15m','B2q*+30m','B2q*+60m','B2q*+120m')
)
SELECT b.task_group_id, 0 AS minutes, b.n_known, b.p50_s AS ref50, b.p90_s AS ref90,
       x.p50_s, x.p90_s, NULL::float8 AS guarded, 0::float8 AS elapsed,
       extract(epoch FROM x.predicted_at-b.predicted_at)::float8 AS delay,
       extract(epoch FROM x.predicted_at-b.t0)::float8 AS age
FROM b LEFT JOIN queue_forecast_initial_shadow x ON x.task_group_id=b.task_group_id
  AND x.baseline_at=b.predicted_at AND x.model_version='initial-v1-b50265d354ed9963'
WHERE b.estimator='B1c' AND b.predicted_at >= '2026-12-17 16:24:57Z'
UNION ALL
SELECT b.task_group_id, c.minutes, b.n_known, b.p50_s, b.p90_s, x.p50_s, x.p90_s, x.m4_p90_s,
       extract(epoch FROM x.checkpoint_at-b.t0)::float8,
       extract(epoch FROM x.predicted_at-b.predicted_at)::float8,
       extract(epoch FROM x.predicted_at-b.t0)::float8
FROM b JOIN (VALUES (15),(30),(60),(120)) c(minutes) ON b.estimator='B2q*+'||c.minutes||'m'
LEFT JOIN queue_forecast_c1_shadow x ON x.task_group_id=b.task_group_id AND x.c_min=c.minutes
  AND x.baseline_at=b.predicted_at AND x.model_version='c1-v1-3a9c9eca8508c000'
WHERE b.predicted_at >= '2026-12-17 15:33:47Z'
`;

export async function queryPilotPairs(pool) {
  return (await pool.query(PAIRS)).rows;
}

export function pilotSummary(pairs, scored) {
  // Reuse daily scorecard labels. Cache entries predating these fields cannot qualify.
  const labels = new Map(scored.filter(s => s.estimator === 'B1c' && s.mature && !s.incomplete)
    .map(s => [s.task_group_id, s]));
  return [0, 15, 30, 60, 120].map(minutes => {
    const eligible = pairs.filter(p => p.minutes === minutes);
    const paired = eligible.filter(p => p.p50_s != null);
    const series = minutes ? { 'B2q*': [], C1: [], C1m: [] } : { B1c: [], Initial: [] };
    let late = 0;
    for (const p of paired) {
      const s = labels.get(p.task_group_id);
      if (!s || s.graph_size !== p.n_known || !(s.ran_y > p.elapsed)) continue;
      if (s.ran_y <= p.age) {
        late++;
        continue;
      }
      const remaining = value => minutes ? Math.max(60, value - p.elapsed) : value;
      const row = (median, upper) => ({ y: remaining(s.ran_y), p50: remaining(median), p90: remaining(upper) });
      series[minutes ? 'B2q*' : 'B1c'].push(row(p.ref50, p.ref90));
      series[minutes ? 'C1' : 'Initial'].push(row(p.p50_s, p.p90_s));
      if (minutes) series.C1m.push(row(p.p50_s, p.guarded));
    }
    const delay = paired.length ? Math.round(paired.reduce((sum, p) => sum + p.delay, 0) / paired.length) : null;
    return { minutes, eligible: eligible.length, paired: paired.length, delay, late, series };
  });
}

export function renderPilots(pairs, scored, metrics) {
  if (!pairs) return '';
  const summary = pilotSummary(pairs, scored);
  const label = minutes => minutes ? '+' + minutes + ' min' : 'Initial';
  const rows = summary.map(s => `<tr><td>${label(s.minutes)}</td><td>${s.paired} / ${s.eligible}</td>
    <td>${s.delay == null ? '—' : s.delay + ' s'}</td><td>${s.late}</td></tr>`).join('');
  const scores = summary.flatMap(s => Object.entries(s.series).filter(([, values]) => values.length)
    .map(([name, values]) => {
      const m = metrics(values);
      return `<tr><td>${label(s.minutes)}</td><td>${name}</td><td>${m.n}</td>
       <td>${(m.w2x * 100).toFixed(1)}%</td><td>${(m.mae / 60).toFixed(1)}</td>
       <td>${(m.cov90 * 100).toFixed(1)}%</td><td>${(m.pin90 / 60).toFixed(1)}</td></tr>`;
    })).join('');
  return `<h2>Live try pilots · last 7 days</h2>
    <p>Initial adjusts the B1c median. C1 estimates remaining time. C1m can raise its upper bound during M4 congestion.
    These internal comparisons do not change served forecasts.</p>
    <div class="meta">Counts exclude startup tests and the latest 20 minutes. Delay is the mean time after the baseline.
    Late counts include only mature, matched groups that finished before the pilot wrote its estimate.</div>
    <table class="metrics"><thead><tr><th>Checkpoint</th><th>Paired / eligible</th><th>Added delay</th><th>Late</th></tr></thead><tbody>${rows}</tbody></table>
    <div class="meta">Daily scores use complete, matching graphs at least 72 hours old and exclude late estimates.
    Initial scores use total duration. Later scores use remaining time with a one-minute floor.</div>
    ${scores ? `<div style="overflow-x:auto"><table class="metrics"><thead><tr><th>Checkpoint</th><th>Model</th>
    <th>Pairs</th><th>Within 2×</th><th>MAE (min)</th><th>P90 coverage</th><th>P90 loss (min)</th>
    </tr></thead><tbody>${scores}</tbody></table></div>` : '<p>No mature pairs to score yet.</p>'}`;
}
