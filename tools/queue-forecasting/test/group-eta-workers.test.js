import test from 'node:test';
import assert from 'node:assert/strict';
import { inventory } from '../scripts/group_eta_workers.js';

test('hardware inventory deduplicates workers and excludes quarantined machines from activity', async () => {
  const w = { workerGroup: 'g', workerId: 'private', lastDateActive: '2026-12-17T13:30:00Z', state: 'standalone' };
  const pages = [{ workers: [w], continuationToken: 'next' },
    { workers: [w, { ...w, workerId: 'two', quarantineUntil: '2026-12-18T00:00:00Z' }] }];
  const result = await inventory('https://example.org', async () => ({ ok: true, json: () => pages.shift() }),
    Date.parse('2026-12-17T14:00:00Z'));
  assert.equal(result.total, 2);
  assert.equal(result.active1h, 1);
  assert.equal(result.standalone, 1);
  assert.equal(result.unknownCapacity, 1);
  assert.ok(!JSON.stringify(result).includes('private'));
});

test('refuses partial results', async () => {
  await assert.rejects(inventory('https://example.org', async () => ({ ok: false, status: 403 })), /403/);
});
