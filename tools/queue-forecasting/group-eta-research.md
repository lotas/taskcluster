# Group remaining-time research · December 17, 2026

See [the Group ETA plan](group-eta-plan.md), [the dashboard history](src/dashboard/group-eta-experiments.json) and [the API and capacity review](group-eta-signals.md). The exploratory estimators in this document are offline only.

## Design

One observation is a still-running try group at 15, 30, 60 or 120 minutes after the initial prediction. Times are seconds from the first task creation. Score remaining time using the same one-minute floor for truth and forecast. Preserve the original graph, the ran label and the baseline's cancellation handling. Each walk-forward fold uses earlier group creation days, leaves two intervening days out, and requires the latest possible group end to precede fitting. No group crosses the train/test boundary. The temporary feature stores are keyed by integer group ID and checkpoint and depend on frozen task-cache category order.

| Evaluation | Creation dates in 2026 | Days | Checkpoints | Groups | Use |
|---|---|---:|---:|---:|---|
| Earlier stress test | Oct 11–Nov 20 | 36 | 42,653 | 16,880 | Earlier workload, including severe backlogs. Excludes the Oct 29–Nov 2 collection gap. Oct 8–10 are warm-up. |
| Development | Nov 27–Dec 5 | 9 | 10,799 | 4,694 | Original feature selection and routing thresholds. Nov 24–26 are warm-up for the short-history model. |
| Quiet follow-up | Dec 6–7 before 13:00 UTC | 2 | 913 | 400 | Reused after initial validation. No high-backlog sample. Just 37 observations at +120. |

The earlier archive predates blocked-aware scoring. Reconstruct B2q*f1 from the original capped raw and calibrated B2q estimates by preserving the calibrated median and flooring P90 at the raw P90, median and elapsed plus 60 seconds. Verify every group against its creation day, family, known size, elapsed time and label. All 45,586 input observations matched without remapping. The earlier features deliberately omit blocked detection to match that benchmark. Starting Nov 24 the reference is blocked-aware. Do not interpret the two periods as a single prospective validation. The threshold and candidate rules have been examined on these samples. The post-Dec 7 group cache has incomplete snapshots and gaps, so no later group labels are claimed.

## Signals and experiments

- **Competition** uses served forecasts visible at the checkpoint for active tasks. It compares the two leading medians, the highest P90, counts of close competitors and overdue counts. No estimate is imputed for tasks without a usable prediction. About 98% of active task observations in the earlier archive had usable forecasts.
- **Observed errors** measure completed attempts' median log actual-to-predicted runtime and wait ratios, with coverage flags. **Progress** uses recent resolution counts and time in state. The three are compared independently and together.
- **Hardware correction** uses the previous congestion-based median routing and the two-hour very-low dispatch rate for P90, gated at ten pending tasks per positive claimed task. The external-depth route at 2,235 runs and the claimed-task gate are different conditions.
- **Stability** combines a fraction of the previous absolute finish timestamp with the current forecast. Expired forecasts never contribute. In the stable variant, pending, running, unscheduled and M4 pending/unscheduled presence must also be unchanged. Revisions compare successive forecasts of the same group's finish, in minutes. The revision count is smaller than the checkpoint count.
- **Transfer** gives the newer period the earlier archive as additional training data. The original warm-up and evaluation rows are unchanged. Compare all history, a 21-calendar-day window, early/late models, and a fallback or blend during congestion.
- **Deadline probability** predicts the chance that a group finishes by each proposed deadline. One binary LightGBM per day uses a monotone constraint on log deadline. Each training row samples a threshold in every whole log2 interval, with seed 17. At scoring time a quarter-octave grid gives the interpolated P50 and P90. Relative deadlines range from 1/16 to 32 times the B2q median. Absolute deadlines range from 56.25 seconds to 32 hours. Both use the same feature blocks and the full past history. The comparison changes the range and number of thresholds as well as the anchor. Inversion saturates at the grid edges. The interval variant aims for the largest probability within a factor of two with a small preference for the median. It is a diagnostic, not a calibrated P50.
- **Uncertainty** uses 5,000 resamples of whole creation days, seed 17, retaining all checkpoints in each selected day. This accounts for correlated observations within a day. Multi-day outages can still make these intervals optimistic. No intervals are reported for the two-day quiet follow-up.

