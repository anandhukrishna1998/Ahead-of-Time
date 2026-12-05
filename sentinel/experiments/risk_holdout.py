"""Run five fixed synthetic cohorts on the Sentinel host using its frozen risk models."""
import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from urllib.request import ProxyHandler, build_opener
from zipfile import ZipFile

from sentinel.agent_risk import (FORECAST_FEATURES, HORIZON, TELEMETRY_FEATURES, AgentSession,
                                 Metrics, RiskScore, _examples, _probability)
from sentinel.model import TABLES
from sentinel.replay import add_replay
from sentinel.risk_timestral import RiskTimestral


SEEDS = (1001, 1002, 1003, 1004, 1005)
POLICIES = ("telemetry_timestral", "timestral_ungated", "telemetry_only", "recurrence_v1")


def new_cohort(seed, start, profile):
    tables = {name: [] for name in TABLES}
    add_replay(tables, profile, seed, "holdout", start)
    roster = {r["session_id"]: AgentSession(r) for r in tables["agent_inventory"]}
    for event in tables["agent_events"]:
        if event["source"] == "digital_twin" and event["audit_verified"] is True:
            roster[event["session_id"]].observe(event)
    return tables["agent_inventory"][0]["scenario_id"], list(roster.values())


def evaluate(snapshot, manifest, provider):
    model = snapshot["model"]
    dataset = manifest.pop("dataset_id")
    digest = sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    if dataset != snapshot["dataset_id"] or dataset != digest or model["timestral_used"] is not True:
        raise ValueError("The live model and calibration must use the same verified risk bundle")
    if not snapshot["evaluation"]["forecast_matched"].get("timestral_ungated"):
        raise ValueError("Expected the published corroboration policy")
    names = ("intercept",) + TELEMETRY_FEATURES
    telemetry = [model["telemetry_coefficients"][k] for k in names]
    hybrid = [model["timestral_coefficients"][k] for k in names + FORECAST_FEATURES]
    thresholds = model["alert_thresholds"]
    rates = {row["recent_denial"]: row["probability"] for row in model["cohorts"]}
    base = snapshot["baseline"]
    calibration = manifest.get("replay_calibration", manifest["agentlogs"]["calibration"])
    aggregates = {policy: Metrics() for policy in POLICIES}
    results = {}
    seen_agents = set()
    for offset, seed in enumerate(SEEDS):
        start = datetime(2026, 10, 14, 9, tzinfo=timezone.utc) + timedelta(days=offset)
        scenario, sessions = new_cohort(seed, start, calibration)
        agents = {s.agent_id for s in sessions}
        if len(agents) != 100 or agents.intersection(seen_agents):
            raise ValueError("Expected 100 fresh agents per cohort")
        seen_agents.update(agents)
        forecasts = provider({scenario: sessions})
        metrics = {policy: Metrics() for policy in POLICIES}
        total = missing_history = unknown_target = 0
        for _, obs, target in _examples(scenario, sessions, forecasts):
            total += 1
            if target is None:
                unknown_target += 1
                continue
            if obs.history.covered != HORIZON:
                missing_history += 1
                continue
            # Every eligible replay window on these seeds must have real Timestral output
            # for a four-way paired comparison. Abort if inference is incomplete.
            if obs.forecast is None:
                raise ValueError("Timestral coverage incomplete for an eligible seed window")
            t = _probability(telemetry, obs.telemetry())
            score = RiskScore(_probability(hybrid, obs.with_forecast()), thresholds["telemetry_timestral"],
                              "telemetry_timestral", t, thresholds["telemetry_only"])
            legacy = rates[obs.history.denials > 0]
            predictions = ((score.probability, score.elevated), (score.probability, score.above_threshold),
                           (t, score.telemetry_above_threshold), (legacy, legacy > base))
            for policy, (p, elevated) in zip(POLICIES, predictions):
                for accumulator in (metrics[policy], aggregates[policy]):
                    accumulator.update(p, elevated, target, obs.history.previous_denial)
        results[seed] = {"total_windows": total, "missing_history_windows": missing_history,
                         "unobserved_target_windows": unknown_target,
                         "scored": {k: m.report() for k, m in metrics.items()}}
    return {"dataset_id": dataset, "policies": POLICIES, "thresholds": thresholds,
            "model_sha256": sha256(json.dumps(model, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "seeds": results, "aggregate": {k: m.report() for k, m in aggregates.items()}}


def main():
    opener = build_opener(ProxyHandler({}))
    with opener.open("http://127.0.0.1:8765/api/agent-risk", timeout=10) as response:
        snapshot = json.load(response)
    with ZipFile("/opt/sentinel-live/current/build/sentinel-dataset.zip") as bundle:
        manifest = json.loads(bundle.read("manifest.json"))
    endpoint = json.loads(Path("/opt/sentinel-timestral/endpoint.json").read_text())
    print(json.dumps(evaluate(snapshot, manifest, RiskTimestral(endpoint)), separators=(",", ":")))


if __name__ == "__main__":
    main()
