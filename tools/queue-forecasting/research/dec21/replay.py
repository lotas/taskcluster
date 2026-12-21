"""Offline Dec 21 replay from daily snapshots. No live forecast or insertion times."""
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd
import pyarrow as pa

from scripts import group_eta_baselines as g
from scripts.group_eta_initial import graph_features
from scripts.group_eta_initial_shadow import score


def release(known, train, test, minutes):
    tau = known.t_pred + minutes * 60
    # Do not filter on blocked_from. Its cached value uses final retry outcomes.
    waiting = known.first_pending.gt(tau)
    rows = known.loc[waiting, ["gid", "normalized_name", "dependency_count"]].copy()
    rows["released"] = (~known.blocked & known.first_pending.le(tau + 1800)).loc[waiting]
    rows["fanin"] = rows.dependency_count.clip(upper=4).fillna(-1)
    fit = rows[rows.gid.isin(train)]
    val = rows[rows.gid.isin(test)]
    base = fit.released.mean()
    print(minutes, len(val), val.gid.nunique(), "observed", val.released.mean())
    for key in [None, "fanin", "normalized_name"]:
        p = pd.Series(base, index=val.index)
        if key:
            stats = fit.groupby(key, observed=True).released.agg(["sum", "size"])
            rates = (stats["sum"] + 20 * base) / (stats["size"] + 20)
            p = val[key].map(rates).astype(float).fillna(base)
        err = (p - val.released.astype(float)) ** 2
        print(key, "Brier task/group", err.mean(), err.groupby(val.gid).mean().mean())


def main():
    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    parts = []
    for day in pd.date_range("2026-12-02", "2026-12-19"):
        path = Path("data/group_eta/tasks") / f"{day.date()}.parquet"
        part = pd.read_parquet(path, use_threads=False)
        parts.append(part.loc[part.repo_family.eq("try")].copy())
    tasks = pd.concat(parts, ignore_index=True)
    del parts
    tasks["task_group_id"] = tasks.task_group_id.astype("category")
    cutoff = pd.Timestamp("2026-12-17T00:00Z").timestamp()
    end = pd.Timestamp("2026-12-18T12:00Z").timestamp()
    groups, known = g.build_groups(tasks, end + 3 * 86400, set())
    settled = known.groupby("gid").last_resolved.max()
    train = groups.index[groups.usable & groups.t0.ge(cutoff - 14 * 86400)
                         & settled.reindex(groups.index).lt(cutoff)]
    start = pd.Timestamp("2026-12-17T16:24:57Z").timestamp()
    eligible = groups.has_decision & groups.n_known.ge(g.MIN_GROUP_TASKS) & groups.t_pred.ge(start) & groups.t_pred.lt(end)
    test = groups.index[eligible & groups.usable]
    print("train, eligible, complete", len(train), eligible.sum(), len(test))
    model = g.fit_b1(known[known.gid.isin(train)])
    future = known[known.gid.isin(test)]
    baseline, _ = g.predict_b1(model, future)
    rows = baseline.join(groups[["t0", "t_pred", "span", "n_known"]]).join(graph_features(future))
    rows["elapsed"] = rows.t_pred - rows.t0
    frozen = lgb.Booster(model_file="data/initial-shadow/model.txt")
    median, upper = score(frozen, rows)
    print("B1c", g.metrics(rows.span, rows.p50, rows.p90))
    print("initial", g.metrics(rows.span, median, upper))
    # Approximate the next ten-minute baseline tick and one-minute pilot delay.
    # No database ingestion or runtime delay can be inferred from this cache.
    timely = rows.t0 + rows.span > np.ceil(rows.t_pred / 600) * 600 + 60
    print("scheduled B1c", g.metrics(rows.span[timely], rows.p50[timely], rows.p90[timely]))
    print("scheduled initial", g.metrics(rows.span[timely], median[timely], upper[timely]))

    def hit(p):
        return rows.span.between(p / 2, 2 * p).astype(int)

    delta = (hit(median) - hit(rows.p50)).to_numpy()
    rng = np.random.default_rng(21)
    print("net hits", delta.sum(), "95% paired interval",
          np.quantile([rng.choice(delta, len(delta)).mean() for _ in range(2000)], [.025, .975]))
    for minutes in [15, 30, 60, 120]:
        release(known, train, test, minutes)


if __name__ == "__main__":
    main()
