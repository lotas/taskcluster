"""Task-group ETA, queue-aware in-flight re-estimates (B2q), offline eval.

B2 (group_eta_inflight.py) conditions every still-running task on its 14-day
per-name offset history. That history mixes queue regimes: macOS try tasks swing
from a 37 min to a 667 min daily median offset (todo 2026-11-30), so on fast days
the B2/B1c p50 is hours long. B2q uses the live predictor's per-run output
(queue_forecast_run_predictions: wait/run p50/p90, served ~13 s after pending)
for each task's state at tau = t_pred + c:

  - running (current run started <= tau): started + D, D ~ lognormal(run p50/p90)
    conditioned on D > tau - started;
  - pending (pending <= tau < started): pending + W + D, W ~ lognormal(wait
    p50/p90) conditioned on W > tau - pending; D unconditioned, same quantile;
  - unscheduled (no run pending at tau: waiting on dependencies or a retry):
      mode 'queue': tau + W_q + D_n, W_q = latest served wait prediction in the
        task's queue (<= tau, 2 h tolerance), D_n = latest run prediction for the
        same task name (<= tau, 7 d tolerance);
      mode 'b1': the B2 history-conditional quantile (unchanged from B2);
  - no usable prediction: the B2 history-conditional quantile.

Group quantile = max over tasks (comonotone, like B2). B2q* = B2q with the B2*
remaining-time factors (per checkpoint x family, fitted on the last CAL_DAYS of
training); B2q+ = raw p50, calibrated p90 only. Dependencies are used only for blocked tasks
(blocked_aware, G4 c: a task whose dependency failed won't run; live since 2026-12-09; the
offline eval: `eval --blocked-aware`, needs a run cache extracted since 2026-12-09).

Cache: <data-dir>/runs/<day>.parquet, one row per run (or per task without runs)
of grouped tasks created that day, with the run's served prediction.

Usage (host, from trainer/; DATABASE_URL as for group_eta_baselines):
  python -m scripts.group_eta_queueaware extract --data-dir ~/qf-group-eta --from 2026-09-24 --to 2026-11-23
  python -m scripts.group_eta_queueaware eval --data-dir ~/qf-group-eta --test-days 2026-10-08..2026-11-20
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.special import ndtr, ndtri

from scripts import group_eta_baselines as g
from scripts import group_eta_inflight as inf

Z90 = 1.2815515655446004
MIN_SIGMA = 0.05
QUEUE_TOL_S = 2 * 3600.0
# Stored wait predictions before 2026-11-24 13:08Z are uncapped (one osx-m4 queue
# reached p50 ~5 d); live caps at deadline - pending (src/live-predictor/wait-deadline-cap.js).
# The run cache has no deadline column: approximate it as created + 24 h (TC default).
DEADLINE_APPROX_S = 86400.0
NAME_TOL_S = 7 * 86400.0
UNSCHED_MODES = ("queue", "b1")

RUNS_SQL = """
SELECT t.task_group_id, t.task_id, coalesce(t.repo_family, 'unknown') AS repo_family,
       coalesce(t.normalized_name, '?') AS normalized_name, t.task_queue_id,
       extract(epoch FROM t.task_created)::float8 AS created,
       t.requires, t.dependencies,
       r.run_id,
       extract(epoch FROM r.pending_at)::float8 AS pending,
       extract(epoch FROM r.started_at)::float8 AS started,
       extract(epoch FROM r.resolved_at)::float8 AS resolved,
       r.reason_resolved,
       extract(epoch FROM p.predicted_at)::float8 AS predicted_at,
       p.wait_p50_s, p.wait_p90_s, p.run_p50_s, p.run_p90_s
FROM queue_forecast_tasks t
LEFT JOIN queue_forecast_task_runs r ON r.task_id = t.task_id
LEFT JOIN queue_forecast_run_predictions p ON p.task_id = r.task_id AND p.run_id = r.run_id
WHERE t.task_created >= %s AND t.task_created < %s
  AND t.task_group_id IS NOT NULL
