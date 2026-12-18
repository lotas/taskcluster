/**
 * Dashboard generator — queries Postgres + reads trainer manifests,
 * writes a static index.html + status.html to OUTPUT_DIR every INTERVAL_MS.
 */
import pg from 'pg';
import { queryPilotPairs, renderPilots } from './dashboard/group-eta-pilots.js';
import { renderExperiments } from './dashboard/group-eta-experiments.js';
import fs from 'fs';
import path from 'path';
import { fileURLToPath } from 'url';
import { pickEstimator, isStaticEstimator } from './scorer/group-eta.js';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = path.join(__dirname, '..');
const OUTPUT_DIR = process.env.DASHBOARD_OUTPUT_DIR || path.join(PROJECT_ROOT, 'dashboard-out');
const MODELS_DIR = path.join(PROJECT_ROOT, 'trainer', 'data', 'models');
const INTERVAL_MS = parseInt(process.env.DASHBOARD_INTERVAL_MS || '3600000', 10); // 1 hour
const AGGREGATIONS_WINDOW_DAYS = parseInt(process.env.AGGREGATIONS_WINDOW_DAYS || '30', 10);
const AGGREGATIONS_REFRESH_MS = parseInt(process.env.DASHBOARD_AGGREGATIONS_INTERVAL_MS || '21600000', 10); // 6 hours
const DAILY_HEALTH_WINDOW_DAYS = parseInt(process.env.DAILY_HEALTH_WINDOW_DAYS || '60', 10);
// Heavy cached stats (aggregations, shadow, group-ETA scorecard) refresh once a day,
// on the first hourly cycle after this UTC hour; set it to '' to fall back to the
// per-cache *_INTERVAL_MS ages. 10:00Z keeps clear of the group-eta fit (07:15Z),
// the Wed walk-forward (00:00Z, ~6h) and the Tue weekly report (06:00Z).
const HEAVY_DAILY_UTC_HOUR = (process.env.DASHBOARD_HEAVY_DAILY_UTC_HOUR ?? '10') === ''
  ? null : parseInt(process.env.DASHBOARD_HEAVY_DAILY_UTC_HOUR ?? '10', 10);
const AGGREGATIONS_CACHE_VERSION = 1;
const AGGREGATIONS_CACHE_PATH = path.join(OUTPUT_DIR, 'aggregations-cache.json');

// Per-query timing. Dashboard queries run sequentially so their repeated large
// scans cannot compete for PostgreSQL work_mem/temp space. This also makes each
// duration the query's actual runtime rather than time spent queued in a pool.
function timed(label, promise) {
  const t0 = Date.now();
  return promise.then(
    (result) => {
      console.log(`[dashboard-gen] ${label}: ${((Date.now() - t0) / 1000).toFixed(1)}s`);
      return result;
    },
    (err) => {
      console.log(`[dashboard-gen] ${label} FAILED after ${((Date.now() - t0) / 1000).toFixed(1)}s: ${err.message}`);
      throw err;
    },
  );
}

function formatInterval(ms) {
  const totalSeconds = Math.round(ms / 1000);
  if (totalSeconds % 3600 === 0) return `${totalSeconds / 3600}h`;
  if (totalSeconds % 60 === 0) return `${totalSeconds / 60}m`;
  return `${totalSeconds}s`;
}
const DATABASE_URL = process.env.DATABASE_URL || 'postgresql://postgres@localhost:5433/forecasting';

// Generic JSON result cache for slow historical queries (aggregations, shadow).
// `spec` = { label, path, version, windowDays, refreshMs, compute(pool), isValid?(data) }.

// Start of the current daily refresh period: today's HEAVY_DAILY_UTC_HOUR:00Z,
// or yesterday's if that hour has not come yet. Null when daily mode is off.
function dailyBoundaryMs(nowMs = Date.now()) {
  if (HEAVY_DAILY_UTC_HOUR == null) return null;
  const d = new Date(nowMs);
  let b = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate(), HEAVY_DAILY_UTC_HOUR);
  if (b > nowMs) b -= 86400 * 1000;
  return b;
}

function refreshScheduleText(refreshMs) {
  return HEAVY_DAILY_UTC_HOUR == null
    ? `every ${formatInterval(refreshMs)}`
    : `daily after ${String(HEAVY_DAILY_UTC_HOUR).padStart(2, '0')}:00Z`;
}
function readResultCache(spec) {
  if (!fs.existsSync(spec.path)) return null;

  try {
    const cache = JSON.parse(fs.readFileSync(spec.path, 'utf8'));
    const generatedAtMs = Date.parse(cache.generatedAt);
    if (cache.version !== spec.version ||
        cache.windowDays !== spec.windowDays ||
        !Number.isFinite(generatedAtMs) ||
        !cache.data || typeof cache.data !== 'object' ||
        (spec.isValid && !spec.isValid(cache.data))) {
      console.warn(`[dashboard-gen] ignoring incompatible ${spec.label} cache`);
      return null;
    }
    return { ...cache, generatedAtMs };
  } catch (err) {
    console.warn(`[dashboard-gen] ignoring unreadable ${spec.label} cache: ${err.message}`);
    return null;
  }
}

function writeResultCache(spec, result) {
  fs.mkdirSync(path.dirname(spec.path), { recursive: true });
  const tmpPath = `${spec.path}.${process.pid}.tmp`;
  const cache = {
    version: spec.version,
    windowDays: spec.windowDays,
    generatedAt: result.generatedAt,
    data: result.data,
  };
  fs.writeFileSync(tmpPath, JSON.stringify(cache));
  fs.renameSync(tmpPath, spec.path);
}

async function getCachedResult(pool, spec) {
  const cached = readResultCache(spec);
  const cacheAgeMs = cached ? Date.now() - cached.generatedAtMs : null;
  const boundary = dailyBoundaryMs();
  const fresh = cached && cacheAgeMs >= 0 &&
    (boundary == null ? cacheAgeMs < spec.refreshMs : cached.generatedAtMs >= boundary);
  if (fresh) {
    console.log(
      `[dashboard-gen] using ${spec.label} cache from ${cached.generatedAt} ` +
      `(age ${formatInterval(cacheAgeMs)})`,
    );
    return cached;
  }

  console.log(`[dashboard-gen] ${spec.label} cache is missing or stale; refreshing`);
  try {
    const refreshed = await spec.compute(pool);
    try {
      writeResultCache(spec, refreshed);
    } catch (err) {
      console.warn(`[dashboard-gen] could not persist ${spec.label} cache: ${err.message}`);
    }
    return refreshed;
  } catch (err) {
    if (!cached) throw err;
    console.warn(
      `[dashboard-gen] ${spec.label} refresh failed; using stale cache from ` +
      `${cached.generatedAt}: ${err.message}`,
    );
    return cached;
  }
}

// ─── DB Queries ──────────────────────────────────────────────────────────────

// Row counts are planner estimates (pg_class.reltuples, refreshed by autovacuum/
// analyze): exact count(*) over the 15-30 GB tables cost ~130 s every hour.
// Each max() is a scalar subquery so it can use the column's btree index.
async function queryTableHealth(pool) {
  const { rows } = await pool.query(`
    SELECT x.table_name,
           greatest(c.reltuples, 0)::bigint AS row_count,
           x.newest_ts
      FROM (VALUES
        ('queue_forecast_tasks',
         (SELECT max(enriched_at) FROM queue_forecast_tasks WHERE enriched_at IS NOT NULL)),
        ('queue_forecast_task_runs',
         greatest((SELECT max(pending_at) FROM queue_forecast_task_runs),
                  (SELECT max(started_at) FROM queue_forecast_task_runs WHERE started_at IS NOT NULL),
                  (SELECT max(resolved_at) FROM queue_forecast_task_runs WHERE resolved_at IS NOT NULL))),
        ('queue_forecast_worker_counts',
         (SELECT max(sampled_at) FROM queue_forecast_worker_counts)),
        ('queue_forecast_daily_health',
         (SELECT max(computed_at) FROM queue_forecast_daily_health)),
        ('queue_forecast_run_predictions',
         (SELECT max(predicted_at) FROM queue_forecast_run_predictions)),
        ('queue_forecast_worker_pools',
         (SELECT max(refreshed_at) FROM queue_forecast_worker_pools))
      ) AS x(table_name, newest_ts)
      LEFT JOIN pg_class c
        ON c.relname = x.table_name AND c.relkind = 'r'
       AND c.relnamespace = 'public'::regnamespace
     ORDER BY x.table_name;
  `);
  return rows;
}

async function queryFreshness(pool) {
  const { rows } = await pool.query(`
    SELECT
      now() AS checked_at,
      (SELECT max(pending_at)  FROM queue_forecast_task_runs) AS latest_pending,
      (SELECT max(started_at)  FROM queue_forecast_task_runs) AS latest_started,
      (SELECT max(resolved_at) FROM queue_forecast_task_runs) AS latest_resolved,
      (SELECT enriched_at FROM queue_forecast_tasks
        WHERE enriched_at IS NOT NULL
        ORDER BY enriched_at DESC LIMIT 1)                    AS latest_enriched,
      (SELECT max(sampled_at)  FROM queue_forecast_worker_counts) AS latest_worker_sample,
      (SELECT max(computed_at) FROM queue_forecast_daily_health)  AS latest_daily_health;
  `);
  return rows[0];
}

async function queryIngestion(pool) {
  const { rows } = await pool.query(`
    WITH windows(label, span) AS (
      VALUES
        ('5m',  interval '5 minutes'),
        ('15m', interval '15 minutes'),
        ('1h',  interval '1 hour'),
        ('6h',  interval '6 hours'),
        ('24h', interval '24 hours')
    )
    SELECT
      w.label,
      count(*) FILTER (WHERE r.pending_at  >= now() - w.span) AS pending_rows,
      count(*) FILTER (WHERE r.started_at  >= now() - w.span) AS started_rows,
      count(*) FILTER (WHERE r.resolved_at >= now() - w.span) AS resolved_rows
    FROM windows w
    CROSS JOIN queue_forecast_task_runs r
    GROUP BY w.label, w.span
    ORDER BY w.span;
  `);
  return rows;
}

async function queryOpenIssues(pool) {
  const { rows } = await pool.query(`
    SELECT 'unenriched_tasks' AS metric, count(*)::bigint AS value
      FROM queue_forecast_tasks WHERE metadata_name IS NULL
    UNION ALL
    SELECT 'unresolved_runs', count(*)::bigint
      FROM queue_forecast_task_runs WHERE resolved_at IS NULL
    UNION ALL
    SELECT 'unresolved_runs_older_than_2h', count(*)::bigint
      FROM queue_forecast_task_runs
     WHERE resolved_at IS NULL AND pending_at < now() - interval '2 hours'
    UNION ALL
    SELECT 'worker_samples_last_30m', count(DISTINCT sampled_at)::bigint
      FROM queue_forecast_worker_counts WHERE sampled_at >= now() - interval '30 minutes'
    UNION ALL
    SELECT 'daily_health_rows_last_7d', count(*)::bigint
      FROM queue_forecast_daily_health WHERE sample_date >= current_date - 7
    ORDER BY metric;
  `);
  return rows;
}

async function queryDailyHealth(pool) {
  const { rows } = await pool.query(`
    SELECT
      sample_date,
      n_total, n_completed, n_failed, n_exception,
      completion_rate, exception_rate, stuck_pending_rate,
      wait_p99_s, run_p99_s,
      total_capacity_p50, total_running_p50, utilization_p50,
      n_worker_samples,
      flag_exception_spike, flag_stuck_pending_spike,
      flag_wait_p99_spike, flag_volume_anomaly, flag_low_completion,
      flag_capacity_drop, flag_capacity_spike, flag_low_utilization,
      flag_sampler_offline,
      is_anomalous, anomaly_reasons
    FROM queue_forecast_daily_health
    WHERE sample_date >= current_date - $1::int
    ORDER BY sample_date DESC;
  `, [DAILY_HEALTH_WINDOW_DAYS]);
  return rows;
}

async function queryRecentResolutions(pool) {
  const { rows } = await pool.query(`
    SELECT reason_resolved, count(*) AS n
      FROM queue_forecast_task_runs
     WHERE resolved_at >= now() - interval '1 hour'
     GROUP BY reason_resolved
     ORDER BY n DESC
     LIMIT 10;
  `);
  return rows;
}

async function queryTodayHourly(pool) {
  const { rows } = await pool.query(`
    WITH hours AS (
      SELECT generate_series(
        date_trunc('day', now() AT TIME ZONE 'UTC'),
        date_trunc('hour', now() AT TIME ZONE 'UTC'),
        interval '1 hour'
      ) AS hour_start
    )
    SELECT
      to_char(h.hour_start AT TIME ZONE 'UTC', 'HH24:00') AS hour,
      count(*) FILTER (WHERE r.pending_at  >= h.hour_start AND r.pending_at  < h.hour_start + interval '1 hour') AS pending,
      count(*) FILTER (WHERE r.started_at  >= h.hour_start AND r.started_at  < h.hour_start + interval '1 hour') AS started,
      count(*) FILTER (WHERE r.resolved_at >= h.hour_start AND r.resolved_at < h.hour_start + interval '1 hour') AS resolved,
      count(*) FILTER (WHERE r.resolved_at >= h.hour_start AND r.resolved_at < h.hour_start + interval '1 hour'
                        AND r.reason_resolved = 'completed') AS completed,
      count(*) FILTER (WHERE r.resolved_at >= h.hour_start AND r.resolved_at < h.hour_start + interval '1 hour'
                        AND r.reason_resolved = 'failed') AS failed
    FROM hours h
    CROSS JOIN queue_forecast_task_runs r
    WHERE r.pending_at >= date_trunc('day', now() AT TIME ZONE 'UTC')
       OR r.started_at >= date_trunc('day', now() AT TIME ZONE 'UTC')
       OR r.resolved_at >= date_trunc('day', now() AT TIME ZONE 'UTC')
    GROUP BY h.hour_start
    ORDER BY h.hour_start;
  `);
  return rows;
}

async function queryPredictorHealth(pool) {
  const { rows } = await pool.query(`
    WITH recent AS (
      SELECT
        predicted_at,
        wait_model_version,
        duration_model_version,
        (input_features->>'enriched_at_predict')::boolean    AS enriched,
        input_features->'baselines'->'wait'->>'level'        AS wait_level,
        input_features->'baselines'->'duration'->>'level'    AS dur_level,
        (input_features->'baselines'->'wait'->>'p50')        AS wait_bl_p50,
        (input_features->'baselines'->'duration'->>'p50')    AS dur_bl_p50
      FROM queue_forecast_run_predictions
      WHERE predicted_at >= now() - interval '1 hour'
    ),
    counts AS (
      SELECT
        (SELECT count(*) FROM queue_forecast_run_predictions
           WHERE predicted_at >= now() - interval '5 minutes')  AS preds_5m,
        (SELECT count(*) FROM recent)                            AS preds_1h,
        (SELECT count(*) FROM queue_forecast_run_predictions
           WHERE predicted_at >= now() - interval '24 hours')   AS preds_24h,
        (SELECT max(predicted_at) FROM queue_forecast_run_predictions) AS last_predicted_at,
        (SELECT count(*) FROM queue_forecast_task_runs r
           WHERE r.resolved_at IS NULL
             AND NOT EXISTS (
               SELECT 1 FROM queue_forecast_run_predictions p
                WHERE p.task_id = r.task_id AND p.run_id = r.run_id))  AS catchup_backlog
    ),
    wait_versions AS (
      SELECT json_agg(json_build_object('version', wait_model_version, 'n', n)
                      ORDER BY n DESC) AS versions
      FROM (SELECT wait_model_version, count(*) AS n FROM recent
            GROUP BY wait_model_version) v
    ),
    dur_versions AS (
      SELECT json_agg(json_build_object('version', duration_model_version, 'n', n)
                      ORDER BY n DESC) AS versions
      FROM (SELECT duration_model_version, count(*) AS n FROM recent
            GROUP BY duration_model_version) v
    ),
    wait_coverage AS (
      SELECT json_agg(json_build_object('level', coalesce(wait_level, '(null)'), 'n', n)
                      ORDER BY n DESC) AS coverage
      FROM (SELECT wait_level, count(*) AS n FROM recent
            GROUP BY wait_level) c
    ),
    dur_coverage AS (
      SELECT json_agg(json_build_object('level', coalesce(dur_level, '(null)'), 'n', n)
                      ORDER BY n DESC) AS coverage
      FROM (SELECT dur_level, count(*) AS n FROM recent
            GROUP BY dur_level) c
    ),
    rates AS (
      SELECT
        avg(CASE WHEN enriched IS TRUE THEN 1.0 ELSE 0.0 END)                AS enriched_rate,
        avg(CASE WHEN wait_bl_p50 IS NULL THEN 1.0 ELSE 0.0 END)             AS wait_nan_rate,
        avg(CASE WHEN dur_bl_p50  IS NULL THEN 1.0 ELSE 0.0 END)             AS dur_nan_rate
      FROM recent
    )
    SELECT
      counts.preds_5m, counts.preds_1h, counts.preds_24h,
      counts.last_predicted_at, counts.catchup_backlog,
      wait_versions.versions  AS wait_versions,
      dur_versions.versions   AS duration_versions,
      wait_coverage.coverage  AS wait_coverage,
      dur_coverage.coverage   AS duration_coverage,
      rates.enriched_rate, rates.wait_nan_rate, rates.dur_nan_rate
    FROM counts, wait_versions, dur_versions, wait_coverage, dur_coverage, rates;
  `);
  return rows[0];
}

async function queryRecentResolved(pool) {
  const { rows } = await pool.query(`
    SELECT
      p.predicted_at,
      r.resolved_at,
      p.task_id,
      p.run_id,
      t.task_queue_id,
      p.wait_p50_s, p.wait_p90_s,
      r.wait_duration_s AS actual_wait_s,
      p.run_p50_s,  p.run_p90_s,
      r.run_duration_s  AS actual_run_s,
      r.reason_resolved,
      (p.input_features->'baselines'->'wait'->>'level')     AS wait_level,
      (p.input_features->'baselines'->'duration'->>'level') AS duration_level
    FROM queue_forecast_run_predictions p
    JOIN queue_forecast_task_runs r USING (task_id, run_id)
    JOIN queue_forecast_tasks      t USING (task_id)
    WHERE r.started_at IS NOT NULL
      AND r.resolved_at IS NOT NULL
    ORDER BY r.resolved_at DESC
    LIMIT 50;
  `);
  return rows;
}

async function queryRecentUnresolved(pool) {
  const { rows } = await pool.query(`
    SELECT
      p.predicted_at,
      p.task_id,
      p.run_id,
      t.task_queue_id,
      p.wait_p50_s, p.wait_p90_s,
      p.run_p50_s,  p.run_p90_s,
      CASE WHEN r.started_at IS NULL THEN 'pending' ELSE 'running' END AS state,
      r.pending_at,
      EXTRACT(EPOCH FROM (now() - r.pending_at)) AS age_pending_s,
      (p.input_features->'baselines'->'wait'->>'level')     AS wait_level,
      (p.input_features->'baselines'->'duration'->>'level') AS duration_level
    FROM queue_forecast_run_predictions p
    JOIN queue_forecast_task_runs r USING (task_id, run_id)
    JOIN queue_forecast_tasks      t USING (task_id)
    WHERE r.resolved_at IS NULL
    ORDER BY p.predicted_at DESC
    LIMIT 50;
  `);
  return rows;
}