## Reproduce from the original caches

Use the trainer environment from `trainer/`. Follow the [Dec 17 plan](group-eta-plan.md) first to generate `final.parquet`, `active.parquet`, `pressure.parquet`, `deps.parquet`, `capacity.parquet` and `hw.parquet` under the same `$out`. These commands run offline and never update production models. Run one command at a time under the host's research resource limits, check available memory and disk first, and leave the live forecast process priority. Use a fresh output directory for each distribution run.

```bash
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1 ARROW_IO_THREADS=1
data=~/qf-group-eta
old=$out/early
mkdir -p "$old"
python -m scripts.group_eta_historical --output "$old/old.parquet"
python -m scripts.group_eta_multiday "$old/old.parquet" "$old" --legacy
python -m scripts.group_eta_hardware "$old/scores.csv" --saved "$old/old-fitted.parquet" --predictions "$old/old.parquet" --features "$old"/{states,pressure,capacity}.parquet
python -m scripts.group_eta_competition --data-dir "$data" --predictions "$old/old.parquet" --legacy --output "$old/competition.parquet"
python -m scripts.group_eta_competition --data-dir "$data" --predictions "$out/final.parquet" --output "$out/competition.parquet"
history=("$old"/{old,states,pressure,capacity,competition}.parquet)
later=("$out"/{final,active,pressure,deps,capacity,competition}.parquet)
saved=("$old/old-fitted.parquet" "$out/hw.parquet")
python -m scripts.group_eta_challengers "${history[0]}" "${saved[0]}" "$old/trial.csv" "${history[@]:1}"
python -m scripts.group_eta_challengers "${later[0]}" "${saved[1]}" "$out/trial.csv" "${later[@]:1}"
python -m scripts.group_eta_transfer "$out/transfer.csv" "${saved[1]}" --history "${history[@]}" --later "${later[@]}"
python -m scripts.group_eta_robustness "${saved[0]}" "$old/day-ci.csv"
python -m scripts.group_eta_stability "${saved[0]}" "$old/stability.csv"
python -m scripts.group_eta_stability "${saved[1]}" "$out/stability.csv"
python -m scripts.group_eta_recalibrate "$out/recal.csv" "${saved[@]}"
python -m scripts.group_eta_service "$out/service.csv"
python -m scripts.group_eta_distribution "$out/relative" --saved "${saved[@]}" --history "${history[@]}" --later "${later[@]}"
python -m scripts.group_eta_distribution "$out/absolute" --absolute --saved "${saved[@]}" --history "${history[@]}" --later "${later[@]}"
python -m scripts.group_eta_compare_cdf "$out/compare.csv" --relative "$out/relative" --absolute "$out/absolute" --saved "${saved[@]}"
```

The older hardware scorecard's CLI labels its aggregate `development` because all days precede Dec 6. Use the earlier date range above when interpreting it. The distribution and comparison outputs explicitly separate all three periods.

## Results and decision

Keep B2q* serving. Freeze two offline comparisons for independent replay. The first estimates the probability of finishing by absolute remaining-time deadlines. The second adds a late M4 clearance floor to its P90. Use the same P50 for both. At +60 and +120 only, require pending M4 work, positive claimed tasks and at least ten very-low-priority pending tasks per claim. Floor the finish at elapsed plus two hours times pending divided by the last two hours of starts in that priority, with a minimum denominator of one and a maximum floor of 24 hours from creation. We selected this timing after examining the development results.

Each cell compares the offline reference with absolute deadlines plus the late adjustment. Error and P90 pinball loss are in minutes. High backlog means at least 2,235 other pending M4 runs and is a subset of the corresponding period.

