# C1 shadow pilot and session handoff · December 17, 2026

## Resume here

Work from ~/dev/taskcluster/tools/queue-forecasting. Read [research](group-eta-research.md), [signals](group-eta-signals.md) and [plan](group-eta-plan.md). Local taskcluster/todo.md tracks priorities. Source and trainer directories are mounted on the live system. Check git status and ~/qf-reports/group-eta.log before changes. Keep one research job at a time, single threaded, low priority. Keep the existing group and task fits, B1c, B2* and B2q* running unchanged.

**State at handoff.** Code and a local candidate exist. The migration, live dry run, writes, collector flag, retention restart and scheduling have not been applied. The development sandbox could not access Docker or PostgreSQL. Public dashboard publication is unverified. The next action on a connected host is the database and dry-run check below. Do not infer a live deployment from the presence of a model file or a dashboard study.

The frozen model is trainer/data/c1-shadow/model.txt, a gitignored native LightGBM artifact. SHA-256 is 3a9c9eca8508c00019134a81401542d77c2add795bcb3afc2ccb178249dc4be3. It was trained with a December 17 cutoff on the available archived cohorts ending December 7. Version c1-v1-3a9c9eca8508c000 includes the artifact hash. Keep the file immutable for the pilot. Use a new version if the feature logic or guard changes. A separate December 5 fit reproduced all 509 archived P50 and P90 forecasts exactly after serialization. That test used archived feature matrices. Live feature parity and database costs remain unverified.

## Data flow

The standalone job consumes recent try B2q* rows after the existing transaction has committed. It reconstructs the known graph and the four checkpoint states, reads the task forecasts recorded by that checkpoint, and reconstructs M4 demand and starts from run events. Worker samples older than 15 minutes are treated as missing. The task query uses indexed equality on the production and staging M4 queue IDs found in the frozen worker cache. Earlier substring-based features pool both. Reassess that choice in a new model version. An eight-day lookback bounds queue reads. Compare this with the replay cache, especially for stale pending tasks. The model consumes 66 predictors and one monotone deadline input. One stored row contains both estimators, which share a median. C1m applies the [late M4 rule](group-eta-research.md) to the upper bound only.

A separate table prevents accidental exposure through existing API estimator selection. Each row includes the model and reference versions, checkpoint, reference creation time, actual shadow insertion time, graph start and float32 feature values as JSON. The deadline grid is fixed by scripts/group_eta_c1.py. The key prevents duplicate writes on retries. The job scans the last 20 minutes of baseline inserts with checkpoints no older than 30 minutes, at most 100 pairs per run. A failure rolls back that batch. The default is dry run. No catch-up over a long outage. Statement and lock timeouts are 10 and 1 seconds. A process lock prevents overlapping C1 jobs.

**Timing limitation.** The pilot follows B2q* on a later tick. A historical event timestamp can precede its arrival in the database. Existing B2q* inputs, retries, dependency failure propagation and delayed enrichment may reflect updates since the checkpoint. Treat it as a prospective comparison with recorded lag. Inspect late predictions and completed-before-insert rows before relying on it. For strict as-of validation, capture features in the original prediction snapshot or retain ingestion timestamps and replay them.

## Activation on the deployment host

Confirm database headroom and a completed baseline prediction first. The migration adds two isolated tables. No existing prediction rows change. Use the configured database operator if the local role differs. Run from tools/queue-forecasting.

```bash
docker compose ps
docker compose exec -T postgres psql -U postgres -d forecasting -v ON_ERROR_STOP=1 < migrate-c1-shadow.sql
sha256sum trainer/data/c1-shadow/model.txt
time scripts/group_eta_c1.sh
```

A zero-row dry run does not exercise extraction. Repeat just after a busy prediction tick. Inspect query latency and memory before enabling writes. Compare raw counts, feature missingness, age, known graph size and outputs to the archived pipeline for a sample of identical checkpoints. Test one write and repeat it to check idempotence. Keep shadows internal.

```bash
scripts/group_eta_c1.sh --write
scripts/group_eta_c1.sh --write
docker compose exec -T postgres psql -U postgres -d forecasting -c \
  "SELECT model_version,c_min,count(*),max(predicted_at),avg((features->>'capacity_sample_missing')::int) FROM queue_forecast_c1_shadow GROUP BY 1,2"
```

Once checked, use a separate cron entry two minutes after the regular ten-minute predictions. Log the exact first enabled time in UTC for coverage reporting. Avoid duplicating existing cron entries.

