import test from 'node:test';
import assert from 'node:assert/strict';
import { queueSamples } from '../src/queue-samples.js';

test('M4 only, newest pair per sync, preserves zero and skips missing', async () => {
  const calls = [];
  const samples = queueSamples({ query: async (_, args) => calls.push(args) }, assert.fail, () => 42);
  const q = 'hardware/osx-1500-m4';
  samples.record('linux', { pendingTasks: 3, claimedTasks: 4 });
  samples.record(q, { pendingTasks: 3, claimedTasks: 4 });
  samples.record(q, { pendingTasks: 0, claimedTasks: 8 });
  samples.record(q, { pendingTasks: 1 });
  await samples.flush();
  await samples.flush();
  assert.deepEqual(calls, [[[42], [q], [0], [8]]]);
});

test('failed writes do not block future observations', async () => {
  let errors = 0;
  const s = queueSamples({ query: async () => { throw Error('offline'); } }, () => errors++);
  for (let i = 0; i < 2; i++) {
    s.record('osx-1500-m4', { pendingTasks: i, claimedTasks: 1 });
    await s.flush();
  }
  assert.equal(errors, 2);
});
