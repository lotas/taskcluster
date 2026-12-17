import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { renderExperiments } from '../src/dashboard/group-eta-experiments.js';

const history = JSON.parse(fs.readFileSync(new URL('../src/dashboard/group-eta-experiments.json', import.meta.url)));

test('experiment records compare numeric results with the in-flight reference', () => {
  assert.ok(history.next && history.decision && history.studies.length);
  for (const study of history.studies) {
    assert.ok(study.n > 0 && study.title && study.finding && study.sample);
    assert.equal(study.rows[0].name, 'B2q* baseline');
    assert.ok(study.rows.length >= 2);
    for (const row of study.rows) {
      for (const rate of [row.w2x, row.cov90]) {
        assert.ok(Number.isFinite(rate) && rate >= 0 && rate <= 1);
      }
      for (const loss of [row.mae, row.pin90]) {
        assert.ok(Number.isFinite(loss) && loss >= 0);
      }
    }
  }
});

test('renders the latest study open and separates diagnostic results', () => {
  const html = renderExperiments();
  assert.equal(html.match(/<details /g).length, history.studies.length);
  assert.match(html, /<details class="manifest-card" open>/);
  assert.match(html, /Diagnostic only/);
  assert.match(html, /−27.8|-27.8/);
  assert.doesNotMatch(html, /NaN|undefined/);
});