"""
CAT_COLS = ("task_group_id", "repo_family", "normalized_name", "task_queue_id")


# ---------------------------------------------------------------- extract ---

def extract(data_dir: Path, start: dt.date, end: dt.date, force: bool) -> None:
    import psycopg

    out = data_dir / "runs"
    out.mkdir(parents=True, exist_ok=True)
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        conn.execute("SET statement_timeout = '900s'")
        for d in g._days(start, end):
            path = out / f"{d.isoformat()}.parquet"
            if path.exists() and not force:
                continue
            t = time.time()
            with conn.cursor() as cur:
                cur.execute(RUNS_SQL, (d, d + dt.timedelta(days=1)))
                df = pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])
            df["blocked_from"] = runs_blocked_from(df)
            df = df.drop(columns=["requires", "dependencies", "reason_resolved"])
            for c in CAT_COLS:
                df[c] = df[c].astype("category")
            df["run_id"] = df["run_id"].astype("Int16")
            tmp = path.with_suffix(".tmp")
            df.to_parquet(tmp, index=False)
            tmp.rename(path)
            print(f"[extract-runs] {d}: {len(df):,} rows in {time.time() - t:.0f}s", flush=True)


def runs_blocked_from(runs: pd.DataFrame) -> pd.Series:
    """Per run row: its task's blocked_from (group_eta_baselines.blocked_from, G4 c), else NaN.

    runs: one row per run (or per task without runs) with task_id (str), requires,
    dependencies, run_id, pending, resolved, reason_resolved. Dependencies outside the
    frame are unknown (no propagation), as in the per-day task extract."""
    r = runs.assign(unres=(runs["run_id"].notna() & runs["resolved"].isna()).to_numpy())
    last = r[r["run_id"].notna()].sort_values("run_id").drop_duplicates("task_id", keep="last")
    per = r.groupby("task_id", sort=False).agg(
        requires=("requires", "first"), dependencies=("dependencies", "first"),
        n_runs=("run_id", "count"), n_unresolved=("unres", "sum"),
        first_pending=("pending", "min"), last_resolved=("resolved", "max"))
    per["last_reason"] = last.set_index("task_id")["reason_resolved"].reindex(per.index)
    per = per.reset_index()
    bf = pd.Series(g.blocked_from(per).to_numpy(), index=per["task_id"].to_numpy())
    return pd.Series(runs["task_id"].map(bf).to_numpy(dtype=float), index=runs.index)


def cap_waits(runs: pd.DataFrame) -> pd.DataFrame:
    """Clamp stored wait_p50/p90 at created + DEADLINE_APPROX_S - pending, as live does."""
    cap = (runs["created"] + DEADLINE_APPROX_S - runs["pending"]).clip(lower=1.0)
    has = cap.notna()
    out = runs.copy()
    for c in ("wait_p50_s", "wait_p90_s"):
        out.loc[has, c] = np.fmin(out.loc[has, c], cap[has])
    return out


def load_runs(data_dir: Path, days=None) -> pd.DataFrame:
    """Run cache as one frame; `days` (iterable of dates) restricts the files read."""
    files = sorted((data_dir / "runs").glob("*.parquet"))
    if days is not None:
        want = {d.isoformat() for d in days}
        files = [f for f in files if f.stem in want]
    if not files:
        raise SystemExit(f"no run cache under {data_dir}/runs (run extract first)")
    parts = [pd.read_parquet(f) for f in files]
    for p in parts:  # task_id strings dominate memory; a 64-bit hash is enough as a key
        p["task_id"] = pd.util.hash_array(p["task_id"].to_numpy(dtype=object)).view(np.int64)
    for c in CAT_COLS:
        for p in parts:
            p[c] = p[c].astype(object)
    df = pd.concat(parts, ignore_index=True)
    for c in CAT_COLS:
        df[c] = df[c].astype("category")
    return df


# ------------------------------------------------------------- quantiles ---

def lognormal_cond_q(p50, p90, a, q: float) -> np.ndarray:
    """q-quantile of X ~ lognormal(median p50, 90th pct p90) conditioned on X > a.
    Past the fitted tail (P(X <= a) >= TAIL_F) returns a * TAIL_MULT[q], like B2."""
    p50 = np.fmax(np.asarray(p50, float), 1.0)
    p90 = np.fmax(np.asarray(p90, float), p50)
    a = np.fmax(np.asarray(a, float), 0.0)
    mu = np.log(p50)
    s = np.fmax((np.log(p90) - mu) / Z90, MIN_SIGMA)
    with np.errstate(divide="ignore"):
        Fa = np.where(a > 0, ndtr((np.log(np.fmax(a, 1e-9)) - mu) / s), 0.0)
    u = np.clip(Fa + q * (1.0 - Fa), 1e-9, 1 - 1e-9)
    out = np.fmax(np.exp(mu + s * ndtri(u)), a)
    tail = Fa >= inf.TAIL_F
    return np.where(tail, a * inf.TAIL_MULT[q], out)


def _valid(p50, p90) -> np.ndarray:
    return np.isfinite(p50) & np.isfinite(p90) & (p50 > 0)


# ------------------------------------------------- queue wait widening ---
# 2026-12-15 (todo item 6 c2): +60/+120 B2q* misses are mostly pending tasks on one backlogged
# queue (osx-1500-m4) whose served wait p90 is too short. Per queue and tau, a rolling
# conformal ratio: scores = actual wait / served wait p90 for runs that STARTED in
# [tau - W, tau], plus runs still pending at tau already past their p90 (censored misses,
# score = elapsed / p90, a lower bound). k = q90 of the scores, clipped to [1, QW_K_MAX];
# k = 1 with fewer than QW_N_MIN scores. Only pending tasks' wait p90 is widened.
QW_N_MIN = 20
QW_K_MAX = 20.0
QW_BUCKET_S = 600.0  # tau is floored to the live predict tick (10 min)


class QueueWaitWiden:
    def __init__(self, runs: pd.DataFrame, window_s: float, q: float = 0.9,
                 n_min: int = QW_N_MIN, k_max: float = QW_K_MAX,
                 backlog_min: int = 0, censor_all: bool = False):
        """runs: run rows (any task, grouped or not) with task_queue_id, pending, started,
        resolved, wait_p90_s (capped as served).
        backlog_min > 0: k = 1 unless >= backlog_min runs are pending at tau past their p90.
        censor_all: runs still pending under their p90 also score (elapsed / p90, < 1), so the
        censored set is not only the misses (less upward bias)."""
        self.window_s, self.q, self.n_min, self.k_max = window_s, q, n_min, k_max
        self.backlog_min, self.censor_all = backlog_min, censor_all
        r = runs[runs["pending"].notna() & (runs["wait_p90_s"] > 0) & runs["task_queue_id"].notna()]
        self.per = {}
        for qid, x in r.groupby(r["task_queue_id"].astype(str), sort=False):
            st = x["started"].to_numpy(float)
            pe = x["pending"].to_numpy(float)
            p90 = x["wait_p90_s"].to_numpy(float)
            done = np.isfinite(st)
            o = np.argsort(st[done])
            S = st[done][o]
            ratio = ((st[done] - pe[done]) / p90[done])[o]
            o2 = np.argsort(pe)
            res = x["resolved"].to_numpy(float)
            self.per[qid] = (S, ratio, pe[o2], np.where(done, st, np.inf)[o2],
                             np.where(np.isfinite(res), res, np.inf)[o2], p90[o2])
        self._memo = {}

    def k_at(self, qid: str, tau: float) -> float:
        key = (qid, tau)
        if key in self._memo:
            return self._memo[key]
        k = 1.0
        if qid in self.per:
            S, ratio, P, ST, RES, P90 = self.per[qid]
            comp = ratio[np.searchsorted(S, tau - self.window_s):np.searchsorted(S, tau, "right")]
            a, b = np.searchsorted(P, tau - DEADLINE_APPROX_S), np.searchsorted(P, tau, "right")
            el = tau - P[a:b]
            waiting = (ST[a:b] > tau) & (RES[a:b] > tau)
            miss = waiting & (el > P90[a:b])
            cens = waiting if self.censor_all else miss
            sc = np.concatenate([comp, el[cens] / P90[a:b][cens]])
            if len(sc) >= self.n_min and miss.sum() >= self.backlog_min:
                k = float(np.clip(np.quantile(sc, self.q), 1.0, self.k_max))
        self._memo[key] = k
        return k

    def factors(self, queues, taus) -> np.ndarray:
        tb = np.floor(np.asarray(taus, float) / QW_BUCKET_S) * QW_BUCKET_S
        qs = pd.Series(queues).astype(str).to_numpy()
        return np.array([self.k_at(q_, t_) for q_, t_ in zip(qs, tb)], dtype=float)

    def apply(self, states: pd.DataFrame) -> pd.DataFrame:
        """Copy of task_states output with pending tasks' wait_p90_s widened (then re-capped
        at created + DEADLINE_APPROX_S - pending when created is known)."""
        s = states.copy()
        pen = (s["state"] == "pending").to_numpy() & s["task_queue_id"].notna().to_numpy()
        if not pen.any():
            return s
        k = self.factors(s.loc[pen, "task_queue_id"], s.loc[pen, "tau"])
        w = s.loc[pen, "wait_p90_s"].to_numpy(float) * k
        if "created" in s:
            cap = (s.loc[pen, "created"] + DEADLINE_APPROX_S - s.loc[pen, "pending"]).clip(lower=1.0).to_numpy(float)
            w = np.where(np.isfinite(cap), np.fmin(w, cap), w)
        s.loc[pen, "wait_p90_s"] = np.fmax(w, s.loc[pen, "wait_p90_s"].to_numpy(float))
        return s


def parse_widen_spec(spec: str) -> dict:
    """'<hours>[:q<pct>][:b][:u]' -> QueueWaitWiden kwargs. b = backlog-only (>= 5 pending runs past
    their p90 at tau), u = censor_all. Example: '2:q80:b:u'."""
    parts = spec.split(":")
    kw = {"window_s": float(parts[0]) * 3600.0}
    for p_ in parts[1:]:
        if p_.startswith("q"):
            kw["q"] = float(p_[1:]) / 100.0
        elif p_ == "b":
            kw["backlog_min"] = 5
        elif p_ == "u":
            kw["censor_all"] = True
        else:
            raise SystemExit(f"--widen-windows: bad part {p_!r} in {spec!r}")
    return kw


# ---------------------------------------------------------------- predict ---

def task_states(runs_k: pd.DataFrame, tau_by_gid: pd.Series, blocked_aware: bool = False) -> pd.DataFrame:
    """One row per known task still unresolved at its group's tau, with state and
    the current run's fields. runs_k: run-cache rows of known tasks, with 'gid'.

    Like B2, a task counts as resolved at tau iff it has runs, all resolved, and
    the last resolution is <= tau (final state).

    blocked_aware (G4 c, live since 2026-12-09): tasks blocked at tau (blocked_from <= tau
    and no run pending by tau, as inflight.blocked_at) are dropped: they won't run before
    their deadline. Needs a blocked_from column (runs_blocked_from)."""
    r = runs_k.assign(tau=runs_k["gid"].map(tau_by_gid).to_numpy(),
                      unres=(runs_k["run_id"].notna() & runs_k["resolved"].isna()).to_numpy())
    per = r.groupby("task_id", observed=True).agg(
        last_resolved=("resolved", "max"), n_runs=("run_id", "count"), n_unres=("unres", "sum"), tau=("tau", "first"))
    resolved = (per["n_runs"] > 0) & (per["n_unres"] == 0) & (per["last_resolved"] <= per["tau"])
    live_ids = per.index[~resolved]
    r = r[r["task_id"].isin(live_ids)]
    keep = ["task_id", "gid", "repo_family", "normalized_name", "task_queue_id", "tau"] + (["created"] if "created" in r else [])
    base = r.drop_duplicates("task_id")[keep]
    cur = r[r["pending"] <= r["tau"]].sort_values("run_id").drop_duplicates("task_id", keep="last")
    cur = cur[["task_id", "run_id", "pending", "started", "resolved",
               "wait_p50_s", "wait_p90_s", "run_p50_s", "run_p90_s"]]
    s = base.merge(cur, on="task_id", how="left")
    started = s["started"].notna() & (s["started"] <= s["tau"])
    ended = s["resolved"].notna() & (s["resolved"] <= s["tau"])  # current run over, retry not pending yet
    s["state"] = np.select([s["run_id"].isna() | ended, started], ["unscheduled", "running"], "pending")
    if blocked_aware:
        bf = s["task_id"].map(r.drop_duplicates("task_id").set_index("task_id")["blocked_from"])
        with np.errstate(invalid="ignore"):
            s = s[~(s["run_id"].isna() & (bf.to_numpy(dtype=float) <= s["tau"].to_numpy()))]
    return s.reset_index(drop=True)


def _asof(left: pd.DataFrame, stream: pd.DataFrame, by: str, cols: list[str], tol: float) -> pd.DataFrame:
    """Latest stream row with predicted_at <= left.tau for the same `by` key."""
    L = left[["tau", by]].reset_index().assign(**{by: left[by].astype(str).to_numpy()}).sort_values("tau")
    pa = stream["predicted_at"].to_numpy()
    S = stream[(pa >= L["tau"].min() - tol) & (pa <= L["tau"].max())]
    S = S.assign(**{by: S[by].astype(str)}).sort_values("predicted_at")
    m = pd.merge_asof(L, S[["predicted_at", by] + cols], left_on="tau", right_on="predicted_at",
                      by=by, direction="backward", tolerance=tol)
    return m.set_index("index").reindex(left.index)[cols]


def task_quantiles(states: pd.DataFrame, b1, stream: pd.DataFrame, unsched: str) -> pd.DataFrame:
    """Per-task finish quantiles (absolute times, p50/p90) and the source used."""
    s = states
    tau = s["tau"].to_numpy()
    out = {q: np.full(len(s), np.nan) for q in (0.5, 0.9)}
    src = np.full(len(s), "b1", dtype=object)

    run = (s["state"] == "running").to_numpy() & _valid(s["run_p50_s"], s["run_p90_s"]).to_numpy()
    pen = ((s["state"] == "pending").to_numpy() & _valid(s["wait_p50_s"], s["wait_p90_s"]).to_numpy()
           & _valid(s["run_p50_s"], s["run_p90_s"]).to_numpy())
    for q in (0.5, 0.9):
        st = s["started"].to_numpy()
        out[q][run] = st[run] + lognormal_cond_q(s["run_p50_s"].to_numpy()[run], s["run_p90_s"].to_numpy()[run],
                                                 tau[run] - st[run], q)
        pd_ = s["pending"].to_numpy()
        w = lognormal_cond_q(s["wait_p50_s"].to_numpy()[pen], s["wait_p90_s"].to_numpy()[pen], tau[pen] - pd_[pen], q)
        d = lognormal_cond_q(s["run_p50_s"].to_numpy()[pen], s["run_p90_s"].to_numpy()[pen], 0.0, q)
        out[q][pen] = pd_[pen] + w + d
    src[run], src[pen] = "running", "pending"

    if unsched == "queue":
        un = (s["state"] == "unscheduled").to_numpy() & s["task_queue_id"].notna().to_numpy()
        if un.any():
            U = s[un]
            wq = _asof(U, stream, "task_queue_id", ["wait_p50_s", "wait_p90_s"], QUEUE_TOL_S)
            dn = _asof(U, stream, "normalized_name", ["run_p50_s", "run_p90_s"], NAME_TOL_S)
            ok = (_valid(wq["wait_p50_s"], wq["wait_p90_s"]) & _valid(dn["run_p50_s"], dn["run_p90_s"])).to_numpy()
            idx = np.flatnonzero(un)[ok]
            for q in (0.5, 0.9):
                w = lognormal_cond_q(wq["wait_p50_s"].to_numpy()[ok], wq["wait_p90_s"].to_numpy()[ok], 0.0, q)
                d = lognormal_cond_q(dn["run_p50_s"].to_numpy()[ok], dn["run_p90_s"].to_numpy()[ok], 0.0, q)
                out[q][idx] = tau[idx] + w + d
            src[idx] = "queue"

    # Fallback: B2 history-conditional quantile on the group offset.
    fb = np.isnan(out[0.5])
    if fb.any():
        kidx, CDF, _ = inf._cdf_stack(b1)
        F = s[fb]
        rk = g._resolve_keys(b1, F)
        have = rk.isin(kidx.keys()).to_numpy()
        fi = np.flatnonzero(fb)[have]
        rows = rk[have].map(kidx).to_numpy()
        t0 = F["t0"].to_numpy()[have]
        e = tau[fi] - t0
        for q in (0.5, 0.9):
            vals = np.empty(len(fi))
            for a in range(0, len(fi), 50000):
                sl = slice(a, a + 50000)
                vals[sl] = inf.conditional_quantiles(CDF[rows[sl]], e[sl], q)
            out[q][fi] = t0 + vals
    out[0.9] = np.fmax(out[0.9], out[0.5])
    return pd.DataFrame({"gid": s["gid"].to_numpy(), "p50": out[0.5], "p90": out[0.9], "src": src})


def predict_b2q(b1, runs_k: pd.DataFrame, groups: pd.DataFrame, stream: pd.DataFrame,
                c_s: float, unsched: str = "queue", blocked_aware: bool = False,
                widen: "QueueWaitWiden | None" = None) -> pd.DataFrame:
    """Raw B2q spans from t0 (p50/p90) by gid, for groups with >= 1 task unresolved
    (and, if blocked_aware, not blocked) at tau = t_pred + c_s. runs_k needs gid (index of groups).
    widen: pending tasks' wait p90 is multiplied by the queue's rolling conformal factor at tau."""
    tau = groups["t_pred"] + c_s
    st = task_states(runs_k, tau, blocked_aware)
    if st.empty:
        return pd.DataFrame(columns=["p50", "p90"], dtype=float)
    if widen is not None:
        st = widen.apply(st)
    st["t0"] = st["gid"].map(groups["t0"]).to_numpy()
    tq = task_quantiles(st, b1, stream, unsched).dropna(subset=["p50"])
    agg = tq.groupby("gid")[["p50", "p90"]].max()
    t0 = groups.loc[agg.index, "t0"]
    return pd.DataFrame({"p50": agg["p50"] - t0, "p90": agg["p90"] - t0}, index=agg.index)


def b2q_live(b1, runs_k, groups, stream, c_s, unsched, blocked_aware: bool = False, widen=None):
    tau = groups["t_pred"] + c_s
    e = tau - groups["t0"]
    live = groups.index[(groups["end"] > tau).to_numpy()]
    pred = predict_b2q(b1, runs_k[runs_k["gid"].isin(live)], groups.loc[live], stream, c_s, unsched,
                       blocked_aware, widen)
    return pred.reindex(live).dropna(), e


def calibrated(raw: pd.DataFrame, groups, e, factors) -> pd.DataFrame:
    out = inf.apply_remaining_factors(raw, groups, e, factors)
    ee = e.loc[out.index].to_numpy()
    return out.assign(p50=np.fmax(out["p50"].to_numpy(), ee), p90=np.fmax(out["p90"].to_numpy(), ee))


# ------------------------------------------------------------------- live ---
# Live shadow (scripts/group_eta_live.py, since 2026-12-02): B2q*-b1 only. Queue mode
# lost on pinball everywhere offline, so unscheduled tasks keep the B2 history quantile.
LIVE_MODE = "b1"
# 2026-12-10: the p90 factor only widens. Fitted f90 was 0.89-0.93 at +15..+60 (calm calibration days vs a
# backlog test week); offline try 11-24..12-05 cov90 0.859/0.840/0.823/0.803 -> 0.895/0.868/0.843/0.812,
# pinball equal or better at every checkpoint (bench variant B2q*f1; 7-day calibration added nothing).
F90_FLOOR = 1.0


def fit_b2q_factors(b1, cal_groups: pd.DataFrame, cal_runs: pd.DataFrame,
                    blocked_aware: bool = False) -> dict[int, pd.DataFrame]:
    """B2q* remaining-time factors per checkpoint, like inflight.fit_b2_factors.
    cal_runs: run-cache rows of the calibration groups' known tasks, with int 'gid'."""
    out = {}
    for c in inf.CHECKPOINTS_MIN:
        cp, ce = b2q_live(b1, cal_runs, cal_groups, None, c * 60.0, LIVE_MODE, blocked_aware)
        f = inf.remaining_factors(cp, cal_groups, ce)
        out[c] = f.assign(f90=f["f90"].clip(lower=F90_FLOOR))
    return out


