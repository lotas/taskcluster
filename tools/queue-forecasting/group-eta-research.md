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
