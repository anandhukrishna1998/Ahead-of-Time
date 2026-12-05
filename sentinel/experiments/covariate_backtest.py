"""Covariate backtest for Timestral-28M on both data sources.

    python -m sentinel.experiments.covariate_backtest twin       # Faraz's per-minute digital twin
    python -m sentinel.experiments.covariate_backtest agentlogs  # real AgentLogs, hourly
    python -m sentinel.experiments.covariate_backtest targets    # which AgentLogs signal is forecastable
    python -m sentinel.experiments.covariate_backtest series     # sessions, scored per series (Surge)
    python -m sentinel.experiments.covariate_backtest series48   # the same with a 48 h horizon

Twin: every minute from 09:30 to 11:50 on the development day (choose covariates) and the holdout day
(report). Features are rebuilt at each cutoff with sentinel/sql/features_1m.sql, so only data ingested
before the cutoff is used. Labels (sentinel_eval) are read only to score, never as model input.
AgentLogs: rolling origins every 6 h through the September 2026 holdout, 24 h horizon.
Each covariate set is compared with Timestral alone and with naive baselines.
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import torch

from ..local_timestral import model
from ..orchestrator.config import ROOT, clickhouse
from ..storage import features

OUT = ROOT / "data" / "experiments"
DATASET = "318680a6f4f91ddc51f71179e297a766464f9902bf85e168b4d613e18598b35f"
SCENARIOS = {"development": ("scenario_ef3dfe73cf878b0fc5ecd9700d7fd98c", 12),
             "holdout": ("scenario_c4945cac996f2b02a7784d37c855227c", 13)}
LOOKBACK = 120
QS = (0.1, 0.5, 0.9)


# ----------------------------------------------------------------------------- Timestral wrapper

def forecast(target, horizon, past=None, known=None, chunk=64):
    """target (B,T) or (B,V,T); past (B,C,T); known (B,C,T+H) -> (B,[V,]H,3) q10/q50/q90."""
    m, out = model(), []
    for s in range(0, len(target), chunk):
        sl = slice(s, s + chunk)
        with torch.inference_mode():
            f = m.forecast(np.asarray(target[sl], np.float32), prediction_length=horizon,
                           past_covariates=None if past is None else np.asarray(past[sl], np.float32),
                           known_covariates=None if known is None else np.asarray(known[sl], np.float32))
            out.append(torch.stack([f.quantile(q) for q in QS], -1).cpu().numpy())
    q = np.concatenate(out)
    return q[:, 0] if np.asarray(target).ndim == 2 else q


def pinball(actual, q):
    """Mean quantile loss over q10/q50/q90, ignoring missing actuals."""
    a = actual[..., None]
    diff = a - q
    loss = np.maximum(np.array(QS) * diff, (np.array(QS) - 1) * diff)
    return np.nanmean(loss)


def summary(actual, q):
    ok = ~np.isnan(actual)
    a, q = actual[ok], q[ok]
    return {"wql": round(float(pinball(a, q)) / max(float(np.mean(np.abs(a))), 1e-9), 4),
            "mae_q50": round(float(np.mean(np.abs(a - q[:, 1]))), 4),
            "coverage_80": round(float(np.mean((a >= q[:, 0]) & (a <= q[:, 2]))), 3)}


# ----------------------------------------------------------------------------- Case 1: digital twin

TWIN_TARGETS = {"flagged_sessions": 30, "policy_alert_rate": 15, "audit_coverage": 15}
RULES = {"flagged_sessions": ("q90", ">=", 2.0), "policy_alert_rate": ("q90", ">=", 5.0),
         "audit_coverage": ("q10", "<", 0.95)}
ACTIVITY = ["tool_calls", "observed_events", "observed_errors"]
SECURITY = ["peer_denials", "denied_resources", "flagged_other_workloads"]


def twin_sets(target):
    others = [t for t in TWIN_TARGETS if t != target]
    return {"none": [], "activity": ACTIVITY, "cross_target": others, "security": SECURITY,
            "all": ACTIVITY + others + SECURITY + ["verified_sessions"]}


def twin_frames(db, name):
    """One cutoff-safe feature frame per cutoff, cached as parquet."""
    path = OUT / f"twin_{name}.parquet"
    if path.exists():
        return pd.read_parquet(path)
    scenario, day = SCENARIOS[name]
    start = datetime(2026, 10, day, 9, 0, tzinfo=timezone.utc)
    events = db.query_df(
        "SELECT event_ts, ingested_at, workload_id, peer_agent_id != '' AS peer, resource_id "
        "FROM sentinel.agent_events FINAL WHERE dataset_id = {d:String} AND scenario_id = {s:String} "
        "AND policy_status = 'denied'", parameters={"d": DATASET, "s": scenario})
    for col in ("event_ts", "ingested_at"):
        events[col] = pd.to_datetime(events[col], utc=True)
    events["bucket"] = events.event_ts.dt.floor("min")
    frames = []
    for minute in range(30, 171):
        cutoff = start + timedelta(minutes=minute)
        lookback = min(LOOKBACK, minute)
        f = pd.DataFrame(features(db, DATASET, scenario, cutoff, lookback).named_results())
        f["bucket"] = pd.to_datetime(f.bucket, utc=True)
        seen = events[(events.event_ts < cutoff) & (events.ingested_at <= cutoff)]
        extra = seen.groupby(["bucket", "workload_id"]).agg(peer_denials=("peer", "sum"),
                                                             denied_resources=("resource_id", "nunique"))
        f = f.merge(extra.reset_index(), on=["bucket", "workload_id"], how="left")
        f[["peer_denials", "denied_resources"]] = f[["peer_denials", "denied_resources"]].fillna(0)
        total = f.groupby("bucket").flagged_sessions.transform("sum")
        f["flagged_other_workloads"] = total - f.flagged_sessions.fillna(0)
        f["cutoff"] = cutoff
        frames.append(f)
        print(f"\r  {name}: cutoff {cutoff:%H:%M}", end="", flush=True)
    print()
    df = pd.concat(frames, ignore_index=True)
    OUT.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path)
    return df


def to_grid(df, cutoff, columns):
    """(workloads, columns, LOOKBACK) array, NaN-padded on the left for short histories."""
    f = df[df.cutoff == cutoff]
    workloads = sorted(f.workload_id.unique())
    grid = np.full((len(workloads), len(columns), LOOKBACK), np.nan, np.float32)
    idx = ((f.bucket - cutoff) / pd.Timedelta(minutes=1)).astype(int) + LOOKBACK
    for w_i, w in enumerate(workloads):
        rows = f[f.workload_id == w]
        pos = idx[rows.index]
        for c_i, c in enumerate(columns):
            grid[w_i, c_i, pos.values] = rows[c].astype(float).values
    return workloads, grid


def twin_truth(db, name):
    scenario, day = SCENARIOS[name]
    final = pd.DataFrame(features(db, DATASET, scenario, datetime(2026, 10, day, 12, 0, tzinfo=timezone.utc),
                                  180).named_results())
    final["bucket"] = pd.to_datetime(final.bucket, utc=True)
    labels = db.query_df("SELECT kind, workload_id, starts_at, ends_at FROM sentinel_eval.eval_truth FINAL "
                         "WHERE scenario_id = {s:String} ORDER BY starts_at", parameters={"s": scenario})
    for col in ("starts_at", "ends_at"):
        labels[col] = pd.to_datetime(labels[col], utc=True)
    return final.set_index(["workload_id", "bucket"]), labels


def crosses(values, target):
    q, op, thr = RULES[target]
    v = values[..., {"q10": 0, "q50": 1, "q90": 2}[q]] if values.ndim > 1 and values.shape[-1] == 3 else values
    return (np.nanmax(v, -1) >= thr) if op == ">=" else (np.nanmin(v, -1) < thr)


def run_twin(name, db):
    df = twin_frames(db, name)
    truth, labels = twin_truth(db, name)
    cutoffs = sorted(df.cutoff.unique())
    results, alarms = [], {}
    for target, horizon in TWIN_TARGETS.items():
        # Ground truth for every (cutoff, workload, step); NaN past 12:00 or when unobserved.
        workloads = sorted(df.workload_id.unique())
        actual = np.full((len(cutoffs), len(workloads), horizon), np.nan)
        for c_i, c in enumerate(cutoffs):
            for w_i, w in enumerate(workloads):
                for h in range(horizon):
                    key = (w, c + pd.Timedelta(minutes=h))
                    if key in truth.index:
                        actual[c_i, w_i, h] = truth.at[key, target]
        variants = {f"timestral+{k}": v for k, v in twin_sets(target).items()}
        variants["timestral_joint_targets"] = "joint"
        for variant, cov in variants.items():
            tgt, past = [], []
            for c in cutoffs:
                cols = list(TWIN_TARGETS) if cov == "joint" else [target] + cov
                _, g = to_grid(df, c, cols)
                if cov == "joint":
                    tgt.append(g)
                else:
                    tgt.append(g[:, 0]); past.append(g[:, 1:] if cov else None)
            tgt = np.concatenate(tgt)
            past = np.concatenate(past) if past and past[0] is not None else None
            q = forecast(tgt, horizon, past=past)
            if cov == "joint":
                q = q[:, list(TWIN_TARGETS).index(target)]
            q = q.reshape(len(cutoffs), len(workloads), horizon, 3)
            results.append(score_twin(name, target, variant, actual, q))
            alarms[(target, variant)] = crosses(q, target)
        # Baselines: last observed value carried forward, and zero / full coverage.
        last = np.stack([to_grid(df, c, [target])[1][:, 0] for c in cutoffs])
        last = pd.DataFrame(last.reshape(-1, LOOKBACK)).ffill(axis=1).values[:, -1].reshape(len(cutoffs), len(workloads))
        persist = np.repeat(last[..., None, None], horizon, 2).repeat(3, 3)
        results.append(score_twin(name, target, "baseline_persistence", actual, persist))
        alarms[(target, "baseline_persistence")] = crosses(persist, target)
        quiet = np.full_like(persist, 1.0 if target == "audit_coverage" else 0.0)
        results.append(score_twin(name, target, "baseline_quiet", actual, quiet))
        alarms[(target, "baseline_quiet")] = crosses(quiet, target)
        events = crosses(actual, target)
        for r in results:
            if r["target"] == target:
                r.update(alarm_metrics(alarms[(target, r["variant"])], events))
                r.update(incident_metrics(alarms[(target, r["variant"])], cutoffs, workloads, labels, target))
    return results


def score_twin(name, target, variant, actual, q):
    return {"case": "twin", "split": name, "target": target, "variant": variant, **summary(actual, q)}


def alarm_metrics(alarm, event):
    tp = int((alarm & event).sum()); fp = int((alarm & ~event).sum()); fn = int((~alarm & event).sum())
    return {"alarms": int(alarm.sum()), "precision": round(tp / max(tp + fp, 1), 3),
            "recall": round(tp / max(tp + fn, 1), 3)}


def incident_metrics(alarm, cutoffs, workloads, labels, target):
    """Per labelled incident relevant to this target: minutes between the first alarm and onset."""
    kinds = {"flagged_sessions": ("correlated_policy_alerts", "isolated_policy_alert"),
             "policy_alert_rate": ("correlated_policy_alerts", "isolated_policy_alert"),
             "audit_coverage": ("monitoring_interruption",)}[target]
    out = {}
    for _, inc in labels.iterrows():
        if inc.kind not in kinds:
            continue
        w_i = workloads.index(inc.workload_id)
        window = [i for i, c in enumerate(cutoffs) if inc.starts_at - pd.Timedelta(minutes=30) <= c < inc.ends_at]
        first = next((cutoffs[i] for i in window if alarm[i, w_i]), None)
        out[inc.kind] = None if first is None else int((first - inc.starts_at) / pd.Timedelta(minutes=1))
    benign = labels[labels.kind == "benign_spike"]
    if len(benign):
        b = benign.iloc[0]
        w_i = workloads.index(b.workload_id)
        out["benign_spike_false_alarms"] = int(sum(alarm[i, w_i] for i, c in enumerate(cutoffs)
                                                   if b.starts_at - pd.Timedelta(minutes=15) <= c <= b.ends_at))
    return {"first_alarm_vs_onset_min": out}


# ----------------------------------------------------------------------------- Case 2: AgentLogs (real)

AGENT_TARGETS = ["incidents", "failure_rate"]
AGENT_PAST = {"volume": ["sessions", "tool_calls"],
              "risk": ["risky_tool_calls", "rate_limited", "quota_exhausted", "timed_out"],
              "cost": ["premium_requests", "avg_duration_s"]}
AGENT_KNOWN = ["hour_of_day", "day_of_week", "is_weekend"]
CONTEXT_H, HORIZON_H, STRIDE_H = 24 * 21, 24, 6


def run_agentlogs(db):
    df = db.query_df("SELECT * FROM agentlogs.forecast_input ORDER BY series_id, ts")
    df["ts"] = pd.to_datetime(df.ts, utc=True)
    hold = df[df.split == "holdout"].ts
    origins = pd.date_range(hold.min(), hold.max() - pd.Timedelta(hours=HORIZON_H), freq=f"{STRIDE_H}h")
    series = sorted(df.series_id.unique())
    wide = {s: df[df.series_id == s].set_index("ts").asfreq("h") for s in series}
    sets = {"none": ([], False), "volume": (AGENT_PAST["volume"], False), "risk": (AGENT_PAST["risk"], False),
            "calendar_known": ([], True), "volume+calendar": (AGENT_PAST["volume"], True),
            "all": (sum(AGENT_PAST.values(), []), True)}
    results = []
    for target in AGENT_TARGETS:
        rows = [(s, o) for s in series for o in origins]
        ctx = lambda s, o, c: wide[s][c].loc[o - pd.Timedelta(hours=CONTEXT_H): o - pd.Timedelta(hours=1)].values
        fut = lambda s, o, c: wide[s][c].loc[o: o + pd.Timedelta(hours=HORIZON_H - 1)].values
        actual = np.stack([fut(s, o, target) for s, o in rows]).astype(float)
        target_ctx = np.stack([ctx(s, o, target) for s, o in rows]).astype(float)
        for name, (past_cols, use_known) in sets.items():
            past = (np.stack([np.stack([ctx(s, o, c) for c in past_cols]) for s, o in rows]).astype(float)
                    if past_cols else None)
            known = (np.stack([np.stack([np.concatenate([ctx(s, o, c), fut(s, o, c)]) for c in AGENT_KNOWN])
                               for s, o in rows]).astype(float) if use_known else None)
            q = forecast(target_ctx, HORIZON_H, past=past, known=known, chunk=16)
            results.append({"case": "agentlogs", "target": target, "variant": f"timestral+{name}",
                            **summary(actual, q)})
        seasonal = np.repeat(target_ctx[:, -24:][..., None], 3, -1)
        results.append({"case": "agentlogs", "target": target, "variant": "baseline_seasonal_naive_24h",
                        **summary(actual, seasonal)})
        mean = np.repeat(np.nanmean(target_ctx[:, -24 * 7:], 1)[:, None, None], HORIZON_H, 1).repeat(3, -1)
        results.append({"case": "agentlogs", "target": target, "variant": "baseline_weekly_mean",
                        **summary(actual, mean)})
    meta = {"series": series, "origins": len(origins), "context_h": CONTEXT_H, "horizon_h": HORIZON_H}
    return results, meta


def main():
    which = sys.argv[1] if len(sys.argv) > 1 else "twin"
    db = clickhouse()
    OUT.mkdir(parents=True, exist_ok=True)
    if which == "twin":
        results = run_twin("development", db) + run_twin("holdout", db)
        meta = {"cutoffs_per_day": 141, "lookback": LOOKBACK, "horizons": TWIN_TARGETS, "rules": RULES}
    elif which == "targets":
        results, meta = run_target_sweep(db)
    elif which == "series":
        results, meta = run_series(db)
    elif which == "series48":
        results, meta = run_series(db, horizon=48)
    else:
        results, meta = run_agentlogs(db)
    (OUT / f"covariates_{which}.json").write_text(json.dumps({"meta": meta, "results": results}, indent=1,
                                                             default=str))
    print(pd.DataFrame(results).drop(columns=["case"], errors="ignore").to_string(index=False))



# ----------------------------------------------------------------------------- Which AgentLogs signal is forecastable?

SWEEP_TARGETS = ["sessions", "tool_calls", "premium_requests", "avg_duration_s", "incidents", "failed",
                 "agent_error", "timed_out", "rate_limited", "quota_exhausted", "risky_tool_calls", "failure_rate"]


def run_target_sweep(db):
    """Every AgentLogs signal as a target: error vs baselines, and hour-level spike warnings ahead of time.
    Spike = value above the series' 95th percentile on the training split (threshold fixed before holdout)."""
    df = db.query_df("SELECT * FROM agentlogs.forecast_input ORDER BY series_id, ts")
    df["ts"] = pd.to_datetime(df.ts, utc=True)
    hold = df[df.split == "holdout"].ts
    origins = pd.date_range(hold.min(), hold.max() - pd.Timedelta(hours=HORIZON_H), freq=f"{STRIDE_H}h")
    series = sorted(df.series_id.unique())
    wide = {s: df[df.series_id == s].set_index("ts").asfreq("h") for s in series}
    rows = [(s, o) for s in series for o in origins]
    ctx = lambda s, o, c, n=CONTEXT_H: wide[s][c].loc[o - pd.Timedelta(hours=n): o - pd.Timedelta(hours=1)].values
    fut = lambda s, o, c: wide[s][c].loc[o: o + pd.Timedelta(hours=HORIZON_H - 1)].values
    results = []
    for target in SWEEP_TARGETS:
        actual = np.stack([fut(s, o, target) for s, o in rows]).astype(float)
        hist = np.stack([ctx(s, o, target) for s, o in rows]).astype(float)
        q = forecast(hist, HORIZON_H, chunk=16)
        variants = {"timestral": q,
                    "seasonal_naive_24h": np.repeat(hist[:, -24:, None], 3, -1),
                    "same_hour_last_week": np.repeat(hist[:, -168:-144, None], 3, -1),
                    "last_week_mean": np.repeat(np.nanmean(hist[:, -168:], 1)[:, None, None], HORIZON_H, 1).repeat(3, -1)}
        scores = {k: summary(actual, v) for k, v in variants.items()}
        best_base = min((k for k in variants if k != "timestral"), key=lambda k: scores[k]["wql"])
        thr = np.array([np.nanpercentile(df[(df.series_id == s) & (df.split == "train")][target], 95) for s, _ in rows])
        spike = actual > thr[:, None]
        res = {"target": target, "mean": round(float(np.nanmean(actual)), 3),
               "timestral_wql": scores["timestral"]["wql"], "best_baseline": best_base,
               "baseline_wql": scores[best_base]["wql"],
               "skill_vs_baseline": round(1 - scores["timestral"]["wql"] / max(scores[best_base]["wql"], 1e-9), 3),
               "mae_q50_pct_of_mean": round(100 * scores["timestral"]["mae_q50"] / max(float(np.nanmean(np.abs(actual))), 1e-9), 1),
               "coverage_80": scores["timestral"]["coverage_80"], "spike_hours": int(spike.sum())}
        for name, alarm in (("timestral_q90", q[..., 2] > thr[:, None]),
                            ("baseline", variants[best_base][..., 1] > thr[:, None])):
            for lead, sl in (("1-6h", slice(0, 6)), ("7-24h", slice(6, 24))):
                a, e = alarm[:, sl], spike[:, sl]
                tp = int((a & e).sum())
                res[f"{name}_{lead}_precision"] = round(tp / max(int(a.sum()), 1), 2)
                res[f"{name}_{lead}_recall"] = round(tp / max(int(e.sum()), 1), 2)
        results.append(res)
        print(f"  {target}: skill {res['skill_vs_baseline']}", flush=True)
    return results, {"series": series, "origins": len(origins), "horizon_h": HORIZON_H, "spike": "train p95"}