def predict_b2q_star(b1, factors_c: pd.DataFrame, groups: pd.DataFrame, runs_k: pd.DataFrame,
                     c_s: float, blocked_aware: bool = False) -> pd.DataFrame:
    """Calibrated B2q* spans from t0 (p50/p90, floored at the elapsed time) for the
    groups with a task unresolved at tau = t_pred + c_s. groups: t0, t_pred, repo_family."""
    raw = predict_b2q(b1, runs_k, groups, None, c_s, LIVE_MODE, blocked_aware)
    if raw.empty:
        return raw
    e = groups["t_pred"] + c_s - groups["t0"]
    return calibrated(raw, groups, e, factors_c).dropna()


# ------------------------------------------------------------------- eval ---

def evaluate(data_dir: Path, test_days, excluded, label: str = "ran",
             families: tuple[str, ...] | None = None, wait_cap: bool = True,
             blocked_aware: bool = False, modes: tuple[str, ...] = UNSCHED_MODES,
             variants: bool = False, widen_windows_h: tuple[str, ...] = ()) -> pd.DataFrame:
    """blocked_aware: B2* and B2q* both treat blocked tasks as not running, as live since 2026-12-09
    (needs blocked_from in both caches: task extracts from 2026-12-04, run extracts from 2026-12-09).
    variants (2026-12-10, under-coverage work): also B2q*f1 (f90 floored at 1), B2q*c7 (factors on the
    last 7 training days instead of CAL_DAYS) and B2q*c7f1.
    widen_windows_h (2026-12-15, item 6 c2): per window W, B2q*f1w<W> / B2q*w<W> = pending tasks' wait p90
    widened by QueueWaitWiden(W), factors refitted on widened calibration spans (with / without the f90 floor)."""
    t = time.time()
    tasks = g.load_tasks(data_dir)
    gid_codes = {k: i for i, k in enumerate(tasks["task_group_id"].cat.categories)}
    groups, known = g.build_groups(tasks, tasks["created"].max(), excluded, label)
    del tasks
    use = groups[groups["usable"]]
    if families:
        use = use[use["repo_family"].astype(str).isin(families)]
    # Only the days a test day can touch: its training window (calibration = the last CAL_DAYS of it).
    lo = min(test_days) - dt.timedelta(days=g.TRAIN_DAYS + 1)
    runs = load_runs(data_dir, g._days(lo, max(test_days)))
    if blocked_aware:
        if "blocked_from" not in runs or "blocked_from" not in known:
            raise SystemExit("--blocked-aware needs blocked_from in the task and run caches (re-extract with --force)")
        nb = runs.loc[runs["created"] >= g._ts(min(test_days)), "blocked_from"].notna().sum()
        print(f"[b2q] blocked-aware: {nb:,} run rows with blocked_from in the test window", flush=True)
    if wait_cap:
        runs = cap_waits(runs)
    widens = {}
    if widen_windows_h:
        tw = time.time()
        qr = runs[["task_queue_id", "pending", "started", "resolved", "wait_p90_s"]]
        widens = {spec: QueueWaitWiden(qr, **parse_widen_spec(spec)) for spec in widen_windows_h}
        print(f"[b2q] queue wait widening, windows {widen_windows_h} h ({time.time() - tw:.0f}s)", flush=True)
    runs["gid"] = runs["task_group_id"].astype(str).map(gid_codes).astype("Int64")
    stream = runs.loc[runs["predicted_at"].notna(),
                      ["predicted_at", "task_queue_id", "normalized_name",
                       "wait_p50_s", "wait_p90_s", "run_p50_s", "run_p90_s"]]
    runs = runs[runs["gid"].isin(use.index)]
    runs = runs[runs["created"].to_numpy() <= runs["gid"].map(use["t_pred"]).to_numpy()]  # original graph
    runs["gid"] = runs["gid"].astype(int)
    print(f"[b2q] {len(use):,} usable groups, {len(runs):,} known-task run rows ({time.time() - t:.0f}s)", flush=True)

    rows = []
    for d in test_days:
        if d in excluded:
            continue
        d0 = g._ts(d)
        test = use[(use["t0"] >= d0) & (use["t0"] < d0 + 86400)]
        tr = use[(use["t0"] >= d0 - g.TRAIN_DAYS * 86400) & (use["end"] < d0)]
        if len(test) == 0 or len(tr) < 100:
            continue
        b1 = g.fit_b1(known[known["gid"].isin(tr.index)])
        cal_days = sorted(tr["day"].unique())[-g.CAL_DAYS:]
        cal = tr[tr["day"].isin(cal_days)]
        cal7 = tr[tr["day"].isin(sorted(tr["day"].unique())[-7:])]
        crun7 = runs[runs["gid"].isin(cal7.index)]
        ck = known[known["gid"].isin(cal.index)]
        tk = known[known["gid"].isin(test.index)]
        crun = runs[runs["gid"].isin(cal.index)]
        trun = runs[runs["gid"].isin(test.index)]
        static, _ = g.predict_b1(b1, tk)
        static = static.reindex(test.index)
        f_b2 = inf.fit_b2_factors(b1, cal, ck, blocked_aware)
        for c in inf.CHECKPOINTS_MIN:
            c_s = c * 60.0
            e = test["t_pred"] + c_s - test["t0"]
            live = test.index[(test["end"] > test["t_pred"] + c_s).to_numpy()]
            if len(live) == 0:
                continue
            ests = {"B1c-static": static.loc[live],
                    "B2*": inf.predict_b2_star(b1, f_b2[c], test, tk[tk["gid"].isin(live)], c_s,
                                               blocked_aware).reindex(live)}
            for mode in modes:
                cp, ce = b2q_live(b1, crun, cal, stream, c_s, mode, blocked_aware)
                fq = inf.remaining_factors(cp, cal, ce)
                raw, _ = b2q_live(b1, trun, test, stream, c_s, mode, blocked_aware)
                ests[f"B2q-{mode}"] = raw.reindex(live)
                ests[f"B2q*-{mode}"] = calibrated(raw, test, e, fq).reindex(live)
                # B2q+: raw p50 (factor 1), calibrated p90 only
                ests[f"B2q+-{mode}"] = calibrated(raw, test, e, fq.assign(f50=1.0)).reindex(live)
                if variants:
                    ests[f"B2q*f1-{mode}"] = calibrated(raw, test, e, fq.assign(f90=fq["f90"].clip(lower=1.0))).reindex(live)
                    cp7, ce7 = b2q_live(b1, crun7, cal7, stream, c_s, mode, blocked_aware)
                    fq7 = inf.remaining_factors(cp7, cal7, ce7)
                    ests[f"B2q*c7-{mode}"] = calibrated(raw, test, e, fq7).reindex(live)
                    ests[f"B2q*c7f1-{mode}"] = calibrated(raw, test, e,
                                                          fq7.assign(f90=fq7["f90"].clip(lower=1.0))).reindex(live)
                for h, wd in widens.items():
                    # factors refitted on widened calibration spans, f90 floored at 1 (as live)
                    cpw, cew = b2q_live(b1, crun, cal, stream, c_s, mode, blocked_aware, wd)
                    fqw = inf.remaining_factors(cpw, cal, cew)
                    raww, _ = b2q_live(b1, trun, test, stream, c_s, mode, blocked_aware, wd)
                    ests[f"B2q*f1w{h}-{mode}"] = calibrated(
                        raww, test, e, fqw.assign(f90=fqw["f90"].clip(lower=F90_FLOOR))).reindex(live)
                    ests[f"B2q*w{h}-{mode}"] = calibrated(raww, test, e, fqw).reindex(live)
            base = pd.DataFrame({"day": d, "gid": live, "c_min": c,
                                 "repo_family": test.loc[live, "repo_family"].astype(str).to_numpy(),
                                 "n_known": test.loc[live, "n_known"].to_numpy(),
                                 "span": test.loc[live, "span"].to_numpy(),
                                 "e": e.loc[live].to_numpy()})
            for name, p in ests.items():
                rows.append(base.assign(estimator=name,
                                        p50=np.fmax(p["p50"].to_numpy(), base["e"]),
                                        p90=np.fmax(p["p90"].to_numpy(), base["e"])))
        print(f"[b2q] {d}: test={len(test)} ({time.time() - t:.0f}s)", flush=True)
    return pd.concat(rows, ignore_index=True).dropna(subset=["p50", "p90"])


