# Capacity signals for Group ETA

Reviewed 2026-12-17 against the local Taskcluster branch and available upstream source. This is an offline research note. The Firefox CI deployment, permissions and live payloads could not be verified from this session. No new polling job was installed.

## What to use first

For hardware, keep observing starts by priority and claimed work. Count workers separately if a deployment exposes them. A worker can run multiple tasks. A machine with recent activity might be offline now, and a queued task may never start. None of these counts alone gives the number of free slots.

For a managed pool, compare running capacity, requests in flight, stopping capacity and claims. A newly requested machine takes time to boot. Use historical transition delays to estimate when it can take work.

## Read-only API inventory

The following names refer to [Queue](https://github.com/taskcluster/taskcluster/blob/main/services/queue/src/api.js) and [Worker Manager](https://github.com/taskcluster/taskcluster/blob/main/services/worker-manager/src/api.js) methods. Availability and scopes depend on deployment. In the local checkout see [Queue](../../services/queue/src/api.js), [Worker Manager](../../services/worker-manager/src/api.js), and [the worker lookup](../../services/worker-manager/src/data.js).

| Method | Information | Suggested use |
|---|---|---|
| Queue `taskQueueCounts` | Approximate pending and claimed counts together | [The collector](src/collector.js) already requests these. [The queue counter](src/queue-counts.js) stores only pending counts. Capture both from the same successful response for sampled queues if live comparison is approved. |
| Queue `listPendingTasks` | Paged task definitions, run IDs and insertion times | Check priority mix, oldest queue age and reordering on a small sample. Pagination order alone does not determine which task will start next. |
| Queue `listClaimedTasks` | Claim time, worker group and ID, task and run | Count distinct busy workers and simultaneous claims per worker. Compare aggregate counts with the existing local run sample. Avoid persisting task definitions or worker IDs for this check. |
| Queue `listTaskGroup`, `listDependentTasks` | Group membership and downstream relationships | Check a small graph reconstruction. For bulk offline analysis use the already collected dependency arrays. Exclude tasks created after the initial forecast. |
| Worker Manager `listWorkers` | Paged worker activity, quarantine, state, latest task, capacity | First worker inventory to check for hardware. Include standalone workers when querying. Deduplicate by pool, worker group and worker ID. Count activity in multiple trailing windows, e.g. 1h and 6h. |
| Worker Manager `workerPoolStats`, `listWorkerPoolsStats` | Managed capacity by state, with launch configurations on the former | [Worker counter](src/worker-counter.js) already polls the aggregate. Running capacity may differ from current capacity. Check the breakdown for cold starts. |
| Worker Manager `listWorkersForWorkerPool` | Workers for an existing managed pool, with state filters | Check launch-to-running delays for dynamic pools. This method requires the pool to exist. |
| Worker Manager `workerPoolErrorStats`, `listWorkerPoolErrors` | Failure summaries and recent errors | Use as coarse incident indicators for managed pools. Reconstructed historical features must respect error observation times. |

### Hardware inventory caveats

The Worker Manager worker listing is experimental. Its path is `GET /api/worker-manager/v1/provisioners/{provisionerId}/worker-types/{workerType}/workers`. For the M4 example the two parameters are `releng-hardware` and `gecko-t-osx-1500-m4`. It requires the corresponding worker listing scope. Do not filter only to running workers when investigating standalone hardware. In the upstream implementation a missing state can become `standalone`, missing capacity can become zero, and a missing provider can become `none`. Treat zero as unknown for that case. Exclude workers quarantined at the checkpoint. The [local Queue schema](../../services/queue/schemas/v1/list-workers-response.yml) describes a lag of up to half an hour for activity, so avoid treating it as a real-time heartbeat. The older Queue `listWorkers` method is deprecated.

The [local scheduling SQL](../../db/versions/0093.yml) orders visible work by priority then insertion time. A task temporarily hidden while being claimed, a retry or a later priority change can invalidate a position estimate. Our recorded priority is the value at pending. The offline position experiment uses deterministic tie-breaking, not an observed dispatch sequence.

## How to compare without disturbing the live service

1. Reuse the existing queue-count response on the current refresh cadence. Preserve source, observation timestamp, freshness, and missingness. Avoid expanding the set of queues polled.
2. Align counts to the last available checkpoint sample. The current hardware series counts local started, unresolved runs every five minutes. Compare that series to sampled API counts before changing the source. Missing samples must stay missing.
3. For any approved inventory probe, bound requests, process continuation tokens sequentially and flag partial pages. Never treat partial results as total capacity.
4. Validate on complete calendar days separated into quiet, rising, saturated and recovering conditions. Retain a later untouched incident as the final test. Evaluate actual ETAs separately from task start-rate prediction.

As of this review the local tracking ref dates to April 28. The available upstream API files were checked independently. No fetch, rebase, service restart or credential change was made.

## December 17 pilot

Run `node scripts/group_eta_workers.js` once from tools/queue-forecasting for an anonymous M4 inventory. It uses the Firefox CI root by default, requests up to five pages, deduplicates worker identities in memory, excludes quarantined workers from activity and prints aggregate counts only. No periodic worker polling is installed. The sandbox could not resolve the deployment hostname, so availability and scopes remain unverified. Compare 1h and 6h active counts against task starts and claims. Record missing data separately and avoid interpreting worker totals as free slots.

The [shadow pilot](group-eta-shadow.md) includes an opt-in M4 sampler for pending and claimed counts from the same existing API response. Keep it separate from counts reconstructed by the worker counter. Compare aligned timestamps and quantify stale or absent samples before using these inputs for prediction.
