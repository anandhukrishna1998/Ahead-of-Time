#!/usr/bin/env python3
"""Apply ClickHouse DDL and optionally load the default synthetic scenario."""

from __future__ import annotations

import argparse

from sentinel.config import get_settings
from sentinel.data.scenario import ScenarioSpec, generate_and_ingest
from sentinel.storage.client import get_client


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--load-scenario", action="store_true")
    parser.add_argument("--scenario-id", default=None)
    parser.add_argument("--seed", type=int, default=None)
    args = parser.parse_args()

    settings = get_settings()
    ch = get_client()
    print("Applying DDL…")
    ch.apply_ddl()
    print("OK")

    if args.load_scenario:
        sid = args.scenario_id or settings.default_scenario_id
        seed = args.seed if args.seed is not None else settings.scenario_seed
        payload = generate_and_ingest(ScenarioSpec(scenario_id=sid, seed=seed), client=ch)
        print(
            f"Loaded {sid}: {payload['n_events']} events, "
            f"{payload['n_agents']} agents, onset={payload['onset']}"
        )


if __name__ == "__main__":
    main()
