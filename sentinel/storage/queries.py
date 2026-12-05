"""Allowlisted, parameterized ClickHouse queries (no free-form agent SQL)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pandas as pd

from sentinel.storage.client import ClickHouseClient, get_client

FEATURES_SQL = """
SELECT
    toStartOfMinute(event_ts) AS bucket,
    workload_id,
    uniqExact(agent_id) AS observed_agents,
    count() AS events,
    countIf(event_type = 'tool_call') AS tool_calls,
    countIf(policy_status = 'denied') AS denied_calls,
    uniqExactIf(session_id, policy_status = 'denied') AS flagged_sessions,
    countIf(outcome = 'error') AS errors,
    countIf(event_type = 'heartbeat') AS heartbeats,
    countIf(audit_verified = 1) AS verified_events
FROM sentinel.agent_events
WHERE scenario_id = {scenario:String}
  AND event_ts >= {start:DateTime64(3)}
  AND event_ts < {cutoff:DateTime64(3)}
  AND ingested_at <= {cutoff:DateTime64(3)}
GROUP BY bucket, workload_id
ORDER BY bucket, workload_id
"""

EVIDENCE_SQL = """
SELECT
    event_id,
    event_ts,
    agent_id,
    session_id,
    workload_id,
    event_type,
    tool_category,
    outcome,
    policy_status,
    peer_agent_id,
    resource_id
FROM sentinel.agent_events
WHERE scenario_id = {scenario:String}
  AND workload_id = {workload:String}
  AND event_ts >= {start:DateTime64(3)}
  AND event_ts < {cutoff:DateTime64(3)}
  AND ingested_at <= {cutoff:DateTime64(3)}
  AND (policy_status = 'denied' OR outcome = 'error')
ORDER BY event_ts DESC
LIMIT {limit:UInt32}
"""

GRAPH_EDGE_SQL = """
SELECT
    agent_id,
    peer_agent_id,
    count() AS edge_weight,
    countIf(policy_status = 'denied') AS denied_weight
FROM sentinel.agent_events
WHERE scenario_id = {scenario:String}
  AND workload_id = {workload:String}
  AND event_ts >= {start:DateTime64(3)}
  AND event_ts < {cutoff:DateTime64(3)}
  AND ingested_at <= {cutoff:DateTime64(3)}
  AND peer_agent_id != ''
GROUP BY agent_id, peer_agent_id
"""

INVENTORY_SQL = """
SELECT
    workload_id,
    count() AS expected_sessions,
    countIf(expected_active = 1) AS active_expected,
    groupArray(authorized_resources) AS auth_lists,
    max(criticality) AS max_criticality
FROM sentinel.agent_inventory
WHERE scenario_id = {scenario:String}
GROUP BY workload_id
"""

FORECAST_SQL = """
SELECT
    forecast_id,
    origin,
    workload_id,
    target,
    horizon_minutes,
    step,
    quantile,
    prediction,
    model_id,
    latency_ms
FROM sentinel.forecasts
WHERE scenario_id = {scenario:String}
  AND forecast_id = {forecast_id:String}
ORDER BY target, step, quantile
"""

LATEST_FORECAST_META_SQL = """
SELECT
    forecast_id,
    max(origin) AS origin,
    workload_id,
    any(model_id) AS model_id
FROM sentinel.forecasts
WHERE scenario_id = {scenario:String}
  AND workload_id = {workload:String}
  AND origin <= {cutoff:DateTime64(3)}