| Cohort | Within 2× | Mean absolute error | P90 coverage | P90 loss |
|---|---:|---:|---:|---:|
| Earlier | 60.3 → 67.4% | 131.0 → 101.9 | 86.8 → 90.9% | 52.6 → 42.3 |
| Development | 57.9 → 69.6% | 118.9 → 95.8 | 85.1 → 91.7% | 44.2 → 31.2 |
| Quiet | 67.3 → 78.8% | 69.2 → 31.5 | 95.9 → 97.8% | 26.6 → 19.4 |
| Earlier high backlog | 49.1 → 66.5% | 239.0 → 123.5 | 85.9 → 91.9% | 63.7 → 44.3 |
| Development high backlog | 62.3 → 72.9% | 159.0 → 142.3 | 76.5 → 88.7% | 54.0 → 33.2 |

- **Consistency.** Day-clustered 95% intervals for the within-2× gain were +4.8 to +9.7 percentage points earlier and +9.5 to +14.3 points in development. Mean error fell by 13.9–48.7 and 7.7–33.1 minutes respectively. These intervals omit model selection uncertainty. Giving each group equal weight across its checkpoints, accuracy improved on 34/36 earlier days, 9/9 development days and 2/2 quiet days. Development accuracy rose from 57.2% to 66.7% under this weighting, with 94.8% coverage.
- **Late groups.** Without the floor, development P90 coverage at +120 was 84.3%, falling to 78.0% in 504 high-backlog observations. With the floor these were 89.0% and 88.1%. Using it at every checkpoint pushed +15 coverage to 93.5%. The late rule met the 60% accuracy and 85–93% coverage targets at each earlier and development checkpoint. Earlier +120 accuracy was only 60.009%.
- **Stability.** Changes in estimated finish over 30 minutes rose from 31.1% to 36.4% across 6,105 development updates. A half-weight on the previous finish when state presence stayed stable lowered this to 29.8%, while earlier +120 accuracy slipped to 59.6%. Retain as a diagnostic.
- **Alternatives.** Relative deadlines reached 64.7% development accuracy and 107.2 minutes error. Adding older training data to the previous regression approach reached 65.0% and 104.0 minutes. The larger gains came from predicting deadline probabilities. The change in threshold grid prevents isolating the anchor alone.
- **Quiet calibration.** Using 21 days of mature out-of-fold residual ratios by load and checkpoint, shrink the 90th percentile factor towards one with weight 200. Allow only downward corrections for groups without M4 work or with fewer pending tasks than claims. Coverage moved to 89.4%, 88.6% and 93.9%. Quiet P90 loss fell from 19.4 to 17.3 minutes but +60 coverage was still 96.8%. Earlier loss increased from 42.3 to 42.6. Avoid fitting more rules to these two days.
- **Separate service check.** No severe ratio hours occurred among 167 hourly observations on Dec 8–14, including six without positive claim data. At moderate load, the two-hour rate predicted next-hour starts with about 115 tasks mean absolute error versus 131 for the half-hour rate. This cannot validate extreme congestion or group completion.

## Timestamp sensitivity and reproduction

Flag a checkpoint if the replay could use an active-task prediction recorded after the cutoff or without a verified timestamp, or look ahead across a retry gap. This removed 2,044 earlier, 533 development and 12 quiet observations. On the remaining 10,266 development observations, reference accuracy was 58.0% and error was 114.0 minutes. Absolute deadlines scored 69.7% and 90.9 minutes. Excluding flagged training rows and refitting yielded 69.9% and 89.1 minutes. The refit covers development and quiet only. Screening can change the population and cannot certify upstream calibration or aggregate feature availability. Rebuild from timestamped as-of inputs and compare against recorded forecasts on fresh weeks before promotion.

Continue in the shell from above. Use the full pre-fold inputs for the visibility audit so training warm-up rows are covered.

```bash
python -m scripts.group_eta_recalibrate "$out/cdf-calibration.csv" "${saved[@]}" --absolute "$out/absolute"
python -m scripts.group_eta_visibility "${history[0]}" "$old/flags.parquet" --legacy
python -m scripts.group_eta_visibility "${later[0]}" "$out/flags.parquet"
python -m scripts.group_eta_sensitivity "$out/screened" --absolute "$out/absolute" --saved "${saved[@]}" --flags "$old/flags.parquet" "$out/flags.parquet" --history "${history[@]}" --later "${later[@]}"
```