// Returns a SQL fragment with eight COUNT(*) FILTER (...) expressions that
// classify each resolved row's actual vs p50/p90 into good/warn/bad bands.
// Emits two flavors: "_all_" covers every resolved row, "_done_" restricts
// to reason_resolved = 'completed' (the trainer's headline slice).
// `act`, `p50`, `p90` are column expressions; aliases are prefixed by `prefix`.
function bandCountsSql(act, p50, p90, prefix) {
  const eligible = `${act} IS NOT NULL AND ${p50} IS NOT NULL AND ${p90} IS NOT NULL`;
  const done = `r.reason_resolved = 'completed'`;
  return `
    count(*) FILTER (WHERE ${eligible})                                                    AS ${prefix}_all_n,
    count(*) FILTER (WHERE ${eligible} AND ${act} <= ${p50})                                AS ${prefix}_all_good,
    count(*) FILTER (WHERE ${eligible} AND ${act} >  ${p50} AND ${act} <= ${p90})           AS ${prefix}_all_warn,
    count(*) FILTER (WHERE ${eligible} AND ${act} >  ${p90})                                AS ${prefix}_all_bad,
    count(*) FILTER (WHERE ${eligible} AND ${done})                                         AS ${prefix}_done_n,
    count(*) FILTER (WHERE ${eligible} AND ${done} AND ${act} <= ${p50})                    AS ${prefix}_done_good,
    count(*) FILTER (WHERE ${eligible} AND ${done} AND ${act} >  ${p50} AND ${act} <= ${p90}) AS ${prefix}_done_warn,
    count(*) FILTER (WHERE ${eligible} AND ${done} AND ${act} >  ${p90})                    AS ${prefix}_done_bad
  `;
}

async function queryAggregationsOverall(pool, windowDays) {
  const { rows } = await pool.query(`
    SELECT
      ${bandCountsSql('r.wait_duration_s', 'p.wait_p50_s', 'p.wait_p90_s', 'wait')},
      ${bandCountsSql('r.run_duration_s',  'p.run_p50_s',  'p.run_p90_s',  'run')},
      min(r.resolved_at) AS window_first_resolved,
      max(r.resolved_at) AS window_last_resolved
    FROM queue_forecast_run_predictions p
    JOIN queue_forecast_task_runs r USING (task_id, run_id)
    WHERE r.resolved_at IS NOT NULL
      AND r.resolved_at >= now() - ($1 || ' days')::interval;
  `, [windowDays]);
  return rows[0];
}

async function queryAggregationsByDay(pool, windowDays) {
  const { rows } = await pool.query(`
    SELECT
      date_trunc('day', r.resolved_at AT TIME ZONE 'UTC')::date AS day,
      ${bandCountsSql('r.wait_duration_s', 'p.wait_p50_s', 'p.wait_p90_s', 'wait')},
      ${bandCountsSql('r.run_duration_s',  'p.run_p50_s',  'p.run_p90_s',  'run')}
    FROM queue_forecast_run_predictions p
    JOIN queue_forecast_task_runs r USING (task_id, run_id)
    WHERE r.resolved_at IS NOT NULL
      AND r.resolved_at >= now() - ($1 || ' days')::interval
    GROUP BY day
    ORDER BY day DESC;
  `, [windowDays]);
  return rows;
}

async function queryAggregationsByQueue(pool, windowDays) {
  const { rows } = await pool.query(`
    SELECT
      t.task_queue_id,
      ${bandCountsSql('r.wait_duration_s', 'p.wait_p50_s', 'p.wait_p90_s', 'wait')},
      ${bandCountsSql('r.run_duration_s',  'p.run_p50_s',  'p.run_p90_s',  'run')}
    FROM queue_forecast_run_predictions p
    JOIN queue_forecast_task_runs r USING (task_id, run_id)
    JOIN queue_forecast_tasks      t USING (task_id)
    WHERE r.resolved_at IS NOT NULL
      AND r.resolved_at >= now() - ($1 || ' days')::interval
    GROUP BY t.task_queue_id
    ORDER BY (count(*) FILTER (WHERE r.wait_duration_s IS NOT NULL AND p.wait_p50_s IS NOT NULL AND p.wait_p90_s IS NOT NULL)) DESC,
             t.task_queue_id ASC;
  `, [windowDays]);
  return rows;
}

// Generic "by single dimension" aggregation. `dimSql` is the SELECT expression
// (column or CASE) producing the dimension value; `joinSql` is any extra JOIN
// the dimSql needs (e.g. `JOIN queue_forecast_tasks t USING (task_id)`).
async function queryAggByDim(pool, windowDays, dimSql, joinSql = '') {
  const { rows } = await pool.query(`
    SELECT
      ${dimSql} AS dim,
      ${bandCountsSql('r.wait_duration_s', 'p.wait_p50_s', 'p.wait_p90_s', 'wait')},
      ${bandCountsSql('r.run_duration_s',  'p.run_p50_s',  'p.run_p90_s',  'run')}
    FROM queue_forecast_run_predictions p
    JOIN queue_forecast_task_runs r USING (task_id, run_id)
    ${joinSql}
    WHERE r.resolved_at IS NOT NULL
      AND r.resolved_at >= now() - ($1 || ' days')::interval
    GROUP BY dim
    ORDER BY (count(*) FILTER (WHERE r.wait_duration_s IS NOT NULL AND p.wait_p50_s IS NOT NULL AND p.wait_p90_s IS NOT NULL)) DESC,
             dim ASC NULLS LAST;
  `, [windowDays]);
  return rows;
}

function queryAggregationsByReason(pool, windowDays) {
  return queryAggByDim(pool, windowDays, `COALESCE(r.reason_resolved, '(null)')`);
}

function queryAggregationsByScheduler(pool, windowDays) {
  return queryAggByDim(
    pool, windowDays,
    `COALESCE(t.scheduler_id, '(null)')`,
    `JOIN queue_forecast_tasks t USING (task_id)`,
  );
}

function queryAggregationsByPriority(pool, windowDays) {
  return queryAggByDim(pool, windowDays, `COALESCE(r.priority_at_pending, '(null)')`);
}

function queryAggregationsByWaitBaselineLevel(pool, windowDays) {
  return queryAggByDim(
    pool, windowDays,
    `COALESCE(p.input_features->'baselines'->'wait'->>'level', '(none)')`,
  );
}

function queryAggregationsByRunBaselineLevel(pool, windowDays) {
  return queryAggByDim(
    pool, windowDays,
    `COALESCE(p.input_features->'baselines'->'duration'->>'level', '(none)')`,
  );
}

// Sample-size buckets: log-scaled bands. '(none)' means no baseline was used.
const SAMPLE_BUCKET_SQL = `
  CASE
    WHEN $S IS NULL                  THEN '(none)'
    WHEN $S < 10                     THEN '<10'
    WHEN $S < 100                    THEN '10-99'
    WHEN $S < 1000                   THEN '100-999'
    WHEN $S < 10000                  THEN '1k-10k'
    ELSE                                  '10k+'
  END
`;

function queryAggregationsByWaitBaselineSampleSize(pool, windowDays) {
  const expr = SAMPLE_BUCKET_SQL.replaceAll(
    '$S',
    `NULLIF(p.input_features->'baselines'->'wait'->>'sample_size','')::bigint`,
  );
  return queryAggByDim(pool, windowDays, expr);
}

function queryAggregationsByRunBaselineSampleSize(pool, windowDays) {
  const expr = SAMPLE_BUCKET_SQL.replaceAll(
    '$S',
    `NULLIF(p.input_features->'baselines'->'duration'->>'sample_size','')::bigint`,
  );
  return queryAggByDim(pool, windowDays, expr);
}

const WAIT_DURATION_BUCKET_SQL = `
  CASE
    WHEN r.wait_duration_s IS NULL THEN '(no wait)'
    WHEN r.wait_duration_s < 60    THEN '<1m'
    WHEN r.wait_duration_s < 300   THEN '1-5m'
    WHEN r.wait_duration_s < 1800  THEN '5-30m'
    ELSE                                '30m+'
  END
`;

const RUN_DURATION_BUCKET_SQL = `
  CASE
    WHEN r.run_duration_s IS NULL THEN '(no run)'
    WHEN r.run_duration_s < 60    THEN '<1m'
    WHEN r.run_duration_s < 300   THEN '1-5m'
    WHEN r.run_duration_s < 1800  THEN '5-30m'
    WHEN r.run_duration_s < 3600  THEN '30-60m'
    ELSE                               '60m+'
  END
`;

// Wait buckets ordered chronologically rather than by sample size, so the
// row order communicates the duration progression. Completed-only fields
// are still present in the same query — render code shows both flavors.
// Wrapped in a subquery so the ORDER BY's CASE can reference `dim` — output
// column aliases aren't resolvable inside arbitrary ORDER BY expressions
// (only as standalone sort keys), so the inner subquery materializes `dim`.
async function queryAggregationsByWaitBucket(pool, windowDays) {
  const { rows } = await pool.query(`
    SELECT * FROM (
      SELECT
        ${WAIT_DURATION_BUCKET_SQL} AS dim,
        ${bandCountsSql('r.wait_duration_s', 'p.wait_p50_s', 'p.wait_p90_s', 'wait')},
        ${bandCountsSql('r.run_duration_s',  'p.run_p50_s',  'p.run_p90_s',  'run')}
      FROM queue_forecast_run_predictions p
      JOIN queue_forecast_task_runs r USING (task_id, run_id)
      WHERE r.resolved_at IS NOT NULL
        AND r.resolved_at >= now() - ($1 || ' days')::interval
      GROUP BY 1
    ) s
    ORDER BY CASE s.dim
      WHEN '<1m'       THEN 1
      WHEN '1-5m'      THEN 2
      WHEN '5-30m'     THEN 3
      WHEN '30m+'      THEN 4
      WHEN '(no wait)' THEN 9
      ELSE 8 END;
  `, [windowDays]);
  return rows;
}

// First-class tail miss-rate table: of the completed runs in each actual-wait
// bucket where we emitted a wait p90, how many exceeded it (actual > p90). The
// 30m+ row is the headline tail metric we gate on (<35% experimental / <30%
// broad). Wrapped in a subquery so ORDER BY's CASE can reference `dim` (same
// reason as queryAggregationsByWaitBucket). Counts are returned raw; the render
// step computes bad/n so it can guard n=0.
async function queryWaitTailMissRate(pool, windowDays) {
  const eligible = `r.reason_resolved = 'completed' AND r.wait_duration_s IS NOT NULL AND p.wait_p90_s IS NOT NULL`;
  const { rows } = await pool.query(`
    SELECT * FROM (
      SELECT
        ${WAIT_DURATION_BUCKET_SQL} AS dim,
        count(*) FILTER (WHERE ${eligible})                                AS n,
        count(*) FILTER (WHERE ${eligible} AND r.wait_duration_s > p.wait_p90_s) AS bad
      FROM queue_forecast_run_predictions p
      JOIN queue_forecast_task_runs r USING (task_id, run_id)
      WHERE r.resolved_at IS NOT NULL
        AND r.resolved_at >= now() - ($1 || ' days')::interval
      GROUP BY 1
    ) s
    ORDER BY CASE s.dim
      WHEN '<1m'       THEN 1
      WHEN '1-5m'      THEN 2
      WHEN '5-30m'     THEN 3
      WHEN '30m+'      THEN 4
      WHEN '(no wait)' THEN 9
      ELSE 8 END;
  `, [windowDays]);
  return rows;
}

async function queryAggregationsByRunBucket(pool, windowDays) {
  const { rows } = await pool.query(`
    SELECT * FROM (
      SELECT
        ${RUN_DURATION_BUCKET_SQL} AS dim,
        ${bandCountsSql('r.wait_duration_s', 'p.wait_p50_s', 'p.wait_p90_s', 'wait')},
        ${bandCountsSql('r.run_duration_s',  'p.run_p50_s',  'p.run_p90_s',  'run')}
      FROM queue_forecast_run_predictions p
      JOIN queue_forecast_task_runs r USING (task_id, run_id)
      WHERE r.resolved_at IS NOT NULL
        AND r.resolved_at >= now() - ($1 || ' days')::interval
      GROUP BY 1
    ) s
    ORDER BY CASE s.dim
      WHEN '<1m'      THEN 1
      WHEN '1-5m'     THEN 2
      WHEN '5-30m'    THEN 3
      WHEN '30-60m'   THEN 4
      WHEN '60m+'     THEN 5
      WHEN '(no run)' THEN 9
      ELSE 8 END;
  `, [windowDays]);
  return rows;
}

// Top names with actual > p90, restricted to completed-only since that's the
// slice we calibrate against. Grouped on normalized_name so chunked variants
// (`*-chunk-1`, `*-chunk-2`, ...) collapse into one row — same grouping the
// trainer uses for the per-task baselines.
async function queryTopMissesByName(pool, windowDays, side, limit = 25) {
  const cols = side === 'wait'
    ? { act: 'r.wait_duration_s', p50: 'p.wait_p50_s', p90: 'p.wait_p90_s' }
    : { act: 'r.run_duration_s',  p50: 'p.run_p50_s',  p90: 'p.run_p90_s'  };
  const eligible = `${cols.act} IS NOT NULL AND ${cols.p50} IS NOT NULL AND ${cols.p90} IS NOT NULL AND r.reason_resolved = 'completed'`;
  const { rows } = await pool.query(`
    SELECT
      COALESCE(t.normalized_name, '(null)') AS task_name,
      count(*) FILTER (WHERE ${eligible})                                  AS n_eligible,
      count(*) FILTER (WHERE ${eligible} AND ${cols.act} > ${cols.p90})     AS misses,
      percentile_cont(0.5) WITHIN GROUP (ORDER BY ${cols.act})
        FILTER (WHERE ${eligible} AND ${cols.act} > ${cols.p90})            AS miss_actual_p50,
      percentile_cont(0.9) WITHIN GROUP (ORDER BY ${cols.act})
        FILTER (WHERE ${eligible} AND ${cols.act} > ${cols.p90})            AS miss_actual_p90,
      percentile_cont(0.5) WITHIN GROUP (ORDER BY ${cols.p90})
        FILTER (WHERE ${eligible} AND ${cols.act} > ${cols.p90})            AS miss_pred_p90
    FROM queue_forecast_run_predictions p
    JOIN queue_forecast_task_runs r USING (task_id, run_id)
    JOIN queue_forecast_tasks      t USING (task_id)
    WHERE r.resolved_at IS NOT NULL
      AND r.resolved_at >= now() - ($1 || ' days')::interval
    GROUP BY 1
    HAVING count(*) FILTER (WHERE ${eligible} AND ${cols.act} > ${cols.p90}) > 0
    ORDER BY misses DESC, n_eligible DESC
    LIMIT $2;
  `, [windowDays, limit]);
  return rows;
}

