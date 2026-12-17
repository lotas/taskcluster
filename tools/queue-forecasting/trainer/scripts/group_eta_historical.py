"""Reconstruct the try B2q*f1-b1 baseline from the earlier B2q cap benchmark."""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

from scripts.group_eta_baselines import MIN_GROUP_TASKS, build_groups
from scripts.group_eta_inflight import MIN_REMAINING_S
from scripts.group_eta_meta import BASELINE, KEY

ROOT = Path.home() / "qf-group-eta"
FIRST_DAY = pd.Timestamp("2026-10-08")
LAST_DAY = pd.Timestamp("2026-11-20")
RAW, CALIBRATED = "B2q-b1", "B2q*-b1"
DETAILS = ["e", "n_known", "span", "repo_family"]
TASK_COLUMNS = [
    "task_group_id", "repo_family", "created", "is_gid", "n_runs", "n_unresolved",
    "first_pending", "last_resolved", "last_reason",
]


def reconstruct(path, first=FIRST_DAY, last=LAST_DAY):
    rows = pd.read_parquet(
        path,
        columns=[*KEY, *DETAILS, "p50", "p90", "estimator"],
        filters=[
            ("day", ">=", first.date()), ("day", "<=", last.date()),
            ("repo_family", "==", "try"), ("estimator", "in", [RAW, CALIBRATED]),
        ],
    )
    if rows.empty or rows.duplicated([*KEY, "estimator"]).any():
        raise ValueError("Expected nonempty, unique historical try estimator rows")
    variants = rows.set_index([*KEY, *DETAILS, "estimator"])[["p50", "p90"]].unstack("estimator")
    variants = variants.reindex(columns=pd.MultiIndex.from_product([["p50", "p90"], [RAW, CALIBRATED]]))
    variants.columns = ["raw50", "cal50", "raw90", "cal90"]
    result = variants.reset_index()
    if result.duplicated(KEY).any():
        raise ValueError("Raw and calibrated rows disagree on group details")

    # The stored calibrated P90 already includes the calibrated P50 lower bound.
    # The factor-of-one candidate uses the same 60 s remaining-time floor as calibration.
    result["p50"] = np.fmax(result.cal50, result.e)
    result["p90"] = np.fmax(
        np.fmax(result.cal90, result.raw90), np.fmax(result.p50, result.e + MIN_REMAINING_S),
    )
    result["day"] = pd.to_datetime(result.day)
    return result[[*KEY, *DETAILS, "p50", "p90"]].assign(estimator=BASELINE)


def ordered_groups(data_dir):
    """Read the category dictionaries in the same order as the benchmark's task loader."""
    first_seen = {}
    for path in sorted((data_dir / "tasks").glob("*.parquet")):
        day = pd.Timestamp(path.stem)
        with pq.ParquetFile(path) as parquet:
            for index in range(parquet.num_row_groups):
                column = parquet.read_row_group(index, columns=["task_group_id"]).column(0)
                for chunk in column.chunks:
                    for group in chunk.dictionary.to_pylist():
                        first_seen.setdefault(group, day)
    return pd.DataFrame({"task_group_id": list(first_seen), "day": list(first_seen.values())}).rename_axis("gid")


def fingerprints(data_dir, day, stop, candidates):
    """Reconstruct the ran-label and frozen known graph for candidate cache groups."""
    partitions = []
    for partition in pd.date_range(day, stop):
        path = data_dir / "tasks" / f"{partition.date()}.parquet"
        if not path.exists():
            raise ValueError(f"Missing task cache partition for {partition.date()}")
        rows = pq.read_table(path, columns=TASK_COLUMNS, use_threads=False).to_pandas()
        partitions.append(rows[rows.task_group_id.isin(candidates.task_group_id)])
    tasks = pd.concat(partitions, ignore_index=True)
    tasks["task_group_id"] = pd.Categorical(tasks.task_group_id)
    if tasks.empty:
        return pd.DataFrame(columns=["gid", "n_known", "span", "initial_e"])
    groups, _ = build_groups(tasks, tasks.created.max(), set(), "ran")
    # build_groups marks early cache dates unusable because a full extraction
    # may start mid-group. Here the ordered dictionaries establish the first date.
    group_ids = tasks.task_group_id.cat.categories.take(groups.index)
    groups["gid"] = candidates.reset_index().set_index("task_group_id").gid.reindex(group_ids).to_numpy()
    usable = (
        groups.day.eq(day.date()) & groups.repo_family.eq("try")
        & groups.n_known.ge(MIN_GROUP_TASKS) & groups.n_unresolved.eq(0)
        & groups.n_no_runs.eq(0) & groups.span.gt(0)
    )
    return groups.loc[usable, ["gid", "n_known", "span"]].assign(
        initial_e=(groups.t_pred - groups.t0).loc[usable],
    ).reset_index(drop=True)


