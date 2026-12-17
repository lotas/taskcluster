// Anonymous, one-pool smoke test. Only aggregate counts leave this process.
import { pathToFileURL } from 'node:url';

export async function inventory(root, get = fetch, now = Date.now()) {
  const url = new URL('/api/worker-manager/v1/provisioners/releng-hardware/worker-types/gecko-t-osx-1500-m4/workers', root);
  const workers = new Map();
  const tokens = new Set();
  let pages = 0;
  for (;;) {
    if (++pages > 5) throw Error('Inventory exceeds five pages, refusing partial counts');
    const res = await get(url, { signal: AbortSignal.timeout(8000), redirect: 'error' });
    if (!res.ok) throw Error(`Worker Manager HTTP ${res.status}`);
    const page = await res.json();
    for (const w of page.workers) {
      if (!w.workerGroup || !w.workerId) throw Error('Missing worker identity');
      const id = JSON.stringify([w.workerGroup, w.workerId]);
      workers.set(id, w);
    }
    if (!page.continuationToken) break;
    if (tokens.has(page.continuationToken)) throw Error('Repeated continuation token');
    tokens.add(page.continuationToken);
    url.searchParams.set('continuationToken', page.continuationToken);
  }
  const summary = { sampledAt: new Date(now).toISOString(), pages, total: workers.size,
    quarantined: 0, standalone: 0, unknownCapacity: 0, unknownActivity: 0, active1h: 0, active6h: 0 };
  for (const w of workers.values()) {
    if (Date.parse(w.quarantineUntil) > now) {
      summary.quarantined++;
      continue;
    }
    if (w.state === 'standalone') summary.standalone++;
    if (!(w.capacity > 0)) summary.unknownCapacity++;
    const age = now - Date.parse(w.lastDateActive);
    if (!Number.isFinite(age) || age < 0) summary.unknownActivity++;
    else {
      if (age <= 3600000) summary.active1h++;
      if (age <= 21600000) summary.active6h++;
    }
  }
  return summary;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  console.log(JSON.stringify(await inventory(process.env.TASKCLUSTER_ROOT_URL || 'https://firefox-ci-tc.services.mozilla.com')));
}
