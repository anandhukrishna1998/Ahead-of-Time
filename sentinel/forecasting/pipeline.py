"""End-to-end forecast cycle: features → Timestral → store → screen."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from sentinel.config import get_settings
from sentinel.forecasting.adapter import ForecastResult, persistence_baseline, predict_timestral
from sentinel.forecasting.thresholds import ScreenAlert, alerts_as_dicts, apply_frozen_thresholds
from sentinel.storage.client import ClickHouseClient, get_client
from sentinel.storage.queries import compute_features_1m

FORECAST_COLUMNS = [
    "forecast_id",
    "scenario_id",
    "origin",
    "workload_id",
    "target",
    "horizon_minutes",
    "step",
    "quantile",
    "prediction",
    "model_id",
    "latency_ms",
    "created_at",
]


def _history_for_workload(features: pd.DataFrame, workload_id: str) -> dict[str, np.ndarray]:
    wl = features[features["workload_id"] == workload_id].sort_values("bucket")
    return {
        "flagged_sessions": wl["flagged_sessions"].to_numpy(dtype=float),
        "alert_rate": wl["alert_rate"].to_numpy(dtype=float),
        "audit_coverage": wl["audit_coverage"].to_numpy(dtype=float),
    }


def _store_forecast(
    ch: ClickHouseClient,
    forecast: ForecastResult,
    scenario_id: str,
    origin: datetime,
    workload_id: str,
) -> None:
    created = datetime.now(timezone.utc)
    rows = forecast.as_rows(scenario_id, origin, workload_id, created)
    ch.insert_dicts("forecasts", rows, FORECAST_COLUMNS)


def run_forecast_cycle(
    scenario_id: str,
    cutoff: datetime,
    workloads: list[str] | None = None,
    client: ClickHouseClient | None = None,
    include_persistence: bool = False,
) -> dict[str, Any]:
    """Compute features, forecast each workload, persist quantiles, return screens."""
    settings = get_settings()
    ch = client or get_client()
    features = compute_features_1m(
        scenario_id,
        cutoff,
        lookback_minutes=settings.forecast_lookback_minutes + 30,
        client=ch,
    )
    if features.empty:
        return {"features": features, "forecasts": {}, "alerts": [], "persistence": {}}

    if workloads is None:
        workloads = sorted(features["workload_id"].unique().tolist())

    forecasts: dict[str, ForecastResult] = {}
    persistence: dict[str, ForecastResult] = {}
    all_alerts: list[ScreenAlert] = []

    for wl in workloads:
        history = _history_for_workload(features, wl)
        if not any(v.size for v in history.values()):
            continue
        fc = predict_timestral(history, horizon=settings.forecast_horizon_minutes)
        _store_forecast(ch, fc, scenario_id, cutoff, wl)
        forecasts[wl] = fc
        alerts = apply_frozen_thresholds(fc, wl)
        all_alerts.extend(alerts)
        if include_persistence:
            pb = persistence_baseline(history, horizon=settings.forecast_horizon_minutes)
            persistence[wl] = pb

    return {
        "features": features,
        "forecasts": forecasts,
        "alerts": all_alerts,
        "alert_dicts": alerts_as_dicts(all_alerts),
        "persistence": persistence,
    }
