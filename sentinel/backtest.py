"""Paired chronological backtest: M0 static rules vs M3 Sentinel."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

import numpy as np

from sentinel.agent.workflow import investigate_and_prescribe
from sentinel.config import get_settings
from sentinel.data.scenario import ScenarioSpec, generate_and_ingest
from sentinel.forecasting.adapter import QUANTILES
from sentinel.forecasting.pipeline import run_forecast_cycle
from sentinel.simulator.twin import TwinState, apply_action, score_actions
from sentinel.storage.client import get_client
from sentinel.storage.queries import compute_features_1m


@dataclass
class StrategyMetrics:
    name: str
    warning_lead_minutes: float | None
    false_alarms: int
    detected: bool
    security_impact: float
    tasks_completed: float
    reviews_used: int
    pinball_q50: float | None = None
    notes: str = ""


def pinball_loss(y: np.ndarray, yhat: np.ndarray, q: float) -> float:
    diff = y - yhat
    return float(np.mean(np.maximum(q * diff, (q - 1) * diff)))


def _incident_onset(ch, scenario_id: str) -> datetime:
    df = ch.query_df(
        "SELECT onset_ts FROM sentinel.eval_truth WHERE scenario_id = {s:String} LIMIT 1",
        parameters={"s": scenario_id},
    )
    return df.iloc[0]["onset_ts"].to_pydatetime().replace(tzinfo=None)


def run_m0(scenario_id: str, start: datetime, onset: datetime) -> StrategyMetrics:
    """Static rules: alert when current flagged_sessions exceed threshold."""
    settings = get_settings()
    twin = TwinState(scenario_id=scenario_id)
    false_alarms = 0
    first_warn: datetime | None = None
    detected = False
    # Sample every 10 minutes
    t = start + timedelta(minutes=40)
    while t < onset + timedelta(minutes=20):
        feats = compute_features_1m(scenario_id, t, lookback_minutes=60)
        if feats.empty:
            t += timedelta(minutes=10)
            continue
        latest = feats.sort_values("bucket").groupby("workload_id").tail(1)
        for _, row in latest.iterrows():
            if row["flagged_sessions"] >= settings.flagged_q90_threshold:
                if t < onset and first_warn is None:
                    first_warn = t
                if t >= onset:
                    detected = True
                if row["workload_id"] != "workload_2" and t < onset:
                    false_alarms += 1
                # Reactive: increase audit when firing
                ranked = score_actions("elevated", int(row["flagged_sessions"]), 2, 10)
                best = ranked[0]
                apply_action(twin, best["action"], [row["workload_id"]], best)
        t += timedelta(minutes=10)

    lead = None
    if first_warn is not None:
        # Normalize timezone-naive comparison
        onset_naive = onset.replace(tzinfo=None) if getattr(onset, "tzinfo", None) else onset
        fw = first_warn.replace(tzinfo=None) if getattr(first_warn, "tzinfo", None) else first_warn
        lead = (onset_naive - fw).total_seconds() / 60.0

    return StrategyMetrics(
        name="M0_static_rules",
        warning_lead_minutes=lead,
        false_alarms=false_alarms,
        detected=detected or first_warn is not None,
        security_impact=twin.security_pressure,
        tasks_completed=twin.tasks_completed,
        reviews_used=twin.reviews_used,
        notes="Current-threshold alerts only",
    )


def run_m3(scenario_id: str, start: datetime, onset: datetime) -> StrategyMetrics:
    """Sentinel: Timestral screen + investigate + auto-approve twin action for scoring."""
    twin = TwinState(scenario_id=scenario_id)
    false_alarms = 0
    first_warn: datetime | None = None
    detected = False
    pinballs: list[float] = []

    # Forecast origins before onset
    t = start + timedelta(minutes=60)
    while t <= onset - timedelta(minutes=5):
        cycle = run_forecast_cycle(scenario_id, t, include_persistence=True)
        alerts = cycle["alerts"]
        # Forecast quality vs next 15 minutes actual flagged (workload_2)
        feats = cycle["features"]
        fc = cycle["forecasts"].get("workload_2")
        if fc is not None and not feats.empty:
            future = compute_features_1m(
                scenario_id, t + timedelta(minutes=16), lookback_minutes=20
            )
            fut = future[future["workload_id"] == "workload_2"].sort_values("bucket")
            if not fut.empty and 0.5 in fc.quantiles["flagged_sessions"]:
                y = fut["flagged_sessions"].to_numpy(dtype=float)[: fc.horizon]
                yhat = fc.quantiles["flagged_sessions"][0.5][: len(y)]
                if len(y) and len(yhat):
                    pinballs.append(pinball_loss(y, yhat, 0.5))

        for alert in alerts:
            if first_warn is None:
                first_warn = t
            if alert.workload_id != "workload_2":
                false_alarms += 1
            inv = investigate_and_prescribe(
                scenario_id=scenario_id,
                workload_id=alert.workload_id,
                cutoff=t,
                forecast_id=alert.forecast_id,
                alert_severity=alert.severity,
            )
            prop = inv["proposal"]
            ranked = inv["ranked_options"]
            score = next(
                (r for r in ranked if r["action"] == prop["proposed_action"]),
                ranked[0] if ranked else {
                    "security_impact": 0,
                    "disruption_cost": 0,
                    "review_cost": 0,
                    "action": "continue_monitoring",
                },
            )
            action = prop["proposed_action"]
            if action == "review_required":
                action = "increase_audit"
            apply_action(twin, action, prop.get("affected_scope") or [alert.workload_id], score)
            if t >= onset - timedelta(minutes=30):
                detected = True
        t += timedelta(minutes=15)

    lead = None
    if first_warn is not None:
        onset_naive = onset.replace(tzinfo=None) if getattr(onset, "tzinfo", None) else onset
        fw = first_warn.replace(tzinfo=None) if getattr(first_warn, "tzinfo", None) else first_warn
        lead = (onset_naive - fw).total_seconds() / 60.0

    return StrategyMetrics(
        name="M3_sentinel",
        warning_lead_minutes=lead,
        false_alarms=false_alarms,
        detected=detected or first_warn is not None,
        security_impact=twin.security_pressure,
        tasks_completed=twin.tasks_completed,
        reviews_used=twin.reviews_used,
        pinball_q50=float(np.mean(pinballs)) if pinballs else None,
        notes="Timestral + graph + Mistral/heuristic prescription; twin auto-approved for offline scoring only",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Sentinel M0 vs M3 backtest")
    parser.add_argument("--scenario-id", default="holdout_v1")
    parser.add_argument("--seed", type=int, default=99)
    parser.add_argument("--mock-timestral", action="store_true", default=True)
    args = parser.parse_args()

    # Prefer mock for reproducible offline scoring unless explicitly disabled via env
    import os

    if args.mock_timestral:
        os.environ.setdefault("TIMESTRAL_MOCK", "true")
    # Clear settings cache after env tweak
    get_settings.cache_clear()

    ch = get_client()
    ch.apply_ddl()
    spec = ScenarioSpec(scenario_id=args.scenario_id, seed=args.seed)
    payload = generate_and_ingest(spec, client=ch)
    start = payload["spec"].start_ts
    onset = payload["onset"]

    print(f"Scenario {args.scenario_id} seed={args.seed} events={payload['n_events']}")
    print(f"Incident onset: {onset}")

    m0 = run_m0(args.scenario_id, start, onset)
    m3 = run_m3(args.scenario_id, start, onset)

    table = [asdict(m0), asdict(m3)]
    print(json.dumps(table, indent=2, default=str))
    out_path = "backtest_results.json"
    with open(out_path, "w") as f:
        json.dump(table, f, indent=2, default=str)
    print(f"Wrote {out_path}")


if __name__ == "__main__":
    main()
