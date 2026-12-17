# Task-Group ETA — Fast-Path Plan
See the [C1 pilot handoff](group-eta-shadow.md) for deployment status, reproducibility, evaluation and rollback.

See the [December 17 deadline experiments](group-eta-research.md) and [Queue and Worker Manager capacity review](group-eta-signals.md). Keep B2q* serving pending independent quiet and congested replays.

Date: 2026-11-16 (updated 2026-11-20). Status: P0-P2 live; see "Status and next steps". Owner: ykurmyza.

Goal: produce *internal* group-completion estimates (p50/p90 ranges) as soon as
possible, measure them honestly, and get to a user-visible experiment
only once they clear bars. Builds on `next-steps.md` §4.4/§6 and
`bet2-hazard-survival-design.md`; keeps group work outside the v3 task-level
contract (05aa4eda) — it gets its own contract later (auto-research Phase 7).

## What we already have (verified 2026-11-16)

- Every task row: `task_group_id`, `task_created` (≈ defined time), `repo_family`,
  `normalized_name`, `max_run_time_s`; runs carry `pending_at`, `started_at`,
  `resolved_at`, `reason_resolved`.
- So **pre-pending blocked time = `pending_at - task_created` is already derivable**,
  and group span = `max(resolved_at) - min(task_created)` is computable for the
  last ~60 days (retention).
- Group profile, 2026-11-12 00–12Z, groups with ≥20 tasks:

  | family | groups | median tasks | median span | p90 span |
  |---|---|---|---|---|
  | try | 176 | 52 | 44 min | 193 min |
  | autoland | 97 | 62 | 234 min | 418 min |
  | release_beta | 17 | 452 | 306 min | 328 min |

- Per-task wait p50/p90 (served + qctx_d shadow) and run p50/p90 exist live.
- Hazard model (Bet 2) exists in trainer, offline only — not walk-forwarded, not shadowed.

## What's missing

1. **Dependency edges.** The collector fetches the full task definition during
   enrichment (`src/collector.js` `backgroundApiFetch`) but drops `dependencies`,
   `requires`, `deadline`. 60-day retention means every day not collected is lost.
2. Group-level labels + eval harness (none).
3. Composition logic (per-task distributions → group-max distribution) — unspecced.
4. A tail model good enough that the max isn't dominated by misses
   (live 30m+ wait p90 coverage ≈ 0.54 on 11-02..11-10).

## Plan

### P0 — Collect edges — DONE (live 2026-11-16 14:38Z)
- `queue_forecast_tasks.dependencies TEXT[]` + `requires`, `deadline`, `dependency_count`,
  written by the enrichment UPDATE from `taskDef` (no extra API calls). NULL count =
  not collected; 0 = no deps. Full coverage from 2026-11-17.
- First shipped as an edge table; moved inline 2026-11-17 09:31Z after measuring
  ~173 B/edge incl. PK (~26 GB at 60d). Inline is ~65 MB/day before TOAST.
- Weekly report §5 tracks coverage. No backfill: history starts 2026-11-16.

### P1 — Edge-free baselines — DONE 2026-11-17
- `trainer/scripts/group_eta_baselines.py` (`extract` per-day cache, `eval` walk-forward).
  Host run: `/tmp/qf-trainer-venv/bin/python -m scripts.group_eta_baselines ...` from trainer/,
  `DATABASE_URL` from ../.env with `@postgres:5432` -> `@127.0.0.1:5433`. Cache:
  `~/qf-group-eta/tasks/<day>.parquet` (09-20..11-15). Report: `~/qf-group-eta/report.md`.
- Definitions: t0 = earliest task_created; t_pred = decision task (task_id == task_group_id,
  97% of groups) resolved + 120s; label = completion of tasks created <= t_pred, minus t0.
  Groups need >= 5 known tasks, all resolved. Train 14d, calibrate on the last 4 present days.
- Estimators: B0 history (family × size), B1c = max over tasks of the per-(family,name)
  offset quantile (comonotone), B1i = independent product (over-covers, dropped), `*` =
  per-family multiplicative calibration.
- Offline result, try, n=31k, 10-08..11-12: **B1c\* w2x 0.731, cov90 0.893 (passes)**;
  B1c 0.783/0.944; B0 0.615/0.897; B1i 0.52/0.996. Weak spot: try groups with 200+ tasks
  under-covered after calibration (cov 0.78; 0.68 for 1000+). Late Oct dip (w2x 0.54-0.65,
  10-21..28), probably pre-outage degradation.

