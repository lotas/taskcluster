// Optional M4 pilot. Copy actual API observations before Pulse adjusts the counter.
export function queueSamples(pool, logError, now = () => new Date()) {
  const latest = new Map();
  let writing = false;
  function record(queue, counts) {
    if (!queue.includes('osx-1500-m4')) return;
    const { pendingTasks, claimedTasks } = counts;
    if (![pendingTasks, claimedTasks].every(n => Number.isSafeInteger(n) && n >= 0)) return;
    if (latest.size < 64 || latest.has(queue)) latest.set(queue, [now(), queue, pendingTasks, claimedTasks]);
  }
  async function flush() {
    if (writing || !latest.size) return;
    writing = true;
    const rows = [...latest.values()];
    latest.clear();
    try {
      await pool.query(`INSERT INTO queue_forecast_api_counts
        (sampled_at, task_queue_id, pending_tasks, claimed_tasks)
        SELECT * FROM unnest($1::timestamptz[], $2::text[], $3::int[], $4::int[])
        ON CONFLICT DO NOTHING`, [0, 1, 2, 3].map(i => rows.map(row => row[i])));
    } catch (err) {
      logError('queue-counts', `Skipped API samples: ${err.message}`);
    } finally {
      writing = false;
    }
  }
  return { record, flush };
}
