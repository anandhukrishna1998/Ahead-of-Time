"""Synthetic digital-twin telemetry shaped like coding-agent workloads."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np

from sentinel.storage.client import ClickHouseClient, get_client

TOOL_CATEGORIES = ["shell", "browser", "file", "network", "llm", "db"]
RESOURCES = ["repo_main", "secrets_vault", "ci_runner", "package_index", "cloud_api"]


@dataclass
class ScenarioSpec:
    scenario_id: str = "cascade_v1"
    seed: int = 42
    n_agents: int = 120
    n_workloads: int = 3
    duration_minutes: int = 180
    start_ts: datetime = field(
        default_factory=lambda: datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc)
    )
    # Incident window (eval_truth only)
    incident_onset_offset_min: int = 110
    incident_duration_min: int = 25
    cascade_workload: str = "workload_2"


def _event_row(
    scenario_id: str,
    ts: datetime,
    agent_id: str,
    session_id: str,
    workload_id: str,
    event_type: str,
    tool_category: str,
    outcome: str,
    policy_status: str,
    peer: str = "",
    resource: str = "",
    audit_verified: int = 1,
) -> dict[str, Any]:
    return {
        "event_id": f"evt_{uuid.uuid4().hex[:12]}",
        "scenario_id": scenario_id,
        "event_ts": ts,
        "ingested_at": ts + timedelta(seconds=1),
        "agent_id": agent_id,
        "session_id": session_id,
        "workload_id": workload_id,
        "event_type": event_type,
        "resource_id": resource or RESOURCES[0],
        "peer_agent_id": peer,
        "tool_category": tool_category,
        "outcome": outcome,
        "policy_status": policy_status,
        "audit_verified": audit_verified,
        "source": "synthetic",
        "is_synthetic": 1,
    }


def generate_scenario(spec: ScenarioSpec | None = None) -> dict[str, Any]:
    """Build events, inventory, and held-out truth for one replay scenario."""
    spec = spec or ScenarioSpec()
    rng = np.random.default_rng(spec.seed)

    workloads = [f"workload_{i+1}" for i in range(spec.n_workloads)]
    agents: list[dict[str, str]] = []
    for i in range(spec.n_agents):
        wl = workloads[i % len(workloads)]
        agents.append(
            {
                "agent_id": f"agent_{i:03d}",
                "session_id": f"sess_{i:03d}",
                "workload_id": wl,
                "role": "coder" if i % 5 else "orchestrator",
            }
        )

    inventory = []
    for a in agents:
        inventory.append(
            {
                "scenario_id": spec.scenario_id,
                "agent_id": a["agent_id"],
                "session_id": a["session_id"],
                "workload_id": a["workload_id"],
                "role": a["role"],
                "expected_active": 1,
                "last_heartbeat": spec.start_ts,
                "authorized_resources": list(rng.choice(RESOURCES, size=3, replace=False)),
                "criticality": 3 if a["workload_id"] == spec.cascade_workload else 2,
            }
        )

    events: list[dict[str, Any]] = []
    onset = spec.start_ts + timedelta(minutes=spec.incident_onset_offset_min)
    end = onset + timedelta(minutes=spec.incident_duration_min)

    # Seed a correlated peer graph inside the cascade workload
    cascade_agents = [a for a in agents if a["workload_id"] == spec.cascade_workload]
    hub = cascade_agents[0]["agent_id"] if cascade_agents else agents[0]["agent_id"]

    for minute in range(spec.duration_minutes):
        ts_base = spec.start_ts + timedelta(minutes=minute)
        in_ramp = onset - timedelta(minutes=20) <= ts_base < onset
        in_incident = onset <= ts_base < end
        coverage_drop = in_incident and minute % 3 == 0

        # Per-minute activity
        n_events = int(rng.poisson(18 if not in_incident else 28))
        for _ in range(n_events):
            a = agents[int(rng.integers(0, len(agents)))]
            ts = ts_base + timedelta(seconds=int(rng.integers(0, 59)))
            tool = str(rng.choice(TOOL_CATEGORIES))
            peer = ""
            policy = "allowed"
            outcome = "ok"
            audit = 0 if coverage_drop and a["workload_id"] == spec.cascade_workload else 1

            # Baseline noise denials
            if rng.random() < 0.02:
                policy = "denied"
                outcome = "error"

            # Growing correlated anomalies before / during incident
            if a["workload_id"] == spec.cascade_workload and (in_ramp or in_incident):
                p_deny = 0.18 if in_ramp else 0.45
                if rng.random() < p_deny:
                    policy = "denied"
                    outcome = "error"
                    peer = hub if a["agent_id"] != hub else cascade_agents[1]["agent_id"]
                    tool = "network" if rng.random() < 0.6 else tool

            # Isolated false alarms elsewhere (for specificity)
            if a["workload_id"] != spec.cascade_workload and rng.random() < 0.008:
                policy = "denied"
                outcome = "error"

            events.append(
                _event_row(
                    spec.scenario_id,
                    ts,
                    a["agent_id"],
                    a["session_id"],
                    a["workload_id"],
                    "tool_call",
                    tool,
                    outcome,
                    policy,
                    peer=peer,
                    resource=str(rng.choice(RESOURCES)),
                    audit_verified=audit,
                )
            )

            # Heartbeat / session inventory ping
            if rng.random() < 0.35 and not (coverage_drop and a["workload_id"] == spec.cascade_workload):
                events.append(
                    _event_row(
                        spec.scenario_id,
                        ts + timedelta(milliseconds=200),
                        a["agent_id"],
                        a["session_id"],
                        a["workload_id"],
                        "heartbeat",
                        "llm",
                        "ok",
                        "allowed",
                        audit_verified=1,
                    )
                )

    truth = [
        {
            "scenario_id": spec.scenario_id,
            "incident_id": f"inc_{spec.scenario_id}",
            "onset_ts": onset,
            "end_ts": end,
            "label": "correlated_policy_cascade",
            "severity": 4,
            "notes": "Synthetic cross-agent denial cascade with coverage gaps",
        }
    ]

    return {
        "spec": spec,
        "inventory": inventory,
        "events": events,
        "truth": truth,
        "onset": onset,
        "end": end,
    }


EVENT_COLUMNS = [
    "event_id",
    "scenario_id",
    "event_ts",
    "ingested_at",
    "agent_id",
    "session_id",
    "workload_id",
    "event_type",
    "resource_id",
    "peer_agent_id",
    "tool_category",
    "outcome",
    "policy_status",
    "audit_verified",
    "source",
    "is_synthetic",
]

INVENTORY_COLUMNS = [
    "scenario_id",
    "agent_id",
    "session_id",
    "workload_id",
    "role",
    "expected_active",
    "last_heartbeat",
    "authorized_resources",
    "criticality",
]

TRUTH_COLUMNS = [
    "scenario_id",
    "incident_id",
    "onset_ts",
    "end_ts",
    "label",
    "severity",
    "notes",
]


def generate_and_ingest(
    spec: ScenarioSpec | None = None,
    client: ClickHouseClient | None = None,
    replace: bool = True,
) -> dict[str, Any]:
    """Generate a scenario and write it to ClickHouse."""
    ch = client or get_client()
    payload = generate_scenario(spec)
    scenario_id = payload["spec"].scenario_id

    if replace:
        for table in (
            "agent_events",
            "agent_inventory",
            "features_1m",
            "graph_features",
            "forecasts",
            "proposals",
            "approvals",
            "results",
            "eval_truth",
        ):
            try:
                ch.command(
                    f"ALTER TABLE {table} DELETE WHERE scenario_id = {{sid:String}}",
                    parameters={"sid": scenario_id},
                )
            except Exception:
                # Table may not exist yet on first boot; DDL applies separately.
                pass

    ch.insert_dicts("agent_inventory", payload["inventory"], INVENTORY_COLUMNS)
    # Batch events
    batch = 5_000
    events = payload["events"]
    for i in range(0, len(events), batch):
        ch.insert_dicts("agent_events", events[i : i + batch], EVENT_COLUMNS)
    ch.insert_dicts("eval_truth", payload["truth"], TRUTH_COLUMNS)

    payload["n_events"] = len(events)
    payload["n_agents"] = len(payload["inventory"])
    return payload
