from datetime import datetime, timezone
from hashlib import sha256


TABLES = {
    "agent_events": "sentinel",
    "agent_inventory": "sentinel",
    "permissions": "sentinel",
    "workload_metadata": "sentinel",
    "scenario_splits": "sentinel_eval",
    "eval_truth": "sentinel_eval",
}


def identifier(prefix, *parts):
    value = "|".join(str(part) for part in (prefix, *parts))
    return prefix + "_" + sha256(value.encode()).hexdigest()[:32]


def timestamp(value: datetime) -> str:
    # AgentLogs' timezone-naive Parquet timestamps are UTC.
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def event(scenario, session, workload, when, arrival, kind, event_key, *,
          source, tool=None, outcome="unknown", policy="unknown", verified=None,
          resource=None, peer=None):
    synthetic = source == "digital_twin"
    return {
        "event_id": identifier("evt", scenario, session, event_key),
        "scenario_id": scenario, "event_ts": timestamp(when), "ingested_at": timestamp(arrival),
        "agent_id": identifier("agent", session), "session_id": session, "workload_id": workload,
        "event_type": kind, "resource_id": resource, "peer_agent_id": peer,
        "tool_category": tool, "outcome": outcome, "policy_status": policy,
        "audit_verified": verified, "source": source, "is_synthetic": synthetic,
        "arrival_basis": "simulated" if synthetic else "event_time_proxy",
    }