def write_report(path: Path, P: pd.DataFrame, test_days) -> None:
    T = P[P["repo_family"] == "try"]
    weekly = T.assign(week=pd.to_datetime(T["day"]).dt.to_period("W").astype(str))
    lines = [
        f"# Group ETA queue-aware in-flight re-estimates (B2q) — {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%MZ}",
        "",
        f"Test days {test_days[0]}..{test_days[-1]}. Remaining-time metrics (span - elapsed, floored 60 s),",
        "groups still running at tau = t_pred + c. Estimators: see module doc of scripts/group_eta_queueaware.py.",
        "",
        "## All families, by checkpoint", "", g.md(inf.table(P, ["c_min", "estimator"])), "",
        "## try, by checkpoint", "", g.md(inf.table(T, ["c_min", "estimator"])), "",
        "## try, by week (all checkpoints)", "", g.md(inf.table(weekly, ["week", "estimator"])), "",
        "## by family (all checkpoints)", "", g.md(inf.table(P, ["repo_family", "estimator"])), "",
    ]
    path.write_text("\n".join(lines))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("extract")
    e.add_argument("--from", dest="start", required=True, type=dt.date.fromisoformat)
    e.add_argument("--to", dest="end", required=True, type=dt.date.fromisoformat)
    e.add_argument("--data-dir", required=True, type=Path)
    e.add_argument("--force", action="store_true")
    v = sub.add_parser("eval")
    v.add_argument("--data-dir", required=True, type=Path)
    v.add_argument("--test-days", required=True)
    v.add_argument("--label", choices=g.LABEL_MODES, default="ran")
    v.add_argument("--families", default="", help="comma list; default all")
    v.add_argument("--out-dir", type=Path)
    v.add_argument("--no-wait-cap", action="store_true",
                   help="use stored wait predictions as-is (pre-11-24 rows are uncapped)")
    v.add_argument("--blocked-aware", action="store_true",
                   help="blocked tasks are not running (as live since 2026-12-09); needs blocked_from in both caches")
    v.add_argument("--variants", action="store_true", help="also score B2q*f1 / B2q*c7 / B2q*c7f1")
    v.add_argument("--widen-windows", default="",
                   help="comma list of QueueWaitWiden specs <hours>[:q<pct>][:b][:u], e.g. 2,2:q80:b:u (parse_widen_spec)")
    v.add_argument("--modes", default=",".join(UNSCHED_MODES), help=f"B2q unscheduled modes, from {UNSCHED_MODES}")
    a = ap.parse_args(argv)
    data_dir = a.data_dir.expanduser()
    if a.cmd == "extract":
        extract(data_dir, a.start, a.end, a.force)
        return
    out_dir = (a.out_dir or data_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    days = g.parse_days(a.test_days)
    fams = tuple(x for x in a.families.split(",") if x) or None
    modes = tuple(m for m in a.modes.split(",") if m)
    if not set(modes) <= set(UNSCHED_MODES):
        raise SystemExit(f"--modes: unknown mode in {modes}")
    P = evaluate(data_dir, days, set(g.DEFAULT_EXCLUDED), a.label, fams, not a.no_wait_cap, a.blocked_aware, modes, a.variants,
                 tuple(x for x in a.widen_windows.split(",") if x))
    P.to_parquet(out_dir / "b2q_predictions.parquet", index=False)
    write_report(out_dir / "report-b2q.md", P, days)
    print(f"[b2q] wrote {out_dir / 'report-b2q.md'}")


if __name__ == "__main__":
    main()