async function queryAggregationsData(pool) {
  const data = {};
  data.aggOverall = await timed(
    'queryAggregationsOverall', queryAggregationsOverall(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByDay = await timed(
    'queryAggregationsByDay', queryAggregationsByDay(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByQueue = await timed(
    'queryAggregationsByQueue', queryAggregationsByQueue(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByReason = await timed(
    'queryAggregationsByReason', queryAggregationsByReason(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByScheduler = await timed(
    'queryAggregationsByScheduler', queryAggregationsByScheduler(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByPriority = await timed(
    'queryAggregationsByPriority', queryAggregationsByPriority(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByWaitBaselineLevel = await timed(
    'queryAggregationsByWaitBaselineLevel',
    queryAggregationsByWaitBaselineLevel(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByWaitBaselineSample = await timed(
    'queryAggregationsByWaitBaselineSampleSize',
    queryAggregationsByWaitBaselineSampleSize(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByRunBaselineLevel = await timed(
    'queryAggregationsByRunBaselineLevel',
    queryAggregationsByRunBaselineLevel(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByRunBaselineSample = await timed(
    'queryAggregationsByRunBaselineSampleSize',
    queryAggregationsByRunBaselineSampleSize(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByWaitBucket = await timed(
    'queryAggregationsByWaitBucket', queryAggregationsByWaitBucket(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.aggByRunBucket = await timed(
    'queryAggregationsByRunBucket', queryAggregationsByRunBucket(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.waitTailMissRate = await timed(
    'queryWaitTailMissRate', queryWaitTailMissRate(pool, AGGREGATIONS_WINDOW_DAYS),
  );
  data.topWaitMisses = await timed(
    'queryTopMissesByName(wait)', queryTopMissesByName(pool, AGGREGATIONS_WINDOW_DAYS, 'wait'),
  );
  data.topRunMisses = await timed(
    'queryTopMissesByName(run)', queryTopMissesByName(pool, AGGREGATIONS_WINDOW_DAYS, 'run'),
  );
  return { generatedAt: new Date().toISOString(), data };
}

function getAggregationsData(pool) {
  return getCachedResult(pool, {
    label: 'aggregations',
    path: AGGREGATIONS_CACHE_PATH,
    version: AGGREGATIONS_CACHE_VERSION,
    windowDays: AGGREGATIONS_WINDOW_DAYS,
    refreshMs: AGGREGATIONS_REFRESH_MS,
    compute: queryAggregationsData,
  });
}

// ─── Manifest Loading ────────────────────────────────────────────────────────

function loadLatestManifests() {
  if (!fs.existsSync(MODELS_DIR)) return [];
  const dates = fs.readdirSync(MODELS_DIR)
    .filter(d => /^\d{4}-\d{2}-\d{2}$/.test(d))
    .sort()
    .reverse();

  const latest = dates[0];
  if (!latest) return [];

  const dir = path.join(MODELS_DIR, latest);
  const manifests = [];
  for (const f of fs.readdirSync(dir)) {
    if (f.endsWith('_manifest.json')) {
      try {
        const data = JSON.parse(fs.readFileSync(path.join(dir, f), 'utf8'));
        data._filename = f;
        data._date_dir = latest;
        manifests.push(data);
      } catch { /* skip broken files */ }
    }
  }
  return manifests;
}

// ─── Markdown to HTML (minimal, no deps) ─────────────────────────────────────

function markdownToHtml(md) {
  let html = '';
  const lines = md.split('\n');
  let inCode = false;
  let inTable = false;
  let inList = false;
  let tableRows = [];

  function flushTable() {
    if (!tableRows.length) return;
    html += '<table><thead><tr>';
    const headers = tableRows[0];
    for (const h of headers) html += `<th>${inlineFormat(h.trim())}</th>`;
    html += '</tr></thead><tbody>';
    for (let i = 2; i < tableRows.length; i++) {
      html += '<tr>';
      for (const c of tableRows[i]) html += `<td>${inlineFormat(c.trim())}</td>`;
      html += '</tr>';
    }
    html += '</tbody></table>\n';
    tableRows = [];
    inTable = false;
  }

  function flushList() {
    if (inList) { html += '</ul>\n'; inList = false; }
  }

  function inlineFormat(text) {
    return text
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
      .replace(/`([^`]+)`/g, '<code>$1</code>')
      .replace(/\[([^\]]+)\]\([^)]+\)/g, '$1'); // strip links
  }

  for (const line of lines) {
    // Code blocks
    if (line.startsWith('```')) {
      if (inTable) flushTable();
      if (inList) flushList();
      if (inCode) { html += '</code></pre>\n'; inCode = false; }
      else { html += '<pre><code>'; inCode = true; }
      continue;
    }
    if (inCode) {
      html += line.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;') + '\n';
      continue;
    }

    // Table rows
    if (line.includes('|') && line.trim().startsWith('|')) {
      if (inList) flushList();
      const cells = line.split('|').slice(1, -1);
      if (cells.every(c => /^[\s:-]+$/.test(c))) {
        // separator row
        tableRows.push(cells);
        inTable = true;
        continue;
      }
      tableRows.push(cells);
      inTable = true;
      continue;
    } else if (inTable) {
      flushTable();
    }

    // Empty line
    if (!line.trim()) {
      if (inList) flushList();
      continue;
    }

    // Headers
    const hMatch = line.match(/^(#{1,6})\s+(.+)/);
    if (hMatch) {
      if (inList) flushList();
      const level = hMatch[1].length;
      html += `<h${level}>${inlineFormat(hMatch[2])}</h${level}>\n`;
      continue;
    }

    // List items
    if (/^\s*[-*]\s/.test(line) || /^\s*\d+\.\s/.test(line)) {
      if (!inList) { html += '<ul>\n'; inList = true; }
      const text = line.replace(/^\s*[-*]\s+/, '').replace(/^\s*\d+\.\s+/, '');
      html += `<li>${inlineFormat(text)}</li>\n`;
      continue;
    }

    // Blockquote
    if (line.startsWith('>')) {
      if (inList) flushList();
      html += `<blockquote>${inlineFormat(line.slice(1).trim())}</blockquote>\n`;
      continue;
    }

    // Horizontal rule
    if (/^---+$/.test(line.trim())) {
      if (inList) flushList();
      html += '<hr>\n';
      continue;
    }

    // Paragraph
    if (inList) flushList();
    html += `<p>${inlineFormat(line)}</p>\n`;
  }

  if (inCode) html += '</code></pre>\n';
  if (inTable) flushTable();
  if (inList) flushList();

  return html;
}

// ─── HTML Helpers ────────────────────────────────────────────────────────────

function esc(s) {
  if (s == null) return '—';
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function fmtNum(n) {
  if (n == null) return '—';
  return Number(n).toLocaleString('en-US');
}

function fmtPct(v) {
  if (v == null || Number.isNaN(Number(v))) return '—';
  return (Number(v) * 100).toFixed(1) + '%';
}

function fmtDuration(s) {
  if (s == null || Number.isNaN(Number(s))) return '—';
  s = Number(s);
  if (s < 60) return s.toFixed(1) + 's';
  if (s < 3600) return (s / 60).toFixed(1) + 'm';
  return (s / 3600).toFixed(1) + 'h';
}

function fmtAge(ts) {
  if (!ts) return '—';
  const ms = Date.now() - new Date(ts).getTime();
  const s = ms / 1000;
  if (s < 60) return Math.round(s) + 's ago';
  if (s < 3600) return Math.round(s / 60) + 'm ago';
  if (s < 86400) return (s / 3600).toFixed(1) + 'h ago';
  return (s / 86400).toFixed(1) + 'd ago';
}

function healthBadge(ok, warnText = 'WARN', okText = 'OK') {
  if (ok) return `<span class="badge badge-ok">${okText}</span>`;
  return `<span class="badge badge-warn">${warnText}</span>`;
}

function flagDot(val) {
  return val ? '<span class="dot dot-red" title="flagged"></span>' : '<span class="dot dot-dim"></span>';
}

// Render a task_id + run_id as a Taskcluster inspector link.
function taskLink(taskId, runId) {
  if (!taskId) return '—';
  const url = `https://firefox-ci-tc.services.mozilla.com/tasks/${encodeURIComponent(taskId)}`;
  const runLabel = runId != null ? ` · run ${esc(String(runId))}` : '';
  return `<a class="task-link" href="${url}" target="_blank" rel="noopener">${esc(taskId)}${runLabel}</a>`;
}

// Pick a color class for a predicted-vs-actual cell. Returns '' (neutral) when
// the comparison can't be made (any input null / non-finite).
function colorForActual(actual, p50, p90) {
  if (actual == null || p50 == null || p90 == null) return '';
  const a = Number(actual);
  const lo = Number(p50);
  const hi = Number(p90);
  if (!Number.isFinite(a) || !Number.isFinite(lo) || !Number.isFinite(hi)) return '';
  if (a <= lo) return 'cell-good';
  if (a <= hi) return 'cell-warn';
  return 'cell-bad';
}

// Renders four <td> cells (n, good%, warn%, bad%) for one band-stats row.
function bandCells(n, good, warn, bad) {
  const nn = Number(n) || 0;
  if (nn === 0) {
    return `<td class="r">0</td><td class="r">—</td><td class="r">—</td><td class="r">—</td>`;
  }
  const pct = (x) => `${(100 * Number(x) / nn).toFixed(1)}%`;
  return `<td class="r">${fmtNum(nn)}</td>` +
         `<td class="r cell-good">${pct(good)}</td>` +
         `<td class="r cell-warn">${pct(warn)}</td>` +
         `<td class="r cell-bad">${pct(bad)}</td>`;
}

// Levels flagged low-confidence by MEASURED miss rate, not by guardrail
// eligibility: on the 30-day live aggregation (2026-09-10) `queue` fallback
// waits exceeded p90 65% of the time and `priority+bucket` 51%. (The
// guardrail also skips every non-strong level, including `queue+bucket`
// and `normalized_name`, which are NOT flagged here because their measured
// miss rates are acceptable.) A flagged row's interval should be shown as
// uncertain or hidden.
const LOW_CONFIDENCE_LEVELS = {
  wait: new Set(['queue', 'priority+bucket', 'global', '(null)']),
  duration: new Set(['kind+test-type', 'task_queue_id', 'scheduler_id', 'global', '(null)']),
};
function isLowConfidence(kind, level) {
  const weak = LOW_CONFIDENCE_LEVELS[kind];
  return !!weak && weak.has(level == null ? '(null)' : level);
}

// Renders a p50/p90 pair, badging both cells when the baseline `level`
// backing them is flagged low-confidence (see LOW_CONFIDENCE_LEVELS above).
// The numbers are never suppressed — only badged — since this dashboard is
// a diagnostic surface, not the product UI.
function confidenceCells(kind, level, p50, p90) {
  const low = isLowConfidence(kind, level);
  const cls = low ? 'r cell-warn' : 'r';
  const shown = level == null ? '(null)' : level;
  const title = low ? ` title="low confidence: baseline level ${esc(shown)}"` : '';
  const badge = low ? ' <span class="badge badge-warn">low conf</span>' : '';
  return `<td class="${cls}"${title}>${fmtDuration(p50)}</td>` +
         `<td class="${cls}"${title}>${fmtDuration(p90)}${badge}</td>`;
}

// ─── Section Renderers ───────────────────────────────────────────────────────

function renderTableHealth(rows) {
  let html = `<table><thead><tr>
    <th>Table</th><th class="r">Rows (est.)</th><th>Newest</th><th>Age</th>
  </tr></thead><tbody>`;
  for (const r of rows) {
    html += `<tr>
      <td>${esc(r.table_name)}</td>
      <td class="r">${fmtNum(r.row_count)}</td>
      <td class="ts">${r.newest_ts ? new Date(r.newest_ts).toISOString().replace('T', ' ').slice(0, 19) + 'Z' : '—'}</td>
      <td>${fmtAge(r.newest_ts)}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderFreshness(f) {
  const thresholds = {
    pending_at: 30 * 60 * 1000,
    started_at: 30 * 60 * 1000,
    resolved_at: 30 * 60 * 1000,
    enriched_at: 30 * 60 * 1000,
    worker_sample: 30 * 60 * 1000,
    daily_health: 2 * 60 * 60 * 1000,
  };
  const items = [
    ['pending_at', f.latest_pending],
    ['started_at', f.latest_started],
    ['resolved_at', f.latest_resolved],
    ['enriched_at', f.latest_enriched],
    ['worker_sample', f.latest_worker_sample],
    ['daily_health', f.latest_daily_health],
  ];
  let html = '<table><thead><tr><th>Stream</th><th>Latest</th><th>Age</th><th></th></tr></thead><tbody>';
  for (const [name, ts] of items) {
    const ageMs = ts ? Date.now() - new Date(ts).getTime() : null;
    const stale = ageMs != null && ageMs > (thresholds[name] || 30 * 60 * 1000);
    html += `<tr>
      <td>${esc(name)}</td>
      <td class="ts">${ts ? new Date(ts).toISOString().replace('T', ' ').slice(0, 19) + 'Z' : '—'}</td>
      <td>${fmtAge(ts)}</td>
      <td>${ts ? healthBadge(!stale) : healthBadge(false, 'NO DATA')}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderIngestion(rows) {
  let html = `<table><thead><tr>
    <th>Window</th><th class="r">Pending</th><th class="r">Started</th><th class="r">Resolved</th>
  </tr></thead><tbody>`;
  for (const r of rows) {
    html += `<tr>
      <td>${esc(r.label)}</td>
      <td class="r">${fmtNum(r.pending_rows)}</td>
      <td class="r">${fmtNum(r.started_rows)}</td>
      <td class="r">${fmtNum(r.resolved_rows)}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderOpenIssues(rows) {
  let html = '<table><thead><tr><th>Metric</th><th class="r">Value</th></tr></thead><tbody>';
  for (const r of rows) {
    const warn = r.metric === 'unresolved_runs_older_than_2h' && Number(r.value) > 100;
    html += `<tr>
      <td>${esc(r.metric)}</td>
      <td class="r${warn ? ' text-warn' : ''}">${fmtNum(r.value)}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderResolutions(rows) {
  let html = '<table><thead><tr><th>Reason</th><th class="r">Count (1h)</th></tr></thead><tbody>';
  for (const r of rows) {
    html += `<tr><td>${esc(r.reason_resolved)}</td><td class="r">${fmtNum(r.n)}</td></tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderTodayHourly(rows) {
  if (!rows.length) return '<p class="muted">No data for today yet.</p>';
  // Totals row
  let totPending = 0, totStarted = 0, totResolved = 0, totCompleted = 0, totFailed = 0;
  for (const r of rows) {
    totPending += Number(r.pending); totStarted += Number(r.started);
    totResolved += Number(r.resolved); totCompleted += Number(r.completed); totFailed += Number(r.failed);
  }

  let html = `<div class="today-summary">
    <span class="today-stat"><strong>${fmtNum(totPending)}</strong> pending</span>
    <span class="today-stat"><strong>${fmtNum(totResolved)}</strong> resolved</span>
    <span class="today-stat"><strong>${fmtNum(totCompleted)}</strong> completed</span>
    <span class="today-stat"><strong>${fmtNum(totFailed)}</strong> failed</span>
  </div>`;

  html += `<table><thead><tr>
    <th>Hour (UTC)</th><th class="r">Pending</th><th class="r">Started</th>
    <th class="r">Resolved</th><th class="r">Completed</th><th class="r">Failed</th>
    <th>Activity</th>
  </tr></thead><tbody>`;
  const maxPending = Math.max(...rows.map(r => Number(r.pending)), 1);
  for (const r of rows) {
    const pct = (Number(r.pending) / maxPending * 100).toFixed(0);
    html += `<tr>
      <td>${esc(r.hour)}</td>
      <td class="r">${fmtNum(r.pending)}</td>
      <td class="r">${fmtNum(r.started)}</td>
      <td class="r">${fmtNum(r.resolved)}</td>
      <td class="r">${fmtNum(r.completed)}</td>
      <td class="r">${fmtNum(r.failed)}</td>
      <td><div class="bar" style="width:${pct}%"></div></td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderPredictorHealth(h) {
  if (!h) return '<p class="muted">No predictor data yet.</p>';

  const lastAge = h.last_predicted_at ? Date.now() - new Date(h.last_predicted_at).getTime() : null;
  const lastOk = lastAge != null && lastAge < 5 * 60 * 1000;

  const countersHtml = `<div class="pred-counters">
    <span class="pred-counter"><strong>${fmtNum(h.preds_5m)}</strong> predictions (5m)</span>
    <span class="pred-counter"><strong>${fmtNum(h.preds_1h)}</strong> predictions (1h)</span>
    <span class="pred-counter"><strong>${fmtNum(h.preds_24h)}</strong> predictions (24h)</span>
    <span class="pred-counter"><strong>${fmtAge(h.last_predicted_at)}</strong> since last
      ${h.last_predicted_at ? healthBadge(lastOk) : healthBadge(false, 'NO DATA')}</span>
    <span class="pred-counter"><strong>${fmtNum(h.catchup_backlog)}</strong> catch-up backlog</span>
  </div>`;

  function renderVersionList(versions, kind) {
    if (!versions || !versions.length) return `<p class="muted">No ${kind} predictions in last hour.</p>`;
    const rows = versions.map(v =>
      `<tr><td class="mono">${esc(v.version || '(null)')}</td><td class="r">${fmtNum(v.n)}</td></tr>`
    ).join('');
    return `<table><thead><tr><th>${kind} model version</th><th class="r">Count (1h)</th></tr></thead><tbody>${rows}</tbody></table>`;
  }

  function renderCoverageList(coverage, kind) {
    if (!coverage || !coverage.length) return `<p class="muted">No ${kind} coverage data.</p>`;
    const rows = coverage.map(c => {
      const badge = isLowConfidence(kind, c.level) ? ` <span class="badge badge-warn">low confidence</span>` : '';
      return `<tr><td>${esc(c.level)}${badge}</td><td class="r">${fmtNum(c.n)}</td></tr>`;
    }).join('');
    return `<table><thead><tr><th>${kind} baseline level</th><th class="r">Count (1h)</th></tr></thead><tbody>${rows}</tbody></table>`;
  }

  const ratesHtml = `<table><thead><tr><th>Rate (1h)</th><th class="r">Value</th></tr></thead><tbody>
    <tr><td>enriched-at-predict</td><td class="r">${fmtPct(h.enriched_rate)}</td></tr>
    <tr><td>NaN wait baseline</td><td class="r">${fmtPct(h.wait_nan_rate)}</td></tr>
    <tr><td>NaN duration baseline</td><td class="r">${fmtPct(h.dur_nan_rate)}</td></tr>
  </tbody></table>`;

  return `
    ${countersHtml}
    <div class="grid">
      <div class="section">
        <h3>Active model versions</h3>
        ${renderVersionList(h.wait_versions, 'wait')}
        ${renderVersionList(h.duration_versions, 'duration')}
        <p class="muted">Served versions change only on live-predictor restart; a newer training report does not imply it is being served.</p>
      </div>
      <div class="section">
        <h3>Baseline coverage</h3>
        ${renderCoverageList(h.wait_coverage, 'wait')}
        ${renderCoverageList(h.duration_coverage, 'duration')}
        <p class="muted">Rows at a low-confidence level get no p90 guardrail; the task tables below badge them.</p>
      </div>
    </div>
    <div class="section">
      <h3>Quality rates</h3>
      ${ratesHtml}
    </div>
  `;
}

function renderResolvedSample(rows) {
  const banner = `<div class="caveat-banner">
    <strong>Survival-biased sample.</strong> Only tasks that have already finished since
    the predictor went live on 2026-05-15 appear below, so longer-running predictions are
    under-represented. Use this to spot-check that predictions look directionally sensible,
    not to judge accuracy. Aggregate calibration metrics will be added once enough resolved
    data has accumulated.
  </div>`;

  if (!rows.length) return banner + '<p class="muted">No resolved predictions yet.</p>';

  const tsCol = (ts) => ts ? new Date(ts).toISOString().replace('T', ' ').slice(0, 19) + 'Z' : '—';
  let html = banner + `<table><thead><tr>
    <th>Resolved</th><th>Task</th><th>Queue</th>
    <th class="r">Wait p50</th><th class="r">Wait p90</th><th class="r">Actual wait</th>
    <th class="r">Run p50</th><th class="r">Run p90</th><th class="r">Actual run</th>
  </tr></thead><tbody>`;
  for (const r of rows) {
    const waitClass = colorForActual(r.actual_wait_s, r.wait_p50_s, r.wait_p90_s);
    const runClass  = colorForActual(r.actual_run_s,  r.run_p50_s,  r.run_p90_s);
    html += `<tr>
      <td class="ts">${tsCol(r.resolved_at)}</td>
      <td class="mono">${taskLink(r.task_id, r.run_id)}</td>
      <td>${esc(r.task_queue_id)}</td>
      ${confidenceCells('wait', r.wait_level, r.wait_p50_s, r.wait_p90_s)}
      <td class="r ${waitClass}">${fmtDuration(r.actual_wait_s)}</td>
      ${confidenceCells('duration', r.duration_level, r.run_p50_s, r.run_p90_s)}
      <td class="r ${runClass}">${fmtDuration(r.actual_run_s)}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderUnresolvedSample(rows) {
  if (!rows.length) return '<p class="muted">No unresolved predictions.</p>';
  const tsCol = (ts) => ts ? new Date(ts).toISOString().replace('T', ' ').slice(0, 19) + 'Z' : '—';
  let html = `<table><thead><tr>
    <th>Predicted</th><th>Task</th><th>Queue</th>
    <th class="r">Wait p50</th><th class="r">Wait p90</th>
    <th class="r">Run p50</th><th class="r">Run p90</th>
    <th>State</th><th class="r">Age</th>
  </tr></thead><tbody>`;
  for (const r of rows) {
    html += `<tr>
      <td class="ts">${tsCol(r.predicted_at)}</td>
      <td class="mono">${taskLink(r.task_id, r.run_id)}</td>
      <td>${esc(r.task_queue_id)}</td>
      ${confidenceCells('wait', r.wait_level, r.wait_p50_s, r.wait_p90_s)}
      ${confidenceCells('duration', r.duration_level, r.run_p50_s, r.run_p90_s)}
      <td>${esc(r.state)}</td>
      <td class="r">${fmtDuration(r.age_pending_s)}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderManifestsTabs(manifests) {
  if (!manifests.length) return '<p class="muted">No training manifests found.</p>';

  // Tab buttons
  let html = '<div class="tabs">';
  manifests.forEach((m, i) => {
    const name = m._filename?.replace('_manifest.json', '') || `model-${i}`;
    const active = i === 0 ? ' active' : '';
    html += `<button class="tab-btn${active}" onclick="switchTab('manifest', ${i}, this)">${esc(name)}</button>`;
  });
  html += '</div>';

  // Tab panels
  manifests.forEach((m, i) => {
    const ev = m.evaluation?.primary || {};
    const agg = ev.aggregate || {};
    const baseAgg = ev.baseline_aggregate || {};
    const lgbOnlyAgg = ev.lightgbm_only_aggregate || {};
    const w = m.windows || {};
    const isResidual = !!lgbOnlyAgg.mae_s;
    const display = i === 0 ? 'block' : 'none';

    html += `<div class="tab-panel manifest-panel" id="manifest-${i}" style="display:${display}">`;
    html += `<div class="manifest-card">`;
    html += `<div class="meta">trained ${fmtAge(m.trained_at)} · as_of ${esc(w.as_of_date?.slice(0, 10))} · ${esc(m.model_type)}</div>`;
    html += `<div class="meta">train: ${fmtNum(w.train?.rows)} rows (${esc(w.train?.start?.slice(0, 10))}..${esc(w.train?.end?.slice(0, 10))}) · val: ${fmtNum(w.val?.rows)} · holdout: ${fmtNum(w.holdout?.rows)}</div>`;

    // Aggregate metrics
    html += '<table class="metrics"><thead><tr><th></th>';
    if (isResidual) {
      html += '<th class="r">Baseline</th><th class="r">LGB-only</th><th class="r">Residual</th>';
    } else {
      html += '<th class="r">Model</th><th class="r">Baseline</th><th class="r">Delta</th>';
    }
    html += '</tr></thead><tbody>';

    if (isResidual) {
      html += `<tr><td>MAE</td>
        <td class="r">${fmtDuration(baseAgg.mae_s)}</td>
        <td class="r">${fmtDuration(lgbOnlyAgg.mae_s)}</td>
        <td class="r">${fmtDuration(agg.mae_s)}</td></tr>`;
      html += `<tr><td>within-2x</td>
        <td class="r">${fmtPct(baseAgg.within_2x_rate)}</td>
        <td class="r">${fmtPct(lgbOnlyAgg.within_2x_rate)}</td>
        <td class="r">${fmtPct(agg.within_2x_rate)}</td></tr>`;
      if (agg.p90_coverage_rate != null) {
        html += `<tr><td>p90 coverage</td>
          <td class="r">—</td>
          <td class="r">${fmtPct(lgbOnlyAgg.p90_coverage_rate)}</td>
          <td class="r">${fmtPct(agg.p90_coverage_rate)}</td></tr>`;
      }
    } else {
      const maeDelta = (baseAgg.mae_s && agg.mae_s)
        ? ((agg.mae_s - baseAgg.mae_s) / baseAgg.mae_s * 100).toFixed(1) + '%'
        : '—';
      html += `<tr><td>MAE</td>
        <td class="r">${fmtDuration(agg.mae_s)}</td>
        <td class="r">${fmtDuration(baseAgg.mae_s)}</td>
        <td class="r">${esc(maeDelta)}</td></tr>`;
      html += `<tr><td>within-2x</td>
        <td class="r">${fmtPct(agg.within_2x_rate)}</td>
        <td class="r">${fmtPct(baseAgg.within_2x_rate)}</td>
        <td class="r">—</td></tr>`;
      if (agg.p90_coverage_rate != null) {
        html += `<tr><td>p90 coverage</td>
          <td class="r">${fmtPct(agg.p90_coverage_rate)}</td>
          <td class="r">—</td>
          <td class="r">—</td></tr>`;
      }
    }
    html += '</tbody></table>';

    // Per-bucket breakdown
    const buckets = ev.buckets_aggregate;
    const baseBuckets = ev.baseline_buckets_aggregate;
    if (buckets && Object.keys(buckets).length > 0) {
      html += '<table class="metrics"><thead><tr><th>Bucket</th><th class="r">n</th><th class="r">MAE</th><th class="r">Base MAE</th><th class="r">w/in 2x</th><th class="r">Base w/in 2x</th></tr></thead><tbody>';
      for (const name of ['<1m', '1-5m', '5-30m', '30m+']) {
        const b = buckets[name] || {};
        const bb = (baseBuckets || {})[name] || {};
        html += `<tr>
          <td>${esc(name)}</td>
          <td class="r">${fmtNum(b.mae?.eligible_n)}</td>
          <td class="r">${fmtDuration(b.mae_s)}</td>
          <td class="r">${fmtDuration(bb.mae_s)}</td>
          <td class="r">${fmtPct(b.within_2x_rate)}</td>
          <td class="r">${fmtPct(bb.within_2x_rate)}</td>
        </tr>`;
      }
      html += '</tbody></table>';
    }

    // Per-day holdout breakdown
    const perDay = ev.per_day;
    if (perDay && Object.keys(perDay).length > 0) {
      html += '<details><summary class="meta" style="cursor:pointer;margin-top:8px">Per-day holdout breakdown</summary>';
      html += '<table class="metrics"><thead><tr><th>Day</th><th class="r">n</th><th class="r">MAE</th><th class="r">w/in 2x</th><th class="r">p90 cov</th></tr></thead><tbody>';
      for (const [day, d] of Object.entries(perDay).sort()) {
        const n = d.mae?.eligible_n || 0;
        const mae = n ? d.mae.sum_abs_error / n : NaN;
        const w2x = d.within_2x?.eligible_n ? d.within_2x.hit_n / d.within_2x.eligible_n : NaN;
        const p90 = d.p90_coverage?.eligible_n ? d.p90_coverage.covered_n / d.p90_coverage.eligible_n : NaN;
        html += `<tr>
          <td>${esc(day)}</td>
          <td class="r">${fmtNum(n)}</td>
          <td class="r">${fmtDuration(mae)}</td>
          <td class="r">${fmtPct(w2x)}</td>
          <td class="r">${fmtPct(p90)}</td>
        </tr>`;
      }
      html += '</tbody></table></details>';
    }

    html += '</div></div>';
  });
  return html;
}

function loadWalkForwardSummary() {
  const csvPath = path.join(PROJECT_ROOT, 'walk_forward_summary.csv');
  if (!fs.existsSync(csvPath)) return [];
  const lines = fs.readFileSync(csvPath, 'utf8').trim().split('\n');
  if (lines.length < 2) return [];
  const headers = lines[0].split(',');
  return lines.slice(1).map(line => {
    const vals = line.split(',');
    const row = {};
    headers.forEach((h, i) => { row[h] = vals[i]; });
    return row;
  });
}

// Role of each walk-forward config in live serving (live-predictor WAIT_STEM /
// DURATION_STEM / SHADOW_WAIT_STEM). Unknown configs are shown unlabelled.
const WF_CONFIG_ROLE = {
  wait_time_residual_throughput_filtered_baseline: 'served',
  run_duration_residual: 'served',
  wait_qctx_d_priority_flow: 'shadow',
};
const WF_ROWS_PER_CONFIG = 20;

function renderWalkForwardSummary(rows) {
  if (!rows.length) return '<p class="muted">No walk_forward_summary.csv found.</p>';
  rows = [...rows].sort((a, b) => (a.cohort_as_of < b.cohort_as_of ? 1 : a.cohort_as_of > b.cohort_as_of ? -1 : 0));

  // Group by config, preserving insertion order
  const byConfig = {};
  for (const r of rows) {
    if (!byConfig[r.config]) byConfig[r.config] = [];
    byConfig[r.config].push(r);
  }
  const configs = Object.keys(byConfig);

  let html = '<div class="tabs">';
  configs.forEach((cfg, i) => {
    const active = i === 0 ? ' active' : '';
    const role = WF_CONFIG_ROLE[cfg];
    const roleBadge = role ? ` <span class="badge ${role === 'served' ? 'badge-ok' : 'badge-blue'}">${role}</span>` : '';
    html += `<button class="tab-btn${active}" onclick="switchTab('wf', ${i}, this)">${esc(cfg)}${roleBadge}</button>`;
  });
  html += '</div>';

  configs.forEach((cfg, i) => {
    const allCfgRows = byConfig[cfg];
    const cfgRows = allCfgRows.slice(0, WF_ROWS_PER_CONFIG);
    const hasTail = cfgRows.some(r => r['30mplus_wait_p90_miss_guarded'] != null && r['30mplus_wait_p90_miss_guarded'] !== '');
    const display = i === 0 ? 'block' : 'none';
    html += `<div class="tab-panel wf-panel" id="wf-${i}" style="display:${display}">`;
    html += `<table><thead><tr>
      <th>Cohort</th>
      <th class="r">Baseline MAE</th>
      <th class="r">Model MAE</th>
      <th class="r">Δ MAE %</th>
      <th class="r">Model within-2x</th>
      <th class="r">Δ within-2x pp</th>
      <th class="r">p90 cov</th>
      ${hasTail ? '<th class="r" title="share of 30m+ waits above the guarded p90">30m+ p90 miss</th>' : ''}
      <th class="r">Hold rows</th>
    </tr></thead><tbody>`;
    for (const r of cfgRows) {
      const deltaMae = parseFloat(r.delta_mae_pct);
      const deltaW2x = parseFloat(r.delta_within_2x_pp);
      const deltaMaeStyle = !isNaN(deltaMae)
        ? (deltaMae < 0 ? ' style="color:var(--green)"' : ' style="color:var(--red)"') : '';
      const deltaW2xStyle = !isNaN(deltaW2x)
        ? (deltaW2x > 0 ? ' style="color:var(--green)"' : ' style="color:var(--red)"') : '';
      html += `<tr>
        <td>${esc(r.cohort_as_of)}</td>
        <td class="r">${fmtDuration(r.baseline_mae)}</td>
        <td class="r">${fmtDuration(r.model_mae)}</td>
        <td class="r"${deltaMaeStyle}>${!isNaN(deltaMae) ? deltaMae.toFixed(1) + '%' : '—'}</td>
        <td class="r">${fmtPct(r.model_within_2x)}</td>
        <td class="r"${deltaW2xStyle}>${!isNaN(deltaW2x) ? (deltaW2x > 0 ? '+' : '') + deltaW2x.toFixed(1) + 'pp' : '—'}</td>
        <td class="r">${fmtPct(r.p90_coverage)}</td>
        ${hasTail ? `<td class="r">${r['30mplus_wait_p90_miss_guarded'] ? fmtPct(r['30mplus_wait_p90_miss_guarded']) : '—'}</td>` : ''}
        <td class="r">${fmtNum(r.hold_rows)}</td>
      </tr>`;
    }
    html += '</tbody></table>';
    if (allCfgRows.length > cfgRows.length) {
      html += `<div class="meta">Showing newest ${cfgRows.length} of ${allCfgRows.length} cohorts.</div>`;
    }
    html += '</div>';
  });
  return html;
}

function renderDailyHealth(rows) {
  if (!rows.length) return '<p class="muted">No daily health data.</p>';
  let html = `<table class="health-table"><thead><tr>
    <th>Date</th><th class="r">Total</th><th class="r">Comp%</th><th class="r">Exc%</th>
    <th class="r">Wait p99</th><th class="r">Cap p50</th><th class="r">Util</th>
    <th>Exc</th><th>Stuck</th><th>Wait</th><th>Vol</th><th>Comp</th>
    <th>Cap&darr;</th><th>Cap&uarr;</th><th>Util&darr;</th><th>Samp</th>
    <th>Anomaly</th>
  </tr></thead><tbody>`;
  for (const r of rows) {
    const cls = r.is_anomalous ? ' class="row-anomaly"' : '';
    html += `<tr${cls}>
      <td>${esc(r.sample_date?.toISOString?.() ? r.sample_date.toISOString().slice(0, 10) : r.sample_date)}</td>
      <td class="r">${fmtNum(r.n_total)}</td>
      <td class="r">${fmtPct(r.completion_rate)}</td>
      <td class="r">${fmtPct(r.exception_rate)}</td>
      <td class="r">${fmtDuration(r.wait_p99_s)}</td>
      <td class="r">${fmtNum(r.total_capacity_p50)}</td>
      <td class="r">${fmtPct(r.utilization_p50)}</td>
      <td>${flagDot(r.flag_exception_spike)}</td>
      <td>${flagDot(r.flag_stuck_pending_spike)}</td>
      <td>${flagDot(r.flag_wait_p99_spike)}</td>
      <td>${flagDot(r.flag_volume_anomaly)}</td>
      <td>${flagDot(r.flag_low_completion)}</td>
      <td>${flagDot(r.flag_capacity_drop)}</td>
      <td>${flagDot(r.flag_capacity_spike)}</td>
      <td>${flagDot(r.flag_low_utilization)}</td>
      <td>${flagDot(r.flag_sampler_offline)}</td>
      <td>${r.is_anomalous
        ? `<span class="badge badge-warn" title="${esc(r.anomaly_reasons?.join(', '))}">${r.anomaly_reasons?.length || 0} flag${(r.anomaly_reasons?.length || 0) === 1 ? '' : 's'}</span>`
        : '<span class="badge badge-ok">OK</span>'}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

// ─── Daily Health Trend Charts ──────────────────────────────────────────────
// Simplistic inline-SVG line charts (no charting deps). One series per metric,
// tabbed via the same switchTab() mechanism as the manifest/walk-forward tabs.
// Anomalous days get a marker so a visible step/spike can be checked against
// the flags already surfaced in the table below.

const CHART_W = 760, CHART_H = 220;
const CHART_PAD = { top: 14, right: 14, bottom: 26, left: 54 };

function fmtAxisValue(unit, v) {
  if (unit === 'pct') return (v * 100).toFixed(0) + '%';
  if (unit === 'duration') return fmtDur(v);
  return fmtNum(Math.round(v));
}

function chartDateStr(r) {
  return r.sample_date?.toISOString?.()
    ? r.sample_date.toISOString().slice(0, 10)
    : String(r.sample_date).slice(0, 10);
}

// `points`: ascending-by-date [{date, value, anomalous}]. `value` may be null
// (rendered as a gap in the line). `clamp` optionally bounds the y-axis
// (e.g. [0,1] for rate metrics) after the usual 10% padding.
function renderLineChart(points, unit, clamp) {
  const plotW = CHART_W - CHART_PAD.left - CHART_PAD.right;
  const plotH = CHART_H - CHART_PAD.top - CHART_PAD.bottom;

  const finiteValues = points.map(p => p.value).filter(v => v != null && Number.isFinite(v));
  if (finiteValues.length === 0) return '<p class="muted">No data.</p>';

  let yMin = Math.min(...finiteValues);
  let yMax = Math.max(...finiteValues);
  if (yMin === yMax) { yMin -= 1; yMax += 1; }
  const pad = (yMax - yMin) * 0.1;
  yMin -= pad; yMax += pad;
  if (clamp) {
    yMin = Math.max(clamp[0], yMin);
    yMax = Math.min(clamp[1], yMax);
  }

  const n = points.length;
  const xAt = (i) => CHART_PAD.left + (n === 1 ? plotW / 2 : (i / (n - 1)) * plotW);
  const yAt = (v) => CHART_PAD.top + plotH - ((v - yMin) / (yMax - yMin)) * plotH;

  const coords = points.map((p, i) => ({
    x: xAt(i),
    y: (p.value != null && Number.isFinite(p.value)) ? yAt(p.value) : null,
    date: p.date,
    value: p.value,
    anomalous: !!p.anomalous,
  }));

  let d = '';
  let started = false;
  for (const c of coords) {
    if (c.y == null) { started = false; continue; }
    d += (started ? ' L ' : ' M ') + c.x.toFixed(1) + ' ' + c.y.toFixed(1);
    started = true;
  }

  const TICKS = 4;
  let gridSvg = '';
  for (let t = 0; t <= TICKS; t++) {
    const v = yMin + (yMax - yMin) * (t / TICKS);
    const y = yAt(v);
    gridSvg += `<line x1="${CHART_PAD.left}" y1="${y.toFixed(1)}" x2="${CHART_W - CHART_PAD.right}" y2="${y.toFixed(1)}" class="chart-grid"/>`;
    gridSvg += `<text x="${CHART_PAD.left - 8}" y="${(y + 3).toFixed(1)}" class="chart-axis-label" text-anchor="end">${esc(fmtAxisValue(unit, v))}</text>`;
  }

  const xTickCount = Math.min(6, n);
  let xLabelsSvg = '';
  for (let t = 0; t < xTickCount; t++) {
    const i = Math.round(t * (n - 1) / (xTickCount - 1 || 1));
    xLabelsSvg += `<text x="${coords[i].x.toFixed(1)}" y="${CHART_H - 6}" class="chart-axis-label" text-anchor="middle">${esc(points[i].date.slice(5))}</text>`;
  }

  let anomSvg = '';
  for (const c of coords) {
    if (c.anomalous && c.y != null) {
      anomSvg += `<circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="3" class="chart-anom-dot"/>`;
    }
  }

  let lastSvg = '';
  for (let i = coords.length - 1; i >= 0; i--) {
    if (coords[i].y != null) {
      lastSvg = `<circle cx="${coords[i].x.toFixed(1)}" cy="${coords[i].y.toFixed(1)}" r="3.5" class="chart-last-dot"/>`;
      break;
    }
  }

  const jsonAttr = JSON.stringify(coords)
    .replace(/&/g, '&amp;')
    .replace(/'/g, '&#39;');

  return `
  <div class="chart-wrap">
    <svg class="chart-svg" viewBox="0 0 ${CHART_W} ${CHART_H}" preserveAspectRatio="none"
         data-points='${jsonAttr}' data-unit="${unit}"
         onmousemove="chartHover(event, this)" onmouseleave="chartHoverEnd(this)">
      ${gridSvg}
      <path d="${d}" class="chart-line"/>
      ${anomSvg}
      ${lastSvg}
      ${xLabelsSvg}
      <line class="chart-crosshair" x1="0" y1="${CHART_PAD.top}" x2="0" y2="${CHART_PAD.top + plotH}" style="display:none"/>
      <circle class="chart-hover-dot" r="4" style="display:none"/>
    </svg>
    <div class="chart-tooltip" style="display:none"></div>
  </div>`;
}

const DAILY_HEALTH_CHART_METRICS = [
  { key: 'utilization', label: 'Utilization',   unit: 'pct',      clamp: [0, 1], get: r => r.utilization_p50 },
  { key: 'total',        label: 'Total Tasks',   unit: 'count',   clamp: null,   get: r => r.n_total },
  { key: 'completed',    label: 'Completed %',   unit: 'pct',     clamp: [0, 1], get: r => r.completion_rate },
  { key: 'exceptions',   label: 'Exceptions %',  unit: 'pct',     clamp: [0, 1], get: r => r.exception_rate },
  { key: 'waitp99',      label: 'Wait p99',      unit: 'duration', clamp: null,  get: r => r.wait_p99_s },
  { key: 'capp50',       label: 'Cap p50',       unit: 'count',   clamp: null,   get: r => r.total_capacity_p50 },
];

function renderDailyHealthCharts(rows) {
  if (!rows.length) return '<p class="muted">No daily health data.</p>';
  const asc = [...rows].sort((a, b) => chartDateStr(a) < chartDateStr(b) ? -1 : 1);

  let html = '<div class="tabs">';
  DAILY_HEALTH_CHART_METRICS.forEach((m, i) => {
    const active = i === 0 ? ' active' : '';
    html += `<button class="tab-btn${active}" onclick="switchTab('healthchart', ${i}, this)">${esc(m.label)}</button>`;
  });
  html += '</div>';

  DAILY_HEALTH_CHART_METRICS.forEach((m, i) => {
    const points = asc.map(r => ({
      date: chartDateStr(r),
      value: m.get(r) != null ? Number(m.get(r)) : null,
      anomalous: r.is_anomalous,
    }));
    const display = i === 0 ? 'block' : 'none';
    html += `<div class="tab-panel healthchart-panel" id="healthchart-${i}" style="display:${display}">`;
    html += renderLineChart(points, m.unit, m.clamp);
    html += '</div>';
  });
  return html;
}

// Pull the {n,good,warn,bad} group for one flavor (`all` or `done`) out of a
// row, given a wait/run prefix. Lets the band renderer stay flavor-agnostic.
function pickBand(row, prefix, flavor) {
  return {
    n:    row[`${prefix}_${flavor}_n`],
    good: row[`${prefix}_${flavor}_good`],
    warn: row[`${prefix}_${flavor}_warn`],
    bad:  row[`${prefix}_${flavor}_bad`],
  };
}

function bandCellsFor(row, prefix, flavor) {
  const b = pickBand(row, prefix, flavor);
  return bandCells(b.n, b.good, b.warn, b.bad);
}

// Renders a single overall-style two-row table for one flavor ('all' / 'done').
function renderOverallTable(row, flavor) {
  return `<table><thead><tr>
    <th>Side</th><th class="r">n</th><th class="r">good (&le;p50)</th><th class="r">warn (p50–p90)</th><th class="r">bad (&gt;p90)</th>
  </tr></thead><tbody>
    <tr><td>wait</td>${bandCellsFor(row, 'wait', flavor)}</tr>
    <tr><td>run</td>${bandCellsFor(row,  'run',  flavor)}</tr>
  </tbody></table>`;
}

function renderAggregationsOverall(row) {
  if (!row) return '<p class="muted">No data.</p>';
  return `
    <h3>All resolved</h3>
    ${renderOverallTable(row, 'all')}
    <h3>Completed only (reason_resolved = 'completed')</h3>
    ${renderOverallTable(row, 'done')}
  `;
}

// Generic "by-dimension" renderer: one row per dim value, 8 numeric cells
// (4 for wait + 4 for run) for the given flavor. Used for by-day, by-queue,
// and every new breakdown table.
function renderByDimTable(rows, dimLabel, flavor, dimValueFn) {
  if (!rows.length) return '<p class="muted">No resolved predictions in window.</p>';
  let html = `<table><thead><tr>
    <th>${dimLabel}</th>
    <th class="r">wait n</th><th class="r">wait good</th><th class="r">wait warn</th><th class="r">wait bad</th>
    <th class="r">run n</th><th class="r">run good</th><th class="r">run warn</th><th class="r">run bad</th>
  </tr></thead><tbody>`;
  for (const r of rows) {
    html += `<tr><td>${esc(dimValueFn(r))}</td>` +
            bandCellsFor(r, 'wait', flavor) +
            bandCellsFor(r, 'run',  flavor) +
            `</tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderBothFlavors(rows, dimLabel, dimValueFn) {
  return `
    <h3>All resolved</h3>
    ${renderByDimTable(rows, dimLabel, 'all', dimValueFn)}
    <h3>Completed only</h3>
    ${renderByDimTable(rows, dimLabel, 'done', dimValueFn)}
  `;
}

const dayValue = (r) =>
  r.day?.toISOString?.() ? r.day.toISOString().slice(0, 10) : String(r.day);
const dimValue = (r) => r.dim;

function renderAggregationsByDay(rows) {
  return renderBothFlavors(rows, 'Day (UTC)', dayValue);
}

function renderAggregationsByQueue(rows) {
  return renderBothFlavors(rows, 'task_queue_id', (r) => r.task_queue_id);
}

// reason_resolved is the dimension that splits all-resolved vs completed, so
// a "completed-only" flavor would be tautological — render the all-resolved
// flavor only.
function renderAggregationsByReason(rows) {
  if (!rows.length) return '<p class="muted">No resolved predictions in window.</p>';
  return renderByDimTable(rows, 'reason_resolved', 'all', dimValue);
}

function renderAggregationsByScheduler(rows) {
  return renderBothFlavors(rows, 'scheduler_id', dimValue);
}

function renderAggregationsByPriority(rows) {
  return renderBothFlavors(rows, 'priority_at_pending', dimValue);
}

function renderAggregationsByBaselineLevel(rows, side) {
  return renderBothFlavors(rows, `${side} baseline level`, dimValue);
}

function renderAggregationsByBaselineSampleSize(rows, side) {
  return renderBothFlavors(rows, `${side} baseline sample size`, dimValue);
}

function renderAggregationsByWaitBucket(rows) {
  return renderBothFlavors(rows, 'actual wait bucket', dimValue);
}

function renderAggregationsByRunBucket(rows) {
  return renderBothFlavors(rows, 'actual run bucket', dimValue);
}

// Tail miss-rate table. One row per actual-wait bucket; the 30m+ row is the
// metric we gate on, so it's highlighted and annotated against the two gates:
// <35% (experimental) and <30% (broad). Miss rate = bad/n, '—' when n=0.
function renderWaitTailMissRate(rows) {
  if (!rows.length) return '<p class="muted">No resolved predictions in window.</p>';
  let html = `<table><thead><tr>
    <th>actual wait bucket</th><th class="r">n</th><th class="r">misses (&gt;p90)</th><th class="r">miss rate</th>
  </tr></thead><tbody>`;
  for (const r of rows) {
    const n = Number(r.n) || 0;
    const bad = Number(r.bad) || 0;
    const rate = n > 0 ? bad / n : null;
    const isTail = r.dim === '30m+';
    // Gate only the headline tail row; <30% is good, <35% is the experimental
    // ceiling (warn), above is a miss.
    let rateCell = `<td class="r">${fmtPct(rate)}</td>`;
    if (isTail && rate != null) {
      const cls = rate < 0.30 ? 'cell-good' : rate < 0.35 ? 'cell-warn' : 'cell-bad';
      rateCell = `<td class="r ${cls}">${fmtPct(rate)}</td>`;
    }
    const dimCell = isTail
      ? `<td><b>${esc(r.dim)}</b></td>`
      : `<td>${esc(r.dim)}</td>`;
    html += `<tr>${dimCell}<td class="r">${fmtNum(n)}</td><td class="r">${fmtNum(bad)}</td>${rateCell}</tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function fmtDur(s) {
  if (s == null) return '—';
  const x = Number(s);
  if (!Number.isFinite(x)) return '—';
  if (x < 60)   return `${x.toFixed(0)}s`;
  if (x < 3600) return `${(x / 60).toFixed(1)}m`;
  return `${(x / 3600).toFixed(1)}h`;
}

function renderTopMisses(rows, side) {
  if (!rows.length) {
    return '<p class="muted">No misses (actual &gt; p90) in window.</p>';
  }
  let html = `<table><thead><tr>
    <th>task name (normalized)</th>
    <th class="r">misses</th><th class="r">n eligible</th><th class="r">miss rate</th>
    <th class="r">miss ${side} actual p50</th><th class="r">miss ${side} actual p90</th><th class="r">miss predicted p90 (median)</th>
  </tr></thead><tbody>`;
  for (const r of rows) {
    const n = Number(r.n_eligible) || 0;
    const misses = Number(r.misses) || 0;
    const rate = n === 0 ? '—' : `${(100 * misses / n).toFixed(1)}%`;
    html += `<tr>
      <td>${esc(r.task_name)}</td>
      <td class="r">${fmtNum(misses)}</td>
      <td class="r">${fmtNum(n)}</td>
      <td class="r">${rate}</td>
      <td class="r">${fmtDur(r.miss_actual_p50)}</td>
      <td class="r">${fmtDur(r.miss_actual_p90)}</td>
      <td class="r">${fmtDur(r.miss_pred_p90)}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

// ─── CSS ─────────────────────────────────────────────────────────────────────

const CSS = `
  :root {
    --bg: #0d1117; --bg2: #161b22; --bg3: #21262d;
    --fg: #e6edf3; --fg2: #8b949e; --fg3: #484f58;
    --green: #3fb950; --yellow: #d29922; --red: #f85149;
    --blue: #58a6ff; --border: #30363d;
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: 'SF Mono', 'Cascadia Code', 'Fira Code', 'Consolas', monospace;
    font-size: 13px; line-height: 1.5;
    background: var(--bg); color: var(--fg);
    padding: 20px; max-width: 1400px; margin: 0 auto;
  }
  h1 { font-size: 20px; font-weight: 600; margin-bottom: 4px; color: var(--fg); }
  h2 {
    font-size: 14px; font-weight: 600; text-transform: uppercase;
    letter-spacing: 0.05em; color: var(--blue); margin: 28px 0 12px; padding-bottom: 6px;
    border-bottom: 1px solid var(--border);
  }
  h3 { font-size: 13px; font-weight: 600; color: var(--fg); margin-bottom: 4px; }
  .header-meta { color: var(--fg2); font-size: 12px; margin-bottom: 20px; }
  .header-meta a { color: var(--blue); text-decoration: none; }
  .header-meta a:hover { text-decoration: underline; }
  table { border-collapse: collapse; width: 100%; margin-bottom: 16px; }
  th, td { padding: 5px 10px; text-align: left; border-bottom: 1px solid var(--border); }
  th { color: var(--fg2); font-weight: 500; font-size: 11px; text-transform: uppercase; letter-spacing: 0.04em; }
  td { color: var(--fg); }
  .r { text-align: right; }
  .ts { font-size: 12px; color: var(--fg2); }
  .meta { font-size: 12px; color: var(--fg2); margin-bottom: 8px; }
  .muted { color: var(--fg3); }
  .text-warn { color: var(--yellow); }
  .badge {
    display: inline-block; padding: 1px 8px; border-radius: 10px;
    font-size: 11px; font-weight: 600;
  }
  .badge-ok { background: rgba(63,185,80,0.15); color: var(--green); }
  .badge-warn { background: rgba(210,153,34,0.15); color: var(--yellow); }
  .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; }
  .dot-red { background: var(--red); }
  .dot-dim { background: var(--fg3); opacity: 0.3; }
  .manifest-card {
    background: var(--bg2); border: 1px solid var(--border); border-radius: 6px;
    padding: 14px 16px; margin-bottom: 12px;
  }
  .manifest-card table { margin-top: 8px; }
  .metrics th, .metrics td { padding: 4px 10px; }
  .row-anomaly { background: rgba(248,81,73,0.08); }
  .health-table th, .health-table td { padding: 4px 6px; font-size: 12px; }
  .health-table th { font-size: 10px; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
  @media (max-width: 900px) { .grid { grid-template-columns: 1fr; } }
  .section { margin-bottom: 12px; }
  footer { margin-top: 32px; padding-top: 12px; border-top: 1px solid var(--border); color: var(--fg3); font-size: 11px; }
  /* Tabs */
  .tabs { display: flex; gap: 4px; margin-bottom: 12px; flex-wrap: wrap; }
  .tab-btn {
    background: var(--bg3); border: 1px solid var(--border); color: var(--fg2);
    padding: 4px 12px; border-radius: 6px 6px 0 0; cursor: pointer;
    font-family: inherit; font-size: 12px; border-bottom: none;
  }
  .tab-btn:hover { color: var(--fg); background: var(--bg2); }
  .tab-btn.active { background: var(--bg2); color: var(--blue); border-color: var(--blue); border-bottom: 1px solid var(--bg2); }
  .tab-panel { display: none; }
  /* Today */
  .today-summary { display: flex; gap: 24px; margin-bottom: 12px; flex-wrap: wrap; }
  .today-stat { color: var(--fg2); font-size: 13px; }
  .today-stat strong { color: var(--fg); font-size: 16px; }
  .bar { height: 12px; background: var(--blue); border-radius: 2px; opacity: 0.6; min-width: 1px; }
  /* Predictions page */
  .cell-good { background: rgba(63,185,80,0.10);  color: var(--green); }
  .cell-warn { background: rgba(210,153,34,0.10); color: var(--yellow); }
  .cell-bad  { background: rgba(248,81,73,0.10);  color: var(--red); }
  .caveat-banner {
    background: rgba(210,153,34,0.08); border-left: 3px solid var(--yellow);
    padding: 10px 14px; margin: 8px 0 16px; color: var(--fg2); font-size: 12px;
    line-height: 1.5;
  }
  .caveat-banner strong { color: var(--yellow); }
  .pred-counters { display: flex; gap: 24px; margin-bottom: 12px; flex-wrap: wrap; }
  .pred-counter { color: var(--fg2); font-size: 13px; }
  .pred-counter strong { color: var(--fg); font-size: 16px; }
  .mono { font-family: inherit; font-size: 12px; color: var(--fg2); }
  .task-link { color: var(--blue); text-decoration: none; }
  .task-link:hover { text-decoration: underline; }
  .chart-wrap { position: relative; margin-bottom: 16px; }
  .chart-svg { width: 100%; height: auto; display: block; }
  .chart-grid { stroke: var(--border); stroke-width: 1; }
  .chart-axis-label { fill: var(--fg2); font-size: 10px; font-family: inherit; }
  .chart-line { fill: none; stroke: var(--blue); stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
  .chart-anom-dot { fill: var(--yellow); }
  .chart-last-dot { fill: var(--blue); stroke: var(--bg); stroke-width: 1.5; }
  .chart-crosshair { stroke: var(--fg3); stroke-width: 1; }
  .chart-hover-dot { fill: var(--fg); stroke: var(--bg); stroke-width: 1.5; }
  .chart-tooltip {
    position: absolute; pointer-events: none; z-index: 10;
    background: var(--bg3); border: 1px solid var(--border); border-radius: 4px;
    padding: 6px 8px; font-size: 12px; color: var(--fg); white-space: nowrap;
  }
  .chart-tooltip-anom { color: var(--yellow); }
  .badge-bad { background: rgba(248,81,73,0.15); color: var(--red); }
  .badge-blue { background: rgba(88,166,255,0.15); color: var(--blue); }
  .badge-dim { background: var(--bg3); color: var(--fg2); }
  .row-highlight { background: rgba(88,166,255,0.06); }
  .site-nav { display: flex; gap: 2px; flex-wrap: wrap; margin: 6px 0 4px; }
  .site-nav a {
    color: var(--fg2); text-decoration: none; padding: 3px 10px; border-radius: 6px;
    border: 1px solid transparent; font-size: 12px;
  }
  .site-nav a:hover { color: var(--fg); background: var(--bg3); }
  .site-nav a.active { color: var(--blue); border-color: var(--border); background: var(--bg2); }
`;

const TAB_JS = `
function switchTab(group, idx, btn) {
  document.querySelectorAll('.' + group + '-panel').forEach(p => p.style.display = 'none');
  document.getElementById(group + '-' + idx).style.display = 'block';
  btn.parentElement.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
}

function chartUnitFormat(unit, v) {
  if (v == null) return '—';
  if (unit === 'pct') return (v * 100).toFixed(1) + '%';
  if (unit === 'duration') {
    if (v < 60) return v.toFixed(1) + 's';
    if (v < 3600) return (v / 60).toFixed(1) + 'm';
    return (v / 3600).toFixed(1) + 'h';
  }
  return Math.round(v).toLocaleString('en-US');
}

function chartHover(evt, svg) {
  const pts = JSON.parse(svg.dataset.points);
  const unit = svg.dataset.unit;
  const rect = svg.getBoundingClientRect();
  const vb = svg.viewBox.baseVal;
  const mouseX = (evt.clientX - rect.left) * (vb.width / rect.width);

  let nearest = pts[0], bestDist = Infinity;
  for (const p of pts) {
    const dist = Math.abs(p.x - mouseX);
    if (dist < bestDist) { bestDist = dist; nearest = p; }
  }

  const crosshair = svg.querySelector('.chart-crosshair');
  const dot = svg.querySelector('.chart-hover-dot');
  crosshair.setAttribute('x1', nearest.x);
  crosshair.setAttribute('x2', nearest.x);
  crosshair.style.display = 'block';

  const tooltip = svg.parentElement.querySelector('.chart-tooltip');
  if (nearest.value == null) {
    dot.style.display = 'none';
    tooltip.innerHTML = '<strong>' + nearest.date + '</strong><br>No data';
  } else {
    dot.setAttribute('cx', nearest.x);
    dot.setAttribute('cy', nearest.y);
    dot.style.display = 'block';
    tooltip.innerHTML = '<strong>' + nearest.date + '</strong><br>' + chartUnitFormat(unit, nearest.value) +
      (nearest.anomalous ? ' <span class="chart-tooltip-anom">&#9679; anomaly</span>' : '');
  }
  tooltip.style.display = 'block';

  const wrapRect = svg.parentElement.getBoundingClientRect();
  const mouseXInWrap = evt.clientX - wrapRect.left;
  const maxLeft = wrapRect.width - 150;
  tooltip.style.left = Math.min(mouseXInWrap + 12, Math.max(0, maxLeft)) + 'px';
  tooltip.style.top = Math.max(0, evt.clientY - wrapRect.top - 36) + 'px';
}

function chartHoverEnd(svg) {
  svg.querySelector('.chart-crosshair').style.display = 'none';
  svg.querySelector('.chart-hover-dot').style.display = 'none';
  svg.parentElement.querySelector('.chart-tooltip').style.display = 'none';
}
`;

// ─── Shadow (qctx_d) vs served ──────────────────────────────────────────────
// Same population and metric definitions as scripts/weekly-report.sql §2–4:
// completed runs with an observed wait, scored by both the served wait model
// and the shadow wait model (queue_forecast_run_predictions_shadow). Both p90s
// are the guarded values. ~2 min at 14 days, so cached like the aggregations.

const SHADOW_WINDOW_DAYS = parseInt(process.env.SHADOW_WINDOW_DAYS || '14', 10);
const SHADOW_REFRESH_MS = parseInt(process.env.DASHBOARD_SHADOW_INTERVAL_MS || '21600000', 10); // 6 hours
const SHADOW_CACHE_PATH = path.join(OUTPUT_DIR, 'shadow-cache.json');
const SHADOW_CACHE_VERSION = 1;

// v3 contract bars (shadow vs served), as printed by the weekly report.
const V3_BARS = { maeGain: 0.15, w2xGainPp: 5, pinballGain: 0, covLo: 0.88, covHi: 0.93 };

async function queryShadowVsServed(pool, windowDays) {
  const { rows } = await pool.query(`
    WITH scored AS (
      SELECT date_trunc('day', r.pending_at)::date AS d,
             r.wait_duration_s AS a,
             p.wait_p50_s AS sp50, p.wait_p90_s AS sp90,
             s.wait_p50_s AS hp50, s.wait_p90_s AS hp90,
             p.wait_model_version AS sv, s.wait_model_version AS hv,
             CASE WHEN r.wait_duration_s < 60 THEN '1:<1m'
                  WHEN r.wait_duration_s < 300 THEN '2:1-5m'
                  WHEN r.wait_duration_s < 1800 THEN '3:5-30m'
                  ELSE '4:30m+' END AS bucket
      FROM queue_forecast_run_predictions_shadow s
      JOIN queue_forecast_run_predictions p USING (task_id, run_id)
      JOIN queue_forecast_task_runs r USING (task_id, run_id)
      WHERE r.reason_resolved = 'completed'
        AND r.started_at IS NOT NULL
        AND r.wait_duration_s >= 0
        AND s.predicted_at >= now() - make_interval(days => $1)
        AND r.pending_at  >= now() - make_interval(days => $1)
    )
    SELECT CASE WHEN GROUPING(d) = 0 THEN 'day'
                WHEN GROUPING(bucket) = 0 THEN 'bucket'
                ELSE 'all' END AS kind,
           d::text AS d, bucket,
           count(*)::int AS n,
           string_agg(DISTINCT sv, ',') AS served_versions,
           string_agg(DISTINCT hv, ',') AS shadow_versions,
           avg(abs(a - sp50))::float8 AS s_mae,
           avg(abs(a - hp50))::float8 AS h_mae,
           avg((a BETWEEN sp50 / 2 AND sp50 * 2)::int)::float8 AS s_w2x,
           avg((a BETWEEN hp50 / 2 AND hp50 * 2)::int)::float8 AS h_w2x,
           avg(CASE WHEN a >= sp90 THEN 0.9 * (a - sp90) ELSE 0.1 * (sp90 - a) END)::float8 AS s_pin,
           avg(CASE WHEN a >= hp90 THEN 0.9 * (a - hp90) ELSE 0.1 * (hp90 - a) END)::float8 AS h_pin,
           avg((a <= sp90)::int)::float8 AS s_cov,
           avg((a <= hp90)::int)::float8 AS h_cov,
           avg(sp90)::float8 AS s_p90,
           avg(hp90)::float8 AS h_p90
    FROM scored
    GROUP BY GROUPING SETS ((d), (bucket), ())
  `, [windowDays]);
  return {
    overall: rows.find(r => r.kind === 'all') || null,
    byDay: rows.filter(r => r.kind === 'day').sort((a, b) => (a.d < b.d ? -1 : 1)),
    byBucket: rows.filter(r => r.kind === 'bucket').sort((a, b) => (a.bucket < b.bucket ? -1 : 1)),
  };
}

async function queryShadowData(pool) {
  const data = await timed('queryShadowVsServed', queryShadowVsServed(pool, SHADOW_WINDOW_DAYS));
  return { generatedAt: new Date().toISOString(), data };
}

function gainOf(served, shadow) {
  if (served == null || shadow == null || !served) return null;
  return 1 - shadow / served;
}

function fmtSigned(v, digits, suffix = '') {
  if (v == null || !Number.isFinite(v)) return '—';
  return (v > 0 ? '+' : '') + v.toFixed(digits) + suffix;
}

function passBadge(ok) {
  if (ok == null) return '<span class="muted">—</span>';
  return ok ? '<span class="badge badge-ok">PASS</span>' : '<span class="badge badge-bad">MISS</span>';
}

function renderShadowScorecard(o) {
  if (!o || !o.n) return '<p class="muted">No shadow-scored completed runs in window.</p>';
  const maeGain = gainOf(o.s_mae, o.h_mae);
  const pinGain = gainOf(o.s_pin, o.h_pin);
  const w2xPp = (o.h_w2x - o.s_w2x) * 100;
  const rows = [
    ['MAE (p50)', fmtDuration(o.s_mae), fmtDuration(o.h_mae), fmtSigned(maeGain * 100, 1, '%'),
      `gain &ge; ${V3_BARS.maeGain * 100}%`, maeGain >= V3_BARS.maeGain],
    ['within 2x (p50)', fmtPct(o.s_w2x), fmtPct(o.h_w2x), fmtSigned(w2xPp, 1, 'pp'),
      `&ge; +${V3_BARS.w2xGainPp}pp`, w2xPp >= V3_BARS.w2xGainPp],
    ['pinball (p90)', fmtDuration(o.s_pin), fmtDuration(o.h_pin), fmtSigned(pinGain * 100, 1, '%'),
      'gain &gt; 0', pinGain > V3_BARS.pinballGain],
    ['p90 coverage', fmtPct(o.s_cov), fmtPct(o.h_cov), fmtSigned((o.h_cov - o.s_cov) * 100, 1, 'pp'),
      `shadow in [${V3_BARS.covLo}, ${V3_BARS.covHi}]`, o.h_cov >= V3_BARS.covLo && o.h_cov <= V3_BARS.covHi],
  ];
  let html = `<div class="pred-counters">
    <span class="pred-counter"><strong>${fmtNum(o.n)}</strong> completed runs scored by both</span>
  </div>
  <table><thead><tr><th>Metric</th><th class="r">Served</th><th class="r">Shadow</th><th class="r">Δ / gain</th><th>v3 bar</th><th></th></tr></thead><tbody>`;
  for (const [label, s, h, g, bar, ok] of rows) {
    html += `<tr><td>${label}</td><td class="r">${s}</td><td class="r">${h}</td><td class="r">${g}</td><td class="mono">${bar}</td><td>${passBadge(ok)}</td></tr>`;
  }
  html += '</tbody></table>';
  html += `<div class="meta">Served versions: <span class="mono">${esc(o.served_versions)}</span><br>Shadow versions: <span class="mono">${esc(o.shadow_versions)}</span></div>`;
  return html;
}

function renderShadowByDay(rows) {
  if (!rows.length) return '<p class="muted">No data.</p>';
  let html = `<table><thead><tr>
    <th>Day (pending, UTC)</th><th class="r">Runs</th>
    <th class="r">MAE srv</th><th class="r">MAE shd</th><th class="r">MAE gain</th>
    <th class="r">w2x srv</th><th class="r">w2x shd</th>
    <th class="r">cov90 srv</th><th class="r">cov90 shd</th>
    <th class="r">pin90 srv</th><th class="r">pin90 shd</th><th>Shadow model</th>
  </tr></thead><tbody>`;
  for (const r of [...rows].reverse()) {
    const g = gainOf(r.s_mae, r.h_mae);
    const gCls = g == null ? '' : (g >= V3_BARS.maeGain ? ' cell-good' : (g > 0 ? ' cell-warn' : ' cell-bad'));
    const covCls = r.h_cov > V3_BARS.covHi || r.h_cov < V3_BARS.covLo ? ' cell-warn' : ' cell-good';
    const pinCls = r.h_pin < r.s_pin ? ' cell-good' : ' cell-bad';
    html += `<tr>
      <td>${esc(r.d)}</td><td class="r">${fmtNum(r.n)}</td>
      <td class="r">${fmtDuration(r.s_mae)}</td><td class="r">${fmtDuration(r.h_mae)}</td>
      <td class="r${gCls}">${fmtSigned(g == null ? null : g * 100, 1, '%')}</td>
      <td class="r">${fmtPct(r.s_w2x)}</td><td class="r">${fmtPct(r.h_w2x)}</td>
      <td class="r">${fmtPct(r.s_cov)}</td><td class="r${covCls}">${fmtPct(r.h_cov)}</td>
      <td class="r">${fmtDuration(r.s_pin)}</td><td class="r${pinCls}">${fmtDuration(r.h_pin)}</td>
      <td class="mono">${esc(r.shadow_versions)}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderShadowByBucket(rows) {
  if (!rows.length) return '<p class="muted">No data.</p>';
  let html = `<table><thead><tr>
    <th>Actual wait</th><th class="r">Runs</th>
    <th class="r">cov90 srv</th><th class="r">cov90 shd</th>
    <th class="r">miss srv</th><th class="r">miss shd</th>
    <th class="r">mean p90 srv</th><th class="r">mean p90 shd</th>
    <th class="r">MAE srv</th><th class="r">MAE shd</th>
  </tr></thead><tbody>`;
  for (const r of rows) {
    const tail = r.bucket === '4:30m+';
    html += `<tr${tail ? ' class="row-highlight"' : ''}>
      <td>${esc(String(r.bucket).replace(/^\d:/, ''))}${tail ? ' <span class="badge badge-warn">tail</span>' : ''}</td>
      <td class="r">${fmtNum(r.n)}</td>
      <td class="r">${fmtPct(r.s_cov)}</td><td class="r">${fmtPct(r.h_cov)}</td>
      <td class="r">${fmtPct(1 - r.s_cov)}</td><td class="r">${fmtPct(1 - r.h_cov)}</td>
      <td class="r">${fmtDuration(r.s_p90)}</td><td class="r">${fmtDuration(r.h_p90)}</td>
      <td class="r">${fmtDuration(r.s_mae)}</td><td class="r">${fmtDuration(r.h_mae)}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

// ─── Shadow task-group ETA (group-eta-plan.md P2) ───────────────────────────
// Label = completion of the original graph (tasks created <= t_pred) - t0, as
// in weekly-report.sql §6. The weekly report scores groups >= 1 day old; here
// the default is 6h (try p90 span is ~3.2h) so the page is useful while P2 is
// young. Groups still running at that age are excluded and counted on the page,
// since dropping them biases coverage upward.

const GROUP_SCORE_DAYS = parseInt(process.env.GROUP_SCORE_DAYS || '7', 10);
const GROUP_RECENT_HOURS = parseInt(process.env.GROUP_RECENT_HOURS || '6', 10);
const GROUP_SCORE_MIN_AGE_HOURS = parseInt(process.env.GROUP_SCORE_MIN_AGE_HOURS || '6', 10);
const GROUP_SCORE_CACHE_PATH = path.join(OUTPUT_DIR, 'group-score-cache.json');
const GROUP_SCORE_CACHE_VERSION = 1;
const GROUP_SCORE_REFRESH_MS = 24 * 3600 * 1000; // only used when daily mode is off

// The 7-day scorecard scan took ~190 s every hour; it is cached like the
// aggregations and recomputed when the live estimator set changes.
function getGroupEtaScored(pool, estimators) {
  const key = [...estimators].sort().join(',');
  return getCachedResult(pool, {
    label: 'group ETA scorecard',
    path: GROUP_SCORE_CACHE_PATH,
    version: GROUP_SCORE_CACHE_VERSION,
    windowDays: GROUP_SCORE_DAYS,
    refreshMs: GROUP_SCORE_REFRESH_MS,
    isValid: data => data.estimatorsKey === key,
    compute: async p => ({
      data: {
        estimatorsKey: key,
        rows: await timed('queryGroupEtaScored', queryGroupEtaScored(p, GROUP_SCORE_DAYS, estimators, GROUP_SCORE_MIN_AGE_HOURS)),
      },
      generatedAt: new Date().toISOString(),
    }),
  });
}
const GROUP_TRY_BARS = { covLo: 0.85, covHi: 0.93, w2x: 0.70 };
const GROUP_SIZE_BUCKETS = [
  { label: '5–49', lo: 0, hi: 50 },
  { label: '50–199', lo: 50, hi: 200 },
  { label: '200–999', lo: 200, hi: 1000 },
  { label: '1000+', lo: 1000, hi: Infinity },
];

async function queryGroupEtaMeta(pool) {
  const { rows } = await pool.query(`
    SELECT estimator, count(*)::int AS n_24h,
           max(predicted_at) AS last_predicted_at,
           max(model_version) AS model_version
    FROM queue_forecast_group_predictions_shadow
    WHERE predicted_at > now() - interval '24 hours'
    GROUP BY estimator ORDER BY estimator
  `);
  return rows;
}

async function queryGroupEtaScored(pool, days, estimators, minAgeHours) {
  const { rows } = await pool.query(`
    WITH pg AS (
      SELECT DISTINCT task_group_id, t0, t_pred
      FROM queue_forecast_group_predictions_shadow
      WHERE t_pred >= now() - make_interval(days => $1, hours => $3)
        AND t_pred <  now() - make_interval(hours => $3)
        AND estimator = ANY($2)
    ), lab AS (
      SELECT pg.task_group_id,
             extract(epoch FROM max(r.resolved_at) - pg.t0)::float8 AS span,
             count(DISTINCT t.task_id)::int AS graph_size,
             extract(epoch FROM max(r.resolved_at) FILTER (WHERE (r.run_id=0 AND r.started_at IS NULL
               AND r.reason_resolved='deadline-exceeded' AND r.pending_at=r.resolved_at) IS NOT TRUE) - pg.t0)::float8 AS ran_y,
             bool_or(r.task_id IS NULL OR r.resolved_at IS NULL) AS incomplete
      FROM pg
      JOIN queue_forecast_tasks t
        ON t.task_group_id = pg.task_group_id
       AND t.task_created >= pg.t0 AND t.task_created <= pg.t_pred
      LEFT JOIN queue_forecast_task_runs r ON r.task_id = t.task_id
      GROUP BY pg.task_group_id, pg.t0
    )
    SELECT p.task_group_id, coalesce(p.repo_family, '(none)') AS repo_family,
           p.estimator, p.n_known, p.t_pred::date::text AS d,
           l.graph_size, l.ran_y, p.t_pred < now() - interval '3 days' AS mature,
           l.span AS y, p.p50_s AS p50, p.p90_s AS p90, l.incomplete
    FROM queue_forecast_group_predictions_shadow p
    JOIN lab l USING (task_group_id)
    WHERE p.estimator = ANY($2)
  `, [days, estimators, minAgeHours]);
  return rows;
}

async function queryGroupEtaRecent(pool, hours, estimator) {
  const { rows } = await pool.query(`
    WITH p AS (
      SELECT * FROM queue_forecast_group_predictions_shadow
      WHERE estimator = $2 AND t_pred > now() - make_interval(hours => $1)
    ), lab AS (
      SELECT p.task_group_id,
             max(r.resolved_at) AS done_at,
             bool_or(r.task_id IS NULL OR r.resolved_at IS NULL) AS running
      FROM p
      JOIN queue_forecast_tasks t ON t.task_group_id = p.task_group_id
       AND t.task_created >= p.t0 AND t.task_created <= p.t_pred
      LEFT JOIN queue_forecast_task_runs r ON r.task_id = t.task_id
      GROUP BY 1
    )
    SELECT p.task_group_id, coalesce(p.repo_family, '(none)') AS repo_family, p.n_known,
           p.t0, p.p50_s, p.p90_s,
           p.t0 + make_interval(secs => p.p50_s) AS finish_p50,
           p.t0 + make_interval(secs => p.p90_s) AS finish_p90,
           l.running, l.done_at
    FROM p JOIN lab l USING (task_group_id)
    ORDER BY p.t0 DESC
    LIMIT 300
  `, [hours, estimator]);
  return rows;
}

// Preferred estimator for single-estimator views (B1c; see ESTIMATOR_PREFERENCE).
function pickGroupEstimator(meta) {
  return pickEstimator(meta.map(m => m.estimator));
}

async function queryGroupEtaData(pool) {
  // B2* in-flight rows are scored separately (remaining time, weekly report §6b).
  const allMeta = (await timed('queryGroupEtaMeta', queryGroupEtaMeta(pool))).filter(m => isStaticEstimator(m.estimator));
  // Live = predicted within 1h of the newest prediction, so estimators dropped
  // from the pipeline vanish at once but a stalled pipeline hides nothing.
  const newest = Math.max(0, ...allMeta.map(m => new Date(m.last_predicted_at).getTime()));
  const meta = allMeta.filter(m => newest - new Date(m.last_predicted_at).getTime() <= 3600 * 1000);
  const estimators = meta.map(m => m.estimator);
  const primary = pickGroupEstimator(meta);
  const scoredResult = estimators.length ? await getGroupEtaScored(pool, estimators) : null;
  const scored = scoredResult ? scoredResult.data.rows : [];
  const scoredAt = scoredResult ? scoredResult.generatedAt : null;
  const recent = primary
    ? await timed('queryGroupEtaRecent', queryGroupEtaRecent(pool, GROUP_RECENT_HOURS, primary))
    : [];
  return { meta, estimators, primary, scored, scoredAt, recent };
}

function groupMetrics(rows) {
  const n = rows.length;
  if (!n) return { n: 0 };
  const ys = rows.map(r => r.y).sort((a, b) => a - b);
  const med = n % 2 ? ys[(n - 1) / 2] : (ys[n / 2 - 1] + ys[n / 2]) / 2;
  let ae = 0, w2x = 0, cov = 0, pin = 0;
  for (const r of rows) {
    ae += Math.abs(r.y - r.p50);
    if (r.y >= r.p50 / 2 && r.y <= r.p50 * 2) w2x++;
    if (r.y <= r.p90) cov++;
    pin += r.y >= r.p90 ? 0.9 * (r.y - r.p90) : 0.1 * (r.p90 - r.y);
  }
  return { n, medSpan: med, mae: ae / n, w2x: w2x / n, cov90: cov / n, pin90: pin / n };
}

function groupBy(rows, keyFn) {
  const m = new Map();
  for (const r of rows) {
    const k = keyFn(r);
    if (!m.has(k)) m.set(k, []);
    m.get(k).push(r);
  }
  return m;
}

function groupBarCells(m, isTry) {
  if (!m.n) return '<td class="r">0</td>' + '<td class="r">—</td>'.repeat(5);
  const w2xCls = isTry ? (m.w2x >= GROUP_TRY_BARS.w2x ? ' cell-good' : ' cell-bad') : '';
  const covCls = isTry
    ? (m.cov90 >= GROUP_TRY_BARS.covLo && m.cov90 <= GROUP_TRY_BARS.covHi ? ' cell-good' : ' cell-warn')
    : '';
  return `<td class="r">${fmtNum(m.n)}</td>
    <td class="r">${fmtDuration(m.medSpan)}</td>
    <td class="r">${fmtDuration(m.mae)}</td>
    <td class="r${w2xCls}">${fmtPct(m.w2x)}</td>
    <td class="r${covCls}">${fmtPct(m.cov90)}</td>
    <td class="r">${fmtDuration(m.pin90)}</td>`;
}

const GROUP_METRIC_HEADERS = '<th class="r">Groups</th><th class="r">Median span</th><th class="r">MAE</th><th class="r">w2x</th><th class="r">cov90</th><th class="r">pin90</th>';

function scoredComplete(scored) {
  return scored.filter(r => !r.incomplete && r.y > 0);
}

function renderGroupScorecard(g) {
  const done = scoredComplete(g.scored);
  if (!done.length) return '<p class="muted">No fully-resolved predicted groups older than 1 day yet.</p>';
  const byKey = groupBy(done, r => `${r.repo_family}\u0000${r.estimator}`);
  const keys = [...byKey.keys()].sort((a, b) => {
    const [fa, ea] = a.split('\u0000');
    const [fb, eb] = b.split('\u0000');
    if (fa === 'try' && fb !== 'try') return -1;
    if (fb === 'try' && fa !== 'try') return 1;
    return fa === fb ? (ea < eb ? -1 : 1) : (fa < fb ? -1 : 1);
  });
  let html = `<table><thead><tr><th>Family</th><th>Estimator</th>${GROUP_METRIC_HEADERS}</tr></thead><tbody>`;
  for (const k of keys) {
    const [fam, est] = k.split('\u0000');
    html += `<tr><td>${esc(fam)}</td><td class="mono">${esc(est)}</td>${groupBarCells(groupMetrics(byKey.get(k)), fam === 'try')}</tr>`;
  }
  html += '</tbody></table>';
  const groupsAll = new Set(g.scored.map(r => r.task_group_id)).size;
  const groupsInc = new Set(g.scored.filter(r => r.incomplete).map(r => r.task_group_id)).size;
  html += `<div class="meta">${fmtNum(groupsAll)} predicted groups in window; ${fmtNum(groupsInc)} excluded as not fully resolved (still running, or a task with no resolved run). A large excluded share means coverage is optimistic.</div>`;
  return html;
}

function renderGroupTryTrend(g) {
  const done = scoredComplete(g.scored).filter(r => r.repo_family === 'try');
  if (!done.length) return '<p class="muted">No scored try groups yet.</p>';
  const ests = g.estimators.filter(e => done.some(r => r.estimator === e));
  const days = [...new Set(done.map(r => r.d))].sort().reverse();
  const by = groupBy(done, r => `${r.d}\u0000${r.estimator}`);
  let html = `<table><thead><tr><th>Day (t_pred)</th>${ests.map(e => `<th class="r">${esc(e)} n</th><th class="r">${esc(e)} w2x</th><th class="r">${esc(e)} cov90</th>`).join('')}</tr></thead><tbody>`;
  for (const d of days) {
    html += `<tr><td>${esc(d)}</td>`;
    for (const e of ests) {
      const m = groupMetrics(by.get(`${d}\u0000${e}`) || []);
      if (!m.n) { html += '<td class="r">0</td><td class="r">—</td><td class="r">—</td>'; continue; }
      const w2xCls = m.w2x >= GROUP_TRY_BARS.w2x ? ' cell-good' : ' cell-bad';
      const covCls = m.cov90 >= GROUP_TRY_BARS.covLo && m.cov90 <= GROUP_TRY_BARS.covHi ? ' cell-good' : ' cell-warn';
      html += `<td class="r">${fmtNum(m.n)}</td><td class="r${w2xCls}">${fmtPct(m.w2x)}</td><td class="r${covCls}">${fmtPct(m.cov90)}</td>`;
    }
    html += '</tr>';
  }
  html += '</tbody></table>';
  return html;
}

function renderGroupTryBySize(g) {
  const done = scoredComplete(g.scored).filter(r => r.repo_family === 'try');
  if (!done.length) return '<p class="muted">No scored try groups yet.</p>';
  const ests = g.estimators.filter(e => done.some(r => r.estimator === e));
  let html = `<table><thead><tr><th>Tasks known at t_pred</th><th>Estimator</th>${GROUP_METRIC_HEADERS}</tr></thead><tbody>`;
  for (const b of GROUP_SIZE_BUCKETS) {
    for (const e of ests) {
      const rows = done.filter(r => r.estimator === e && r.n_known >= b.lo && r.n_known < b.hi);
      html += `<tr><td>${b.label}</td><td class="mono">${esc(e)}</td>${groupBarCells(groupMetrics(rows), true)}</tr>`;
    }
  }
  html += '</tbody></table>';
  return html;
}

function fmtTs(ts) {
  if (!ts) return '—';
  return new Date(ts).toISOString().replace('T', ' ').slice(5, 16);
}

function groupLink(id) {
  const url = `https://firefox-ci-tc.services.mozilla.com/tasks/groups/${encodeURIComponent(id)}`;
  return `<a class="task-link" href="${url}" target="_blank" rel="noopener">${esc(id)}</a>`;
}

function renderGroupRecent(g) {
  if (!g.recent.length) return '<p class="muted">No group predictions in the window.</p>';
  let html = `<table><thead><tr>
    <th>Task group</th><th>Family</th><th class="r">Tasks</th><th>Pushed (t0)</th>
    <th class="r">p50</th><th class="r">p90</th><th>Finish p50</th><th>Finish p90</th>
    <th>Actual finish</th><th></th><th>API</th>
  </tr></thead><tbody>`;
  for (const r of g.recent) {
    let verdict = '<span class="muted">running</span>';
    let cls = '';
    if (!r.running && r.done_at) {
      const late = new Date(r.done_at) > new Date(r.finish_p90);
      verdict = late ? '<span class="badge badge-bad">LATE</span>' : '<span class="badge badge-ok">in p90</span>';
      cls = late ? ' cell-bad' : (new Date(r.done_at) <= new Date(r.finish_p50) ? ' cell-good' : ' cell-warn');
    } else if (r.running && Date.now() > new Date(r.finish_p90).getTime()) {
      verdict = '<span class="badge badge-warn">past p90</span>';
    }
    html += `<tr>
      <td>${groupLink(r.task_group_id)}</td><td>${esc(r.repo_family)}</td>
      <td class="r">${fmtNum(r.n_known)}</td><td class="ts">${fmtTs(r.t0)}</td>
      <td class="r">${fmtDuration(r.p50_s)}</td><td class="r">${fmtDuration(r.p90_s)}</td>
      <td class="ts">${fmtTs(r.finish_p50)}</td><td class="ts">${fmtTs(r.finish_p90)}</td>
      <td class="ts${cls}">${r.running ? '' : fmtTs(r.done_at)}</td><td>${verdict}</td>
      <td><a class="task-link" href="/api/v0/group/${encodeURIComponent(r.task_group_id)}">json</a></td>
    </tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function renderGroupMeta(g, fitMtime) {
  if (!g.meta.length) return '<p class="muted">No group predictions in the last 24h. Check ~/qf-reports/group-eta.log.</p>';
  const lastAgeMs = Math.min(...g.meta.map(m => Date.now() - new Date(m.last_predicted_at).getTime()));
  let html = `<div class="pred-counters">
    <span class="pred-counter"><strong>${fmtAge(Date.now() - lastAgeMs)}</strong> last predict ${healthBadge(lastAgeMs < 30 * 60 * 1000)}</span>
    <span class="pred-counter"><strong>${fitMtime ? fmtAge(fitMtime) : '—'}</strong> last fit ${healthBadge(fitMtime && Date.now() - fitMtime.getTime() < 30 * 3600 * 1000)}</span>
  </div>
  <table><thead><tr><th>Estimator</th><th class="r">Groups (24h)</th><th>Last prediction</th><th>Model version</th></tr></thead><tbody>`;
  for (const m of g.meta) {
    html += `<tr><td class="mono">${esc(m.estimator)}</td><td class="r">${fmtNum(m.n_24h)}</td><td class="ts">${fmtTs(m.last_predicted_at)}</td><td class="mono">${esc(m.model_version)}</td></tr>`;
  }
  html += '</tbody></table>';
  return html;
}

function groupEtaFitMtime() {
  const p = path.join(PROJECT_ROOT, 'trainer', 'data', 'group_eta', 'live_model.pkl');
  try { return fs.statSync(p).mtime; } catch { return null; }
}

// ─── Generated status page ──────────────────────────────────────────────────

async function queryShadowLive(pool) {
  const { rows } = await pool.query(`
    SELECT wait_model_version AS version, count(*)::int AS n, max(predicted_at) AS last_predicted_at
    FROM queue_forecast_run_predictions_shadow
    WHERE predicted_at >= now() - interval '1 hour'
    GROUP BY 1 ORDER BY n DESC
  `);
  return rows;
}

function latestModelDirs() {
  if (!fs.existsSync(MODELS_DIR)) return [];
  return fs.readdirSync(MODELS_DIR).filter(d => /^\d{4}-\d{2}-\d{2}$/.test(d)).sort().reverse();
}

function statusCard(title, bodyHtml) {
  return `<div class="manifest-card"><h3>${title}</h3>${bodyHtml}</div>`;
}

function kvTable(pairs) {
  return `<table class="metrics"><tbody>${pairs.map(([k, v]) => `<tr><td class="muted">${k}</td><td>${v}</td></tr>`).join('')}</tbody></table>`;
}

const PROGRAMME_STATUS = [
  ['Task-level wait/run predictions', 'LIVE', 'Served by live-predictor; models retrained weekly (Wed 00:00Z walk-forward) and reloaded on restart.'],
  ['qctx_d wait model (Bet 1)', 'SHADOW', 'Scored alongside served since 2026-10-16; judged against the v3 bars on the Shadow page.'],
  ['Hazard / survival tail model (Bet 2)', 'OFFLINE', 'Built in trainer; not walk-forwarded or shadowed yet (group-eta-plan P4).'],
  ['Group ETA P0: dependency edges', 'LIVE', 'Collected inline on queue_forecast_tasks since 2026-11-16.'],
  ['Group ETA P1: edge-free baselines', 'DONE', 'Offline eval 10-08..11-20: B1c passes the try bars (w2x 0.774, cov90 0.937) and is the default.'],
  ['Group ETA P2: shadow estimates', 'SHADOW', 'B0 / B1c (default) / B1c* predicted every 10 min since 2026-11-19; see Group ETA page.'],
  ['Group ETA P3: critical-path replay', 'PLANNED', 'Needs 2-3 weeks of edges (~Dec 7+).'],
  ['Prediction API', 'EXPERIMENTAL', '<a href="#api">/api/v0</a>: read-only JSON by taskId / taskGroupId.'],
];

function programmeBadge(s) {
  const cls = { LIVE: 'badge-ok', DONE: 'badge-ok', SHADOW: 'badge-blue', EXPERIMENTAL: 'badge-blue' }[s] || 'badge-dim';
  return `<span class="badge ${cls}">${s}</span>`;
}

function renderStatusBody(d) {
  const ph = d.predictorHealth || {};
  const versions = (list) => (list && list.length)
    ? list.map(v => `<span class="mono">${esc(v.version || '(null)')}</span> <span class="muted">(${fmtNum(v.n)}/h)</span>`).join('<br>')
    : '<span class="muted">none in last hour</span>';
  const lastAge = ph.last_predicted_at ? Date.now() - new Date(ph.last_predicted_at).getTime() : null;
  const shadowLast = d.shadowLive.length ? d.shadowLive[0].last_predicted_at : null;

  const servingCard = statusCard('Serving', kvTable([
    ['Live predictor', `${fmtAge(ph.last_predicted_at)} ${healthBadge(lastAge != null && lastAge < 5 * 60 * 1000)} · ${fmtNum(ph.preds_1h)} predictions/h`],
    ['Served wait model', versions(ph.wait_versions)],
    ['Served run model', versions(ph.duration_versions)],
    ['Shadow wait model', `${versions(d.shadowLive)} ${shadowLast ? '' : healthBadge(false, 'OFF')}`],
  ]));

  const wfLast = {};
  for (const r of d.wfRows) {
    if (!WF_CONFIG_ROLE[r.config]) continue;
    if (!wfLast[r.config] || r.cohort_as_of > wfLast[r.config]) wfLast[r.config] = r.cohort_as_of;
  }
  const trainingCard = statusCard('Training', kvTable([
    ['Newest model dir', d.modelDirs.length ? `<span class="mono">trainer/data/models/${esc(d.modelDirs[0])}/</span>` : '—'],
    ['Walk-forward last cohort', Object.keys(wfLast).length
      ? Object.entries(wfLast).map(([c, dt]) => `<span class="mono">${esc(c)}</span> <span class="muted">(${WF_CONFIG_ROLE[c]})</span>: ${esc(dt)}`).join('<br>')
      : '—'],
    ['Schedule', 'Walk-forward Wed 00:00Z → live-predictor restart; weekly report Tue 06:00Z'],
  ]));

  const f = d.freshness || {};
  const freshAge = (ts) => ts ? Date.now() - new Date(ts).getTime() : Infinity;
  const collectorCard = statusCard('Collection', kvTable([
    ['Latest pending_at', `${fmtAge(f.latest_pending)} ${healthBadge(freshAge(f.latest_pending) < 30 * 60 * 1000)}`],
    ['Latest enrichment', `${fmtAge(f.latest_enriched)} ${healthBadge(freshAge(f.latest_enriched) < 30 * 60 * 1000)}`],
    ['Worker sampler', `${fmtAge(f.latest_worker_sample)} ${healthBadge(freshAge(f.latest_worker_sample) < 30 * 60 * 1000)}`],
    ['Retention', '60 days by task_created'],
  ]));

  const g = d.groupEta;
  const lastGroupPred = g.meta.length ? g.meta.map(m => m.last_predicted_at).sort().reverse()[0] : null;
  const groupCard = statusCard('Group ETA (shadow)', kvTable([
    ['Live estimators', g.meta.length ? g.meta.map(m => `<span class="mono">${esc(m.estimator)}</span>`).join(', ') : '<span class="muted">none</span>'],
    ['Last predict', `${fmtAge(lastGroupPred)} ${healthBadge(lastGroupPred && freshAge(lastGroupPred) < 30 * 60 * 1000)}`],
    ['Last fit', d.fitMtime ? `${fmtAge(d.fitMtime)} ${healthBadge(freshAge(d.fitMtime) < 30 * 3600 * 1000)}` : '—'],
    ['Model version', g.meta.length ? `<span class="mono">${esc(g.meta[0].model_version)}</span>` : '—'],
  ]));

  const programme = `<table><thead><tr><th>Workstream</th><th>State</th><th>Notes</th></tr></thead><tbody>${
    PROGRAMME_STATUS.map(([w, s, n]) => `<tr><td>${w}</td><td>${programmeBadge(s)}</td><td class="muted">${n}</td></tr>`).join('')
  }</tbody></table>`;

  const api = `<p>Read-only JSON. CORS open, rate-limited per IP. Shadow values are experimental and not used by Taskcluster.</p>
<table><thead><tr><th>Endpoint</th><th>Returns</th></tr></thead><tbody>
<tr><td class="mono">GET /api/v0/task/&lt;taskId&gt;</td><td>Task metadata and each run's served wait/run p50/p90, shadow wait p50/p90, and expected start/finish times.</td></tr>
<tr><td class="mono">GET /api/v0/group/&lt;taskGroupId&gt;</td><td>Shadow group-completion estimates per estimator (finish p50/p90; <code>eta.recommended</code> names the default, currently B1c), group status, and per-task predictions (latest run, up to 5000 tasks).</td></tr>
<tr><td class="mono">GET /api/v0/health</td><td>Service liveness and latest prediction time.</td></tr>
<tr><td class="mono">GET /api/v0/playground/task/&lt;taskId&gt;</td><td>Stored prediction if there is one; otherwise computed on demand (old or not-yet-pending tasks: hypothetical "if it went pending now"). Not stored. Strict per-IP compute limit. See <a class="task-link" href="playground.html">Playground</a>.</td></tr>
<tr><td class="mono">GET /api/v0/playground/group/&lt;taskGroupId&gt;</td><td>Stored group ETA if there is one; otherwise computed on demand from the Taskcluster task list.</td></tr>
</tbody></table>`;

  return `
<h2>Live now</h2>
<div class="grid">${servingCard}${trainingCard}</div>
<div class="grid">${collectorCard}${groupCard}</div>

<h2>Programme</h2>
<div class="meta">Design and status docs live in the repo: <span class="mono">tools/queue-forecasting/group-eta-plan.md</span>, <span class="mono">next-steps.md</span>, <span class="mono">bet2-hazard-survival-design.md</span>.</div>
${programme}

<h2 id="api">Prediction API (v0, experimental)</h2>
${api}

<h2>Archive</h2>
<p><a class="task-link" href="archive.html">Phase 2 decision log (trainer-phase2-decision.md, last updated 2026-09)</a></p>
`;
}

// ─── Page Builders ───────────────────────────────────────────────────────────

const NAV_PAGES = [
  ['index.html', 'Dashboard'],
  ['status.html', 'Status'],
  ['predictions.html', 'Predictions'],
  ['shadow.html', 'Shadow'],
  ['groups.html', 'Group ETA'],
  ['aggregations.html', 'Aggregations'],
  ['playground.html', 'Playground'],
];

function renderNav(active) {
  return `<nav class="site-nav">${NAV_PAGES.map(([href, label]) =>
    `<a href="${href === 'index.html' ? '/' : href}"${href === active ? ' class="active"' : ''}>${label}</a>`).join('')}</nav>`;
}

function renderPage({ title, h1Html, headerMetaHtml, bodyHtml, extraStyle = '', extraScript = '', scriptSrc = '', active = '', refresh = true }) {
  const now = new Date().toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
${refresh ? '<meta http-equiv="refresh" content="900">\n' : ''}<title>${title}</title>
<style>${CSS}${extraStyle}</style>
</head>
<body>
<h1>${h1Html}</h1>
${renderNav(active)}
<div class="header-meta">${headerMetaHtml}</div>
${bodyHtml}
<footer>queue-forecasting · generated ${now}</footer>
${extraScript ? `<script>${extraScript}</script>` : ''}
${scriptSrc ? `<script src="${scriptSrc}" defer></script>` : ''}
</body>
</html>`;
}

function buildPage(data) {
  const now = new Date().toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  const headerMetaHtml = `Generated ${now} · refreshes every ${formatInterval(INTERVAL_MS)}`;
  const bodyHtml = `
<h2>Today (UTC)</h2>
${data.todayHourly}

<h2>Data Collection Health</h2>
<div class="grid">
  <div class="section">
    <h3>Table Sizes</h3>
    ${data.tableHealth}
  </div>
  <div class="section">
    <h3>Stream Freshness</h3>
    ${data.freshness}
  </div>
</div>
<div class="grid">
  <div class="section">
    <h3>Ingestion Windows</h3>
    ${data.ingestion}
  </div>
  <div class="section">
    <h3>Open Issues</h3>
    ${data.openIssues}
  </div>
</div>
<div class="section">
  <h3>Recent Resolutions (1h)</h3>
  ${data.resolutions}
</div>

<h2>Training Results</h2>
<div class="meta">${data.manifestsDir}</div>
${data.manifests}

<h2>Walk-Forward Evaluation</h2>
<div class="meta">Weekly retrain cohorts (newest first). <b>served</b> = model behind live predictions; <b>shadow</b> = scored live but not served. Source: <span class="mono">trainer/walk_forward_summary.csv</span>, written by the Wednesday walk-forward.</div>
${data.walkForward}

<h2>Daily Health (last ${DAILY_HEALTH_WINDOW_DAYS}d)</h2>
${data.dailyHealthCharts}
${data.dailyHealth}
`;
  return renderPage({
    title: 'Queue Forecasting Dashboard',
    h1Html: 'Queue Forecasting Dashboard',
    headerMetaHtml,
    bodyHtml,
    extraScript: TAB_JS,
    active: 'index.html',
  });
}

function buildArchivePage(mdContent) {
  const body = markdownToHtml(mdContent);
  const extraStyle = `
  /* Markdown overrides */
  .md-body h1 { font-size: 22px; margin: 24px 0 8px; color: var(--fg); }
  .md-body h2 { font-size: 16px; margin: 24px 0 8px; text-transform: none; letter-spacing: normal; }
  .md-body h3 { font-size: 14px; margin: 20px 0 6px; }
  .md-body h4 { font-size: 13px; margin: 16px 0 4px; color: var(--blue); }
  .md-body h5, .md-body h6 { font-size: 12px; margin: 12px 0 4px; color: var(--fg2); }
  .md-body p { margin: 6px 0; }
  .md-body ul { margin: 6px 0 6px 20px; }
  .md-body li { margin: 2px 0; }
  .md-body table { margin: 8px 0 16px; }
  .md-body pre {
    background: var(--bg3); border: 1px solid var(--border); border-radius: 4px;
    padding: 10px; overflow-x: auto; margin: 8px 0;
  }
  .md-body code { background: var(--bg3); padding: 1px 4px; border-radius: 3px; font-size: 12px; }
  .md-body pre code { background: none; padding: 0; }
  .md-body blockquote {
    border-left: 3px solid var(--border); padding: 4px 12px; margin: 8px 0;
    color: var(--fg2); font-style: italic;
  }
  .md-body hr { border: none; border-top: 1px solid var(--border); margin: 20px 0; }
  .md-body strong { color: var(--fg); }`;
  const now = new Date().toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  return renderPage({
    title: 'Archive: Phase 2 decision log — Queue Forecasting',
    h1Html: 'Archive: Phase 2 decision log',
    headerMetaHtml: `Historical document, rendered from trainer-phase2-decision.md (last edited 2026-09). For current state see <a href="status.html">Status</a> · generated ${now}`,
    active: 'status.html',
    bodyHtml: `<div class="md-body">\n${body}\n</div>`,
    extraStyle,
  });
}

function buildPredictionsPage(data) {
  const now = new Date().toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  const bodyHtml = `
<h2>Predictor Health</h2>
${data.predictorHealth}

<h2>Last 50 Resolved (predicted vs actual)</h2>
${data.resolvedSample}

<h2>Last 50 Unresolved (in flight)</h2>
${data.unresolvedSample}
`;
  return renderPage({
    title: 'Predictions — Queue Forecasting',
    h1Html: 'Predictions',
    headerMetaHtml: `Generated ${now} · refreshes every ${formatInterval(INTERVAL_MS)}`,
    active: 'predictions.html',
    bodyHtml,
  });
}

function buildAggregationsPage(data) {
  const now = new Date().toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  const generatedAt = new Date(data.generatedAt).toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  const bodyHtml = `
<div class="meta">Window: last ${AGGREGATIONS_WINDOW_DAYS} days · ${data.overallMeta}</div>
<div class="meta">Bands: good (actual &le; p50) · warn (p50 &lt; actual &le; p90) · bad (actual &gt; p90). For a calibrated model expect about 50% / 40% / 10%; p50–p90 is <b>not</b> a 90% interval, it covers about 40% of outcomes. Each section shows two flavors: <b>all resolved</b> matches the existing aggregation page; <b>completed only</b> restricts to <code>reason_resolved = 'completed'</code>, matching the trainer's headline slice.</div>

<h2>Overall</h2>
${data.overall}

<h2>By Day (UTC)</h2>
${data.byDay}

<h2>By Worker Pool (task_queue_id)</h2>
${data.byQueue}

<h2>By reason_resolved</h2>
<div class="meta">Single flavor: this dimension is what separates "all" from "completed".</div>
${data.byReason}

<h2>By scheduler_id</h2>
${data.byScheduler}

<h2>By priority_at_pending</h2>
${data.byPriority}

<h2>By Wait Baseline Level</h2>
<div class="meta">Hierarchical fallback level used by the wait baseline (queue+bucket → queue → priority+bucket → global). <code>(none)</code> means no baseline applied.</div>
${data.byWaitBaselineLevel}

<h2>By Wait Baseline Sample-Size Bucket</h2>
${data.byWaitBaselineSample}

<h2>By Run Baseline Level</h2>
<div class="meta">Hierarchical fallback level used by the duration baseline (metadata_name → normalized_name → kind+test-type → task_queue_id → scheduler_id → global).</div>
${data.byRunBaselineLevel}

<h2>By Run Baseline Sample-Size Bucket</h2>
${data.byRunBaselineSample}

<h2>By Actual Wait Bucket</h2>
${data.byWaitBucket}

<h2>Wait p90 Miss Rate by Actual Wait Bucket</h2>
<div class="meta">Of completed runs with an emitted wait p90, the share whose actual wait exceeded the p90 (a tail miss). The <b>30m+</b> row is the headline tail metric we gate on: <span class="text-warn">&lt;35% experimental</span>, &lt;30% broad.</div>
${data.waitTailMissRate}

<h2>By Actual Run Bucket</h2>
${data.byRunBucket}

<h2>Top Wait Misses (actual &gt; p90, completed only)</h2>
<div class="meta">Highest-volume task names contributing to wait p90 misses.</div>
${data.topWaitMisses}

<h2>Top Run Misses (actual &gt; p90, completed only)</h2>
<div class="meta">Highest-volume task names contributing to run p90 misses.</div>
${data.topRunMisses}
`;
  const tocStyle = `
  .toc {
    position: fixed; top: 20px; left: 16px; width: 230px;
    max-height: calc(100vh - 40px); overflow-y: auto;
    background: var(--bg2); border: 1px solid var(--border); border-radius: 6px;
    padding: 10px 0; font-size: 12px; z-index: 100;
    scrollbar-width: thin; scrollbar-color: var(--bg3) transparent;
  }
  .toc-title {
    padding: 2px 14px 8px; color: var(--fg2); font-size: 11px;
    text-transform: uppercase; letter-spacing: 0.05em; border-bottom: 1px solid var(--border);
    margin-bottom: 4px;
  }
  .toc a {
    display: block; padding: 3px 14px; color: var(--fg2); text-decoration: none;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    border-left: 2px solid transparent;
  }
  .toc a:hover { color: var(--fg); background: var(--bg3); }
  .toc a.active { color: var(--blue); border-left-color: var(--blue); background: rgba(88,166,255,0.06); }
  body.has-toc { margin-left: 260px; margin-right: 16px; }
  @media (max-width: 1200px) { .toc { display: none; } body.has-toc { margin-left: auto; margin-right: auto; } }`;

  const tocScript = `
  (function() {
    var hh = document.querySelectorAll('h2');
    if (!hh.length) return;
    var nav = document.createElement('nav');
    nav.className = 'toc';
    nav.innerHTML = '<div class="toc-title">Sections</div>';
    for (var i = 0; i < hh.length; i++) {
      hh[i].id = 'sec-' + i;
      var a = document.createElement('a');
      a.href = '#sec-' + i;
      a.textContent = hh[i].textContent;
      a.title = hh[i].textContent;
      nav.appendChild(a);
    }
    document.body.insertBefore(nav, document.body.firstChild);
    document.body.classList.add('has-toc');
    var links = nav.querySelectorAll('a');
    function update() {
      var cur = 0;
      for (var i = 0; i < hh.length; i++) { if (hh[i].getBoundingClientRect().top <= 60) cur = i; }
      for (var i = 0; i < links.length; i++) links[i].classList.toggle('active', i === cur);
    }
    window.addEventListener('scroll', update, { passive: true });
    update();
  })();`;

  return renderPage({
    title: 'Aggregations — Queue Forecasting',
    h1Html: 'Prediction Aggregations (served model)',
    headerMetaHtml: `Aggregations computed ${generatedAt} · page rendered ${now} · recomputed ${refreshScheduleText(AGGREGATIONS_REFRESH_MS)}`,
    active: 'aggregations.html',
    bodyHtml,
    extraStyle: tocStyle,
    extraScript: tocScript,
  });
}

function buildStatusPage(data) {
  const now = new Date().toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  return renderPage({
    title: 'Status — Queue Forecasting',
    h1Html: 'Project Status',
    headerMetaHtml: `Generated ${now} from live data · refreshes every ${formatInterval(INTERVAL_MS)}`,
    bodyHtml: renderStatusBody(data),
    active: 'status.html',
  });
}

function buildShadowPage(result) {
  const now = new Date().toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  const computed = new Date(result.generatedAt).toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  const d = result.data;
  const bodyHtml = `
<div class="caveat-banner"><strong>Shadow = scored, not served.</strong> The shadow wait model
(<span class="mono">wait_qctx_d_priority_flow</span>) predicts every run alongside the served model, but only the served
prediction is used. Population: completed runs with an observed wait, pending in the last ${SHADOW_WINDOW_DAYS} days,
scored by both models (same definitions as weekly report §2–4). Both p90s are guarded values. Promotion is judged against the
v3 contract bars below; shadow over-coverage (&gt; 0.93) is the recurring failure.</div>

<h2>Scorecard (last ${SHADOW_WINDOW_DAYS} days)</h2>
${renderShadowScorecard(d.overall)}

<h2>Per day</h2>
<div class="meta">MAE gain cell: green &ge; 15% (bar), amber 0–15%, red &lt; 0. Shadow cov90 amber when outside [0.88, 0.93]. pin90 shadow green when lower than served. Today's row is partial.</div>
${renderShadowByDay(d.byDay)}

<h2>By actual wait bucket</h2>
<div class="meta">p90 coverage and miss rate per actual-wait bucket. The <b>30m+</b> row is the tail headline: the group ETA is a max over tasks, so tail misses dominate it.</div>
${renderShadowByBucket(d.byBucket)}
`;
  return renderPage({
    title: 'Shadow vs Served — Queue Forecasting',
    h1Html: 'Shadow vs Served (wait)',
    headerMetaHtml: `Computed ${computed} · page rendered ${now} · recomputed ${refreshScheduleText(SHADOW_REFRESH_MS)}`,
    bodyHtml,
    active: 'shadow.html',
  });
}

function buildGroupsPage(g, fitMtime) {
  const now = new Date().toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  const bodyHtml = `
<div class="caveat-banner"><strong>Internal shadow estimates.</strong> For each task group (push), we predict when
the original graph will finish: <b>label</b> = latest resolution among tasks created by the prediction time, minus
<b>t0</b> (earliest task_created). The prediction is made once, ~2 min after the decision task resolves. Estimators:
<b>B0</b> history by family &times; size; <b>B1c</b> (default) max over tasks of per-task-name offset quantiles; <b>B1c*</b>
B1c with per-family calibration. From Dec 17, try stores only the preferred available static forecast (B1c, then B1c*, then B0). Older comparison rows remain in the scorecard. Not shown to users. Internal try bars: cov90 in [${GROUP_TRY_BARS.covLo}, ${GROUP_TRY_BARS.covHi}], w2x &ge; ${GROUP_TRY_BARS.w2x}.</div>

<p><a href="#experiments">View remaining time experiments and decisions ↓</a></p>
<h2>Pipeline</h2>
${renderGroupMeta(g, fitMtime)}
${renderPilots(g.pairs, g.scored, groupMetrics)}

<h2>Scorecard (last ${GROUP_SCORE_DAYS} days, groups &ge; ${GROUP_SCORE_MIN_AGE_HOURS}h old)</h2>
<div class="meta">Only fully resolved groups (the weekly report uses &ge; 1 day; the official scorecard is there). w2x = actual within [p50/2, 2&times;p50]; cov90 = actual &le; p90. Bars colour try rows only.</div>
${renderGroupScorecard(g)}

<h2>Try: per day</h2>
${renderGroupTryTrend(g)}

<h2>Try: by group size</h2>
<div class="meta">Known weak spot: try groups with 200+ tasks are under-covered after calibration (offline cov90 0.78; 0.68 at 1000+). Size-based calibration did not improve the offline benchmark.</div>
${renderGroupTryBySize(g)}

${renderExperiments()}

<h2>Recent groups (last ${GROUP_RECENT_HOURS}h, ${esc(g.primary || '—')})</h2>
<div class="meta">Times UTC (MM-DD HH:MM). Actual finish cell: green &le; p50, amber &le; p90, red late. Newest first, max 300.</div>
${renderGroupRecent(g)}
`;
  return renderPage({
    title: 'Group ETA — Queue Forecasting',
    h1Html: 'Task-Group ETA (shadow)',
    headerMetaHtml: `Generated ${now} · refreshes every ${formatInterval(INTERVAL_MS)}` +
      (g.scoredAt ? ` · scorecard computed ${esc(g.scoredAt.replace('T', ' ').slice(0, 16))}Z (${refreshScheduleText(GROUP_SCORE_REFRESH_MS)})` : '') +
      ' · design: group-eta-plan.md',
    bodyHtml,
    active: 'groups.html',
  });
}

function getShadowData(pool) {
  return getCachedResult(pool, {
    label: 'shadow',
    path: SHADOW_CACHE_PATH,
    version: SHADOW_CACHE_VERSION,
    windowDays: SHADOW_WINDOW_DAYS,
    refreshMs: SHADOW_REFRESH_MS,
    compute: queryShadowData,
  });
}

// ─── Playground ──────────────────────────────────────────────────────────────

// Static page; all data comes from /api/v0/playground/* at view time, rendered
// by src/dashboard/playground.js (external file: the page's CSP forbids inline
// script). No meta refresh, so a reload never wipes what the user typed.
const PLAYGROUND_JS = path.join(__dirname, 'dashboard', 'playground.js');

const PLAYGROUND_STYLE = `
  .pg-forms { display: grid; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); gap: 16px; margin: 12px 0 20px; }
  .pg-forms form { background: var(--bg2); border: 1px solid var(--border); border-radius: 6px; padding: 14px; }
  .pg-forms label { display: block; color: var(--fg2); margin-bottom: 6px; }
  .pg-forms input { font: inherit; width: 100%; padding: 6px 8px; background: var(--bg); color: var(--fg);
    border: 1px solid var(--border); border-radius: 4px; margin-bottom: 8px; }
  .pg-forms input:invalid:not(:placeholder-shown) { border-color: var(--red); }
  .pg-forms button { font: inherit; padding: 5px 14px; background: var(--bg3); color: var(--fg);
    border: 1px solid var(--border); border-radius: 4px; cursor: pointer; }
  .pg-forms button:hover { border-color: var(--blue); }
  #pg-result h3 { margin: 16px 0 6px; }
`;

function buildPlaygroundPage() {
  const input = (id, label) => `<label for="${id}">${label}</label>
<input id="${id}" name="${id}" type="text" inputmode="text" autocomplete="off" spellcheck="false"
  maxlength="22" minlength="22" pattern="[A-Za-z0-9_\\-]{22}" placeholder="22-character slugid, e.g. fYGu9NkrSB6-1esocoAHYw" required>`;
  return renderPage({
    title: 'Playground — queue-forecasting',
    h1Html: 'Playground',
    headerMetaHtml: 'Look up a task or task group. Stored predictions are shown as is; otherwise one is computed on demand (rate-limited per IP).',
    active: 'playground.html',
    refresh: false,
    extraStyle: PLAYGROUND_STYLE,
    scriptSrc: 'playground.js',
    bodyHtml: `
<div class="pg-forms">
<form id="pg-task-form" autocomplete="off">
${input('pg-task', 'Task id')}
<button type="submit">Predict task</button>
<div class="meta">Wait and run time. Old (60+ days) or not-yet-pending tasks are predicted as if they went pending now.</div>
</form>
<form id="pg-group-form" autocomplete="off">
${input('pg-group', 'Task group id')}
<button type="submit">Predict group</button>
<div class="meta">Edge-free group completion estimate (B0, B1c, B1c*), from the tasks known 2 min after the decision task resolved.</div>
</form>
</div>
<div id="pg-result"></div>
<noscript><p class="text-warn">The playground needs JavaScript.</p></noscript>
<div class="caveat-banner"><strong>Experimental.</strong> Not used by Taskcluster scheduling. On-demand results are cached for 5 minutes and never stored.</div>
`,
  });
}

function writePlayground() {
  fs.mkdirSync(OUTPUT_DIR, { recursive: true });
  fs.writeFileSync(path.join(OUTPUT_DIR, 'playground.html'), buildPlaygroundPage());
  fs.copyFileSync(PLAYGROUND_JS, path.join(OUTPUT_DIR, 'playground.js'));
}

// ─── Main Loop ───────────────────────────────────────────────────────────────

async function generate() {
  // Static, DB-independent: publish first so a failing query never hides it.
  try {
    writePlayground();
  } catch (err) {
    console.error(`[dashboard-gen] playground page failed: ${err.message}`);
  }
  // Keep the pool at one as defense in depth: adding a Promise.all here later
  // must not reintroduce concurrent temp-file-heavy dashboard queries.
  const pool = new pg.Pool({ connectionString: DATABASE_URL, max: 1 });
  try {
    const tableHealth = await timed('queryTableHealth', queryTableHealth(pool));
    const freshness = await timed('queryFreshness', queryFreshness(pool));
    const ingestion = await timed('queryIngestion', queryIngestion(pool));
    const openIssues = await timed('queryOpenIssues', queryOpenIssues(pool));
    const dailyHealth = await timed('queryDailyHealth', queryDailyHealth(pool));
    const resolutions = await timed('queryRecentResolutions', queryRecentResolutions(pool));
    const todayHourly = await timed('queryTodayHourly', queryTodayHourly(pool));
    const predictorHealth = await timed('queryPredictorHealth', queryPredictorHealth(pool));
    const recentResolved = await timed('queryRecentResolved', queryRecentResolved(pool));
    const recentUnresolved = await timed('queryRecentUnresolved', queryRecentUnresolved(pool));

    const manifests = loadLatestManifests();
    const latestDir = manifests.length ? manifests[0]._date_dir : 'none';
    const wfRows = loadWalkForwardSummary();

    const html = buildPage({
      tableHealth: renderTableHealth(tableHealth),
      freshness: renderFreshness(freshness),
      ingestion: renderIngestion(ingestion),
      openIssues: renderOpenIssues(openIssues),
      resolutions: renderResolutions(resolutions),
      manifests: renderManifestsTabs(manifests),
      manifestsDir: `Latest: trainer/data/models/${latestDir}/`,
      dailyHealth: renderDailyHealth(dailyHealth),
      dailyHealthCharts: renderDailyHealthCharts(dailyHealth),
      todayHourly: renderTodayHourly(todayHourly),
      walkForward: renderWalkForwardSummary(wfRows),
    });

    fs.mkdirSync(OUTPUT_DIR, { recursive: true });
    fs.writeFileSync(path.join(OUTPUT_DIR, 'index.html'), html);

    const predictionsHtml = buildPredictionsPage({
      predictorHealth:  renderPredictorHealth(predictorHealth),
      resolvedSample:   renderResolvedSample(recentResolved),
      unresolvedSample: renderUnresolvedSample(recentUnresolved),
    });
    fs.writeFileSync(path.join(OUTPUT_DIR, 'predictions.html'), predictionsHtml);

    // Archived decision log (was the status page until 2026-11).
    const mdPath = path.join(PROJECT_ROOT, 'trainer-phase2-decision.md');
    if (fs.existsSync(mdPath)) {
      const md = fs.readFileSync(mdPath, 'utf8');
      fs.writeFileSync(path.join(OUTPUT_DIR, 'archive.html'), buildArchivePage(md));
    }

    // Group ETA: meta + recent are live every cycle; the scorecard is cached daily.
    let groupEta = { meta: [], estimators: [], primary: null, scored: [], recent: [] };
    try {
      groupEta = await queryGroupEtaData(pool);
    } catch (err) {
      console.error(`[dashboard-gen] group ETA queries failed: ${err.message}`);
    }
    try {
      groupEta.pairs = await queryPilotPairs(pool);
    } catch (err) {
      console.warn(`[dashboard-gen] pilot counts unavailable: ${err.message}`);
    }
    const fitMtime = groupEtaFitMtime();
    fs.writeFileSync(path.join(OUTPUT_DIR, 'groups.html'), buildGroupsPage(groupEta, fitMtime));

    let shadowLive = [];
    try {
      shadowLive = await timed('queryShadowLive', queryShadowLive(pool));
    } catch (err) {
      console.error(`[dashboard-gen] shadow live query failed: ${err.message}`);
    }
    fs.writeFileSync(path.join(OUTPUT_DIR, 'status.html'), buildStatusPage({
      predictorHealth, freshness, shadowLive, groupEta, fitMtime,
      modelDirs: latestModelDirs(), wfRows,
    }));

    // Publish the frequently-changing pages before a due aggregation refresh.
    // A cold refresh can take around 30 minutes at production volume.
    console.log(`[${new Date().toISOString()}] live dashboard written to ${OUTPUT_DIR}/`);

    // Shadow comparison (~2 min) on its own cache so it never invalidates the
    // much slower aggregations cache, and runs before it.
    try {
      const shadowResult = await getShadowData(pool);
      fs.writeFileSync(path.join(OUTPUT_DIR, 'shadow.html'), buildShadowPage(shadowResult));
      console.log(`[${new Date().toISOString()}] shadow page written to ${OUTPUT_DIR}/`);
    } catch (err) {
      console.error(`[dashboard-gen] shadow page failed: ${err.message}`);
    }

    const aggregationResult = await getAggregationsData(pool);
    const {
      aggOverall, aggByDay, aggByQueue, aggByReason, aggByScheduler, aggByPriority,
      aggByWaitBaselineLevel, aggByWaitBaselineSample,
      aggByRunBaselineLevel, aggByRunBaselineSample,
      aggByWaitBucket, aggByRunBucket, waitTailMissRate,
      topWaitMisses, topRunMisses,
    } = aggregationResult.data;
    const aggregationsHtml = buildAggregationsPage({
      generatedAt: aggregationResult.generatedAt,
      overall:     renderAggregationsOverall(aggOverall),
      overallMeta: aggOverall && aggOverall.window_first_resolved
        ? `data range ${new Date(aggOverall.window_first_resolved).toISOString().slice(0, 10)} → ${new Date(aggOverall.window_last_resolved).toISOString().slice(0, 10)}`
        : 'no resolved predictions in window',
      byDay:                  renderAggregationsByDay(aggByDay),
      byQueue:                renderAggregationsByQueue(aggByQueue),
      byReason:               renderAggregationsByReason(aggByReason),
      byScheduler:            renderAggregationsByScheduler(aggByScheduler),
      byPriority:             renderAggregationsByPriority(aggByPriority),
      byWaitBaselineLevel:    renderAggregationsByBaselineLevel(aggByWaitBaselineLevel, 'wait'),
      byWaitBaselineSample:   renderAggregationsByBaselineSampleSize(aggByWaitBaselineSample, 'wait'),
      byRunBaselineLevel:     renderAggregationsByBaselineLevel(aggByRunBaselineLevel, 'run'),
      byRunBaselineSample:    renderAggregationsByBaselineSampleSize(aggByRunBaselineSample, 'run'),
      byWaitBucket:           renderAggregationsByWaitBucket(aggByWaitBucket),
      waitTailMissRate:       renderWaitTailMissRate(waitTailMissRate),
      byRunBucket:            renderAggregationsByRunBucket(aggByRunBucket),
      topWaitMisses:          renderTopMisses(topWaitMisses, 'wait'),
      topRunMisses:           renderTopMisses(topRunMisses, 'run'),
    });
    fs.writeFileSync(path.join(OUTPUT_DIR, 'aggregations.html'), aggregationsHtml);
    console.log(`[${new Date().toISOString()}] aggregations dashboard written to ${OUTPUT_DIR}/`);
  } finally {
    await pool.end();
  }
}

async function loop() {
  // eslint-disable-next-line no-constant-condition
  while (true) {
    try {
      await generate();
    } catch (err) {
      console.error(`[${new Date().toISOString()}] dashboard generation failed:`, err.message);
    }
    await new Promise(r => setTimeout(r, INTERVAL_MS));
  }
}

if (process.argv.includes('--playground-only')) {
  // Publish just the static playground page + script (no DB), then exit.
  writePlayground();
  console.log(`[dashboard-gen] playground written to ${OUTPUT_DIR}/`);
} else if (process.argv.includes('--once')) {
  generate().catch(err => { console.error(err); process.exit(1); });
} else {
  loop();
}
