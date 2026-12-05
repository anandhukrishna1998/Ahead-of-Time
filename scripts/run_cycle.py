#!/usr/bin/env python3
"""Run one forecast → investigate cycle against the loaded scenario."""

from __future__ import annotations

import argparse
import json
from datetime import timedelta

from sentinel.agent.workflow import investigate_and_prescribe
from sentinel.config import get_settings
from sentinel.data.scenario import ScenarioSpec, generate_and_ingest
from sentinel.forecasting.pipeline import run_forecast_cycle
from sentinel.storage.client import get_client


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario-id", default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()

    settings = get_settings()
    scenario_id = args.scenario_id or settings.default_scenario_id
    seed = args.seed if args.seed is not None else settings.scenario_seed

    ch = get_client(force_new=True)
    ch.apply_ddl()
    if args.reload:
        payload = generate_and_ingest(ScenarioSpec(scenario_id=scenario_id, seed=seed), client=ch)
    else:
        payload = generate_and_ingest(ScenarioSpec(scenario_id=scenario_id, seed=seed), client=ch)

    cutoff = payload["onset"] - timedelta(minutes=15)
    print(f"cutoff={cutoff} onset={payload['onset']}")
    cycle = run_forecast_cycle(scenario_id, cutoff, include_persistence=True, client=ch)
    print("alerts:", json.dumps(cycle["alert_dicts"], indent=2, default=str))
    if not cycle["alerts"]:
        print("No screen alerts — try a later cutoff.")
        return
    # Prefer cascade workload / denial-rate signals over coverage-only noise
    ranked_alerts = sorted(
        cycle["alerts"],
        key=lambda a: (
            0 if a.workload_id == "workload_2" else 1,
            0 if "flagged" in a.reason or "alert_rate" in a.reason else 1,
            -a.value if a.target != "audit_coverage" else a.value,
        ),
    )
    alert = ranked_alerts[0]
    inv = investigate_and_prescribe(
        scenario_id=scenario_id,
        workload_id=alert.workload_id,
        cutoff=cutoff,
        forecast_id=alert.forecast_id,
        alert_severity=alert.severity,
    )
    print(json.dumps({"proposal": inv["proposal"], "ranked": inv["ranked_options"]}, indent=2))


if __name__ == "__main__":
    main()