## December 17 follow-up · readiness, last finishers and future backlog

[Shadow runbook and reproduction commands](group-eta-shadow.md). The candidate is frozen. These experiments do not change its predictions.

### Auxiliary targets

For each active try checkpoint, predict the fraction of unscheduled tasks entering pending within 30 minutes, the fraction of pending tasks starting in that window, and whether an M4 or currently unscheduled task finishes last. Use 50-tree regressors clipped to [0,1] on the C1 feature set. Compare mean squared error to the past checkpoint-specific average. Compute labels separately from features. A group contributes once per eligible checkpoint, independent of the number of tasks. A last finisher matches the original group end to one millisecond. Count M4 if any tied winner is M4 and omit ambiguous state ties. The readiness proxy uses first pending, which can include terminal exceptions. These are graph-level diagnostics. They do not identify the specific dependency that will become ready.

| Development target | Checkpoints | Historical rate MSE | Model MSE |
|---|---:|---:|---:|
| Ready within 30 min | 6,591 | .1351 | .0543 |
| Pending to started within 30 min | 4,619 | .1662 | .0805 |
| Ready within 30 min, M4 | 1,624 | .2305 | .1058 |
| Pending to started within 30 min, M4 | 2,530 | .1174 | .0660 |
| M4 among last finishers | 10,799 | .1871 | .0451 |
| Unscheduled finishes last | 10,737 | .2193 | .0389 |

The last two binary outcomes use Brier scores. A second median regression using only checkpoint and C1 quantiles performed poorly on Nov 30–Dec 5, the first period with 1,000 mature training rows after the embargo. On 8,869 observations C1m scored 69.5% within 2× and 105.3 minutes MAE. The correction alone reached 55.5% and 139.2 minutes. With all six out-of-fold auxiliary forecasts it reached 56.2% and 139.5 minutes. Reject this correction. The same inputs may still help with bottleneck explanations. Revisit separate task-level readiness models once historical dependency edges are available.

### M4 backlog forecast

Use 15-minute observations from the service caches. Fit daily on past snapshots whose forecast horizon ended before the current UTC day, including earlier windows. Use priority depth, claims, recent start rates, previous-hour backlog and hour of day. The table shows mean absolute error in very-low-priority pending task counts. Persistence carries the current count forward. Predicting change adds an estimated signed difference to the current count and clips at zero.

| Period | Minutes ahead | Observations | Persistence | Direct level | Predict change |
|---|---:|---:|---:|---:|---:|
| Nov 24–Dec 7 | 15 | 1,339 | 47.3 | 172.2 | 38.7 |
| | 30 | 1,338 | 82.2 | 194.5 | 68.4 |
| | 60 | 1,336 | 139.9 | 245.8 | 122.3 |
| | 120 | 1,332 | 232.0 | 339.6 | 210.2 |
| Dec 8–14 | 15 | 667 | 21.9 | 20.9 | 18.2 |
| | 30 | 666 | 37.2 | 33.5 | 31.0 |
| | 60 | 664 | 61.1 | 53.1 | 49.1 |
| | 120 | 660 | 98.2 | 69.5 | 67.3 |

The change model beat persistence at all eight comparisons. Horizons overlap and the later window was quiet. These are task-queue observations with no new group labels.

### Matched forecast ablation

Join the latest quarter-hour forecast no later than each checkpoint with a 15-minute maximum age. Keep only the four predicted changes. All 17,167 rows including training warm-up matched. Fit two absolute deadline models from Nov 24 onward with identical rows, folds, seeds and feature blocks except for the four added columns. Neither uses the M4 clearance floor.

| Evaluation | Control within 2× | With forecasts | Control MAE | With forecasts |
|---|---:|---:|---:|---:|
| Development | 58.46% | 58.42% | 122.7 min | 123.9 min |
| Quiet | 77.77% | 77.88% | 32.2 min | 31.5 min |

Reject this feature addition for now. Development P90 coverage also fell from 83.4% to 83.0%. The short-history control was far behind the earlier full-history result of 69.6% accuracy and 95.8 minutes. Preserve older congestion episodes and recheck performance before adopting a rolling fit. The experiment does not establish the effect of backlog forecasts on a full-history model. Earlier forecast inputs are missing for part of that archive.