GROUP BY forecast_id, workload_id
ORDER BY origin DESC
LIMIT 1
"""


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_features_1m(
    scenario_id: str,
    cutoff: datetime,
    lookback_minutes: int = 180,
    client: ClickHouseClient | None = None,
) -> pd.DataFrame:
    """Aggregate completed one-minute buckets strictly before cutoff."""
    ch = client or get_client()
    cutoff = _utc(cutoff)
    start = cutoff - timedelta(minutes=lookback_minutes)
    df = ch.query_df(
        FEATURES_SQL,
        parameters={"scenario": scenario_id, "start": start, "cutoff": cutoff},
    )
    if df.empty:
        return df

    inv = ch.query_df(INVENTORY_SQL, parameters={"scenario": scenario_id})
    expected = {
        row["workload_id"]: int(row["expected_sessions"])
        for _, row in inv.iterrows()
    } if not inv.empty else {}

    rows: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)
    for _, r in df.iterrows():
        tool_calls = int(r["tool_calls"])
        denied = int(r["denied_calls"])
        events = int(r["events"])
        expected_sessions = expected.get(r["workload_id"], max(int(r["observed_agents"]), 1))
        verified_events = int(r.get("verified_events", events))
        # Share of events that passed audit verification in this minute
        coverage = (verified_events / events) if events else 1.0
        alert_rate = (denied / tool_calls * 100.0) if tool_calls else 0.0
        rows.append(
            {
                "scenario_id": scenario_id,
                "bucket": r["bucket"],
                "workload_id": r["workload_id"],
                "observed_agents": int(r["observed_agents"]),
                "events": events,
                "tool_calls": tool_calls,
                "denied_calls": denied,
                "flagged_sessions": int(r["flagged_sessions"]),
                "errors": int(r["errors"]),
                "expected_sessions": expected_sessions,
                "verified_heartbeats": int(r.get("heartbeats", 0)),
                "audit_coverage": float(coverage),
                "alert_rate": float(alert_rate),
                "computed_at": now,
            }
        )
    out = pd.DataFrame(rows)
    ch.insert_dicts(
        "features_1m",
        out.to_dict(orient="records"),
        columns=list(out.columns),
    )
    return out


def get_evidence(
    scenario_id: str,
    workload_id: str,
    cutoff: datetime,
    window_minutes: int = 30,
    limit: int = 40,
    client: ClickHouseClient | None = None,
) -> list[dict[str, Any]]:
    ch = client or get_client()
    cutoff = _utc(cutoff)
    start = cutoff - timedelta(minutes=window_minutes)
    result = ch.query(
        EVIDENCE_SQL,
        parameters={
            "scenario": scenario_id,
            "workload": workload_id,
            "start": start,
            "cutoff": cutoff,
            "limit": limit,
        },
    )
    cols = result.column_names
    return [dict(zip(cols, row)) for row in result.result_rows]


def get_graph_edges(
    scenario_id: str,
    workload_id: str,
    cutoff: datetime,
    window_minutes: int = 30,
    client: ClickHouseClient | None = None,
) -> list[dict[str, Any]]:
    ch = client or get_client()
    cutoff = _utc(cutoff)
    start = cutoff - timedelta(minutes=window_minutes)
    result = ch.query(
        GRAPH_EDGE_SQL,
        parameters={
            "scenario": scenario_id,
            "workload": workload_id,
            "start": start,
            "cutoff": cutoff,
        },
    )
    cols = result.column_names
    return [dict(zip(cols, row)) for row in result.result_rows]


def get_policy_context(
    scenario_id: str,
    workload_id: str,
    client: ClickHouseClient | None = None,
) -> dict[str, Any]:
    ch = client or get_client()
    inv = ch.query_df(INVENTORY_SQL, parameters={"scenario": scenario_id})
    row = inv[inv["workload_id"] == workload_id]
    from sentinel.config import get_settings

    s = get_settings()
    if row.empty:
        return {
            "workload_id": workload_id,
            "review_budget": s.review_budget_per_cycle,
            "max_criticality": 1,
            "authorized_resource_count": 0,
            "available_actions": [
                "continue_monitoring",
                "increase_audit",
                "restrict_scope",
                "pause_sessions",
            ],
        }
    r = row.iloc[0]
    auth_lists = r["auth_lists"] or []
    flat = {res for lst in auth_lists for res in (lst or [])}
    return {
        "workload_id": workload_id,
        "review_budget": s.review_budget_per_cycle,
        "max_criticality": int(r["max_criticality"]),
        "authorized_resource_count": len(flat),
        "expected_sessions": int(r["expected_sessions"]),
        "available_actions": [
            "continue_monitoring",
            "increase_audit",
            "restrict_scope",
            "pause_sessions",
        ],
    }


def load_forecast(
    scenario_id: str,
    forecast_id: str,
    client: ClickHouseClient | None = None,
) -> pd.DataFrame:
    ch = client or get_client()
    return ch.query_df(
        FORECAST_SQL,
        parameters={"scenario": scenario_id, "forecast_id": forecast_id},
    )


def latest_forecast_meta(
    scenario_id: str,
    workload_id: str,
    cutoff: datetime,
    client: ClickHouseClient | None = None,
) -> dict[str, Any] | None:
    ch = client or get_client()
    df = ch.query_df(
        LATEST_FORECAST_META_SQL,
        parameters={
            "scenario": scenario_id,
            "workload": workload_id,
            "cutoff": _utc(cutoff),
        },
    )
    if df.empty:
        return None
    r = df.iloc[0]
    return {
        "forecast_id": r["forecast_id"],
        "origin": r["origin"],
        "workload_id": r["workload_id"],
        "model_id": r["model_id"],
    }
