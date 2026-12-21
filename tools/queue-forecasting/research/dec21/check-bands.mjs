// Offline equivalence check against the unmodified dashboard. Run from the
// queue-forecasting directory, passing an isolated patched tree as argv[2].
import { readFileSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { resolve } from 'node:path';
import assert from 'node:assert/strict';
import vm from 'node:vm';

const { groupedBands } = await import(resolve(process.argv[2], 'src/dashboard/grouped-bands.js'));
const source = readFileSync('src/dashboard-gen.js', 'utf8');
const original = {};
vm.runInNewContext(source.slice(source.indexOf('function bandCountsSql'),
  source.indexOf('const WAIT_DURATION_BUCKET_SQL')), original);
const db = new DatabaseSync(':memory:');
db.exec(`
  CREATE TABLE queue_forecast_run_predictions(task_id,run_id,wait_p50_s,wait_p90_s,run_p50_s,run_p90_s,input_features);
  CREATE TABLE queue_forecast_task_runs(task_id,run_id,wait_duration_s,run_duration_s,reason_resolved,priority_at_pending,resolved_at);
`);
const p = db.prepare('INSERT INTO queue_forecast_run_predictions VALUES (?,0,?,?,?,?,?)');
const r = db.prepare('INSERT INTO queue_forecast_task_runs VALUES (?,0,?,?,?,?,?)');
const samples = [null, '', 0, 9, 10, 99, 100, 999, 1000, 9999, 10000];
for (let i = 0; i < 110; i++) {
  const baselines = {
    wait: { level: i % 3 ? 'queue' : null, sample_size: samples[i % samples.length] },
    duration: { level: 'task', sample_size: samples.at(-1 - i % samples.length) },
  };
  p.run(i, i % 7 ? 5 : null, 10, 20, i % 5 ? 40 : null, i % 13 ? JSON.stringify({ baselines }) : null);
  r.run(i, i % 12, i % 9 ? i : null, ['completed', 'failed', null][i % 3],
    i % 2 ? 'low' : null, i % 17 ? 1 : null);
}

// SQLite has no GROUPING SETS. Expand to equivalent single-key GROUP BYs.
// This exercises projections, aliases, filters and ordering, not the PG plan.
const pool = { async query(sql) {
  sql = sql.replaceAll('::bigint', '').replaceAll('NULLIF(', 'CAST(NULLIF(')
    .replaceAll(",'')", ",'') AS INTEGER)").replace(/AND r.resolved_at >= now\(\).*$/m, '');
  if (!sql.includes('GROUPING SETS')) return { rows: db.prepare(sql).all() };
  const rows = [];
  for (const [, col] of sql.matchAll(/WHEN GROUPING\((d\d+)\)/g)) {
    const query = sql.replace(/GROUPING\((d\d+)\)/g, (_, key) => key === col ? '0' : '1')
      .replace(/COALESCE\(d0, .*?\) AS dim/, col + ' AS dim')
      .replace(/GROUP BY GROUPING SETS .*/, 'GROUP BY ' + col);
    rows.push(...db.prepare(query).all());
  }
  return { rows };
} };
for (const empty of [false, true]) {
  if (empty) db.exec('DELETE FROM queue_forecast_task_runs');
  const actual = await groupedBands(pool, 30, original.bandCountsSql);
  for (const [key, rows] of Object.entries(actual)) {
    const name = key.replace('aggBy', 'queryAggregationsBy').replace(/Sample$/, 'SampleSize');
    const expected = await original[name](pool, 30);
    assert.deepEqual(rows, expected.map(row => ({ ...row })), key);
  }
}
console.log('Six dashboard dimensions matched on populated and empty fixtures.');