## December 17 · Initial try ETA at t_pred

From trainer/ with the single-thread environment above, run
`nice -n 19 ionice -c3 python -m scripts.group_eta_initial /tmp/initial-eta-results.parquet`.
This uses the archived label-ran/predictions.parquet B1c forecasts. All 42,891 try groups matched the task cache on first day, known size and ran span. Score total span from first creation, including short groups that never reach an in-flight checkpoint. Do not compare these scores directly with C1.

After seven training days and a two-day gap, refit daily using only groups with predictions and all known task resolutions before midnight UTC. Fit separate LightGBM quantiles of log actual span divided by the corresponding B1c estimate. Adjusted uses B1c P50 and P90, known size and elapsed time. Graph also uses task name patterns, distinct names, creation spread and count first pending by t_pred. Bound P90 below by P50. The original archived baseline and decision timing are inherited. Event timestamps cannot establish when enrichment arrived or what was visible before a later retry.

Paired results across 33,623 groups on 30 creation days from Oct 17 through Nov 20, excluding Oct 29–Nov 2.

| Model | Within 2× | MAE min | P90 coverage | P90 pinball min |
|---|---:|---:|---:|---:|
| B1c | 78.72% | 44.66 | 91.67% | 18.32 |
| Adjusted | 81.11% | 43.28 | 90.66% | 17.18 |
| Graph | 81.52% | 43.12 | 91.34% | 16.74 |

Graph minus B1c, 95% paired creation-day bootstrap intervals over 5,000 draws, gave +1.74 to +3.91 percentage points within 2×, −2.53 to −0.58 minutes MAE and −2.88 to −0.16 minutes P90 pinball. Days in a sustained incident may still correlate. Most of the accuracy gain came from adjustment alone. Graph minus adjusted intervals include zero for all three metrics, and October pinball was slightly worse for graph (20.17 versus 20.05). Keep both offline for a later paired quiet and congested replay with fresh initial forecasts. Keep B1c serving.

### Stored live B1c replay and median-only decision

Read-only extraction on December 17 from the stored B1c forecasts for Nov 20–Dec 13. Of 25,377 try groups, 25,360 had matching graph counts, complete runs and a positive ran span. After warm-up, score 16,068 groups on Nov 29–Dec 13. These are retrospective corrections using recorded baseline inputs and reconstructed task metadata. The features for graph composition and first pending use the initial cutoff. Late ingestion and enrichment are still possible.

| Model | Within 2× | MAE min | P90 coverage | P90 pinball min |
|---|---:|---:|---:|---:|
| B1c | 69.42% | 52.05 | 87.91% | 20.89 |
| Adjusted | 72.65% | 47.45 | 87.02% | 23.82 |
| Graph | 74.57% | 47.34 | 86.56% | 23.53 |
| Graph median with B1c upper bound | 74.57% | 47.34 | 87.98% | 20.86 |

The paired day bootstrap for graph minus B1c gave +3.35 to +7.08 percentage points within 2× and −9.60 to +0.004 minutes MAE. The learned upper bound hurt Nov 29–Dec 5 pinball (25.73 to 32.88 min) despite helping Dec 8–13 (14.02 to 10.29 min). Reject that upper bound and the adjustment-only candidate. Keep the graph median with P90 equal to the larger of B1c P90 and the new median. This raised P90 on 164 of 16,068 forecasts. On the older archive this rule gave 91.74% coverage and 18.28 minutes pinball. This choice used both periods and requires prospective validation.

Run from trainer/ using the trainer environment with DATABASE_URL set, single-thread settings, a fresh output directory and database headroom. The replay saves feature batches without task IDs, splits timed-out batches and performs no database writes. Use a new model path for each fit.

```bash
nice -n 19 python -m scripts.group_eta_initial_replay "$out/initial.parquet" --start 2026-11-20 --stop 2026-12-14
nice -n 19 python -m scripts.group_eta_initial_shadow --freeze "$out/initial.parquet" --cutoff 2026-12-17 --model "$out/initial.txt"
```

