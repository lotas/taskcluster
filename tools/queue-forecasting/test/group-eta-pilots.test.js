import test from 'node:test';
import assert from 'node:assert/strict';
import { pilotSummary, renderPilots } from '../src/dashboard/group-eta-pilots.js';

const pair = { task_group_id: 'a', minutes: 15, n_known: 5, ref50: 1010, ref90: 1500,
  p50_s: 1150, p90_s: 1300, guarded: 1700, age: 1100, elapsed: 1000, delay: 100 };
const label = { task_group_id: 'a', estimator: 'B1c', graph_size: 5, ran_y: 1250, mature: true };

test('score matching mature groups with remaining-time floor and separate M4 upper bound', () => {
  const s = pilotSummary([pair, { ...pair, p50_s: null }], [label])[1];
  assert.equal(s.eligible, 2);
  assert.equal(s.paired, 1);
  assert.equal(s.delay, 100);
  assert.deepEqual(s.series['B2q*'], [{ y: 250, p50: 60, p90: 500 }]);
  assert.deepEqual(s.series.C1m, [{ y: 250, p50: 150, p90: 700 }]);
  assert.equal(s.series.C1[0].p90, 300);
});

test('exclude old cache formats, incomplete, changed and late groups', () => {
  for (const changes of [{ mature: undefined }, { incomplete: true }, { graph_size: 4 }, { ran_y: 1100 }]) {
    const s = pilotSummary([pair], [{ ...label, ...changes }])[1];
    assert.equal(s.series.C1.length, 0);
    assert.equal(s.late, changes.ran_y ? 1 : 0);
  }
  assert.match(renderPilots([pair], [], null), /No mature pairs/);
});

test('initial estimates use full span and only two estimators', () => {
  const s = pilotSummary([{ ...pair, minutes: 0, elapsed: 0 }], [label])[0];
  assert.deepEqual(Object.keys(s.series), ['B1c', 'Initial']);
  assert.equal(s.series.Initial[0].y, 1250);
});
