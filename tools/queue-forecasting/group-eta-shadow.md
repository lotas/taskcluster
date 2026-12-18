# C1 shadow pilot and session handoff · December 17, 2026

## Resume here

Work from ~/dev/taskcluster/tools/queue-forecasting. Read [research](group-eta-research.md), [signals](group-eta-signals.md) and [plan](group-eta-plan.md). Local taskcluster/todo.md tracks priorities. Source and trainer directories are mounted on the live system. Check git status and ~/qf-reports/group-eta.log before changes. Keep one research job at a time, single threaded, low priority. Keep the existing group and task fits, B1c, B2* and B2q* running unchanged.

**Live as of Dec 17.** Both isolated pilots are active. The C1 migration ran before the first 31-pair dry run (5.2 seconds), first insert (3.1 seconds) and idempotence check (zero new rows). First insert at 15:33:47 UTC. The pilot follows B2q* by two minutes. The M4 flag is on, and the collector and retention service picked up the changes. A one-off inventory found 172 standalone workers, all active within one hour, none quarantined and all with unknown capacity. Do not interpret inventory as free slots.

The collector's historical API retry list contained 32,367 unenriched tasks. No recorded run event for those tasks fell within the last 30 days. After restart, retries produced about 200 HTTP 404s per minute. The automatic sweep now defers tasks with a known last run event older than 30 days, in batches of up to 1,000 checks and 200 fetches. A new Pulse event removes the deferral. Unknown dates remain eligible. No historical tasks were deleted by this change.

Three groups from the 15:40 baseline batch acquired 13 additional original-graph tasks through late enrichment. C1 initially rejected the entire 16:02 batch. After isolating graph mismatches, a manual retry recovered the other 18 rows. Mismatched groups stay in the eligible count. The 17:13 UTC independent SQL audit of 100 recorded checkpoints matched original-graph size, running and pending counts, very-low M4 pending and 30-minute starts, and reconstructed claims exactly. No pending staging work appeared in that sample. This does not establish full parity or exercise a high-pressure episode.

The initial pilot uses the [median-only correction](group-eta-research.md) in trainer/data/initial-shadow/model.txt, SHA-256 b50265d354ed9963a1295723a50036b9a5f7d82984b44a26cd69cbd29f75176d. All 25,360 training outputs matched after serialization. The first dry run took 2.9 seconds for 31 pairs. First insert 16:24:56 UTC, retry zero. It runs one minute after the baseline at minutes 1,11,21,31,41,51. Its migration is migrate-initial-shadow.sql and its command is scripts/group_eta_initial.sh with --write for recording. Remove only that cron line to stop it. Both pilots use the 60-day retention policy. No served routing changed.

From 16:00 UTC the default static job records one estimate per try group using B1c, B1c* and B0 in descending preference. Explicit --estimators B0,B1c,B1c* restores comparison writes. The Dec 15 weekly report had try accuracy of 71.6% for B1c, 69.6% for B1c* and 58.2% for B0. Preserve non-try comparisons, where B0 helped release_beta and unknown groups and B1c* improved autoland coverage. B2* remains the paired fallback used by the in-flight job. Keep the single-task wait challenger, whose post-cap pooled comparison improved MAE by 7.9% and accuracy by 5.49 percentage points. These results span versions.

**Operations.** Check ~/qf-reports/group-eta{,-initial,-c1}.log. The generated groups.html includes live pairing counts and delayed scores. Counts exclude baseline inserts before activation and the most recent 20 minutes. The daily scorecard cache supplies labels at least 72 hours old. Timely scores exclude groups already complete at pilot insertion. Pilot versions and activation boundaries are pinned in src/dashboard/group-eta-pilots.js. Update those when replacing an artifact. Check crontab before using any activation steps below.

```bash
db=(docker compose exec -T postgres psql -U postgres -d forecasting -v ON_ERROR_STOP=1)
c1=(-v version=c1-v1-3a9c9eca8508c000 -v since=2026-12-17T15:33:47Z)
"${db[@]}" "${c1[@]}" < scripts/group_eta_c1_health.sql
"${db[@]}" "${c1[@]}" < scripts/group_eta_c1_audit.sql
"${db[@]}" "${c1[@]}" < scripts/group_eta_c1_report.sql
"${db[@]}" -v version=initial-v1-b50265d354ed9963 -v since=2026-12-17T16:24:57Z < scripts/group_eta_initial_report.sql
```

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

Require two consecutive full passing shadow weeks, at least 60% within 2× and 85–93% P90 coverage at each checkpoint. Check paired P90 loss, large revisions, forecast lag, group-weighted results and quiet versus congested days. The SQL covers the pooled paired metrics. It also reports finish revisions and prediction lag. The detailed rows separate timely and late forecasts and classify load by the existing ten-to-one M4 gate. Below-gate observations include moderate workloads. No promotion decision from retrospective data.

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

## Earlier sandbox verification

The December 17 run passed 437 trainer tests, the queue count, API sample, worker inventory and dashboard Node test files, Ruff checks on the changed Python scripts, shell syntax and git diff checks. The local dashboard preview has 22 studies. The C1 tests exercise model serialization, full input assembly, missing capacity, post-checkpoint predictions, dependency failures followed by retries, M4 guard timing and forecast alignment. No database integration test ran in the sandbox. The anonymous Worker Manager probe failed at DNS resolution.

The original session kept temporary replay inputs in /tmp/qf-dec17-hour. For a local rerun while that cache exists, set these arrays from trainer/ before using the commands above. Use a new output directory for new fits. For a clean machine, rebuild inputs using the research note.

```bash
old=/tmp/qf-dec17-hour
history=("$old"/{old,states,pressure,capacity,competition-old}.parquet)
later=(/tmp/qf-{final,combined-active,pressure,deps,capacity}.parquet "$old/competition-new.parquet")
saved=("$old/old-fitted.parquet" /tmp/qf-hw.parquet)
```

The existing full-history predictions are in "$old/absolute". Use that directory in the auxiliary effect command when reusing this cache. The forecast comparison uses its own short-history control.

## December 17 · 18:33 UTC operational check

Both jobs ran after the 18:30 baseline. The database held 359 C1 pairs and 267 initial pairs including startup and recent rows. In the prospective window with a 20-minute grace period, initial paired 191/191, mean additional delay 60 s, with one upper bound raised to the median. C1 paired 138/141, 80/83, 49/52 and 18/19 at +15/+30/+60/+120. Mean additional delays were 117/119/121/113 s. All ten unmatched rows were the three graphs with late enrichment. No missing worker samples or M4 guard activations in these pairs. A second 100-checkpoint audit at 18:25 matched all six counts.

Across 36 worker samples all had an API match within 90 s. Average timestamp difference 15.1 s, mean API minus local claims +0.3, mean absolute difference 2.6, largest gap 29. Peak API pending count 511. Keep the sources separate.

Of 14 successive revisions observed at +120, seven C1 median finishes moved over 30 minutes vs five B2q*. At +60 it was 18 of 45 for both. At +30 C1 had 16 of 88 vs 19 for B2q*. Recheck as the sample grows. No 72-hour outcomes yet. Verified the generated dashboard HTML and its first scheduled refresh, 446 trainer tests and 26 targeted Node tests. No public endpoint or mature scorecard was verified.