### P2 — Internal shadow estimates — LIVE since 2026-11-19
- `trainer/scripts/group_eta_live.py` (`fit`, `predict`) via `scripts/group_eta_live.sh`,
  compose service `group-eta` (trainer image, 6g). Cron (user's crontab): fit 07:15Z daily (04:15Z until 12-02: collided with the Wed walk-forward),
  predict every 10 min; log `~/qf-reports/group-eta.log`. Model + cache:
  `trainer/data/group_eta/` (gitignored). Live estimators: B0, B1c, B1c\*.
- Table `queue_forecast_group_predictions_shadow` (PK group+estimator, retention on predicted_at).
- Viewer: `scripts/group_eta_show.sh [hours=6] [family=try] [estimator=B1c*]`.
- Scoring: weekly report §6 (groups older than 1 day). The first full scorecard will be in the 11-24 report.
- Early live read 11-20 (try n=1285, groups >= 3h old): B1c w2x 0.795 / cov 0.927 (passes);
  B1c\* 0.781 / 0.945 (slightly wide). Try spans rose 11-18/19 (median 29 min vs 11-13);
  confirmed in offline data too, so this is a real shift.
- Fixed 11-20: decision tasks that expire at their 24h deadline stretched the scan window and
  caused a timeout. Groups whose decision task took >= 6h are now skipped.

### P3 — Critical-path replay (after ≥2–3 weeks of edges, ~Dec 7+)
Per `next-steps.md` §6: (a) critical path with actual durations → graph sufficiency;
(b) predicted run p50/p90; (c) + predicted wait; (d) queue-pressure scenarios.
Compare to B1; adopt only if it beats B1 on try p90 coverage/within-2x.

### P4 — Tail model in the loop (parallel, from week 2)
- Add hazard config to walk-forward + live shadow (needs predictor support).
- Composition: qctx_d for centre, hazard for tail; feed into the P1/P3 group-max.

### P5 — User-facing experiment (gated)
Only after two consecutive weeks of P2 shadow meeting bars on try, and a separate
group contract. Range + confidence, never a single "finished at" timestamp
(`next-steps.md` §5).

## Update 2026-11-24

- **Week-1 live scorecard** (weekly report 11-24 §6, try n=3354, groups >= 1 day old): B1c w2x 0.754 / cov 0.918 /
  pinball 40.5 min; B1c\* 0.719 / 0.894 / 43.9; B0 0.359 / 0.886. Both B1c variants pass the try bars.
- **Size-aware calibration (B1c\*\*) tried and not deployed.** `fit_calibration_sized` in group_eta_baselines.py:
  per (family x size bucket) factors where the bucket has >= 30 calibration groups, family fallback otherwise.
  Offline eval 10-08..11-20 (cache extended to 11-23; report `~/qf-group-eta/report.md`, previous one kept as
  `report-2026-11-17.md`), try n=42.9k:

  | estimator | w2x | cov90 | pinball90 min | cov 200-1000 | cov 1000+ |
  |---|---|---|---|---|---|
  | B1c | **0.774** | 0.937 | **40.0** | 0.893 | 0.921 |
  | B1c\* | 0.731 | 0.889 | 47.1 | 0.773 | 0.695 |
  | B1c\*\* | 0.735 | 0.895 | 44.8 | 0.868 | 0.757 |

  B1c\*\* fixes most of B1c\*'s large-group under-coverage, but uncalibrated B1c beats both on w2x and pinball
  in every week 10-05..11-22. Calibration refits B1 on the window minus the 4 cal days, and that loss outweighs
  the correction. B1c is slightly over the 0.93 cov ceiling offline (0.937) but inside it live (0.918) and in the
  latest offline week (0.906). B1c\*\* stays offline-only (computed by `predict_all` when the fit has `cal_cs`;
  the live default `--estimators` is unchanged).
- **Decision (user, 11-24): B1c is the default estimator.** `ESTIMATOR_PREFERENCE` / `pickEstimator` in
  `src/scorer/group-eta.js` drive groups.html and `eta.recommended` in `/api/v0/group` and the playground.
- Weak spot is unchanged and is not a calibration problem: try 200-1000 tasks w2x 0.60, 1000+ w2x 0.45.
  The levers are in-flight re-estimates (B2) and critical path (P3).

### B2 in-flight re-estimates — offline eval 2026-11-24
`trainer/scripts/group_eta_inflight.py` (tests `tests/test_group_eta_inflight.py`). At tau = t_pred + {15,30,60,120} min,
tasks that have already resolved drop out. Each running task contributes its per-key offset quantile conditioned on
offset > elapsed (B1 CDFs), and the group value is the max over tasks. **B2\*** = B2 x per-(checkpoint, family) factors on
remaining time, fitted on the last 4 training days. Scored on REMAINING time for groups still running at tau, against static B1c
floored at elapsed. Test 10-08..11-20; report `~/qf-group-eta/report-inflight.md`.

| try, checkpoint | n | static w2x / cov / pin | B2\* w2x / cov / pin |
|---|---|---|---|
| +15 min | 18.4k | 0.490 / 0.862 / 88.0 | 0.558 / 0.870 / 77.7 |
| +30 min | 14.2k | 0.402 / 0.836 / 109.3 | 0.492 / 0.869 / 83.5 |
| +60 min | 9.9k | 0.278 / 0.791 / 144.0 | 0.465 / 0.868 / 86.5 |
| +120 min | 6.3k | 0.163 / 0.712 / 179.0 | 0.458 / 0.873 / 76.0 |

- Uncalibrated B2 over-covers (0.93-0.98): the max of many conditional p90s is wide. B2\* lands at ~0.87 at every
  checkpoint and in every size bucket, at the same pinball.
- Mid-flight, the static estimate degrades fast (coverage 0.71 and w2x 0.16 at +120 min). B2\* holds its accuracy.
- Within-2x on remaining time (0.46-0.56) is still under 0.70. Remaining-time ratios are a harsher metric than span
  ratios, so a remaining-time bar needs to be agreed before anything user-facing.
- Next: live shadow. Re-estimate running groups at each checkpoint in `group_eta_live.py predict`. This needs task
  resolution state in LIVE_TASKS_SQL and B2\* factors fitted in `fit`. Store as estimator `B2*+<c>m` in the existing
  table (PK group+estimator). Then add §6 scoring by checkpoint.

### B2\* live shadow — 2026-11-26
- `group_eta_live.py fit` also fits B2\* remaining-time factors per (checkpoint, family) on the last `CAL_DAYS` present
  training days, with the full-window B1 tables (`group_eta_inflight.fit_b2_factors`; the offline eval now calls the same
  helpers, `predict_b2_star`). Pickle key `b2_factors`; first fit 2026-11-26 12:13Z (try f90 0.77/0.64/0.53/0.57 at
  +15/30/60/120 min).
- `predict` (B2\* on by default, `--no-b2` to skip): for every static row whose tau = t_pred + c fell in
  (now - lookback, now - 120 s] and that has no `B2*+<c>m` row yet, rebuild the original graph (created in [t0, t_pred])
  with per-task resolution state and score B2\* **at tau**: a task counts as running unless it has runs, none unresolved,
  and its last resolution is <= tau. A late cron run therefore gives the same answer. Only groups with a task running at
  tau get a row. Cost: ~7 s cold per cycle (task_group_id + task_created bitmap, ~40k tasks).
- Rows: estimator `B2*+15m` ... `B2*+120m` in `queue_forecast_group_predictions_shadow`. **t_pred column = the static
  t_pred**, not tau. Every reader defines the label (original graph) by t_pred, so keeping it static keeps them
  correct; tau comes from the name. p50/p90 are spans from t0, floored at elapsed.
- Kept out of the static views: §6 and groups.html (`isStaticEstimator` in src/scorer/group-eta.js), the API and the
  playground (`getGroup` filter). Scored in weekly report **§6b** on remaining time by checkpoint, next to B1c-static
  floored at elapsed (as offline). Viewer: `scripts/group_eta_show.sh 6 try 'B2*+30m'`.

### B2q\* queue-aware in-flight re-estimates — offline + live shadow 2026-12-02
Why: B2\* conditions each still-running task on its 14-day per-name offset history. macOS try offsets switch
regime from day to day (daily median 37..667 min), so on fast days the p50 is hours too long (todo 2026-11-30).
B2q (`scripts/group_eta_queueaware.py`) instead uses each task's own served prediction from
`queue_forecast_run_predictions`. A running task finishes at started + D | D > elapsed, with D ~ lognormal(run
p50/p90). A pending task finishes at pending + W | W > waited + D. A task with no run pending at tau keeps the
B2 history quantile (mode `b1`). The group value is the max over tasks, calibrated with B2\*-style remaining-time
factors (B2q\*).

Offline, try, 10-08..11-20, label ran, remaining time (`~/qf-group-eta/b2q-cap/report-b2q.md`):

| c | w2x B2q\* / B2\* | cov90 | MAE min | pin90 min |
|---|---|---|---|---|
| +15 | 0.646 / 0.608 | 0.875 / 0.856 | 95 / 98 | 38.2 / 43.5 |
| +30 | 0.611 / 0.535 | 0.869 / 0.837 | 117 / 121 | 46.4 / 53.1 |
| +60 | 0.563 / 0.465 | 0.863 / 0.813 | 158 / 165 | 66.2 / 70.8 |
| +120 | 0.522 / 0.363 | 0.858 / 0.774 | 226 / 243 | 87.5 / 90.3 |

- The eval must apply the wait deadline cap (`cap_waits`, approx. deadline = created + 24 h). Stored wait predictions
  before 2026-11-24 13:08Z are uncapped (osx-m4 p50 up to 437k s). Uncapped, the 11-16..22 week alone made B2q's MAE
  2x B2\*'s (`~/qf-group-eta/b2q`).
- Wins 6/7 weeks. In 11-16..22 the MAE is still worse (206 vs 171), while cov and pinball are as good or better.
- Mode `queue` (an unscheduled task gets its queue's latest served wait) lost on pinball in every family. Dropped.
- By family: B2q\* is as good as or better than B2\* on autoland/central/release_beta, worse on other (pin 118 vs 81), and
  bad on unknown (calibrated factors blow up). Live writes it for every family; read §6b per family.

**Live shadow since 2026-12-02 (user OK):** `fit` also extracts the run cache for the calibration days
(`<data-dir>/runs`, older files deleted) and stores `b2q_factors`. If this step fails, the static/B2\* fit is kept.
`predict --b2` writes `B2q*+<c>m` rows for the same due checkpoints as B2\*, computed at tau from `B2Q_RUNS_SQL`.
In-flight estimators are now recognized by a `+` in the name (`isStaticEstimator`, api.js, weekly §6, the B2\* due
query), so B2q rows stay out of the static views. §6b scores both; B1c-static is counted once per checkpoint.

### G4 Label: blocked tasks — offline 2026-11-27 (not live)

Groups can resolve more than once. In try 11-13..11-17 (6,852 usable groups) the group end was set by a
`deadline-exceeded` task in 3.9% of groups and by a canceled task in 4.3%. Blocked tasks are dependents of a
failed task that never run: one run, created `exception` at the deadline, never started,
`pending_at == resolved_at` (verified in `queue_forecast_task_runs`). Each one pinned the span at ~24h and put a
24h spike in the per-task offset CDFs. Other cases were small in 537 live try groups:
- manual reruns: 6 groups (1 set the end);
- auto retries: 81 groups (kept; they are real);
- tasks added after t_pred (actions/retriggers): 30 groups, already excluded from the label.

Code: `group_eta_baselines.py --label ran` (and `group_eta_inflight.py --label ran`). `blocked_mask` tasks
don't set `end` and are dropped from `fit_b1`; they stay in `known` as prediction inputs. Default `all` is
unchanged and is what the live fit uses. Reports: `~/qf-group-eta/label-{all,ran}/`. The `all` run reproduces
11-24 (try B1c 0.774/0.937/40.0).

Test 10-08..11-20, try (label ran vs all):

| est | w2x | cov90 | MAE min | pin90 min |
|---|---|---|---|---|
| B1c | 0.795 (0.774) | 0.917 (0.937) | 45 (94) | 19.5 (40.0) |
| B1c* | 0.752 (0.731) | 0.891 (0.889) | 48 (100) | 22.2 (47.1) |
| B0 | 0.607 (0.581) | 0.888 (0.893) | 55 (109) | 30.2 (51.3) |

B1c is still the best and now sits inside the cov90 band [0.85, 0.93]. Autoland B1c MAE 93 -> 29 min.

B2* (try, remaining time, label ran; `all` in brackets):

| c | w2x | cov90 |
|---|---|---|
| +15 | 0.608 (0.558) | 0.856 (0.870) |
| +30 | 0.535 (0.492) | 0.837 (0.869) |
| +60 | 0.465 (0.465) | 0.813 (0.868) |
| +120 | 0.363 (0.458) | 0.774 (0.873) |

B2* still beats static at every checkpoint (static cov 0.81/0.77/0.69/0.58). With the clean label it
UNDER-covers from +30m. This is not specific to groups with blocked tasks: the without/with split is
0.836/0.843 at +30 and 0.775/0.772 at +120. It is also not mainly in-sample calibration: a B2*o variant (B1 refit
without the cal days, like B1c*) gained only +0.01..0.03 cov and lost w2x/pinball, so it was dropped. Open
suspects: the e*TAIL_MULT branch for overdue tasks (the 24h mass used to pad these), and drift between the last
4 cal days and test.

**Live since 2026-11-27 14:03Z (user OK):** the live fit uses `label="ran"` and the offline default is `ran`.
The same blocked rule is in SQL: weekly §6/§6b, `group_eta_show.sh`, and api.js `originalGraph.actualFinish`.
The SQL rule is `run_id = 0 AND started_at IS NULL AND reason_resolved = 'deadline-exceeded' AND
pending_at = resolved_at`, tested with `IS NOT TRUE`. The model version string is unchanged
(`edgefree-v1-2026-11-27`): rows predicted after 14:03Z use the new fit. Live check: today's (old-label) models
scored on the new label over 11-24..11-26 try groups give B1c w2x 0.735 / cov 0.905 (old label 0.721 / 0.887).
Canceled groups (4.3%): left as-is by decision (not predictable).

Open: (1) B2* under-coverage on the clean label (above); (2) live blocked-task detection. Before its deadline a
blocked task has no run, so B2* and the API count it as running and a group with a failed task stays "running"
for up to ~24h. Fix: no-run task + failed dependency (from `dependencies`) = blocked.

#### G4 (c) live blocked-task detection — 2026-12-04

Rule (same everywhere): a task is **blocked** when it has no run yet, `requires = all-completed` (99.7% of
tasks; `all-resolved` tasks run anyway), and a dependency's latest run ended with a final non-completed
reason, or that dependency is itself blocked (transitive). Retried reasons are `completed`, `worker-shutdown`,
`claim-expired` and `intermittent-task`: on 12-03 12:00-13:00Z every `worker-shutdown`, `claim-expired` and
`intermittent-task` run had a next run. Final reasons are `failed` (4/676 rerun by hand), `canceled`,
`deadline-exceeded`, `malformed-payload` and `internal-error`.

Sequencing (user decision 12-04): the API and show script now. B2*/B2q* predict and fit switch only after the
first B2q shadow read (~12-08), so that read has no break in the middle.

- **API live 12-04 (api restarted):** `src/api.js` `GROUP_SUMMARY_SQL` is a recursive CTE over the group's
  tasks. `orig_unresolved` leaves blocked tasks out, so the original graph is `done` once only blocked tasks
  remain, and the finish is unchanged (label `ran`). New field `originalGraph.blockedTasks`. Cost: 134 ms warm,
  ~2 s cold on a 7.6k-task group (old query 113 ms). Impact: of 1,473 groups predicted 2-20h before 12-04
  ~12:30Z, 57 had blocked tasks and 52 flipped running -> done (try 29, other 11, autoland 8, central 3).
  Example ZszgG4wGQ4C3sCfg9GTPFQ: build-win64/debug failed, 24 blocked, done 12-03 18:59Z instead of
  `running` until the ~12-04 16:35Z deadline.
- `scripts/group_eta_show.sh`: same CTE. Over 20h of try groups, 36 got an actual (33 in, 3 LATE).
- **Offline (not live):** the extract adds `blocked_from` per task: the earliest failure time along its
  dependency chain (computed in Python at extract time, then `task_id`/`dependencies` are dropped). It uses
  final resolutions and does not propagate across extract-day boundaries. On 11-24: 12,767 tasks have
  `blocked_from` vs 12,875 never-ran expired (`blocked_mask`). `group_eta_inflight.py --blocked-aware`
  (default off; `predict_b2`/`fit_b2_factors` take `blocked_aware`) treats tasks with `blocked_from <= tau` and
  no run by tau as not running. The live fit extracts the new column from 12-05, but nothing reads it until
  the switch.
- Live B2 switch (after ~12-08): `B2_TASKS_SQL`/`B2Q_RUNS_SQL` need the blocked flag at predict time (the
  API CTE), `b2_frames` drops blocked tasks, the fit passes `blocked_aware=True`, and the live day cache is
  re-extracted (force) so the cal days carry `blocked_from`. Groups with only blocked tasks left then get no
  B2 rows (27/209 try+other groups at +120m on a 12-03 sample).
- Offline eval 12-04 (test 11-24..11-30, label ran, try; `~/qf-group-eta/g4c-{off,on}/`): B2* off -> on
  at +15/30/60/120: w2x 0.593/0.521/0.468/0.416 -> 0.594/0.525/0.476/0.421, cov90 0.896/0.898/0.902/0.892 ->
  0.897/0.898/0.901/0.894, pin90 27.4/38.0/47.8/63.6 -> 27.4/37.9/47.7/63.0. Small because only 117/8,764
  try rows change (1.3%). On those rows raw B2 MAE 150/136/198/232 -> 88/31/79/125 min. Offline scores
  only groups whose `ran` end is after tau, so it misses the main live gain: no rows for groups that are
  done apart from their blocked tasks. Worth switching; it costs nothing on the rest.

### B2q\* live read and promotion; blocked-aware B2 live — 2026-12-09

**Paired live read** (user decision 12-09: promote B2q\*, then switch both in-flight estimators to blocked-aware).
The weekly 12-08 §6b put B2\* since 11-26 next to B2q\* since 12-02, so the rows covered different groups (try
+120m median remaining 146 vs 505 min). Re-scored on (group, checkpoint) pairs that have both estimators,
t_pred >= 12-02 16:17, groups at least 1 day old; §6b is paired from now on.

| try, +15/30/60/120 m | n | MAE min | w2x | cov90 | pin90 min |
|---|---|---|---|---|---|
| B2q\* | 3226/2147/1418/938 | 97/130/175/221 | 0.61/0.58/0.59/0.53 | 0.83/0.80/0.77/0.74 | 43/55/74/90 |
| B2\*  | same | 122/172/244/331 | 0.54/0.47/0.38/0.17 | 0.80/0.75/0.66/0.56 | 55/78/114/135 |
| B1c-static | same | 123/178/258/356 | 0.38/0.39/0.25/0.24 | 0.76/0.64/0.61/0.52 | 53/77/113/160 |

B2q\* is at least as good as B2\* in every family. The offline concern about other/unknown did not show up live:
unknown +30 w2x 0.91 vs 0.79 and pin90 33 vs 83; other pin90 is 18-36% lower at every checkpoint. The only
regressions are coverage on autoland +60 (0.88 vs 0.93) and central +30 (0.80 vs 0.86); pinball on autoland and
central is within about 1-4 min. Still open: try under-covers (0.74-0.83), w2x is below the 0.70 span bar, and there
is no agreed remaining-time bar. Promotion therefore only sets the default for when in-flight estimates get shown:
`src/scorer/group-eta.js` `INFLIGHT_PREFERENCE = ['B2q*', 'B2*']` / `pickInflightEstimator`. Nothing user-facing
reads it yet (item 5 is gated). B2\* keeps running as the shadow comparison.

**Blocked-aware live (G4 c switch).** `group_eta_live.BLOCKED_AWARE = True` is stored in the pickle as
`model["blocked_aware"]`. Predict follows the pickle, so a model fitted before the switch predicts as before and
fit and predict never disagree.
- Predict: `B2_TASKS_SQL` adds `task_id, requires, dependencies, first_pending, last_reason`; the result goes through
  `group_eta_baselines.blocked_from` (the same rule as the offline extract, in-memory over the due groups' original
  graph). For B2q\* it is mapped onto the runs by task_id, so `B2Q_RUNS_SQL` is unchanged. Measured on 148 due
  groups (21.9k tasks): 0.4 s, the same as the old query; blocked_from 0.04 s.
- B2\*: `predict_b2(..., blocked_aware)` as offline. B2q\*: `task_states(..., blocked_aware)` drops tasks with no
  run pending by tau and `blocked_from <= tau`. Groups waiting only on blocked tasks get no row.
- Fit: B2\* factors and B2q\* factors are both fitted blocked-aware. The run cache now stores `blocked_from`
  (`group_eta_queueaware.runs_blocked_from`; RUNS_SQL adds requires/dependencies/reason_resolved, which are
  dropped after use). The fit re-extracts any cached day in its window that lacks `blocked_from`
  (`_days_missing`); task cache 11-23..12-03 and run cache 12-05..12-08 were re-extracted on the 12-09 manual
  fit.
- Offline B2q eval (`group_eta_queueaware.evaluate`) is still not blocked-aware: the offline run cache has no
  `blocked_from`.

### B2q\* under-coverage — 2026-12-10

Bar (user 12-10): try cov90 in [0.85, 0.93], w2x >= 0.60 per checkpoint (Decisions). Offline bench = 
`group_eta_queueaware eval --blocked-aware --modes b1 [--variants]`, test 11-24..12-05, run cache 11-17..12-08
re-extracted with `blocked_from` (eval loads only the training window's run days). Reproduces live: week 11-30
B2q\* try cov90 0.80 / w2x 0.58 (live paired 0.74-0.83 / 0.53-0.61); week 11-23 cov90 0.89.

Miss attribution (try, for groups past their p90: the task that actually finished last):
- the fitted f90 was < 1 (median 0.89/0.92/0.93/1.0 at +15/30/60/120) and shrank p90: the 4 calibration days were
  calmer than the test week;
- `releng-hardware/gecko-t-osx-1500-m4` is the last-finishing queue in 1,184 of ~2,570 misses (next: 203);
- +15 misses: 60% unscheduled tasks (B1 history); +120: 74% pending tasks (served wait p90 too short under backlog);
- the task that missed is the one with the largest p90 in only 30% of misses: per-task tails, not a wrong max.

Fix 1 (live since the 12-10 14:50Z fit): `F90_FLOOR = 1.0` in `fit_b2q_factors` (calibration may widen p90, never
shrink it). Bench try cov90 0.859/0.840/0.823/0.803 -> 0.895/0.868/0.843/0.812, pin90 31.4/43.5/59.4/69.9 ->
30.6/43.1/58.8/70.0. Fitting on 7 calibration days instead of 4 added nothing. Passes at +15/+30; +60/+120 still short.
Next: per-queue rolling conformal widening of pending tasks' wait p90 (see todo item 6).

## Status and next steps (handoff 2026-11-20)

Nothing long-running is in flight; everything is committed (HEAD 97a694eb7f).

Next, in order:
1. **Size-aware calibration**: fit the `*` factors per (family × size bucket) with a
   family fallback when n is small. Re-run `eval` and compare against B1c/B1c\* by size bucket. If it wins,
   add it as a new live estimator (e.g. `B1c**`) next to B1c\*. Don't replace B1c\*
   until a week of live data agrees.
2. **11-24 weekly report**: read §6 (first full-day live scorecard), §5 (edge coverage
   ~1.0, tasks table growth). Decide which estimator is the one to share: B1c or B1c\*.
3. **Sharing with other teams** (the user is starting this): show the p50–p90 range for try only.
   Since 11-20 the dashboard has a section for this (`groups.html`), plus `GET /api/v0/group/<id>`; see below.
4. **In-flight re-estimates (B2)**: update the remaining time for running groups as tasks
   resolve. Not built.
5. **P3 critical-path replay** from ~12-07, once there are 3 weeks of `dependencies`.
6. **P4**: put the hazard model into walk-forward + shadow (still offline only).

Dashboard + API (2026-11-20):
- https://queue-forecasting.taskcluster.net/groups.html has the live group-ETA scorecard (default: groups ≥ 6h old;
  the weekly §6 report, which uses ≥ 1 day, stays the official one), try per-day/per-size tables, and recent groups.
  `shadow.html` shows qctx_d vs served against the v3 bars (14d, 6h cache). `status.html` is now a generated
  "live now" page; the old phase-2 doc moved to `archive.html`.
- `src/api.js` (compose `api`, proxied by Caddy at `/api/*`): `GET /api/v0/task/<taskId>`, `/api/v0/group/<taskGroupId>`,
  `/api/v0/health`. Read-only, statement_timeout 5s, 10 req/s per IP. Group lookups use
  `idx_qf_tasks_task_group_id` (migrate-task-group-index.sql, 129 MB, built 11-20).
- The walk-forward table had been reading a stale 2026-08 CSV. dashboard-gen now mounts `trainer/walk_forward_summary.csv`.

Playground (2026-11-20): `playground.html` + `GET /api/v0/playground/{task,group}/<id>`.
- A stored prediction is returned if there is one (`source: stored`). Otherwise the api fetches what is missing
  from Taskcluster (anonymous client) and asks the internal `playground-scorer` service
  (`src/playground-scorer.js`; no port, not proxied; never writes) to compute one. The result is cached for
  5 min in memory and **never stored**, so the served/shadow eval tables stay pure.
- Task modes:
  - `at-pending`: the run is in the DB and its pending time is inside 59 days. Scored at the real pending time.
    Baseline stats are current, so the result approximates the live value: 11-20 check, 30 runs, ratio vs stored
    within ±3%, median 1.000.
  - `hypothetical-now`: old, unscheduled or unseen tasks. Scored as if pending now, using the current
    `taskQueueCounts`.
- Group: the same B0/B1c/B1c* estimators, ported to Node (`src/scorer/group-eta.js`). The model comes from
  `live_model.json`, written by `group_eta_live.py fit` (or `export-json`), and holds only the quantile tables
  (6 MB, vs a 200 MB pkl). Parity on 11-20: 1191/1191 estimates exact against the shadow rows
  (`scripts/check_group_eta_parity.js`). Large groups are slow, because `listTaskGroup` pages are fetched one
  after another: 4k tasks took ~18 s. Pages are ~5 MB (1000 full task definitions) and took 0.8-3.8 s each on
  11-23, so listing uses its own client (20 s timeout, 1 retry). Each page is reduced to slim rows as it arrives:
  two concurrent 7.6k-task groups peaked at 205 MB RSS in the api (limit 512 MB). Computed groups use a separate
  32-entry cache (~1.5 MB each). Past the 10-page / 10k-task cap the group is listed but not estimated
  (`mode: truncated`), since its decision task and original graph are unknown.
- Limits:
  - Per-IP compute budget of 6/min (burst 3), plus 60/min globally and 2 concurrent. Stored answers and cache
    hits are free. Admission checks concurrency first (free), then the per-IP bucket, then the global
    bucket (refunding the per-IP token if the global one refuses), so refused requests cost the client nothing.
  - Ids must match Taskcluster's v4 slugid regex.
  - Caddy adds a CSP on the playground (script-src 'self', no inline script), and site-wide nosniff,
    no-referrer and DENY framing.
  - The api no longer gets `.env`, so it holds no TC or Pulse credentials.
- If the scorer's first stats refresh fails, it retries in-process (backoff 1 min doubling to 30 min) with
  `/score` returning 503, rather than exiting and re-running the heavy queries on every container restart.
- Hypothetical task rows are not in the DB, so `getQueueContext(..., {targetInDb:false})` adds the target to
  `backlog_coverage_ratio`'s numerator. The live path is unchanged (default `targetInDb: true`).
- The scorer loads its models at startup, and `daily_walk_forward.sh` restarts it with live-predictor. Its
  BaselineStats refresh takes ~5 min and runs every 6h.

Watch items:
- The tasks table was 13 GB on 11-17. Inline deps add about 65 MB/day before TOAST. Disk was 57 GB free on 11-17.
- A collector restart causes a few hours of ResourceNotFound backfill retries (benign).
- The live job doesn't take the heavy-training lock. It's capped at 6g, and the fit uses ~1-2 GB.

## Decisions taken
- P0 schema + collector restart: approved 11-16.
- Internal bars for try: cov90 in [0.85, 0.93], w2x >= 0.70 (accepted).
- Remaining-time bar for in-flight re-estimates (B2*/B2q*), try, per checkpoint: cov90 in [0.85, 0.93], w2x >= 0.60
  (user 2026-12-10). Lower w2x than the span bar: remaining time has less slack. B2q* live 12-02..12-08: cov90
  0.74-0.83 (FAIL), w2x 0.53-0.61 (borderline).
- First audience for P2: the user, who then shares with other teams to get feedback.

## Experiment history on the Group ETA dashboard

The source for `groups.html#experiments` is [group-eta-experiments.json](src/dashboard/group-eta-experiments.json). The generator reads it on every page build. The history is independent of database queries, temporary training files and the live scorecard.

For each experiment, prepend a study with the run date, type, question, evaluation dates, checkpoint count, conclusion and paired rows. Put B2q* first. Use fractions for within-2× and P90 coverage and minutes for mean absolute error of the median ETA (MAE) and P90 pinball loss. Report whether the dates were already examined. Never pool oracle scores with candidates. Include an optional checkpoints list for a candidate with its name, minutes since prediction, observation count and metrics. Update the decision and next experiment, then run `node --test test/group-eta-experiments.test.js`.

### 2026-12-17 · priority and dependency counts

All trials use try groups, the ran label, blocked-aware B2q*f1-b1, a 60-second scoring floor and expanding daily folds with two intervening days. Nov 24–26 supplied initial history, Nov 27–Dec 5 was development, and Dec 6–7 before 13:00 UTC was first used to check the hybrid and then reused for exploratory comparisons. Dec 1 and 4 matched the historical benchmark on 3,385 control observations. Dates refer to the group's creation day.

The original cache omits dependency edges. Fan-in counts use tasks created by the initial forecast and distinguish tasks that have never been pending and are not known blocked. They do not establish the critical path. The M4 context cache supplies priority at pending. Hardware snapshots provide claimed tasks only, with a 15-minute freshness limit. The comparison includes these observations and missingness flags. M4 pool capacity is unavailable.

Reproduction from trainer/ uses the Python trainer environment and the original Dec 10 cache. Use a temporary output directory and the host's normal resource limits. Run one step at a time with single-thread numeric libraries. All output files are offline. The sorted task cache determines group codes. Do not join artifacts from different cache revisions.

```bash
data=~/qf-group-eta
ref=$data/b2q-bench-qw2/b2q_predictions.parquet
out=$(mktemp -d)
p=$out/final.parquet
python -m scripts.group_eta_replay "$data" 2026-12-01,2026-12-04,2026-12-06,2026-12-07 '2026-12-10 13:00' "$out/replay.parquet"
python -m scripts.group_eta_validate "$p" --reference "$ref" --replay "$out/replay.parquet"
python -m scripts.group_eta_queue_features --data-dir "$data" --predictions "$p" --active --output "$out/active.parquet"
python -m scripts.group_eta_pressure --data-dir "$data" --predictions "$p" --output "$out/pressure.parquet"
python -m scripts.group_eta_validate "$p" --active "$out/active.parquet" --pressure "$out/pressure.parquet"
python -m scripts.group_eta_dependencies "$data" "$p" "$out/deps.parquet"
python -m scripts.group_eta_capacity --data-dir "$data" --predictions "$p" --output "$out/capacity.parquet"
python -m scripts.group_eta_feature_comparison "$p" "$out/features.csv" "$out/active.parquet" "$out/pressure.parquet" "$out/deps.parquet" "$out/capacity.parquet"
python -m scripts.group_eta_route "$out/final.scores.csv" "$out/features.csv" "$out/route.csv"
```

The retrospective route selects the combined residual model below 2,235 other pending M4 runs and the hybrid otherwise. Its score is a checkpoint-count weighted average on disjoint slices with matching reference scores. The threshold came from the development input upper quartile. Validate on unseen congested days before considering it for shadow evaluation. Preserve the upper bound as a separate experiment.

### Dec 17 · M4 backlog clearance and queue position

Follow the preceding reproduction steps first, using the same data, output directory and prediction file. Run from trainer/ under the same single-thread limits.

```bash
python -m scripts.group_eta_ahead --data-dir "$data" --predictions "$p" --output "$out/ahead.parquet"
python -m scripts.group_eta_hardware "$out/hardware.csv" --saved "$out/hw.parquet" --predictions "$p" --features "$out/active.parquet" "$out/pressure.parquet" "$out/deps.parquet" "$out/capacity.parquet" --ahead "$out/ahead.parquet"
```

Freeze `backlog-claims` for independent evaluation. Keep the previously routed P50, and use B2q*f1 P90 floored at P50. If a group has pending M4 work, recent positive claimed count C, and M4 very-low backlog B >= 10 C, also floor P90 at elapsed + 7200 B / max(1, S) seconds, where S is very-low starts over the past two hours. Cap only this extra floor at 24 hours from graph creation. This estimates queue clearance and can overstate the wait for an individual task. Compare with `position-claims` using the same-priority prefix through the group's last pending very-low M4 task. Its arrival order breaks ties by task and run IDs. Worker snapshots must be at most 15 minutes old. Historical C comes from runs observed started and unresolved in the collector. Check its agreement with the queue API before changing sources. Worker identities and physical capacity are unnecessary for this rule.

On 10,799 development observations the claimed gate gave 64.6% within 2×, 88.6% coverage, MAE 105.9 and pin90 40.9 minutes. Position instead gave pin90 43.3 minutes. The gate passed pooled checkpoint targets but missed coverage on Dec 2 and 3. On the 913 quiet follow-up observations coverage was 96.1%, and +60 within 2× was 56.1%. No promotion. The threshold and window were examined on development data. Validate separately on new quiet and congested days.