## December 17 · Per-task M4 remaining wait

For each checkpoint of the frozen original try graph, take the latest visible pending attempt with valid served wait predictions on the production M4 queue. Restrict to very-low priority in the reference event cache. Estimate position as the count of same-priority pending runs up to and including this task at that timestamp, breaking ties by ID. This is a proxy for dispatch order. Use observed starts strictly before fold midnight for training and skip the two preceding creation days. Require three training days and 500 observations. Group all checkpoints by the original group creation date. The task-level metric is conditional on eventual start. The group comparison includes tasks with missing or censored starts in the predicted maxima. All metrics floor remaining times at one minute.

The development archive has 77,108 pending observations including warm-up, of which 2,405 lack an observed start. The earlier archive has 148,675 with 8,891 missing starts. Repeated attempts and checkpoints share congestion episodes. Task counts alone overstate independent evidence.

- The B2q reference conditions the original wait distribution on elapsed time. Direct quantile trees using age, queue counts and rank missed the scale of the Dec 2–5 incident. On Nov 29–Dec 5 their task MAE was 312.9 minutes against 195.7 for the reference. Learning time per position improved this to 215.6.
- A simpler estimate uses the training median or P90 of remaining wait divided by queue position. Multiply by current position and cap at 24 hours less pending age. Take the geometric mean with the conditional estimate separately at each quantile. This exploratory rule gave MAE of 137.8 minutes on 49,564 task observations, 20.8 vs 49.4 on 1,316 quiet observations and 135.7 vs 250.7 on 133,266 earlier observations.
- Using the latest predicted M4 start as a lower bound on group completion cut C1 MAE from 102.6 to 93.2 min on 9,179 development checkpoints. Earlier MAE rose from 103.2 to 108.6 on 41,402 checkpoints. It made no change on the 913 quiet checkpoints. Reject the floor.
- A second experiment supplied C1 with four features, the two maximum pooled estimates and two maximum geometric estimates. Refit on the full original folds. Development MAE improved by 0.97 min but P90 loss rose from 31.74 to 32.40, historical MAE rose 0.33 and quiet MAE rose 0.02. Retain the frozen pilot. Keep the task-level signal for later independent validation. The short training windows for rate estimates restart separately in each archive.

From trainer/ with the paths in the shadow runbook, set `work` to a new output directory. Run one command at a time under the research limits.

```bash
python -m scripts.group_eta_remaining_wait "$work/oldwait.parquet" --predictions "${history[0]}" --capacity "${history[3]}" --historical
python -m scripts.group_eta_remaining_wait "$work/wait.parquet" --predictions "${later[0]}" --capacity "${later[4]}"
python -m scripts.group_eta_wait_effect "$work/oldwait.parquet" "${history[0]}" "$old/absolute" "$work/oldeffect.parquet"
python -m scripts.group_eta_wait_effect "$work/wait.parquet" "${later[0]}" "$old/absolute" "$work/effect.parquet"
python -m scripts.group_eta_wait_features "$work/added" --saved "${saved[@]}" --history "${history[@]}" --later "${later[@]}" --tasks "$work"/{oldwait,wait}.parquet
python -m scripts.group_eta_distribution "$work/added" --saved "${saved[@]}" --score-only
python -m scripts.group_eta_hour /tmp/qf-hw.parquet "$old/absolute"
```

### One-hour checkpoint diagnostic

At +60 each group contributes once. Resample paired hit changes across groups 5,000 times with seed 17. The intervals condition on the observed days and can miss correlations from common incidents. On Dec 6–7 the older backlog-claims candidate lost four net hits with 5–30 minutes left, gained three at 30 minutes or more and broke even below five minutes. Overall 19 gains and 20 losses among 187 groups gave −0.5 pp (95% interval −7.0 to +5.9). The evidence for a regression is weak. C1 gained 29 and lost nine, +10.7 pp (+4.3 to +17.1). On 1,941 development groups C1 gained 11.1 pp (+9.0 to +13.0). For the 89 groups under five minutes its accuracy dropped from 37.1% to 25.8%. These bins depend on outcomes and cannot serve as routing rules.
