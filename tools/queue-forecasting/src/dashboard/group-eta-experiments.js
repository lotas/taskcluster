import fs from 'node:fs';

const historyUrl = new URL('./group-eta-experiments.json', import.meta.url);
const text = value => String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
const percent = x => (100 * x).toFixed(1) + '%';

function renderStudy(study, index) {
  const { title, date, sample, kind, finding, rows } = study;
  const reference = rows[0];
  const body = rows.map((row, i) => {
    const delta = row.mae - reference.mae;
    const change = i ? (delta > 0 ? '+' : '') + delta.toFixed(1) : '—';
    return `<tr><td>${text(row.name)}</td><td class="r">${percent(row.w2x)}</td>
      <td class="r">${row.mae.toFixed(1)}</td><td class="r">${change}</td>
      <td class="r">${percent(row.cov90)}</td><td class="r">${row.pin90.toFixed(1)}</td></tr>`;
  }).join('');
  const checkpoints = study.checkpoints?.map(row => {
    const passes = row.w2x >= 0.6 && row.cov90 >= 0.85 && row.cov90 <= 0.93;
    return `<div><span class="badge badge-${passes ? 'ok' : 'warn'}">+${text(row.minutes)} min</span>
      ${percent(row.w2x)} within 2× · ${percent(row.cov90)} coverage · n=${text(row.n)}</div>`;
  }).join('') || '';
  return `<details class="manifest-card"${index === 0 ? ' open' : ''}>
    <summary style="cursor:pointer"><span class="badge badge-blue">${text(kind)}</span>
    <strong>${text(title)}</strong> · ${text(date)}</summary>
    <p>${text(finding)}</p><div class="meta">${text(sample)} · ${study.n.toLocaleString('en-US')} checkpoint observations</div>
    <div style="overflow-x:auto"><table class="metrics">
    <thead><tr><th>Estimate</th><th class="r">Within 2× ↑</th><th class="r">MAE ↓</th>
    <th class="r">Δ MAE vs first row</th><th class="r">P90 coverage</th><th class="r">P90 loss ↓</th></tr></thead>
    <tbody>${body}</tbody></table></div>
    ${checkpoints ? `<strong>${text(study.checkpoints[0].name)} by checkpoint</strong>
    <div style="display:flex;gap:12px;flex-wrap:wrap;margin-top:6px">${checkpoints}</div>` : ''}
    </details>`;
}

// Read on each static page build so a new result needs no additional DB work.
export function renderExperiments(url = historyUrl) {
  try {
    const history = JSON.parse(fs.readFileSync(url, 'utf8'));
    return `<section id="experiments"><h2>Remaining time experiments · try</h2>
      <p><strong>Decision</strong> · ${text(history.decision)}</p>
      <div class="meta">Offline estimates at +15, +30, +60 and +120 minutes. Each table compares the same observations.
      MAE and P90 pinball loss are in minutes. Negative Δ MAE means less error.
      Targets at each checkpoint are ≥60% within 2× and 85–93% P90 coverage.
      Pooled results can hide misses at individual checkpoints.</div>
      ${history.studies.map(renderStudy).join('')}
      <p><strong>Next experiment</strong> · ${text(history.next)}</p></section>`;
  } catch (err) {
    console.warn('[dashboard-gen] group experiment history unavailable', err.message);
    return '<p id="experiments" class="muted">Experiment history unavailable.</p>';
  }
}
