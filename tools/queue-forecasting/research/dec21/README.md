# December 21 queue forecasting review

## Decision

Keep the initial median correction in shadow. The later replay supports its accuracy gain. Keep the C1 and C1m comparison provisional. There is no fresh paired C1 score here. C1m shares C1 inference and has yet to demonstrate value when the M4 guard fires. Preserve the two full passing weeks and quiet and congested evaluation requirements. No model, schedule or service was changed.

## Offline results

The local task cache has daily snapshots. It lacks the pilot rows, actual forecast insertion times, worker history and dependency arrays. The Dec 17 and 18 snapshots were taken around 07:17 UTC the following day. Long groups and late enrichment can therefore be underrepresented even after 72 hours have elapsed.

From trainer/ with the trainer dependencies on the Python path, reproduce with the following command.

```bash
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 PYTHONPATH=. nice -n 19 python ../research/dec21/replay.py
```

The fixed Dec 17 B1c reconstruction used 15,455 completed try groups over 14 days. The frozen correction was initial-v1-b50265d354ed9963. Evaluation used reconstructed decision-based predictions from Dec 17 16:24:57 to Dec 18 12:00 UTC, inclusive start and exclusive end. Of 1,077 candidate groups, 1,054 had usable labels. The schedule approximation keeps groups finishing after the next ten-minute tick plus one minute. Actual daily refits, task availability, pairing and latency may differ.

| Cohort | Model | Groups | Within 2× | MAE min | P90 coverage | Pinball min |
|---|---|---:|---:|---:|---:|---:|
| Complete | B1c | 1,054 | 67.17% | 46.58 | 88.90% | 15.96 |
| Complete | Initial | 1,054 | 77.13% | 33.09 | 88.90% | 15.93 |
| Approximate timely | B1c | 797 | 66.25% | 59.89 | 86.83% | 19.89 |
| Approximate timely | Initial | 797 | 75.28% | 42.53 | 86.83% | 19.86 |

The complete cohort gained 105 net hits. A paired bootstrap over groups with 2,000 draws gave a 95% interval of +7.50 to +12.43 percentage points. It does not measure uncertainty across days or incidents.

## Dependency release

For each known task still awaiting its first pending event, predict release within 30 minutes. Exclude deadline-only synthetic events from positive labels. Keep blocked candidates in the risk set because cached blocked_from can use future retries. Each checkpoint uses its training frequency, or a per-key frequency with 20 observations of prior weight at the overall frequency. A new key falls back to that frequency. Fan-in is capped at four. Lower Brier loss is better.

| Checkpoint | Tasks | Groups | Overall rate model | Fan-in | Task name | Overall / name with equal group weight |
|---|---:|---:|---:|---:|---:|---:|
| +15 | 17,514 | 388 | .2224 | .2218 | .0899 | .1717 / .0900 |
| +30 | 11,073 | 207 | .2480 | .2476 | .1170 | .2244 / .0933 |
| +60 | 4,997 | 82 | .2396 | .2380 | .1816 | .2411 / .1848 |
| +120 | 422 | 19 | .0893 | .0903 | .1060 | .1397 / .1365 |

Use task name as the +15/+30 control for future parent-state experiments. Avoid extrapolating to +120 or claiming group ETA gains. The sample contains only groups with complete cached labels. Repeated checkpoints share groups.

[edge-snapshot.sql](edge-snapshot.sql) captures parent states for unreleased children at actual observation time in up to five recent try graphs. It records unknown and external parents and graph count discrepancies. The collector keeps the earliest enrichment timestamp while replacing dependency arrays, so enriched_at cannot establish historical edge visibility. Compare only at actual snapshot time and retain graph mismatches in the denominator. Use the first later genuine pending event for the label after the 30-minute horizon. No edge snapshots have been collected here.

## Operational verification

From tools/queue-forecasting on a connected host, the following are independent read-only checks. Run scores away from load. Sample waits during the suspected overlap. The sampler uses one psql connection and 120 short queries 30 seconds apart. The pressure tool reads host counters only.

```bash
bash research/dec21/review.sh health
bash research/dec21/review.sh scores
bash research/dec21/review.sh waits
python3 research/dec21/pressure.py
docker compose exec -T postgres psql -Xq -U postgres -d forecasting -v ON_ERROR_STOP=1 < research/dec21/edge-snapshot.sql
```

Use the C1 report's pressure=all and timely=true rows for checkpoint decisions. Detailed pressure rows overlap those totals. Compare the dashboard timings with active query categories, lock blockers, I/O waits and host pressure. Query classification is approximate because PostgreSQL may truncate query text. The morning slowdown predates the pilots. It does not uniquely identify the dashboard as its cause.

## Isolated changes

The repository's trainer and src directories are bind-mounted live. The patches are intentionally separate from the running code. Both apply from the taskcluster repository root. Test them in an isolated copy before deployment.

- [retry.patch](retry.patch) checks both estimator keys within the existing 30-minute lookback, preserves the independent B2* commit and retries only missing calibrated estimates. It cannot recover expired checkpoints. Verify the PostgreSQL plan and that a failed B2q* read after a B2* commit produces exactly one later B2q* insert.
- [dashboard.patch](dashboard.patch) combines six historical breakdowns into one grouped query. This removes five repeated join statements. Compare execution time, temp files and buffers on a PostgreSQL copy before deciding whether it reduces load. Grouping sets can change parallelism and memory usage.
- Both patches applied to a clean temporary copy. 109 group ETA Python tests and eight Node tests passed. From the original queue-forecasting directory, run `node research/dec21/check-bands.mjs /path/to/patched/tools/queue-forecasting` with Node 24. The populated and empty fixture results matched across all six dimensions. SQLite expands grouping sets into individual projections for this check. It does not test PostgreSQL syntax or performance.

## Direct host observation

On Dec 21 at 12:30 UTC the baseline took 53 seconds and consumed 5.679 seconds of container CPU. It completed 25 B2q* estimates. Three two-second samples ending 12:30:26–30 showed 51.8–67.4% CPU iowait and 81.0–84.2% nvme0n1 busy time. By the sample ending 12:31:39 iowait was 0.2%. The 12:32 C1 run inserted six try pairs with no missing worker samples or guard adjustments. The baseline count covers all families and cannot serve as the try denominator. This second slowdown extends beyond the morning window. The host counters cannot identify which workload drove the reads.
