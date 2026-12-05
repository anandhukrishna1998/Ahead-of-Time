"""Adapters for the shared hackathon `sentinel` tables (AgentLogs + Faraz twin)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd

from sentinel.storage.client import ClickHouseClient, get_client

DEFAULT_SERIES = ("all", "claude-sonnet", "gpt")
DEFAULT_TARGETS = ("incidents", "failure_rate", "failed")
SOURCE_TABLE = "sessions_hourly"


def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def latest_train_origin(client: ClickHouseClient | None = None) -> datetime:
    """Origin at the end of the train split (start of holdout)."""
    ch = client or get_client()
    row = ch.query(
        """
        SELECT max(bucket)
        FROM sentinel.sessions_hourly_split
        WHERE split = 'train' AND series_id = 'all'
        """
    ).first_row[0]
    return _utc(row.to_pydatetime() if hasattr(row, "to_pydatetime") else row)


def read_hourly_history(
    series_id: str,
    origin: datetime,
    lookback_hours: int = 168,
    client: ClickHouseClient | None = None,
) -> pd.DataFrame:
    """Completed hourly buckets strictly before origin (no leakage)."""
    ch = client or get_client()
    origin = _utc(origin)
    start = origin - timedelta(hours=lookback_hours)
    return ch.query_df(
        """
        SELECT
            bucket,
            sessions,
            failed,
            cancelled,
            timed_out,
            rate_limited,
            quota_exhausted,
            incidents,
            failure_rate,
            premium_requests,
            avg_duration_s
        FROM sentinel.sessions_hourly
        WHERE series_id = {series:String}
          AND bucket >= {start:DateTime}
          AND bucket < {origin:DateTime}
        ORDER BY bucket
        """,
        parameters={"series": series_id, "start": start.replace(tzinfo=None), "origin": origin.replace(tzinfo=None)},
    )


def history_by_target(df: pd.DataFrame, targets: tuple[str, ...] = DEFAULT_TARGETS) -> dict[str, np.ndarray]:
    out: dict[str, np.ndarray] = {}
    for t in targets:
        if t in df.columns:
            out[t] = df[t].to_numpy(dtype=float)
        else:
            out[t] = np.array([], dtype=float)
    return out


def get_risky_tool_evidence(
    cutoff: datetime,
    window_hours: int = 24,
    limit: int = 40,
    client: ClickHouseClient | None = None,
) -> list[dict[str, Any]]:
    """Redacted risky AgentLogs tool calls at or before cutoff."""
    ch = client or get_client()
    cutoff = _utc(cutoff)
    start = cutoff - timedelta(hours=window_hours)
    result = ch.query(
        """
        SELECT
            event_id,
            session_id,
            event_ts,
            tool_name,
            tool_category,
            flag_network,
            flag_credential_path,
            flag_privilege,
            flag_force_push,
            flag_destructive
        FROM sentinel.agentlogs_tool_calls
        WHERE event_ts >= {start:DateTime64(3)}
          AND event_ts < {cutoff:DateTime64(3)}
          AND (
            flag_network = 1 OR flag_credential_path = 1 OR flag_privilege = 1
            OR flag_force_push = 1 OR flag_destructive = 1
          )
        ORDER BY event_ts DESC
        LIMIT {limit:UInt32}
        """,
        parameters={
            "start": start.replace(tzinfo=None),
            "cutoff": cutoff.replace(tzinfo=None),
            "limit": limit,
        },
    )
    cols = result.column_names
    return [dict(zip(cols, row)) for row in result.result_rows]


def get_twin_event_evidence(
    cutoff: datetime,
    window_hours: int = 3,
    limit: int = 30,
    client: ClickHouseClient | None = None,
) -> list[dict[str, Any]]:
    """Faraz twin denied/error events for cross-check (optional)."""
    ch = client or get_client()
    cutoff = _utc(cutoff)
    start = cutoff - timedelta(hours=window_hours)
    result = ch.query(
        """
        SELECT
            event_id,
            scenario_id,
            event_ts,
            agent_id,
            session_id,
            workload_id,
            event_type,
            tool_category,
            outcome,
            policy_status
        FROM sentinel.agent_events
        WHERE event_ts >= {start:DateTime64(3)}
          AND event_ts < {cutoff:DateTime64(3)}
          AND ingested_at <= {cutoff:DateTime64(3)}
          AND (policy_status = 'denied' OR outcome = 'error')
        ORDER BY event_ts DESC
        LIMIT {limit:UInt32}
        """,
        parameters={
            "start": start.replace(tzinfo=None),
            "cutoff": cutoff.replace(tzinfo=None),
            "limit": limit,
        },
    )
    cols = result.column_names
    return [dict(zip(cols, row)) for row in result.result_rows]


def series_snapshot(
    series_id: str,
    origin: datetime,
    client: ClickHouseClient | None = None,
) -> dict[str, Any]:
    ch = client or get_client()
    origin = _utc(origin)
    df = ch.query_df(
        """
        SELECT sessions, failed, incidents, failure_rate, rate_limited, quota_exhausted
        FROM sentinel.sessions_hourly
        WHERE series_id = {series:String}
          AND bucket < {origin:DateTime}
        ORDER BY bucket DESC
        LIMIT 1
        """,
        parameters={"series": series_id, "origin": origin.replace(tzinfo=None)},
    )
    if df.empty:
        return {"series_id": series_id, "empty": True}
    row = df.iloc[0].to_dict()
    row["series_id"] = series_id
    return row


def store_shared_forecasts(
    *,
    forecast_id: str,
    model_id: str,
    series_id: str,
    origin: datetime,
    horizon: int,
    quantiles: dict[str, dict[float, np.ndarray]],
    is_backtest: bool = True,
    trace_id: str = "",
    client: ClickHouseClient | None = None,
) -> int:
    """Persist rows matching shared `sentinel.forecasts` schema."""
    ch = client or get_client()
    origin = _utc(origin)
    created = datetime.now(timezone.utc)
    rows: list[list[Any]] = []
    for target, qmap in quantiles.items():
        q10 = qmap.get(0.1)
        q50 = qmap.get(0.5)
        q90 = qmap.get(0.9)
        if q50 is None:
            continue
        for step in range(1, horizon + 1):
            idx = step - 1
            if idx >= len(q50):
                break
            target_ts = origin + timedelta(hours=step)
            rows.append(
                [
                    forecast_id,
                    created,
                    model_id,
                    SOURCE_TABLE,
                    series_id,
                    target,
                    origin.replace(tzinfo=None),
                    step,
                    target_ts.replace(tzinfo=None),
                    float(q10[idx]) if q10 is not None and idx < len(q10) else float("nan"),
                    float(q50[idx]),
                    float(q90[idx]) if q90 is not None and idx < len(q90) else float("nan"),
                    None,
                    1 if is_backtest else 0,
                    trace_id,
                ]
            )
    if not rows:
        return 0
    ch.insert(
        "forecasts",
        rows,
        column_names=[
            "forecast_id",
            "created_at",
            "model_id",
            "source_table",
            "series_id",
            "target",
            "origin_ts",
            "horizon_step",
            "target_ts",
            "q10",
            "q50",
            "q90",
            "q95",
            "is_backtest",
            "trace_id",
        ],
    )
    return len(rows)


def load_shared_forecast(
    forecast_id: str,
    client: ClickHouseClient | None = None,
) -> pd.DataFrame:
    ch = client or get_client()
    return ch.query_df(
        """
        SELECT *
        FROM sentinel.forecasts
        WHERE forecast_id = {fid:String}
        ORDER BY series_id, target, horizon_step
        """,
        parameters={"fid": forecast_id},
    )


def store_agent_output(
    *,
    agent: str,
    kind: str,
    status: str,
    payload: dict[str, Any] | str,
    trace_id: str = "",
    run_id: str | None = None,
    client: ClickHouseClient | None = None,
) -> str:
    ch = client or get_client()
    run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
    body = payload if isinstance(payload, str) else json.dumps(payload, default=str)
    ch.insert(
        "agent_outputs",
        [[run_id, trace_id, datetime.now(timezone.utc), agent, kind, status, body]],
        column_names=[
            "run_id",
            "trace_id",
            "created_at",
            "agent",
            "kind",
            "status",
            "payload",
        ],
    )
    return run_id