```cron
2-59/10 * * * * ~/dev/taskcluster/tools/queue-forecasting/scripts/group_eta_c1.sh --write >> ~/qf-reports/group-eta-c1.log 2>&1
```

For the optional M4 collector pilot set QF_M4_API_COUNTS=1 in the deployment .env and recreate only the collector to pick up its environment. Use an appropriate maintenance window for the Pulse reconnect. The implementation batches at most one latest pair per matching queue per sync, capped at 64 queues, with no additional API calls. An unsuccessful write loses that batch. The new counts never replace the existing run-derived claims. Restart the retention service to include both tables under the existing expiry policy. Check the Compose service names before running these commands.

```bash
docker compose --profile full up -d --no-deps --force-recreate collector
docker compose --profile full restart retention
docker compose exec -T postgres psql -U postgres -d forecasting -c \
  "SELECT task_queue_id,max(sampled_at),count(*) FROM queue_forecast_api_counts GROUP BY 1"
```

Rollback by removing only the C1 schedule and disabling the collector flag on the next collector recreation. Preserve recorded rows for analysis. No model routing rollback is required.

## Evaluation

Set SINCE to the actual activation timestamp. Wait for mature groups. The report pairs the same B2q* rows with both variants, excludes incomplete graphs and nonpositive remaining time, and reports coverage of eligible checkpoints separately.

```bash
docker compose exec -T postgres psql -U postgres -d forecasting -v ON_ERROR_STOP=1 \
  -v version=c1-v1-3a9c9eca8508c000 -v since="${SINCE:?pilot start in UTC}" < scripts/group_eta_c1_report.sql
```

Require two consecutive full passing shadow weeks, at least 60% within 2× and 85–93% P90 coverage at each checkpoint. Check paired P90 loss, large revisions, forecast lag, group-weighted results and quiet versus congested days. The SQL covers the pooled paired metrics. It also reports finish revisions and prediction lag. Workload breakdowns and live dashboard integration are follow-up work. No promotion decision from retrospective data.

## Reproduce offline

From trainer/ use the single-thread settings and shell arrays in [the research note](group-eta-research.md). The later active file must cover all warm-up and scoring groups. Use a fresh output directory. Never overwrite the deployed model. Temporary paths on this host may disappear. The current replay inputs under /tmp/qf-dec17-hour and /tmp/qf-*.parquet are disposable.

```bash
python -m scripts.group_eta_c1 "$out/candidate.txt" --cutoff 2026-12-17 --history "${history[@]}" --later "${later[@]}"
python -m scripts.group_eta_outcomes "${later[0]}" "$out/outcomes.parquet"
python -m scripts.group_eta_auxiliary "$out/outcomes.parquet" "$out/aux.parquet" "${later[@]}"
python -m scripts.group_eta_aux_effect "${saved[1]}" "$out/aux.parquet" "$out/absolute" "$out/aux-effect.csv"
python -m scripts.group_eta_service "$out/fine.csv" --frequency 15min
python -m scripts.group_eta_backlog "$out/fine.csv" "$out/backlog.csv"
python -m scripts.group_eta_backlog_effect "$out/backlog.csv" "${saved[1]}" "$out/backlog-effect" "${later[@]}"
```

## Local verification

The December 17 run passed 437 trainer tests, the queue count, API sample, worker inventory and dashboard Node test files, Ruff checks on the changed Python scripts, shell syntax and git diff checks. The local dashboard preview has 22 studies. The C1 tests exercise model serialization, full input assembly, missing capacity, post-checkpoint predictions, dependency failures followed by retries, M4 guard timing and forecast alignment. No database integration test ran in the sandbox. The anonymous Worker Manager probe failed at DNS resolution.

The original session kept temporary replay inputs in /tmp/qf-dec17-hour. For a local rerun while that cache exists, set these arrays from trainer/ before using the commands above. Use a new output directory for new fits. For a clean machine, rebuild inputs using the research note.

```bash
old=/tmp/qf-dec17-hour
history=("$old"/{old,states,pressure,capacity,competition-old}.parquet)
later=(/tmp/qf-{final,combined-active,pressure,deps,capacity}.parquet "$old/competition-new.parquet")
saved=("$old/old-fitted.parquet" /tmp/qf-hw.parquet)
```

The existing full-history predictions are in "$old/absolute". Use that directory in the auxiliary effect command when reusing this cache. The forecast comparison uses its own short-history control.
