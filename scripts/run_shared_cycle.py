#!/usr/bin/env python3
"""End-to-end cycle on shared sentinel tables → forecasts + agent_outputs."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

# Prefer mock Timestral unless explicitly disabled
os.environ.setdefault("TIMESTRAL_MOCK", "true")

from sentinel.agent.shared_workflow import investigate_shared
from sentinel.config import get_settings
from sentinel.forecasting.shared_pipeline import run_shared_forecast_cycle
from sentinel.storage.client import get_client, write_json_from_env


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--series", nargs="*", default=["all", "claude-sonnet", "gpt"])
    parser.add_argument("--lookback-hours", type=int, default=168)
    parser.add_argument("--horizon-hours", type=int, default=24)
    args = parser.parse_args()

    get_settings.cache_clear()
    if Path("clickhouse.local.json").exists() is False:
        write_json_from_env()

    ch = get_client(force_new=True)
    print("SELECT 1 =>", ch.command("SELECT 1"))

    cycle = run_shared_forecast_cycle(
        series_ids=tuple(args.series),
        lookback_hours=args.lookback_hours,
        horizon_hours=args.horizon_hours,
        client=ch,
    )
    print(
        json.dumps(
            {
                "origin": str(cycle["origin"]),
                "horizon_hours": cycle["horizon_hours"],
                "forecast_rows_written": cycle["forecast_rows_written"],
                "alerts": cycle["alert_dicts"],
                "snapshots": cycle["snapshots"],
            },
            indent=2,
            default=str,
        )
    )

    if not cycle["alerts"]:
        print("No screen alerts — still wrote forecasts for demo.")
        # Investigate top series anyway for a prescription artifact
        series_id = args.series[0]
        fc = cycle["forecasts"].get(series_id)
        if fc:
            inv = investigate_shared(
                series_id=series_id,
                forecast_id=fc.forecast_id,
                origin=cycle["origin"],
                alert_severity="elevated",
                alert_reason="manual_demo_review",
            )
            print(json.dumps({"investigation": inv["proposal"], "run_id": inv["run_id"]}, indent=2))
        return

    # Prefer 'all' series alerts, then highest value
    alerts = sorted(
        cycle["alerts"],
        key=lambda a: (0 if a.workload_id == "all" else 1, -a.value),
    )
    alert = alerts[0]
    fc = cycle["forecasts"][alert.workload_id]
    inv = investigate_shared(
        series_id=alert.workload_id,
        forecast_id=fc.forecast_id,
        origin=cycle["origin"],
        alert_severity=alert.severity,
        alert_reason=alert.reason,
    )
    print(
        json.dumps(
            {
                "alert": alert.reason,
                "series": alert.workload_id,
                "run_id": inv["run_id"],
                "proposal": inv["proposal"],
                "ranked": inv["ranked_options"],
                "trace_id": inv.get("trace_id"),
            },
            indent=2,
            default=str,
        )
    )

    # Verify shared writes
    n_fc = ch.query("SELECT count() FROM sentinel.forecasts").first_row[0]
    n_out = ch.query("SELECT count() FROM sentinel.agent_outputs").first_row[0]
    print(f"sentinel.forecasts rows={n_fc}")
    print(f"sentinel.agent_outputs rows={n_out}")


if __name__ == "__main__":
    main()