def match_fingerprints(observed, candidates):
    """Require one cache candidate per archived group and a one-to-one mapping."""
    fields = ["n_known", "span_ms", "initial_e_ms"]
    matches = observed.merge(candidates, on=fields, suffixes=("_old", "_new"))
    matches = matches[
        np.isclose(matches.span_old, matches.span_new, rtol=0, atol=1e-6)
        & np.isclose(matches.initial_e_old, matches.initial_e_new, rtol=0, atol=1e-6)
    ]
    if (len(matches) != len(observed) or matches.gid_old.duplicated().any()
            or matches.gid_new.duplicated().any()):
        raise ValueError("Historical groups lack a unique cache match on day, family, n_known, span and elapsed")
    return matches.set_index("gid_old").gid_new


def verify_gids(rows, data_dir):
    directory = ordered_groups(data_dir)
    mapping = {}
    for day, part in rows.groupby("day", sort=True):
        observed = (
            part.assign(initial_e=part.e - part.c_min * 60)[["gid", "n_known", "span", "initial_e"]]
            .drop_duplicates()
        )
        if observed.gid.duplicated().any():
            raise ValueError(f"{day.date()}: inconsistent group details across checkpoints")
        end = (day + pd.Timedelta(days=1, seconds=observed.initial_e.max())).normalize()
        candidates = directory[directory.day.eq(day)]
        expected = candidates.loc[candidates.index.intersection(observed.gid)]
        inferred = fingerprints(data_dir, day, end, expected).set_index("gid").reindex(observed.gid)
        columns = ["n_known", "span", "initial_e"]
        if np.isclose(observed[columns], inferred[columns].astype(float), rtol=0, atol=1e-6).all():
            mapping.update(zip(observed.gid, observed.gid))
            continue

        inferred = fingerprints(data_dir, day, end, candidates)
        for frame in (observed, inferred):
            frame["span_ms"] = (frame.span * 1000).round()
            frame["initial_e_ms"] = (frame.initial_e * 1000).round()
        try:
            mapping.update(match_fingerprints(observed, inferred).to_dict())
        except ValueError as error:
            raise ValueError(f"{day.date()}: {error}") from error

    if len(set(mapping.values())) != len(mapping) or len(mapping) != len(rows[["day", "gid"]].drop_duplicates()):
        raise ValueError("Expected group codes to map one-to-one across the historical window")
    return rows.assign(gid=rows.gid.map(mapping)).sort_values(KEY, ignore_index=True), sum(
        old != new for old, new in mapping.items()
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--predictions", type=Path, default=ROOT / "b2q-cap" / "b2q_predictions.parquet")
    parser.add_argument("--data-dir", type=Path, default=ROOT)
    parser.add_argument("--first", type=pd.Timestamp, default=FIRST_DAY)
    parser.add_argument("--last", type=pd.Timestamp, default=LAST_DAY)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    rows, remapped = verify_gids(reconstruct(args.predictions, args.first, args.last), args.data_dir)
    rows.to_parquet(args.output, index=False)
    print(f"Wrote {len(rows):,} checkpoints over {rows.day.nunique()} test days. Remapped {remapped:,} group codes.")


if __name__ == "__main__":
    main()