# ----------------------------------------------------------------------------- Sessions, per series (Surge)

def run_series(db, target="sessions", horizon=HORIZON_H):
    """The Surge target scored separately for each series: error vs the best naive baseline, and how well
    q90 (surge possible) and q50 (surge expected) warn of hours above the train p95 threshold."""
    df = db.query_df("SELECT * FROM agentlogs.forecast_input ORDER BY series_id, ts")
    df["ts"] = pd.to_datetime(df.ts, utc=True)
    hold = df[df.split == "holdout"].ts
    origins = pd.date_range(hold.min(), hold.max() - pd.Timedelta(hours=horizon), freq=f"{STRIDE_H}h")
    leads = [("1-6h", slice(0, 6)), ("7-24h", slice(6, 24))] + ([("25-48h", slice(24, 48))] if horizon > 24 else [])
    results = []
    for s in sorted(df.series_id.unique()):
        w = df[df.series_id == s].set_index("ts").asfreq("h")[target]
        hist = np.stack([w.loc[o - pd.Timedelta(hours=CONTEXT_H): o - pd.Timedelta(hours=1)].values
                         for o in origins]).astype(float)
        actual = np.stack([w.loc[o: o + pd.Timedelta(hours=horizon - 1)].values for o in origins]).astype(float)
        q = forecast(hist, horizon, chunk=16)
        base = {"seasonal_naive_24h": np.repeat(hist[:, -24:, None], 3, -1),
                "same_hour_last_week": np.repeat(hist[:, -168:-144, None], 3, -1),
                "last_week_mean": np.repeat(np.nanmean(hist[:, -168:], 1)[:, None, None], horizon, 1).repeat(3, -1)}
        if horizon > 24:  # a daily pattern repeats to fill the horizon
            base = {k: np.concatenate([v] * (horizon // 24), 1)[:, :horizon] if v.shape[1] == 24 else v
                    for k, v in base.items()}
        scores = {k: summary(actual, v) for k, v in base.items()}
        best = min(scores, key=lambda k: scores[k]["wql"])
        tq = summary(actual, q)
        thr = float(np.nanpercentile(df[(df.series_id == s) & (df.split == "train")][target], 95))
        spike = actual > thr
        res = {"series": s, "mean_per_h": round(float(np.nanmean(actual)), 1), "threshold": round(thr, 1),
               "spike_hours": int(spike.sum()), "timestral_wql": tq["wql"], "best_baseline": best,
               "baseline_wql": scores[best]["wql"], "skill_vs_baseline": round(1 - tq["wql"] / max(scores[best]["wql"], 1e-9), 3),
               "mae_q50_pct_of_mean": round(100 * tq["mae_q50"] / max(float(np.nanmean(actual)), 1e-9), 1),
               "coverage_80": tq["coverage_80"]}
        for name, alarm in (("q90", q[..., 2] > thr), ("q50", q[..., 1] > thr), ("baseline", base[best][..., 1] > thr)):
            for lead, sl in leads:
                a, e = alarm[:, sl], spike[:, sl]
                tp = int((a & e).sum())
                res[f"{name}_{lead}_precision"] = round(tp / max(int(a.sum()), 1), 2)
                res[f"{name}_{lead}_recall"] = round(tp / max(int(e.sum()), 1), 2)
        for lead, sl in leads:  # forecast error by lead time
            ok = ~np.isnan(actual[:, sl])
            res[f"mae_q50_{lead}_pct"] = round(100 * float(np.mean(np.abs(actual[:, sl][ok] - q[:, sl, 1][ok])))
                                              / max(float(np.nanmean(actual)), 1e-9), 1)
            res[f"coverage_80_{lead}"] = round(float(np.mean((actual[:, sl][ok] >= q[:, sl, 0][ok]) & (actual[:, sl][ok] <= q[:, sl, 2][ok]))), 3)
        results.append(res)
        print(f"  {s}: skill {res['skill_vs_baseline']}", flush=True)
    return results, {"target": target, "origins": len(origins), "horizon_h": horizon, "context_h": CONTEXT_H,
                     "stride_h": STRIDE_H, "spike": "train p95"}


if __name__ == "__main__":
    main()
