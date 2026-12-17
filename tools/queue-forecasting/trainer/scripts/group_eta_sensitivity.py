"""Sensitivity to archived task forecasts recorded late and gaps before future retries."""
import argparse
from pathlib import Path

import pandas as pd

from scripts.group_eta_challengers import inputs
from scripts.group_eta_distribution import predict
from scripts.group_eta_meta import KEY, summary
from scripts.group_eta_transfer import combine


def screened(rows, flags):
    keys = ["gid", "c_min"]
    joined = rows.merge(flags, on=keys, how="left", validate="one_to_one")
    cols = ["late", "retry_gap", "unverified"]
    if joined[cols].isna().any().any():
        raise ValueError("Incomplete audit")
    return joined.loc[joined[cols].eq(0).all(axis=1), rows.columns].reset_index(drop=True)


def load_folds(path):
    return pd.concat([pd.read_parquet(f) for f in path.glob("*.parquet")], ignore_index=True)


def scores(saved, original, refit):
    frame = saved.merge(original, on=KEY, validate="one_to_one", how="left")
    if frame[["median", "upper"]].isna().any().any():
        raise ValueError("Original forecast unavailable")
    parts = [frame, frame.assign(estimator="original", p50=frame["median"], p90=frame.upper)]
    if refit is not None:
        later = saved[saved.day.ge("2026-11-27")].merge(refit, on=KEY, validate="one_to_one", how="left")
        if later[["median", "upper"]].isna().any().any():
            raise ValueError("Refitted forecast unavailable")
        parts.append(later.assign(estimator="refit", p50=later["median"], p90=later.upper))
    pred = pd.concat(parts, ignore_index=True)
    for label, keep in [("historical", pred.day.lt("2026-11-24")),
                        ("development", pred.day.between("2026-11-27", "2026-12-05")),
                        ("quiet", pred.day.ge("2026-12-06"))]:
        if keep.any():
            score = summary(pred[keep])
            if score[score.c_min == "all"].n.nunique() != 1:
                raise ValueError("Unequal cohort sizes")
            yield score.assign(period=label)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--absolute", type=Path, required=True)
    parser.add_argument("--saved", nargs=2, type=Path, required=True)
    parser.add_argument("--flags", nargs=2, type=Path, required=True)
    parser.add_argument("--history", nargs="+", type=Path)
    parser.add_argument("--later", nargs="+", type=Path)
    parser.add_argument("--score-only", action="store_true")
    args = parser.parse_args()
    flags = pd.concat([pd.read_parquet(path) for path in args.flags], ignore_index=True)
    saved = screened(pd.concat([pd.read_parquet(path) for path in args.saved], ignore_index=True), flags)
    if not args.score_only:
        history = inputs(args.history[0], args.history[1:])
        later = inputs(args.later[0], args.later[1:])
        clean = screened(combine(history, later), flags)
        valid = pd.MultiIndex.from_frame(clean[KEY]).isin(
            pd.MultiIndex.from_frame(saved.loc[saved.day.ge("2026-11-27"), KEY]))
        predict(clean, valid, args.output, absolute=True)
    report = pd.concat(scores(saved, load_folds(args.absolute), load_folds(args.output)), ignore_index=True)
    report.to_csv(args.output / "scores.csv", index=False)
    print(report[report.c_min == "all"].round(3).to_string(index=False))


if __name__ == "__main__":
    main()
